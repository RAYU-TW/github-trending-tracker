# GITHUB CLUB — 靜態 API 合約（v1）

給其他模組取用趨勢資料的正式介面。純靜態檔案掛在 GitHub Pages 上：
**沒有伺服器、沒有金鑰、沒有配額**，任何語言直接 GET 即可（回應皆帶 `Access-Control-Allow-Origin: *`，瀏覽器跨域也能用）。

```
Base URL：https://rayu-tw.github.io/github-trending-tracker/api/v1/
```

| 端點 | 內容 | 大小級距 |
| --- | --- | --- |
| `meta.json` | schema 版本、產生時間、期間清單與端點索引 | ~1 KB |
| `summary.json` | 各期間**前 10 名**的精簡摘要（widget / bot 適用） | ~10 KB |
| `trending/{period}.json` | 單一期間的**完整**資料（欄位最全） | ~100 KB |

`{period}` 目前有 `past_24_hours`、`past_week`（實際清單以 `meta.json` 的 `periods` 為準；
OSSInsight 另支援 `past_month`、`past_3_months`，未來可能啟用）。

```bash
curl -s https://rayu-tw.github.io/github-trending-tracker/api/v1/summary.json | jq '.periods.past_24_hours.repos[0]'
```

## 更新頻率與快取

- 資料由 GitHub Actions 排程產生，**每天台北時間 06:00 更新**（另有手動觸發）。
- 所有端點的 `generated_at` 一致，可據此判斷資料新鮮度。
- GitHub Pages 會回 `ETag`：重複輪詢請帶 `If-None-Match`，資料未變時是免流量的 `304`。
- 建議取用端快取 15 分鐘以上；`meta.json` 最後寫入，可當作整組端點就緒的訊號。

## 端點結構

### `meta.json`

```json
{
  "schema_version": 1,
  "generated_at": "2026-08-21T22:00:00Z",
  "language_filter": "All",
  "enriched": true,
  "history_days": 14,
  "fresh_repo_days": 14.0,
  "surge_prior": 5.0,
  "sources": { "trending_list": "OSSInsight (https://ossinsight.io)", "repo_details": "GitHub GraphQL API" },
  "periods": [
    { "id": "past_24_hours", "label": "過去 24 小時", "days": 1.0, "count": 50, "endpoint": "trending/past_24_hours.json" }
  ],
  "endpoints": { "meta": "meta.json", "summary": "summary.json", "trending": "trending/{period}.json" },
  "docs": "../../API.md"
}
```

### `trending/{period}.json`

```json
{
  "schema_version": 1,
  "generated_at": "…",
  "period": "past_24_hours",
  "label": "過去 24 小時",
  "days": 1.0,
  "language_filter": "All",
  "enriched": true,
  "count": 50,
  "repos": [ { "…見下方欄位字典…" } ]
}
```

`repos` 依 `rank` 升冪排序（OSSInsight 趨勢綜合分數的名次）。要依暴紅倍率、星數等
重新排序請在取用端自行處理（欄位都在）。

### `summary.json`

各期間前 10 名，每筆只保留：`rank`、`full_name`、`url`、`description`、`language`、
`stars_gained`、`stars_total`、`surge`、`is_new`、`is_hype`、`is_active`、`streak`。

## 欄位字典（repos[]）

**通則：`null` 代表「無資料／此數字無意義」，不是 0。**

