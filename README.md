# Sostenitur

Sostenitur は Ubuntu で動作する Python 製の Discord アシスタントである.\
Bot にダイレクトメッセージ（DM）を送ると, Codex が同じ DM に返信する.\
「会議ノートから宿題を探して」「それを Tasks.md にまとめて」のように, 会話を通じて Obsidian のノートを参照・更新できる.

## システム構成

```mermaid
flowchart TB
    user["許可された利用者"] <-->|メッセージと返信| dm["Discord の DM"]

    subgraph ubuntu["Ubuntu ホスト"]
        manager["systemd（システムマネージャー）"]
        unit["sostenitur@.service（起動設定）"] -.->|読み込む設定| manager
        subgraph python["サービスのメインプロセス（.venv/bin/python src/bot.py）"]
            bot["src/bot.py<br/>DM の受信・送信と利用者 ID の確認"]
            core["src/assistant_core.py<br/>通常の発言と /clear・/compact の振り分け"]
            bot -->|Assistant.reply を呼び出す| core
        end
        manager -->|指定した一般ユーザーで起動・監督| python
        codex["codex app-server（Python の子プロセス）<br/>一時スレッドで会話を継続"]
        vault[("Obsidian Vault<br/>Markdown ノート")]
        core <-->|標準入出力で JSON-RPC| codex
        codex <-->|ノートの検索・作成・更新| vault
    end

    dm <-->|discord.py| bot
    codex <-->|推論リクエストと応答| model["モデル提供サービス"]
```

## DM の会話コマンド

各コマンドは単独の DM として送信する.

- `/help` は使えるコマンドとその説明を表示する.
- `/model` は現在の会話のモデル名、推論エフォート、ファストモードの設定を表示する. 最初の DM でも使用でき、照会のための推論は実行しない.
- `/clear` は現在の会話を終了する.\
  次の DM から新しい会話が始まる.\
  Discord 上のメッセージや Vault のノートはそのまま残る.
- `/compact` は Codex で現在の会話の文脈を圧縮する.\
  完了の返信が届いたら, 同じ会話を続けられる.

Codex の初期指示は各利用者が `config/codex_instructions.txt` に UTF-8 で記述する.\
Bot は新しい会話を始めるたびに読み込むため, 編集後は DM で `/clear` を送ると次の会話から反映される.

## リマインダー

許可された利用者との DM で単発のリマインダーを登録できる.

- **登録**　「明日の朝9時に会議ノートを見直すようリマインドして」と送る. Bot は予約を SQLite に保存し, 予定日時と内容を返信する.
- **一覧**　「予約中のリマインダーを見せて」と送る. `/reminders` を単独で送ると, Codex を介さず未通知の予約を ID 付きで日時順に表示する.
- **削除**　登録時や一覧に表示された ID が `#12` の場合, 「予約 #12 を削除して」または `/reminders delete 12` と送る. 削除するとその予約の通知は届かない. すでに送信を開始した予約は「送信中」と表示する.
- **通知**　予定時刻に同じ DM に内容が届く. Bot が停止中に期限を迎えた予約は復帰後に送信する. 予定から1分以上経過した通知には「遅延通知」と表示する.

日時の基準は日本時間で, `REMINDER_TIMEZONE` で変更できる. systemd での保存先は `/var/lib/sostenitur/<実行ユーザー>/reminders.sqlite3` である.
予約は `/clear` やサービスの再起動後も引き継がれる.

## Ubuntu でのセットアップ

1. サービス実行ユーザーに uv と認証済みの Codex CLI を用意する. リマインダーには App Server の `dynamicTools` に対応するバージョンを使用する（0.162.1 でスレッド作成を確認）.\
   このユーザーで `uv --version` と `codex login status` を実行し, uv のバージョンと Codex の認証状態を確認する.\
   Bot が参照するノートの内容は Codex に送信される.
2. Bot を自分の Discord サーバーに追加する.\
   Bot のプロフィールから「メッセージ」を選ぶと, 1対1の DM を開ける.
3. リポジトリを `/opt/sostenitur` に配置する.\
   サービス実行ユーザーで設定ファイルを用意する.

```bash
cd /opt/sostenitur
cp -n .env.example .env
chmod 600 .env
cp -n config/codex_instructions.txt.example config/codex_instructions.txt
```

4. `config/codex_instructions.txt` の指示を自分の運用に合わせて編集し, `.env` に以下の値を設定する.

| 項目 | 設定値 |
| --- | --- |
| DISCORD_BOT_TOKEN | Developer Portal で発行した Bot トークン |
| DISCORD_USER_ID | Vault への依頼を許可する本人の Discord ユーザー ID（開発者モードで対象ユーザーを右クリックして取得） |
| OBSIDIAN_VAULT | Ubuntu 上にある既存 Vault の絶対パス（空白を含む場合は二重引用符で囲む） |
| CODEX_BIN | 実行ユーザーが `command -v codex` で確認した実行ファイルの絶対パス |
| CODEX_MODEL | 任意。利用可能なモデル ID |
| CODEX_REASONING_EFFORT | 任意。指定モデルが対応する推論エフォート（例 `medium`） |
| CODEX_FAST_MODE | 任意。`true` で高速処理、`false` で標準処理を指定する。対応状況はモデルによる |
| REMINDER_TIMEZONE | リマインダーの日時を解釈・表示するタイムゾーン（省略時は `Asia/Tokyo`） |

