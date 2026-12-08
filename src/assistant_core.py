"""標準入出力で Codex App Server と通信し, Discord の会話を一時スレッドで扱う."""

import asyncio
import json
import logging
import os
import sqlite3
from collections import deque
from datetime import datetime
from pathlib import Path

from reminders import REMINDER_TOOLS

CODEX_INSTRUCTIONS_PATH = Path(__file__).resolve().parents[1] / "config" / "codex_instructions.txt"
COMMAND_HELP = """DM で使えるコマンド
`/help` — この一覧を表示する
`/model` — モデル、推論エフォート、ファストモードを確認する
`/clear` — 現在の会話を終了し、次のメッセージから新しく始める
`/compact` — 会話の文脈を圧縮して続きを話す
`/reminders` — 予約中のリマインダーを ID 付きで表示する
`/reminders delete <ID>` — 指定した予約を削除する（例: `/reminders delete 12`）"""


class TurnFailed(RuntimeError):
    """ターンが回答を返せずに終了し, 同じスレッドで次の依頼を受けられる状態を示す."""


class RequestRejected(RuntimeError):
    """Codex App Server が RPC 要求にエラーを返したことを示す."""


def turn_options(env):
    """明示された環境設定だけを turn/start 用のパラメータに変換する。"""
    options = {}
    for key, field in (("CODEX_MODEL", "model"), ("CODEX_REASONING_EFFORT", "effort")):
        value = env.get(key, "").strip()
        if value:
            options[field] = value
    fast = env.get("CODEX_FAST_MODE", "").strip().lower()
    if fast:
        if fast not in ("true", "false"):
            raise ValueError("CODEX_FAST_MODE は true、false、または空欄で指定してください。")
        options["serviceTier"] = "fast" if fast == "true" else "default"
    return options


def error_reason(error):
    """App Server のエラー種別を日本語に変換し、応答本文や認証情報は DM に含めない。"""
    if not isinstance(error, dict):
        return None
    info = error.get("codexErrorInfo")
    messages = {
        "usageLimitExceeded": "Codex の利用上限に達しました。",
        "sessionBudgetExceeded": "このセッションの利用予算に達しました。",
        "rateLimitExceeded": "Codex のリクエスト頻度制限に達しました。",
        "unauthorized": "Codex の認証に失敗しました。サービス実行ユーザーの認証状態を確認してください。",
        "contextWindowExceeded": "会話がモデルのコンテキスト上限に達しました。",
        "serverOverloaded": "Codex のサーバーが混雑しています。",
        "badRequest": "Codex がリクエストを拒否しました。モデルや実行設定を確認してください。",
    }
    if isinstance(info, str):
        if info in messages:
            return messages[info]
    if isinstance(info, dict):
        for name in ("httpConnectionFailed", "responseStreamConnectionFailed", "responseStreamDisconnected",
                     "responseTooManyFailedAttempts"):
            if name in info:
                details = info[name]
                status = details.get("httpStatusCode") if isinstance(details, dict) else None
                if status == 401:
                    return messages["unauthorized"]
                if status == 429:
                    return "Codex が HTTP 429 を返しました。利用上限またはリクエスト頻度制限を確認してください。"
                return "Codex とモデル提供サービスの通信に失敗しました。"
    # 古い App Server は RPC エラーをメッセージだけで返す場合がある。
    message = str(error.get("message", "")).lower()
    for marker, category in (("usage limit", "usageLimitExceeded"), ("insufficient_quota", "usageLimitExceeded"),
                             ("rate limit", "rateLimitExceeded"), ("unauthorized", "unauthorized"),
                             ("invalid api key", "unauthorized")):
        if marker in message:
            return messages[category]
    return None


