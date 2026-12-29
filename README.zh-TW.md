[English](README.md) | 繁體中文

# chrome-agent

## 推廣重點 ／ Why & Highlights

> **讓 AI agent 用正版 Chrome 做事，而且不搶你的畫面。**<br>
> **Let your AI agent use the real Chrome without taking over your screen.**

一般 agent 瀏覽器會跳視窗、搶焦點、背景分頁卡住，甚至動到你日常的瀏覽器資料。<br>
Agent browsers pop up windows, steal focus, stall in the background, or end up touching your everyday profile.

- **常駐多帳號登入態＆零密碼 Google SSO 工作流**：每個隔離 Profile 只需用 `chrome-agent show` 登入一次 Google，再 `hide` 收回背景；之後支援 Continue with Google 的網站皆可免填帳密一鍵登入，登入態有效期間長期保持<br>**Persistent Sign-In & Zero-Password Google SSO**: sign in to Google once per isolated profile (`show`, sign in, `hide`); afterwards *Continue with Google* sites need no password while the session stays valid
- **145 秒同步自動轉背景非阻塞派發、`--chat-url` 原串續聊＆`--summary-head` 分層大綱索引（v1.1）**：`dispatch`／`followup` 預設同步等待 145 秒，超時不斷線優雅轉入無視窗背景程序並回傳 `status="running"`＋`task_id`；支援 `--chat-url`（即使原分頁已關閉亦可自動重開原對話續聊）與 `--summary-head` 精確 `Lxx–Lyy` 行號章節索引，同連線 `task-status` 與 `ping` 完全非阻塞秒回<br>**145s Sync-to-Background Non-Blocking Dispatch, `--chat-url` & `--summary-head` (v1.1)**: waits up to 145 s synchronously, hands off cleanly to a background worker with `task_id`, resumes closed tabs via `--chat-url`, and builds verified `Lxx–Lyy` section indexes via `--summary-head`
- **Fail-Closed Draft Guard 草稿防撞保護＆預熱待命分頁池（v1.1）**：輸入清空、送出或關閉分頁前掃描頁面上所有對話／可編輯輸入區（支援 `contenteditable=""`／`plaintext-only`、暫時隱藏區塊內之多行草稿，並透過 React 內部 `_valueTracker` 識別受控單行／多行輸入框——已於 React 18.3.1 實測驗證，若為預填之 React 單行文字欄則採偏安全拒絕覆蓋；非 React 之搜尋框、隱藏單行 `<input>`、隱藏未改動 `<textarea>` 與未修改之靜態單行預設值則自動放行），偵測到未送出草稿或輸入框不可讀時預設拒絕覆蓋與關閉（除非顯式傳入 `--force-overwrite-draft`／`--force-clear-draft`；同 Profile 多張草稿頁以清單完整登記不互相覆蓋）；`prepare-pool`／`pool-status`／`clean-pool` 預熱待命分頁並自動跳過忙碌中與有草稿分頁<br>**Fail-Closed Draft Guard & Pre-warmed Tab Pool (v1.1)**: scans editable composers on a tab (including temporarily hidden `<textarea>` / `contenteditable` blocks and React controlled inputs via `_valueTracker`, verified on React 18.3.1; excludes non-React search boxes, hidden `<input>` / hidden unmodified `<textarea>` fields, and unmodified static `<input>` default values) and fails closed on unsent or unreadable drafts (multi-draft list per profile) while pre-warming standby off-screen tabs
- **官方 Chrome、獨立設定檔、停在螢幕外**<br>Official Chrome in an isolated profile, parked off-screen
- **JSON CLI、MCP Server、Agent Skill 共用一套核心**<br>JSON CLI, MCP server and Agent Skill on one core
- **CDP 只綁 127.0.0.1，只關自己開的東西**<br>CDP bound to 127.0.0.1 only; closes only what it opened
- **只用 Python 標準函式庫**<br>Python standard library only

## 快速上手

```bash
git clone https://github.com/TWilightStudio-AI/chrome-agent.git
cd chrome-agent
pip install .
chrome-agent start                       # 正版 Chrome，停在螢幕外
chrome-agent open https://example.com
chrome-agent eval "document.title"       # 回一行 JSON
chrome-agent stop
```

需要 Python 3.10+ 與 Google Chrome。完整指令與參數見下文。

---

## 完整說明

