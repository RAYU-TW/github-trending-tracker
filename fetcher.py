#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitHub Trending Tracker — Data Fetcher / Builder
================================================

資料流程（放棄 `created:>` 搜尋策略，改用趨勢資料快取架構）：

  1. [名單] 呼叫 OSSInsight 公開 API 取得各期間的 trending 專案清單。
     OSSInsight 以「期間內活躍度」計分，因此能精準捕捉老專案突然暴紅的情況。
  2. [補強] 以 GitHub GraphQL API（非 REST）批次查詢專案詳細資訊，
     一次請求透過 alias 查詢數十個 repo、共用 Fragment，只消耗約 1 點 Rate Limit。
  3. [分析] 計算兩個 OSSInsight 沒有提供、但真正回答「值不值得看」的指標：
       * 暴紅倍率 surge —— 本期新增星數 ÷ 該專案歷史平均（依期間長度換算）。
         5,648 星的專案一天漲 23 顆是常態；漲 800 顆才是異常。倍率把「相對於
         自己的基準線跑多快」量化出來，這才是「老專案突然暴紅」的定義。
       * 實作密度 —— 用 OSSInsight 的 pushes / pull_requests 判斷星數背後
         有沒有真實開發活動，過濾掉被推爆的 awesome-list。
  4. [歷史] 每次執行寫一份精簡快照到 HISTORY_DIR，並讀取近 N 日資料算出
     連續上榜天數、星數加速度、新進榜/回鍋標記與 sparkline 走勢。
     OSSInsight 只給「當下切片」，時間序列是本專案自己累積出來的資產。
  5. [輸出] 清洗合併後輸出單一 `trending_data.json`（前端維持單次 fetch）
     與 `feed.xml`（RSS 訂閱），並在 `api/v1/` 產生給其他模組取用的
     版本化靜態 API 端點（meta / summary / trending/{period}，見 API.md）。

環境變數（皆為選填）：
  GITHUB_TOKEN       GitHub Token（PAT 或 Actions 內建 token；公開資料無需任何 scope）。
                     未設定或無效時「自動降級」：跳過 GraphQL 補強，僅輸出 OSSInsight 資料。
  TRENDING_PERIODS   逗號分隔的期間，預設 "past_24_hours,past_week"。
                     OSSInsight 支援：past_24_hours / past_week / past_month / past_3_months
  TRENDING_LANGUAGE  語言過濾（如 "Python"），預設 "All"
  TOP_N              每個期間保留的專案數（1–100），預設 50
  OUTPUT_FILE        輸出路徑，預設 ./trending_data.json
  HISTORY_DIR        歷史快照目錄；留空表示停用歷史功能（Docker 可掛載磁碟區保留）
  HISTORY_WINDOW     sparkline / streak 回看天數，預設 14
  FRESH_REPO_DAYS    新專案判定天數，預設 14。低於此天數不計算 surge（基準線無意義）
  SURGE_PRIOR        暴紅倍率的平滑常數（星），預設 5。避免冷門小專案因基準線
                     趨近於零而產生假倍率；數值越大越偏好絕對量體大的專案
  SITE_URL           RSS 連結用的網站網址（留空則不產生 feed.xml）
  API_DIR            靜態 API 端點輸出目錄，預設為 OUTPUT_FILE 同目錄下的 api/。
                     產出 api/v1/meta.json、summary.json、trending/{period}.json

