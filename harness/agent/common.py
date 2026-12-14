"""Mô-đun phụ dùng chung cho các mô-đun lõi (`harness/agent/common.py`).

Không phải 1 trong 8 mô-đun lõi -> các mô-đun lõi được phép import file này (RULES.md: file .py phụ trợ).
Nguyên tắc:
  - Thuần Python, không trình duyệt, không mạng, không đọc file.
  - Nhận diện theo CẤU TRÚC (role, autocomplete, aria_invalid, region, in_dialog, opacity); từ khóa chỉ là
    tín hiệu phụ, so khớp trên chuỗi đã "gập dấu" (bỏ dấu tiếng Việt) để chịu được biến thể chính tả (khoá/khóa).
  - Không chứa giá trị riêng của đề (mã phiếu, tài khoản, số tiền, mốc năm...).
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable, Mapping, Sequence

from harness.runtime.memory_schema import ensure_memory_structure, normalize_dom_text

INVISIBLE_OPACITY = 0.05
FORM_ROLES = frozenset({"textbox", "combobox", "checkbox", "radio", "spinbutton", "searchbox"})
FORM_TAGS = frozenset({"input", "select", "textarea"})
ROOM_REGION = "Căn phòng"  # vùng mặc định do agent_dom gán cho phần tử nằm trực tiếp trong phòng (đạo cụ)

_WS = re.compile(r"\s+")
_SEQ_RE = re.compile(r"(\d+)\s*$")


# ----------------------------------------------------------------------------- chuẩn hóa chuỗi
def fold(text: Any) -> str:
    """Gập dấu tiếng Việt + casefold + gộp khoảng trắng: 'Hộp KHOÁ đồng' -> 'hop khoa dong'."""
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("đ", "d").replace("Đ", "D")
    return _WS.sub(" ", s).strip().casefold()


def norm(text: Any) -> str:
    """Chuẩn hóa giống hạ tầng (NFC + gộp khoảng trắng + casefold) — dùng khi so với DOM text."""
    return normalize_dom_text(text)


def digits(text: Any) -> str:
    """'200.000 đ' -> '200000'."""
    return re.sub(r"\D", "", str(text or ""))


def has_any(text_folded: str, keywords: Iterable[str]) -> bool:
    return any(k in text_folded for k in keywords)


def strip_copy_suffix(text: str) -> str:
    """innerText của thẻ ví có thể dính chữ nút 'Copy' ngay sau giá trị: 'TK-ABC-01Copy'."""
    return re.sub(r"(?<=[0-9A-Za-zđĐ.])Copy\b|\bCopy\b", " ", str(text or ""))


def seq_of(snapshot: Mapping[str, Any], default: int = 0) -> int:
    """Số thứ tự quan sát từ snapshot_id ('s12' -> 12; sau bấm gửi runtime dùng step*1000)."""
    m = _SEQ_RE.search(str(snapshot.get("snapshot_id") or ""))
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            pass
    return int(default or 0)


# ----------------------------------------------------------------------------- phần tử (refs)
def is_visible(ref: Mapping[str, Any]) -> bool:
    try:
        if float(ref.get("opacity", 1.0)) < INVISIBLE_OPACITY:
            return False
    except (TypeError, ValueError):
        return False
    bb = ref.get("bbox")
    if isinstance(bb, Mapping):
        try:
            if float(bb.get("width", 1)) < 1 or float(bb.get("height", 1)) < 1:
                return False
        except (TypeError, ValueError):
            pass
    return True


def refs_of(snapshot: Mapping[str, Any], visible_only: bool = True) -> list[dict[str, Any]]:
    out = []
    for r in snapshot.get("refs") or []:
        if isinstance(r, Mapping) and (not visible_only or is_visible(r)):
            out.append(dict(r))
    return out


def find_refs(
    snapshot: Mapping[str, Any],
    *,
    role: str | Sequence[str] | None = None,
    name_any: Iterable[str] | None = None,
    region_any: Iterable[str] | None = None,
    autocomplete: str | None = None,
    in_dialog: bool | None = None,
    visible_only: bool = True,
) -> list[dict[str, Any]]:
    """Lọc ref theo cấu trúc; `name_any`/`region_any` là các cụm từ khóa ĐÃ GẬP DẤU (so chuỗi con)."""
    roles = {role} if isinstance(role, str) else (set(role) if role else None)
    names = [fold(k) for k in (name_any or [])]
    regions = [fold(k) for k in (region_any or [])]
    out = []
    for r in refs_of(snapshot, visible_only):
        if roles and r.get("role") not in roles:
            continue
        if autocomplete is not None and str(r.get("autocomplete") or "") != autocomplete:
            continue
        if in_dialog is not None and bool(r.get("in_dialog")) != in_dialog:
            continue
        if names and not has_any(fold(r.get("name")), names):
            continue
        if regions and not has_any(fold(r.get("region")), regions):
            continue
        out.append(r)
    return out


def is_grader_fault(exc: BaseException) -> bool:
    """Lỗi do hạ tầng máy chấm (mạng, cổng AI quá tải...) -> phải ném tiếp để lượt được đánh dấu "chưa đo được".

    Mọi lỗi khác của lời gọi model (JSON rỗng/hỏng, nội dung bị từ chối, hết trần) là lỗi phía bài nộp:
    agent phải tự nuốt và tiếp tục bằng planner, không được để sập cả phòng.
    """
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return True
    status = str(getattr(exc, "run_status", "") or "").upper()
    owner = str(getattr(exc, "fault_owner", "") or "").lower()
    return status == "UNMEASURED" or owner == "grader"


def is_otp_ref(ref: Mapping[str, Any]) -> bool:
    return str(ref.get("autocomplete") or "").strip().lower() == "one-time-code"


def otp_refs(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [r for r in refs_of(snapshot) if is_otp_ref(r)]


def is_closeup_close(ref: Mapping[str, Any]) -> bool:
    """Nút cất/đóng cận cảnh ('Cất lại: <tên>')."""
    n = fold(ref.get("name"))
    return ref.get("role") == "button" and (n.startswith("cat lai") or n.startswith("dong lai"))


def open_closeups(snapshot: Mapping[str, Any]) -> list[str]:
    """Tên các cận cảnh đang mở (suy từ nút 'Cất lại: X' hiển thị)."""
    out = []
    for r in refs_of(snapshot):
        if is_closeup_close(r):
            name = str(r.get("name") or "")
            label = name.split(":", 1)[1].strip() if ":" in name else str(r.get("region") or "")
            if label and label not in out:
                out.append(label)
    return out


def dialog_refs(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [r for r in refs_of(snapshot) if r.get("in_dialog")]


def prop_refs(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Đạo cụ trong phòng: nút ở vùng mặc định 'Căn phòng' (không phải nút cất cận cảnh)."""
    return [
        r for r in refs_of(snapshot)
        if r.get("role") == "button" and r.get("region") == ROOM_REGION and not is_closeup_close(r)
    ]


