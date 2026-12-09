FROM docker.io/library/python:3.12-alpine

ARG MORALERSPACE_VERSION=v2.0.0
ARG NOTO_SANS_CJK_TAG=Sans2.004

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

RUN python3 -c "import os, pathlib, tempfile, urllib.request, zipfile; \
noto_dir = pathlib.Path('/usr/share/fonts/noto-sans-jp'); \
noto_dir.mkdir(parents=True, exist_ok=True); \
noto_base = 'https://raw.githubusercontent.com/notofonts/noto-cjk/${NOTO_SANS_CJK_TAG}/Sans/SubsetOTF/JP'; \
[(urllib.request.urlretrieve(f'{noto_base}/{f}', noto_dir / f), os.chmod(noto_dir / f, 0o644)) for f in ('NotoSansJP-Regular.otf', 'NotoSansJP-Bold.otf')]; \
ms_dir = pathlib.Path('/usr/share/fonts/moralerspace'); \
ms_dir.mkdir(parents=True, exist_ok=True); \
ms_url = 'https://github.com/yuru7/moralerspace/releases/download/${MORALERSPACE_VERSION}/MoralerspaceHW_${MORALERSPACE_VERSION}.zip'; \
tmp = tempfile.NamedTemporaryFile(suffix='.zip', delete=False); \
tmp_path = tmp.name; \
tmp.close(); \
urllib.request.urlretrieve(ms_url, tmp_path); \
wanted = {'MoralerspaceNeonHW-Regular.ttf', 'MoralerspaceNeonHW-Bold.ttf'}; \
zf = zipfile.ZipFile(tmp_path); \
matched = [m for m in zf.namelist() if os.path.basename(m) in wanted]; \
assert len(matched) == len(wanted), f'Missing Moralerspace fonts: {matched}'; \
[(Path := ms_dir / os.path.basename(m), Path.write_bytes(zf.read(m)), os.chmod(Path, 0o644)) for m in matched]; \
zf.close(); \
os.unlink(tmp_path)" && \
    printf '%s\n' \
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