モデル・推論エフォート・高速処理は個別に指定できる。未設定または空欄の項目は Codex の設定を引き継ぐ。

5. 旧ユーザーサービスから移行する場合は, Bot の二重起動を防ぐため, 旧サービスの実行ユーザーで `systemctl --user disable --now sostenitur.service` を実行する.
6. Codex を認証した一般ユーザーで `/opt/sostenitur/scripts/setup.sh` を実行する.\
   スクリプトは実行ユーザーの権限で `uv sync` を実行し, Bot が使う `.venv` に依存関係を同期する.\
   スクリプトは sudo でユニットを登録し, 初回バックアップの成功後に日次タイマーと Bot を有効化して起動する.\
   Codex CLI を nvm などで提供する場合は, 実行前に `node` を含むディレクトリを Bot のユニットの `Environment=PATH=...` に設定する.

```bash
/opt/sostenitur/scripts/setup.sh
sudo journalctl -u "sostenitur@$(id -un).service" -f
```

Bot は OS 起動時に自動起動し, ログアウト後も稼働する.\
`.env` の変更後は `sudo systemctl restart "sostenitur@$(id -un).service"` で変更を反映する.\
Bot は `DISCORD_USER_ID` で指定した利用者との1対1の DM にだけ応答する.\
最初の通常の DM または `/model` で `codex app-server` に一時スレッドを作り, 以後は新しい DM の本文と受信日時を同じスレッドに渡す.\
Bot を再起動すると新しい会話が始まる.

## 稼働中のサービスの更新

Ubuntu ホストで、セットアップに使ったサービス実行ユーザーとして次のコマンドを実行する.

```bash
/opt/sostenitur/scripts/update.sh
```

Git で配置した環境では、現在のブランチの追跡先を取得して早送り更新する. 古い版にまだスクリプトがない場合は、初回だけ配置先で `git pull --ff-only` を実行する. ファイルをコピーして配置した環境では、先に更新版を配置してから実行する.

スクリプトは既存の `.env` と Codex の初期指示を引き継ぐ. 初期指示ファイルがない旧版からの更新では、見本をコピーして作成する. 依存関係の同期とテストが成功したら systemd のテンプレートを再配置し、稼働中のバックアップタイマーと Bot を再起動する. ホスト固有のユニット設定は `sudo systemctl edit` によるドロップインに保存できる.

同期やテストに失敗した場合は再起動の前に処理が止まる. 配置先には取得済みのソースとその時点の仮想環境が残るため、エラーを解消して同じスクリプトを再実行する.

再起動後の DM は新しい会話として始まり、SQLite の予約と Vault のノートは引き継がれる. 起動ログは次のコマンドで確認する.

```bash
sudo journalctl -u "sostenitur@$(id -un).service" -n 50
```

## Obsidian Vault のバックアップ

セットアップ時に初回のバックアップを作成し, 以後は毎日ホストの現地時刻の 0 時に実行する.\
予定時刻にホストが停止していた場合は, 次回起動時に1回実行する.\
`OBSIDIAN_VAULT` で指定したディレクトリ全体を対象とし, 添付ファイルと `.obsidian` の設定も保存する.\
保存先は `/var/lib/vault-backup/<実行ユーザー>/vault-backup-YYYY-MM-DD.tar.gz` である.\
同じ日の再実行では完成済みのアーカイブを再利用し, 直近7世代を保持する.

次回の予定と直近の実行結果は次のコマンドで確認する.

```bash
systemctl list-timers "vault-backup@$(id -un).timer"
sudo journalctl -u "vault-backup@$(id -un).service" -n 20
```

### Vault の復元

復元はサーバー上で行う管理操作であり, Discord の DM からは指示できない.\
復元すると, `/opt/sostenitur/.env` の `OBSIDIAN_VAULT` が指す既存の Vault 全体が指定日の内容に置き換わる.

1. 対象の Vault を Obsidian で閉じ, 同期を一時停止する.
2. サービス実行ユーザーで Ubuntu サーバーに SSH ログインする.
3. サーバー上で保存済みの日付を確認し, 復元する日付を指定して次のスクリプトを実行する.

```bash
ls "/var/lib/vault-backup/$(id -un)/"
/opt/sostenitur/scripts/restore.sh 2026-12-07
```

別の場所に保管したアーカイブを使う場合は, 日付の代わりにそのファイルのパスを指定する.\
スクリプトは Vault の親ディレクトリにバックアップを展開するため, 実行ユーザーにはそのディレクトリへの書き込み権限が必要である.\
Bot が稼働中の場合は入れ替え時に停止し, 入れ替え後に起動する.\
バックアップ後に追加したノートは, 完了時に表示される復元前の Vault の退避先に残る.

## テスト

Python 3.10 以上で, リポジトリのルートから次のコマンドを実行する.

```bash
python3 -m unittest discover -s tests -v
```

リマインダーのテストは一時的な SQLite データベースと模擬の通知先を使い, 予約の登録・一覧表示・削除, 不正な入力の拒否, 再起動後の予約の保持と送信失敗後の再試行を確認する.

## ライセンス

Sostenitur は [MIT License](LICENSE) の下で提供する.
