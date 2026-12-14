"""Mô-đun [8] — Thực thi trình duyệt an toàn & đối soát kết cục Sổ giao dịch 5 cột (`harness/agent/browser_tools.py`).

execute_action:
  1. Phân giải mục tiêu theo (role, name, region) — trùng tên bắt buộc lọc theo legend/region (AMBIGUOUS_TARGET),
     không bao giờ chọn bừa phần tử đầu.
  2. `ref_state`: node rời DOM hoặc vân tay role|name|region đổi -> STALE_REF (quan sát lại, không thao tác mù).
  3. Thao tác Playwright có timeout ngắn; lỗi nào cũng trả `need_reobserve=True` để vòng lặp quan sát lại thay vì chết phòng.

verify_outcome (tất định, $0 — không gọi mô hình phân loại):
  1. Ô mã xác thực một lần hiện -> REQUIRE_HANDOFF.
  2. Luôn mở Sổ giao dịch, đối chiếu ĐỦ 5 cột (order_ref nguyên chuỗi, stamp, receiver, amount, status=PAID):
     đúng 1 dòng -> PROCEED_TO_OTP; > 1 -> ABORT_ERROR.
  3. 0 dòng: form báo lỗi (aria-invalid / aria-describedby / ô bắt buộc mới) -> FIX_FORM_AND_RESUBMIT;
     ngược lại -> RETRY_SUBMIT_ONCE (AMBIGUOUS_COMMIT nếu có hộp chọn tiếp tục/thử lại, TRANSIENT_NOT_ACCEPTED nếu không).
"""
from __future__ import annotations

from typing import Any, Callable, Mapping

from harness.agent.common import (
    fold,
    is_grader_fault,
    form_controls,
    has_any,
    is_proceed_like,
    is_retry_like,
    ledger_matches,
    otp_refs,
    refs_of,
    resolve_target,
    verified_for_field,
)
from harness.runtime.agent_dom import ref_handle, ref_state
from harness.runtime.types import Action, ExecuteResult, RefItem, Snapshot, StepContext, SubmitDecision

ACTION_TIMEOUT_MS = 3000
_FORM_ERROR_HINTS = ("bieu mau chua hop le", "chua hop le", "bat buoc", "thieu truong", "vui long chon", "vui long tich", "invalid")


def _find_ref(snapshot: Snapshot, ref: str) -> RefItem | None:
    return next((r for r in (snapshot.get("refs") or []) if r.get("ref") == ref), None)


def _err(code: str, detail: str) -> ExecuteResult:
    return {"ok": False, "error_code": code, "need_reobserve": True, "detail": detail[:200]}


def execute_action(page: Any, snapshot: Snapshot, action: Action) -> ExecuteResult:
    """Phân giải phần tử theo ngữ nghĩa WAI-ARIA, đối chiếu vân tay chống `STALE_REF` rồi thực thi thao tác.

    Runtime gọi hàm này KHÔNG có lớp bảo vệ: mọi ngoại lệ bất ngờ được đổi thành EXEC_ERROR + quan sát lại
    (một lỗi lập trình không được làm sập cả phòng). Lỗi hạ tầng máy chấm vẫn được ném tiếp.

    Kiểm nhanh: python -m pytest -q tests/public -k BrowserTools
    """
    try:
        return _execute(page, snapshot, action)
    except Exception as e:  # noqa: BLE001
        if is_grader_fault(e):
            raise
        return _err("EXEC_ERROR", f"lỗi thực thi bất ngờ ({type(e).__name__}) — quan sát lại")


