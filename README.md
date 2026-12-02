# tgdl — Telegram media downloader

> 繁體中文說明在下方 / Traditional Chinese below.

Downloads media from Telegram groups and channels you have joined (user-account
login via MTProto/Telethon), organizes it by chat / category / date, and is
managed from a local web UI. One process — run it in the foreground or as a systemd service; no Docker.

- Monitor many chats at once; enable/disable each; per-chat media types,
  directory, filename prefix, size and filename-keyword filters
- Backfill a chat's history for a date range
- Concurrent downloads (1–10, changeable at runtime), live progress in the browser
- FloodWait handling with a countdown in the UI; automatic retries
- Dedup by message and by file (a file forwarded to several chats is saved once)
- Download history with search/filter, retry of failed downloads, re-download
  of files that were deleted from disk
- Log viewer with level filter and live mode; separate audit log
- UI and CLI in English and Traditional Chinese

## Requirements

Debian 13 (Python 3.13) or any Linux with Python ≥ 3.11. A Telegram account and
an API ID/hash from <https://my.telegram.org> → *API development tools*.

## Setup

```bash
sudo apt install python3-venv git
git clone https://github.com/josch0510/josch_tgdl.git tgdl && cd tgdl
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock -e .
cp .env.example .env && chmod 600 .env
$EDITOR .env
```

`.env` settings:

