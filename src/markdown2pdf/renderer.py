"""Offline HTML/CSS composition and WeasyPrint PDF rendering."""

import html
import logging
import mimetypes
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import url2pathname

import weasyprint
from weasyprint.urls import FatalURLFetchingError, URLFetcher, URLFetcherResponse

from markdown2pdf.frontmatter import RunbookMetadata
from markdown2pdf.logging_config import log_event

logger = logging.getLogger(__name__)


class OfflineImageURLFetcher(URLFetcher):
    """Strict URLFetcher blocking all network access and local files outside image/."""

    def __init__(self, allowed_image_dir: Path | None) -> None:
        super().__init__(allowed_protocols=("file",), allow_redirects=False, fail_on_errors=True)
        self._allowed_image_dir = (
            allowed_image_dir.resolve() if allowed_image_dir is not None else None
        )

    def fetch(self, url: str, headers: dict[str, str] | None = None) -> URLFetcherResponse:
        """Fetch only regular files strictly inside the allowed image directory."""
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower() or "none"
        if parsed.scheme.lower() != "file" or parsed.netloc not in ("", "localhost"):
            log_event(
                logger,
                logging.WARNING,
                "url_fetch_blocked",
                reason="disallowed_scheme",
                scheme=scheme,
            )
            raise FatalURLFetchingError(
                f"外部または許可されていない URL はブロックされました: {url}"
            )

        if self._allowed_image_dir is None:
            log_event(
                logger,
                logging.WARNING,
                "url_fetch_blocked",
                reason="no_image_dir",
                scheme=scheme,
            )
            raise FatalURLFetchingError(f"画像ディレクトリが存在しないため取得できません: {url}")

        try:
            local_path = Path(url2pathname(unquote(parsed.path)))
            resolved = local_path.resolve(strict=True)
        except OSError as exc:
            log_event(
                logger,
                logging.WARNING,
                "url_fetch_blocked",
                reason="unreadable_file",
                scheme=scheme,
            )
            raise FatalURLFetchingError(f"画像ファイルを読み込めません: {url}") from exc

        if not resolved.is_file() or not resolved.is_relative_to(self._allowed_image_dir):
            log_event(
                logger,
                logging.WARNING,
                "url_fetch_blocked",
                reason="outside_allowed_dir",
                scheme=scheme,
            )
            raise FatalURLFetchingError(f"許可領域外のファイル参照はブロックされました: {url}")

        mime_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
        data = resolved.read_bytes()
        log_event(logger, logging.DEBUG, "url_fetch_served", mime_type=mime_type, bytes=len(data))
        return URLFetcherResponse(resolved.as_uri(), data, headers={"Content-Type": mime_type})