**讓 AI Agent 直接操控「正版 Google Chrome」——完全隔離、離屏不搶焦點、背景不休眠、只綁 127.0.0.1。**
一套核心、三種介面：**JSON CLI**、**MCP Server**、**Agent Skill**。Claude Code、Codex、Cursor、Antigravity、Orca 或你自建的 Agent 都能即裝即用。純 Python 標準函式庫，**零第三方相依**。


---

## 為什麼要用它

常見的 Agent 瀏覽器方案（headless Playwright/Puppeteer、各種 Electron 封裝）在實戰常卡在四件事：容易被網站判定為自動化、開窗一直搶走你的游標焦點、背景分頁被休眠卡死、記憶體越吃越多。chrome-agent 針對這四點設計：

| 痛點 | chrome-agent 的做法 |
|---|---|
| 被判定自動化 | 跑你電腦上的**官方正版 Chrome**（有真視窗、真 GPU 管線），不是 headless 殼 |
| 搶焦點、跳視窗 | Windows：`SetWindowPos` + `SWP_NOACTIVATE` 停到螢幕外 **(-7200, 0)**，chrome-agent 啟動的程序一律 `CREATE_NO_WINDOW`（`0x08000000`）、`SW_SHOWNOACTIVATE`，加上**離屏守衛**在視窗「建立的瞬間」就移走；macOS：`open -g` 背景啟動＋`LaunchAgent`（Aqua 工作階段）＋停靠在所有螢幕右緣之外 |
| 背景分頁被休眠 | 內建反節流三旗標：`--disable-backgrounding-occluded-windows`、`--disable-renderer-backgrounding`、`--disable-background-timer-throttling`，再加 CDP 焦點模擬，離屏分頁的 `visibilityState` 仍是 `visible`、計時器與 `requestAnimationFrame` 照常跑 |
| 記憶體 | 一個 Chrome、多個 Profile，關分頁就釋放。實測（Windows 11、Chrome 159、1 個空白分頁）待機約 **570–690 MB**（11–13 個程序工作集總和，含共用記憶體；多次實測）；開 3 個分頁約 960 MB |
| 安全 | CDP **只綁 `127.0.0.1`**，且每個指令都先驗證「這顆瀏覽器是我自己啟動的」，絕不碰你日常用的 Chrome |

**完全隔離**：獨立 `--user-data-dir`（預設 `~/.chrome-agent/user-data`），可再分 `Default`、`Profile 1..N` 多個設定檔（不同帳號互不干擾），與你平常的 Chrome 設定、Cookie、擴充功能完全分開。

---

## 安裝

需求：Python **3.10+**、Google Chrome（Windows／macOS；Linux 也可用 headless 或一般視窗模式）。

```bash
pip install .            # 在本專案根目錄；會安裝 chrome-agent、chrome-agent-mcp、chrome-agent-keepalive 三個指令
chrome-agent doctor      # 檢查 Chrome、狀態資料夾、127.0.0.1 邊界
```

不想安裝也可以直接跑：`python -m chrome_agent ...`（先把 `src` 加進 `PYTHONPATH`）。

---

## 30 秒上手（CLI）

每個指令都只印**一行 JSON**：成功 `{"ok": true, "command": ..., "result": {...}}`，失敗 `{"ok": false, "error": {"code": ..., "message": ...}}`。結束碼：0 成功、1 操作失敗、2 參數或設定錯誤。

```bash
chrome-agent start                                   # 離屏啟動（預設埠 9222，只綁 127.0.0.1）
chrome-agent open https://example.com                # 開新分頁 → 回傳分頁 id
chrome-agent eval "document.title"                   # 執行 JS、回傳 JSON 值（支援 Promise）
chrome-agent click "button[type=submit]"             # 對 CSS 選擇器做真實滑鼠點擊
chrome-agent type "hello" --selector "#q" --submit   # 輸入文字並按 Enter
chrome-agent eval "document.body.innerText" --frame inner   # 在 iframe 內執行
chrome-agent shot --path page.png --full-page        # 截圖
chrome-agent tabs                                    # 列分頁（owned=true 代表是 chrome-agent 開的）
chrome-agent show --target <分頁id>                  # 把該視窗移到螢幕上，讓真人操作
chrome-agent hide                                    # 把所有視窗收回螢幕外
chrome-agent close <分頁id>                          # 只關 chrome-agent 自己開的分頁（內建 Draft Guard 草稿防撞）
chrome-agent cleanup --max-age 60                    # 清掉過期分頁（自動跳過忙碌中與有草稿分頁）
chrome-agent prepare-pool --url https://example.com --count 2   # 預熱離屏待命分頁池
chrome-agent pool-status                             # 檢視預熱分頁池與多草稿保護清單
chrome-agent clean-pool                              # 清理閒置預熱分頁（自動跳過執行中與有草稿分頁）
chrome-agent dispatch "整理重點" --url https://example.com --summary-head --wait-seconds 145
chrome-agent followup "針對第二點深入分析" --conv-id <分頁id>
chrome-agent followup "原分頁關閉後按網址續聊" --chat-url https://example.com/chat/123
chrome-agent task-status <任務id>                    # 非阻塞查詢已轉入背景之長任務狀態
chrome-agent stop                                    # 乾淨關閉（只關自己啟動的那顆）
```

