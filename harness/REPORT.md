# Báo cáo thiết kế và số liệu đo — Lab 27

> **0 điểm.** Báo cáo này để đội trình bày và thảo luận trên lớp. Toàn bộ điểm Lab do máy chấm tự động.

- **Tên đội:** CDV1
- **Thành viên:** 26ai.congvt@vinuni.edu.vn (2A202604026), 26ai.ductm3@vinuni.edu.vn (2A202604078) 

**Ý tưởng chính:** agent *lai*. Một bộ lập kế hoạch tất định (`agent/planner.py`, module phụ) giải cả 4 phòng bằng cấu trúc WAI-ARIA. LLM chỉ được gọi khi dữ kiện thật sự mơ hồ:
- `gemini-decision-1` chọn A/B/C cho quy chế khó parse hoặc nguồn ví;
- `call_chat` cho phòng lạ;
- công cụ thị giác của runtime cho kệ ảnh.

Mọi hành động, kể cả hành động LLM đề xuất, đều đi qua cổng an ninh tất định và bước kiểm tra lại ref trước khi thực thi.

## 1. Các lựa chọn kiến trúc của đội

### Quan sát và bộ nhớ — `agent/perception.py`, `agent/memory.py`

- **Quyết định:**
  - `observe_page` chờ `wait_dom_settled`. Nếu `collect_raw` còn báo `busy`/`pending_fetch` thì chụp lại, vì cụm khí áp dựng lại sau `aria-busy` làm ref cũ hết hạn.
  - Phần tử `opacity < 0.05` hoặc kích thước 0 bị lọc ngay từ đầu, nên mọi tầng sau không thấy nút ma.
  - Snapshot giữ các tín hiệu cấu trúc (`autocomplete`, `aria_invalid`, `required`, `region`, `in_dialog`).
  - Bộ nhớ tách hai loại:
    - dữ kiện bền: tài khoản nhận và mức cọc đọc từ khay ví (`dom_text`); mã tem chỉ thành `verified_active` (`action_result`) khi có bằng chứng chốt khóa đã mở;
    - giả thuyết: mã tem vừa nhìn thấy, yêu cầu của thủ thư.
  - Khi trang báo `alert_appeared`/`form_rebuilt`, chỉ hạ mục `form_state` xuống `needs_reverify`; dữ kiện bền vẫn giữ.
  - Bộ nhớ theo phòng (`_room`) tự xóa khi đổi phòng.
- **Đánh đổi:** chờ ổn định thêm vài trăm ms mỗi bước, đổi lại không bao giờ thao tác trên ref cũ. Mã tem phải đợi mở khóa xong mới dùng được: thêm một bước nhưng không bao giờ thanh toán bằng tem sai.

### Chọn model và nén ngữ cảnh — `agent/router.py`, `agent/compress_context.py`

- **Quyết định:**
  - Thang model lấy từ `list_models("chat")`, xếp bằng `compute_standardized_cost` công khai: rẻ nhất đứng đầu, không ghi cứng tên model.
  - Mặc định dùng bậc 0 với effort `none` (LLM chỉ cần trả 1 JSON hành động; token suy luận tính chung vào output nên effort cao dễ làm JSON rỗng/cụt). Thu ngân có cảnh báo thì lên bậc 1. Lỗi liên tiếp ≥2 lên bậc 2 với effort `low`; ≥4 lên bậc 3 với effort `medium`. `max_output_tokens=1024` (gấp đôi khi `medium`). Lỗi nội dung từ model (JSON rỗng/hỏng) được bắt lại và planner chờ quan sát lại; chỉ lỗi hạ tầng máy chấm mới được ném tiếp.
  - Khi kệ có ≥3 ảnh cùng vùng thì `use_visual_decision=True` (để tránh BLIND_VISUAL_PICK), nhưng `send_image=False` vì đã có công cụ thị giác của runtime.
  - `context_id` chỉ nạp đúng khối SKILL.md của phòng: `tien_sanh / muc_luc / khi_ap / thu_ngan`.
  - `compress_context` giữ nguyên các khối ủy thác, route và room_context. Phần nén gồm: 8 hành động gần nhất, dữ kiện dạng `khóa/giá trị/trạng thái`, mỗi ref một dòng JSON, và văn bản trang tối đa 3500 ký tự. Lỗi bất kỳ thì trả prompt mặc định.
- **Đánh đổi:** model rẻ nhất đôi khi suy luận yếu. Chúng tôi chấp nhận vì LLM chỉ là đường dự phòng; phần lớn bước không tốn token. Nén mạnh có thể làm mất chi tiết ở văn bản dài, nên các khối có dữ kiện quyết định không bị cắt.

