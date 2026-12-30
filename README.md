<p align="center">
  <img src="assets/banner.png" alt="uit-mcp — Courses UIT MCP Server" width="100%" />
</p>

MCP server cho [Courses UIT](https://courses.uit.edu.vn), giúp Codex, **Antigravity**, **ChatGPT Desktop** và các MCP client chuẩn stdio khác đọc tài liệu, deadline, điểm và quiz đã công bố bằng chính phiên đăng nhập của bạn.

**Dự án không chính thức**, không thuộc UIT hay Moodle. Chỉ dùng với tài khoản và quyền truy cập của bạn; tuân thủ quy định của UIT và từng môn học.

## Cài đặt

Yêu cầu: Git, Codex CLI và kết nối mạng. Python và uv **không cần cài trước** — bộ cài sẽ hỏi trước khi cài.

### Linux

```bash
git clone https://github.com/krm1Dre4m/uit-mcp.git
cd uit-mcp
./setup.sh
```

### Windows (PowerShell)

```powershell
git clone https://github.com/krm1Dre4m/uit-mcp.git
Set-Location uit-mcp
.\setup.ps1
```

Bộ cài sẽ:

- phát hiện `uv` trong `PATH` và các thư mục cài đặt cá nhân, và chỉ cài khi bạn đồng ý;
- dùng `.python-version`, `pyproject.toml` và `uv.lock` để tạo `.venv` và cài dependency;
- cài Playwright Chromium, kiểm tra thư viện hệ thống và hỏi trước khi cài gói còn thiếu;
- đăng ký MCP server `uit-courses` bằng đường dẫn tuyệt đối qua Codex CLI, không sửa các server khác;
- mở cửa sổ đăng nhập UIT nếu chưa có phiên hợp lệ;
- kiểm tra lại toàn bộ cài đặt và in lỗi có thể xử lý được.

Chạy lại cùng lệnh để sửa hoặc cập nhật. Bộ cài giữ nguyên phiên đăng nhập, tài liệu đã tải và cấu hình Codex khác. Dùng `--dry-run` (`-DryRun` trên Windows) để chỉ chạy phần kiểm tra Python, không tải hoặc thay đổi gì; dùng `--yes` (`-Yes`) cho môi trường không tương tác.

Kiểm tra nhanh, không mở trình duyệt:

```bash
uv run --no-sync uit-mcp-doctor
```

Sau khi cài, mở một phiên Codex mới ở bất kỳ thư mục nào và hỏi:

- "Tuần này mình có deadline nào?"
- "Tìm slide môn CS115 và cho mình biết chúng nằm ở đâu."
- "Tổng hợp những câu mình làm sai trong quiz đã công bố kết quả."

Trong lần cài đặt tương tác, `./setup.sh` hoặc `setup.ps1` sẽ hỏi riêng liệu bạn có muốn bật tự đăng nhập lại sau khi phiên hết hạn hay không. Chọn Yes để lưu thông tin trong keyring cục bộ của hệ điều hành; mặc định là No. `--yes` không bật lưu thông tin. Xem [hướng dẫn xác thực](docs/AUTHENTICATION.md) để biết cách xác nhận miền SSO, kiểm tra trạng thái và xóa thông tin đã lưu.

Không cần sửa `config.toml`, kích hoạt `.venv`, hay cài từng gói Python.

### Các MCP client được hỗ trợ

- **Cài tự động:** Codex CLI (`./setup.sh` / `.\setup.ps1`)
- **Đã kiểm thử thực tế:** Codex, Antigravity, ChatGPT (bản Desktop; bản web chưa kiểm thử)
- **Cấu hình MCP stdio thủ công:** Claude Code, Claude Desktop, Cursor, VS Code (Copilot / Cline / Roo Code), Windsurf, Gemini CLI, Zed, OpenCode

Sau khi chạy bộ cài và đăng nhập một lần, thêm MCP server `uit-courses` vào cấu hình của client với lệnh `uv run --no-sync --directory <đường-dẫn-uit-mcp> uit-mcp-server` và biến môi trường `UIT_MCP_BACKEND=browser`.

## Quyền hạn của agent

Các quy tắc trong [AGENTS.md](AGENTS.md) được đóng gói cùng dự án:

- đọc thông tin được phép tự do;
- tìm đúng môn/phần trước khi tải, hỏi lại nếu đích không rõ ràng;
- không ghi đè file đã có;
- luôn chuẩn bị và xin phép rõ ràng trước khi nộp bài hoặc thao tác quiz;
- không bao giờ lộ cookie, token hay file phiên đăng nhập.

Server cũng tự bảo vệ: file tải xuống không ghi đè file lạ, thao tác nộp/quiz cần approval token và `confirmed=true` từ một hành động đã chuẩn bị.

## Tài liệu

- [Xử lý sự cố Linux](docs/TROUBLESHOOTING-LINUX.md)
- [Xử lý sự cố Windows](docs/TROUBLESHOOTING-WINDOWS.md)
- [Đăng nhập và cấu hình](docs/AUTHENTICATION.md)
- [Tính năng và giới hạn](docs/CAPABILITIES.md)

## Giới hạn đã biết

- Linux đã được kiểm thử trên Arch/CachyOS; Windows installer có unit test nhưng chưa được chạy trên máy Windows sạch.
- Nộp một file đã kiểm chứng trên Courses UIT; thay thế/nộp nhiều file và ghi quiz chưa được kiểm chứng đầy đủ.
- Tin nhắn chỉ hỗ trợ danh sách cuộc trò chuyện; Google Drive chỉ hỗ trợ nội dung công khai.

Không đưa file phiên đăng nhập, cookie hoặc token vào Git hay chat.