離開碼：0 = 成功（含部分成功）；1 = 所有期間皆抓取失敗（不覆寫既有輸出檔）。
"""

from __future__ import annotations

import glob
import json
import logging
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator, Optional
from xml.sax.saxutils import escape as xml_escape

import requests

# ---------------------------------------------------------------------------
# 常數設定
# ---------------------------------------------------------------------------
OSSINSIGHT_API = "https://api.ossinsight.io/v1/trends/repos/"
GITHUB_GRAPHQL_API = "https://api.github.com/graphql"

VALID_PERIODS = ("past_24_hours", "past_week", "past_month", "past_3_months")
PERIOD_LABELS = {
    "past_24_hours": "過去 24 小時",
    "past_week": "過去一週",
    "past_month": "過去一個月",
    "past_3_months": "過去三個月",
}
# 期間換算成天數：surge 必須拿「同樣長度」的基準線比較，
# 否則一週的新增星數除以單日基準會虛胖 7 倍。
PERIOD_DAYS = {
    "past_24_hours": 1.0,
    "past_week": 7.0,
    "past_month": 30.0,
    "past_3_months": 90.0,
}

MAX_RETRIES = 3           # 單一請求最多嘗試次數（Timeout / 5xx / 429 觸發重試）
BACKOFF_BASE = 2.0        # 指數退避基數（秒）：2 → 4 → 8 ...
REQUEST_TIMEOUT = 30      # 單一請求逾時秒數
GRAPHQL_BATCH_SIZE = 40   # 每個 GraphQL 請求批次查詢的 repo 數量
GRAPHQL_BATCH_PAUSE = 0.5 # 批次之間的禮貌性間隔，避免觸發 secondary rate limit

# 實作密度判定門檻
HYPE_STARS_MIN = 30       # 星數高於此值但幾乎沒有程式活動 → 疑似推爆
HYPE_ACTIVITY_MAX = 2
ACTIVE_ACTIVITY_MIN = 20  # 程式活動高於此值 → 開發熱區

log = logging.getLogger("fetcher")


class FetchError(RuntimeError):
    """重試耗盡或回應格式異常時拋出。"""


# ---------------------------------------------------------------------------
# HTTP 層：帶指數退避重試的請求
# ---------------------------------------------------------------------------
def request_with_retry(
    method: str,
    url: str,
    *,
    session: requests.Session,
    max_retries: int = MAX_RETRIES,
    **kwargs: Any,
) -> requests.Response:
    """
    對「暫時性錯誤」（連線失敗、Timeout、HTTP 429/5xx）做指數退避重試；
    其餘狀態碼直接回傳給呼叫端自行判斷（如 401 代表 token 無效，重試無意義）。
    """
    last_error: Optional[BaseException] = None
    for attempt in range(1, max_retries + 1):
        wait = BACKOFF_BASE * (2 ** (attempt - 1))
        try:
            resp = session.request(method, url, timeout=REQUEST_TIMEOUT, **kwargs)
            if resp.status_code == 429 or resp.status_code >= 500:
                retry_after = (resp.headers.get("Retry-After") or "").strip()
                if retry_after.isdigit():
                    wait = max(wait, float(retry_after))
                last_error = FetchError(f"HTTP {resp.status_code} from {url}")
                log.warning(
                    "HTTP %s（第 %d/%d 次嘗試）：%s",
                    resp.status_code, attempt, max_retries, url,
                )
            else:
                return resp
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_error = exc
            log.warning(
                "請求失敗（第 %d/%d 次嘗試）：%s — %s",
                attempt, max_retries, url, exc.__class__.__name__,
            )
        if attempt < max_retries:
            log.info("%.1f 秒後重試...", wait)
            time.sleep(wait)
    raise FetchError(f"重試 {max_retries} 次後仍失敗：{url}") from last_error


# ---------------------------------------------------------------------------
# 步驟 1：OSSInsight 趨勢名單
# ---------------------------------------------------------------------------
def fetch_trending_list(
    session: requests.Session, period: str, language: str
) -> list[dict[str, Any]]:
    """
    取得單一期間的趨勢專案清單。

    回傳 OSSInsight 的原始 row（注意：其數值欄位皆為字串），欄位包含
    repo_id / repo_name / primary_language / description / stars / forks /
    pull_requests / pushes / total_score / contributor_logins / collection_names。
    其中 stars、forks、pushes 為「該期間內」的增量，total_score 為趨勢綜合分數。
    """
    resp = request_with_retry(
        "GET",
        OSSINSIGHT_API,
        session=session,
        params={"period": period, "language": language},
        headers={"Accept": "application/json"},
    )
    resp.raise_for_status()
    try:
        rows = resp.json()["data"]["rows"]
        if not isinstance(rows, list):
            raise TypeError("rows 不是陣列")
    except (ValueError, KeyError, TypeError) as exc:
        raise FetchError(f"OSSInsight 回應格式異常（period={period}）") from exc
    log.info("OSSInsight [%s] 取得 %d 筆趨勢專案", period, len(rows))
    return rows


# ---------------------------------------------------------------------------
# 步驟 2：GitHub GraphQL 批次補強
# ---------------------------------------------------------------------------
# Fragment 設計原則：只挑前端真正會渲染或計算會用到的節點。
# createdAt 是 surge 倍率的關鍵（沒有它就算不出專案的歷史平均速度）。
REPO_FRAGMENT = """\
fragment RepoCore on Repository {
  nameWithOwner
  url
  description
  stargazerCount
  forkCount
  isArchived
  createdAt
  pushedAt
  primaryLanguage { name color }
  licenseInfo { spdxId }
  owner { login avatarUrl }
  repositoryTopics(first: 6) { nodes { topic { name } } }
}"""


def chunked(items: list[str], size: int) -> Iterator[list[str]]:
    """把清單切成固定大小的批次。"""
    for i in range(0, len(items), size):
        yield items[i : i + size]


def build_graphql_query(full_names: Iterable[str]) -> str:
    """
    以 alias（repo0, repo1, ...）在單一請求中批次查詢多個 repository，
    全部共用同一個 RepoCore Fragment。owner / name 以 json.dumps 轉義，
    避免特殊字元破壞查詢字串。
    """
    lines = ["query TrendingRepoDetails {", "  rateLimit { cost remaining resetAt }"]
    for i, full_name in enumerate(full_names):
        owner, _, name = full_name.partition("/")
        lines.append(
            f"  repo{i}: repository(owner: {json.dumps(owner)}, "
            f"name: {json.dumps(name)}) {{ ...RepoCore }}"
        )
    lines.append("}")
    lines.append(REPO_FRAGMENT)
    return "\n".join(lines)


def fetch_repo_details(
    session: requests.Session, full_names: list[str], token: str
) -> dict[str, dict[str, Any]]:
    """
    批次呼叫 GitHub GraphQL API，回傳 {repo 全名（小寫）: 詳細資料節點}。

    容錯策略（fail-soft）：
      * 單一批次失敗 → 記錄後跳過，其餘批次照常執行
      * token 無效（401）→ 直接放棄補強，讓 pipeline 以降級模式完成
      * 個別 repo 被刪除/改名（NOT_FOUND）→ 該節點為 null，保留 OSSInsight 原始資料
      * 觸發 RATE_LIMITED → 停止後續批次，保留已取得的部分
    """
    details: dict[str, dict[str, Any]] = {}
    headers = {
        "Authorization": f"bearer {token}",
        "Accept": "application/json",
        "User-Agent": "github-trending-tracker",
    }
    batches = list(chunked(full_names, GRAPHQL_BATCH_SIZE))
    for idx, batch in enumerate(batches, start=1):
        try:
            resp = request_with_retry(
                "POST",
                GITHUB_GRAPHQL_API,
                session=session,
                json={"query": build_graphql_query(batch)},
                headers=headers,
            )
            if resp.status_code == 401:
                log.error("GITHUB_TOKEN 無效（HTTP 401），跳過 GraphQL 補強。")
                return details
            resp.raise_for_status()
            payload = resp.json()
        except (FetchError, requests.RequestException, ValueError) as exc:
            log.error("GraphQL 批次 %d/%d 失敗，略過此批：%s", idx, len(batches), exc)
            continue

        errors = payload.get("errors") or []
        error_types = {e.get("type") for e in errors}
        for err in errors:
            log.debug("GraphQL 部分錯誤：%s", err.get("message"))

        data = payload.get("data") or {}
        for i, full_name in enumerate(batch):
            node = data.get(f"repo{i}")
            if node:
                details[full_name.lower()] = node

        rate = data.get("rateLimit") or {}
        log.info(
            "GraphQL 批次 %d/%d 完成（本批 %d 個 repo；rate limit 剩餘 %s）",
            idx, len(batches), len(batch), rate.get("remaining", "?"),
        )

        if "RATE_LIMITED" in error_types:
            log.error("GraphQL rate limit 已耗盡，停止後續補強批次。")
            break
        if idx < len(batches):
            time.sleep(GRAPHQL_BATCH_PAUSE)
    return details


# ---------------------------------------------------------------------------
# 步驟 3：資料清洗 / 指標計算
# ---------------------------------------------------------------------------
def _to_int(value: Any) -> Optional[int]:
    """OSSInsight 的數值欄位是字串（可能為空字串），安全轉型。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_iso(value: Any) -> Optional[datetime]:
    """解析 GraphQL 的 ISO8601（結尾為 Z）。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def compute_surge(
    stars_gained: Optional[int],
    stars_total: Optional[int],
    age_days: Optional[float],
    period_days: float,
    fresh_repo_days: float,
    prior: float = 5.0,
) -> Optional[float]:
    """
    暴紅倍率＝本期新增星數 ÷（歷史平均日增星 × 期間天數 ＋ 平滑常數）。

    為什麼要加平滑常數（prior，預設 5 星）：
        純比值會嚴重高估冷門小專案。一個 600 星、存在 500 天的專案，基準線只有
        1.2 星/天，隨便漲 26 顆星就變成 21 倍，會把真正的暴紅老專案洗到後面。
        分母加上一個固定星數當先驗，等於要求「絕對量體」也要夠看：
          600 星的專案漲 26 → 26/(1.2+5) = 4.2 倍
          1 萬星的專案漲 500 → 500/(10+5) = 33 倍
        小專案要衝上榜首就必須真的漲很多，而不是靠分母趨近於零。

    回傳 None 的情況（代表「這個數字沒有意義」，而不是 0）：
      * 缺少總星數（未經 GraphQL 補強）或缺少建立時間
      * 專案太新（< FRESH_REPO_DAYS）——剛建立的專案幾乎所有星都是這期間拿的，
        基準線等於自己，倍率恆為 1 左右，放進排行只會洗掉真正的老專案暴紅。
    """
    if stars_gained is None or not stars_total or age_days is None:
        return None
    if age_days < fresh_repo_days:
        return None
    baseline_daily = stars_total / max(age_days, 1.0)
    expected = baseline_daily * period_days + max(prior, 0.0)
    if expected <= 0:
        return None
    return round(stars_gained / expected, 2)


def normalize_repo(
    rank: int,
    row: dict[str, Any],
    node: Optional[dict[str, Any]],
    period: str,
    now: datetime,
    fresh_repo_days: float,
    surge_prior: float = 5.0,
) -> dict[str, Any]:
    """
    合併「OSSInsight（期間趨勢指標）」與「GraphQL（當前即時狀態）」，
    再算出 surge 倍率與實作密度，輸出前端友善的扁平結構。
    node 為 None 時輸出降級版本（enriched=False）。
    """
    full_name = str(row.get("repo_name") or "").strip()
    owner = full_name.split("/", 1)[0]

    stars_gained = _to_int(row.get("stars"))
    pushes = _to_int(row.get("pushes"))
    prs = _to_int(row.get("pull_requests"))
    # 程式活動量：推送次數 + PR 數。兩者皆缺時視為 0（OSSInsight 的空字串）。
    code_activity = (pushes or 0) + (prs or 0)

    repo: dict[str, Any] = {
        "rank": rank,
        "full_name": full_name,
        "url": f"https://github.com/{full_name}",
        "description": (row.get("description") or "").strip() or None,
        "language": row.get("primary_language") or None,
        "language_color": None,
        "topics": [],
        # OSSInsight：期間內增量與趨勢分數
        "stars_gained": stars_gained,
        "forks_gained": _to_int(row.get("forks")),
        "pushes": pushes,
        "pull_requests": prs,
        "code_activity": code_activity,
        "score": _to_float(row.get("total_score")),
        # GraphQL 補強欄位（無 token 時維持 None / fallback 值）
        "stars_total": None,
        "forks_total": None,
        "created_at": None,
        "age_days": None,
        "pushed_at": None,
        "license": None,
        "archived": False,
        "avatar_url": f"https://github.com/{owner}.png?size=96" if owner else None,
        "enriched": False,
        # 分析指標（歷史相關欄位稍後由 apply_history 填入）
        "surge": None,
        "is_fresh_repo": False,
        "is_hype": False,
        "is_active": False,
        "spark": [],
        "streak": 1,
        "is_new": None,
        "accel": None,
    }

    if node:
        lang = node.get("primaryLanguage") or {}
        license_info = node.get("licenseInfo") or {}
        owner_node = node.get("owner") or {}
        topic_nodes = ((node.get("repositoryTopics") or {}).get("nodes")) or []
        topics = []
        for t in topic_nodes:
            name = ((t or {}).get("topic") or {}).get("name")
            if name:
                topics.append(name)

        created = _parse_iso(node.get("createdAt"))
        age_days = (now - created).total_seconds() / 86400.0 if created else None

        repo.update(
            full_name=node.get("nameWithOwner") or repo["full_name"],
            url=node.get("url") or repo["url"],
            description=node.get("description") or repo["description"],
            language=lang.get("name") or repo["language"],
            language_color=lang.get("color"),
            topics=topics,
            stars_total=node.get("stargazerCount"),
            forks_total=node.get("forkCount"),
            created_at=node.get("createdAt"),
            age_days=round(age_days, 1) if age_days is not None else None,
            pushed_at=node.get("pushedAt"),
            license=license_info.get("spdxId"),
            archived=bool(node.get("isArchived")),
            avatar_url=owner_node.get("avatarUrl") or repo["avatar_url"],
            enriched=True,
        )
        repo["is_fresh_repo"] = age_days is not None and age_days < fresh_repo_days
        repo["surge"] = compute_surge(
            stars_gained,
            repo["stars_total"],
            age_days,
            PERIOD_DAYS.get(period, 1.0),
            fresh_repo_days,
            surge_prior,
        )

    # 實作密度：星數暴增但幾乎沒有程式活動 → 疑似推爆（awesome-list / 行銷）
    repo["is_hype"] = bool(
        stars_gained is not None
        and stars_gained >= HYPE_STARS_MIN
        and code_activity <= HYPE_ACTIVITY_MAX
    )
    repo["is_active"] = code_activity >= ACTIVE_ACTIVITY_MIN
    return repo


# ---------------------------------------------------------------------------
# 步驟 4：歷史快照（時間序列）
# ---------------------------------------------------------------------------
DATE_FILE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})\.json$")


def load_history(history_dir: str, today: str, window: int) -> list[tuple[str, dict[str, Any]]]:
    """
    讀取 history_dir 內近 window 天的快照（排除今天，今天的資料由本次執行提供）。
    回傳 [(日期字串, 快照內容), ...]，依日期由舊到新排序。
    單一檔案損毀不影響其他天。
    """
    if not history_dir or not os.path.isdir(history_dir):
        return []
    entries: list[tuple[str, dict[str, Any]]] = []
    for path in sorted(glob.glob(os.path.join(history_dir, "*.json"))):
        m = DATE_FILE_RE.search(os.path.basename(path))
        if not m or m.group(1) >= today:
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                entries.append((m.group(1), json.load(fh)))
        except (OSError, ValueError) as exc:
            log.warning("略過損毀的歷史檔 %s：%s", path, exc)
    return entries[-window:]


def apply_history(
    periods: dict[str, list[dict[str, Any]]],
    history: list[tuple[str, dict[str, Any]]],
) -> None:
    """
    依歷史快照替每個 repo 計算：
      * spark    近 N 日（含今日）的新增星數走勢，未上榜的日子為 null
      * streak   連續上榜天數（從今天往回數，中斷即停止）
      * is_new   昨日快照中不存在 → 新進榜；沒有昨日資料時為 None（未知）
      * accel    今日新增星數 ÷ 前幾次上榜的平均，> 1 代表還在加速
    """
    for period, repos in periods.items():
        # 每一天該期間的 {repo 名稱: 新增星數}
        day_maps: list[dict[str, int]] = []
        for _, snapshot in history:
            rows = ((snapshot.get("periods") or {}).get(period)) or []
            day_maps.append(
                {
                    str(r.get("n", "")).lower(): int(r.get("g") or 0)
                    for r in rows
                    if r.get("n")
                }
            )

        for repo in repos:
            key = repo["full_name"].lower()
            past = [dm.get(key) for dm in day_maps]           # 由舊到新，缺席為 None
            repo["spark"] = past + [repo.get("stars_gained")]

            # 連續上榜天數：今天算 1 天，往回連續有出現才累加
            streak = 1
            for value in reversed(past):
                if value is None:
                    break
                streak += 1
            repo["streak"] = streak

            # 新進榜：以「最近一天的歷史快照」為準；沒有歷史資料則為未知
            repo["is_new"] = (past[-1] is None) if day_maps else None

            # 加速度：與最近 3 次有上榜的紀錄相比
            recent = [v for v in reversed(past) if v is not None][:3]
            gained = repo.get("stars_gained")
            if recent and gained is not None:
                avg = sum(recent) / len(recent)
                repo["accel"] = round(gained / avg, 2) if avg > 0 else None
            else:
                repo["accel"] = None


def write_history_snapshot(
    history_dir: str, today: str, generated_at: str, periods: dict[str, list[dict[str, Any]]]
) -> None:
    """
    寫入今日精簡快照（僅保留時間序列需要的欄位，一天約 12KB）。
    同日重複執行會覆蓋，確保冪等。
    """
    if not history_dir:
        return
    payload = {
        "date": today,
        "generated_at": generated_at,
        "periods": {
            period: [
                {
                    "n": r["full_name"],
                    "g": r.get("stars_gained"),
                    "t": r.get("stars_total"),
                    "r": r.get("rank"),
                }
                for r in repos
            ]
            for period, repos in periods.items()
        },
    }
    path = os.path.join(history_dir, f"{today}.json")
    write_json_atomic(path, payload)
    log.info("已寫入歷史快照：%s", path)


# ---------------------------------------------------------------------------
# 步驟 5：輸出（JSON / RSS）
# ---------------------------------------------------------------------------
def write_json_atomic(path: str, payload: dict[str, Any]) -> None:
    """
    原子性寫檔：先寫入同目錄的暫存檔，再以 os.replace 覆蓋目標檔。
    避免容器內背景更新時，前端 fetch 到寫到一半的 JSON。
    """
    out_dir = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".trending_", suffix=".json", dir=out_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def build_feed(output: dict[str, Any], site_url: str, limit: int = 25) -> str:
    """
    產生 RSS 2.0；取第一個期間、依 surge（無倍率者退回綜合分數）排序的前 N 名。
    guid 帶上日期，讓閱讀器把「同一專案再次上榜」視為新項目。
    """
    site = site_url.rstrip("/") + "/"
    first_period = next(iter(output["periods"].values()), {"repos": [], "label": ""})
    repos = sorted(
        first_period["repos"],
        key=lambda r: (r.get("surge") is None, -(r.get("surge") or 0), -(r.get("score") or 0)),
    )[:limit]

    date = output["generated_at"][:10]
    now_rfc822 = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    items = []
    for r in repos:
        surge = r.get("surge")
        bits = []
        if r.get("stars_gained") is not None:
            bits.append("本期新增 {} 星".format(r["stars_gained"]))
        if r.get("stars_total") is not None:
            bits.append("總計 {} 星".format(r["stars_total"]))
        if surge:
            bits.append("暴紅倍率 {}x".format(surge))
        if r.get("language"):
            bits.append(str(r["language"]))
        summary = " ・ ".join(bits)
        desc = (summary + "\n\n" + (r.get("description") or "")).strip()
        title = r["full_name"] + ("  —  {}x 暴紅".format(surge) if surge else "")
        items.append(
            "    <item>\n"
            f"      <title>{xml_escape(title)}</title>\n"
            f"      <link>{xml_escape(r['url'])}</link>\n"
            f"      <guid isPermaLink=\"false\">{xml_escape(r['full_name'] + '@' + date)}</guid>\n"
            f"      <pubDate>{now_rfc822}</pubDate>\n"
            f"      <description>{xml_escape(desc)}</description>\n"
            "    </item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        "    <title>GitHub 趨勢探測器</title>\n"
        f"    <link>{xml_escape(site)}</link>\n"
        "    <description>OSSInsight 趨勢名單 × GitHub GraphQL 資料快取 — 依暴紅倍率排序</description>\n"
        "    <language>zh-TW</language>\n"
        f"    <lastBuildDate>{now_rfc822}</lastBuildDate>\n"
        + "\n".join(items)
        + "\n  </channel>\n</rss>\n"
    )


# ---------------------------------------------------------------------------
# 步驟 5.5：靜態 API 端點（給其他模組取用的對外合約，見 API.md）
# ---------------------------------------------------------------------------
# 版本策略：v1 之內只做「加法」（新增欄位），既有欄位的型別與語意不變；
# 需要破壞性變更時另開 api/v2/，v1 保留至少一個棄用週期。
API_SCHEMA_VERSION = 1

# summary.json 的精簡欄位：給小工具 / bot「一眼看重點」用，避免抓全量。
API_SUMMARY_TOP_N = 10
API_SUMMARY_FIELDS = (
    "rank", "full_name", "url", "description", "language",
    "stars_gained", "stars_total", "surge",
    "is_new", "is_hype", "is_active", "streak",
)


def write_api_endpoints(output: dict[str, Any], api_root: str) -> None:
    """
    把本次輸出切成版本化的靜態端點（純檔案，掛在 Pages / Nginx 上即為 API）：

      api/v1/trending/{period}.json  單一期間的完整資料（欄位同 trending_data.json）
      api/v1/summary.json            各期間前 N 名的精簡摘要（輕量，適合 widget / bot）
      api/v1/meta.json               schema 版本、產生時間、期間清單與端點索引

    meta.json 最後寫入，可當作「端點集合已就緒」的訊號檔。
    與 trending_data.json 的差異：後者是前端專用、欄位可能隨前端需求調整；
    api/v1/ 是對外合約，遵守上方的版本策略。
    """
    v1_dir = os.path.join(api_root, "v1")

    # --- 各期間完整端點 ---
    for period, pdata in output["periods"].items():
        write_json_atomic(
            os.path.join(v1_dir, "trending", period + ".json"),
            {
                "schema_version": API_SCHEMA_VERSION,
                "generated_at": output["generated_at"],
                "period": period,
                "label": pdata["label"],
                "days": pdata["days"],
                "language_filter": output["language_filter"],
                "enriched": output["enriched"],
                "count": pdata["count"],
                "repos": pdata["repos"],
            },
        )

    # --- 精簡摘要（維持 rank 排序；surge 等欄位都在，取用端要怎麼排自己決定） ---
    summary_periods: dict[str, Any] = {}
    for period, pdata in output["periods"].items():
        top = [
            {field: repo.get(field) for field in API_SUMMARY_FIELDS}
            for repo in pdata["repos"][:API_SUMMARY_TOP_N]
        ]
        summary_periods[period] = {
            "label": pdata["label"],
            "days": pdata["days"],
            "count": len(top),
            "repos": top,
        }
    write_json_atomic(
        os.path.join(v1_dir, "summary.json"),
        {
            "schema_version": API_SCHEMA_VERSION,
            "generated_at": output["generated_at"],
            "periods": summary_periods,
        },
    )

    # --- meta：端點索引與本次執行的參數（最後寫入 = 就緒訊號） ---
    write_json_atomic(
        os.path.join(v1_dir, "meta.json"),
        {
            "schema_version": API_SCHEMA_VERSION,
            "generated_at": output["generated_at"],
            "language_filter": output["language_filter"],
            "enriched": output["enriched"],
            "history_days": output["history_days"],
            "fresh_repo_days": output["fresh_repo_days"],
            "surge_prior": output["surge_prior"],
            "sources": output["sources"],
            "periods": [
                {
                    "id": period,
                    "label": pdata["label"],
                    "days": pdata["days"],
                    "count": pdata["count"],
                    "endpoint": "trending/" + period + ".json",
                }
                for period, pdata in output["periods"].items()
            ],
            "endpoints": {
                "meta": "meta.json",
                "summary": "summary.json",
                "trending": "trending/{period}.json",
            },
            "docs": "../../API.md",
        },
    )


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    language = (os.environ.get("TRENDING_LANGUAGE") or "All").strip() or "All"
    output_file = os.environ.get("OUTPUT_FILE", "trending_data.json")
    history_dir = (os.environ.get("HISTORY_DIR") or "").strip()
    site_url = (os.environ.get("SITE_URL") or "").strip()

    def _int_env(name: str, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(os.environ.get(name, str(default)))))
        except ValueError:
            log.warning("%s 不是有效整數，改用預設值 %d", name, default)
            return default

    top_n = _int_env("TOP_N", 50, 1, 100)
    window = _int_env("HISTORY_WINDOW", 14, 2, 90)
    fresh_repo_days = float(_int_env("FRESH_REPO_DAYS", 14, 0, 365))
    surge_prior = float(_int_env("SURGE_PRIOR", 5, 0, 1000))

    periods = [
        p.strip()
        for p in (os.environ.get("TRENDING_PERIODS") or "past_24_hours,past_week").split(",")
        if p.strip()
    ]
    invalid = [p for p in periods if p not in VALID_PERIODS]
    if invalid:
        log.error("不支援的期間：%s（可用值：%s）", ", ".join(invalid), ", ".join(VALID_PERIODS))
        return 1

    now = datetime.now(timezone.utc)
    session = requests.Session()

    # --- 步驟 1：抓取各期間趨勢名單（單一期間失敗不中斷整體） ---
    period_rows: dict[str, list[dict[str, Any]]] = {}
    for period in periods:
        try:
            period_rows[period] = fetch_trending_list(session, period, language)[:top_n]
        except (FetchError, requests.RequestException) as exc:
            log.error("期間 %s 抓取失敗，略過：%s", period, exc)
            period_rows[period] = []

    if not any(period_rows.values()):
        log.error("所有期間皆抓取失敗；為避免清空既有資料，不寫入輸出檔。")
        return 1

    # --- 步驟 2：GraphQL 批次補強（跨期間去重，節省 Rate Limit） ---
    seen: set[str] = set()
    unique_names: list[str] = []
    for rows in period_rows.values():
        for row in rows:
            name = str(row.get("repo_name") or "").strip()
            if "/" in name and name.lower() not in seen:
                seen.add(name.lower())
                unique_names.append(name)

    details: dict[str, dict[str, Any]] = {}
    if not token:
        log.warning("未設定 GITHUB_TOKEN，跳過 GraphQL 補強（暴紅倍率與總星數將為 null）。")
    elif unique_names:
        try:
            details = fetch_repo_details(session, unique_names, token)
            log.info("GraphQL 補強完成：%d / %d 個 repo", len(details), len(unique_names))
        except Exception as exc:  # 防禦性兜底：補強失敗絕不讓整條 pipeline 掛掉
            log.error("GraphQL 補強發生未預期錯誤，改用降級資料：%s", exc)
            details = {}

    # --- 步驟 3：清洗合併並計算指標 ---
    normalized: dict[str, list[dict[str, Any]]] = {}
    for period, rows in period_rows.items():
        normalized[period] = [
            normalize_repo(
                rank,
                row,
                details.get(str(row.get("repo_name") or "").lower()),
                period,
                now,
                fresh_repo_days,
                surge_prior,
            )
            for rank, row in enumerate(rows, start=1)
            if str(row.get("repo_name") or "").strip()  # 清洗：剔除沒有名稱的髒資料
        ]

    # --- 步驟 4：歷史快照與時間序列 ---
    today = now.strftime("%Y-%m-%d")
    generated_at = now.isoformat(timespec="seconds").replace("+00:00", "Z")
    history = load_history(history_dir, today, window)
    if history:
        log.info("讀取到 %d 天歷史快照（%s ~ %s）", len(history), history[0][0], history[-1][0])
    elif history_dir:
        log.info("尚無歷史快照，今日將建立第一份（%s）", today)
    apply_history(normalized, history)

    surge_ranked = sum(1 for r in normalized[periods[0]] if r.get("surge"))
    log.info("指標計算完成：%d 個專案具備暴紅倍率（其餘為新專案或未補強）", surge_ranked)

    # --- 步驟 5：輸出 ---
    output: dict[str, Any] = {
        "generated_at": generated_at,
        "language_filter": language,
        "enriched": bool(details),
        "history_days": len(history),
        "fresh_repo_days": fresh_repo_days,
        "surge_prior": surge_prior,
        "sources": {
            "trending_list": "OSSInsight (https://ossinsight.io)",
            "repo_details": "GitHub GraphQL API" if details else None,
        },
        "periods": {
            period: {
                "label": PERIOD_LABELS.get(period, period),
                "days": PERIOD_DAYS.get(period, 1.0),
                "count": len(repos),
                "repos": repos,
            }
            for period, repos in normalized.items()
        },
    }

    try:
        write_json_atomic(output_file, output)
    except OSError as exc:
        log.error("寫入 %s 失敗：%s", output_file, exc)
        return 1

    # 靜態 API 端點（對外合約）。失敗只記 log，不影響主要輸出。
    api_root = (os.environ.get("API_DIR") or "").strip() or os.path.join(
        os.path.dirname(os.path.abspath(output_file)), "api"
    )
    try:
        write_api_endpoints(output, api_root)
        log.info("已輸出靜態 API 端點：%s", os.path.join(api_root, "v1"))
    except OSError as exc:
        log.error("寫入 API 端點失敗（不影響本次輸出）：%s", exc)

    if history_dir:
        try:
            write_history_snapshot(history_dir, today, generated_at, normalized)
        except OSError as exc:
            # 歷史寫入失敗不影響主要輸出
            log.error("寫入歷史快照失敗（不影響本次輸出）：%s", exc)

    if site_url:
        try:
            feed_path = os.path.join(os.path.dirname(os.path.abspath(output_file)), "feed.xml")
            with open(feed_path, "w", encoding="utf-8") as fh:
                fh.write(build_feed(output, site_url))
            log.info("已產生 RSS：%s", feed_path)
        except OSError as exc:
            log.error("產生 RSS 失敗（不影響本次輸出）：%s", exc)

    total = sum(p["count"] for p in output["periods"].values())
    log.info("完成！已輸出 %s（%d 個期間、共 %d 筆）", output_file, len(output["periods"]), total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
