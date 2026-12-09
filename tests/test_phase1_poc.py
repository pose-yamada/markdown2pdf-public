"""Comprehensive tests for Phase 1 PoC Markdown -> FIX PDF converter."""

import io
import re
from pathlib import Path

import pikepdf
import pytest
from PIL import Image
from weasyprint.urls import FatalURLFetchingError

from markdown2pdf.cli import main as cli_main
from markdown2pdf.converter import convert_runbook_dir
from markdown2pdf.errors import ValidationError
from markdown2pdf.frontmatter import (
    RunbookMetadata,
    build_content_disposition,
    build_pdf_filename,
    parse_frontmatter,
)
from markdown2pdf.markdown_parser import parse_markdown
from markdown2pdf.pdf_postprocess import _resolve_field_name
from markdown2pdf.renderer import OfflineImageURLFetcher
from markdown2pdf.validator import validate_image_references, validate_runbook_dir

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POC_DIR = PROJECT_ROOT / "samples" / "poc"


def _sample_frontmatter_md(**overrides: object) -> str:
    data: dict[str, object] = {
        "doc_id": '"OPS-SV-001"',
        "title": '"本番サーバー正常性確認手順書"',
        "version": '"1.0"',
        "confidentiality": '"〇〇株式会社 Confidential Only"',
        "author": '"山田太郎"',
        "reviewer": '"鈴木花子"',
        "revised_at": '"2026-12-05"',
    }
    data.update(overrides)
    lines = ["---"]
    for key, val in data.items():
        if val is not None:
            lines.append(f"{key}: {val}")
    lines.extend(["---", "", "# 手順", ""])
    return "\n".join(lines)


def test_frontmatter_valid_with_optional_fields() -> None:
    """Parse all 7 required and 4 optional Frontmatter fields."""
    md = """---
doc_id: "OPS-SV-001"
title: "本番サーバー正常性確認手順書"
version: "1.0"
confidentiality: "〇〇株式会社 Confidential Only"
author: "山田太郎"
reviewer: "鈴木花子"
revised_at: 2026-12-05
environment: "本番"
system: "基幹APIサーバー"
change_ticket: "CHG-2026-0123"
downtime: "なし"
---

本文
"""
    meta, body = parse_frontmatter(md)
    assert meta.doc_id == "OPS-SV-001"
    assert meta.title == "本番サーバー正常性確認手順書"
    assert meta.version == "1.0"
    assert meta.revised_at == "2026-12-05"
    assert meta.environment == "本番"
    assert meta.system == "基幹APIサーバー"
    assert meta.change_ticket == "CHG-2026-0123"
    assert meta.downtime == "なし"
    assert body.strip() == "本文"


def test_frontmatter_numeric_version_and_bool_rejection() -> None:
    """Coerce numeric version safely while rejecting YAML booleans."""
    meta, _ = parse_frontmatter(_sample_frontmatter_md(version="1.2", revised_at="2026-12-05"))
    assert meta.version == "1.2"

    meta_int, _ = parse_frontmatter(_sample_frontmatter_md(version="2"))
    assert meta_int.version == "2"

    with pytest.raises(ValidationError) as exc_info:
        parse_frontmatter(_sample_frontmatter_md(version="true", author="false"))
    assert any("version" in d for d in exc_info.value.details)
    assert any("author" in d for d in exc_info.value.details)


def test_frontmatter_missing_and_invalid_cases() -> None:
    """Reject missing frontmatter or missing required fields with clear details."""
    with pytest.raises(ValidationError):
        parse_frontmatter("# 見出しのみ\n")

    incomplete = _sample_frontmatter_md(reviewer=None, doc_id='""')
    with pytest.raises(ValidationError) as exc_info:
        parse_frontmatter(incomplete)
    joined = "\n".join(exc_info.value.details)
    assert "reviewer" in joined
    assert "doc_id" in joined


def test_filename_sanitization_and_content_disposition() -> None:
    """Verify Windows filename sanitization and RFC 5987 Content-Disposition."""
    meta = RunbookMetadata(
        doc_id="OPS/SV:001",
        title='本番*確認?"<手順書>| .. ',
        version="1.0..",
        confidentiality="Internal",
        author="山田",
        reviewer="鈴木",
        revised_at="2026-12-05",
    )
    filename = build_pdf_filename(meta)
    assert filename == "【OPS_SV_001】本番_確認___手順書__ .. _1.0.pdf"
    for forbidden in '\\/:*?"<>|':
        assert forbidden not in filename

    header = build_content_disposition("【OPS-SV-001】本番サーバー正常性確認手順書_1.0.pdf")
    assert header.startswith("attachment; filename=\"runbook.pdf\"; filename*=UTF-8''")
    assert "%E3%80%90OPS-SV-001%E3%80%91" in header


