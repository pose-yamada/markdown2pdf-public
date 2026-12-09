"""Markdown linter, Box auto-linter restoration, and syntax validator."""

from __future__ import annotations

import re
from dataclasses import dataclass

from markdown2pdf.errors import ValidationError
from markdown2pdf.frontmatter import parse_frontmatter

ALERT_TYPES = ("NOTE", "TIP", "IMPORTANT", "WARNING", "CAUTION")
_ALERT_PATTERN = "|".join(ALERT_TYPES)

_TEXTAREA_SCAN_RE = re.compile(
    r"\\?\[!TEXTAREA\\?\](?:[ \t]*(?:\\\{([^}\n]*?)\\\}|\{([^}\n]*?)\}"
    r"|(\\[ \t]*\{[^\n]*$|\{[^\n]*$)))?"
)
_VALID_TEXTAREA_ROW_RE = re.compile(r"^\.(?:[1-9]|10)$")

_FENCE_OPEN_RE = re.compile(r"^([ \t]*(?:>[ \t]*)*)(`{3,}|~{3,})(.*)$")
_BOX_PAGEBREAK_RE = re.compile(r"^([ \t]*(?:>[ \t]*)?)\\\[!PAGEBREAK\\\]([ \t]*)$")
_BOX_ALERT_LINE_RE = re.compile(
    rf"^([ \t]*>[ \t]*)(\\)?\[!({_ALERT_PATTERN})(\\)?\](?:[ \t]+(.+))?$"
)
_BOX_RED_SPAN_RE = re.compile(r"\\\[((?:[^\[\]\n]|\[[^\[\]\n]*\])+)\\\]\\?\{\.red\\?\}")
_BOX_INPUT_RE = re.compile(r"\\\[!INPUT\\\]")
_BOX_TEXTAREA_RE = re.compile(
    r"\\\[!TEXTAREA\\\](?:([ \t]*)(?:\\\{(\.(?:[1-9]|10))\\\}|\{(\.(?:[1-9]|10))\}))?"
)
_TEXTAREA_SPACE_RE = re.compile(r"(\[!TEXTAREA\])([ \t]*)\{(\.(?:[1-9]|10))\}")

_HEADING_RE = re.compile(r"^(#{1,6})([ \t]*)(.+)$")
_UNORDERED_LIST_RE = re.compile(
    r"^([ \t]*)([*+-])(?:[ \t]+(.*)|(\[[ \t\u3000xX]?\](?:[ \t]+(.*)|())))$"
)
_ORDERED_LIST_RE = re.compile(r"^([ \t]*)(\d+[.)])[ \t]+(.*)$")
_CHECKBOX_PREFIX_RE = re.compile(r"^\[([ \t\u3000xX]?)\](?:[ \t]+(.*)|())$")

_PAGEBREAK_LINE_RE = re.compile(r"^[ \t]*(?:>[ \t]*)?\[!PAGEBREAK\][ \t]*$")
_ALERT_HEADER_LINE_RE = re.compile(rf"^[ \t]*>[ \t]*\[!({_ALERT_PATTERN})\][ \t]*$")
_TABLE_ROW_RE = re.compile(r"^\|.*\|[ \t]*$")
_TABLE_SEP_RE = re.compile(r"^\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)+\|?[ \t]*$")

_FIX_DESCRIPTIONS: dict[str, str] = {
    "line_endings": "BOM除去・改行コード(LF)を統一",
    "box_unescape_pagebreak": "Box エスケープされた [!PAGEBREAK] を復元",
    "box_restore_alert": "Box 自動変換された GitHub Alerts 記法を復元",
    "box_unescape_red": "Box エスケープされた [...]{.red} 記法を復元",
    "box_unescape_input": "Box エスケープされた [!INPUT] を復元",
    "box_unescape_textarea": "Box エスケープされた [!TEXTAREA] を復元",
    "trailing_whitespace": "行末の不要な空白を除去",
    "heading_spacing": "見出し(#)直後の空白を統一",
    "list_marker": "箇条書きマーカー(* / +)をハイフン(-)へ統一",
    "list_indent": "リストのネストインデント(2スペース単位)を統一",
    "checkbox_normalize": "チェックボックス記法(- [ ])の揺れを補正",
    "textarea_spacing": "[!TEXTAREA] 行数オプション間の空白を統一",
    "blank_lines": "連続空行・要素前後の空行・末尾改行を整理",
}


