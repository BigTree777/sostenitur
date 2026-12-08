"""一時データベースと模擬の送信先を使って、リマインダーの登録から配信までを検証する。"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from assistant_core import Assistant
from reminders import Reminders


class ReminderTests(unittest.IsolatedAsyncioTestCase):
    """テストごとに SQLite と時計を用意し、予約と配信結果を再現可能にする。"""

    def setUp(self):
        """各テスト専用のデータベースを開き、通知期限の判定に使う現在時刻を固定する。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "reminders.sqlite3"
        self.store = self.open_store(123)
        clock = patch("reminders.time.time", return_value=1_800_000_000)
        self.addCleanup(clock.stop)
        self.clock = clock.start()

    def open_store(self, user_id):
        """同じデータベースを指定した利用者として開き、テスト終了時に接続を閉じる。"""
        store = Reminders(self.path, user_id, "Asia/Tokyo")
        self.addCleanup(store.db.close)
        return store

    def test_tool_registration_and_listing(self):
        """同じ予約の重複防止、一覧の日時順と時差の表示、スレッドと利用者の分離を確認する。"""
        assistant = Assistant(self.path.parent, "codex", self.store)
        assistant.thread_id = "current"
        assistant.message_id = 42
        params = {
            "tool": "schedule_reminder", "threadId": "current",
            "arguments": {"due_at": "2030-01-01T00:00:00Z", "text": "会議"},
        }
        first = assistant._reminder_call(params)
        self.assertTrue(first["success"])
        self.assertEqual(assistant._reminder_call(params), first)
        meeting_id = first["contentItems"][0]["text"].split()[1]
        params["arguments"] = {"due_at": "2029-01-01T09:30:00+09:00", "text": "準備"}
        second = assistant._reminder_call(params)
        self.assertTrue(second["success"])
        prep_id = second["contentItems"][0]["text"].split()[1]
        self.assertNotEqual(meeting_id, prep_id)
        result = assistant._reminder_call({"tool": "list_reminders", "threadId": "current"})
        self.assertEqual(result["contentItems"][0]["text"].splitlines(), [
            f"{prep_id} 2029-01-01 09:30+09:00　準備", f"{meeting_id} 2030-01-01 09:00+09:00　会議",
        ])
        params["threadId"] = "other"
        self.assertFalse(assistant._reminder_call(params)["success"])
        self.assertEqual(self.open_store(456).listing(), "予約中のリマインダーはありません。")

    async def test_delete_tool(self):
        """本人の予約だけを削除でき、データベースを開き直しても削除した通知が届かないことを確認する。"""
        self.store.schedule(42, "2030-01-01T00:00:00Z", "会議")
        number = int(self.store.listing().split()[0].removeprefix("#"))
        other = self.open_store(456)
        with self.assertRaisesRegex(ValueError, "見つかりません"):
            other.delete(number)
        assistant = Assistant(self.path.parent, "codex", self.store)
        assistant.thread_id = "current"
        assistant.message_id = 43
        params = {"tool": "delete_reminder", "threadId": "current", "arguments": {"reminder_id": number}}
        self.assertTrue(assistant._reminder_call(params)["success"])
        self.assertFalse(assistant._reminder_call(params)["success"])
        reopened = self.open_store(123)
        self.assertEqual(reopened.listing(), "予約中のリマインダーはありません。")
        self.clock.return_value = 1_893_456_120
        send = AsyncMock()
        await reopened.deliver_due(send)
        send.assert_not_awaited()

    async def test_delete_during_delivery(self):
        """1件目を送信中に2件目をコマンドで削除すると、配信ループが2件目を送らないことを確認する。"""
        for message_id in (42, 43):
            self.store.schedule(message_id, "2030-01-01T00:00:00Z", "会議")
        first, second = [line.split()[0] for line in self.store.listing().splitlines()]
        self.clock.return_value = 1_893_456_120

        async def send(text, reminder_id):
            """Discord からの送信応答を待つ間に届く削除依頼を再現する。"""
            self.assertEqual(f"#{reminder_id}", first)
            self.assertIn("送信中", self.store.command(f"/reminders delete {first}"))
            self.assertIn("削除しました", self.store.command(f"/reminders delete {second}"))

        sender = AsyncMock(side_effect=send)
        await self.store.deliver_due(sender)
        sender.assert_awaited_once()
        self.assertEqual(self.store.command("/reminders"), "予約中のリマインダーはありません。")

    def test_invalid_delete_command(self):
        """引数の欠落や不正な ID を案内し、予約を保持することを確認する。"""
        self.store.schedule(42, "2030-01-01T00:00:00Z", "会議")
        before = self.store.listing()
        for suffix in ("", " abc", " -1", " 10000000000000000000", " 1 2"):
            with self.subTest(suffix=suffix):
                self.assertIn("/reminders delete", self.store.command("/reminders delete" + suffix))
        self.assertEqual(self.store.listing(), before)

    def test_invalid_registration(self):
        """過去・時差なし・形式不正の日時や空の本文を渡すと、例外が発生し予約が残らないことを確認する。"""
        for due, text in [
            ("2000-01-01T00:00:00Z", "過去"), ("2030-01-01T00:00:00", "時差なし"),
            ("invalid", "日時なし"), ("2030-01-01T00:00:00Z", " "),
        ]:
            with self.subTest(due=due, text=text), self.assertRaises(ValueError):
                self.store.schedule(42, due, text)
        self.assertEqual(self.store.listing(), "予約中のリマインダーはありません。")

    async def test_delivery_after_restart_and_failed_send(self):
        """期限前の予約を保持し、DB を開き直した後も送信失敗を経て遅延通知を届けられることを確認する。"""
        self.store.schedule(42, "2030-01-01T00:00:00Z", "会議")
        send = AsyncMock()
        await self.store.deliver_due(send)
        send.assert_not_awaited()
        self.store.db.close()
        reopened = self.open_store(123)
        self.clock.return_value = 1_893_456_120  # 2030-01-01 00:02 UTC
        send.side_effect = OSError("offline")
        with self.assertRaises(OSError):
            await reopened.deliver_due(send)
        self.assertIn("会議", reopened.listing())
        send.side_effect = None
        await reopened.deliver_due(send)
        await reopened.deliver_due(send)
        self.assertEqual(send.await_count, 2)
        self.assertEqual(send.await_args_list[0], send.await_args_list[1])
        self.assertIn("遅延通知", send.await_args.args[0])
        self.assertEqual(reopened.listing(), "予約中のリマインダーはありません。")
