"""Markdown to HTML parser with inline tasks, GitHub Alerts, and bracketed spans."""

import re
from collections.abc import Sequence
from dataclasses import dataclass

from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml
from markdown_it.rules_block import StateBlock
from markdown_it.rules_core import StateCore
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token
from markdown_it.utils import EnvType, OptionsDict

ALLOWED_SPAN_CLASSES = frozenset({"red"})
ALERT_TYPES = ("NOTE", "WARNING", "CAUTION", "TIP", "IMPORTANT")
_PAGEBREAK_MARKER = "[!PAGEBREAK]"

_ATTR_CLASS_RE = re.compile(r"^\.([A-Za-z0-9_-]+)$")
_ALERT_MARKER_RE = re.compile(r"^\[!(" + "|".join(ALERT_TYPES) + r")\](?:[ \t]+(.*))?$")
_TASK_PREFIX_RE = re.compile(r"^\[([ xX])\][ \t]+(.*)$", re.DOTALL)
_MEMO_TEXTAREA_RE = re.compile(r"\[!TEXTAREA\](?:[ \t]*\{\.([1-9]|10)\})?")


@dataclass(frozen=True)
class ParsedMarkdown:
    """Result of converting runbook Markdown body into HTML."""

    html_body: str
    image_refs: list[str]
    task_count: int
    memo_input_count: int = 0
    memo_textarea_count: int = 0


def _pagebreak_block_rule(state: StateBlock, start_line: int, _end_line: int, silent: bool) -> bool:
    """Parse standalone `[!PAGEBREAK]` directive lines into block pagebreak tokens."""
    if state.is_code_block(start_line):
        return False

    pos = state.bMarks[start_line] + state.tShift[start_line]
    maximum = state.eMarks[start_line]
    if state.src[pos:maximum].rstrip(" \t") != _PAGEBREAK_MARKER:
        return False

    if silent:
        return True

    state.line = start_line + 1
    token = state.push("pagebreak", "div", 0)
    token.block = True
    token.map = [start_line, state.line]
    token.markup = _PAGEBREAK_MARKER
    return True


def _unwrap_blockquote_pagebreaks(state: StateCore) -> None:
    """Unwrap standalone `> [!PAGEBREAK]` blockquotes so no empty blockquote remains."""
    tokens = state.tokens
    idx = 0
    while idx + 2 < len(tokens):
        if (
            tokens[idx].type == "blockquote_open"
            and tokens[idx + 1].type == "pagebreak"
            and tokens[idx + 2].type == "blockquote_close"
        ):
            tokens[idx : idx + 3] = [tokens[idx + 1]]
            if idx > 0:
                idx -= 1
            continue
        idx += 1


def _find_matching_bracket(src: str, start: int, pos_max: int) -> int:
    """Find closing ']' for '[' at start, respecting escapes, code spans, and nesting."""
    depth = 1
    idx = start + 1
    while idx < pos_max:
        ch = src[idx]
        if ch == "\\":
            idx += 2
            continue
        if ch == "`":
            ticks = 1
            while idx + ticks < pos_max and src[idx + ticks] == "`":
                ticks += 1
            close_ticks = src.find("`" * ticks, idx + ticks, pos_max)
            if close_ticks != -1:
                idx = close_ticks + ticks
                continue
            idx += ticks
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return idx
        idx += 1
    return -1


