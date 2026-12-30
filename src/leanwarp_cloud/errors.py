"""Every failure the SDK raises derives from LeanWarpError."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, TypeVar, cast

#: Responses that mean "not now" rather than "no".
RETRYABLE_STATUSES = frozenset({408, 429, 502, 503, 504})
#: Refusals the service makes before it has a request's whole body, or reads any of
#: it: that attempt changed nothing.
UNREAD_CODES = frozenset({"request_body_timeout", "ingress_busy", "authentication_busy"})
# Raised for a response the SDK could not trust; sending it again would not help.
_RESPONSE_FAULTS = frozenset({"invalid_response", "invalid_encoding", "response_too_large"})


def _restore(kind: type[LeanWarpError], message: str, fields: dict[str, Any]) -> LeanWarpError:
    error = kind.__new__(kind)
    Exception.__init__(error, message)
    error.__dict__.update(fields)
    return error


class LeanWarpError(Exception):
    """A LeanWarp failure; ``str(error)`` is ``message``.

    ``code`` is stable, so branch on it. ``status`` is the HTTP status, or None if
    no response decided the failure. ``retryable`` says the same request may
    succeed if sent again; ``retry_after`` is how many seconds the service asked to
    wait first. ``idempotency_key`` is the key a write was sent with: resending the
    same request with it can never run the request twice.
    """

    default_code = "local_error"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
        idempotency_key: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or self.default_code
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after
        self.idempotency_key = idempotency_key

    def __reduce__(self) -> tuple[Any, ...]:
        # Training jobs pass failures between processes; a subclass's __init__
        # signature differs from Exception's, so rebuild from the fields.
        return _restore, (type(self), self.message, dict(self.__dict__))


class LeanWarpCloudError(LeanWarpError):
    """The service refused the request, or sent a response the SDK could not trust.

    ``resent`` says an earlier attempt of the same request was sent, so that
    attempt may have taken effect even though this answer refuses it.
    """

    resent = False
    # When `LeanWarpCloud.wait` was refused: the operation as its last read saw it
    # still running, if one did, as `OperationTimeout.operation`.
    operation: dict[str, Any] | None = None

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        retry_after: float | None = None,
        idempotency_key: str | None = None,
        paths: tuple[str, ...] = (),
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            code=code,
            status=status,
            retryable=status in RETRYABLE_STATUSES and code not in _RESPONSE_FAULTS,
            retry_after=retry_after,
            idempotency_key=idempotency_key,
        )
        # The paths an `inputs_required` refusal asks the project's files about.
        self.paths = paths
        # What a refusal about a base or its changes names: `changed`, or the
        # `measure` that is over its `limit` and its `value`.
        self.details = dict(details or {})

    @property
    def status_code(self) -> int:
        """The HTTP status, as ``status``; the name earlier releases used."""
        return cast(int, self.status)


class LeanWarpTransportError(LeanWarpError):
    """No usable response arrived, so a write may or may not have taken effect."""

    default_code = "transport_error"
    # A project has the exact submission saved and can safely replay it.
    pending_submission = False

    def __init__(
        self,
        message: str,
        *,
        timed_out: bool = False,
        idempotency_key: str | None = None,
        code: str | None = None,
        retryable: bool = True,
    ) -> None:
        super().__init__(message, code=code, retryable=retryable, idempotency_key=idempotency_key)
        self.timed_out = timed_out


class ConnectTimeout(LeanWarpError, TimeoutError):
    """The local connect deadline expired. An accepted environment build continues."""

    default_code = "connect_timeout"

    def __init__(
        self,
        message: str = (
            "connect timed out; run the same connect again in the same project, with the same "
            "options, such as --no-mathlib or --library, to rejoin any ongoing build"
        ),
    ) -> None:
        super().__init__(message, retryable=True)


class OperationTimeout(LeanWarpError, TimeoutError):
    """Waiting expired; the operation remains addressable and may still be running."""

    default_code = "poll_timeout"

    def __init__(self, operation_id: str, operation: dict[str, Any] | None = None) -> None:
        super().__init__(
            f"operation {operation_id} is still pending; poll again or cancel it", retryable=True
        )
        self.operation_id = operation_id
        # The last non-terminal observation, when polling read one.
        self.operation = operation


class SessionError(LeanWarpError):
    """Local recovery or project reconciliation is required before another write."""


# A build's codes for the shared limit and for prepaid credit.
_MONEY_STOPS = frozenset({"budget_exceeded", "insufficient_credit"})


class EnvironmentBuildError(LeanWarpError):
    """The project's environment failed or was cancelled; ``environment`` says why,
    with the logical file or package and the action to take. ``retryable`` when that
    action is a retry: ``connect`` with ``retry``, which waits for any cleanup first.
    Never for a money stop: that build runs again only once the limit or credit that
    stopped it allows (``details`` names the limit)."""

    def __init__(self, environment: dict[str, Any]) -> None:
        error = environment.get("error")
        error = error if isinstance(error, dict) else {}
        detail = ", ".join(f"{key} {error[key]}" for key in ("package", "file") if error.get(key))
        # The build's own code, such as `build_interrupted`, for callers to branch on; a
        # cancelled build has none of its own.
        code = error.get("code")
        if not isinstance(code, str):
            code = "build_cancelled" if environment.get("state") == "cancelled" else None
        # The service explains each failure and what to do about it, as the dashboard shows.
        message = error.get("message")
        explanation = f". {message}" if isinstance(message, str) and message else ""
        if environment.get("phase") == "retiring":
            explanation += " Cleanup is in progress; `leanwarp connect --retry` waits for it."
        elif not explanation and environment.get("state") == "cancelled":
            explanation = (
                ": its build was cancelled, so nothing was connected; `leanwarp connect "
                "--retry` builds it again"
            )
        elif not explanation:
            explanation = "; fix the cause, then run `leanwarp connect --retry`"
        super().__init__(
            f"the environment is {environment.get('state')}"
            + (f": {error['code']}" if error.get("code") else "")
            + (f" ({detail})" if detail else "")
            + explanation,
            code=code,
            retryable=error.get("action") == "retry" and error.get("code") not in _MONEY_STOPS,
        )
        self.environment = environment
        # A build draws on the account alone: the shared limit stops it, never a
        # workspace's (see `budget.money_stop`).
        self.details: dict[str, Any] = (
            {"scope": "account"} if self.code == "budget_exceeded" else {}
        )


class UsageError(LeanWarpError, ValueError):
    """An argument outside its supported range; nothing was sent."""


class WaitError(UsageError):
    """An inline wait outside its supported range; nothing was submitted."""


class ProjectError(LeanWarpError, ValueError):
    """An actionable project error that contains no file contents or credentials."""


class ConfigurationError(LeanWarpError, ValueError):
    """An actionable configuration failure containing no credential material."""


class EditError(LeanWarpError, ValueError):
    """A result that cannot be applied to this source."""


_Error = TypeVar("_Error", bound=LeanWarpError)


def reworded(error: _Error, message: str) -> _Error:  # noqa: UP047 - the SDK supports 3.10
    """``error`` with another message, and every other field as it was."""
    return cast(_Error, _restore(type(error), message, {**error.__dict__, "message": message}))
