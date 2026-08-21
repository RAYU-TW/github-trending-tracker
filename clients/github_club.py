# -*- coding: utf-8 -*-
"""
github_club — GITHUB CLUB（GitHub 趨勢探測器）的 Python 客戶端
===============================================================

讓其他模組用兩行程式取得趨勢資料，不必自己處理 HTTP、快取與容錯：

    import github_club
    for repo in github_club.surging(min_surge=3):
        print(repo["full_name"], repo["surge"])

資料來源是 GITHUB CLUB 發布在 GitHub Pages 上的靜態 API（合約見站上的 API.md）：

    https://rayu-tw.github.io/github-trending-tracker/api/v1/

特性：
  * 純標準庫（urllib），無任何第三方依賴，Python 3.8+
  * 兩層快取：行程內記憶體 TTL 快取 ＋ 磁碟快取（含 ETag 條件請求，
    資料未變時走 HTTP 304，幾乎不耗流量）
  * 離線容錯：網路失敗時退回磁碟上最後一次成功的資料（記 warning），
    完全沒有快取才拋出 GitHubClubError
  * 資料一天更新數次（Actions 排程），預設 TTL 15 分鐘綽綽有餘

安裝方式就是「把這個檔案複製進你的專案」，或直接從站上下載：

    curl -O https://rayu-tw.github.io/github-trending-tracker/clients/github_club.py

注意：本模組非執行緒安全；多執行緒環境請每個執行緒各建一個 GitHubClub。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

__all__ = [
    "GitHubClub",
    "GitHubClubError",
    "DEFAULT_BASE_URL",
    "PERIODS",
    "meta",
    "summary",
    "trending",
    "top",
    "by_language",
    "surging",
    "new_today",
    "search",
]

__version__ = "1.0.0"

DEFAULT_BASE_URL = "https://rayu-tw.github.io/github-trending-tracker/api/v1/"

# 站台目前發布的期間（實際以 meta()["periods"] 為準）
PERIODS = ("past_24_hours", "past_week", "past_month", "past_3_months")
DEFAULT_PERIOD = "past_24_hours"

DEFAULT_TTL_SECONDS = 900
DEFAULT_TIMEOUT_SECONDS = 15
USER_AGENT = "github-club-client/" + __version__

log = logging.getLogger("github_club")


class GitHubClubError(RuntimeError):
    """取得資料失敗（網路錯誤且沒有任何快取可退回、或端點不存在）。"""


def _default_cache_dir() -> str:
    """跨平台快取目錄：Windows 用 %LOCALAPPDATA%，其餘用 ~/.cache。"""
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        return os.path.join(local_app, "github_club", "cache")
    home = os.path.expanduser("~")
    if home and home != "~":
        return os.path.join(home, ".cache", "github_club")
    return os.path.join(tempfile.gettempdir(), "github_club_cache")


class GitHubClub:
    """
    GITHUB CLUB 靜態 API 的客戶端。

    參數：
      base_url   API 根網址（結尾自動補 /）。預設為官方站台；
                 自架 Docker 版可傳 "http://localhost:8080/api/v1/"
      ttl        快取存活秒數。TTL 內重複呼叫直接回記憶體快取，零網路請求
      cache_dir  磁碟快取目錄；None = 自動（LOCALAPPDATA / ~/.cache），"" = 停用磁碟快取
      timeout    單一 HTTP 請求逾時秒數
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        ttl: float = DEFAULT_TTL_SECONDS,
        cache_dir: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.base_url = base_url.rstrip("/") + "/"
        self.ttl = max(0.0, float(ttl))
        self.timeout = timeout
        self.cache_dir = _default_cache_dir() if cache_dir is None else cache_dir
        # path -> {"fetched_at": epoch, "data": Any}
        self._memory: Dict[str, Dict[str, Any]] = {}
        # 最近一次 _fetch 的來源："network" / "network-304" / "memory" / "disk" / "stale-disk"
        self.last_source: Optional[str] = None

    # ------------------------------------------------------------------
    # 低階：抓取單一端點（含兩層快取與離線退回）
    # ------------------------------------------------------------------
    def _cache_path(self, path: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        digest = hashlib.sha1((self.base_url + path).encode("utf-8")).hexdigest()
        return os.path.join(self.cache_dir, digest + ".json")

    def _read_disk(self, path: str) -> Optional[Dict[str, Any]]:
        cache_file = self._cache_path(path)
        if not cache_file or not os.path.isfile(cache_file):
            return None
        try:
            with open(cache_file, "r", encoding="utf-8") as fh:
                entry = json.load(fh)
            if isinstance(entry, dict) and "data" in entry:
                return entry
        except (OSError, ValueError):
            pass
        return None

    def _write_disk(self, path: str, entry: Dict[str, Any]) -> None:
        cache_file = self._cache_path(path)
        if not cache_file:
            return
        try:
            os.makedirs(os.path.dirname(cache_file), exist_ok=True)
            tmp_path = cache_file + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(entry, fh, ensure_ascii=False)
            os.replace(tmp_path, cache_file)
        except OSError as exc:
            log.debug("寫入磁碟快取失敗（忽略）：%s", exc)

    def _fetch(self, path: str) -> Any:
        now = time.time()

        # 1) 記憶體快取
        mem = self._memory.get(path)
        if mem and now - mem["fetched_at"] < self.ttl:
            self.last_source = "memory"
            return mem["data"]

        # 2) 磁碟快取（TTL 內直接用；過期則留著做 ETag 條件請求／離線退回）
        disk = self._read_disk(path)
        if disk and now - float(disk.get("fetched_at") or 0) < self.ttl:
            self._memory[path] = {"fetched_at": float(disk["fetched_at"]), "data": disk["data"]}
            self.last_source = "disk"
            return disk["data"]

        # 3) 走網路（帶 If-None-Match，資料未變時是免流量的 304）
        url = self.base_url + path
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if disk and disk.get("etag"):
            headers["If-None-Match"] = str(disk["etag"])
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as resp:
                raw = resp.read()
                etag = resp.headers.get("ETag")
            data = json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 304 and disk:
                # 內容沒變：只刷新時間戳
                entry = {"fetched_at": now, "etag": disk.get("etag"), "data": disk["data"]}
                self._write_disk(path, entry)
                self._memory[path] = {"fetched_at": now, "data": disk["data"]}
                self.last_source = "network-304"
                return disk["data"]
            if exc.code == 404:
                raise GitHubClubError(
                    "端點不存在：{}（期間名稱可用 meta()['periods'] 確認）".format(url)
                ) from exc
            return self._fallback_stale(path, disk, exc)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return self._fallback_stale(path, disk, exc)

        entry = {"fetched_at": now, "etag": etag, "data": data}
        self._write_disk(path, entry)
        self._memory[path] = {"fetched_at": now, "data": data}
        self.last_source = "network"
        return data

    def _fallback_stale(self, path: str, disk: Optional[Dict[str, Any]], exc: BaseException) -> Any:
        """網路失敗時退回最後一次成功的磁碟快取；完全沒有快取才拋錯。"""
        if disk:
            log.warning("取得 %s 失敗（%s），使用過期快取。", path, exc)
            self._memory[path] = {"fetched_at": time.time(), "data": disk["data"]}
            self.last_source = "stale-disk"
            return disk["data"]
        raise GitHubClubError("取得 {} 失敗且無快取可退回：{}".format(path, exc)) from exc

    def refresh(self) -> None:
        """清空記憶體快取，下一次呼叫必定重新驗證（磁碟 ETag 仍會利用 304）。"""
        self._memory.clear()

    # ------------------------------------------------------------------
    # 端點
    # ------------------------------------------------------------------
    def meta(self) -> Dict[str, Any]:
        """API 中繼資料：schema 版本、產生時間、期間清單與端點索引。"""
        return self._fetch("meta.json")

    def summary(self) -> Dict[str, Any]:
        """各期間前 10 名的精簡摘要（輕量，適合 widget / bot）。"""
        return self._fetch("summary.json")

    def trending(self, period: str = DEFAULT_PERIOD) -> List[Dict[str, Any]]:
        """單一期間的完整 repo 清單（依趨勢 rank 排序）。"""
        payload = self._fetch("trending/" + period + ".json")
        return list(payload.get("repos") or [])

    # ------------------------------------------------------------------
    # 查詢便利函式（都在本地過濾，不多打網路）
    # ------------------------------------------------------------------
    def top(
        self,
        n: int = 10,
        period: str = DEFAULT_PERIOD,
        sort: str = "rank",
        skip_hype: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        取前 n 名。sort 可用：
          rank（預設，趨勢綜合排序）/ surge / stars_gained / stars_total / accel / streak / score
        skip_hype=True 會排除「疑似推爆」（星數暴增但幾乎沒有程式活動）的項目。
        """
        repos = self.trending(period)
        if skip_hype:
            repos = [r for r in repos if not r.get("is_hype")]
        if sort != "rank":
            # 指標由大到小；沒有該指標（None）的排最後
            repos = sorted(
                repos,
                key=lambda r: (r.get(sort) is None, -(r.get(sort) or 0)),
            )
        return repos[: max(0, int(n))]

    def by_language(self, language: str, period: str = DEFAULT_PERIOD) -> List[Dict[str, Any]]:
        """依主要語言過濾（不分大小寫），例如 by_language("Python")。"""
        wanted = (language or "").strip().lower()
        return [
            r for r in self.trending(period)
            if (r.get("language") or "").lower() == wanted
        ]

    def surging(self, min_surge: float = 3.0, period: str = DEFAULT_PERIOD) -> List[Dict[str, Any]]:
        """暴紅倍率 >= min_surge 的專案，依倍率由高到低。"""
        repos = [
            r for r in self.trending(period)
            if r.get("surge") is not None and r["surge"] >= min_surge
        ]
        return sorted(repos, key=lambda r: -(r.get("surge") or 0))

    def new_today(self, period: str = DEFAULT_PERIOD) -> List[Dict[str, Any]]:
        """今天才新進榜的專案（is_new 為 None 代表尚無歷史可判斷，不列入）。"""
        return [r for r in self.trending(period) if r.get("is_new") is True]

    def search(self, keyword: str, period: str = DEFAULT_PERIOD) -> List[Dict[str, Any]]:
        """在名稱／描述／topics 中搜尋關鍵字（不分大小寫）。"""
        needle = (keyword or "").strip().lower()
        if not needle:
            return []
        hits = []
        for r in self.trending(period):
            haystack = " ".join(
                [
                    r.get("full_name") or "",
                    r.get("description") or "",
                    " ".join(r.get("topics") or []),
                ]
            ).lower()
            if needle in haystack:
                hits.append(r)
        return hits


# ---------------------------------------------------------------------------
# 模組層級便利函式（共用一個預設客戶端，最短路徑：import github_club 就能用）
# ---------------------------------------------------------------------------
_default_client: Optional[GitHubClub] = None


def default_client() -> GitHubClub:
    global _default_client
    if _default_client is None:
        _default_client = GitHubClub()
    return _default_client


def meta() -> Dict[str, Any]:
    return default_client().meta()


def summary() -> Dict[str, Any]:
    return default_client().summary()


def trending(period: str = DEFAULT_PERIOD) -> List[Dict[str, Any]]:
    return default_client().trending(period)


def top(n: int = 10, period: str = DEFAULT_PERIOD, sort: str = "rank", skip_hype: bool = False) -> List[Dict[str, Any]]:
    return default_client().top(n, period, sort, skip_hype)


def by_language(language: str, period: str = DEFAULT_PERIOD) -> List[Dict[str, Any]]:
    return default_client().by_language(language, period)


def surging(min_surge: float = 3.0, period: str = DEFAULT_PERIOD) -> List[Dict[str, Any]]:
    return default_client().surging(min_surge, period)


def new_today(period: str = DEFAULT_PERIOD) -> List[Dict[str, Any]]:
    return default_client().new_today(period)


def search(keyword: str, period: str = DEFAULT_PERIOD) -> List[Dict[str, Any]]:
    return default_client().search(keyword, period)


# ---------------------------------------------------------------------------
# 示範：python github_club.py [period]
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import sys

    period_arg = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PERIOD
    client = GitHubClub()
    info = client.meta()
    print("GITHUB CLUB API v{}  資料時間 {}".format(
        info.get("schema_version"), info.get("generated_at")
    ))
    print("期間：{}  來源：{}".format(period_arg, client.last_source))
    print("-" * 72)
    for repo in client.top(10, period=period_arg):
        surge_val = repo.get("surge")
        surge_text = "{:>6.2f}x".format(surge_val) if surge_val is not None else "     --"
        print("{:>3}. {:<42} +{:<6} {}".format(
            repo.get("rank"),
            (repo.get("full_name") or "")[:42],
            repo.get("stars_gained") or 0,
            surge_text,
        ))