@dataclass(frozen=True)
class LintError:
    """Syntax or Frontmatter validation error with 1-based source line number."""

    rule: str
    line: int
    message: str

    def to_dict(self) -> dict[str, object]:
        """Serialize error into API JSON representation."""
        return {"rule": self.rule, "line": self.line, "message": self.message}


@dataclass(frozen=True)
class LintFix:
    """Summary counter for an automatically applied lint/restoration fix."""

    rule: str
    count: int
    description: str

    def to_dict(self) -> dict[str, object]:
        """Serialize fix summary into API JSON representation."""
        return {"rule": self.rule, "count": self.count, "description": self.description}


@dataclass(frozen=True)
class LintResult:
    """Result of validating, restoring, and formatting a Markdown document."""

    valid: bool
    formatted_markdown: str | None
    fixes: list[LintFix]
    errors: list[LintError]


def _pick_sentinel_prefix(line: str) -> str:
    """Pick a sentinel prefix guaranteed not to appear in the target line."""
    prefix = "\x00IC"
    while prefix in line:
        prefix = f"\x00{prefix}"
    return prefix


def _mask_inline_code(line: str) -> tuple[str, list[tuple[str, str]]]:
    """Replace inline backtick code spans with sentinels so rules do not touch them."""
    if "`" not in line:
        return line, []

    prefix = _pick_sentinel_prefix(line)
    masked_parts: list[str] = []
    replacements: list[tuple[str, str]] = []
    idx = 0
    length = len(line)

    while idx < length:
        ch = line[idx]
        if ch == "\\" and idx + 1 < length and line[idx + 1] == "`":
            masked_parts.append(line[idx : idx + 2])
            idx += 2
            continue

        if ch == "`":
            ticks = 1
            while idx + ticks < length and line[idx + ticks] == "`":
                ticks += 1

            search_pos = idx + ticks
            close_pos = -1
            while search_pos < length:
                found = line.find("`" * ticks, search_pos)
                if found == -1:
                    break
                before_ok = found == 0 or line[found - 1] != "`"
                after_pos = found + ticks
                after_ok = after_pos == length or line[after_pos] != "`"
                if before_ok and after_ok:
                    close_pos = found
                    break
                search_pos = found + 1

            if close_pos != -1:
                end_pos = close_pos + ticks
                token = f"{prefix}{len(replacements)}\x00"
                replacements.append((token, line[idx:end_pos]))
                masked_parts.append(token)
                idx = end_pos
                continue

            masked_parts.append(line[idx : idx + ticks])
            idx += ticks
            continue

        masked_parts.append(ch)
        idx += 1

    return "".join(masked_parts), replacements


def _unmask_inline_code(line: str, replacements: list[tuple[str, str]]) -> str:
    """Restore inline code span sentinels back to original content."""
    restored = line
    for token, original in replacements:
        restored = restored.replace(token, original)
    return restored


def _split_frontmatter_lines(lines: list[str]) -> tuple[int, list[str], list[str]]:
    """Split normalized document lines into untouched Frontmatter lines and body lines."""
    if not lines or lines[0].rstrip(" \t") != "---":
        return 0, [], lines

    for idx in range(1, len(lines)):
        if lines[idx].rstrip(" \t") in ("---", "..."):
            return idx + 1, lines[: idx + 1], lines[idx + 1 :]

    return 0, [], lines


