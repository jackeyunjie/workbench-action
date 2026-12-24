import AppKit
import Foundation
import Vision

// Local-only crop OCR helper for Workbench Action UI precheck.
// Prints JSON {"texts": [...]} on stdout; never accesses network; hard timeout 2s.
let args = CommandLine.arguments
guard args.count >= 3, args[1] == "ocr" else {
    fputs("usage: ui_precheck_helper ocr <image-path>\n", stderr)
    exit(2)
}
let path = args[2]
guard let nsImage = NSImage(contentsOfFile: path) else {
    print("{\"texts\":[],\"error\":\"image_load_failed\"}")
    exit(1)
}
var rect = CGRect(origin: .zero, size: nsImage.size)
guard let cg = nsImage.cgImage(forProposedRect: &rect, context: nil, hints: nil) else {
    print("{\"texts\":[],\"error\":\"cgimage_failed\"}")
    exit(1)
}

let semaphore = DispatchSemaphore(value: 0)
let box = NSLock()
var texts: [String] = []

DispatchQueue.global(qos: .userInitiated).async {
    let req = VNRecognizeTextRequest { request, _ in
        let found = (request.results as? [VNRecognizedTextObservation]) ?? []
        let values = found.compactMap { $0.topCandidates(1).first?.string }
        box.lock()
        texts = values
        box.unlock()
        semaphore.signal()
    }
    req.recognitionLevel = .accurate
    req.usesLanguageCorrection = false
    req.recognitionLanguages = ["zh-Hans", "en-US"]
    let handler = VNImageRequestHandler(cgImage: cg, options: [:])
    do {
        try handler.perform([req])
    } catch {
        box.lock()
        texts = []
        box.unlock()
        semaphore.signal()
    }
}

if semaphore.wait(timeout: .now() + 2.0) == .timedOut {
    print("{\"texts\":[],\"timeout\":true}")
    fflush(stdout)
    exit(3)
}
box.lock()
let outTexts = texts
box.unlock()
if let data = try? JSONSerialization.data(withJSONObject: ["texts": outTexts], options: []),
   let str = String(data: data, encoding: .utf8) {
    print(str)
} else {
    print("{\"texts\":[]}")
}
