"""Stable business errors for use cases and their callers."""


class DomainError(Exception):
    """A business rule prevented an operation."""

    def __init__(
        self,
        code: str,
        *,
        field: str | None = None,
        reason: str | None = None,
        retry_after: int | None = None,
        blockers: dict[str, int] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.field = field
        self.reason = reason
        self.retry_after = retry_after
        self.blockers = blockers


def invalid(field: str, *, reason: str | None = None) -> DomainError:
    return DomainError("VALIDATION_ERROR", field=field, reason=reason)
