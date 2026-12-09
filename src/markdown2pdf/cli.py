"""CLI entry point for Phase 1 PoC Markdown -> FIX PDF conversion."""

import argparse
import logging
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from markdown2pdf.converter import convert_runbook_dir
from markdown2pdf.errors import ConversionError
from markdown2pdf.logging_config import (
    configure_logging,
    generate_request_id,
    log_event,
    reset_request_id,
    set_request_id,
)

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser for md2pdf CLI."""
    parser = argparse.ArgumentParser(
        prog="md2pdf",
        description="Convert an IT operational runbook directory to an offline FIX PDF.",
    )
    parser.add_argument(
        "runbook_dir",
        type=Path,
        help="Path to the runbook folder (.md file and optional image/ directory).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("output"),
        help="Output directory or .pdf file path (default: output).",
    )
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default=None,
        help="Internal log level (default: MD2PDF_LOG_LEVEL or WARNING).",
    )
    parser.add_argument(
        "--log-format",
        type=str.lower,
        choices=["text", "json"],
        default=None,
        help="Internal log format (default: MD2PDF_LOG_FORMAT or text).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the md2pdf CLI and return process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(
        level=args.log_level,
        log_format=args.log_format,
        default_level="WARNING",
    )

    t_start = time.perf_counter()
    token = set_request_id(generate_request_id())
    try:
        log_event(logger, logging.INFO, "cli_started")
        try:
            result = convert_runbook_dir(args.runbook_dir)

            output_arg: Path = args.output
            if output_arg.suffix.lower() == ".pdf":
                target_path = output_arg
                target_path.parent.mkdir(parents=True, exist_ok=True)
            else:
                output_arg.mkdir(parents=True, exist_ok=True)
                target_path = output_arg / result.filename

            target_path.write_bytes(result.pdf_bytes)
        except ConversionError as exc:
            log_event(
                logger,
                logging.WARNING,
                "cli_conversion_failed",
                error_code=exc.code,
                detail_count=len(exc.details),
                duration_ms=round((time.perf_counter() - t_start) * 1000, 2),
            )
            print(f"エラー: {exc.message}", file=sys.stderr)
            for detail in exc.details:
                print(f"  - {detail}", file=sys.stderr)
            return 1
        except Exception as exc:
            log_event(
                logger,
                logging.ERROR,
                "cli_unexpected_error",
                exc_info=True,
                error_type=type(exc).__name__,
                duration_ms=round((time.perf_counter() - t_start) * 1000, 2),
            )
            print("エラー: PDF 変換処理中に予期しない内部エラーが発生しました。", file=sys.stderr)
            return 1

        log_event(
            logger,
            logging.INFO,
            "cli_completed",
            output_bytes=len(result.pdf_bytes),
            task_count=result.task_count,
            image_count=result.image_count,
            duration_ms=round((time.perf_counter() - t_start) * 1000, 2),
        )
        print(
            f"生成完了: {target_path} "
            f"({len(result.pdf_bytes)} bytes, タスク={result.task_count}, "
            f"画像={result.image_count})"
        )
        return 0
    finally:
        reset_request_id(token)


if __name__ == "__main__":
    raise SystemExit(main())
