"""Tests for Markdown auto-linter, Box restoration, /api/lint, and [!INPUT]/[!TEXTAREA]."""

import io
import re
from pathlib import Path

import pikepdf
import pytest
from fastapi.testclient import TestClient

import markdown2pdf.main as main_module
from markdown2pdf.converter import convert_runbook_dir
from markdown2pdf.errors import ValidationError
from markdown2pdf.linter import lint_markdown
from markdown2pdf.main import app
from markdown2pdf.markdown_parser import parse_markdown
from markdown2pdf.pdf_postprocess import _FF_MULTILINE, _FF_READONLY, _resolve_field_name

_VALID_FRONTMATTER = """---
doc_id: "OPS-LINT-001"
title: "Box復元およびメモ欄テスト"
version: "1.0"
confidentiality: "社内限定 Confidential"
author: "山田太郎"
reviewer: "鈴木花子"
revised_at: "2026-12-09"
---
"""


def test_linter_box_restoration_and_formatting_idempotency() -> None:
    """Restore Box-mangled syntax and normalize Markdown without touching protected code."""
    raw_md = (
        "\ufeff"
        + _VALID_FRONTMATTER.replace("\n", "\r\n")
        + "\r\n\r\n"
        + "#見出しスペース欠けテスト   \r\n"
        + "> \\[!NOTE\\] textA textB\r\n"
        + "> \\[!CAUTION\\] \\[本番環境では絶対に実行しないこと\\]{.red}\r\n"
        + "\r\n\r\n"
        + "* `ls -la`\r\n"
        + "    - [　] 全角スペースのチェックボックスと4スペースインデント\r\n"
        + "    -[ ] スペース欠けチェックボックス\r\n"
        + "      - [X] 大文字チェックボックス\r\n"
        + "\r\n"
        + "メモ入力：\r\n"
        + "\\[!INPUT\\]\r\n"
        + "\r\n"
        + "複数行メモ（スペース無し指定の正規化）：\r\n"
        + "\\[!TEXTAREA\\]\\{.3\\}\r\n"
        + "\r\n"
        + "```text\r\n"
        + "# コードブロック内のエスケープや空行は触らないこと\r\n"
        + "\\[!PAGEBREAK\\]\r\n"
        + "    4スペースのインデント維持\r\n"
        + "\r\n\r\n"
        + "```\r\n"
        + "\\[!PAGEBREAK\\]\r\n"
        + "## 2ページ目\r\n"
        + "\r\n"
        + "インラインコード `\\[!PAGEBREAK\\]` と `\\[赤字\\]{.red}` はそのまま。\r\n"
        + "\\[`uname -n`\\]{.red} も復元されること。\r\n"
    )

    first = lint_markdown(raw_md, validate_frontmatter=True)
    assert first.valid is True
    assert first.errors == []
    assert first.formatted_markdown is not None

    out = first.formatted_markdown
    assert "\ufeff" not in out
    assert "\r" not in out
    assert out.endswith("\n") and not out.endswith("\n\n")

    # Box restoration & adjacent alerts separation
    assert "# 見出しスペース欠けテスト" in out
    assert (
        "> [!NOTE]\n> textA textB\n\n> [!CAUTION]\n> [本番環境では絶対に実行しないこと]{.red}"
    ) in out
    assert "\n[!INPUT]\n" in out
    assert "\n[!TEXTAREA] {.3}\n" in out
    assert "\n[!PAGEBREAK]\n" in out
    assert "[`uname -n`]{.red} も復元されること。" in out

    # Both adjacent callouts render as separate callout blocks
    parsed_out = parse_markdown(out)
    assert '<div class="callout callout-note">' in parsed_out.html_body
    assert '<div class="callout callout-caution">' in parsed_out.html_body

    # List & checkbox normalization
    assert "- `ls -la`\n" in out
    assert "  - [ ] 全角スペースのチェックボックスと4スペースインデント\n" in out
    assert "  - [ ] スペース欠けチェックボックス\n" in out
    assert "    - [x] 大文字チェックボックス\n" in out

    # Protected code blocks and inline code spans remain untouched
    assert (
        "```text\n"
        "# コードブロック内のエスケープや空行は触らないこと\n"
        "\\[!PAGEBREAK\\]\n"
        "    4スペースのインデント維持\n\n\n"
        "```"
    ) in out
    assert "インラインコード `\\[!PAGEBREAK\\]` と `\\[赤字\\]{.red}` はそのまま。" in out

    fix_rules = {fix.rule for fix in first.fixes}
    assert {
        "line_endings",
        "box_unescape_pagebreak",
        "box_restore_alert",
        "box_unescape_red",
        "box_unescape_input",
        "box_unescape_textarea",
        "trailing_whitespace",
        "heading_spacing",
        "list_marker",
        "list_indent",
        "checkbox_normalize",
        "textarea_spacing",
        "blank_lines",
    }.issubset(fix_rules)

    # Idempotency: second run produces zero changes and zero fixes
    second = lint_markdown(out, validate_frontmatter=True)
    assert second.valid is True
    assert second.formatted_markdown == out
    assert second.fixes == []


