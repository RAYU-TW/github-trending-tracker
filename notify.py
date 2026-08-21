#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitHub Trending Tracker — 每日推播
==================================

讀取 fetcher.py 產生的 trending_data.json，挑出「今天才新進榜、而且符合你條件」
的專案，推送到 Discord / Telegram / GitHub Issue。

設計重點：
  * 只推「新進榜」——已經連續上榜好幾天的專案不該每天再吵你一次。
    是否為新進榜由 fetcher 依歷史快照判定（is_new）；若尚無歷史資料則不推播，
    避免第一次執行就把整份榜單當成新專案轟炸出去。
  * 門檻可調：暴紅倍率、最低新增星數、語言白名單、是否排除疑似推爆的專案。
  * 沒有設定任何 webhook 也不會失敗——會改寫進 GitHub Actions 的 Job Summary，
    讓你在執行紀錄頁就能看到今天的重點。

環境變數：
  DATA_FILE            trending_data.json 路徑，預設 _site/trending_data.json
  NOTIFY_PERIOD        要監看的期間，預設 past_24_hours
  NOTIFY_MIN_SURGE     暴紅倍率門檻，預設 3（0 表示不看倍率）
  NOTIFY_MIN_STARS     本期新增星數門檻，預設 50
  NOTIFY_LANGUAGES     語言白名單，逗號分隔；留空 = 不限
  NOTIFY_MAX_ITEMS     單次最多推播幾筆，預設 10
  NOTIFY_SKIP_HYPE     設為 1 時排除疑似推爆（高星數但幾乎沒有程式活動）的專案
  NOTIFY_REQUIRE_BOTH  設為 1 時倍率與星數需同時滿足；預設 0（滿足其一即可）
  SITE_URL             網站網址，附在訊息結尾
  DISCORD_WEBHOOK      Discord webhook URL（選填）
  TELEGRAM_BOT_TOKEN   Telegram bot token（選填，需搭配 chat id）
  TELEGRAM_CHAT_ID     Telegram chat id（選填）
  GITHUB_TOKEN         有 issues:write 權限時，可開 Issue 當每日摘要
  GITHUB_REPOSITORY    owner/repo，Actions 會自動提供
  NOTIFY_CREATE_ISSUE  設為 1 時建立 GitHub Issue

離開碼恆為 0：推播失敗只記 log，絕不讓整條 CI 因為通知管道掛掉而失敗。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any, Optional

import requests

