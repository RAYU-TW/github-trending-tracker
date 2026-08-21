# GitHub 趨勢探測器（GitHub Trending Tracker）

放棄傳統 `created:>` 搜尋策略，改用「**趨勢資料快取 + 前後端分離**」架構：
後端定時把趨勢資料固化成靜態 JSON，前端純靜態讀取——頁面被開一萬次也不消耗任何 API 配額。

```
┌─────────────────┐    趨勢名單     ┌──────────────────────┐   批次補強(alias+fragment)
│ OSSInsight API  │ ─────────────▶ │      fetcher.py       │ ◀──────────────────────────┐
│ /trends/repos/  │                │ 清洗・指標・歷史・容錯   │                            │
└─────────────────┘                └───┬──────────────┬───┘                ┌────────────┴────────────┐
   能捕捉「老專案暴紅」                   │              │ history/*.json     │  GitHub GraphQL API      │
                                        │              ▼  （進版控）        │ （非 REST，省 Rate Limit）│
                    trending_data.json  │        ┌──────────────┐          └─────────────────────────┘
                                        ▼        │ 時間序列資產   │
                             ┌──────────────────┐└──────────────┘
                             │ index.html（靜態）│  ◀── Nginx 或 GitHub Pages
                             │ + PWA + RSS      │
                             └──────────────────┘        │
                                                          ▼  notify.py
                                              Discord / Telegram / Issue
```

## 核心指標：為什麼不只看星星

| 指標 | 定義 | 解決什麼問題 |
| --- | --- | --- |
| **暴紅倍率 surge** | 本期新增星數 ÷（總星數 ÷ 存在天數 × 期間天數 ＋ 5） | 5,648 星的專案一天漲 23 顆是常態、漲 800 顆才是異常。倍率把「相對自身基準跑多快」量化出來，這才是「老專案突然暴紅」的定義 |
| **實作密度** | 期間內 pushes + PR 數 | 星數暴增卻幾乎沒有程式活動 → 標記「疑似推爆」（多半是 awesome-list 或行銷）；反之標記「開發熱區」 |
| **連續上榜 / 加速度** | 由每日快照累積 | 連 5 天上榜和曇花一現是兩回事；加速度看的是「還在加速還是已退燒」 |

分母的 **+5 平滑常數**是刻意設計：純比值會嚴重高估冷門小專案（600 星的專案漲 26 顆就變 21 倍），
加上先驗後小專案必須真的漲很多才衝得上榜首。可用 `SURGE_PRIOR` 調整。
建立未滿 `FRESH_REPO_DAYS` 天的新專案不計算倍率——它的基準線就是自己，算出來恆為 1 左右。

## 檔案結構

| 檔案 | 用途 |
| --- | --- |
| `fetcher.py` | 抓取＋指標計算＋歷史快照＋輸出 `trending_data.json` / `feed.xml` / `api/v1/` 靜態端點 |
| `notify.py` | 比對昨日快照，推播今日新進榜到 Discord / Telegram / Issue |
| `API.md` | 對外 API 合約：端點、欄位字典、版本策略（也會發布到站台上） |
| `clients/` | 現成客戶端：`github_club.py`（Python，純標準庫）、`github-club.js`（瀏覽器/Node） |
| `index.html` | 單頁前端：倍率排序、走勢圖、徽章、搜尋、語言／主題過濾、網址狀態同步 |
| `sw.js` / `manifest.webmanifest` / `icon-*.png` | PWA：可加到手機主畫面、離線可看上次榜單 |
| `history/YYYY-MM-DD.json` | 每日精簡快照（進版控，約 12KB/天），時間序列的來源 |
| `Dockerfile` / `docker-compose.yml` / `nginx.conf` / `entrypoint.sh` | 容器化部署 |
| `.github/workflows/update_data.yml` | 每日排程：抓資料 → commit 歷史 → 發布 Pages → 推播 |

## 部署模式一：容器化（1Panel / WSL2）

```bash
cp .env.example .env        # 填入 GITHUB_TOKEN（建議；留空會降級且算不出倍率）
docker compose up -d --build
# 開啟 http://localhost:8080
```

容器啟動時抓一次，之後每 `REFRESH_INTERVAL_HOURS`（預設 24）小時背景更新。
歷史快照存在具名磁碟區 `trending-history`，容器重建也不會遺失——連續跑幾天後，
卡片上就會長出走勢圖與「連續 N 天」徽章。

## 部署模式二：GitHub Actions + Pages（零成本）

1. push 到 GitHub（預設分支 `main`）。
2. **一次性設定**：Repo → Settings → Pages → Build and deployment → Source 選 **GitHub Actions**。
3. 完成。每天台北時間 06:00 自動更新；也可在 Actions 頁手動 Run workflow。

Workflow 會把 `history/` 的新快照 commit 回 repo（因此 `permissions.contents` 為 `write`），
並用 `paths-ignore: history/**` ＋ commit 訊息 `[skip ci]` 雙重防止「commit → 觸發自己」的迴圈。
執行失敗時會自動開一則 Issue——排程默默失敗、資料悄悄過期是這類專案最常見的死法。

### 推播設定（選填）

