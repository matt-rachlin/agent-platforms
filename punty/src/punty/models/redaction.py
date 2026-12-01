"""Credential redaction for the model gateway.

Credentials must never reach logs, canonical events, prompts, or API responses.
Two complementary strategies are used because neither is sufficient alone:

1. *Value redaction* — every environment variable whose name looks secret-bearing
   contributes its literal value to a deny list. This catches a leak regardless of
   the shape of the secret, including operator-chosen tokens with no recognisable
   prefix.
2. *Pattern redaction* — well-known credential shapes (``sk-`` keys, ``Bearer``
   headers, ``Authorization`` headers, URL userinfo, ``api_key=`` query parameters)
   are masked even when the value never passed through this process' environment,
   e.g. a secret echoed back inside a provider error body.

The redactor is deliberately conservative: it is applied to event payloads, log
records, provider error messages, and provider metadata. It is never applied to
the outbound request body, because the outbound body is exactly where the real
credential legitimately belongs.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Final

REDACTED: Final = "[redacted]"

#: Environment variable names matching this pattern are treated as secret-bearing.
SECRET_ENV_PATTERN: Final = re.compile(
    r"(API_?KEY|ACCESS_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL|_PAT$|BEARER)",
    re.IGNORECASE,
)

#: Values shorter than this are ignored: masking a 3-character value would
#: corrupt unrelated text without protecting anything meaningful.
MIN_SECRET_LENGTH: Final = 8

_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # Provider-style API keys (OpenAI, Anthropic, and lookalikes).
    (re.compile(r"\b(sk|pk|rk)-[A-Za-z0-9_\-]{12,}"), REDACTED),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{8,}"), REDACTED),
    (re.compile(r"\bAIza[A-Za-z0-9_\-]{20,}"), REDACTED),
    # HTTP authorization headers, however they are spelled.
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-~+/=]{8,}"), r"\1 " + REDACTED),
    (
        re.compile(
            r"(?i)\b(authorization|x-api-key|api-key|proxy-authorization)"
            r"(\"?\s*[:=]\s*\"?)([^\s,;\"'}]{4,})"
        ),
        r"\1\2" + REDACTED,
    ),
    # Credentials smuggled through a URL.
    (
        re.compile(
            r"(?i)\b(api_?key|access_?token|auth_?token|password)"
            r"(=)([^&\s\"']{4,})"
        ),
        r"\1\2" + REDACTED,
    ),
    # scheme://user:password@host — keep the scheme and username, mask the password.
    #
    # The scheme repetition is bounded on purpose. Unbounded, it matches a run of
    # letters from every position in the subject before failing on the missing "://",
    # which is quadratic: redacting a 60 KB tool result took 9 seconds, and payloads
    # are redacted on every event append. No registered URI scheme approaches 16
    # characters ("mongodb+srv" is 11).
    (
        re.compile(r"(?i)([a-z][a-z0-9+.\-]{0,15}://)([^/@\s:]+):([^/@\s]+)@"),
        r"\1\2:" + REDACTED + "@",
    ),
)

#: Mapping keys whose *value* is always masked regardless of content.
#:
#: Matched in full, not as a substring: ``total_tokens`` and ``input_tokens`` are
#: usage counters that must survive into the usage event, while ``token`` and
#: ``access_token`` are credentials that must not.
_SENSITIVE_KEYS: Final = re.compile(
    r"(?:x[-_])?(?:"
    r"api[-_]?keys?|api[-_]?secret|authorization|proxy[-_]authorization|auth"
    r"|secrets?|passwords?|passwd|credentials?|cookies?|set[-_]cookie"
    r"|tokens?|access[-_]?tokens?|auth[-_]?tokens?|bearer[-_]?tokens?"
    r"|refresh[-_]?tokens?|id[-_]?tokens?|session[-_]?tokens?|private[-_]?key"
    r")",
    re.IGNORECASE,
)


#: Attributes present on every :class:`logging.LogRecord`. Anything outside this set
#: was supplied by the caller through ``extra=`` and is therefore un-vetted content.
#:
#: Deliberately computed here rather than imported from :mod:`punty.observability`:
#: this module must stay importable by anything that logs, so it depends on nothing
#: outside the standard library.
STANDARD_LOG_RECORD_FIELDS: Final = frozenset(
    logging.LogRecord("", 0, "", 0, "", None, None).__dict__
) | {"asctime", "message", "taskName"}


def is_sensitive_key(key: str) -> bool:
    return _SENSITIVE_KEYS.fullmatch(key.strip()) is not None


def secret_values(environ: dict[str, str] | None = None) -> tuple[str, ...]:
    """Return the literal values of every secret-bearing environment variable.

    Longest first, so that a secret which is a prefix of another is not partially
    masked and left recoverable.
    """
    source = os.environ if environ is None else environ
    values = {
        value
        for name, value in source.items()
        if SECRET_ENV_PATTERN.search(name) and len(value.strip()) >= MIN_SECRET_LENGTH
    }
    return tuple(sorted(values, key=len, reverse=True))


def redact_text(text: str, environ: dict[str, str] | None = None) -> str:
    """Mask every known credential value and credential-shaped substring in ``text``."""
    if not text:
        return text
    result = text
    for value in secret_values(environ):
        if value in result:
            result = result.replace(value, REDACTED)
    for pattern, replacement in _PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact(value: Any, environ: dict[str, str] | None = None) -> Any:
    """Recursively redact strings inside mappings, sequences, and scalars.

    Mapping keys that name a credential have their value replaced outright rather
    than pattern-matched, because an opaque operator token has no recognisable shape.
    """
    if isinstance(value, str):
        return redact_text(value, environ)
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and is_sensitive_key(key):
                redacted[key] = REDACTED
            else:
                redacted[key] = redact(item, environ)
        return redacted
    if isinstance(value, (list, tuple)):
        rebuilt = [redact(item, environ) for item in value]
        return type(value)(rebuilt) if isinstance(value, tuple) else rebuilt
    if isinstance(value, set):
        return {redact(item, environ) for item in value}
    if isinstance(value, (bytes, bytearray)):
        return _redact_bytes(value, environ)
    return value


def _redact_bytes(value: bytes | bytearray, environ: dict[str, str] | None) -> Any:
    """Mask credentials inside a byte string without altering unrelated bytes.

    A provider that echoes a request header back inside an error body hands it over
    as bytes, and ``redact`` used to return those bytes untouched. Decoding is
    strict-UTF-8 first and ``latin-1`` otherwise: latin-1 round-trips every possible
    byte losslessly, so a blob containing no secret comes back byte-identical (it is
    returned unchanged outright when nothing matched).
    """

    for encoding in ("utf-8", "latin-1"):
        try:
            text = bytes(value).decode(encoding)
        except UnicodeDecodeError:
            continue
        masked = redact_text(text, environ)
        if masked == text:
            return value
        rebuilt = masked.encode(encoding, "replace")
        return bytearray(rebuilt) if isinstance(value, bytearray) else rebuilt
    return value  # pragma: no cover - latin-1 decodes every byte string


class _RedactedObject:
    """Stand-in that renders an object's redacted text under both ``%s`` and ``%r``.

    Logging stringifies an argument only at format time, after the filter has run,
    so an object whose ``repr`` embeds a credential would otherwise reach the
    handler intact. Both renderings are captured up front because ``%s`` and ``%r``
    select different ones and only the redacted form may be emitted.
    """

    __slots__ = ("_repr", "_str")

    def __init__(self, as_str: str, as_repr: str) -> None:
        self._str = as_str
        self._repr = as_repr

    def __str__(self) -> str:
        return self._str

    def __repr__(self) -> str:
        return self._repr


#: Types :func:`redact` already handles without changing their type.
_LOG_SAFE_SCALARS: Final = (str, bytes, bytearray, bool, int, float, complex, type(None))


def redact_log_value(value: Any, environ: dict[str, str] | None = None) -> Any:
    """Redact a value that is on its way into a log line.

    Differs from :func:`redact` in one respect, and only because the destination
    differs: a value that is neither scalar nor container is replaced by a stand-in
    rendering its redacted ``str``/``repr``, since that text is precisely what the
    formatter is about to write. :func:`redact` must not do this — an event payload's
    types are part of its contract, and a log line's are not.
    """

    if isinstance(value, dict):
        rebuilt: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and is_sensitive_key(key):
                rebuilt[key] = REDACTED
            else:
                # The key is masked too. A map keyed *by* a credential — a per-token
                # counter, a cache of responses by API key — puts the secret on the
                # left of the colon, where redacting values alone never reaches it.
                safe = redact_text(key, environ) if isinstance(key, str) else key
                rebuilt[safe] = redact_log_value(item, environ)
        return rebuilt
    if isinstance(value, (list, tuple)):
        items = [redact_log_value(item, environ) for item in value]
        # A plain tuple, not ``type(value)(...)``: a namedtuple would reject a single
        # sequence argument, and raising out of a log filter would lose the record.
        return tuple(items) if isinstance(value, tuple) else items
    if isinstance(value, set):
        return {redact_log_value(item, environ) for item in value}
    if isinstance(value, _LOG_SAFE_SCALARS):
        return redact(value, environ)
    try:
        rendered = (str(value), repr(value))
    except Exception:  # noqa: BLE001 - a broken __str__ must not lose the record
        return REDACTED
    return _RedactedObject(redact_text(rendered[0], environ), redact_text(rendered[1], environ))


class RedactingLogFilter(logging.Filter):
    """Strip credentials from log records before a handler can emit them.

    Attached to *handlers* rather than loggers: a filter on a logger does not see
    records that propagate up from child loggers, which is precisely the path a
    provider adapter's exception traceback would take.

    A filter cannot reach an exception traceback: ``record.exc_text`` is still
    ``None`` when filters run, because a formatter materialises it afterwards. The
    ``exc_text``/``stack_info`` pass below therefore only catches text some *other*
    formatter already cached on the record — the traceback itself is redacted by
    :class:`punty.observability._RedactingFormatter`, which is the only layer that
    sees it. Structured ``extra=`` fields are handled here as well as there, because
    ``install_redacting_log_filter`` may attach this filter to a handler whose
    formatter this project did not write.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        elif record.msg is not None:
            # ``getMessage`` calls ``str(self.msg)`` whatever its type, so a dict or
            # an object used as the message would otherwise be stringified after the
            # only chance to inspect it had passed.
            record.msg = redact_log_value(record.msg)
        if record.args:
            if isinstance(record.args, dict):
                record.args = redact_log_value(record.args)
            else:
                record.args = tuple(redact_log_value(arg) for arg in record.args)
        for attribute in ("exc_text", "stack_info"):
            existing = getattr(record, attribute, None)
            if isinstance(existing, str):
                setattr(record, attribute, redact_text(existing))
        for key, value in list(record.__dict__.items()):
            if key in STANDARD_LOG_RECORD_FIELDS or key.startswith("_"):
                continue
            record.__dict__[key] = REDACTED if is_sensitive_key(key) else redact_log_value(value)
        return True


def install_redacting_log_filter(logger: logging.Logger | None = None) -> RedactingLogFilter:
    """Install the redaction filter on every handler of ``logger`` (root by default).

    Idempotent: re-installing does not stack duplicate filters.
    """
    target = logging.getLogger() if logger is None else logger
    installed = RedactingLogFilter()
    for handler in target.handlers:
        if any(isinstance(existing, RedactingLogFilter) for existing in handler.filters):
            continue
        handler.addFilter(installed)
    if not target.handlers and not any(
        isinstance(existing, RedactingLogFilter) for existing in target.filters
    ):
        target.addFilter(installed)
    return installed
