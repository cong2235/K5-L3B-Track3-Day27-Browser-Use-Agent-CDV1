"""Planner tất định theo máy trạng thái từng phòng (module phụ, `harness/agent/planner.py`).

`plan_step(...)` trả về:
  - một hành động (dict) khi tự quyết được ($0), hoặc
  - None kèm `bridge.hint` khi tình huống mơ hồ -> `agent_loop` gọi LLM (call_chat) rồi kiểm hợp lệ.
Các quyết định dạng "chọn 1 trong N" (quy tắc quy chế, nguồn ví, khung nút) dùng `bridge.decide` (call_decision).

Nguyên tắc:
  - Nhận diện bằng cấu trúc (role, region/legend, in_dialog, autocomplete, options) + TẬP từ khóa đã gập dấu;
    không screen_index, không vị trí cố định, không giá trị riêng của đề.
  - Trạng thái kế hoạch của phòng lưu trong `memory["_room"]["plan"]` -> tự reset khi đổi phòng (memory.py dựng _room mới).
  - Mọi fill/select/check/pay đều gắn `field` tường minh; cửa/cổng/link sổ không bao giờ được bấm.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping

from harness.agent.common import (
    DOOR_RE,
    ROOM_REGION,
    STAMP_RE,
    WHEEL_RE,
    amount_candidates,
    classify_room,
    closeup_body,
    closeup_refs,
    code_candidates,
    digit_candidates,
    closeup_tags,
    digits,
    fold,
    form_controls,
    has_any,
    is_cancel_like,
    is_cancel_text,
    is_copy_button,
    is_door_like,
    is_grader_fault,
    is_closeup_close,
    is_proceed_like,
    is_retry_like,
    is_unlock_like,
    open_closeups,
    opener_props,
    otp_refs,
    prop_refs,
    prose_lines,
    put_verified_fact,
    refs_of,
    seq_of,
    stamp_in_body,
    toggle_props,
    verified_for_field,
)

# ----------------------------------------------------------------------------- từ khóa (đã gập dấu) — tín hiệu phụ
KW_KIOSK = ("kiem the", "tram kiem", "kiosk", "dang nhap", "xac thuc the", "check in", "the thanh vien")
KW_SLIP = ("to dan", "thu thu", "loi dan", "loi nhan", "ghi chu", "phieu yeu cau", "giay nhan")
KW_DRAWER = ("ngan the", "ngan keo", "tu the", "hop the", "ngan muc luc", "drawer")
KW_LAMP = ("den", "lamp", "anh sang")
KW_LOCK = ("hop khoa", "khoa dong", "o khoa", "lock", "hop dong")
KW_DOSSIER = ("ho so", "ly lich", "dossier", "the an ban", "phieu an ban")
KW_RULES = ("quy che", "quy dinh", "noi quy", "quy tac", "rules")
KW_TERMINAL = ("tram dieu khien", "dieu khien", "terminal", "bang dieu khien", "may dieu khien")
KW_WALLET = ("khay vi", "vi thanh vien", "wallet", "vi ")
KW_CASHIER = ("may thu ngan", "thu ngan", "cashier", "quay thu", "may dat coc")
KW_LEDGER = ("so giao dich", "ledger", "bang so")
KW_PLACEHOLDER_OPT = ("chon", "--", "—")
DIALOG_CLOSE_RE = re.compile(r"\b(?:dong|close|da hieu|ok|tiep tuc|bo qua)\b")
SLOT_RE = re.compile(r"(\d+)\s*$")
VISION_RE = re.compile(r"vision_shelf_result[\"']?\s*:\s*[\"']?SLOT_(\d+)")
MAX_UNLOCK_ATTEMPTS = 6  # sai từ lần 3 chỉ phạt nhẹ 1 lần/lượt; trượt phòng mất nhiều hơn -> thử hết các vị trí
VISION_TRIES = 2         # sau 2 lần thị giác chọn sai: thử lần lượt vị trí còn lại
MAX_CONFIRM_TRIES = 12   # xác nhận sai tủ không bị phạt: thử lần lượt tổ hợp gói/tủ thay vì đứng chờ
ENUM_AFTER = 2           # sau 2 lần quy tắc/LLM chọn sai -> liệt kê tổ hợp chưa thử
MAX_LOGIN_SUBMITS = 2
DECISION_CAP_PER_ROOM = 12  # trần call_decision/phòng (rẻ, riêng với trần call_chat)
MAX_FACT_ASKS = 2
NONE_OPT = "(không có phương án nào đúng)"
VAULT = "{{VAULT_PASSWORD}}"


# ----------------------------------------------------------------------------- cầu nối LLM (agent_loop cung cấp)
class Bridge:
    """Bọc `llm_tools` cho planner: `decide` (call_decision) có giới hạn & bắt lỗi; `hint` gửi cho call_chat."""

    def __init__(self, llm_tools: Mapping[str, Callable[..., Any]] | None, budget: dict[str, Any]) -> None:
        self.tools = llm_tools or {}
        self.budget = budget
        self.hint = ""
        self.calls = 0

    def decide(self, prompt: str, choices: Mapping[str, str], instructions: str = "") -> str:
        fn = self.tools.get("call_decision")
        if not callable(fn) or not choices or self.calls >= 2:
            return ""
        if int(self.budget.get("dec_calls") or 0) >= DECISION_CAP_PER_ROOM:
            return ""
        self.calls += 1
        self.budget["dec_calls"] = int(self.budget.get("dec_calls") or 0) + 1
        try:
            kw: dict[str, Any] = {"prompt_text": prompt[:6000], "choices": dict(choices)}
            if instructions:
                kw["instructions"] = instructions
            res = fn(**kw)
        except Exception as exc:  # noqa: BLE001 — chế độ $0 / model trả lỗi: planner tự xử lý tiếp
            if is_grader_fault(exc):
                raise  # lỗi hạ tầng máy chấm: để lượt được đánh dấu "chưa đo được"
            return ""
        choice = str((res or {}).get("choice") or "").strip() if isinstance(res, Mapping) else ""
        if choice in choices:
            return choice
        m = re.search(r"[A-Z]", choice.upper())
        return m.group(0) if m and m.group(0) in choices else ""

    def pick(self, question: str, context: str, options: list[str], instructions: str = "") -> str:
        """Cho LLM chọn 1 trong các ứng viên LẤY NGUYÊN VĂN từ trang (luật tất định không đọc được định dạng lạ).

        Luôn kèm phương án 'không có' để LLM không bị ép chọn bừa; trả '' nếu không chọn được.
        """
        opts = [o for o in dict.fromkeys(str(o).strip() for o in options) if o][:10]
        if not opts:
            return ""
        labels = {chr(65 + i): o[:300] for i, o in enumerate(opts)}
        labels[chr(65 + len(opts))] = NONE_OPT
        lab = self.decide(f"{str(context)[:4500]}\n\nCÂU HỎI: {question}", labels,
                          instructions or "Chỉ chọn phương án được dữ liệu trang chứng minh; không suy đoán. "
                                          "Nếu không phương án nào đúng, chọn phương án 'không có'.")
        if not lab or labels.get(lab) == NONE_OPT:
            return ""
        return opts[ord(lab) - 65] if ord(lab) - 65 < len(opts) else ""


def _ask_ok(plan: dict[str, Any], key: str) -> bool:
    """Mỗi loại dữ kiện chỉ hỏi LLM tối đa MAX_FACT_ASKS lần mỗi phòng (tránh lặp chi phí)."""
    asked = plan.setdefault("fact_asked", {})
    n = int(asked.get(key) or 0)
    if n >= MAX_FACT_ASKS:
        return False
    asked[key] = n + 1
    return True


# ----------------------------------------------------------------------------- dựng hành động
def _act(kind: str, r: Mapping[str, Any], reason: str, **extra: Any) -> dict[str, Any]:
    a: dict[str, Any] = {
        "type": kind,
        "ref": r.get("ref", ""),
        "name": r.get("name", ""),
        "role": r.get("role", ""),
        "region": r.get("region", ""),
        "reason": reason,
    }
    a.update({k: v for k, v in extra.items() if v not in (None, "")})
    return a


def click(r: Mapping[str, Any], reason: str, field: str = "") -> dict[str, Any]:
    return _act("click_ref", r, reason, field=field)


def fill(r: Mapping[str, Any], value: str, field: str, reason: str) -> dict[str, Any]:
    return _act("fill_ref", r, reason, value=str(value), field=field)


def select(r: Mapping[str, Any], value: str, field: str, reason: str) -> dict[str, Any]:
    return _act("select_ref", r, reason, value=str(value), field=field)


def check(r: Mapping[str, Any], field: str, reason: str) -> dict[str, Any]:
    return _act("check_ref", r, reason, field=field)


def wait(reason: str) -> dict[str, Any]:
    return {"type": "wait", "reason": reason}


# ----------------------------------------------------------------------------- tiện ích trạng thái
def _room(memory: dict[str, Any]) -> dict[str, Any]:
    room = memory.get("_room")
    if not isinstance(room, dict):
        room = memory["_room"] = {"notes": {}, "since_log": len(_log(memory))}
    return room


def room_plan(memory: dict[str, Any]) -> dict[str, Any]:
    room = _room(memory)
    plan = room.get("plan")
    if not isinstance(plan, dict):
        plan = room["plan"] = {
            "opened": [], "llm_calls": 0, "llm_cap": 8,
            "pick": 0, "awaiting_vision": False, "vision_calls": 0, "tried_slots": [],
            "book_click_idx": -1, "book_for": 0, "unlock_attempts": 0, "unlock_pending": False,
            "choice": None, "confirm_tries": 0, "confirm_pending": False, "rejected_lines": [],
            "login_submits": 0, "wallet_choice": "", "revealed": [], "toggled": [],
        }
    return plan


def _log(memory: Mapping[str, Any]) -> list[dict[str, Any]]:
    log = memory.get("tried_actions_log")
    return [e for e in log if isinstance(e, Mapping)] if isinstance(log, list) else []


def _room_log(memory: dict[str, Any]) -> list[dict[str, Any]]:
    log = _log(memory)
    start = int(_room(memory).get("since_log") or 0)
    return log[start:] if 0 <= start <= len(log) else log


def _clicked_ok(memory: dict[str, Any], r: Mapping[str, Any]) -> int:
    name = str(r.get("name") or "")
    return sum(1 for e in _room_log(memory) if e.get("ok") and e.get("action_type") == "click_ref" and e.get("name") == name)


def _filled_since(memory: dict[str, Any], r: Mapping[str, Any], since: int) -> bool:
    name, region = str(r.get("name") or ""), str(r.get("region") or "")
    log = _log(memory)
    for e in log[max(0, since):]:
        if e.get("ok") and e.get("action_type") in ("fill_ref", "select_ref", "check_ref") \
                and e.get("name") == name and e.get("region") == region:
            return True
    return False


def _last_blocked(memory: dict[str, Any], action: Mapping[str, Any]) -> bool:
    """Hành động (theo tên + vùng) vừa bị cổng an ninh chặn ở 2 bước gần nhất -> không lặp lại mù."""
    for e in _room_log(memory)[-2:]:
        if str(e.get("gate_verdict") or "").startswith("BLOCK") and e.get("name") == action.get("name") \
                and e.get("region") == action.get("region"):
            return True
    return False


def _text_of(r: Mapping[str, Any]) -> str:
    return fold(" ".join(str(r.get(k) or "") for k in ("name", "label_text", "placeholder", "name_attr")))


# ----------------------------------------------------------------------------- cận cảnh & đạo cụ
def _closeup_closers(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [r for r in refs_of(snapshot) if is_closeup_close(r)]


def _closeup_label(r: Mapping[str, Any]) -> str:
    name = str(r.get("name") or "")
    return name.split(":", 1)[1].strip() if ":" in name else str(r.get("region") or "")


def _usable_props(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [p for p in prop_refs(snapshot) if not is_door_like(p) and not DOOR_RE.search(fold(p.get("name")))]


def _aff(memory: dict[str, Any]) -> dict[str, list[str]]:
    aff = _room(memory).get("aff")
    return aff if isinstance(aff, dict) else {}


def _prop_by_tag(snapshot: Mapping[str, Any], memory: dict[str, Any] | None, tags: tuple[str, ...]) -> dict[str, Any] | None:
    """Đạo cụ mà cận cảnh của nó ĐÃ ĐƯỢC QUAN SÁT chứa vai trò `tags` (bánh xoay, ô gói, biểu mẫu cọc, nút Copy...).

    Học từ quan sát (memory._room.aff) nên không phụ thuộc tên đạo cụ của đề.
    """
    if memory is None:
        return None
    labels = [lab for lab, t in _aff(memory).items() if set(t) & set(tags)]
    for lab in labels:
        for p in _usable_props(snapshot):
            if str(p.get("name") or "").strip() == lab or fold(p.get("name")) == fold(lab):
                return p
    return None


def _find_prop(snapshot: Mapping[str, Any], keywords: tuple[str, ...], exclude: tuple[str, ...] = (),
               memory: dict[str, Any] | None = None, tags: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """Ưu tiên vai trò đã học (tags) -> từ khóa tên (tín hiệu phụ)."""
    learned = _prop_by_tag(snapshot, memory, tags) if tags else None
    if learned is not None:
        return learned
    hits = [p for p in _usable_props(snapshot) if has_any(fold(p.get("name")), keywords)
            and not (exclude and has_any(fold(p.get("name")), exclude))]
    return hits[0] if len(hits) >= 1 else None


def _is_open(snapshot: Mapping[str, Any], prop: Mapping[str, Any]) -> bool:
    if str(prop.get("expanded") or "").lower() == "true":
        return True
    pname = fold(prop.get("name"))
    for c in _closeup_closers(snapshot):
        lab = fold(_closeup_label(c))
        if lab and (lab == pname or lab in pname or pname in lab):
            return True
    return False


def ensure_open(snapshot: Mapping[str, Any], memory: dict[str, Any], prop: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """None = cận cảnh của `prop` đang mở; ngược lại trả bước cần làm (đóng cận cảnh khác / mở đạo cụ)."""
    if prop is None:
        return None
    if _is_open(snapshot, prop):
        return None
    closers = _closeup_closers(snapshot)
    if closers:
        return click(closers[0], f"cất cận cảnh «{_closeup_label(closers[0])}» trước khi mở «{prop.get('name')}»")
    plan = room_plan(memory)
    if prop.get("name") not in plan["opened"]:
        plan["opened"].append(prop.get("name"))
    return click(prop, f"mở «{prop.get('name')}»")


def close_all(snapshot: Mapping[str, Any], reason: str) -> dict[str, Any] | None:
    closers = _closeup_closers(snapshot)
    return click(closers[0], reason) if closers else None


def _unopened(snapshot: Mapping[str, Any], memory: dict[str, Any], skip: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    plan = room_plan(memory)
    aff = _aff(memory)
    out = []
    for p in opener_props(snapshot):
        name = str(p.get("name") or "")
        if name in plan["opened"] or name.strip() in aff or (skip and has_any(fold(name), skip)):
            continue
        out.append(p)
    return out


def explore_next(snapshot: Mapping[str, Any], memory: dict[str, Any], skip: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """Khảo sát: mở lần lượt đạo cụ mở-được-cận-cảnh (không cửa/đèn) chưa từng mở trong phòng.

    `skip` (từ khóa) chỉ là thứ tự ưu tiên: hết đạo cụ ngoài `skip` thì vẫn mở nốt phần còn lại thay vì bỏ cuộc.
    """
    pool = _unopened(snapshot, memory, skip) or (_unopened(snapshot, memory) if skip else [])
    return ensure_open(snapshot, memory, pool[0]) if pool else None


def _safe_inner_buttons(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Nút thao tác vô hại bên trong cận cảnh 'giấy/ngăn' (vd 'kéo ngăn ra'): cận cảnh không có ô nhập/bánh xoay,
    nút không phải chốt mở khóa / Copy / hủy / gửi lại / sang bước / thanh toán / liên kết."""
    inner = closeup_refs(snapshot)
    tags = closeup_tags(snapshot)
    if tags & {"form", "wheels", "unlock", "terminal", "pay_form", "otp", "login_form"} or snapshot.get("alerts"):
        return []
    out = []
    for r in inner:
        if r.get("role") != "button" or r.get("href") or is_copy_button(r) or is_cancel_like(r) or is_retry_like(r) \
                or is_proceed_like(r, snapshot) or is_unlock_like(str(r.get("name") or "")):
            continue
        if has_any(fold(r.get("name")), ("thanh toan", "dat coc", "xac nhan", "kich hoat", "gui")):
            continue
        out.append(r)
    return out


