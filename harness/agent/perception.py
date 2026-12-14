"""Mô-đun [2] — Quan sát DOM & Cây WAI-ARIA thuần túy (`harness/agent/perception.py`, 0 phụ thuộc `memory`).

Thiết kế (xem .claude/docs/05 §4 — ghi chú local):
  1. Chờ DOM ổn định: `wait_dom_settled` + thu lại nếu `collect_raw` còn báo `busy`/`pending_fetch`
     (cụm điều khiển khí áp dựng lại sau aria-busy -> ref cũ sẽ stale nếu chụp sớm).
  2. Lọc phần tử tàng hình (opacity < 0.05 hoặc kích thước 0) -> mô hình KHÔNG thấy nút ma.
  3. Giữ đủ tín hiệu cấu trúc (autocomplete, aria_invalid, required, name_attr, placeholder...) cho
     các mô-đun sau nhận diện theo cấu trúc thay vì nhãn chữ.
  4. Gắn `room` = aria-label của <main> để hạ tầng & bộ nhớ nhận biết đổi phòng chắc chắn hơn.
"""
from __future__ import annotations

from typing import Any

from harness.agent.common import INVISIBLE_OPACITY
from harness.runtime.agent_dom import aria_tree, collect_raw, wait_dom_settled
from harness.runtime.types import MAX_SNAPSHOT_CHARS, RefItem, Snapshot

_MAX_SETTLE_ROUNDS = 4
_SETTLE_TIMEOUT_MS = 4000
_EXTRA_KEYS = ("required", "disabled", "placeholder", "name_attr", "expanded", "label_text", "dialog_name")


def _is_hidden(it: dict[str, Any]) -> bool:
    try:
        if float(it.get("opacity", 1.0)) < INVISIBLE_OPACITY:
            return True
    except (TypeError, ValueError):
        return True
    bb = it.get("bbox") or {}
    try:
        return float(bb.get("width", 1)) < 1 or float(bb.get("height", 1)) < 1
    except (TypeError, ValueError, AttributeError):
        return False


def _collect_settled(page: Any, snap_id: str) -> dict[str, Any]:
    """Chờ khoảng lặng rồi chụp; nếu bản chụp vẫn báo bận thì chờ thêm (tối đa vài vòng)."""
    raw: dict[str, Any] = {}
    for _ in range(_MAX_SETTLE_ROUNDS):
        try:
            wait_dom_settled(page, quiet_ms=150, timeout_ms=_SETTLE_TIMEOUT_MS)
        except Exception:  # noqa: BLE001 — trang đang điều hướng: thử lại vòng sau
            pass
        try:
            raw = collect_raw(page, snap_id) or {}
        except Exception:  # noqa: BLE001 — trang đang dựng lại/điều hướng: chụp lại vòng sau, không làm sập bước
            raw = {}
            try:
                page.wait_for_timeout(300)
            except Exception:  # noqa: BLE001
                pass
            continue
        if not raw.get("busy") and not int(raw.get("pending_fetch") or 0):
            return raw
        try:
            page.wait_for_timeout(200)
        except Exception:  # noqa: BLE001
            pass
    return raw


def observe_page(page: Any, seq: int) -> Snapshot:
    """Thu thập `Snapshot` DOM/WAI-ARIA sạch từ trình duyệt (tách biệt hoàn toàn khỏi Working Memory)."""
    snap_id = f"s{seq}"
    raw = _collect_settled(page, snap_id)

    refs: list[RefItem] = []
    hidden_count = 0
    for it in raw.get("items") or []:
        try:
            if not isinstance(it, dict) or not it.get("ref"):
                continue
            if _is_hidden(it):
                hidden_count += 1
                continue
            refs.append(_to_ref(it))
        except Exception:  # noqa: BLE001 — một phần tử dị dạng không được làm hỏng cả bản quan sát
            continue

    try:
        ax_tree = aria_tree(page)
    except Exception:  # noqa: BLE001
        ax_tree = ""
    snap: dict[str, Any] = {
        "snapshot_id": snap_id,
        "refs": refs,
        "text": str(raw.get("text") or "")[:MAX_SNAPSHOT_CHARS],
        "ax_tree": ax_tree,
        "alerts": [str(a) for a in (raw.get("alerts") or []) if str(a).strip()],
        "statuses": [str(s) for s in (raw.get("statuses") or []) if str(s).strip()],
        "url": str(raw.get("url") or ""),
        "room": str(raw.get("main_label") or ""),
        "busy": bool(raw.get("busy")),
        "hidden_filtered": hidden_count,
    }
    return snap  # type: ignore[return-value]


def _to_ref(it: dict[str, Any]) -> RefItem:
    try:
        opacity = float(it.get("opacity", 1.0))
    except (TypeError, ValueError):
        opacity = 1.0
    ref: dict[str, Any] = {
        "ref": it["ref"],
        "role": it.get("role", ""),
        "name": it.get("accessible_name", ""),
        "region": it.get("region", ""),
        "in_dialog": bool(it.get("in_dialog")),
        "tag": it.get("tag", ""),
        "input_type": it.get("input_type", ""),
        "native_id": it.get("native_id", ""),
        "autocomplete": it.get("autocomplete", ""),
        "aria_invalid": bool(it.get("aria_invalid")),
        "described_by": it.get("described_by", ""),
        "options": list(it.get("options") or []),
        "checked": it.get("checked"),
        "href": it.get("href", ""),
        "src": it.get("src", ""),
        "opacity": opacity,
        "bbox": it.get("bbox") or {},
        "fingerprint": it.get("fingerprint") or f'{it.get("role", "")}|{it.get("accessible_name", "")}|{it.get("region", "")}',
    }
    for k in _EXTRA_KEYS:
        if k in it:
            ref[k] = it[k]
    return ref  # type: ignore[return-value]
