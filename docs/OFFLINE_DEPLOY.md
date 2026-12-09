# オフライン環境へのコンテナ搬入・運用手順書（Podman）

本システムは **完全オフライン・完全ステートレス** で稼働するように設計されており、コンテナイメージ内に Python ランタイム・依存ライブラリ・日本語フォント（Noto Sans CJK JP / Moralerspace Neon HW）・静的フロントエンド一式をすべて同梱しています。

## 1. オンライン側（ビルド環境・GitHub Actions）での準備

### 方法 A: GitHub からビルド済みイメージをダウンロードする（推奨）

GitHub Actions（`.github/workflows/container-build.yml`）により、`linux/amd64` 向けイメージの自動ビルド・スモーク検証（`NotoSansJP` 静的 TrueType / `/CIDFontType2` 検証）・`xz -9e` 最大圧縮アーカイブ生成（約 60 MB 前後）が行われます。

1. **GitHub Releases から取得（`v*` タグ公開時・推奨）**
   - リポジトリの **Releases** ページから `markdown2pdf-<tag>-linux-amd64.tar.xz` と `markdown2pdf-<tag>-linux-amd64.tar.xz.sha256` をブラウザまたは `curl` で直接ダウンロードします。
2. **GitHub Actions Artifacts から取得（最新 `main` または手動ビルド）**
   - **Actions** → **Build and Distribute Container Image** を開き、`main` push 時または **Run workflow** 手動実行（任意タグ指定可）の完了ページ下部 **Artifacts** から `markdown2pdf-<tag>-linux-amd64`（`.tar.xz` ＋ `.sha256`、保持期間 30 日）をダウンロードします（ZIP を解凍して `.tar.xz` と `.sha256` を取り出してください）。
3. **GitHub Container Registry (GHCR) から取得（オンライン中継サーバーがある場合）**
   ```bash
   podman pull ghcr.io/pose-yamada/markdown2pdf-public:main
   # 圧縮アーカイブとして書き出す場合
   podman save ghcr.io/pose-yamada/markdown2pdf-public:main | xz -9e -T1 > markdown2pdf-main-linux-amd64.tar.xz
   sha256sum markdown2pdf-main-linux-amd64.tar.xz > markdown2pdf-main-linux-amd64.tar.xz.sha256
   ```

### 方法 B: 手元環境でビルド・書き出しする場合

閉域環境と同等のアーキテクチャ（`linux/amd64` 等）を指定してイメージをビルドし、圧縮アーカイブファイル（`.tar.xz`）およびチェックサムを書き出します。

```bash
# 1. コンテナイメージのビルド
podman build --platform linux/amd64 -t markdown2pdf:1.0 -f Containerfile .

# 2. オフライン搬入用 xz 最大圧縮アーカイブへエクスポート
podman save markdown2pdf:1.0 | xz -9e -T1 > markdown2pdf-1.0-linux-amd64.tar.xz

# 3. 搬入前セキュリティスキャン（pip-audit / Trivy）
.venv/bin/pip-audit --skip-editable
trivy image --input markdown2pdf-1.0-linux-amd64.tar.xz --severity HIGH,CRITICAL

# 4. 整合性検証用 SHA-256 ハッシュ生成
sha256sum markdown2pdf-1.0-linux-amd64.tar.xz > markdown2pdf-1.0-linux-amd64.tar.xz.sha256
```

`.tar.xz`（または `.tar`）と `.sha256` を媒体や承認済みファイル転送経路で閉域サーバーへ持ち込みます。

## 2. 閉域環境（オフラインサーバー）でのデプロイ

```bash
# 1. チェックサム検証
sha256sum -c markdown2pdf-1.0-linux-amd64.tar.xz.sha256

# 2. Podman へイメージを読み込み（podman load は .tar.xz を直接読み込み可能）
podman load -i markdown2pdf-1.0-linux-amd64.tar.xz

# 3. ルートFS読み取り専用 + 一時領域メモリ(tmpfs) 制限付きで起動
podman run -d \
  --name markdown2pdf \
  --restart=unless-stopped \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=256m \
  -p 8000:8000 \
  markdown2pdf:1.0
```

> **補足**:
> - Web サーバーとして公開するため、`podman run` 時は `-p 8000:8000` を使用してください（`--network=none` と `-p` は併用できません）。
> - `--read-only` と `--tmpfs /tmp:rw,noexec,nosuid,size=256m` により、リクエストごとの一時展開データはコンテナ再起動や処理終了時に一切残らず、永続ディスクへも書き込まれません。

## 3. 稼働確認

```bash
# ヘルスチェック
curl -sf http://127.0.0.1:8000/health
# 期待出力: {"status":"ok"}
```

### 3.1 内部ログの確認・設定

本コンテナは標準エラー出力（`stderr`）へ構造化ログを出力し、リクエスト単位の相関 ID（`request_id`）および HTTP レスポンスヘッダー `X-Request-ID` を付与します。コンテナ内ファイルへのログ永続化は行わず、手順書本文・メタデータ値・画像ファイル名・パス・URL 本体などの機密情報は `DEBUG` レベルを含め一切出力しません。

| 環境変数 | 設定値 | 既定値 | 用途 |
|---|---|---|---|
| `MD2PDF_LOG_LEVEL` | `DEBUG` / `INFO` / `WARNING` / `ERROR` / `CRITICAL` | `INFO` | 出力ログレベル（各変換フェーズの所要時間は `DEBUG`） |
| `MD2PDF_LOG_FORMAT` | `text` / `json` | `text` | `text`（1行キー値形式）または `json`（JSON Lines 形式） |

```bash
# コンテナのログ確認
podman logs --tail 50 markdown2pdf

# JSON 形式かつ DEBUG レベルで起動したい場合の例
podman run -d \
  --name markdown2pdf \
  --restart=unless-stopped \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=256m \
  -e MD2PDF_LOG_LEVEL=DEBUG \
  -e MD2PDF_LOG_FORMAT=json \
  -p 8000:8000 \
  markdown2pdf:1.0
```

社内端末のブラウザから `http://<サーバーIP>:8000/` へアクセスし、フォルダ D&D または ZIP アップロードで FIX 版 PDF がダウンロードできることを確認してください。

## 4. CLI 単独利用（ネットワーク完全遮断テスト）

サーバーを起動せずコンテナ単体でディレクトリを変換する場合は、`--network=none` を指定できます。

```bash
podman run --rm --network=none \
  -v /path/to/runbook:/in:ro \
  -v /path/to/output:/out:Z \
  markdown2pdf:1.0 md2pdf /in -o /out
```

## 5. 更新・ロールバック手順

```bash
# 新バージョンの読み込み
podman load -i markdown2pdf-1.1.tar

# 旧コンテナの停止・削除
podman stop markdown2pdf && podman rm markdown2pdf

# 新バージョン起動（ロールバック時は :1.0 を指定して再作成）
podman run -d \
  --name markdown2pdf \
  --restart=unless-stopped \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=256m \
  -p 8000:8000 \
  markdown2pdf:1.1
```
