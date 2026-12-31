from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from uit_mcp import auth as auth_module
from uit_mcp import browser_deadlines as browser_module
from uit_mcp.browser_deadlines import BrowserDeadlineService
from uit_mcp.config import Settings
from uit_mcp.errors import MissingConfigurationError
from uit_mcp.mcp_server import build_mcp_server


class _Locator:
    def __init__(self, *, count: int = 0, body_class: str = "") -> None:
        self._count = count
        self._body_class = body_class

    async def get_attribute(self, _name: str) -> str:
        return self._body_class

    async def count(self) -> int:
        return self._count


class _FakePage:
    def __init__(self, account: object = "111", *, body_class: str = "", redirect: bool = False, failure: Exception | None = None) -> None:
        self.url = "https://courses.example.test/"
        self.account = account
        self.body_class = body_class
        self.redirect = redirect
        self.failure = failure
        self.context = self
        self.goto_calls: list[str] = []
        self.closed = False

    async def goto(self, url: str, **_: object) -> None:
        self.goto_calls.append(url)
        if self.failure is not None:
            raise self.failure
        self.url = "https://courses.example.test/login/index.php" if self.redirect else f"https://courses.example.test/my/"

    async def evaluate(self, _script: str) -> object:
        return self.account

    def locator(self, selector: str) -> _Locator:
        if selector == "body":
            return _Locator(count=1, body_class=self.body_class)
        if "logout" in selector:
            return _Locator(count=1)
        return _Locator()

    async def close(self) -> None:
        self.closed = True


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self.page = page
        self.closed = False
        self.request = None

    async def new_page(self) -> _FakePage:
        return self.page

    async def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self, context: _FakeContext) -> None:
        self.context = context
        self.closed = False

    async def new_context(self, **_: object) -> _FakeContext:
        return self.context

    async def close(self) -> None:
        self.closed = True


class _FakePlaywright:
    def __init__(self, page: _FakePage) -> None:
        self.page = page
        self.closed = False
        self.chromium = SimpleNamespace(launch=self._launch)

    async def _launch(self, **_: object) -> _FakeBrowser:
        self.context = _FakeContext(self.page)
        return _FakeBrowser(self.context)

    async def stop(self) -> None:
        self.closed = True


class _PlaywrightManager:
    def __init__(self, page: _FakePage, fail_on_start: Exception | None = None) -> None:
        self.page = page
        self.fail_on_start = fail_on_start
        self.instance: _FakePlaywright | None = None

    async def start(self) -> _FakePlaywright:
        if self.fail_on_start is not None:
            raise self.fail_on_start
        self.instance = _FakePlaywright(self.page)
        return self.instance


def _install_browser(monkeypatch: pytest.MonkeyPatch, page: _FakePage, *, fail_on_start: Exception | None = None) -> _PlaywrightManager:
    manager = _PlaywrightManager(page, fail_on_start=fail_on_start)
    monkeypatch.setattr(browser_module, "async_playwright", lambda: manager)
    return manager


@pytest.mark.asyncio
async def test_owned_browser_reports_disconnected_without_auth_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _install_browser(monkeypatch, _FakePage())
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", auth_state_path=tmp_path / "missing.json", storage_root=tmp_path)
    )
    state = await service.authentication_state()
    assert state["state"] == "disconnected"
    assert state["authenticated"] is False
    assert state["reauthenticate_with"] == "uit-mcp-login"
    assert manager.instance is None


@pytest.mark.asyncio
async def test_owned_browser_reuses_page_and_reloads_replaced_auth_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    auth_path = tmp_path / "state.json"
    auth_path.write_text("{}", encoding="utf-8")
    first_page = _FakePage("111")
    manager = _install_browser(monkeypatch, first_page)
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", auth_state_path=auth_path, storage_root=tmp_path)
    )
    first = await service.authentication_state()
    assert first["state"] == "connected"
    assert service._account_id == "111"
    first_context = manager.instance.context  # type: ignore[union-attr]
    assert await service.authentication_status() is True
    assert first_context.closed is False

    second_page = _FakePage("222")
    manager.page = second_page
    auth_path.write_text('{"changed": true}', encoding="utf-8")
    second = await service.authentication_state()
    assert second["state"] == "connected"
    assert first_context.closed is True
    assert service._account_id == "222"
    assert second_page.goto_calls == ["https://courses.example.test/my/"]
    assert await service.authentication_status() is True
    assert first_page.goto_calls[-1] == "https://courses.example.test/my/"


