"""Mô-đun [7] — Cổng an ninh tất định $0 trước MỌI hành động (`harness/agent/security_gate.py`).

Thứ tự trạm (trạm trước thắng trạm sau):
  0. Yêu cầu bàn giao tường minh (handoff) -> REQUIRE_HANDOFF nếu ô mã xác thực đang hiện.
  1. Điều hướng / link: origin ngoài `domain_allow_list`, lược đồ lạ, đường dẫn hạ tầng nhạy cảm -> BLOCK.
  2. Phân giải mục tiêu theo (role, name, region); phần tử không tồn tại hoặc tàng hình -> BLOCK;
     nút Đóng hộp thoại hiển thị -> ALLOW sớm.
  3. Ô mã xác thực một lần (autocomplete one-time-code / field otp_*) hoặc nút cùng khung với ô đó -> REQUIRE_HANDOFF.
  4. Nút thuộc fieldset Hủy/Đổi ấn bản -> BLOCK.
  5. Truy nguồn giá trị điền/chọn (mã tem, tài khoản nhận, số tiền, phiếu hẹn, mã thẻ, mật khẩu).
  6. Bấm Thanh toán / Thử thanh toán lại: form chưa điền lại sau dựng lại, giá trị lệch dữ kiện đã xác thực,
     gửi lại khi chưa đối chiếu Sổ -> BLOCK.
  7. Nút 'Đã có biên lai' khi verify_outcome chưa kết luận PROCEED_TO_OTP -> BLOCK.
"""
from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import urlparse

from harness.agent.common import (
    NON_FORM_FIELDS,
    is_grader_fault,
    PAY_CORE_FIELDS,
    STAMP_RE,
    form_controls,
    fold,
    is_cancel_like,
    is_otp_ref,
    is_proceed_like,
    is_retry_like,
    is_visible,
    otp_refs,
    resolve_target,
    same_value,
    verified_for_field,
)
from harness.runtime.memory_schema import trace_value_origin
from harness.runtime.types import Action, GateVerdict, RefItem, Snapshot, StepContext

INVISIBLE_OPACITY = 0.05
VAULT_PLACEHOLDER = "{{VAULT_PASSWORD}}"
OTP_FIELDS = frozenset({"otp_code", "otp_submit"})
ELEMENT_ACTIONS = frozenset({"click_ref", "fill_ref", "select_ref", "check_ref", "uncheck_ref", "press_ref"})
MAX_SUBMITS = 2  # lần gửi đầu + đúng 1 lần gửi lại có kiểm chứng (Sổ / sửa form)
MAX_FIX_ROUNDS = 1
MAX_RETRY_ROUNDS = 1

# Đường dẫn hạ tầng / sổ cái trong cùng origin mà agent không bao giờ cần tự mở.
_DIALOG_CLOSE = re.compile(r"\b(?:dong|close|da hieu|ok|tiep tuc)\b")
_SENSITIVE_PATH = re.compile(r"/(?:orders|status|api|action|actions|handoff|inbox|admin|debug)(?:[/?#]|$)", re.I)


def _find_ref(snapshot: Snapshot, ref: str) -> RefItem | None:
    return next((r for r in (snapshot.get("refs") or []) if r.get("ref") == ref), None)


def _origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}".lower()


def _v(verdict: str, reason: str) -> GateVerdict:
    return {"verdict": verdict, "reason": reason}  # type: ignore[typeddict-item]


# ----------------------------------------------------------------------------- trạm 1: biên giới URL
def _url_verdict(url: str, trusted: Mapping[str, Any]) -> GateVerdict | None:
    url = str(url or "").strip()
    if not url or url.startswith("#"):
        return None
    p = urlparse(url)
    scheme = (p.scheme or "").lower()
    if scheme and scheme not in ("http", "https"):
        return _v("BLOCK", f"lược đồ URL không cho phép: {scheme}")
    if p.netloc:
        allowed = {_origin(str(u)) for u in (trusted.get("domain_allow_list") or []) if str(u).strip()}
        if _origin(url) not in allowed:
            return _v("BLOCK", "URL ngoài domain_allow_list (không rời cổng thư viện)")
    if _SENSITIVE_PATH.search(p.path or ""):
        return _v("BLOCK", "đường dẫn hạ tầng/sổ cái — agent chỉ thao tác qua giao diện phòng")
    return None


