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
  3. [輸出] 清洗、合併後輸出單一 `trending_data.json`，供前端 fetch() 讀取。

環境變數（皆為選填）：
  GITHUB_TOKEN            GitHub Token（PAT 或 Actions 內建 token；公開資料無需任何 scope）。
                          未設定或無效時「自動降級」：跳過 GraphQL 補強，僅輸出 OSSInsight 資料。
  TRENDING_PERIODS        逗號分隔的期間，預設 "past_24_hours,past_week"。
                          OSSInsight 支援：past_24_hours / past_week / past_month / past_3_months
  TRENDING_LANGUAGE       語言過濾（如 "Python"），預設 "All"
  TOP_N                   每個期間保留的專案數（1–100），預設 50
  OUTPUT_FILE             輸出路徑，預設 ./trending_data.json

離開碼：0 = 成功（含部分成功）；1 = 所有期間皆抓取失敗（不覆寫既有輸出檔）。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator, Optional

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

MAX_RETRIES = 3           # 單一請求最多嘗試次數（Timeout / 5xx / 429 觸發重試）
BACKOFF_BASE = 2.0        # 指數退避基數（秒）：2 → 4 → 8 ...
REQUEST_TIMEOUT = 30      # 單一請求逾時秒數
GRAPHQL_BATCH_SIZE = 40   # 每個 GraphQL 請求批次查詢的 repo 數量
GRAPHQL_BATCH_PAUSE = 0.5 # 批次之間的禮貌性間隔，避免觸發 secondary rate limit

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
                # 伺服器暫時性錯誤：尊重 Retry-After（若有提供）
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
# Fragment 設計原則：只挑前端真正會渲染的節點，避免抓取無用欄位浪費配額。
REPO_FRAGMENT = """\
fragment RepoCore on Repository {
  nameWithOwner
  url
  description
  stargazerCount
  forkCount
  isArchived
  pushedAt
  primaryLanguage { name color }
  licenseInfo { spdxId }
  owner { login avatarUrl }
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
            # 個別 repo 消失/改名會回報 NOT_FOUND，屬於預期情況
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
# 步驟 3：資料清洗 / 合併 / 輸出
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


def normalize_repo(
    rank: int, row: dict[str, Any], node: Optional[dict[str, Any]]
) -> dict[str, Any]:
    """
    合併「OSSInsight（期間趨勢指標）」與「GraphQL（當前即時狀態）」，
    輸出前端友善的扁平結構。node 為 None 時輸出降級版本（enriched=False）。
    """
    full_name = str(row.get("repo_name") or "").strip()
    owner = full_name.split("/", 1)[0]

    repo: dict[str, Any] = {
        "rank": rank,
        "full_name": full_name,
        "url": f"https://github.com/{full_name}",
        "description": (row.get("description") or "").strip() or None,
        "language": row.get("primary_language") or None,
        "language_color": None,
        # OSSInsight：期間內增量與趨勢分數
        "stars_gained": _to_int(row.get("stars")),
        "forks_gained": _to_int(row.get("forks")),
        "pushes": _to_int(row.get("pushes")),
        "score": _to_float(row.get("total_score")),
        # GraphQL 補強欄位（無 token 時維持 None / fallback 值）
        "stars_total": None,
        "forks_total": None,
        "pushed_at": None,
        "license": None,
        "archived": False,
        # GitHub 提供的公開頭像端點，作為未補強時的 fallback
        "avatar_url": f"https://github.com/{owner}.png?size=96" if owner else None,
        "enriched": False,
    }

    if node:
        lang = node.get("primaryLanguage") or {}
        license_info = node.get("licenseInfo") or {}
        owner_node = node.get("owner") or {}
        repo.update(
            full_name=node.get("nameWithOwner") or repo["full_name"],
            url=node.get("url") or repo["url"],
            description=node.get("description") or repo["description"],
            language=lang.get("name") or repo["language"],
            language_color=lang.get("color"),
            stars_total=node.get("stargazerCount"),
            forks_total=node.get("forkCount"),
            pushed_at=node.get("pushedAt"),
            license=license_info.get("spdxId"),
            archived=bool(node.get("isArchived")),
            avatar_url=owner_node.get("avatarUrl") or repo["avatar_url"],
            enriched=True,
        )
    return repo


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
        # 寫入失敗時清掉暫存檔，避免殘留
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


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
    try:
        top_n = max(1, min(100, int(os.environ.get("TOP_N", "50"))))
    except ValueError:
        log.warning("TOP_N 不是有效整數，改用預設值 50")
        top_n = 50

    periods = [
        p.strip()
        for p in (os.environ.get("TRENDING_PERIODS") or "past_24_hours,past_week").split(",")
        if p.strip()
    ]
    invalid = [p for p in periods if p not in VALID_PERIODS]
    if invalid:
        log.error("不支援的期間：%s（可用值：%s）", ", ".join(invalid), ", ".join(VALID_PERIODS))
        return 1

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
        log.warning("未設定 GITHUB_TOKEN，跳過 GraphQL 補強（stars_total 等欄位將為 null）。")
    elif unique_names:
        try:
            details = fetch_repo_details(session, unique_names, token)
            log.info("GraphQL 補強完成：%d / %d 個 repo", len(details), len(unique_names))
        except Exception as exc:  # 防禦性兜底：補強失敗絕不讓整條 pipeline 掛掉
            log.error("GraphQL 補強發生未預期錯誤，改用降級資料：%s", exc)
            details = {}

    # --- 步驟 3：清洗合併並輸出單一 JSON ---
    output: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z"),
        "language_filter": language,
        "enriched": bool(details),
        "sources": {
            "trending_list": "OSSInsight (https://ossinsight.io)",
            "repo_details": "GitHub GraphQL API" if details else None,
        },
        "periods": {},
    }
    for period, rows in period_rows.items():
        repos = [
            normalize_repo(rank, row, details.get(str(row.get("repo_name") or "").lower()))
            for rank, row in enumerate(rows, start=1)
            if str(row.get("repo_name") or "").strip()  # 清洗：剔除沒有名稱的髒資料
        ]
        output["periods"][period] = {
            "label": PERIOD_LABELS.get(period, period),
            "count": len(repos),
            "repos": repos,
        }

    try:
        write_json_atomic(output_file, output)
    except OSError as exc:
        log.error("寫入 %s 失敗：%s", output_file, exc)
        return 1

    total = sum(p["count"] for p in output["periods"].values())
    log.info("完成！已輸出 %s（%d 個期間、共 %d 筆）", output_file, len(output["periods"]), total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
