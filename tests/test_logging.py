"""Tests for structured offline logging, request correlation, and non-leakage."""

import io
import json
import logging
import re
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from weasyprint.urls import FatalURLFetchingError

import markdown2pdf.main as main_module
from markdown2pdf.cli import main as cli_main
from markdown2pdf.converter import convert_runbook_dir
from markdown2pdf.errors import ValidationError
from markdown2pdf.logging_config import (
    _ManagedStreamHandler,
    configure_logging,
    log_event,
    reset_request_id,
    set_request_id,
)
from markdown2pdf.main import app
from markdown2pdf.renderer import OfflineImageURLFetcher

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POC_DIR = PROJECT_ROOT / "samples" / "poc"


@pytest.fixture(autouse=True)
def _restore_logging_config() -> Iterator[None]:
    """Restore default package logging after each test in this module."""
    yield
    configure_logging()


def _capture_stderr_logs(
    monkeypatch: pytest.MonkeyPatch,
    *,
    level: str = "DEBUG",
    log_format: str = "text",
) -> io.StringIO:
    """Redirect sys.stderr to a StringIO buffer and configure package logging."""
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buf)
    monkeypatch.setenv("MD2PDF_LOG_LEVEL", level)
    monkeypatch.setenv("MD2PDF_LOG_FORMAT", log_format)
    configure_logging()
    return buf


def _parse_json_lines(raw_output: str) -> list[dict[str, object]]:
    """Parse newline-delimited JSON log records."""
    return [json.loads(line) for line in raw_output.splitlines() if line.strip()]


def test_text_and_json_formatters_and_sanitization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify text/json formatters, log-injection sanitization, env fallback, and idempotency."""
    test_logger = logging.getLogger("markdown2pdf.test_fmt")

    # 1. Text format + control character sanitization + exc_info + idempotency
    text_buf = _capture_stderr_logs(monkeypatch, level="DEBUG", log_format="text")
    configure_logging(level="DEBUG", log_format="text")
    managed_handlers = [
        h
        for h in logging.getLogger("markdown2pdf").handlers
        if isinstance(h, _ManagedStreamHandler)
    ]
    assert len(managed_handlers) == 1

    token = set_request_id("abc123def456")
    try:
        log_event(
            test_logger,
            logging.INFO,
            "sample_event",
            count=3,
            ok=True,
            msg="line1\nline2=bad\r",
            empty="",
        )
        try:
            raise ValueError("boom")
        except ValueError:
            log_event(test_logger, logging.ERROR, "error_event", exc_info=True, detail_count=0)
    finally:
        reset_request_id(token)

    lines = text_buf.getvalue().splitlines()
    assert re.match(
        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z INFO \[abc123def456\] "
        r"markdown2pdf\.test_fmt sample_event ",
        lines[0],
    )
    assert "count=3" in lines[0]
    assert "ok=true" in lines[0]
    assert 'msg="line1 line2=bad "' in lines[0]
    assert 'empty=""' in lines[0]
    assert (
        "ERROR [abc123def456] markdown2pdf.test_fmt error_event detail_count=0"
        in text_buf.getvalue()
    )
    assert "ValueError: boom" in text_buf.getvalue()

    # 2. JSON format + exc_info + reserved key collision handling
    json_buf = _capture_stderr_logs(monkeypatch, level="DEBUG", log_format="json")
    try:
        raise RuntimeError("json_boom")
    except RuntimeError:
        log_event(
            test_logger,
            logging.ERROR,
            "json_err",
            exc_info=True,
            timestamp="custom_override",
            clean_key="a\nb",
        )
    records = _parse_json_lines(json_buf.getvalue())
    assert len(records) == 1
    rec = records[0]
    assert rec["level"] == "ERROR"
    assert rec["event"] == "json_err"
    assert rec["request_id"] == "-"
    assert rec["field_timestamp"] == "custom_override"
    assert rec["clean_key"] == "a b"
    assert "RuntimeError: json_boom" in str(rec["exception"])

    # 3. Invalid environment variable values fall back safely and emit WARNING
    fallback_buf = _capture_stderr_logs(monkeypatch, level="NO_SUCH_LEVEL", log_format="xml")
    fallback_lines = fallback_buf.getvalue().splitlines()
    assert len(fallback_lines) == 1
    assert "WARNING [-] markdown2pdf.logging_config invalid_log_config" in fallback_lines[0]
    assert "resolved_level=INFO" in fallback_lines[0]
    assert "resolved_format=text" in fallback_lines[0]


def test_api_normal_flow_logs_and_request_id_propagation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify lifespan, DEBUG gating on /health, and request_id across threadpool work."""
    buf = _capture_stderr_logs(monkeypatch, level="DEBUG", log_format="json")

    with TestClient(app) as client:
        health_resp = client.get("/health")
        assert health_resp.status_code == 200
        health_req_id = health_resp.headers.get("X-Request-ID")
        assert health_req_id and re.fullmatch(r"[0-9a-f]{12}", health_req_id)

        md_bytes = (POC_DIR / "runbook.md").read_bytes()
        img_bytes = (POC_DIR / "image" / "image01.jpg").read_bytes()
        conv_resp = client.post(
            "/api/convert",
            files=[
                ("files", ("runbook.md", md_bytes, "text/markdown")),
                ("files", ("image01.jpg", img_bytes, "image/jpeg")),
            ],
            data={"paths": ["手順書A/runbook.md", "手順書A/image/image01.jpg"]},
        )
        assert conv_resp.status_code == 200
        conv_req_id = conv_resp.headers.get("X-Request-ID")
        assert conv_req_id and re.fullmatch(r"[0-9a-f]{12}", conv_req_id)
        assert conv_req_id != health_req_id

    records = _parse_json_lines(buf.getvalue())
    events = [r["event"] for r in records]
    assert "app_started" in events
    assert "app_stopped" in events

    health_records = [r for r in records if r.get("request_id") == health_req_id]
    assert any(
        r["event"] == "http_request_completed"
        and r["level"] == "DEBUG"
        and r["path"] == "/health"
        and r["status_code"] == 200
        for r in health_records
    )

    conv_records = [r for r in records if r.get("request_id") == conv_req_id]
    conv_events = [str(r["event"]) for r in conv_records]
    for expected_event in (
        "convert_request_accepted",
        "files_ingest_completed",
        "pipeline_started",
        "frontmatter_parsed",
        "markdown_parsed",
        "images_validated",
        "pdf_rendered",
        "pdf_postprocess_details",
        "pdf_postprocessed",
        "conversion_completed",
        "convert_request_succeeded",
        "http_request_completed",
    ):
        assert expected_event in conv_events


