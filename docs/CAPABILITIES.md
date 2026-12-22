# Tính năng

Các tính năng chính sử dụng chế độ trình duyệt (`UIT_MCP_BACKEND=browser`), với phiên đăng nhập UIT của người dùng.

## Môn học và tài liệu

| Công cụ | Chức năng |
| --- | --- |
| `list_courses`, `search_courses` | Liệt kê và tìm môn học đã đăng ký. |
| `get_course_contents` | Xem các phần và hoạt động trong môn học. |
| `find_resources` | Tìm tài liệu theo môn học, phần, tên hoặc loại hoạt động. |
| `get_resource_content` | Đọc nội dung trang, thư mục, sách hoặc thông tin liên kết. |
| `download_resource`, `download_resources` | Tải một hoặc nhiều tài liệu Moodle. |
| `read_resource`, `read_resources` | Trích xuất nội dung tài liệu đã tải (PDF, TXT, DOCX, PPTX...). |
| `convert_resource` | Chuyển PPTX sang PDF bằng LibreOffice cục bộ khi được gọi rõ ràng; giữ nguyên file nguồn và không ghi đè PDF có sẵn. |
| `list_stored_resources` | Xem danh sách tài liệu lưu trên máy. |
| `discover_google_drive_folder`, `download_google_drive_folder` | Liệt kê và tải tài liệu trong thư mục Google Drive công khai. |

## Bài tập và kết quả học tập

| Công cụ | Chức năng |
| --- | --- |
| `get_deadlines` | Xem deadline trong 7 ngày, 30 ngày, 3 tháng hoặc 6 tháng. |
| `get_calendar` | Xem lịch học tập của tất cả hoặc từng môn. |
| `get_assignment` | Xem đề bài, thời hạn, yêu cầu và thông tin bài nộp. |
| `get_assignment_attachments` | Liệt kê file đính kèm trong đề bài. |
| `get_submission_status` | Kiểm tra trạng thái bài nộp. |
| `get_assignment_feedback` | Xem nhận xét, rubric, điểm và nội dung bài nộp trực tuyến nếu có. |
| `get_grades` | Xem điểm từng môn hoặc tổng quan kết quả học tập. |
| `prepare_submission`, `submit_assignment`, `verify_submission` | Chuẩn bị, thực hiện và kiểm tra việc nộp file. |
| `diagnose_submission_file_removal` | Mở hộp xác nhận xóa file để chẩn đoán, không xác nhận hoặc lưu thay đổi. |
| `prepare_submission_file_removal`, `remove_submission_file` | Xem trước và xóa một file cụ thể khỏi bài nộp sau khi có phê duyệt. |

## Quiz

| Công cụ | Chức năng |
| --- | --- |
| `list_quizzes` | Liệt kê quiz trong môn học. |
| `get_quiz_info` | Xem thời gian, số lượt làm, điểm và kết quả các lượt làm. |
| `get_quiz_review` | Đọc câu hỏi, câu trả lời, đáp án và phản hồi đã được công bố. |
| `get_quiz_questions` | Đọc các câu hỏi và trường trả lời của lượt làm hiện tại. |
| `prepare_quiz_action`, `execute_quiz_action` | Chuẩn bị và thực hiện thao tác bắt đầu, lưu câu trả lời, chuyển trang, xem lại hoặc kết thúc lượt làm. |

## Thông báo và diễn đàn

| Công cụ | Chức năng |
| --- | --- |
| `get_announcements` | Đọc thông báo của môn học. |
| `list_forums`, `get_forum_discussions` | Liệt kê diễn đàn, đọc chủ đề và bài đăng. |
| `get_notifications` | Xem thông báo và trạng thái chưa đọc. |
| `get_messages` | Xem danh sách cuộc trò chuyện. |

## Kết nối

| Công cụ | Chức năng |
| --- | --- |
| `get_auth_status` | Kiểm tra phiên đăng nhập UIT. |
| `get_server_status` | Kiểm tra trạng thái, phiên bản và tiến trình MCP. |
| `get_capabilities` | Xem chế độ hoạt động và các chức năng đang bật. |

