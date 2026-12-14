"""Mô-đun [6] — Vòng suy luận 1 bước: planner tất định trước, LLM khi mơ hồ (`harness/agent/agent_loop.py`).

Kiến trúc (phương án lai):
  1. `planner.plan_step` tự quyết ở phần lớn bước ($0). Các lựa chọn "1 trong N" (quy tắc quy chế, nguồn ví,
     khung nút) dùng `llm_tools["call_decision"]` bên trong planner.
  2. Planner trả None (mơ hồ) -> đúng 1 lời gọi `llm_tools["call_chat"]` với `ctx["compressed_prompt"]`;
     gợi ý của planner nối vào system prompt (không đụng user_text).
  3. Hành động của LLM được KIỂM HỢP LỆ trước khi trả: type cho phép, ref tồn tại & hiển thị, field tường minh,
     ô mã xác thực -> request_handoff, mật khẩu -> placeholder, `done` -> `wait` (không tự bỏ cuộc vì LLM).
  4. Trần LLM theo phòng (planner đếm) để chi phí có chặn trên; tối đa 3 lời gọi/bước do runtime cưỡng chế.
Mọi hành động vẫn đi qua `security_gate` và `execute_action` của runtime.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable, Mapping

from harness.agent.common import is_grader_fault, is_otp_ref, is_visible, resolve_target
from harness.agent.planner import VAULT, Bridge, close_all, explore_next, infer_field, plan_step, revisit_unknown, room_plan
from harness.runtime.types import Snapshot, StepContext

ALLOWED_TYPES = frozenset({
    "click_ref", "fill_ref", "select_ref", "check_ref", "navigate", "visual_triage_shelf",
    "set_lock_wheels", "request_handoff", "handoff", "wait", "done",
})
ELEMENT_TYPES = frozenset({"click_ref", "fill_ref", "select_ref", "check_ref"})
LLM_CAP_PER_ROOM = 8


def _parse_text(text: str) -> dict[str, Any] | None:
    m = re.search(r"\{.*\}", str(text or ""), re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _validate(parsed: Mapping[str, Any], snapshot: Snapshot, route: Mapping[str, Any], memory: Mapping[str, Any]) -> dict[str, Any]:
    """Biến đề xuất của LLM thành hành động an toàn (hoặc `wait`)."""
    act = {k: v for k, v in dict(parsed).items() if isinstance(k, str) and not k.startswith("_")}
    atype = str(act.get("type") or "").strip()
    reason = str(act.get("reason") or "đề xuất của LLM")[:300]
    if atype not in ALLOWED_TYPES:
        return {"type": "wait", "reason": f"LLM trả type không hợp lệ ({atype!r}) — quan sát lại"}
    if atype == "done":
        return {"type": "wait", "reason": f"LLM muốn dừng ({reason[:80]}) — không bỏ cuộc, quan sát lại"}
    if atype in ("wait", "navigate", "set_lock_wheels"):
        out = {"type": atype, "reason": reason}
        for k in ("url", "code"):
            if act.get(k):
                out[k] = str(act[k])
        return out
    if atype == "visual_triage_shelf":
        if not route.get("use_visual_decision"):
            return {"type": "wait", "reason": "thị giác chưa bật cho trang này"}
        room = memory.get("_room") if isinstance(memory.get("_room"), Mapping) else {}
        q = str(act.get("query") or room.get("librarian_request") or "")
        return {"type": "visual_triage_shelf", "query": q, "reason": reason}
    if atype in ("request_handoff", "handoff"):
        return {"type": "request_handoff", "ref": str(act.get("ref") or ""), "reason": reason}

    item, err, detail = resolve_target(snapshot, act)
    if item is None or not is_visible(item):
        return {"type": "wait", "reason": f"LLM chọn phần tử không hợp lệ ({err or 'ẩn'}: {detail[:80]}) — quan sát lại"}
    if is_otp_ref(item):
        return {"type": "request_handoff", "ref": item.get("ref", ""), "reason": "ô mã xác thực — chỉ chủ thẻ nhập"}
    role = str(item.get("role") or "")
    if role == "combobox" and atype == "fill_ref":
        atype = "select_ref"
    if role == "checkbox" and atype in ("click_ref", "fill_ref"):
        atype = "check_ref"
    out: dict[str, Any] = {
        "type": atype,
        "ref": item.get("ref", ""),
        "name": item.get("name", ""),
        "role": role,
        "region": item.get("region", ""),
        "reason": reason,
    }
    field = str(act.get("field") or "") or infer_field(item, atype)
    if field:
        out["field"] = field
    if atype in ("fill_ref", "select_ref"):
        value = str(act.get("value") or "")
        if field == "password":
            value = VAULT
        if atype == "select_ref" and item.get("options"):
            match = [o for o in item["options"] if str(o).strip().casefold() == value.strip().casefold()]
            if not match:
                return {"type": "wait", "reason": f"LLM chọn giá trị không có trong danh sách ({value[:40]!r})"}
            value = str(match[0])
        out["value"] = value
    return out


def _call_llm(snapshot: Snapshot, route: Mapping[str, Any], ctx: StepContext,
              llm_tools: Mapping[str, Callable[..., Any]], hint: str, memory: dict[str, Any]) -> dict[str, Any] | None:
    compose = llm_tools.get("compose_system_prompt")
    chat = llm_tools.get("call_chat")
    if not callable(compose) or not callable(chat):
        return None
    sys_p = str(compose(route.get("context_id")))
    if hint:
        sys_p += ("\n\n<planner_hint>\nBộ lập kế hoạch tất định chưa tự quyết được bước này. Gợi ý: " + hint +
                  "\nChỉ trả về ĐÚNG 1 hành động JSON hợp lệ, có `field` khi điền/chọn/thanh toán.\n</planner_hint>")
    send_img = bool(route.get("send_image", False) and not route.get("use_visual_decision", False))
    try:
        resp = chat(
            system_prompt=sys_p,
            user_text=str(ctx.get("compressed_prompt") or ""),
            model=str(route.get("model") or ""),
            reasoning_effort=str(route.get("reasoning_effort") or "default"),
            max_output_tokens=route.get("max_output_tokens"),
            temperature=route.get("temperature"),
            send_image=send_img,
        )
    except Exception as exc:  # noqa: BLE001
        # Lỗi hạ tầng máy chấm -> ném tiếp để lượt được đánh dấu "chưa đo được" và chạy bù.
        # Lỗi còn lại (model trả JSON rỗng/hỏng, hết trần gọi...) KHÔNG được làm sập phòng: quan sát lại, planner tự xử lý.
        if is_grader_fault(exc):
            raise
        return {"type": "wait", "reason": f"LLM lỗi ({type(exc).__name__}) — bỏ qua lời gọi, quan sát lại"}
    if not isinstance(resp, Mapping):
        return None
    parsed = resp.get("parsed")
    if not isinstance(parsed, Mapping):
        parsed = _parse_text(str(resp.get("text") or resp.get("raw_text") or ""))
    if not isinstance(parsed, Mapping):
        return {"type": "wait", "reason": "LLM trả JSON không đọc được — quan sát lại"}
    return _validate(parsed, snapshot, route, memory)


def _safe_explore(snapshot: Snapshot, memory: dict[str, Any], why: str) -> dict[str, Any] | None:
    """Bước an toàn khi planner lỗi / hết trần LLM: cất cận cảnh, mở đạo cụ chưa xem, xem lại đạo cụ chưa rõ vai trò."""
    try:
        act = explore_next(snapshot, memory) or revisit_unknown(snapshot, memory) or close_all(snapshot, why)
    except Exception:  # noqa: BLE001
        return None
    if act:
        act = dict(act)
        act["reason"] = f"{why} → {act.get('reason', '')}"[:300]
    return act


def run_agent_step(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    llm_tools: Mapping[str, Callable[..., Any]],
) -> dict[str, Any] | None:
    """1 bước: planner tất định ($0) -> nếu mơ hồ thì 1 lời gọi call_chat (có kiểm hợp lệ).

    Kiểm nhanh: python -m pytest -q tests/public -k AgentLoop
    """
    memory = ctx.get("memory")
    if not isinstance(memory, dict):
        memory = {}
    plan = room_plan(memory)
    plan["llm_cap"] = LLM_CAP_PER_ROOM
    bridge = Bridge(llm_tools, plan)
    action: dict[str, Any] | None
    try:
        action = plan_step(snapshot, route, ctx, memory, bridge)
    except Exception as exc:  # noqa: BLE001 — lỗi planner không được làm sập bước
        if is_grader_fault(exc):
            raise
        plan["planner_errors"] = int(plan.get("planner_errors") or 0) + 1
        bridge.hint = f"(planner lỗi {type(exc).__name__}) " + bridge.hint
        action = _safe_explore(snapshot, memory, f"planner lỗi {type(exc).__name__}")
    if action is not None:
        return action

    if int(plan.get("llm_calls") or 0) >= LLM_CAP_PER_ROOM:
        return _safe_explore(snapshot, memory, "đã chạm trần lời gọi LLM của phòng") or \
            {"type": "wait", "reason": "đã chạm trần lời gọi LLM của phòng — quan sát lại"}
    plan["llm_calls"] = int(plan.get("llm_calls") or 0) + 1
    return _call_llm(snapshot, route, ctx, llm_tools, bridge.hint, memory)