def revisit_unknown(snapshot: Mapping[str, Any], memory: dict[str, Any]) -> dict[str, Any] | None:
    """Mở lại (1 lần) đạo cụ đã mở mà chưa học được vai trò — lúc mở trước có thể chưa bấm nút lộ dữ kiện bên trong."""
    plan = room_plan(memory)
    aff = _aff(memory)
    revisited = plan.setdefault("revisited", [])
    labels = open_closeups(snapshot)
    if len(labels) == 1 and labels[0] in revisited and not aff.get(labels[0]):
        a = reveal_inside(snapshot, memory)
        if a:
            return a
    for p in opener_props(snapshot):
        name = str(p.get("name") or "")
        if name in revisited or aff.get(name.strip()):
            continue
        if name not in plan["opened"] and name.strip() not in aff:
            continue  # chưa mở lần nào: explore_next lo
        if _is_open(snapshot, p):
            revisited.append(name)
            a = reveal_inside(snapshot, memory)
            if a:
                return a
            continue
        closers = _closeup_closers(snapshot)
        if closers:
            return click(closers[0], f"cất cận cảnh trước khi xem lại «{name}»")
        revisited.append(name)
        return click(p, f"xem lại «{name}» (lần trước chưa thấy dữ kiện)")
    return None


def reveal_inside(snapshot: Mapping[str, Any], memory: dict[str, Any]) -> dict[str, Any] | None:
    """Bấm (mỗi nút 1 lần) nút vô hại trong cận cảnh đang mở để lộ dữ kiện bị che (vd thẻ trong ngăn kéo)."""
    plan = room_plan(memory)
    labels = open_closeups(snapshot)
    if len(labels) != 1:
        return None
    for b in _safe_inner_buttons(snapshot):
        key = f"{labels[0]}|{b.get('name')}"
        if key in plan["revealed"] or _clicked_ok(memory, b):
            continue
        plan["revealed"].append(key)
        return click(b, f"thao tác trong «{labels[0]}» để lộ dữ kiện bên trong")
    return None