def _bracketed_span_rule(state: StateInline, silent: bool) -> bool:
    """Parse Pandoc-style bracketed spans such as [text]{.red}."""
    pos = state.pos
    pos_max = state.posMax
    src = state.src

    if src[pos] != "[":
        return False

    close_bracket = _find_matching_bracket(src, pos, pos_max)
    if close_bracket == -1 or close_bracket + 1 >= pos_max:
        return False
    if src[close_bracket + 1] != "{":
        return False

    close_brace = src.find("}", close_bracket + 2, pos_max)
    if close_brace == -1:
        return False

    attr_raw = src[close_bracket + 2 : close_brace]
    if "\n" in attr_raw or "{" in attr_raw:
        return False

    attr_tokens = attr_raw.strip().split()
    if not attr_tokens:
        return False

    classes: list[str] = []
    for attr_token in attr_tokens:
        match = _ATTR_CLASS_RE.match(attr_token)
        if match is None:
            return False
        class_name = match.group(1)
        if class_name not in ALLOWED_SPAN_CLASSES:
            return False
        if class_name not in classes:
            classes.append(class_name)

    if not silent:
        open_tok = state.push("bracketed_span_open", "span", 1)
        open_tok.attrSet("class", " ".join(classes))

        inner_src = src[pos + 1 : close_bracket]
        nested_tokens: list[Token] = []
        nested_state = StateInline(inner_src, state.md, state.env, nested_tokens)
        state.md.inline.tokenize(nested_state)
        state.tokens.extend(nested_tokens)

        state.push("bracketed_span_close", "span", -1)

    state.pos = close_brace + 1
    return True


def _find_matching_close(
    tokens: list[Token], open_idx: int, open_type: str, close_type: str
) -> int:
    """Locate the matching closing token index for a block pair."""
    depth = 0
    for idx in range(open_idx, len(tokens)):
        if tokens[idx].type == open_type:
            depth += 1
        elif tokens[idx].type == close_type:
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _github_alerts_rule(state: StateCore) -> None:
    """Transform GitHub Alerts blockquotes (> [!NOTE], etc.) into callout tokens."""
    tokens = state.tokens
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok.type != "blockquote_open":
            idx += 1
            continue

        close_idx = _find_matching_close(tokens, idx, "blockquote_open", "blockquote_close")
        if close_idx == -1 or idx + 3 >= close_idx:
            idx += 1
            continue

        p_open = tokens[idx + 1]
        inline_tok = tokens[idx + 2]
        p_close = tokens[idx + 3]
        if (
            p_open.type != "paragraph_open"
            or inline_tok.type != "inline"
            or p_close.type != "paragraph_close"
            or not inline_tok.children
        ):
            idx += 1
            continue

        first_child = inline_tok.children[0]
        if first_child.type != "text":
            idx += 1
            continue

        match = _ALERT_MARKER_RE.match(first_child.content)
        if match is None:
            idx += 1
            continue

        alert_type = match.group(1)
        trailing = match.group(2)

        tok.type = "callout_open"
        tok.tag = "div"
        tok.meta = {**tok.meta, "alert_type": alert_type}

        close_tok = tokens[close_idx]
        close_tok.type = "callout_close"
        close_tok.tag = "div"

        if trailing:
            first_child.content = trailing
        elif len(inline_tok.children) > 1 and inline_tok.children[1].type == "softbreak":
            del inline_tok.children[0:2]
        elif len(inline_tok.children) == 1:
            del tokens[idx + 1 : idx + 4]
        else:
            del inline_tok.children[0]

        idx += 1