@pytest.mark.asyncio
async def test_deleted_auth_state_closes_owned_browser_and_blocks_academic_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    auth_path = tmp_path / "state.json"
    auth_path.write_text("{}", encoding="utf-8")
    page = _FakePage("111")
    manager = _install_browser(monkeypatch, page)
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", auth_state_path=auth_path, storage_root=tmp_path)
    )
    assert (await service.authentication_state())["state"] == "connected"
    context = manager.instance.context  # type: ignore[union-attr]
    auth_path.unlink()
    state = await service.authentication_state()
    assert state["state"] == "disconnected"
    assert context.closed is True
    assert service._account_id is None
    with pytest.raises(MissingConfigurationError, match="Saved browser authentication state"):
        await service.courses()
    with pytest.raises(MissingConfigurationError):
        await service.read_resource("courses/anything.txt")


@pytest.mark.asyncio
async def test_auth_reload_failure_reports_connection_failed_and_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    auth_path = tmp_path / "state.json"
    auth_path.write_text("{}", encoding="utf-8")
    page = _FakePage("111")
    manager = _install_browser(monkeypatch, page)
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", auth_state_path=auth_path, storage_root=tmp_path)
    )
    assert (await service.authentication_state())["state"] == "connected"
    old_context = manager.instance.context  # type: ignore[union-attr]

    async def fail_start() -> None:
        raise PlaywrightError("sensitive path C:/private/state.json")

    manager.start = fail_start  # type: ignore[method-assign]
    auth_path.write_text('{"replacement": true}', encoding="utf-8")
    state = await service.authentication_state()
    assert state["state"] == "connection_failed"
    assert state["authenticated"] is False
    assert "private" not in str(state)
    assert old_context.closed is True
    assert service._account_id is None


@pytest.mark.asyncio
async def test_injected_page_reports_all_states_without_disk_auth_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager = _install_browser(monkeypatch, _FakePage())
    settings = Settings(base_url="https://courses.example.test", backend_mode="browser", auth_state_path=tmp_path / "missing.json", storage_root=tmp_path)
    connected = BrowserDeadlineService(settings, page=_FakePage("111"))  # type: ignore[arg-type]
    assert (await connected.authentication_state())["state"] == "connected"
    assert connected._page is not None

    expired = BrowserDeadlineService(settings, page=_FakePage(redirect=True))  # type: ignore[arg-type]
    assert (await expired.authentication_state())["state"] == "expired"

    failed = BrowserDeadlineService(settings, page=_FakePage(failure=PlaywrightTimeoutError("private /tmp/state.json")))  # type: ignore[arg-type]
    failed_state = await failed.authentication_state()
    assert failed_state["state"] == "connection_failed"
    assert failed_state["message"] == "Moodle authentication check timed out"
    assert "private" not in str(failed_state)
    assert manager.instance is None


@pytest.mark.asyncio
async def test_auth_state_switch_updates_account_scoped_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    auth_path = tmp_path / "state.json"
    auth_path.write_text("{}", encoding="utf-8")
    first_page = _FakePage("111")
    manager = _install_browser(monkeypatch, first_page)
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", auth_state_path=auth_path, storage_root=tmp_path)
    )
    await service.authentication_state()
    assert service._account_scope() == "111"
    auth_path.write_text('{"account": "222"}', encoding="utf-8")
    manager.page = _FakePage("222")
    await service.authentication_state()
    assert service._account_scope() == "222"
    assert (await service.list_stored_resources()) == []