@pytest.mark.parametrize(
    "bad_directive",
    [
        "[!TEXTAREA] {.abc}",
        "[!TEXTAREA] {.３}",
        "[!TEXTAREA] {.0}",
        "[!TEXTAREA] {.11}",
        "[!TEXTAREA] {.3.5}",
        "[!TEXTAREA] {.}",
        "[!TEXTAREA] {}",
        "[!TEXTAREA] {3}",
        "[!TEXTAREA] {.03}",
        "[!TEXTAREA] {.3",
        "\\[!TEXTAREA\\] \\{.12\\}",
    ],
)
def test_linter_reports_exact_original_line_number_for_invalid_textarea(
    bad_directive: str,
) -> None:
    """Report 1-based original line number BEFORE Box alert splitting or blank-line shifts."""
    # Frontmatter has 9 lines (1..9). Put Box-collapsed alerts and extra blank lines before error.
    src = (
        _VALID_FRONTMATTER
        + "\n\n\n"  # lines 10, 11, 12
        + "> \\[!NOTE\\] collapsed line that expands on restore\n"  # line 13
        + "```markdown\n"  # line 14
        + "[!TEXTAREA] {.999}\n"  # line 15 (protected code block - must NOT error!)
        + "```\n"  # line 16
        + "インライン `[!TEXTAREA] {.bad}` は無視。\n"  # line 17 (inline code - must NOT error!)
        + f"メモ: {bad_directive}\n"  # line 18 <- exact target line
    )

    result = lint_markdown(src, validate_frontmatter=True)
    assert result.valid is False
    assert result.formatted_markdown is None
    assert len(result.errors) == 1
    assert result.errors[0].rule == "textarea_rows_invalid"
    assert result.errors[0].line == 18
    assert "18行目:" in result.errors[0].message


def test_memo_fields_html_and_code_guards() -> None:
    """Parse [!INPUT], [!TEXTAREA], and [!TEXTAREA] {.N} in standalone and table contexts."""
    src = """単独入力：
[!INPUT]

既定テキストエリア：
[!TEXTAREA]

3行指定：
[!TEXTAREA] {.3}

10行指定：
[!TEXTAREA]{.10}

| No | 項目 | メモ |
|---|---|---|
| 1 | 入力 | [!INPUT] |
| 2 | 複数行 | [!TEXTAREA] {.4} |

コード内 `[!INPUT]` と `[!TEXTAREA] {.3}` は変換しないこと。

```markdown
[!INPUT]
[!TEXTAREA] {.5}
```

    [!INPUT]
    [!TEXTAREA] {.2}
"""
    parsed = parse_markdown(src)
    assert parsed.memo_input_count == 2
    assert parsed.memo_textarea_count == 4

    html_out = parsed.html_body
    assert 'name="memo_input_1" id="memo_input_1" value=""' in html_out
    assert 'name="memo_input_2" id="memo_input_2" value=""' in html_out
    assert 'class="memo-textarea memo-textarea-rows-2" name="memo_textarea_1"' in html_out
    assert 'rows="2"></textarea>' in html_out
    assert 'class="memo-textarea memo-textarea-rows-3" name="memo_textarea_2"' in html_out
    assert 'rows="3"></textarea>' in html_out
    assert 'class="memo-textarea memo-textarea-rows-10" name="memo_textarea_3"' in html_out
    assert 'rows="10"></textarea>' in html_out
    assert 'class="memo-textarea memo-textarea-rows-4" name="memo_textarea_4"' in html_out
    assert 'rows="4"></textarea>' in html_out

    assert "<code>[!INPUT]</code>" in html_out
    assert "<code>[!TEXTAREA] {.3}</code>" in html_out
    assert '<pre><code class="language-markdown">[!INPUT]\n[!TEXTAREA] {.5}' in html_out


