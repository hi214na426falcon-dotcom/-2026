# このリポジトリについて

Instagram「Unwritten Days」の投稿を、写真を送るだけで制作・予約・投稿するための Claude Code プラグイン。

- 写真・投稿の依頼は `unwritten-days` スキル（`.claude/skills/unwritten-days` → `plugins/unwritten-days/skills/unwritten-days`）に従う。
- **ライブラリ（`library/`）の保存は `ud.py save` だけで行い、main に直接 commit・push してよい（オーナー許可済み）。** それ以外のコード変更は通常どおり作業ブランチで行う。
- `library/` は常に `.gitignore` のまま。`git add -A` などで手動コミットしない。`ud.py save` はリポジトリが非公開と確認できたときだけ保存する。
- 彼女の写真（HER）は公開許可（`permission=granted`）が出るまで投稿・承認しない。