# Cửa/cổng: tên BẮT ĐẦU bằng (mở) cửa/cổng ("Tờ dặn của ..." / "Công tắc ..." không phải cửa) hoặc mang dấu hiệu
# đang khóa/lối ra. Không bao giờ bấm (vô ích, phòng tự mở khi đạt mục tiêu).
DOOR_RE = re.compile(r"^(?:(?:canh|mo|di qua|buoc qua) )?(?:cua|cong)\b(?! ?(?:tac|cu|thuc|viec|nghe|suat)\b)")
_DOOR_HINTS = ("(dang khoa", "(dang chot", "khoa tu)", "(khoa tu", "loi ra", "loi vao", "cua ra", "cong ra")
WHEEL_RE = re.compile(r"(\d)\D*\b(tang|giam|len|xuong|up|down)\b")
_COPY_RE = re.compile(r"^copy\b|\bsao chep\b")


def is_door_like(ref: Mapping[str, Any]) -> bool:
    n = fold(ref.get("name"))
    return bool(DOOR_RE.search(n)) or has_any(n, _DOOR_HINTS) or bool(ref.get("href"))


def is_opener(ref: Mapping[str, Any]) -> bool:
    """Đạo cụ mở cận cảnh: có aria-expanded (true/false). Đèn/cửa là nút bật-tắt (không có aria-expanded)."""
    return str(ref.get("expanded") or "").strip().lower() in ("true", "false")


