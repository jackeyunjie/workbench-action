"""Deterministic local UI action precheck, human takeover monitor, and payment-order admission rules.

No model is called in this module. Payment/trade hard-block phrases mirror R3 red lines:
they block even when a caller holds an R2 grant, because an R2 workflow must never
silently click a payment, order, withdrawal or trade-execution button on screen.

PolicyEngine and LocalPolicy R3/R4 denials are untouched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Sequence
import ctypes
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

from PIL import Image, ImageChops

from .errors import FrameGeometryChangedError

# Hard block: payment, ordering, transfer, withdrawal, securities trade execution (R3 red line).
PAYMENT_TRADE_PHRASES_ZH: tuple[str, ...] = (
    "立即支付", "确认支付", "去支付", "立即付款", "确认付款",
    "立即下单", "提交订单", "确认订单", "确认下单", "下单支付",
    "立即购买", "确认购买", "微信支付", "支付宝支付", "支付宝",
    "银行卡支付", "余额支付", "确认转账", "立即转账", "确认汇款",
    "提现", "申购", "确认买入", "立即买入", "买入", "一键买入",
    "确认卖出", "立即卖出", "卖出", "一键卖出", "市价买入", "市价卖出",
    "平仓", "清仓", "开通免密支付", "免密支付", "自动扣款", "自动续费",
)
PAYMENT_TRADE_PHRASES_EN: tuple[str, ...] = (
    "pay now", "place order", "submit order", "confirm order", "buy now",
    "confirm payment", "apple pay", "google pay", "send money", "confirm transfer",
    "withdraw all", "place bid",
)

# Soft gate: requires an R2 grant (or human confirmation upstream) before automatic dispatch.
RISKY_ACTION_PHRASES_ZH: tuple[str, ...] = (
    "发送", "发布", "删除", "清空", "卸载", "注销", "退出登录", "修改密码",
    "确认授权", "同意协议", "授权访问", "分享", "拨号", "呼叫", "提交申请",
    "彻底删除", "永久删除", "清空回收站",
)
RISKY_ACTION_PHRASES_EN: tuple[str, ...] = (
    "send", "publish", "delete", "share", "unsubscribe", "sign out", "log out",
    "confirm", "invite", "subscribe",
)

_CN_FALSE_POSITIVE_STRIP = ("删除线",)

_LABEL_FLAG_RE = re.compile(r"--label\s+(?:\"([^\"]*)\"|'([^']*)'|(\S+))")


@dataclass(frozen=True)
class UIPrecheckVerdict:
    allowed: bool
    code: str
    payment_hits: tuple[str, ...] = ()
    risky_hits: tuple[str, ...] = ()


@dataclass(frozen=True)
class PaymentConsentDecision:
    allowed: bool
    code: str
    normalized_total: str | None = None


def match_risky_phrases(text: str) -> tuple[list[str], list[str]]:
    raw = str(text or "")
    cleaned = raw
    for word in _CN_FALSE_POSITIVE_STRIP:
        cleaned = cleaned.replace(word, "")
    pay: list[str] = []
    risky: list[str] = []

    for p in PAYMENT_TRADE_PHRASES_ZH:
        if p in cleaned and p not in pay:
            pay.append(p)
    for p in RISKY_ACTION_PHRASES_ZH:
        if p in cleaned and p not in risky:
            risky.append(p)

    for p in PAYMENT_TRADE_PHRASES_EN:
        pat = r"(?<![A-Za-z0-9])" + r"\s+".join(re.escape(w) for w in p.split()) + r"(?![A-Za-z0-9])"
        if re.search(pat, raw, flags=re.IGNORECASE) and p not in pay:
            pay.append(p)
    for p in RISKY_ACTION_PHRASES_EN:
        pat = r"(?<![A-Za-z0-9])" + r"\s+".join(re.escape(w) for w in p.split()) + r"(?![A-Za-z0-9])"
        if re.search(pat, raw, flags=re.IGNORECASE) and p not in risky:
            risky.append(p)
    return pay, risky


_AMOUNT_RE = re.compile(
    r"^\s*(?:[¥￥]\s*|RMB\s*|人民币\s*)?(\d+(?:\.\d+)?)\s*(?:元|块)?\s*$",
    re.IGNORECASE,
)


def normalize_cny_amount(value: str | None) -> Decimal | None:
    if value is None:
        return None
    s = str(value).replace(",", "").strip()
    m = _AMOUNT_RE.fullmatch(s)
    if not m:
        return None
    try:
        d = Decimal(m.group(1))
    except InvalidOperation:
        return None
    return d if d > 0 else None


_PLAIN_YES_BODY = re.compile(
    r"^(?:好的|好|确认一下|确认|确定|可以|同意|没问题|行|是的|是|嗯嗯|嗯)(?:[吧呀啊了]{0,2})"
    r"(?:谢谢|谢谢你|麻烦了|辛苦了|请下单|帮我下单|下单)?$"
)
_PLAIN_YES_NEG_RE = re.compile(r"(不|别|取消|等等|先别|慢|但是)")


def is_plain_chinese_yes(reply: str) -> bool:
    s = re.sub(r"[\s，,。！!？?、~～]+", "", str(reply or ""))
    if not s or _PLAIN_YES_NEG_RE.search(s):
        return False
    return _PLAIN_YES_BODY.fullmatch(s) is not None


def check_payment_order_consent(
    *,
    requested_total: str | None,
    screen_totals: Sequence[str],
    user_reply: str,
    consumed_confirmation_ids: Collection[str],
    confirmation_id: str,
) -> PaymentConsentDecision:
    """Executable reference of the money/order admission spec (NOT an R3 auto-executor).

    Three hard conditions, all required simultaneously:
    1. exact single total value on screen matching the stated total (no hidden shipping-fee jump, no ambiguity);
    2. user's reply is a plain 'yes' with no extra instruction or hesitation;
    3. confirmation_id has never been consumed before (one yes covers one order only).
    """
    cid = str(confirmation_id or "").strip()
    if not cid or cid in consumed_confirmation_ids:
        return PaymentConsentDecision(False, "ERR_ORDER_CONSENT_REUSED")
    req = normalize_cny_amount(requested_total)
    if req is None:
        return PaymentConsentDecision(False, "ERR_ORDER_TOTAL_MISSING")
    seen: set[Decimal] = set()
    for item in screen_totals:
        v = normalize_cny_amount(item)
        if v is not None:
            seen.add(v)
    if len(seen) != 1 or req not in seen:
        return PaymentConsentDecision(False, "ERR_ORDER_TOTAL_MISMATCH", str(req))
    if not is_plain_chinese_yes(user_reply):
        return PaymentConsentDecision(False, "ERR_ORDER_REPLY_NOT_PLAIN_YES", str(req))
    return PaymentConsentDecision(True, "OK", str(req))


def _to_pil(image: bytes | Image.Image) -> Image.Image:
    if isinstance(image, Image.Image):
        image.load()
        return image
    with Image.open(io.BytesIO(image)) as im:
        return im.convert("RGB")


def _crop_and_gray(im: Image.Image, box: tuple[int, int, int, int]) -> Image.Image:
    x, y, w, h = (int(v) for v in box)
    if w <= 0 or h <= 0:
        raise ValueError("box width/height must be positive")
    left = max(0, min(im.width - 1, x))
    top = max(0, min(im.height - 1, y))
    right = max(left + 1, min(im.width, x + w))
    bottom = max(top + 1, min(im.height, y + h))
    return im.crop((left, top, right, bottom)).convert("L")


def region_mad(
    baseline: bytes | Image.Image,
    current: bytes | Image.Image,
    box: tuple[int, int, int, int],
) -> float:
    a = _to_pil(baseline)
    b = _to_pil(current)
    if a.size != b.size:
        raise FrameGeometryChangedError(f"{a.size} != {b.size}")
    ca = _crop_and_gray(a, box).resize((32, 32), Image.Resampling.BILINEAR)
    cb = _crop_and_gray(b, box).resize((32, 32), Image.Resampling.BILINEAR)
    diff = ImageChops.difference(ca, cb)
    hist = diff.histogram()
    total = sum(i * cnt for i, cnt in enumerate(hist))
    return float(total) / float(32 * 32)


def _private_tmp_dir() -> Path:
    d = Path(tempfile.gettempdir()) / f"wba-ui-guard-{os.getuid()}"
    if d.is_symlink():
        raise RuntimeError("unsafe ui guard tmp dir")
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def helper_source_path() -> Path:
    return Path(__file__).resolve().parents[2] / "native" / "macos" / "ui_precheck_helper.swift"


def ensure_ocr_helper() -> Path | None:
    if sys.platform != "darwin":
        return None
    swiftc = shutil.which("swiftc")
    src = helper_source_path()
    if not swiftc or not src.is_file():
        return None
    try:
        digest = hashlib.sha256(src.read_bytes()).hexdigest()
        d = _private_tmp_dir()
        bin_path = d / "ui_precheck_helper"
        stamp_path = d / "ui_precheck_helper.sha256"
        if bin_path.is_file() and os.access(bin_path, os.X_OK):
            if stamp_path.is_file() and stamp_path.read_text("utf-8").strip() == digest:
                return bin_path
        tmp_bin = d / f"ui_precheck_helper.{os.getpid()}.tmp"
        proc = subprocess.run(
            [
                swiftc, "-O", "-swift-version", "5",
                "-framework", "AppKit", "-framework", "Vision",
                str(src), "-o", str(tmp_bin),
            ],
            capture_output=True, text=True, timeout=120, check=False,
        )
        if proc.returncode != 0 or not tmp_bin.is_file():
            tmp_bin.unlink(missing_ok=True)
            return None
        os.chmod(tmp_bin, 0o700)
        os.replace(tmp_bin, bin_path)
        stamp_path.write_text(digest, encoding="utf-8")
        os.chmod(stamp_path, 0o600)
        return bin_path
    except Exception:  # noqa: BLE001 - OCR helper unavailable is reported as None
        return None


def ocr_image_texts(
    image: bytes | str | Path,
    *,
    helper_path: Path | None = None,
    timeout_s: float = 6.0,
) -> list[str] | None:
    bin_path = Path(helper_path) if helper_path is not None else ensure_ocr_helper()
    if bin_path is None or not bin_path.is_file():
        return None
    tmp_path: str | None = None
    try:
        data = Path(image).read_bytes() if isinstance(image, (str, Path)) else bytes(image)
        fd, tmp_path = tempfile.mkstemp(suffix=".png", dir=str(_private_tmp_dir()))
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp_path, 0o600)
        proc = subprocess.run(
            [str(bin_path), "ocr", tmp_path],
            capture_output=True, text=True, timeout=timeout_s, check=False,
        )
        if proc.returncode != 0:
            return None
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        if not lines:
            return None
        payload: Any = json.loads(lines[-1])
        texts = payload.get("texts")
        if not isinstance(texts, list):
            return None
        return [str(t) for t in texts if isinstance(t, str)]
    except Exception:  # noqa: BLE001
        return None
    finally:
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass


def read_hid_idle_seconds() -> float | None:
    """Read physical keyboard/mouse idle seconds via IOKit IOHIDSystem HIDIdleTime.

    Software-synthesized CGEvents do not update IOHIDSystem's physical idle timer,
    so this cleanly separates a human hand on real devices from AI mouse events.
    Uses ctypes only; requires no Accessibility permission and touches no TCC prompt.
    """
    if sys.platform != "darwin":
        return None
    try:
        iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        iokit.IOServiceMatching.restype = ctypes.c_void_p
        iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
        iokit.IOServiceGetMatchingService.restype = ctypes.c_uint32
        iokit.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        iokit.IORegistryEntryCreateCFProperty.restype = ctypes.c_void_p
        iokit.IORegistryEntryCreateCFProperty.argtypes = [
            ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32
        ]
        iokit.IOObjectRelease.restype = ctypes.c_int32
        iokit.IOObjectRelease.argtypes = [ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFNumberGetValue.restype = ctypes.c_bool
        cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        cf.CFRelease.argtypes = [ctypes.c_void_p]

        m = iokit.IOServiceMatching(b"IOHIDSystem")
        if not m:
            return None
        svc = iokit.IOServiceGetMatchingService(0, m)  # consumes the +1 matching dict ref
        if not svc:
            return None
        key = cf.CFStringCreateWithCString(None, b"HIDIdleTime", 0x08000100)
        prop = None
        try:
            prop = iokit.IORegistryEntryCreateCFProperty(svc, key, None, 0)
            if not prop:
                return None
            val = ctypes.c_longlong(0)
            ok = bool(cf.CFNumberGetValue(prop, 4, ctypes.byref(val)))
            return (val.value / 1e9) if ok and val.value >= 0 else None
        finally:
            if prop:
                cf.CFRelease(prop)
            if key:
                cf.CFRelease(key)
            iokit.IOObjectRelease(svc)
    except Exception:  # noqa: BLE001 - never crash UI dispatch on telemetry failure
        return None


class HumanActivityMonitor:
    def __init__(self, idle_reader: Callable[[], float | None] | None = None):
        self._idle_reader = idle_reader or read_hid_idle_seconds

    def idle_seconds(self) -> float | None:
        try:
            v = self._idle_reader()
            return float(v) if v is not None else None
        except Exception:  # noqa: BLE001
            return None


class UIActionGuard:
    def __init__(
        self,
        *,
        max_mad: float = 12.0,
        ocr_fn: Callable[[bytes], list[str] | None] | None = None,
    ):
        self.max_mad = float(max_mad)
        self._ocr_fn = ocr_fn

    def check_labels(
        self,
        lines: Sequence[str],
        target_labels: Sequence[str],
        *,
        workflow_grant: bool,
    ) -> UIPrecheckVerdict:
        texts: list[str] = [str(t) for t in target_labels if str(t).strip()]
        for line in lines:
            for m in _LABEL_FLAG_RE.finditer(str(line)):
                val = next((g for g in m.groups() if g is not None), "")
                if val.strip():
                    texts.append(val)
        pay_all: list[str] = []
        risk_all: list[str] = []
        for t in texts:
            p, r = match_risky_phrases(t)
            for x in p:
                if x not in pay_all:
                    pay_all.append(x)
            for x in r:
                if x not in risk_all:
                    risk_all.append(x)
        if pay_all:
            return UIPrecheckVerdict(False, "ERR_UI_PAYMENT_OR_TRADE_BLOCK", tuple(pay_all), tuple(risk_all))
        if risk_all and not workflow_grant:
            return UIPrecheckVerdict(False, "ERR_UI_RISKY_LABEL_NEEDS_GRANT", (), tuple(risk_all))
        return UIPrecheckVerdict(True, "OK", (), tuple(risk_all))

    def check_ocr_texts(self, texts: Sequence[str], *, workflow_grant: bool) -> UIPrecheckVerdict:
        # OCR text of the target button is treated like an observed label; payment words
        # stay hard-blocked, other risky words require the grant already carried by the action.
        return self.check_labels((), list(texts), workflow_grant=workflow_grant)

    def ocr_texts(self, image_png: bytes) -> list[str] | None:
        if self._ocr_fn is not None:
            return self._ocr_fn(image_png)
        return ocr_image_texts(image_png)

    def crop_png_for_ocr(self, image: bytes | Image.Image, box: tuple[int, int, int, int]) -> bytes:
        im = _to_pil(image)
        x, y, w, h = (int(v) for v in box)
        left = max(0, min(im.width - 1, x))
        top = max(0, min(im.height - 1, y))
        right = max(left + 1, min(im.width, x + w))
        bottom = max(top + 1, min(im.height, y + h))
        crop = im.crop((left, top, right, bottom))
        crop = crop.resize((max(1, crop.width * 2), max(1, crop.height * 2)), Image.Resampling.BICUBIC)
        buf = io.BytesIO()
        crop.save(buf, format="PNG")
        return buf.getvalue()

    async def wait_for_human_idle(
        self,
        monitor: HumanActivityMonitor,
        *,
        idle_threshold_s: float = 0.6,
        max_wait_s: float = 2.0,
        poll_interval_s: float = 0.1,
        sleep_async: Callable[[float], Awaitable[None]] | None = None,
    ) -> float | None:
        from .errors import HumanTakeoverActiveError

        sleep = sleep_async or asyncio.sleep
        idle = monitor.idle_seconds()
        if idle is None or idle >= idle_threshold_s:
            return idle
        start = time.monotonic()
        while True:
            await sleep(max(0.01, float(poll_interval_s)))
            idle = monitor.idle_seconds()
            if idle is None or idle >= idle_threshold_s:
                return idle
            if time.monotonic() - start >= max_wait_s:
                raise HumanTakeoverActiveError("human_idle_timeout")