def test_markdown_nested_task_list_structure() -> None:
    """Ensure nested <ul> remains outside .task-row and no placeholder is emitted."""
    src = """- `uname -n`
  - [ ] 親タスク
    - [x] 子タスク
"""
    parsed = parse_markdown(src)
    assert parsed.task_count == 2
    assert 'name="chk_1"' in parsed.html_body
    assert 'name="time_1"' in parsed.html_body
    assert 'name="chk_2"' in parsed.html_body
    assert 'name="time_2"' in parsed.html_body
    assert 'name="chk_2" id="chk_2" checked' in parsed.html_body
    assert 'value="" maxlength="5"' in parsed.html_body
    assert "placeholder=" not in parsed.html_body

    # Nested <ul class="task-list"> must appear after parent .task-row's closing </div>
    parent_row_end = parsed.html_body.index("親タスク</span></div>")
    nested_ul_start = parsed.html_body.index('<ul class="task-list">', parent_row_end)
    assert nested_ul_start > parent_row_end


def test_markdown_alerts_spans_tables_and_html_escape() -> None:
    """Verify GitHub Alerts, bracketed spans whitelist, tables, and raw HTML escaping."""
    src = """
> [!NOTE]
> 補足事項

> [!WARNING]
> 注意事項

> [!CAUTION]
> [本番環境では再起動しないこと]{.red}。

> [!TIP]
> ヒント

> [!IMPORTANT]
> 重要

[許可赤字]{.red} [禁止クラス]{.evil} [通常リンク](https://example.com)

| 項目 | 値 |
|---|---|
| A | 1 |

<script>alert("xss")</script>
"""
    parsed = parse_markdown(src)
    html_out = parsed.html_body
    assert '<div class="callout callout-note">' in html_out
    assert '<div class="callout callout-warning">' in html_out
    assert '<div class="callout callout-caution">' in html_out
    assert '<div class="callout callout-tip">' in html_out
    assert '<div class="callout callout-important">' in html_out
    assert '<span class="red">本番環境では再起動しないこと</span>' in html_out
    assert '<span class="red">許可赤字</span>' in html_out
    assert "[禁止クラス]{.evil}" in html_out
    assert '<a href="https://example.com">通常リンク</a>' in html_out
    assert "<table>" in html_out
    assert "<script>" not in html_out
    assert "&lt;script&gt;" in html_out


def test_directory_and_image_validation(tmp_path: Path) -> None:
    """Reject 0/2+ .md files, missing images, external URLs, traversal, and symlink escapes."""
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(ValidationError):
        validate_runbook_dir(empty_dir)

    multi_dir = tmp_path / "multi"
    multi_dir.mkdir()
    (multi_dir / "a.md").write_text("# a", encoding="utf-8")
    (multi_dir / "b.md").write_text("# b", encoding="utf-8")
    with pytest.raises(ValidationError):
        validate_runbook_dir(multi_dir)

    rb = tmp_path / "rb"
    (rb / "image").mkdir(parents=True)
    Image.new("RGB", (8, 8), "red").save(rb / "image" / "ok.png", format="PNG")
    outside = tmp_path / "secret.png"
    Image.new("RGB", (8, 8), "blue").save(outside, format="PNG")
    (rb / "image" / "escape.png").symlink_to(outside)

    assert validate_image_references(rb, ["image/ok.png"]) == (rb / "image").resolve()

    bad_refs = [
        "image/missing.jpg",
        "https://example.com/a.png",
        "data:image/png;base64,AAAA",
        "../secret.png",
        "/etc/passwd",
        "image/.hidden.jpg",
        "image\\ok.png",
        "image/escape.png",
    ]
    with pytest.raises(ValidationError) as exc_info:
        validate_image_references(rb, bad_refs)
    details_text = "\n".join(exc_info.value.details)
    assert "image/missing.jpg" in details_text
    assert "https://example.com/a.png" in details_text
    assert "data:image/png;base64,AAAA" in details_text
    assert "../secret.png" in details_text
    assert "/etc/passwd" in details_text
    assert "image/.hidden.jpg" in details_text
    assert "image/escape.png" in details_text


