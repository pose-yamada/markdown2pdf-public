"""Custom exceptions for markdown2pdf conversion and validation."""


class ConversionError(Exception):
    """Base error raised when a runbook cannot be validated or converted."""

    def __init__(
        self,
        message: str,
        details: list[str] | None = None,
        *,
        code: str = "conversion_error",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details: list[str] = list(details) if details else []
        self.code = code

    def __str__(self) -> str:
        if not self.details:
            return self.message
        joined = "; ".join(self.details)
        return f"{self.message} ({joined})"


class ValidationError(ConversionError):
    """Raised when input runbook structure, frontmatter, or assets are invalid."""

    def __init__(
        self,
        message: str,
        details: list[str] | None = None,
        *,
        line_errors: list[dict[str, object]] | None = None,
        status_code: int = 422,
        code: str = "validation_error",
    ) -> None:
        super().__init__(message, details=details, code=code)
        self.line_errors: list[dict[str, object]] = list(line_errors) if line_errors else []
        self.status_code = status_code
