/**
 * github-club.js — GITHUB CLUB（GitHub 趨勢探測器）的 JavaScript 客戶端
 * ====================================================================
 *
 * 瀏覽器與 Node.js 18+ 通用（依賴全域 fetch），單檔 ESM、零依賴。
 * 資料來源是 GITHUB CLUB 發布在 GitHub Pages 上的靜態 API（合約見站上的 API.md）。
 *
 * 瀏覽器（可直接從站上 import，不用複製檔案）：
 *
 *   <script type="module">
 *     import { club } from "https://rayu-tw.github.io/github-trending-tracker/clients/github-club.js";
 *     const hot = await club.surging(3);
 *     console.log(hot.map(r => r.full_name));
 *   </script>
 *
 * Node.js：把本檔案放進專案後
 *
 *   import { GitHubClub } from "./github-club.js";
 *   const club = new GitHubClub();
 *   console.log(await club.top({ n: 5, sort: "surge" }));
 *
 * 特性：行程內 TTL 快取（預設 15 分鐘；資料一天只更新數次，夠用）、
 * 併發去重（同端點同時多次呼叫只發一個請求）、
 * 網路失敗時退回最後一次成功的資料（完全沒有才拋錯）。
 * 刻意不使用 localStorage 等瀏覽器儲存，任何環境都能跑。
 */

export const DEFAULT_BASE_URL =
  "https://rayu-tw.github.io/github-trending-tracker/api/v1/";

/** 站台目前發布的期間（實際以 meta().periods 為準） */
export const PERIODS = [
  "past_24_hours",
  "past_week",
  "past_month",
  "past_3_months",
];

const DEFAULT_PERIOD = "past_24_hours";
const DEFAULT_TTL_MS = 15 * 60 * 1000;

export class GitHubClubError extends Error {}

export class GitHubClub {
  /**
   * @param {object} [options]
   * @param {string} [options.baseUrl] API 根網址；自架 Docker 版可傳 "http://localhost:8080/api/v1/"
   * @param {number} [options.ttlMs]   快取存活毫秒數（預設 15 分鐘）
   * @param {typeof fetch} [options.fetchImpl] 自訂 fetch（測試或特殊環境用）
   */
  constructor({ baseUrl = DEFAULT_BASE_URL, ttlMs = DEFAULT_TTL_MS, fetchImpl } = {}) {
    this.baseUrl = baseUrl.replace(/\/+$/, "") + "/";
    this.ttlMs = Math.max(0, ttlMs);
    this._fetchImpl = fetchImpl || ((...args) => globalThis.fetch(...args));
    /** @type {Map<string, {fetchedAt: number, data: any}>} */
    this._cache = new Map();
    /** @type {Map<string, Promise<any>>} */
    this._inflight = new Map();
    /** 最近一次請求的來源："network" | "cache" | "stale" */
    this.lastSource = null;
  }

  async _fetch(path) {
    const hit = this._cache.get(path);
    if (hit && Date.now() - hit.fetchedAt < this.ttlMs) {
      this.lastSource = "cache";
      return hit.data;
    }
    // 併發去重：同端點的同時呼叫共用同一個請求
    const pending = this._inflight.get(path);
    if (pending) return pending;

    const task = (async () => {
      const url = this.baseUrl + path;
      try {
        const resp = await this._fetchImpl(url, {
          headers: { Accept: "application/json" },
        });
        if (resp.status === 404) {
          throw new GitHubClubError(
            "端點不存在：" + url + "（期間名稱可用 meta().periods 確認）"
          );
        }
        if (!resp.ok) {
          throw new GitHubClubError("HTTP " + resp.status + "：" + url);
        }
        const data = await resp.json();
        this._cache.set(path, { fetchedAt: Date.now(), data });
        this.lastSource = "network";
        return data;
      } catch (err) {
        if (err instanceof GitHubClubError && String(err.message).startsWith("端點不存在")) {
          throw err; // 404 是呼叫端的問題，不做過期退回
        }
        if (hit) {
          // 網路失敗：退回最後一次成功的資料，讓取用端至少有東西可用
          console.warn("[github-club] 取得 " + path + " 失敗，使用過期快取。", err);
          this.lastSource = "stale";
          return hit.data;
        }
        throw new GitHubClubError("取得 " + path + " 失敗且無快取可退回：" + err);
      } finally {
        this._inflight.delete(path);
      }
    })();
    this._inflight.set(path, task);
    return task;
  }

  /** 清空快取，下一次呼叫必定重新抓取。 */
  refresh() {
    this._cache.clear();
  }

  // ---- 端點 ----------------------------------------------------------

  /** API 中繼資料：schema 版本、產生時間、期間清單與端點索引。 */
  meta() {
    return this._fetch("meta.json");
  }

  /** 各期間前 10 名的精簡摘要（輕量，適合 widget / bot）。 */
  summary() {
    return this._fetch("summary.json");
  }

  /** 單一期間的完整 repo 清單（依趨勢 rank 排序）。 */
  async trending(period = DEFAULT_PERIOD) {
    const payload = await this._fetch("trending/" + period + ".json");
    return payload.repos || [];
  }

  // ---- 查詢便利函式（本地過濾，不多打網路） --------------------------

  /**
   * 取前 n 名。sort 可用：
   * "rank"（預設）| "surge" | "stars_gained" | "stars_total" | "accel" | "streak" | "score"
   */
  async top({ n = 10, period = DEFAULT_PERIOD, sort = "rank", skipHype = false } = {}) {
    let repos = await this.trending(period);
    if (skipHype) repos = repos.filter((r) => !r.is_hype);
    if (sort !== "rank") {
      repos = [...repos].sort((a, b) => {
        const av = a[sort];
        const bv = b[sort];
        if (av == null && bv == null) return 0;
        if (av == null) return 1; // 沒有該指標的排最後
        if (bv == null) return -1;
        return bv - av; // 指標由大到小
      });
    }
    return repos.slice(0, Math.max(0, n));
  }

  /** 依主要語言過濾（不分大小寫）。 */
  async byLanguage(language, period = DEFAULT_PERIOD) {
    const wanted = String(language || "").trim().toLowerCase();
    const repos = await this.trending(period);
    return repos.filter((r) => (r.language || "").toLowerCase() === wanted);
  }

  /** 暴紅倍率 >= minSurge 的專案，依倍率由高到低。 */
  async surging(minSurge = 3, period = DEFAULT_PERIOD) {
    const repos = await this.trending(period);
    return repos
      .filter((r) => r.surge != null && r.surge >= minSurge)
      .sort((a, b) => (b.surge || 0) - (a.surge || 0));
  }

  /** 今天才新進榜的專案（is_new 為 null 代表尚無歷史可判斷，不列入）。 */
  async newToday(period = DEFAULT_PERIOD) {
    const repos = await this.trending(period);
    return repos.filter((r) => r.is_new === true);
  }

  /** 在名稱／描述／topics 中搜尋關鍵字（不分大小寫）。 */
  async search(keyword, period = DEFAULT_PERIOD) {
    const needle = String(keyword || "").trim().toLowerCase();
    if (!needle) return [];
    const repos = await this.trending(period);
    return repos.filter((r) => {
      const haystack = [r.full_name || "", r.description || "", (r.topics || []).join(" ")]
        .join(" ")
        .toLowerCase();
      return haystack.includes(needle);
    });
  }
}

/** 現成的預設客戶端：`import { club } from ".../github-club.js"` 即用。 */
export const club = new GitHubClub();

export default GitHubClub;
