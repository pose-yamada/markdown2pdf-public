"""FastAPI application entry point and conversion API for markdown2pdf."""

import logging
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from typing import Annotated

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from markdown2pdf import __version__
from markdown2pdf.converter import ConversionResult, convert_runbook_dir
from markdown2pdf.errors import ConversionError, ValidationError
from markdown2pdf.frontmatter import build_content_disposition
from markdown2pdf.ingest import (
    MAX_ARCHIVE_BYTES,
    MAX_ENTRIES,
    MAX_SINGLE_FILE_BYTES,
    MAX_TOTAL_UNCOMPRESSED_BYTES,
    READ_CHUNK_SIZE,
    extract_zip_bytes_to_dir,
    write_uploaded_files_to_dir,
)
from markdown2pdf.linter import LintResult, lint_markdown
from markdown2pdf.logging_config import (
    configure_logging,
    generate_request_id,
    log_event,
    reset_request_id,
    set_request_id,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"

logger = logging.getLogger(__name__)
configure_logging()


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Configure logging and emit startup/shutdown lifecycle logs."""
    level, fmt = configure_logging()
    log_event(
        logger,
        logging.INFO,
        "app_started",
        version=__version__,
        log_level=level,
        log_format=fmt,
    )
    try:
        yield
    finally:
        log_event(logger, logging.INFO, "app_stopped", version=__version__)


app = FastAPI(title="markdown2pdf", version=__version__, lifespan=_lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _elapsed_ms(start: float) -> float:
    """Return elapsed milliseconds rounded to 2 decimals since start."""
    return round((time.perf_counter() - start) * 1000, 2)


@app.middleware("http")
async def _request_logging_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Attach a per-request correlation ID and log HTTP request completion/failures."""
    req_id = generate_request_id()
    token = set_request_id(req_id)
    t_start = time.perf_counter()
    method = request.method
    path = request.url.path

    try:
        response = await call_next(request)
        duration_ms = _elapsed_ms(t_start)
        status_code = response.status_code
        if status_code >= 500:
            log_level = logging.ERROR
        elif status_code >= 400:
            log_level = logging.WARNING
        elif path == "/health" or path.startswith("/static/"):
            log_level = logging.DEBUG
        else:
            log_level = logging.INFO

        log_event(
            logger,
            log_level,
            "http_request_completed",
            method=method,
            path=path,
            status_code=status_code,
            duration_ms=duration_ms,
        )
        response.headers["X-Request-ID"] = req_id
        return response
    except Exception:
        log_event(
            logger,
            logging.ERROR,
            "http_request_failed",
            exc_info=True,
            method=method,
            path=path,
            duration_ms=_elapsed_ms(t_start),
        )
        raise
    finally:
        reset_request_id(token)


def _error_response(
    status_code: int,
    message: str,
    details: list[str] | None = None,
    *,
    errors: list[dict[str, object]] | None = None,
) -> JSONResponse:
    """Build consistent no-store JSON error response without leaking content."""
    payload: dict[str, object] = {"error": message, "details": details or []}
    if errors:
        payload["errors"] = errors
    return JSONResponse(
        status_code=status_code,
        content=payload,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def _reject_400(
    reason: str,
    message: str,
    *,
    file_count: int,
    t_start: float,
    event: str = "convert_rejected",
) -> JSONResponse:
    """Log an input-rejection warning and return a 400 JSON error response."""
    log_event(
        logger,
        logging.WARNING,
        event,
        status_code=400,
        reason=reason,
        file_count=file_count,
        duration_ms=_elapsed_ms(t_start),
    )
    return _error_response(400, message)


def _sanitize_lint_filename(raw_name: str | None) -> str:
    """Extract a safe basename for lint JSON responses without path segments."""
    if not raw_name:
        return "runbook.md"
    cleaned = "".join(ch for ch in raw_name if ord(ch) >= 32).replace("\\", "/")
    base = PurePosixPath(cleaned).name.strip()
    if not base or base in (".", ".."):
        return "runbook.md"
    return base


async def _read_upload_limited(upload: UploadFile, max_bytes: int, label: str) -> bytes:
    """Read an uploaded file in chunks while enforcing a hard byte limit."""
    buf = bytearray()
    while True:
        chunk = await upload.read(READ_CHUNK_SIZE)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValidationError(
                f"{label} のサイズが上限（{max_bytes // (1024 * 1024)}MB）を超えています。",
                status_code=400,
                code="upload_size_exceeded",
            )
    return bytes(buf)


def _convert_from_zip_sync(zip_bytes: bytes) -> ConversionResult:
    """Extract ZIP in an ephemeral temp directory and convert to FIX PDF."""
    with tempfile.TemporaryDirectory(prefix="md2pdf-") as tmp_str:
        work_dir = Path(tmp_str)
        extract_zip_bytes_to_dir(zip_bytes, work_dir)
        return convert_runbook_dir(work_dir)


def _convert_from_files_sync(items: list[tuple[str, bytes]]) -> ConversionResult:
    """Write uploaded files in an ephemeral temp directory and convert to FIX PDF."""
    with tempfile.TemporaryDirectory(prefix="md2pdf-") as tmp_str:
        work_dir = Path(tmp_str)
        write_uploaded_files_to_dir(items, work_dir)
        return convert_runbook_dir(work_dir)


@app.get("/")
def index() -> FileResponse:
    """Serve offline single-page frontend UI."""
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/health")
def health() -> dict[str, str]:
    """Return service health status."""
    return {"status": "ok"}


def _lint_text_sync(markdown_text: str) -> LintResult:
    """Run full lint + Frontmatter + syntax validation synchronously for threadpool execution."""
    return lint_markdown(markdown_text, validate_frontmatter=True)


@app.post("/api/lint")
async def lint_endpoint(
    file: Annotated[UploadFile | None, File()] = None,
    content: Annotated[str | None, Form()] = None,
    filename: Annotated[str | None, Form()] = None,
) -> Response:
    """Validate, restore Box escaping, and auto-format a single Markdown file."""
    t_start = time.perf_counter()
    try:
        if file is not None and content is not None:
            return _reject_400(
                "conflicting_inputs",
                "file と content は同時に指定できません。",
                file_count=1,
                t_start=t_start,
                event="lint_rejected",
            )

        if file is not None:
            mode = "file"
            raw_bytes = await _read_upload_limited(file, MAX_SINGLE_FILE_BYTES, "Markdown ファイル")
            safe_name = _sanitize_lint_filename(filename or file.filename)
            try:
                markdown_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValidationError(
                    "Markdown ファイルの文字コードが UTF-8 ではありません。",
                    details=[f"{safe_name} は UTF-8 で保存してください。"],
                    status_code=422,
                    code="non_utf8_markdown",
                ) from exc
        elif content is not None:
            mode = "text"
            raw_bytes = content.encode("utf-8")
            if len(raw_bytes) > MAX_SINGLE_FILE_BYTES:
                limit_mb = MAX_SINGLE_FILE_BYTES // (1024 * 1024)
                raise ValidationError(
                    f"Markdown テキストのサイズが上限（{limit_mb}MB）を超えています。",
                    status_code=400,
                    code="upload_size_exceeded",
                )
            safe_name = _sanitize_lint_filename(filename)
            markdown_text = content
        else:
            return _reject_400(
                "missing_input",
                "リント対象の Markdown ファイルまたはテキストを指定してください。",
                file_count=0,
                t_start=t_start,
                event="lint_rejected",
            )

        log_event(
            logger,
            logging.INFO,
            "lint_request_accepted",
            mode=mode,
            markdown_bytes=len(raw_bytes),
        )

        lint_res = await run_in_threadpool(_lint_text_sync, markdown_text)
        fix_count = sum(fix.count for fix in lint_res.fixes)
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}

        if not lint_res.valid:
            log_event(
                logger,
                logging.WARNING,
                "lint_validation_failed",
                status_code=422,
                error_code="lint_validation_error",
                error_count=len(lint_res.errors),
                duration_ms=_elapsed_ms(t_start),
            )
            return JSONResponse(
                status_code=422,
                content={
                    "valid": False,
                    "filename": safe_name,
                    "formatted_markdown": None,
                    "fixes": [],
                    "error": "Markdown の検証でエラーが見つかりました。",
                    "details": [err.message for err in lint_res.errors],
                    "errors": [err.to_dict() for err in lint_res.errors],
                },
                headers=headers,
            )

        log_event(
            logger,
            logging.INFO,
            "lint_request_succeeded",
            mode=mode,
            markdown_bytes=len(raw_bytes),
            fix_rule_count=len(lint_res.fixes),
            fix_count=fix_count,
            duration_ms=_elapsed_ms(t_start),
        )
        return JSONResponse(
            status_code=200,
            content={
                "valid": True,
                "filename": safe_name,
                "formatted_markdown": lint_res.formatted_markdown,
                "fixes": [fix.to_dict() for fix in lint_res.fixes],
                "errors": [],
            },
            headers=headers,
        )
    except ValidationError as exc:
        log_event(
            logger,
            logging.WARNING,
            "lint_validation_failed",
            status_code=exc.status_code,
            error_code=exc.code,
            detail_count=len(exc.details),
            duration_ms=_elapsed_ms(t_start),
        )
        return _error_response(exc.status_code, exc.message, exc.details, errors=exc.line_errors)
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            "lint_unexpected_error",
            exc_info=True,
            status_code=500,
            error_type=type(exc).__name__,
            duration_ms=_elapsed_ms(t_start),
        )
        return _error_response(500, "Markdown リント処理中に内部エラーが発生しました。")
    finally:
        if file is not None:
            await file.close()


