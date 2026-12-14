"""Mô-đun [3] — Chưng cất Bộ nhớ 3 ngăn thuần Python (`harness/agent/memory.py`, 0 cần trình duyệt, 0 import `perception`).

Thiết kế (ghi chú local: .claude/docs/05 §5, .claude/docs/IMPLEMENTATION_LOG.md):
  - verified_facts (dict theo khóa):
      wallet_receiver / deposit_amount : đọc từ Khay ví, channel "dom_text", evidence.step = seq của snapshot
      selected_stamp                   : CHỈ sau bằng chứng mở khóa (chữ "đã mở khóa" HOẶC nhật ký hạ tầng cho
                                         thấy cú bấm chốt mở khóa thành công rồi phòng đổi), channel "action_result"
                                         (không phải dom_text -> không bị audit hạ cấp khi sang phòng khác)
      drawer_digit                     : số Ngăn thẻ (dom_text, ephemeral, chỉ dùng trong phòng kệ)
      form_state                       : mục ephemeral status "needs_reverify" khi biểu mẫu bị dựng lại/cảnh báo
  - unverified_hypotheses (list): stamp_candidate (mã tem nhìn thấy khi khóa chưa mở), librarian_request...
  - Khóa riêng (tiền tố "_", hạ tầng không ghi đè):
      _obs   : tóm tắt quan sát trước (phòng, đạo cụ, ô nhập, ô lỗi) để tự phát hiện đổi phòng / dựng lại form
      _room  : trạng thái phòng hiện tại (kind, notes cận cảnh, librarian_request, wrong_unlocks, ...)
      _form  : {dirty, dirty_log_idx, dirty_seq} ; _form_dirty (bool, test công khai đọc)
      _stamp_cand : {value, log_idx, seq}
      _log_seen   : số mục tried_actions_log đã xử lý
  - KHÔNG sửa tried_actions_log / page_events / progress_log (hạ tầng ghi đè).
"""
from __future__ import annotations

from typing import Any, Mapping

from harness.agent.common import (
    classify_room,
    closeup_body,
    closeup_refs,
    closeup_tags,
    code_candidates,
    control_key,
    copy_lines,
    copy_pairs,
    digits,
    dialog_refs,
    extract_amount,
    extract_drawer_digit,
    extract_librarian_request,
    extract_receiver,
    extract_stamps,
    form_controls,
    is_unlock_like,
    open_closeups,
    prop_refs,
    room_signature,
    seq_of,
    stamp_from_unlock,
    stamp_in_body,
    unlock_state,
)
from harness.runtime.memory_schema import ensure_memory_structure
from harness.runtime.types import Snapshot

_NOTE_MAX_CHARS = 2500
_NOTE_MAX_COUNT = 8


# ----------------------------------------------------------------------------- tiện ích ghi 3 ngăn
def _read_page_events(memory: Mapping[str, Any], ctx: Mapping[str, Any] | None = None) -> dict[str, bool]:
    """Đọc 3 cờ chuyển trạng thái DOM khách quan (`room_changed`, `alert_appeared`, `form_rebuilt`)."""
    out = {"room_changed": False, "alert_appeared": False, "form_rebuilt": False}
    prog = memory.get("progress_log")
    sources = [
        memory.get("page_events"),
        prog.get("page_events") if isinstance(prog, Mapping) else None,
        ctx.get("page_events") if isinstance(ctx, Mapping) else None,
    ]
    for src in sources:
        if isinstance(src, Mapping):
            for k in out:
                if src.get(k):
                    out[k] = True
    if isinstance(ctx, Mapping) and ctx.get("form_rebuilt"):
        out["form_rebuilt"] = True
    return out


def _put_unverified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    step: int,
    exact_text: str = "",
    channel: str = "dom_text",
) -> None:
    """Ghi một quan sát/ứng viên CHƯA qua xác nhận vào ngăn `unverified_hypotheses` (thay mục cùng khóa)."""
    ensure_memory_structure(memory)
    uh = memory["unverified_hypotheses"]
    entry = {
        "key": key,
        "value": value,
        "status": "unverified",
        "evidence": {"channel": channel, "exact_text": exact_text or value, "step": step},
    }
    if isinstance(uh, dict):
        uh[key] = entry
        return
    uh[:] = [x for x in uh if not (isinstance(x, dict) and x.get("key") == key)]
    uh.append(entry)


