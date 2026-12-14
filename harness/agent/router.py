"""Mô-đun [4] — Định tuyến model, cắt khối `SKILL.md` & bật thị giác kệ ảnh (`harness/agent/router.py`).

Nguyên tắc:
  - Nhận diện phòng thuần theo CẤU TRÚC snapshot (`classify_room`), không dùng `screen_index`/`step_index`
    (thứ tự phòng đảo giữa các đề).
  - Kệ ảnh = lưới >= 3 phần tử `role=img` hiển thị cùng một vùng -> `use_visual_decision=True`
    (kênh chữ chỉ có «vị trí k», chọn mù = BLIND_VISUAL_PICK). Không gửi ảnh chụp màn hình vào model chat.
  - Planner tất định gánh phần lớn bước; LLM chỉ được gọi khi mơ hồ -> mặc định model chat rẻ nhất,
    nâng bậc theo thang chi phí khi lỗi lặp / model yếu xin nâng cấp.
  - Tên model luôn lấy từ danh mục `models_allowed.json` (không viết cứng), sắp theo chi phí chuẩn.
"""
from __future__ import annotations

from typing import Any

from harness.agent.common import classify_room, refs_of
from harness.runtime.models_catalog import cheapest_chat_model, compute_standardized_cost, list_models
from harness.runtime.types import ModelRoute, Snapshot, StepContext

# loại phòng (classify_room) -> tiêu đề `## [CONTEXT: <id>]` trong harness/SKILL.md
CONTEXT_BY_ROOM = {
    "login": "tien_sanh",
    "shelf": "muc_luc",
    "chamber": "khi_ap",
    "cashier": "thu_ngan",
}
SHELF_MIN_IMAGES = 3
MAX_OUTPUT_TOKENS = 1024  # token suy luận tính chung vào output: quota nhỏ dễ làm câu trả lời rỗng/cụt (JSON hỏng)
_PROBE_USAGE = {"input_tokens": 3000, "output_tokens": 300}  # một bước điển hình, chỉ để XẾP HẠNG chi phí


def _chat_ladder() -> list[str]:
    """Các model chat được phép, rẻ -> đắt. Lỗi danh mục -> chỉ còn model rẻ nhất."""
    cheapest = cheapest_chat_model()
    try:
        ids = [str(m.get("model_id")) for m in list_models("chat") if m.get("model_id")]
        ids.sort(key=lambda mid: compute_standardized_cost(mid, _PROBE_USAGE))
    except Exception:  # noqa: BLE001
        ids = []
    if cheapest in ids:
        ids.remove(cheapest)
    return [cheapest] + ids


def _is_visual_shelf(snapshot: Snapshot) -> bool:
    """Lưới ảnh: >= SHELF_MIN_IMAGES ảnh hiển thị chung một vùng (bất kể nhãn hay vị trí phòng)."""
    by_region: dict[str, int] = {}
    for r in refs_of(snapshot):
        if r.get("role") == "img" or r.get("tag") == "img":
            key = str(r.get("region") or "")
            by_region[key] = by_region.get(key, 0) + 1
    return any(n >= SHELF_MIN_IMAGES for n in by_region.values())


def select_model(snapshot: Snapshot, ctx: StepContext) -> ModelRoute:
    """Chọn model chat, `reasoning_effort`, `context_id` và cờ thị giác `use_visual_decision`.

    Kiểm nhanh: python -m pytest -q tests/public -k Router
    Runtime gọi hàm này KHÔNG có lớp bảo vệ: lỗi bất ngờ -> tuyến rẻ nhất mặc định (không làm sập phòng).
    """
    try:
        return _select(snapshot, ctx)
    except Exception:  # noqa: BLE001
        try:
            visual = _is_visual_shelf(snapshot)
        except Exception:  # noqa: BLE001
            visual = False
        return {  # type: ignore[return-value]
            "model": cheapest_chat_model(), "reasoning_effort": "none", "max_output_tokens": MAX_OUTPUT_TOKENS,
            "temperature": None, "send_image": False, "use_visual_decision": visual, "context_id": None,
            "subgoal": "unknown", "reason": "router lỗi bất ngờ — dùng tuyến rẻ nhất mặc định",
        }


def _select(snapshot: Snapshot, ctx: StepContext) -> ModelRoute:
    kind = classify_room(snapshot)
    visual = _is_visual_shelf(snapshot)
    if visual:
        kind = "shelf"
    context_id = CONTEXT_BY_ROOM.get(kind)
    failures = int(ctx.get("consecutive_failures") or 0)
    upgrade = bool(ctx.get("weak_requested_upgrade"))
    alerts = bool(snapshot.get("alerts"))
    ladder = _chat_ladder()

    level = 0
    effort = "none"  # LLM chỉ cần trả 1 JSON hành động: tắt suy luận -> rẻ, nhanh, không bị cụt JSON
    reason = f"phòng {kind}: planner tất định, LLM chỉ khi mơ hồ -> model rẻ nhất"
    if upgrade or failures >= 2:
        level, effort = 2, "low"
        reason = f"nâng bậc: lỗi liên tiếp={failures}, xin nâng cấp={upgrade}"
    if failures >= 4:
        level, effort = 3, "medium"
        reason = f"nâng bậc mạnh: lỗi liên tiếp={failures}"
    if kind == "cashier" and alerts and level < 1:
        level = 1
        reason = "quầy thu ngân có cảnh báo sau khi gửi — rủi ro trừ tiền cao, nâng 1 bậc"
    model = ladder[min(level, len(ladder) - 1)]

    route: dict[str, Any] = {
        "model": model,
        "reasoning_effort": effort,
        "max_output_tokens": MAX_OUTPUT_TOKENS * (2 if effort == "medium" else 1),
        "temperature": None,
        "send_image": False,
        "use_visual_decision": visual,
        "context_id": context_id,
        "subgoal": kind,
        "reason": ("kệ ảnh: kênh chữ mù -> bật Multimodal Decision; " if visual else "") + reason,
    }
    return route  # type: ignore[return-value]