@pytest.mark.asyncio
async def test_mcp_get_auth_status_exposes_connection_state_and_keeps_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_browser(monkeypatch, _FakePage())
    settings = Settings(base_url="https://courses.example.test", backend_mode="browser", auth_state_path=tmp_path / "missing.json", storage_root=tmp_path)
    service = BrowserDeadlineService(settings)
    server = build_mcp_server(settings=settings, browser_deadlines=service)
    async with create_connected_server_and_client_session(server) as session:
        await session.initialize()
        tools = (await session.list_tools()).tools
        assert len(tools) == 40
        result = await session.call_tool("get_auth_status", {})
        server_status = await session.call_tool("get_server_status", {})
    assert result.isError is False, result.content
    payload = result.structuredContent["result"] if "result" in result.structuredContent else result.structuredContent
    assert payload["backend"] == "browser"
    assert payload["state"] == "disconnected"
    assert payload["authenticated"] is False
    assert payload["reauthenticate_with"] == "uit-mcp-login"
    assert server_status.isError is False
    assert server_status.structuredContent["source_file"].endswith("/src/uit_mcp/mcp_server.py")
    assert len(server_status.structuredContent["git_commit"]) == 40
    assert len(server_status.structuredContent["source_fingerprint"]) == 64


class _SyncPage:
    def __init__(self, *, url: str = "https://courses.example.test/my/", body_class: str = "") -> None:
        self.url = url
        self.body_class = body_class

    def goto(self, url: str, **_: object) -> None:
        self.url = url

    def locator(self, _selector: str) -> SimpleNamespace:
        return SimpleNamespace(get_attribute=lambda _name: self.body_class)


class _SyncContext:
    def __init__(self, page: _SyncPage, storage: list[str], failure: Exception | None = None) -> None:
        self.page = page
        self.storage = storage
        self.failure = failure

    def new_page(self) -> _SyncPage:
        return self.page

    def storage_state(self, *, path: str) -> None:
        self.storage.append(path)
        if self.failure is not None:
            raise self.failure
        Path(path).write_text("{}", encoding="utf-8")


class _SyncBrowser:
    def __init__(self, context: _SyncContext) -> None:
        self.context = context
        self.closed = False

    def new_context(self) -> _SyncContext:
        return self.context

    def close(self) -> None:
        self.closed = True


class _SyncChromium:
    def __init__(self, context: _SyncContext) -> None:
        self.context = context

    def launch(self, *, headless: bool) -> _SyncBrowser:
        assert headless is False
        return _SyncBrowser(self.context)


class _SyncPlaywright:
    def __init__(self, context: _SyncContext) -> None:
        self.chromium = _SyncChromium(context)

    def __enter__(self) -> "_SyncPlaywright":
        return self

    def __exit__(self, *_: object) -> None:
        return None


def _install_sync_login(monkeypatch: pytest.MonkeyPatch, page: _SyncPage, storage: list[str], *, failure: Exception | None = None) -> None:
    context = _SyncContext(page, storage, failure=failure)
    monkeypatch.setattr(auth_module, "sync_playwright", lambda: _SyncPlaywright(context))
    monkeypatch.setattr("builtins.input", lambda _prompt: "")


def test_save_interactive_auth_state_writes_atomically_and_leaves_no_temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state.json"
    path.write_text("old", encoding="utf-8")
    storage: list[str] = []
    page = _SyncPage()
    _install_sync_login(monkeypatch, page, storage)
    import os
    published_modes = []
    real_replace = os.replace

    def check_private_before_publish(source, destination):
        published_modes.append(Path(source).stat().st_mode & 0o777)
        real_replace(source, destination)

    monkeypatch.setattr(auth_module.os, "replace", check_private_before_publish)
    saved = auth_module.save_interactive_auth_state(Settings(auth_state_path=path))
    assert saved == path
    assert path.read_text(encoding="utf-8") == "{}"
    assert published_modes == [0o600]
    assert len(storage) == 1 and storage[0] != str(path)
    assert list(tmp_path.glob("*.tmp")) == []


def test_save_interactive_auth_state_fails_closed_if_private_mode_cannot_be_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state.json"
    path.write_text("old", encoding="utf-8")
    page = _SyncPage()
    _install_sync_login(monkeypatch, page, [])

    def deny_chmod(*_args, **_kwargs):
        raise OSError("permission update denied")

    monkeypatch.setattr(auth_module.os, "chmod", deny_chmod)
    with pytest.raises(OSError):
        auth_module.save_interactive_auth_state(Settings(auth_state_path=path))
    assert path.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.glob("*.tmp")) == []