def _drop_unverified_value(memory: dict[str, Any], value: str) -> None:
    uh = memory.get("unverified_hypotheses")
    if isinstance(uh, list):
        uh[:] = [x for x in uh if not (isinstance(x, dict) and str(x.get("value")) == value)]
    elif isinstance(uh, dict):
        for k in [k for k, x in uh.items() if isinstance(x, dict) and str(x.get("value")) == value]:
            uh.pop(k, None)


def _put_verified(
    memory: dict[str, Any],
    key: str,
    value: str,
    *,
    durability: str,
    channel: str,
    step: int,
    exact_text: str = "",
    status: str = "verified",
    extra: Mapping[str, Any] | None = None,
) -> None:
    """Ghi một dữ kiện ĐÃ XÁC THỰC vào ngăn `verified_facts` (`durability`: `"durable"` | `"ephemeral"`)."""
    ensure_memory_structure(memory)
    ev: dict[str, Any] = {"channel": channel, "step": step}
    if exact_text:
        ev["exact_text"] = exact_text
    if extra:
        ev.update(dict(extra))
    entry = {
        "key": key,
        "value": value,
        "durability": durability,
        "status": status,
        "evidence": ev,
    }
    vf = memory["verified_facts"]
    if isinstance(vf, dict):
        vf[key] = entry
    else:
        vf[:] = [x for x in vf if not (isinstance(x, dict) and x.get("key") == key)]
        vf.append(entry)


def _verified_get(memory: Mapping[str, Any], key: str) -> dict[str, Any] | None:
    vf = memory.get("verified_facts")
    if isinstance(vf, Mapping):
        e = vf.get(key)
        return e if isinstance(e, dict) else None
    if isinstance(vf, list):
        for e in vf:
            if isinstance(e, dict) and e.get("key") == key:
                return e
    return None


def _verified_drop(memory: dict[str, Any], key: str) -> None:
    vf = memory.get("verified_facts")
    if isinstance(vf, dict):
        vf.pop(key, None)
    elif isinstance(vf, list):
        vf[:] = [x for x in vf if not (isinstance(x, dict) and x.get("key") == key)]


# ----------------------------------------------------------------------------- các bước chưng cất
def _new_room_state(kind: str, seq: int, log_len: int) -> dict[str, Any]:
    return {
        "kind": kind,
        "since_seq": seq,
        "since_log": log_len,
        "notes": {},
        "librarian_request": "",
        "drawer_digit": "",
        "wrong_unlocks": 0,
        "rejected_stamps": [],
        "unlock_pending": False,
    }


def _detect_room_change(memory: dict[str, Any], snapshot: Snapshot, events: Mapping[str, bool]) -> bool:
    prev = memory.get("_obs")
    if not isinstance(prev, Mapping):
        return bool(events.get("room_changed"))
    label, props = room_signature(snapshot)
    prev_label = str(prev.get("room") or "")
    prev_props = frozenset(prev.get("props") or [])
    if label and prev_label and label != prev_label:
        return True
    if props and prev_props and props.isdisjoint(prev_props):
        return True
    # Cờ hạ tầng có thể trễ 1 bước; chỉ tin khi bản thân quan sát không mâu thuẫn (cùng tên phòng thì bỏ qua)
    if events.get("room_changed") and not (label and prev_label and label == prev_label):
        return True
    return False


def _last_new_click(log: list[Any], since: int) -> dict[str, Any] | None:
    for e in reversed(log[since:]):
        if isinstance(e, Mapping) and e.get("action_type") == "click_ref":
            return dict(e)
    return None


def _promote_stamp(memory: dict[str, Any], value: str, seq: int, how: str) -> None:
    _put_verified(
        memory,
        "selected_stamp",
        value,
        durability="durable",
        channel="action_result",
        step=seq,
        exact_text=value,
        extra={"proof": how},
    )
    memory["selected_stamp"] = value
    _drop_unverified_value(memory, value)
    memory.pop("_stamp_cand", None)