def test_api_error_flows_4xx_and_5xx_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify WARNING/ERROR log events and correlation IDs for 400, 422, and 500 errors."""
    buf = _capture_stderr_logs(monkeypatch, level="INFO", log_format="json")
    client = TestClient(app)

    # 1. 400 missing input
    r_empty = client.post("/api/convert")
    assert r_empty.status_code == 400
    id_empty = r_empty.headers["X-Request-ID"]

    # 2. 400 path traversal rejection
    r_trav = client.post(
        "/api/convert",
        files=[("files", ("evil.md", b"# bad", "text/markdown"))],
        data={"paths": ["../evil.md"]},
    )
    assert r_trav.status_code == 400
    id_trav = r_trav.headers["X-Request-ID"]

    # 3. 422 invalid Frontmatter
    r_422 = client.post(
        "/api/convert",
        files=[("files", ("runbook.md", b"# no frontmatter\n", "text/markdown"))],
        data={"paths": ["runbook.md"]},
    )
    assert r_422.status_code == 422
    id_422 = r_422.headers["X-Request-ID"]

    # 4. 500 unexpected exception (no traceback leaked in HTTP JSON)
    def _boom(_dir: Path) -> object:
        raise RuntimeError("unexpected_failure_marker")

    monkeypatch.setattr(main_module, "convert_runbook_dir", _boom)
    r_500 = client.post(
        "/api/convert",
        files=[("files", ("runbook.md", b"# ok", "text/markdown"))],
        data={"paths": ["runbook.md"]},
    )
    assert r_500.status_code == 500
    assert "unexpected_failure_marker" not in r_500.text
    assert "Traceback" not in r_500.text
    id_500 = r_500.headers["X-Request-ID"]

    records = _parse_json_lines(buf.getvalue())

    empty_recs = [r for r in records if r.get("request_id") == id_empty]
    assert any(r["event"] == "convert_rejected" and r["level"] == "WARNING" for r in empty_recs)

    trav_recs = [r for r in records if r.get("request_id") == id_trav]
    assert any(
        r["event"] == "ingest_security_rejected" and r["reason"] == "path_traversal"
        for r in trav_recs
    )
    assert any(
        r["event"] == "convert_validation_failed" and r["error_code"] == "path_traversal"
        for r in trav_recs
    )

    fm_recs = [r for r in records if r.get("request_id") == id_422]
    assert any(
        r["event"] == "convert_validation_failed"
        and r["error_code"] == "missing_frontmatter"
        and r["status_code"] == 422
        for r in fm_recs
    )

    err_recs = [r for r in records if r.get("request_id") == id_500]
    err_log = [r for r in err_recs if r["event"] == "convert_unexpected_error"]
    assert len(err_log) == 1
    assert err_log[0]["level"] == "ERROR"
    assert err_log[0]["error_type"] == "RuntimeError"
    assert "Traceback" in str(err_log[0].get("exception", ""))
    assert any(
        r["event"] == "http_request_completed" and r["level"] == "ERROR" and r["status_code"] == 500
        for r in err_recs
    )


def test_no_confidential_content_leaked_in_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Verify DEBUG logs in both text and json never contain runbook content or secrets."""
    canaries = [
        "CANARY_DOC_ID_991",
        "CANARY_TITLE_SECRET_992",
        "CANARY_AUTHOR_993",
        "CANARY_REVIEWER_994",
        "CANARY_CONFIDENTIAL_995",
        "CANARY_ENV_996",
        "CANARY_SYS_997",
        "CANARY_TICKET_998",
        "CANARY_DOWNTIME_999",
        "CANARY_BODY_PASSWORD_1001",
        "CANARY_IMG_1002",
        "CANARY_BROKEN_YAML_1003",
        "CANARY_EVIL_HOST_1004",
        "CANARY_URL_PATH_1005",
        "CANARY_TRAVERSAL_1006",
        "CANARY_OWNER_PASS_1007",
        "CANARY_MISSING_IMG_1008",
        "CANARY_LINT_BODY_1009",
        "CANARY_LINT_FILE_1010",
        "CANARY_BAD_ROWS_1011",
    ]

    valid_md = """---
doc_id: "CANARY_DOC_ID_991"
title: "CANARY_TITLE_SECRET_992"
version: "1.0"
confidentiality: "CANARY_CONFIDENTIAL_995"
author: "CANARY_AUTHOR_993"
reviewer: "CANARY_REVIEWER_994"
revised_at: "2026-12-05"
environment: "CANARY_ENV_996"
system: "CANARY_SYS_997"
change_ticket: "CANARY_TICKET_998"
downtime: "CANARY_DOWNTIME_999"
---

# 手順

- [ ] CANARY_BODY_PASSWORD_1001 を確認すること

![証跡](image/CANARY_IMG_1002.jpg)
"""
    img_bytes = (POC_DIR / "image" / "image01.jpg").read_bytes()

    rb_dir = tmp_path / "secret_rb"
    (rb_dir / "image").mkdir(parents=True)
    (rb_dir / "CANARY_DOC_ID_991.md").write_text(valid_md, encoding="utf-8")
    (rb_dir / "image" / "CANARY_IMG_1002.jpg").write_bytes(img_bytes)

    for fmt in ("text", "json"):
        buf = _capture_stderr_logs(monkeypatch, level="DEBUG", log_format=fmt)
        client = TestClient(app)

        # Normal API upload
        ok_resp = client.post(
            "/api/convert",
            files=[
                ("files", ("CANARY_DOC_ID_991.md", valid_md.encode("utf-8"), "text/markdown")),
                ("files", ("CANARY_IMG_1002.jpg", img_bytes, "image/jpeg")),
            ],
            data={
                "paths": [
                    "CANARY_TITLE_SECRET_992/CANARY_DOC_ID_991.md",
                    "CANARY_TITLE_SECRET_992/image/CANARY_IMG_1002.jpg",
                ]
            },
        )
        assert ok_resp.status_code == 200

        # Direct call with custom owner_password
        convert_runbook_dir(rb_dir, owner_password="CANARY_OWNER_PASS_1007")

        # Broken YAML 422
        client.post(
            "/api/convert",
            files=[
                (
                    "files",
                    ("bad.md", b"---\ntitle: [CANARY_BROKEN_YAML_1003\n---\n", "text/markdown"),
                )
            ],
            data={"paths": ["bad.md"]},
        )

        # Missing image 422
        missing_img_md = valid_md.replace("CANARY_IMG_1002.jpg", "CANARY_MISSING_IMG_1008.png")
        client.post(
            "/api/convert",
            files=[("files", ("miss.md", missing_img_md.encode("utf-8"), "text/markdown"))],
            data={"paths": ["miss.md"]},
        )

        # Traversal 400
        client.post(
            "/api/convert",
            files=[("files", ("evil.md", b"# bad", "text/markdown"))],
            data={"paths": ["../CANARY_TRAVERSAL_1006.md"]},
        )

        # Direct blocked URL fetch
        fetcher = OfflineImageURLFetcher(rb_dir / "image")
        with pytest.raises(FatalURLFetchingError):
            fetcher.fetch("https://CANARY_EVIL_HOST_1004.invalid/CANARY_URL_PATH_1005.png")

        # Direct non-existent runbook dir (path could include canary)
        with pytest.raises(ValidationError):
            convert_runbook_dir(tmp_path / "CANARY_TITLE_SECRET_992_missing")

        # /api/lint normal & invalid line error flows must not leak content or filename
        lint_ok_md = valid_md.replace("CANARY_BODY_PASSWORD_1001", "CANARY_LINT_BODY_1009")
        r_lint_ok = client.post(
            "/api/lint",
            files={
                "file": (
                    "CANARY_LINT_FILE_1010.md",
                    lint_ok_md.encode("utf-8"),
                    "text/markdown",
                )
            },
        )
        assert r_lint_ok.status_code == 200

        lint_bad_md = lint_ok_md + "\n[!TEXTAREA] {.CANARY_BAD_ROWS_1011}\n"
        r_lint_bad = client.post(
            "/api/lint",
            files={
                "file": (
                    "CANARY_LINT_FILE_1010.md",
                    lint_bad_md.encode("utf-8"),
                    "text/markdown",
                )
            },
        )
        assert r_lint_bad.status_code == 422

        log_output = buf.getvalue()
        assert log_output.strip() != ""
        for canary in canaries:
            assert canary not in log_output, f"Canary {canary} leaked in {fmt} logs"