def test_offline_url_fetcher_blocks_external_and_outside_files(tmp_path: Path) -> None:
    """Ensure OfflineImageURLFetcher allows image/ files and blocks everything else."""
    image_dir = tmp_path / "image"
    image_dir.mkdir()
    allowed_file = image_dir / "diag.jpg"
    allowed_file.write_bytes(b"jpeg-bytes")
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret", encoding="utf-8")

    fetcher = OfflineImageURLFetcher(image_dir)
    resp = fetcher.fetch(allowed_file.as_uri())
    try:
        assert resp.read() == b"jpeg-bytes"
    finally:
        resp.close()

    for blocked in (
        "http://example.com/x.jpg",
        "https://example.com/x.jpg",
        "data:text/plain,hello",
        outside_file.as_uri(),
    ):
        with pytest.raises(FatalURLFetchingError):
            fetcher.fetch(blocked)


def test_poc_end_to_end_pdf_generation() -> None:
    """Convert samples/poc and inspect PDF size, permissions, fonts, AcroForm, and JS."""
    result = convert_runbook_dir(POC_DIR, owner_password="poc-owner-secret")

    assert result.filename == "【OPS-SV-001】本番サーバー正常性確認手順書_1.0.pdf"
    assert result.task_count == 4
    assert result.image_count == 1
    assert result.pdf_bytes.startswith(b"%PDF-")
    assert len(result.pdf_bytes) < 2_000_000

    # Opens without user password
    with pikepdf.open(io.BytesIO(result.pdf_bytes), password="") as pdf:
        assert pdf.is_encrypted
        allow = pdf.allow
        assert allow.extract is True
        assert allow.print_highres is True
        assert allow.print_lowres is True
        assert allow.modify_form is True
        assert allow.modify_other is False
        assert allow.modify_assembly is False
        assert allow.modify_annotation is False
        assert allow.accessibility is True

        acro = pdf.Root["/AcroForm"]
        assert bool(acro.get("/NeedAppearances")) is True

        dr_fonts = acro["/DR"]["/Font"]
        assert "/Helv" in dr_fonts
        helv = dr_fonts["/Helv"]
        assert helv.get("/Subtype") == pikepdf.Name("/Type1")
        assert helv.get("/BaseFont") == pikepdf.Name("/Helvetica")
        assert helv.get("/Encoding") == pikepdf.Name("/WinAnsiEncoding")

        # Ensure body fonts remain embedded in page resources
        all_base_fonts: set[str] = set()
        widgets: dict[str, tuple[int, pikepdf.Dictionary]] = {}
        for page_idx, page in enumerate(pdf.pages):
            for font_obj in page.Resources.get("/Font", {}).values():
                if "/BaseFont" in font_obj:
                    all_base_fonts.add(str(font_obj["/BaseFont"]))
            for annot in page.get("/Annots", []):
                if annot.get("/Subtype") == pikepdf.Name("/Widget"):
                    name = _resolve_field_name(annot)
                    if name is not None:
                        widgets[name] = (page_idx, annot)

        assert any(
            ("Noto-Sans-CJK-JP" in bf or "Noto-Sans-JP" in bf or "NotoSansJP" in bf)
            for bf in all_base_fonts
        )
        assert any("Moralerspace-Neon-HW" in bf for bf in all_base_fonts)

        for idx in range(1, 5):
            chk_key = f"chk_{idx}"
            time_key = f"time_{idx}"
            assert chk_key in widgets
            assert time_key in widgets

            chk_page, chk_annot = widgets[chk_key]
            time_page, time_annot = widgets[time_key]
            assert chk_page == time_page

            # Normalized Rect [x1, y1, x2, y2]
            cx1, cy1, cx2, cy2 = [float(v) for v in chk_annot["/Rect"]]
            tx1, ty1, tx2, ty2 = [float(v) for v in time_annot["/Rect"]]
            assert cx1 < cx2 and cy1 < cy2
            assert tx1 < tx2 and ty1 < ty2

            # Inline horizontal alignment: chk on left, time on right, vertically overlapping
            assert cx2 < tx1
            assert min(cy2, ty2) > max(cy1, ty1)

            # time_N settings
            assert int(time_annot["/MaxLen"]) == 5
            assert int(time_annot["/Q"]) == 1
            assert str(time_annot["/DA"]) == "/Helv 9 Tf 0 g"
            assert (int(time_annot.get("/Ff", 0)) & 1) == 0

            # chk_N appearance & MouseUp JS
            n_states = chk_annot["/AP"]["/N"]
            assert "/on" in n_states
            assert "/Off" in n_states

            js_action = chk_annot["/AA"]["/U"]
            assert js_action["/S"] == pikepdf.Name("/JavaScript")
            js_code = str(js_action["/JS"])
            assert f'this.getField("time_{idx}")' in js_code
            assert "new Date()" in js_code
            assert re.search(r"event\.target\.value", js_code)


