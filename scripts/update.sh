#!/usr/bin/env bash
set -euo pipefail

if (( EUID == 0 )); then
    echo "Bot のサービス実行ユーザーで実行してください。" >&2
    exit 1
fi

service_user=$(id -un)
bot="sostenitur@${service_user}.service"
timer="vault-backup@${service_user}.timer"

# 実行したシェルの現在地にかかわらず、systemd が起動に使う配置先を更新する。
project=$(systemctl show --property=WorkingDirectory --value "$bot")
if [[ -z "$project" || "$project" == / ]]; then
    echo "$bot の配置先を取得できません。初回の導入には scripts/setup.sh を使用してください。" >&2
    exit 1
fi
cd -- "$project"
exec {lock_fd}<.
flock -n "$lock_fd" || { echo "別の更新が進行中です。" >&2; exit 1; }
sudo -v

# Git で配置した場合は追跡ブランチから早送りする。配布物をコピーした場合は配置済みのソースを使う。
if [[ -e .git ]]; then
    git fetch
    git merge --ff-only --no-overwrite-ignore '@{upstream}'
fi
if [[ ! -f .env ]]; then
    echo "$project/.env が見つかりません。README のセットアップ手順を確認してください。" >&2
    exit 1
fi
instructions=config/codex_instructions.txt
if [[ ! -e "$instructions" ]]; then
    cp -n -- "$instructions.example" "$instructions"
fi
if [[ ! -f "$instructions" || ! -r "$instructions" ]]; then
    echo "$instructions をサービス実行ユーザーが読み込めません。" >&2
    exit 1
fi

# 再起動する前に、サービスと同じ仮想環境で依存関係とテストを確認する。
UV_PROJECT_ENVIRONMENT="$PWD/.venv" uv sync --locked
.venv/bin/python -m unittest discover -s tests -v

sudo install -m 0644 -t /etc/systemd/system/ \
    deploy/sostenitur@.service deploy/vault-backup@.service deploy/vault-backup@.timer
sudo systemctl daemon-reload
sudo systemctl try-restart "$timer"
sudo systemctl restart "$bot"
systemctl is-active --quiet "$bot"
printf '%s を再起動し、active 状態を確認しました。\n' "$bot"
