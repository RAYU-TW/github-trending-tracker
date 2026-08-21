/* ---------------------------------------------------------------------------
 * GitHub Trending Tracker — Service Worker
 *
 * 快取策略刻意分成兩種，因為這兩類資源的「新鮮度需求」完全相反：
 *   * 資料（trending_data.json / feed.xml）→ network-first
 *     每天都會更新，一定要先問網路；離線時才退回上次的快取，
 *     讓你在飛機上也還能看昨天的榜單。
 *   * 外殼（HTML / icon / manifest）→ stale-while-revalidate
 *     先用快取秒開，背景再抓新版，下次進來就是最新的。
 * ------------------------------------------------------------------------- */
const VERSION = 'v2';
const SHELL_CACHE = `tracker-shell-${VERSION}`;
const DATA_CACHE = `tracker-data-${VERSION}`;
const SHELL_ASSETS = ['./', 'index.html', 'manifest.webmanifest',
                      'icon-192.png', 'icon-512.png', 'icon-maskable-512.png'];
const DATA_PATHS = ['trending_data.json', 'feed.xml'];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE)
      // 個別資源失敗（例如 icon 還沒產生）不該讓整個安裝失敗
      .then((cache) => Promise.allSettled(SHELL_ASSETS.map((a) => cache.add(a))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== SHELL_CACHE && k !== DATA_CACHE).map((k) => caches.delete(k))
      ))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);
  if (url.origin !== location.origin) return;   // 頭像等外部資源交給瀏覽器預設處理

  const isData = DATA_PATHS.some((p) => url.pathname.endsWith(p));

  if (isData) {
    // network-first：拿到新資料就順手更新快取
    event.respondWith(
      fetch(req)
        .then((resp) => {
          const copy = resp.clone();
          caches.open(DATA_CACHE).then((c) => c.put(req, copy)).catch(() => {});
          return resp;
        })
        .catch(() => caches.match(req).then((hit) => hit || Response.error()))
    );
    return;
  }

  // stale-while-revalidate：快取先回，背景更新
  event.respondWith(
    caches.match(req).then((hit) => {
      const network = fetch(req)
        .then((resp) => {
          if (resp && resp.ok) {
            const copy = resp.clone();
            caches.open(SHELL_CACHE).then((c) => c.put(req, copy)).catch(() => {});
          }
          return resp;
        })
        .catch(() => hit);
      return hit || network;
    })
  );
});