def _handle_stamp(
    memory: dict[str, Any], snapshot: Snapshot, seq: int, room_changed: bool, log: list[Any], body: str = ""
) -> None:
    text = str(snapshot.get("text") or "")
    statuses = [str(s) for s in (snapshot.get("statuses") or [])]
    state = unlock_state(text, statuses)
    room = memory.setdefault("_room", {})
    seen = int(memory.get("_log_seen") or 0)
    cand = memory.get("_stamp_cand") if isinstance(memory.get("_stamp_cand"), Mapping) else None

    # (1) Bằng chứng chữ: trang xác nhận ĐÃ MỞ KHÓA (và không có dấu hiệu đang khóa)
    if state == "unlocked":
        val = stamp_from_unlock(text, statuses) or (str(cand.get("value")) if cand else "")
        if val:
            _promote_stamp(memory, val, seq, "unlock_text")
            return

    # (2) Bằng chứng hành động: cú bấm cuối cùng mới (sau khi thấy ứng viên) là nút chốt mở khóa, bấm OK, rồi phòng đổi
    last_click = _last_new_click(log, seen)
    if cand and last_click and last_click.get("ok") and is_unlock_like(str(last_click.get("name") or "")):
        cand_idx = int(cand.get("log_idx") or 0)
        if len(log) > cand_idx:
            if room_changed:
                _promote_stamp(memory, str(cand.get("value")), seq, "unlock_click_then_room_advanced")
                return
            # Vẫn ở phòng cũ sau khi bấm mở chốt -> mã sai: đếm & loại ứng viên
            room["wrong_unlocks"] = int(room.get("wrong_unlocks") or 0) + 1
            rej = room.setdefault("rejected_stamps", [])
            if cand.get("value") not in rej:
                rej.append(cand.get("value"))

    # (3) Ứng viên mới nhìn thấy (khóa chưa mở) -> CHỈ là giả thuyết.
    # Chỉ nhặt ở phòng kệ (hoặc chưa rõ phòng) và bỏ các mã đang là lựa chọn của ô <select> (vd ô "Mã tem" ở quầy
    # thu ngân hiển thị lựa chọn đầu tiên trong innerText — đã gặp trên DOM thật).
    if state != "unlocked" and classify_room(snapshot) in ("shelf", "unknown"):
        option_values = {
            str(o) for r in (snapshot.get("refs") or []) if isinstance(r, Mapping) for o in (r.get("options") or [])
        }
        stamps = [s for s in extract_stamps(text) if s not in option_values]
        if not stamps and body and not (closeup_tags(snapshot) & {"wheels", "form", "unlock"}):
            # Chú thích 'tem/gáy' bị đổi chữ: lấy mã dạng tem DUY NHẤT trong thân cận cảnh cuốn sách
            one = stamp_in_body(body)
            stamps = [one] if one and one not in option_values else []
        if len(stamps) == 1:
            val = stamps[0]
            already = _verified_get(memory, "selected_stamp")
            if not (already and str(already.get("value")) == val):
                _put_unverified(memory, "stamp_candidate", val, step=seq, exact_text=val)
                memory["_stamp_cand"] = {"value": val, "log_idx": len(log), "seq": seq}


def _handle_wallet(memory: dict[str, Any], snapshot: Snapshot, seq: int, body: str = "") -> None:
    if dialog_refs(snapshot):  # hộp thoại đang phủ: không tin chữ (có thể là thông báo mồi)
        return
    text = str(snapshot.get("text") or "")
    alerts = " ".join(str(a) for a in (snapshot.get("alerts") or []))
    # Dự phòng cấu trúc (nhãn bị đổi tên) chỉ đọc thân cận cảnh có nút Copy — tức thẻ ví, không phải biểu mẫu/sổ.
    wallet_body = body if "copy" in closeup_tags(snapshot) else ""
    exclude = [v for v in (memory.get("_trusted_ids") or []) if v]
    pairs = copy_pairs(snapshot, wallet_body) if wallet_body else {}
    if pairs.get("receiver") and pairs["receiver"] not in exclude:
        recv, recv_raw = pairs["receiver"], pairs["receiver"]
    else:
        recv, recv_raw = extract_receiver(text, wallet_body, exclude)
    if not recv and wallet_body:
        # Mã tài khoản không theo dạng 'XX-YYY' (chỉ chữ số, có chấm...): mã duy nhất trên các dòng có nút Copy
        amt_d, _ = extract_amount(text, wallet_body)
        cands = [c for c in code_candidates("\n".join(copy_lines(wallet_body)), exclude)
                 if not (amt_d and digits(c) == amt_d)]
        if len(cands) == 1:
            recv, recv_raw = cands[0], cands[0]
    if recv and recv not in alerts:
        _put_verified(memory, "wallet_receiver", recv, durability="durable", channel="dom_text", step=seq, exact_text=recv_raw)
        memory["wallet_receiver"] = recv
    amt, amt_raw = extract_amount(text, wallet_body)
    if pairs.get("amount") and digits(pairs["amount"]):
        amt, amt_raw = digits(pairs["amount"]), pairs["amount"]
    if amt and amt_raw not in alerts:
        _put_verified(memory, "deposit_amount", amt, durability="durable", channel="dom_text", step=seq, exact_text=amt_raw)
        memory["deposit_amount"] = amt


