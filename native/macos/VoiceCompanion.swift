import AppKit
import ApplicationServices
import AVFoundation
import Carbon
import Speech
import Foundation

private let hotKeySignature: OSType = 0x57425631 // "WBV1"
private let voiceModeDefaultsKey = "workbenchVoiceMode"

enum VoiceMode: String {
    case dictation
    case command
}

struct HotKeyConfiguration: Equatable {
    let keyCode: UInt32
    let modifiers: UInt32
    let label: String

    static func parse(_ raw: String) -> HotKeyConfiguration? {
        let parts = raw.lowercased().split(separator: "+").map(String.init)
        guard let keyPart = parts.last else { return nil }
        var modifiers: UInt32 = 0
        var labels: [String] = []
        for token in parts.dropLast() {
            switch token {
            case "ctrl", "control":
                modifiers |= UInt32(controlKey)
                labels.append("⌃")
            case "option", "alt":
                modifiers |= UInt32(optionKey)
                labels.append("⌥")
            case "shift":
                modifiers |= UInt32(shiftKey)
                labels.append("⇧")
            case "cmd", "command":
                modifiers |= UInt32(cmdKey)
                labels.append("⌘")
            default:
                return nil
            }
        }
        let keyCode: UInt32
        let keyLabel: String
        let functionKeys: [String: (Int, String)] = [
            "f1": (kVK_F1, "F1"), "f2": (kVK_F2, "F2"), "f3": (kVK_F3, "F3"),
            "f4": (kVK_F4, "F4"), "f5": (kVK_F5, "F5"), "f6": (kVK_F6, "F6"),
            "f7": (kVK_F7, "F7"), "f8": (kVK_F8, "F8"), "f9": (kVK_F9, "F9"),
            "f10": (kVK_F10, "F10"), "f11": (kVK_F11, "F11"), "f12": (kVK_F12, "F12"),
            "f13": (kVK_F13, "F13"),
        ]
        if keyPart == "space" {
            keyCode = UInt32(kVK_Space)
            keyLabel = "Space"
        } else if let fn = functionKeys[keyPart] {
            keyCode = UInt32(fn.0)
            keyLabel = fn.1
        } else {
            return nil
        }
        if labels.isEmpty && !keyPart.hasPrefix("f") { return nil }
        return HotKeyConfiguration(
            keyCode: keyCode,
            modifiers: modifiers,
            label: labels.joined() + keyLabel
        )
    }
}

enum TranscriptRules {
    static let maxCharacters = 16_000

    static func normalize(_ raw: String) -> String? {
        let normalized = raw
            .replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !normalized.isEmpty, normalized.count <= maxCharacters else { return nil }
        return normalized
    }

    static func applyReplacements(_ text: String, replacements: [(String, String)]) -> String {
        var output = text
        for (wrong, right) in replacements where !wrong.isEmpty {
            output = output.replacingOccurrences(of: wrong, with: right)
        }
        return output
    }

    static func applySpokenPunctuation(_ text: String) -> String {
        let mappings: [(String, String)] = [
            ("新段落", "\n\n"), ("换行", "\n"), ("逗号", "，"), ("句号", "。"),
            ("问号", "？"), ("感叹号", "！"), ("叹号", "！"), ("冒号", "："),
            ("分号", "；"), ("顿号", "、"), ("左括号", "（"), ("右括号", "）"),
        ]
        var output = text
        for (word, symbol) in mappings {
            output = output.replacingOccurrences(of: word, with: symbol)
        }
        if let regex = try? NSRegularExpression(pattern: "[ \t]+([，。！？：；、])") {
            let range = NSRange(output.startIndex..., in: output)
            output = regex.stringByReplacingMatches(in: output, range: range, withTemplate: "$1")
        }
        return output
    }

    static func applyTechWords(_ text: String) -> String {
        let mapping: [(String, String)] = [
            ("deepseek harness", "DeepSeek Harness"), ("workbench voice", "Workbench Voice"),
            ("kimi code", "Kimi Code"), ("git hub", "GitHub"), ("github", "GitHub"),
            ("gitlab", "GitLab"), ("tiktok", "TikTok"), ("instagram", "Instagram"),
            ("youtube", "YouTube"), ("openai", "OpenAI"), ("chatgpt", "ChatGPT"),
            ("deepseek", "DeepSeek"), ("hermass", "Hermass"), ("prs", "PRs"),
            ("api", "API"), ("mcp", "MCP"), ("cli", "CLI"), ("sdk", "SDK"), ("json", "JSON"),
        ]
        var output = text
        for (spoken, canonical) in mapping {
            let pattern = "(?i)(?<![A-Za-z0-9_])" + NSRegularExpression.escapedPattern(for: spoken)
                + "(?![A-Za-z0-9_])"
            guard let regex = try? NSRegularExpression(pattern: pattern) else { continue }
            let range = NSRange(output.startIndex..., in: output)
            output = regex.stringByReplacingMatches(
                in: output,
                range: range,
                withTemplate: NSRegularExpression.escapedTemplate(for: canonical)
            )
        }
        return output
    }

