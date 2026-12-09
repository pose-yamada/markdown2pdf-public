"""End-to-end runbook directory to FIX PDF conversion orchestration."""

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from markdown2pdf.errors import ValidationError
from markdown2pdf.frontmatter import RunbookMetadata, build_pdf_filename, parse_frontmatter
from markdown2pdf.linter import lint_markdown
from markdown2pdf.logging_config import log_event
from markdown2pdf.markdown_parser import parse_markdown
from markdown2pdf.pdf_postprocess import postprocess_pdf
from markdown2pdf.renderer import build_html_document, render_html_to_pdf
from markdown2pdf.validator import validate_image_references, validate_runbook_dir

logger = logging.getLogger(__name__)


def _elapsed_ms(start: float) -> float:
    """Return elapsed milliseconds rounded to 2 decimals since start."""
    return round((time.perf_counter() - start) * 1000, 2)


@dataclass(frozen=True)
class ConversionResult:
    """Output bundle produced by converting a runbook directory."""

    filename: str
    pdf_bytes: bytes
    metadata: RunbookMetadata
    task_count: int
    image_count: int
    memo_input_count: int = 0
    memo_textarea_count: int = 0
    lint_fix_count: int = 0


def convert_runbook_dir(
    runbook_dir: Path, *, owner_password: str | None = None
) -> ConversionResult:
    """Validate and convert a runbook directory into an encrypted FIX PDF."""
    t_total = time.perf_counter()
    log_event(logger, logging.DEBUG, "pipeline_started")

    md_path = validate_runbook_dir(runbook_dir)
    try:
        markdown_bytes = md_path.read_bytes()
        markdown_text = markdown_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "Markdown ファイルの文字コードが UTF-8 ではありません。",
            details=[f"{md_path.name} は UTF-8 で保存してください。"],
            status_code=422,
            code="non_utf8_markdown",
        ) from exc

    t_step = time.perf_counter()
    lint_result = lint_markdown(markdown_text, validate_frontmatter=False)
    if not lint_result.valid or lint_result.formatted_markdown is None:
        raise ValidationError(
            "Markdown の構文検証に失敗しました。",
            details=[err.message for err in lint_result.errors],
            line_errors=[err.to_dict() for err in lint_result.errors],
            status_code=422,
            code="invalid_markdown_syntax",
        )
    lint_fix_count = sum(fix.count for fix in lint_result.fixes)
    log_event(
        logger,
        logging.DEBUG,
        "markdown_linted",
        fix_rule_count=len(lint_result.fixes),
        fix_count=lint_fix_count,
        duration_ms=_elapsed_ms(t_step),
    )

    t_step = time.perf_counter()
    metadata, body_markdown = parse_frontmatter(lint_result.formatted_markdown)
    optional_fields = sum(
        1
        for val in (
            metadata.environment,
            metadata.system,
            metadata.change_ticket,
            metadata.downtime,
        )
        if val is not None
    )
    log_event(
        logger,
        logging.DEBUG,
        "frontmatter_parsed",
        optional_fields=optional_fields,
        duration_ms=_elapsed_ms(t_step),
    )

    t_step = time.perf_counter()
    parsed = parse_markdown(body_markdown)
    html_bytes = len(parsed.html_body.encode("utf-8"))
    log_event(
        logger,
        logging.DEBUG,
        "markdown_parsed",
        html_bytes=html_bytes,
        task_count=parsed.task_count,
        memo_input_count=parsed.memo_input_count,
        memo_textarea_count=parsed.memo_textarea_count,
        image_ref_count=len(parsed.image_refs),
        duration_ms=_elapsed_ms(t_step),
    )

    t_step = time.perf_counter()
    allowed_image_dir = validate_image_references(runbook_dir, parsed.image_refs)
    log_event(
        logger,
        logging.DEBUG,
        "images_validated",
        image_count=len(parsed.image_refs),
        has_image_dir=allowed_image_dir is not None,
        duration_ms=_elapsed_ms(t_step),
    )

    html_doc = build_html_document(metadata, parsed.html_body)
    html_doc_bytes = len(html_doc.encode("utf-8"))

    t_step = time.perf_counter()
    raw_pdf = render_html_to_pdf(html_doc, runbook_dir, allowed_image_dir)
    render_ms = _elapsed_ms(t_step)
    log_event(
        logger,
        logging.DEBUG,
        "pdf_rendered",
        html_bytes=html_doc_bytes,
        raw_pdf_bytes=len(raw_pdf),
        duration_ms=render_ms,
    )

    t_step = time.perf_counter()
    pdf_bytes = postprocess_pdf(raw_pdf, owner_password=owner_password)
    postprocess_ms = _elapsed_ms(t_step)
    log_event(
        logger,
        logging.DEBUG,
        "pdf_postprocessed",
        raw_pdf_bytes=len(raw_pdf),
        output_pdf_bytes=len(pdf_bytes),
        duration_ms=postprocess_ms,
    )

    filename = build_pdf_filename(metadata)
    log_event(
        logger,
        logging.INFO,
        "conversion_completed",
        markdown_bytes=len(markdown_bytes),
        raw_pdf_bytes=len(raw_pdf),
        output_pdf_bytes=len(pdf_bytes),
        task_count=parsed.task_count,
        memo_input_count=parsed.memo_input_count,
        memo_textarea_count=parsed.memo_textarea_count,
        lint_fix_count=lint_fix_count,
        image_count=len(parsed.image_refs),
        render_ms=render_ms,
        postprocess_ms=postprocess_ms,
        total_ms=_elapsed_ms(t_total),
    )

    return ConversionResult(
        filename=filename,
        pdf_bytes=pdf_bytes,
        metadata=metadata,
        task_count=parsed.task_count,
        image_count=len(parsed.image_refs),
        memo_input_count=parsed.memo_input_count,
        memo_textarea_count=parsed.memo_textarea_count,
        lint_fix_count=lint_fix_count,
    )