def test_cli_smoke(tmp_path: Path) -> None:
    """Run md2pdf CLI on samples/poc and invalid directory."""
    exit_ok = cli_main([str(POC_DIR), "-o", str(tmp_path)])
    assert exit_ok == 0
    expected_pdf = tmp_path / "【OPS-SV-001】本番サーバー正常性確認手順書_1.0.pdf"
    assert expected_pdf.is_file()
    assert expected_pdf.read_bytes().startswith(b"%PDF-")

    exit_err = cli_main([str(tmp_path / "missing_dir"), "-o", str(tmp_path)])
    assert exit_err == 1


def test_non_utf8_markdown_raises_validation_error(tmp_path: Path) -> None:
    """Reject Shift_JIS (CP932) Markdown with 422 ValidationError and CLI exit 1."""
    rb = tmp_path / "sjis_rb"
    rb.mkdir()
    (rb / "runbook.md").write_bytes("---\ntitle: 本番手順書\n---\n".encode("cp932"))

    with pytest.raises(ValidationError) as exc_info:
        convert_runbook_dir(rb)
    assert exc_info.value.status_code == 422
    assert "UTF-8" in exc_info.value.message
    assert any("UTF-8" in d for d in exc_info.value.details)

    assert cli_main([str(rb), "-o", str(tmp_path / "out")]) == 1


def test_image_allowlist_corrupt_and_url_encoded_paths(tmp_path: Path) -> None:
    """Enforce raster image allowlist, corruption check, and URL-encoded path support."""
    rb = tmp_path / "img_rb"
    (rb / "image").mkdir(parents=True)
    (rb / "image" / "diagram.svg").write_text("<svg></svg>", encoding="utf-8")
    (rb / "image" / "readme.txt").write_text("text", encoding="utf-8")
    (rb / "image" / "broken.png").write_bytes(b"not-a-valid-png")

    for bad in (
        "image/diagram.svg",
        "image/readme.txt",
        "image/broken.png",
        "image/%2e%2e/secret.png",
        "image/%2ehidden.png",
    ):
        with pytest.raises(ValidationError) as exc_info:
            validate_image_references(rb, [bad])
        assert exc_info.value.status_code == 422

    # Valid URL-encoded Japanese filename with space
    Image.new("RGB", (32, 16), "green").save(rb / "image" / "画面 01.png", format="PNG")
    (rb / "runbook.md").write_text(
        """---
doc_id: "IMG-001"
title: "画像エンコードテスト"
version: "1.0"
confidentiality: "Internal"
author: "作成者"
reviewer: "確認者"
revised_at: "2026-12-05"
---

# 画像確認

![エンコード1](image/%E7%94%BB%E9%9D%A2%2001.png)

![エンコード2](image/画面%2001.png)
""",
        encoding="utf-8",
    )
    result = convert_runbook_dir(rb)
    assert result.image_count == 2
    assert result.pdf_bytes.startswith(b"%PDF-")
    with pikepdf.open(io.BytesIO(result.pdf_bytes), password="") as pdf:
        xobjs = pdf.pages[0].Resources.get("/XObject", {})
        assert len(xobjs) >= 1