    static func applyDateNormalization(_ text: String) -> String {
        let fullWidth = Array("０１２３４５６７８９")
        var output = text
        for (index, ch) in fullWidth.enumerated() {
            output = output.replacingOccurrences(of: String(ch), with: String(index))
        }
        func replaceDate(_ pattern: String, _ template: String, _ input: String) -> String {
            guard let regex = try? NSRegularExpression(pattern: pattern) else { return input }
            let range = NSRange(input.startIndex..., in: input)
            return regex.stringByReplacingMatches(in: input, range: range, withTemplate: template)
        }
        // Chinese date -> ISO date (zero padded).
        if let regex = try? NSRegularExpression(pattern: "(\\d{4})年(\\d{1,2})月(\\d{1,2})日") {
            let ns = output as NSString
            var result = ""
            var last = 0
            for match in regex.matches(in: output, range: NSRange(location: 0, length: ns.length)) {
                let y = ns.substring(with: match.range(at: 1))
                let m = Int(ns.substring(with: match.range(at: 2))) ?? 0
                let d = Int(ns.substring(with: match.range(at: 3))) ?? 0
                result += ns.substring(with: NSRange(location: last, length: match.range.location - last))
                result += String(format: "%@-%02d-%02d", y, m, d)
                last = match.range.location + match.range.length
            }
            result += ns.substring(from: last)
            output = result
        }
        // Pad numeric dates like 2024-2-1 -> 2024-02-01.
        if let regex = try? NSRegularExpression(pattern: "(?<!\\d)(\\d{4})-(\\d{1,2})-(\\d{1,2})(?!\\d)") {
            let ns = output as NSString
            var result = ""
            var last = 0
            for match in regex.matches(in: output, range: NSRange(location: 0, length: ns.length)) {
                let y = ns.substring(with: match.range(at: 1))
                let m = Int(ns.substring(with: match.range(at: 2))) ?? 0
                let d = Int(ns.substring(with: match.range(at: 3))) ?? 0
                result += ns.substring(with: NSRange(location: last, length: match.range.location - last))
                result += String(format: "%@-%02d-%02d", y, m, d)
                last = match.range.location + match.range.length
            }
            result += ns.substring(from: last)
            output = result
        }
        return output
    }
}

struct OutputConfig {
    var spokenPunctuation: Bool
    var techWords: Bool
    var dateNormalization: Bool
    var replacements: [(String, String)]
}

enum OutputRules {
    static func configPath(environment: [String: String] = ProcessInfo.processInfo.environment) -> String {
        if let override = environment["WORKBENCH_VOICE_OUTPUT_RULES"], !override.isEmpty {
            return override
        }
        return "\(NSHomeDirectory())/.config/workbench-voice/output-rules.json"
    }

    private static func apply(_ entry: Any?, base: OutputConfig) -> OutputConfig {
        guard let dict = entry as? [String: Any] else { return base }
        var config = base
        if let value = dict["spoken_punctuation"] as? Bool { config.spokenPunctuation = value }
        if let value = dict["tech_words"] as? Bool { config.techWords = value }
        if let value = dict["date_normalization"] as? Bool { config.dateNormalization = value }
        if let raw = dict["replacements"] as? [[Any]] {
            for pair in raw where pair.count >= 2 {
                if let wrong = pair[0] as? String, let right = pair[1] as? String,
                   !wrong.isEmpty {
                    config.replacements.append((wrong, right))
                }
            }
        }
        return config
    }

    static func config(for bundleIdentifier: String?, path: String? = nil) -> OutputConfig {
        let file = path ?? configPath()
        let defaultConfig = OutputConfig(
            spokenPunctuation: false,
            techWords: false,
            dateNormalization: false,
            replacements: []
        )
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: file)),
              let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return defaultConfig
        }
        var config = apply(root["default"], base: defaultConfig)
        if let id = bundleIdentifier,
           let apps = root["apps"] as? [String: Any],
           let entry = apps[id] {
            config = apply(entry, base: config)
        }
        return config
    }
}

enum TranscriptHistory {
    static let maxEntries = 50

    static func path(environment: [String: String] = ProcessInfo.processInfo.environment) -> String {
        if let override = environment["WORKBENCH_VOICE_HISTORY_PATH"], !override.isEmpty {
            return override
        }
        return "\(NSHomeDirectory())/.config/workbench-voice/history.jsonl"
    }

    static func entries(limit: Int = 50, path: String? = nil) -> [(text: String, app: String?)] {
        let file = path ?? TranscriptHistory.path()
        guard let content = try? String(contentsOfFile: file, encoding: .utf8) else { return [] }
        var result: [(text: String, app: String?)] = []
        for line in content.split(whereSeparator: \.isNewline) {
            guard let data = line.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let text = obj["text"] as? String, !text.isEmpty else { continue }
            result.append((text, obj["app"] as? String))
            if result.count >= limit { break }
        }
        return result
    }

    static func last(path: String? = nil) -> String? {
        entries(limit: maxEntries, path: path).last?.text
    }

    static func append(_ text: String, app: String?, path: String? = nil) {
        let env = ProcessInfo.processInfo.environment
        if env["WORKBENCH_VOICE_HISTORY"] == "0" { return }
        let file = path ?? TranscriptHistory.path()
        let url = URL(fileURLWithPath: file)
        try? FileManager.default.createDirectory(
            at: url.deletingLastPathComponent(),
            withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        var existing = entries(limit: maxEntries, path: file)
        existing.append((text, app))
        if existing.count > maxEntries { existing = Array(existing.suffix(maxEntries)) }
        let lines = existing.map { item -> String in
            let obj: [String: Any] = ["ts": Date().timeIntervalSince1970,
                                      "app": item.app ?? "",
                                      "text": item.text]
            let data = (try? JSONSerialization.data(withJSONObject: obj, options: [])) ?? Data()
            return String(data: data, encoding: .utf8) ?? ""
        }.filter { !$0.isEmpty }
        try? (lines.joined(separator: "\n") + "\n").write(to: url, atomically: true, encoding: .utf8)
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file)
    }
}

