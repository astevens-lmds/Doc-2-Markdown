"""Typed errors. Each subclasses the built-in exception the legacy code raised,
so existing ``except PermissionError`` / ``except ValueError`` handlers still work."""


class Doc2MdError(Exception):
    """Base class for every error raised by the doc2md core."""

    code = "DOC2MD_ERROR"


class DocumentNotFound(Doc2MdError, FileNotFoundError):
    code = "NOT_FOUND"


class SourceUnreadable(Doc2MdError, OSError):
    """The source exists but cannot be read, or changed while it was converted."""

    code = "UNREADABLE"


class UnsupportedFormat(Doc2MdError, ValueError):
    code = "UNSUPPORTED_FORMAT"


class EncryptedDocument(Doc2MdError, PermissionError):
    code = "ENCRYPTED"


class CorruptDocument(Doc2MdError, ValueError):
    code = "CORRUPT"


class MissingDependency(Doc2MdError, ImportError):
    code = "MISSING_DEPENDENCY"

    def __init__(self, message, extra=None):
        super().__init__(message)
        self.extra = extra


class Cancelled(Doc2MdError):
    code = "CANCELLED"


class CloudDisabled(Doc2MdError, PermissionError):
    code = "CLOUD_DISABLED"


class ConversionFailed(Doc2MdError, RuntimeError):
    code = "CONVERSION_FAILED"


class ProviderError(Doc2MdError, RuntimeError):
    """Safe for display. Never include request URLs, bodies, or credentials."""

    code = "PROVIDER_ERROR"


class ProviderHTTPError(ProviderError):
    def __init__(self, provider, status):
        self.status = status
        super().__init__(f"{provider} rejected the request (HTTP {status})")



class InvalidOptions(Doc2MdError, ValueError):
    code = "INVALID_OPTIONS"