def _extract_page_text(page: pikepdf.Page) -> str:
    """Decode drawn Unicode text on a PDF page via Font /ToUnicode CMaps."""
    cmaps: dict[str, dict[int, str]] = {}
    for key, font_obj in page.Resources.get("/Font", {}).items():
        cmap: dict[int, str] = {}
        tu = font_obj.get("/ToUnicode")
        if tu is not None:
            tu_text = tu.read_bytes().decode("latin1", errors="ignore")
            for m in re.finditer(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", tu_text):
                cid = int(m.group(1), 16)
                cmap[cid] = bytes.fromhex(m.group(2)).decode("utf-16-be", errors="replace")
        cmaps[str(key)] = cmap

    chunks: list[str] = []
    cur_font = ""
    for operands, op in pikepdf.parse_content_stream(page):
        if str(op) == "Tf":
            cur_font = str(operands[0])
        elif str(op) in ("Tj", "TJ"):
            cmap = cmaps.get(cur_font, {})
            items = operands if str(op) == "Tj" else operands[0]
            pieces = [
                cmap.get(int.from_bytes(bytes(item)[i : i + 2], "big"), "")
                for item in items
                if isinstance(item, pikepdf.String)
                for i in range(0, len(bytes(item)), 2)
            ]
            if any(pieces):
                chunks.append("".join(pieces))
    return "\n".join(chunks)


def test_memo_fields_end_to_end_pdf_acroform_and_box_recovery(tmp_path: Path) -> None:
    """Verify Box-mangled Markdown with [!INPUT]/[!TEXTAREA] produces valid Japanese AcroForms."""
    rb_dir = tmp_path / "memo_rb"
    rb_dir.mkdir()
    md_text = (
        _VALID_FRONTMATTER
        + "\n"
        + "> \\[!NOTE\\] textA textB\n\n"
        + "> \\[!CAUTION\\] \\[本番環境禁止\\]{.red}\n\n"
        + "# 手順\n\n"
        + "* `id`\r\n"
        + "    - [　] 確認結果\n\n"
        + "ホスト名メモ：\n"
        + "\\[!INPUT\\]\n\n"
        + "既定2行メモ：\n"
        + "\\[!TEXTAREA\\]\n\n"
        + "詳細5行メモ：\n"
        + "\\[!TEXTAREA\\]{.5}\n\n"
        + "| 項目 | メモ |\n"
        + "|---|---|\n"
        + "| A | [!INPUT] |\n"
        + "| B | [!TEXTAREA] {.3} |\n\n"
        + "BEFORE_PB_MARKER\n\n"
        + "\\[!PAGEBREAK\\]\n\n"
        + "## 改ページ後セクション\n\n"
        + "AFTER_PB_MARKER\n"
    )
    (rb_dir / "box_runbook.md").write_text(md_text, encoding="utf-8")

    result = convert_runbook_dir(rb_dir, owner_password="memo-owner-secret")
    assert result.task_count == 1
    assert result.memo_input_count == 2
    assert result.memo_textarea_count == 3
    assert result.lint_fix_count > 0
    assert result.pdf_bytes.startswith(b"%PDF-")

    with pikepdf.open(io.BytesIO(result.pdf_bytes), password="") as pdf:
        assert len(pdf.pages) >= 2
        last_page_text = _extract_page_text(pdf.pages[-1])
        earlier_text = "\n".join(_extract_page_text(p) for p in pdf.pages[:-1])
        assert "AFTER_PB_MARKER" in last_page_text
        assert "BEFORE_PB_MARKER" not in last_page_text
        assert "BEFORE_PB_MARKER" in earlier_text
        assert "textA textB" in earlier_text
        assert "本番環境禁止" in earlier_text

        # Ensure unused page fonts stay pruned
        page_fonts: set[str] = set()
        widgets: dict[str, pikepdf.Dictionary] = {}
        for page in pdf.pages:
            for font_obj in page.Resources.get("/Font", {}).values():
                if "/BaseFont" in font_obj:
                    page_fonts.add(str(font_obj["/BaseFont"]))
            for annot in page.get("/Annots", []):
                if annot.get("/Subtype") == pikepdf.Name("/Widget"):
                    name = _resolve_field_name(annot)
                    if name is not None:
                        widgets[name] = annot

        assert not any("DejaVu-Sans" in bf or "Liberation" in bf for bf in page_fonts)

        acro = pdf.Root["/AcroForm"]
        assert bool(acro.get("/NeedAppearances")) is True
        assert "/JaGothic" in acro["/DR"]["/Font"]

        # Verify standalone [!INPUT] spans full body width (> 400pt on A4) and uses /JaGothic
        in1 = widgets["memo_input_1"]
        x1, y1, x2, y2 = [float(v) for v in in1["/Rect"]]
        assert (x2 - x1) > 400.0
        assert y2 > y1
        assert str(in1["/DA"]) == "/JaGothic 9.5 Tf 0 g"
        assert int(in1["/Q"]) == 0
        assert "/MaxLen" not in in1
        ff_in1 = int(in1.get("/Ff", 0))
        assert (ff_in1 & _FF_READONLY) == 0
        assert (ff_in1 & _FF_MULTILINE) == 0

        # Verify table-embedded [!INPUT]
        in2 = widgets["memo_input_2"]
        assert str(in2["/DA"]) == "/JaGothic 9.5 Tf 0 g"
        assert (int(in2.get("/Ff", 0)) & _FF_MULTILINE) == 0

        # Verify [!TEXTAREA] defaults (2 rows) vs {.5} (5 rows) vs table {.3} (3 rows)
        ta1 = widgets["memo_textarea_1"]
        ta2 = widgets["memo_textarea_2"]
        ta3 = widgets["memo_textarea_3"]
        for ta in (ta1, ta2, ta3):
            assert str(ta["/DA"]) == "/JaGothic 9.5 Tf 0 g"
            assert int(ta["/Q"]) == 0
            assert "/MaxLen" not in ta
            ff = int(ta.get("/Ff", 0))
            assert (ff & _FF_READONLY) == 0
            assert (ff & _FF_MULTILINE) == _FF_MULTILINE

        h_2rows = float(ta1["/Rect"][3]) - float(ta1["/Rect"][1])
        h_5rows = float(ta2["/Rect"][3]) - float(ta2["/Rect"][1])
        h_3rows = float(ta3["/Rect"][3]) - float(ta3["/Rect"][1])
        assert h_5rows > h_3rows > h_2rows > 18.0


def test_convert_rejects_invalid_textarea_with_line_number(tmp_path: Path) -> None:
    """convert_runbook_dir raises 422 ValidationError with exact original line number."""
    rb_dir = tmp_path / "bad_ta"
    rb_dir.mkdir()
    md = _VALID_FRONTMATTER + "\n# 手順\n\n[!TEXTAREA] {.abc}\n"
    (rb_dir / "bad.md").write_text(md, encoding="utf-8")

    with pytest.raises(ValidationError) as exc_info:
        convert_runbook_dir(rb_dir)
    assert exc_info.value.status_code == 422
    assert any("13行目:" in d for d in exc_info.value.details)
    assert exc_info.value.line_errors[0]["line"] == 13
    assert exc_info.value.line_errors[0]["rule"] == "textarea_rows_invalid"


def test_api_lint_and_convert_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify POST /api/lint success, validation errors, security guards, and /api/convert."""
    client = TestClient(app)

    # 1. Empty request -> 400
    resp_empty = client.post("/api/lint")
    assert resp_empty.status_code == 400
    assert resp_empty.headers["cache-control"] == "no-store"

    # 2. Valid Box-mangled file upload -> 200 with formatted_markdown & sanitized filename
    mangled = (
        _VALID_FRONTMATTER
        + "\n> \\[!NOTE\\] line1 line2\n\n* item\n    - [　] task\n\n\\[!INPUT\\]\n"
    )
    resp_ok = client.post(
        "/api/lint",
        files={"file": ("folder/手順書A.md", mangled.encode("utf-8"), "text/markdown")},
    )
    assert resp_ok.status_code == 200
    assert resp_ok.headers["cache-control"] == "no-store"
    payload = resp_ok.json()
    assert payload["valid"] is True
    assert payload["filename"] == "手順書A.md"
    assert payload["errors"] == []
    assert "> [!NOTE]\n> line1 line2" in payload["formatted_markdown"]
    assert "- item\n  - [ ] task" in payload["formatted_markdown"]
    assert "\n[!INPUT]\n" in payload["formatted_markdown"]
    assert len(payload["fixes"]) >= 3

    # 3. Invalid [!TEXTAREA] via /api/lint -> 422 with line-numbered errors
    bad_md = _VALID_FRONTMATTER + "\n> \\[!NOTE\\] collapsed\n\n[!TEXTAREA] {.11}\n"
    resp_bad_ta = client.post(
        "/api/lint",
        files={"file": ("bad.md", bad_md.encode("utf-8"), "text/markdown")},
    )
    assert resp_bad_ta.status_code == 422
    bad_payload = resp_bad_ta.json()
    assert bad_payload["valid"] is False
    assert bad_payload["formatted_markdown"] is None
    assert bad_payload["errors"][0]["line"] == 13
    assert bad_payload["errors"][0]["rule"] == "textarea_rows_invalid"
    assert "13行目:" in bad_payload["details"][0]

    # 4. Missing Frontmatter via /api/lint -> 422
    resp_no_fm = client.post("/api/lint", data={"content": "# body only\n", "filename": "x.md"})
    assert resp_no_fm.status_code == 422
    assert resp_no_fm.json()["valid"] is False

    # 5. Shift_JIS file via /api/lint -> 422
    resp_sjis = client.post(
        "/api/lint",
        files={"file": ("sjis.md", "---\ntitle: 手順書\n---\n".encode("cp932"), "text/markdown")},
    )
    assert resp_sjis.status_code == 422
    assert "UTF-8" in resp_sjis.json()["error"]

    # 6. /api/convert with invalid [!TEXTAREA] -> 422 with line-numbered errors
    resp_conv_bad = client.post(
        "/api/convert",
        files=[("files", ("runbook.md", bad_md.encode("utf-8"), "text/markdown"))],
        data={"paths": ["runbook.md"]},
    )
    assert resp_conv_bad.status_code == 422
    conv_bad_payload = resp_conv_bad.json()
    assert conv_bad_payload["errors"][0]["line"] == 13

    # 7. /api/convert with valid Box-mangled file -> 200 PDF
    resp_conv_ok = client.post(
        "/api/convert",
        files=[("files", ("runbook.md", mangled.encode("utf-8"), "text/markdown"))],
        data={"paths": ["runbook.md"]},
    )
    assert resp_conv_ok.status_code == 200
    assert resp_conv_ok.content.startswith(b"%PDF-")

    # 8. Oversized file to /api/lint -> 400
    monkeypatch.setattr(main_module, "MAX_SINGLE_FILE_BYTES", 32)
    resp_too_big = client.post(
        "/api/lint",
        files={"file": ("big.md", b"A" * 100, "text/markdown")},
    )
    assert resp_too_big.status_code == 400
