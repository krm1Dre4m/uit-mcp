"""Opt-in credentials stored only through a local operating-system keyring."""

from __future__ import annotations

import importlib
import json
from dataclasses import dataclass, field
from urllib.parse import urlsplit


class CredentialStoreUnavailableError(RuntimeError):
    """The local operating-system keyring cannot safely store credentials."""


_SERVICE = "uit-mcp.credentials"
_ACCOUNT = "uit-mcp"
_LOCAL_BACKENDS = {
    "keyring.backends.SecretService.Keyring",
    "keyring.backends.Windows.WinVaultKeyring",
    "keyring.backends.macOS.Keyring",
    "keyring.backends.OS_X.Keyring",
    "keyring.backends.kwallet.DBusKeyring",
}


def _canonical_origin(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("confirmed origins must be bare HTTPS origins")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValueError("confirmed origins must be bare HTTPS origins") from None
    if (parsed.scheme.casefold() != "https" or not hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in {"", "/"}
            or parsed.query or parsed.fragment or "*" in hostname):
        raise ValueError("confirmed origins must be bare HTTPS origins")
    host = hostname.encode("idna").decode("ascii").casefold()
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc += f":{port}"
    return f"https://{netloc}"


@dataclass(frozen=True)
class SavedCredentials:
    """Credentials and the exact HTTPS origins approved for autofill."""

    mssv: str = field(repr=False)
    password: str = field(repr=False)
    confirmed_origins: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.mssv, str) or not self.mssv.strip():
            raise ValueError("MSSV must not be empty")
        if not isinstance(self.password, str) or not self.password:
            raise ValueError("password must not be empty")
        if not isinstance(self.confirmed_origins, tuple) or not self.confirmed_origins:
            raise ValueError("at least one confirmed HTTPS origin is required")
        origins = tuple(dict.fromkeys(_canonical_origin(origin) for origin in self.confirmed_origins))
        object.__setattr__(self, "confirmed_origins", origins)


class KeyringCredentialStore:
    """Store one credential record in a supported local OS keyring backend."""

    def __init__(self, keyring_api=None) -> None:
        if keyring_api is None:
            try:
                keyring_api = importlib.import_module("keyring")
            except ImportError:
                raise CredentialStoreUnavailableError("local OS keyring support is unavailable") from None
        self._keyring = keyring_api

    def _check_local_backend(self) -> None:
        try:
            backend = self._keyring.get_keyring()
            backend_name = f"{type(backend).__module__}.{type(backend).__name__}"
            priority = float(getattr(backend, "priority", 0))
        except Exception:
            raise CredentialStoreUnavailableError("local OS keyring is unavailable") from None
        if backend_name not in _LOCAL_BACKENDS or priority <= 0:
            raise CredentialStoreUnavailableError("a supported local OS keyring is unavailable")

    def save(self, credentials: SavedCredentials) -> None:
        if not isinstance(credentials, SavedCredentials):
            raise TypeError("credentials must be SavedCredentials")
        self._check_local_backend()
        payload = json.dumps({
            "mssv": credentials.mssv,
            "password": credentials.password,
            "confirmed_origins": list(credentials.confirmed_origins),
        }, ensure_ascii=False, separators=(",", ":"))
        try:
            self._keyring.set_password(_SERVICE, _ACCOUNT, payload)
        except Exception:
            raise CredentialStoreUnavailableError("could not save credentials in the local OS keyring") from None

    def load(self) -> SavedCredentials | None:
        self._check_local_backend()
        try:
            payload = self._keyring.get_password(_SERVICE, _ACCOUNT)
        except Exception:
            raise CredentialStoreUnavailableError("could not read credentials from the local OS keyring") from None
        if payload is None:
            return None
        try:
            value = json.loads(payload)
            if not isinstance(value, dict):
                raise ValueError
            return SavedCredentials(
                mssv=value["mssv"], password=value["password"],
                confirmed_origins=tuple(value["confirmed_origins"]),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            raise CredentialStoreUnavailableError("saved local keyring entry is invalid; run credential enrollment again") from None

    def delete(self) -> bool:
        self._check_local_backend()
        try:
            exists = self._keyring.get_password(_SERVICE, _ACCOUNT) is not None
            if exists:
                self._keyring.delete_password(_SERVICE, _ACCOUNT)
            return exists
        except Exception:
            raise CredentialStoreUnavailableError("could not delete credentials from the local OS keyring") from None

    def enabled(self) -> bool:
        return self.load() is not None
