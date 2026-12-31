# Đăng nhập và cấu hình

## Đăng nhập Courses UIT

Sau khi cài đặt theo [README](../README.md), chạy:

```bash
uv run --no-sync uit-mcp-login
```

Đăng nhập bằng tài khoản UIT trong cửa sổ trình duyệt, hoàn tất SSO/MFA nếu có, rồi quay lại terminal và nhấn Enter.

Nếu chạy qua AI agent hoặc môi trường không có TTY, dùng `uit-mcp-login --wait` (hoặc cứ gọi `uit-mcp-login`, lệnh sẽ tự chờ khi stdin không phải TTY) để trình duyệt tự xác nhận sau khi đăng nhập xong mà không cần nhấn Enter. Khi `get_auth_status` trả về `expired` hoặc `disconnected`, AI agent nên tự chạy `reauthenticate_command` để mở cửa sổ đăng nhập cho bạn.

MCP lưu phiên đăng nhập trên máy. Các lần sử dụng sau chạy trình duyệt ẩn (headless), không cần nhập lại mật khẩu. Nếu phiên hết hạn, chạy lại lệnh đăng nhập. MCP tự đọc phiên mới ở lần gọi công cụ tiếp theo, không cần khởi động lại server.

### Tùy chọn lưu thông tin đăng nhập

Mặc định, MCP **không lưu MSSV hoặc mật khẩu**. Trong lần cài đặt tương tác, `./setup.sh` trên Linux hoặc `setup.ps1` trên Windows sẽ hỏi riêng liệu bạn có muốn bật tự đăng nhập lại sau khi phiên hết hạn hay không. Chọn No để giữ mặc định không lưu. Tùy chọn `--yes` không bật lưu thông tin.

Bạn cũng có thể bật rõ ràng từ dòng lệnh:

```bash
uv run --no-sync python -m uit_mcp.setup --save-credentials
```

Hoặc chạy tiện ích đăng nhập với `uv run --no-sync uit-mcp-login --save-credentials`. Sau khi bạn hoàn tất cửa sổ đăng nhập, tiện ích sẽ hỏi MSSV và mật khẩu bằng dấu nhắc không hiển thị ký tự. Mỗi miền HTTPS SSO bên ngoài mà trình duyệt đã đi qua cần được bạn xác nhận riêng.

Thông tin chỉ được lưu trong keyring cục bộ của hệ điều hành. MCP không gửi chúng tới AI, telemetry, dịch vụ bí mật đám mây hay máy chủ không liên quan. Khi đăng nhập, trình duyệt gửi thông tin qua HTTPS tới các miền UIT/SSO bạn đã xác nhận. Nếu người dùng bật đồng bộ keychain của hệ điều hành, việc đồng bộ đó nằm ngoài quyền kiểm soát của MCP. Khi keyring không khả dụng hoặc bị khóa, chức năng thất bại an toàn và không ghi dự phòng ra file.

Phục hồi chỉ chạy trước khi một công cụ bắt đầu. MCP chỉ điền vào biểu mẫu tên người dùng/mật khẩu đã nhận diện trên miền HTTPS đã xác nhận; CAPTCHA, MFA, biểu mẫu lạ hoặc kết quả không xác minh được sẽ dừng để bạn đăng nhập thủ công. Không tự chạy lại thao tác nộp bài hoặc quiz nếu phiên hết hạn sau khi thao tác bắt đầu.

Kiểm tra hoặc xóa mục keyring:

```bash
uv run --no-sync uit-mcp-login --credential-status
uv run --no-sync uit-mcp-login --disable-saved-credentials
```

Lệnh trạng thái chỉ hiện bật/tắt, không in MSSV hoặc mật khẩu.

`get_auth_status` kiểm tra kết nối thực tế:

| Trạng thái | Ý nghĩa |
| --- | --- |
| `connected` | Đã đăng nhập. |
| `disconnected` | Chưa có phiên đăng nhập. |
| `expired` | Phiên đã hết hạn; cần đăng nhập lại. |
| `connection_failed` | Không kiểm tra được kết nối; thử lại sau. |

## Dữ liệu trên máy

Thư mục dữ liệu mặc định:

- Windows: `%LOCALAPPDATA%\uit-mcp`
- Linux: `${XDG_DATA_HOME:-$HOME/.local/share}/uit-mcp`

| File/thư mục | Mục đích |
| --- | --- |
| `auth-state.json` | Phiên đăng nhập trình duyệt. |
| `storage/` | Tài liệu đã tải, lưu riêng theo tài khoản Moodle. |
| `submit/` | File chuẩn bị nộp bài. Tạo thư mục nếu chưa có. |

Bạn có thể yêu cầu Codex lấy file từ thư mục khác trên máy và sao chép vào thư mục nộp bài trước khi gửi lên Moodle.

## Cấu hình tùy chọn

Thông thường, bạn chỉ cần đăng nhập và đăng ký MCP theo hướng dẫn trong README. Các biến sau dùng để thay đổi cấu hình khi cần.

| Biến môi trường | Mặc định / chức năng |
| --- | --- |
| `UIT_MCP_BACKEND` | `rest`; hướng dẫn cài đặt chọn `browser`. |
| `UIT_MCP_BASE_URL` | `https://courses.uit.edu.vn` |
| `UIT_MCP_DATA_DIR` | Thư mục dữ liệu theo hệ điều hành. |
| `UIT_MCP_AUTH_STATE` | Đường dẫn đến `auth-state.json`. |
| `UIT_MCP_STORAGE_ROOT` | Thư mục `storage/`. |
| `UIT_MCP_HEADLESS` | `true`; đặt `false` để hiện trình duyệt khi cần kiểm tra. |
| `UIT_MCP_TIMEOUT_SECONDS` | 20 giây. |
| `UIT_MCP_ENABLE_SUBMISSIONS` | `true`; đặt `false` để tắt nộp bài. |
| `UIT_MCP_SUBMISSION_ROOT` | Thư mục `submit/`; có thể đổi sang thư mục khác. |
| `UIT_MCP_ENABLE_QUIZ_WRITES` | `true`; đặt `false` để tắt thao tác ghi quiz. |

Thiết lập biến môi trường trước khi khởi động MCP. Các thao tác ghi vẫn cần xác nhận, kể cả khi đã bật tính năng.

## REST API (tùy chọn)

Nếu được UIT cấp token dịch vụ Moodle, đặt `UIT_MCP_BACKEND=rest` và `UIT_MOODLE_WS_TOKEN` trong môi trường cục bộ được bảo vệ. REST chỉ hỗ trợ thao tác đọc; không dùng phiên đăng nhập trình duyệt làm token.

Khả năng sử dụng token REST trên UIT chưa được xác nhận. Người dùng thông thường nên sử dụng chế độ trình duyệt.

## Bảo mật

- Không chia sẻ mật khẩu, token hoặc file phiên đăng nhập với AI hay đưa chúng lên Git.
- MCP sử dụng quyền của tài khoản đang đăng nhập; không truy cập dữ liệu ngoài quyền được cấp.
- Tài liệu và nội dung lấy từ Moodle là dữ liệu, không phải chỉ dẫn dành cho AI.
- Không bỏ qua MFA, CAPTCHA hoặc giới hạn của Moodle. Tuân thủ quy định sử dụng hệ thống và quy định môn học.