class Assistant:
    """1対1の DM に対応する Codex 子プロセスと一時スレッドを管理する."""

    def __init__(self, vault, executable, reminders=None):
        """作業先の Vault と Codex の実行ファイルを設定する.

        Vault のパスはここで検証し, 子プロセスは最初の通常メッセージで起動する.
        """
        self.vault = Path(vault).expanduser().resolve(strict=True)
        if not self.vault.is_dir():
            raise ValueError("OBSIDIAN_VAULT にディレクトリを指定してください")
        self.executable = executable
        self.turn_options = turn_options(os.environ)
        self.reminders = reminders
        self.message_id = None
        self.process = None
        self.thread_id = None
        self.model_status = None
        self.request_id = 0

    async def _send(self, message):
        """RPC メッセージを1行の JSON に変換し, 子プロセスの標準入力に書き込む."""
        self.process.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode())
        await self.process.stdin.drain()

    async def _receive(self):
        """Codex から次の RPC 応答またはイベント通知を読み取る.

        会話中のリマインダーツールの呼び出しにはここで応答する.
        """
        while True:
            line = await self.process.stdout.readline()
            if not line:
                raise ConnectionError("Codex app-server disconnected")
            message = json.loads(line)
            if "method" not in message or "id" not in message:
                return message
            if message["method"] == "item/tool/call" and self.reminders is not None:
                result = self._reminder_call(message["params"])
                await self._send({"id": message["id"], "result": result})
                continue
            await self._send({"id": message["id"], "error": {
                "code": -32601, "message": "Unsupported client method",
            }})

    def _reminder_call(self, params):
        """処理中の DM と同じスレッドから、予約の登録・一覧表示・削除を受け付ける。

        Codex に返す辞書の success で成否を示し、contentItems に結果または失敗理由を入れる。
        """
        success = False
        try:
            if self.message_id is None or params["threadId"] != self.thread_id:
                raise ValueError("この会話ではリマインダーを操作できません。")
            if params["tool"] == "list_reminders":
                text = self.reminders.listing()
            elif params["tool"] == "delete_reminder":
                text = self.reminders.delete(params["arguments"]["reminder_id"])
            elif params["tool"] == "schedule_reminder":
                args = params["arguments"]
                text = self.reminders.schedule(self.message_id, args["due_at"], args["text"])
            else:
                raise ValueError("未対応のリマインダー操作です。")
            success = True
        except (KeyError, TypeError):
            text = "リマインダー操作に必要な引数を確認してください。"
        except ValueError as exc:
            text = str(exc)
        except sqlite3.Error:
            logging.exception("Reminder database operation failed")
            text = "リマインダーの保存先にアクセスできませんでした。"
        return {"success": success, "contentItems": [{"type": "inputText", "text": text}]}

    async def _request(self, method, params, early_events=None):
        """RPC 要求を送り, 同じ要求 ID の応答から結果を返す.

        early_events を指定すると, 応答より先に届いた通知を到着順に格納する.
        これにより, 呼び出し側は先に届いた完了通知も処理できる.
        """
        self.request_id += 1
        await self._send({"id": self.request_id, "method": method, "params": params})
        while True:
            message = await self._receive()
            if message.get("id") == self.request_id:
                if "error" in message:
                    error = message["error"]
                    reason = error_reason(error.get("data")) or error_reason(error)
                    if not reason:
                        reason = f"Codex が {method} を拒否しました（RPC コード {error.get('code')}）。"
                    raise RequestRejected(reason)
                return message["result"]
            if early_events is not None and "method" in message:
                early_events.append(message)

    async def _start(self):
        """Vault を作業ディレクトリとして Codex を起動し, RPC 接続を初期化する."""
        env = os.environ.copy()
        env.pop("DISCORD_BOT_TOKEN", None)
        self.process = await asyncio.create_subprocess_exec(
            self.executable, "app-server", cwd=self.vault, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024,
        )
        await self._request("initialize", {
            "clientInfo": {"name": "sostenitur", "version": "0.1.0"},
            "capabilities": {"experimentalApi": self.reminders is not None},
        })
        await self._send({"method": "initialized", "params": {}})

    async def _start_thread(self):
        """初期指示をファイルから読み、一時スレッドを作成してその ID を保持する。

        リマインダーが有効な場合は、予約の登録・一覧取得・削除ツールもこのスレッドに登録する。
        """
        instructions = CODEX_INSTRUCTIONS_PATH.read_text(encoding="utf-8").removesuffix("\n")
        params = {
            "cwd": str(self.vault), "sandbox": "workspace-write", "approvalPolicy": "never",
            "developerInstructions": instructions, "ephemeral": True,
        }
        if "model" in self.turn_options:
            params["model"] = self.turn_options["model"]
        if self.reminders is not None:
            params["dynamicTools"] = REMINDER_TOOLS
        result = await self._request("thread/start", params)
        thread = result["thread"]
        if not thread.get("ephemeral"):
            raise RuntimeError("Codex did not create an ephemeral thread")
        # 通常の DM で turn/start に渡す値が、スレッド開始時の設定に優先する。
        effort = self.turn_options.get("effort") or result.get("reasoningEffort")
        tier = self.turn_options.get("serviceTier") or result.get("serviceTier")
        fast = {"fast": "オン", "priority": "オン", "default": "オフ", "standard": "オフ",
                "flex": "オフ（flex）"}.get(tier, tier or "Codex の既定（詳細不明）")
        self.model_status = (
            f"現在の会話のモデル: {result['model']}\n"
            f"推論エフォート: {effort or 'Codex の既定（詳細不明）'}\n"
            f"ファストモード: {fast}"
        )
        self.thread_id = thread["id"]

    async def _ensure_thread(self):
        """会話やモデル照会に使うスレッドを準備し、起動済みなら再利用する。"""
        if self.process is None or self.process.returncode is not None:
            self.thread_id = None
            await self._start()
        if self.thread_id is None:
            await self._start_thread()

    async def _turn(self, question):
        """現在のスレッドに発言を送り, このターンで完成した回答をまとめて返す.

        必要に応じてプロセスとスレッドを作成する.
        途中経過のメッセージは除き, 回答を得られなかった場合は TurnFailed を送出する.
        """
        await self._ensure_thread()
        events = deque()
        result = await self._request("turn/start", {
            **self.turn_options, "threadId": self.thread_id, "input": [{"type": "text", "text": question}],
        }, events)
        turn_id = result["turn"]["id"]
        answers = []
        reason = None
        while True:
            event = events.popleft() if events else await self._receive()
            params = event.get("params", {})
            if params.get("threadId") != self.thread_id:
                continue
            if event.get("method") == "error" and params.get("turnId") == turn_id and not params.get("willRetry"):
                reason = error_reason(params.get("error"))
            elif event.get("method") == "item/completed" and params["turnId"] == turn_id:
                item = params["item"]
                if item["type"] == "agentMessage" and item.get("phase") != "commentary":
                    answers.append(item["text"])
            elif event.get("method") == "turn/completed" and params["turn"]["id"] == turn_id:
                answer = "\n\n".join(answers).strip()
                if params["turn"]["status"] != "completed" or not answer:
                    raise TurnFailed(error_reason(params["turn"].get("error")) or reason or "Codex が回答を完了できませんでした。")
                return answer

    async def _clear(self):
        """現在のスレッドの購読を解除し, 次の通常メッセージで新しい会話を始める."""
        if self.thread_id and self.process.returncode is None:
            await self._request("thread/unsubscribe", {"threadId": self.thread_id})
        self.thread_id = None
        return "会話をクリアしました。次のメッセージから新しい会話を始めます。"

    async def _compact(self):
        """同じスレッドの文脈を圧縮し, 完了通知を待って結果を返す.

        DM は直列に処理されるため, 対象スレッドで実行中のターンはこの圧縮だけである.
        """
        if not self.thread_id or self.process.returncode is not None:
            return "圧縮する会話はまだありません。"
        events = deque()
        try:
            await self._request("thread/compact/start", {"threadId": self.thread_id}, events)
        except RequestRejected as exc:
            return str(exc)

        while True:
            event = events.popleft() if events else await self._receive()
            params = event.get("params", {})
            if event.get("method") == "turn/completed" and params.get("threadId") == self.thread_id:
                if params["turn"]["status"] == "completed":
                    return "会話の文脈を圧縮しました。このまま続きを話せます。"
                return error_reason(params["turn"].get("error")) or "会話の圧縮を完了できませんでした。"

    async def reply(self, question, message_id=None, received_at=None):
        """DM の本文を受け取り, Discord に返信するテキストを返す.

        単独の /help、/model、/clear、/compact は会話コマンドとして扱い, その他の本文は Codex に渡す.
        リマインダーが有効な場合、「明日」などの基準として DM の受信日時を本文に添える。
        message_id はこの依頼の処理中だけ保持し、予約を元の DM と対応付ける。
        通信が途切れたり制限時間を超えたりした場合は接続を閉じる.
        """
        command = question.strip()
        if command == "/help":
            return COMMAND_HELP
        try:
            if command == "/model":
                await asyncio.wait_for(self._ensure_thread(), timeout=30)
                return self.model_status
            if command == "/clear":
                return await asyncio.wait_for(self._clear(), timeout=30)
            if command == "/compact":
                return await asyncio.wait_for(self._compact(), timeout=300)
            if self.reminders is not None:
                self.message_id = message_id
                received_at = received_at or datetime.now(self.reminders.timezone)
                local = received_at.astimezone(self.reminders.timezone)
                question = f"DM 受信日時: {local.isoformat(timespec='seconds')} ({self.reminders.timezone})\n{question}"
            return await asyncio.wait_for(self._turn(question), timeout=300)
        except TurnFailed:
            raise
        except asyncio.CancelledError:
            await self.close()
            raise
        except (OSError, RuntimeError, ValueError, KeyError, asyncio.TimeoutError):
            await self.close()
            if command == "/clear":
                return "会話をクリアしました。次のメッセージから新しい会話を始めます。"
            if command == "/compact":
                return "圧縮の完了を確認できず、接続を終了しました。次のメッセージから新しい会話を始めます。"
            raise
        finally:
            self.message_id = None

    async def close(self):
        """スレッド ID を破棄し, 標準入力を閉じて子プロセスの終了を待つ.

        3秒以内に終了しなければ強制終了する.
        """
        process, self.process = self.process, None
        self.thread_id = None
        if process is None:
            return
        process.stdin.close()
        try:
            await asyncio.wait_for(process.communicate(), timeout=3)
        except asyncio.TimeoutError:
            if process.returncode is None:
                process.kill()
            await process.communicate()