全域參數（可放在指令前或後）：`--port`（預設 9222）、`--profile`（如 `"Profile 2"` 或設定檔裡的別名）、`--config`、`--home`、`--user-data-dir`、`--mode offscreen|headless`。

> 你平常的 Chrome 若也開了 9222 遠端除錯，chrome-agent 會**拒絕**操作它（錯誤碼 `not_ours`），請改用 `--port 19222` 之類的獨立埠。

### 多 Profile（多帳號分離）

```bash
chrome-agent open https://example.com --profile "Profile 2"
```

同一個隔離資料夾裡可有多個 Chrome 設定檔；指定 `--profile` 時，chrome-agent 會把開窗請求轉交給執行中的 Chrome，並在離屏守衛保護下讓新視窗直接出現在螢幕外。也可在 `config.json` 設別名，例如 `"work": {"directory": "Profile 1"}`。

---

## 常駐登入與 Google SSO 免填帳密

隔離 user-data-dir 裡的每個 Profile 各自把 Cookie 存在硬碟上。你親手登入一次，之後 agent 沿用這個登入態。

```bash
chrome-agent start
chrome-agent open https://accounts.google.com --profile "Profile 2"   # 回傳分頁 id
chrome-agent show --target <分頁id>     # 視窗移到你的螢幕上
#   -> 你自己登入（密碼、兩步驟驗證、驗證碼）
chrome-agent hide                       # 收回螢幕外；登入狀態留在 Profile 2
```

之後 agent 自己就能完成：

```bash
chrome-agent open https://app.example.com/login --profile "Profile 2"
chrome-agent click "<Continue with Google 按鈕的選擇器>" --target <分頁id>
```

按鈕導向 Google 有兩種方式：

- **同分頁跳轉**：分頁前往 `accounts.google.com` 再跳回來。用 `chrome-agent info --target <分頁id>` 查看；若出現帳號選擇畫面，點你要的帳號。
- **彈出視窗**（`window.open`）：`click` 會把它列在 `new_tabs`（`tabs` 會顯示它的 `opener`），新視窗停在螢幕外。用 `--target <彈窗id>` 操作；它自行關閉後，回原分頁繼續（原分頁仍是預設目標）。

使用前要知道：

- 只有第一次登入或之後需要真人接手時才要輸入密碼。不支援 Google 登入的網站，一樣用 `show`／登入／`hide` 三步驟。
- 登入態的有效期由網站與 Google 決定。過期，或出現授權同意、兩步驟驗證、驗證碼畫面時，再由真人接手。chrome-agent 不會代解，背景保活只讓 Chrome 持續執行，不檢查你是否仍在登入中。
- 同意網站的授權畫面，等於讓它存取你的 Google 帳號：agent 應先問過你。
- `show` 是唯一會把視窗放到螢幕上的指令，而且不要求鍵盤焦點；若視窗被其他視窗蓋住，請從工作列或 Dock 點選。headless 模式沒有視窗，所以 `show`、`hide` 需使用預設的離屏模式。
- 網頁在點擊約一秒之後才彈出的視窗攔不到；`chrome-agent hide` 可把所有視窗收回。

---

## MCP Server

```bash
chrome-agent-mcp --port 9222
```

標準並發非阻塞 stdio JSON-RPC 2.0（同時相容逐行 JSON 與 `Content-Length` 標頭封裝），支援 `initialize`、`tools/list`、`tools/call`、`ping`；不依賴任何 MCP 框架。提供 24 個工具：`chrome_status`、`chrome_start`、`chrome_stop`、`chrome_open`、`chrome_navigate`、`chrome_tabs`、`chrome_info`、`chrome_frames`、`chrome_eval`、`chrome_click`、`chrome_type`、`chrome_inspect_draft`、`chrome_screenshot`（直接回傳圖片）、`chrome_show`、`chrome_hide`、`chrome_close`、`chrome_cleanup`、`chrome_prepare_pool`、`chrome_pool_status`、`chrome_clean_pool`、`chrome_dispatch`、`chrome_followup`、`chrome_task_status`、`chrome_doctor`。