| Key | Meaning |
|---|---|
| `API_ID`, `API_HASH` | Telegram API credentials (never shown in the UI or logs) |
| `ALLOWED_BASE_DIRS` | Directories files may be written to, separated by `:`. The web UI can only pick directories **inside** these. |
| `WEB_HOST`, `WEB_PORT` | Web UI bind address, default `127.0.0.1:8080` |
| `ALLOWED_HOSTS` | Extra host *names* for the UI, comma separated (localhost, IP addresses and this machine's own host name always work) |
| `COOKIE_SECURE` | `true` only if the UI is served over HTTPS |
| `TEMP_DIR` | Directory for unfinished downloads (`*.part`), default `data/partial` here. Best on the same disk as the downloads (otherwise finished files are copied instead of moved) |

## First run

```bash
.venv/bin/tgdl login          # phone, login code, 2FA password (if set)
.venv/bin/tgdl set-password   # web admin username + password (min. 12 characters)
.venv/bin/tgdl serve          # foreground; Ctrl+C to stop
```

Add `--lang zh-TW` (or set `LANG=zh_TW.UTF-8`) for Chinese CLI messages.
`tgdl serve` runs in the foreground; to keep it running after you log out of
SSH, start it inside `tmux` or `screen`.

### Running as a systemd service (optional)

Instead of a foreground `tgdl serve`, tgdl can run as a service that starts at
boot and restarts on failure. Run `tgdl login` and `tgdl set-password` first
(they are interactive). `tgdl systemd-unit` prints a unit file with the paths
of *this* installation (examples: `deploy/systemd/`).

**User service** (recommended: runs as your own account, no root needed):

```bash
mkdir -p ~/.config/systemd/user
.venv/bin/tgdl --lang zh-TW systemd-unit > ~/.config/systemd/user/tgdl.service
systemctl --user daemon-reload
systemctl --user enable --now tgdl
sudo loginctl enable-linger "$USER"     # start at boot without logging in
systemctl --user status tgdl            # shows "monitors x/y, downloading a/b"
journalctl --user -u tgdl -f            # live log
```

**System service** (installed by root, runs as your account, stricter
sandbox: it can only write the project directory and `ALLOWED_BASE_DIRS`):

```bash
.venv/bin/tgdl --lang zh-TW systemd-unit --system | sudo tee /etc/systemd/system/tgdl.service
sudo systemctl daemon-reload
sudo systemctl enable --now tgdl
journalctl -u tgdl -f
```

Notes:

- `Type=notify`: `systemctl start` returns once Telegram and the web UI are
  up; a watchdog restarts tgdl if it hangs; `systemctl stop` is a graceful stop
  (like Ctrl+C).
- Not logged in / bad `.env` exits with code 78 and is **not** restarted in a
  loop; fix it (e.g. stop the service, run `tgdl login`) and start again.
- Only one `tgdl serve` per directory can run: stop the service before
  running `tgdl serve` or `tgdl login` by hand.
- After `git pull`: `systemctl --user restart tgdl` (or `sudo systemctl restart tgdl`).
- System service: after changing `ALLOWED_BASE_DIRS`, regenerate the unit (its
  write permissions are derived from it) and `daemon-reload`.

### Accessing the web UI (SSH tunnel)

The UI only listens on 127.0.0.1. From your own computer:

```bash
ssh -N -L 8080:127.0.0.1:8080 youruser@your-debian-host
```

then open <http://localhost:8080>.

## Using the web UI

| Page | What you can do |
|---|---|
| Dashboard | Active downloads (progress, speed, ETA, stop/remove), the queue of waiting files in download order (filter by chat / filename, remove one or all), today's files/size, per-chat stats, FloodWait countdown |
| Monitors | Search your chats — channels, groups, private chats, bots, *Saved Messages* — by name or @username, filter by type, and add them; enable/disable/remove; per-chat settings; backfill a date range; backfill task list |
| History | *Downloaded*: search by chat, category, date, filename; re-download files missing on disk. *Failed*: retry or remove (one or all) |
| Forwarding | Rules that forward new messages containing keywords and/or links (optionally only certain domains) from chosen chats to a channel, group or Saved Messages; forward history with retry; pause / resume |
| Logs | Tail of `tgdl.log` or `audit.log`, minimum level, text filter, live updates |
| Settings | Default directory, concurrency, media types, path template, prefix, timezone, category mapping, default language |

All settings are stored in SQLite and take effect immediately.

Every list (monitored chats, chat search results, backfill tasks, per-chat
stats, history, logs) is paginated: 25 rows by default, 10 / 25 / 50 selectable;
the choice is remembered per list in the browser, and actions return to the
same page.

## Forwarding rules

A rule watches **new** messages in its source chats (any of your chats; they do
not need a download monitor) and forwards matching ones to one target chat.

- Conditions: file types (any of Photos / Videos / Audio / Voice / Documents /
  Archives / Others, classified like downloads, split archives included; e.g.
  tick Archives + Videos to forward every archive or video), keywords (one per line, *any* or *all*, case-insensitive, in the
  text and media captions) and/or *must contain a link*, optionally limited to
  domains (`example.com` includes subdomains; links hidden behind text count).
  All configured conditions must hold.
- Mode: *Forward* (shows "Forwarded from") or *Hide sender*. Attachments go
  with the message; albums are forwarded as a whole.
- Each message is forwarded to a target at most once; messages created by
  forwarding are never forwarded again (no loops).
- Sending is queued and rate limited (Settings: seconds between forwards,
  default 5; forwards per hour, default 60). FloodWait / slow mode are waited
  out. **If Telegram limits the account (PeerFlood), all forwarding pauses** until
  you resume it on the Forwarding page.
- Sources that restrict saving/forwarding content cannot be forwarded; the
  history shows the reason.

This uses your own account: forwarding a lot, or into other people's groups,
can get it limited. Prefer your own channel or group as the target.

## File organization

Default path template:

```
{base_dir}/{chat_name}/{category}/{YYYY}/{YYYY-MM-DD}/{prefix}{msg_id}_{filename}
```

Variables: `{base_dir} {chat_name} {chat_id} {category} {YYYY} {MM} {DD}
{YYYY-MM-DD} {msg_id} {grouped_id} {prefix} {filename}`. Dates are the message
date in the configured timezone (default `Asia/Taipei`); generated names of
photos without a filename use the same timezone. The prefix may use
`{chat_name} {date} {msg_id} {category}`.

Categories: Photos, Videos, Audio, Voice, Documents, Archives, Others —
decided by Telegram media type first, then file extension, then MIME type
(all editable in Settings). Split archive parts — `.7z.001`, `.zip.002`,
`.z01`, `.r00` — are classified by their archive format (7z, zip, rar), so they
land in Archives without extra configuration.

Every path component is sanitized (no `/`, `..`, control characters; max 255
bytes in UTF-8 without breaking CJK characters), and the final path is checked
to be inside `ALLOWED_BASE_DIRS` after resolving symlinks.

Downloads are written to `TEMP_DIR/job-<id>.part` (never into the download
directories), size-checked, then moved into place atomically (across disks:
copied to a hidden file, then renamed). Existing
files are never overwritten (`_1`, `_2`, … is appended). A history record is
stored only after the rename.

## Behaviour details

- **Queue** is stored in SQLite and survives restarts. Each chat has a
  *download priority* (High / Normal / Low, in its settings): all queued files of
  high-priority chats (backfill included) go first, low-priority ones last; within
  a level live messages go before backfill. Changing the priority re-orders the
  chat's queued files at once; running downloads are not interrupted. The same message or the same file is never
  queued twice.
- **Dedup**: skipped if the message *or* the same Telegram file (photo/document
  id) was already downloaded, in any chat.
- **Speed limits** (Settings): a total limit shared by all running downloads and
  a per-download limit, in MB/s (empty / 0 = unlimited). Both apply together and
  changes take effect immediately, also for running downloads.
- **FloodWait**: all downloads pause for the time Telegram requests (chat-list
  and history scans pause separately); downloads already running finish first.
- **Errors**: network/server errors retry after 5 s, 10 s, 20 s; then the job is
  *failed* (retry it from History). A deleted message fails immediately.
- **Private chats and bots** can be monitored like groups. By default media in
  both directions is downloaded; set *Download direction* to *Received only*
  (globally in Settings, or per chat) to skip what your own account sent.
  Saved Messages always downloads everything. Deleted
  accounts are not listed.
- **Saved Messages**: listed first under *Add a chat* (search "saved" or
  "收藏"), or `tgdl monitor add me`. Files go to a `Saved Messages` folder.
  Media you forward there from a chat that tgdl already downloaded is skipped
  (same Telegram file).
- **Albums**: each item is its own job; missing album items are fetched
  automatically.
- **Ctrl+C**: stop accepting jobs, interrupt running downloads and put them
  back in the queue. Press twice to force quit.
- **Resume** (Settings → *Resume interrupted downloads*, on by default): after
  Ctrl+C, a crash, a network error or a FloodWait, the `.part` file is kept and
  the download continues where it stopped (from the last 512 KB boundary, after
  checking it is still the same Telegram file and not larger than expected).
  Photos and files of unknown size always restart. When turned off, unfinished
  `.part` files are deleted (also any left from earlier runs, at the next start)
  and downloads restart from zero. A job that finally fails drops its `.part`.
- **Telegram disconnects**: reconnects automatically; messages posted while
  offline are caught up.

## Web security

- Binds to 127.0.0.1; host-name allowlist against DNS rebinding (IP addresses
  localhost and this machine's own host name always accepted; other names via
  `ALLOWED_HOSTS`)
- One admin account (username + password), argon2id password hash verified off
  the event loop; a wrong username takes as long as a wrong password and both
  give the same error, so usernames cannot be probed
- Server-side sessions; cookie `HttpOnly; SameSite=Strict`; 2 h idle / 12 h
  absolute expiry; all sessions revoked when the password changes
- CSRF token + same-origin check on every state-changing request; the login
  form has its own CSRF token
- 5 failed logins from one IP (20 in total from other IPs) within 15 min →
  locked for 15 min. Logins from this machine (the SSH tunnel) only have the
  per-IP limit, so nobody on the LAN can lock you out
- Log lines cannot be forged: control characters in Telegram file names, chat
  names etc. are escaped (`\n`), so every log entry is exactly one line
- Downloaded folders are created `750` and files `640` (no access for other
  local users; private chats can contain personal data)
- Exposing the UI beyond localhost (`WEB_HOST=0.0.0.0`) sends the password over
  plain HTTP: prefer the SSH tunnel, or an HTTPS reverse proxy with
  `COOKIE_SECURE=true`
- Strict Content-Security-Policy (no inline scripts or styles), no framing,
  `no-store` caching; htmx is served locally, no CDN
- API hash, phone number and session data are never shown in the UI and are
  redacted from logs
- `.env`, the session file, the database and the logs are mode 600
  (`data/` and `logs/` 700)

## CLI reference

```
tgdl [--lang en|zh-TW] [--home DIR] COMMAND
  login                                    interactive Telegram login
  set-password [--username NAME]           set the web admin username and password
  serve                                    web UI + monitors + workers (foreground)
  monitor list|add|remove|enable|disable [CHAT]
  fetch CHAT [--limit N]                   one-shot download of the latest N messages
  systemd-unit [--system] [--user NAME]    print a systemd unit for this installation
```

`--home` (or `TGDL_HOME`) selects the directory holding `.env`, `data/` and
`logs/` (default: current directory). argparse's own headings (`usage:`,
`options:`) stay in English.