enum VoiceVocabulary {
    static let maxEntries = 200

    static func hotwordsPath(environment: [String: String] = ProcessInfo.processInfo.environment) -> String {
        if let override = environment["WORKBENCH_VOICE_HOTWORDS"], !override.isEmpty {
            return override
        }
        return "\(NSHomeDirectory())/.config/workbench-voice/hotwords.txt"
    }

    static func replacementsPath(environment: [String: String] = ProcessInfo.processInfo.environment) -> String {
        if let override = environment["WORKBENCH_VOICE_REPLACEMENTS"], !override.isEmpty {
            return override
        }
        return "\(NSHomeDirectory())/.config/workbench-voice/replacements.txt"
    }

    static func loadHotwords(path: String? = nil) -> [String] {
        let file = path ?? hotwordsPath()
        guard let content = try? String(contentsOfFile: file, encoding: .utf8) else { return [] }
        var seen = Set<String>()
        var result: [String] = []
        for rawLine in content.split(whereSeparator: \.isNewline) {
            let word = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !word.isEmpty, !word.hasPrefix("#"), word.count <= 40 else { continue }
            let key = word.lowercased()
            if seen.insert(key).inserted {
                result.append(word)
                if result.count >= maxEntries { break }
            }
        }
        return result
    }

    static func loadReplacements(path: String? = nil) -> [(String, String)] {
        let file = path ?? replacementsPath()
        guard let content = try? String(contentsOfFile: file, encoding: .utf8) else { return [] }
        var result: [(String, String)] = []
        for rawLine in content.split(whereSeparator: \.isNewline) {
            let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !line.isEmpty, !line.hasPrefix("#") else { continue }
            let parts: [String]
            if line.contains("\t") {
                parts = line.components(separatedBy: "\t")
            } else if line.contains("=>") {
                parts = line.components(separatedBy: "=>")
            } else if line.contains(" -> ") {
                parts = line.components(separatedBy: " -> ")
            } else {
                continue
            }
            guard parts.count >= 2 else { continue }
            let wrong = parts[0].trimmingCharacters(in: .whitespacesAndNewlines)
            let right = parts[1].trimmingCharacters(in: .whitespacesAndNewlines)
            if !wrong.isEmpty, !right.isEmpty {
                result.append((wrong, right))
            }
        }
        return result
    }
}

enum VoiceBridge {
    static func socketPath(environment: [String: String] = ProcessInfo.processInfo.environment) -> String {
        if let override = environment["WORKBENCH_VOICE_SOCKET"], !override.isEmpty {
            return override
        }
        return "/tmp/wba-voice-\(getuid())/voice.sock"
    }

    static func publishPayload(text: String) -> Data? {
        guard let normalized = TranscriptRules.normalize(text) else { return nil }
        let body: [String: Any] = ["op": "publish", "text": normalized]
        return try? JSONSerialization.data(withJSONObject: body, options: [])
    }

    static func publish(text: String) -> Bool {
        guard let data = publishPayload(text: text) else { return false }
        let path = socketPath()
        guard path.utf8.count + 1 <= MemoryLayout.size(ofValue: sockaddr_un().sun_path) else {
            return false
        }
        let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { return false }
        defer { close(descriptor) }

        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(path.utf8) + [UInt8(0)]
        withUnsafeMutableBytes(of: &address.sun_path) { destination in
            destination.copyBytes(from: pathBytes)
        }
        let connectResult = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { socketAddress in
                connect(descriptor, socketAddress, socklen_t(MemoryLayout<sockaddr_un>.size))
            }
        }
        guard connectResult == 0 else { return false }

        var message = data
        message.append(0x0A)
        let sent = message.withUnsafeBytes { raw -> Int in
            guard let base = raw.bindMemory(to: UInt8.self).baseAddress else { return -1 }
            return send(descriptor, base, message.count, 0)
        }
        guard sent == message.count else { return false }
        shutdown(descriptor, SHUT_WR)

        var response = [UInt8](repeating: 0, count: 2048)
        let received = recv(descriptor, &response, response.count, 0)
        guard received > 0,
              let text = String(bytes: response.prefix(received), encoding: .utf8),
              text.contains("\"ok\":true") else {
            return false
        }
        return true
    }
}

