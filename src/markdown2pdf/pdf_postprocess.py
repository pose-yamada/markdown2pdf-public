"""pikepdf post-processing: AcroForm configuration, Adobe JS injection, and permissions."""

import io
import logging
import re
import secrets

import pikepdf

from markdown2pdf.logging_config import log_event

logger = logging.getLogger(__name__)

_CHK_NAME_RE = re.compile(r"^chk_(\d+)$")
_TIME_NAME_RE = re.compile(r"^time_(\d+)$")
_MEMO_INPUT_NAME_RE = re.compile(r"^memo_input_(\d+)$")
_MEMO_TEXTAREA_NAME_RE = re.compile(r"^memo_textarea_(\d+)$")
_FF_READONLY = 1
_FF_MULTILINE = 1 << 12  # 4096

_TEXT_FIELD_SPECS: dict[str, tuple[int, int, str]] = {
    "exec_date": (10, 1, "/Helv 9.5 Tf 0 g"),
    "exec_operator": (40, 0, "/JaGothic 9.5 Tf 0 g"),
    "exec_checker": (40, 0, "/JaGothic 9.5 Tf 0 g"),
}


def _build_checkbox_js(task_num: int) -> str:
    """Build Adobe Acrobat JavaScript for MouseUp (/U) on chk_{n}."""
    return (
        "(function () {\n"
        f'  var tf = this.getField("time_{task_num}");\n'
        "  if (!tf) { return; }\n"
        "  var val = event.target.value;\n"
        '  if (val && val !== "Off") {\n'
        '    var raw = tf.valueAsString || String(tf.value || "");\n'
        '    var current = raw.replace(/^\\s+|\\s+$/g, "");\n'
        '    if (current === "") {\n'
        "      var d = new Date();\n"
        '      var hh = ("0" + d.getHours()).slice(-2);\n'
        '      var mm = ("0" + d.getMinutes()).slice(-2);\n'
        '      tf.value = hh + ":" + mm;\n'
        "    }\n"
        "  } else {\n"
        '    tf.value = "";\n'
        "  }\n"
        "})();"
    )


def _resolve_field_name(widget: pikepdf.Dictionary) -> str | None:
    """Resolve field name /T from widget itself or its /Parent chain."""
    if "/T" in widget:
        return str(widget["/T"])
    parent = widget.get("/Parent")
    while isinstance(parent, pikepdf.Dictionary):
        if "/T" in parent:
            return str(parent["/T"])
        parent = parent.get("/Parent")
    return None


def _normalize_rect(widget: pikepdf.Dictionary) -> None:
    """Normalize widget /Rect to standard [llx, lly, urx, ury] PDF coordinate order."""
    rect = widget.get("/Rect")
    if rect is None or len(rect) != 4:
        return
    x1, y1, x2, y2 = rect[0], rect[1], rect[2], rect[3]
    widget[pikepdf.Name("/Rect")] = pikepdf.Array(
        [min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)]
    )


def _build_japanese_gothic_font(pdf: pikepdf.Pdf) -> pikepdf.Object:
    """Create indirect Type0 HeiseiKakuGo-W5 CIDFont for offline Japanese AcroForm input."""
    descriptor = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name("/FontDescriptor"),
            FontName=pikepdf.Name("/HeiseiKakuGo-W5"),
            Flags=4,
            FontBBox=pikepdf.Array([-92, -250, 1010, 922]),
            ItalicAngle=0,
            Ascent=857,
            Descent=-143,
            CapHeight=737,
            StemV=93,
        )
    )
    cid_font = pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name("/Font"),
            Subtype=pikepdf.Name("/CIDFontType0"),
            BaseFont=pikepdf.Name("/HeiseiKakuGo-W5"),
            DW=1000,
            CIDSystemInfo=pikepdf.Dictionary(
                Registry=pikepdf.String("Adobe"),
                Ordering=pikepdf.String("Japan1"),
                Supplement=2,
            ),
            FontDescriptor=descriptor,
        )
    )
    return pdf.make_indirect(
        pikepdf.Dictionary(
            Type=pikepdf.Name("/Font"),
            Subtype=pikepdf.Name("/Type0"),
            BaseFont=pikepdf.Name("/HeiseiKakuGo-W5-UniJIS-UTF16-H"),
            Encoding=pikepdf.Name("/UniJIS-UTF16-H"),
            DescendantFonts=pikepdf.Array([cid_font]),
        )
    )


