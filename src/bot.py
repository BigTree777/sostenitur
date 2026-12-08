"""Discord の DM を受け付け, Codex の回答やコマンドの結果を同じ DM に返す."""

import asyncio
import logging
import os
import shutil
import sqlite3
from collections import deque
from contextlib import suppress
from pathlib import Path

import aiohttp
import discord

from assistant_core import Assistant, RequestRejected, TurnFailed
from reminders import Reminders


async def main():
    """環境変数から Bot を構成し, Discord に接続する.

    DM の処理と並行してリマインダーを配信する。終了時には配信タスクを停止し、
    予約データベースと Codex 子プロセスを閉じる。
    """
    user_id = int(os.environ["DISCORD_USER_ID"])
    token = os.environ.pop("DISCORD_BOT_TOKEN")
    executable = shutil.which(os.environ.get("CODEX_BIN", "codex"))
    if not executable or not token:
        raise ValueError("CODEX_BIN と DISCORD_BOT_TOKEN を確認してください")
    state_dir = Path(os.environ.get("STATE_DIRECTORY", Path.home() / ".local/state/sostenitur"))
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    reminders = Reminders(state_dir / "reminders.sqlite3", user_id,
                          os.environ.get("REMINDER_TIMEZONE", "Asia/Tokyo"))
    assistant = Assistant(os.environ["OBSIDIAN_VAULT"], executable, reminders)
    intents = discord.Intents.none()
    intents.dm_messages = True
    client = discord.Client(intents=intents, allowed_mentions=discord.AllowedMentions.none())
    delivery = asyncio.Lock()
    delivered_ids = deque(maxlen=12)

    async def send_reminder(text, reminder_id):
        """許可された利用者の DM に通知を送る。再試行時も同じ予約 ID から送信識別子を作る。"""
        channel = await client.create_dm(discord.Object(id=user_id))
        await channel.send(text, nonce=f"reminder-{reminder_id}")

    async def notify_reminders():
        """Discord 接続中は5秒間隔で配信対象を確認し、通信や DB 操作の失敗時は60秒後に再試行する。"""
        while True:
            if client.is_ready():
                try:
                    await reminders.deliver_due(send_reminder)
                except (discord.HTTPException, aiohttp.ClientError, OSError, sqlite3.Error):
                    logging.exception("Reminder delivery failed")
                    await asyncio.sleep(60)
                    continue
            await asyncio.sleep(5)

    @client.event
    async def on_message(message):
        """許可された利用者の DM を1件ずつ処理し, 長い返信は分割して送る.

        返信を送り終えるまでロックを保持し, 次の依頼が先に会話を進めるのを防ぐ.
        直近の配信済みメッセージ ID を照合し, 同じ DM の再処理を防ぐ.
        /reminders には予約データベースから直接応答する。
        """
        if (not isinstance(message.channel, discord.DMChannel)
                or message.author.id != user_id or message.author.bot
                or message.webhook_id or not message.content.strip()):
            return
        async with delivery:
            if message.id in delivered_ids:
                return
            async with message.channel.typing():
                try:
                    answer = reminders.command(message.content)
                    if answer is None:
                        answer = await assistant.reply(message.content, message.id, message.created_at)
                except sqlite3.Error:
                    logging.exception("Reminder command failed")
                    answer = "リマインダーの保存先にアクセスできませんでした。"
                except (TurnFailed, RequestRejected) as exc:
                    logging.warning("Codex request failed for message %d: %s", message.id, exc)
                    answer = str(exc)
                except asyncio.TimeoutError:
                    logging.exception("Codex request timed out")
                    answer = "Codex の応答待ちがタイムアウトしました。"
                except ConnectionError:
                    logging.exception("Codex connection lost")
                    answer = "Codex App Server との接続が切れました。"
                except (OSError, RuntimeError, ValueError, KeyError):
                    logging.exception("Codex request failed for message %d", message.id)
                    answer = "回答を取得できませんでした。ノートの変更状況はVaultで、リマインダーの登録状況は /reminders で確認できます。"
            for start in range(0, len(answer), 1900):
                await message.channel.send(answer[start:start + 1900])
            delivered_ids.append(message.id)

    try:
        async with client:
            notifications = asyncio.create_task(notify_reminders())
            try:
                await client.start(token)
            finally:
                notifications.cancel()
                with suppress(asyncio.CancelledError):
                    await notifications
    finally:
        reminders.db.close()
        await assistant.close()


if __name__ == "__main__":
    discord.utils.setup_logging()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
