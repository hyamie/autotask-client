"""Custom exception hierarchy for Autotask API errors."""


class AutotaskError(Exception):
    """Base exception for all Autotask client errors."""


class AutotaskAuthError(AutotaskError):
    """Authentication failed. Check credentials and API integration code.

    Note: Autotask returns HTTP 500 for invalid credentials, not 401.
    """


class AutotaskRateLimitError(AutotaskError):
    """HTTP 429: more than 3 concurrent requests on an endpoint, or the 10k/hour account pool."""


class AutotaskBudgetError(AutotaskError):
    """The request was refused locally to reserve capacity in the shared hourly pool."""


class AutotaskNotFoundError(AutotaskError):
    """Entity or resource not found."""


class AutotaskValidationError(AutotaskError):
    """Request validation failed (missing fields, invalid values, etc.)."""


class AutotaskFieldError(AutotaskError):
    """Field validation or parent field resolution failed for an entity."""


class AutotaskJSONEncodingError(AutotaskValidationError):
    """Write fields could not be encoded as JSON before sending."""


class AutotaskWriteUncertainError(AutotaskError):
    """A write may have been applied, but its outcome could not be confirmed."""


class AutotaskReadBackError(AutotaskError):
    """The record was created, but reading it back failed. Creating it again makes a duplicate."""

    def __init__(self, entity: str, entity_id: int, cause: Exception) -> None:
        super().__init__(
            f"{entity} {entity_id} was created, but reading it back failed "
            f"({type(cause).__name__}: {cause}). Do not create it again."
        )
        self.entity_id = entity_id


class AutotaskAPIError(AutotaskError):
    """Generic API error with status code and response details."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        response_body: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body