def _apply_text_field_props(
    target: pikepdf.Dictionary,
    *,
    max_len: int | None,
    alignment: int,
    da: str,
    multiline: bool,
) -> None:
    """Apply editable /Ff flags, /MaxLen, /Q, and /DA to a text field dictionary."""
    flags = int(target.get("/Ff", 0)) & ~_FF_READONLY
    if multiline:
        flags |= _FF_MULTILINE
    else:
        flags &= ~_FF_MULTILINE
    target[pikepdf.Name("/Ff")] = flags

    if max_len is not None:
        target[pikepdf.Name("/MaxLen")] = max_len
    elif "/MaxLen" in target:
        del target["/MaxLen"]

    target[pikepdf.Name("/Q")] = alignment
    target[pikepdf.Name("/DA")] = pikepdf.String(da)


def _configure_text_field(
    widget: pikepdf.Dictionary,
    *,
    max_len: int | None,
    alignment: int,
    da: str,
    multiline: bool = False,
) -> None:
    """Configure an editable AcroForm text widget and its parent field if separated."""
    _apply_text_field_props(
        widget, max_len=max_len, alignment=alignment, da=da, multiline=multiline
    )

    parent = widget.get("/Parent")
    if isinstance(parent, pikepdf.Dictionary) and "/FT" in parent:
        _apply_text_field_props(
            parent, max_len=max_len, alignment=alignment, da=da, multiline=multiline
        )

    if "/AP" in widget:
        del widget["/AP"]


def _configure_checkbox_field(pdf: pikepdf.Pdf, widget: pikepdf.Dictionary, task_num: int) -> None:
    """Ensure /AP /N /Off exists and attach MouseUp (/AA /U) JavaScript to chk_{n}."""
    ap = widget.get("/AP")
    if isinstance(ap, pikepdf.Dictionary):
        n_dict = ap.get("/N")
        if isinstance(n_dict, pikepdf.Dictionary) and "/on" in n_dict and "/Off" not in n_dict:
            on_stream = n_dict["/on"]
            bbox = on_stream.get("/BBox", pikepdf.Array([0, 0, 11, 11]))
            off_stream = pikepdf.Stream(
                pdf,
                b"",
                Type=pikepdf.Name("/XObject"),
                Subtype=pikepdf.Name("/Form"),
                BBox=pikepdf.Array(list(bbox)),
            )
            n_dict[pikepdf.Name("/Off")] = off_stream

    action = pikepdf.Dictionary(
        S=pikepdf.Name("/JavaScript"),
        JS=pikepdf.String(_build_checkbox_js(task_num)),
    )
    aa = widget.get("/AA")
    if aa is None or not isinstance(aa, pikepdf.Dictionary):
        aa = pikepdf.Dictionary()
    aa[pikepdf.Name("/U")] = action
    widget[pikepdf.Name("/AA")] = aa


def _extract_tf_keys(stream_obj: pikepdf.Object | pikepdf.Page) -> set[str]:
    """Extract font resource keys referenced by Tf operators in a content stream."""
    keys: set[str] = set()
    for instruction in pikepdf.parse_content_stream(stream_obj):
        if (
            isinstance(instruction, pikepdf.ContentStreamInstruction)
            and str(instruction.operator) == "Tf"
            and instruction.operands
        ):
            keys.add(str(instruction.operands[0]))
    return keys


def _record_font_usage(
    resources: pikepdf.Dictionary,
    keys: set[str],
    resources_by_objgen: dict[tuple[int, int], pikepdf.Dictionary],
    used_by_objgen: dict[tuple[int, int], set[str]],
) -> None:
    """Track font keys against indirect Resources dictionaries."""
    if resources.objgen != (0, 0):
        resources_by_objgen.setdefault(resources.objgen, resources)
        used_by_objgen.setdefault(resources.objgen, set()).update(keys)


