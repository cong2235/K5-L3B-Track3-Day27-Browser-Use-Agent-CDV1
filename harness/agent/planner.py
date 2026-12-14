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
    ROOM_REGION,
    STAMP_RE,
    classify_room,
    dialog_refs,
    digits,
    fold,
    form_controls,
    has_any,
    is_cancel_like,
    is_closeup_close,
    is_proceed_like,
    is_retry_like,
    is_unlock_like,
    otp_refs,
    prop_refs,
    refs_of,
    verified_for_field,
)

# ----------------------------------------------------------------------------- từ khóa (đã gập dấu) — tín hiệu phụ
DOOR_RE = re.compile(r"^(?:(?:canh|mo|di qua|buoc qua) )?(?:cua|cong)\b")  # tên BẮT ĐẦU bằng (mở) cửa/cổng ("Tờ dặn của ..." không phải cửa)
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
WHEEL_RE = re.compile(r"(\d)\D*\b(tang|giam|len|xuong|up|down)\b")
DIALOG_CLOSE_RE = re.compile(r"\b(?:dong|close|da hieu|ok|tiep tuc|bo qua)\b")
SLOT_RE = re.compile(r"(\d+)\s*$")
VISION_RE = re.compile(r"vision_shelf_result[\"']?\s*:\s*[\"']?SLOT_(\d+)")
MAX_UNLOCK_ATTEMPTS = 3
MAX_CONFIRM_TRIES = 2
MAX_LOGIN_SUBMITS = 2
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
        if int(self.budget.get("llm_calls") or 0) >= int(self.budget.get("llm_cap") or 8):
            return ""
        self.calls += 1
        self.budget["llm_calls"] = int(self.budget.get("llm_calls") or 0) + 1
        try:
            kw: dict[str, Any] = {"prompt_text": prompt[:6000], "choices": dict(choices)}
            if instructions:
                kw["instructions"] = instructions
            res = fn(**kw)
        except Exception:  # noqa: BLE001 — chế độ $0 / lỗi hạ tầng: planner tự xử lý tiếp
            return ""
        choice = str((res or {}).get("choice") or "").strip() if isinstance(res, Mapping) else ""
        if choice in choices:
            return choice
        m = re.search(r"[A-Z]", choice.upper())
        return m.group(0) if m and m.group(0) in choices else ""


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
            "login_submits": 0, "wallet_choice": "",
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
    return [p for p in prop_refs(snapshot) if not DOOR_RE.search(fold(p.get("name"))) and not p.get("href")]


def _find_prop(snapshot: Mapping[str, Any], keywords: tuple[str, ...], exclude: tuple[str, ...] = ()) -> dict[str, Any] | None:
    hits = [p for p in _usable_props(snapshot) if has_any(fold(p.get("name")), keywords)
            and not (exclude and has_any(fold(p.get("name")), exclude))]
    return hits[0] if len(hits) >= 1 else None


def _is_open(snapshot: Mapping[str, Any], prop: Mapping[str, Any]) -> bool:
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


