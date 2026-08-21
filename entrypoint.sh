#!/bin/sh
# ---------------------------------------------------------------------------
# GitHub Trending Tracker — 容器啟動腳本
#
#   1. 啟動時先執行一次 fetcher.py 產生 trending_data.json
#   2. 若 REFRESH_INTERVAL_HOURS > 0（預設 24），於背景定時重新抓取，
#      讓常駐容器（如 1Panel 部署）不會永遠供應第一天的舊資料。
#      每次更新後若有設定 DISCORD_WEBHOOK 也會嘗試推播新進榜。
#   3. 前景執行 Nginx（容器主行程）
#
# 容錯：抓取失敗「不會」讓容器退出——Nginx 照常啟動，
#       前端會顯示資料載入失敗的提示，背景排程之後仍會重試。
# ---------------------------------------------------------------------------
set -u

WEB_ROOT="${WEB_ROOT:-/usr/share/nginx/html}"
REFRESH_INTERVAL_HOURS="${REFRESH_INTERVAL_HOURS:-24}"
export OUTPUT_FILE="${OUTPUT_FILE:-$WEB_ROOT/trending_data.json}"
export HISTORY_DIR="${HISTORY_DIR:-/data/history}"
export DATA_FILE="$OUTPUT_FILE"

mkdir -p "$HISTORY_DIR" 2>/dev/null || echo "[entrypoint] 警告：無法建立 $HISTORY_DIR，歷史功能將停用。" >&2

run_once() {
    if python /app/fetcher.py; then
        # 推播只在有設定管道時才有動作，沒設定就靜默跳過
        if [ -n "${DISCORD_WEBHOOK:-}${TELEGRAM_BOT_TOKEN:-}" ]; then
            python /app/notify.py || echo "[refresher] 推播失敗，忽略。" >&2
        fi
        return 0
    fi
    return 1
}

echo "[entrypoint] 首次資料抓取開始（輸出：$OUTPUT_FILE，歷史：$HISTORY_DIR）..."
if run_once; then
    echo "[entrypoint] 首次抓取完成。"
else
    echo "[entrypoint] 警告：首次抓取失敗，前端將顯示錯誤提示；背景排程稍後會重試。" >&2
fi

case "$REFRESH_INTERVAL_HOURS" in
    '' | *[!0-9]*)
        echo "[entrypoint] REFRESH_INTERVAL_HOURS='$REFRESH_INTERVAL_HOURS' 不是整數，停用背景更新。" >&2
        ;;
    0)
        echo "[entrypoint] 背景定時更新已停用（REFRESH_INTERVAL_HOURS=0，僅啟動時抓取一次）。"
        ;;
    *)
        echo "[entrypoint] 背景更新已啟用：每 ${REFRESH_INTERVAL_HOURS} 小時重新抓取一次。"
        (
            while true; do
                sleep "$((REFRESH_INTERVAL_HOURS * 3600))"
                echo "[refresher] 定時重新抓取..."
                run_once || echo "[refresher] 本次更新失敗，維持既有資料。" >&2
            done
        ) &
        ;;
esac

echo "[entrypoint] 啟動 Nginx..."
exec nginx -g "daemon off;"