def _walk_xobjects(
    resources: pikepdf.Dictionary,
    resources_by_objgen: dict[tuple[int, int], pikepdf.Dictionary],
    used_by_objgen: dict[tuple[int, int], set[str]],
    visited_streams: set[tuple[int, int]],
) -> set[str]:
    """Recursively inspect Form XObjects and return keys used on direct parent resources."""
    inherited_keys: set[str] = set()
    xobjects = resources.get("/XObject")
    if not isinstance(xobjects, pikepdf.Dictionary):
        return inherited_keys

    for xobj in xobjects.values():
        if not isinstance(xobj, pikepdf.Stream):
            continue
        if xobj.get("/Subtype") != pikepdf.Name("/Form"):
            continue
        if xobj.objgen != (0, 0):
            if xobj.objgen in visited_streams:
                continue
            visited_streams.add(xobj.objgen)

        own_res = xobj.get("/Resources")
        target_res = own_res if isinstance(own_res, pikepdf.Dictionary) else resources
        stream_keys = _extract_tf_keys(xobj)
        child_keys = _walk_xobjects(
            target_res, resources_by_objgen, used_by_objgen, visited_streams
        )
        all_keys = stream_keys | child_keys

        if target_res.objgen != (0, 0):
            _record_font_usage(target_res, all_keys, resources_by_objgen, used_by_objgen)
        elif not isinstance(own_res, pikepdf.Dictionary):
            inherited_keys.update(all_keys)

    return inherited_keys


def _prune_unused_page_fonts(pdf: pikepdf.Pdf) -> int:
    """Remove unreferenced page/AP font resources (e.g. unused DejaVu-Sans) from PDF."""
    resources_by_objgen: dict[tuple[int, int], pikepdf.Dictionary] = {}
    used_by_objgen: dict[tuple[int, int], set[str]] = {}
    visited_streams: set[tuple[int, int]] = set()
    direct_page_used: list[tuple[pikepdf.Dictionary, set[str]]] = []

    for page in pdf.pages:
        page_res = page.get("/Resources")
        if isinstance(page_res, pikepdf.Dictionary):
            page_keys = _extract_tf_keys(page)
            child_keys = _walk_xobjects(
                page_res, resources_by_objgen, used_by_objgen, visited_streams
            )
            combined = page_keys | child_keys
            if page_res.objgen != (0, 0):
                _record_font_usage(page_res, combined, resources_by_objgen, used_by_objgen)
            else:
                direct_page_used.append((page_res, combined))

        for annot in page.get("/Annots", []):
            ap = annot.get("/AP")
            if not isinstance(ap, pikepdf.Dictionary):
                continue
            for ap_key in ("/N", "/R", "/D"):
                entry = ap.get(ap_key)
                streams: list[pikepdf.Stream] = []
                if isinstance(entry, pikepdf.Stream):
                    streams.append(entry)
                elif isinstance(entry, pikepdf.Dictionary):
                    streams.extend(v for v in entry.values() if isinstance(v, pikepdf.Stream))

                for st in streams:
                    st_res = st.get("/Resources")
                    target_res = st_res if isinstance(st_res, pikepdf.Dictionary) else page_res
                    if not isinstance(target_res, pikepdf.Dictionary):
                        continue
                    st_keys = _extract_tf_keys(st) | _walk_xobjects(
                        target_res, resources_by_objgen, used_by_objgen, visited_streams
                    )
                    if target_res.objgen != (0, 0):
                        _record_font_usage(target_res, st_keys, resources_by_objgen, used_by_objgen)

    pruned_count = 0
    for objgen, res in resources_by_objgen.items():
        fonts = res.get("/Font")
        if isinstance(fonts, pikepdf.Dictionary):
            used = used_by_objgen.get(objgen, set())
            for key in list(fonts.keys()):
                if str(key) not in used:
                    del fonts[key]
                    pruned_count += 1

    for res, used in direct_page_used:
        fonts = res.get("/Font")
        if isinstance(fonts, pikepdf.Dictionary):
            for key in list(fonts.keys()):
                if str(key) not in used:
                    del fonts[key]
                    pruned_count += 1

    pdf.remove_unreferenced_resources()
    return pruned_count


