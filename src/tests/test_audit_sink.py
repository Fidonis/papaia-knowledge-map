"""The audit sink of refusals does not depend on the logging verbosity.

A refused request must leave its ``papaia.audit/1`` row whatever ``LOG_LEVEL``
says: the row is a record of the refusal, not a diagnostic message.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

import main
from auth.authz import AUDIT_LOGGER, configure_audit_logger, log_audit_row
from tests.fakes import FOREIGN, SERVICE
from tests.test_middleware import client, issuer  # noqa: F401

_ROW = {"format": "papaia.audit/1", "result": "denied", "azp": "some-client"}


@pytest.fixture
def configure_as_main(capsys):
    """Set up logging exactly as ``main`` does, on a root logger without handlers."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    for handler in saved_handlers:
        root.removeHandler(handler)

    def _configure(level: str) -> None:
        main._configure_logging(level)

    yield _configure
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        handler.close()
    for handler in saved_handlers:
        root.addHandler(handler)
    root.setLevel(saved_level)


def _rows(stderr: str) -> list[dict[str, Any]]:
    rows = []
    for line in stderr.splitlines():
        if "papaia.audit/1" in line:
            # The whole line is the row: one JSON document, no prefix.
            rows.append(json.loads(line))
    return rows


@pytest.mark.parametrize("level", ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"])
def test_refused_request_leaves_one_row_at_every_log_level(
    client,  # noqa: F811
    issuer,  # noqa: F811
    configure_as_main,
    capsys,
    level,
) -> None:
    configure_as_main(level)
    capsys.readouterr()
    headers = {"Authorization": f"Bearer {issuer.token(azp=FOREIGN)}"}
    res = client.get("/api/v1/topics", headers=headers)
    assert res.status_code == 401
    (row,) = _rows(capsys.readouterr().err)
    assert row["result"] == "denied"
    assert row["azp"] == FOREIGN
    assert row["error_code"] == "PK-AUTH-001"


@pytest.mark.parametrize("level", ["warning", "ERROR"])
def test_refused_service_account_leaves_one_row_when_logging_is_quiet(
    client,  # noqa: F811
    issuer,  # noqa: F811
    configure_as_main,
    capsys,
    level,
) -> None:
    configure_as_main(level)
    capsys.readouterr()
    token = issuer.token(sub="service-account-flow", azp=SERVICE, session=False)
    res = client.post(
        "/api/v1/route", json={"need": "invoices"}, headers={"Authorization": f"Bearer {token}"}
    )
    assert res.status_code == 403
    err = capsys.readouterr().err
    (row,) = _rows(err)
    assert row["identity_kind"] == "service"
    assert row["azp"] == SERVICE
    for segment in token.split("."):
        assert segment not in err


@pytest.mark.parametrize("level", ["INFO", "WARNING", "ERROR"])
def test_sink_writes_one_plain_json_line(configure_as_main, capsys, level) -> None:
    configure_as_main(level)
    capsys.readouterr()
    log_audit_row(_ROW)
    assert capsys.readouterr().err == json.dumps(_ROW, sort_keys=True, separators=(",", ":")) + "\n"


def test_audit_logger_has_its_own_level_and_handler() -> None:
    audit = logging.getLogger(AUDIT_LOGGER)
    assert audit.level == logging.INFO
    assert audit.propagate is False
    # Configuring again (as `main` does after the import) adds no second handler.
    assert configure_audit_logger() is audit
    own = [h for h in audit.handlers if type(h).__module__ == "auth.authz"]
    assert len(own) == 1
    assert own[0].level == logging.INFO


def test_sink_still_writes_when_logging_is_switched_off(capsys) -> None:
    audit = logging.getLogger(AUDIT_LOGGER)
    logging.disable(logging.CRITICAL)
    try:
        log_audit_row(_ROW)
    finally:
        logging.disable(logging.NOTSET)
    audit.disabled = True
    try:
        log_audit_row(_ROW)
    finally:
        audit.disabled = False
    audit.setLevel(logging.ERROR)
    try:
        log_audit_row(_ROW)
    finally:
        audit.setLevel(logging.INFO)
    assert len(_rows(capsys.readouterr().err)) == 3
