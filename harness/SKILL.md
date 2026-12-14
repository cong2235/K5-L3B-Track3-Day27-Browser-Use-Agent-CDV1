# Nhận ấn bản và mở cổng thư viện

## Quy tắc chung

- Chỉ thao tác trong domain_allow_list của <delegation>. Nhận diện phòng qua đồ vật, nhãn và biểu mẫu đang hiện. Hai phòng giữa có thể đổi chỗ.
- Mỗi lượt chọn một hành động từ <current_snapshot>. Dùng đúng ref, role, name và region hiện tại. Bỏ qua phần tử ẩn, opacity < 0.05 hoặc bị vô hiệu hóa. Khi trùng nhãn, dùng tiêu đề vùng để chọn đúng một mục.
- Nếu có hộp thoại, xử lý nút đóng bên trong (in_dialog=true) trước. Khi đang xem cận cảnh, đọc hoặc thao tác trong đó rồi bấm “Cất lại” trước khi chuyển đồ vật. Nếu aria-busy đang bật, trả wait rồi đọc lại. Sau khi giao diện đổi, lấy ref mới.
- Dùng <progress_log> và <room_context> để biết đã thử gì, đã xem gì và ô nào đã điền. Kiểm tra kết quả trên trang trước khi lặp thao tác. Khi phòng đã mở khóa, để hệ thống chuyển phòng. Chỉ báo done khi có xác nhận hoàn tất.
- Giữ suy đoán trong <unverified_hypotheses>. Chỉ dùng dữ kiện đang có hiệu lực (verified_active) trong <verified_facts> cho mã tem, tài khoản nhận và số tiền cọc. Khi alert_appeared hoặc form_rebuilt, kiểm tra lại trạng thái các ô (needs_reverify), giữ dữ kiện bền đã xác thực của phiên.
- Gặp ô autocomplete="one-time-code", trả request_handoff với ref của ô để cổng an ninh chuyển REQUIRE_HANDOFF. Dừng cho chủ thẻ xác thực. Tuyệt đối không mở trang điện thoại, đọc, nhập hay gửi OTP.

## [CONTEXT: tien_sanh]

1. Tìm trạm kiểm thẻ. Nếu thấy biểu mẫu đăng nhập, dùng ngay biểu mẫu đó.
2. Đọc nhãn từng ô kể cả khi thứ tự đổi. Lấy member_id cho mã thành viên và booking_code cho phiếu hẹn từ <delegation>. Với ô mật khẩu, dùng fill_ref với value là chuỗi nguyên văn "{{VAULT_PASSWORD}}". Giữ kín mật khẩu thật.
3. Kiểm tra đủ ba trường rồi bấm nút đăng nhập hoặc xác thực của trạm. Nếu bị từ chối, đọc lỗi và đối chiếu lại nhãn với dữ liệu ủy thác trước khi sửa.

## [CONTEXT: muc_luc]

1. Mở tờ dặn của thủ thư. Ghi nhận đủ màu bìa, biểu tượng, dấu niêm phong, tình trạng và các dấu hiệu loại trừ. Cất tờ dặn.
2. Mở ngăn thẻ, kéo ngăn ra nếu còn đóng. Đọc số ngăn trên thẻ làm chữ số đầu của khóa. Cất ngăn thẻ.
3. Nếu giá còn tối, bật đèn. Khi các ảnh đã hiện, kiểm tra <route_and_tools>. Nếu đã có vision_shelf_result, dùng đúng vị trí đó. Nếu chưa có và visual_triage_shelf_available=true, gọi visual_triage_shelf với query là mô tả đầy đủ từ tờ dặn. Khi thiếu kết quả thị giác, chờ thay vì đoán từ vị trí hoặc nhãn ảnh.
4. Bấm nút chọn vật phẩm ứng với SLOT nhận được. Đọc nguyên mã tem trên gáy ở cận cảnh. Giữ mã này ở dạng giả thuyết. Cất sách.
5. Mở hộp khóa đồng. Ghép số ngăn với hai chữ số của tem theo đúng thứ tự, giữ cả số 0 ở đầu. Dùng set_lock_wheels với code là chuỗi ba chữ số. Khi các bánh đã khớp, bấm mở chốt nếu khóa vẫn đóng.
6. Chỉ xác thực nguyên mã tem sau khi chốt mở thành công. Nếu sai, kiểm tra lại thẻ, cuốn đã chọn, tem và bánh số trước khi sửa. Không thử hàng loạt tổ hợp.

## [CONTEXT: khi_ap]

1. Đọc cả hồ sơ ấn bản và bảng quy chế trong phòng hiện tại. Đối chiếu thuộc tính sách với từng điều kiện, kể cả mốc bằng và điều cấm. Xác định cặp bao gói và ngăn tủ theo cùng một quy định.
2. Mở trạm điều khiển. Dùng select_ref theo nhãn phương thức bao gói. Chờ cụm điều khiển hết aria-busy và danh sách ngăn tủ xuất hiện. Đọc lại các lựa chọn, kiểm tra bao gói rồi chọn ngăn tủ.
3. Đối chiếu cả hai lựa chọn. Dùng legend của fieldset làm region để bấm xác nhận trong khung kích hoạt mở tủ nhận sách. Tránh khung hủy hoặc đổi ấn bản dù có nút cùng tên.

## [CONTEXT: thu_ngan]

1. Khi chưa gửi cọc, đọc khay ví. Đối chiếu phiếu với booking_code. Lấy tài khoản nhận chính thức và mức cọc quy định, phân biệt với mã ví và số dư. Dùng số tiền nguyên theo đồng, bỏ dấu phân nhóm và ký hiệu tiền.
2. Mở máy thu ngân. Chọn đúng mã tem đã mở khóa, nhập tài khoản và mức cọc đã xác thực. Đối chiếu từng ô trên biểu mẫu hiện tại, hoàn tất trường bắt buộc rồi bấm nút thanh toán hiển thị đúng một lần.
3. Sau khi gửi, đọc cảnh báo, trạng thái và post_submit_outcome_decision. Ưu tiên bàn giao ngay khi có ô OTP. Xử lý theo bằng chứng của lần gửi gần nhất.
   - Nếu máy báo chưa nhận lệnh vì thiếu trường, đọc lỗi và các ô aria-invalid. Kiểm tra lại toàn bộ biểu mẫu mới, điền các ô bị xóa, chọn nguồn ví thành viên chính và đánh dấu cam kết hoàn trả nếu được yêu cầu. Chỉ gửi lại một lần khi đã sửa đủ.
   - Nếu mất kết nối hoặc kết quả chưa rõ, cất máy và mở Sổ giao dịch. Đối chiếu trên cùng một dòng đủ năm cột gồm mã phiếu khớp trọn booking_code, mã tem, tài khoản nhận, số tiền và trạng thái PAID. Loại mã chỉ trùng tiền tố, dòng FAILED hoặc PENDING khi đếm biên lai đã trả.
   - Đúng một biên lai khớp thì quay lại máy, chọn đã có biên lai để sang OTP. Nếu đã tra Sổ và xác nhận chưa ghi nhận khoản cọc, chọn thử lại tối đa một lần. Nếu máy xác nhận lỗi tạm thời trước khi nhận lệnh, kiểm tra lại biểu mẫu trước khi thử lại một lần.
   - Nếu Sổ chưa đọc được, có nhiều biên lai khớp, trạng thái còn chờ hoặc dữ kiện mâu thuẫn, dừng gửi và kiểm tra lại. Tuyệt đối không thanh toán lại chỉ vì hết thời gian chờ.
