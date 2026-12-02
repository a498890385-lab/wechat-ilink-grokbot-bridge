"""Exit codes and error types shared by the CLI, daemon, and callback."""

from __future__ import annotations

from .redact import get_redactor

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NO_SESSION = 2
EXIT_NO_CONTEXT = 3
EXIT_SEND_FAILED = 4
EXIT_BAD_ARGS = 5
EXIT_INTERRUPTED = 130


class BridgeError(Exception):
    """Expected operational failure. The message is safe to log."""

    def __init__(self, message: str, *, exit_code: int = EXIT_ERROR) -> None:
        safe = get_redactor().redact(message)
        super().__init__(safe)
        self.exit_code = exit_code


class ConfigError(BridgeError):
    def __init__(self, message: str) -> None:
        super().__init__(message, exit_code=EXIT_BAD_ARGS)


class NoSession(BridgeError):
    def __init__(self, message: str = "no iLink session; run the login command") -> None:
        super().__init__(message, exit_code=EXIT_NO_SESSION)


class SessionExpired(BridgeError):
    def __init__(self, message: str = "iLink session expired; run the login command again") -> None:
        super().__init__(message, exit_code=EXIT_SEND_FAILED)


class DaemonBusy(BridgeError):
    def __init__(self, message: str = "another bridge daemon is already running") -> None:
        super().__init__(message, exit_code=EXIT_NO_SESSION)


class IlinkError(BridgeError):
    def __init__(self, code: str, message: str, *, status: int | None = None) -> None:
        self.code = code
        self.status = status
        super().__init__(message, exit_code=EXIT_SEND_FAILED)

    @property
    def retriable(self) -> bool:
        if self.code in {"timeout", "network"}:
            return True
        if self.code == "http_error" and self.status is not None:
            return self.status == 429 or self.status >= 500
        return False