def test_cli_logging_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify md2pdf --log-level and --log-format options in normal and error flows."""
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buf)

    exit_ok = cli_main(
        [str(POC_DIR), "-o", str(tmp_path / "out"), "--log-level", "DEBUG", "--log-format", "json"]
    )
    assert exit_ok == 0
    captured = capsys.readouterr()
    assert "生成完了:" in captured.out

    records_ok = _parse_json_lines(buf.getvalue())
    events_ok = [r["event"] for r in records_ok]
    assert "cli_started" in events_ok
    assert "conversion_completed" in events_ok
    assert "cli_completed" in events_ok
    req_ids = {r["request_id"] for r in records_ok}
    assert len(req_ids) == 1
    assert next(iter(req_ids)) != "-"

    buf.truncate(0)
    buf.seek(0)
    exit_err = cli_main(
        [
            str(tmp_path / "missing"),
            "-o",
            str(tmp_path / "out"),
            "--log-level",
            "INFO",
            "--log-format",
            "json",
        ]
    )
    assert exit_err == 1
    stderr_err = buf.getvalue()
    assert "エラー:" in stderr_err
    records_err = _parse_json_lines(
        "\n".join(line for line in stderr_err.splitlines() if line.startswith("{"))
    )
    assert any(
        r["event"] == "cli_conversion_failed"
        and r["level"] == "WARNING"
        and r["error_code"] == "runbook_dir_missing"
        for r in records_err
    )
