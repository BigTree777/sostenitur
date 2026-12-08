"""許可された DM 利用者の単発リマインダーを SQLite に保存する."""

import sqlite3
import time
from datetime import datetime
from math import ceil
from zoneinfo import ZoneInfo


REMINDER_TOOLS = [
    {
        "type": "function",
        "name": "schedule_reminder",
        "description": "依頼された単発リマインダーを Discord の DM に予約する。日時が曖昧なら利用者に確認する。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "due_at": {"type": "string", "description": "UTC オフセット付き ISO 8601 日時"},
                "text": {"type": "string", "description": "通知する内容"},
            },
            "required": ["due_at", "text"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "list_reminders",
        "description": "利用者の未通知のリマインダーを予約 ID 付きで予定日時順に取得する。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "type": "function",
        "name": "delete_reminder",
        "description": "利用者が削除を依頼した予約を ID で1件削除する。内容で指定された場合は一覧で照合し、複数の候補があればどれを削除するか尋ねる。",
        "inputSchema": {
            "type": "object",
            "properties": {"reminder_id": {"type": "integer", "minimum": 1, "description": "予約 ID"}},
            "required": ["reminder_id"],
            "additionalProperties": False,
        },
    },
]


class Reminders:
    """Discord 利用者1人分の予約を管理する。未通知の予約は SQLite に残り、Bot の再起動後も配信できる。"""

    def __init__(self, path, user_id, timezone):
        """path のデータベースを開き、必要なら予約テーブルを作る。

        user_id は通知先の Discord 利用者 ID、timezone は日時表示に使う
        タイムゾーン名（例: Asia/Tokyo）。保存する通知時刻は Unix 時刻に統一する。
        """
        self.timezone = ZoneInfo(timezone)
        self.user_id = user_id
        self.sending_id = None
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        with self.db:
            self.db.execute("""
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    due INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    UNIQUE (user_id, message_id, due, text)
                )
            """)

    def describe(self, due, text):
        """Unix 時刻（秒）を利用者の現地時刻に変換し、UTC オフセットと通知内容を1行にまとめる。"""
        local = datetime.fromtimestamp(due, self.timezone)
        stamp = local.isoformat(sep=" ", timespec="seconds" if local.second else "minutes")
        return f"{stamp}　{text}"

    def schedule(self, message_id, due_at, text):
        """単発の通知を保存し、予約 ID、日時、内容を含む確認文を返す。

        due_at は UTC オフセット付きの ISO 8601 文字列。未来の日時として扱えない場合や、
        text が空または長すぎる場合は ValueError を送出する。同じ DM（message_id）から
        同じ日時・内容の依頼が再送された場合は、既存の予約を1件だけ保持する。
        """
        if not isinstance(text, str) or not text.strip() or len(text.encode("utf-16-le")) // 2 > 1800:
            raise ValueError("通知内容は空欄にせず、Discord に1通で送れる長さにしてください。")
        if not isinstance(due_at, str):
            raise ValueError("通知日時を指定してください。")
        try:
            when = datetime.fromisoformat(due_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("通知日時を UTC オフセット付き ISO 8601 形式で指定してください。") from exc
        if when.tzinfo is None or when.timestamp() <= time.time():
            raise ValueError("タイムゾーンを含む未来の日時を指定してください。")
        due = ceil(when.timestamp())
        text = text.strip()
        try:
            description = self.describe(due, text)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("通知日時が範囲外です。") from exc
        reservation = (self.user_id, message_id, due, text)
        with self.db:
            self.db.execute("""
                INSERT INTO reminders (user_id, message_id, due, text) VALUES (?, ?, ?, ?)
                ON CONFLICT (user_id, message_id, due, text) DO NOTHING
            """, reservation)
            row = self.db.execute("""
                SELECT id FROM reminders WHERE user_id = ? AND message_id = ? AND due = ? AND text = ?
            """, reservation).fetchone()
        return f"予約 #{row['id']} を登録しました。 {description}"

    def listing(self):
        """未通知の予約を予定日時順に並べ、各行の先頭に削除に使う予約 ID を表示する。"""
        rows = self.db.execute(
            "SELECT id, due, text FROM reminders WHERE user_id = ? ORDER BY due, id", (self.user_id,)
        )
        lines = (f"#{row['id']} {self.describe(row['due'], row['text'])}" for row in rows)
        return "\n".join(lines) or "予約中のリマインダーはありません。"

    def delete(self, reminder_id):
        """本人の未送信の予約を ID で削除する。対象が見つからない場合や送信中の場合は ValueError を送出する。"""
        if type(reminder_id) is not int or not 1 <= reminder_id < 2**63:
            raise ValueError("一覧に表示された予約 ID を指定してください。")
        if reminder_id == self.sending_id:
            raise ValueError(f"予約 #{reminder_id} は通知を送信中です。")
        with self.db:
            deleted = self.db.execute(
                "DELETE FROM reminders WHERE user_id = ? AND id = ?", (self.user_id, reminder_id)
            )
        if not deleted.rowcount:
            raise ValueError(f"予約 #{reminder_id} は見つかりません。")
        return f"予約 #{reminder_id} を削除しました。"

    def command(self, content):
        """DM の /reminders コマンドで一覧表示または削除を行う。他のメッセージは呼び出し元に委ねる。"""
        words = content.split()
        if not words or words[0] != "/reminders":
            return None
        if len(words) == 1:
            return self.listing()
        if len(words) == 3 and words[1] == "delete":
            number = words[2].removeprefix("#")
            if number.isdecimal() and len(number) <= 19:
                try:
                    return self.delete(int(number))
                except ValueError as exc:
                    return str(exc)
        return "一覧は /reminders、削除は /reminders delete 予約ID と送ってください。"

    async def deliver_due(self, send):
        """予定時刻を迎えた予約を古い順に最大50件処理する。

        send は通知本文と予約 ID を受け取る非同期関数。送信が成功するたびにその予約を削除する。
        送信が例外で中断した場合、その予約と後続の予約は次回の配信対象として残る。
        """
        now = int(time.time())
        for _ in range(50):
            # 直前の送信を待つ間に、利用者が次の予約を削除することがある。
            row = self.db.execute("""
                SELECT id, due, text FROM reminders
                WHERE user_id = ? AND due <= ? ORDER BY due, id LIMIT 1
            """, (self.user_id, now)).fetchone()
            if row is None:
                break
            label = "リマインダー" if now - row["due"] < 60 else "リマインダー（遅延通知）"
            self.sending_id = row["id"]
            try:
                await send(f"{label}\n" + self.describe(row["due"], row["text"]), row["id"])
            finally:
                self.sending_id = None
            with self.db:
                self.db.execute("DELETE FROM reminders WHERE id = ?", (row["id"],))
