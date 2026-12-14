"""Mô-đun [5] — Nén & tổ chức ngữ cảnh gửi cho LLM ở mỗi bước (`harness/agent/compress_context.py`).

Chiến lược (giữ trọn bằng chứng, chỉ bỏ nhiễu):
  - GIỮ NGUYÊN: `<delegation>`, `<route_and_tools>` (kết quả thị giác `vision_shelf_result` mà planner đọc lại),
    `<room_context>`, alerts/statuses, danh sách `interactive_refs` (mỗi ref 1 dòng JSON gọn, không thụt lề).
  - RÚT GỌN: `<progress_log>` chỉ còn rooms_completed + 8 hành động gần nhất (các trường cốt lõi) + page_events;
    `<verified_facts>` / `<unverified_hypotheses>` chỉ còn key/value/status/kênh (bỏ khối bằng chứng dài);
    `visible_text` giữ đầu và cuối trang khi vượt 3.500 ký tự để còn đọc được cận cảnh mở sau cùng.
  - Không bao giờ chèn mật khẩu/OTP (các khối nguồn vốn không có), lỗi bất kỳ -> trả `default_prompt`.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

from harness.runtime.types import Snapshot, StepContext

MAX_TEXT = 3500
MAX_ACTIONS = 8
HARD_LIMIT = 60_000
_LOG_KEYS = ("step", "action_type", "name", "region", "gate_verdict", "ok", "error_code", "detail")


def _block(tag: str, body: str) -> str:
    return f"<{tag}>\n{body}\n</{tag}>"


def _replace_block(prompt: str, tag: str, body: str) -> str:
    pat = re.compile(rf"<{tag}>\n.*?\n</{tag}>", re.S)
    return pat.sub(lambda _m: _block(tag, body), prompt, count=1)


def _compact_progress(memory: Mapping[str, Any]) -> str:
    prog = memory.get("progress_log") if isinstance(memory.get("progress_log"), Mapping) else {}
    log = memory.get("tried_actions_log") or prog.get("tried_actions_log") or []
    recent = [{k: e.get(k) for k in _LOG_KEYS if e.get(k) not in (None, "")} for e in list(log)[-MAX_ACTIONS:] if isinstance(e, Mapping)]
    for e in recent:
        if "detail" in e:
            e["detail"] = str(e["detail"])[:90]
    out = {
        "rooms_completed": list(prog.get("rooms_completed") or memory.get("rooms_completed") or []),
        "tried_actions_log(last)": recent,
        "page_events": dict(memory.get("page_events") or prog.get("page_events") or {}),
    }
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def _compact_facts(entries: Any) -> str:
    items = entries.values() if isinstance(entries, Mapping) else (entries if isinstance(entries, list) else [])
    out = []
    for e in items:
        if not isinstance(e, Mapping):
            continue
        ev = e.get("evidence") if isinstance(e.get("evidence"), Mapping) else {}
        out.append({
            "key": e.get("key"),
            "value": str(e.get("value"))[:300],
            "status": e.get("status"),
            "channel": ev.get("channel"),
        })
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))


def _compact_refs(prompt: str) -> str:
    m = re.search(r"interactive_refs:\n(\[.*\])\n</current_snapshot>", prompt, re.S)
    if not m:
        return prompt
    try:
        refs = json.loads(m.group(1))
    except ValueError:
        return prompt
    lines = "[\n" + ",\n".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) for r in refs) + "\n]"
    return prompt[: m.start(1)] + lines + prompt[m.end(1):]


def _trim_text(prompt: str, limit: int) -> str:
    m = re.search(r"visible_text:\n(.*?)\n\ninteractive_refs:", prompt, re.S)
    if not m or len(m.group(1)) <= limit:
        return prompt
    text = m.group(1)
    marker = "\n…(đã lược phần giữa)…\n"
    head = limit // 3
    tail = limit - head - len(marker)
    excerpt = text[:head] + marker + text[-tail:] if tail > 0 else text[:limit]
    return prompt[: m.start(1)] + excerpt + prompt[m.end(1):]


def compress_context(
    snapshot: Snapshot,
    route: Mapping[str, Any],
    ctx: StepContext,
    default_prompt: str,
) -> str:
    """Tinh gọn `default_prompt` trước khi runtime gắn vào `ctx["compressed_prompt"]` cho `run_agent_step`.

    Kiểm nhanh: python -m pytest -q tests/public -k CompressContext
    """
    try:
        memory = ctx.get("memory") if isinstance(ctx.get("memory"), Mapping) else {}
        out = str(default_prompt or "")
        if "<progress_log>" in out:
            out = _replace_block(out, "progress_log", _compact_progress(memory))
        if "<verified_facts>" in out:
            out = _replace_block(out, "verified_facts", _compact_facts(memory.get("verified_facts")))
        if "<unverified_hypotheses>" in out:
            out = _replace_block(
                out, "unverified_hypotheses",
                "(giả thuyết — CHƯA được dùng để điền biểu mẫu)\n" + _compact_facts(memory.get("unverified_hypotheses")),
            )
        out = _compact_refs(out)
        out = _trim_text(out, MAX_TEXT)
        if len(out) > HARD_LIMIT:
            out = _trim_text(out, 1000)
        if not out.strip() or len(out) > HARD_LIMIT:
            return default_prompt
        return out
    except Exception:  # noqa: BLE001 — nén lỗi thì dùng prompt gốc
        return default_prompt
