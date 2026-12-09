# Unwritten Days — 写真を送るだけで投稿まで

Instagram「Unwritten Days」用の Claude Code プラグイン。写真を気軽に送っておくと、Claude が整理して投稿案を作ります。OKを出したものを、**3日に1回**（既定は20:00）GitHub Actions が自動で投稿します。

```
写真を送る ─→ 保存・分析（出所 HER/MY/OUR・GPS除去・比率調整）
              ↓ 溜まったら
           投稿案（英語タイトル・キャプション・楽曲・入る枠）
              ↓「OK」
           予約キュー ─→ GitHub Actions が3日ごとに Instagram へ投稿
                         枠が空きそうなら Issue でお知らせ
```

戦略（Content Strategy v4.0）の圧縮版は [`SKILL.md`](plugins/unwritten-days/skills/unwritten-days/SKILL.md)、文体メモは [`voice.md`](plugins/unwritten-days/skills/unwritten-days/reference/voice.md) にあります。

## 毎日の使い方

- 写真を送り、ひとこと添える：「彼女から。昼に届いた海」「今朝6時、近所の浜で撮った」
- 溜まると投稿案が届く →「OK」「1と3はOK」「12日にして」「2を先に」「ここ直して」
- 彼女の写真は「許可もらえた」と伝えるまで投稿されません
- 「状況は？」でスケジュール・空き枠・カテゴリ比率・許可待ちを確認

## 初期設定（1回だけ）

### 1. このリポジトリを非公開にする（必須）
GitHub アプリでは変更できません。**ブラウザ**（Safari / Chrome）で操作します。
1. ブラウザで GitHub にログインし、`https://github.com/hi214na426falcon-dotcom/-2026/settings` を開く。
2. スマホで画面が崩れる・項目が見つからない場合は、PC版表示に切り替える（Safari：アドレスバーの「ぁあ」→「デスクトップ用Webサイトを表示」／Chrome：「︙」→「PC版サイト」）。
3. ページの一番下「Danger Zone」→「Change repository visibility」の **Change visibility** →「Change to private」。
4. 確認画面で「I want to make this repository private」→「I have read and understand these effects」→「Make this repository private」と進む。リポジトリ名の入力や、パスワード・2段階認証を求められたら従う。

公開のままだとライブラリは保存されません（`ud.py save` が拒否します）。このリポジトリにある他のブランチ（別プロジェクト）も一緒に非公開になり、スターはリセットされます。

### 2. Instagram のアクセストークンを取る
新しく作る Meta アプリでは「Unified Login」という方式になります（Meta 公式の移行ガイドより）。
1. **プロアカウントにする**：Instagram アプリ → 設定 →「アカウントの種類とツール」→ プロアカウントに切り替える（クリエイターでOK）。アカウントは公開にしておく。
2. **ビジネスポートフォリオを作る**：`https://business.facebook.com/` に Facebook アカウントでログインし、ビジネスポートフォリオを作成（名前・自分の名前・メールだけで可）。
3. **アプリを作る**：`https://developers.facebook.com/apps/creation/` で「アプリを作成」。
   - ユースケースは「**Instagramでメッセージとコンテンツを管理**」（Manage messaging & content on Instagram）を選ぶ。
   - ビジネスの選択では、手順2のポートフォリオを選ぶ（後からでも「アプリの設定 → ベーシック」で接続できる）。
4. **Unified Login を設定する**：アプリのダッシュボード →「ユースケース」→「Instagramでメッセージとコンテンツを管理」→「カスタマイズ」→「**API setup with Unified login**」タブ。
   - 「Create new configuration」→「Use this configuration」。トークンの有効期限を選べるなら**無期限**を選ぶ（期限切れの心配がなくなる）。
   - Redirect URL に `https://github.com/` などの https のURLを入れて「Save」。ログインURLは使わないので、何でもかまいません。
5. **トークンを生成する**：同じタブの「Generate access tokens」→「Add account」で自分の Instagram を **Instagram Tester** として招待。
   - ブラウザで instagram.com を開き、設定 →「ウェブサイトのアクセス許可」→「アプリとウェブサイト」→「テスターへの招待」で承認する。
   - ダッシュボードに戻り「**Generate token**」→ ログイン →表示されたトークン（`EAA…` で始まる）をコピー。**一度しか表示されません。**

- 既に古い方式（「API setup with Instagram login」）が使えるアプリなら、そちらのトークン（`IG…` で始まる・60日有効、月2回自動延長）でも動きます。
- どちらのトークンかは自動で判別します。Instagram アカウントIDも自動で調べるので、ほかの設定は要りません。
- Meta の画面名は変わることがあります。見つからないときはスクリーンショットを送ってください。