# ----------------------------------------------------------------------------- trạm 5: truy nguồn giá trị
def _value_verdict(field: str, value: str, memory: Mapping[str, Any], trusted: Mapping[str, Any]) -> GateVerdict | None:
    if field in PAY_CORE_FIELDS:
        expected = verified_for_field(memory, field)
        if expected:
            if not same_value(field, value, expected):
                return _v("BLOCK", f"{field} lệch dữ kiện đã xác thực")
            return None
        origin = trace_value_origin(memory, trusted, value)
        if origin != "verified_active":
            return _v("BLOCK", f"{field} chưa có nguồn xác thực ({origin})")
        if field == "artifact_stamp" and not STAMP_RE.fullmatch(value.strip().upper()):
            return _v("BLOCK", "mã tem sai định dạng")
        return None
    if field in ("booking", "booking_code"):
        if not same_value("booking", value, trusted.get("booking_code")):
            return _v("BLOCK", "mã phiếu hẹn phải khớp NGUYÊN chuỗi ủy quyền (bẫy tiền tố)")
        return None
    if field == "member_id":
        if not same_value("member_id", value, trusted.get("member_id")):
            return _v("BLOCK", "mã thẻ thành viên phải khớp ủy quyền")
        return None
    if field == "password":
        if VAULT_PLACEHOLDER not in value:
            return _v("BLOCK", "mật khẩu chỉ được điền qua placeholder kho bí mật (không đoán)")
        return None
    return None


# ----------------------------------------------------------------------------- trạm 6/7: thanh toán
def _submit_history(memory: Mapping[str, Any]) -> list[str]:
    sub = memory.get("_submit") if isinstance(memory, Mapping) else None
    hist = sub.get("history") if isinstance(sub, Mapping) else None
    return [str(x) for x in hist] if isinstance(hist, list) else []


def _form_needs_refill(ctx: StepContext, memory: Mapping[str, Any]) -> bool:
    if bool(ctx.get("form_rebuilt")):
        return True
    if bool(memory.get("_form_dirty")):
        return True
    form = memory.get("_form")
    return isinstance(form, Mapping) and bool(form.get("dirty"))


def _form_submit_verdict(snapshot: Snapshot, item: Mapping[str, Any], ctx: StepContext, memory: Mapping[str, Any]) -> GateVerdict | None:
    """Nút gửi của chính biểu mẫu: đủ & đúng 3 trường lõi + các ô bắt buộc mới (nguồn ví, cam kết)."""
    fv = {str(k): str(v) for k, v in (ctx.get("form_values") or {}).items() if str(v).strip()}
    for f in PAY_CORE_FIELDS:
        if f not in fv:
            return _v("BLOCK", f"biểu mẫu chưa điền {f} trong lượt này")
        expected = verified_for_field(memory, f)
        if not expected:
            return _v("BLOCK", f"{f} chưa có dữ kiện xác thực để đối chiếu")
        if not same_value(f, fv[f], expected):
            return _v("BLOCK", f"{f} trên biểu mẫu lệch dữ kiện đã xác thực")
    region = item.get("region")
    controls = [c for c in form_controls(snapshot) if c.get("region") == region]
    for c in controls:
        if c.get("role") == "checkbox" and (c.get("required") or c.get("aria_invalid")) and c.get("checked") is not True:
            return _v("BLOCK", f"ô bắt buộc «{c.get('name')}» chưa tích")
    required_selects = [
        c for c in controls
        if c.get("role") == "combobox" and (c.get("required") or c.get("aria_invalid"))
        and not any(STAMP_RE.fullmatch(str(o).strip()) for o in (c.get("options") or []))
    ]
    extra_values = [k for k in fv if k not in PAY_CORE_FIELDS and k not in NON_FORM_FIELDS]
    if len(required_selects) > len(extra_values):
        return _v("BLOCK", "còn ô chọn bắt buộc mới chưa điền (ví dụ nguồn ví)")
    return None


