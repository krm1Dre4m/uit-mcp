from __future__ import annotations

import pytest


def _store_types():
    from uit_mcp.credential_store import KeyringCredentialStore, SavedCredentials

    return KeyringCredentialStore, SavedCredentials


_FakeBackend = type("Keyring", (), {"priority": 5, "__module__": "keyring.backends.SecretService"})


class _FakeKeyring:
    def __init__(self, backend=None):
        self.backend = backend or _FakeBackend()
        self.items = {}

    def get_keyring(self):
        return self.backend

    def set_password(self, service, username, secret):
        self.items[(service, username)] = secret

    def get_password(self, service, username):
        return self.items.get((service, username))

    def delete_password(self, service, username):
        del self.items[(service, username)]


def test_keyring_store_round_trips_credentials_and_reports_enabled():
    KeyringCredentialStore, SavedCredentials = _store_types()
    keyring = _FakeKeyring()
    store = KeyringCredentialStore(keyring_api=keyring)
    credentials = SavedCredentials(
        mssv="24520001", password="local-only-test-password",
        confirmed_origins=("https://courses.uit.edu.vn", "https://sso.uit.edu.vn"),
    )

    assert store.enabled() is False
    store.save(credentials)

    assert store.load() == credentials
    assert store.enabled() is True
    assert len(keyring.items) == 1


def test_keyring_store_delete_removes_only_its_entry():
    KeyringCredentialStore, SavedCredentials = _store_types()
    keyring = _FakeKeyring()
    store = KeyringCredentialStore(keyring_api=keyring)
    store.save(SavedCredentials("24520001", "local-only-test-password", ("https://courses.uit.edu.vn",)))
    keyring.items[("another-app", "account")] = "unrelated"

    assert store.delete() is True
    assert store.delete() is False
    assert keyring.items == {("another-app", "account"): "unrelated"}


@pytest.mark.parametrize("origin", [
    "http://courses.uit.edu.vn",
    "https://user:password@sso.uit.edu.vn",
    "https://sso.uit.edu.vn/path",
    "https://*.uit.edu.vn",
])
def test_keyring_store_rejects_unsafe_confirmed_origins(origin):
    with pytest.raises(ValueError, match="HTTPS origin"):
        _store_types()[1]("24520001", "local-only-test-password", (origin,))


def test_keyring_store_rejects_non_local_backend_without_plaintext_fallback(tmp_path):
    KeyringCredentialStore, SavedCredentials = _store_types()
    remote_backend_type = type("RemoteBackend", (), {"priority": 10, "__module__": "third_party.cloud_keyring"})
    remote_backend = remote_backend_type()
    store = KeyringCredentialStore(keyring_api=_FakeKeyring(backend=remote_backend))
    credentials = SavedCredentials("24520001", "local-only-test-password", ("https://courses.uit.edu.vn",))

    with pytest.raises(RuntimeError, match="local OS keyring"):
        store.save(credentials)

    assert list(tmp_path.iterdir()) == []