當 `chrome_dispatch` 或 `chrome_followup` 同步等待長任務（預設 `wait_seconds=145` 秒、上限 `165` 秒，超時不斷線優雅轉入背景回傳 `status="running"`＋`task_id`，避開 MCP 客戶端 3 分鐘逾時限制）期間，同一條 stdio 連線上併發送入的 `ping`、`chrome_status`、`chrome_pool_status` 與 `chrome_task_status` 皆可毫秒級非阻塞即時回應。

各家設定範例在 [`mcp/`](./mcp/README.md)：Claude Desktop、Claude Code、Cursor、Antigravity、Codex。例如 Claude Code：

```bash
claude mcp add chrome-agent -- chrome-agent-mcp --port 9222
```

## Agent Skill

把 [`skills/chrome-agent/`](./skills/chrome-agent/SKILL.md) 整個資料夾複製到你的 Agent 技能目錄（例如 `~/.claude/skills/`、`~/.agents/skills/` 或專案內 `.claude/skills/`）即可。技能檔寫明了啟動、多 Profile、CLI 與 MCP 用法，以及**遇到兩步驟驗證、驗證碼、「我不是機器人」時一律停手交給人**的規範。

---

## 背景保活（選配）

讓 Agent 專用的 Chrome 開機登入後自動待命、掛掉自動拉起、定期清掉自己開過的過期分頁，並寫出 `~/.chrome-agent/state/health-<port>.json`：

```bash
python scripts/install_keepalive.py install --interval 5 --dry-run   # 先看會註冊什麼
python scripts/install_keepalive.py install --interval 5
python scripts/install_keepalive.py uninstall
```

- **Windows**：隱藏的工作排程器工作（登入時＋每 N 分鐘、互動工作階段、最低權限），由 `pythonw.exe` 執行 `scripts/hiddenrun.pyw`，再以 `CREATE_NO_WINDOW` 啟動保活程式——就算 Windows Terminal 是預設終端機，也**不會閃任何黑框**。
- **macOS**：使用者層級 `LaunchAgent`，`LimitLoadToSessionType=Aqua`，在登入的圖形工作階段裡跑。

---

## 安全邊界（摘要，詳見 [docs/SECURITY.md](./docs/SECURITY.md)）

- CDP 只走 `127.0.0.1`；設定檔寫其他 host 直接拒絕；`extra_args` 不准覆寫 `--remote-debugging-*`、`--user-data-dir`。
- 每個指令先比對「狀態檔記下的 PID＋DevTools socket id」與瀏覽器實際回報的值，不符就拒絕——不會誤操作或誤關你的日常 Chrome。
- 只關自己啟動的 PID、只關自己開的分頁（要關別的分頁必須明確加 `--force`）。
- 網址只允許 `http(s)://` 與 `about:blank`（擋 `javascript:`、`file:`、`chrome://`）。
- 只有明確呼叫 `show` 指令時，視窗才會放到螢幕上。
- **不儲存、不輸入任何密碼**（程式直接拒絕對密碼欄、一次性驗證碼欄輸入）；不准把日常 Chrome 的設定檔資料夾當成 user-data-dir；需要帳密時請外接你自己的密碼管理工具（見 SECURITY.md 的介面說明）。

## 架構

見 [docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md)：離屏停靠與守衛、反節流旗標、多 Profile 的限制與解法、身分驗證流程。

## 測試

```bash
python scripts/test_all.py            # 離線：語法、單元測試（mock CDP、CLI／MCP 契約、平台參數）、脫敏掃描
python scripts/smoke_test.py          # 真 Chrome 端到端（獨立暫存 profile、埠 19222、前景取樣、零殘留檢查）
python scripts/verify_sanitize.py     # 開源脫敏掃描
```

## 致謝（Acknowledgements）

v1.1 之 145 秒同步自動轉背景 MCP 防逾時交接、預熱對話分頁池與編輯器草稿安全防撞設計，致謝開源專案 [hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock)（MIT License, Copyright (c) 2026 GeminiDock contributors）之啟發，並以純 Python 標準函式庫針對通用 Chrome DevTools Protocol 全新架構實作。詳見 [CHANGELOG.md](./CHANGELOG.md)。

## 授權

MIT License — Copyright (c) 2026 TWilight Studio，見 [LICENSE](./LICENSE)。
