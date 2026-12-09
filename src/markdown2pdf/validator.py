"""Runbook directory structure and image asset security validation."""

import logging
import re
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

from PIL import Image, UnidentifiedImageError

from markdown2pdf.errors import ValidationError
from markdown2pdf.logging_config import log_event

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
ALLOWED_PIL_FORMATS = frozenset({"PNG", "JPEG", "GIF", "WEBP"})

_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f]")


def validate_runbook_dir(runbook_dir: Path) -> Path:
    """Verify runbook_dir exists and contains exactly one top-level .md file."""
    if not runbook_dir.exists() or not runbook_dir.is_dir():
        raise ValidationError(
            f"手順書ディレクトリが存在しません: {runbook_dir}",
            code="runbook_dir_missing",
        )

    md_files = sorted(
        entry
        for entry in runbook_dir.iterdir()
        if entry.is_file() and not entry.name.startswith(".") and entry.suffix.lower() == ".md"
    )

    if len(md_files) == 0:
        raise ValidationError(
            "手順書フォルダ直下に .md ファイルが見つかりません。",
            code="markdown_not_found",
        )
    if len(md_files) > 1:
        names = ", ".join(p.name for p in md_files)
        raise ValidationError(
            "手順書フォルダ直下の .md ファイルは1つだけにする必要があります。",
            details=[f"検出された .md ファイル: {names}"],
            code="multiple_markdown_files",
        )

    return md_files[0]


def validate_image_references(runbook_dir: Path, image_refs: list[str]) -> Path | None:
    """Validate all Markdown image references against image/ and security constraints."""
    image_dir = runbook_dir / "image"
    image_dir_resolved = image_dir.resolve() if image_dir.exists() else None
    if image_dir.exists() and not image_dir.is_dir():
        raise ValidationError(
            "image パスがディレクトリではありません。",
            code="image_path_not_dir",
        )

    errors: list[str] = []
    seen_errors: set[str] = set()

    def add_error(msg: str) -> None:
        if msg not in seen_errors:
            seen_errors.add(msg)
            errors.append(msg)

    for ref in image_refs:
        if not ref or not ref.strip():
            add_error("空の画像パスが指定されています。")
            continue

        if _SCHEME_RE.match(ref) or ref.startswith("//"):
            add_error(f"外部または禁止されたスキームの画像参照は許可されていません: {ref}")
            continue

        if "\\" in ref or ref.startswith("/"):
            add_error(f"不正な形式または絶対パスの画像参照は許可されていません: {ref}")
            continue

        if "?" in ref or "#" in ref:
            add_error(f"クエリまたはフラグメントを含む画像参照は許可されていません: {ref}")
            continue

        decoded_ref = unquote(ref)
        if not decoded_ref.strip() or _CONTROL_CHAR_RE.search(decoded_ref):
            add_error(f"制御文字または不正な文字を含む画像参照は許可されていません: {ref}")
            continue

        if _SCHEME_RE.match(decoded_ref) or decoded_ref.startswith("//"):
            add_error(f"外部または禁止されたスキームの画像参照は許可されていません: {decoded_ref}")
            continue

        if "\\" in decoded_ref or decoded_ref.startswith("/"):
            add_error(f"不正な形式または絶対パスの画像参照は許可されていません: {decoded_ref}")
            continue

        if "?" in decoded_ref or "#" in decoded_ref:
            add_error(f"クエリまたはフラグメントを含む画像参照は許可されていません: {decoded_ref}")
            continue

        posix_path = PurePosixPath(decoded_ref)
        parts = posix_path.parts
        if ".." in parts or "." in parts:
            add_error(f"不正な相対パス（.. や .）を含む画像参照は許可されていません: {decoded_ref}")
            continue

        if any(part.startswith(".") for part in parts):
            add_error(
                f"ドット始まりの隠しファイル・ディレクトリ参照は禁止されています: {decoded_ref}"
            )
            continue

        if len(parts) < 2 or parts[0] != "image":
            add_error(f"画像は image/ 配下の相対パスで指定してください: {decoded_ref}")
            continue

        suffix = Path(parts[-1]).suffix.lower()
        if suffix not in ALLOWED_IMAGE_EXTENSIONS:
            add_error(f"許可されていない画像形式です（PNG/JPEG/GIF/WebP のみ対応）: {decoded_ref}")
            continue

        if image_dir_resolved is None:
            add_error(f"不足画像: {decoded_ref}")
            continue

        candidate = image_dir.joinpath(*parts[1:])
        if candidate.is_symlink():
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                add_error(f"シンボリックリンクまたは壊れた画像参照です: {decoded_ref}")
                continue
            if not resolved.is_relative_to(image_dir_resolved):
                add_error(
                    "image/ ディレクトリ外へのシンボリックリンク参照は禁止されています: "
                    f"{decoded_ref}"
                )
                continue

        try:
            resolved_candidate = candidate.resolve(strict=True)
        except OSError:
            add_error(f"不足画像: {decoded_ref}")
            continue

        if not resolved_candidate.is_relative_to(image_dir_resolved):
            add_error(f"image/ ディレクトリ外へのアクセスは禁止されています: {decoded_ref}")
            continue

        if not resolved_candidate.is_file():
            add_error(f"不足画像: {decoded_ref}")
            continue

        try:
            with Image.open(resolved_candidate) as img:
                img_format = (img.format or "").upper()
                img.verify()
        except (
            UnidentifiedImageError,
            Image.DecompressionBombError,
            OSError,
            SyntaxError,
            ValueError,
        ):
            add_error(f"画像ファイルが破損しているか読み込めません: {decoded_ref}")
            continue

        if img_format not in ALLOWED_PIL_FORMATS:
            add_error(f"許可されていない画像形式です（PNG/JPEG/GIF/WebP のみ対応）: {decoded_ref}")

    if errors:
        log_event(
            logger,
            logging.WARNING,
            "image_validation_failed",
            ref_count=len(image_refs),
            error_count=len(errors),
        )
        raise ValidationError(
            "画像参照の検証に失敗しました。",
            details=errors,
            code="invalid_image_references",
        )

    return image_dir_resolved
