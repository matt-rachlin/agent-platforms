"""Every shape a credential can take on its way into a log line.

The redaction filter was only ever exercised against ``record.msg`` and
``record.args``. Two paths reached the handler untouched:

* an exception traceback — ``record.exc_text`` is ``None`` while filters run, so
  the filter's pass over it was a no-op and the formatter rendered ``exc_info``
  from scratch afterwards;
* caller-supplied ``extra=`` fields — ``_JsonFormatter`` published them verbatim.

Everything here goes through ``configure_logging``, the same call the application
lifespan makes, and asserts on the bytes that actually reach stderr.
"""

from __future__ import annotations

import json
import logging

import pytest

from punty import observability
from punty.observability import configure_logging

# Synthetic credentials, assembled from fragments so no literal key appears in the
# source text (scripts/check-secrets.py must stay strict enough to fail on a real one).
#: An opaque operator token: no recognisable shape, caught only via the environment.
OPAQUE = "9f2a4c8e11d34b7a" + "86ff0e2135c4a9b7"
#: A credential caught by shape alone, never present in this process' environment.
SHAPED = "sk-" + "ant-" + "AUDIT0123456789abcdefghij"


@pytest.fixture(autouse=True)
def _restore_logging():
    root = logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    observability._CONFIGURED = False
    yield
    root.handlers = handlers
    root.setLevel(level)
    observability._CONFIGURED = False


