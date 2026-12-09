"""Secure ephemeral upload ingestion for ZIP archives and multi-file/folder uploads."""

import io
import logging
import re
import stat
import time
import zipfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath

from markdown2pdf.errors import ValidationError
from markdown2pdf.logging_config import log_event

logger = logging.getLogger(__name__)

MAX_ENTRIES = 200
MAX_TOTAL_UNCOMPRESSED_BYTES = 100 * 1024 * 1024
MAX_SINGLE_FILE_BYTES = 20 * 1024 * 1024
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
READ_CHUNK_SIZE = 64 * 1024

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f]")
_DRIVE_LETTER_RE = re.compile(r"^[A-Za-z]:")
_OS_JUNK_NAMES = frozenset({".DS_Store", "Thumbs.db"})
_SECURITY_REJECTION_CODES = frozenset(
    {
        "control_char_path",
        "absolute_or_backslash_path",
        "path_traversal",
        "hidden_file_rejected",
        "escape_outside_dest",
        "archive_too_large",
        "zip_symlink_rejected",
        "single_file_too_large",
        "too_many_entries",
        "uncompressed_size_exceeded",
        "encrypted_or_corrupt_zip",
        "total_size_exceeded",
    }
)


def _log_security_rejection_if_needed(source: str, exc: ValidationError) -> None:
    """Log a warning when upload ingestion rejects a request on security/limit rules."""
    if exc.code in _SECURITY_REJECTION_CODES:
        log_event(
            logger,
            logging.WARNING,
            "ingest_security_rejected",
            source=source,
            reason=exc.code,
        )


def _validate_non_traversal_parts(raw_path: str) -> tuple[str, ...]:
    """Validate relative POSIX path structure before OS-junk filtering."""
    if not raw_path or not raw_path.strip():
        raise ValidationError(
            "空のファイルパスが含まれています。", status_code=400, code="empty_path"
        )

    if _CONTROL_CHAR_RE.search(raw_path):
        raise ValidationError(
            "制御文字を含む不正なファイルパスは許可されていません。",
            details=[repr(raw_path)],
            status_code=400,
            code="control_char_path",
        )

    if "\\" in raw_path or _DRIVE_LETTER_RE.match(raw_path) or raw_path.startswith("/"):
        raise ValidationError(
            "絶対パスやバックスラッシュを含むパスは許可されていません。",
            details=[raw_path],
            status_code=400,
            code="absolute_or_backslash_path",
        )

    parts = PurePosixPath(raw_path).parts
    if not parts or ".." in parts or "." in parts:
        raise ValidationError(
            "パストラバーサル（.. または .）を含むパスは許可されていません。",
            details=[raw_path],
            status_code=400,
            code="path_traversal",
        )

    return parts


def _is_os_junk(parts: tuple[str, ...]) -> bool:
    """Identify harmless OS metadata files inside archives or folder uploads."""
    return parts[0] == "__MACOSX" or parts[-1] in _OS_JUNK_NAMES


def _validate_relative_path(raw_path: str) -> tuple[str, ...] | None:
    """Validate path and return parts, or None if it is harmless OS metadata."""
    parts = _validate_non_traversal_parts(raw_path)
    if _is_os_junk(parts):
        return None

    if any(part.startswith(".") for part in parts):
        raise ValidationError(
            "ドット始まりの隠しファイル・ディレクトリはアップロードできません。",
            details=[raw_path],
            status_code=400,
            code="hidden_file_rejected",
        )

    return parts


def _unwrap_common_root[T](
    entries: list[tuple[tuple[str, ...], T]],
) -> list[tuple[tuple[str, ...], T]]:
    """Strip single wrapper folder when all entries share one top-level dir != 'image'."""
    if not entries:
        return entries
    first_root = entries[0][0][0]
    if first_root == "image":
        return entries
    if all(len(parts) >= 2 and parts[0] == first_root for parts, _ in entries):
        return [(parts[1:], payload) for parts, payload in entries]
    return entries