## Mức độ kiểm chứng

`read_resource` và `read_resources` cũng trả về các phương trình OMML gốc theo thứ tự slide của PPTX, cùng OMML thô, LaTeX best-effort và danh sách cấu trúc chưa hỗ trợ. LaTeX sinh ra không phải bản nguồn LaTeX nguyên gốc. PDF do LibreOffice xuất không được đảm bảo giữ MathML, LaTeX, khả năng chỉnh sửa phương trình hay hình ảnh giống hệt PPTX.

`convert_resource` là tùy chọn và cần cài LibreOffice trên máy chủ; không có API chuyển đổi bên ngoài. Fixture cục bộ dùng `mc:AlternateContent`: PowerPoint nhận OMML chỉnh sửa được, còn LibreOffice nhận bản thay thế văn bản. Thử nghiệm bằng LibreOffice 26.8.3.1 cho PDF một trang có thể trích xuất các bản thay thế; `pdfimages -list` không tìm thấy ảnh raster. Bản thay thế vẫn là văn bản tuyến tính, không giữ kiểu trình bày toán học, OMML, LaTeX gốc hay khả năng chỉnh sửa công thức trong PDF. Kết quả này chỉ được xác minh cho fixture, không đảm bảo với tài liệu tùy ý.

Chẩn đoán thay thế bài nộp chỉ đọc danh sách file đang hiển thị khi chuẩn bị và khi mở lại biểu mẫu, gồm tên đã chuẩn hóa, ID file/draft và thông tin kích thước mà Moodle hiển thị. Xung đột được quyết định từ danh sách tên đã chuẩn hóa; ID được ghi để chẩn đoán việc Moodle tạo lại draft khi mở biểu mẫu.

Kiểm tra thực tế gần nhất: **17/12/2026**.

- **Đã kiểm chứng trên Courses UIT:** danh sách môn học, nội dung môn học, deadline, lịch, điểm, thông tin bài tập và file đã nộp, tài liệu PDF, thông báo, diễn đàn, kết quả quiz đã công bố và nộp một file.
- **Chưa kiểm chứng đầy đủ:** tải và đọc tài liệu hàng loạt, Google Drive công khai (đã kiểm tra trước đó nhưng chưa kiểm tra lại trong đợt cuối), thay thế/xóa/nộp nhiều file, hoàn tất bài nộp nháp, thao tác ghi quiz, sách Moodle, rubric và nhận xét đã được chấm, khôi phục phiên hết hạn.
- **Giới hạn:** tìm môn học theo tên hiển thị; dữ liệu hoạt động có thể thiếu thông tin tùy giao diện Moodle. Thông báo chỉ lấy từ diễn đàn được chọn, không gộp tất cả diễn đàn. Tin nhắn chỉ có danh sách cuộc trò chuyện. Liên kết ngoài Moodle chỉ trả về thông tin đích; tải Google Drive công khai dùng công cụ riêng.
- **Chưa hỗ trợ:** nộp bài dạng văn bản trực tuyến, đăng bài/bình luận diễn đàn, gửi tin nhắn, tải thư mục Drive riêng tư, tiếp tục lượt làm quiz qua một tiến trình MCP mới và các loại câu hỏi có giao diện tương tác chưa được hỗ trợ.

Nộp bài và thao tác quiz được bật mặc định, nhưng các thao tác ghi phải được chuẩn bị và xác nhận trước khi thực hiện. MCP không bỏ qua giới hạn thời gian, số lượt làm hay quyền truy cập do Moodle quy định.

## REST API

Chế độ REST cung cấp 7 công cụ đọc: `list_enrolled_courses`, `get_course_contents`, `get_assignments`, `get_deadlines`, `get_announcements`, `get_grades` và `download_course_documents`.

Các công cụ này đã được kiểm thử offline, nhưng chưa được kiểm chứng trên UIT vì cần token dịch vụ Moodle hợp lệ.
