"""Safe, typed exceptions for Moodle API calls and document retrieval."""

from __future__ import annotations


class MoodleClientError(Exception):
    """Base for errors whose messages are safe to show to a caller."""


class MissingConfigurationError(MoodleClientError):
    pass


class AuthenticationError(MoodleClientError):
    pass


class ReadOnlyViolation(MoodleClientError):
    pass


class UnsupportedCapabilityError(MoodleClientError):
    """The requested operation is not available in this backend or account."""


class SubmissionDisabledError(ReadOnlyViolation):
    """Assignment submission is deliberately disabled until explicitly configured."""


class NetworkError(MoodleClientError):
    pass


class RequestTimeoutError(NetworkError):
    pass


class HTTPStatusError(MoodleClientError):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"Moodle server returned HTTP {status_code}")


class ResponseFormatError(MoodleClientError):
    pass


class MoodleAPIError(MoodleClientError):
    def __init__(self, errorcode: str | None, message: str) -> None:
        self.errorcode = errorcode or "unknownmoodleerror"
        super().__init__(message)


class FunctionUnavailableError(MoodleAPIError):
    pass


class TokenRejectedError(AuthenticationError, MoodleAPIError):
    def __init__(self, errorcode: str) -> None:
        self.errorcode = errorcode
        MoodleClientError.__init__(self, "Moodle rejected the web-service token")


class PermissionDeniedError(MoodleAPIError):
    pass


class CourseUnavailableError(MoodleClientError):
    """The course is not in the authenticated user's accessible enrollment list."""


class DocumentError(MoodleClientError):
    """Base for safe document retrieval and persistence errors."""


class InvalidFileReferenceError(DocumentError):
    pass


class DownloadRejectedError(DocumentError):
    pass


class DownloadTimeoutError(DocumentError):
    pass


class DownloadNetworkError(DocumentError):
    pass


class DownloadHTTPError(DocumentError):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        super().__init__(f"Document server returned HTTP {status_code}")


class StorageError(DocumentError):
    pass