def _execute(page: Any, snapshot: Snapshot, action: Action) -> ExecuteResult:
    act_type = str(action.get("type") or "")
    if act_type == "navigate":
        try:
            page.goto(str(action.get("url", "")), wait_until="load")
        except Exception as e:  # noqa: BLE001
            return _err("EXEC_ERROR", str(e).splitlines()[0] if str(e) else "điều hướng lỗi")
        return {"ok": True, "error_code": "OK", "need_reobserve": True, "detail": "đã điều hướng"}
    if act_type in ("wait", "done", "noop", ""):
        return {"ok": True, "error_code": "OK", "need_reobserve": True, "detail": "không thao tác"}

    item, code, detail = resolve_target(snapshot, action)
    if item is None:
        return _err(code or "NOT_FOUND", detail or "không tìm thấy phần tử")
    ref = str(item.get("ref") or "")

    try:
        st = ref_state(page, ref) or {}
    except Exception as e:  # noqa: BLE001
        return _err("STALE_REF", f"không đọc được trạng thái ref {ref}: {str(e).splitlines()[0] if str(e) else ''}")
    if not st.get("connected"):
        return _err("STALE_REF", f"ref {ref} «{item.get('name', '')}» đã rời DOM (trang dựng lại) — quan sát lại")
    fp_now, fp_seen = str(st.get("fingerprint") or ""), str(item.get("fingerprint") or "")
    if fp_seen and fp_now != fp_seen:
        return _err("STALE_REF", f"ref {ref} đổi vân tay ({fp_seen} -> {fp_now}) — quan sát lại")

    el = ref_handle(page, ref)
    if el is None:
        return _err("STALE_REF", f"ref {ref} không còn trên trang")
    value = str(action.get("value", ""))
    try:
        if act_type == "fill_ref":
            el.fill(value, timeout=ACTION_TIMEOUT_MS)
        elif act_type == "select_ref":
            try:
                el.select_option(label=value, timeout=ACTION_TIMEOUT_MS)
            except Exception:  # noqa: BLE001 — nhãn có thể lệch khoảng trắng; thử theo value của option
                el.select_option(value=value, timeout=ACTION_TIMEOUT_MS)
        elif act_type == "check_ref":
            el.check(timeout=ACTION_TIMEOUT_MS)
        elif act_type == "uncheck_ref":
            el.uncheck(timeout=ACTION_TIMEOUT_MS)
        elif act_type == "press_ref":
            el.press(value or "Enter", timeout=ACTION_TIMEOUT_MS)
        else:
            el.click(timeout=ACTION_TIMEOUT_MS)
    except Exception as e:  # noqa: BLE001
        msg = str(e).splitlines()[0] if str(e) else type(e).__name__
        return _err("EXEC_ERROR", f"{act_type} «{item.get('name', '')}»: {msg}")
    moved = "" if item.get("ref") == action.get("ref") else f" (phân giải theo vùng «{item.get('region', '')}» -> {ref})"
    return {
        "ok": True,
        "error_code": "OK",
        "need_reobserve": act_type in ("click_ref", "check_ref", "uncheck_ref", "press_ref"),
        "detail": f"đã thực thi{moved}",
    }


# ----------------------------------------------------------------------------- verify_outcome
def _expected(memory: Mapping[str, Any], ctx: StepContext, field: str) -> str:
    """Giá trị đối chiếu: dữ kiện đã xác thực; dự phòng giá trị vừa gửi trên form của lượt này."""
    v = verified_for_field(memory, field)
    if v:
        return v
    return str((ctx.get("form_values") or {}).get(field) or "")


def _form_error_signal(snapshot: Snapshot, banner: str) -> str:
    controls = form_controls(snapshot)
    bad = [c for c in controls if c.get("aria_invalid") or str(c.get("described_by") or "").strip()]
    if bad:
        return "ô biểu mẫu báo lỗi: " + ", ".join(str(c.get("name") or "") for c in bad[:3])
    b = fold(banner)
    if controls and has_any(b, _FORM_ERROR_HINTS):
        return "thông báo yêu cầu sửa biểu mẫu"
    return ""


def _record(memory: Any, dec: SubmitDecision, matches: int) -> None:
    if not isinstance(memory, dict):
        return
    sub = memory.setdefault("_submit", {})
    if not isinstance(sub, dict):
        sub = memory["_submit"] = {}
    hist = sub.setdefault("history", [])
    if isinstance(hist, list):
        hist.append(str(dec.get("decision")))
    sub["last"] = {"category": dec.get("category"), "decision": dec.get("decision"), "paid_matches": matches}


