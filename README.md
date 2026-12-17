# uit-mcp

Một MCP server dành cho [Courses UIT](https://courses.uit.edu.vn), giúp AI tương tác trực tiếp với hệ thống học tập của trường.

**Dự án không chính thức**, không thuộc UIT hay Moodle. Chỉ sử dụng với tài khoản và quyền truy cập của bạn, tuân thủ quy định của UIT và từng môn học; khả năng tự động hóa chưa được UIT xác nhận chính thức.

## Tính năng

- **Môn học:** tra cứu môn học, bài tập, deadline và sự kiện trên lịch.
- **Tài liệu:** tìm, tải xuống và đọc tài liệu, slide, PDF; hỗ trợ thư mục Google Drive công khai.
- **Kết quả học tập:** xem điểm, nhận xét và thông tin bài nộp.
- **Quiz:** trích xuất câu hỏi, đáp án và phản hồi đã được công bố.
- **Thông báo:** đọc thông báo, diễn đàn và danh sách cuộc trò chuyện.
- **Nộp bài:** tải file bài làm lên Moodle và kiểm tra trạng thái bài nộp.
- **Thao tác với quiz và bài nộp:** hỗ trợ thử nghiệm việc thay thế bài nộp, lưu câu trả lời và hoàn thành lượt làm bài khi được phép.

## Cài đặt

Yêu cầu Python 3.12+, Git và [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/krm1Dre4m/uit-mcp.git
cd uit-mcp
uv sync --no-dev
uv run --no-sync playwright install chromium
uv run --no-sync uit-mcp-login
```

Đăng nhập bằng tài khoản UIT trong cửa sổ trình duyệt. Sau khi đăng nhập xong, quay lại terminal và nhấn Enter. Phiên đăng nhập được lưu trên máy; không cần đưa mật khẩu cho AI.

## Sử dụng với Codex

Chạy lệnh tương ứng ngay trong thư mục `uit-mcp`.

**Linux:**

```bash
codex mcp add uit-courses --env UIT_MCP_BACKEND=browser -- "$(command -v uv)" run --directory "$(pwd)" --no-sync uit-mcp-server
```

**Windows (PowerShell):**

```powershell
codex mcp add uit-courses --env UIT_MCP_BACKEND=browser -- (Get-Command uv).Source run --directory (Get-Location).Path --no-sync uit-mcp-server
```

Mở một phiên Codex mới và hỏi trực tiếp, chẳng hạn:

- "Tuần này mình có deadline nào?"
- "Tải toàn bộ slide môn CS115."
- "Tổng hợp những câu mình làm sai trong các bài quiz đã công bố kết quả."

Nếu phiên đăng nhập hết hạn, chạy lại `uv run --no-sync uit-mcp-login`.

## Nộp bài và tương tác với quiz

Các công cụ nộp bài và tương tác với quiz được bật mặc định trong chế độ trình duyệt. Không tự động nộp bài hoặc bắt đầu quiz: mọi thao tác ghi vẫn cần xác nhận.

Thư mục nộp bài mặc định:

- Windows: `%LOCALAPPDATA%\uit-mcp\submit`
- Linux: `${XDG_DATA_HOME:-$HOME/.local/share}/uit-mcp/submit`

Tạo thư mục nếu chưa có. Nếu cần đổi đường dẫn hoặc tắt chức năng ghi, đặt các biến môi trường trước khi mở Codex:

| Biến | Giá trị mặc định |
| --- | --- |
| `UIT_MCP_ENABLE_SUBMISSIONS` | `true`; đặt `false` để tắt nộp bài |
| `UIT_MCP_SUBMISSION_ROOT` | Thư mục `submit` trong thư mục dữ liệu của ứng dụng |
| `UIT_MCP_ENABLE_QUIZ_WRITES` | `true`; đặt `false` để tắt thao tác với quiz |

Chỉ đặt các file dự định nộp trong thư mục bài nộp. Kiểm tra nội dung xem trước và xác nhận trước mọi thao tác ghi. Tuân thủ quy định môn học và quyền truy cập của Moodle.

## Giới hạn

- Backend trình duyệt và nộp một file đã được kiểm thử trực tiếp trên Courses UIT.
- Thay thế bài nộp, nộp nhiều file và thao tác với quiz chưa được kiểm chứng đầy đủ trên hệ thống thật.
- Tin nhắn hiện chỉ hỗ trợ danh sách cuộc trò chuyện. Google Drive chỉ hỗ trợ nội dung công khai.
- REST API cần token do Moodle cấp; khả năng sử dụng tại UIT chưa được xác nhận.
- Tích hợp trực tiếp với ChatGPT và khả năng tương thích trên Linux chưa được kiểm chứng đầy đủ.

Không chia sẻ hoặc đưa file phiên đăng nhập vào Git.

Chi tiết: [Tính năng](docs/CAPABILITIES.md) · [Đăng nhập và cấu hình](docs/AUTHENTICATION.md)