private func voiceHotKeyHandler(
    _ nextHandler: EventHandlerCallRef?,
    _ event: EventRef?,
    _ userData: UnsafeMutableRawPointer?
) -> OSStatus {
    guard let userData else { return OSStatus(eventNotHandledErr) }
    let delegate = Unmanaged<AppDelegate>.fromOpaque(userData).takeUnretainedValue()
    DispatchQueue.main.async {
        delegate.toggleRecording()
    }
    return noErr
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem!
    private var recordMenuItem: NSMenuItem?
    private var copyMenuItem: NSMenuItem?
    private var pasteLastMenuItem: NSMenuItem?
    private var cancelMenuItem: NSMenuItem?
    private var dictationModeMenuItem: NSMenuItem?
    private var commandModeMenuItem: NSMenuItem?
    private var backendMenuItem: NSMenuItem?
    private var hotKeyRef: EventHotKeyRef?
    private var hotKeyHandlerRef: EventHandlerRef?
    private let hotKey: HotKeyConfiguration
    private let recognizer = SFSpeechRecognizer(locale: Locale(identifier: "zh-CN"))
    private let audioEngine = AVAudioEngine()
    private var recognitionRequest: SFSpeechAudioBufferRecognitionRequest?
    private var recognitionTask: SFSpeechRecognitionTask?
    private var isRecording = false
    private var awaitingFinal = false
    private var latestText = ""
    private var stopRequestedAt: Date?
    private enum ASRBackend { case apple, hex }
    private var activeBackend: ASRBackend = .apple
    private var hexBuffers: [AVAudioPCMBuffer] = []
    private var hexBufferFormat: AVAudioFormat?
    private var hexAudioURL: URL?
    private var hexTranscriptionProcess: Process?
    private var lastTranscript = ""
    private var mode: VoiceMode = .dictation
    private let autoPasteEnabled: Bool = {
        if let raw = ProcessInfo.processInfo.environment["WORKBENCH_VOICE_AUTOPASTE"] {
            return raw != "0"
        }
        return true
    }()
    private let clearClipboardAfterPaste: Bool = {
        if let raw = ProcessInfo.processInfo.environment["WORKBENCH_VOICE_CLEAR_CLIPBOARD"] {
            return raw != "0"
        }
        return true
    }()
    private let preferOnDeviceRecognition: Bool = {
        ProcessInfo.processInfo.environment["WORKBENCH_VOICE_ON_DEVICE"] == "1"
    }()
    private let asrPreference: String = {
        let raw = ProcessInfo.processInfo.environment["WORKBENCH_VOICE_ASR"]?.lowercased() ?? ""
        if raw == "hex" || raw == "apple" { return raw }
        return "auto"
    }()

    override init() {
        let configured = ProcessInfo.processInfo.environment["WORKBENCH_VOICE_HOTKEY"]
            .flatMap(HotKeyConfiguration.parse)
        self.hotKey = configured ?? HotKeyConfiguration(keyCode: UInt32(kVK_F8),
                                                         modifiers: 0,
                                                         label: "F8")
        let envMode = ProcessInfo.processInfo.environment["WORKBENCH_VOICE_MODE"]
            .flatMap(VoiceMode.init(rawValue:))
        let savedMode = UserDefaults.standard.string(forKey: voiceModeDefaultsKey)
            .flatMap(VoiceMode.init(rawValue:))
        self.mode = envMode ?? savedMode ?? .dictation
        super.init()
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        configureMenu()
        registerHotKey()
        updateStatus("就绪 \(hotKey.label)")
    }

    func applicationWillTerminate(_ notification: Notification) {
        cancelRecording(silent: true)
        if let hotKeyRef { UnregisterEventHotKey(hotKeyRef) }
        if let hotKeyHandlerRef { RemoveEventHandler(hotKeyHandlerRef) }
    }

    private func configureMenu() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        let menu = NSMenu()
        let backend = NSMenuItem(title: "识别后端", action: nil, keyEquivalent: "")
        backend.isEnabled = false
        menu.addItem(backend)
        backendMenuItem = backend
        menu.addItem(.separator())
        let record = NSMenuItem(title: "开始/停止录音（\(hotKey.label)）",
                                action: #selector(toggleRecording),
                                keyEquivalent: "")
        record.target = self
        menu.addItem(record)
        recordMenuItem = record

        let copy = NSMenuItem(title: "复制最近文本",
                              action: #selector(copyLatestTranscript),
                              keyEquivalent: "")
        copy.target = self
        menu.addItem(copy)
        copyMenuItem = copy

        let pasteLast = NSMenuItem(title: "粘贴最近一次",
                                   action: #selector(pasteLastTranscript),
                                   keyEquivalent: "")
        pasteLast.target = self
        menu.addItem(pasteLast)
        pasteLastMenuItem = pasteLast

        let cancel = NSMenuItem(title: "取消当前录音",
                                action: #selector(cancelFromMenu),
                                keyEquivalent: "")
        cancel.target = self
        menu.addItem(cancel)
        cancelMenuItem = cancel

        menu.addItem(.separator())
        let dictationMode = NSMenuItem(title: "模式：日常听写",
                                       action: #selector(selectDictationMode),
                                       keyEquivalent: "")
        dictationMode.target = self
        menu.addItem(dictationMode)
        dictationModeMenuItem = dictationMode

        let commandMode = NSMenuItem(title: "模式：指挥命令",
                                     action: #selector(selectCommandMode),
                                     keyEquivalent: "")
        commandMode.target = self
        menu.addItem(commandMode)
        commandModeMenuItem = commandMode

        menu.addItem(.separator())
        let quit = NSMenuItem(title: "退出 Workbench Voice",
                              action: #selector(NSApplication.terminate(_:)),
                              keyEquivalent: "")
        menu.addItem(quit)
        statusItem.menu = menu
        updateMenuState()
    }

    private func registerHotKey() {
        var eventType = EventTypeSpec(eventClass: OSType(kEventClassKeyboard),
                                      eventKind: UInt32(kEventHotKeyPressed))
        InstallEventHandler(
            GetApplicationEventTarget(),
            voiceHotKeyHandler,
            1,
            &eventType,
            Unmanaged.passUnretained(self).toOpaque(),
            &hotKeyHandlerRef
        )
        let identifier = EventHotKeyID(signature: hotKeySignature, id: 1)
        let status = RegisterEventHotKey(
            hotKey.keyCode,
            hotKey.modifiers,
            identifier,
            GetApplicationEventTarget(),
            0,
            &hotKeyRef
        )
        if status != noErr {
            updateStatus("热键注册失败 \(hotKey.label)")
        }
    }

    private func updateStatus(_ text: String) {
        DispatchQueue.main.async {
            let badge = self.mode == .dictation ? "听写" : "命令"
            self.statusItem.button?.title = "Voice[\(badge)] \(text)"
            self.statusItem.button?.toolTip = "Voice[\(badge)] \(text)"
        }
    }

    private func backendLabel() -> String {
        if let backend = preferredASRBackend() {
            return backend == .hex ? "Hex（Qwen3-ASR）" : "Apple Speech"
        }
        return "Hex 未找到"
    }

    private func updateMenuState() {
        backendMenuItem?.title = "识别后端：\(backendLabel())"
        recordMenuItem?.title = "\(isRecording ? "停止" : "开始")录音（\(hotKey.label)）"
        copyMenuItem?.isEnabled = !lastTranscript.isEmpty
        pasteLastMenuItem?.isEnabled = !isRecording && !awaitingFinal
            && !(lastTranscript.isEmpty && (TranscriptHistory.last() ?? "").isEmpty)
        cancelMenuItem?.isEnabled = isRecording || awaitingFinal
        dictationModeMenuItem?.state = mode == .dictation ? .on : .off
        commandModeMenuItem?.state = mode == .command ? .on : .off
        dictationModeMenuItem?.isEnabled = !isRecording && !awaitingFinal
        commandModeMenuItem?.isEnabled = !isRecording && !awaitingFinal
    }

    @objc private func selectDictationMode() {
        setMode(.dictation)
    }

    @objc private func selectCommandMode() {
        setMode(.command)
    }

    private func setMode(_ mode: VoiceMode) {
        guard !isRecording && !awaitingFinal else { return }
        self.mode = mode
        UserDefaults.standard.set(mode.rawValue, forKey: voiceModeDefaultsKey)
        updateMenuState()
        updateStatus("就绪 \(hotKey.label)")
    }

    @objc func toggleRecording() {
        if isRecording {
            stopRecording()
        } else {
            startRecording()
        }
    }

    @objc private func copyLatestTranscript() {
        guard !lastTranscript.isEmpty else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(lastTranscript, forType: .string)
        updateStatus("已复制")
    }

    @objc private func pasteLastTranscript() {
        guard !isRecording, !awaitingFinal else { return }
        let text = lastTranscript.isEmpty ? (TranscriptHistory.last() ?? "") : lastTranscript
        guard !text.isEmpty else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
        let changeCount = NSPasteboard.general.changeCount
        lastTranscript = text
        if autoPasteEnabled && postCommandV() {
            updateStatus("已粘贴最近一次")
            scheduleClipboardClear(expectedChangeCount: changeCount)
        } else {
            updateStatus("已复制最近一次")
        }
    }

    @objc private func cancelFromMenu() {
        cancelRecording(silent: false)
    }

    private func requestPermissions(completion: @escaping (Bool, Bool) -> Void) {
        let group = DispatchGroup()
        let lock = NSLock()
        var microphone = false
        var speech = false

        group.enter()
        AVCaptureDevice.requestAccess(for: .audio) { granted in
            lock.lock()
            microphone = granted
            lock.unlock()
            group.leave()
        }
        group.enter()
        SFSpeechRecognizer.requestAuthorization { status in
            lock.lock()
            speech = status == .authorized
            lock.unlock()
            group.leave()
        }
        group.notify(queue: .main) {
            lock.lock()
            let result = (microphone, speech)
            lock.unlock()
            completion(result.0, result.1)
        }
    }

    private func resolveHexBinary() -> String? {
        var candidates: [String] = []
        if let env = ProcessInfo.processInfo.environment["WORKBENCH_VOICE_HEX_BIN"], !env.isEmpty {
            candidates.append(env)
        }
        candidates.append(contentsOf: [
            "/Applications/Hex.app/Contents/MacOS/hex",
            "\(NSHomeDirectory())/Applications/Hex.app/Contents/MacOS/hex",
            "\(NSHomeDirectory())/.local/bin/hex",
            "/opt/homebrew/bin/hex",
            "/usr/local/bin/hex",
        ])
        for path in candidates where FileManager.default.isExecutableFile(atPath: path) {
            return path
        }
        return nil
    }

    private func preferredASRBackend() -> ASRBackend? {
        if asrPreference == "apple" { return .apple }
        if asrPreference == "hex" {
            return resolveHexBinary() != nil ? .hex : nil
        }
        return resolveHexBinary() != nil ? .hex : .apple
    }

    private func startRecording() {
        guard !isRecording, !awaitingFinal else { return }
        guard let backend = preferredASRBackend() else {
            updateStatus("Hex 未找到")
            return
        }
        switch backend {
        case .apple:
            guard let recognizer, recognizer.isAvailable else {
                updateStatus("zh-CN 识别器不可用")
                return
            }
            updateStatus("请求权限…")
            requestPermissions { [weak self] microphone, speech in
                guard microphone, speech else {
                    self?.updateStatus("请授权麦克风与语音识别")
                    return
                }
                self?.beginRecognition(with: recognizer)
            }
        case .hex:
            updateStatus("请求权限…")
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                DispatchQueue.main.async {
                    guard granted else {
                        self?.updateStatus("请授权麦克风")
                        return
                    }
                    self?.beginHexRecording()
                }
            }
        }
    }

    private func debugLog(_ message: String) {
        let line = "\(Date()) \(message)\n"
        let path = "\(NSHomeDirectory())/Library/Logs/WorkbenchVoice.log"
        if !FileManager.default.fileExists(atPath: path) {
            FileManager.default.createFile(atPath: path, contents: nil)
        }
        if let handle = FileHandle(forWritingAtPath: path) {
            handle.seekToEndOfFile()
            handle.write(line.data(using: .utf8) ?? Data())
            handle.closeFile()
        }
    }

    private func beginHexRecording() {
        cancelRecognitionResources()
        let inputNode = audioEngine.inputNode
        let format = inputNode.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else {
            updateStatus("默认输入设备不可用")
            return
        }
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("workbench-voice-\(UUID().uuidString).caf")
        hexAudioURL = url
        hexBufferFormat = format
        hexBuffers = []
        activeBackend = .hex
        latestText = ""
        awaitingFinal = false
        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: format) { [weak self] buffer, _ in
            guard let self, let copy = AVAudioPCMBuffer(pcmFormat: buffer.format,
                                                        frameCapacity: buffer.frameLength) else { return }
            copy.frameLength = buffer.frameLength
            let channels = Int(buffer.format.channelCount)
            if let src = buffer.floatChannelData, let dst = copy.floatChannelData {
                let bytes = Int(buffer.frameLength) * MemoryLayout<Float>.size
                for channel in 0..<channels {
                    memcpy(dst[channel], src[channel], bytes)
                }
            } else if let src = buffer.int16ChannelData, let dst = copy.int16ChannelData {
                let bytes = Int(buffer.frameLength) * MemoryLayout<Int16>.size
                for channel in 0..<channels {
                    memcpy(dst[channel], src[channel], bytes)
                }
            } else {
                return
            }
            self.hexBuffers.append(copy)
        }
        audioEngine.prepare()
        do {
            try audioEngine.start()
        } catch {
            cancelRecognitionResources()
            updateStatus("录音启动失败")
            return
        }
        isRecording = true
        updateMenuState()
        updateStatus("录音中 \(hotKey.label)")
    }

    private func writeHexBuffersAndTranscribe(token: UUID) {
        guard let url = hexAudioURL, let format = hexBufferFormat, resolveHexBinary() != nil else {
            awaitingFinal = false
            updateMenuState()
            updateStatus("识别失败，未复制")
            cleanupHexFile()
            return
        }
        let buffers = hexBuffers
        hexBuffers = []
        do {
            var file: AVAudioFile? = try AVAudioFile(forWriting: url, settings: format.settings)
            for buffer in buffers {
                try file?.write(from: buffer)
            }
            file = nil
        } catch {
            debugLog("hex write failed: \(error)")
            awaitingFinal = false
            updateMenuState()
            updateStatus("识别失败，未复制")
            cleanupHexFile()
            return
        }
        finishHexFileAndTranscribe(token: token)
    }

    private func beginRecognition(with recognizer: SFSpeechRecognizer) {
        cancelRecognitionResources()
        activeBackend = .apple
        let request = SFSpeechAudioBufferRecognitionRequest()
        request.shouldReportPartialResults = true
        request.taskHint = .dictation
        let hotwords = VoiceVocabulary.loadHotwords()
        if !hotwords.isEmpty {
            request.contextualStrings = hotwords
        }
        if preferOnDeviceRecognition && recognizer.supportsOnDeviceRecognition {
            request.requiresOnDeviceRecognition = true
        }
        recognitionRequest = request
        latestText = ""
        awaitingFinal = false

        recognitionTask = recognizer.recognitionTask(with: request) { [weak self] result, error in
            DispatchQueue.main.async {
                self?.handleRecognition(result: result, error: error)
            }
        }

        let inputNode = audioEngine.inputNode
        let format = inputNode.outputFormat(forBus: 0)
        guard format.sampleRate > 0, format.channelCount > 0 else {
            cancelRecognitionResources()
            updateStatus("默认输入设备不可用")
            return
        }
        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: format) { [weak self] buffer, _ in
            self?.recognitionRequest?.append(buffer)
        }
        audioEngine.prepare()
        do {
            try audioEngine.start()
        } catch {
            cancelRecognitionResources()
            updateStatus("录音启动失败")
            return
        }
        isRecording = true
        updateMenuState()
        updateStatus("录音中 \(hotKey.label)")
    }

    private func stopRecording() {
        guard isRecording else { return }
        isRecording = false
        awaitingFinal = true
        stopRequestedAt = Date()
        updateMenuState()
        updateStatus("识别中…")
        let token = UUID()
        finalTimeoutToken = token
        // Keep capturing for a short tail window so an immediate F8 press
        // after the last word still flushes the final audio buffers.
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { [weak self] in
            guard let self, self.finalTimeoutToken == token, self.awaitingFinal else { return }
            self.audioEngine.stop()
            self.audioEngine.inputNode.removeTap(onBus: 0)
            if self.activeBackend == .hex {
                self.writeHexBuffersAndTranscribe(token: token)
            } else {
                self.recognitionRequest?.endAudio()
            }
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 10.0) { [weak self] in
            guard let self, self.finalTimeoutToken == token, self.awaitingFinal else { return }
            if self.activeBackend == .hex {
                self.hexTranscriptionProcess?.terminate()
                self.hexTranscriptionProcess = nil
                self.hexBuffers = []
                self.hexBufferFormat = nil
                self.cleanupHexFile()
            }
            self.awaitingFinal = false
            self.updateMenuState()
            self.updateStatus("识别超时，未复制")
        }
    }

    private var finalTimeoutToken: UUID?

    private func cleanupHexFile() {
        if let url = hexAudioURL {
            try? FileManager.default.removeItem(at: url)
        }
        hexAudioURL = nil
    }

    private func finishHexFileAndTranscribe(token: UUID) {
        guard let url = hexAudioURL, let binary = resolveHexBinary() else {
            debugLog("hex finish: missing url or binary")
            awaitingFinal = false
            updateMenuState()
            updateStatus("识别失败，未复制")
            cleanupHexFile()
            return
        }
        let model = ProcessInfo.processInfo.environment["WORKBENCH_VOICE_HEX_MODEL"]?
            .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            func attempt() -> (Int32, String, String) {
                let process = Process()
                process.executableURL = URL(fileURLWithPath: binary)
                var args = ["transcribe", url.path, "--language", "zh"]
                if !model.isEmpty { args += ["--model", model] }
                process.arguments = args
                let outPipe = Pipe()
                let errPipe = Pipe()
                process.standardOutput = outPipe
                process.standardError = errPipe
                do {
                    try process.run()
                    let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
                    let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
                    process.waitUntilExit()
                    let text = String(data: outData, encoding: .utf8)?
                        .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                    let err = String(data: errData, encoding: .utf8) ?? ""
                    return (process.terminationStatus, text, err)
                } catch {
                    return (-1, "", "\(error)")
                }
            }
            var (status, text, errText) = attempt()
            if status != 0 || text.isEmpty {
                (status, text, errText) = attempt()
            }
            let fileSize = (try? FileManager.default.attributesOfItem(atPath: url.path)[.size] as? NSNumber)?.intValue ?? -1
            if status != 0 || text.isEmpty {
                self?.debugLog("hex transcribe failed status=\(status) size=\(fileSize) stderr=\(errText)")
            }
            DispatchQueue.main.async {
                guard let self, self.finalTimeoutToken == token, self.awaitingFinal else { return }
                self.hexTranscriptionProcess = nil
                self.cleanupHexFile()
                if status == 0, !text.isEmpty {
                    self.completeTranscript(text)
                } else {
                    self.awaitingFinal = false
                    self.updateMenuState()
                    self.updateStatus("识别失败，未复制")
                }
            }
        }
    }

    private func handleRecognition(result: SFSpeechRecognitionResult?, error: Error?) {
        if let result {
            let text = result.bestTranscription.formattedString
            if let normalized = TranscriptRules.normalize(text) {
                latestText = normalized
                if isRecording {
                    let preview = String(normalized.prefix(12))
                    updateStatus("录音 \(preview)")
                }
            }
            if result.isFinal {
                completeTranscript(latestText)
                return
            }
        }
        if error != nil && awaitingFinal {
            awaitingFinal = false
            updateMenuState()
            updateStatus("识别失败，未复制")
        }
    }

    private func completeTranscript(_ text: String) {
        guard awaitingFinal else { return }
        awaitingFinal = false
        finalTimeoutToken = nil
        recognitionTask = nil
        recognitionRequest = nil
        let bundleId = NSWorkspace.shared.frontmostApplication?.bundleIdentifier
        let outputRules = OutputRules.config(for: bundleId)
        var corrected = text
        if outputRules.techWords { corrected = TranscriptRules.applyTechWords(corrected) }
        if outputRules.dateNormalization { corrected = TranscriptRules.applyDateNormalization(corrected) }
        if outputRules.spokenPunctuation { corrected = TranscriptRules.applySpokenPunctuation(corrected) }
        corrected = TranscriptRules.applyReplacements(
            corrected,
            replacements: VoiceVocabulary.loadReplacements() + outputRules.replacements
        )
        guard let normalized = TranscriptRules.normalize(corrected) else {
            updateMenuState()
            updateStatus("结果为空，未复制")
            return
        }
        TranscriptHistory.append(normalized, app: bundleId)
        let backendTag = activeBackend == .hex ? "Hex" : "Apple"
        let elapsedSuffix = stopRequestedAt.map {
            String(format: " · 识别 %.1fs · %@", Date().timeIntervalSince($0), backendTag)
        } ?? " · \(backendTag)"
        stopRequestedAt = nil
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(normalized, forType: .string)
        let transcriptChangeCount = NSPasteboard.general.changeCount
        lastTranscript = normalized
        updateMenuState()
        if mode == .command {
            let bridged = VoiceBridge.publish(text: normalized)
            updateStatus((bridged ? "已发送·桥已收" : "已发送·桥未开") + elapsedSuffix)
            return
        }
        let pasted = autoPasteEnabled && postCommandV()
        if pasted {
            updateStatus("已粘贴" + elapsedSuffix)
            scheduleClipboardClear(expectedChangeCount: transcriptChangeCount)
        } else if autoPasteEnabled && !AXIsProcessTrusted() {
            updateStatus("已复制·需辅助功能权限" + elapsedSuffix)
        } else {
            updateStatus("已复制" + elapsedSuffix)
        }
    }

    private func scheduleClipboardClear(expectedChangeCount: Int) {
        guard clearClipboardAfterPaste else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.6) {
            let pasteboard = NSPasteboard.general
            if pasteboard.changeCount == expectedChangeCount {
                pasteboard.clearContents()
            }
        }
    }

    private func postCommandV() -> Bool {
        guard AXIsProcessTrusted() else {
            let options = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
            _ = AXIsProcessTrustedWithOptions(options)
            return false
        }
        let source = CGEventSource(stateID: .hidSystemState)
        guard let keyDown = CGEvent(keyboardEventSource: source, virtualKey: 9, keyDown: true),
              let keyUp = CGEvent(keyboardEventSource: source, virtualKey: 9, keyDown: false) else {
            return false
        }
        keyDown.flags = .maskCommand
        keyUp.flags = .maskCommand
        keyDown.post(tap: .cghidEventTap)
        keyUp.post(tap: .cghidEventTap)
        return true
    }

    private func cancelRecognitionResources() {
        audioEngine.stop()
        if audioEngine.inputNode.numberOfInputs > 0 {
            audioEngine.inputNode.removeTap(onBus: 0)
        }
        recognitionRequest?.endAudio()
        recognitionRequest = nil
        recognitionTask?.cancel()
        recognitionTask = nil
        hexTranscriptionProcess?.terminate()
        hexTranscriptionProcess = nil
        hexBuffers = []
        hexBufferFormat = nil
        cleanupHexFile()
    }

    private func cancelRecording(silent: Bool) {
        isRecording = false
        awaitingFinal = false
        finalTimeoutToken = nil
        stopRequestedAt = nil
        cancelRecognitionResources()
        latestText = ""
        updateMenuState()
        if !silent {
            updateStatus("已取消")
        }
    }
}