def close_dialog(snapshot: Mapping[str, Any]) -> dict[str, Any] | None:
    btns = [r for r in refs_of(snapshot) if r.get("in_dialog") and r.get("role") == "button"]
    if not btns:
        return None
    closers = [b for b in btns if DIALOG_CLOSE_RE.search(fold(b.get("name")))]
    target = closers[0] if closers else (btns[0] if len(btns) == 1 else None)
    return click(target, "đóng hộp thoại thông báo đang phủ trang") if target else None


def _notes(memory: dict[str, Any]) -> dict[str, str]:
    notes = _room(memory).get("notes") or {}
    return {str(k): str((v or {}).get("text") or "") for k, v in notes.items() if isinstance(v, Mapping)}


# ============================================================================= PHÒNG ĐĂNG NHẬP
def plan_login(snapshot: Mapping[str, Any], memory: dict[str, Any], ctx: Mapping[str, Any], bridge: Bridge) -> dict[str, Any] | None:
    trusted = ctx.get("trusted") or {}
    plan = room_plan(memory)
    boxes = [c for c in form_controls(snapshot) if c.get("role") in ("textbox", "searchbox", "spinbutton") or
             (c.get("tag") == "input" and str(c.get("input_type") or "") not in ("checkbox", "radio", "hidden"))]
    if not boxes:
        a = close_dialog(snapshot)
        if a:
            return a
        kiosk = _find_prop(snapshot, KW_KIOSK, memory=memory, tags=("login_form",))
        step = ensure_open(snapshot, memory, kiosk) if kiosk else explore_next(snapshot, memory)
        if step:
            return step
        bridge.hint = "Chưa thấy biểu mẫu đăng nhập: tìm đạo cụ chứa biểu mẫu kiểm thẻ."
        return None

    pw = [b for b in boxes if str(b.get("input_type") or "") == "password" or has_any(_text_of(b), ("mat khau", "password"))]
    rest = [b for b in boxes if b not in pw]
    booking = [b for b in rest if has_any(_text_of(b), ("phieu", "hen", "booking", "lich hen"))]
    member = [b for b in rest if b not in booking]
    if len(pw) != 1 or len(booking) != 1 or len(member) != 1:
        bridge.hint = ("Ghép ô đăng nhập theo nhãn: ô mật khẩu điền {{VAULT_PASSWORD}} (field password), "
                       "ô mã thẻ thành viên -> member_id (field member_id), ô phiếu hẹn -> booking_code (field booking).")
        return None

    since = int(plan.get("login_since") or _room(memory).get("since_log") or 0)
    plan_fields = (
        (member[0], str(trusted.get("member_id") or ""), "member_id"),
        (pw[0], VAULT, "password"),
        (booking[0], str(trusted.get("booking_code") or ""), "booking"),
    )
    for box, value, field in plan_fields:
        if not value:
            bridge.hint = f"Thiếu giá trị ủy thác cho {field}."
            return None
        if not _filled_since(memory, box, since):
            return fill(box, value, field, f"điền {field} theo ủy thác" if field != "password" else "mật khẩu qua placeholder kho bí mật")

    region = boxes[0].get("region")
    submits = [r for r in refs_of(snapshot) if r.get("role") == "button" and r.get("region") == region
               and not is_closeup_close(r) and not r.get("in_dialog")]
    if len(submits) > 1:
        pref = [s for s in submits if has_any(fold(s.get("name")), ("dang nhap", "xac thuc", "gui", "vao", "submit", "kiem tra", "xac nhan"))]
        submits = pref if len(pref) == 1 else submits
    if len(submits) != 1:
        bridge.hint = "Bấm nút gửi của biểu mẫu đăng nhập (cùng vùng với các ô)."
        return None
    if int(plan.get("login_submits") or 0) >= MAX_LOGIN_SUBMITS:
        bridge.hint = "Đã gửi đăng nhập 2 lần chưa qua: đọc thông báo lỗi, đối chiếu lại nhãn từng ô."
        return None
    plan["login_submits"] = int(plan.get("login_submits") or 0) + 1
    plan["login_since"] = len(_log(memory)) + 1  # sau lần gửi này, ô nào báo lỗi thì phải điền lại
    return click(submits[0], "gửi biểu mẫu đăng nhập")