def postprocess_pdf(raw_pdf: bytes, *, owner_password: str | None = None) -> bytes:
    """Apply AcroForm /DR isolation, field configs, Adobe JS, and FIX PDF permissions."""
    with pikepdf.open(io.BytesIO(raw_pdf)) as pdf:
        page_count = len(pdf.pages)
        checkbox_count = 0
        time_field_count = 0
        meta_field_count = 0
        memo_input_count = 0
        memo_textarea_count = 0

        acro = pdf.Root.get("/AcroForm")
        has_acroform = isinstance(acro, pikepdf.Dictionary)
        if isinstance(acro, pikepdf.Dictionary):
            acro[pikepdf.Name("/NeedAppearances")] = True

            helv = pdf.make_indirect(
                pikepdf.Dictionary(
                    Type=pikepdf.Name("/Font"),
                    Subtype=pikepdf.Name("/Type1"),
                    BaseFont=pikepdf.Name("/Helvetica"),
                    Encoding=pikepdf.Name("/WinAnsiEncoding"),
                )
            )
            ja_gothic = _build_japanese_gothic_font(pdf)
            # Assign a fresh /DR dictionary so page /Resources fonts stay untouched.
            acro[pikepdf.Name("/DR")] = pikepdf.Dictionary(
                Font=pikepdf.Dictionary(Helv=helv, JaGothic=ja_gothic)
            )

            for page in pdf.pages:
                for annot in page.get("/Annots", []):
                    if not isinstance(annot, pikepdf.Dictionary) or annot.get(
                        "/Subtype"
                    ) != pikepdf.Name("/Widget"):
                        continue
                    _normalize_rect(annot)
                    name = _resolve_field_name(annot)
                    if not name:
                        continue

                    if _TIME_NAME_RE.match(name):
                        _configure_text_field(annot, max_len=5, alignment=1, da="/Helv 9 Tf 0 g")
                        time_field_count += 1
                    elif name in _TEXT_FIELD_SPECS:
                        max_len, alignment, da = _TEXT_FIELD_SPECS[name]
                        _configure_text_field(annot, max_len=max_len, alignment=alignment, da=da)
                        meta_field_count += 1
                    elif _MEMO_INPUT_NAME_RE.match(name):
                        _configure_text_field(
                            annot,
                            max_len=None,
                            alignment=0,
                            da="/JaGothic 9.5 Tf 0 g",
                            multiline=False,
                        )
                        memo_input_count += 1
                    elif _MEMO_TEXTAREA_NAME_RE.match(name):
                        _configure_text_field(
                            annot,
                            max_len=None,
                            alignment=0,
                            da="/JaGothic 9.5 Tf 0 g",
                            multiline=True,
                        )
                        memo_textarea_count += 1
                    elif chk_match := _CHK_NAME_RE.match(name):
                        _configure_checkbox_field(pdf, annot, int(chk_match.group(1)))
                        checkbox_count += 1
        else:
            log_event(logger, logging.WARNING, "acroform_missing", pages=page_count)

        pruned_fonts = _prune_unused_page_fonts(pdf)
        log_event(
            logger,
            logging.DEBUG,
            "pdf_postprocess_details",
            pages=page_count,
            checkbox_widgets=checkbox_count,
            time_widgets=time_field_count,
            meta_widgets=meta_field_count,
            memo_input_widgets=memo_input_count,
            memo_textarea_widgets=memo_textarea_count,
            pruned_fonts=pruned_fonts,
            has_acroform=has_acroform,
            custom_owner_password=owner_password is not None,
        )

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
        owner = owner_password if owner_password is not None else secrets.token_urlsafe(32)
        encryption = pikepdf.Encryption(owner=owner, user="", allow=permissions)

        out_buf = io.BytesIO()
        pdf.save(out_buf, encryption=encryption)
        return out_buf.getvalue()
