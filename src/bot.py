"""Discord の DM を受け付け, Codex の回答やコマンドの結果を同じ DM に返す."""

import asyncio
import logging
import os
import shutil
from collections import deque

import discord

from assistant_core import Assistant


async def main():
    """環境変数から Bot を構成し, Discord に接続する.

    Bot の終了時には, 起動済みの Codex 子プロセスも終了する.
    """
    user_id = int(os.environ["DISCORD_USER_ID"])
    token = os.environ.pop("DISCORD_BOT_TOKEN")
    executable = shutil.which(os.environ.get("CODEX_BIN", "codex"))
    if not executable or not token:
        raise ValueError("CODEX_BIN と DISCORD_BOT_TOKEN を確認してください")
    assistant = Assistant(os.environ["OBSIDIAN_VAULT"], executable)
    intents = discord.Intents.none()
    intents.dm_messages = True
    client = discord.Client(intents=intents, allowed_mentions=discord.AllowedMentions.none())
    delivery = asyncio.Lock()
    delivered_ids = deque(maxlen=12)

    @client.event
    async def on_message(message):
        """許可された利用者の DM を1件ずつ処理し, 長い返信は分割して送る.

        返信を送り終えるまでロックを保持し, 次の依頼が先に会話を進めるのを防ぐ.
        直近の配信済みメッセージ ID を照合し, 同じ DM の再処理を防ぐ.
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
                    answer = await assistant.reply(message.content)
                except (OSError, RuntimeError, ValueError, KeyError, asyncio.TimeoutError):
                    logging.exception("Codex request failed for message %d", message.id)
                    answer = "回答を取得できませんでした。ノートの変更状況はVaultで確認してください。"
            for start in range(0, len(answer), 1900):
                await message.channel.send(answer[start:start + 1900])
            delivered_ids.append(message.id)

    try:
        async with client:
            await client.start(token)
    finally:
        await assistant.close()


if __name__ == "__main__":
    discord.utils.setup_logging()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