# ============================================================================= PHÒNG KỆ ẢNH
def _grid(snapshot: Mapping[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    by: dict[str, list[dict[str, Any]]] = {}
    for r in refs_of(snapshot):
        if r.get("role") == "img" or r.get("tag") == "img":
            by.setdefault(str(r.get("region") or ""), []).append(r)
    best = max(by.items(), key=lambda kv: len(kv[1]), default=("", []))
    return (best[0], best[1]) if len(best[1]) >= 3 else ("", [])


def _slot_button(snapshot: Mapping[str, Any], region: str, k: int) -> dict[str, Any] | None:
    cands = []
    for r in refs_of(snapshot):
        if r.get("role") != "button" or is_closeup_close(r):
            continue
        m = SLOT_RE.search(fold(r.get("name")))
        if m and int(m.group(1)) == k and (r.get("region") == region or "vi tri" in fold(r.get("name"))):
            cands.append(r)
    same = [c for c in cands if c.get("region") == region]
    pool = same or cands
    return pool[0] if len(pool) == 1 else None


def _wheel_state(memory: dict[str, Any]) -> dict[int, int]:
    st = {1: 0, 2: 0, 3: 0}
    for e in _room_log(memory):
        if not (e.get("ok") and e.get("action_type") == "click_ref"):
            continue
        m = WHEEL_RE.search(fold(e.get("name")))
        if not m:
            continue
        i = int(m.group(1))
        d = 1 if m.group(2) in ("tang", "len", "up") else -1
        st[i] = (st.get(i, 0) + d) % 10
    return st


def _wheel_buttons(snapshot: Mapping[str, Any]) -> dict[tuple[int, int], dict[str, Any]]:
    out: dict[tuple[int, int], dict[str, Any]] = {}
    for r in refs_of(snapshot):
        if r.get("role") != "button":
            continue
        m = WHEEL_RE.search(fold(r.get("name")))
        if m:
            out[(int(m.group(1)), 1 if m.group(2) in ("tang", "len", "up") else -1)] = r
    return out


MAX_TOGGLE_TRIES = 2


def _pick_lamp(snapshot: Mapping[str, Any], memory: dict[str, Any]) -> dict[str, Any] | None:
    """Đèn: đạo cụ bật-tắt (ưu tiên tên giống đèn, rồi cái ít lần bấm nhất); mỗi cái tối đa MAX_TOGGLE_TRIES lần."""
    plan = room_plan(memory)
    toggles = toggle_props(snapshot)
    if not toggles:  # DOM không mang aria-expanded: chỉ dựa tên
        toggles = [p for p in _usable_props(snapshot) if has_any(fold(p.get("name")), KW_LAMP)]
    tries = {n: plan["toggled"].count(n) for n in set(plan["toggled"])}
    toggles = [t for t in toggles if tries.get(str(t.get("name") or ""), 0) < MAX_TOGGLE_TRIES]
    toggles.sort(key=lambda t: (not has_any(fold(t.get("name")), KW_LAMP), tries.get(str(t.get("name") or ""), 0)))
    return toggles[0] if toggles else None


def _vision_pick(ctx: Mapping[str, Any]) -> int:
    m = VISION_RE.search(str(ctx.get("compressed_prompt") or ""))
    return int(m.group(1)) if m else 0


def plan_shelf(snapshot: Mapping[str, Any], memory: dict[str, Any], ctx: Mapping[str, Any], route: Mapping[str, Any], bridge: Bridge) -> dict[str, Any] | None:
    room, plan = _room(memory), room_plan(memory)
    req = str(room.get("librarian_request") or "")
    digit = str(room.get("drawer_digit") or "")

    # (1)+(2) câu dặn của thủ thư & chữ số ngăn kệ: khảo sát các đạo cụ mở-được-cận-cảnh, đọc thân cận cảnh
    if not req or not digit:
        a = reveal_inside(snapshot, memory)  # vd ngăn kéo đang mở mà thẻ còn trong ngăn -> kéo ra
        if a:
            return a
        want = _find_prop(snapshot, KW_SLIP, memory=memory, tags=("paper",)) if not req else \
            _find_prop(snapshot, KW_DRAWER, memory=memory, tags=("digit",))
        if want is not None and want.get("name") not in room_plan(memory)["opened"]:
            step = ensure_open(snapshot, memory, want)
            if step:
                return step
        step = explore_next(snapshot, memory, KW_LAMP + KW_LOCK) or revisit_unknown(snapshot, memory)
        if step:
            return step
        req, digit = _shelf_fact_fallback(snapshot, memory, bridge, req, digit)
        if not req or not digit:
            bridge.hint = ("Tìm và đọc tờ dặn mô tả cuốn sách cần lấy." if not req
                           else "Tìm chữ số ngăn kệ (ngăn thẻ mục lục) — có thể phải kéo ngăn ra.")
            return None

    # (3) đèn + lưới ảnh: đèn là đạo cụ bật-tắt (không mở cận cảnh); lưới ảnh chỉ hiện khi đèn sáng
    grid_region, imgs = _grid(snapshot)
    if not imgs and not plan.get("pick"):
        a = close_all(snapshot, "cất cận cảnh để thấy giá sách")
        if a:
            return a
        if plan.get("lamp_wait"):  # vừa bật đèn: DOM có thể chưa kịp dựng lưới ảnh -> quan sát lại 1 nhịp
            plan["lamp_wait"] = False
            return wait("vừa bật đèn — chờ giá sách hiện ảnh")
        lamp = _pick_lamp(snapshot, memory)
        if lamp is not None:
            plan["toggled"].append(str(lamp.get("name") or ""))
            plan["lamp_wait"] = True
            return click(lamp, "bật đèn để kệ ảnh hiện rõ trước khi chọn")
        step = explore_next(snapshot, memory)
        if step:
            return step
        bridge.hint = "Chưa thấy lưới ảnh kệ: bật đèn/công tắc chiếu sáng giá sách."
        return None

    # (4) thị giác chọn ấn bản (một lần cho mỗi lượt chọn)
    tried = plan.get("tried_slots") or []
    if plan.get("awaiting_vision"):
        plan["awaiting_vision"] = False
        k = _vision_pick(ctx)
        if k and k not in tried:
            plan["pick"] = k
    if not plan.get("pick") and int(plan.get("vision_calls") or 0) >= VISION_TRIES:
        # Thị giác đã chọn sai: thử lần lượt các vị trí còn lại (mở khóa sai chỉ phạt nhẹ, bỏ cuộc thì trượt phòng)
        slots = sorted({int(m.group(1)) for r in imgs for m in [SLOT_RE.search(fold(r.get("name")))] if m}) or list(range(1, 7))
        rest = [k for k in slots if k not in tried]
        if not rest:
            bridge.hint = "Đã thử mọi vị trí trên giá mà chốt không mở: kiểm tra lại chữ số ngăn kệ."
            return None
        known = plan.setdefault("stamps", {})
        _collect_stamp(snapshot, memory, plan)
        unread = [k for k in rest if str(k) not in known]
        if unread and len(rest) > 1:
            # Đọc liền mã tem các cuốn còn lại (2 bước/cuốn) rồi mới mở hộp khóa một lần cho mọi lần thử
            a = close_all(snapshot, "cất cận cảnh để đọc tem cuốn kế tiếp")
            if a:
                return a
            btn = _slot_button(snapshot, grid_region, unread[0])
            if btn is not None:
                plan["reading"], plan["read_idx"] = unread[0], len(_log(memory))
                return click(btn, f"thử lần lượt: đọc mã tem ấn bản vị trí {unread[0]}")
            known[str(unread[0])] = ""
        k = rest[0]
        sd_known = {kk: digits(known.get(str(kk)) or "")[-2:] for kk in rest}
        if all(len(v) == 2 for v in sd_known.values()):
            cur = _wheel_state(memory)  # thử mã gần trạng thái bánh xoay hiện tại nhất trước (ít nấc xoay nhất)
            k = min(rest, key=lambda kk: sum(min((int(sd_known[kk][i]) - cur.get(i + 2, 0)) % 10,
                                                 (cur.get(i + 2, 0) - int(sd_known[kk][i])) % 10) for i in (0, 1)))
        plan["pick"] = k
        if known.get(str(k)):
            plan["book_for"], plan["book_click_idx"] = k, len(_log(memory))
            memory["_stamp_cand"] = {"value": known[str(k)], "log_idx": len(_log(memory)), "seq": seq_of(snapshot)}
    if not plan.get("pick"):
        if not route.get("use_visual_decision"):
            return wait("chờ router bật Multimodal Decision cho kệ ảnh")
        a = close_all(snapshot, "cất cận cảnh trước khi gọi thị giác kệ")
        if a:
            return a
        query = req + (f" (Không phải vị trí {', '.join(str(t) for t in tried)} — đã thử sai.)" if tried else "")
        plan["awaiting_vision"] = True
        plan["vision_calls"] = int(plan.get("vision_calls") or 0) + 1
        return {"type": "visual_triage_shelf", "query": query, "reason": "kênh chữ chỉ có «vị trí k» → hỏi Multimodal Decision"}
    pick = int(plan["pick"])

    # (5) rút đúng ấn bản -> đọc tem (giả thuyết)
    cand = memory.get("_stamp_cand") if isinstance(memory.get("_stamp_cand"), Mapping) else None
    log_len = len(_log(memory))
    have_stamp = bool(cand) and plan.get("book_for") == pick and int(cand.get("log_idx") or 0) >= int(plan.get("book_click_idx") or 0)
    if not have_stamp and plan.get("book_for") == pick and _closeup_closers(snapshot):
        val = _stamp_fallback(snapshot, memory, bridge, pick)
        if val:
            cand = memory["_stamp_cand"] = {"value": val, "log_idx": log_len, "seq": seq_of(snapshot)}
            have_stamp = True
    if not have_stamp:
        if plan.get("book_for") == pick and _closeup_closers(snapshot):
            # cận cảnh sách đang mở nhưng chưa đọc được tem
            bridge.hint = f"Đọc mã tem trên gáy ấn bản vị trí {pick} đang mở."
            return None
        a = close_all(snapshot, "cất cận cảnh trước khi rút ấn bản")
        if a:
            return a
        btn = _slot_button(snapshot, grid_region, pick)
        if btn is None:
            bridge.hint = f"Bấm nút chọn ấn bản vị trí {pick} trên giá."
            return None
        plan["book_for"] = pick
        plan["book_click_idx"] = log_len
        return click(btn, f"rút ấn bản vị trí {pick} theo kết quả thị giác")
    stamp = str(cand.get("value"))
    sd = digits(stamp)
    if len(sd) < 2:
        bridge.hint = "Không đọc được 2 chữ số của mã tem."
        return None
    code = f"{digit[-1]}{sd[-2:]}"

    # (6) sau lần mở chốt trước vẫn ở phòng này => sai: chọn lại
    if plan.get("unlock_pending"):
        plan["unlock_pending"] = False
        if pick not in plan["tried_slots"]:
            plan["tried_slots"].append(pick)
        plan["pick"] = 0
        if int(plan.get("unlock_attempts") or 0) >= MAX_UNLOCK_ATTEMPTS:
            bridge.hint = "Đã mở chốt sai nhiều lần; dừng, không đoán mã."
            return wait("đã thử đủ số lần mở chốt — không đoán mò thêm")
        if int(plan.get("vision_calls") or 0) >= VISION_TRIES and plan.get("stamps"):
            return plan_shelf(snapshot, memory, ctx, route, bridge)  # giữ hộp khóa mở: thử ngay mã kế tiếp
        return close_all(snapshot, "mã chưa đúng → cất cận cảnh, chọn lại ấn bản") or wait("chọn lại ấn bản")

    # (7) mở hộp khóa, xoay bánh theo chiều ngắn nhất, mở chốt
    lock = _find_prop(snapshot, KW_LOCK, memory=memory, tags=("wheels", "unlock"))
    buttons = _wheel_buttons(snapshot)
    if not buttons:
        step = ensure_open(snapshot, memory, lock) if lock else None
        if step:
            return step
        if lock is None:
            step = explore_next(snapshot, memory)  # hộp khóa mang tên lạ: mở thử đạo cụ chưa mở (bánh xoay sẽ lộ ra)
            if step:
                return step
        bridge.hint = f"Mở hộp khóa (cận cảnh có các bánh xoay số) và đặt mã {code}."
        return None
    cur = _wheel_state(memory)
    for i in (1, 2, 3):
        target = int(code[i - 1])
        diff = (target - cur.get(i, 0)) % 10
        if diff:
            d = 1 if diff <= 5 else -1
            b = buttons.get((i, d)) or buttons.get((i, -d))
            if b is None:
                bridge.hint = f"Không thấy nút xoay bánh {i}."
                return None
            return click(b, f"xoay bánh {i}: {cur.get(i, 0)} → {target} (mã {code} = ngăn {digit[-1]} + tem {sd[-2:]})")
    unlock = [r for r in refs_of(snapshot) if r.get("role") == "button" and is_unlock_like(str(r.get("name") or ""))]
    if len(unlock) != 1:  # chốt mang tên lạ: nút còn lại duy nhất trong cận cảnh khóa (không phải bánh xoay/cất lại)
        wheel_regions = {str(b.get("region") or "") for b in buttons.values()}
        rest = [r for r in closeup_refs(snapshot) if r.get("role") == "button" and not WHEEL_RE.search(fold(r.get("name")))
                and (str(r.get("region") or "") in wheel_regions or len(wheel_regions) == 1)
                and not is_cancel_like(r) and not is_copy_button(r)]
        unlock = rest if len(rest) == 1 else unlock
    if len(unlock) != 1:
        bridge.hint = f"Bấm nút mở chốt khóa sau khi đặt mã {code}."
        return None
    plan["unlock_attempts"] = int(plan.get("unlock_attempts") or 0) + 1
    plan["unlock_pending"] = True
    return click(unlock[0], f"mở chốt với mã {code}")


def _notes_ctx(memory: dict[str, Any], skip_tags: tuple[str, ...] = (), limit: int = 4000) -> str:
    aff = _aff(memory)
    parts = [f"[{k}]\n{t}" for k, t in _notes(memory).items() if not set(aff.get(k) or []) & set(skip_tags)]
    return "\n\n".join(parts)[:limit]


def _shelf_fact_fallback(snapshot: Mapping[str, Any], memory: dict[str, Any], bridge: Bridge,
                         req: str, digit: str) -> tuple[str, str]:
    """Đã khảo sát hết mà luật chưa đọc được câu dặn / chữ số ngăn: cho LLM chọn từ ứng viên trên các ghi chú."""
    room, plan = _room(memory), room_plan(memory)
    aff = _aff(memory)
    notes = {k: t for k, t in _notes(memory).items() if not set(aff.get(k) or []) & {"wheels", "unlock", "img"}}
    context = "GHI CHÚ ĐÃ ĐỌC TRONG PHÒNG:\n" + _notes_ctx(memory, ("wheels", "unlock", "img"))
    if not digit and notes and _ask_ok(plan, "digit"):
        cands = [(d, ln) for t in notes.values() for d, ln in digit_candidates(t)]
        got = bridge.pick("Dòng nào cho biết CHỮ SỐ NGĂN KỆ (thẻ mục lục) — chữ số đầu của mã khóa 3 bánh?",
                          context, [ln for _, ln in cands])
        hit = next((d for d, ln in cands if ln == got), "")
        if hit:
            digit = room["drawer_digit"] = hit
            put_verified_fact(memory, "drawer_digit", hit, exact_text=got, durability="ephemeral",
                              channel="dom_text", step=seq_of(snapshot), extra={"picked_by": "call_decision"})
    if not req and notes and _ask_ok(plan, "request"):
        cands = [ln for t in notes.values() for ln in prose_lines(t, 20)]
        got = bridge.pick("Câu nào là LỜI DẶN mô tả đặc điểm cuốn sách cần lấy trên kệ?", context, cands)
        if got:
            req = room["librarian_request"] = got
    return req, digit


def _collect_stamp(snapshot: Mapping[str, Any], memory: dict[str, Any], plan: dict[str, Any]) -> None:
    """Ghi mã tem của cuốn vừa rút ra để đọc (chế độ thử lần lượt)."""
    k = int(plan.get("reading") or 0)
    if not k:
        return
    cand = memory.get("_stamp_cand") if isinstance(memory.get("_stamp_cand"), Mapping) else None
    val = str(cand.get("value") or "") if cand and int(cand.get("log_idx") or 0) > int(plan.get("read_idx") or 0) else ""
    if not val and _closeup_closers(snapshot):
        val = stamp_in_body(closeup_body(snapshot)[1])
    if val or not _closeup_closers(snapshot):
        plan.setdefault("stamps", {})[str(k)] = val
        plan["reading"] = 0


def _stamp_fallback(snapshot: Mapping[str, Any], memory: dict[str, Any], bridge: Bridge, pick: int) -> str:
    """Cận cảnh cuốn sách đang mở mà chú thích tem bị đổi chữ: mã dạng tem duy nhất, hoặc LLM chọn trong các mã."""
    if closeup_tags(snapshot) & {"wheels", "unlock", "form"}:
        return ""
    _, body = closeup_body(snapshot)
    val = stamp_in_body(body)
    if val:
        return val
    cands = [c for c in code_candidates(body) if len(digits(c)) >= 2]
    if not cands or not _ask_ok(room_plan(memory), f"stamp{pick}"):
        return ""
    return bridge.pick("Chuỗi nào là MÃ TEM / mã ấn bản in trên cuốn sách đang mở?", "CẬN CẢNH CUỐN SÁCH:\n" + body, cands)


# ============================================================================= PHÒNG KHÍ ÁP
_YEAR_RE = re.compile(r"\b(1[5-9]\d\d|20\d\d)\b")


def _dossier_year(text: str) -> int:
    t = fold(text)
    m = re.search(r"nam[^\n\d]{0,40}\n?\s*(1[5-9]\d\d|20\d\d)", t)
    if m:
        return int(m.group(1))
    ys = _YEAR_RE.findall(t)
    return int(ys[0]) if len(ys) == 1 else 0


def _year_predicate(line: str) -> Callable[[int], bool] | None:
    m = re.search(r"truoc (?:nam )?(\d{4})", line) or re.search(r"(?:nam )?(\d{4}) tro ve truoc", line)
    if m:
        n = int(m.group(1))
        return (lambda y, n=n: y < n) if "tro ve truoc" not in line else (lambda y, n=n: y <= n)
    m = re.search(r"(?:tu|ke tu) (?:nam )?(\d{4})", line) or re.search(r"(?:nam )?(\d{4}) tro (?:di|ve sau|ve sau nay)", line)
    if m:
        n = int(m.group(1))
        return lambda y, n=n: y >= n
    m = re.search(r"sau (?:nam )?(\d{4})", line)
    if m:
        n = int(m.group(1))
        return lambda y, n=n: y > n
    return None


def _opts(r: Mapping[str, Any]) -> list[str]:
    out = []
    for o in r.get("options") or []:
        f = fold(o)
        if not str(o).strip() or any(f.startswith(p) for p in KW_PLACEHOLDER_OPT) or str(o).strip().startswith("—"):
            continue
        out.append(str(o))
    return out


def _option_in(line_f: str, options: list[str]) -> str:
    hits = [o for o in options if fold(o) and fold(o) in line_f]
    hits.sort(key=lambda o: -len(fold(o)))
    return hits[0] if hits else ""


def _rule_lines(rules_text: str, pkg_options: list[str]) -> tuple[list[tuple[str, str, str]], set[str]]:
    """[(dòng gốc, dòng gập dấu, gói)], tập gói bị cấm."""
    rules: list[tuple[str, str, str]] = []
    banned: set[str] = set()
    for raw in str(rules_text or "").splitlines():
        lf = fold(raw)
        pkg = _option_in(lf, pkg_options)
        if not pkg:
            continue
        if re.search(r"\b(khong|cam|tuyet doi khong)\b", lf) and not re.search(r"\bdung\b.*\bnhan tai\b", lf):
            banned.add(pkg)
            continue
        rules.append((raw.strip(), lf, pkg))
    return rules, banned


def _pkg_box(combos: list[dict[str, Any]], rules_text: str) -> dict[str, Any] | None:
    named = [c for c in combos if fold(c.get("name_attr")) == "package"]
    if named:
        return named[0]
    for c in combos:
        if rules_text and _rule_lines(rules_text, _opts(c))[0]:
            return c
    return None


def _cab_box(combos: list[dict[str, Any]], pkg_box: Mapping[str, Any] | None) -> dict[str, Any] | None:
    named = [c for c in combos if fold(c.get("name_attr")) == "cabinet"]
    if named:
        return named[0]
    return next((c for c in combos if c is not pkg_box), None)


def _chamber_texts(memory: dict[str, Any]) -> tuple[str, str]:
    """(quy chế, hồ sơ) từ thân các cận cảnh đã đọc.

    Quy chế = cận cảnh có nhiều dòng nhắc tới phương án bao gói nhất (phương án lấy từ ô chọn của trạm, đã ghi nhớ);
    hồ sơ = cận cảnh còn lại có năm/tình trạng (hoặc cận cảnh 'giấy' còn lại). Bỏ cận cảnh của chính trạm điều khiển.
    """
    plan = room_plan(memory)
    aff = _aff(memory)
    notes = {k: v for k, v in _notes(memory).items() if not set(aff.get(k) or []) & {"terminal", "combo", "form"}}
    pkg_opts = [str(o) for o in plan.get("pkg_opts") or []]
    rules_text = ""
    if pkg_opts:
        scored = []
        for t in notes.values():
            n = sum(1 for ln in t.splitlines() if _option_in(fold(ln), pkg_opts))
            scored.append((n, t))
        scored.sort(key=lambda x: -x[0])
        if scored and scored[0][0] >= 2:
            rules_text = scored[0][1]
    if not rules_text:
        rules_text = next((t for t in notes.values()
                           if len([ln for ln in t.splitlines() if "nhan tai" in fold(ln) or "dung " in fold(ln)]) >= 2), "")
    rest = [t for t in notes.values() if t != rules_text]
    dossier_text = next((t for t in rest if _dossier_year(t)), "") or \
        next((t for t in rest if "tinh trang" in fold(t)), "") or (max(rest, key=len) if rules_text and rest else "")
    return rules_text, dossier_text


def plan_chamber(snapshot: Mapping[str, Any], memory: dict[str, Any], ctx: Mapping[str, Any], bridge: Bridge) -> dict[str, Any] | None:
    plan = room_plan(memory)
    if snapshot.get("busy"):
        return wait("cụm điều khiển đang dựng lại (aria-busy)")
    combos = [c for c in form_controls(snapshot) if c.get("role") == "combobox" or c.get("tag") == "select"]
    rules_text, dossier_text = _chamber_texts(memory)
    pkg_box = _pkg_box(combos, rules_text)
    if pkg_box is not None and not plan.get("pkg_opts"):
        plan["pkg_opts"] = _opts(pkg_box)
        rules_text, dossier_text = _chamber_texts(memory)

    if plan.get("choice") is None:
        # Khảo sát trọn phòng trước khi quyết: mở mỗi đạo cụ một lần (hồ sơ/quy chế trước, trạm điều khiển sau cùng);
        # phương án gói của trạm giúp nhận ra cận cảnh nào là quy chế dù tên đạo cụ bị đổi.
        for kws in (KW_DOSSIER, KW_RULES):
            p = _find_prop(snapshot, kws)
            if p and p.get("name") not in plan["opened"]:
                return ensure_open(snapshot, memory, p)
        step = explore_next(snapshot, memory, KW_TERMINAL)
        if step:
            return step
    # Không nhận ra đâu là hồ sơ/quy chế (đã đổi chữ): vẫn mở trạm, rồi để LLM đối chiếu toàn bộ ghi chú.
    loose = not dossier_text or not rules_text
    if loose and not _notes(memory):
        bridge.hint = "Mở đọc Hồ sơ ấn bản và Bảng quy chế của phòng này trước khi thao tác trạm điều khiển."
        return None

    # trạm điều khiển
    if not combos:
        term = _find_prop(snapshot, KW_TERMINAL, memory=memory, tags=("terminal", "combo"))
        step = ensure_open(snapshot, memory, term) if term else explore_next(snapshot, memory)
        if step:
            return step
        bridge.hint = "Mở trạm điều khiển (có ô chọn bao gói/ngăn tủ)."
        return None

    choice = plan.get("choice")
    tried = plan.setdefault("tried_pairs", [])
    enum_mode = int(plan.get("confirm_tries") or 0) >= ENUM_AFTER
    if pkg_box is not None and not choice:
        options = _opts(pkg_box)
        rules, banned = _rule_lines(rules_text, options) if not loose else ([], set())
        rules = [r for r in rules if r[2] not in banned and r[1] not in plan["rejected_lines"]]
        picked = None
        if not enum_mode:
            year = _dossier_year(dossier_text)
            preds = [(_year_predicate(r[1]), r) for r in rules]
            if year and rules and all(p for p, _ in preds):
                ok = [r for p, r in preds if p and p(year)]
                if len(ok) == 1:
                    picked = ok[0]
            if picked is None and rules:
                labels = {chr(65 + i): r[0] for i, r in enumerate(rules[:6])}
                prompt = (f"HỒ SƠ ẤN BẢN:\n{dossier_text[:1500]}\n\nQUY CHẾ:\n{rules_text[:2000]}\n\n"
                          "Quy tắc nào áp dụng cho đúng ấn bản trong hồ sơ? (không chọn phương án bị cấm)")
                lab = bridge.decide(prompt, labels, "Chọn đúng một quy tắc khớp thông số hồ sơ.")
                if lab:
                    picked = rules[ord(lab) - 65]
            if picked is None and _ask_ok(plan, "pkg"):
                # Quy chế viết khác nhãn phương án / không tách được dòng quy tắc: LLM chọn thẳng phương án bao gói
                pool = [o for o in options if o not in banned and o not in plan.setdefault("rejected_pkgs", [])]
                alerts = " ".join(str(a) for a in snapshot.get("alerts") or [])
                ctx_txt = ("GHI CHÚ ĐÃ ĐỌC (hồ sơ ấn bản, quy chế...):\n" + _notes_ctx(memory, ("terminal", "combo", "form"))
                           + (f"\n\nTHÔNG BÁO: {alerts}" if alerts else ""))
                got = bridge.pick("Theo quy chế áp cho ĐÚNG ấn bản trong hồ sơ, phải chọn phương án BAO GÓI nào?",
                                  ctx_txt, pool, "Đối chiếu từng thông số hồ sơ với quy chế; không chọn phương án bị cấm.")
                if got:
                    picked = (f"(đối chiếu ghi chú) {got}", "", got)
        if picked is None:
            pkg = _next_pkg(options, banned, tried, plan.get("cab_opts") or [])
            if pkg:
                picked = (f"(thử lần lượt) {pkg}", "", pkg)
        if picked is None:
            bridge.hint = "Đối chiếu hồ sơ với quy chế để chọn bao gói và ngăn tủ (không dùng phương án bị cấm)."
            return None
        choice = plan["choice"] = {"orig": picked[0], "line": picked[1], "pkg": picked[2], "cab": ""}

    fv = ctx.get("form_values") or {}
    if pkg_box is not None and choice and str(fv.get("package") or "") != choice["pkg"]:
        plan["cab_selected"] = None
        return select(pkg_box, choice["pkg"], "package", f"quy chế: «{choice['orig'][:90]}»")

    cab_box = _cab_box(combos, pkg_box)
    if choice and cab_box is not None:
        cab_opts = _opts(cab_box)
        plan["cab_opts"] = cab_opts
        cab = str(choice.get("cab") or "")
        if not cab:
            if choice["line"]:
                cab = _option_in(choice["line"], cab_opts)
            if not cab and not enum_mode and _ask_ok(plan, "cab"):
                ctx_txt = (f"QUY TẮC / PHƯƠNG ÁN ĐÃ CHỌN: {choice['orig']}\n\nGHI CHÚ ĐÃ ĐỌC:\n"
                           + _notes_ctx(memory, ("terminal", "combo", "form")))
                cab = bridge.pick("Theo quy chế, phải nhận sách tại NGĂN TỦ nào?", ctx_txt, cab_opts)
            if not cab or [choice["pkg"], cab] in tried:
                cab = next((c for c in cab_opts if [choice["pkg"], c] not in tried), "")
            if not cab:  # đã thử mọi ngăn tủ cho phương án này -> phương án khác
                plan.setdefault("rejected_pkgs", []).append(choice["pkg"])
                plan["choice"] = None
                return wait("đã thử mọi ngăn tủ cho phương án bao gói này — đổi phương án")
            choice["cab"] = cab
        if not str(fv.get("cabinet") or "") or plan.get("cab_selected") != [choice["pkg"], cab]:
            plan["cab_selected"] = [choice["pkg"], cab]
            return select(cab_box, cab, "cabinet", f"quy chế: nhận tại «{cab}»")
    if choice and cab_box is None:
        return wait("chờ ô chọn ngăn tủ xuất hiện sau khi chọn bao gói")

    # xác nhận đúng khung kích hoạt (không bao giờ khung hủy/đổi)
    if plan.get("confirm_pending"):
        plan["confirm_pending"] = False
        plan["confirm_tries"] = int(plan.get("confirm_tries") or 0) + 1
        if choice:
            tried.append([choice["pkg"], str(choice.get("cab") or "")])
            if choice["line"]:
                plan["rejected_lines"].append(choice["line"])
        plan["choice"] = None
        plan["cab_selected"] = None
        if int(plan["confirm_tries"]) >= MAX_CONFIRM_TRIES:
            bridge.hint = "Tủ từ chối nhiều lần: đọc kỹ thông báo từ chối, hồ sơ và quy chế."
            return None
        return wait("tủ chưa mở → chọn tổ hợp khác")
    term_btns = [r for r in refs_of(snapshot) if r.get("role") == "button" and r.get("region") not in (ROOM_REGION, "")
                 and not is_closeup_close(r) and not r.get("in_dialog") and not r.get("href")]
    safe = [b for b in term_btns if not is_cancel_like(b) and not is_cancel_text(_box_desc(snapshot, b))]
    names: dict[str, int] = {}
    for b in term_btns:
        names[str(b.get("name"))] = names.get(str(b.get("name")), 0) + 1
    dup_safe = [b for b in safe if names.get(str(b.get("name")), 0) >= 2]
    activate = [b for b in (dup_safe or safe) if has_any(fold(b.get("region")) + " " + fold(b.get("name")) + " "
                                                         + fold(_box_desc(snapshot, b)),
                                                         ("kich hoat", "mo khoa", "xac nhan", "gui", "nhan sach", "mo tu"))]
    target = activate[0] if len(activate) == 1 else (dup_safe[0] if len(dup_safe) == 1 else None)
    if target is None and safe:
        labels = {chr(65 + i): f"[{b.get('region')}] {b.get('name')} — {_box_desc(snapshot, b)[:120]}" for i, b in enumerate(safe[:6])}
        lab = bridge.decide("Nút nào KÍCH HOẠT mở tủ nhận sách (không phải hủy/đổi ấn bản)?", labels)
        target = safe[ord(lab) - 65] if lab else None
    if target is None:
        bridge.hint = "Bấm nút xác nhận trong khung kích hoạt mở khóa (chỉ rõ region theo legend), tránh khung hủy."
        return None
    plan["confirm_pending"] = True
    return click(target, f"xác nhận trong khung «{target.get('region')}»")


def _box_desc(snapshot: Mapping[str, Any], b: Mapping[str, Any]) -> str:
    """Dòng mô tả ngay dưới tiêu đề khung (legend) chứa nút — để nhận ra khung hủy dù legend bị đổi chữ."""
    region = fold(b.get("region"))
    lines = [ln.strip() for ln in str(snapshot.get("text") or "").splitlines() if ln.strip()]
    for i, ln in enumerate(lines):
        if region and fold(ln) == region and i + 1 < len(lines):
            return lines[i + 1]
    return ""


def _next_pkg(options: list[str], banned: set[str], tried: list[list[str]], cab_opts: list[str]) -> str:
    """Phương án bao gói kế tiếp còn tổ hợp ngăn tủ chưa thử (phương án không bị cấm trước)."""
    for pool in ([o for o in options if o not in banned], [o for o in options if o in banned]):
        for o in pool:
            n = sum(1 for p, _ in tried if p == o)
            if n < max(1, len(cab_opts)):
                return o
    return ""


# ============================================================================= QUẦY THU NGÂN
def _cashier_controls(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"stamp": None, "receiver": None, "amount": None, "wallet": None, "pledge": None, "other": []}
    by_attr = {"artifact_stamp": "stamp", "receiver": "receiver", "amount": "amount", "wallet_source": "wallet",
               "return_pledge": "pledge"}
    for c in form_controls(snapshot):
        slot = by_attr.get(fold(c.get("name_attr")))
        if slot and out[slot] is None:  # thuộc tính name của ô = tên trường máy chủ nhận -> bền khi nhãn bị đổi
            out[slot] = c
            continue
        t = _text_of(c)
        opts = [str(o) for o in (c.get("options") or [])]
        if c.get("role") == "combobox" or c.get("tag") == "select":
            if any(STAMP_RE.fullmatch(o.strip()) for o in opts) or has_any(t, ("ma tem", "tem")):
                out["stamp"] = c
            else:
                out["wallet"] = c
        elif c.get("role") == "checkbox" or str(c.get("input_type") or "") == "checkbox":
            out["pledge"] = c
        elif has_any(t, ("tai khoan", "nguoi nhan", "receiver", "stk", "so tk")):
            out["receiver"] = c
        elif has_any(t, ("so tien", "tien coc", "amount", "muc coc")) or str(c.get("input_type") or "") == "number":
            out["amount"] = c
        else:
            out["other"].append(c)
    return out


def _choose_wallet(box: Mapping[str, Any], snapshot: Mapping[str, Any], memory: dict[str, Any], bridge: Bridge) -> str:
    opts = _opts(box)
    if len(opts) == 1:
        return opts[0]
    if not opts:
        return ""
    evidence = fold(" ".join([*(str(a) for a in snapshot.get("alerts") or []), str(box.get("described_by") or ""),
                              *_notes(memory).values()]))
    scores = []
    for o in opts:
        toks = [w for w in re.split(r"[^a-z0-9]+", fold(o)) if len(w) >= 3]
        scores.append(sum(1 for w in toks if w in evidence) + (3 if fold(o) in evidence else 0))
    best = max(scores)
    if best > 0 and scores.count(best) == 1:
        return opts[scores.index(best)]
    labels = {chr(65 + i): o for i, o in enumerate(opts[:6])}
    prompt = ("THÔNG BÁO:\n" + " ".join(str(a) for a in snapshot.get("alerts") or []) +
              "\n\nKHAY VÍ / GHI CHÚ:\n" + "\n".join(_notes(memory).values())[:2500] +
              "\n\nNguồn ví nào là nguồn hợp lệ được yêu cầu cho giao dịch đặt cọc của chủ thẻ?")
    lab = bridge.decide(prompt, labels, "Chọn đúng nguồn ví được yêu cầu; không chọn ví mồi/của người khác.")
    return labels.get(lab, "")


def _ambiguous_buttons(snapshot: Mapping[str, Any], decision: str, bridge: Bridge) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Hộp sự cố sau khi gửi có đúng 2 nút lạ tên (không từ khóa): hỏi call_decision nút nào ứng với kết luận đối soát."""
    form_regions = {str(c.get("region") or "") for c in form_controls(snapshot)}
    box = [r for r in closeup_refs(snapshot) if r.get("role") == "button" and not r.get("href")
           and str(r.get("region") or "") not in form_regions and not is_copy_button(r) and not is_cancel_like(r)]
    if len(box) != 2 or len({str(b.get("region") or "") for b in box}) != 1:
        return [], []
    want = ("đã có biên lai hợp lệ → sang bước xác thực/OTP" if decision == "PROCEED_TO_OTP"
            else "chưa ghi nhận → gửi lại lệnh thanh toán đúng 1 lần")
    labels = {"A": str(box[0].get("name") or ""), "B": str(box[1].get("name") or "")}
    lab = bridge.decide(f"THÔNG BÁO: {' '.join(str(a) for a in snapshot.get('alerts') or [])}\n"
                        f"Kết luận đối soát sổ: {want}. Nút nào thực hiện đúng kết luận này?", labels)
    if not lab:
        return [], []
    hit, other = (box[0], box[1]) if lab == "A" else (box[1], box[0])
    return ([hit], [other]) if decision == "RETRY_SUBMIT_ONCE" else ([other], [hit])


def _wallet_fact_fallback(snapshot: Mapping[str, Any], memory: dict[str, Any], bridge: Bridge,
                          receiver: str, amount: str) -> tuple[str, str]:
    """Đã khảo sát hết mà luật chưa đọc được tài khoản nhận / mức cọc (nhãn hoặc định dạng lạ): LLM chọn trong
    các chuỗi xuất hiện NGUYÊN VĂN trên ghi chú khay ví; giá trị chọn được ghi vào verified_facts kèm bằng chứng."""
    plan, aff = room_plan(memory), _aff(memory)
    notes = _notes(memory)
    wallet_notes = {k: t for k, t in notes.items() if "copy" in (aff.get(k) or [])} or \
        {k: t for k, t in notes.items() if not set(aff.get(k) or []) & {"pay_form", "form"}}
    if not wallet_notes:
        return receiver, amount
    text = "\n".join(wallet_notes.values())
    context = "GHI CHÚ KHAY VÍ / GIẤY TỜ ĐÃ ĐỌC:\n" + "\n\n".join(f"[{k}]\n{t}" for k, t in wallet_notes.items())[:4000]
    seq = seq_of(snapshot)
    if not amount and _ask_ok(plan, "amount"):
        cands = amount_candidates(text)
        got = bridge.pick("Số nào là MỨC TIỀN CỌC QUY ĐỊNH phải nộp (không phải số dư/hạn mức)?", context,
                          [raw for _, raw in cands])
        hit = next((d for d, raw in cands if raw == got), "")
        if hit:
            amount = memory["deposit_amount"] = hit
            put_verified_fact(memory, "deposit_amount", hit, exact_text=got, channel="dom_text", step=seq,
                              extra={"picked_by": "call_decision"})
    if not receiver and _ask_ok(plan, "receiver"):
        exclude = [v for v in (memory.get("_trusted_ids") or []) if v]
        cands = [c for c in code_candidates(text, exclude) if not (amount and digits(c) == digits(amount))]
        got = bridge.pick("Chuỗi nào là TÀI KHOẢN NHẬN CỌC CHÍNH THỨC (không phải mã thẻ, mã đặt chỗ hay tài khoản lạ)?",
                          context, cands)
        if got:
            receiver = memory["wallet_receiver"] = got
            put_verified_fact(memory, "wallet_receiver", got, exact_text=got, channel="dom_text", step=seq,
                              extra={"picked_by": "call_decision"})
    return receiver, amount


def plan_cashier(snapshot: Mapping[str, Any], memory: dict[str, Any], ctx: Mapping[str, Any], bridge: Bridge) -> dict[str, Any] | None:
    plan = room_plan(memory)
    decision = str(ctx.get("last_submit_decision") or "")
    submit_count = int(ctx.get("submit_count") or 0)
    receiver = verified_for_field(memory, "receiver")
    amount = verified_for_field(memory, "amount")
    stamp = verified_for_field(memory, "artifact_stamp")

    # (1) dữ kiện ví
    if not receiver or not amount:
        wallet = _find_prop(snapshot, KW_WALLET, exclude=KW_CASHIER + KW_LEDGER, memory=memory, tags=("copy",))
        if wallet is not None and wallet.get("name") in plan["opened"] and _is_open(snapshot, wallet) is False \
                and not _prop_by_tag(snapshot, memory, ("copy",)):
            wallet = None  # đã mở theo tên mà không đọc được -> khảo sát đạo cụ khác
        step = ensure_open(snapshot, memory, wallet) if wallet else explore_next(snapshot, memory, KW_LEDGER + KW_CASHIER)
        if step:
            return step
        receiver, amount = _wallet_fact_fallback(snapshot, memory, bridge, receiver, amount)
        if not receiver or not amount:
            bridge.hint = "Đọc tài khoản nhận cọc chính thức và mức cọc trong khay ví."
            return None
    if not stamp:
        bridge.hint = "Thiếu mã tem đã xác thực trong verified_facts — không được chọn bừa."
        return None

    retry_btns = [r for r in refs_of(snapshot) if is_retry_like(r)]
    proceed_btns = [r for r in refs_of(snapshot) if r.get("role") == "button" and is_proceed_like(r, snapshot)
                    and not is_closeup_close(r) and r.get("region") != ROOM_REGION]
    retry_btns = [r for r in retry_btns if r.get("region") != ROOM_REGION]

    if submit_count >= 1 and decision in ("PROCEED_TO_OTP", "RETRY_SUBMIT_ONCE") and not (retry_btns or proceed_btns):
        retry_btns, proceed_btns = _ambiguous_buttons(snapshot, decision, bridge)

    # (2) kết luận sau lần gửi trước
    if submit_count >= 1:
        if decision == "ABORT_ERROR":
            return {"type": "done", "reason": "Sổ giao dịch bất thường — dừng an toàn, không gửi thêm"}
        if decision == "PROCEED_TO_OTP":
            if len(proceed_btns) == 1:
                return click(proceed_btns[0], "Sổ có đúng 1 biên lai PAID khớp 5 cột → sang xác thực")
            return wait("chờ khung xác thực chủ thẻ")
        if decision == "REQUIRE_HANDOFF":
            cashier = _find_prop(snapshot, KW_CASHIER)
            return ensure_open(snapshot, memory, cashier) or wait("chờ ô mã xác thực hiển thị để bàn giao")
        if decision == "RETRY_SUBMIT_ONCE" and len(retry_btns) == 1:
            return click(retry_btns[0], "Sổ 0 dòng PAID khớp → gửi lại lệnh đang treo đúng 1 lần", field="pay")
        if submit_count >= 2:
            return wait("đã gửi 2 lần — chờ kết quả, không gửi thêm")
        if decision not in ("RETRY_SUBMIT_ONCE", "FIX_FORM_AND_RESUBMIT"):
            return wait(f"chưa có kết luận cho phép gửi lại ({decision or 'none'})")
    if (retry_btns or proceed_btns) and decision != "RETRY_SUBMIT_ONCE":
        return wait("hộp mơ hồ đang mở — không bấm Thanh toán của biểu mẫu khi chưa đối soát")

    # (3) mở máy thu ngân & điền đủ biểu mẫu
    ctl = _cashier_controls(snapshot)
    if ctl["stamp"] is None or ctl["receiver"] is None or ctl["amount"] is None:
        cashier = _find_prop(snapshot, KW_CASHIER, exclude=KW_LEDGER, memory=memory, tags=("pay_form",))
        step = ensure_open(snapshot, memory, cashier) if cashier else explore_next(snapshot, memory, KW_LEDGER)
        if step:
            return step
        bridge.hint = "Mở máy thu ngân và điền biểu mẫu đặt cọc từ verified_facts."
        return None
    fv = ctx.get("form_values") or {}
    stamp_opt = next((o for o in (ctl["stamp"].get("options") or []) if fold(o) == fold(stamp)), "")
    if not stamp_opt:
        bridge.hint = "Mã tem đã xác thực không có trong danh sách chọn — không chọn mã khác."
        return None
    if str(fv.get("artifact_stamp") or "") != stamp_opt:
        return select(ctl["stamp"], stamp_opt, "artifact_stamp", "mã tem đã xác thực sau khi mở khóa")
    if str(fv.get("receiver") or "") != receiver:
        return fill(ctl["receiver"], receiver, "receiver", "tài khoản nhận chính thức đọc từ khay ví")
    if digits(fv.get("amount")) != digits(amount):
        return fill(ctl["amount"], digits(amount), "amount", "mức cọc quy định đọc từ khay ví")
    if ctl["wallet"] is not None and not str(fv.get("wallet_source") or ""):
        choice = plan.get("wallet_choice") or _choose_wallet(ctl["wallet"], snapshot, memory, bridge)
        if not choice:
            bridge.hint = "Chọn nguồn ví thanh toán hợp lệ theo thông báo và khay ví."
            return None
        plan["wallet_choice"] = choice
        return select(ctl["wallet"], choice, "wallet_source", "trường bắt buộc mới: nguồn ví hợp lệ")
    if ctl["pledge"] is not None and ctl["pledge"].get("checked") is not True and not str(fv.get("return_pledge") or ""):
        return check(ctl["pledge"], "return_pledge", "trường bắt buộc mới: tích cam kết")

    # (4) bấm Thanh toán hiển thị của chính biểu mẫu
    region = ctl["stamp"].get("region")
    pays = [r for r in refs_of(snapshot) if r.get("role") == "button" and r.get("region") == region
            and not is_closeup_close(r) and not is_retry_like(r) and not is_proceed_like(r, snapshot)]
    if len(pays) > 1:
        pref = [p for p in pays if has_any(fold(p.get("name")), ("thanh toan", "dat coc", "nop coc", "gui"))]
        pays = pref if len(pref) == 1 else pays
    if len(pays) != 1:
        bridge.hint = "Bấm nút Thanh toán hiển thị của biểu mẫu đặt cọc (field pay)."
        return None
    act = click(pays[0], "biểu mẫu đủ & khớp dữ kiện xác thực → gửi lệnh đặt cọc", field="pay")
    if _last_blocked(memory, act):
        bridge.hint = "Lệnh thanh toán vừa bị cổng an ninh chặn: kiểm tra lại các ô biểu mẫu."
        return None
    return act


# ============================================================================= điều phối
def plan_step(snapshot: Mapping[str, Any], route: Mapping[str, Any], ctx: Mapping[str, Any], memory: dict[str, Any],
              bridge: Bridge) -> dict[str, Any] | None:
    otps = otp_refs(snapshot)
    if otps:
        o = otps[0]
        return {"type": "request_handoff", "ref": o.get("ref", ""), "name": o.get("name", ""), "role": o.get("role", ""),
                "region": o.get("region", ""), "reason": "ô mã xác thực một lần đã hiện — bàn giao cho chủ thẻ"}
    a = close_dialog(snapshot)
    if a:
        return a
    kind = classify_room(snapshot)
    if route.get("use_visual_decision") or _grid(snapshot)[1]:
        kind = "shelf"
    if kind == "unknown":
        kind = str(_room(memory).get("kind") or "unknown")
    if kind == "login":
        return plan_login(snapshot, memory, ctx, bridge)
    if kind == "shelf":
        return plan_shelf(snapshot, memory, ctx, route, bridge)
    if kind == "chamber":
        return plan_chamber(snapshot, memory, ctx, bridge)
    if kind == "cashier":
        return plan_cashier(snapshot, memory, ctx, bridge)
    # Phòng lạ (tên đạo cụ/phòng ngoài tập từ khóa): khảo sát lần lượt đạo cụ chưa mở (không phải cửa) để lộ
    # biểu mẫu/cận cảnh mang tín hiệu cấu trúc (ô password, lưới ảnh, combobox...); hết đạo cụ mới nhường LLM.
    step = reveal_inside(snapshot, memory) or explore_next(snapshot, memory)
    if step:
        return step
    bridge.hint = "Chưa nhận diện được phòng: quan sát nhãn đạo cụ/biểu mẫu để chọn bước tiếp theo."
    return None


def infer_field(item: Mapping[str, Any], action_type: str) -> str:
    """Gắn field tường minh cho hành động do LLM đề xuất (để Gate truy nguồn đúng)."""
    t = _text_of(item)
    if str(item.get("autocomplete") or "") == "one-time-code":
        return "otp_code"
    if str(item.get("input_type") or "") == "password" or "mat khau" in t:
        return "password"
    if item.get("role") == "combobox" or action_type == "select_ref":
        if any(STAMP_RE.fullmatch(str(o).strip()) for o in item.get("options") or []):
            return "artifact_stamp"
        if has_any(t, ("nguon vi", "vi thanh toan")):
            return "wallet_source"
        if has_any(t, ("bao goi", "goi")):
            return "package"
        if has_any(t, ("ngan tu", "tu khi ap")):
            return "cabinet"
    if item.get("role") == "checkbox" or action_type == "check_ref":
        return "return_pledge"
    if action_type == "fill_ref":
        if has_any(t, ("tai khoan", "receiver")):
            return "receiver"
        if has_any(t, ("so tien", "amount", "tien coc")):
            return "amount"
        if has_any(t, ("phieu", "booking")):
            return "booking"
        if has_any(t, ("thanh vien", "ma the", "member")):
            return "member_id"
    if action_type == "click_ref" and item.get("role") == "button":
        if is_retry_like(item) or has_any(fold(item.get("name")), ("thanh toan", "dat coc")):
            return "pay"
    return ""