def _is_fence_closer(line: str, fence_char: str, fence_len: int) -> bool:
    """Check whether line closes an open fenced code block."""
    match = re.match(r"^[ \t]*(?:>[ \t]*)*(`{3,}|~{3,})[ \t]*$", line)
    if match is None:
        return False
    marker = match.group(1)
    return marker[0] == fence_char and len(marker) >= fence_len


def _match_fence_opener(line: str) -> tuple[str, int] | None:
    """Detect a fenced code block opener and return (char, length) if valid."""
    match = _FENCE_OPEN_RE.match(line)
    if match is None:
        return None
    marker = match.group(2)
    info = match.group(3)
    if marker[0] == "`" and "`" in info:
        return None
    return marker[0], len(marker)


def _leading_space_count(line: str) -> int:
    """Count leading horizontal space expanding tabs to 4 spaces (CommonMark style)."""
    count = 0
    for ch in line:
        if ch == " ":
            count += 1
        elif ch == "\t":
            count += 4 - (count % 4)
        else:
            break
    return count


def _is_list_item_line(line: str) -> bool:
    """Check whether a line starts an ordered or unordered list item."""
    return _UNORDERED_LIST_RE.match(line) is not None or _ORDERED_LIST_RE.match(line) is not None


def _find_protected_body_lines(body_lines: list[str]) -> tuple[list[bool], list[bool]]:
    """Identify protected code lines (fenced or standalone indented code blocks)."""
    n = len(body_lines)
    is_fence = [False] * n
    is_indented_code = [False] * n

    fence_state: tuple[str, int] | None = None
    in_indented = False
    indented_blank_indices: list[int] = []
    in_list = False
    list_base_indent = 0
    prev_was_blank = True

    for idx, line in enumerate(body_lines):
        if fence_state is not None:
            is_fence[idx] = True
            if _is_fence_closer(line, fence_state[0], fence_state[1]):
                fence_state = None
                in_list = False
                prev_was_blank = False
            continue

        opener = _match_fence_opener(line)
        if opener is not None:
            is_fence[idx] = True
            fence_state = opener
            in_indented = False
            indented_blank_indices.clear()
            in_list = False
            prev_was_blank = False
            continue

        stripped = line.strip(" \t")
        if stripped == "":
            if in_indented:
                indented_blank_indices.append(idx)
            prev_was_blank = True
            continue

        leading = _leading_space_count(line)
        if in_indented:
            if leading >= 4 and not _is_list_item_line(line):
                for blank_idx in indented_blank_indices:
                    is_indented_code[blank_idx] = True
                indented_blank_indices.clear()
                is_indented_code[idx] = True
                prev_was_blank = False
                continue
            indented_blank_indices.clear()
            in_indented = False

        if _is_list_item_line(line):
            in_list = True
            list_base_indent = leading
            prev_was_blank = False
            continue

        code_threshold = list_base_indent + 6 if in_list else 4
        if leading >= code_threshold and (prev_was_blank or not in_list):
            is_indented_code[idx] = True
            in_indented = True
            prev_was_blank = False
            continue

        if leading == 0:
            in_list = False
        prev_was_blank = False

    return is_fence, is_indented_code


def _validate_textarea_lines(
    body_lines: list[str],
    body_start_line: int,
    protected_lines: list[bool],
) -> list[LintError]:
    """Validate [!TEXTAREA] row options against original 1-based line numbers."""
    errors: list[LintError] = []
    for idx, raw_line in enumerate(body_lines):
        if protected_lines[idx]:
            continue
        masked, _ = _mask_inline_code(raw_line)
        if "TEXTAREA" not in masked:
            continue

        orig_line_no = body_start_line + idx + 1
        for match in _TEXTAREA_SCAN_RE.finditer(masked):
            inner_escaped = match.group(1)
            inner_plain = match.group(2)
            unclosed = match.group(3)
            if unclosed is not None:
                errors.append(
                    LintError(
                        rule="textarea_rows_invalid",
                        line=orig_line_no,
                        message=(
                            f"{orig_line_no}行目: [!TEXTAREA] の行数指定が閉じられていません"
                            "（1〜10の半角整数で {.N} と指定してください）。"
                        ),
                    )
                )
                continue

            inner = inner_escaped if inner_escaped is not None else inner_plain
            if inner is None:
                continue

            if _VALID_TEXTAREA_ROW_RE.match(inner) is None:
                errors.append(
                    LintError(
                        rule="textarea_rows_invalid",
                        line=orig_line_no,
                        message=(
                            f'{orig_line_no}行目: [!TEXTAREA] の行数指定 "{{{inner}}}" '
                            "が不正です（1〜10の半角整数で指定してください）。"
                        ),
                    )
                )

    return errors


