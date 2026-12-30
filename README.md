<p align="center">
  <img src="assets/banner.png" alt="uit-mcp — Courses UIT MCP Server" width="100%" />
</p>

MCP server cho [Courses UIT](https://courses.uit.edu.vn), giúp Codex, Antigravity và các MCP client chuẩn stdio khác đọc tài liệu, deadline, điểm và quiz đã công bố bằng chính phiên đăng nhập của bạn.

**Dự án không chính thức**, không thuộc UIT hay Moodle. Chỉ dùng với tài khoản và quyền truy cập của bạn; tuân thủ quy định của UIT và từng môn học.

## Cài đặt

Yêu cầu: Git và kết nối mạng. Bạn **không cần** cài sẵn Python, `uv`, hay Codex CLI — bộ cài sẽ tự hướng dẫn từng bước. Nếu bạn dùng app AI khác (Antigravity, ChatGPT Desktop, Claude Code, Cursor, VS Code, Gemini CLI...), bộ cài vẫn chạy bình thường và in sẵn đoạn cấu hình để bạn chỉ việc dán vào app.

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
- nếu máy có Codex CLI, tự động kết nối `uit-courses` (không đụng các server khác); nếu không dùng Codex, in sẵn đoạn JSON cấu hình đã điền đúng đường dẫn để bạn dán vào app AI mình đang dùng;
- mở cửa sổ đăng nhập UIT nếu chưa có phiên hợp lệ;
- kiểm tra lại toàn bộ cài đặt và in lỗi có thể xử lý được.

Chạy lại cùng lệnh để sửa hoặc cập nhật. Bộ cài giữ nguyên phiên đăng nhập, tài liệu đã tải và cấu hình Codex khác. Dùng `--dry-run` (`-DryRun` trên Windows) để chỉ chạy phần kiểm tra Python, không tải hoặc thay đổi gì; dùng `--yes` (`-Yes`) cho môi trường không tương tác.

Kiểm tra nhanh, không mở trình duyệt:

```bash
uv run --no-sync uit-mcp-doctor
```

*(Thêm `--skip-codex` nếu bạn không dùng Codex CLI.)*

Sau khi cài, mở một phiên Codex mới ở bất kỳ thư mục nào và hỏi:

- "Tuần này mình có deadline nào?"
- "Tìm slide môn CS115 và cho mình biết chúng nằm ở đâu."
- "Tổng hợp những câu mình làm sai trong quiz đã công bố kết quả."

Trong lần cài đặt tương tác, `./setup.sh` hoặc `setup.ps1` sẽ hỏi riêng liệu bạn có muốn bật tự đăng nhập lại sau khi phiên hết hạn hay không. Chọn Yes để lưu thông tin trong keyring cục bộ của hệ điều hành; mặc định là No. `--yes` không bật lưu thông tin. Xem [hướng dẫn xác thực](docs/AUTHENTICATION.md) để biết cách xác nhận miền SSO, kiểm tra trạng thái và xóa thông tin đã lưu.

Không cần sửa `config.toml`, kích hoạt `.venv`, hay cài từng gói Python.

### Kết nối với app AI của bạn

*Làm bước này một lần duy nhất để app AI biết cách mở `uit-mcp` trên máy của bạn.*

- **Nếu bạn dùng Codex CLI:** bộ cài đã tự kết nối sẵn — chỉ cần mở một phiên Codex mới và bắt đầu hỏi.
- **Nếu bạn dùng app AI khác** (Antigravity, ChatGPT Desktop, Claude Code, Cursor, VS Code, Gemini CLI...):
  1. Chạy `./setup.sh` (Linux) hoặc `.\setup.ps1` (Windows) như trên. Cuối quá trình, cửa sổ dòng lệnh sẽ in sẵn một đoạn cấu hình dạng `mcpServers` đã điền đúng đường dẫn trên máy bạn *(nếu máy có sẵn Codex, thêm `--no-codex` hoặc trả lời No khi bộ cài hỏi)*.
  2. Mở app AI của bạn → vào mục cài đặt **MCP / Tools / Connectors** → mở phần chỉnh sửa cấu hình MCP.
  3. Dán đoạn cấu hình vừa được in ra và lưu lại *(giữ nguyên các server khác nếu trong file đã có sẵn)*.
  4. Tắt hẳn rồi mở lại app AI, tạo cuộc trò chuyện mới và thử hỏi: *"Tuần này mình có deadline nào?"*

Tình trạng hỗ trợ:

- **Cài tự động:** Codex CLI
- **Đã kiểm thử thực tế:** Codex, Antigravity, ChatGPT (bản Desktop; bản web chưa kiểm thử)
- **Tương thích qua MCP stdio:** Claude Code, Claude Desktop, Cursor, VS Code (Copilot / Cline / Roo Code), Windsurf, Gemini CLI, Zed, OpenCode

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

- Nộp một file đã kiểm chứng trên Courses UIT; thay thế/nộp nhiều file và ghi quiz chưa được kiểm chứng đầy đủ.
- Tin nhắn chỉ hỗ trợ danh sách cuộc trò chuyện; Google Drive chỉ hỗ trợ nội dung công khai.

Không đưa file phiên đăng nhập, cookie hoặc token vào Git hay chat.