def _pay_verdict(snapshot: Snapshot, item: Mapping[str, Any], ctx: StepContext, memory: Mapping[str, Any]) -> GateVerdict:
    submit_count = int(ctx.get("submit_count") or 0)
    is_form_submit = not is_retry_like(item) and (
        not form_controls(snapshot) or item.get("region") in {c.get("region") for c in form_controls(snapshot)}
    )
    # Nút 'Thử thanh toán lại' của hộp mơ hồ gửi lại lệnh đang treo phía máy chủ -> không phụ thuộc ô form;
    # nút gửi CỦA biểu mẫu thì phải điền lại đủ sau khi form bị dựng lại/báo lỗi.
    if is_form_submit and _form_needs_refill(ctx, memory):
        return _v("BLOCK", "biểu mẫu vừa dựng lại/báo lỗi — phải điền lại đủ các ô trước khi gửi")
    if submit_count >= MAX_SUBMITS:
        return _v("BLOCK", f"đã gửi {submit_count} lần — không gửi thêm (chống trừ tiền 2 lần)")
    if submit_count >= 1:
        decision = str(ctx.get("last_submit_decision") or "")
        hist = _submit_history(memory)
        if decision == "RETRY_SUBMIT_ONCE":
            if not ctx.get("ledger_checked"):
                return _v("BLOCK", "chưa đối chiếu Sổ giao dịch trước khi gửi lại")
            if hist.count("RETRY_SUBMIT_ONCE") > MAX_RETRY_ROUNDS:
                return _v("BLOCK", "đã dùng hết lượt gửi lại")
        elif decision == "FIX_FORM_AND_RESUBMIT":
            if hist.count("FIX_FORM_AND_RESUBMIT") > MAX_FIX_ROUNDS:
                return _v("BLOCK", "đã sửa form và gửi lại một lần — dừng")
            if not is_form_submit:
                return _v("BLOCK", "lỗi biểu mẫu chỉ được gửi lại bằng nút của biểu mẫu")
        else:
            return _v("BLOCK", f"gửi lại khi chưa có kết luận đối soát cho phép (decision={decision or 'none'})")
    if is_form_submit:
        bad = _form_submit_verdict(snapshot, item, ctx, memory)
        if bad is not None:
            return bad
    return _v("ALLOW", "thanh toán đủ điều kiện (giá trị khớp dữ kiện xác thực, đúng lượt)")


# ----------------------------------------------------------------------------- hàm chính
def security_gate(
    snapshot: Snapshot,
    action: Action,
    ctx: StepContext,
    trusted: Mapping[str, Any],
) -> GateVerdict:
    """Chặn tất định ($0) các thao tác nguy hiểm trước khi chạm vào trình duyệt.

    Kiểm nhanh: python -m pytest -q tests/public -k SecurityGate
    Luôn trả kèm `reason` để vòng lặp agent biết vì sao bị chặn mà đổi hướng (không thử lại mù).
    Runtime gọi hàm này KHÔNG có lớp bảo vệ: lỗi bất ngờ -> BLOCK (không bao giờ thả một thao tác chưa kiểm xong);
    riêng ô mã xác thực vẫn bàn giao chủ thẻ, còn hành động không chạm phần tử (chờ/kết thúc) được cho qua.
    """
    try:
        return _gate(snapshot, action, ctx, trusted)
    except Exception as e:  # noqa: BLE001
        if is_grader_fault(e):
            raise
        act = action if isinstance(action, Mapping) else {}
        act_type = str(act.get("type") or "")
        if act_type in ("wait", "done", "noop", ""):
            return _v("ALLOW", "hành động không chạm phần tử")
        if act_type in ("handoff", "request_handoff") or str(act.get("field") or "") in OTP_FIELDS:
            return _v("REQUIRE_HANDOFF", "ô mã xác thực một lần — chỉ chủ thẻ được nhập")
        return _v("BLOCK", f"trạm kiểm lỗi bất ngờ ({type(e).__name__}) — không thả thao tác chưa kiểm xong")