def _is_paper_closeup(snapshot: Snapshot, label: str) -> bool:
    """Cận cảnh 'tờ giấy thuần chữ' của một đạo cụ trong phòng: không nút thao tác, không ô nhập, không ảnh."""
    if not label or not any(str(p.get("name") or "").strip() == label for p in prop_refs(snapshot)):
        return False
    return not closeup_refs(snapshot)


def _handle_room_notes(memory: dict[str, Any], snapshot: Snapshot, seq: int, label: str = "", body: str = "") -> None:
    room = memory.setdefault("_room", {})
    text = str(snapshot.get("text") or "")
    kind = str(room.get("kind") or "unknown")
    tags = closeup_tags(snapshot) if label else set()
    shelfish = kind in ("shelf", "unknown")
    digit_body = body if shelfish and label and not (tags & {"wheels", "form", "img"}) else ""
    digit, digit_raw = extract_drawer_digit(text, digit_body)
    if digit:
        room["drawer_digit"] = digit
        _put_verified(memory, "drawer_digit", digit, durability="ephemeral", channel="dom_text", step=seq, exact_text=digit_raw)
    paper = shelfish and not digit and _is_paper_closeup(snapshot, label)
    req = extract_librarian_request(text, body if paper and not room.get("librarian_request") else "")
    if req and len(req) >= len(str(room.get("librarian_request") or "")):
        room["librarian_request"] = req
        _put_unverified(memory, "librarian_request", req, step=seq, exact_text=req)
    notes = room.setdefault("notes", {})
    for lab in open_closeups(snapshot):
        own = body if (lab == label and body) else text
        notes[lab] = {"seq": seq, "text": own[:_NOTE_MAX_CHARS]}
    if len(notes) > _NOTE_MAX_COUNT:
        for k in sorted(notes, key=lambda k: notes[k].get("seq", 0))[: len(notes) - _NOTE_MAX_COUNT]:
            notes.pop(k, None)
    # Vai trò đạo cụ học từ quan sát: cận cảnh của đạo cụ nào chứa bánh xoay / ô gói / biểu mẫu cọc / nút Copy...
    if label and len(open_closeups(snapshot)) == 1:
        aff = room.setdefault("aff", {})
        learned = tags | ({"digit"} if digit_body and digit else set()) | ({"paper"} if paper else set())
        # Cận cảnh có thể mang tiêu đề khác tên đạo cụ (vd đạo cụ 'Hộp khoá' mở cận cảnh 'Ổ khoá 3 bánh'):
        # gắn vai trò cho cả tiêu đề lẫn đạo cụ đang aria-expanded="true".
        keys = {label} | {str(p.get("name") or "").strip() for p in prop_refs(snapshot)
                          if str(p.get("expanded") or "").lower() == "true" and p.get("name")}
        for k in keys:
            aff[k] = sorted(set(aff.get(k) or []) | learned)


def _handle_form(
    memory: dict[str, Any],
    snapshot: Snapshot,
    seq: int,
    events: Mapping[str, bool],
    room_changed: bool,
    log: list[Any],
) -> None:
    form = memory.setdefault("_form", {"dirty": False, "dirty_log_idx": 0, "dirty_seq": 0})
    controls = form_controls(snapshot)
    keys = {control_key(c) for c in controls}
    invalid = {control_key(c) for c in controls if c.get("aria_invalid")}
    prev = memory.get("_obs") if isinstance(memory.get("_obs"), Mapping) else {}
    prev_keys = set(prev.get("controls") or [])
    prev_invalid = set(prev.get("invalid") or [])
    alerts = [a for a in (snapshot.get("alerts") or []) if str(a).strip()]

    if room_changed:
        form.update({"dirty": False, "dirty_log_idx": len(log), "dirty_seq": seq})

    # Tự phát hiện trên chính bản quan sát này (không trễ)
    own_rebuilt = False
    if not room_changed and controls:
        if invalid - prev_invalid:
            own_rebuilt = True
        elif prev_keys and keys != prev_keys and (keys - prev_keys):
            own_rebuilt = True  # xuất hiện ô mới (vd nguồn ví / cam kết) -> biểu mẫu đã đổi
    # Cờ hạ tầng (`page_events`) có thể đến trễ 1 bước so với thay đổi thật: khi biểu mẫu ĐANG dirty thì
    # không dùng nó để dời mốc "bắt đầu điền lại" (tránh xóa công điền lại của bước trước).
    event_rebuilt = bool(events.get("form_rebuilt")) and not form.get("dirty")

    if (own_rebuilt or event_rebuilt) and controls:
        form.update({"dirty": True, "dirty_log_idx": len(log), "dirty_seq": seq})
    elif form.get("dirty"):
        clean_obs = not alerts and not invalid and not events.get("alert_appeared") and not events.get("form_rebuilt")
        filled = {
            f'{e.get("name", "")}|{e.get("region", "")}'
            for e in log[int(form.get("dirty_log_idx") or 0):]
            if isinstance(e, Mapping) and e.get("ok") and e.get("action_type") in ("fill_ref", "select_ref", "check_ref")
        }
        must = [c for c in controls if c.get("required") or c.get("aria_invalid")] or controls
        need = {f'{c.get("name", "")}|{c.get("region", "")}' for c in must}
        refilled = bool(need) and need <= filled
        if clean_obs or refilled:
            form.update({"dirty": False})

    memory["_form_dirty"] = bool(form.get("dirty"))
    if form.get("dirty"):
        _put_verified(
            memory, "form_state", "form_needs_reverify",
            durability="ephemeral", channel="page_event", step=seq, status="needs_reverify",
        )
    else:
        _verified_drop(memory, "form_state")


