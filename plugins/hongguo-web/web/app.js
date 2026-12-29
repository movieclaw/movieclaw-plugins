/* 果壳剧场 —— 前端逻辑
 *
 * 设计要点：
 *  1. 纯静态、零构建、零依赖，直接双击 index.html 即可打开；
 *  2. 同源部署时自动使用当前域名；file:// 打开时回落到 http://127.0.0.1:8000；
 *  3. 密钥自动获取并缓存到 localStorage，<video> 用 ?api_key= 传密钥；
 *  4. 所有列表渲染走统一的 card 模板，封面统一走 /img 代理。
 */

(() => {
  'use strict';

  // ---------- 基础配置 ----------
  const IS_FILE = location.protocol === 'file:';
  const DEFAULT_API = 'http://127.0.0.1:8000';
  const MC_PLUGIN_MATCH = location.pathname.match(/^(\/api\/v1\/plugins\/[^/]+)\/web(?:\/|$)/);
  const IS_MC_PLUGIN = Boolean(MC_PLUGIN_MATCH);
  // MovieClaw 插件模式下走同源插件路由前缀；否则沿用原独立网页行为。
  let API_BASE = IS_MC_PLUGIN
    ? MC_PLUGIN_MATCH[1]
    : (localStorage.getItem('hg_api') || (IS_FILE ? DEFAULT_API : location.origin));

  let API_KEY = IS_MC_PLUGIN ? 'movieclaw-managed' : (localStorage.getItem('hg_key') || '');
  const IMG_HOSTS = ['fqnovelpic.com', 'byteimg.com', 'qznovelvod.com', 'douyinpic.com', 'pstatp.com'];

  // ---------- DOM ----------
  const $ = (id) => document.getElementById(id);
  const view = $('view');
  const statusEl = $('status');
  const apiInfo = $('apiInfo');
  const toastEl = $('toast');

  if (IS_MC_PLUGIN) {
    document.documentElement.classList.add('mc-plugin');
    if ($('keyBtn')) $('keyBtn').hidden = true;
    if ($('apiEditBtn')) $('apiEditBtn').hidden = true;
  }

  function renderApiInfo() {
    if (IS_MC_PLUGIN) {
      apiInfo.textContent = 'MovieClaw 插件托管';
      apiInfo.title = API_BASE;
      return;
    }
    apiInfo.textContent = `${IS_FILE ? '本地服务' : 'API'}：${API_BASE}`;
    apiInfo.title = API_BASE;
  }

  // ---------- 工具 ----------
  let toastTimer = null;
  function toast(msg, ms = 2600) {
    toastEl.textContent = msg;
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toastEl.hidden = true; }, ms);
  }

  function setStatus(text, cls = '') {
    statusEl.textContent = text;
    statusEl.className = cls;
  }

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  // ---------- 性能层:懒加载 / 虚拟滚动 / 预加载框架 ----------
  /*
   * Perf —— 图片懒加载 + 触底哨兵(虚拟滚动/无限加载)。
   *   不用 IntersectionObserver:分页注释里记过教训,哨兵+IO 在嵌套
   *   滚动容器中不触发,滚动容器识别不可靠。这里用 document 捕获阶段的
   *   scroll 事件(捕获能收到任何后代滚动容器的滚动)+ rAF 节流,
   *   直接 getBoundingClientRect 判定,行为可预期。
   * Prefetch —— 动态预加载框架:带并发上限与缓存淘汰的请求队列,
   *   网络差(saveData/2g)时自动降级跳过预取。
   */
  const Perf = (() => {
    const NEAR = 500;            // 图片提前量:距视口 500px 内开始加载
    const SENT_NEAR = 300;       // 哨兵提前量:距视口 300px 内触发
    const imgs = new Set();      // 待加载 img[data-src]
    const sentinels = new Map(); // 哨兵元素 -> 触发回调(执行一次即解除)
    let ticking = false;

    function loadImage(img) {
      imgs.delete(img);
      if (!img || img.dataset.loaded) return;
      img.dataset.loaded = '1';
      const src = img.dataset.src;
      if (!src) return;
      img.decoding = 'async';
      img.src = src; // 失败兜底沿用模板里的 onerror 属性
    }

    function sweep() {
      ticking = false;
      const vh = window.innerHeight || document.documentElement.clientHeight;
      for (const img of Array.from(imgs)) {
        if (!img.isConnected) { imgs.delete(img); continue; } // 已被卸载
        const r = img.getBoundingClientRect();
        if (r.width > 0 && r.top < vh + NEAR && r.bottom > -NEAR) loadImage(img);
      }
      for (const [el, cb] of Array.from(sentinels)) {
        if (!el.isConnected) { sentinels.delete(el); continue; }
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.top < vh + SENT_NEAR && r.bottom > -50) {
          sentinels.delete(el);
          try { cb(); } catch { /* 回调自带容错 */ }
        }
      }
    }

    function sweepSoon() {
      if (ticking) return;
      ticking = true;
      requestAnimationFrame(sweep);
    }

    // 捕获阶段:任何后代滚动容器(#view、.ep-grid、弹层)的滚动都会路过这里
    document.addEventListener('scroll', sweepSoon, { capture: true, passive: true });
    window.addEventListener('resize', sweepSoon, { passive: true });
    // DOM 动态插入的 img[data-src] 自动登记(卡片/历史/收藏/选集全覆盖)
    new MutationObserver((muts) => {
      for (const m of muts) {
        for (const n of m.addedNodes) {
          if (n.nodeType !== 1) continue;
          if (n.tagName === 'IMG' && n.dataset && n.dataset.src) imgs.add(n);
          if (n.querySelectorAll) {
            n.querySelectorAll('img[data-src]').forEach((i) => imgs.add(i));
          }
        }
      }
      sweepSoon();
    }).observe(document.documentElement, { childList: true, subtree: true });

    return {
      /** 触底哨兵:el 可见(提前 300px)时执行 cb,执行一次自动解除。 */
      sentinel(el, cb) { if (el) sentinels.set(el, cb); sweepSoon(); },
      /** 立即安排一次判定(弹层展开等无滚动事件的场景)。 */
      sweepSoon,
    };
  })();

  const Prefetch = (() => {
    const MAX_CONC = 3;      // 并发上限:预取不得挤占正常请求
    const CACHE_MAX = 48;    // 缓存淘汰上限(最旧先出)
    const cache = new Map(); // key -> Promise
    let active = 0;
    const queue = [];

    const conn = (navigator.connection || navigator.mozConnection
      || navigator.webkitConnection) || {};
    const netPoor = () => Boolean(conn.saveData)
      || /^(slow-)?2g$/.test(conn.effectiveType || '');

    function pump() {
      while (active < MAX_CONC && queue.length) {
        const job = queue.shift();
        active += 1;
        Promise.resolve().then(job.fn)
          .catch(() => { /* 预取失败静默 */ })
          .then(() => { active -= 1; pump(); });
      }
    }

    function run(key, fn) {
      if (cache.has(key)) return cache.get(key);
      const p = Promise.resolve().then(fn).catch(() => null);
      cache.set(key, p);
      if (cache.size > CACHE_MAX) cache.delete(cache.keys().next().value);
      return p;
    }

    return {
      /** 预取 JSON:结果进缓存,正式请求经 cachedJson 命中复用。 */
      json(url) {
        if (!url || netPoor()) return null;
        return run(url, () => fetch(url).then((r) => (r.ok ? r.json() : null)));
      },
      /** 命中预取缓存则返回其 Promise,否则 null(调用方自己发正式请求)。 */
      cachedJson(url) {
        const hit = cache.get(url);
        return hit ? hit.then((v) => (v === null ? null : v)) : null;
      },
      /** 视频首段 Range 预热(128KB):CDN 与服务端缓存先行。 */
      videoRange(url) {
        if (!url || netPoor()) return;
        run('vid:' + url, () => fetch(url, {
          headers: { Range: 'bytes=0-131071' },
        }).catch(() => null));
      },
    };
  })();

  /* ---------- 播放历史 / 收藏 ----------
   * 都存在 localStorage：
   *   hg_history  播放历史，数组，最近的在前，每项 {sid,title,cover,ep,copyright,at}
   *   hg_fav      收藏，数组，{sid,title,cover,ep,copyright,at}
   *
   * 只记「播到第几集」，不记播放时间（按需求）。不记 vid：
   * 集数以 series_id 重新向 /episodes 拉取即可，条目不会因上游变动而失效。
   * 两个数组都做了写入容错：localStorage 满 / 被禁用时降级为内存态，
   * 不影响播放主流程。
   */
  const LIB = {
    H_KEY: 'hg_history',
    F_KEY: 'hg_fav',
    MAX: 200, // 超出后丢弃最旧的，避免 localStorage 无限增长
    _mem: { history: [], fav: [] },

    read(kind) {
      const k = kind === 'fav' ? this.F_KEY : this.H_KEY;
      try {
        const raw = localStorage.getItem(k);
        const arr = raw ? JSON.parse(raw) : [];
        // 这里也做一次截断，而不只依赖 write()：
        // 旧版本遗留、手工改写或异常写入都可能让数组超长，
        // 而 renderLib 会把每条都渲染成 DOM，超长会明显卡顿。
        if (Array.isArray(arr)) return arr.filter((x) => x && x.sid).slice(0, this.MAX);
      } catch { /* 解析失败则回退内存 */ }
      return this._mem[kind].slice();
    },

    write(kind, list) {
      const k = kind === 'fav' ? this.F_KEY : this.H_KEY;
      const arr = list.slice(0, this.MAX);
      this._mem[kind] = arr;
      try { localStorage.setItem(k, JSON.stringify(arr)); } catch { /* 降级为内存态 */ }
      return arr;
    },

    isFav(sid) { return this.read('fav').some((x) => x.sid === sid); },

    /** 切换收藏，返回切换后的状态 */
    toggleFav(item) {
      const sid = String(item.sid || '');
      if (!sid) return false;
      const list = this.read('fav');
      const i = list.findIndex((x) => x.sid === sid);
      if (i >= 0) {
        list.splice(i, 1);
        this.write('fav', list);
        return false;
      }
      list.unshift({
        sid, title: item.title || '未命名', cover: item.cover || '',
        ep: Number(item.ep) || 0, total: Number(item.total) || 0,
        copyright: item.copyright || '', at: Date.now(),
      });
      this.write('fav', list);
      return true;
    },

    removeFav(sid) {
      this.write('fav', this.read('fav').filter((x) => x.sid !== sid));
    },

    /**
     * 续播某剧时同步收藏条目里的集数。
     * 不这样做的话：收藏时记的是第 12 集，之后从历史续播到第 30 集，
     * 收藏列表仍写「已看至第 12 集」，再点继续播放会往回跳。
     */
    syncFavEp(sid, ep) {
      const list = this.read('fav');
      const hit = list.find((x) => x.sid === sid);
      if (!hit) return false;
      hit.ep = Number(ep) || hit.ep;
      this.write('fav', list);
      return true;
    },

    clear(kind) { this.write(kind, []); },

    /**
     * 记录一次播放。同一部剧只保留一条，重复观看时把集数与时间戳更新后置顶。
     * 列表顺序即最近使用顺序（unshift 置顶），时间戳仅作记录。
     */
    touchHistory(item) {
      const sid = String(item.sid || '');
      if (!sid) return;
      const list = this.read('history').filter((x) => x.sid !== sid);
      list.unshift({
        sid, title: item.title || '未命名', cover: item.cover || '',
        ep: Number(item.ep) || 0, total: Number(item.total) || 0,
        copyright: item.copyright || '', at: Date.now(),
      });
      this.write('history', list);
    },
  };

  /** 封面 URL 交给后端 /img 代理（处理 HEIC 转换与域名白名单）。 */
  function coverUrl(u) {
    if (!u) return '';
    if (u.startsWith('data:')) return u;
    try {
      const host = new URL(u).hostname.toLowerCase();
      if (!IMG_HOSTS.some((h) => host === h || host.endsWith('.' + h))) return '';
      return `${API_BASE}/img?url=${encodeURIComponent(u)}`;
    } catch { return ''; }
  }

  /**
   * 封面 <img>（懒加载，加载失败降级为「无封面」占位）；调用方自行放进 .poster 容器。
   * 卡片 / 其他季列表 / 历史 / 收藏四处同款，统一在这里，避免 onerror 兜底文案漂移。
   */
  function coverImgHtml(cover, alt = '') {
    const img = coverUrl(cover);
    return img
      ? `<img data-src="${esc(img)}" alt="${esc(alt)}"
           onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'ph',textContent:'无封面'}))">`
      : `<div class="ph">无封面</div>`;
  }

  /** 独立海报块（其他季 / 历史 / 收藏列表用；卡片海报内还有角标，自行拼容器）。 */
  function posterBlockHtml(cover) {
    return `<div class="poster">${coverImgHtml(cover)}</div>`;
  }

  /**
   * 客户端事件上报：把「开播/切集/重试/失败层」写成服务端环形缓冲，
   * 供 /health 远程还原用户实际经历。失败静默，绝不影响播放。
   */
  function clientEvt(name, data) {
    try {
      const url = API_BASE + '/client-event'
        + (API_KEY ? '?api_key=' + encodeURIComponent(API_KEY) : '');
      fetch(url, {
        method: 'POST',
        headers: API_KEY ? { 'content-type': 'application/json', 'x-api-key': API_KEY }
          : { 'content-type': 'application/json' },
        body: JSON.stringify({ name: name, data: data || null }),
        keepalive: true,
      }).catch(() => {});
    } catch (e) { /* 诊断不影响播放 */ }
  }

  async function api(path, opts = {}) {
    const sep = path.includes('?') ? '&' : '?';
    const url = `${API_BASE}${path}${API_KEY ? `${sep}api_key=${encodeURIComponent(API_KEY)}` : ''}`;
    // 命中预取缓存(卡片按下时的 /episodes 预取)直接复用,不发重复请求
    const pre = Prefetch.cachedJson(url);
    if (pre) return pre;
    const res = await fetch(url, {
      headers: API_KEY ? { 'x-api-key': API_KEY } : {},
      ...opts,
    });
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch { /* 非 JSON */ }
    if (!res.ok) {
      const detail = (data && (data.detail || data.message)) || `HTTP ${res.status}`;
      const err = new Error(typeof detail === 'string' ? detail : JSON.stringify(detail));
      err.status = res.status;
      err.payload = data;
      throw err;
    }
    // 业务接口认了这个密钥 → 之前的 401 属于已恢复的情形，熔断计数归零。
    // （放在 !res.ok 之后：只有真正拿到数据才算恢复）
    key401Count = 0;
    return data;
  }

  // ---------- 密钥 ----------
  /*
   * 密钥自动获取（带重试）。
   *
   * 背景：首次启动时后端可能还在启动（数秒内才就绪），
   * 原本这里只试一次，失败就直接把「填写密钥」弹层丢给用户 ——
   * 用户既不知道服务在不在跑，也没有重试入口，只能手动复制粘贴。
   *
   * 现在的行为：
   *   - 每次尝试都更新弹层里的状态文案（获取中 / 第 N 次重试 / 失败原因）；
   *   - 指数退避自动重试（1s、2s、4s…上限 10s），最多 KEY_RETRY_MAX 次；
   *   - 用户随时可以点「重新获取」立刻重试（会重置退避）；
   *   - 一旦拿到密钥，自动关闭弹层并继续加载首页；
   *   - 弹层被用户手动关掉后仍会继续后台重试，拿到后不再打扰。
   */
  const KEY_RETRY_MAX = 12;
  const KEY_RETRY_BASE = 1000;
  const KEY_RETRY_CAP = 10000;
  /*
   * 401 自愈的熔断。
   *
   * 正常情况下 401 只有一次（服务端重启换了密钥），重新取一次就能恢复。
   * 但如果 /api-key 返回的密钥业务接口仍然不认（比如反向代理剥掉了 api_key 参数、
   * 或前后端指向了不同实例），就会陷入
   *   401 → 重新取密钥 → adoptKey → loadTab → 401 → …
   * 的死循环：卡片反复开关、接口反复打，用户完全没法操作。
   *
   * 三条规则缺一不可：
   *   1) key401Pending 期间产生的 401 不计数 —— loadTab 一次会并发打多个接口，
   *      它们几乎同时 401，不去重的话一次故障就能把计数瞬间打满。
   *   2) KEY_401_MIN_GAP：两次自愈之间至少隔这么久。不设的话「取密钥成功但
   *      业务接口仍 401」会在几百毫秒内跑满 5 次 —— 而真实后端重启后
   *      预热要好几秒，那属于正常启动过程，不该被判成死循环。
   */
  const KEY_401_MAX = 5;         // 累计 401 达到该次数才熔断
  const KEY_401_MIN_GAP = 2000;  // 两次自愈之间的最小间隔（毫秒）
  let key401Count = 0;           // 累计 401 次数
  let key401TriedAt = 0;         // 最近一次真正发起自愈的时间戳
  let key401Pending = false;     // 是否已在自愈流程中
  let key401Timer = null;        // 间隔不足时的延迟重试定时器
  let keyRetryTimer = null;      // 取密钥的退避定时器
  let keyRetryCount = 0;         // 取密钥已重试次数
  let keyFetching = false;       // 是否正在请求（防重入）

  /** 设置弹层里的状态行。state: loading | warn | error | ok */
  function setKeyState(state, text) {
    const box = $('keyState');
    box.hidden = false;
    box.dataset.state = state;
    $('keyStateText').textContent = text;
  }

  function stopKeyRetry() {
    if (keyRetryTimer) { clearTimeout(keyRetryTimer); keyRetryTimer = null; }
  }

  /**
   * 把密钥写入内存与 localStorage，并同步所有相关 UI。
   * @param {string} k 新密钥
   * @param {boolean} fromRenewal 是否为 401 自愈触发的重新获取。
   *   自愈成功时不能把 key401Count 清零 —— 只有真正被业务接口接受
   *   （即 loadTab 跑通）才算恢复，否则熔断计数会被反复重置而永不触发。
   */
  function adoptKey(k, fromRenewal = false) {
    API_KEY = k;
    localStorage.setItem('hg_key', k);
    keyRetryCount = 0;
    stopKeyRetry();
    $('keyInput').value = k;
    // 已有密钥后「获取中」状态行与重试按钮都不再适用，
    // 不清掉的话下次打开卡片会看到一条自相矛盾的提示。
    $('keyState').hidden = true;
    $('keyRetry').hidden = true;
    // 拿到密钥就自动关卡片：用户什么都不用做
    $('keyModal').hidden = true;
    if (fromRenewal) {
      // 自愈路径不弹「已获取」提示：401 场景下用户已经知道出事了，
      // 真正需要告知的是「恢复成功」，那由 loadTab 后的状态行说明。
      setStatus('已换新密钥，正在重新加载…', '');
    } else {
      toast('已获取本地链路密钥');
    }
    // 首次启动时首页还停在「未连接后端」占位（或 401 之后的错误页），恢复加载
    const needReload = view.querySelector('.empty') || !state.items.length;
    if (needReload) loadTab(state.tab);
  }

  /**
   * 确保有可用密钥。
   * @param {boolean} interactive 失败时是否弹出密钥卡片
   * @param {boolean} manual       用户主动点了「重新获取」：立刻重试并重置退避
   * @param {boolean} fromRenewal  是否由 401 自愈触发
   * @returns {Promise<string>} 拿到的密钥；拿不到返回 ''
   */
  async function ensureKey(interactive = false, manual = false, fromRenewal = false) {
    if (API_KEY) return API_KEY;
    if (manual) { keyRetryCount = 0; stopKeyRetry(); }
    if (keyFetching) return API_KEY;
    keyFetching = true;
    try {
      const r = await fetch(`${API_BASE}/api-key`);
      if (r.ok) {
        const j = await r.json();
        if (j.api_key) { adoptKey(j.api_key, fromRenewal); return j.api_key; }
        throw new Error('接口未返回 api_key');
      }
      throw new Error(`HTTP ${r.status}`);
    } catch (e) {
      const why = (e && e.message) || '无法连接后端';
      keyRetryCount++;
      const last = keyRetryCount >= KEY_RETRY_MAX;
      if (interactive) {
        $('keyInput').value = '';
        $('keyRetry').hidden = false;
        if (last) {
          setKeyState('error', `获取失败：${why}。已重试 ${keyRetryCount} 次，请确认后端已启动后点「重新获取」`);
        } else {
          setKeyState('warn', `获取中：${why}，正在第 ${keyRetryCount} 次重试…`);
        }
      }
      // 后退避重试；弹层关掉后也继续，直到拿到或用尽次数
      if (!last) {
        stopKeyRetry();
        const wait = Math.min(KEY_RETRY_BASE * (2 ** (keyRetryCount - 1)), KEY_RETRY_CAP);
        keyRetryTimer = setTimeout(() => { ensureKey(interactive, false, fromRenewal); }, wait);
      }
      return '';
    } finally {
      keyFetching = false;
    }
  }

  // ---------- 本地已下载剧集索引（按服务端下载目录实盘校验） ----------
  const localDl = {
    loaded: false,
    loadedAt: 0,
    root: '',
    shows: [],
    seriesMap: Object.create(null),
    byNormTitle: new Map(),
    inflight: null,
  };

  function normMatchTitle(s) {
    return String(s || '').replace(/[^\p{L}\p{N}]+/gu, '').toLowerCase();
  }

  function splitTitleSeason(rawTitle) {
    const t = String(rawTitle || '').trim();
    if (!t) return ['', 1];
    const patterns = [
      /[\s·:：\-]*第\s*(\d{1,2})\s*[季部]\s*$/,
      /[\s·:：\-]*第\s*([一二两三四五六七八九十]{1,3})\s*[季部]\s*$/,
      /[\s·:：\-]*(?:Season|S)\s*(\d{1,2})\s*$/i,
      /\s*[（(]\s*(\d{1,2})\s*[)）]\s*$/,
    ];
    for (const re of patterns) {
      const m = t.match(re);
      if (!m) continue;
      const num = parseCnOrNum(m[1]);
      if (num >= 1 && num <= 99) {
        const base = t.slice(0, m.index).replace(/[\s·:：\-_]+$/, '').trim();
        if (base) return [base, num];
      }
    }
    return [t, 1];
  }

  function ingestLocalDownloads(data) {
    if (!data || !data.ok) return;
    localDl.loaded = true;
    localDl.loadedAt = Date.now();
    localDl.root = String(data.root || '');
    localDl.shows = Array.isArray(data.shows) ? data.shows : [];
    localDl.seriesMap = (data.series_map && typeof data.series_map === 'object')
      ? data.series_map
      : Object.create(null);
    const byNorm = new Map();
    for (const show of localDl.shows) {
      if (!show || !show.seasons) continue;
      const keys = Array.isArray(show.norm_titles) ? show.norm_titles : [];
      for (const k of keys) {
        if (k && !byNorm.has(k)) byNorm.set(k, show);
      }
      const fallbackKey = normMatchTitle(show.show_title);
      if (fallbackKey && !byNorm.has(fallbackKey)) byNorm.set(fallbackKey, show);
    }
    localDl.byNormTitle = byNorm;
    refreshDownloadedUI();
  }

  async function loadLocalDownloads(refresh = false) {
    if (!refresh && localDl.inflight) return localDl.inflight;
    const p = api(refresh ? '/download/local?refresh=1' : '/download/local')
      .then((data) => {
        ingestLocalDownloads(data);
        return data;
      })
      .catch(() => null)
      .finally(() => {
        if (localDl.inflight === p) localDl.inflight = null;
      });
    localDl.inflight = p;
    return p;
  }

  function getDownloadedInfo(item) {
    if (!item || !localDl.loaded) return null;
    const sid = String(item.series_id || item.sid || '').trim();
    const rawTitle = String(item.title || '').trim();
    const totalEps = Number(item.episode_cnt || item.total) || 0;
    const explicitSeason = Number(item.season) || 0;

    let matchedShow = null;
    let matchedSeason = 1;
    let localEps = 0;

    // 1) 优先按 series_id 精确命中（tvshow.nfo / 插件下载映射）
    if (sid && Object.prototype.hasOwnProperty.call(localDl.seriesMap, sid)) {
      const hit = localDl.seriesMap[sid];
      if (hit && Number(hit.episodes) > 0) {
        matchedShow = hit;
        matchedSeason = Number(hit.season) || 1;
        localEps = Number(hit.episodes) || 0;
      }
    }

    // 2) 回退按规范剧名 + 季号匹配（覆盖 TMDB 覆写 NFO 与多季后续季）
    if (!matchedShow && rawTitle) {
      const [parsedBase, parsedSeason] = splitTitleSeason(rawTitle);
      let targetSeason = parsedSeason > 1 ? parsedSeason : (explicitSeason > 0 ? explicitSeason : 1);
      const candKeys = [
        normMatchTitle(parsedBase),
        normMatchTitle(item.base_title),
        normMatchTitle(rawTitle),
      ].filter(Boolean);
      let show = null;
      for (const k of candKeys) {
        if (localDl.byNormTitle.has(k)) {
          show = localDl.byNormTitle.get(k);
          break;
        }
      }
      // 兼容无「第/季」后缀的纯数字续季（如「剧名10」）
      if (!show) {
        const normRaw = normMatchTitle(rawTitle);
        for (const [k, s] of localDl.byNormTitle.entries()) {
          if (k && normRaw.length > k.length && normRaw.startsWith(k)) {
            const tail = normRaw.slice(k.length);
            if (/^\d{1,2}$/.test(tail)) {
              const n = parseInt(tail, 10);
              if (n >= 2 && n <= 99) {
                show = s;
                targetSeason = n;
                break;
              }
            }
          }
        }
      }
      if (show && show.seasons) {
        const cnt = Number(show.seasons[String(targetSeason)]) || 0;
        if (cnt > 0) {
          matchedShow = show;
          matchedSeason = targetSeason;
          localEps = cnt;
        }
      }
    }

    if (!matchedShow || localEps <= 0) return null;
    const complete = totalEps > 0 ? localEps >= totalEps : localEps > 0;
    return {
      status: complete ? 'complete' : 'partial',
      localEps,
      totalEps,
      season: matchedSeason,
      showDir: String(matchedShow.show_dir || ''),
      seasonCount: Number(matchedShow.season_count) || Object.keys(matchedShow.seasons || {}).length || 1,
      totalShowEpisodes: Number(matchedShow.total_episodes) || localEps,
    };
  }

  const DL_ARROW_SVG = '<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round">'
    + '<path d="M12 4v11"/><path d="m7.5 11.5 4.5 4.5 4.5-4.5"/><path d="M5 19h14"/></svg>';
  const DL_CHECK_SVG = '<svg viewBox="0 0 24 24" width="13" height="13" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">'
    + '<path d="M5 12.5 10 17.5 19 7.5"/></svg>';

  function cardDlPresentation(item) {
    const info = getDownloadedInfo(item);
    const name = (item && item.title) || '未命名';
    if (!info) {
      return {
        state: 'none',
        cls: 'card-dl-btn',
        html: `${DL_ARROW_SVG}<span>下载</span>`,
        title: '直接下载这部短剧',
        aria: `下载《${name}》`,
      };
    }
    const multiNote = info.seasonCount > 1
      ? `，本地共 ${info.seasonCount} 季 ${info.totalShowEpisodes} 集`
      : '';
    if (info.status === 'complete') {
      return {
        state: 'complete',
        cls: 'card-dl-btn is-downloaded',
        html: `${DL_CHECK_SVG}<span>已下载</span>`,
        title: `已下载（第 ${info.season} 季 ${info.localEps} 集${multiNote}），点击可查看或下载其他季`,
        aria: `《${name}》已下载，点击管理下载`,
      };
    }
    return {
      state: 'partial',
      cls: 'card-dl-btn is-partial',
      html: `${DL_CHECK_SVG}<span>已下 ${info.localEps}/${info.totalEps}</span>`,
      title: `已下载 ${info.localEps}/${info.totalEps} 集（第 ${info.season} 季${multiNote}），点击可补全或下载其他季`,
      aria: `《${name}》已下载 ${info.localEps}/${info.totalEps} 集，点击管理下载`,
    };
  }

  function refreshDownloadedUI() {
    // 1) 更新当前浏览卡片上的「已下载 / 已下 X/Y」角标按钮
    view.querySelectorAll('.card').forEach((card) => {
      const sid = card.dataset.sid;
      if (!sid) return;
      const btn = card.querySelector('.card-dl-btn');
      if (!btn) return;
      const item = state.items.find((x) => String(x.series_id) === String(sid)) || {
        series_id: sid,
        title: card.querySelector('.title')?.textContent || '',
      };
      const pres = cardDlPresentation(item);
      card.dataset.dlState = pres.state;
      btn.className = pres.cls;
      btn.title = pres.title;
      btn.setAttribute('aria-label', pres.aria);
      btn.innerHTML = pres.html;
    });
    // 2) 若历史/收藏弹层开着，同步刷新列表
    if (typeof libModal !== 'undefined' && libModal && !libModal.hidden) {
      renderLib();
    }
    // 3) 若下载弹层开着，同步刷新各季已下载标签与本季提示
    if (typeof dlModal !== 'undefined' && dlModal && !dlModal.hidden) {
      if (!dlCtx.loadingSeasons && dlCtx.seasons.length >= 2) renderDlSeasons();
      if (!dlCtx.loadingEps && dlCtx.episodes.length) refreshDlSingleHint();
    }
    // 4) 若播放器开着，同步底部下载按钮状态
    if (typeof playerEl !== 'undefined' && playerEl && !playerEl.hidden) {
      syncDlBtn();
    }
  }

  // ---------- 渲染 ----------
  function cardTemplate(item) {
    const badge = (item.tags && item.tags[0])
      ? `<span class="badge">${esc(item.tags[0])}</span>` : '';
    const eps = item.episode_cnt ? `<span class="eps">${item.episode_cnt}集</span>` : '';
    const tags = (item.tags || []).slice(1, 3).join(' · ');
    // 看过就标出进度：点开会自动续播到这一集（见 resolveStart），
    // 提前告知，免得用户以为又是从头开始。
    const seen = seenBadge(item.series_id);
    const dlPres = item.series_id ? cardDlPresentation(item) : null;
    const dlBtn = dlPres
      ? `<button class="${dlPres.cls}" type="button" data-sid="${esc(item.series_id)}" title="${esc(dlPres.title)}" aria-label="${esc(dlPres.aria)}">${dlPres.html}</button>`
      : '';
    const dlStateAttr = dlPres ? ` data-dl-state="${dlPres.state}"` : '';
    return `<article class="card" data-sid="${esc(item.series_id)}" data-vid="${esc(item.vid || '')}"${dlStateAttr}>
      <div class="poster">${coverImgHtml(item.cover, item.title)}${badge}${dlBtn}${eps}${seen}</div>
      <h3 class="title">${esc(item.title || '未命名')}</h3>
      <div class="tags">${esc(tags || (item.abstract ? String(item.abstract).slice(0, 20) : ''))}</div>
    </article>`;
  }

  /** 卡片上的「看到第 N 集」角标；没看过或看到第 1 集则不标（从头播即默认行为） */
  function seenBadge(sid) {
    if (!sid) return '';
    const rec = LIB.read('history').find((x) => x.sid === String(sid));
    const ep = Number(rec && rec.ep) || 0;
    if (ep <= 1) return '';
    return `<span class="seen" title="点击继续播放第 ${ep} 集">看到第 ${ep} 集</span>`;
  }

  function bindCards() {
    view.querySelectorAll('.card').forEach((el) => {
      if (el.dataset.bound === '1') return;
      el.dataset.bound = '1';
      // 按下瞬间预取剧集列表:点开播放或下载弹层时 /episodes 已在预取缓存里,秒开
      el.addEventListener('pointerdown', () => {
        const sid = el.dataset.sid;
        if (!sid) return;
        Prefetch.json(`${API_BASE}/episodes?series_id=${encodeURIComponent(sid)}`
          + `${API_KEY ? `&api_key=${encodeURIComponent(API_KEY)}` : ''}`);
      }, { passive: true });
      const dlBtn = el.querySelector('.card-dl-btn');
      if (dlBtn) {
        dlBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          e.preventDefault();
          const sid = dlBtn.dataset.sid || el.dataset.sid;
          if (!sid) return;
          const item = state.items.find((x) => String(x.series_id) === String(sid));
          const title = (item && item.title) || el.querySelector('.title')?.textContent || '';
          openDlModalForItem({
            series_id: sid,
            title,
            cover: (item && item.cover) || '',
            episode_cnt: (item && item.episode_cnt) || 0,
            copyright: (item && item.copyright) || '',
          });
        });
      }
      el.addEventListener('click', () => {
        const title = el.querySelector('.title')?.textContent || '';
        const sid = el.dataset.sid;
        // 统一以 series_id 打开：搜索/最新榜单的卡片虽然带 vid，
        // 但那是「某一集」的 vid，直接播会没有剧集条，故一律走剧集列表。
        // 仅当上游没给 series_id 时才退化为单集播放。
        // /rank、/latest、/browse、/search 本就返回 copyright，
        // state.items 存的是完整对象，按 sid 反查即可，不必另发请求。
        const item = state.items.find((x) => String(x.series_id) === String(sid));
        if (sid) openSeries(sid, title, { copyright: item ? item.copyright : '' });
        else openPlayer({ vid: el.dataset.vid }, title);
      });
    });
  }

  // ---------- 页面状态 ----------
  const state = { tab: 'home', items: [] };

  // ---------- 分页加载 ----------
  // 每个 tab 的分页上下文：记录已加载的 id、下一页偏移、上游是否还有。
  // offset 语义各接口不同：rank 用上游 next_offset，latest/browse 用已加载条数，
  // search 用已加载条数（配合 seen 回传去重）。
  //
  // 触发方式为网格末尾的「加载更多」卡片（点击），不用滚动触底：
  // 哨兵 + IntersectionObserver 在实际使用中不触发（滚动容器识别不可靠），
  // 显式按钮更可控，也能让用户明确知道还有更多内容。
  const inf = {
    offset: 0,
    hasMore: true,
    loading: false,
    seen: [],         // 已展示的 series_id，续页时回传给上游去重
    ids: new Set(),   // 本地兜底去重
  };

  /** 重置分页上下文（切换 tab 或改变查询条件时调用）。 */
  function resetInf() {
    inf.offset = 0;
    inf.hasMore = true;
    inf.seen = [];
    inf.ids = new Set();
  }

  /** 累计已见 id 的逗号串，用于 /seen 参数。 */
  function seenParam() {
    // 上游 filter_ids 越长请求体越大，只回传最近一段即可覆盖翻页重叠区
    const tail = inf.seen.slice(-120);
    return tail.join(',');
  }

  /**
   * 首屏渲染后登记已展示的剧集，并把 offset 推到已加载条数。
   *
   * 这两步都必须做：
   *  - 不登记 ids，续页与首屏重叠的条目会被当成新内容重复追加；
   *  - 不推进 offset，首次点「加载更多」会带着 offset=0 再请求一次首屏，
   *    看起来像"点了没反应，只是把同样的卡片又贴了一遍"。
   * 首屏请求不带 offset，拿不到上游的 next_offset，只能按已加载条数推算。
   */
  function seedInf(items) {
    (items || []).forEach(it => {
      if (!it || !it.series_id) return;
      const sid = String(it.series_id);
      inf.ids.add(sid);
      inf.seen.push(sid);
    });
    // 用原始条数而非去重后条数：上游偶发重复时也能保证窗口严格前移
    inf.offset = (items || []).length;
  }

  /**
   * 更新网格末尾的「加载更多」卡片。
   *
   * 它是 grid 内的最后一个子元素，点击即加载下一页；
   * 加载中显示转圈提示，无更多内容时替换为「已经到底了」。
   */
  function renderMoreCard(mode) {
    const grid = $('grid') || $('browseResult');
    if (!grid) return;
    let el = document.getElementById('moreCard');
    if (!el) {
      el = document.createElement('article');
      el.id = 'moreCard';
      el.className = 'more-card';
      grid.appendChild(el);
    }
    if (mode === 'loading') {
      el.classList.remove('is-end');
      el.innerHTML = '<div class="poster"><div class="ph more-ph">'
        + '<span class="spinner" aria-hidden="true"></span></div></div>'
        + '<h3 class="title">加载中…</h3>'
        + '<div class="tags">正在获取更多内容</div>';
      el.onclick = null;
      el.style.cursor = 'default';
      return;
    }
    if (!inf.hasMore) {
      el.classList.add('is-end');
      el.innerHTML = '<div class="poster"><div class="ph more-ph">'
        + '<span class="more-end">—</span></div></div>'
        + '<h3 class="title">已经到底了</h3>'
        + '<div class="tags">没有更多内容</div>';
      el.onclick = null;
      el.style.cursor = 'default';
      return;
    }
    el.classList.remove('is-end');
    el.innerHTML = '<div class="poster"><div class="ph more-ph">'
      + '<span class="more-plus" aria-hidden="true">+</span></div></div>'
      + '<h3 class="title">加载更多</h3>'
      + '<div class="tags">点击查看后续内容</div>';
    el.onclick = loadMore;
    // 虚拟滚动:滚近「加载更多」自动翻页,点击保留为手动兜底
    Perf.sentinel(el, loadMore);
    el.style.cursor = 'pointer';
  }

  /** 点击「加载更多」后拉取下一页。 */
  async function loadMore() {
    if (inf.loading || !inf.hasMore) return;
    const fn = inf.fetchPage;
    if (typeof fn !== 'function') return;
    inf.loading = true;
    renderMoreCard('loading');
    try {
      await fn();
    } catch (e) {
      handleError(e);
      inf.hasMore = false;
    } finally {
      inf.loading = false;
      renderMoreCard();
    }
  }

  /**
   * 把新一页追加到现有 grid（不整体重绘，避免闪烁与滚动位置跳动）。
   * 「加载更多」卡片始终保持在最后：先摘除、追加卡片、再重新挂上。
   */
  function appendCards(items, gridSel) {
    const grid = $(gridSel || 'grid');
    if (!grid) return;
    const mc = document.getElementById('moreCard');
    if (mc) mc.remove();
    grid.insertAdjacentHTML('beforeend', items.map(cardTemplate).join(''));
    inf.seen.push(...items.map(it => String(it.series_id || '')).filter(Boolean));
    items.forEach(it => { if (it.series_id) inf.ids.add(String(it.series_id)); });
    state.items = state.items.concat(items);
    bindCards();
    if (mc) grid.appendChild(mc);
  }

  /**
   * 统一的分页拉取：调用接口、去重追加、更新状态。
   * build(off) 返回 { url, pick(j) -> items, offsetOf(j) } 。
   */
  async function fetchPageInto(gridSel, build) {
    const spec = build(inf.offset);
    const j = await api(spec.url);
    const items = (spec.pick(j) || []).filter(it => it && it.series_id
      && !inf.ids.has(String(it.series_id)));
    appendCards(items, gridSel);
    inf.hasMore = (j.has_more !== false) && items.length > 0;
    inf.offset = typeof spec.offsetOf === 'function'
      ? (spec.offsetOf(j) || inf.offset + items.length)
      : inf.offset + items.length;
    renderMoreCard();
  }

  /**
   * 首屏渲染后重置分页上下文并把 offset 推到已加载条数。
   *
   * 这两步必须一起做（详见 seedInf 注释），四处列表页（榜单 / 最新 / 筛选 /
   * 搜索）必须走同一处，各自实现容易漏掉其中一步。可以顺带挂上续页函数与
   * 「加载更多」卡片。
   *
   * @param {Array} items 首屏条目（用于登记 id 与推算 offset）
   * @param {Function} [fetcher] 该列表的续页函数
   */
  function resetPaging(items, fetcher) {
    resetInf();
    seedInf(items);
    if (typeof fetcher === 'function') {
      inf.fetchPage = fetcher;
      renderMoreCard();
    }
  }

  async function loadTab(tab, refresh = false) {
    state.tab = tab;
    state.items = [];
    if (refresh || !localDl.loaded) {
      loadLocalDownloads(Boolean(refresh));
    }
    document.querySelectorAll('.tab').forEach((b) => {
      b.classList.toggle('active', b.dataset.tab === tab);
    });
    view.innerHTML = '<div class="loading">加载中…</div>';
    setStatus('请求中…');
    try {
      if (tab === 'home') await loadRank('recommend', '推荐榜', false, refresh);
      else if (tab === 'rank') await renderRankPanel(refresh);
      else if (tab === 'latest') await loadLatest('short_play', true, refresh);
      else if (tab === 'browse') await renderBrowsePanel();
    } catch (e) {
      handleError(e);
    }
  }

  /** 榜单页可切换的三个榜单，取值需与后端 /rank 的 board 对应。 */
  const RANK_BOARDS = [['recommend', '推荐榜'], ['hot', '热播榜'], ['new', '新剧榜']];

  /** 体裁切换按钮（最新上架 / 筛选浏览共用），取值需与后端 /latest /browse 的 genre 对应。 */
  const GENRE_CHIPS = [['short_play', '短剧'], ['comic_series', '漫剧'], ['ai_series', 'AI短剧']];

  /** 榜单切换按钮。cur 为当前高亮项。 */
  function rankChipsHtml(cur) {
    return `<div class="chips" id="rankChips">${RANK_BOARDS.map(([b, n]) => `<button class="chip${b === cur ? ' on' : ''}" data-b="${b}">${n}</button>`).join('')}</div>`;
  }

  /**
   * 绑定榜单切换按钮。
   *
   * 每次切榜 loadRank 都会重绘整个 section-head，所以必须在这里重新绑定一次；
   * 漏了会导致第二次点击彻底失效（元素已被替换，监听器随之丢失）。
   */
  function bindRankChips() {
    const box = $('rankChips');
    if (!box) return;
    box.addEventListener('click', async (e) => {
      const chip = e.target.closest('.chip');
      if (!chip) return;
      const b = chip.dataset.b;
      if (!b) return;
      // 先就地高亮并把网格换成加载中，section-head 保持不动，
      // 按钮不会在等待响应期间消失
      box.querySelectorAll('.chip').forEach((c) => c.classList.toggle('on', c === chip));
      const grid = $('grid');
      if (grid) grid.innerHTML = '<div class="loading">加载中…</div>';
      setStatus('请求中…');
      try {
        await loadRank(b, chip.textContent, true);
      } catch (err) {
        handleError(err);
      }
    });
  }

  /**
   * 加载榜单。withChips 为真时一并渲染切换按钮 —— 榜单页需要，
   * 「推荐」tab 复用本函数但不显示按钮，故默认关闭。
   */
  async function loadRank(board, title, withChips, refresh = false) {
    const j = await api(`/rank?board=${encodeURIComponent(board)}&limit=30${refresh ? '&refresh=true' : ''}`);
    state.items = j.items || [];
    view.innerHTML = `<div class="section-head"><h2>${esc(withChips ? '榜单' : (title || j.name || '榜单'))}</h2>
      ${withChips ? rankChipsHtml(board) : ''}
      <span class="muted" id="rankCount">${state.items.length} 部</span></div>
      <div class="grid" id="grid">${state.items.map(cardTemplate).join('')}</div>`;
    if (withChips) bindRankChips();
    bindCards();
    setStatus(`${title || '榜单'} · ${state.items.length} 部`, 'ok');
    // 首屏请求不带 offset，拿不到 has_more：统一按「还有更多」处理，
    // 点一次加载后服务端才会给出真实的 has_more
    resetPaging(state.items, () => fetchRankMore(board, title));
  }

  /** 榜单续页：走 offset 分页路径，直接取上游下一段。 */
  async function fetchRankMore(board, title) {
    await fetchPageInto('grid', () => ({
      url: `/rank?board=${encodeURIComponent(board)}&limit=30&offset=${inf.offset}`,
      pick: (j) => j.items,
      offsetOf: (j) => j.next_offset,
    }));
    const c = document.getElementById('rankCount');
    if (c) c.textContent = `${state.items.length} 部`;
    setStatus(`${title || '榜单'} · ${state.items.length} 部`, 'ok');
  }

  async function renderRankPanel(refresh = false) {
    // 初始选热播榜（而非推荐榜）：推荐 tab 用的就是 recommend，
    // 若这里也用 recommend，两个 tab 首屏会渲染出完全相同的内容。
    // 后端 /rank 按 board 取不同上游榜单（sub_selected_items 不同），
    // 缓存 key 也按 board 区分，因此换默认项即可让两个 tab 内容区分开。
    await loadRank('hot', '热播榜', true, refresh);
  }

  async function loadLatest(genre, onlyToday, refresh = false) {
    const j = await api(`/latest?genre=${genre}&only_today=${onlyToday}&limit=60${refresh ? '&refresh=true' : ''}`);
    state.items = j.items || [];
    view.innerHTML = `<div class="section-head">
        <h2>最新上架</h2>
        <div class="chips" id="genreChips">
          ${GENRE_CHIPS.map(([g, n]) => `<button class="chip${g === genre ? ' on' : ''}" data-g="${g}">${n}</button>`).join('')}
          <button class="chip${onlyToday ? ' on' : ''}" id="todayChip">仅今日</button>
        </div>
        <span class="muted" id="latestCount">${state.items.length} 部</span>
      </div>
      <div class="grid" id="grid">${state.items.map(cardTemplate).join('')}</div>`;
    $('genreChips').addEventListener('click', async (e) => {
      const chip = e.target.closest('.chip');
      const g = chip && chip.dataset.g;
      if (g) { view.innerHTML = '<div class="loading">加载中…</div>'; await loadLatest(g, onlyToday); return; }
      if (e.target.id === 'todayChip') {
        view.innerHTML = '<div class="loading">加载中…</div>';
        await loadLatest(genre, !onlyToday);
      }
    });
    bindCards();
    setStatus(`${j.name || ''} ${j.mode || ''} · ${state.items.length} 部`, 'ok');
    resetPaging(state.items, () => fetchLatestMore(genre, onlyToday));
  }

  /** 最新上架续页：把已看过的 id 一起回传，上游据此去重。 */
  async function fetchLatestMore(genre, onlyToday) {
    await fetchPageInto('grid', () => ({
      url: `/latest?genre=${genre}&only_today=${onlyToday}&limit=60&offset=${inf.offset}&seen=${encodeURIComponent(seenParam())}`,
      pick: (j) => j.items,
      offsetOf: (j) => j.next_offset,
    }));
    const c = document.getElementById('latestCount');
    if (c) c.textContent = `${state.items.length} 部`;
  }

  async function renderBrowsePanel() {
    view.innerHTML = `<div class="section-head"><h2>筛选浏览</h2></div>
      <div class="chips" id="browseGenres">
        ${GENRE_CHIPS.map(([g, n], i) => `<button class="chip${i === 0 ? ' on' : ''}" data-g="${g}">${n}</button>`).join('')}
      </div>
      <div id="filterBox" class="chips" style="margin:12px 0"></div>
      <div class="section-head">
        <h2 id="browseTitle">加载中…</h2>
        <button class="btn" id="browseGo">应用筛选</button>
      </div>
      <div id="browseResult" class="grid"></div>`;

    const sel = { genre: 'short_play', theme: new Set(), days: new Set(), sort: 'online_time' };
    let filterRows = [];
    // 竞态保护：连续切换类型/条件会并发多次请求，只认最后一次的结果，
    // 否则先发的慢响应可能覆盖后发的快响应，标题与结果对不上。
    let browseSeq = 0;
    // 已应用条件的快照（归一化后的字符串，与 selKey() 同格式）。
    // 页面打开即自动加载，故初始即视为"已应用"；
    // 与之不同的条件才提示用户需要点「应用筛选」。
    let applied = 'short_play|||online_time';

    /** 把当前筛选条件序列化成可比较的字符串。 */
    function selKey() {
      return `${sel.genre}|${[...sel.theme].sort().join(',')}|${[...sel.days].sort().join(',')}|${sel.sort}`;
    }

    // 标记「有条件尚未应用」，让用户知道结果区还停留在旧条件上
    function markDirty() {
      const b = $('browseGo');
      if (!b) return;
      const dirty = selKey() !== applied;
      b.classList.toggle('primary', dirty);
      b.title = dirty ? '条件已变更，点此重新查询' : '按当前条件重新查询';
    }

    /** 把当前筛选条件回显到标题上。 */
    function updateBrowseTitle() {
      const t = $('browseTitle');
      if (!t) return;
      const gname = (GENRE_CHIPS.find((x) => x[0] === sel.genre) || [, sel.genre])[1];
      const sname = sel.sort === 'hot_score' ? '最热' : '最新';
      const extra = [];
      if (sel.theme.size) extra.push(`${sel.theme.size} 个主题`);
      if (sel.days.size) extra.push(`${[...sel.days][0]} 天内`);
      t.textContent = `${gname} · ${sname}${extra.length ? ` · ${extra.join(' · ')}` : ''}${selKey() === applied ? '' : ' · 未应用'}`;
    }

    async function loadFilters(genre) {
      sel.genre = genre;
      filterRows = [];
      $('filterBox').innerHTML = '<span class="muted">筛选加载中…</span>';
      try {
        const j = await api(`/filters?genre=${genre}`);
        filterRows = j.rows || [];
      } catch { /* 无筛选则仅按默认浏览 */ }
      renderFilterChips();
    }

    function renderFilterChips() {
      const parts = [];
      for (const row of filterRows) {
        if (row.type === 'theme') {
          parts.push(`<div class="chips" data-row="theme">
            ${row.items.slice(0, 14).map((it) => `<button class="chip" data-row="theme" data-v="${esc(it.name)}">${esc(it.name)}</button>`).join('')}
          </div>`);
        }
      }
      parts.push(`<div class="chips">
        ${[7, 14, 30, 90].map((d) => `<button class="chip" data-row="days" data-v="${d}">${d}天内</button>`).join('')}
      </div>`);
      parts.push(`<div class="chips">
        ${[['online_time', '最新'], ['hot_score', '最热']].map(([v, n]) =>
          `<button class="chip${v === 'online_time' ? ' on' : ''}" data-row="sort" data-v="${v}">${n}</button>`).join('')}
      </div>`);
      $('filterBox').innerHTML = parts.join('');
    }

    // 勾选筛选条件只改状态、不立即请求：主题可多选 14 项，逐个勾就逐个请求太浪费。
    // 改为标记「未应用」+ 高亮按钮，由用户点「应用筛选」统一提交一次。
    // 请求成功后 doBrowse 会刷新 applied 快照，高亮随之熄灭。
    function onFilterChange() {
      markDirty();
      updateBrowseTitle();
    }

    $('filterBox').addEventListener('click', (e) => {
      const chip = e.target.closest('.chip');
      if (!chip) return;
      const row = chip.dataset.row;
      if (row === 'sort') {
        $('filterBox').querySelectorAll('[data-row="sort"]').forEach((c) => c.classList.toggle('on', c === chip));
        sel.sort = chip.dataset.v;
        return onFilterChange();
      }
      if (row === 'days') {
        const on = chip.classList.toggle('on');
        on ? sel.days.add(chip.dataset.v) : sel.days.delete(chip.dataset.v);
        return onFilterChange();
      }
      if (row === 'theme') {
        const on = chip.classList.toggle('on');
        on ? sel.theme.add(chip.dataset.v) : sel.theme.delete(chip.dataset.v);
        return onFilterChange();
      }
    });

    $('browseGo').addEventListener('click', doBrowse);
    $('browseGenres').addEventListener('click', async (e) => {
      const g = e.target.dataset.g;
      if (!g) return;
      $('browseGenres').querySelectorAll('.chip').forEach((c) => c.classList.toggle('on', c === e.target));
      sel.theme.clear(); sel.days.clear();
      // 换类型后先取回该类型的筛选项，再按默认条件直接出结果；
      // sort 沿用用户已选，主题/天数已清空，故这里同样无需再点「应用筛选」
      await loadFilters(g);
      doBrowse();
    });

    async function doBrowse() {
      const box = $('browseResult');
      const my = ++browseSeq;
      box.innerHTML = '<div class="loading">加载中…</div>';
      setStatus('浏览请求中…');
      const buildQuery = (off) => {
        const p = new URLSearchParams({ genre: sel.genre, sort: sel.sort, limit: '60' });
        if (sel.theme.size) p.set('theme', [...sel.theme].join(','));
        if (sel.days.size) p.set('days', [...sel.days][0]);
        if (off > 0) {
          p.set('offset', String(off));
          p.set('seen', seenParam());
        }
        return p.toString();
      };
      try {
        const j = await api(`/browse?${buildQuery(0)}`);
        if (my !== browseSeq) return;   // 已有更新的请求在飞，丢弃本次结果
        state.items = j.items || [];
        // 快照当前条件：本次结果即这些条件的产出，之后不再算"未应用"
        applied = selKey();
        markDirty();
        updateBrowseTitle();
        if (!state.items.length) {
          box.innerHTML = '<div class="empty">无结果</div>';
          setStatus('浏览 · 0 部', 'ok');
          return;
        }
        box.innerHTML = state.items.map(cardTemplate).join('');
        bindCards();
        setStatus(`浏览 · ${state.items.length} 部`, 'ok');
        // resetInf 已把 hasMore 置 true（首屏未带 offset，按还有更多处理）
        resetPaging(state.items, () => fetchBrowseMore(buildQuery));
      } catch (e) { if (my === browseSeq) { box.innerHTML = ''; handleError(e); } }
    }

    /** 筛选浏览续页：带 offset 与已看 id。 */
    async function fetchBrowseMore(buildQuery) {
      await fetchPageInto('browseResult', () => ({
        url: `/browse?${buildQuery(inf.offset)}`,
        pick: (j) => j.items,
        offsetOf: (j) => j.next_offset,
      }));
      setStatus(`浏览 · ${state.items.length} 部`, 'ok');
    }

    // 默认已选中「短剧」且排序为「最新」，打开页面就按该条件出结果，
    // 不用再点「浏览」；筛选项与数据一起加载完成。
    await loadFilters('short_play');
    await doBrowse();
  }

  // ---------- 播放器 ----------
  const playerEl = $('player');
  const videoEl = (window.createNativeVideoAdapter && window.createNativeVideoAdapter($('video'))) || $('video');

  // 加载/缓冲层：换源→「加载中」,缓冲→「缓冲中」,出画→隐藏。
  // 目的是盖掉 WebView 对无帧视频渲染的默认灰色大播放三角占位图。
  const pLoadingEl = $('pLoading');
  const setLoading = (txt) => {
    if (!pLoadingEl) return;
    pLoadingEl.hidden = false;
    const t = pLoadingEl.querySelector('.ltxt');
    if (t) t.textContent = txt || '加载中…';
  };
  // 出画判定以 timeupdate 为主（播放中每秒必触发，WebView 上比 playing/canplay 可靠），
  // 另加 500ms 轮询兜底：只要视频在播且 readyState 足够就收起加载层。
  videoEl.addEventListener('timeupdate', () => { if (pLoadingEl) pLoadingEl.hidden = true; });
  videoEl.addEventListener('playing', () => { if (pLoadingEl) pLoadingEl.hidden = true; });
  videoEl.addEventListener('canplay', () => { if (pLoadingEl) pLoadingEl.hidden = true; });
  videoEl.addEventListener('waiting', () => setLoading('缓冲中…'));
  videoEl.addEventListener('error', () => { if (pLoadingEl) pLoadingEl.hidden = true; });
  setInterval(() => {
    if (!pLoadingEl || pLoadingEl.hidden) return;
    if (!videoEl.paused && !videoEl.ended && videoEl.readyState >= 2) pLoadingEl.hidden = true;
  }, 500);

  // 自动连播切集期间抑制原生控制层（控制台 + 中央播放/暂停键）自动弹出；
  // 在 play() 里随每次播放入参重置。
  let autoNextChromeSuppress = false;

  // 当前播放上下文：剧集列表 + 正在播的下标，供自动连播使用
  const ctx = {
    seriesId: '', title: '', episodes: [], index: -1,
    cover: '', total: 0, // cover/total 供历史与收藏列表展示
    copyright: '', // 制作方：来自列表数据，随播放写入历史/收藏以便续播复用
    autoNext: localStorage.getItem('hg_autonext') !== '0',
  };

  function markEp(i) {
    ctx.index = i;
    $('pEpGrid').querySelectorAll('.epx').forEach((b) => {
      b.classList.toggle('on', Number(b.dataset.pos) === i);
    });
  }

  // 原生双槽预加载：提前把下一集装入待命槽并解出首帧；去重，避免重复 loadfile。
  let preloadNextVid = '';
  function preloadNextEpisode() {
    const nxt = ctx.episodes[ctx.index + 1];
    if (!nxt || !nxt.vid || !videoEl.native || typeof videoEl.preload !== 'function') return;
    if (preloadNextVid === nxt.vid) return;
    preloadNextVid = nxt.vid;
    videoEl.preload(`${API_BASE}/stream?vid=${encodeURIComponent(nxt.vid)}&api_key=${encodeURIComponent(API_KEY)}`);
  }
  // 剩余 5 秒开始把下一集预加载到原生待命槽，就绪后切集无缝。
  videoEl.addEventListener('timeupdate', () => {
    if (!videoEl.native) return;
    const dur = videoEl.duration, cur = videoEl.currentTime;
    if (dur > 0 && dur - cur <= 5 && dur - cur > 0.05) preloadNextEpisode();
  });

  /** 预热下一集：后台解密落盘，播完切集即可秒开。失败静默，不影响当前播放。 */
  function prewarmNext() {
    const nxt = ctx.episodes[ctx.index + 1];
    if (!nxt || !nxt.vid) return;
    fetch(`${API_BASE}/prewarm?vid=${encodeURIComponent(nxt.vid)}${videoEl.native ? '&native=1' : ''}`
      + `${API_KEY ? `&api_key=${encodeURIComponent(API_KEY)}` : ''}`)
      .catch(() => { /* 预热失败无所谓，播放时照常下载 */ });
    // 客户端预加载:首段 128KB 先行,CDN/服务端缓存热好,切集更快出画
    Prefetch.videoRange(`${API_BASE}/stream?vid=${encodeURIComponent(nxt.vid)}`
      + `${API_KEY ? `&api_key=${encodeURIComponent(API_KEY)}` : ''}`);
  }

  /**
   * 更新集数按钮的文字。
   * index 为 -1 表示「集数已知但尚未选中任何一集」（openSeries 刚拿到列表、
   * playAt 还没跑完的窗口期）。此时若照常算 index+1 会显示成「第 0 集」，
   * 属于明显的错误文案，改为显示总集数。
   * 简介与制作方不在这里承载：分别由「简介」「制作方」按钮的悬浮气泡负责，
   * 标题行高度恒定（常驻文案会在 playAt 二次刷新时抖动）。
   */
  function updatePMeta() {
    const total = ctx.episodes.length;
    const btn = $('pEpBtn');
    if (!total) { btn.hidden = true; return; }
    btn.hidden = false;
    const label = ctx.index < 0
      ? `共 ${total} 集`
      : `第 ${ctx.episodes[ctx.index].index || ctx.index + 1} 集`;
    $('pEpLabel').textContent = label;
    // 集数过多时（如 100+ 集）进度信息放进 title，避免按钮文字过长挤掉连播开关
    btn.title = total > 1 ? `${label}（共 ${total} 集，点击选择）` : label;
    const cnt = $('pEpCount');
    if (cnt) cnt.textContent = `共 ${total} 集，选择要播放的一集`;
  }

  /**
   * 设置作品简介。text 为空时隐藏「简介」按钮（不占位，标题行不抖动）。
   */
  function setAbstract(text) {
    const btn = $('pInfoBtn');
    const pop = $('pInfoPop');
    const t = String(text || '').trim();
    if (!t) { btn.hidden = true; pop.hidden = true; return; }
    // 气泡里按纯文本渲染，避免简介中的尖括号破坏 DOM
    pop.textContent = t;
    btn.hidden = false;
  }

  /** 打开/关闭简介气泡。open=true 显示，false 隐藏。 */
  function toggleInfo(open) {
    $('pInfoPop').hidden = !open;
  }

  /**
   * 设置制作方信息。text 为空时隐藏「制作方」按钮（不占位，标题行不抖动）。
   * 数据来自 /episodes 的 meta.copyright（上游列表接口的 Copyright 字段）。
   */
  function setCopyright(text) {
    const btn = $('pMakerBtn');
    const pop = $('pMakerPop');
    const t = String(text || '').trim();
    if (!t) { btn.hidden = true; pop.hidden = true; return; }
    // 与简介一致按纯文本渲染，避免公司名里的尖括号破坏 DOM
    pop.textContent = t;
    btn.hidden = false;
  }

  /** 打开/关闭制作方气泡。open=true 显示，false 隐藏。 */
  function toggleMaker(open) {
    $('pMakerPop').hidden = !open;
  }

  /** 关闭选集卡片（由下方交互块赋值实现，这里先声明以便各处直接调用）。 */
  let closeEpCard = () => {};

  /**
   * 手机端布局判定：与 styles.css 末尾的
   * `@media (max-width:640px), (max-height:480px)` 保持一致。
   * 该布局下选集/下载/其他季卡片是「底部抽屉」，坐标由 CSS 接管，
   * 因此 placeAnchored 不再写内联 left/top（内联样式会盖掉 CSS 规则）。
   */
  const mobileMq = window.matchMedia('(max-width: 640px), (max-height: 480px)');

  /**
   * 把贴附卡片定位到锚点按钮旁边。
   *
   * 四张卡片（简介/制作方气泡、选集、下载范围、其他季）共用同一份
   * 「水平夹紧 + 上下翻转」逻辑，避免任何一处调整都要改四遍。
   * 统一到这里：水平左缘对齐锚点并在视口内夹紧；垂直优先 prefer='down'
   * 或 'up'，放不下就翻到另一侧，两侧都放不下则贴边。
   *
   * @param {HTMLElement} el     要定位的卡片（position: fixed）
   * @param {HTMLElement} anchor 锚点按钮
   * @param {object} [opts]
   * @param {number} [opts.gap]  与锚点的间距，默认 8
   * @param {'down'|'up'} [opts.prefer] 优先展开方向，默认 'down'
   * @param {boolean} [opts.bottomSheet] 手机端为 true 时该卡片是底部抽屉，
   *   不做坐标计算（位置由 CSS 决定），仅清掉上一轮留下的内联 left/top
   */
  function placeAnchored(el, anchor, opts = {}) {
    if (el.hidden) return;
    if (opts.bottomSheet && mobileMq.matches) {
      el.style.left = '';
      el.style.top = '';
      return;
    }
    const gap = opts.gap === undefined ? 8 : opts.gap;
    const prefer = opts.prefer || 'down';
    const b = anchor.getBoundingClientRect();
    const w = el.offsetWidth;
    const h = el.offsetHeight;

    // 水平：左缘对齐锚点，右侧超出视口则左移，最后兜住左边界
    let left = b.left;
    if (left + w > window.innerWidth - 8) left = window.innerWidth - w - 8;
    if (left < 8) left = 8;

    // 垂直：按偏好方向放置，放不下就翻到另一侧
    let top = prefer === 'up' ? b.top - h - gap : b.bottom + gap;
    if (top < 8 || top + h > window.innerHeight - 8) {
      top = prefer === 'up' ? b.bottom + gap : b.top - h - gap;
    }
    if (top < 8) top = 8;

    el.style.left = `${Math.round(left)}px`;
    el.style.top = `${Math.round(top)}px`;
  }

  /**
   * 打开一部剧的播放器。
   * @param {string} seriesId
   * @param {string} title 卡片上的剧名（接口失败时兜底用）
   * @param {object} opts
   *   - startAt 起始集序号（0 起）。历史/收藏「继续播放」传它。
   *     它在 resolveStart 里优先级最高，会盖掉「接着上次播」的推断，
   *     因此从历史/收藏恢复时不需要额外的开关参数。
   *   - copyright 制作方，来自列表数据（/rank、/latest、/browse、/search
   *     都返回该字段），详情接口通常没有；缺省时回落 meta.copyright。
   */
  async function openSeries(seriesId, title, opts = {}) {
    setStatus('获取剧集…');
    try {
      const j = await api(`/episodes?series_id=${encodeURIComponent(seriesId)}`);
      const meta = j.meta || {};
      const eps = j.episodes || [];
      if (!eps.length) { toast('该剧暂无剧集'); return; }
      // 重建上下文：换剧时清掉上一部的连播状态
      ctx.seriesId = String(seriesId);
      ctx.title = meta.title || title || '播放';
      ctx.episodes = eps;
      ctx.index = -1;
      // 封面与总集数：供历史/收藏列表展示（不存 vid，避免上游变动后失效）
      ctx.cover = meta.cover || (findCardCover(seriesId) || '');
      ctx.total = eps.length;
      clientEvt('open_series', { sid: String(seriesId).slice(-8), title: String(ctx.title).slice(0, 40), eps: eps.length });
      $('pTitle').textContent = ctx.title;
      buildEpGrid(eps);
      closeEpCard();
      closeDlModal();
      closeSeasonCard(); // 换剧：关掉上一部残留的其他季卡片（函数声明已提升，可在此直接调用）
      playerEl.hidden = false;
      // 简介与制作方交给悬浮气泡；集数按钮只显示当前集数（每集刷新，不再消失）
      setAbstract(meta.abstract || '');
      // 制作方来自列表数据（opts.copyright），详情页通常没有该字段，仅作回落。
      // 少数入口（分享解析、其他季、旧历史记录）拿不到列表数据，
      // 再用本机播放历史里同剧的记录兜底 —— 全程零额外请求。
      const rec = LIB.read('history').find((x) => x.sid === String(seriesId));
      ctx.copyright = String(opts.copyright || meta.copyright
        || (rec && rec.copyright) || '').trim();
      setCopyright(ctx.copyright);
      syncFavBtn();
      syncRelBtn();
      syncDlBtn();
      updatePMeta();
      const start = resolveStart(eps, opts);
      playAt(start);
    } catch (e) { handleError(e); }
  }

  /**
   * 决定打开某剧时从哪一集开始播。
   *
   * 优先级：
   *   1) 调用方显式指定（历史/收藏的「继续播放」传 opts.startAt）；
   *   2) 该剧在历史里且记录了集数 → 接着上次看到的地方播（从推荐/搜索点开时的预期行为）；
   *   3) 都没有 → 第 1 集。
   *
   * 集号是上游给的真实集号（可能不从 1 开始），这里按「集号」而非下标换算：
   * 优先在剧集列表里找 index 等于记录集号的那一集，找不到再退回「集号-1」。
   * 记录集号超出当前总集数（剧下架/集数缩减）时回落到第 1 集。
   */
  function resolveStart(eps, opts) {
    const n = eps.length;
    const inRange = (i) => Number.isInteger(i) && i >= 0 && i < n;
    // 1) 显式指定
    if (inRange(opts.startAt)) return opts.startAt;
    // 2) 接着历史里记录的集数
    const rec = LIB.read('history').find((x) => x.sid === ctx.seriesId);
    const ep = Number(rec && rec.ep) || 0;
    if (ep > 0) {
      // 上游集号未必从 1 开始，先按 index 精确匹配
      const byIndex = eps.findIndex((e) => Number(e.index) === ep);
      if (byIndex >= 0) return byIndex;
      if (inRange(ep - 1)) return ep - 1;
    }
    // 3) 兜底
    return 0;
  }

  /** 从首页卡片里取封面（历史/收藏需要封面时复用已渲染的 DOM） */
  function findCardCover(sid) {
    const el = view.querySelector(`.card[data-sid="${CSS.escape(String(sid))}"] .poster img`);
    return el ? el.getAttribute('src') : '';
  }

  /**
   * 构建选集卡片里的网格：一行五个集数按钮。
   * 集数很多时（100+）由 CSS 控制卡片内滚动，不撑破播放器弹层。
   */
  function buildEpGrid(eps) {
    // 虚拟滚动分片:每次只渲染 CHUNK 个集数按钮,滚到片尾哨兵再补下一片;
    // 100+ 集的剧不再一次性铺满 DOM。补片时同步当前集选中态。
    const CHUNK = 120;
    const grid = $('pEpGrid');
    grid.innerHTML = '';
    let rendered = 0;
    const sentinel = document.createElement('div');
    sentinel.className = 'ep-sentinel';
    const bindEpBtn = (b) => {
      b.addEventListener('click', () => {
        const pos = Number(b.dataset.pos);
        closeEpCard();
        playAt(pos);
      });
    };
    const appendChunk = () => {
      const slice = eps.slice(rendered, rendered + CHUNK);
      if (!slice.length) { sentinel.remove(); return; }
      const tpl = document.createElement('template');
      tpl.innerHTML = slice.map((e, k) => {
        const i = rendered + k;
        return `<button class="epx${i === ctx.index ? ' on' : ''}" data-pos="${i}" data-vid="${esc(e.vid)}"
         title="${esc(e.title || `第${e.index}集`)}">${e.index || i + 1}</button>`;
      }).join('');
      tpl.content.querySelectorAll('.epx').forEach(bindEpBtn);
      grid.insertBefore(tpl.content, sentinel);
      rendered += slice.length;
      if (rendered < eps.length) Perf.sentinel(sentinel, appendChunk);
      else sentinel.remove();
    };
    grid.appendChild(sentinel);
    appendChunk();
  }

  function openPlayer({ vid }, title) {
    clientEvt('open_player', { vid: String(vid || '').slice(-8), title: String(title || '').slice(0, 40) });
    ctx.seriesId = ''; ctx.title = title || '播放';
    ctx.episodes = []; ctx.index = -1;
    ctx.cover = ''; ctx.total = 0; ctx.copyright = '';
    $('pTitle').textContent = ctx.title;
    setAbstract(''); // 单集播放无简介，按钮隐藏
    setCopyright(''); // 单集播放无剧集信息，制作方按钮也隐藏
    $('pEpGrid').innerHTML = '';
    closeEpCard();
    closeDlModal();
    syncFavBtn(); // 单集无 series_id → 收藏按钮隐藏
    syncRelBtn(); // 单集也带剧名，有就能搜关联
    syncDlBtn(); // 单集无 series_id → 下载按钮隐藏
    updatePMeta(); // 无剧集 → 集数按钮自动隐藏
    playerEl.hidden = false;
    play(vid);
  }

  /**
   * 播放剧集中的第 pos 集。
   * 统一入口：手动点集按钮与自动连播都走这里，保证索引状态一致。
   */
  async function playAt(pos, opts) {
    const e = ctx.episodes[pos];
    if (!e || !e.vid) { toast('该集暂不可播放'); return; }
    markEp(pos);
    // 播放过的剧集自动进历史。放在 play() 之前：即使后续解码失败、
    // 用户立刻关掉，也算「播过」；集数取 e.index（上游真实集号），
    // 回落到 pos+1，保证历史里能对上「继续播放」的集。
    recordHistory(pos, e);
    // 不传集名：状态栏不再显示集数，集数由左侧集数按钮承载
    await play(e.vid, opts);
    updatePMeta();
    prewarmNext();
  }

  /** 把当前播放位置写进历史 */
  function recordHistory(pos, epObj) {
    if (!ctx.seriesId) return;
    const ep = (epObj && (epObj.index || pos + 1)) || pos + 1;
    LIB.touchHistory({
      sid: ctx.seriesId,
      title: ctx.title,
      cover: ctx.cover,
      ep,
      total: ctx.total,
      copyright: ctx.copyright,
    });
    // 已收藏的剧同步更新收藏条目里的集数，避免收藏列表的进度长期停在收藏那一刻
    LIB.syncFavEp(ctx.seriesId, ep);
  }

  // ---------- 播放不出来：统一成「当前剧集不支持浏览器播放」 ----------
  /*
   * 两种原因合并成同一套提示，结论都是「这集在浏览器里放不了」：
   *   1) 上游只给 ByteVC2（字节私有的 VVC 变体），浏览器没有任何解码器；
   *   2) 片源是 HEVC(H.265)，当前浏览器/系统没有解码能力（黑屏，进度条照走）。
   * 差别只在「原因」和「下载后用什么播」，所以共用同一块覆盖层；
   * 两种情况都不会自愈，重试也没意义，因此不再弹 toast，也不显示重试按钮。
   */
  const UNSUPPORTED_TEXT = {
    bvc2: '上游这一集只提供 ByteVC2（字节私有的 VVC 变体）片源，'
      + '浏览器没有对应的解码器，无法在线播放。',
    hevc: '这一集是 HEVC(H.265) 片源，当前浏览器/系统没有 HEVC 解码能力'
      + '（Firefox 尚未支持；Windows 上的 Chrome 需要系统解码组件）。',
  };
  /** 有剧集上下文：下载本集 = 往服务端排一个只含这一集的任务（与「下载」按钮同一套任务表）。 */
  const UNSUPPORTED_ACTION = '可以点「下载本集」把它排进服务端下载任务，'
    + '完成后在 download/<剧名>/ 目录里，再用支持该编码的播放器观看。';
  /** 单集播放（无 series_id）：任务按剧建，没有剧就没有任务可排。 */
  const UNSUPPORTED_ACTION_NO_SERIES = '当前是单集播放（拿不到剧集信息），'
    + '无法排下载任务；从剧集列表进入播放器即可下载这一集。';

  // 刻意不再给「已保存到 <路径>」+ 播放器建议的完成文案：
  // 覆盖层只负责解释「为什么播不了」和「怎么下」，落盘位置与播放建议
  // 分别由顶栏「⤓」进度卡片和 README 承载；且任务可能并入同剧批量任务，
  // 那时并没有一条属于「本集」的路径可报，硬拼出来只会出现半截空文案。

  let unsupportedEp = 0;         // 被判定分集的集号，供「下载本集」用；0 = 排不了任务
  let unsupportedCause = '';     // 'bvc2' | 'hevc'
  let unsupportedTaskId = '';    // 「下载本集」排的任务 id，用于把进度回显到覆盖层
  let unsupportedTaskReused = false; // 该任务是否「并入」了同剧已在跑的任务（只影响文案）
  let currentVid = '';         // 当前正在播的分集，供失败诊断定位
  let codecChecked = false;    // 同一集只判定一次
  let failureShown = false;    // 同一集只提示一次
  let diagnosing = false;      // 诊断中：<video> 连续抛 error 时不重复问服务端

  /** 当前播放分集的真实集号；单集播放或剧集列表未就绪时返回 0（排不了任务）。 */
  function downloadEp() {
    if (!ctx.seriesId || ctx.index < 0) return 0;
    const e = ctx.episodes[ctx.index];
    if (!e) return 0;
    return Number(e.index) || (ctx.index + 1);
  }

  /**
   * 盖上「不支持」覆盖层。
   * @param {'bvc2'|'hevc'} cause 原因：上游只有 BVC2 / 本地解不了 HEVC
   */
  function showUnsupported(cause) {
    const c = cause === 'bvc2' ? 'bvc2' : 'hevc';
    const ep = downloadEp();
    // 同一集、同一原因再次触发（<video> 连续抛 error 时很常见）：覆盖层已开着就原样保留，
    // 否则会把「下载中 / 已下载」的回显重置回初始态，用户以为任务没了。
    if (!$('pUnsupported').hidden && c === unsupportedCause && ep === unsupportedEp) return;
    unsupportedCause = c;
    unsupportedEp = ep;
    unsupportedTaskId = '';
    unsupportedTaskReused = false;
    $('pUnsupportedDesc').textContent = UNSUPPORTED_TEXT[unsupportedCause]
      + (unsupportedEp ? UNSUPPORTED_ACTION : UNSUPPORTED_ACTION_NO_SERIES);
    $('pDlHint').hidden = true;
    $('pDlHint').textContent = '';
    $('pDlOneBtn').hidden = !unsupportedEp;   // 没有剧集上下文就没有下载入口
    $('pDlOneBtn').disabled = false;
    $('pDlOneBtn').textContent = '下载本集';
    $('pUnsupported').hidden = false;
    // 状态栏与覆盖层标题说同一句话，避免两处口径不一致
    $('pStatus').textContent = '当前剧集不支持浏览器播放';
    $('pStatus').classList.add('err');
    $('pRetryBtn').hidden = true;   // 编码不支持不是临时故障，重试无意义
    try { videoEl.pause(); } catch { /* 忽略 */ }
  }

  function hideUnsupported() {
    unsupportedEp = 0;
    unsupportedCause = '';
    unsupportedTaskId = '';
    unsupportedTaskReused = false;
    $('pUnsupported').hidden = true;
  }

  /** 真正的播放故障（取流失败、网络中断等）：状态栏 + 重试按钮，不弹 toast。 */
  function showPlaybackError() {
    if (failureShown) return;
    clientEvt('error_layer', { vid: String(currentVid || '').slice(-8), native: !!(videoEl && videoEl.native) });
    failureShown = true;
    $('pStatus').textContent = '播放失败，可点重试';
    $('pStatus').classList.add('err');
    $('pRetryBtn').hidden = false;
  }

  $('pDlDismissBtn').addEventListener('click', () => {
    hideUnsupported();
    $('pStatus').textContent = '';
    $('pStatus').classList.remove('err');
  });

  /**
   * 把任务进度写回「不支持」覆盖层。
   * 与顶栏「⤓」看的是同一个任务（dlTasks 里的同一条），这里只做展示，不再另发请求。
   * @param {object} t dlTasks 里的任务对象
   * @param {'started'|'reused'} [phase] 首次提交的来源：新建任务 / 并入了已有任务
   *   （省略时沿用上次记下的来源，轮询期间文案不会从「并入」跳回「已创建」）
   */
  function renderUnsupportedTask(t, phase) {
    if (!t || !unsupportedTaskId || t.id !== unsupportedTaskId) return;
    if ($('pUnsupported').hidden) return;
    const btn = $('pDlOneBtn');
    const hint = $('pDlHint');
    const ep = unsupportedEp;
    const reused = phase === undefined ? unsupportedTaskReused : phase === 'reused';
    hint.hidden = false;
    if (t.status === 'running') {
      const head = reused
        ? '该剧已有下载任务在进行中（' + t.done + '/' + t.total + ' 集），第 ' + ep + ' 集已并入它；'
        : '已创建下载任务（第 ' + ep + ' 集），服务端正在下载解密；';
      hint.textContent = head + '进度见主页右上角『⤓』，关掉页面也不影响任务。';
      btn.disabled = true;
      btn.textContent = '下载中…';
      return;
    }
    if (t.status === 'gone') {
      hint.textContent = '下载任务已失效（服务端可能重启过），可重试。';
      btn.disabled = false;
      btn.textContent = '重试下载';
      return;
    }
    const bad = (t.failed || []).find((f) => Number(f.index) === ep);
    if (bad) {
      hint.textContent = '第 ' + ep + ' 集下载失败：' + (bad.error || '未知原因')
        + '。可稍后再试。';
      btn.disabled = false;
      btn.textContent = '重试下载';
      return;
    }
    // 成功：覆盖层不再展示「已保存到 …」与播放器建议，结果由按钮文字表达；
    // 想看落盘目录就去顶栏「⤓」的进度卡片，那里本来就是任务的权威视图。
    hint.hidden = true;
    hint.textContent = '';
    btn.disabled = true;
    btn.textContent = '已下载';
  }

  $('pDlOneBtn').addEventListener('click', async () => {
    const ep = unsupportedEp;
    if (!ctx.seriesId || !ep) return;
    const btn = $('pDlOneBtn');
    const hint = $('pDlHint');
    btn.disabled = true;
    btn.textContent = '提交中…';
    hint.hidden = false;
    hint.textContent = '正在向服务端提交下载任务…';
    try {
      // 与左下角「下载」按钮同一条链路，只把范围收窄成「当前这一集」：
      // start = end = 当前集号，服务端按剧建任务，落盘到 download/<剧名>/第N集.mp4。
      const j = await api('/download/task', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ series_id: ctx.seriesId, start: ep, end: ep }),
      });
      const s = j.task;
      unsupportedTaskId = s.id;
      unsupportedTaskReused = !!s.reused;
      // 任务必须进 dlTasks：顶栏角标、进度卡片、轮询都只认这份前端任务表
      let t = dlTasks.find((x) => x.id === s.id);
      if (!t) {
        t = taskFromSnapshot(s);
        dlTasks.unshift(t);
        syncDlEntryBtn();
        pollDlTasks();
      }
      renderUnsupportedTask(t, s.reused ? 'reused' : 'started');
    } catch (e) {
      hint.textContent = '提交下载任务失败：' + (e && e.message ? e.message : e);
      btn.disabled = false;
      btn.textContent = '重试下载';
    }
  });

  /**
   * 失败时向服务端确认片源归属，决定给哪一套提示：
   *   'bvc2'      只有 ByteVC2 → 不支持层（下载后本地播）
   *   'no-source' 取不到直链（上游空响应 / 风控 / 网络）→ 播放失败 + 重试
   *   'playable'  片源与取流都正常 → 问题在本地解码
   */
  async function diagnosePlaybackFailure(vid) {
    if (!vid) return 'playable';
    let info = null;
    try {
      info = await api(`/video_url?vid=${encodeURIComponent(vid)}`);
    } catch {
      return 'no-source';   // 连服务端都问不到，按取流失败处理
    }
    if (!info) return 'no-source';
    if (info.codec === 'bytevc2' || info.playable === false) return 'bvc2';
    if (!info.url) return 'no-source';
    return 'playable';
  }

  /**
   * <video> 抛 error 时的统一入口。
   * 先问服务端片源情况，再结合「有没有画面」定类型，
   * 避免把 5xx / 网络问题误报成「编码不支持」（两者都会报 SRC_NOT_SUPPORTED）。
   */
  /**
   * BVC2（VVC）集的自动转码兜底：让服务端把本集转成 H.264 后照常播放。
   * 首次点开约等 1-2 分钟（转码一次后缓存秒开）；环境没有 ffmpeg 时
   * 返回 false，退回原来的「不支持」提示。
   */
  async function tryAutoTranscode(vid) {
    let start = null;
    try {
      start = await api('/transcode/start', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ vid }),
      });
    } catch {
      return false;   // 503 NO_FFMPEG / 网络不通 → 原提示
    }
    if (!start || (start.state !== 'transcoding' && start.state !== 'done')) return false;
    if (start.state === 'done') { play(vid); return true; }
    $('pStatus').textContent = '本集是 H.266（VVC）片源，服务端转码中，首次约 1-2 分钟…';
    $('pStatus').classList.remove('err');
    while (true) {
      await new Promise((r) => setTimeout(r, 3000));
      if (currentVid !== vid) return true;   // 用户已切集：后台继续转，这边不用管
      let st = null;
      try {
        st = await api(`/transcode/status?vid=${encodeURIComponent(vid)}`);
      } catch {
        return false;
      }
      if (!st) return false;
      if (st.state === 'done') { play(vid); return true; }
      if (st.state === 'failed') return false;
      // transcoding / idle：继续轮询
    }
  }

  // ---------- 原生播放器自动重试（多层保底） ----------
  // 取流失败多是上游按「播放身份」软限流（服务端会自动换身份重试），客户端
  // 再兜 5 层：2s → 5s → 10s → 20s → 40s，状态栏显示倒计时；全用尽才盖
  // 「播放失败，可点重试」层。
  const NATIVE_RETRY_DELAYS = [2000, 5000, 10000, 20000, 40000];
  let nativeRetryTimer = 0;
  let nativeRetryCount = 0;
  let nativeRetryVid = '';
  let nativeRetryUntil = 0;

  /** 清掉待执行的自动重试（切集、手动重试、停止播放时调用）。 */
  function cancelNativeRetry() {
    if (nativeRetryTimer) { clearTimeout(nativeRetryTimer); nativeRetryTimer = 0; }
  }

  /**
   * 原生播放器失败后自动重试：按 NATIVE_RETRY_DELAYS 递进，状态栏显示倒计时。
   * 同一集的重试次数记在 nativeRetryCount 上，切集才清零。
   */
  function scheduleNativeRetry(vid) {
    if (nativeRetryTimer) return;      // 已经排好，别重复排
    if (currentVid !== vid) return;    // 期间已切到别的集
    const delay = NATIVE_RETRY_DELAYS[nativeRetryCount];
    if (delay === undefined) { clientEvt('retry_exhausted', { vid: String(vid).slice(-8) }); showPlaybackError(); return; }
    nativeRetryCount += 1;
    nativeRetryUntil = Date.now() + delay;
    clientEvt('retry_scheduled', { n: nativeRetryCount, delay: delay, vid: String(vid).slice(-8) });
    $('pStatus').classList.add('err');
    const tick = () => {
      if (currentVid !== vid) { nativeRetryTimer = 0; return; }
      const left = Math.ceil((nativeRetryUntil - Date.now()) / 1000);
      if (left > 0) {
        $('pStatus').textContent = '取流失败，' + left + ' 秒后自动重试（第 '
          + nativeRetryCount + '/' + NATIVE_RETRY_DELAYS.length + ' 次）';
        nativeRetryTimer = setTimeout(tick, 300);
        return;
      }
      nativeRetryTimer = 0;
      clientEvt('retry_fire', { n: nativeRetryCount, vid: String(vid).slice(-8) });
      play(vid);
    };
    tick();
  }

  // 网络恢复立刻抢一步：Wi-Fi 短暂中断时不必等满 40 秒那一层。
  window.addEventListener('online', () => {
    if (!nativeRetryTimer) return;   // 没有待执行的重试，不用管
    nativeRetryUntil = Date.now();    // 让倒计时立刻归零，下一拍就重取
  });
  async function handlePlaybackError(vid) {
    if (videoEl.native) {
      // 原生播放器取流失败：服务端已会自动换身份重试，客户端再兜几层自动重试，
      // 别把用户停在失败层逼他退出重进（联播断流就是这么被放大的）。
      scheduleNativeRetry(vid);
      return;
    }
    if (diagnosing) return;
    diagnosing = true;
    const cause = await diagnosePlaybackFailure(vid);
    // 诊断期间用户可能已经切了集：旧结论不能盖到新集上
    if (currentVid !== vid) { diagnosing = false; return; }
    if (cause === 'bvc2') {
      diagnosing = false;
      const ok = await tryAutoTranscode(vid);
      if (ok) return;
      if (currentVid !== vid) return;
      showUnsupported('bvc2');
      return;
    }
    if (cause === 'no-source') {
      diagnosing = false;
      showPlaybackError();
      return;
    }
    // 片源正常却放不出来：再等一拍确认确实没有画面（HEVC 黑屏就是这种）
    setTimeout(() => {
      diagnosing = false;
      if (currentVid !== vid) return;   // 400ms 内又切了集，别再盖层
      if (!$('pUnsupported').hidden) return;
      if (videoEl.videoWidth > 0) { showPlaybackError(); return; }
      showUnsupported('hevc');
    }, 400);
  }

  /** 黑屏检测：进度条在走、videoWidth 却为 0，说明这路编码解不了。 */
  function checkCodec() {
    if (videoEl.native) return;
    if (codecChecked) return;
    if (videoEl.videoWidth > 0) { codecChecked = true; return; }   // 解码正常
    // 连 H.264 都不支持的老浏览器不在这里报，交给统一失败路径
    if (!videoEl.canPlayType('video/mp4; codecs="avc1.42E01E"')) return;
    codecChecked = true;
    showUnsupported('hevc');
  }

  async function play(vid, opts) {
    if (!vid) return;
    autoNextChromeSuppress = !!(opts && opts.auto);
    cancelNativeRetry();
    if (nativeRetryVid !== vid) { nativeRetryVid = vid; nativeRetryCount = 0; }
    currentVid = vid;
    clientEvt('play', { vid: String(vid).slice(-8), series: String(ctx.seriesId || '').slice(-8), idx: ctx.index, native: !!(videoEl && videoEl.native) });
    hideUnsupported();   // 换集先收起上一集的「不支持」说明
    failureShown = false;
    codecChecked = false;   // 每集都重新判定，否则第 2 集换源后不会再检测黑屏
    $('pStatus').textContent = '解密并缓冲中，首次播放需下载整集…';
    $('pStatus').classList.remove('err');
    $('pRetryBtn').hidden = true;
    // <video> 无法带自定义头，密钥走查询参数
    const url = `${API_BASE}/stream?vid=${encodeURIComponent(vid)}&api_key=${encodeURIComponent(API_KEY)}`;
    const nativeReady = !!(videoEl.native && typeof videoEl.isPreloadReady === 'function' && videoEl.isPreloadReady(url));
    preloadNextVid = '';
    videoEl.src = url;
    if (!nativeReady) setLoading('加载中…');
    try {
      await videoEl.play();
      // 这里刻意不写集数：集数已由左侧「集数按钮」承载，
      // 状态栏只放播放相关的状态（缓冲中 / 已加载 / 播放结束 / 下一集）。
      $('pStatus').textContent = '';
    } catch {
      $('pStatus').textContent = '已加载，点击播放按钮开始';
    }
  }

  videoEl.addEventListener('loadeddata', () => { setTimeout(checkCodec, 400); });
  // 元数据就绪时 videoWidth 可能尚未确定，先挂个延后检查兜底
  videoEl.addEventListener('loadedmetadata', () => { setTimeout(checkCodec, 1200); });
  videoEl.addEventListener('error', () => {
    // 已盖上不支持层就别重复处理（<video> 可能连续触发 error）
    if (!$('pUnsupported').hidden) return;
    handlePlaybackError(currentVid);
  });

  // 播完自动播下一集
  const setPStatus = (t) => { $('pStatus').textContent = t; };
  videoEl.addEventListener('ended', () => {
    clientEvt('ended', { idx: ctx.index, total: ctx.episodes.length, autoNext: !!ctx.autoNext, series: String(ctx.seriesId || '').slice(-8) });
    if (!ctx.autoNext) { setPStatus('播放结束（连播已关闭）'); return; }
    if (!ctx.episodes.length) { setPStatus('播放结束'); return; } // 单集，无下一集
    const next = ctx.index + 1;
    if (next >= ctx.episodes.length) {
      setPStatus('已播完最后一集');
      toast('已播完最后一集');
      return;
    }
    setPStatus('');
    playAt(next, { auto: true });
  });

  // 连播开关
  const autoNextBtn = $('autoNextBtn');
  function syncAutoNext() {
    autoNextBtn.classList.toggle('on', ctx.autoNext);
    autoNextBtn.textContent = ctx.autoNext ? '连播 开' : '连播 关';
  }
  autoNextBtn.addEventListener('click', () => {
    ctx.autoNext = !ctx.autoNext;
    localStorage.setItem('hg_autonext', ctx.autoNext ? '1' : '0');
    syncAutoNext();
    toast(ctx.autoNext ? '已开启自动连播' : '已关闭自动连播');
  });
  syncAutoNext();

  // 重试按钮：播放失败后点击重新播放当前视频
  $('pRetryBtn').addEventListener('click', () => {
    const ep = ctx.episodes[ctx.index];
    const vid = ep ? ep.vid : (videoEl.src ? new URL(videoEl.src).searchParams.get('vid') : '');
    if (vid) play(vid);
  });

  // ---------- 悬浮气泡（制作方 / 简介） ----------
  // 说明：两者都默认完全隐藏，只在 hover / focus 对应按钮时浮出，
  // 这样常驻文案不会因为 playAt 的二次刷新而消失，标题行高度始终稳定。
  // 用同一套工厂绑定两个气泡，并互斥，避免两个 z-index 相同的气泡叠在一起。
  {
    const pops = [];

    // 气泡是 position:fixed，需按按钮实时定位（fixed 脱离 overflow 裁剪）
    function place(btn, pop) {
      if (btn.hidden || pop.hidden) return;
      placeAnchored(pop, btn, { gap: 6, prefer: 'down' });
    }

    function bind(btnId, popId) {
      const btn = $(btnId);
      const pop = $(popId);
      let hideTimer = null;
      const show = () => {
        clearTimeout(hideTimer);
        if (btn.hidden) return;
        for (const p of pops) { if (p !== pop) p.hidden = true; }
        pop.hidden = false;
        place(btn, pop);
      };
      const hide = (delay) => {
        clearTimeout(hideTimer);
        // 延迟关闭，便于鼠标从按钮移到气泡上阅读
        hideTimer = setTimeout(() => { pop.hidden = true; }, delay || 0);
      };

      // 桌面端 hover 即可；触屏无 hover，故用 click 切换
      btn.addEventListener('mouseenter', show);
      btn.addEventListener('mouseleave', () => hide(180));
      btn.addEventListener('focus', show);
      btn.addEventListener('blur', () => hide(180));
      // 气泡本身也要能悬停阅读，移出后才关闭
      pop.addEventListener('mouseenter', show);
      pop.addEventListener('mouseleave', () => hide(0));
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (pop.hidden) show(); else pop.hidden = true;
      });
      pops.push(pop);
      return { btn, pop, place: () => place(btn, pop) };
    }

    const entries = [bind('pMakerBtn', 'pMakerPop'), bind('pInfoBtn', 'pInfoPop')];

    document.addEventListener('click', (e) => {
      for (const it of entries) {
        if (!it.pop.hidden
          && !it.pop.contains(e.target) && !it.btn.contains(e.target)) {
          it.pop.hidden = true;
        }
      }
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') { for (const it of entries) it.pop.hidden = true; }
    });
    // 窗口尺寸变化时重新定位，避免气泡跑偏。
    // 视口尺寸变化后按钮位置会移动，已展开的气泡需重新贴合。
    // 注意 resize 本身会让鼠标离开按钮、触发 mouseleave 而关闭气泡，
    // 所以这里只处理「窗口变化但指针仍悬停」的场景（如拖拽边框、缩放未触发 mouseleave）。
    window.addEventListener('resize', () => {
      for (const it of entries) if (!it.pop.hidden) it.place();
    });
  }

  /**
   * 选集卡片：点击「集数按钮」展开，一行五个集数按钮。
   * 定位用 position:fixed（.modal-card 有 overflow:auto，绝对定位会被裁剪），
   * 优先向上展开 —— 按钮在播放器最下方，向上展开才不会顶出视口。
   */
  {
    const epBtn = $('pEpBtn');
    const epCard = $('pEpCard');

    function placeEpCard() {
      placeAnchored(epCard, epBtn, { prefer: 'up', bottomSheet: true });
    }

    function openEpCard() {
      if (epBtn.hidden || !ctx.episodes.length) return;
      closeAllAttachedCards(epCard); // 互斥：开本卡前关掉下载/其他季卡片
      epCard.hidden = false;
      placeEpCard();
      Perf.sweepSoon(); // 展开后立即判定分片哨兵(此时没有滚动事件)
    }
    // 供 openSeries / openPlayer / pClose 等处调用
    closeEpCard = () => { epCard.hidden = true; };

    epBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      if (epCard.hidden) {
        openEpCard(); // openEpCard 内部统一做卡片互斥
      } else {
        epCard.hidden = true;
      }
    });
    $('pEpClose').addEventListener('click', (e) => { e.stopPropagation(); epCard.hidden = true; });
    // 点卡片外部关闭
    document.addEventListener('click', (e) => {
      if (!epCard.hidden
        && !epCard.contains(e.target) && !epBtn.contains(e.target)) epCard.hidden = true;
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') epCard.hidden = true;
    });
    window.addEventListener('resize', () => { if (!epCard.hidden) placeEpCard(); });
  }

  /* ---------- 下载剧集（播放器内发起，顶栏查看进度） ---------- */
  /*
   * 两个入口，同一条链路、同一份任务表：
   *   1) 左下角「下载」按钮：选集号范围，批量下载（start~end）；
   *   2) 播放失败覆盖层的「下载本集」：范围收窄成当前这一集（start=end）。
   * 两者都只负责发起任务（服务端后台执行，失败自动重试，进度不依赖本页面
   * 保持打开）；进度统一在主页右上角「⤓」按钮弹出的卡片里查看，多个剧的任务
   * 并列展示。
   *
   * 前端本地维护一份任务表 dlTasks（服务端任务表重启即丢，这里只作视图层）：
   * 有记录才显示顶栏按钮，角标是进行中任务数；轮询只在有任务运行时开启
   * （1.5s 一次 ≈ 40 次/分钟，低于默认限流 120/分钟）。
   */
  const dlModal = $('dlModal');
  const dlProgModal = $('dlProgModal');
  const dlTasks = []; // {id, series_id, title, total, done, failed, status, dir, error}
  let dlTimer = null;

  /** 服务端任务快照 -> 前端任务表条目（「下载本集」与「开始下载」两处登记共用）。 */
  function taskFromSnapshot(s) {
    return {
      id: s.id, series_id: s.series_id, title: s.title,
      total: s.total, done: s.done, failed: s.failed || [],
      max_retries: s.max_retries,
      status: s.status, dir: s.dir, error: null,
    };
  }

  /** 把服务端快照同步进已有条目（轮询与失败重试共用）。 */
  function applyTaskSnapshot(t, s) {
    t.done = s.done;
    t.total = s.total;
    t.failed = s.failed || [];
    t.max_retries = s.max_retries;
    t.status = s.status;
    t.dir = s.dir;
    if (s.error !== undefined) t.error = s.error;
    return t;
  }

  /** 同步播放器内「下载」按钮：有剧集列表（连续剧）才显示，单集播放隐藏。 */
  function syncDlBtn() {
    const btn = $('pDlBtn');
    const show = Boolean(ctx.seriesId && ctx.episodes.length);
    btn.hidden = !show;
    if (!show) return;
    const dlInfo = getDownloadedInfo({
      series_id: ctx.seriesId,
      title: ctx.title,
      episode_cnt: ctx.episodes.length,
    });
    btn.classList.toggle('is-downloaded', Boolean(dlInfo && dlInfo.status === 'complete'));
    btn.classList.toggle('is-partial', Boolean(dlInfo && dlInfo.status === 'partial'));
    if (!dlInfo) {
      btn.textContent = '下载';
      btn.title = '下载剧集到服务端';
    } else if (dlInfo.status === 'complete') {
      btn.textContent = '✓ 已下载';
      btn.title = `本地已下载（第 ${dlInfo.season} 季共 ${dlInfo.localEps} 集），点击管理或下载其他季`;
    } else {
      btn.textContent = `已下 ${dlInfo.localEps}/${dlInfo.totalEps}`;
      btn.title = `本地已下载 ${dlInfo.localEps}/${dlInfo.totalEps} 集，点击补全或下载其他季`;
    }
  }

  /**
   * 同步顶栏「下载进度」按钮及手机端悬浮进度胶囊：
   * 顶栏按钮常驻避免布局跳变，手机端有进行中任务时额外浮出右下角快捷进度胶囊。
   */
  function syncDlEntryBtn() {
    const running = dlTasks.filter((t) => t.status === 'running').length;
    $('dlBtn').title = running > 0 ? '下载进度（' + running + ' 个任务进行中）' : '下载进度';
    $('dlBadge').hidden = running === 0;
    $('dlBadge').textContent = String(running);
    const fab = $('dlFab');
    if (fab) {
      fab.hidden = running === 0;
      const ft = $('dlFabText');
      if (ft) ft.textContent = '下载中 ' + running;
    }
  }

  function stopDlPoll() {
    if (dlTimer !== null) { clearInterval(dlTimer); dlTimer = null; }
  }

  let dlDirState = null;

  /** 把 /download/dirs 返回同步渲染到「下载剧集」与「下载进度」两处下拉框。 */
  function renderDownloadDirs(data) {
    if (!data || !Array.isArray(data.options)) return;
    dlDirState = data;
    const selects = [$('dlDirSelect'), $('dlProgDirSelect')];
    const errs = [$('dlDirErr'), $('dlProgDirErr')];
    const cur = typeof data.current === 'string' ? data.current : '';
    for (const sel of selects) {
      if (!sel) continue;
      sel.textContent = '';
      for (const opt of data.options) {
        const el = document.createElement('option');
        el.value = opt.path;
        const alreadyHasPath = opt.resolved_path && String(opt.label || '').includes(opt.resolved_path);
        const suffix = (opt.resolved_path && !alreadyHasPath) ? ' · ' + opt.resolved_path : '';
        el.textContent = opt.label + suffix;
        if (opt.writable === false) el.disabled = false;
        if (opt.path === cur) el.selected = true;
        sel.appendChild(el);
      }
      sel.value = cur;
    }
    for (const errEl of errs) {
      if (!errEl) continue;
      if (data.error) {
        errEl.textContent = data.error;
        errEl.hidden = false;
      } else {
        errEl.textContent = '';
        errEl.hidden = true;
      }
    }
  }

  /** 拉取当前可用的下载目录候选列表（插件默认目录 + 宿主授权的媒体库根目录）。 */
  async function loadDownloadDirs() {
    try {
      const data = await api('/download/dirs');
      renderDownloadDirs(data);
    } catch (e) {
      // 独立版无此接口时保持静默降级
    }
  }

  /** 切换并保存下载目录（立即生效，无需重启插件）。 */
  async function onDownloadDirChange(sel) {
    if (!sel) return;
    const prev = dlDirState ? (dlDirState.current || '') : '';
    const nextPath = sel.value;
    const selects = [$('dlDirSelect'), $('dlProgDirSelect')];
    for (const s of selects) { if (s) s.disabled = true; }
    try {
      const data = await api('/download/dir', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: nextPath }),
      });
      renderDownloadDirs(data);
      loadLocalDownloads(true);
      const shown = data.effective_path || nextPath || '插件私有目录';
      toast('下载目录已切换：' + shown, 3000);
    } catch (e) {
      for (const s of selects) { if (s) s.value = prev; }
      toast('切换下载目录失败：' + e.message, 4500);
    } finally {
      for (const s of selects) { if (s) s.disabled = false; }
    }
  }

  /* ---------- 独立下载弹层上下文（支持卡片直达 + 多季整部一键下载） ---------- */
  const dlCtx = {
    reqId: 0,
    seasonReqId: 0,
    seriesId: '',
    title: '',
    baseTitle: '',
    cover: '',
    copyright: '',
    episodeCnt: 0,
    episodes: [],
    loadingEps: false,
    loadingSeasons: false,
    seasonAny: false,
    seasons: [],
    mode: 'single', // 'all' | 'single'
    submitting: false,
  };

  function parseCnOrNum(tok) {
    if (!tok) return 0;
    const s = String(tok).trim();
    if (/^\d+$/.test(s)) return parseInt(s, 10);
    const map = { '一': 1, '二': 2, '两': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9 };
    if (s === '十') return 10;
    if (s.includes('十')) {
      const parts = s.split('十');
      const tens = parts[0] ? (map[parts[0]] || 0) : 1;
      const ones = parts[1] ? (map[parts[1]] || 0) : 0;
      return tens * 10 + ones;
    }
    return map[s] || 0;
  }

  function inferSeasonNum(rawTitle, baseTitle, fallback = 1) {
    const t = String(rawTitle || '').trim();
    const b = String(baseTitle || '').trim();
    const mCn = t.match(/第\s*([0-9]+|[一二两三四五六七八九十]+)\s*[季部辑]/);
    if (mCn) {
      const n = parseCnOrNum(mCn[1]);
      if (n > 0) return n;
    }
    const mEn = t.match(/(?:season|s)\s*0?(\d{1,2})\s*$/i);
    if (mEn) {
      const n = parseInt(mEn[1], 10);
      if (n > 0) return n;
    }
    if (b && t.startsWith(b) && t.length > b.length) {
      const tail = t.slice(b.length).replace(/^[\s：:·\-—_之]+/, '');
      const mBare = tail.match(/^(\d{1,2})(?:$|[\s：:·\-—])/);
      if (mBare) {
        const n = parseInt(mBare[1], 10);
        if (n >= 2 && n <= 30) return n;
      }
    }
    const fb = Number(fallback) || 1;
    return fb > 0 ? fb : 1;
  }

  function isSeriesRunning(sid) {
    return dlTasks.some((t) => String(t.series_id) === String(sid) && t.status === 'running');
  }

  function renderDlPresets(first, last) {
    const box = $('dlPresets');
    if (!box) return;
    const total = Math.max(0, last - first + 1);
    if (total <= 1) {
      box.innerHTML = '';
      return;
    }
    const presets = [{ label: `全集（${first}-${last}）`, lo: first, hi: last }];
    if (total > 20) {
      presets.push({ label: `前 20 集`, lo: first, hi: Math.min(last, first + 19) });
    }
    if (total > 30) {
      const mid = first + Math.floor(total / 2);
      presets.push({ label: `后半部（${mid}-${last}）`, lo: mid, hi: last });
    }
    box.innerHTML = presets.map((p, idx) =>
      `<button type="button" class="chip${idx === 0 ? ' on' : ''}" data-lo="${p.lo}" data-hi="${p.hi}">${esc(p.label)}</button>`
    ).join('');
    box.querySelectorAll('.chip').forEach((btn) => {
      btn.addEventListener('click', () => {
        $('dlStart').value = btn.dataset.lo;
        $('dlEnd').value = btn.dataset.hi;
        syncPresetHighlight();
        syncDlActionBtn();
      });
    });
  }

  function syncPresetHighlight() {
    const box = $('dlPresets');
    if (!box) return;
    const lo = parseInt($('dlStart').value, 10);
    const hi = parseInt($('dlEnd').value, 10);
    box.querySelectorAll('.chip').forEach((btn) => {
      btn.classList.toggle('on', Number(btn.dataset.lo) === lo && Number(btn.dataset.hi) === hi);
    });
  }

  function renderDlSeasons() {
    const modeTabs = $('dlModeTabs');
    const seasonsPanel = $('dlSeasonsPanel');
    const rangeBox = $('dlRangeBox');
    const listBox = $('dlSeasonList');
    const statusEl = $('dlSeasonsStatus');
    const moreBtn = $('dlSeasonsMore');
    const summaryEl = $('dlSelSummary');
    const hasMulti = dlCtx.seasons.length >= 2;

    if (moreBtn) {
      moreBtn.hidden = dlCtx.loadingSeasons || !dlCtx.copyright;
      moreBtn.textContent = dlCtx.seasonAny ? '仅看同制作方' : '不限制作方查找更多';
    }

    if (dlCtx.loadingSeasons) {
      statusEl.textContent = dlCtx.seasonAny ? '正在不限制作方查找其他季…' : '正在检测是否有多季…';
      modeTabs.hidden = true;
      seasonsPanel.hidden = true;
      rangeBox.hidden = false;
      syncDlActionBtn();
      return;
    }

    if (!hasMulti) {
      statusEl.textContent = dlCtx.seasonAny
        ? '未发现其他季，当前为单季剧集'
        : '当前仅检测到本季（单季剧集）';
      dlCtx.mode = 'single';
      modeTabs.hidden = true;
      seasonsPanel.hidden = true;
      rangeBox.hidden = false;
      syncDlActionBtn();
      return;
    }

    const totalEps = dlCtx.seasons.reduce((acc, s) => acc + (Number(s.episode_cnt) || 0), 0);
    statusEl.textContent = `发现关联共 ${dlCtx.seasons.length} 季` + (totalEps > 0 ? `（合计约 ${totalEps} 集）` : '');
    modeTabs.hidden = false;
    modeTabs.querySelectorAll('.dl-mode-tab').forEach((btn) => {
      const on = btn.dataset.mode === dlCtx.mode;
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });

    const isAllMode = dlCtx.mode === 'all';
    seasonsPanel.hidden = !isAllMode;
    rangeBox.hidden = isAllMode;

    if (isAllMode) {
      listBox.innerHTML = dlCtx.seasons.map((s) => {
        const running = isSeriesRunning(s.series_id);
        const dlInfo = getDownloadedInfo({
          series_id: s.series_id,
          title: s.title,
          episode_cnt: s.episode_cnt,
          season: s.season,
          base_title: dlCtx.baseTitle,
        });
        const sTag = `第 ${s.season} 季`;
        const epText = s.episode_cnt ? `共 ${s.episode_cnt} 集` : '全集';
        const localText = dlInfo
          ? (dlInfo.status === 'complete'
            ? ` · 本地已有 ${dlInfo.localEps} 集`
            : ` · 本地已下 ${dlInfo.localEps}/${dlInfo.totalEps} 集`)
          : '';
        const makerText = dlCtx.seasonAny && s.copyright ? ` · ${esc(s.copyright)}` : '';
        const curBadge = s.isCurrent ? '<span class="dl-season-cur">当前</span>' : '';
        const runBadge = running ? '<span class="dl-season-run">下载中</span>' : '';
        const doneBadge = (!running && dlInfo)
          ? (dlInfo.status === 'complete'
            ? '<span class="dl-season-done">已下载</span>'
            : `<span class="dl-season-partial">已下 ${dlInfo.localEps}/${dlInfo.totalEps}</span>`)
          : '';
        return `<label class="dl-season-row${s.checked ? ' checked' : ''}${running ? ' is-running' : ''}${dlInfo && dlInfo.status === 'complete' ? ' is-downloaded' : ''}">
          <input type="checkbox" class="dl-season-chk" data-sid="${esc(s.series_id)}" ${s.checked ? 'checked' : ''} ${running ? 'disabled' : ''}>
          <span class="dl-season-pill">${sTag}</span>
          <span class="dl-season-info">
            <span class="dl-season-title">${esc(s.title || '未命名')}${curBadge}${doneBadge}${runBadge}</span>
            <span class="dl-season-meta">${epText}${localText}${makerText}</span>
          </span>
        </label>`;
      }).join('');
      listBox.querySelectorAll('.dl-season-chk').forEach((chk) => {
        chk.addEventListener('change', () => {
          const hit = dlCtx.seasons.find((x) => String(x.series_id) === String(chk.dataset.sid));
          if (hit) hit.checked = chk.checked;
          chk.closest('.dl-season-row')?.classList.toggle('checked', chk.checked);
          updateDlSeasonSummary();
          syncDlActionBtn();
        });
      });
      updateDlSeasonSummary();
    }
    syncDlActionBtn();
  }

  function updateDlSeasonSummary() {
    const summaryEl = $('dlSelSummary');
    if (!summaryEl) return;
    const picked = dlCtx.seasons.filter((s) => s.checked && !isSeriesRunning(s.series_id));
    const eps = picked.reduce((acc, s) => acc + (Number(s.episode_cnt) || 0), 0);
    const doneCount = dlCtx.seasons.filter((s) => {
      const info = getDownloadedInfo({
        series_id: s.series_id,
        title: s.title,
        episode_cnt: s.episode_cnt,
        season: s.season,
        base_title: dlCtx.baseTitle,
      });
      return info && info.status === 'complete';
    }).length;
    const doneNote = doneCount > 0 ? ` · ${doneCount} 季已下载` : '';
    if (picked.length) {
      summaryEl.textContent = `已选 ${picked.length}/${dlCtx.seasons.length} 季`
        + (eps > 0 ? ` · 约 ${eps} 集` : '') + doneNote;
    } else if (doneCount === dlCtx.seasons.length && dlCtx.seasons.length > 0) {
      summaryEl.textContent = `全部 ${doneCount} 季已下载`;
    } else {
      summaryEl.textContent = '未选择任何季' + doneNote;
    }
  }

  function syncDlActionBtn() {
    const go = $('dlGo');
    if (!go || dlCtx.submitting) return;
    if (dlCtx.mode === 'all' && dlCtx.seasons.length >= 2) {
      const picked = dlCtx.seasons.filter((s) => s.checked && !isSeriesRunning(s.series_id));
      const eps = picked.reduce((acc, s) => acc + (Number(s.episode_cnt) || 0), 0);
      go.disabled = picked.length === 0;
      if (picked.length === dlCtx.seasons.length) {
        go.textContent = `一键下载整部（共 ${picked.length} 季` + (eps > 0 ? ` · ${eps} 集` : '') + '）';
      } else if (picked.length > 0) {
        go.textContent = `下载所选（${picked.length} 季` + (eps > 0 ? ` · ${eps} 集` : '') + '）';
      } else {
        go.textContent = '请至少勾选一季';
      }
      return;
    }
    if (dlCtx.loadingEps) {
      go.disabled = true;
      go.textContent = '加载剧集中…';
      return;
    }
    const eps = dlCtx.episodes;
    if (!eps.length) {
      go.disabled = true;
      go.textContent = '暂无可下载剧集';
      return;
    }
    if (isSeriesRunning(dlCtx.seriesId)) {
      go.disabled = true;
      go.textContent = '本季下载进行中';
      return;
    }
    const lo = parseInt($('dlStart').value, 10);
    const hi = parseInt($('dlEnd').value, 10);
    const count = (Number.isInteger(lo) && Number.isInteger(hi) && hi >= lo) ? (hi - lo + 1) : eps.length;
    go.disabled = false;
    go.textContent = `开始下载（共 ${count} 集）`;
  }

  async function fetchDlSeasons(reqId) {
    const mySeasonReq = ++dlCtx.seasonReqId;
    dlCtx.loadingSeasons = true;
    renderDlSeasons();
    const title = String(dlCtx.title || '').trim();
    if (!dlCtx.seriesId || !title) {
      dlCtx.loadingSeasons = false;
      dlCtx.seasons = [];
      renderDlSeasons();
      return;
    }
    try {
      const url = `/seasons?series_id=${encodeURIComponent(dlCtx.seriesId)}&title=${encodeURIComponent(title)}`
        + (dlCtx.seasonAny ? '&any=1' : `&copyright=${encodeURIComponent(dlCtx.copyright || '')}`);
      const data = await api(url);
      if (reqId !== dlCtx.reqId || mySeasonReq !== dlCtx.seasonReqId) return;
      const baseTitle = String((data && data.base_title) || '').trim() || dlCtx.title;
      dlCtx.baseTitle = baseTitle;
      const curSeasonNum = inferSeasonNum(dlCtx.title, baseTitle, (data && data.season) || 1);
      const curEntry = {
        series_id: String(dlCtx.seriesId),
        title: dlCtx.title,
        cover: dlCtx.cover,
        episode_cnt: dlCtx.episodes.length || dlCtx.episodeCnt || 0,
        copyright: dlCtx.copyright || String((data && data.copyright) || '').trim(),
        season: curSeasonNum,
        isCurrent: true,
        checked: !isSeriesRunning(dlCtx.seriesId),
      };
      const others = ((data && data.seasons) || [])
        .filter((s) => s && s.series_id && String(s.series_id) !== String(dlCtx.seriesId))
        .map((s) => ({
          series_id: String(s.series_id),
          title: s.title || '未命名',
          cover: s.cover || '',
          episode_cnt: Number(s.episode_cnt) || 0,
          copyright: s.copyright || '',
          season: inferSeasonNum(s.title, baseTitle, s.season || 1),
          isCurrent: false,
          checked: !isSeriesRunning(s.series_id),
        }));
      const merged = [curEntry, ...others];
      // 去重并按季号升序排列；冲突季号顺序递增，保持与后端一致
      const seen = new Set();
      const unique = [];
      for (const row of merged) {
        if (seen.has(row.series_id)) continue;
        seen.add(row.series_id);
        unique.push(row);
      }
      unique.sort((a, b) => (a.season - b.season) || (a.isCurrent ? -1 : 1));
      const usedNums = new Set();
      for (const row of unique) {
        let n = Math.max(1, Number(row.season) || 1);
        while (usedNums.has(n)) n += 1;
        row.season = n;
        usedNums.add(n);
      }
      // 已经完整下载的季默认不重复勾选，避免误重下（仍可点「全选所有季」或手动勾选重新下载）
      for (const row of unique) {
        const info = getDownloadedInfo({
          series_id: row.series_id,
          title: row.title,
          episode_cnt: row.episode_cnt,
          season: row.season,
          base_title: baseTitle,
        });
        if (info && info.status === 'complete') {
          row.checked = false;
        }
      }
      dlCtx.seasons = unique;
      dlCtx.loadingSeasons = false;
      if (unique.length >= 2) {
        dlCtx.mode = 'all';
      } else {
        dlCtx.mode = 'single';
      }
      renderDlSeasons();
    } catch (e) {
      if (reqId !== dlCtx.reqId || mySeasonReq !== dlCtx.seasonReqId) return;
      dlCtx.loadingSeasons = false;
      dlCtx.seasons = [];
      dlCtx.mode = 'single';
      renderDlSeasons();
      const statusEl = $('dlSeasonsStatus');
      if (statusEl) statusEl.textContent = '关联季检测暂不可用，可直接下载当前季';
    }
  }

  function refreshDlSingleHint() {
    if (!dlCtx.episodes.length) return;
    const first = Number(dlCtx.episodes[0].index) || 1;
    const last = Number(dlCtx.episodes[dlCtx.episodes.length - 1].index) || dlCtx.episodes.length;
    const running = isSeriesRunning(dlCtx.seriesId);
    const dlInfo = getDownloadedInfo({
      series_id: dlCtx.seriesId,
      title: dlCtx.title,
      episode_cnt: dlCtx.episodes.length,
    });
    const localNote = dlInfo
      ? (dlInfo.status === 'complete'
        ? ` · 本地已下载 ${dlInfo.localEps} 集`
        : ` · 本地已下 ${dlInfo.localEps}/${dlInfo.totalEps} 集`)
      : '';
    $('dlHint').textContent = running
      ? `本季共 ${dlCtx.episodes.length} 集（已有任务下载中，可在下载进度查看，或勾选其他季下载）`
      : `本季共 ${dlCtx.episodes.length} 集（第 ${first}–${last} 集）${localNote}`;
  }

  function applyDlEpisodes(eps) {
    dlCtx.episodes = eps || [];
    dlCtx.loadingEps = false;
    if (!dlCtx.episodes.length) {
      $('dlHint').textContent = '未获取到剧集列表，请稍后重试。';
      renderDlPresets(1, 1);
      syncDlActionBtn();
      return;
    }
    const first = Number(dlCtx.episodes[0].index) || 1;
    const last = Number(dlCtx.episodes[dlCtx.episodes.length - 1].index) || dlCtx.episodes.length;
    $('dlStart').value = first;
    $('dlStart').min = first;
    $('dlStart').max = last;
    $('dlEnd').value = last;
    $('dlEnd').min = first;
    $('dlEnd').max = last;
    refreshDlSingleHint();
    // 同步当前季的准确集数
    const curRow = dlCtx.seasons.find((s) => s.isCurrent);
    if (curRow) {
      curRow.episode_cnt = dlCtx.episodes.length;
      if (!dlCtx.loadingSeasons && dlCtx.seasons.length >= 2) renderDlSeasons();
    }
    renderDlPresets(first, last);
    syncDlActionBtn();
  }

  /** 打开独立下载弹层：可从首页卡片、历史/收藏或播放器直接唤起，并自动检测关联多季。 */
  async function openDlModalForItem(item) {
    const sid = String((item && (item.series_id || item.sid)) || '').trim();
    if (!sid) { toast('该条目缺少剧集 ID，无法下载'); return; }
    const reqId = ++dlCtx.reqId;
    dlCtx.seriesId = sid;
    dlCtx.title = String((item && item.title) || '未命名').trim();
    dlCtx.baseTitle = dlCtx.title;
    dlCtx.cover = String((item && item.cover) || '').trim();
    dlCtx.copyright = String((item && item.copyright) || '').trim();
    dlCtx.episodeCnt = Number(item && (item.episode_cnt || item.total)) || 0;
    dlCtx.episodes = Array.isArray(item && item.episodes) ? item.episodes.slice() : [];
    dlCtx.loadingEps = dlCtx.episodes.length === 0;
    dlCtx.loadingSeasons = true;
    dlCtx.seasonAny = false;
    dlCtx.seasons = [];
    dlCtx.mode = 'single';
    dlCtx.submitting = false;

    $('dlTitle').textContent = '下载剧集';
    $('dlDramaName').textContent = dlCtx.title;
    const coverWrap = $('dlCoverWrap');
    if (coverWrap) {
      coverWrap.innerHTML = coverImgHtml(dlCtx.cover, dlCtx.title);
    }
    $('dlHint').textContent = dlCtx.episodeCnt > 0
      ? `共 ${dlCtx.episodeCnt} 集 · 正在读取剧集详情…`
      : '正在读取剧集详情…';

    closeAllAttachedCards(null);
    dlModal.hidden = false;
    Perf.sweepSoon();
    loadDownloadDirs();
    if (!localDl.loaded || Date.now() - localDl.loadedAt > 10000) {
      loadLocalDownloads(false);
    }

    // 1) 若已有剧集列表（来自播放器）直接应用，否则异步拉取 /episodes
    const epPromise = dlCtx.episodes.length
      ? (applyDlEpisodes(dlCtx.episodes), Promise.resolve())
      : api(`/episodes?series_id=${encodeURIComponent(sid)}`).then((j) => {
          if (reqId !== dlCtx.reqId) return;
          const meta = (j && j.meta) || {};
          if (meta.title) {
            dlCtx.title = meta.title;
            $('dlDramaName').textContent = dlCtx.title;
          }
          if (meta.cover && !dlCtx.cover) {
            dlCtx.cover = meta.cover;
            if (coverWrap) coverWrap.innerHTML = coverImgHtml(dlCtx.cover, dlCtx.title);
            Perf.sweepSoon();
          }
          if (meta.copyright && !dlCtx.copyright) {
            dlCtx.copyright = String(meta.copyright).trim();
          }
          applyDlEpisodes((j && j.episodes) || []);
        }).catch((e) => {
          if (reqId !== dlCtx.reqId) return;
          dlCtx.loadingEps = false;
          $('dlHint').textContent = '读取剧集失败：' + (e.message || '请稍后重试');
          syncDlActionBtn();
        });

    // 2) 并行检测关联多季（如果本剧没有标题则等 /episodes 补全后再查）
    if (dlCtx.title && dlCtx.title !== '未命名') {
      fetchDlSeasons(reqId);
    } else {
      epPromise.then(() => {
        if (reqId === dlCtx.reqId) fetchDlSeasons(reqId);
      });
    }
  }

  /** 播放器内「下载」按钮入口：直接复用独立下载弹层，并携带已加载剧集列表。 */
  function openDlModal() {
    if (!ctx.seriesId || !ctx.episodes.length) {
      toast('当前没有可下载的剧集');
      return;
    }
    openDlModalForItem({
      series_id: ctx.seriesId,
      title: ctx.title,
      cover: ctx.cover,
      copyright: ctx.copyright,
      episode_cnt: ctx.episodes.length,
      episodes: ctx.episodes,
    });
  }

  /** 关闭下载弹层（不影响任何后台任务）。 */
  function closeDlModal() {
    dlModal.hidden = true;
    dlCtx.reqId += 1;
  }

  /** 点「开始下载 / 一键下载整部」：按当前模式调用 /download/seasons 或 /download/task。 */
  async function startDownload() {
    if (dlCtx.submitting) return;
    const go = $('dlGo');

    if (dlCtx.mode === 'all' && dlCtx.seasons.length >= 2) {
      const selected = dlCtx.seasons.filter((s) => s.checked && !isSeriesRunning(s.series_id));
      if (!selected.length) {
        toast('请至少勾选一季进行下载');
        return;
      }
      dlCtx.submitting = true;
      go.disabled = true;
      go.textContent = `正在启动 ${selected.length} 季任务…`;
      try {
        const j = await api('/download/seasons', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            base_title: dlCtx.baseTitle || dlCtx.title,
            items: selected.map((s) => ({
              series_id: s.series_id,
              title: s.title,
              season: s.season,
              metadata: {
                title: s.title,
                cover: s.cover || '',
                copyright: s.copyright || '',
                episode_cnt: s.episode_cnt || 0,
              },
            })),
          }),
        });
        const tasks = (j && Array.isArray(j.tasks)) ? j.tasks : [];
        for (const s of tasks.slice().reverse()) {
          if (!dlTasks.some((t) => t.id === s.id)) {
            dlTasks.unshift(taskFromSnapshot(s));
          }
        }
        syncDlEntryBtn();
        pollDlTasks();
        closeDlModal();
        const failedCnt = (j && Array.isArray(j.failed)) ? j.failed.length : 0;
        const showName = (j && j.show_title) || dlCtx.baseTitle || dlCtx.title;
        toast(
          `已启动 ${tasks.length} 季下载，将统一整理至《${showName}》`
            + (failedCnt > 0 ? `（${failedCnt} 季启动失败）` : ''),
          4200
        );
      } catch (e) {
        toast('启动整部下载失败：' + e.message, 4200);
      } finally {
        dlCtx.submitting = false;
        syncDlActionBtn();
      }
      return;
    }

    const eps = dlCtx.episodes;
    if (!eps.length) { toast('当前没有可下载的剧集'); return; }
    const first = Number(eps[0].index) || 1;
    const last = Number(eps[eps.length - 1].index) || eps.length;
    const lo = parseInt($('dlStart').value, 10);
    const hi = parseInt($('dlEnd').value, 10);
    if (!Number.isInteger(lo) || !Number.isInteger(hi) || lo < first || hi > last || lo > hi) {
      toast('请输入 ' + first + ' 到 ' + last + ' 之间的集号，且起始不大于结束');
      return;
    }
    dlCtx.submitting = true;
    go.disabled = true;
    go.textContent = '启动中…';
    try {
      const j = await api('/download/task', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          series_id: dlCtx.seriesId,
          start: lo,
          end: hi,
          metadata: {
            title: dlCtx.title,
            cover: dlCtx.cover || '',
            copyright: dlCtx.copyright || '',
          },
        }),
      });
      const s = j.task;
      if (!dlTasks.some((t) => t.id === s.id)) {
        dlTasks.unshift(taskFromSnapshot(s));
      }
      syncDlEntryBtn();
      pollDlTasks();
      closeDlModal();
      toast('下载任务已启动，可在下载进度中查看', 3600);
    } catch (e) {
      toast('启动下载失败：' + e.message, 4000);
    } finally {
      dlCtx.submitting = false;
      syncDlActionBtn();
    }
  }

  /** 打开进度卡片：渲染当前任务表（无任务时显示空态），并确保轮询在跑。 */
  function openDlProg() {
    renderDlProg();
    dlProgModal.hidden = false;
    pollDlTasks();
    loadDownloadDirs();
  }

  function closeDlProg() {
    dlProgModal.hidden = true;
  }

  /** 轮询全部进行中的任务；全部结束后停止轮询（角标与记录仍在）。 */
  function pollDlTasks() {
    stopDlPoll();
    if (!dlTasks.some((t) => t.status === 'running')) return;
    dlTimer = setInterval(async () => {
      for (const t of dlTasks.filter((x) => x.status === 'running')) {
        try {
          const j = await api('/download/task?id=' + encodeURIComponent(t.id));
          const s = j.task;
          const wasRunning = t.status === 'running';
          applyTaskSnapshot(t, s);
          if (wasRunning && s.status !== 'running') onDlTaskDone(t);
          renderUnsupportedTask(t);   // 覆盖层开着就把 x/y 与最终结果同步过去
        } catch (e) {
          // 404 = 服务端重启后内存任务表已丢：本地标记失效，不无限重试
          if (e.status === 404) {
            t.status = 'gone';
            t.error = '任务已不存在（服务端可能已重启）';
            onDlTaskDone(t);
            renderUnsupportedTask(t);
          }
        }
      }
      syncDlEntryBtn();
      if (!dlProgModal.hidden) renderDlProg();
      if (!dlTasks.some((t) => t.status === 'running')) stopDlPoll();
    }, 1500);
  }

  /** 任务结束（含失效）：弹一个汇总 toast；进度卡片开着就顺手刷新。 */
  function onDlTaskDone(t) {
    if (t.status === 'gone') {
      toast('下载任务已失效：' + t.title + '（服务端可能已重启）');
    } else if (t.status === 'failed') {
      toast('下载失败：' + t.title + ' 全部 ' + t.total + ' 集未成功，请查看服务端控制台');
    } else {
      toast('下载完成：' + t.title + ' 成功 ' + t.done + '/' + t.total + ' 集'
        + (t.failed.length > 0 ? '，失败 ' + t.failed.length + ' 集' : ''));
    }
    if (!dlProgModal.hidden) renderDlProg();
    if (t.status !== 'failed') loadLocalDownloads(true);
  }

  /**
   * 任务行的「失败重试」按钮：仅当任务已结束且存在失败剧集时返回元素，
   * 否则返回 null（调用方不插入任何节点）。
   */
  function dlRetryBtn(t) {
    if (t.status === 'running' || t.status === 'gone') return null;
    const failed = t.failed || [];
    if (failed.length === 0) return null;
    const btn = document.createElement('button');
    btn.className = 'dl-task-retry';
    // 已达上限的集不再重试：服务端按集计手动重试次数，避免无限重试
    const max = Number(t.max_retries) || 0;
    const again = max > 0
      ? failed.filter((f) => (Number(f.retries) || 0) < max) : failed;
    if (again.length === 0) {
      btn.disabled = true;
      btn.textContent = '失败重试';
      btn.title = '失败剧集已达重试上限（每集最多 ' + max + ' 次）';
      return btn;
    }
    btn.textContent = '失败重试';
    btn.title = '重新下载失败的第 ' + again.map((f) => f.index).join('、') + ' 集';
    btn.addEventListener('click', () => retryDlTask(t, btn));
    return btn;
  }

  /** 点「失败重试」：原任务上继续跑失败集，然后重新轮询。 */
  async function retryDlTask(t, btn) {
    if (t.__retrying) return;
    t.__retrying = true;
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = '提交中…';
    try {
      const j = await api('/download/task/retry', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // 不带 indexes：交给服务端重试全部失败集（已达上限的由服务端跳过）
        body: JSON.stringify({ id: t.id }),
      });
      const s = j.task;
      applyTaskSnapshot(t, s);
      syncDlEntryBtn();
      pollDlTasks();
      renderDlProg();
      toast('已开始重试失败剧集：' + t.title);
    } catch (e) {
      btn.disabled = false;
      btn.textContent = old;
      toast('重试失败：' + e.message);
    } finally {
      t.__retrying = false;
    }
  }

  /** 渲染进度卡片：每个任务一行（标题 + 状态 + 进度条 + 明细）。 */
  function renderDlProg() {
    const box = $('dlProgList');
    box.textContent = '';
    if (dlTasks.length === 0) {
      const empty = document.createElement('p');
      empty.className = 'muted';
      empty.textContent = '暂无进行中的任务';
      box.appendChild(empty);
      return;
    }
    for (const t of dlTasks) {
      const pct = t.total > 0 ? Math.round((t.done / t.total) * 100) : 0;
      const row = document.createElement('div');
      row.className = 'dl-task';

      const head = document.createElement('div');
      head.className = 'dl-task-head';
      const title = document.createElement('span');
      title.className = 'dl-task-title';
      title.textContent = t.title;
      const state = document.createElement('span');
      state.className = 'dl-task-state';
      state.textContent = t.status === 'running' ? '下载中'
        : t.status === 'done' ? '已完成'
        : t.status === 'failed' ? '已失败' : '已失效';
      if (t.status === 'done') state.classList.add('ok');
      if (t.status === 'failed' || t.status === 'gone') state.classList.add('err');
            const ops = document.createElement('div');
            ops.className = 'dl-task-ops';
            const retry = dlRetryBtn(t);
            if (retry !== null) ops.appendChild(retry);
            ops.appendChild(state);
      head.appendChild(title);
            head.appendChild(ops);

      const bar = document.createElement('div');
      bar.className = 'dl-bar';
      const fill = document.createElement('div');
      fill.className = 'dl-bar-fill';
      fill.style.width = pct + '%';
      bar.appendChild(fill);

      const sub = document.createElement('p');
      sub.className = 'dl-task-sub muted';
      sub.textContent = t.status === 'gone'
        ? (t.error || '任务已不存在')
        : '已完成 ' + t.done + '/' + t.total + ' 集'
          + (t.failed.length > 0 ? ' · 失败 ' + t.failed.length + ' 集' : '')
          + (t.status === 'running' ? '' : (t.dir ? ' · 保存目录 ' + t.dir : '')
            + (t.failed.length > 0
              ? '（失败集号：' + t.failed.map((f) => f.index).join('、') + '）' : ''));

      row.appendChild(head);
      row.appendChild(bar);
      row.appendChild(sub);
      box.appendChild(row);
    }
  }

  $('pDlBtn').addEventListener('click', (e) => {
    e.stopPropagation();
    openDlModal();
  });
  $('dlClose').addEventListener('click', closeDlModal);
  $('dlCancel').addEventListener('click', closeDlModal);
  $('dlGo').addEventListener('click', startDownload);
  dlModal.addEventListener('click', (e) => {
    if (e.target === dlModal) closeDlModal();
  });
  $('dlStart').addEventListener('input', () => { syncPresetHighlight(); syncDlActionBtn(); });
  $('dlEnd').addEventListener('input', () => { syncPresetHighlight(); syncDlActionBtn(); });
  if ($('dlModeTabs')) {
    $('dlModeTabs').addEventListener('click', (e) => {
      const tab = e.target.closest('.dl-mode-tab');
      if (!tab || !tab.dataset.mode) return;
      dlCtx.mode = tab.dataset.mode;
      renderDlSeasons();
    });
  }
  if ($('dlSelAll')) {
    $('dlSelAll').addEventListener('click', () => {
      for (const s of dlCtx.seasons) {
        if (!isSeriesRunning(s.series_id)) s.checked = true;
      }
      renderDlSeasons();
    });
  }
  if ($('dlSelCur')) {
    $('dlSelCur').addEventListener('click', () => {
      for (const s of dlCtx.seasons) {
        s.checked = s.isCurrent && !isSeriesRunning(s.series_id);
      }
      renderDlSeasons();
    });
  }
  if ($('dlSeasonsMore')) {
    $('dlSeasonsMore').addEventListener('click', () => {
      dlCtx.seasonAny = !dlCtx.seasonAny;
      fetchDlSeasons(dlCtx.reqId);
    });
  }
  if ($('dlDirSelect')) {
    $('dlDirSelect').addEventListener('change', (e) => onDownloadDirChange(e.target));
  }
  if ($('dlProgDirSelect')) {
    $('dlProgDirSelect').addEventListener('change', (e) => onDownloadDirChange(e.target));
  }
  if ($('dlFab')) {
    $('dlFab').addEventListener('click', openDlProg);
  }
  $('dlBtn').addEventListener('click', openDlProg);
  $('dlProgClose').addEventListener('click', closeDlProg);
  $('dlProgDone').addEventListener('click', closeDlProg);
  dlProgModal.addEventListener('click', (e) => {
    if (e.target === dlProgModal) closeDlProg();
  });
  // 「清除已结束」：清掉非运行中的任务；清空后自动收起卡片
  $('dlProgClear').addEventListener('click', () => {
    for (let i = dlTasks.length - 1; i >= 0; i--) {
      if (dlTasks[i].status !== 'running') dlTasks.splice(i, 1);
    }
    syncDlEntryBtn();
    if (dlTasks.length === 0) closeDlProg();
    else renderDlProg();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (!dlModal.hidden) closeDlModal();
    if (!dlProgModal.hidden) closeDlProg();
  });

  /* ---------- 收藏按钮（播放器内） ---------- */
  /**
   * 同步播放器标题行里的收藏按钮：显示/隐藏 + 已收藏态。
   * 单集播放（无 series_id）时隐藏 —— 没有可收藏的主体。
   */
  function syncFavBtn() {
    const btn = $('pFavBtn');
    if (!ctx.seriesId) { btn.hidden = true; return; }
    btn.hidden = false;
    paintFavBtn(LIB.isFav(ctx.seriesId));
  }

  /** 按钮文案/配色：已收藏用实心星与品牌色 */
  function paintFavBtn(on) {
    const btn = $('pFavBtn');
    btn.classList.toggle('on', on);
    btn.textContent = on ? '★ 已收藏' : '☆ 收藏';
    btn.title = on ? '已收藏，点击取消' : '收藏这部短剧';
  }

  $('pFavBtn').addEventListener('click', () => {
    if (!ctx.seriesId) return;
    const ep = ctx.episodes[ctx.index];
    const on = LIB.toggleFav({
      sid: ctx.seriesId, title: ctx.title, cover: ctx.cover,
      ep: (ep && ep.index) || 1, total: ctx.total, copyright: ctx.copyright,
    });
    paintFavBtn(on);
    toast(on ? '已加入收藏' : '已取消收藏', 1600);
  });

  /* ---------- 关联剧集按钮（播放器内）：弹窗查找其他季 ---------- */
  /**
   * 可搜索的剧名。空标题、或 openPlayer 的占位标题「播放」时返回空串 ——
   * 拿「播放」去搜索只会得到一堆无关结果，等于按钮坏掉了。
   */
  function searchNameOf() {
    const t = String(ctx.title || '').trim();
    return t && t !== '播放' ? t : '';
  }

  /** 同步「关联剧集」按钮：有剧名才显示，占位规则与简介/收藏按钮一致。 */
  function syncRelBtn() {
    $('pRelBtn').hidden = !searchNameOf();
  }

  const seasonCard = $('seasonCard');
  let seasonReqId = 0;
  // 「查找更多」模式：为 true 时不限制制作方（对应后端 any=1）
  let seasonAny = false;

  function closeSeasonCard() { seasonCard.hidden = true; }

  /** 同步「查找更多」按钮：切换模式后更新文案与提示。 */
  function syncSeasonMoreBtn() {
    const btn = $('seasonMore');
    // 当前剧没有制作方时，默认结果本就不限制作方，按钮没有意义
    btn.hidden = !String(ctx.copyright || '').trim();
    btn.textContent = seasonAny ? '仅看同制作方' : '查找更多';
    btn.title = seasonAny
      ? '只保留与当前制作方一致的其他季'
      : '不限制作方，查找该剧的其他季';
  }

  /**
   * 关闭其他已打开的贴附卡片（选集 / 下载 / 其他季三张互斥）。
   * 直接置 hidden，不重读各家状态，避免跨块引用尚未初始化的 close 函数。
   * @param {HTMLElement} except 保留的卡片；传 null 则全部关闭。
   */
  function closeAllAttachedCards(except) {
    const epCard = $('pEpCard');
    if (epCard !== except) epCard.hidden = true;
    if (seasonCard !== except) seasonCard.hidden = true;
  }

  function placeSeasonCard() {
    placeAnchored(seasonCard, $('pRelBtn'), { prefer: 'down', bottomSheet: true });
  }

  function toggleSeasonCard() {
    if (seasonCard.hidden) {
      seasonCard.hidden = false;
      seasonAny = false; // 每次展开回到「同制作方」，与入口语义一致
      syncSeasonMoreBtn();
      placeSeasonCard();
      loadSeasons();
    } else {
      closeSeasonCard();
    }
  }

  /**
   * 加载其他季列表。按 seasonAny 决定是否限制制作方：
   * false（默认）= 只查同制作方；true = 「查找更多」，不限制作方。
   */
  async function loadSeasons() {
    const sid = ctx.seriesId;
    const title = searchNameOf();
    if (!sid || !title) return;
    closeAllAttachedCards(seasonCard); // 互斥：查找/刷新前关掉其他贴附卡片
    const body = $('seasonList');
    const myReq = ++seasonReqId;
    body.innerHTML = seasonAny
      ? '<p class="muted season-loading">正在不限制作方查找其他季…</p>'
      : '<p class="muted season-loading">正在查找其他季…</p>';
    placeSeasonCard();
    try {
      const data = await api(
        `/seasons?series_id=${encodeURIComponent(sid)}&title=${encodeURIComponent(title)}`
          + (seasonAny ? '&any=1' : `&copyright=${encodeURIComponent(ctx.copyright || '')}`)
      );
      if (myReq !== seasonReqId) return; // 期间换了剧，丢弃过期结果
      const seasons = (data && data.seasons) || [];
      if (!seasons.length) {
        // 有制作方时结果会被按制作方过滤，空态要说清原因，别让人以为是没搜到
        const maker = String((data && data.copyright) || '').trim();
              if (seasonAny) {
                body.innerHTML = '<p class="muted season-empty">不限制作方也暂未找到其他季，可稍后再查。</p>';
              } else if (maker) {
          body.innerHTML = `<p class="muted season-empty">暂未找到「${esc(maker)}」制作的其他季，`
            + '可点「查找更多」忽略制作方再查。</p>';
        } else {
          body.innerHTML = '<p class="muted season-empty">暂未找到其他季，可稍后再查。</p>';
        }
      } else {
        body.innerHTML = seasons.map((s) => {
          const label = s.season && s.season !== 1 ? `第 ${s.season} 季` : '第一季';
          const epNote = s.episode_cnt ? `共 ${s.episode_cnt} 集` : '';
          // 不限制作方时，把各条目自己的制作方标出来，避免误点同名但无关的剧
          const makerNote = seasonAny && s.copyright ? esc(s.copyright) : '';
          const dlInfo = getDownloadedInfo({
            series_id: s.series_id,
            title: s.title,
            episode_cnt: s.episode_cnt,
            season: s.season,
            base_title: (data && data.base_title) || '',
          });
          const dlBadge = dlInfo
            ? (dlInfo.status === 'complete'
              ? '<span class="dl-state-pill is-done">已下载</span>'
              : `<span class="dl-state-pill is-partial">已下 ${dlInfo.localEps}/${dlInfo.totalEps} 集</span>`)
            : '';
          const meta = [label, epNote, makerNote].filter(Boolean).join(' · ');
          return `<button class="season-item" data-sid="${esc(s.series_id)}" data-title="${esc(s.title)}"
            data-copyright="${esc(s.copyright || '')}"
            aria-label="播放《${esc(s.title)}》">
            ${posterBlockHtml(s.cover)}
            <div class="season-meta">
              <h4>${esc(s.title || '未命名')}${dlBadge}</h4>
              <p class="muted">${meta}</p>
            </div>
            <span class="season-play">▶</span>
          </button>`;
        }).join('');
        body.querySelectorAll('.season-item').forEach((b) => {
          b.addEventListener('click', () => {
            closeSeasonCard();
            openSeries(b.dataset.sid, b.dataset.title,
              { copyright: b.dataset.copyright || '' });
          });
        });
      }
    } catch (e) {
      if (myReq === seasonReqId) {
        body.innerHTML = `<p class="muted season-err">查找失败：${esc(e.message || '未知错误')}，可稍后重试。</p>`;
      }
    }
  }

  $('pRelBtn').addEventListener('click', (e) => { e.stopPropagation(); toggleSeasonCard(); });
  $('seasonMore').addEventListener('click', (e) => {
    e.stopPropagation();
    if (!searchNameOf() || !ctx.seriesId) return;
    seasonAny = !seasonAny; // 在「同制作方」与「不限制作方」之间切换
    syncSeasonMoreBtn();
    loadSeasons();
  });
  $('seasonClose').addEventListener('click', (e) => { e.stopPropagation(); closeSeasonCard(); });
  document.addEventListener('click', (e) => {
    if (!seasonCard.hidden
      && !seasonCard.contains(e.target) && !$('pRelBtn').contains(e.target)) closeSeasonCard();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeSeasonCard();
  });
  window.addEventListener('resize', () => { if (!seasonCard.hidden) placeSeasonCard(); });

  /* ---------- 历史 / 收藏 列表 ---------- */
  const libModal = $('libModal');
  let libKind = 'history'; // 当前展示的列表：history | fav

  /**
   * 打开历史/收藏弹层。
   * 列表项展示剧名、集数进度与总集数，「继续播放」从上次那一集接着播。
   */
  function openLib(kind) {
    libKind = kind === 'fav' ? 'fav' : 'history';
    $('libTitle').textContent = libKind === 'fav' ? '我的收藏' : '播放历史';
    $('libHint').textContent = libKind === 'fav'
      ? '收藏的短剧保存在本机浏览器（localStorage），不会上传。'
      : '播放过的短剧会自动记在这里（不含播放时间），点「继续播放」接着看。';
    renderLib();
    libModal.hidden = false;
    if (!localDl.loaded || Date.now() - localDl.loadedAt > 10000) {
      loadLocalDownloads(false);
    }
  }

  function renderLib() {
    const list = LIB.read(libKind);
    const box = $('libList');
    if (!list.length) {
      box.innerHTML = `<div class="empty"><span class="big">${
        libKind === 'fav' ? '☆' : '🕘'}</span>${
        libKind === 'fav' ? '还没有收藏任何短剧' : '还没有播放记录'}</div>`;
      return;
    }
    box.innerHTML = list.map((it) => {
      const ep = Number(it.ep) || 0;
      const total = Number(it.total) || 0;
      const dlInfo = getDownloadedInfo({
        series_id: it.sid,
        title: it.title,
        episode_cnt: total,
      });
      const dlBadge = dlInfo
        ? (dlInfo.status === 'complete'
          ? '<span class="dl-state-pill is-done">已下载</span>'
          : `<span class="dl-state-pill is-partial">已下 ${dlInfo.localEps}/${dlInfo.totalEps} 集</span>`)
        : '';
      const dlBtnCls = dlInfo
        ? (dlInfo.status === 'complete' ? 'mini-btn lib-dl is-downloaded' : 'mini-btn lib-dl is-partial')
        : 'mini-btn lib-dl';
      const dlBtnText = dlInfo
        ? (dlInfo.status === 'complete' ? '已下载' : '补下')
        : '下载';
      const dlBtnTitle = dlInfo
        ? (dlInfo.status === 'complete'
          ? `本地已下载（${dlInfo.localEps} 集），点击管理或下载其他季`
          : `本地已下载 ${dlInfo.localEps}/${dlInfo.totalEps} 集，点击补全或下载其他季`)
        : '下载剧集';
      // 收藏条目额外显示「已看至第几集」——收藏时会记下当时播到哪一集，
      // 这个信息对「回头找这部剧」很有用，不该被丢掉。
      const prog = libKind === 'fav'
        ? [total ? `共 ${total} 集` : '',
          (ep && total > 1) ? `已看至第 <b>${ep}</b> 集` : ''].filter(Boolean).join(' · ')
          || '点击播放'
        : (ep ? `看到第 <b>${ep}</b> 集${total ? ` / 共 ${total} 集` : ''}` : '尚未播放');
      const extra = libKind === 'fav'
        ? `<button class="mini-btn lib-unfav" data-sid="${esc(it.sid)}" title="取消收藏">取消</button>`
        : `<button class="mini-btn lib-del" data-sid="${esc(it.sid)}" title="删除这条记录">删除</button>`;
      return `<article class="lib-item" data-sid="${esc(it.sid)}" data-ep="${ep}">
        ${posterBlockHtml(it.cover)}
        <div class="lib-meta">
          <h4 class="lib-name"><span>${esc(it.title || '未命名')}</span>${dlBadge}</h4>
          <p class="lib-prog">${prog}</p>
        </div>
        <div class="lib-ops">
          <button class="${dlBtnCls}" type="button" data-sid="${esc(it.sid)}" title="${esc(dlBtnTitle)}">${dlBtnText}</button>
          <button class="mini-btn primary lib-play" data-sid="${esc(it.sid)}" data-ep="${ep}">继续播放</button>
          ${extra}
        </div>
      </article>`;
    }).join('');
  }

  /** 「继续播放」：以记录的集号续播；集号越界（剧集变动）时回落到第 1 集 */
  async function resumePlay(sid, ep) {
    libModal.hidden = true;
    // 历史里存的是 1 起的集号，playAt 用 0 起的下标
    let idx = (Number(ep) || 1) - 1;
    try {
      setStatus('获取剧集…');
      const j = await api(`/episodes?series_id=${encodeURIComponent(sid)}`);
      const eps = j.episodes || [];
      if (!eps.length) { toast('该剧暂无剧集'); return; }
      if (idx < 0 || idx >= eps.length) idx = 0;
    } catch (e) {
      handleError(e);
      return;
    }
    const item = LIB.read(libKind).find((x) => x.sid === sid);
    // 旧记录没有 copyright 字段，openSeries 会自动回落到历史/详情
    openSeries(sid, item ? item.title : '', {
      startAt: idx, copyright: item ? item.copyright : '',
    });
  }

  $('histBtn').addEventListener('click', () => openLib('history'));
  $('favBtn').addEventListener('click', () => openLib('fav'));
  $('libClose').addEventListener('click', () => { libModal.hidden = true; });
  libModal.addEventListener('click', (e) => {
    if (e.target === libModal) libModal.hidden = true;
    const dlBtn = e.target.closest('.lib-dl');
    if (dlBtn) {
      const hit = LIB.read(libKind).find((x) => x.sid === dlBtn.dataset.sid);
      libModal.hidden = true;
      openDlModalForItem({
        series_id: dlBtn.dataset.sid,
        title: (hit && hit.title) || '未命名',
        cover: (hit && hit.cover) || '',
        episode_cnt: (hit && hit.total) || 0,
        copyright: (hit && hit.copyright) || '',
      });
      return;
    }
    const playBtn = e.target.closest('.lib-play');
    if (playBtn) {
      resumePlay(playBtn.dataset.sid, playBtn.dataset.ep);
      return;
    }
    const unfav = e.target.closest('.lib-unfav');
    if (unfav) {
      LIB.removeFav(unfav.dataset.sid);
      renderLib();
      // 播放器开着的话同步按钮态
      if (ctx.seriesId === unfav.dataset.sid) paintFavBtn(false);
      toast('已取消收藏', 1600);
      return;
    }
    const del = e.target.closest('.lib-del');
    if (del) {
      LIB.write('history', LIB.read('history').filter((x) => x.sid !== del.dataset.sid));
      renderLib();
    }
  });
  $('libClear').addEventListener('click', () => {
    if (!LIB.read(libKind).length) { toast('列表已是空的'); return; }
    LIB.clear(libKind);
    renderLib();
    if (libKind === 'fav' && ctx.seriesId) paintFavBtn(false);
    toast('已清空' + (libKind === 'fav' ? '收藏' : '历史'), 1600);
  });
  // Esc 关闭：历史/收藏弹层与选集卡片、简介气泡会同时响应，
  // 这里只收起自己，避免误关播放器。
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !libModal.hidden) libModal.hidden = true;
  });

  // ---------- APK 原生模式：仿红果全屏沉浸播放器 ----------
  // 触发条件：MainActivity 给 WebView UA 追加 HongGuoNative/1.0。
  // 原生模式下：视频去原生 controls，改用自制控制层（点按显隐、3 秒自动收起、
  // 暂停时常驻）；上滑=下一集，下滑=退出播放器；选集/连播/关闭全部转发到
  // 桌面版同一套按钮，保持单一事实来源。桌面浏览器 UA 不含标记，整块跳过。
  const NATIVE = /HongGuoNative/.test(navigator.userAgent);
  if (NATIVE) {
    document.body.classList.add('native');
    videoEl.removeAttribute('controls');

    // 「制作方/简介/关联剧集/收藏」原本住在被 CSS 隐藏的 modal-head 标题行里，
    // 原生模式下把它们整体挪进控制层顶栏右侧。按钮本体（id/事件/数据装载）
    // 不动，气泡与关联剧集卡片仍以按钮为锚点定位，桌面单一事实来源保持不变。
    {
      const fpTopRow = document.querySelector('#fpChrome .fp-top');
      if (fpTopRow) {
        const grp = document.createElement('span');
        grp.className = 'fp-headbtns';
        for (const id of ['pMakerBtn', 'pInfoBtn', 'pRelBtn', 'pFavBtn']) {
          const b = $(id);
          if (b) grp.appendChild(b);
        }
        fpTopRow.appendChild(grp);
      }
    }

    const chrome = $('fpChrome');
    const fpEp = $('fpEp');
    const fpBig = $('fpBig');
    const fpTime = $('fpTime');
    const fpBar = $('fpBar');
    const fpBarFill = $('fpBarFill');
    const fpBarBuf = $('fpBarBuf');
    const fpAuto = $('fpAuto');
    chrome.hidden = false;

    let chromeShown = false;
    let hideTimer = null;
    function fpHide() {
      chromeShown = false;
      chrome.classList.remove('show');
      const pop = $('fpSpeedPop');
      if (pop) pop.hidden = true;
      if (hideTimer) { clearTimeout(hideTimer); hideTimer = null; }
    }
    function fpShow() {
      // 「不支持」覆盖层打开时控制层没有意义，保持收起
      if (!$('pUnsupported').hidden) { fpHide(); return; }
      chromeShown = true;
      chrome.classList.add('show');
      if (hideTimer) { clearTimeout(hideTimer); hideTimer = null; }
      // 播放中 3 秒自动收起；暂停时常驻
      if (!videoEl.paused) {
        hideTimer = setTimeout(fpHide, 3000);
      }
    }

    // 集数变化（连播/手选）同步顶部标签：监听集数按钮文字节点
    new MutationObserver(() => { fpEp.textContent = $('pEpLabel').textContent; })
      .observe($('pEpLabel'), { childList: true, characterData: true, subtree: true });
    // 连播开关文字变化同步底部按钮
    new MutationObserver(() => { fpAuto.textContent = $('autoNextBtn').textContent; })
      .observe($('autoNextBtn'), { childList: true, characterData: true, subtree: true });
    // 播放器每次打开：同步一次并显示控制层
    new MutationObserver(() => {
      playerOpenForChrome = !playerEl.hidden;
      if (!playerEl.hidden) {
        fpEp.textContent = $('pEpLabel').textContent || '选集播放';
        autoNextChromeSuppress = false;
        fpShow();
      }
      pushChrome();
    }).observe(playerEl, { attributes: true, attributeFilter: ['hidden'] });

    const fmt = (t) => {
      if (!Number.isFinite(t)) return '00:00';
      t = Math.max(0, Math.round(t));
      return String(Math.floor(t / 60)).padStart(2, '0') + ':' + String(t % 60).padStart(2, '0');
    };
    let seeking = false;
    videoEl.addEventListener('timeupdate', () => {
      if (seeking) return;
      const d = videoEl.duration, c = videoEl.currentTime;
      if (d > 0) fpBarFill.style.width = ((c / d) * 100).toFixed(2) + '%';
      fpTime.textContent = fmt(c) + ' / ' + fmt(d);
      try {
        const b = videoEl.buffered;
        if (b.length) fpBarBuf.style.width = ((b.end(b.length - 1) / (d || 1)) * 100).toFixed(2) + '%';
      } catch { /* 忽略 */ }
    });
    // 中央大按钮：始终随状态显示（播放中=暂停键 ❚❚，暂停=播放键 ▶），点按切换
    videoEl.addEventListener('pause', () => {
      fpBig.hidden = false; fpBig.textContent = '▶';
      // 自动连播到下一集：原生适配器在 ended 之前会先发 pause，且换集缓冲期也可能报暂停，
      // 这些都不是用户主动暂停 —— 控制层与暂停键一律不弹，只保留下一集提示。
      if (autoNextChromeSuppress) { fpHide(); return; }
      if (videoEl.ended && ctx.autoNext && ctx.episodes.length && ctx.index + 1 < ctx.episodes.length) {
        fpHide();
        return;
      }
      fpShow();
    });
    videoEl.addEventListener('playing', () => {
      fpBig.hidden = false; fpBig.textContent = '❚❚';
      // 自动连播的新集开始播放：不弹控制层/暂停键，本次抑制到此结束，之后恢复常规显隐
      if (autoNextChromeSuppress) { autoNextChromeSuppress = false; fpHide(); return; }
      fpShow();
    });
    fpBig.addEventListener('click', (e) => {
      e.stopPropagation();
      if (videoEl.paused) videoEl.play(); else videoEl.pause();
    });

    // 倍速（红果式选项浮层）：videoEl 为同一元素，换集/换剧后倍速保持
    const fpSpeed = $('fpSpeed');
    const fpSpeedPop = $('fpSpeedPop');
    const syncSpeedBtn = () => {
      const r = videoEl.playbackRate;
      fpSpeed.textContent = r === 1 ? '倍速' : (r + 'x');
      fpSpeedPop.querySelectorAll('button[data-rate]').forEach((b) =>
        b.classList.toggle('on', parseFloat(b.dataset.rate) === r));
    };
    fpSpeed.addEventListener('click', (e) => { e.stopPropagation(); fpSpeedPop.hidden = !fpSpeedPop.hidden; });
    fpSpeedPop.addEventListener('click', (e) => {
      const b = e.target.closest('button[data-rate]');
      if (!b) return;
      e.stopPropagation();
      videoEl.playbackRate = parseFloat(b.dataset.rate);
      fpSpeedPop.hidden = true;
      syncSpeedBtn();
    });
    syncSpeedBtn();

    // 进度条拖动/点按跳转：pointer 事件同时覆盖触摸与鼠标
    const seekTo = (clientX) => {
      const r = fpBar.getBoundingClientRect();
      if (!r.width) return;
      const f = Math.min(1, Math.max(0, (clientX - r.left) / r.width));
      if (Number.isFinite(videoEl.duration) && videoEl.duration > 0) {
        videoEl.currentTime = f * videoEl.duration;
        fpBarFill.style.width = (f * 100).toFixed(2) + '%';
        fpTime.textContent = fmt(videoEl.currentTime) + ' / ' + fmt(videoEl.duration);
      }
    };
    fpBar.addEventListener('pointerdown', (e) => { seeking = true; e.stopPropagation(); seekTo(e.clientX); });
    fpBar.addEventListener('pointermove', (e) => { if (seeking) { e.stopPropagation(); seekTo(e.clientX); } });
    fpBar.addEventListener('pointerup', () => { seeking = false; });
    fpBar.addEventListener('pointercancel', () => { seeking = false; });

    // 底部/顶部按钮复用桌面版逻辑（单一事实来源）
    $('fpEpBtn').addEventListener('click', (e) => { e.stopPropagation(); $('pEpBtn').click(); });
    $('fpBack').addEventListener('click', (e) => { e.stopPropagation(); $('pClose').click(); });
    fpAuto.addEventListener('click', (e) => { e.stopPropagation(); $('autoNextBtn').click(); });

    // 横竖屏切换（仿红果播放器右下角全屏按钮）：
    // 桥对象 HGApp 由 MainActivity 注入，桌面/无桥环境按钮保持隐藏。
    const fpRot = $('fpRot');
    if (window.HGApp && window.HGApp.toggleOrientation) {
      fpRot.hidden = false;
      fpRot.addEventListener('click', (e) => {
        e.stopPropagation();
        try { window.HGApp.toggleOrientation(); } catch { /* 桥异常忽略 */ }
      });
      // 随方向同步图标翻转与提示文字（横屏时按钮呈「切回竖屏」状）
      const syncRot = () => {
        const land = window.innerWidth > window.innerHeight;
        fpRot.classList.toggle('land', land);
        fpRot.title = land ? '竖屏播放' : '横屏播放';
      };
      window.addEventListener('orientationchange', syncRot);
      window.addEventListener('resize', syncRot);
      syncRot();
    }

    // 沉浸态联动：底部手势条/状态栏默认显示，仅「播放器打开 && 横屏」时隐藏。
    // 播放器开关与旋转都会经 HGApp.setImmersive 上报原生。
    let playerOpenForChrome = false;
    const pushChrome = () => {
      const on = playerOpenForChrome && window.innerWidth > window.innerHeight;
      try { if (window.HGApp && window.HGApp.setImmersive) window.HGApp.setImmersive(on); } catch { /* 桥异常忽略 */ }
    };
    window.addEventListener('orientationchange', pushChrome);
    window.addEventListener('resize', pushChrome);

    // 系统返回键分级处理（MainActivity 经 evaluateJavascript 调用）：
    // 播放器打开 → 等效下滑退出（关闭播放器并暂停）；
    // 其它弹层/悬浮卡片 → 逐层关闭；
    // 都没有 → 返回 false，由原生决定（连按两次退出）。
    window.HGBack = () => {
      for (const id of ['dlModal', 'dlProgModal', 'libModal', 'keyModal', 'shareModal']) {
        const m = $(id);
        if (m && !m.hidden) { m.hidden = true; return true; }
      }
      if (!$('player').hidden) { $('pClose').click(); return true; }
      for (const id of ['pEpCard', 'seasonCard', 'pMakerPop', 'pInfoPop']) {
        const el = $(id);
        if (el && !el.hidden) { el.hidden = true; return true; }
      }
      return false;
    };

    // 触控手势（仿红果）：点按=显隐控制层；
    // 上滑=下一集、下滑=上一集（跟手滑动：当前画面随手指移动，相邻集封面
    // 从底部/顶部跟入，松手超过阈值完成切换，否则弹回）；退出走返回键/左上‹。
    let ts = null;
    let swipeAnim = false;
    const box = document.querySelector('.video-box');
    const swipeLayer = $('fpSwipe');
    const setSwipeTransform = (t, animate) => {
      box.classList.toggle('slide-anim', !!animate);
      box.style.transform = t === 0 ? '' : 'translateY(' + t + 'px)';
      if (swipeLayer) swipeLayer.style.transform = t === 0 ? '' : 'translateY(' + t + 'px)';
    };
    const prepareNextPreview = () => {
      if (!swipeLayer) return;
      const next = ctx.index + 1;
      if (!ctx.episodes.length || next >= ctx.episodes.length) return;
      preloadNextEpisode();
      const img = swipeLayer.querySelector('img');
      if (img) img.src = ctx.cover || '';
      const label = swipeLayer.querySelector('.slabel');
      if (label) label.textContent = '第 ' + (ctx.episodes[next].index || next + 1) + ' 集 · ' + (ctx.title || '');
      swipeLayer.classList.add('on');
    };
    const preparePrevPreview = () => {
      if (!swipeLayer) return;
      const prev = ctx.index - 1;
      if (prev < 0) return;
      const img = swipeLayer.querySelector('img');
      if (img) img.src = ctx.cover || '';
      const label = swipeLayer.querySelector('.slabel');
      if (label) label.textContent = '第 ' + (ctx.episodes[prev].index || prev + 1) + ' 集 · ' + (ctx.title || '');
      swipeLayer.classList.add('from-top');
      swipeLayer.classList.add('on');
    };
    const finishSwipe = (fn) => {
      setTimeout(() => {
        if (swipeLayer) swipeLayer.classList.remove('on', 'from-top');
        setSwipeTransform(0, false);
        if (videoEl.setBoundsFrozen) videoEl.setBoundsFrozen(false);
        swipeAnim = false;
        if (fn) fn();
      }, 280);
    };
    box.addEventListener('touchstart', (e) => {
      if (e.target.closest('.fp-top, .fp-bottom, .fp-big') || e.target.closest('.unsupported')) { ts = null; return; }
      const t = e.touches[0];
      ts = { x: t.clientX, y: t.clientY, t: Date.now(), dx: 0, dy: 0 };
    }, { passive: true });
    box.addEventListener('touchmove', (e) => {
      // 全屏播放区内禁止页面滚动/下拉刷新
      if (!ts) return;
      e.preventDefault();
      const t = e.touches[0];
      ts.dx = t.clientX - ts.x; ts.dy = t.clientY - ts.y;
      // 上滑意图一出现就预加载下一集（无需等松手）
      if (ts.dy < -8 && Math.abs(ts.dy) > Math.abs(ts.dx)) preloadNextEpisode();
      // 纵向位移主导时进入跟手滑动模式
      if (!swipeAnim && Math.abs(ts.dy) > 14 && Math.abs(ts.dy) > Math.abs(ts.dx) * 1.5) {
        swipeAnim = true;
        if (videoEl.setBoundsFrozen) videoEl.setBoundsFrozen(true);
        fpHide();
        if (ts.dy < 0) prepareNextPreview(); else preparePrevPreview();
      }
      if (swipeAnim) setSwipeTransform(ts.dy, false);
    }, { passive: false });
    box.addEventListener('touchcancel', () => {
      if (swipeAnim) finishSwipe();
      ts = null;
    });
    box.addEventListener('touchend', (e) => {
      if (!ts) return;
      if (e.target.closest('.fp-top, .fp-bottom, .fp-big') || e.target.closest('.unsupported')) { ts = null; return; }
      const t = e.changedTouches[0];
      const dx = t.clientX - ts.x, dy = t.clientY - ts.y;
      const dur = Date.now() - ts.t;
      const next = ctx.index + 1;
      const hasNext = ctx.episodes.length && next < ctx.episodes.length;
      const vertical = Math.abs(dy) > 60 && Math.abs(dy) > Math.abs(dx) * 1.5;
      if (swipeAnim) {
        // 跟手模式：松手时按位移决定「滑走」还是「弹回」
        const h = box.offsetHeight || 1;
        const commit = Math.abs(dy) > Math.max(110, h * 0.22);
        ts = null;
        if (dy < 0) {
          if (commit && hasNext) {
            setSwipeTransform(-h, true);
            finishSwipe(() => { playAt(next); });
          } else {
            setSwipeTransform(0, true);
            finishSwipe(() => { if (!hasNext) toast('已经是最后一集了'); });
          }
        } else {
          const prev = ctx.index - 1;
          const hasPrev = prev >= 0;
          if (commit && hasPrev) {
            setSwipeTransform(h, true);
            finishSwipe(() => { playAt(prev); });
          } else {
            setSwipeTransform(0, true);
            finishSwipe(() => { if (!hasPrev) toast('已经是第一集了'); });
          }
        }
        return;
      }
      ts = null;
      // 未进入跟手模式的快速轻扫：保留旧行为（无跟手预览）
      if (vertical) {
        if (dy < 0) {
          if (hasNext) { preloadNextEpisode(); playAt(next); }
          else toast('已经是最后一集了');
        } else {
          const prev = ctx.index - 1;
          if (prev >= 0) { playAt(prev); }
          else toast('已经是第一集了');
        }
        return;
      }
      // 短按（未拖动）= 切换控制层；用户主动点按表示要看控制台，取消自动连播抑制
      if (dur < 400 && Math.abs(dx) < 12 && Math.abs(dy) < 12) {
        if (chromeShown) fpHide(); else { autoNextChromeSuppress = false; fpShow(); }
      }
    });
  }

  // ---------- 网页全屏 ----------
  // 只把播放器卡片铺满浏览器视口，不调用 requestFullscreen()。
  // 原因：原生全屏会隐藏标签栏、且系统 Esc 直接退出全屏（我们的 Esc 还要
  // 用来关闭选集卡片与简介气泡），行为不可控；铺满视口已能满足「看全画面」需求。
  const pFullBtn = $('pFull');
  // 关闭播放器时必须复位，否则下次打开会「莫名其妙」仍是全屏
  let veFull = false;
  function setVeFull(on) {
    veFull = !!on;
    playerEl.classList.toggle('ve-full', veFull);
    pFullBtn.setAttribute('aria-pressed', veFull ? 'true' : 'false');
    pFullBtn.title = veFull ? '退出网页全屏' : '网页全屏';
  }
  pFullBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    setVeFull(!veFull);
  });

  $('pClose').addEventListener('click', () => {
    videoEl.pause();
    videoEl.removeAttribute('src');
    videoEl.load();
    playerEl.hidden = true;
    hideUnsupported();   // 复位「本集不支持浏览器播放」说明层
    currentVid = '';
    setVeFull(false); // 复位全屏，避免下次打开时残留
    ctx.episodes = [];
    ctx.index = -1;
    $('pEpGrid').innerHTML = '';
    $('pStatus').textContent = '';
    $('pStatus').classList.remove('err');
    $('pRetryBtn').hidden = true;
    setAbstract('');
    toggleInfo(false);
    setCopyright('');
    toggleMaker(false);
    closeEpCard();
    closeDlModal();
    // 清掉主体后同步收藏按钮：没有可收藏的剧时按钮应隐藏，
    // 否则上一次播放残留的 ★/☆ 状态会留在空播放器上。
    ctx.seriesId = '';
    ctx.title = '';
    ctx.cover = '';
    ctx.total = 0;
    ctx.copyright = '';
    syncFavBtn();
    syncRelBtn();
    syncDlBtn();
    updatePMeta(); // 无剧集 → 集数按钮隐藏
    // 重置解码检测，下次打开会重新判定（换设备/换源可能结论不同）
    codecChecked = false;
    failureShown = false;
  });
  // 播放器的关闭入口只有右上角的 ✕ 按钮。
  // 早期版本这里监听了遮罩层点击（e.target === playerEl）转发到 pClose，
  // 导致点视频、点集数区、点遮罩空白处都会直接关闭播放器，
  // 正在看进度或操作选集时极易误触，因此刻意去掉，只保留显式关闭按钮。
  playerEl.addEventListener('click', (e) => {
    // 遮罩（.modal 背景）上的点击不再关闭播放器，吞掉冒泡避免误触。
    // 仅当点击落在遮罩本身（而非 .modal-card 内部）时拦截。
    if (e.target === playerEl) {
      // 但贴附卡片要按「点外部关闭」处理：这里的 stopPropagation 会让
      // document 上的关闭监听收不到，所以先显式收起再吞冒泡。
      closeEpCard();
      closeDlModal();
      e.stopPropagation();
    }
  });

  // ---------- 搜索 ----------
  // 只在「回车」或「点搜索按钮」时触发，不再随输入自动搜索。
  // 早期版本带 420ms 防抖自动触发，打字过程中就反复请求上游，
  // 既浪费配额又让结果列表来回闪。
  const searchEl = $('search');
  const searchBtn = $('searchBtn');

  function submitSearch() {
    const q = searchEl.value.trim();
    if (!q) { toast('请输入剧名'); searchEl.focus(); return; }
    doSearch(q);
  }

  searchBtn.addEventListener('click', submitSearch);
  searchEl.addEventListener('keydown', (e) => {
    // e.isComposing 为 true 表示正在用输入法选词，此时回车是"确认候选词"，不能触发搜索
    if (e.key === 'Enter' && !e.isComposing) {
      e.preventDefault();
      submitSearch();
    }
  });

  async function doSearch(q) {
    document.querySelectorAll('.tab').forEach((b) => b.classList.remove('active'));
    view.innerHTML = '<div class="loading">搜索中…</div>';
    setStatus(`搜索「${q}」…`);
    try {
      const j = await api(`/search?q=${encodeURIComponent(q)}&limit=30`);
      const items = j.results || [];
      state.items = items;
      view.innerHTML = `<div class="section-head"><h2>搜索「${esc(q)}」</h2>
        <span class="muted" id="searchCount">${items.length} 个结果</span></div>
        ${items.length ? `<div class="grid" id="grid">${items.map(cardTemplate).join('')}</div>`
          : '<div class="empty"><span class="big">🔍</span>没有找到相关剧集</div>'}`;
      bindCards();
      setStatus(`搜索完成 · ${items.length} 个结果`, 'ok');
      // 无结果时不挂续页函数与「加载更多」卡片（网格本身也不存在）
      resetPaging(items, items.length ? () => fetchSearchMore(q) : null);
    } catch (e) { handleError(e); }
  }

  /** 搜索续页。 */
  async function fetchSearchMore(q) {
    await fetchPageInto('grid', () => ({
      url: `/search?q=${encodeURIComponent(q)}&limit=30&offset=${inf.offset}`,
      pick: (j) => j.results,
      offsetOf: (j) => j.next_offset,
    }));
    const c = document.getElementById('searchCount');
    if (c) c.textContent = `${state.items.length} 个结果`;
    setStatus(`搜索完成 · ${state.items.length} 个结果`, 'ok');
  }

  /**
   * 探活并更新状态栏。连接失败时抛出，由调用方决定如何提示。
   * 修改 API 地址与启动流程共用，避免同一段 /health 解析写两遍。
   */
  async function reportHealth() {
    const h = await api('/health');
    if (h && h.ok === false) {
      throw new Error(h.detail || '红果短剧引擎尚未就绪');
    }
    const ready = (h.sign_backends || []).filter((b) => b.ready).length;
    setStatus(ready
      ? `服务正常 · 签名后端 ${ready} 个就绪`
      : '服务正常 · 签名后端未就绪（列表类接口仍可用）', ready ? 'ok' : '');
    return h;
  }

  // ---------- 错误处理 ----------
  function handleError(e) {
    if (e && e.status === 401) return handle401();
    const msg = e && e.message ? e.message : String(e);
    setStatus('出错：' + msg, 'err');
    const hint = IS_MC_PLUGIN
      ? '请检查 MovieClaw 插件状态与设置（需环境提供 Node.js 18+）'
      : '请确认后端已启动：<code>scripts\\start.bat</code>';
    view.innerHTML = `<div class="empty"><span class="big">⚠️</span>
      <div>${esc(msg)}</div>
      <div class="muted" style="margin-top:8px">${hint}</div></div>`;
    toast('请求失败：' + msg);
  }

  /**
   * 401：密钥缺失或失效。
   *
   * 多数情况是后端重启换了密钥，重新取一次就能自愈，用户全程无感。
   * 但如果换完仍然 401（反向代理剥掉了参数、前后端指向不同实例等），
   * 自愈会退化成 401 → 取密钥 → adoptKey → loadTab → 401 的死循环：
   * 卡片反复开关、接口反复打，用户完全没法操作。所以这里有熔断 + 最小间隔。
   */
  function handle401() {
    if (IS_MC_PLUGIN) {
      setStatus('登录态已失效，请刷新页面重新登录', 'err');
      toast('MovieClaw 登录态已失效，请刷新页面重新登录');
      return;
    }
    // 自愈已在进行中时不重复发起：loadTab 等会并发打多个接口，
    // 它们几乎同时 401，不去重的话一次故障就把计数打满，直接误熔断。
    if (key401Pending) return;

    // 服务重启后密钥会变：清掉旧值并进入「获取中 + 自动重试」状态，
    // 而不是让用户对着一张空卡片手动粘贴。
    API_KEY = '';
    localStorage.removeItem('hg_key');
    $('keyInput').value = '';

    if (key401Count >= KEY_401_MAX) {
      // 熔断：自动重试救不回来，停下来交给用户。
      // 复位计数，让用户手动点一次「重新获取」后仍能再自动自愈一轮。
      key401Count = 0;
      stopKey401Retry();
      setStatus('密钥校验未通过，已停止自动重试', 'err');
      $('keyRetry').hidden = false;
      $('keyModal').hidden = false;
      setKeyState('error', `连续 ${KEY_401_MAX} 次获取密钥后接口仍返回 401，已停止自动重试。请确认浏览器访问的正是运行中的后端；`
        + '若经过反向代理，请检查它是否透传 api_key 参数。也可点「重新获取」再试一次，或手动粘贴密钥。');
      toast('密钥校验未通过，已停止自动重试');
      return;
    }

    setStatus('密钥失效，正在重新获取…', 'err');
    $('keyRetry').hidden = false;
    $('keyModal').hidden = false;
    setKeyState('loading', '密钥已失效，正在重新获取…');
    toast('密钥无效或已失效，正在重新获取');

    // 距上次自愈不足 MIN_GAP 就先等一会儿再试。
    // 不设最小间隔的话，「取到密钥但接口仍 401」会在几百毫秒内跑满 5 次：
    // 那时候后端可能只是还在预热（要几秒），却已被判成死循环。
    // 计数也只在真正发起时递增 —— 同一波并发 401 造成的延迟重试不算新的一次。
    const gap = Date.now() - key401TriedAt;
    const fire = () => {
      key401TriedAt = Date.now();
      key401Pending = true;
      ensureKey(true, false, true).finally(() => { key401Pending = false; });
    };
    if (gap >= KEY_401_MIN_GAP) {
      key401Count++;
      fire();
      return;
    }
    if (!key401Timer) {
      setKeyState('loading', `密钥已失效，${Math.ceil((KEY_401_MIN_GAP - gap) / 1000)} 秒后重试…`);
      key401Timer = setTimeout(() => {
        key401Timer = null;
        key401Count++;
        fire();
      }, KEY_401_MIN_GAP - gap);
    }
  }

  /** 取消 401 自愈的延迟重试（手动接管、熔断时用） */
  function stopKey401Retry() {
    if (key401Timer) { clearTimeout(key401Timer); key401Timer = null; }
  }

  // ---------- 主题 / 密钥 / 标签页 ----------
  function detectHostScheme() {
    const cs = (document.documentElement.style.colorScheme
      || getComputedStyle(document.documentElement).colorScheme || '').toLowerCase();
    return (cs.includes('light') && !cs.includes('dark')) ? 'light' : 'dark';
  }

  function applyThemeFromHost() {
    const hostScheme = detectHostScheme();
    document.documentElement.dataset.mcHostScheme = hostScheme;
    const saved = localStorage.getItem('hg_theme');
    if (saved === 'light' || saved === 'dark') {
      document.documentElement.setAttribute('data-theme', saved);
    } else {
      document.documentElement.setAttribute('data-theme', hostScheme);
    }
  }

  $('themeBtn').addEventListener('click', () => {
    const cur = document.documentElement.getAttribute('data-theme') === 'light' ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', cur);
    localStorage.setItem('hg_theme', cur);
  });

  if (IS_MC_PLUGIN) {
    applyThemeFromHost();
    new MutationObserver(() => {
      const prevHost = document.documentElement.dataset.mcHostScheme;
      const nextHost = detectHostScheme();
      document.documentElement.dataset.mcHostScheme = nextHost;
      // 宿主真的切换明暗主题时，清除旧覆盖并跟随宿主
      if (prevHost && prevHost !== nextHost) {
        localStorage.removeItem('hg_theme');
      }
      if (!localStorage.getItem('hg_theme')) {
        document.documentElement.setAttribute('data-theme', nextHost);
      }
    }).observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['style', 'data-mc-theme'],
    });
  } else {
    document.documentElement.setAttribute('data-theme', localStorage.getItem('hg_theme') || 'dark');
  }

  $('keyBtn').addEventListener('click', async () => {
    $('keyMsg').textContent = `API 地址：${API_BASE}`;
    $('keyModal').hidden = false;
    if (API_KEY) {
      $('keyInput').value = API_KEY;
      $('keyState').hidden = true;
      $('keyRetry').hidden = true;
      return;
    }
    // 没有本地密钥：立刻显示「获取中」并开始拉取，失败会自动重试
    $('keyInput').value = '';
    $('keyRetry').hidden = false;
    setKeyState('loading', '获取中…');
    await ensureKey(true, true);
  });
  $('keyRetry').addEventListener('click', async () => {
    $('keyRetry').disabled = true;
    setKeyState('loading', '获取中…');
    // 手动重试也给一次完整的自愈机会：熔断后用户点这里是明确表示「再试一次」，
    // 此时把 401 计数与延迟重试都清掉，让这次点击立即生效。
    key401Count = 0;
    stopKey401Retry();
    await ensureKey(true, true);
    $('keyRetry').disabled = false;
  });
  $('kClose').addEventListener('click', () => { $('keyModal').hidden = true; });
  $('keyModal').addEventListener('click', (e) => { if (e.target === $('keyModal')) $('kClose').click(); });
  $('keyCopy').addEventListener('click', () => {
    if (!$('keyInput').value) { toast('尚未获取到密钥'); return; }
    navigator.clipboard?.writeText($('keyInput').value);
    toast('已复制');
  });
  $('keySave').addEventListener('click', () => {
    const v = $('keyManual').value.trim();
    if (!v) return;
    API_KEY = v;
    localStorage.setItem('hg_key', v);
    keyRetryCount = 0;
    key401Count = 0;
    stopKeyRetry();   // 手动接管后停掉自动重试，避免几秒后被自动获取的结果覆盖
    stopKey401Retry();
    $('keyModal').hidden = true;
    toast('密钥已保存');
    loadTab(state.tab);
  });

  $('tabs').addEventListener('click', (e) => {
    const b = e.target.closest('.tab');
    if (b) loadTab(b.dataset.tab);
  });

  $('apiEditBtn').addEventListener('click', async () => {
    const value = prompt('请输入后端 API 地址（例如 http://127.0.0.1:8000）', API_BASE);
    if (value === null) return;

    let parsed;
    try { parsed = new URL(value.trim()); } catch {
      toast('地址无效，请输入完整的 HTTP 或 HTTPS 地址');
      return;
    }
    if (!['http:', 'https:'].includes(parsed.protocol) || parsed.search || parsed.hash) {
      toast('地址无效，请输入不带查询参数的 HTTP 或 HTTPS 地址');
      return;
    }

    API_BASE = parsed.href.replace(/\/+$/, '');
    localStorage.setItem('hg_api', API_BASE);
    renderApiInfo();
    setStatus('正在连接后端…');
    try {
      await reportHealth();
      loadTab(state.tab);
    } catch (e) {
      handleError(e);
    }
  });

  // ---------- 分享链接解析 ----------
  /* 顶栏「分享解析」：把红果 App 复制出来的整段分享文案交给 /share/resolve，
   * 拿到 series_id 与分享所在集号后直接打开播放器。
   * 不另写一套加载逻辑，复用 openSeries（它会取分集、建选集网格、写播放历史
   * 并起播）；这里只负责把后端返回的 1 起集号换算成 startAt 的 0 起下标。 */
  const shareModal = $('shareModal');
  const shareText = $('shareText');
  const shareGo = $('shareGo');
  let shareBusy = false;

  function shareMsg(text, cls = '') {
    const el = $('shareMsg');
    el.textContent = text;
    el.className = 'muted share-msg' + (cls ? ' ' + cls : '');
  }

  function openShare() {
    shareMsg('');
    if (!shareBusy) {
      shareGo.disabled = false;
      shareGo.textContent = '解析并播放';
    }
    shareModal.hidden = false;
    shareText.focus();
  }

  function closeShare() {
    shareModal.hidden = true;
  }

  $('shareBtn').addEventListener('click', openShare);
  $('shareClose').addEventListener('click', closeShare);
  shareModal.addEventListener('click', (e) => {
    if (e.target === shareModal) closeShare();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !shareModal.hidden) closeShare();
  });
  shareText.addEventListener('keydown', (e) => {
    // 分享文案通常多行，回车保持换行；Ctrl/⌘ + Enter 才是「解析」
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      shareGo.click();
    }
  });

  $('sharePaste').addEventListener('click', async () => {
    try {
      if (!navigator.clipboard || !navigator.clipboard.readText) {
        toast('当前浏览器不支持读取剪贴板，请按 Ctrl+V 粘贴');
        return;
      }
      const text = await navigator.clipboard.readText();
      if (!text || !text.trim()) { toast('剪贴板里没有文本'); return; }
      shareText.value = text.trim();
      shareMsg('');
      shareText.focus();
      shareText.setSelectionRange(shareText.value.length, shareText.value.length);
    } catch {
      toast('读取剪贴板失败，请按 Ctrl+V 粘贴');
    }
  });

  $('shareGo').addEventListener('click', async () => {
    if (shareBusy) return;
    const text = shareText.value.trim();
    if (!text) { shareMsg('请先粘贴分享文案或链接', 'err'); shareText.focus(); return; }
    shareBusy = true;
    shareGo.disabled = true;
    shareGo.textContent = '解析中…';
    shareMsg('正在识别分享链接…');
    try {
      // 用 POST：分享文案可能很长，放 body 里不受 URL 长度限制。
      // api() 展开 opts 时会覆盖默认请求头，所以这里显式带上密钥头
      // （查询参数里的 api_key 由 api() 自动补）。
      const j = await api('/share/resolve', {
        method: 'POST',
        headers: { 'content-type': 'application/json', 'x-api-key': API_KEY },
        body: JSON.stringify({ text }),
      });
      if (!j || !j.series_id) throw new Error('未返回剧集 ID');
      const ep = j.episode ? Number(j.episode.index) || 0 : 0;
      // 越界时 openSeries 内的 resolveStart 会安全回落到历史续播或第 1 集
      const opts = ep > 0 ? { startAt: ep - 1 } : {};
      opts.copyright = j.copyright || '';
      closeShare();
      // 换剧前走 pClose 的完整清理（停播、复位全屏、清空选集）
      if (!playerEl.hidden) $('pClose').click();
      await openSeries(j.series_id, j.title || '', opts);
      if (!playerEl.hidden) {
        toast('已打开《' + (j.title || '该剧') + '》' + (ep > 0 ? ` · 第 ${ep} 集` : ''));
      }
    } catch (e) {
      if (e && e.status === 401) {
        closeShare();   // 让自愈弹出的密钥卡片露出来，不被本卡片压住
        handle401();
        return;
      }
      const msg = e && e.message ? e.message : String(e);
      // handleError 会把主视图整页换成错误页，弹层内的小错误只在这里提示
      shareMsg('解析失败：' + msg, 'err');
      toast('解析失败：' + msg);
    } finally {
      shareBusy = false;
      shareGo.disabled = false;
      shareGo.textContent = '解析并播放';
    }
  });

  // ---------- 启动 ----------
  (async function boot() {
    renderApiInfo();
    if (!IS_MC_PLUGIN) {
      // 拿不到密钥时不在这里弹卡（刚打开页面就弹遮罩很吓人），
      // 而是转入后台重试：后端起来后自动拿到并加载首页。
      // interactive=false 时 ensureKey 仍会启动退避重试，只是不改弹层文案。
      await ensureKey();
    }
    try {
      await reportHealth();
    } catch (e) {
      const msg = (e && e.message) || '未连接到后端服务';
      setStatus('正在等待后端启动…', 'err');
      if (IS_MC_PLUGIN) {
        view.innerHTML = `<div class="empty"><span class="big">🔌</span>
          <div>${esc(msg)}</div>
          <div class="muted" style="margin-top:8px">红果短剧引擎正在冷启动或缺少 Node.js 18+ 运行时，请稍候自动重试，或在 MovieClaw「设置 → 插件」查看日志</div></div>`;
        setTimeout(async () => {
          try {
            await reportHealth();
            loadTab(state.tab, false);
          } catch { /* 下次手动切换或刷新再试 */ }
        }, 2500);
        return;
      }
      view.innerHTML = `<div class="empty"><span class="big">🔌</span>
        <div>未连接到后端服务，正在自动重试…</div>
        <div class="muted" style="margin-top:8px">请在项目目录运行 <code>scripts\\start.bat</code>（默认 http://127.0.0.1:8000）<br>
        服务起来后本页会自动继续加载</div></div>`;
      // 后端没起时 /api-key 必然拿不到，这里显式再触发一轮带重试的获取：
      // ensureKey 成功后会 adoptKey → 自动关闭密钥卡片并 loadTab 恢复首页。
      ensureKey(false);
      return;
    }
  // ---- 下拉刷新：列表页顶部下拉约 90px 触发，服务端绕缓存拉最新榜单 ----
  // 触发条件：无弹层打开、单指、页面滚动位置在顶部、纵向位移显著大于横向。
  // passive 监听不阻断原生滚动；触发后由 loadTab 重绘给出反馈。
  let pullY0 = 0, pullX0 = 0, pullFired = false;
  document.addEventListener('touchstart', (e) => {
    if (e.touches.length !== 1) { pullY0 = 0; pullFired = true; return; }
    pullY0 = e.touches[0].clientY;
    pullX0 = e.touches[0].clientX;
    pullFired = false;
  }, { passive: true });
  document.addEventListener('touchmove', (e) => {
    if (pullFired || pullY0 === 0) return;
    if (document.querySelector('.modal:not([hidden])')) { pullFired = true; return; }
    const se = document.scrollingElement || document.documentElement;
    if ((se.scrollTop || 0) > 0) return;
    const dy = e.touches[0].clientY - pullY0;
    const dx = Math.abs(e.touches[0].clientX - pullX0);
    if (dy > 90 && dy > dx * 1.5) {
      pullFired = true;
      setStatus('下拉刷新…');
      loadTab(state.tab, true);
    }
  }, { passive: true });
  const pullReset = () => { pullY0 = 0; };
  document.addEventListener('touchend', pullReset, { passive: true });
  document.addEventListener('touchcancel', pullReset, { passive: true });

  loadLocalDownloads(false);
  loadTab('home', false);
  })();
})();
