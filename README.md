# markdown2pdf

IT作業手順書 Markdown → FIX版PDF変換システム。

## 開発環境セットアップ（ローカル `.venv`）

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e ".[dev]"
```

### 開発用コマンド

```bash
# テスト実行
.venv/bin/pytest -v

# Lint・フォーマットチェック（セキュリティルール S/SIM 含む）
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests

# 型チェック（src/ 対象）
.venv/bin/mypy src

# 依存パッケージ・コンテナのセキュリティスキャン
.venv/bin/pip-audit --skip-editable
trivy config --severity HIGH,CRITICAL .
trivy fs --scanners vuln,secret --skip-dirs .venv --severity HIGH,CRITICAL .
podman save localhost/markdown2pdf:dev -o /tmp/img.tar && trivy image --input /tmp/img.tar --severity HIGH,CRITICAL && rm -f /tmp/img.tar

# PoC CLI 変換（サンプル手順書 → output/）
.venv/bin/md2pdf samples/poc -o output

# ローカル開発サーバー起動
.venv/bin/uvicorn markdown2pdf.main:app --reload --host 127.0.0.1 --port 8000
```

## コンテナビルド・実行（Podman）

### GitHub からのビルド済みイメージ取得（Releases / Actions / GHCR）

- **GitHub Releases**（`v*` タグ公開時）: リリース資産の `markdown2pdf-<tag>-linux-amd64.tar.xz` と `.sha256` をダウンロードし、`podman load -i` で直接読み込めます。
- **GitHub Actions Artifacts**（`main` push または Actions 画面から **Run workflow** 手動実行）: ワークフロー **Build and Distribute Container Image** の Artifacts から `markdown2pdf-<tag>-linux-amd64`（`.tar.xz` ＋ `.sha256`）をダウンロードできます。
- **GHCR（GitHub Container Registry）**: `podman pull ghcr.io/pose-yamada/markdown2pdf-public:main`（または `:<tag>`）で取得できます。

### ローカルビルド

```bash
podman build -t markdown2pdf:dev -f Containerfile .
```

### オフライン CLI 変換（PoC）

```bash
podman run --rm --network=none -v "$PWD/samples/poc:/in:ro" -v "$PWD/output:/out:Z" markdown2pdf:dev md2pdf /in -o /out
```

### 起動・ヘルスチェック（Web UI & API）

```bash
podman run --rm --read-only --tmpfs /tmp:rw,noexec,nosuid,size=256m -p 127.0.0.1:8000:8000 markdown2pdf:dev
# ブラウザ: http://127.0.0.1:8000/
# ヘルスチェック:
curl -s http://127.0.0.1:8000/health
```

Web UI（`GET /`）ではフォルダ D&D・ZIP・複数ファイルアップロードに対応し、`POST /api/convert` で FIX 版 PDF を生成します。

### オフライン動作確認（外部通信遮断）

```bash
podman run --rm --network=none markdown2pdf:dev fc-match "Noto Sans JP"
podman run --rm --network=none markdown2pdf:dev fc-match "Moralerspace Neon HW"
```

### 閉域環境への搬入（save / load）

詳細は [閉域環境デプロイ手順書](docs/OFFLINE_DEPLOY.md) を参照してください。

```bash
# ビルド環境側でアーカイブ書き出し
podman save -o markdown2pdf.tar markdown2pdf:dev

# 閉域環境側でイメージ読み込み・起動
podman load -i markdown2pdf.tar
podman run -d --name markdown2pdf --read-only --tmpfs /tmp:rw,noexec,nosuid,size=256m -p 8000:8000 markdown2pdf:dev
```

## Git 初期設定

初回コミット前に Git のユーザー情報を設定してください。

```bash
git config --global user.name "Your Name"
git config --global user.email "you@example.com"
git add .
git commit -m "chore: initialize development environment and Podman container setup"
```

## ライセンス

[LICENSE](./LICENSE)（MIT License）のもとで公開しています。  
なお、コンテナイメージのビルド時にはサードパーティ製フォント（Noto Sans JP / Moralerspace、SIL OFL 1.1）およびシステムライブラリを取得します。