到 Settings → Secrets and variables → Actions 新增任一組即可：

| Secret | 說明 |
| --- | --- |
| `DISCORD_WEBHOOK` | Discord 頻道設定 → 整合 → Webhook 的 URL |
| `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID` | 向 @BotFather 申請 bot 後取得 |

**沒有設定任何 secret 也不會失敗**——摘要會寫進 Actions 的 Job Summary。
想要每日 Issue 摘要就把 workflow 裡的 `NOTIFY_CREATE_ISSUE` 改成 `1`。
推播只針對「今天才新進榜」的專案，連續上榜的不會每天重複吵你。

## 對外 API（給其他模組取用）

fetcher 除了前端用的 `trending_data.json`，還會產生**版本化的靜態 API 端點**，
掛在 Pages / Nginx 上就是零伺服器、零金鑰、帶 CORS 的公開 API：

```
https://rayu-tw.github.io/github-trending-tracker/api/v1/
  ├─ meta.json                  期間清單與端點索引
  ├─ summary.json               各期間前 10 名精簡摘要
  └─ trending/{period}.json     單一期間完整資料
```

```python
import github_club                      # clients/github_club.py，純標準庫
github_club.surging(min_surge=3)        # 暴紅倍率 >= 3 的專案
```

欄位字典、版本策略與 JS 用法見 **[API.md](API.md)**。
根目錄的 `trending_data.json` 屬前端專用、不在合約內；程式化取用一律走 `api/v1/`。

## 本地開發（不經 Docker）

```bash
pip install -r requirements.txt
export GITHUB_TOKEN=ghp_xxx          # PowerShell: $env:GITHUB_TOKEN="ghp_xxx"
export HISTORY_DIR=history
python fetcher.py                    # 產生 trending_data.json
python -m http.server 8000           # 直接雙擊 index.html 會被 CORS 擋，需走 http
```

## 環境變數

| 變數 | 預設 | 說明 |
| --- | --- | --- |
| `GITHUB_TOKEN` | （空） | 無需任何 scope。未提供時跳過 GraphQL 補強，也算不出暴紅倍率 |
| `TRENDING_PERIODS` | `past_24_hours,past_week` | 亦支援 `past_month`、`past_3_months`（OSSInsight 未提供 72 小時檔位） |
| `TRENDING_LANGUAGE` | `All` | 語言過濾，如 `Python` |
| `TOP_N` | `50` | 每期間保留專案數（上限 100） |
| `OUTPUT_FILE` | `./trending_data.json` | 輸出路徑 |
| `HISTORY_DIR` | （空＝停用） | 歷史快照目錄 |
| `HISTORY_WINDOW` | `14` | 走勢圖與連續上榜的回看天數 |
| `FRESH_REPO_DAYS` | `14` | 建立未滿幾天的專案不算倍率 |
| `SURGE_PRIOR` | `5` | 倍率平滑常數；調大偏好大專案，調小容易讓小專案衝榜 |
| `SITE_URL` | （空） | 填了才產生 `feed.xml`（RSS 需要絕對網址） |
| `API_DIR` | `OUTPUT_FILE` 同目錄下的 `api/` | 靜態 API 端點輸出目錄（見 `API.md`） |
| `REFRESH_INTERVAL_HOURS` | `24` | （僅容器）背景更新頻率；`0` = 只在啟動時抓一次 |

推播相關變數見 `notify.py` 檔頭註解（門檻、語言白名單、是否排除推爆等）。

## 前端功能

- **網址狀態同步**：`?p=past_week&lang=Rust&sort=surge&topic=llm&nohype=1` 可分享、可書籤，上一頁能用
- **主題過濾**：GraphQL 帶回 repositoryTopics，可用 llm / devtools 這種維度篩選，點卡片上的標籤即可套用
- **陳舊警示**：資料超過 48 小時未更新自動跳紅色橫幅，不讓你看著過期資料以為一切正常
- **PWA**：手機可加到主畫面；資料 network-first、外殼 stale-while-revalidate，離線也看得到上次的榜單
- **RSS**：`feed.xml` 依暴紅倍率排序，可直接丟進閱讀器

## 容錯設計

- **重試機制**：Timeout／連線錯誤／HTTP 429／5xx 一律指數退避重試（2s → 4s → 8s），並尊重 `Retry-After`
- **降級模式**：無 token、token 失效（401）或 GraphQL 全掛時，仍以 OSSInsight 資料完成輸出，前端顯示「降級模式」
- **部分失敗不中斷**：單一期間、單一 GraphQL 批次、單一損毀的歷史檔都只記 log 並跳過
- **原子性寫檔**：先寫暫存檔再 `os.replace`，避免前端讀到半份 JSON
- **全部失敗才退出**：非零離開碼且**不覆寫**既有 JSON，寧可顯示舊資料也不要清空

## Rate Limit 帳本

| 來源 | 額度 | 本系統單次用量 |
| --- | --- | --- |
| OSSInsight 公開 API | 600 次/小時/IP | 期間數（預設 2 次） |
| GitHub GraphQL | 5,000 點/小時（Actions 內建 token 為 1,000） | 約 3 點（100 repo ÷ 40/批） |