def _safe_target_path(dest_dir_resolved: Path, parts: tuple[str, ...]) -> Path:
    """Resolve and verify destination path stays strictly inside dest_dir."""
    target = dest_dir_resolved.joinpath(*parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    parent_resolved = target.parent.resolve(strict=True)
    if not parent_resolved.is_relative_to(dest_dir_resolved):
        raise ValidationError(
            "展開先ディレクトリ外への書き込みが検出されました。",
            details=["/".join(parts)],
            status_code=400,
            code="escape_outside_dest",
        )
    return target


def extract_zip_bytes_to_dir(zip_bytes: bytes, dest_dir: Path) -> None:
    """Safely extract a ZIP archive into dest_dir with ZIP-bomb and traversal guards."""
    t_start = time.perf_counter()
    try:
        if len(zip_bytes) > MAX_ARCHIVE_BYTES:
            limit_mb = MAX_ARCHIVE_BYTES // (1024 * 1024)
            raise ValidationError(
                f"ZIP アーカイブのサイズが上限（{limit_mb}MB）を超えています。",
                status_code=400,
                code="archive_too_large",
            )

        try:
            zf_ctx = zipfile.ZipFile(io.BytesIO(zip_bytes))
        except zipfile.BadZipFile as exc:
            raise ValidationError(
                "有効な ZIP ファイルではありません。", status_code=400, code="invalid_zip"
            ) from exc

        dest_dir_resolved = dest_dir.resolve()
        file_entries: list[tuple[tuple[str, ...], zipfile.ZipInfo]] = []
        skipped_os_junk = 0

        with zf_ctx as zf:
            for info in zf.infolist():
                mode = (info.external_attr >> 16) & 0o170000
                if stat.S_ISLNK(mode):
                    raise ValidationError(
                        "シンボリックリンクを含む ZIP アーカイブは許可されていません。",
                        details=[info.filename],
                        status_code=400,
                        code="zip_symlink_rejected",
                    )

                if info.is_dir():
                    _validate_non_traversal_parts(info.filename.rstrip("/"))
                    continue

                parts = _validate_relative_path(info.filename)
                if parts is None:
                    skipped_os_junk += 1
                    continue

                if info.file_size > MAX_SINGLE_FILE_BYTES:
                    raise ValidationError(
                        "ZIP 内の単一ファイルサイズが上限を超えています。",
                        details=[
                            f"{info.filename} (上限: {MAX_SINGLE_FILE_BYTES // (1024 * 1024)}MB)"
                        ],
                        status_code=400,
                        code="single_file_too_large",
                    )

                file_entries.append((parts, info))
                if len(file_entries) > MAX_ENTRIES:
                    raise ValidationError(
                        f"ZIP 内のファイル数が上限（{MAX_ENTRIES}件）を超えています。",
                        status_code=400,
                        code="too_many_entries",
                    )

            if not file_entries:
                raise ValidationError(
                    "ZIP アーカイブ内に変換対象ファイルが含まれていません。",
                    status_code=400,
                    code="empty_archive",
                )

            normalized_entries = _unwrap_common_root(file_entries)
            unwrapped_root = len(normalized_entries[0][0]) < len(file_entries[0][0])
            seen_paths: set[tuple[str, ...]] = set()
            total_uncompressed = 0

            for parts, info in normalized_entries:
                if parts in seen_paths:
                    raise ValidationError(
                        "ZIP 内に重複するファイルパスが存在します。",
                        details=["/".join(parts)],
                        status_code=400,
                        code="duplicate_path",
                    )
                seen_paths.add(parts)

                target = _safe_target_path(dest_dir_resolved, parts)
                file_bytes = 0
                try:
                    with zf.open(info, "r") as src, open(target, "wb") as dst:
                        while True:
                            chunk = src.read(READ_CHUNK_SIZE)
                            if not chunk:
                                break
                            file_bytes += len(chunk)
                            if file_bytes > MAX_SINGLE_FILE_BYTES:
                                raise ValidationError(
                                    "ZIP 内の単一ファイル展開サイズが上限を超えています。",
                                    details=["/".join(parts)],
                                    status_code=400,
                                    code="uncompressed_size_exceeded",
                                )
                            total_uncompressed += len(chunk)
                            if total_uncompressed > MAX_TOTAL_UNCOMPRESSED_BYTES:
                                raise ValidationError(
                                    "ZIP の展開後合計サイズが上限を超えています。",
                                    details=[
                                        f"上限: {MAX_TOTAL_UNCOMPRESSED_BYTES // (1024 * 1024)}MB"
                                    ],
                                    status_code=400,
                                    code="uncompressed_size_exceeded",
                                )
                            dst.write(chunk)
                except RuntimeError as exc:
                    raise ValidationError(
                        "暗号化された ZIP または不正な ZIP エントリは処理できません。",
                        details=["/".join(parts)],
                        status_code=400,
                        code="encrypted_or_corrupt_zip",
                    ) from exc

        log_event(
            logger,
            logging.DEBUG,
            "zip_extract_completed",
            archive_bytes=len(zip_bytes),
            extracted_files=len(normalized_entries),
            uncompressed_bytes=total_uncompressed,
            skipped_os_junk=skipped_os_junk,
            unwrapped_root=unwrapped_root,
            duration_ms=round((time.perf_counter() - t_start) * 1000, 2),
        )
    except ValidationError as exc:
        _log_security_rejection_if_needed("zip", exc)
        raise


def write_uploaded_files_to_dir(items: Sequence[tuple[str, bytes]], dest_dir: Path) -> None:
    """Safely write uploaded (relative_path, content) items into dest_dir."""
    t_start = time.perf_counter()
    try:
        if not items:
            raise ValidationError(
                "アップロードされたファイルがありません。",
                status_code=400,
                code="no_files_uploaded",
            )

        dest_dir_resolved = dest_dir.resolve()
        raw_entries: list[tuple[tuple[str, ...], bytes]] = []
        total_bytes = 0
        skipped_os_junk = 0

        for rel_path, content in items:
            parts = _validate_relative_path(rel_path)
            if parts is None:
                skipped_os_junk += 1
                continue

            if len(content) > MAX_SINGLE_FILE_BYTES:
                raise ValidationError(
                    "単一ファイルサイズが上限を超えています。",
                    details=[f"{rel_path} (上限: {MAX_SINGLE_FILE_BYTES // (1024 * 1024)}MB)"],
                    status_code=400,
                    code="single_file_too_large",
                )

            total_bytes += len(content)
            if total_bytes > MAX_TOTAL_UNCOMPRESSED_BYTES:
                limit_mb = MAX_TOTAL_UNCOMPRESSED_BYTES // (1024 * 1024)
                raise ValidationError(
                    f"合計アップロードサイズが上限（{limit_mb}MB）を超えています。",
                    status_code=400,
                    code="total_size_exceeded",
                )

            raw_entries.append((parts, content))
            if len(raw_entries) > MAX_ENTRIES:
                raise ValidationError(
                    f"アップロードファイル数が上限（{MAX_ENTRIES}件）を超えています。",
                    status_code=400,
                    code="too_many_entries",
                )

        if not raw_entries:
            raise ValidationError(
                "変換対象となる有効なファイルがありません。", status_code=400, code="no_valid_files"
            )

        normalized_entries = _unwrap_common_root(raw_entries)
        unwrapped_root = len(normalized_entries[0][0]) < len(raw_entries[0][0])
        seen_paths: set[tuple[str, ...]] = set()

        for parts, content in normalized_entries:
            if parts in seen_paths:
                raise ValidationError(
                    "重複するファイルパスが含まれています。",
                    details=["/".join(parts)],
                    status_code=400,
                    code="duplicate_path",
                )
            seen_paths.add(parts)
            target = _safe_target_path(dest_dir_resolved, parts)
            target.write_bytes(content)

        log_event(
            logger,
            logging.DEBUG,
            "files_ingest_completed",
            written_files=len(normalized_entries),
            total_bytes=total_bytes,
            skipped_os_junk=skipped_os_junk,
            unwrapped_root=unwrapped_root,
            duration_ms=round((time.perf_counter() - t_start) * 1000, 2),
        )
    except ValidationError as exc:
        _log_security_rejection_if_needed("files", exc)
        raise
