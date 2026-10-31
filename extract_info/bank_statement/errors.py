class ExtractionError(ValueError):
    code = "extraction_failed"


class UnsupportedPDFError(ExtractionError):
    code = "unsupported_pdf"


class InvalidResponseError(ExtractionError):
    code = "invalid_response"


class RefusalError(ExtractionError):
    code = "model_refusal"


class IncompleteResponseError(ExtractionError):
    code = "incomplete_response"


class APIExtractionError(ExtractionError):
    code = "api_error"
