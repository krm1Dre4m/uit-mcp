"""Authentication providers for Moodle's legacy web-service protocol."""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from typing import Protocol, runtime_checkable

from .errors import AuthenticationError, MissingConfigurationError


@runtime_checkable
class AuthProvider(Protocol):
    """Supply authentication fields for a Moodle REST form request."""

    def apply(self, form: MutableMapping[str, str]) -> None:
        """Add authentication fields without exposing them to callers."""


class TokenAuthProvider:
    """Inject an officially provisioned Moodle web-service token.

    REST calls use ``wstoken`` in the form body. The dedicated Moodle file
    endpoint uses the equivalent ``token`` query parameter; both are applied
    only at request construction time and are never stored in models/manifests.
    """

    __slots__ = ("__token",)

    def __init__(self, token: str | None) -> None:
        if token is None or not token.strip():
            raise MissingConfigurationError("Moodle web-service token is not configured")
        self.__token = token.strip()

    @classmethod
    def from_env(cls, variable: str = "UIT_MOODLE_WS_TOKEN") -> "TokenAuthProvider":
        return cls(os.getenv(variable))

    def apply(self, form: MutableMapping[str, str]) -> None:
        form["wstoken"] = self.__token

    def apply_file_query(self, query: MutableMapping[str, str]) -> None:
        """Add authentication for ``/webservice/pluginfile.php`` transiently."""
        query["token"] = self.__token

    def __repr__(self) -> str:
        return "TokenAuthProvider(token=<redacted>)"