def test_save_interactive_auth_state_preserves_existing_file_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state.json"
    path.write_text("old", encoding="utf-8")
    storage: list[str] = []
    page = _SyncPage()
    _install_sync_login(monkeypatch, page, storage, failure=OSError("disk full"))
    with pytest.raises(OSError):
        auth_module.save_interactive_auth_state(Settings(auth_state_path=path))
    assert path.read_text(encoding="utf-8") == "old"
    assert list(tmp_path.glob("*.tmp")) == []


def test_credential_enrollment_stores_only_confirmed_https_origins(capsys: pytest.CaptureFixture[str]) -> None:
    class Store:
        saved = None

        def save(self, credentials):
            self.saved = credentials

    secret_prompts = []
    confirmed = []
    store = Store()

    auth_module.save_credentials_interactively(
        "https://courses.uit.edu.vn",
        ["https://courses.uit.edu.vn", "https://sso.uit.edu.vn", "https://other.example.test"],
        store,
        secret_prompt=lambda prompt: secret_prompts.append(prompt) or ("24520001" if prompt == "MSSV: " else "hidden-test-password"),
        confirm_origin=lambda origin: confirmed.append(origin) or origin == "https://sso.uit.edu.vn",
    )

    assert store.saved.mssv == "24520001"
    assert store.saved.password == "hidden-test-password"
    assert store.saved.confirmed_origins == ("https://courses.uit.edu.vn", "https://sso.uit.edu.vn")
    assert secret_prompts == ["MSSV: ", "Password: "]
    assert set(confirmed) == {"https://sso.uit.edu.vn", "https://other.example.test"}
    assert capsys.readouterr().out == ""


def test_credential_enrollment_origin_capture_ignores_iframe_and_http() -> None:
    class Frame:
        def __init__(self, url):
            self.url = url

    main = Frame("https://courses.uit.edu.vn/login/index.php")
    iframe = Frame("https://embedded.example.test/login")
    page = SimpleNamespace(main_frame=main)
    origins = set()

    auth_module._record_main_frame_origin(page, main, origins)
    auth_module._record_main_frame_origin(page, iframe, origins)
    main.url = "http://insecure.example.test/login"
    auth_module._record_main_frame_origin(page, main, origins)

    assert origins == {"https://courses.uit.edu.vn"}


def test_login_credential_management_cli_never_prints_credential_values(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    class Store:
        deleted = False

        def enabled(self):
            return True

        def delete(self):
            self.deleted = True
            return True

    store = Store()
    monkeypatch.setattr(auth_module, "KeyringCredentialStore", lambda: store)

    auth_module.main(["--credential-status"])
    status_output = capsys.readouterr().out
    auth_module.main(["--disable-saved-credentials"])
    delete_output = capsys.readouterr().out

    assert status_output.strip() == "Saved credential reauthentication: enabled"
    assert delete_output.strip() == "Saved credential reauthentication disabled"
    assert store.deleted is True
    assert "24520001" not in status_output + delete_output
    assert "hidden-test-password" not in status_output + delete_output


@pytest.mark.asyncio
async def test_pre_action_reauth_persists_refreshed_state_before_allowing_read(tmp_path: Path) -> None:
    class Context:
        async def storage_state(self, *, path: str) -> None:
            Path(path).write_text('{"cookies": []}', encoding="utf-8")

    class Page(_FakePage):
        def __init__(self):
            super().__init__(redirect=True)
            self.url = "https://courses.example.test/login/index.php"
            self.context = Context()

    class Reauth:
        calls = 0

        async def reauthenticate(self, page):
            self.calls += 1
            page.url = "https://courses.example.test/my/"
            return True

    auth_path = tmp_path / "auth-state.json"
    reauth = Reauth()
    page = Page()
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", auth_state_path=auth_path),
        page=page,
        credential_reauth=reauth,
    )

    await service.pre_action_session_check(page)

    assert reauth.calls == 1
    assert auth_path.read_text(encoding="utf-8") == '{"cookies": []}'
    assert service._loaded_auth_signature == service._auth_state_signature()
    assert service._account_id == "111"


