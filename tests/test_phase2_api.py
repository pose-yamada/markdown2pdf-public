"""Comprehensive tests for Phase 2: doc info block, Japanese AcroForm, ingest, API, and UI."""

import io
import re
import stat
import tempfile
import zipfile
from pathlib import Path

import pikepdf
import pytest
from fastapi.testclient import TestClient
from fontTools.cffLib import CFFFontSet
from fontTools.ttLib import TTFont

from markdown2pdf import ingest
from markdown2pdf.converter import convert_runbook_dir
from markdown2pdf.errors import ValidationError
from markdown2pdf.main import app
from markdown2pdf.pdf_postprocess import _resolve_field_name

PROJECT_ROOT = Path(__file__).resolve().parent.parent
POC_DIR = PROJECT_ROOT / "samples" / "poc"


def _extract_pdf_text(pdf: pikepdf.Pdf, page_index: int = 0) -> str:
    """Decode drawn Unicode strings from a PDF page via Font /ToUnicode CMaps."""
    page = pdf.pages[page_index]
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

    chunks_out: list[str] = []
    cur_font = ""
    for operands, operator in pikepdf.parse_content_stream(page):
        op = str(operator)
        if op == "Tf":
            cur_font = str(operands[0])
        elif op in ("Tj", "TJ"):
            cmap = cmaps.get(cur_font, {})
            items = operands if op == "Tj" else operands[0]
            pieces: list[str] = []
            for item in items:
                if isinstance(item, pikepdf.String):
                    raw = bytes(item)
                    for i in range(0, len(raw), 2):
                        cid = int.from_bytes(raw[i : i + 2], "big")
                        pieces.append(cmap.get(cid, ""))
            if pieces:
                chunks_out.append("".join(pieces))
    return "\n".join(chunks_out)


def _build_zip_from_dir(source_dir: Path, wrapper: str = "") -> bytes:
    """Create an in-memory ZIP archive from source_dir."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(source_dir.rglob("*")):
            if path.is_file():
                rel = path.relative_to(source_dir).as_posix()
                arcname = f"{wrapper}/{rel}" if wrapper else rel
                zf.write(path, arcname=arcname)
    return buf.getvalue()


def test_phase2_doc_info_block_and_japanese_acroform() -> None:
    """Verify Page 1 Document Info Block and Japanese/ASCII AcroForm fields."""
    result = convert_runbook_dir(POC_DIR, owner_password="phase2-owner")
    assert result.pdf_bytes.startswith(b"%PDF-")
    assert len(result.pdf_bytes) < 500_000

    with pikepdf.open(io.BytesIO(result.pdf_bytes), password="") as pdf:
        page_fonts: set[str] = set()
        for page in pdf.pages:
            for font_obj in page.Resources.get("/Font", {}).values():
                if "/BaseFont" in font_obj:
                    page_fonts.add(str(font_obj["/BaseFont"]))
        assert not any("DejaVu-Sans" in bf or "Liberation" in bf for bf in page_fonts)
        assert any(
            ("Noto-Sans-CJK-JP" in bf or "Noto-Sans-JP" in bf or "NotoSansJP" in bf)
            for bf in page_fonts
        )
        assert any("Moralerspace-Neon-HW" in bf for bf in page_fonts)

        dr_fonts = pdf.Root["/AcroForm"]["/DR"]["/Font"]
        assert "/Helv" in dr_fonts
        assert "/JaGothic" in dr_fonts

        helv = dr_fonts["/Helv"]
        assert helv.get("/Subtype") == pikepdf.Name("/Type1")
        assert helv.get("/BaseFont") == pikepdf.Name("/Helvetica")
        assert helv.get("/Encoding") == pikepdf.Name("/WinAnsiEncoding")

        ja = dr_fonts["/JaGothic"]
        assert ja.get("/Subtype") == pikepdf.Name("/Type0")
        assert ja.get("/BaseFont") == pikepdf.Name("/HeiseiKakuGo-W5-UniJIS-UTF16-H")
        assert ja.get("/Encoding") == pikepdf.Name("/UniJIS-UTF16-H")
        desc = ja["/DescendantFonts"][0]
        assert desc.get("/Subtype") == pikepdf.Name("/CIDFontType0")
        assert desc.get("/BaseFont") == pikepdf.Name("/HeiseiKakuGo-W5")
        assert str(desc["/CIDSystemInfo"]["/Ordering"]) == "Japan1"

        widgets: dict[str, pikepdf.Dictionary] = {}
        for page in pdf.pages:
            for annot in page.get("/Annots", []):
                if annot.get("/Subtype") == pikepdf.Name("/Widget"):
                    name = _resolve_field_name(annot)
                    if name is not None:
                        widgets[name] = annot

        for expected_name in ("exec_date", "exec_operator", "exec_checker"):
            assert expected_name in widgets
            w = widgets[expected_name]
            x1, y1, x2, y2 = [float(v) for v in w["/Rect"]]
            assert x1 < x2 and y1 < y2
            assert (int(w.get("/Ff", 0)) & 1) == 0

        assert int(widgets["exec_date"]["/MaxLen"]) == 10
        assert int(widgets["exec_date"]["/Q"]) == 1
        assert str(widgets["exec_date"]["/DA"]) == "/Helv 9.5 Tf 0 g"

        for ja_field in ("exec_operator", "exec_checker"):
            assert int(widgets[ja_field]["/MaxLen"]) == 40
            assert int(widgets[ja_field]["/Q"]) == 0
            assert str(widgets[ja_field]["/DA"]) == "/JaGothic 9.5 Tf 0 g"

        for idx in range(1, 5):
            assert f"chk_{idx}" in widgets
            assert f"time_{idx}" in widgets

        page1_text = _extract_pdf_text(pdf, page_index=0)
        for expected_text in (
            "OPS-SV-001",
            "山田太郎",
            "鈴木花子",
            "2026-12-05",
            "本番",
            "基幹APIサーバー",
            "CHG-2026-0123",
            "なし",
            "実作業記録",
        ):
            assert expected_text in page1_text


def test_doc_info_block_without_optional_fields(tmp_path: Path) -> None:
    """Ensure optional Frontmatter rows are omitted cleanly when unset."""
    (tmp_path / "minimal.md").write_text(
        """---