def test_mixed_normal_and_task_list_markers(tmp_path: Path) -> None:
    """Preserve bullets on normal items when mixed with task items in one list."""
    pure_parsed = parse_markdown("- [ ] タスクA\n- [ ] タスクB\n")
    assert '<ul class="task-list">' in pure_parsed.html_body
    assert "mixed-task-list" not in pure_parsed.html_body

    mixed_md = """- 通常項目A
- [ ] タスク1
  - [ ] サブタスク2
- 通常項目B
"""
    mixed_parsed = parse_markdown(mixed_md)
    assert '<ul class="mixed-task-list">' in mixed_parsed.html_body
    assert '<ul class="task-list">' in mixed_parsed.html_body  # nested subtask list
    assert "<li>通常項目A</li>" in mixed_parsed.html_body
    assert "<li>通常項目B</li>" in mixed_parsed.html_body
    assert mixed_parsed.task_count == 2

    rb = tmp_path / "mixed_rb"
    rb.mkdir()
    (rb / "runbook.md").write_text(
        """---
doc_id: "MIX-001"
title: "混在リストテスト"
version: "1.0"
confidentiality: "Internal"
author: "作成者"
reviewer: "確認者"
revised_at: "2026-12-05"
---

# 手順

"""
        + mixed_md,
        encoding="utf-8",
    )
    result = convert_runbook_dir(rb)
    with pikepdf.open(io.BytesIO(result.pdf_bytes), password="") as pdf:
        page = pdf.pages[0]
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

        drawn_chunks: list[str] = []
        cur_font = ""
        for operands, op in pikepdf.parse_content_stream(page):
            if str(op) == "Tf":
                cur_font = str(operands[0])
            elif str(op) in ("Tj", "TJ"):
                cmap = cmaps.get(cur_font, {})
                items = operands if str(op) == "Tj" else operands[0]
                text = ""
                for item in items:
                    if isinstance(item, pikepdf.String):
                        raw = bytes(item)
                        for i in range(0, len(raw), 2):
                            text += cmap.get(int.from_bytes(raw[i : i + 2], "big"), "")
                if text:
                    drawn_chunks.append(text)
        joined = "\n".join(drawn_chunks)
        assert joined.count("•") == 2

        widgets = {
            _resolve_field_name(a): a
            for a in page.get("/Annots", [])
            if a.get("/Subtype") == pikepdf.Name("/Widget")
        }
        assert "chk_1" in widgets and "time_1" in widgets
        assert "chk_2" in widgets and "time_2" in widgets


def test_pagebreak_directive_html_and_pdf(tmp_path: Path) -> None:
    """Verify [!PAGEBREAK] directive HTML parsing, edge guards, and PDF pagination."""
    pb_html = '<div class="page-break" aria-hidden="true"></div>'
    src = """段落1

[!PAGEBREAK]

段落2
[!PAGEBREAK]
段落3

- 項目
[!PAGEBREAK]
> [!PAGEBREAK]

[!PAGEBREAK]
---

文中 [!PAGEBREAK] テキスト と `[!PAGEBREAK]` インラインコード

```markdown
[!PAGEBREAK]
```

    [!PAGEBREAK]
"""
    html_out = parse_markdown(src).html_body
    assert html_out.count(pb_html) == 5
    assert "<blockquote>" not in html_out
    assert "<h2>" not in html_out
    assert f"{pb_html}\n<hr />" in html_out
    assert "文中 [!PAGEBREAK] テキスト" in html_out
    assert "<code>[!PAGEBREAK]</code>" in html_out
    assert '<pre><code class="language-markdown">[!PAGEBREAK]' in html_out

    def _extract_page_text(page: pikepdf.Page) -> str:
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

    frontmatter = """---
doc_id: "PB-001"
title: "改ページテスト"
version: "1.0"
confidentiality: "Internal"
author: "作成者"
reviewer: "確認者"
revised_at: "2026-12-06"
---

"""
    body_base = """# セクション1

PAGE1_MARKER

[!PAGEBREAK]

# セクション2

PAGE2_MARKER
"""
    rb = tmp_path / "pb_rb"
    rb.mkdir()
    (rb / "runbook.md").write_text(frontmatter + body_base, encoding="utf-8")

    result = convert_runbook_dir(rb)
    with pikepdf.open(io.BytesIO(result.pdf_bytes), password="") as pdf:
        assert len(pdf.pages) == 2
        p1_text = _extract_page_text(pdf.pages[0])
        p2_text = _extract_page_text(pdf.pages[1])
        assert "PAGE1_MARKER" in p1_text
        assert "PAGE2_MARKER" not in p1_text
        assert "PAGE2_MARKER" in p2_text
        assert "PAGE1_MARKER" not in p2_text

    # Trailing [!PAGEBREAK] at EOF must not generate an extra blank page.
    (rb / "runbook.md").write_text(frontmatter + body_base + "\n[!PAGEBREAK]\n", encoding="utf-8")
    result_trailing = convert_runbook_dir(rb)
    with pikepdf.open(io.BytesIO(result_trailing.pdf_bytes), password="") as pdf_trailing:
        assert len(pdf_trailing.pages) == 2
