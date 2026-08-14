# GitHub 趨勢探測器（GitHub Trending Tracker）

放棄傳統 `created:>` 搜尋策略，改用「**趨勢資料快取 + 前後端分離**」架構：
後端定時把趨勢資料固化成靜態 JSON，前端純靜態讀取——頁面被開一萬次也不消耗任何 API 配額。

```
┌─────────────────┐    趨勢名單     ┌──────────────────────┐   批次補強(alias+fragment)
│ OSSInsight API  │ ─────────────▶ │      fetcher.py       │ ◀──────────────────────────┐
│ /trends/repos/  │                │  清洗・合併・容錯・重試  │                            │
└─────────────────┘                └──────────┬───────────┘                ┌────────────┴────────────┐
   能捕捉「老專案暴紅」                          │ trending_data.json         │  GitHub GraphQL API      │
                                              ▼                            │ （非 REST，省 Rate Limit）│
                                   ┌──────────────────────┐                └─────────────────────────┘
                                   │ index.html（純靜態）   │
                                   │ 搜尋／語言過濾／排序     │  ◀── Nginx 或 GitHub Pages 供應
                                   └──────────────────────┘
```

## 檔案結構

| 檔案 | 用途 |
| --- | --- |
| `fetcher.py` | 資料抓取＋清洗＋輸出 `trending_data.json`（含重試與降級容錯） |
| `requirements.txt` | Python 依賴（僅 `requests`） |
| `index.html` | 單頁前端：期間切換、搜尋、語言過濾、排序（零外部依賴） |
| `Dockerfile` / `docker-compose.yml` | 容器化部署（python:3.10-slim + Nginx 單容器） |
| `nginx.conf` / `entrypoint.sh` | Nginx 站台設定；啟動時抓一次資料＋可選背景定時更新 |
| `.github/workflows/update_data.yml` | 每日排程抓資料並發布到 GitHub Pages（零成本託管） |

## 部署模式一：容器化（1Panel / WSL2）

```bash
cp .env.example .env        # 填入 GITHUB_TOKEN（建議；留空會自動降級）
docker compose up -d --build
# 開啟 http://localhost:8080
```

容器啟動時會先抓一次資料，之後每 `REFRESH_INTERVAL_HOURS`（預設 24）小時在背景自動更新。
在 1Panel 中直接匯入本 `docker-compose.yml` 即可，環境變數於面板中設定。

## 部署模式二：GitHub Actions + Pages（零成本）

1. 將本專案 push 到 GitHub（預設分支 `main`；若用其他分支請調整 workflow 的 `push.branches`）。
2. **一次性設定**：Repo → Settings → Pages → Build and deployment → Source 選 **GitHub Actions**。
3. 完成。排程每天 06:00（台北時間）自動更新；也可在 Actions 頁面手動 Run workflow。
   - 不需要建立任何 Secret，內建 `GITHUB_TOKEN` 就能呼叫 GraphQL。
   - 公開 repo 60 天無活動時 GitHub 會暫停排程，到 Actions 頁按 Enable 恢復。

## 本地開發（不經 Docker）

```bash
pip install -r requirements.txt
export GITHUB_TOKEN=ghp_xxx          # PowerShell: $env:GITHUB_TOKEN="ghp_xxx"
python fetcher.py                    # 產生 trending_data.json
python -m http.server 8000           # 直接雙擊 index.html 會被 CORS 擋，需走 http
# 開啟 http://localhost:8000
```

## 環境變數

| 變數 | 預設 | 說明 |
| --- | --- | --- |
| `GITHUB_TOKEN` | （空） | 無需任何 scope。未提供時跳過 GraphQL 補強，僅輸出 OSSInsight 欄位 |
| `TRENDING_PERIODS` | `past_24_hours,past_week` | 亦支援 `past_month`、`past_3_months`（OSSInsight 未提供 72 小時檔位） |
| `TRENDING_LANGUAGE` | `All` | 語言過濾，如 `Python` |
| `TOP_N` | `50` | 每期間保留專案數（上限 100） |
| `OUTPUT_FILE` | `./trending_data.json` | 輸出路徑 |
| `REFRESH_INTERVAL_HOURS` | `24` | （僅容器）背景更新頻率；`0` 表示只在啟動時抓一次 |

## 容錯設計

- **重試機制**：Timeout／連線錯誤／HTTP 429／5xx 一律指數退避重試（2s → 4s → 8s），並尊重 `Retry-After`。
- **降級模式**：無 token、token 失效（401）或 GraphQL 全掛時，仍以 OSSInsight 資料完成輸出，前端顯示「降級模式」提示。
- **部分失敗不中斷**：單一期間、單一 GraphQL 批次失敗只記 log 並跳過；全部失敗才以非零碼退出，且**不覆寫**既有 JSON。
- **原子性寫檔**：先寫暫存檔再 `os.replace`，避免前端讀到半份 JSON。

## Rate Limit 帳本

| 來源 | 額度 | 本系統單次用量 |
| --- | --- | --- |
| OSSInsight 公開 API | 600 次/小時/IP | 期間數（預設 2 次） |
| GitHub GraphQL | 5,000 點/小時（Actions 內建 token 為 1,000） | 約 3 點（100 repo ÷ 40/批） |