doc_id: "MIN-001"
title: "最小構成手順書"
version: "1.0"
confidentiality: "Internal"
author: "作成者A"
reviewer: "承認者B"
revised_at: "2026-12-05"
---

# 手順

- [ ] 確認項目
""",
        encoding="utf-8",
    )
    result = convert_runbook_dir(tmp_path)
    with pikepdf.open(io.BytesIO(result.pdf_bytes), password="") as pdf:
        page1_text = _extract_pdf_text(pdf, page_index=0)
        assert "MIN-001" in page1_text
        assert "作成者A" in page1_text
        assert "承認者B" in page1_text
        assert "変更管理番号" not in page1_text
        assert "対象システム名" not in page1_text


def test_ingest_unwraps_single_root_and_skips_os_junk(tmp_path: Path) -> None:
    """Unwrap single wrapper folder while skipping OS metadata files."""
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("手順書A/runbook.md", "# test")
        zf.writestr("手順書A/image/img01.png", b"png")
        zf.writestr("手順書A/.DS_Store", b"junk")
        zf.writestr("__MACOSX/手順書A/._runbook.md", b"junk")

    out1 = tmp_path / "zip_out"
    out1.mkdir()
    ingest.extract_zip_bytes_to_dir(zip_buf.getvalue(), out1)
    assert (out1 / "runbook.md").is_file()
    assert (out1 / "image" / "img01.png").is_file()
    assert not (out1 / ".DS_Store").exists()
    assert not (out1 / "__MACOSX").exists()

    # Uploading only image/ files must NOT unwrap 'image' directory
    out2 = tmp_path / "files_out"
    out2.mkdir()
    ingest.write_uploaded_files_to_dir(
        [("image/a.png", b"a"), ("image/b.png", b"b")],
        out2,
    )
    assert (out2 / "image" / "a.png").is_file()
    assert (out2 / "image" / "b.png").is_file()


def test_ingest_rejects_traversal_hidden_files_and_symlinks(tmp_path: Path) -> None:
    """Reject path traversal, absolute paths, hidden dotfiles, and ZIP symlinks."""
    for bad_path in ("../evil.md", "/etc/passwd", "C:\\evil.md", "image/.hidden.jpg"):
        with pytest.raises(ValidationError) as exc_info:
            ingest.write_uploaded_files_to_dir([(bad_path, b"x")], tmp_path)
        assert exc_info.value.status_code == 400

    # ZIP containing Unix symlink entry
    symlink_zip = io.BytesIO()
    with zipfile.ZipFile(symlink_zip, "w") as zf:
        info = zipfile.ZipInfo("runbook.md")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/passwd")

    with pytest.raises(ValidationError) as exc_info:
        ingest.extract_zip_bytes_to_dir(symlink_zip.getvalue(), tmp_path)
    assert exc_info.value.status_code == 400

    with pytest.raises(ValidationError) as exc_info:
        ingest.extract_zip_bytes_to_dir(b"not-a-zip", tmp_path)
    assert exc_info.value.status_code == 400


def test_ingest_zip_bomb_limits(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Enforce entry count, single file size, and total uncompressed size limits."""
    # Entry count limit
    monkeypatch.setattr(ingest, "MAX_ENTRIES", 2)
    z_many = io.BytesIO()
    with zipfile.ZipFile(z_many, "w") as zf:
        zf.writestr("a.md", "1")
        zf.writestr("image/1.png", "2")
        zf.writestr("image/2.png", "3")
    with pytest.raises(ValidationError) as exc_info:
        ingest.extract_zip_bytes_to_dir(z_many.getvalue(), tmp_path / "e1")
    assert exc_info.value.status_code == 400

    # Single file uncompressed limit
    monkeypatch.setattr(ingest, "MAX_ENTRIES", 200)
    monkeypatch.setattr(ingest, "MAX_SINGLE_FILE_BYTES", 50)
    z_big_one = io.BytesIO()
    with zipfile.ZipFile(z_big_one, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.md", "A" * 200)
    with pytest.raises(ValidationError) as exc_info:
        ingest.extract_zip_bytes_to_dir(z_big_one.getvalue(), tmp_path / "e2")
    assert exc_info.value.status_code == 400

    # Total uncompressed limit
    monkeypatch.setattr(ingest, "MAX_SINGLE_FILE_BYTES", 1000)
    monkeypatch.setattr(ingest, "MAX_TOTAL_UNCOMPRESSED_BYTES", 150)
    z_big_total = io.BytesIO()
    with zipfile.ZipFile(z_big_total, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.md", "A" * 100)
        zf.writestr("image/1.txt", "B" * 100)
    with pytest.raises(ValidationError) as exc_info:
        ingest.extract_zip_bytes_to_dir(z_big_total.getvalue(), tmp_path / "e3")
    assert exc_info.value.status_code == 400


def test_static_frontend_is_fully_offline() -> None:
    """Verify /, /static/styles.css, and /static/app.js serve cleanly with zero external URLs."""
    client = TestClient(app)

    index_resp = client.get("/")
    assert index_resp.status_code == 200
    assert "text/html" in index_resp.headers["content-type"]
    for element_id in (
        "tab-convert",
        "tab-lint",
        "dropzone",
        "folder-input",
        "file-input",
        "convert-btn",
        "lint-dropzone",
        "lint-file-input",
        "lint-run-btn",
        "lint-download-btn",
        "lint-copy-btn",
    ):
        assert element_id in index_resp.text
    assert "http://" not in index_resp.text
    assert "https://" not in index_resp.text

    for static_path in ("/static/styles.css", "/static/app.js"):
        resp = client.get(static_path)
        assert resp.status_code == 200
        assert "http://" not in resp.text
        assert "https://" not in resp.text


def test_api_convert_zip_and_folder_uploads_and_cleanup() -> None:
    """Verify /api/convert for ZIP, folder uploads, single-.zip in files, and temp cleanup."""
    client = TestClient(app)
    tmp_root = Path(tempfile.gettempdir())
    before_dirs = {p.name for p in tmp_root.glob("md2pdf-*")}

    # 1. archive= ZIP upload (with wrapper folder)
    zip_bytes = _build_zip_from_dir(POC_DIR, wrapper="手順書POC")
    resp_zip = client.post(
        "/api/convert",
        files={"archive": ("poc.zip", zip_bytes, "application/zip")},
    )
    assert resp_zip.status_code == 200
    assert resp_zip.headers["content-type"] == "application/pdf"
    assert resp_zip.headers["cache-control"] == "no-store"
    assert "filename*=UTF-8''" in resp_zip.headers["content-disposition"]
    assert resp_zip.content.startswith(b"%PDF-")

    with pikepdf.open(io.BytesIO(resp_zip.content), password="") as pdf:
        names = {
            _resolve_field_name(a)
            for page in pdf.pages
            for a in page.get("/Annots", [])
            if a.get("/Subtype") == pikepdf.Name("/Widget")
        }
        assert {"exec_date", "exec_operator", "exec_checker", "chk_1", "time_1"}.issubset(names)

    # 2. files + paths folder upload (with wrapper folder)
    md_bytes = (POC_DIR / "runbook.md").read_bytes()
    img_bytes = (POC_DIR / "image" / "image01.jpg").read_bytes()
    resp_folder = client.post(
        "/api/convert",
        files=[
            ("files", ("runbook.md", md_bytes, "text/markdown")),
            ("files", ("image01.jpg", img_bytes, "image/jpeg")),
        ],
        data={"paths": ["手順書A/runbook.md", "手順書A/image/image01.jpg"]},
    )
    assert resp_folder.status_code == 200
    assert resp_folder.content.startswith(b"%PDF-")

    # 3. single .zip uploaded via files field
    resp_files_zip = client.post(
        "/api/convert",
        files=[("files", ("poc.zip", zip_bytes, "application/zip"))],
    )
    assert resp_files_zip.status_code == 200
    assert resp_files_zip.content.startswith(b"%PDF-")

    after_dirs = {p.name for p in tmp_root.glob("md2pdf-*")}
    assert after_dirs == before_dirs


def test_api_convert_errors_and_temp_cleanup() -> None:
    """Verify 400/422 JSON error payloads and temp directory cleanup on failures."""
    client = TestClient(app)
    tmp_root = Path(tempfile.gettempdir())
    before_dirs = {p.name for p in tmp_root.glob("md2pdf-*")}

    # Empty upload -> 400
    resp_empty = client.post("/api/convert")
    assert resp_empty.status_code == 400
    assert "error" in resp_empty.json()
    assert resp_empty.headers["cache-control"] == "no-store"

    # Missing image -> 422 with details
    md_missing_img = """---
doc_id: "OPS-1"
title: "画像欠損テスト"
version: "1.0"
confidentiality: "Internal"
author: "A"
reviewer: "B"
revised_at: "2026-12-05"
---

![missing](image/not_found.jpg)
"""
    resp_missing_img = client.post(
        "/api/convert",
        files=[("files", ("runbook.md", md_missing_img.encode("utf-8"), "text/markdown"))],
        data={"paths": ["runbook.md"]},
    )
    assert resp_missing_img.status_code == 422
    payload = resp_missing_img.json()
    assert "image/not_found.jpg" in "\n".join(payload["details"])

    # Missing Frontmatter required field -> 422 with details
    md_missing_fm = """---
doc_id: "OPS-1"
title: "Frontmatter欠損"
version: "1.0"
confidentiality: "Internal"
author: "A"
revised_at: "2026-12-05"
---

# body
"""
    resp_missing_fm = client.post(
        "/api/convert",
        files=[("files", ("runbook.md", md_missing_fm.encode("utf-8"), "text/markdown"))],
        data={"paths": ["runbook.md"]},
    )
    assert resp_missing_fm.status_code == 422
    assert any("reviewer" in d for d in resp_missing_fm.json()["details"])

    # Multiple .md files -> 422
    resp_multi_md = client.post(
        "/api/convert",
        files=[
            ("files", ("a.md", b"# a", "text/markdown")),
            ("files", ("b.md", b"# b", "text/markdown")),
        ],
        data={"paths": ["a.md", "b.md"]},
    )
    assert resp_multi_md.status_code == 422

    # Path traversal inside ZIP -> 400
    bad_zip = io.BytesIO()
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("../escape.md", "# bad")
    resp_bad_zip = client.post(
        "/api/convert",
        files={"archive": ("bad.zip", bad_zip.getvalue(), "application/zip")},
    )
    assert resp_bad_zip.status_code == 400

    # Non-UTF-8 (CP932) Markdown -> 422
    sjis_bytes = "---\ntitle: 本番手順書\n---\n".encode("cp932")
    resp_sjis = client.post(
        "/api/convert",
        files=[("files", ("runbook.md", sjis_bytes, "text/markdown"))],
        data={"paths": ["runbook.md"]},
    )
    assert resp_sjis.status_code == 422
    sjis_payload = resp_sjis.json()
    assert "UTF-8" in sjis_payload["error"]
    assert any("UTF-8" in d for d in sjis_payload["details"])

    after_dirs = {p.name for p in tmp_root.glob("md2pdf-*")}
    assert after_dirs == before_dirs


def test_embedded_page_fonts_are_acrobat_cid_gid_compatible() -> None:
    """Ensure every embedded page font maps drawn codes cleanly under Adobe Acrobat rules."""
    result = convert_runbook_dir(POC_DIR, owner_password="font-check")

    with pikepdf.open(io.BytesIO(result.pdf_bytes), password="") as pdf:
        drawn_by_font: dict[tuple[int, int], set[int]] = {}
        fonts_by_objgen: dict[tuple[int, int], pikepdf.Dictionary] = {}

        for page in pdf.pages:
            font_map: dict[str, pikepdf.Dictionary] = {}
            for key, font_obj in page.Resources.get("/Font", {}).items():
                if isinstance(font_obj, pikepdf.Dictionary):
                    font_map[str(key)] = font_obj
                    fonts_by_objgen[font_obj.objgen] = font_obj

            cur_font: pikepdf.Dictionary | None = None
            for operands, op in pikepdf.parse_content_stream(page):
                op_name = str(op)
                if op_name == "Tf" and operands:
                    cur_font = font_map.get(str(operands[0]))
                elif op_name in ("Tj", "TJ") and cur_font is not None:
                    items = operands if op_name == "Tj" else operands[0]
                    for item in items:
                        if isinstance(item, pikepdf.String):
                            raw = bytes(item)
                            for i in range(0, len(raw), 2):
                                code = int.from_bytes(raw[i : i + 2], "big")
                                drawn_by_font.setdefault(cur_font.objgen, set()).add(code)

        assert fonts_by_objgen

        for objgen, font_obj in fonts_by_objgen.items():
            assert font_obj.get("/Subtype") == pikepdf.Name("/Type0")
            desc = font_obj["/DescendantFonts"][0]
            desc_subtype = desc.get("/Subtype")
            fd = desc["/FontDescriptor"]
            codes = drawn_by_font.get(objgen, set())
            assert codes, f"Font {font_obj.get('/BaseFont')} has no drawn glyphs"

            tu_map: dict[int, str] = {}
            tu = font_obj.get("/ToUnicode")
            if tu is not None:
                tu_text = tu.read_bytes().decode("latin1", errors="ignore")
                for m in re.finditer(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", tu_text):
                    tu_map[int(m.group(1), 16)] = bytes.fromhex(m.group(2)).decode(
                        "utf-16-be", errors="replace"
                    )

            if desc_subtype == pikepdf.Name("/CIDFontType2"):
                assert desc.get("/CIDToGIDMap") == pikepdf.Name("/Identity")
                assert "/FontFile2" in fd
                tt = TTFont(io.BytesIO(fd["/FontFile2"].read_bytes()))
                assert "glyf" in tt
                assert "CFF " not in tt
                assert "fvar" not in tt
                glyph_order = tt.getGlyphOrder()
                glyf = tt["glyf"]
                for gid in codes:
                    ch = tu_map.get(gid, "")
                    if ch.strip() == "":
                        continue
                    assert gid < len(glyph_order)
                    assert glyf[glyph_order[gid]].numberOfContours != 0
            elif desc_subtype == pikepdf.Name("/CIDFontType0"):
                assert "/FontFile3" in fd
                stream = fd["/FontFile3"]
                raw_font = stream.read_bytes()
                if stream.get("/Subtype") == pikepdf.Name("/OpenType"):
                    cff = TTFont(io.BytesIO(raw_font))["CFF "].cff
                else:
                    cff = CFFFontSet()
                    cff.decompile(io.BytesIO(raw_font), None)
                top = cff[cff.fontNames[0]]
                charset = top.charset
                charstrings = top.CharStrings
                for code in codes:
                    ch = tu_map.get(code, "")
                    if ch.strip() == "":
                        continue
                    assert code < len(charset)
                    assert charset[code] == f"cid{code:05d}"
                    assert len(charstrings[charset[code]].bytecode) > 1
            else:
                pytest.fail(f"Unexpected DescendantFont Subtype: {desc_subtype}")