def _inline_task_list_rule(state: StateCore) -> None:
    """Convert '- [ ] text' list items into Plan B inline task rows."""
    tokens = state.tokens
    # Stack entries: [list_open_token, has_task_item, has_non_task_item]
    list_stack: list[list[object]] = []
    idx = 0

    while idx < len(tokens):
        tok = tokens[idx]
        if tok.type in ("bullet_list_open", "ordered_list_open"):
            list_stack.append([tok, False, False])
            idx += 1
            continue
        if tok.type in ("bullet_list_close", "ordered_list_close"):
            if list_stack:
                list_tok, has_task, has_non_task = list_stack.pop()
                if isinstance(list_tok, Token):
                    if has_task and not has_non_task:
                        list_tok.attrJoin("class", "task-list")
                    elif has_task and has_non_task:
                        list_tok.attrJoin("class", "mixed-task-list")
            idx += 1
            continue

        if tok.type == "list_item_open":
            is_task = False
            if (
                idx + 3 < len(tokens)
                and tokens[idx + 1].type == "paragraph_open"
                and tokens[idx + 2].type == "inline"
                and tokens[idx + 3].type == "paragraph_close"
            ):
                inline_tok = tokens[idx + 2]
                if inline_tok.children and inline_tok.children[0].type == "text":
                    match = _TASK_PREFIX_RE.match(inline_tok.children[0].content)
                    if match is not None:
                        is_task = True
                        mark, remainder = match.groups()
                        if remainder:
                            inline_tok.children[0].content = remainder
                        else:
                            del inline_tok.children[0]

                        task_num = int(state.env.get("task_count", 0)) + 1
                        state.env["task_count"] = task_num

                        tok.attrJoin("class", "task-item")

                        p_open = tokens[idx + 1]
                        p_open.type = "task_row_open"
                        p_open.tag = "div"
                        p_open.hidden = False
                        p_open.meta = {
                            **p_open.meta,
                            "task_num": task_num,
                            "checked": mark.lower() == "x",
                        }

                        p_close = tokens[idx + 3]
                        p_close.type = "task_row_close"
                        p_close.tag = "div"
                        p_close.hidden = False

            if list_stack:
                if is_task:
                    list_stack[-1][1] = True
                else:
                    list_stack[-1][2] = True

        idx += 1


def _render_callout_open(
    _renderer: object,
    tokens: Sequence[Token],
    idx: int,
    options: OptionsDict,
    env: EnvType,
) -> str:
    alert_type = str(tokens[idx].meta["alert_type"])
    kind = escapeHtml(alert_type.lower())
    title = escapeHtml(alert_type.upper())
    return (
        f'<div class="callout callout-{kind}">'
        f'<div class="callout-title">{title}</div>'
        '<div class="callout-body">\n'
    )


def _render_callout_close(
    _renderer: object,
    tokens: Sequence[Token],
    idx: int,
    options: OptionsDict,
    env: EnvType,
) -> str:
    return "</div></div>\n"


def _render_task_row_open(
    _renderer: object,
    tokens: Sequence[Token],
    idx: int,
    options: OptionsDict,
    env: EnvType,
) -> str:
    meta = tokens[idx].meta
    task_num = int(meta["task_num"])
    checked_attr = " checked" if meta.get("checked") else ""
    return (
        '<div class="task-row">'
        f'<input type="checkbox" class="task-checkbox" '
        f'name="chk_{task_num}" id="chk_{task_num}"{checked_attr}>'
        f'<input type="text" class="task-time" '
        f'name="time_{task_num}" id="time_{task_num}" value="" maxlength="5">'
        '<span class="task-text">'
    )


def _render_task_row_close(
    _renderer: object,
    tokens: Sequence[Token],
    idx: int,
    options: OptionsDict,
    env: EnvType,
) -> str:
    return "</span></div>\n"


def _memo_field_inline_rule(state: StateInline, silent: bool) -> bool:
    """Parse inline [!INPUT] and [!TEXTAREA] {.N} directives into memo form tokens."""
    pos = state.pos
    pos_max = state.posMax
    src = state.src

    if src[pos : pos + 2] != "[!":
        return False

    if src.startswith("[!INPUT]", pos) and pos + 8 <= pos_max:
        if not silent:
            field_num = int(state.env.get("memo_input_count", 0)) + 1
            state.env["memo_input_count"] = field_num
            tok = state.push("memo_input", "input", 0)
            tok.meta = {"field_num": field_num}
        state.pos = pos + 8
        return True

    ta_match = _MEMO_TEXTAREA_RE.match(src, pos, pos_max)
    if ta_match is not None:
        rows = int(ta_match.group(1)) if ta_match.group(1) is not None else 2
        if not silent:
            field_num = int(state.env.get("memo_textarea_count", 0)) + 1
            state.env["memo_textarea_count"] = field_num
            tok = state.push("memo_textarea", "textarea", 0)
            tok.meta = {"field_num": field_num, "rows": rows}
        state.pos = ta_match.end()
        return True

    return False


