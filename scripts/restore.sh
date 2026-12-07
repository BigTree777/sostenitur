#!/usr/bin/env bash
set -euo pipefail
umask 077

if (( $# != 1 )); then
    echo "使い方: $0 YYYY-MM-DD|アーカイブのパス" >&2
    exit 2
fi
if (( EUID == 0 )); then
    echo "Bot のサービス実行ユーザーで実行すること." >&2
    exit 1
fi

service_user=$(id -un)
unit="sostenitur@${service_user}.service"
script_dir=$(dirname -- "$(realpath -- "$0")")

# 日付を指定した場合は, 実行ユーザーの日次バックアップを選ぶ.
if [[ $1 =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
    archive="/var/lib/vault-backup/$service_user/vault-backup-${1}.tar.gz"
else
    archive=$1
fi
if [[ ! -f "$archive" || ! -r "$archive" ]]; then
    echo "バックアップを読み込めない: $archive" >&2
    exit 1
fi

# Bot と同じ EnvironmentFile の構文でパスを取得する.
configured_vault=$(sudo systemd-run --quiet --wait --pipe --collect \
    --property="User=$service_user" --property=EnvironmentFile=/opt/sostenitur/.env \
    -- /usr/bin/printenv OBSIDIAN_VAULT)
[[ "$configured_vault" == /* ]] || { echo "OBSIDIAN_VAULT に絶対パスが必要である." >&2; exit 1; }
vault=$(realpath -e -- "$configured_vault")
if [[ ! -d "$vault" || "$vault" == / ]]; then
    echo "復元先として使用できない: $vault" >&2
    exit 1
fi

# 同じファイルシステム上で準備し, 一度に1件の復元だけを進める.
parent=$(dirname -- "$vault")
exec {lock_fd}<"$parent"
flock -n "$lock_fd" || { echo "同じディレクトリで別の復元が進行中である." >&2; exit 1; }
work=$(mktemp -d -- "$parent/.vault-restore.XXXXXXXX")
staged="$work/vault"
mkdir -- "$staged"
staged_id=$(stat -c '%d:%i' -- "$staged")
restart_bot=0
finish() {
    local status=$?
    # 交換後は staged が元の Vault を指すため, 終了や割り込みでも削除しない.
    if [[ $(stat -c '%d:%i' -- "$staged") == "$staged_id" ]]; then
        rm -rf -- "$work"
    else
        printf '復元前の Vault: %s\n' "$staged"
    fi
    if (( restart_bot )); then
        sudo systemctl start "$unit" || status=1
    fi
    exit "$status"
}
trap finish EXIT
trap 'exit 1' HUP INT TERM

tar --extract --gzip --no-same-owner --no-same-permissions \
    --file="$archive" --directory="$staged"

# 展開に成功してから Bot を停止し, 古い Vault を作業ディレクトリに持つ Codex も終了させる.
state=$(systemctl show --property=ActiveState --value "$unit")
case "$state" in
    active|activating|reloading)
        restart_bot=1
        sudo systemctl stop "$unit"
        ;;
    inactive|failed) ;;
    *) echo "サービスの状態が変化中である: $state" >&2; exit 1 ;;
esac

/usr/bin/python3 "$script_dir/../src/exchange-directories.py" "$vault" "$staged"
printf '復元した Vault: %s\n' "$vault"