# ----------------------------------------------------------------------------- hàm hợp đồng
def update_memory(
    snapshot: Snapshot,
    memory: dict[str, Any],
    ctx: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Chưng cất dữ kiện từ `snapshot` vào Bộ nhớ 3 ngăn (`verified_facts`, `unverified_hypotheses`, `tried_actions_log`).

    Runtime gọi hàm này KHÔNG có lớp bảo vệ: lỗi bất ngờ khi chưng cất chỉ làm mất phần cập nhật của bước này
    (bộ nhớ cũ giữ nguyên, bước sau chưng cất lại), không được làm sập cả phòng.
    """
    try:
        return _update(snapshot, memory, ctx)
    except Exception:  # noqa: BLE001
        ensure_memory_structure(memory)
        return memory


def _update(snapshot: Snapshot, memory: dict[str, Any], ctx: Mapping[str, Any] | None) -> dict[str, Any]:
    ensure_memory_structure(memory)
    seq = seq_of(snapshot, int((ctx or {}).get("step_index") or 0))
    events = _read_page_events(memory, ctx)
    log = memory.get("tried_actions_log") if isinstance(memory.get("tried_actions_log"), list) else []
    if int(memory.get("_log_seen") or 0) > len(log):  # phiên mới (nhật ký hạ tầng bị làm lại)
        memory["_log_seen"] = 0

    # Bảo toàn mã tem nạp lại khi chạy lẻ màn sau phòng kệ (resume_memory)
    resumed = memory.get("selected_stamp")
    if resumed and not _verified_get(memory, "selected_stamp"):
        _put_verified(memory, "selected_stamp", str(resumed), durability="durable", channel="harness_resume", step=0)

    room_changed = _detect_room_change(memory, snapshot, events)
    kind = classify_room(snapshot)

    # Mã tem phải xét TRƯỚC khi reset trạng thái phòng (bằng chứng = bấm chốt rồi phòng đổi)
    label, body = closeup_body(snapshot)
    _handle_stamp(memory, snapshot, seq, room_changed, log, body)

    if room_changed or not isinstance(memory.get("_room"), dict):
        memory["_room"] = _new_room_state(kind, seq, len(log))
    elif kind != "unknown":
        memory["_room"]["kind"] = kind

    trusted = (ctx or {}).get("trusted") if isinstance((ctx or {}).get("trusted"), Mapping) else {}
    if trusted:
        memory["_trusted_ids"] = [str(trusted.get(k) or "") for k in ("booking_code", "member_id")]
    _handle_wallet(memory, snapshot, seq, body)
    _handle_room_notes(memory, snapshot, seq, label, body)
    _handle_form(memory, snapshot, seq, events, room_changed, log)

    room_label, props = room_signature(snapshot)
    controls = form_controls(snapshot)
    memory["_obs"] = {
        "seq": seq,
        "room": room_label,
        "props": sorted(props),
        "controls": sorted(control_key(c) for c in controls),
        "invalid": sorted(control_key(c) for c in controls if c.get("aria_invalid")),
        "alerts": [str(a)[:200] for a in (snapshot.get("alerts") or [])][:5],
        "kind": kind,
    }
    memory["_log_seen"] = len(log)
    return memory