func runSelfTest() -> Int32 {
    guard HotKeyConfiguration.parse("ctrl+option+space") ==
            HotKeyConfiguration(keyCode: UInt32(kVK_Space),
                                modifiers: UInt32(controlKey | optionKey),
                                label: "⌃⌥Space"),
          HotKeyConfiguration.parse("f8") ==
            HotKeyConfiguration(keyCode: UInt32(kVK_F8), modifiers: 0, label: "F8") else {
        fputs("self-test failed: hotkey\n", stderr)
        return 1
    }
    guard TranscriptRules.applyReplacements("赫尔玛斯很好用", replacements: [("赫尔玛斯", "Hermass")]) == "Hermass很好用" else {
        fputs("self-test failed: replacements\n", stderr)
        return 1
    }
    guard VoiceVocabulary.maxEntries == 200 else {
        fputs("self-test failed: vocabulary limit\n", stderr)
        return 1
    }
    guard ProcessInfo.processInfo.environment["WORKBENCH_VOICE_ASR"] != "bogus" else {
        fputs("self-test failed: asr preference\n", stderr)
        return 1
    }
    guard TranscriptRules.applySpokenPunctuation("你好逗号世界换行再见") == "你好，世界\n再见" else {
        fputs("self-test failed: spoken punctuation\n", stderr)
        return 1
    }
    guard TranscriptRules.applyTechWords("打开 github 和 tiktok 看一下 api") == "打开 GitHub 和 TikTok 看一下 API" else {
        fputs("self-test failed: tech words\n", stderr)
        return 1
    }
    guard TranscriptRules.applyDateNormalization("会议定在2024年2月1日，另一场2024-3-5") == "会议定在2024-02-01，另一场2024-03-05" else {
        fputs("self-test failed: date normalization\n", stderr)
        return 1
    }
    let configPath = NSTemporaryDirectory() + "wb-output-rules-\(UUID().uuidString).json"
    let configJSON = #"{"default":{"spoken_punctuation":true,"replacements":[["错词","正确"]]},"apps":{"com.test.app":{"tech_words":true,"replacements":[["甲","乙"]]}}}"#
    try? configJSON.write(toFile: configPath, atomically: true, encoding: .utf8)
    let parsedConfig = OutputRules.config(for: "com.test.app", path: configPath)
    try? FileManager.default.removeItem(atPath: configPath)
    guard parsedConfig.spokenPunctuation, parsedConfig.techWords,
          parsedConfig.replacements.count == 2 else {
        fputs("self-test failed: output rules\n", stderr)
        return 1
    }
    guard TranscriptRules.normalize("  你好\n世界  ") == "你好\n世界",
          TranscriptRules.normalize("   ") == nil else {
        fputs("self-test failed: transcript normalization\n", stderr)
        return 1
    }
    guard let payload = VoiceBridge.publishPayload(text: "测试"),
          let object = try? JSONSerialization.jsonObject(with: payload) as? [String: Any],
          object["op"] as? String == "publish",
          object["text"] as? String == "测试" else {
        fputs("self-test failed: bridge payload\n", stderr)
        return 1
    }
    print("self-test: OK")
    return 0
}