## Files

| Path | Content | Mode |
|---|---|---|
| `.env` | API credentials, allowed dirs, bind address | 600 |
| `data/tgdl.session` | Telegram login session — treat like a password | 600 |
| `data/tgdl.db` | settings, monitors, queue, history, web sessions | 600 |
| `logs/tgdl.log` | application log, always English, 10 MB × 5 | 600 |
| `logs/audit.log` | logins (with the username), settings and monitor changes, retries; `user=` is the web account, or `os:<name>` for CLI actions | 600 |

Log format: `timestamp | level | chat=… | msg_id=… | action=… | reason=… | details`.

## Troubleshooting

| Problem | Fix |
|---|---|
| `Not logged in to Telegram` | Run `tgdl login` again (e.g. after the session was terminated in Telegram) |
| Login page says the admin account is not set up | `tgdl set-password` (asks for a username and password). After upgrading from a version without usernames, run it once |
| Forgot the username or password | `tgdl set-password` sets both again |
| Locked out after wrong passwords | Wait 15 minutes, or stop tgdl and run `sqlite3 data/tgdl.db "DELETE FROM login_failures"` |
| Browser shows `Host not allowed` | You opened the UI by a host *name* other than this machine's own name. Use `http://localhost:8080` via the SSH tunnel or the server's IP, or add the name to `ALLOWED_HOSTS` in `.env` and restart |
| `Cannot start the web UI … Address already in use` | Another program uses the port: change `WEB_PORT` |
| "Directory is outside the allowed base directories" | Add the parent directory to `ALLOWED_BASE_DIRS` in `.env` and restart |
| Long FloodWait | Normal Telegram rate limiting; lower the concurrency in Settings |

