---
doc_id: "OPS-SV-001"
title: "本番サーバー正常性確認手順書"
version: "1.0"
confidentiality: "〇〇株式会社 Confidential Only"
author: "山田太郎"
reviewer: "鈴木花子"
revised_at: "2026-12-05"
environment: "本番"
system: "基幹APIサーバー"
change_ticket: "CHG-2026-0123"
downtime: "なし"
---

# 事前確認

> [!NOTE]
> 本手順書はオフライン端末の Adobe Acrobat Reader 上で実施してください。

> [!WARNING]
> コマンドの実行対象ホスト誤りに注意してください。必ずプロンプトを確認すること。

> [!CAUTION]
> [本番環境では再起動コマンドを絶対に実行しないこと]{.red}。

## 正常性を確認する

- `uname -n; id`
  - [ ] ホスト名が＊＊＊であること
  - [ ] ユーザー名が＊＊＊であること
- `df -h`
  - [ ] ディスクスペースに20％以上の空きがあること（出力例が複数行に渡って折り返される場合でも、インデントが揃って視認できることを確認する）

### 実行コマンド例

```bash
uname -n
id
df -h /var/log
```

## 画面・構成確認

![対象サーバー構成イメージ](image/image01.jpg)

- 構成図のネットワーク経路を確認する
  - [ ] 管理セグメントからの疎通経路が図と一致していること