@pytest.fixture(autouse=True)
def _deny_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Put OPAQUE on the value deny list exactly as a real deployment would."""

    monkeypatch.setenv("PUNTY_OPERATOR_TOKEN", OPAQUE)


def _json_line(capsys: pytest.CaptureFixture[str]) -> dict:
    raw = capsys.readouterr().err.strip()
    assert raw, "nothing was logged"
    return json.loads(raw.splitlines()[-1])


def _logger(fmt: str = "json") -> logging.Logger:
    configure_logging(level="DEBUG", log_format=fmt, force=True)
    return logging.getLogger("punty.test.redaction_paths")


# --- exception tracebacks -----------------------------------------------------------


def test_a_secret_in_an_exception_message_never_reaches_the_json_line(capsys) -> None:
    """``logger.exception`` is the catch-all under every run task."""

    log = _logger()
    try:
        raise RuntimeError(f"provider rejected credential {OPAQUE}")
    except RuntimeError:
        log.exception("runtime task failed")

    line = capsys.readouterr().err
    assert OPAQUE not in line
    payload = json.loads(line.strip().splitlines()[-1])
    assert "[redacted]" in payload["exception"]
    assert "RuntimeError" in payload["exception"]


def test_a_secret_in_a_cause_chain_never_reaches_the_json_line(capsys) -> None:
    log = _logger()
    try:
        try:
            raise ConnectionError(f"authorization: Bearer {SHAPED}")
        except ConnectionError as inner:
            raise RuntimeError("upstream call failed") from inner
    except RuntimeError:
        log.exception("model call failed")

    line = capsys.readouterr().err
    assert SHAPED not in line
    assert "ConnectionError" in line, "the cause chain must still be diagnosable"


def test_a_secret_in_an_exception_never_reaches_the_text_line(capsys) -> None:
    """Text output is the developer default and gets the same treatment."""

    log = _logger("text")
    try:
        raise RuntimeError(f"provider rejected credential {OPAQUE}")
    except RuntimeError:
        log.exception("runtime task failed")

    captured = capsys.readouterr().err
    assert OPAQUE not in captured
    assert "[redacted]" in captured


def test_a_secret_in_record_stack_info_is_redacted(capsys) -> None:
    """``stack_info`` is a plain string on the record by the time filters run.

    Unlike ``exc_text`` it is materialised by ``Logger.findCaller`` before the
    record exists, so the filter is the layer that owns it — which is why the
    formatter deliberately does not override ``formatStack``. Driven through
    ``Logger.handle``, the same entry point ``QueueListener`` and any other record
    forwarder uses.
    """

    log = _logger()
    record = log.makeRecord(
        log.name,
        logging.ERROR,
        __file__,
        1,
        "state dump",
        None,
        None,
        sinfo=f'Stack (most recent call last):\n  header = "Bearer {OPAQUE}"',
    )
    log.handle(record)

    captured = capsys.readouterr().err
    assert OPAQUE not in captured
    payload = json.loads(captured.strip().splitlines()[-1])
    assert "[redacted]" in payload["stack"]


# --- structured extra fields --------------------------------------------------------


def test_a_secret_in_a_nested_extra_dict_is_redacted(capsys) -> None:
    log = _logger()
    log.info("provider configured", extra={"provider_config": {"api_key": SHAPED}})

    captured = capsys.readouterr().err
    assert SHAPED not in captured
    payload = json.loads(captured.strip().splitlines()[-1])
    assert payload["provider_config"]["api_key"] == "[redacted]"


def test_a_sensitive_extra_key_is_masked_whatever_its_value(capsys) -> None:
    log = _logger()
    log.info("hydration degraded", extra={"authorization": "Basic " + OPAQUE})

    captured = capsys.readouterr().err
    assert OPAQUE not in captured
    assert json.loads(captured.strip().splitlines()[-1])["authorization"] == "[redacted]"


def test_a_deny_listed_value_inside_a_plain_extra_string_is_redacted(capsys) -> None:
    """The live shape: ``extra={"reason": str(error)}`` around an arbitrary exception."""

    log = _logger()
    log.error("degraded", extra={"reason": f"connect failed: {OPAQUE}"})

    captured = capsys.readouterr().err
    assert OPAQUE not in captured
    assert "[redacted]" in json.loads(captured.strip().splitlines()[-1])["reason"]


def test_a_secret_in_an_extra_list_is_redacted(capsys) -> None:
    log = _logger()
    log.info("headers", extra={"seen": [{"authorization": SHAPED}, f"trailing {OPAQUE}"]})

    captured = capsys.readouterr().err
    assert SHAPED not in captured
    assert OPAQUE not in captured


def test_a_secret_used_as_a_dict_key_in_an_extra_is_redacted(capsys) -> None:
    """A map keyed by a credential puts the secret to the left of the colon."""

    log = _logger()
    log.info("per-token counts", extra={"calls": {OPAQUE: 3, SHAPED: 1}})

    captured = capsys.readouterr().err
    assert OPAQUE not in captured
    assert SHAPED not in captured
    assert json.loads(captured.strip().splitlines()[-1])["calls"]["[redacted]"] in (1, 3)


def test_an_unserialisable_extra_is_redacted_before_its_repr_is_emitted(capsys) -> None:
    class Credentials:
        def __repr__(self) -> str:
            return f"Credentials(token={OPAQUE!r})"

    log = _logger()
    log.info("configured", extra={"creds": Credentials()})

    captured = capsys.readouterr().err
    assert OPAQUE not in captured
    payload = json.loads(captured.strip().splitlines()[-1])
    assert isinstance(payload["creds"], str)
    assert "[redacted]" in payload["creds"]


# --- message and argument shapes ----------------------------------------------------


def test_a_secret_passed_as_a_percent_format_argument_is_redacted(capsys) -> None:
    log = _logger()
    log.info("calling provider with key %s", SHAPED)

    captured = capsys.readouterr().err
    assert SHAPED not in captured
    assert "[redacted]" in _json_line_from(captured)["message"]


def test_a_secret_in_a_bytes_argument_is_redacted(capsys) -> None:
    """A provider adapter logging a raw response body hands over bytes, not str."""

    log = _logger()
    log.info("response body=%s", OPAQUE.encode())

    captured = capsys.readouterr().err
    assert OPAQUE not in captured
    assert "[redacted]" in _json_line_from(captured)["message"]


def test_binary_bytes_without_a_secret_are_left_byte_identical(capsys) -> None:
    """Redacting a blob must not corrupt one that carries nothing to redact."""

    from punty.models.redaction import redact

    blob = bytes(range(256))
    assert redact(blob) is blob


def test_a_secret_already_rendered_into_an_f_string_is_redacted(capsys) -> None:
    log = _logger()
    log.info(f"inline {OPAQUE} interpolated")

    captured = capsys.readouterr().err
    assert OPAQUE not in captured
    assert "[redacted]" in _json_line_from(captured)["message"]


def test_a_dict_used_as_the_log_message_is_redacted(capsys) -> None:
    """``getMessage`` stringifies a non-str msg, so declining to touch it leaked it."""

    log = _logger()
    log.info({"authorization": OPAQUE})

    captured = capsys.readouterr().err
    assert OPAQUE not in captured
    assert "[redacted]" in _json_line_from(captured)["message"]


def test_a_secret_in_an_object_repr_argument_is_redacted(capsys) -> None:
    class Credentials:
        def __repr__(self) -> str:
            return f"Credentials(token={OPAQUE!r})"

        def __str__(self) -> str:
            return f"Credentials<{OPAQUE}>"

    log = _logger()
    log.info("using %r and %s", Credentials(), Credentials())

    captured = capsys.readouterr().err
    assert OPAQUE not in captured
    assert "[redacted]" in _json_line_from(captured)["message"]


def _json_line_from(captured: str) -> dict:
    return json.loads(captured.strip().splitlines()[-1])