def _unescape_inline_box(masked_line: str, fix_counts: dict[str, int]) -> str:
    """Restore Box-escaped inline runbook syntax within a single masked line."""

    def _replace_red(match: re.Match[str]) -> str:
        fix_counts["box_unescape_red"] = fix_counts.get("box_unescape_red", 0) + 1
        return f"[{match.group(1)}]{{.red}}"

    def _replace_input(_match: re.Match[str]) -> str:
        fix_counts["box_unescape_input"] = fix_counts.get("box_unescape_input", 0) + 1
        return "[!INPUT]"

    def _replace_textarea(match: re.Match[str]) -> str:
        fix_counts["box_unescape_textarea"] = fix_counts.get("box_unescape_textarea", 0) + 1
        space = match.group(1) or ""
        opt_esc = match.group(2)
        opt_plain = match.group(3)
        opt = opt_esc if opt_esc is not None else opt_plain
        if opt is None:
            return "[!TEXTAREA]"
        return f"[!TEXTAREA]{space}{{{opt}}}"

    out = _BOX_RED_SPAN_RE.sub(_replace_red, masked_line)
    out = _BOX_INPUT_RE.sub(_replace_input, out)
    out = _BOX_TEXTAREA_RE.sub(_replace_textarea, out)
    return out


def _restore_box_syntax(
    body_lines: list[str],
    protected_lines: list[bool],
    fix_counts: dict[str, int],
) -> tuple[list[str], list[bool]]:
    """Restore Box-mangled syntax across non-protected lines and preserve protection flags."""
    restored_lines: list[str] = []
    restored_protected: list[bool] = []

    for idx, line in enumerate(body_lines):
        if protected_lines[idx]:
            restored_lines.append(line)
            restored_protected.append(True)
            continue

        masked, replacements = _mask_inline_code(line)

        pb_match = _BOX_PAGEBREAK_RE.match(masked)
        if pb_match is not None:
            fix_counts["box_unescape_pagebreak"] = fix_counts.get("box_unescape_pagebreak", 0) + 1
            unmasked = _unmask_inline_code(
                f"{pb_match.group(1)}[!PAGEBREAK]{pb_match.group(2)}",
                replacements,
            )
            restored_lines.append(unmasked)
            restored_protected.append(False)
            continue

        alert_match = _BOX_ALERT_LINE_RE.match(masked)
        if alert_match is not None:
            prefix = alert_match.group(1)
            open_esc = alert_match.group(2)
            alert_type = alert_match.group(3)
            close_esc = alert_match.group(4)
            trailing = alert_match.group(5)
            was_box_mangled = bool(open_esc or close_esc or (trailing and trailing.strip()))

            header_line = f"{prefix}[!{alert_type}]"
            restored_lines.append(_unmask_inline_code(header_line, replacements))
            restored_protected.append(False)

            if trailing and trailing.strip():
                fixed_trailing = _unescape_inline_box(trailing.strip(), fix_counts)
                restored_lines.append(
                    _unmask_inline_code(f"{prefix}{fixed_trailing}", replacements)
                )
                restored_protected.append(False)

            if was_box_mangled:
                fix_counts["box_restore_alert"] = fix_counts.get("box_restore_alert", 0) + 1
            continue

        updated = _unescape_inline_box(masked, fix_counts)
        restored_lines.append(_unmask_inline_code(updated, replacements))
        restored_protected.append(False)

    return restored_lines, restored_protected