def _css_string(value: str) -> str:
    """Escape a string literal safely for inclusion inside a CSS double-quoted string."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    escaped = escaped.replace("\r", " ").replace("\n", " ")
    return f'"{escaped}"'


def _env_badge_class(environment: str) -> str:
    """Select CSS badge class matching environment criticality."""
    if "本番" in environment:
        return "env-badge-prod"
    if "検証" in environment or "ステージング" in environment:
        return "env-badge-stg"
    return "env-badge-dev"


def _build_doc_info_block(metadata: RunbookMetadata) -> str:
    """Build Page 1 Document Information Block with metadata and execution fields."""
    badges = [
        f'<span class="doc-badge doc-badge-id">{html.escape(metadata.doc_id)}</span>',
        f'<span class="doc-badge doc-badge-ver">v{html.escape(metadata.version)}</span>',
    ]
    if metadata.environment:
        env_cls = _env_badge_class(metadata.environment)
        badges.append(
            f'<span class="doc-badge {env_cls}">'
            f"対象環境: {html.escape(metadata.environment)}</span>"
        )

    rows = [
        (
            "文書管理番号",
            html.escape(metadata.doc_id),
            "版数",
            html.escape(metadata.version),
        ),
        (
            "作成者",
            html.escape(metadata.author),
            "レビュー者 / 承認者",
            html.escape(metadata.reviewer),
        ),
        (
            "改定日 / 承認日",
            html.escape(metadata.revised_at),
            "秘密開示範囲",
            html.escape(metadata.confidentiality),
        ),
    ]
    if metadata.environment or metadata.system:
        rows.append(
            (
                "対象環境",
                html.escape(metadata.environment or "-"),
                "対象システム名",
                html.escape(metadata.system or "-"),
            )
        )
    if metadata.change_ticket or metadata.downtime:
        rows.append(
            (
                "変更管理番号",
                html.escape(metadata.change_ticket or "-"),
                "サービス停止有無",
                html.escape(metadata.downtime or "-"),
            )
        )

    meta_rows_html = "\n".join(
        f"      <tr><th>{k1}</th><td>{v1}</td><th>{k2}</th><td>{v2}</td></tr>"
        for k1, v1, k2, v2 in rows
    )

    return f"""<section class="doc-info-block">
  <div class="doc-title-bar">
    <div class="doc-title-text">{html.escape(metadata.title)}</div>
    <div class="doc-badges">{"".join(badges)}</div>
  </div>
  <table class="doc-meta-table">
    <tbody>
{meta_rows_html}
    </tbody>
  </table>
  <div class="exec-record-box">
    <div class="exec-record-title">実作業記録（作業時記入欄）</div>
    <table class="exec-record-table">
      <thead>
        <tr>
          <th class="col-date">実施日 (YYYY-MM-DD)</th>
          <th class="col-person">作業者名</th>
          <th class="col-person">確認者名</th>
        </tr>
      </thead>
      <tbody>
        <tr>
          <td>
            <input type="text" class="meta-input meta-input-date"
                   name="exec_date" id="exec_date" value="" maxlength="10">
          </td>
          <td>
            <input type="text" class="meta-input meta-input-name"
                   name="exec_operator" id="exec_operator" value="" maxlength="40">
          </td>
          <td>
            <input type="text" class="meta-input meta-input-name"
                   name="exec_checker" id="exec_checker" value="" maxlength="40">
          </td>
        </tr>
      </tbody>
    </table>
  </div>
