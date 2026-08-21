# ---------------------------------------------------------------------------
# GitHub Trending Tracker — 單容器映像（python:3.10-slim + Nginx）
#
# 啟動流程（見 entrypoint.sh）：
#   1. 先執行一次 fetcher.py 生成 trending_data.json（含暴紅倍率與歷史指標）
#   2. （可選）依 REFRESH_INTERVAL_HOURS 於背景定時重新抓取
#   3. 前景執行 Nginx 供應前端靜態檔與資料
#
# 歷史快照寫在 /data，docker-compose 已掛上具名磁碟區，
# 容器重建也不會弄丟累積的時間序列。
#
# 適用場景：1Panel 等管理面板直接運行、WSL2 本地測試
# ---------------------------------------------------------------------------
FROM python:3.10-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    WEB_ROOT=/usr/share/nginx/html \
    HISTORY_DIR=/data/history

# 安裝 Nginx（--no-install-recommends 維持精簡），並移除發行版預設站台避免衝突
RUN apt-get update \
    && apt-get install -y --no-install-recommends nginx \
    && rm -rf /var/lib/apt/lists/* \
    && rm -f /etc/nginx/sites-enabled/default

WORKDIR /app

# 先複製 requirements 以善用 Docker layer cache
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY nginx.conf /etc/nginx/conf.d/trending.conf
COPY fetcher.py notify.py entrypoint.sh ./
COPY index.html sw.js manifest.webmanifest icon-192.png icon-512.png icon-maskable-512.png ${WEB_ROOT}/
RUN chmod +x /app/entrypoint.sh && mkdir -p /data/history

VOLUME ["/data"]
EXPOSE 80

# 健康檢查直接用內建 Python，免額外安裝 curl/wget
# start-period 放寬到 90 秒，保留首次抓取資料的時間
HEALTHCHECK --interval=60s --timeout=5s --start-period=90s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1/', timeout=4)"]

CMD ["/app/entrypoint.sh"]