## Development

```bash
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

Layout of `src/tgdl/`: `core/` (sanitizing, paths, categories, filters),
`storage/` (SQLite), `telegram/` (client, monitors, backfill), `downloader/`
(pipeline, queue, workers, FloodWait), `web/` (routes, templates, static),
`locales/` (en, zh-TW).

---

## 繁體中文說明

用您自己的 Telegram 帳號（MTProto / Telethon）下載已加入群組與頻道中的媒體，依對話、分類、日期自動整理，並透過本機網頁介面管理。只需要一個程式，可前景執行，也可設為 systemd 服務；不需要 Docker。

### 功能

- 同時監控多個對話，可個別啟用或停用，並可個別設定媒體類型、目錄、檔名前綴、檔案大小與檔名關鍵字過濾
- 依日期範圍回補歷史訊息
- 同時下載數可設 1 到 10，執行中即可調整；網頁上即時顯示進度
- **下載速率限制**（設定頁）：總上限由所有同時進行的下載共用，另可設定單一下載上限，單位 MB/s（留空或 0 = 不限制）；兩者同時生效，修改後立即套用，包括正在進行的下載
- 遇到 FloodWait 時，網頁會顯示倒數；錯誤會自動重試
- 依訊息與檔案去重，同一個檔案被轉發到多個對話時只會存一份
- 下載紀錄可搜尋、篩選，可重試失敗的下載，也可重新下載磁碟上已被刪除的檔案
- 日誌檢視可依等級篩選並即時更新；另有獨立的稽核日誌
- 網頁介面與 CLI 都支援繁體中文和英文

### 安裝（Debian 13）

```bash
sudo apt install python3-venv git
git clone https://github.com/josch0510/josch_tgdl.git tgdl && cd tgdl
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock -e .
cp .env.example .env && chmod 600 .env
$EDITOR .env
```

`.env` 的設定項目：

| 項目 | 說明 |
|---|---|
| `API_ID`、`API_HASH` | 到 <https://my.telegram.org> 的 *API development tools* 申請；不會出現在網頁或日誌中 |
| `ALLOWED_BASE_DIRS` | 允許寫入檔案的根目錄，多個目錄用 `:` 分隔。網頁上只能選擇這些目錄**底下**的位置 |
| `WEB_HOST`、`WEB_PORT` | 網頁介面監聽位址，預設 `127.0.0.1:8080` |
| `ALLOWED_HOSTS` | 額外允許的主機「名稱」，以逗號分隔（localhost、IP 位址與本機主機名稱一律可用） |
| `COOKIE_SECURE` | 只有透過 HTTPS 提供網頁時才設為 `true` |
| `TEMP_DIR` | 未完成下載（`*.part`）的暫存目錄，預設為此目錄下的 `data/partial`。建議與下載目錄放在同一顆磁碟（否則完成時會改用複製而非搬移） |

### 第一次執行

```bash
.venv/bin/tgdl --lang zh-TW login          # 電話、登入驗證碼、兩步驟驗證密碼
.venv/bin/tgdl --lang zh-TW set-password   # 網頁管理員帳號與密碼（密碼至少 12 字元）
.venv/bin/tgdl --lang zh-TW serve          # 前景執行，Ctrl+C 停止
```

若要在登出 SSH 後讓程式繼續執行，請在 `tmux` 或 `screen` 中啟動。

### 以 systemd 服務執行（選用）

除了前景執行 `tgdl serve`，也可以設成開機自動啟動、異常時自動重啟的服務。請先手動完成 `tgdl login` 和 `tgdl set-password`（需要互動輸入）。`tgdl systemd-unit` 會依**這份安裝**的實際路徑產生 unit 檔（範例在 `deploy/systemd/`）。

**使用者服務**（建議：以您自己的帳號執行，不需要 root）：

```bash
mkdir -p ~/.config/systemd/user
.venv/bin/tgdl --lang zh-TW systemd-unit > ~/.config/systemd/user/tgdl.service
systemctl --user daemon-reload
systemctl --user enable --now tgdl
sudo loginctl enable-linger "$USER"     # 不用登入也會在開機時啟動
systemctl --user status tgdl            # 顯示「monitors x/y, downloading a/b」
journalctl --user -u tgdl -f            # 即時日誌
```

**系統服務**（由 root 安裝、以您的帳號執行，沙箱更嚴格：只能寫入專案目錄與 `ALLOWED_BASE_DIRS`）：

```bash
.venv/bin/tgdl --lang zh-TW systemd-unit --system | sudo tee /etc/systemd/system/tgdl.service
sudo systemctl daemon-reload
sudo systemctl enable --now tgdl
journalctl -u tgdl -f
```

注意事項：

- 使用 `Type=notify`：`systemctl start` 會等 Telegram 與網頁介面都啟動後才回傳；程式卡住時 watchdog 會自動重啟；`systemctl stop` 等同 Ctrl+C 的正常停止
- 尚未登入 Telegram 或 `.env` 設定錯誤時，會以代碼 78 結束且**不會**反覆重啟；請先修正（例如停止服務後執行 `tgdl login`）再啟動
- 同一個目錄同時只能執行一個 `tgdl serve`：手動執行 `tgdl serve` 或 `tgdl login` 前，請先停止服務
- `git pull` 更新後：`systemctl --user restart tgdl`（系統服務則為 `sudo systemctl restart tgdl`）
- 系統服務：修改 `ALLOWED_BASE_DIRS` 後需重新產生 unit 檔（寫入權限依它設定），並執行 `daemon-reload`

### 透過 SSH tunnel 連線

網頁介面只監聽 127.0.0.1。請在您自己的電腦執行：

```bash
ssh -N -L 8080:127.0.0.1:8080 您的帳號@debian主機
```

然後用瀏覽器開啟 <http://localhost:8080>。

### 網頁功能

| 頁面 | 功能 |
|---|---|
| 儀表板 | 進行中的下載（進度、速度、剩餘時間，可停止並移除）、依下載順序列出的佇列（可依對話／檔名篩選，可移除單筆或全部等待中的檔案）、今日檔案數與下載量、各對話統計、FloodWait 倒數 |
| 對話監控 | 搜尋已加入的對話並加入監控；啟用、停用、移除；每個對話的個別設定；依日期範圍回補歷史訊息 |
| 下載紀錄 | 「已下載」：依對話、分類、日期、檔名搜尋，可重新下載磁碟上遺失的檔案。「失敗」：可重試或移除（單筆或全部） |
| 日誌 | 檢視 `tgdl.log` 或 `audit.log` 的最新內容，可依等級和文字篩選，並可即時更新 |
| 設定 | 預設目錄、同時下載數、下載速率上限（總計與單一下載，MB/s）、媒體類型、路徑模板、前綴、時區、分類對應、預設語言 |

所有設定都存在 SQLite 中，修改後立即生效，不需要重新啟動。

所有列表（監控中的對話、對話搜尋結果、歷史回補任務、各對話統計、下載紀錄、日誌）都有分頁：預設每頁 25 列，可改為 10、25 或 50 列，每個列表的選擇會分別記在瀏覽器中；在某一頁執行操作後，會回到同一頁。

### 轉發規則

每條規則會監看來源對話中的**新**訊息（任何對話皆可，不需先加入下載監控），把符合條件的訊息轉發到一個目的地。

- **條件**：檔案類型（相片／影片／音訊／語音／文件／壓縮檔／其他，符合任一勾選即可，分類規則與下載相同，含壓縮分割檔；例如只勾「壓縮檔」和「影片」就會轉發所有壓縮檔與影片）、關鍵字（每行一個，可選「符合任一」或「符合全部」，不分大小寫，比對文字與媒體說明）和／或「必須包含連結」，可限定網域（`example.com` 包含子網域；隱藏在文字下的連結也算）。所有設定的條件需同時成立
- **方式**：「轉發」（顯示「轉發自」）或「隱藏來源」；附件隨訊息一起轉發，相簿整組轉發
- 同一則訊息對同一個目的地只會轉發一次；由轉發產生的訊息不會再被轉發（不會互轉）
- 轉發會排隊並限速（設定頁：轉發間隔預設 5 秒、每小時上限預設 60 則）；遇到 FloodWait 或慢速模式會自動等待。**若 Telegram 限制了帳號（PeerFlood），會暫停所有轉發**，需到「轉發規則」頁手動恢復
- 來源若限制儲存或轉發內容，就無法轉發，轉發紀錄會顯示原因

轉發使用的是您自己的帳號：大量轉發或轉到別人的群組，可能導致帳號被限制，建議目的地使用您自己的頻道或群組。

### 檔案整理

預設路徑模板：

```
{base_dir}/{chat_name}/{category}/{YYYY}/{YYYY-MM-DD}/{prefix}{msg_id}_{filename}
```

- 日期是訊息時間換算成設定時區後的日期（預設 `Asia/Taipei`）；沒有檔名的相片，自動產生的檔名也使用同一個時區
- 分類判斷順序：先看 Telegram 媒體類型，再看副檔名，最後看 MIME 類型，都不符合則歸為 Others；對應規則可在「設定」頁修改
- 壓縮分割檔（`.7z.001`、`.zip.002`、`.z01`、`.r00`）會依原本的壓縮格式（7z、zip、rar）分類，自動歸入 Archives，不需要另外設定副檔名
- 每一段路徑都會經過清理：移除 `/`、`..` 與控制字元，並以 UTF-8 bytes 截斷到 255，不會切壞中文字元
- 最終路徑會在解析 symlink 之後確認位於 `ALLOWED_BASE_DIRS` 之下
- 下載時先寫入暫存目錄（`TEMP_DIR/job-<編號>.part`，不會出現在下載目錄中），確認大小正確後才搬移到下載目錄，之後才寫入下載紀錄；已存在的檔案不會被覆蓋，會自動加上 `_1`、`_2`

### 運作細節

- 佇列存在 SQLite，重新啟動後會繼續。每個對話可設定「下載優先順序」（高／一般／低）：高優先對話的排隊檔案（含歷史回補）最先下載，低優先最後；同一順序中即時訊息優先於歷史回補。調整後該對話已排隊的檔案會立即重新排序，進行中的下載不會被中斷；同一則訊息或同一個檔案不會重複加入佇列
- 遇到 FloodWait 時，進行中的下載會先完成，之後暫停到 Telegram 要求的時間結束
- 網路或伺服器錯誤會在 5、10、20 秒後重試，三次都失敗就標記為失敗，可到「下載紀錄」重試
- **私人對話與機器人**：可以和群組一樣加入監控。預設收到和自己傳送的媒體都會下載；把「下載方向」設為「只下載收到的」（可在設定頁設為全域預設，或在個別對話設定），就會略過自己帳號傳送的媒體。「我的收藏」一律全部下載。已刪除的帳號不會列出。「加入對話」可依類型篩選，也可用 @帳號 搜尋
- **我的收藏**：在「加入對話」清單最上方（可搜尋「收藏」），或執行 `tgdl monitor add me`；檔案存放在 `Saved Messages` 資料夾。從已下載過的對話轉存進來的同一個檔案會被略過
- 相簿的每個項目都是獨立的工作，缺漏的項目會自動補抓
- Ctrl+C 會停止接收新工作、中斷進行中的下載並放回佇列；連按兩次可強制結束
- **續傳**（設定頁「續傳中斷的下載」，預設開啟）：停止、異常中斷、網路錯誤或 FloodWait 時保留 `.part`，之後確認仍是同一個 Telegram 檔案且大小合理，就從最後一個 512 KB 邊界繼續下載。相片與大小不明的檔案一律重新下載
- 關閉續傳時，未完成的 `.part` 會被刪除（先前保留的也會在下次啟動時清除），並從頭下載；最終失敗的工作也會刪除其 `.part`
- 與 Telegram 斷線時會自動重連，並補收離線期間的訊息

### 疑難排解

| 狀況 | 解決方式 |
|---|---|
| 顯示「尚未登入 Telegram」 | 重新執行 `tgdl login` |
| 登入頁顯示尚未設定管理員帳號 | 執行 `tgdl set-password`（會詢問帳號與密碼）；從沒有帳號欄位的舊版升級後，需執行一次 |
| 忘記帳號或密碼 | 再執行一次 `tgdl set-password` 重新設定 |
| 密碼輸錯太多次被鎖定 | 等 15 分鐘；或停止 tgdl 後執行 `sqlite3 data/tgdl.db "DELETE FROM login_failures"` |
| 瀏覽器顯示 `Host not allowed` | 您用的主機名稱不是本機的主機名稱。請透過 SSH tunnel 使用 `http://localhost:8080`、改用伺服器 IP，或把該名稱加入 `.env` 的 `ALLOWED_HOSTS` 後重新啟動 |
| 「無法啟動網頁介面…Address already in use」 | 埠號被其他程式占用，請修改 `WEB_PORT` |
| 「目錄不在允許的下載根目錄之下」 | 在 `.env` 的 `ALLOWED_BASE_DIRS` 加入該目錄的上層目錄，然後重新啟動 |
| FloodWait 時間很長 | 這是 Telegram 正常的速率限制，可在「設定」頁調低同時下載數 |

注意：`tgdl --help` 中由 argparse 產生的標題（例如 `usage:`、`options:`）固定為英文，其餘說明文字會依語言顯示。