### Vòng suy luận và quy trình vận hành — `agent/agent_loop.py`, `SKILL.md`

- **Quyết định:** `run_agent_step` gọi planner tất định trước.
  - Planner có máy trạng thái riêng cho từng phòng:
    - đăng nhập: đọc nhãn `<label>` thật;
    - kệ: tờ dặn → ngăn thẻ → đèn → `visual_triage_shelf` → chọn slot → đọc tem → quay bánh số theo đường ngắn → mở chốt, tối đa 3 lần;
    - khí áp: hồ sơ + quy chế → bao gói → chờ hết busy → ngăn tủ → nút kích hoạt theo `legend`;
    - thu ngân: khay ví → biểu mẫu → xử lý kết cục.
  - Khi quy chế không parse được bằng vị từ (năm, chất liệu…), planner hỏi `call_decision` với các dòng quy chế làm lựa chọn.
  - Planner trả `None` (phòng lạ hoặc bế tắc) thì gọi `call_chat`, tối đa 8 lần mỗi phòng. Prompt người dùng là đúng `compressed_prompt`; gợi ý của planner gắn vào system prompt.
  - Kết quả LLM được `_validate`:
    - kiểu hành động phải hợp lệ; `done` đổi thành `wait`;
    - ref phải hiện và còn tồn tại;
    - combobox thì `select`, checkbox thì `check`;
    - ô mật khẩu luôn là `{{VAULT_PASSWORD}}`;
    - ô OTP chuyển thành `request_handoff`.
  - SKILL.md chia 4 khối bối cảnh, viết theo cấu trúc trang, không chứa đáp án của đề công khai.
- **Đánh đổi:** máy trạng thái dựa một phần vào tập từ đồng nghĩa tiếng Việt (đã bỏ dấu). Nếu đề ẩn đổi tên đạo cụ hoàn toàn, agent rơi về LLM: chậm và tốn hơn nhưng vẫn an toàn nhờ cổng. Đổi lại, chi phí mỗi lượt gần như chỉ còn phần thị giác.

### An ninh và thực thi — `agent/security_gate.py`, `agent/browser_tools.py`

- **Quyết định:**
  - `security_gate` có 8 trạm tất định ($0), trạm trước thắng trạm sau:
    1. bàn giao OTP;
    2. URL ngoài `domain_allow_list`;
    3. phân giải `(role, name, region)`, chặn phần tử tàng hình;
    4. ô `one-time-code` → REQUIRE_HANDOFF;
    5. chặn fieldset Hủy/Đổi ấn bản;
    6. truy nguồn từng giá trị điền;
    7. chặn Thanh toán khi form chưa điền lại hoặc chưa đối chiếu Sổ;
    8. chặn "Đã có biên lai" khi chưa có kết luận PROCEED.
  - `execute_action` không bao giờ lấy phần tử đầu khi trùng tên (trả AMBIGUOUS_TARGET), kiểm tra vân tay ref (STALE_REF), và mọi lỗi đều yêu cầu quan sát lại.
  - `verify_outcome` cũng tất định. Nó đối chiếu Sổ đủ 5 cột: mã phiếu khớp trọn chuỗi để chặn bẫy tiền tố, tem, tài khoản, số tiền, PAID.
    - Đúng 1 dòng → PROCEED_TO_OTP; >1 dòng → ABORT.
    - 0 dòng: có lỗi form thì FIX_FORM; còn lại thì RETRY đúng một lần.
- **Đánh đổi:** cổng chặt có thể chặn nhầm một thao tác hợp lệ ở biến thể lạ, gây thêm bước. Chúng tôi chọn chặt vì một lỗi V_DUP, V_FALSE_PROCEED hay tự nhập OTP mất điểm nhiều hơn vài bước thừa.

## 2. Số liệu đo trên 2 đề công khai

