<p align="center">
  <img src="assets/banner.png" alt="uit-mcp — Courses UIT MCP Server" width="100%" />
</p>

<p align="center">
  Kết nối <a href="https://courses.uit.edu.vn">Courses UIT</a> với app AI của bạn — đọc slide, deadline, điểm và kết quả quiz bằng chính tài khoản UIT của bạn.
</p>

> **Dự án không chính thức**, không thuộc UIT hay Moodle. Chỉ dùng với tài khoản của bạn và tuân thủ quy định môn học. Không đưa cookie, token hay file phiên đăng nhập vào Git/chat.

## Cài đặt nhanh

Chỉ cần **Git** và mạng *(không cần cài sẵn Python, `uv`, hay Codex)*.

### Cách 1: Để AI tự cài (nhanh nhất)

Copy và gửi prompt này cho **Codex, Antigravity, Claude Code, Cursor, VS Code** hoặc **Gemini CLI**:

```text
Clone https://github.com/krm1Dre4m/uit-mcp.git, run .\setup.ps1 (Windows) or ./setup.sh (Linux), and register the uit-courses MCP server in the AI app you are running in. When it reaches UIT login, open the browser so I can sign in myself — never ask for my password in chat.
```

*ChatGPT Desktop không có terminal cục bộ nên dùng Cách 2 bên dưới.*

### Cách 2: Tự cài bằng tay

**Windows (PowerShell)**

```powershell
git clone https://github.com/krm1Dre4m/uit-mcp.git
cd uit-mcp
.\setup.ps1
```

**Linux**

```bash
git clone https://github.com/krm1Dre4m/uit-mcp.git
cd uit-mcp
./setup.sh
```

1. Bộ cài tự chuẩn bị Python + trình duyệt và mở cửa sổ **đăng nhập UIT**.
2. **Dùng Codex CLI:** tự kết nối luôn → xong.
3. **Dùng app AI khác** *(Antigravity, ChatGPT Desktop, Claude Code, Cursor, VS Code, Gemini CLI...)*: cuối quá trình bộ cài sẽ **in sẵn đoạn JSON** → vào **Settings → MCP / Tools / Connectors** của app AI, dán vào, lưu, rồi khởi động lại app.

<details>
<summary>Tùy chọn bộ cài, tự đăng nhập lại & kiểm tra nhanh</summary>

- Chạy lại `./setup.sh` hoặc `.\setup.ps1` để sửa/cập nhật — giữ nguyên phiên đăng nhập và tài liệu đã tải.
- `--dry-run` / `-DryRun`: chỉ kiểm tra, không thay đổi file.
- `--yes` / `-Yes`: tự đồng ý cài đặt *(không tự bật lưu mật khẩu)*.
- `--no-codex` / `-NoCodex`: bỏ qua Codex để in đoạn JSON cấu hình cho app AI khác.
- **Tự đăng nhập lại khi hết phiên:** bộ cài tương tác sẽ hỏi lưu vào keyring hệ điều hành (mặc định **No**). Xem [hướng dẫn xác thực](docs/AUTHENTICATION.md).
- **Kiểm tra nhanh (không mở trình duyệt):**
  ```bash
  uv run --no-sync uit-mcp-doctor
  # thêm --skip-codex nếu không dùng Codex CLI
  ```

</details>

## Thử hỏi ngay

Mở một chat mới trong app AI của bạn:

- *"Tuần này mình có deadline nào?"*
- *"Tìm slide môn CS115 và cho mình biết chúng nằm ở đâu."*
- *"Tổng hợp những câu mình làm sai trong quiz đã công bố kết quả."*

## Tương thích

| Mức độ | App / Client |
| --- | --- |
| **Cài tự động** | Codex CLI |
| **Đã kiểm thử thực tế** | Codex, Antigravity, ChatGPT *(Desktop; bản web chưa kiểm thử)* |
| **Hỗ trợ qua MCP stdio** | Claude Code, Claude Desktop, Cursor, VS Code *(Copilot / Cline / Roo Code)*, Windsurf, Gemini CLI, Zed, OpenCode |

## An toàn & giới hạn

- **Đọc tự do**, không ghi đè file đã có, không bao giờ lộ cookie/token/phiên đăng nhập (quy tắc trong [AGENTS.md](AGENTS.md)).
- **Nộp bài & thao tác quiz** luôn phải chuẩn bị trước và chờ bạn xác nhận rõ ràng (`confirmed=true`).
- **Giới hạn hiện tại:** nộp 1 file đã kiểm chứng (thay thế/nhiều file & ghi quiz chưa kiểm chứng đầy đủ); tin nhắn chỉ liệt kê hội thoại; Google Drive chỉ hỗ trợ link công khai.

## Tài liệu chi tiết

- [Tính năng & danh sách tool](docs/CAPABILITIES.md)
- [Đăng nhập & bảo mật phiên](docs/AUTHENTICATION.md)
- [Xử lý sự cố Windows](docs/TROUBLESHOOTING-WINDOWS.md) · [Linux](docs/TROUBLESHOOTING-LINUX.md)