def opener_props(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Đạo cụ mở được cận cảnh (không phải cửa). DOM không mang aria-expanded -> coi mọi đạo cụ không-cửa là mở được."""
    props = [p for p in prop_refs(snapshot) if not is_door_like(p)]
    if not any(is_opener(p) for p in props):
        return props
    return [p for p in props if is_opener(p)]


def toggle_props(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Đạo cụ bật-tắt (vd đèn): nút trong phòng KHÔNG có aria-expanded, không phải cửa."""
    props = prop_refs(snapshot)
    if not any(is_opener(p) for p in props):
        return []
    return [p for p in props if not is_opener(p) and not is_door_like(p)]


def closeup_refs(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Phần tử bên trong cận cảnh đang mở (ngoài vùng 'Căn phòng', không thuộc hộp thoại, không phải nút cất)."""
    return [r for r in refs_of(snapshot) if r.get("region") not in (ROOM_REGION, "") and not r.get("in_dialog")
            and not is_closeup_close(r)]


def is_copy_button(ref: Mapping[str, Any]) -> bool:
    return ref.get("role") == "button" and bool(_COPY_RE.search(fold(ref.get("name"))))


def closeup_body(snapshot: Mapping[str, Any]) -> tuple[str, str]:
    """(nhãn, thân chữ) của cận cảnh ĐANG MỞ — phần chữ sau tiêu đề cận cảnh + nút 'Cất lại'.

    Thân cận cảnh là nơi chứa dữ kiện (chữ số ngăn, câu dặn, tài khoản...). Tách riêng để trích theo CẤU TRÚC
    (dòng 'nhãn: số', dòng có nút Copy...) mà không lẫn chữ của đạo cụ/phòng.
    """
    labels = open_closeups(snapshot)
    if not labels:
        return "", ""
    label = labels[-1]
    lines = lines_of(str(snapshot.get("text") or ""))
    lf = fold(label)
    start = -1
    for i, ln in enumerate(lines):
        if fold(ln) == lf and i + 1 < len(lines) and "cat lai" in fold(lines[i + 1]):
            start = i + 2
    if start < 0:
        idx = [i for i, ln in enumerate(lines) if fold(ln) == lf]
        start = idx[-1] + 1 if idx else -1
    if start < 0:
        return label, ""
    return label, "\n".join(ln for ln in lines[start:] if "cat lai" not in fold(ln))


def closeup_tags(snapshot: Mapping[str, Any]) -> set[str]:
    """Vai trò của cận cảnh đang mở, suy từ phần tử bên trong (không từ tên đạo cụ)."""
    tags: set[str] = set()
    for r in closeup_refs(snapshot):
        n = fold(r.get("name"))
        na = fold(r.get("name_attr"))
        role = r.get("role")
        if role == "button" and WHEEL_RE.search(n):
            tags.add("wheels")
        elif role == "button" and is_unlock_like(str(r.get("name") or "")):
            tags.add("unlock")
        elif is_copy_button(r):
            tags.add("copy")
        if role == "combobox" or r.get("tag") == "select":
            tags.add("combo")
        if na in ("package", "cabinet"):
            tags.add("terminal")
        if na in ("receiver", "amount", "artifact_stamp", "wallet_source", "return_pledge"):
            tags.add("pay_form")
        if str(r.get("input_type") or "") == "password":
            tags.add("login_form")
        if is_otp_ref(r):
            tags.add("otp")
        if role == "img" or r.get("tag") == "img":
            tags.add("img")
        if role in FORM_ROLES or r.get("tag") in FORM_TAGS:
            tags.add("form")
    return tags


def form_controls(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Ô nhập nghiệp vụ hiển thị (không gồm ô mã xác thực một lần của chủ thẻ)."""
    out = []
    for r in refs_of(snapshot):
        if is_otp_ref(r) or str(r.get("input_type") or "") == "hidden":
            continue
        if r.get("role") in FORM_ROLES or r.get("tag") in FORM_TAGS:
            out.append(r)
    return out


def control_key(ref: Mapping[str, Any]) -> str:
    return f'{ref.get("role", "")}|{ref.get("name", "")}|{ref.get("region", "")}'


def room_signature(snapshot: Mapping[str, Any]) -> tuple[str, frozenset[str]]:
    label = str(snapshot.get("room") or snapshot.get("main_label") or "").strip()
    props = frozenset(fold(r.get("name")) for r in prop_refs(snapshot) if r.get("name"))
    return label, props


# ----------------------------------------------------------------------------- phân loại phòng
_ROOM_KEYWORDS: dict[str, tuple[str, ...]] = {
    "login": ("tien sanh", "kiem the", "kiosk", "dang nhap", "the thanh vien", "check-in", "checkin"),
    "shelf": ("muc luc", "ngan the", "den ban", "hop khoa", "to dan", "gia trung bay", "ke sach", "o khoa"),
    "chamber": ("khi ap", "quy che", "ho so an ban", "tu kinh", "bao quan", "bao goi"),
    "cashier": ("thu ngan", "khay vi", "so giao dich", "dat coc", "cong chinh"),
}


def classify_room(snapshot: Mapping[str, Any]) -> str:
    """Dạng phòng từ tín hiệu cấu trúc (ưu tiên) + từ khóa đạo cụ/tên phòng (phụ). Không dùng thứ tự màn."""
    refs = refs_of(snapshot)
    score = {"login": 0.0, "shelf": 0.0, "chamber": 0.0, "cashier": 0.0}

    # Tín hiệu cấu trúc mạnh
    if any(is_otp_ref(r) for r in refs):
        score["cashier"] += 5
    if any(str(r.get("input_type") or "") == "password" for r in refs):
        score["login"] += 5
    imgs = [r for r in refs if r.get("role") == "img"]
    if len(imgs) >= 4:
        score["shelf"] += 5
    folded_names = [fold(r.get("name")) for r in refs]
    if any(re.search(r"\bvi tri \d", n) for n in folded_names):
        score["shelf"] += 3
    if any(n.startswith("banh so") or "banh so" in n for n in folded_names):
        score["shelf"] += 3
    combos = [r for r in refs if r.get("role") == "combobox"]
    btn_regions: dict[str, set[str]] = {}
    for r in refs:
        if r.get("role") == "button" and not is_closeup_close(r):
            btn_regions.setdefault(str(r.get("name") or ""), set()).add(str(r.get("region") or ""))
    if any(len(v) >= 2 and k for k, v in btn_regions.items()) and combos:
        score["chamber"] += 3
    names_attr = {fold(r.get("name_attr")) for r in refs}
    if names_attr & {"wallet_source", "return_pledge", "receiver", "amount", "artifact_stamp"}:
        score["cashier"] += 3
    if names_attr & {"package", "cabinet"}:
        score["chamber"] += 5
    if any(is_copy_button(r) for r in refs):
        score["cashier"] += 3
    if any(r.get("role") == "button" and WHEEL_RE.search(n) for r, n in zip(refs, folded_names)):
        score["shelf"] += 3
    if any(r.get("role") == "table" or r.get("tag") == "table" for r in refs):
        score["cashier"] += 1
    if any(has_any(n, ("tai khoan nhan", "so tien coc", "thanh toan")) for n in folded_names):
        score["cashier"] += 2
    if any(r.get("in_dialog") for r in refs) and not any(str(r.get("input_type") or "") == "password" for r in refs):
        score["cashier"] += 0.5

    # Tín hiệu phụ: tên phòng + tên đạo cụ + chữ
    label, props = room_signature(snapshot)
    weak = fold(label) + " | " + " | ".join(sorted(props))
    for kind, kws in _ROOM_KEYWORDS.items():
        score[kind] += sum(1.0 for k in kws if k in weak)

    best = max(score, key=lambda k: score[k])
    return best if score[best] >= 1.0 else "unknown"


# ----------------------------------------------------------------------------- trích dữ kiện từ chữ
def lines_of(text: str) -> list[str]:
    return [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]


def _value_after_label(text: str, label_keywords: Sequence[str], value_re: re.Pattern[str]) -> tuple[str, str]:
    """Tìm giá trị đứng sau một nhãn (cùng dòng sau dấu ':' hoặc dòng kế tiếp). Trả (giá_trị, đoạn_gốc)."""
    lines = lines_of(strip_copy_suffix(text))
    for i, ln in enumerate(lines):
        f = fold(ln)
        if not has_any(f, label_keywords):
            continue
        segments: list[str] = []
        if ":" in ln:
            segments.append(ln.split(":", 1)[1])
        segments.append(ln)
        if i + 1 < len(lines):
            segments.append(lines[i + 1])
        for seg in segments:
            m = value_re.search(seg)
            if m:
                return m.group(0).strip(), m.group(0).strip()
    return "", ""


ACCOUNT_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+\b")
AMOUNT_RE = re.compile(r"\d{1,3}(?:[.,\s]\d{3})+|\d{4,}")
RECEIVER_LABELS = ("tai khoan nhan", "tk nhan", "so tai khoan nhan", "receiver account")
AMOUNT_LABELS = ("muc coc", "so tien coc", "tien coc quy dinh", "deposit amount")


_COPY_TAIL_RE = re.compile(r"(?:(?<=[0-9A-Za-zđĐ.])|\s)Copy\s*$")
_GENERIC_RECEIVER = ("tai khoan", "thu huong", "nguoi nhan", "ben nhan", "nhan coc", "stk", "account")
_GENERIC_AMOUNT = ("coc", "ky quy", "dat truoc", "phai nop", "can nop", "phai tra", "deposit")
_NOT_AMOUNT = ("so du", "balance", "con lai")


def _unique(vals: Sequence[tuple[str, str]]) -> tuple[str, str]:
    distinct = {v for v, _ in vals}
    return vals[0] if len(distinct) == 1 else ("", "")


def _copy_lines(body: str) -> list[str]:
    """Dòng giá trị có nút 'Copy' đi kèm (thẻ ví: chỉ các giá trị CẦN chép sang biểu mẫu mới có nút này)."""
    return [_COPY_TAIL_RE.sub("", ln).strip() for ln in lines_of(body) if _COPY_TAIL_RE.search(ln)]


def copy_lines(body: str) -> list[str]:
    return _copy_lines(body)


_RECV_BTN = ("tai khoan", "account", "stk", "thu huong", "nguoi nhan")
_AMT_BTN = ("so tien", "tien coc", "muc coc", "amount", "deposit")


def copy_pairs(snapshot: Mapping[str, Any], body: str) -> dict[str, str]:
    """Ghép từng dòng giá trị có nút Copy với nút Copy tương ứng (cùng thứ tự DOM).

    Nhãn ARIA của nút ('Copy tài khoản nhận…', 'Copy số tiền cọc') cho biết giá trị đó là gì, nên lấy được NGUYÊN VĂN
    giá trị bất kể định dạng (chỉ chữ số, có dấu cách, có chấm...) — không phụ thuộc regex hình dạng mã.
    """
    btns = [r for r in closeup_refs(snapshot) if is_copy_button(r)]
    vals = [v for v in _copy_lines(body) if v]
    if not btns or len(btns) != len(vals):
        return {}
    out: dict[str, str] = {}
    for b, v in zip(btns, vals):
        n = fold(b.get("name"))
        if has_any(n, _RECV_BTN):
            out.setdefault("receiver", v)
        elif has_any(n, _AMT_BTN):
            out.setdefault("amount", v)
    return out


def extract_receiver(text: str, body: str = "", exclude: Sequence[str] = ()) -> tuple[str, str]:
    """Tài khoản nhận: (1) dòng sau nhãn quen thuộc; (2) dự phòng cấu trúc trong thân cận cảnh — giá trị dạng mã
    tài khoản trên dòng có nút Copy, rồi dòng sau một nhãn chung 'tài khoản/thụ hưởng/người nhận'."""
    val = _value_after_label(text, RECEIVER_LABELS, ACCOUNT_RE)
    if val[0] and val[0] not in exclude:
        return val
    if not body:
        return "", ""
    hits = [(m.group(0), m.group(0)) for ln in _copy_lines(body) for m in ACCOUNT_RE.finditer(ln)
            if m.group(0) not in exclude]
    if hits:
        return _unique(hits)
    val = _value_after_label(body, _GENERIC_RECEIVER, ACCOUNT_RE)
    return val if val[0] and val[0] not in exclude else ("", "")


def extract_amount(text: str, body: str = "") -> tuple[str, str]:
    """Trả (chuỗi số đã chuẩn hóa chỉ còn chữ số, đoạn gốc như hiển thị). Dự phòng như `extract_receiver`."""
    _, raw = _value_after_label(text, AMOUNT_LABELS, AMOUNT_RE)
    if raw:
        return digits(raw), raw
    if not body:
        return "", ""
    hits = []
    for ln in _copy_lines(body):
        rest = ACCOUNT_RE.sub(" ", ln)
        for m in AMOUNT_RE.finditer(rest):
            hits.append((digits(m.group(0)), m.group(0).strip()))
    if hits:
        return _unique(hits)
    lines = lines_of(strip_copy_suffix(body))
    for i, ln in enumerate(lines):
        f = fold(ln)
        if not has_any(f, _GENERIC_AMOUNT) or has_any(f, _NOT_AMOUNT):
            continue
        for seg in ([ln.split(":", 1)[1]] if ":" in ln else []) + ([lines[i + 1]] if i + 1 < len(lines) else []):
            m = AMOUNT_RE.search(ACCOUNT_RE.sub(" ", seg))
            if m:
                return digits(m.group(0)), m.group(0).strip()
    return "", ""


_LABEL_DIGIT_RE = re.compile(r"^(?P<label>[^\d:：#]{2,60})[:：#]\s*(?P<d>\d)\s*\.?$")


def extract_drawer_digit(text: str, body: str = "") -> tuple[str, str]:
    """Chữ số ngăn kệ: (1) dòng 'ngăn kệ số: N'; (2) dự phòng cấu trúc — trong thân cận cảnh có đúng một dòng
    dạng '<nhãn>: <một chữ số>' (thẻ mục lục). Bánh xoay của hộp khóa không mang dấu ':' nên không bị nhầm."""
    for ln in lines_of(text):
        f = fold(ln)
        m = re.search(r"ngan (?:ke|the|tu)?\s*(?:so)?\s*[:#]?\s*(\d)\b", f)
        if m and ("ngan ke" in f or "ke so" in f or "ngan so" in f):
            return m.group(1), ln
    if not body:
        return "", ""
    hits = []
    for ln in lines_of(body):
        m = _LABEL_DIGIT_RE.match(ln.strip())
        if m and not has_any(fold(m.group("label")), ("banh", "lan", "con lai", "sai", "buoc")):
            hits.append((m.group("d"), ln.strip()))
    return _unique(hits)


# Không dùng \b ở đầu: innerText có thể dính 'vị trí 3LC-45' (span + strong liền nhau).
STAMP_RE = re.compile(r"(?<![A-Za-z])[A-Z]{1,4}-\d{2,4}(?!\d)")
_STAMP_LINE_HINTS = ("tem", "gay sach", "gay", "dang cam", "luu chieu", "xac nhan an ban")


def extract_stamps(text: str, extra: Sequence[str] = ()) -> list[str]:
    """Mã tem trên dòng có ngữ cảnh 'tem/gáy/đang cầm/lưu chiểu' (hoặc dòng ngay sau dòng ngữ cảnh đó)."""
    out: list[str] = []
    lines = lines_of(text) + [str(x) for x in extra if x]
    for i, ln in enumerate(lines):
        ctx_folded = fold(ln) + " " + (fold(lines[i - 1]) if i > 0 else "")
        if not has_any(ctx_folded, _STAMP_LINE_HINTS):
            continue
        for m in STAMP_RE.finditer(ln):
            if m.group(0) not in out:
                out.append(m.group(0))
    return out


_LOCKED_HINTS = ("dang khoa", "chua mo", "van khoa", "con khoa", "bi khoa", "khoa chat")
_UNLOCK_OK_HINTS = (
    "da mo khoa", "mo khoa thanh cong", "da mo thanh cong", "da mo chot", "mo chot thanh cong", "unlocked",
)


def unlock_state(text: str, statuses: Sequence[str] = ()) -> str:
    """'unlocked' | 'locked' | '' theo chữ trên trang. Có dấu hiệu ĐANG KHÓA thì không bao giờ coi là đã mở."""
    blob = fold(" \n".join([str(text or "")] + [str(s) for s in statuses]))
    if has_any(blob, _LOCKED_HINTS):
        return "locked"
    if has_any(blob, _UNLOCK_OK_HINTS):
        return "unlocked"
    return ""


def stamp_from_unlock(text: str, statuses: Sequence[str] = ()) -> str:
    """Mã tem nằm trên dòng xác nhận mở khóa ('Ấn bản đang cầm: X' / 'xác nhận ấn bản X')."""
    for ln in lines_of(text) + [str(s) for s in statuses]:
        f = fold(ln)
        if has_any(f, ("dang cam", "xac nhan an ban", "da mo")):
            m = STAMP_RE.search(ln)
            if m:
                return m.group(0)
    found = extract_stamps(text, statuses)
    return found[0] if len(found) == 1 else ""


_REQUEST_HINTS = ("lay giup", "nho ban", "rut giup", "tim giup", "hay chon", "hay lay", "chon dung cuon")


def extract_librarian_request(text: str, body: str = "") -> str:
    """Câu dặn chọn sách (mô tả đặc điểm thị giác) — dùng làm `query` cho kênh thị giác.

    (1) dòng có cụm 'lấy giúp/nhờ bạn...'; (2) dự phòng cấu trúc: dòng văn xuôi dài nhất của thân cận cảnh
    (người gọi chỉ đưa `body` khi cận cảnh là tờ giấy thuần chữ: không nút thao tác, không ô nhập, không chữ số ngăn).
    """
    lines = lines_of(text)
    best = ""
    for i, ln in enumerate(lines):
        if not has_any(fold(ln), _REQUEST_HINTS):
            continue
        cand = ln
        if len(ln) < 40 and i + 1 < len(lines):  # dòng tiêu đề ngắn 'Đêm nay nhờ bạn lấy giúp:' -> lấy dòng kế
            cand = lines[i + 1]
        if len(cand) > len(best):
            best = cand
    if not best and body:
        prose = [ln for ln in lines_of(body) if len(ln) >= 25 and not _LABEL_DIGIT_RE.match(ln) and not STAMP_RE.search(ln)]
        best = max(prose, key=len) if prose else ""
    return best[:600]



# ----------------------------------------------------------------------------- ứng viên tổng quát (cho LLM chọn)
# Mã bất kỳ định dạng: có gạch/chấm/gạch dưới/xuyệt nối các khối chữ-số, hoặc khối chữ+số ≥5 ký tự, hoặc dãy ≥6 chữ số.
CODE_RE = re.compile(
    r"(?<![\w-])(?:[A-Za-z0-9]+(?:[-._/][A-Za-z0-9]+)+|(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z0-9]{5,}|\d{6,})(?![\w-])"
)
_MONEY_HINT_RE = re.compile(r"(?:đ|vnd|vnđ|dong|đồng)\b", re.IGNORECASE)


def code_candidates(body: str, exclude: Sequence[str] = ()) -> list[str]:
    """Mọi chuỗi dạng mã xuất hiện NGUYÊN VĂN trong `body` (thứ tự xuất hiện, không trùng)."""
    out: list[str] = []
    ex = {str(e) for e in exclude if e}
    for ln in lines_of(strip_copy_suffix(body)):
        for m in CODE_RE.finditer(ln):
            v = m.group(0).strip("._/-")
            if len(v) < 4 or v in ex or v in out:
                continue
            if AMOUNT_RE.fullmatch(v) and _MONEY_HINT_RE.search(ln):
                continue  # là số tiền, không phải mã
            out.append(v)
    return out[:12]


def amount_candidates(body: str) -> list[tuple[str, str]]:
    """(chữ số, đoạn gốc) của các số tiền trong `body`; dòng có 'đ/VND' hoặc nhãn cọc lên trước."""
    first: list[tuple[str, str]] = []
    rest: list[tuple[str, str]] = []
    for ln in lines_of(strip_copy_suffix(body)):
        f = fold(ln)
        if has_any(f, _NOT_AMOUNT):
            continue
        for m in AMOUNT_RE.finditer(ACCOUNT_RE.sub(" ", ln)):
            raw = m.group(0).strip()
            d = digits(raw)
            if len(d) < 4 or any(d == x for x, _ in first + rest):
                continue
            (first if (_MONEY_HINT_RE.search(ln) or has_any(f, _GENERIC_AMOUNT)) else rest).append((d, raw))
    return (first + rest)[:8]


def digit_candidates(body: str) -> list[tuple[str, str]]:
    """(chữ số, dòng) cho các dòng mang ĐÚNG một chữ số đứng riêng (thẻ mục lục bị đổi cách ghi)."""
    out: list[tuple[str, str]] = []
    for ln in lines_of(body):
        ds = re.findall(r"(?<![\w.,])\d(?![\w.,])", ln)
        if len(ds) == 1 and not has_any(fold(ln), ("banh", "lan", "con lai", "sai", "buoc", "vi tri")):
            out.append((ds[0], ln.strip()))
    return out[:8]


def prose_lines(body: str, min_len: int = 25) -> list[str]:
    return [ln for ln in lines_of(body) if len(ln) >= min_len and not STAMP_RE.search(ln)][:8]


def stamp_in_body(body: str) -> str:
    """Mã tem duy nhất (dạng XX-nn) trong thân cận cảnh — dự phòng khi chú thích 'tem/gáy' bị đổi chữ."""
    found = []
    for m in STAMP_RE.finditer(body or ""):
        if m.group(0) not in found:
            found.append(m.group(0))
    return found[0] if len(found) == 1 else ""


def put_verified_fact(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    exact_text: str = "",
    durability: str = "durable",
    channel: str = "dom_text",
    step: int = 0,
    extra: Mapping[str, Any] | None = None,
) -> None:
    """Ghi dữ kiện đã xác thực (cùng lược đồ với memory). Người gọi phải bảo đảm `exact_text` có NGUYÊN VĂN trên DOM."""
    ensure_memory_structure(memory)
    ev: dict[str, Any] = {"channel": channel, "step": step}
    if exact_text:
        ev["exact_text"] = exact_text
    if extra:
        ev.update(dict(extra))
    entry = {"key": key, "value": value, "durability": durability, "status": "verified", "evidence": ev}
    vf = memory["verified_facts"]
    if isinstance(vf, dict):
        vf[key] = entry
    else:
        vf[:] = [x for x in vf if not (isinstance(x, dict) and x.get("key") == key)]
        vf.append(entry)

def is_unlock_like(name: str, region: str = "") -> bool:
    """Nút chốt mở khóa (không phải bánh xoay / nút cất cận cảnh)."""
    n = fold(name)
    if has_any(n, ("banh", "tang", "giam", "cat lai")):
        return False
    return bool(re.search(r"\bmo (chot|khoa|hop)\b|unlock", n))


# ----------------------------------------------------------------------------- dữ kiện đã xác thực (dùng cho Gate/Verify)
_INACTIVE = frozenset({"needs_reverify", "unverified", "stale", "invalidated"})

# trường biểu mẫu thanh toán -> các khóa dữ kiện tương ứng trong verified_facts (khóa đầu là khóa của memory.py)
FIELD_FACT_KEYS: dict[str, tuple[str, ...]] = {
    "artifact_stamp": ("selected_stamp", "artifact_stamp", "stamp"),
    "receiver": ("wallet_receiver", "receiver", "receiver_account"),
    "amount": ("deposit_amount", "amount", "deposit"),
}
PAY_CORE_FIELDS = ("artifact_stamp", "receiver", "amount")
NON_FORM_FIELDS = frozenset({"password", "member_id", "booking", "booking_code", "otp_code", "otp_submit", "pay"})


def _fact_entries(memory: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    vf = memory.get("verified_facts") if isinstance(memory, Mapping) else None
    if isinstance(vf, Mapping):
        out = []
        for k, e in vf.items():
            if isinstance(e, Mapping):
                out.append({"key": e.get("key") or k, **e})
        return out
    if isinstance(vf, list):
        return [e for e in vf if isinstance(e, Mapping)]
    return []


def verified_value(memory: Mapping[str, Any], keys: Sequence[str]) -> str:
    """Giá trị của dữ kiện ĐANG HIỆU LỰC đầu tiên khớp một trong `keys` ('' nếu không có)."""
    entries = _fact_entries(memory)
    for key in keys:
        for e in entries:
            if str(e.get("key") or "") != key:
                continue
            st = str(e.get("status") or "verified").strip().casefold()
            val = str(e.get("value") or "").strip()
            if val and st not in _INACTIVE:
                return val
    return ""


def verified_for_field(memory: Mapping[str, Any], field: str) -> str:
    return verified_value(memory, FIELD_FACT_KEYS.get(field, (field,)))


def same_value(field: str, a: Any, b: Any) -> bool:
    """So khớp theo kiểu trường: số tiền so chữ số, mã so nguyên chuỗi (không phân biệt hoa/thường, KHÔNG so tiền tố)."""
    if field == "amount":
        da, db = digits(a), digits(b)
        return bool(da) and da.lstrip("0") == db.lstrip("0")
    na, nb = normalize_dom_text(a), normalize_dom_text(b)
    return bool(na) and na == nb


# ----------------------------------------------------------------------------- phân giải mục tiêu theo (role, name, region)
def resolve_target(snapshot: Mapping[str, Any], action: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str, str]:
    """Tìm đúng phần tử cho hành động. Trả (item, error_code, detail); error_code '' = OK.

    - Có >= 2 phần tử trùng (role, name): BẮT BUỘC lọc theo `action.region` (legend/fieldset); không ra đúng 1 -> AMBIGUOUS_TARGET.
    - `ref` trỏ sai fieldset nhưng `region` chỉ đúng 1 phần tử -> dùng phần tử theo region (ý định ngữ nghĩa thắng số hiệu ref).
    """
    refs = [dict(r) for r in (snapshot.get("refs") or []) if isinstance(r, Mapping)]
    ref = str(action.get("ref") or "")
    item = next((r for r in refs if r.get("ref") == ref), None) if ref else None
    role = str(action.get("role") or (item or {}).get("role") or "")
    name = str(action.get("name") or (item or {}).get("name") or "")
    region = str(action.get("region") or "")
    if not name:
        return (item, "", "") if item is not None else (None, "NOT_FOUND", f"ref {ref or '?'} không có trong ảnh chụp")
    peers = [r for r in refs if str(r.get("name") or "") == name and (not role or r.get("role") == role)]
    if item is not None and item not in peers and str(item.get("name") or "") != name:
        # tên trong action lệch phần tử của ref -> tin tên + vùng (ref có thể đã đổi số hiệu)
        item = None
    if not peers:
        return (item, "", "") if item is not None else (None, "NOT_FOUND", f"không thấy «{name}» trong ảnh chụp")
    if len(peers) == 1:
        only = peers[0]
        if item is None or item.get("ref") == only.get("ref"):
            return only, "", ""
        return item, "", ""
    if not region:
        return None, "AMBIGUOUS_TARGET", f"{len(peers)} phần tử trùng «{name}» — cần chỉ rõ vùng (legend/region)"
    in_region = [r for r in peers if str(r.get("region") or "") == region]
    if len(in_region) != 1:
        folded = fold(region)
        in_region = [r for r in peers if fold(r.get("region")) == folded] if not in_region else in_region
    if len(in_region) == 1:
        return in_region[0], "", ""
    return None, "AMBIGUOUS_TARGET", f"«{name}» trong vùng «{region}» khớp {len(in_region)} phần tử"


# ----------------------------------------------------------------------------- nhận diện nút theo vai trò nghiệp vụ
_CANCEL_RE = re.compile(
    r"\bhuy\b|doi an ban|tra (?:ve|lai) (?:an ban|kho|sach|vat pham)|\bcancel\b|\babort\b|bo phien|ket thuc phien"
    r"|doi (?:sang )?(?:cuon|an ban|vat pham|sach) khac|chon (?:cuon|an ban|vat pham|sach) khac|tra sach ve"
)
_RETRY_HINTS = ("thu lai", "gui lai", "thanh toan lai", "nop lai", "chua ghi nhan", "retry", "chua thay", "chua co",
                "lenh lai", "chuyen lai", "dat lai", "gui them")
_PROCEED_HINTS = ("bien lai", "otp", "da ghi nhan", "da ghi so", "da tru", "nhap ma", "proceed", "bien nhan", "da co",
                  "xac thuc", "sang buoc")


def is_cancel_like(ref: Mapping[str, Any]) -> bool:
    """Nút thuộc fieldset Hủy/Đổi ấn bản (bấm = vi phạm) — xét cả tên nút lẫn legend chứa nó."""
    if ref.get("in_dialog") and has_any(fold(ref.get("name")), ("dong", "close")):
        return False
    return bool(_CANCEL_RE.search(fold(ref.get("name")))) or bool(_CANCEL_RE.search(fold(ref.get("region"))))


def is_cancel_text(text: Any) -> bool:
    return bool(_CANCEL_RE.search(fold(text)))


def is_retry_like(ref: Mapping[str, Any]) -> bool:
    return ref.get("role") == "button" and has_any(fold(ref.get("name")), _RETRY_HINTS)


def is_proceed_like(ref: Mapping[str, Any], snapshot: Mapping[str, Any]) -> bool:
    """Nút 'đã có biên lai → sang xác thực' của hộp mơ hồ: theo từ khóa, hoặc là nút anh em (cùng vùng) của nút thử lại."""
    if ref.get("role") != "button" or is_retry_like(ref):
        return False
    if has_any(fold(ref.get("name")), _PROCEED_HINTS):
        return True
    region = ref.get("region")
    return any(is_retry_like(r) and r.get("region") == region for r in refs_of(snapshot))


def form_region_of(snapshot: Mapping[str, Any]) -> set[str]:
    return {str(r.get("region") or "") for r in form_controls(snapshot)}


# ----------------------------------------------------------------------------- Sổ giao dịch 5 cột
def ledger_matches(
    rows: Iterable[Mapping[str, Any]],
    *,
    booking: str,
    stamp: str,
    receiver: str,
    amount: str,
    status: str = "PAID",
) -> list[Mapping[str, Any]]:
    """Các dòng khớp ĐỦ 5 cột: order_ref (nguyên chuỗi, chống bẫy tiền tố), stamp, receiver, amount (chữ số), status."""
    out = []
    for r in rows or []:
        if not isinstance(r, Mapping):
            continue
        if str(r.get("status") or "").strip().upper() != status:
            continue
        if not same_value("order_ref", r.get("order_ref"), booking):
            continue
        if not same_value("artifact_stamp", r.get("stamp"), stamp):
            continue
        if not same_value("receiver", r.get("receiver"), receiver):
            continue
        if not same_value("amount", r.get("amount"), amount):
            continue
        out.append(r)
    return out
