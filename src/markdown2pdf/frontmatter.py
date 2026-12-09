"""YAML Frontmatter parsing, validation, and PDF filename helpers."""

import re
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import quote

import yaml

from markdown2pdf.errors import ValidationError

REQUIRED_FIELDS = (
    "doc_id",
    "title",
    "version",
    "confidentiality",
    "author",
    "reviewer",
    "revised_at",
)

OPTIONAL_FIELDS = (
    "environment",
    "system",
    "change_ticket",
    "downtime",
)

_WINDOWS_FORBIDDEN_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


@dataclass(frozen=True)
class RunbookMetadata:
    """Validated metadata parsed from runbook YAML Frontmatter."""

    doc_id: str
    title: str
    version: str
    confidentiality: str
    author: str
    reviewer: str
    revised_at: str
    environment: str | None = None
    system: str | None = None
    change_ticket: str | None = None
    downtime: str | None = None


def _normalize_required_field(key: str, value: object) -> str | None:
    """Normalize a required YAML field value to a non-empty string, or None if invalid."""
    if value is None or isinstance(value, bool):
        return None

    if key == "revised_at":
        if isinstance(value, (datetime, date)):
            return value.strftime("%Y-%m-%d")
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return None

    if key == "version":
        if isinstance(value, (str, int, float)):
            cleaned = str(value).strip()
            return cleaned or None
        return None

    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None

    return None


def _normalize_optional_field(value: object) -> str | None:
    """Normalize an optional YAML field value to an optional stripped string."""
    if value is None or isinstance(value, (bool, dict, list)):
        return None
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, (str, int, float)):
        cleaned = str(value).strip()
        return cleaned or None
    return None


def parse_frontmatter(markdown_text: str) -> tuple[RunbookMetadata, str]:
    """Parse and validate YAML Frontmatter at the start of a Markdown document."""
    normalized = markdown_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    if not lines or lines[0].rstrip(" \t") != "---":
        raise ValidationError(
            "先頭に有効な YAML Frontmatter（--- 〜 ---）が見つかりません。",
            code="missing_frontmatter",
        )

    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].rstrip(" \t") in ("---", "..."):
            closing_idx = idx
            break

    if closing_idx is None:
        raise ValidationError(
            "YAML Frontmatter の終端（---）が見つかりません。",
            code="unterminated_frontmatter",
        )

    yaml_block = "\n".join(lines[1:closing_idx])
    body_markdown = "\n".join(lines[closing_idx + 1 :])

    try:
        parsed = yaml.safe_load(yaml_block)
    except yaml.YAMLError as exc:
        raise ValidationError(
            f"YAML Frontmatter の構文解析に失敗しました: {exc}",
            code="yaml_syntax_error",
        ) from exc

    if not isinstance(parsed, dict):
        raise ValidationError(
            "YAML Frontmatter はキーと値のマップ形式である必要があります。",
            code="invalid_frontmatter_type",
        )

    details: list[str] = []
    resolved_required: dict[str, str] = {}
    for key in REQUIRED_FIELDS:
        if key not in parsed:
            details.append(f"必須項目が不足しています: {key}")
            continue
        normalized_value = _normalize_required_field(key, parsed[key])
        if normalized_value is None:
            details.append(f"必須項目が空または無効な値です: {key}")
            continue
        resolved_required[key] = normalized_value

    if details:
        raise ValidationError(
            "YAML Frontmatter の必須項目が不足または無効です。",
            details=details,
            code="invalid_frontmatter_fields",
        )

    optional_values = {key: _normalize_optional_field(parsed.get(key)) for key in OPTIONAL_FIELDS}

    metadata = RunbookMetadata(
        doc_id=resolved_required["doc_id"],
        title=resolved_required["title"],
        version=resolved_required["version"],
        confidentiality=resolved_required["confidentiality"],
        author=resolved_required["author"],
        reviewer=resolved_required["reviewer"],
        revised_at=resolved_required["revised_at"],
        environment=optional_values["environment"],
        system=optional_values["system"],
        change_ticket=optional_values["change_ticket"],
        downtime=optional_values["downtime"],
    )
    return metadata, body_markdown


def build_pdf_filename(metadata: RunbookMetadata) -> str:
    """Build sanitized download filename: 【doc_id】title_version.pdf."""
    raw_stem = f"【{metadata.doc_id}】{metadata.title}_{metadata.version}"
    sanitized = _WINDOWS_FORBIDDEN_RE.sub("_", raw_stem).rstrip(". ")
    if not sanitized:
        sanitized = "runbook"
    return f"{sanitized}.pdf"


def build_content_disposition(filename: str, fallback: str = "runbook.pdf") -> str:
    """Build RFC 5987 compliant Content-Disposition header value."""
    encoded = quote(filename, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"
