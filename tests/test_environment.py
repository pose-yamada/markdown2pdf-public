"""Smoke tests verifying the development and PDF toolchain."""

import io

import pikepdf
import weasyprint
import yaml
from fastapi.testclient import TestClient
from markdown_it import MarkdownIt
from mdit_py_plugins.front_matter import front_matter_plugin

from markdown2pdf.main import app


def _extract_field_name(widget: pikepdf.Dictionary) -> str | None:
    """Resolve field /T name directly from widget or its /Parent chain."""
    if "/T" in widget:
        return str(widget["/T"])
    parent = widget.get("/Parent")
    while isinstance(parent, pikepdf.Dictionary):
        if "/T" in parent:
            return str(parent["/T"])
        parent = parent.get("/Parent")
    return None


def test_health_endpoint() -> None:
    """Verify GET /health returns HTTP 200 with ok payload."""
    client = TestClient(app)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_markdown_and_yaml_stack() -> None:
    """Verify markdown-it-py, front_matter_plugin, and PyYAML integration."""
    source = (
        "---\ndoc_id: OPS-SV-001\ntitle: 確認手順書\n---\n\n# 手順\n\n<script>alert(1)</script>\n"
    )
    md = MarkdownIt("commonmark", {"html": False}).use(front_matter_plugin)
    tokens = md.parse(source)
    front_matter_tokens = [tok for tok in tokens if tok.type == "front_matter"]
    assert len(front_matter_tokens) == 1

    meta = yaml.safe_load(front_matter_tokens[0].content)
    assert meta["doc_id"] == "OPS-SV-001"
    assert meta["title"] == "確認手順書"

    rendered = md.render(source)
    assert "<h1>手順</h1>" in rendered
    assert "<script>" not in rendered


def test_weasyprint_acroform_and_pikepdf_postprocess() -> None:
    """Verify WeasyPrint AcroForm generation, Adobe JS injection, and permissions lock."""
    html = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<style>
  body { font-family: "Noto Sans JP", "Noto Sans CJK JP", sans-serif; }
  code { font-family: "Moralerspace Neon HW", monospace; }
</style>
</head>
<body>
  <p>本番サーバー正常性確認手順書</p>
  <code>uname -n</code>
  <form>
    <input type="checkbox" name="chk_1" id="chk_1">
    <input type="text" name="time_1" id="time_1" value="">
  </form>
</body>
</html>
"""
    raw_pdf = weasyprint.HTML(string=html).write_pdf(pdf_forms=True)
    assert raw_pdf.startswith(b"%PDF-")

    with pikepdf.open(io.BytesIO(raw_pdf)) as pdf:
        assert "/AcroForm" in pdf.Root
        found_fields: dict[str, pikepdf.Dictionary] = {}
        for page in pdf.pages:
            for annot in page.get("/Annots", []):
                if annot.get("/Subtype") == pikepdf.Name("/Widget"):
                    name = _extract_field_name(annot)
                    if name is not None:
                        found_fields[name] = annot

        assert "chk_1" in found_fields
        assert "time_1" in found_fields

        chk_annot = found_fields["chk_1"]
        action = pikepdf.Dictionary(
            S=pikepdf.Name("/JavaScript"),
            JS=pikepdf.String('this.getField("time_1").value = "00:00";'),
        )
        aa = chk_annot.get("/AA")
        if aa is None or not isinstance(aa, pikepdf.Dictionary):
            aa = pikepdf.Dictionary()
        aa[pikepdf.Name("/U")] = action
        chk_annot[pikepdf.Name("/AA")] = aa

        out_buf = io.BytesIO()
        permissions = pikepdf.Permissions(
            extract=True,
            print_highres=True,
            print_lowres=True,
            modify_form=True,
            modify_other=False,
            modify_assembly=False,
            modify_annotation=False,
            accessibility=True,
        )
        pdf.save(
            out_buf,
            encryption=pikepdf.Encryption(owner="test-owner", user="", allow=permissions),
        )
        output_bytes = out_buf.getvalue()

    assert output_bytes.startswith(b"%PDF-")
    with pikepdf.open(io.BytesIO(output_bytes), password="test-owner") as locked:
        assert "/AcroForm" in locked.Root