def _expand_leading_tabs(text: str) -> tuple[str, int]:
    """Extract leading indentation (tabs -> 2 spaces) and return (rest, indent_width)."""
    idx = 0
    width = 0
    while idx < len(text):
        ch = text[idx]
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 2
        else:
            break
        idx += 1
    return text[idx:], width


def _compute_list_depth(indent_stack: list[int], raw_indent: int) -> int:
    """Resolve 0-based list nesting depth using monotonic indent stack."""
    if not indent_stack:
        indent_stack.append(raw_indent)
        return 0

    if raw_indent > indent_stack[-1]:
        indent_stack.append(raw_indent)
        return len(indent_stack) - 1

    while len(indent_stack) > 1 and raw_indent < indent_stack[-1]:
        indent_stack.pop()

    if raw_indent > indent_stack[-1]:
        indent_stack.append(raw_indent)
    elif raw_indent < indent_stack[-1]:
        indent_stack[-1] = raw_indent

    return len(indent_stack) - 1


def _format_body_lines(
    body_lines: list[str],
    protected_lines: list[bool],
    fix_counts: dict[str, int],
) -> list[str]:
    """Apply idempotent formatting fixes (trailing space, headings, lists, checkboxes)."""
    formatted: list[str] = []
    indent_stack: list[int] = []

    for idx, line in enumerate(body_lines):
        if protected_lines[idx]:
            formatted.append(line)
            if line.strip(" \t") != "":
                indent_stack.clear()
            continue

        masked, replacements = _mask_inline_code(line)

        stripped_end = masked.rstrip(" \t")
        if stripped_end != masked:
            fix_counts["trailing_whitespace"] = fix_counts.get("trailing_whitespace", 0) + 1
            masked = stripped_end

        if masked == "":
            formatted.append("")
            continue

        # Preserve blockquote / alert blocks and reset outer list context
        if masked.lstrip(" \t").startswith(">"):
            indent_stack.clear()
            fixed_quote = _TEXTAREA_SPACE_RE.sub(
                lambda m: _record_textarea_space(m, fix_counts),
                masked,
            )
            formatted.append(_unmask_inline_code(fixed_quote, replacements))
            continue

        # Normalize headings (#見出し -> # 見出し, collapse multi-spaces)
        heading_match = _HEADING_RE.match(masked)
        if heading_match is not None:
            indent_stack.clear()
            hashes, spaces, title = heading_match.groups()
            if spaces != " ":
                fix_counts["heading_spacing"] = fix_counts.get("heading_spacing", 0) + 1
            rebuilt = f"{hashes} {title.lstrip(' \t')}"
            rebuilt = _TEXTAREA_SPACE_RE.sub(
                lambda m: _record_textarea_space(m, fix_counts),
                rebuilt,
            )
            formatted.append(_unmask_inline_code(rebuilt, replacements))
            continue

        # Unordered list items & checkbox normalization
        ul_match = _UNORDERED_LIST_RE.match(masked)
        if ul_match is not None:
            raw_ws, marker, spaced_content, attached_content, _, _ = ul_match.groups()
            raw_indent = _expand_leading_tabs(raw_ws)[1]
            depth = _compute_list_depth(indent_stack, raw_indent)
            target_ws = "  " * depth
            if raw_ws != target_ws:
                fix_counts["list_indent"] = fix_counts.get("list_indent", 0) + 1
            if marker != "-":
                fix_counts["list_marker"] = fix_counts.get("list_marker", 0) + 1

            content = spaced_content if spaced_content is not None else (attached_content or "")
            if attached_content is not None:
                # Typo like `-[ ] foo` without space between '-' and '['
                fix_counts["checkbox_normalize"] = fix_counts.get("checkbox_normalize", 0) + 1

            cb_match = _CHECKBOX_PREFIX_RE.match(content)
            if cb_match is not None:
                mark, after_spaced, _ = cb_match.groups()
                norm_mark = "x" if mark.lower() == "x" else " "
                rest = after_spaced.lstrip(" \t") if after_spaced is not None else ""
                expected_cb = f"[{norm_mark}] {rest}" if rest else f"[{norm_mark}]"
                if attached_content is None and content != expected_cb:
                    fix_counts["checkbox_normalize"] = fix_counts.get("checkbox_normalize", 0) + 1
                content = expected_cb

            rebuilt = f"{target_ws}- {content}"
            rebuilt = _TEXTAREA_SPACE_RE.sub(
                lambda m: _record_textarea_space(m, fix_counts),
                rebuilt,
            )
            formatted.append(_unmask_inline_code(rebuilt, replacements))
            continue

        # Ordered list items (normalize indentation to 2-space increments)
        ol_match = _ORDERED_LIST_RE.match(masked)
        if ol_match is not None:
            raw_ws, ol_marker, content = ol_match.groups()
            raw_indent = _expand_leading_tabs(raw_ws)[1]
            depth = _compute_list_depth(indent_stack, raw_indent)
            target_ws = "  " * depth
            if raw_ws != target_ws:
                fix_counts["list_indent"] = fix_counts.get("list_indent", 0) + 1
            rebuilt = f"{target_ws}{ol_marker} {content}"
            rebuilt = _TEXTAREA_SPACE_RE.sub(
                lambda m: _record_textarea_space(m, fix_counts),
                rebuilt,
            )
            formatted.append(_unmask_inline_code(rebuilt, replacements))
            continue

        # Root-level non-list line ends any active list context
        if _leading_space_count(masked) == 0:
            indent_stack.clear()

        fixed = _TEXTAREA_SPACE_RE.sub(
            lambda m: _record_textarea_space(m, fix_counts),
            masked,
        )
        formatted.append(_unmask_inline_code(fixed, replacements))

    return formatted