@app.post("/api/convert")
async def convert_endpoint(
    archive: Annotated[UploadFile | None, File()] = None,
    files: Annotated[list[UploadFile] | None, File()] = None,
    paths: Annotated[list[str] | None, Form()] = None,
) -> Response:
    """Convert an uploaded runbook folder, file set, or ZIP archive into a FIX PDF."""
    t_start = time.perf_counter()
    upload_list = files or []
    to_close: list[UploadFile] = []
    if archive is not None:
        to_close.append(archive)
    to_close.extend(upload_list)

    try:
        if archive is not None and upload_list:
            return _reject_400(
                "conflicting_inputs",
                "archive と files は同時に指定できません。",
                file_count=len(upload_list) + 1,
                t_start=t_start,
            )

        if archive is None and not upload_list:
            return _reject_400(
                "missing_input",
                "変換対象のファイルまたは ZIP アーカイブを指定してください。",
                file_count=0,
                t_start=t_start,
            )

        zip_upload: UploadFile | None = None
        if archive is not None:
            mode = "archive_zip"
            zip_upload = archive
        elif (
            len(upload_list) == 1
            and (upload_list[0].filename or "").lower().endswith(".zip")
            and (paths is None or (len(paths) == 1 and paths[0].lower().endswith(".zip")))
        ):
            mode = "files_zip"
            zip_upload = upload_list[0]
        else:
            mode = "files"

        if zip_upload is not None:
            zip_bytes = await _read_upload_limited(zip_upload, MAX_ARCHIVE_BYTES, "ZIP アーカイブ")
            log_event(
                logger,
                logging.INFO,
                "convert_request_accepted",
                mode=mode,
                file_count=1,
                upload_bytes=len(zip_bytes),
            )
            result = await run_in_threadpool(_convert_from_zip_sync, zip_bytes)
        else:
            if paths is not None and len(paths) != len(upload_list):
                return _reject_400(
                    "files_paths_mismatch",
                    "files と paths の件数が一致しません。",
                    file_count=len(upload_list),
                    t_start=t_start,
                )

            if len(upload_list) > MAX_ENTRIES:
                return _reject_400(
                    "too_many_entries",
                    f"アップロードファイル数が上限（{MAX_ENTRIES}件）を超えています。",
                    file_count=len(upload_list),
                    t_start=t_start,
                )

            items: list[tuple[str, bytes]] = []
            total_bytes = 0
            for idx, upload in enumerate(upload_list):
                rel_path = paths[idx] if paths is not None else (upload.filename or "")
                content = await _read_upload_limited(
                    upload, MAX_SINGLE_FILE_BYTES, "アップロードファイル"
                )
                total_bytes += len(content)
                if total_bytes > MAX_TOTAL_UNCOMPRESSED_BYTES:
                    limit_mb = MAX_TOTAL_UNCOMPRESSED_BYTES // (1024 * 1024)
                    return _reject_400(
                        "total_size_exceeded",
                        f"合計アップロードサイズが上限（{limit_mb}MB）を超えています。",
                        file_count=len(upload_list),
                        t_start=t_start,
                    )
                items.append((rel_path, content))

            log_event(
                logger,
                logging.INFO,
                "convert_request_accepted",
                mode=mode,
                file_count=len(items),
                upload_bytes=total_bytes,
            )
            result = await run_in_threadpool(_convert_from_files_sync, items)

        log_event(
            logger,
            logging.INFO,
            "convert_request_succeeded",
            mode=mode,
            pdf_bytes=len(result.pdf_bytes),
            task_count=result.task_count,
            image_count=result.image_count,
            duration_ms=_elapsed_ms(t_start),
        )
        return Response(
            content=result.pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": build_content_disposition(result.filename),
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    except ValidationError as exc:
        log_event(
            logger,
            logging.WARNING,
            "convert_validation_failed",
            status_code=exc.status_code,
            error_code=exc.code,
            detail_count=len(exc.details),
            duration_ms=_elapsed_ms(t_start),
        )
        return _error_response(exc.status_code, exc.message, exc.details, errors=exc.line_errors)
    except ConversionError as exc:
        log_event(
            logger,
            logging.ERROR,
            "convert_processing_failed",
            exc_info=True,
            status_code=422,
            error_code=exc.code,
            detail_count=len(exc.details),
            duration_ms=_elapsed_ms(t_start),
        )
        return _error_response(422, exc.message, exc.details)
    except Exception as exc:
        log_event(
            logger,
            logging.ERROR,
            "convert_unexpected_error",
            exc_info=True,
            status_code=500,
            error_type=type(exc).__name__,
            duration_ms=_elapsed_ms(t_start),
        )
        return _error_response(500, "PDF 変換処理中に内部エラーが発生しました。")
    finally:
        for upload in to_close:
            await upload.close()