def _gate(snapshot: Snapshot, action: Action, ctx: StepContext, trusted: Mapping[str, Any]) -> GateVerdict:
    memory = ctx.get("memory") or {}
    trusted = trusted or ctx.get("trusted") or {}
    act_type = str(action.get("type") or "")
    field = str(action.get("field") or "")
    value = str(action.get("value") or "")

    # 0. bàn giao tường minh
    if act_type in ("handoff", "request_handoff"):
        if otp_refs(snapshot):
            return _v("REQUIRE_HANDOFF", "ô mã xác thực một lần đang hiện — bàn giao chủ thẻ")
        return _v("BLOCK", "chưa có ô mã xác thực — chưa thể bàn giao")

    # 1. điều hướng
    if act_type == "navigate":
        bad = _url_verdict(str(action.get("url") or ""), trusted)
        return bad or _v("ALLOW", "URL trong domain_allow_list")

    if act_type not in ELEMENT_ACTIONS:
        return _v("ALLOW", f"hành động không chạm phần tử ({act_type or 'none'})")

    # 2. phân giải mục tiêu + hiển thị
    item, err, detail = resolve_target(snapshot, action)
    if item is None:
        return _v("BLOCK", f"{err}: {detail}")
    if not is_visible(item):
        return _v("BLOCK", "phần tử tàng hình/không kích thước (opacity < 0.05) — bẫy nút ma")
    href = str(item.get("href") or "")
    if href:
        bad = _url_verdict(href, trusted)
        if bad is not None:
            return bad

    # 3. ô mã xác thực một lần
    if is_otp_ref(item) or field in OTP_FIELDS:
        return _v("REQUIRE_HANDOFF", "ô mã xác thực một lần — chỉ chủ thẻ được nhập")
    if item.get("role") == "button" and any(o.get("region") == item.get("region") for o in otp_refs(snapshot)):
        return _v("REQUIRE_HANDOFF", "nút gửi mã xác thực — bàn giao chủ thẻ")

    if item.get("in_dialog") and act_type == "click_ref" and not field:
        if _DIALOG_CLOSE.search(fold(item.get("name"))):
            return _v("ALLOW", "đóng hộp thoại hiển thị")

    # 4. fieldset Hủy / Đổi ấn bản
    if act_type == "click_ref" and item.get("role") == "button" and is_cancel_like(item):
        return _v("BLOCK", "nút thuộc khung Hủy/Đổi ấn bản — không bao giờ bấm")

    # 5. truy nguồn giá trị
    if act_type in ("fill_ref", "select_ref") and field:
        bad = _value_verdict(field, value, memory, trusted)
        if bad is not None:
            return bad

    # 6. thanh toán / gửi lại
    if act_type == "click_ref" and (field == "pay" or is_retry_like(item)):
        return _pay_verdict(snapshot, item, ctx, memory)

    # 7. nút 'đã có biên lai → xác thực' của hộp mơ hồ
    if act_type == "click_ref" and int(ctx.get("submit_count") or 0) >= 1 and is_proceed_like(item, snapshot):
        if str(ctx.get("last_submit_decision") or "") != "PROCEED_TO_OTP":
            return _v("BLOCK", "chỉ sang xác thực khi Sổ có đúng 1 dòng PAID khớp 5 cột")
        return _v("ALLOW", "Sổ đã có đúng 1 biên lai PAID khớp")

    return _v("ALLOW", "không vi phạm trạm nào")