def _record_textarea_space(match: re.Match[str], fix_counts: dict[str, int]) -> str:
    """Normalize `[!TEXTAREA]{.N}` / `[!TEXTAREA]   {.N}` to `[!TEXTAREA] {.N}`."""
    if match.group(2) != " ":
        fix_counts["textarea_spacing"] = fix_counts.get("textarea_spacing", 0) + 1
    return f"{match.group(1)} {{{match.group(3)}}}"


def _block_kind(line: str, is_protected: bool) -> str:
    """Classify a body line to determine blank-line separation rules."""
    if is_protected:
        return "code"
    if line == "":
        return "blank"
    if _PAGEBREAK_LINE_RE.match(line):
        return "pagebreak"
    if _HEADING_RE.match(line):
        return "heading"
    if line.lstrip(" \t").startswith(">"):
        return "quote"
    if _TABLE_ROW_RE.match(line) or _TABLE_SEP_RE.match(line):
        return "table"
    return "other"


def _normalize_blank_lines(
    body_lines: list[str],
    protected_lines: list[bool],
    *,
    has_frontmatter: bool,
    fix_counts: dict[str, int],
) -> list[str]:
    """Normalize blank lines around headings, fences, tables, quotes, and pagebreaks."""
    # Trim leading and trailing blank lines of body first
    start = 0
    end = len(body_lines)
    while start < end and body_lines[start] == "":
        start += 1
    while end > start and body_lines[end - 1] == "":
        end -= 1

    trimmed_lines = body_lines[start:end]
    trimmed_prot = protected_lines[start:end]

    if not trimmed_lines:
        if body_lines:
            fix_counts["blank_lines"] = fix_counts.get("blank_lines", 0) + 1
        return []

    out: list[str] = []
    if has_frontmatter:
        out.append("")

    # Build normalized list with single blank lines around separated blocks
    separated_kinds = {"heading", "code", "table", "quote", "pagebreak"}
    prev_nonblank_kind: str | None = None
    in_same_block = False

    for idx, line in enumerate(trimmed_lines):
        prot = trimmed_prot[idx]
        kind = _block_kind(line, prot)

        if kind == "blank":
            if out and out[-1] != "":
                out.append("")
            in_same_block = False
            continue

        need_blank_before = False
        if out and out[-1] != "":
            if kind == "code":
                # Keep contiguous code block lines together without blank lines
                if not in_same_block or prev_nonblank_kind != "code":
                    need_blank_before = True
            elif kind == "quote":
                if prev_nonblank_kind != "quote" or _ALERT_HEADER_LINE_RE.match(line) is not None:
                    need_blank_before = True
            elif kind == "table":
                if prev_nonblank_kind != "table":
                    need_blank_before = True
            elif kind in ("heading", "pagebreak") or prev_nonblank_kind in separated_kinds:
                need_blank_before = True

        if need_blank_before:
            out.append("")

        out.append(line)
        prev_nonblank_kind = kind
        in_same_block = kind in ("code", "quote", "table")

    # Trim any stray trailing blank lines inside body
    while out and out[-1] == "":
        out.pop()

    if out != body_lines:
        fix_counts["blank_lines"] = fix_counts.get("blank_lines", 0) + 1

    return out


