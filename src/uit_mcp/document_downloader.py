"""Streaming, token-authenticated Moodle document downloads."""

from __future__ import annotations

import math
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from .auth_providers import AuthProvider
from .course_models import DownloadReference
from .errors import (
    AuthenticationError,
    DownloadHTTPError,
    DownloadNetworkError,
    DownloadRejectedError,
    DownloadTimeoutError,
    InvalidFileReferenceError,
)


@dataclass(frozen=True)
class DownloadedFile:
    size: int
    sha256: str


def _safe_endpoint(base_url: str, reference: DownloadReference) -> str:
    parts = urlsplit(base_url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise InvalidFileReferenceError("configured Moodle URL is invalid")
    path = parts.path.rstrip("/") + reference.path
    return urlunsplit((parts.scheme, parts.netloc, path, "", ""))


class MoodleDocumentDownloader:
    """Download only validated Moodle file references; never follows redirects."""

    def __init__(
        self,
        base_url: str,
        auth: AuthProvider,
        *,
        timeout_seconds: float = 30.0,
        max_file_size: int = 100 * 1024 * 1024,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not math.isfinite(timeout_seconds) or timeout_seconds <= 0 or timeout_seconds > 300:
            raise ValueError("timeout_seconds must be finite, greater than 0, and at most 300")
        if not isinstance(max_file_size, int) or isinstance(max_file_size, bool) or max_file_size < 0:
            raise ValueError("max_file_size must be a non-negative integer")
        self.base_url = base_url.rstrip("/")
        self.auth = auth
        self.max_file_size = max_file_size
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=False)
        self._owns_client = client is None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> "MoodleDocumentDownloader":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def download(
        self,
        reference: DownloadReference,
        destination: Path,
        *,
        expected_size: int | None = None,
        replace_existing: bool = False,
    ) -> DownloadedFile:
        if not isinstance(reference, DownloadReference):
            raise InvalidFileReferenceError("document download reference is invalid")
        if expected_size is not None and (not isinstance(expected_size, int) or expected_size < 0):
            raise DownloadRejectedError("document size metadata is invalid")
        destination = destination.resolve()
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            query: dict[str, str] = {}
            apply_file_query = getattr(self.auth, "apply_file_query", None)
            if not callable(apply_file_query):
                raise AuthenticationError("authentication provider cannot authenticate Moodle file downloads")
            try:
                apply_file_query(query)
            except Exception:
                raise AuthenticationError("authentication provider could not supply file credentials") from None
            if set(query) != {"token"} or not query["token"]:
                raise AuthenticationError("authentication provider supplied invalid file credentials")
            endpoint = _safe_endpoint(self.base_url, reference)
            async with self._client.stream("GET", endpoint, params=query, follow_redirects=False) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    raise DownloadRejectedError("Moodle file endpoint returned a redirect")
                if response.status_code < 200 or response.status_code >= 300:
                    raise DownloadHTTPError(response.status_code)
                content_length = response.headers.get("content-length")
                declared_size: int | None = None
                if content_length is not None:
                    try:
                        declared_size = int(content_length)
                    except ValueError:
                        raise DownloadRejectedError("document server returned an invalid content length") from None
                    if declared_size < 0:
                        raise DownloadRejectedError("document server returned an invalid content length")
                    if declared_size > self.max_file_size or (expected_size is not None and declared_size != expected_size):
                        raise DownloadRejectedError("document size does not meet configured limits")
                content_type = response.headers.get("content-type", "").casefold()
                if "text/html" in content_type or "application/xhtml" in content_type:
                    raise DownloadRejectedError("Moodle returned an unexpected HTML response")
                temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.part")
                temporary.unlink(missing_ok=True)
                import hashlib
                digest = hashlib.sha256()
                total = 0
                first = bytearray()
                with temporary.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        if not chunk:
                            continue
                        if len(first) < 512:
                            first.extend(chunk[: 512 - len(first)])
                        total += len(chunk)
                        if total > self.max_file_size or (expected_size is not None and total > expected_size):
                            raise DownloadRejectedError("document exceeds the configured size or Moodle metadata")
                        digest.update(chunk)
                        handle.write(chunk)
                sample = bytes(first).lstrip().lower()
                if sample.startswith(b"<!doctype html") or sample.startswith(b"<html") or b"<body" in sample[:512] and b"login" in sample[:512]:
                    raise DownloadRejectedError("Moodle returned an unexpected HTML response")
                if declared_size is not None and total != declared_size:
                    raise DownloadRejectedError("downloaded document size differs from content length")
                if expected_size is not None and total != expected_size:
                    raise DownloadRejectedError("downloaded document size differs from Moodle metadata")
                if destination.exists() and not replace_existing:
                    raise DownloadRejectedError("destination already exists; refusing to overwrite an unrelated file")
                os.replace(temporary, destination)
                temporary = None
                return DownloadedFile(size=total, sha256=digest.hexdigest())
        except DownloadHTTPError:
            raise
        except DownloadRejectedError:
            raise
        except httpx.TimeoutException:
            raise DownloadTimeoutError("Moodle document download timed out") from None
        except httpx.RequestError:
            raise DownloadNetworkError("could not connect to the Moodle file service") from None
        except OSError:
            raise DownloadNetworkError("could not write the Moodle document locally") from None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
