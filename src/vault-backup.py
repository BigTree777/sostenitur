"""Obsidian Vault の日次アーカイブを作成し, 成功した直近7世代を保持する."""

import fcntl
import os
import re
import subprocess
from datetime import date
from pathlib import Path


def backup_vault(vault, destination):
    """同じ日の初回に Vault 全体を保存し, 完成したアーカイブだけを世代管理する."""
    vault = vault.expanduser().resolve(strict=True)
    destination = destination.resolve(strict=True)
    if not vault.is_dir() or destination.is_relative_to(vault):
        raise ValueError("Vault のディレクトリと, Vault 外の保存先を指定する必要がある.")

    with (destination / ".backup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        archive = destination / f"vault-backup-{date.today().isoformat()}.tar.gz"
        if not archive.exists():
            # 中断後の再実行でも同じ一時ファイルを使い, 完成後にだけ公開する.
            partial = destination / ".vault.tar.gz.partial"
            try:
                with partial.open("wb") as output:
                    subprocess.run(["tar", "-czf", "-", "-C", str(vault), "."],
                                   stdout=output, check=True)
                partial.replace(archive)
            finally:
                partial.unlink(missing_ok=True)

        archives = sorted(path for path in destination.iterdir()
                          if re.fullmatch(r"vault-backup-[0-9]{4}-[0-9]{2}-[0-9]{2}\.tar\.gz", path.name)
                          and path.is_file())
        for expired in archives[:-7]:
            expired.unlink()
        return archive


if __name__ == "__main__":
    print(backup_vault(Path(os.environ["OBSIDIAN_VAULT"]), Path(os.environ["STATE_DIRECTORY"])))