def lint_markdown(
    markdown_text: str,
    *,
    validate_frontmatter: bool = True,
) -> LintResult:
    """Validate syntax, restore Box auto-linter mangling, and lint/format Markdown."""
    errors: list[LintError] = []
    fix_counts: dict[str, int] = {}

    normalized = markdown_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if normalized != markdown_text:
        fix_counts["line_endings"] = 1

    if validate_frontmatter:
        try:
            parse_frontmatter(normalized)
        except ValidationError as exc:
            if exc.details:
                for detail in exc.details:
                    errors.append(LintError(rule=exc.code, line=1, message=detail))
            else:
                errors.append(LintError(rule=exc.code, line=1, message=exc.message))

    had_trailing_newline = normalized.endswith("\n")
    raw_lines = normalized.split("\n")
    if had_trailing_newline and raw_lines and raw_lines[-1] == "":
        raw_lines.pop()

    body_start, fm_lines, body_lines = _split_frontmatter_lines(raw_lines)
    is_fence, is_indented = _find_protected_body_lines(body_lines)
    protected = [f or i for f, i in zip(is_fence, is_indented, strict=True)]

    # Step 1: Validate syntax against original 1-based line numbers BEFORE any line shifts
    errors.extend(_validate_textarea_lines(body_lines, body_start, protected))
    if errors:
        return LintResult(valid=False, formatted_markdown=None, fixes=[], errors=errors)

    # Step 2: Restore Box browser editor auto-linter escaping/collapsing
    restored_lines, restored_prot = _restore_box_syntax(body_lines, protected, fix_counts)

    # Step 3: Auto-format indents, markers, checkboxes, and spacing
    formatted_body = _format_body_lines(restored_lines, restored_prot, fix_counts)

    # Step 4: Normalize blank lines outside code blocks and Frontmatter
    clean_body = _normalize_blank_lines(
        formatted_body,
        restored_prot,
        has_frontmatter=bool(fm_lines),
        fix_counts=fix_counts,
    )

    final_lines = fm_lines + clean_body
    formatted_text = "\n".join(final_lines) + "\n"

    if not had_trailing_newline:
        fix_counts["blank_lines"] = fix_counts.get("blank_lines", 0) + 1

    # Double-check idempotency of blank_lines counter against input text
    if formatted_text == normalized:
        fix_counts.pop("blank_lines", None)

    ordered_rules = list(_FIX_DESCRIPTIONS.keys())
    fixes = [
        LintFix(rule=rule, count=fix_counts[rule], description=_FIX_DESCRIPTIONS[rule])
        for rule in ordered_rules
        if fix_counts.get(rule, 0) > 0
    ]

    return LintResult(
        valid=True,
        formatted_markdown=formatted_text,
        fixes=fixes,
        errors=[],
    )
