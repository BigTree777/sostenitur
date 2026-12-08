"""任意の Codex 設定と、失敗したターンの診断を確認する。"""

import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assistant_core import Assistant, TurnFailed, error_reason, turn_options


class CodexTests(unittest.IsolatedAsyncioTestCase):
    """App Server への要求と応答を外部接続なしで検証する。"""

    async def test_help_command(self):
        """最初の DM でも Codex を起動せず、削除を含む全コマンドの使い方を表示する。"""
        assistant = Assistant(".", "codex")
        assistant._start = AsyncMock()
        help_text = await assistant.reply(" /help\n")
        for command in ("/help", "/model", "/clear", "/compact", "/reminders", "/reminders delete <ID>"):
            self.assertIn(f"`{command}`", help_text)
        assistant._start.assert_not_awaited()

    def test_options(self):
        """空欄は省略し、各設定を単独で指定できる。"""
        self.assertEqual(turn_options({"CODEX_MODEL": " ", "CODEX_FAST_MODE": ""}), {})
        self.assertEqual(turn_options({"CODEX_REASONING_EFFORT": "high"}), {"effort": "high"})
        self.assertEqual(turn_options({"CODEX_FAST_MODE": "false"}), {"serviceTier": "default"})
        with self.assertRaises(ValueError):
            turn_options({"CODEX_FAST_MODE": "typo"})

    async def test_model_command(self):
        """設定の有無によらずサーバーが返したモデルを表示し、照会を繰り返してもターンを作らない。"""
        unknown = "Codex の既定（詳細不明）"
        cases = [
            ("", "", "", None, None, unknown, unknown),
            ("", "", "", "medium", "priority", "medium", "オン"),
            ("alias", "high", "false", "low", "fast", "high", "オフ"),
            ("alias", "", "true", "low", "default", "low", "オン"),
        ]
        for configured, effort, fast, server_effort, tier, shown_effort, shown_fast in cases:
            with self.subTest(configured=configured), patch.dict("os.environ", {
                "CODEX_MODEL": configured, "CODEX_REASONING_EFFORT": effort, "CODEX_FAST_MODE": fast,
            }):
                assistant = Assistant(".", "codex")
                assistant.process = Mock(returncode=None)
                assistant._request = AsyncMock(return_value={
                    "thread": {"id": "th", "ephemeral": True}, "model": "resolved-model",
                    "reasoningEffort": server_effort, "serviceTier": tier})
                with patch("assistant_core.CODEX_INSTRUCTIONS_PATH", Path(__file__)):
                    for _ in range(2):
                        self.assertEqual((await assistant.reply("/model")).splitlines(), [
                            "現在の会話のモデル: resolved-model", f"推論エフォート: {shown_effort}",
                            f"ファストモード: {shown_fast}",
                        ])
                assistant._request.assert_awaited_once()
                method, params = assistant._request.await_args.args
                self.assertEqual(method, "thread/start")
                self.assertEqual(params.get("model"), configured or None)

    async def test_failed_turn(self):
        """実際の要求パラメータと、失敗時に呼び出し元に届くエラーを検証する。"""
        with patch.dict("os.environ", {"CODEX_MODEL": "test-model", "CODEX_FAST_MODE": "true",
                                       "CODEX_REASONING_EFFORT": "medium"}):
            assistant = Assistant(".", "codex")
        assistant.process = Mock(returncode=None)
        assistant.thread_id = "th"
        assistant._request = AsyncMock(return_value={"turn": {"id": "t"}})
        assistant._receive = AsyncMock(return_value={"method": "turn/completed", "params": {
            "threadId": "th", "turn": {"id": "t", "status": "failed",
                                       "error": {"codexErrorInfo": "usageLimitExceeded"}}}})
        with self.assertRaisesRegex(TurnFailed, "利用上限"):
            await assistant.reply("質問")
        options = assistant._request.await_args.args[1]
        self.assertEqual((options["model"], options["effort"], options["serviceTier"]),
                         ("test-model", "medium", "fast"))

    def test_error_categories(self):
        """認証・頻度制限・通信障害と原因不明を区別する。"""
        for info, expected in [("unauthorized", "認証"), ("rateLimitExceeded", "頻度"),
                               ({"httpConnectionFailed": {"httpStatusCode": 401}}, "認証"),
                               ({"responseStreamDisconnected": {}}, "通信")]:
            self.assertIn(expected, error_reason({"codexErrorInfo": info}))
        self.assertIsNone(error_reason({"message": "unknown private details"}))