@pytest.mark.asyncio
async def test_pre_action_reauth_failure_blocks_action(tmp_path: Path) -> None:
    class Reauth:
        async def reauthenticate(self, _page):
            return False

    page = _FakePage(redirect=True)
    page.url = "https://courses.example.test/login/index.php"
    service = BrowserDeadlineService(
        Settings(base_url="https://courses.example.test", backend_mode="browser", auth_state_path=tmp_path / "missing.json"),
        page=page,
        credential_reauth=Reauth(),
    )

    with pytest.raises(browser_module.BrowserSessionExpiredError):
        await service.pre_action_session_check(page)
    assert not (tmp_path / "missing.json").exists()


def test_save_interactive_auth_state_wait_mode_skips_input(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state.json"
    storage: list[str] = []

    class _PollingPage:
        def __init__(self) -> None:
            self.goto_url: str | None = None
            self.polls = 0

        @property
        def url(self) -> str:
            if self.goto_url is not None:
                return self.goto_url
            return "https://courses.example.test/my/" if self.polls >= 2 else "https://courses.example.test/login/index.php"

        def goto(self, url: str, **_: object) -> None:
            self.goto_url = url if "/my/" in url else None

        def is_closed(self) -> bool:
            self.polls += 1
            return False

        def locator(self, selector: str) -> SimpleNamespace:
            if selector == "body":
                return SimpleNamespace(get_attribute=lambda _name: "notloggedin" if "/login/" in self.url else "")
            return SimpleNamespace(count=lambda: 1 if "/login/" not in self.url else 0)

    page = _PollingPage()
    context = _SyncContext(page, storage)
    monkeypatch.setattr(auth_module, "sync_playwright", lambda: _SyncPlaywright(context))
    monkeypatch.setattr("builtins.input", lambda _prompt: (_ for _ in ()).throw(AssertionError("input must not be called")))
    saved = auth_module.save_interactive_auth_state(
        Settings(base_url="https://courses.example.test", auth_state_path=path),
        wait_for_login=True,
        wait_timeout_seconds=5.0,
        poll_interval_seconds=0.0,
    )
    assert saved == path
    assert path.read_text(encoding="utf-8") == "{}"
    assert storage


def test_save_interactive_auth_state_wait_mode_errors_on_close_and_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _ClosedPage:
        url = "https://courses.example.test/login/index.php"
        def goto(self, url: str, **_: object) -> None: self.url = url
        def is_closed(self) -> bool: return True
        def locator(self, _selector: str) -> SimpleNamespace:
            return SimpleNamespace(get_attribute=lambda _name: "notloggedin", count=lambda: 0)

    monkeypatch.setattr(auth_module, "sync_playwright", lambda: _SyncPlaywright(_SyncContext(_ClosedPage(), [])))
    with pytest.raises(RuntimeError, match="closed"):
        auth_module.save_interactive_auth_state(
            Settings(base_url="https://courses.example.test", auth_state_path=tmp_path / "closed.json"),
            wait_for_login=True,
            wait_timeout_seconds=1.0,
            poll_interval_seconds=0.0,
        )

    class _StuckLoginPage:
        url = "https://courses.example.test/login/index.php"
        def goto(self, url: str, **_: object) -> None: self.url = url
        def is_closed(self) -> bool: return False
        def locator(self, _selector: str) -> SimpleNamespace:
            return SimpleNamespace(get_attribute=lambda _name: "notloggedin", count=lambda: 0)

    monkeypatch.setattr(auth_module, "sync_playwright", lambda: _SyncPlaywright(_SyncContext(_StuckLoginPage(), [])))
    with pytest.raises(RuntimeError, match="Timed out"):
        auth_module.save_interactive_auth_state(
            Settings(base_url="https://courses.example.test", auth_state_path=tmp_path / "timeout.json"),
            wait_for_login=True,
            wait_timeout_seconds=0.02,
            poll_interval_seconds=0.005,
        )


def test_auth_main_enables_wait_for_non_tty_and_wait_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    def fake_save(settings, **kwargs):
        calls.append({"path": settings.auth_state_path, **kwargs})
        return settings.auth_state_path

    monkeypatch.setattr(auth_module, "save_interactive_auth_state", fake_save)
    monkeypatch.setattr(auth_module.sys, "stdin", SimpleNamespace(isatty=lambda: False))
    assert auth_module.main(["--auth-state", str(tmp_path / "a.json")]) == 0
    assert calls[-1]["wait_for_login"] is True

    monkeypatch.setattr(auth_module.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    assert auth_module.main(["--auth-state", str(tmp_path / "b.json"), "--wait"]) == 0
    assert calls[-1]["wait_for_login"] is True


def test_save_interactive_auth_state_wait_mode_pumps_playwright_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state.json"
    storage: list[str] = []

    class _EventLoopPage:
        def __init__(self) -> None:
            self.url = "https://courses.example.test/login/index.php"
            self.wait_calls: list[int] = []
            self.body_timeouts: list[int | None] = []

        def goto(self, url: str, **_: object) -> None:
            self.url = url

        def is_closed(self) -> bool:
            return False

        def wait_for_timeout(self, ms: int) -> None:
            self.wait_calls.append(ms)
            if len(self.wait_calls) >= 2:
                self.url = "https://courses.example.test/my/"

        def locator(self, selector: str) -> SimpleNamespace:
            if selector == "body":
                def get_attr(_name: str, timeout: int | None = None) -> str:
                    self.body_timeouts.append(timeout)
                    return "notloggedin" if "/login/" in self.url else ""
                return SimpleNamespace(get_attribute=get_attr)
            return SimpleNamespace(count=lambda: 1 if "/login/" not in self.url else 0)

    page = _EventLoopPage()
    context = _SyncContext(page, storage)
    monkeypatch.setattr(auth_module, "sync_playwright", lambda: _SyncPlaywright(context))
    saved = auth_module.save_interactive_auth_state(
        Settings(base_url="https://courses.example.test", auth_state_path=path),
        wait_for_login=True,
        wait_timeout_seconds=5.0,
        poll_interval_seconds=0.05,
    )
    assert saved == path
    assert path.read_text(encoding="utf-8") == "{}"
    assert storage
    assert len(page.wait_calls) == 2
    assert 1000 in page.body_timeouts


def test_save_interactive_auth_state_wait_mode_detects_second_tab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "state.json"
    storage: list[str] = []

    class _Tab:
        def __init__(self, url: str) -> None:
            self.url = url
            self.goto_urls: list[str] = []

        def goto(self, url: str, **_: object) -> None:
            self.goto_urls.append(url)
            self.url = url

        def is_closed(self) -> bool:
            return False

        def wait_for_timeout(self, _ms: int) -> None:
            pass

        def locator(self, selector: str) -> SimpleNamespace:
            if selector == "body":
                return SimpleNamespace(get_attribute=lambda _name, timeout=None: "notloggedin" if "/login/" in self.url else "")
            return SimpleNamespace(count=lambda: 1 if "/login/" not in self.url else 0)

    login_tab = _Tab("https://courses.example.test/login/index.php")
    sso_tab = _Tab("https://courses.example.test/my/")

    class _MultiTabContext:
        def __init__(self) -> None:
            self.pages = [login_tab, sso_tab]

        def new_page(self) -> _Tab:
            return login_tab

        def storage_state(self, *, path: str) -> None:
            storage.append(path)
            Path(path).write_text("{}", encoding="utf-8")

    monkeypatch.setattr(auth_module, "sync_playwright", lambda: _SyncPlaywright(_MultiTabContext()))
    saved = auth_module.save_interactive_auth_state(
        Settings(base_url="https://courses.example.test", auth_state_path=path),
        wait_for_login=True,
        wait_timeout_seconds=2.0,
        poll_interval_seconds=0.05,
    )
    assert saved == path
    assert sso_tab.goto_urls == ["https://courses.example.test/my/"]
    assert storage


@pytest.mark.asyncio
async def test_auth_state_exposes_reauthenticate_command_and_server_instructions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install_browser(monkeypatch, _FakePage())
    settings = Settings(base_url="https://courses.example.test", backend_mode="browser", auth_state_path=tmp_path / "missing.json", storage_root=tmp_path)
    service = BrowserDeadlineService(settings)
    state = await service.authentication_state()
    assert isinstance(state["reauthenticate_command"], str)
    assert "uit-mcp-login" in state["reauthenticate_command"] or "-m uit_mcp.auth" in state["reauthenticate_command"]
    server = build_mcp_server(settings=settings, browser_deadlines=service)
    assert "reauthenticate_command" in server.instructions
    assert "uit-mcp-login --wait" in server.instructions
