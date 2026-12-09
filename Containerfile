FROM docker.io/library/python:3.12-alpine AS font-builder

ARG MORALERSPACE_VERSION=v2.0.0
ARG NOTO_SANS_CJK_TAG=Sans2.004
ARG NOTO_SANS_JP_VF_SHA256=f4b373b226668ee33a6e54b02823dcd2d1209f17159f777421ae8c2275160369

RUN pip install --no-cache-dir fonttools==4.69.1

RUN printf '%s\n' \
      'import hashlib, os, pathlib, tempfile, urllib.request, zipfile' \
      'from fontTools.ttLib import TTFont' \
      'from fontTools.varLib.instancer import instantiateVariableFont' \
      '' \
      'tag = os.environ["NOTO_SANS_CJK_TAG"]' \
      'expected_sha = os.environ["NOTO_SANS_JP_VF_SHA256"]' \
      'vf_url = f"https://raw.githubusercontent.com/notofonts/noto-cjk/{tag}/Sans/Variable/TTF/Subset/NotoSansJP-VF.ttf"' \
      'noto_dir = pathlib.Path("/fonts/noto-sans-jp")' \
      'noto_dir.mkdir(parents=True, exist_ok=True)' \
      '' \
      'with tempfile.NamedTemporaryFile(suffix=".ttf", delete=False) as tmp:' \
      '    vf_path = pathlib.Path(tmp.name)' \
      'try:' \
      '    urllib.request.urlretrieve(vf_url, vf_path)' \
      '    actual_sha = hashlib.sha256(vf_path.read_bytes()).hexdigest()' \
      '    assert actual_sha == expected_sha, f"NotoSansJP-VF SHA256 mismatch: {actual_sha}"' \
      '    for label, wght in (("Regular", 400), ("Bold", 700)):' \
      '        font = TTFont(vf_path)' \
      '        static = instantiateVariableFont(font, {"wght": wght}, inplace=True, updateFontNames=True)' \
      '        static["name"].names = [' \
      '            r for r in static["name"].names' \
      '            if not (r.nameID in (2, 4, 17) and r.langID != 0x0409)' \
      '        ]' \
      '        assert "glyf" in static, f"Missing glyf table in {label}"' \
      '        for bad_tbl in ("fvar", "gvar", "CFF ", "CFF2"):' \
      '            assert bad_tbl not in static, f"Unexpected table {bad_tbl} in {label}"' \
      '        out_path = noto_dir / f"NotoSansJP-{label}.ttf"' \
      '        static.save(out_path)' \
      '        os.chmod(out_path, 0o644)' \
      'finally:' \
      '    vf_path.unlink(missing_ok=True)' \
      '' \
      'ms_ver = os.environ["MORALERSPACE_VERSION"]' \
      'ms_dir = pathlib.Path("/fonts/moralerspace")' \
      'ms_dir.mkdir(parents=True, exist_ok=True)' \
      'ms_url = f"https://github.com/yuru7/moralerspace/releases/download/{ms_ver}/MoralerspaceHW_{ms_ver}.zip"' \
      'with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:' \
      '    ms_path = pathlib.Path(tmp.name)' \
      'try:' \
      '    urllib.request.urlretrieve(ms_url, ms_path)' \
      '    wanted = {"MoralerspaceNeonHW-Regular.ttf", "MoralerspaceNeonHW-Bold.ttf"}' \
      '    with zipfile.ZipFile(ms_path) as zf:' \
      '        matched = [m for m in zf.namelist() if os.path.basename(m) in wanted]' \
      '        assert len(matched) == len(wanted), f"Missing Moralerspace fonts: {matched}"' \
      '        for member in matched:' \
      '            out_path = ms_dir / os.path.basename(member)' \
      '            out_path.write_bytes(zf.read(member))' \
      '            os.chmod(out_path, 0o644)' \
      'finally:' \
      '    ms_path.unlink(missing_ok=True)' \
    > /tmp/build_fonts.py && \
    python3 /tmp/build_fonts.py && \
    rm -f /tmp/build_fonts.py

FROM docker.io/library/python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MD2PDF_LOG_LEVEL=INFO \
    MD2PDF_LOG_FORMAT=text

RUN apk add --no-cache \
    pango \
    harfbuzz \
    harfbuzz-subset \
    fontconfig \
    glib \
    libffi \
    libstdc++ \
    shared-mime-info \
    ca-certificates \
    font-liberation

COPY --from=font-builder /fonts/noto-sans-jp /usr/share/fonts/noto-sans-jp
COPY --from=font-builder /fonts/moralerspace /usr/share/fonts/moralerspace

RUN printf '%s\n' \
      '<?xml version="1.0"?>' \
      '<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">' \
      '<fontconfig>' \
      '  <alias>' \
      '    <family>Noto Sans CJK JP</family>' \
      '    <accept>' \
      '      <family>Noto Sans JP</family>' \
      '    </accept>' \
      '  </alias>' \
      '</fontconfig>' > /etc/fonts/conf.d/65-noto-sans-jp.conf && \
    chmod 0644 /etc/fonts/conf.d/65-noto-sans-jp.conf && \
    fc-cache -fv

RUN adduser -D -s /sbin/nologin app

WORKDIR /app

COPY pyproject.toml ./
COPY src/ ./src/

RUN pip install --no-cache-dir .

USER app

EXPOSE 8000

CMD ["uvicorn", "markdown2pdf.main:app", "--host", "0.0.0.0", "--port", "8000"]