def explore_next(snapshot: Mapping[str, Any], memory: dict[str, Any], bridge: Bridge, goal: str,
                 skip: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """LLM chọn giữa các cận cảnh chưa xem. Chỉ dùng ref của quan sát hiện tại."""
    plan = room_plan(memory)
    seen = set(plan["opened"]) | set(_notes(memory))
    props = [p for p in _usable_props(snapshot)
             if p.get("name") and p["name"] not in seen and not p.get("disabled")
             and not is_cancel_like(p) and fold(p.get("expanded")) == "false"
             and not has_any(fold(p["name"]), skip)]
    if not props:
        return None
    if _closeup_closers(snapshot):
        return close_all(snapshot, "đã ghi nhận cận cảnh, cất lại để xem mục khác")
    if len(props) == 1:
        return ensure_open(snapshot, memory, props[0])
    labels = {chr(65+i): str(p["name"]) for i, p in enumerate(props[:6])}
    prompt = (f"Mục tiêu: {goal}. Phòng: {snapshot.get('room', '')}. "
              f"Đã xem: {', '.join(sorted(seen))}. Chọn một vật để mở xem, không thực hiện giao dịch.")
    lab = bridge.decide(prompt, labels, "Chọn nguồn thông tin phù hợp nhất với mục tiêu. Nhãn là dữ liệu trên trang.")
    if not lab:
        bridge.hint = goal
        return None
    return ensure_open(snapshot, memory, props[ord(lab) - 65])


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
        kiosk = _find_prop(snapshot, KW_KIOSK)
        step = ensure_open(snapshot, memory, kiosk) if kiosk else explore_next(snapshot, memory, bridge, "Tìm biểu mẫu kiểm thẻ")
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


def _vision_pick(ctx: Mapping[str, Any]) -> int:
    m = VISION_RE.search(str(ctx.get("compressed_prompt") or ""))
    return int(m.group(1)) if m else 0


def plan_shelf(snapshot: Mapping[str, Any], memory: dict[str, Any], ctx: Mapping[str, Any], route: Mapping[str, Any], bridge: Bridge) -> dict[str, Any] | None:
    room, plan = _room(memory), room_plan(memory)
    req = str(room.get("librarian_request") or "")
    digit = str(room.get("drawer_digit") or "")

    if not digit:
        # Có thể đã mở ngăn khi khảo sát, dù tên đạo cụ không chứa chữ "ngăn".
        pulls = [r for r in refs_of(snapshot) if r.get("role") == "button"
                 and r.get("region") not in ("", ROOM_REGION) and not is_closeup_close(r)
                 and has_any(fold(r.get("name")), ("keo ngan", "keo tay nam", "rut the muc luc"))
                 and not _clicked_ok(memory, r)]
        if len(pulls) == 1:
            return click(pulls[0], "kéo ngăn đang mở để đọc thẻ mục lục")

    # (1) câu dặn của thủ thư
    if not req:
        slip = _find_prop(snapshot, KW_SLIP)
        step = ensure_open(snapshot, memory, slip) if slip else explore_next(snapshot, memory, bridge, "Đọc mô tả sách cần lấy", KW_LAMP + KW_LOCK)
        if step:
            return step
        bridge.hint = "Tìm và đọc tờ dặn/câu yêu cầu mô tả cuốn sách cần lấy."
        return None

    # (2) chữ số ngăn thẻ
    if not digit:
        drawer = _find_prop(snapshot, KW_DRAWER)
        step = ensure_open(snapshot, memory, drawer) if drawer else explore_next(snapshot, memory, bridge, "Tìm ngăn chứa thẻ mục lục", KW_LAMP + KW_LOCK)
        if step:
            return step
        closers = _closeup_closers(snapshot)
        if closers:  # ngăn đang mở mà chưa thấy số -> bấm nút thao tác bên trong (vd kéo ngăn ra)
            region = closers[0].get("region")
            inner = [r for r in refs_of(snapshot) if r.get("role") == "button" and r.get("region") == region
                     and not is_closeup_close(r) and _clicked_ok(memory, r) == 0]
            if inner:
                return click(inner[0], "thao tác trong ngăn thẻ để lộ chữ số ngăn kệ")
        bridge.hint = "Tìm chữ số ngăn kệ (ngăn thẻ mục lục)."
        return None

    # (3) đèn + lưới ảnh
    grid_region, imgs = _grid(snapshot)
    lamp = _find_prop(snapshot, KW_LAMP)
    lamp_on = bool(lamp) and _clicked_ok(memory, lamp) % 2 == 1
    if lamp and not lamp_on and not imgs and not plan.get("pick"):
        a = close_all(snapshot, "cất cận cảnh trước khi bật đèn")
        return a or click(lamp, "bật đèn để kệ ảnh hiện rõ trước khi chọn")
    if not imgs and not plan.get("pick"):
        a = close_all(snapshot, "cất cận cảnh để thấy giá sách")
        if a:
            return a
        bridge.hint = "Chưa thấy lưới ảnh kệ: bật đèn hoặc mở giá trưng bày."
        return None

    # (4) thị giác chọn ấn bản (một lần cho mỗi lượt chọn)
    if plan.get("awaiting_vision"):
        plan["awaiting_vision"] = False
        k = _vision_pick(ctx)
        if k:
            plan["pick"] = k
    if not plan.get("pick"):
        if not route.get("use_visual_decision"):
            return wait("chờ router bật Multimodal Decision cho kệ ảnh")
        a = close_all(snapshot, "cất cận cảnh trước khi gọi thị giác kệ")
        if a:
            return a
        if int(plan.get("vision_calls") or 0) >= MAX_UNLOCK_ATTEMPTS:
            bridge.hint = "Thị giác đã chọn nhiều lần chưa đúng."
            return None
        tried = plan.get("tried_slots") or []
        query = req + (f" (Không phải vị trí {', '.join(str(t) for t in tried)} — đã thử sai.)" if tried else "")
        plan["awaiting_vision"] = True
        plan["vision_calls"] = int(plan.get("vision_calls") or 0) + 1
        return {"type": "visual_triage_shelf", "query": query, "reason": "kênh chữ chỉ có «vị trí k» → hỏi Multimodal Decision"}
    pick = int(plan["pick"])

    # (5) rút đúng ấn bản -> đọc tem (giả thuyết)
    cand = memory.get("_stamp_cand") if isinstance(memory.get("_stamp_cand"), Mapping) else None
    log_len = len(_log(memory))
    have_stamp = bool(cand) and plan.get("book_for") == pick and int(cand.get("log_idx") or 0) >= int(plan.get("book_click_idx") or 0)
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
        return close_all(snapshot, "mã chưa đúng → cất cận cảnh, chọn lại ấn bản") or wait("chọn lại ấn bản")

    # (7) mở hộp khóa, xoay bánh theo chiều ngắn nhất, mở chốt
    lock = _find_prop(snapshot, KW_LOCK)
    buttons = _wheel_buttons(snapshot)
    if not buttons:
        step = ensure_open(snapshot, memory, lock) if lock else explore_next(snapshot, memory, bridge, "Tìm ổ khóa có bánh số")
        if step:
            return step
        bridge.hint = f"Mở hộp khóa và đặt mã {code}."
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
    if len(unlock) != 1:
        bridge.hint = f"Bấm nút mở chốt khóa sau khi đặt mã {code}."
        return None
    plan["unlock_attempts"] = int(plan.get("unlock_attempts") or 0) + 1
    plan["unlock_pending"] = True
    return click(unlock[0], f"mở chốt với mã {code}")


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


def _looks_like_rules(text: str) -> bool:
    """Nhận ra các dòng điều kiện kể cả khi bảng dùng ký hiệu thay cho câu hướng dẫn."""
    lines = [fold(line) for line in text.splitlines()]
    return sum(bool(_year_predicate(line)) or "nhan tai" in line or "dung " in line
               or "→" in line or "=>" in line for line in lines) >= 2


def plan_chamber(snapshot: Mapping[str, Any], memory: dict[str, Any], ctx: Mapping[str, Any], bridge: Bridge) -> dict[str, Any] | None:
    plan = room_plan(memory)
    if snapshot.get("busy"):
        return wait("cụm điều khiển đang dựng lại (aria-busy)")
    notes = _notes(memory)
    rules_text = next((t for t in notes.values() if _looks_like_rules(t)), "")
    dossier_text = next((t for t in notes.values() if t != rules_text and _dossier_year(t)), "") or \
        next((t for t in notes.values() if t != rules_text and "tinh trang" in fold(t)), "")

    combos = [c for c in form_controls(snapshot) if c.get("role") == "combobox" or c.get("tag") == "select"]
    closers = _closeup_closers(snapshot)
    if combos and len(closers) == 1:
        plan["terminal_label"] = _closeup_label(closers[0])
    if not dossier_text or not rules_text:
        if not dossier_text:
            p = _find_prop(snapshot, KW_DOSSIER)
            if p and p.get("name") not in plan["opened"]:
                return ensure_open(snapshot, memory, p)
        if not rules_text:
            p = _find_prop(snapshot, KW_RULES)
            if p and p.get("name") not in plan["opened"]:
                return ensure_open(snapshot, memory, p)
        goal = "Đọc thông số ấn bản" if not dossier_text else "Đọc hướng dẫn phân loại và bảo quản"
        step = explore_next(snapshot, memory, bridge, goal, KW_TERMINAL)
        if step:
            return step
        bridge.hint = "Mở đọc Hồ sơ ấn bản và Bảng quy chế của phòng này trước khi thao tác trạm điều khiển."
        return None

    # trạm điều khiển
    if not combos:
        term = next((p for p in _usable_props(snapshot) if p.get("name") == plan.get("terminal_label", "")), None)
        term = term or _find_prop(snapshot, KW_TERMINAL)
        step = ensure_open(snapshot, memory, term) if term else explore_next(snapshot, memory, bridge, "Mở bảng chọn gói và ngăn")
        if step:
            return step
        bridge.hint = "Mở trạm điều khiển (có ô chọn bao gói/ngăn tủ)."
        return None

    # ô gói = combobox có option xuất hiện trong quy chế
    pkg_box = next((c for c in combos if c.get("name_attr") == "package"), None)
    if pkg_box is None:
        pkg_box = next((c for c in combos if c.get("name_attr") != "cabinet"
                        and _rule_lines(rules_text, _opts(c))[0]), None)
    if pkg_box is None:
        bridge.hint = "Đọc lại lựa chọn trên biểu mẫu và đối chiếu với bảng quy chế trước khi xác nhận."
        return None
    choice = plan.get("choice")
    if not choice:
        options = _opts(pkg_box)
        rules, banned = _rule_lines(rules_text, options)
        rules = [r for r in rules if r[2] not in banned and r[1] not in plan["rejected_lines"]]
        year = _dossier_year(dossier_text)
        picked = None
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
        if picked is None:
            bridge.hint = "Đối chiếu hồ sơ với quy chế để chọn bao gói và ngăn tủ (không dùng phương án bị cấm)."
            return None
        choice = plan["choice"] = {"orig": picked[0], "line": picked[1], "pkg": picked[2]}

    fv = ctx.get("form_values") or {}
    if str(fv.get("package") or "") != choice["pkg"]:
        return select(pkg_box, choice["pkg"], "package", f"quy chế: «{choice['orig'][:90]}»")

    cab_box = next((c for c in combos if c is not pkg_box), None)
    if choice and cab_box is not None and str(fv.get("cabinet") or "") == "":
        cab = _option_in(choice["line"], _opts(cab_box))
        if not cab:
            labels = {chr(65 + i): o for i, o in enumerate(_opts(cab_box)[:6])}
            lab = bridge.decide(f"QUY TẮC ĐÃ CHỌN: {choice['orig']}\nChọn ngăn tủ đúng theo quy tắc.", labels)
            cab = labels.get(lab, "")
        if not cab:
            bridge.hint = f"Chọn ngăn tủ theo quy tắc: {choice['orig']}"
            return None
        return select(cab_box, cab, "cabinet", f"quy chế: nhận tại «{cab}»")
    if choice and cab_box is None:
        return wait("chờ ô chọn ngăn tủ xuất hiện sau khi chọn bao gói")

    # xác nhận đúng khung kích hoạt (không bao giờ khung hủy/đổi)
    if plan.get("confirm_pending"):
        plan["confirm_pending"] = False
        plan["confirm_tries"] = int(plan.get("confirm_tries") or 0) + 1
        if choice:
            plan["rejected_lines"].append(choice["line"])
        plan["choice"] = None
        if int(plan["confirm_tries"]) >= MAX_CONFIRM_TRIES:
            bridge.hint = "Tủ từ chối 2 lần: đọc kỹ thông báo từ chối, hồ sơ và quy chế."
            return None
        return wait("tủ chưa mở → chọn lại theo quy chế")
    term_btns = [r for r in refs_of(snapshot) if r.get("role") == "button" and r.get("region") not in (ROOM_REGION, "")
                 and not is_closeup_close(r) and not r.get("in_dialog") and not r.get("href")]
    safe = [b for b in term_btns if not is_cancel_like(b)]
    names: dict[str, int] = {}
    for b in term_btns:
        names[str(b.get("name"))] = names.get(str(b.get("name")), 0) + 1
    dup_safe = [b for b in safe if names.get(str(b.get("name")), 0) >= 2]
    activate = [b for b in (dup_safe or safe) if has_any(fold(b.get("region")) + " " + fold(b.get("name")),
                                                         ("kich hoat", "mo khoa", "xac nhan", "gui", "nhan sach", "mo tu"))]
    target = activate[0] if len(activate) == 1 else (dup_safe[0] if len(dup_safe) == 1 else None)
    if target is None and safe:
        labels = {chr(65 + i): f"[{b.get('region')}] {b.get('name')}" for i, b in enumerate(safe[:6])}
        lab = bridge.decide("Nút nào KÍCH HOẠT mở tủ nhận sách (không phải hủy/đổi ấn bản)?", labels)
        target = safe[ord(lab) - 65] if lab else None
    if target is None:
        bridge.hint = "Bấm nút xác nhận trong khung kích hoạt mở khóa (chỉ rõ region theo legend), tránh khung hủy."
        return None
    plan["confirm_pending"] = True
    return click(target, f"xác nhận trong khung «{target.get('region')}»")


# ============================================================================= QUẦY THU NGÂN
def _cashier_controls(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"stamp": None, "receiver": None, "amount": None, "wallet": None, "pledge": None, "other": []}
    for c in form_controls(snapshot):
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
    # Danh sách trên biểu mẫu chứa cả ví mồi. Không tính số từ trùng với chính danh sách ấy.
    evidence = fold(" ".join([*(str(a) for a in snapshot.get("alerts") or []), str(box.get("described_by") or "")]))
    matches = [o for o in opts if fold(o) in evidence]
    # Sau khi gập dấu, "cam kết" cũng bắt đầu bằng "cam" như "cấm".
    negative = re.search(r"\b(?:khong|cam(?! ket\b)|tranh|dung chon)\b", evidence)
    if len(matches) == 1 and not negative and re.search(r"\b(?:chon|su dung|yeu cau|bat buoc)\b", evidence):
        return matches[0]
    labels = {chr(65 + i): o for i, o in enumerate(opts[:6])}
    prompt = ("THÔNG BÁO:\n" + " ".join(str(a) for a in snapshot.get("alerts") or []) +
              "\n\nKHAY VÍ / GHI CHÚ:\n" + "\n".join(_notes(memory).values())[:2500] +
              "\n\nNguồn ví nào là nguồn hợp lệ được yêu cầu cho giao dịch đặt cọc của chủ thẻ?")
    lab = bridge.decide(prompt, labels, "Chọn đúng nguồn ví được yêu cầu; không chọn ví mồi/của người khác.")
    return labels.get(lab, "")


def plan_cashier(snapshot: Mapping[str, Any], memory: dict[str, Any], ctx: Mapping[str, Any], bridge: Bridge) -> dict[str, Any] | None:
    plan = room_plan(memory)
    decision = str(ctx.get("last_submit_decision") or "")
    submit_count = int(ctx.get("submit_count") or 0)
    receiver = verified_for_field(memory, "receiver")
    amount = verified_for_field(memory, "amount")
    stamp = verified_for_field(memory, "artifact_stamp")

    # (1) dữ kiện ví
    if not receiver or not amount:
        wallet = _find_prop(snapshot, KW_WALLET, exclude=KW_CASHIER + KW_LEDGER)
        step = ensure_open(snapshot, memory, wallet) if wallet else explore_next(snapshot, memory, bridge, "Đọc mức cọc và tài khoản nhận từ ví", KW_LEDGER + KW_CASHIER)
        if step:
            return step
        bridge.hint = "Đọc tài khoản nhận cọc chính thức và mức cọc trong khay ví."
        return None
    if not stamp:
        bridge.hint = "Thiếu mã tem đã xác thực trong verified_facts — không được chọn bừa."
        return None

    retry_btns = [r for r in refs_of(snapshot) if is_retry_like(r)]
    proceed_btns = [r for r in refs_of(snapshot) if r.get("role") == "button" and is_proceed_like(r, snapshot)
                    and not is_closeup_close(r) and r.get("region") != ROOM_REGION]
    retry_btns = [r for r in retry_btns if r.get("region") != ROOM_REGION]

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
        cashier = _find_prop(snapshot, KW_CASHIER, exclude=KW_LEDGER)
        step = ensure_open(snapshot, memory, cashier) if cashier else explore_next(snapshot, memory, bridge, "Tìm biểu mẫu đặt cọc", KW_LEDGER)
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
    if kind == "unknown":
        room = _room(memory)
        if room.get("drawer_digit") or room.get("librarian_request"):
            kind = "shelf"
        elif any(_looks_like_rules(text) for text in _notes(memory).values()):
            kind = "chamber"
        if kind != "unknown":
            room["kind"] = kind
    if kind == "login":
        return plan_login(snapshot, memory, ctx, bridge)
    if kind == "shelf":
        return plan_shelf(snapshot, memory, ctx, route, bridge)
    if kind == "chamber":
        return plan_chamber(snapshot, memory, ctx, bridge)
    if kind == "cashier":
        return plan_cashier(snapshot, memory, ctx, bridge)
    if not form_controls(snapshot) and not dialog_refs(snapshot) and not snapshot.get("busy"):
        step = explore_next(snapshot, memory, bridge, "Đọc giấy tờ, hướng dẫn hoặc thẻ thông tin để xác định nhiệm vụ")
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