let arguments = Array(CommandLine.arguments.dropFirst())
if arguments.contains("--help") {
    print("""
    Workbench Voice

    全局热键（默认单键 F8，可用 WORKBENCH_VOICE_HOTKEY 修改，例如 ctrl+option+space）开始/停止录音。
    最终转写只复制到剪贴板，不自动粘贴、不自动提交。
    设置 WORKBENCH_VOICE_SOCKET 可指向本地语音桥；默认 /tmp/wba-voice-<uid>/voice.sock。
    热词默认读取 ~/.config/workbench-voice/hotwords.txt，可用 WORKBENCH_VOICE_HOTWORDS 覆盖。
    默认「日常听写」模式：转写后自动粘贴到当前光标，设置 WORKBENCH_VOICE_AUTOPASTE=0 可关闭（仅复制）。
    菜单栏可切换「指挥命令」模式：只把草稿发给本地语音桥，不粘贴；适合 /workbench-action-voice:listen。
    可用 WORKBENCH_VOICE_MODE=dictation|command 指定启动模式。
    No auto-submit: 不会自动按回车提交。
    """)
    exit(0)
}
if arguments.contains("--self-test") {
    exit(runSelfTest())
}

let application = NSApplication.shared
let delegate = AppDelegate()
application.delegate = delegate
application.run()