def _render_pagebreak(
    _renderer: object,
    _tokens: Sequence[Token],
    _idx: int,
    _options: OptionsDict,
    _env: EnvType,
) -> str:
    return '<div class="page-break" aria-hidden="true"></div>\n'


def _render_memo_input(
    _renderer: object,
    tokens: Sequence[Token],
    idx: int,
    _options: OptionsDict,
    _env: EnvType,
) -> str:
    field_num = int(tokens[idx].meta["field_num"])
    return (
        f'<input type="text" class="memo-input" '
        f'name="memo_input_{field_num}" id="memo_input_{field_num}" value="">'
    )


def _render_memo_textarea(
    _renderer: object,
    tokens: Sequence[Token],
    idx: int,
    _options: OptionsDict,
    _env: EnvType,
) -> str:
    meta = tokens[idx].meta
    field_num = int(meta["field_num"])
    rows = int(meta["rows"])
    return (
        f'<textarea class="memo-textarea memo-textarea-rows-{rows}" '
        f'name="memo_textarea_{field_num}" id="memo_textarea_{field_num}" '
        f'rows="{rows}"></textarea>'
    )


def _collect_image_refs(tokens: Sequence[Token]) -> list[str]:
    """Collect all image src references across block and nested inline tokens."""
    refs: list[str] = []
    for tok in tokens:
        if tok.type == "image":
            src = tok.attrGet("src")
            refs.append("" if src is None else str(src))
        if tok.children:
            refs.extend(_collect_image_refs(tok.children))
    return refs


def create_markdown_parser() -> MarkdownIt:
    """Create the configured MarkdownIt instance for runbook parsing."""
    md = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])
    md.block.ruler.before(
        "lheading",
        "pagebreak",
        _pagebreak_block_rule,
        {"alt": ["paragraph", "reference", "blockquote", "list"]},
    )
    md.inline.ruler.before("link", "bracketed_span", _bracketed_span_rule)
    md.inline.ruler.before("bracketed_span", "memo_field", _memo_field_inline_rule)
    md.core.ruler.after("inline", "github_alerts", _github_alerts_rule)
    md.core.ruler.before(
        "github_alerts",
        "unwrap_blockquote_pagebreaks",
        _unwrap_blockquote_pagebreaks,
    )
    md.core.ruler.after("github_alerts", "inline_task_list", _inline_task_list_rule)

    md.add_render_rule("callout_open", _render_callout_open)
    md.add_render_rule("callout_close", _render_callout_close)
    md.add_render_rule("task_row_open", _render_task_row_open)
    md.add_render_rule("task_row_close", _render_task_row_close)
    md.add_render_rule("pagebreak", _render_pagebreak)
    md.add_render_rule("memo_input", _render_memo_input)
    md.add_render_rule("memo_textarea", _render_memo_textarea)
    return md


def parse_markdown(body_markdown: str) -> ParsedMarkdown:
    """Parse Markdown body into HTML, extracted image references, and field counts."""
    md = create_markdown_parser()
    env: dict[str, object] = {
        "task_count": 0,
        "memo_input_count": 0,
        "memo_textarea_count": 0,
    }
    tokens = md.parse(body_markdown, env)
    html_body = md.renderer.render(tokens, md.options, env)
    image_refs = _collect_image_refs(tokens)
    raw_task_count = env.get("task_count", 0)
    task_count = raw_task_count if isinstance(raw_task_count, int) else 0
    raw_memo_inputs = env.get("memo_input_count", 0)
    memo_input_count = raw_memo_inputs if isinstance(raw_memo_inputs, int) else 0
    raw_memo_textareas = env.get("memo_textarea_count", 0)
    memo_textarea_count = raw_memo_textareas if isinstance(raw_memo_textareas, int) else 0
    return ParsedMarkdown(
        html_body=html_body,
        image_refs=image_refs,
        task_count=task_count,
        memo_input_count=memo_input_count,
        memo_textarea_count=memo_textarea_count,
    )