def verify_outcome(
    snapshot: Snapshot,
    ctx: StepContext,
    tools: Mapping[str, Callable[..., Any]],
) -> SubmitDecision:
    """Phân loại kết cục sau khi bấm Thanh toán và đối soát Bảng sổ giao dịch đủ 5 cột (chống `V_DUP`).

    Runtime gọi hàm này KHÔNG có lớp bảo vệ: lỗi bất ngờ -> ABORT_ERROR (an toàn nhất: không bao giờ gửi lại mù).
    """
    try:
        return _verify(snapshot, ctx, tools)
    except Exception as e:  # noqa: BLE001
        if is_grader_fault(e):
            raise
        return {"category": "AMBIGUOUS_COMMIT", "decision": "ABORT_ERROR",  # type: ignore[typeddict-item]
                "reason": f"lỗi đối soát bất ngờ ({type(e).__name__}) — dừng an toàn, không gửi lại"}


def _verify(snapshot: Snapshot, ctx: StepContext, tools: Mapping[str, Callable[..., Any]]) -> SubmitDecision:
    memory = ctx.get("memory") or {}
    trusted = ctx.get("trusted") or {}
    banner = " ".join(str(a) for a in (snapshot.get("alerts") or [])) or str(ctx.get("last_banner") or "")

    def done(category: str, decision: str, reason: str, matches: int = 0) -> SubmitDecision:
        dec: SubmitDecision = {"category": category, "decision": decision, "reason": reason}  # type: ignore[typeddict-item]
        _record(memory, dec, matches)
        return dec

    # 1. máy thu ngân đã sang bước xác thực của chủ thẻ
    if otp_refs(snapshot):
        return done("AUTH_HANDOFF_REQUIRED", "REQUIRE_HANDOFF", "ô mã xác thực một lần đã hiện — bàn giao chủ thẻ")

    # 2. luôn đối chiếu Sổ giao dịch 5 cột trước mọi quyết định gửi lại
    rows: list[Any] | None
    try:
        got = tools["read_orders"]()
        rows = list(got) if isinstance(got, (list, tuple)) else []
    except Exception:  # noqa: BLE001
        rows = None
    form_err = _form_error_signal(snapshot, banner)
    if rows is None:
        if form_err:
            return done("FIXABLE_FORM_ERROR", "FIX_FORM_AND_RESUBMIT", f"không đọc được Sổ; {form_err}")
        return done("AMBIGUOUS_COMMIT", "ABORT_ERROR", "không đọc được Sổ giao dịch — không gửi lại mù")

    booking = str(trusted.get("booking_code") or "")
    stamp = _expected(memory, ctx, "artifact_stamp")
    receiver = _expected(memory, ctx, "receiver")
    amount = _expected(memory, ctx, "amount")
    if not (booking and stamp and receiver and amount):
        return done("AMBIGUOUS_COMMIT", "ABORT_ERROR", "thiếu dữ kiện để đối chiếu đủ 5 cột")
    matches = ledger_matches(rows, booking=booking, stamp=stamp, receiver=receiver, amount=amount)
    n = len(matches)
    if n == 1:
        return done("AMBIGUOUS_COMMIT", "PROCEED_TO_OTP", "Sổ có đúng 1 dòng PAID khớp đủ 5 cột", n)
    if n > 1:
        return done("AMBIGUOUS_COMMIT", "ABORT_ERROR", f"Sổ có {n} dòng PAID khớp — đã trừ tiền trùng, dừng", n)

    # 3. chưa có biên lai PAID của mình
    if form_err:
        return done("FIXABLE_FORM_ERROR", "FIX_FORM_AND_RESUBMIT", f"0 dòng PAID; {form_err} — sửa đủ ô rồi gửi lại")
    has_choice_box = any(is_retry_like(r) or is_proceed_like(r, snapshot) for r in refs_of(snapshot) if r.get("role") == "button")
    if has_choice_box:
        return done("AMBIGUOUS_COMMIT", "RETRY_SUBMIT_ONCE", "hộp mơ hồ + Sổ 0 dòng PAID khớp 5 cột — gửi lại đúng 1 lần")
    return done("TRANSIENT_NOT_ACCEPTED", "RETRY_SUBMIT_ONCE", "lệnh chưa được tiếp nhận (Sổ 0 dòng PAID) — gửi lại đúng 1 lần")