### 3. 画像の一時置き場（設定不要）
Instagram API は公開URLの画像しか受け取れません。投稿の数十秒だけ、Actions のマシンから Cloudflare の一時トンネル（アカウント不要）で、推測できないURLに画像を出します。Instagram が取得したら閉じます（Actions → Run workflow → `selftest` で確認済み）。
- imgbb の API キーを Secrets の `IMGBB_API_KEY` に登録すると、そちらを優先します（任意。1時間で自動削除）。
- 自分のストレージを使う場合は、`config.json` の `upload_command` にコマンドを書きます。`{file}` を受け取り、最終行に `https://` のURLを出すものです。

### 4. GitHub に Secrets を登録
ブラウザ（スマホは手順1と同じくPC版表示）で `https://github.com/hi214na426falcon-dotcom/-2026/settings/secrets/actions/new` を開き、Name と Secret を入れて「Add secret」。
| 名前 | 内容 |
|---|---|
| `IG_ACCESS_TOKEN` | 手順2のトークン（`EAA…` または `IG…`） |
| `IMGBB_API_KEY`（任意） | imgbb のキー（手順3） |
| `UD_SECRETS_PAT`（任意） | このリポジトリの Secrets 書き込み権限だけを持つ fine-grained PAT。トークン延長で新しいトークンが発行されたときに自動で差し替えます |

トークンは GitHub Secrets にだけ置きます。会話には貼らないでください。

### 5. main に反映して動作確認
このブランチを main にマージしたら、Actions → **Unwritten Days → Run workflow**：
1. `doctor`：Instagram に接続できるか確認
2. `sync`：既存の投稿を履歴として取り込む（PAGE番号の続きと、過去のキャプションの書式合わせに使います）

その後 Claude に「初期設定の続きをして」と送れば、取り込んだ投稿の分類とキャプション書式の調整をします。

## 写真の送り方
- **Claude アプリ（このリポジトリのセッション）**：画像をファイルとして添付する。
- **Discord**：Discord プラグイン（`/discord:configure` でボットトークンを設定）を使うセッションで、ボットに画像を送る。
- **ローカルの Claude Code**：このリポジトリで `claude` を起動するとスキルが自動で読み込まれます。別の場所で使う場合は `/plugin marketplace add hi214na426falcon-dotcom/-2026` → `/plugin install unwritten-days@unwritten-days`。

## 仕組み

| 場所 | 中身 |
|---|---|
| `plugins/unwritten-days/` | プラグイン本体（スキル・`scripts/ud.py`） |
| `.claude/skills/unwritten-days` | 上のスキルへのリンク（このリポジトリのセッションで自動読み込み） |
| `library/`（main のみ） | `db.json`（写真・投稿）、`config.json`、`photos/originals`（元画像）、`photos/public`（GPS除去・比率調整済み）、`events/`（Actions の投稿記録） |
| `.github/workflows/unwritten-days.yml` | 毎時（日本時間 8〜23時）：予約時刻を過ぎた投稿を1件公開／次の枠が36時間以内に空いていれば Issue。月2回：トークン延長 |

- **写真ごとの記録**：写真ID・出所（HER/MY/OUR）・撮影日・受信日・説明・本人の言葉・関連PAGE・使用許可・公開ステータス・エピソード。写真だけで検索できます（`ud.py search`）。
- **安全装置**：`library/` は常に `.gitignore`。`ud.py save` は、非公開を確認できたときだけ main に保存します。投稿に使うのは EXIF/GPS を除去した公開用画像だけです。HER の写真や人が写った写真は、許可が出るまで承認できません。前回の投稿から48時間以内は、自動で次を出しません（日時を固定した投稿は除く）。
- **ページ番号**：投稿した瞬間に確定します（`PAGE 012` のように）。順番を入れ替えても番号は崩れません。
- **音楽**：Instagram API ではフィード投稿に音楽を付けられないため、キャプションに `♪ 曲名 — アーティスト` として入れます。

## 設定（`library/config.json`）
`cadence_days`（投稿間隔・日）、`post_time`（投稿時刻）、`min_gap_hours`、`caption_template`、`hashtags`、`show_view_label`、`fit_mode`（`auto`/`crop`/`pad`）、`pad_color`、`timezone`（既定 `Asia/Tokyo`）。

## コマンド（Claude が使います）
`ud.py init | ingest | update-photo | search | show | status | draft | update-post | approve | reorder | reflow | slot-check | publish | publish-due | sync | pull | save | dispatch | refresh-token | doctor`（`-h` で詳細）