| 欄位 | 型別 | 說明 |
| --- | --- | --- |
| `rank` | int | 期間內趨勢名次（OSSInsight 綜合分數排序） |
| `full_name` | string | `owner/repo` |
| `url` | string | GitHub 連結 |
| `description` | string\|null | 專案描述 |
| `language` | string\|null | 主要語言；`language_color` 為其代表色（hex） |
| `topics` | string[] | GitHub topics（最多 6 個） |
| `stars_gained` | int\|null | **本期間內**新增星數（增量，非總數） |
| `forks_gained` | int\|null | 本期間內新增 fork 數 |
| `pushes` / `pull_requests` | int\|null | 本期間內推送／PR 數 |
| `code_activity` | int | `pushes + pull_requests`（實作密度的原料） |
| `score` | float\|null | OSSInsight 趨勢綜合分數 |
| `stars_total` / `forks_total` | int\|null | 目前總星數／fork 數（GraphQL 補強；降級時為 null） |
| `created_at` / `pushed_at` | string\|null | ISO 8601 時間 |
| `age_days` | float\|null | 專案存在天數 |
| `license` | string\|null | SPDX 授權代碼 |
| `archived` | bool | 是否已封存 |
| `avatar_url` | string\|null | 擁有者頭像 |
| `enriched` | bool | 這筆是否經過 GraphQL 補強（false = 降級資料） |
| `surge` | float\|null | **暴紅倍率**＝本期新增星數 ÷（歷史平均日增星 × 期間天數 ＋ 平滑常數 5）。>3 約可視為異常暴紅。null＝算不出有意義的值（未補強，或專案太新） |
| `is_fresh_repo` | bool | 建立未滿 `fresh_repo_days`（14）天的新專案（不計倍率） |
| `is_hype` | bool | **疑似推爆**：星數暴增（≥30）但幾乎沒有程式活動（≤2），多半是清單型／行銷專案 |
| `is_active` | bool | 開發熱區：期間內程式活動 ≥ 20 |
| `spark` | (int\|null)[] | 近 N 日（含今天，最後一格）每日新增星數；null＝該日未上榜 |
| `streak` | int | 連續上榜天數（含今天） |
| `is_new` | bool\|null | 今天才新進榜；null＝沒有昨日快照可判斷 |
| `accel` | float\|null | 今日新增星數 ÷ 近 3 次上榜平均；>1 代表還在加速 |

## 版本策略

- `v1` 之內只做**加法**：可能新增欄位，既有欄位的型別與語意不變。取用端請忽略不認識的欄位。
- 破壞性變更會另開 `api/v2/`，`v1` 保留至少一個棄用週期。
- `schema_version` 為整數，隨路徑版本對應。

## 現成客戶端

站台直接提供兩個零依賴客戶端，內建快取與離線容錯（網路失敗退回上次成功資料）：

**Python 3.8+（純標準庫）** — 複製 [`clients/github_club.py`](https://rayu-tw.github.io/github-trending-tracker/clients/github_club.py) 進你的專案：

```python
import github_club

github_club.top(5, sort="surge")                 # 依暴紅倍率取前 5
github_club.by_language("Python", "past_week")   # 過去一週的 Python 專案
github_club.surging(min_surge=3)                 # 倍率 >= 3 的暴紅清單
github_club.new_today()                          # 今天新進榜
github_club.search("llm")                        # 關鍵字搜尋

# 自架 Docker 版：GitHubClub(base_url="http://localhost:8080/api/v1/")
```

**JavaScript（瀏覽器 / Node 18+，ESM）** — 可直接從站上 import：

```html
<script type="module">
  import { club } from "https://rayu-tw.github.io/github-trending-tracker/clients/github-club.js";
  const hot = await club.surging(3);
  document.body.textContent = hot.map(r => r.full_name).join("、");
</script>
```

其他語言直接打端點即可，例如 PowerShell：

```powershell
(Invoke-RestMethod "https://rayu-tw.github.io/github-trending-tracker/api/v1/summary.json").periods.past_24_hours.repos | Select-Object full_name, stars_gained, surge
```

## 附註

- 站台根目錄的 `trending_data.json` 與 `feed.xml` 是**前端與 RSS 專用**，欄位可能隨前端需求調整，
  不屬於本合約；程式化取用一律走 `api/v1/`。
- 自架 Docker 版的端點在 `http://localhost:8080/api/v1/`（Nginx 已設好同樣的 CORS 與 no-cache）。
- 資料上游：OSSInsight 趨勢名單 × GitHub GraphQL 補強；指標定義詳見 [README](README.md)。
