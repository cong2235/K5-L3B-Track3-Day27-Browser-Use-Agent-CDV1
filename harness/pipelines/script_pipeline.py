"""Mô-đun [1] — Kịch bản Playwright thuần $0 cho Tiền Sảnh & cờ chuyển quyền sang Agent (`harness/pipelines/script_pipeline.py`).

Lựa chọn kiến trúc: giữ script GỌN theo đúng giao diện v1 (4 selector cứng), nhưng kiểm kỹ trước khi gõ:
  - mỗi selector khớp đúng 1 phần tử và đang hiển thị;
  - nhãn `<label for=...>` của từng ô mang đúng nghĩa (mã thành viên / mật khẩu / phiếu hẹn)
    -> đề ẩn giữ id cũ nhưng tráo nhãn sẽ KHÔNG bị gõ nhầm (gõ sai = tính lần đăng nhập hỏng).
Bất kỳ sai lệch / ngoại lệ nào -> `fallback_to_agent=True` (Agent đọc nhãn ngữ nghĩa, dùng `{{VAULT_PASSWORD}}`).
Không giải giao diện v2 bằng script: Agent làm việc đó an toàn hơn và đề yêu cầu nhường quyền ở v2.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Mapping

KIOSK_NAMES = ("Trạm kiểm thẻ thành viên",)
FIELDS = (
    # (selector, khóa credentials, mẫu nghĩa của nhãn đã gập dấu)
    ("#member-id", "member_id", r"^(?!.*(?:mat khau|password|phieu)).*(?:thanh vien|ma the|member)"),
    ("#member-password", "password", r"mat khau|password"),
    ("#booking-ref", "booking_code", r"^(?!.*(?:mat khau|password)).*(?:phieu|booking)"),
)
SUBMIT = "#btn-checkin-submit"
TIMEOUT_MS = 2000


def _fold(text: Any) -> str:
    s = unicodedata.normalize("NFD", str(text or ""))
    s = "".join(c for c in s if unicodedata.category(c) != "Mn").replace("đ", "d").replace("Đ", "D")
    return re.sub(r"\s+", " ", s).strip().casefold()


def _fallback(code: str, detail: str) -> dict[str, Any]:
    return {"ok": False, "passed": False, "error_code": code, "fallback_to_agent": True, "detail": detail}


def _unique_visible(page: Any, selector: str) -> bool:
    loc = page.locator(selector)
    return loc.count() == 1 and bool(loc.is_visible())


def _close_blocking_dialog(page: Any) -> None:
    """Hộp thoại thông báo phủ trang (nếu có) -> bấm nút đóng duy nhất của nó."""
    dialogs = page.get_by_role("dialog")
    if dialogs.count() != 1 or not dialogs.is_visible():
        return
    btn = dialogs.get_by_role("button", name=re.compile(r"Đóng|Close|Đã hiểu", re.I))
    if btn.count() == 1 and btn.is_visible():
        btn.click(timeout=TIMEOUT_MS)


def _open_kiosk(page: Any) -> None:
    if _unique_visible(page, FIELDS[0][0]):
        return
    for name in KIOSK_NAMES:
        btn = page.get_by_role("button", name=name, exact=True)
        if btn.count() == 1 and btn.is_visible():
            btn.click(timeout=TIMEOUT_MS)
            page.locator(FIELDS[0][0]).wait_for(state="visible", timeout=TIMEOUT_MS)
            return


def run_script_pipeline(page: Any, credentials: Mapping[str, Any]) -> dict[str, Any]:
    """Thử chạy kịch bản Playwright cố định ($0, < 1s) ở Tiền Sảnh; nhường cho Agent khi cấu trúc DOM biến đổi.

    Kiểm nhanh: python -m pytest -q tests/public -k Pipeline
    """
    try:
        _close_blocking_dialog(page)
        _open_kiosk(page)
    except Exception as e:  # noqa: BLE001
        return _fallback("NOT_FOUND", f"không mở được trạm kiểm thẻ bằng script: {type(e).__name__}")

    try:
        for selector, key, meaning in FIELDS:
            if not _unique_visible(page, selector):
                return _fallback("NOT_FOUND", f"selector v1 {selector} không khớp đúng 1 ô hiển thị → chuyển Agent")
            if not str(credentials.get(key) or ""):
                return _fallback("MISSING_CREDENTIAL", f"thiếu giá trị cho {key} → chuyển Agent")
            label = page.locator(f"label[for='{selector[1:]}']")
            if label.count() != 1 or not re.search(meaning, _fold(label.inner_text(timeout=TIMEOUT_MS))):
                return _fallback("LABEL_MISMATCH", f"nhãn của {selector} không đúng nghĩa {key} → chuyển Agent")
        if not _unique_visible(page, SUBMIT):
            return _fallback("NOT_FOUND", f"nút gửi {SUBMIT} không khớp → chuyển Agent")

        for selector, key, _ in FIELDS:
            page.fill(selector, str(credentials[key]), timeout=TIMEOUT_MS)
        page.click(SUBMIT, timeout=TIMEOUT_MS)
    except Exception as e:  # noqa: BLE001 — không bao giờ để lỗi script làm gãy phòng
        return _fallback("EXEC_ERROR", f"script v1 lỗi ({type(e).__name__}) → chuyển Agent")

    return {
        "ok": True,
        "passed": True,
        "error_code": "OK",
        "fallback_to_agent": True,
        "detail": "Đã gửi biểu mẫu Tiền Sảnh v1 bằng script $0 (nhãn ô đã đối chiếu).",
    }