log = logging.getLogger("notify")
TIMEOUT = 20


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# 篩選
# ---------------------------------------------------------------------------
def select_repos(data: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """挑出符合條件的新進榜專案，回傳 (清單, 說明用的期間標籤)。"""
    period = (os.environ.get("NOTIFY_PERIOD") or "past_24_hours").strip()
    block = (data.get("periods") or {}).get(period)
    if not block:
        log.warning("資料中沒有期間 %s，改用第一個可用期間", period)
        period, block = next(iter((data.get("periods") or {}).items()), (period, None))
    if not block:
        return [], period

    min_surge = float(env_int("NOTIFY_MIN_SURGE", 3))
    min_stars = env_int("NOTIFY_MIN_STARS", 50)
    max_items = env_int("NOTIFY_MAX_ITEMS", 10)
    require_both = env_flag("NOTIFY_REQUIRE_BOTH")
    skip_hype = env_flag("NOTIFY_SKIP_HYPE")
    langs = {
        s.strip().lower()
        for s in (os.environ.get("NOTIFY_LANGUAGES") or "").split(",")
        if s.strip()
    }

    picked: list[dict[str, Any]] = []
    for repo in block.get("repos") or []:
        # is_new 為 None 代表還沒有歷史資料可比對 —— 這種情況一律不推播
        if repo.get("is_new") is not True:
            continue
        if langs and (repo.get("language") or "").lower() not in langs:
            continue
        if skip_hype and repo.get("is_hype"):
            continue

        hit_surge = min_surge <= 0 or (repo.get("surge") or 0) >= min_surge
        hit_stars = (repo.get("stars_gained") or 0) >= min_stars
        if require_both:
            if not (hit_surge and hit_stars):
                continue
        elif not (hit_surge or hit_stars):
            continue
        picked.append(repo)

    picked.sort(key=lambda r: (-(r.get("surge") or 0), -(r.get("stars_gained") or 0)))
    return picked[:max_items], period


# ---------------------------------------------------------------------------
# 訊息組裝
# ---------------------------------------------------------------------------
def repo_line(repo: dict[str, Any], markdown: bool = True) -> str:
    tags = []
    if repo.get("surge"):
        tags.append("暴紅 {}x".format(repo["surge"]))
    if repo.get("stars_gained") is not None:
        tags.append("+{} 星".format(repo["stars_gained"]))
    if repo.get("stars_total") is not None:
        tags.append("共 {} 星".format(repo["stars_total"]))
    if repo.get("language"):
        tags.append(str(repo["language"]))
    if repo.get("is_hype"):
        tags.append("⚠ 疑似推爆")
    elif repo.get("is_active"):
        tags.append("開發熱區")

    name, url = repo["full_name"], repo["url"]
    head = "[{}]({})".format(name, url) if markdown else "{} — {}".format(name, url)
    desc = (repo.get("description") or "").strip()
    if len(desc) > 140:
        desc = desc[:139] + "…"
    body = "\n   {}".format(desc) if desc else ""
    return "• {}\n   {}{}".format(head, " ・ ".join(tags), body)


def build_message(repos: list[dict[str, Any]], period_label: str, markdown: bool = True) -> str:
    site = (os.environ.get("SITE_URL") or "").strip()
    lines = ["🔥 **{}** 有 {} 個新進榜專案".format(period_label, len(repos)) if markdown
             else "🔥 {} 有 {} 個新進榜專案".format(period_label, len(repos)), ""]
    lines += [repo_line(r, markdown) for r in repos]
    if site:
        lines += ["", "完整榜單：{}".format(site)]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 推播管道（任何一個失敗都只記 log）
# ---------------------------------------------------------------------------
def send_discord(text: str) -> Optional[bool]:
    url = (os.environ.get("DISCORD_WEBHOOK") or "").strip()
    if not url:
        return None
    try:
        # Discord 單則訊息上限 2000 字元
        resp = requests.post(url, json={"content": text[:1990]}, timeout=TIMEOUT)
        resp.raise_for_status()
        log.info("Discord 推播成功")
        return True
    except requests.RequestException as exc:
        log.error("Discord 推播失敗：%s", exc)
        return False


def send_telegram(text: str) -> Optional[bool]:
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip()
    if not token or not chat_id:
        return None
    try:
        resp = requests.post(
            "https://api.telegram.org/bot{}/sendMessage".format(token),
            json={
                "chat_id": chat_id,
                "text": text[:4000],
                "parse_mode": "Markdown",
                "disable_web_page_preview": True,
            },
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        log.info("Telegram 推播成功")
        return True
    except requests.RequestException as exc:
        log.error("Telegram 推播失敗：%s", exc)
        return False


def create_issue(text: str, period_label: str, date: str) -> Optional[bool]:
    if not env_flag("NOTIFY_CREATE_ISSUE"):
        return None
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    repo_full = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if not token or not repo_full:
        log.warning("缺少 GITHUB_TOKEN 或 GITHUB_REPOSITORY，略過建立 Issue")
        return None
    try:
        resp = requests.post(
            "https://api.github.com/repos/{}/issues".format(repo_full),
            headers={
                "Authorization": "Bearer {}".format(token),
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={
                "title": "📈 {} 趨勢摘要（{}）".format(date, period_label),
                "body": text,
                "labels": ["trending-digest"],
            },
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        log.info("已建立 Issue：%s", resp.json().get("html_url"))
        return True
    except requests.RequestException as exc:
        log.error("建立 Issue 失敗：%s", exc)
        return False


def write_job_summary(text: str) -> None:
    """寫進 GitHub Actions 的 Job Summary（零設定的保底輸出）。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
        log.info("已寫入 Job Summary")
    except OSError as exc:
        log.error("寫入 Job Summary 失敗：%s", exc)


# ---------------------------------------------------------------------------
def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    data_file = os.environ.get("DATA_FILE", "_site/trending_data.json")
    try:
        with open(data_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        log.error("讀取 %s 失敗，略過推播：%s", data_file, exc)
        return 0

    if not data.get("history_days"):
        log.info("尚無歷史快照可比對新進榜，本次不推播（明天起就會有）。")
        write_job_summary("ℹ️ 首次建立歷史快照，明天起會開始推播新進榜專案。")
        return 0

    repos, period = select_repos(data)
    label = ((data.get("periods") or {}).get(period) or {}).get("label", period)
    if not repos:
        log.info("沒有符合條件的新進榜專案，本次不推播。")
        write_job_summary("✅ 今日沒有符合門檻的新進榜專案（{}）。".format(label))
        return 0

    log.info("符合條件的新進榜專案：%d 個", len(repos))
    markdown_msg = build_message(repos, label, markdown=True)
    plain_msg = build_message(repos, label, markdown=False)

    results = [
        send_discord(markdown_msg),
        send_telegram(markdown_msg),
        create_issue(markdown_msg, label, (data.get("generated_at") or "")[:10]),
    ]
    if all(r is None for r in results):
        log.info("未設定任何推播管道，改寫入 Job Summary。")
        write_job_summary("## 🔥 今日新進榜\n\n" + markdown_msg)
    else:
        write_job_summary("## 🔥 今日新進榜（已推播）\n\n" + markdown_msg)
    # 沒有 Actions 環境時，把訊息印到 stdout 方便本地測試
    if not os.environ.get("GITHUB_STEP_SUMMARY"):
        print(plain_msg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