</section>"""


def build_html_document(
    metadata: RunbookMetadata, html_body: str, *, include_doc_info: bool = True
) -> str:
    """Wrap rendered HTML body in complete print-ready HTML5 + CSS @page template."""
    header_right = _css_string(f"【{metadata.doc_id}】 {metadata.title} _ {metadata.version}")
    footer_right = _css_string(metadata.confidentiality)
    doc_title = html.escape(f"【{metadata.doc_id}】{metadata.title}")
    doc_info_html = _build_doc_info_block(metadata) if include_doc_info else ""
    memo_textarea_rows_css = "\n".join(
        f"  .memo-textarea-rows-{rows} {{ height: {rows * 15 + 6}pt; }}" for rows in range(1, 11)
    )

    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<title>{doc_title}</title>
<style>
  @page {{
    size: A4 portrait;
    margin: 21mm 16mm 20mm 16mm;

    @top-left {{
      content: "";
      border-bottom: 0.5pt solid #cbd5e1;
      margin-bottom: 6pt;
    }}
    @top-center {{
      content: "";
      border-bottom: 0.5pt solid #cbd5e1;
      margin-bottom: 6pt;
    }}
    @top-right {{
      content: {header_right};
      font-family: "Noto Sans JP", "Noto Sans CJK JP", sans-serif;
      font-size: 8.5pt;
      color: #334155;
      border-bottom: 0.5pt solid #cbd5e1;
      padding-bottom: 3pt;
      margin-bottom: 6pt;
      vertical-align: bottom;
    }}
    @bottom-left {{
      content: "";
      border-top: 0.5pt solid #cbd5e1;
      margin-top: 6pt;
    }}
    @bottom-center {{
      content: counter(page) " / " counter(pages);
      font-family: "Noto Sans JP", "Noto Sans CJK JP", sans-serif;
      font-size: 8.5pt;
      color: #334155;
      border-top: 0.5pt solid #cbd5e1;
      padding-top: 3pt;
      margin-top: 6pt;
      vertical-align: top;
    }}
    @bottom-right {{
      content: {footer_right};
      font-family: "Noto Sans JP", "Noto Sans CJK JP", sans-serif;
      font-size: 8.5pt;
      color: #334155;
      border-top: 0.5pt solid #cbd5e1;
      padding-top: 3pt;
      margin-top: 6pt;
      vertical-align: top;
    }}
  }}

  * {{
    box-sizing: border-box;
  }}

  body {{
    font-family: "Noto Sans JP", "Noto Sans CJK JP", sans-serif;
    font-size: 9.5pt;
    line-height: 1.55;
    color: #1e293b;
    margin: 0;
  }}

  h1 {{
    font-size: 15pt;
    font-weight: 700;
    color: #0f172a;
    border-bottom: 1.5pt solid #1e40af;
    padding-bottom: 3pt;
    margin: 14pt 0 8pt 0;
    break-after: avoid;
  }}

  h1:first-child {{
    margin-top: 0;
  }}

  h2 {{
    font-size: 12pt;
    font-weight: 700;
    color: #0f172a;
    border-left: 3.5pt solid #2563eb;
    padding-left: 6pt;
    margin: 14pt 0 6pt 0;
    break-after: avoid;
  }}

  h3 {{
    font-size: 10.5pt;
    font-weight: 700;
    color: #1e293b;
    margin: 10pt 0 4pt 0;
    break-after: avoid;
  }}

  p {{
    margin: 4pt 0 7pt 0;
  }}

  ul, ol {{
    margin: 4pt 0 7pt 0;
    padding-left: 16pt;
  }}

  li {{
    margin: 3pt 0;
  }}

  ul.task-list,
  ol.task-list {{
    list-style: none;
    padding-left: 0;
    margin: 3pt 0 6pt 0;
  }}

  ul.mixed-task-list,
  ol.mixed-task-list {{
    padding-left: 16pt;
    margin: 4pt 0 7pt 0;
  }}

  ul.mixed-task-list > li.task-item,
  ol.mixed-task-list > li.task-item {{
    list-style: none;
    margin-left: -12pt;
  }}

  li > ul.task-list,
  li > ol.task-list,
  li > ul.mixed-task-list,
  li > ol.mixed-task-list {{
    margin-top: 3pt;
    margin-bottom: 2pt;
  }}

  li.task-item > ul.task-list,
  li.task-item > ol.task-list {{
    padding-left: 18pt;
  }}

  li.task-item {{
    list-style: none;
    margin: 3.5pt 0;
  }}

  .task-row {{
    display: flex;
    align-items: flex-start;
    gap: 5pt;
  }}

  .task-checkbox {{
    flex: 0 0 auto;
    width: 11pt;
    height: 11pt;
    margin: 2pt 0 0 0;
    border: 0.8pt solid #334155;
    background-color: #ffffff;
  }}

  .task-time {{
    flex: 0 0 auto;
    width: 42pt;
    height: 14pt;
    margin: 0.5pt 0 0 0;
    padding: 0 2pt;
    font-family: Helvetica, Arial, sans-serif;
    font-size: 9pt;
    border: 0.8pt solid #475569;
    background-color: #ffffff;
    color: #0f172a;
  }}

  .task-text {{
    flex: 1 1 auto;
    min-width: 0;
  }}

  code {{
    font-family: "Moralerspace Neon HW", monospace;
    font-size: 9pt;
    background-color: #f1f5f9;
    border: 0.4pt solid #cbd5e1;
    border-radius: 2pt;
    padding: 0.5pt 3pt;
  }}

  pre {{
    font-family: "Moralerspace Neon HW", monospace;
    font-size: 8.5pt;
    line-height: 1.45;
    background-color: #f8fafc;
    border: 0.75pt solid #cbd5e1;
    border-radius: 3pt;
    padding: 7pt 9pt;
    margin: 6pt 0 9pt 0;
    white-space: pre-wrap;
    word-break: break-all;
    break-inside: avoid;
  }}

  pre code {{
    background: transparent;
    border: none;
    padding: 0;
    font-size: inherit;
  }}

  .red {{
    color: #c62828;
    font-weight: 700;
  }}

  .page-break {{
    break-after: page;
    height: 0;
    margin: 0;
    padding: 0;
    border: 0;
  }}

  .callout {{
    border-left: 4pt solid #64748b;
    background-color: #f8fafc;
    border-top: 0.5pt solid #e2e8f0;
    border-right: 0.5pt solid #e2e8f0;
    border-bottom: 0.5pt solid #e2e8f0;
    border-radius: 2pt;
    padding: 6pt 9pt;
    margin: 7pt 0;
    break-inside: avoid;
  }}

  .callout-title {{
    font-size: 8.5pt;
    font-weight: 700;
    letter-spacing: 0.4pt;
    margin-bottom: 3pt;
  }}

  .callout-body > :first-child {{
    margin-top: 0;
  }}

  .callout-body > :last-child {{
    margin-bottom: 0;
  }}

  .callout-note {{
    border-left-color: #1d4ed8;
    background-color: #eff6ff;
  }}
  .callout-note .callout-title {{
    color: #1e40af;
  }}

  .callout-warning {{
    border-left-color: #d97706;
    background-color: #fffbeb;
  }}
  .callout-warning .callout-title {{
    color: #b45309;
  }}

  .callout-caution {{
    border-left-color: #c62828;
    background-color: #fef2f2;
  }}
  .callout-caution .callout-title {{
    color: #b91c1c;
  }}

  .callout-tip {{
    border-left-color: #15803d;
    background-color: #f0fdf4;
  }}
  .callout-tip .callout-title {{
    color: #166534;
  }}

  .callout-important {{
    border-left-color: #7e22ce;
    background-color: #faf5ff;
  }}
  .callout-important .callout-title {{
    color: #6b21a8;
  }}

  table {{
    width: 100%;
    border-collapse: collapse;
    margin: 7pt 0 9pt 0;
    font-size: 9pt;
  }}

  th, td {{
    border: 0.6pt solid #94a3b8;
    padding: 4pt 6pt;
    text-align: left;
    vertical-align: top;
    word-break: break-word;
  }}

  th {{
    background-color: #e2e8f0;
    font-weight: 700;
  }}

  .doc-info-block {{
    border: 1pt solid #cbd5e1;
    border-radius: 3pt;
    background-color: #f8fafc;
    padding: 9pt 10pt;
    margin: 0 0 14pt 0;
    break-inside: avoid;
  }}

  .doc-title-bar {{
    border-bottom: 1.5pt solid #1e40af;
    padding-bottom: 6pt;
    margin-bottom: 8pt;
  }}

  .doc-title-text {{
    font-size: 14.5pt;
    font-weight: 700;
    color: #0f172a;
    line-height: 1.35;
    margin-bottom: 4pt;
  }}

  .doc-badges {{
    display: flex;
    flex-wrap: wrap;
    gap: 4pt;
  }}

  .doc-badge {{
    display: inline-block;
    font-size: 8pt;
    font-weight: 700;
    padding: 1.5pt 6pt;
    border-radius: 2pt;
    border: 0.5pt solid #cbd5e1;
    background-color: #ffffff;
    color: #334155;
  }}

  .doc-badge-id {{
    background-color: #e2e8f0;
    border-color: #94a3b8;
    color: #0f172a;
  }}

  .doc-badge-ver {{
    background-color: #f1f5f9;
    border-color: #cbd5e1;
    color: #334155;
  }}

  .env-badge-prod {{
    background-color: #fef2f2;
    border-color: #ef4444;
    color: #b91c1c;
  }}

  .env-badge-stg {{
    background-color: #fffbeb;
    border-color: #f59e0b;
    color: #b45309;
  }}

  .env-badge-dev {{
    background-color: #eff6ff;
    border-color: #3b82f6;
    color: #1d4ed8;
  }}

  .doc-meta-table {{
    width: 100%;
    border-collapse: collapse;
    margin: 0 0 8pt 0;
    font-size: 8.5pt;
    background-color: #ffffff;
  }}

  .doc-meta-table th {{
    width: 18%;
    background-color: #e2e8f0;
    color: #1e293b;
    font-weight: 700;
    padding: 3.5pt 5pt;
    border: 0.6pt solid #94a3b8;
  }}

  .doc-meta-table td {{
    width: 32%;
    padding: 3.5pt 5pt;
    border: 0.6pt solid #94a3b8;
    color: #0f172a;
  }}

  .exec-record-box {{
    background-color: #ffffff;
    border: 0.6pt solid #94a3b8;
    border-radius: 2pt;
    padding: 5pt 7pt 6pt 7pt;
  }}

  .exec-record-title {{
    font-size: 8.5pt;
    font-weight: 700;
    color: #1e293b;
    margin-bottom: 4pt;
  }}

  .exec-record-table {{
    width: 100%;
    border-collapse: collapse;
    margin: 0;
    font-size: 8.5pt;
    table-layout: fixed;
  }}

  .exec-record-table th.col-date {{
    width: 24%;
  }}

  .exec-record-table th.col-person {{
    width: 38%;
  }}

  .exec-record-table th {{
    background-color: #f1f5f9;
    padding: 3pt 5pt;
    border: 0.6pt solid #94a3b8;
    font-weight: 700;
  }}

  .exec-record-table td {{
    padding: 4pt 5pt;
    border: 0.6pt solid #94a3b8;
    background-color: #ffffff;
  }}

  .meta-input {{
    display: block;
    width: 100%;
    height: 18pt;
    font-family: Helvetica, Arial, sans-serif;
    font-size: 9.5pt;
    border: 0.75pt solid #475569;
    background-color: #ffffff;
    color: #0f172a;
    padding: 0 4pt;
    box-sizing: border-box;
  }}

  .memo-input {{
    display: block;
    width: 100%;
    height: 18pt;
    margin: 3pt 0 5pt 0;
    padding: 2pt 4pt;
    font-family: Helvetica, Arial, sans-serif;
    font-size: 9.5pt;
    border: 0.75pt solid #475569;
    background-color: #ffffff;
    color: #0f172a;
    box-sizing: border-box;
  }}

  .memo-textarea {{
    display: block;
    width: 100%;
    margin: 3pt 0 5pt 0;
    padding: 3pt 4pt;
    font-family: Helvetica, Arial, sans-serif;
    font-size: 9.5pt;
    line-height: 1.5;
    border: 0.75pt solid #475569;
    background-color: #ffffff;
    color: #0f172a;
    box-sizing: border-box;
  }}

{memo_textarea_rows_css}

  td .memo-input,
  td .memo-textarea {{
    margin: 0;
    min-width: 75pt;
  }}

  img {{
    display: block;
    max-width: 100%;
    height: auto;
    margin: 7pt auto;
    border: 0.5pt solid #cbd5e1;
    break-inside: avoid;
  }}
</style>
</head>
<body>
{doc_info_html}
{html_body}
</body>
</html>
"""


def render_html_to_pdf(html_doc: str, base_dir: Path, allowed_image_dir: Path | None) -> bytes:
    """Render HTML document to AcroForm-enabled PDF using strict offline URL fetcher."""
    base_url = base_dir.resolve().as_uri() + "/"
    fetcher = OfflineImageURLFetcher(allowed_image_dir)
    raw_pdf = weasyprint.HTML(
        string=html_doc,
        base_url=base_url,
        url_fetcher=fetcher,
    ).write_pdf(pdf_forms=True)
    return bytes(raw_pdf)
