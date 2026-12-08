#!/usr/bin/env bash
set -euo pipefail

# 実行者を Bot の実行ユーザーにするため, スクリプト自体は一般ユーザーで起動する.
if (( EUID == 0 )); then
    echo "Codex を認証した一般ユーザーで実行すること. システムへの登録には sudo を使用する." >&2
    exit 1
fi

cd /opt/sostenitur
if [[ ! -r .env ]]; then
    echo "README の手順に従って .env を用意すること." >&2
    exit 1
fi
if [[ ! -f config/codex_instructions.txt || ! -r config/codex_instructions.txt ]]; then
    echo "README の手順に従って, 読み取り可能な config/codex_instructions.txt を用意すること." >&2
    exit 1
fi

# systemd の ExecStart が使う /opt/sostenitur/.venv に依存関係を同期する.
uv sync

service_user=$(id -un)
# テンプレートユニットをシステムに登録し, systemd に読み込ませる.
sudo install -m 0644 -t /etc/systemd/system/ \
    deploy/sostenitur@.service deploy/vault-backup@.service deploy/vault-backup@.timer
sudo systemctl daemon-reload
# 初回バックアップが成功してから, 同じユーザーの日次タイマーと Bot を起動する.
sudo systemctl start "vault-backup@${service_user}.service"
sudo systemctl enable --now "vault-backup@${service_user}.timer" "sostenitur@${service_user}.service"