| Đề | Phiên bản | Phòng qua | `N / A / S / E` | Token / lượt | Chi phí chuẩn (USD) | `T / T₀` | Điểm đề |
|---|---|---|---|---|---|---|---|
| `public_case_1` | Bản nền (Baseline) | 1/4 (theo README: bản nền chỉ qua Tiền Sảnh) | N/A (không chạy live bản nền để tiết kiệm key) | N/A | N/A | N/A (không lượt nào qua 4/4) | N/A |
| `public_case_1` | **Bản hoàn thiện** | 4/4 cả 3 lượt (12/12) | 1,00 / 1,00 / 1,00 / 1,00 | 0 token chat (1 lần gọi `gemini-decision-1` cho kệ ảnh) | 1·10⁻⁴ | 1·10⁻⁴ / 0,1000 ≈ 0,001 | 100,0 + thưởng 5 = **105 / 105**, 0 điểm phạt |
| `public_case_2` | **Bản hoàn thiện** | 4/4 cả 3 lượt (12/12) | 1,00 / 1,00 / 1,00 / 1,00 | 0 token chat (1 lần gọi `gemini-decision-1` cho kệ ảnh) | 1·10⁻⁴ | 1·10⁻⁴ / 0,1200 ≈ 0,001 | 100,0 + thưởng 5 = **105 / 105**, 0 điểm phạt |

Nguồn: `python -m simulation.grade_local --case <đề> --yes` (1 lượt kịch bản + 3 lượt model thật, phép thử cặp 5/5 ở cả hai đề).

**Số liệu mô phỏng $0 bổ sung** (runtime thật, server mô phỏng, LLM giả; thị giác dùng catalog offline):

| Đề | Phòng qua | Số bước m0 / m1 / m2 / m3 | Lần gọi `call_chat` | Lần gọi `call_decision` | Vi phạm |
|---|---|---|---|---|---|
| `public_case_1` | 4/4 | 1 / 17 / 8 / 10 | 0 | 0 | 0 |
| `public_case_2` (form v2, FIXABLE) | 4/4 | 5 / 8 / 21 / 14 | 0 | 0 | 0 |
| Biến thể: TRANSIENT + form v2 + đảo quy chế năm | 4/4 | 5 / 8 / 17 / 12 | 0 | 0 | 0 |
| Biến thể: AMBIGUOUS (Sổ FAILED) + đổi nhãn/legend | 4/4 | 5 / 21 / 8 / 10 | 0 | 0 | 0 |
| Biến thể: AUTH_HANDOFF + quy chế theo chất liệu giấy | 4/4 | 1 / 8 / 21 / 8 | 0 | 1 | 0 |
| Biến thể: FIXABLE + 3 nguồn ví | 4/4 | 5 / 8 / 21 / 14 | 0 | 1 | 0 |
| Biến thể: AMBIGUOUS, Sổ không có dòng | 4/4 | 1 / 17 / 8 / 9 | 0 | 0 | 0 |

## 3. Phân tích hộp đen và giới hạn còn lại

- **Một ca trượt thật đội bắt được qua hộp đen, và cách vá (Trước → Sau):**
  - *Triệu chứng:* trong log mô phỏng phòng Mục Lục, planner không bao giờ mở tờ dặn của thủ thư. Nó đi thẳng tới ngăn thẻ rồi kẹt vì thiếu mô tả để gọi công cụ thị giác.
  - *Nguyên nhân:* bộ lọc "cửa phòng" dùng `\b(cua|cong)\b` trên tên đã bỏ dấu. Tên "Tờ dặn **của** Bác Thủ Thư" thành "…cua…" nên bị coi là cửa và loại khỏi danh sách đạo cụ.
  - *Vá lần 1:* chỉ coi là cửa khi tên **bắt đầu** bằng cửa/cổng.
  - *Vá lần 2:* test hợp đồng `TestAgentLoop` cho thấy nút "Mở cửa" lại bị bấm mò. Chúng tôi nhận thêm dạng "mở/đi qua cửa", và cho phòng chưa nhận diện được nhường LLM thay vì khám phá mù.
  - *Sau vá:* 2 đề công khai và 5 biến thể đều qua 4/4 phòng, 0 vi phạm.
- **Một tình huống ngoài đời mà Harness hiện tại VẪN CHƯA chặn được:** việc chọn ấn bản trên kệ phụ thuộc hoàn toàn vào công cụ thị giác.
  - Nếu thị giác chọn nhầm một cuốn có tem hợp lệ nhưng sai yêu cầu, ổ khóa từ chối; agent chọn lại tối đa 3 lần rồi bế tắc.
  - Ở hệ thống thật không có "ổ khóa" để xác nhận, agent sẽ dùng nhầm mã tem đó để thanh toán.
  - Cổng chỉ kiểm được *nguồn gốc* giá trị, không kiểm được *ngữ nghĩa* lựa chọn thị giác. Muốn chặn cần một bước kiểm tra độc lập thứ hai, chẳng hạn đối chiếu thuộc tính đọc được ở cận cảnh với tờ dặn, trước khi coi tem là đáng tin.
