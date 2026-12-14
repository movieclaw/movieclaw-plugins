export interface ReelEpisode {
  season: number;
  episode: number;
  name?: string | null;
  overview?: string | null;
}

export interface ReelTitle {
  media_item_id: number;
  library_id: number;
  kind: "movie" | "tv" | "video";
  name: string;
  year?: number | null;
  rating?: number | null;
  runtime_minutes?: number | null;
  genres?: string[];
  tagline?: string | null;
  overview?: string | null;
  favorite?: boolean;
  played?: boolean;
  progress_percent?: number | null;
  poster_url?: string | null;
  backdrop_url?: string | null;
  logo_url?: string | null;
  episode?: ReelEpisode | null;
}

export interface ReelSegment {
  file_id: number;
  start_ms: number;
  end_ms: number;
  duration_ms?: number | null;
  method?: string;
}

export interface ReelPlay {
  mode: string;
  stream_url?: string | null;
  clip_url?: string | null;
  clip_size_bytes?: number | null;
}

export interface ReelItem {
  id: string;
  title: ReelTitle;
  cover_url?: string | null;
  segment: ReelSegment;
  play: ReelPlay;
}

export interface ReelClipProgress {
  ready: number;
  total: number;
  state: "running" | "paused" | "done";
}

export interface ReelFeed {
  seed: number;
  next_offset: number;
  has_more: boolean;
  items: ReelItem[];
  clips: ReelClipProgress | null;
}

export interface ClipPolicy {
  /** Whether the host supports two-level member preference (`GET /api/v1/reels/clips/policy`). */
  supported: boolean;
  allowed: boolean;
  preferred: boolean;
  effective: boolean;
}

export interface RecentLibraryItem {
  media_item_id: number;
  kind: string;
  library_id: number;
  title: string;
  year?: number | null;
  release_date?: string | null;
  added_at?: string | null;
  rating?: number | null;
  recent_addition?: boolean;
  file_count?: number | null;
  missing_count?: number | null;
}

export interface ClipRecutCandidate {
  mediaItemId: number;
  reason: "missing_recent" | "stale_updated";
  addedAtMs: number;
  year: number;
}

export interface BatchedClipRefreshResult {
  checked: number;
  readyItems: ReelItem[];
  queuedIds: number[];
  failedIds: number[];
  capped: boolean;
}

export const INITIAL_SCAN_PAGES = 3;
export const RECENT_ITEMS_LIMIT = 30;
export const RECENT_ADDED_WINDOW_DAYS = 30;
export const RECENT_RELEASE_YEARS = 1;
export const RECUT_DEFAULT_BATCH = 12;
export const RECUT_MAX_BATCH = 20;
export const RECUT_CONCURRENCY = 2;
export const RECUT_PACING_MS = 250;
export const RECUT_ITEM_COOLDOWN_MS = 30 * 60 * 1000;
export const RECUT_BATCH_COOLDOWN_MS = 60 * 1000;

interface ApiEnvelope<T> {
  success?: boolean;
  data?: T;
  message?: string;
  detail?: string;
}

const DEVICE_ID_KEY = "movieclaw.player-device-id";
const REFRESH_STATE_KEY = "segment-shorts.clip-refresh.v1";
const REFRESH_PRUNE_MS = 7 * 24 * 60 * 60 * 1000;

function readDeviceId(): string {
  try {
    const existing = window.localStorage.getItem(DEVICE_ID_KEY);
    if (existing) return existing;
    const generated =
      typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
        ? `web-${crypto.randomUUID().slice(0, 12)}`
        : `web-${Math.random().toString(36).slice(2, 12)}`;
    window.localStorage.setItem(DEVICE_ID_KEY, generated);
    return generated;
  } catch {
    return "web-segment-shorts";
  }
}

async function fetchJson<T>(url: string, init?: RequestInit): Promise<{ status: number; data: T | null }> {
  const response = await fetch(url, {
    credentials: "same-origin",
    headers: {
      Accept: "application/json",
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...(init?.headers ?? {}),
    },
    ...init,
  });
  if (response.status === 404) {
    return { status: 404, data: null };
  }
  const payload = (await response.json().catch(() => ({}))) as ApiEnvelope<T>;
  if (!response.ok || payload.success === false) {
    const msg =
      (typeof payload.detail === "string" && payload.detail) ||
      payload.message ||
      `请求失败 (${response.status})`;
    throw new Error(msg);
  }
  return { status: response.status, data: (payload.data ?? null) as T | null };
}

/**
 * Probe two-level clip policy.
 * On hosts that haven't merged `feat/reel-clips-member-toggle` yet (HTTP 404),
 * degrade gracefully to single-level admin mode without failing or blanking the UI.
 */
export async function fetchClipPolicy(): Promise<ClipPolicy> {
  try {
    const { status, data } = await fetchJson<{
      allowed?: boolean;
      preferred?: boolean;
      effective?: boolean;
    }>("/api/v1/reels/clips/policy");
    if (status === 404 || !data) {
      return { supported: false, allowed: true, preferred: true, effective: true };
    }
    const allowed = Boolean(data.allowed);
    const preferred = Boolean(data.preferred);
    const effective = data.effective != null ? Boolean(data.effective) : allowed && preferred;
    return { supported: true, allowed, preferred, effective };
  } catch {
    return { supported: false, allowed: true, preferred: true, effective: true };
  }
}

export async function fetchReelClips(params: {
  limit?: number;
  seed?: number | null;
  offset?: number;
  signal?: AbortSignal;
}): Promise<ReelFeed> {
  const query = new URLSearchParams({
    modes: "clip",
    limit: String(params.limit ?? 20),
  });
  if (params.seed != null) query.set("seed", String(params.seed));
  if (params.offset && params.offset > 0) query.set("offset", String(params.offset));
  const { data } = await fetchJson<ReelFeed>(`/api/v1/reels?${query.toString()}`, {
    signal: params.signal,
  });
  const feed: ReelFeed = data ?? {
    seed: params.seed ?? 0,
    next_offset: params.offset ?? 0,
    has_more: false,
    items: [],
    clips: null,
  };
  // Only retain entries with ready pre-cut MP4 clip URLs; uncut entries are hidden.
  const clipItems = (feed.items ?? []).filter(
    (item) => item?.play?.mode === "clip" && Boolean(item?.play?.clip_url),
  );
  return { ...feed, items: clipItems };
}

export async function setFavoriteMark(
  mediaItemId: number,
  favorite: boolean,
): Promise<{ is_favorite: boolean }> {
  const { data } = await fetchJson<{ is_favorite?: boolean; played?: boolean }>(
    "/api/v1/playback/marks",
    {
      method: "POST",
      body: JSON.stringify({
        media_item_id: mediaItemId,
        favorite,
        device_id: readDeviceId(),
      }),
    },
  );
  return { is_favorite: Boolean(data?.is_favorite ?? favorite) };
}

export function resolveClipUrl(clipUrl: string): string {
  if (/^https?:\/\//i.test(clipUrl)) return clipUrl;
  return clipUrl.startsWith("/") ? clipUrl : `/${clipUrl}`;
}

export function formatClipDuration(segment: ReelSegment): string {
  const ms = Math.max(0, (segment.end_ms ?? 0) - (segment.start_ms ?? 0));
  const sec = Math.round(ms / 1000);
  if (sec <= 0) return "";
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function parseTimestampMs(raw?: string | null): number {
  if (!raw) return 0;
  const parsed = Date.parse(raw);
  return Number.isFinite(parsed) ? parsed : 0;
}

function isReadyClipItem(item: ReelItem | null | undefined): item is ReelItem {
  return Boolean(item && item.play?.mode === "clip" && item.play?.clip_url);
}

/**
 * Fetch recently added movies & TV items from the host's cross-library kind wall.
 * Gracefully degrades to an empty array if the host endpoint is unavailable.
 */
export async function fetchRecentLibraryItems(
  limitPerKind = RECENT_ITEMS_LIMIT,
  signal?: AbortSignal,
): Promise<RecentLibraryItem[]> {
  const clamped = Math.max(1, Math.min(limitPerKind, 60));
  const kinds = ["movie", "tv"] as const;
  const settled = await Promise.allSettled(
    kinds.map((kind) =>
      fetchJson<RecentLibraryItem[]>(
        `/api/v1/libraries/kinds/${kind}/items?sort=added_at&limit=${clamped}`,
        { signal },
      ),
    ),
  );
  const byId = new Map<number, RecentLibraryItem>();
  for (const res of settled) {
    if (res.status !== "fulfilled" || !Array.isArray(res.value.data)) continue;
    for (const row of res.value.data) {
      if (!row || typeof row.media_item_id !== "number") continue;
      const existing = byId.get(row.media_item_id);
      if (!existing || parseTimestampMs(row.added_at) > parseTimestampMs(existing.added_at)) {
        byId.set(row.media_item_id, row);
      }
    }
  }
  return Array.from(byId.values()).sort(
    (a, b) => parseTimestampMs(b.added_at) - parseTimestampMs(a.added_at),
  );
}

/**
 * Fetch up to `maxPages` pages of ready pre-cut clips from a single seed so freshly added
 * clips are visible on the first screen instead of being buried by rating-weighted shuffling.
 */
export async function fetchReelClipsWindow(params: {
  limit?: number;
  maxPages?: number;
  seed?: number | null;
  signal?: AbortSignal;
}): Promise<ReelFeed> {
  const limit = Math.max(1, Math.min(params.limit ?? 20, 20));
  const maxPages = Math.max(1, Math.min(params.maxPages ?? INITIAL_SCAN_PAGES, 5));
  const seen = new Set<string>();
  const collected: ReelItem[] = [];

  let seed = params.seed ?? null;
  let offset = 0;
  let hasMore = false;
  let clips: ReelClipProgress | null = null;

  for (let page = 0; page < maxPages; page += 1) {
    const feed = await fetchReelClips({
      limit,
      seed: page === 0 ? seed : seed,
      offset,
      signal: params.signal,
    });
    if (page === 0) seed = feed.seed;
    clips = feed.clips ?? clips;
    offset = feed.next_offset;
    hasMore = feed.has_more;
    for (const item of feed.items) {
      if (!seen.has(item.id)) {
        seen.add(item.id);
        collected.push(item);
      }
    }
    if (!hasMore || feed.items.length === 0) break;
  }

  return {
    seed: seed ?? 0,
    next_offset: offset,
    has_more: hasMore,
    items: collected,
    clips,
  };
}

function seededScore(id: string, seed: number): number {
  let h = (seed ^ 0x811c9dc5) >>> 0;
  for (let i = 0; i < id.length; i += 1) {
    h ^= id.charCodeAt(i);
    h = Math.imul(h, 0x01000193) >>> 0;
  }
  return h;
}

/**
 * Rank pre-cut clips so newly added + recently released titles lead the hero slot,
 * while older titles (including older series with a recent episode) are demoted below fresh releases.
 *
 * Tiers:
 * - 0: Recent release (`year >= currentYear - 1`) AND recently added (within 30d or marked recent)
 * - 1: Recent release (`year >= currentYear - 1`)
 * - 2: Older release year that was recently added/updated
 * - 3: Pure older titles (only shown in hero if no fresher clip exists)
 */
export function rankFreshClips(
  items: ReelItem[],
  recentItems: RecentLibraryItem[],
  options?: {
    now?: Date;
    shuffleWithinFresh?: boolean;
    shuffleSeed?: number;
  },
): ReelItem[] {
  if (items.length <= 1) return [...items];
  const now = options?.now ?? new Date();
  const yearFloor = now.getFullYear() - RECENT_RELEASE_YEARS;
  const recentCutoffMs = now.getTime() - RECENT_ADDED_WINDOW_DAYS * 86_400_000;
  const shuffleWithinFresh = Boolean(options?.shuffleWithinFresh);
  const shuffleSeed = options?.shuffleSeed ?? 0;

  const recentById = new Map<
    number,
    { addedAtMs: number; releaseDateMs: number; recentAddition: boolean }
  >();
  for (const row of recentItems) {
    if (!row || typeof row.media_item_id !== "number") continue;
    recentById.set(row.media_item_id, {
      addedAtMs: parseTimestampMs(row.added_at),
      releaseDateMs: parseTimestampMs(row.release_date),
      recentAddition: Boolean(row.recent_addition),
    });
  }

  const annotated = items.map((item, idx) => {
    const mediaId = item.title.media_item_id;
    const year = item.title.year ?? 0;
    const recent = recentById.get(mediaId);
    const addedAtMs = recent?.addedAtMs ?? 0;
    const releaseDateMs = recent?.releaseDateMs ?? 0;
    const isRecentRelease = year >= yearFloor;
    const isRecentAdded = Boolean(
      recent && (recent.recentAddition || addedAtMs >= recentCutoffMs),
    );

    let tier = 3;
    if (isRecentRelease && isRecentAdded) tier = 0;
    else if (isRecentRelease) tier = 1;
    else if (isRecentAdded) tier = 2;

    return {
      item,
      idx,
      tier,
      year,
      addedAtMs,
      releaseDateMs,
      rating: item.title.rating ?? 0,
      mediaId,
      shuffleKey: seededScore(item.id, shuffleSeed),
    };
  });

  annotated.sort((a, b) => {
    if (a.tier !== b.tier) return a.tier - b.tier;
    if (shuffleWithinFresh && a.tier <= 1) {
      if (a.shuffleKey !== b.shuffleKey) return a.shuffleKey - b.shuffleKey;
    }
    if (a.tier === 0 || a.tier === 2) {
      if (a.addedAtMs !== b.addedAtMs) return b.addedAtMs - a.addedAtMs;
      if (a.releaseDateMs !== b.releaseDateMs) return b.releaseDateMs - a.releaseDateMs;
      if (a.year !== b.year) return b.year - a.year;
    } else {
      if (a.year !== b.year) return b.year - a.year;
      if (a.addedAtMs !== b.addedAtMs) return b.addedAtMs - a.addedAtMs;
      if (a.mediaId !== b.mediaId) return b.mediaId - a.mediaId;
    }
    if (a.rating !== b.rating) return b.rating - a.rating;
    return a.idx - b.idx;
  });

  return annotated.map((entry) => entry.item);
}

/**
 * Probe a single item via host's on-demand preview endpoint (`GET /api/v1/reels/preview/{id}?modes=clip`).
 * - Returns the ready `ReelItem` if the clip is present and still matches source `(size, mtime_ns)`.
 * - Returns `null` when missing or stale (source replaced/updated); on host v0.53.0+, this also
 *   enqueues the item at `TIER_NOW` while automatically skipping `.strm` cloud files.
 */
export async function fetchReelPreviewClip(
  mediaItemId: number,
  signal?: AbortSignal,
): Promise<ReelItem | null> {
  const { status, data } = await fetchJson<ReelItem | null>(
    `/api/v1/reels/preview/${mediaItemId}?modes=clip`,
    { signal },
  );
  if (status === 404 || !isReadyClipItem(data)) return null;
  return data;
}

export interface ClipRefreshState {
  lastBatchAt: number;
  lastAttemptAt: Record<number, number>;
  seenClipAt: Record<number, number>;
}

export function readClipRefreshState(nowMs = Date.now()): ClipRefreshState {
  const empty: ClipRefreshState = { lastBatchAt: 0, lastAttemptAt: {}, seenClipAt: {} };
  try {
    const raw = window.localStorage.getItem(REFRESH_STATE_KEY);
    if (!raw) return empty;
    const parsed = JSON.parse(raw) as Partial<ClipRefreshState>;
    const lastAttemptAt: Record<number, number> = {};
    const seenClipAt: Record<number, number> = {};
    for (const [k, v] of Object.entries(parsed.lastAttemptAt ?? {})) {
      const id = Number(k);
      if (Number.isFinite(id) && typeof v === "number" && nowMs - v < REFRESH_PRUNE_MS) {
        lastAttemptAt[id] = v;
      }
    }
    for (const [k, v] of Object.entries(parsed.seenClipAt ?? {})) {
      const id = Number(k);
      if (Number.isFinite(id) && typeof v === "number" && nowMs - v < REFRESH_PRUNE_MS) {
        seenClipAt[id] = v;
      }
    }
    return {
      lastBatchAt: typeof parsed.lastBatchAt === "number" ? parsed.lastBatchAt : 0,
      lastAttemptAt,
      seenClipAt,
    };
  } catch {
    return empty;
  }
}

export function writeClipRefreshState(state: ClipRefreshState): void {
  try {
    window.localStorage.setItem(REFRESH_STATE_KEY, JSON.stringify(state));
  } catch {
    // Ignore storage quota or restricted storage errors.
  }
}

/**
 * Select a strictly rate-limited batch of missing-recent and stale-updated items
 * to verify / queue for on-demand clip cutting.
 * Hard-capped at `RECUT_MAX_BATCH` (20) regardless of library size.
 */
export function selectRecutCandidates(params: {
  recentItems: RecentLibraryItem[];
  readyItems: ReelItem[];
  seenClipAt?: Record<number, number>;
  lastAttemptAt?: Record<number, number>;
  maxBatch?: number;
  nowMs?: number;
}): {
  candidates: ClipRecutCandidate[];
  skippedCooldown: number;
  cappedTotal: number;
} {
  const nowMs = params.nowMs ?? Date.now();
  const yearFloor = new Date(nowMs).getFullYear() - RECENT_RELEASE_YEARS;
  const effectiveCap = Math.max(
    1,
    Math.min(params.maxBatch ?? RECUT_DEFAULT_BATCH, RECUT_MAX_BATCH),
  );
  const readyIds = new Set(params.readyItems.map((it) => it.title.media_item_id));
  const seenClipAt = params.seenClipAt ?? {};
  const lastAttemptAt = params.lastAttemptAt ?? {};

  const missingRecent: ClipRecutCandidate[] = [];
  const staleUpdated: ClipRecutCandidate[] = [];
  const dedupe = new Set<number>();
  let skippedCooldown = 0;

  for (const row of params.recentItems) {
    if (!row || typeof row.media_item_id !== "number") continue;
    const id = row.media_item_id;
    if (dedupe.has(id)) continue;
    if (row.file_count === 0) continue;
    dedupe.add(id);

    const lastTry = lastAttemptAt[id] ?? 0;
    if (lastTry > 0 && nowMs - lastTry < RECUT_ITEM_COOLDOWN_MS) {
      skippedCooldown += 1;
      continue;
    }

    const addedAtMs = parseTimestampMs(row.added_at);
    const year = row.year ?? 0;

    if (!readyIds.has(id)) {
      missingRecent.push({ mediaItemId: id, reason: "missing_recent", addedAtMs, year });
    } else {
      const seenAt = seenClipAt[id] ?? 0;
      // Treat ready clips as stale candidates when the item's `added_at` is newer than
      // our recorded clip observation (e.g. replaced file / new episode ingested) or never checked.
      if (seenAt === 0 || addedAtMs > seenAt) {
        staleUpdated.push({ mediaItemId: id, reason: "stale_updated", addedAtMs, year });
      }
    }
  }

  const sortByFreshness = (a: ClipRecutCandidate, b: ClipRecutCandidate) => {
    const aRecentYear = a.year >= yearFloor ? 0 : 1;
    const bRecentYear = b.year >= yearFloor ? 0 : 1;
    if (aRecentYear !== bRecentYear) return aRecentYear - bRecentYear;
    if (a.addedAtMs !== b.addedAtMs) return b.addedAtMs - a.addedAtMs;
    return b.year - a.year;
  };

  missingRecent.sort(sortByFreshness);
  staleUpdated.sort(sortByFreshness);

  const combined = [...missingRecent, ...staleUpdated];
  return {
    candidates: combined.slice(0, effectiveCap),
    skippedCooldown,
    cappedTotal: combined.length,
  };
}

function sleepMs(ms: number, signal?: AbortSignal): Promise<void> {
  if (ms <= 0) return Promise.resolve();
  return new Promise((resolve) => {
    if (signal?.aborted) {
      resolve();
      return;
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(timer);
      resolve();
    };
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/**
 * Execute on-demand preview/recut probes with strict batch cap, bounded concurrency, and pacing delay.
 */
export async function runBatchedClipRefresh(params: {
  candidates: ClipRecutCandidate[];
  concurrency?: number;
  pacingMs?: number;
  maxBatch?: number;
  signal?: AbortSignal;
  probe?: (mediaItemId: number, signal?: AbortSignal) => Promise<ReelItem | null>;
}): Promise<BatchedClipRefreshResult> {
  const effectiveCap = Math.max(
    1,
    Math.min(params.maxBatch ?? RECUT_DEFAULT_BATCH, RECUT_MAX_BATCH),
  );
  const capped = params.candidates.length > effectiveCap;
  const batch = params.candidates.slice(0, effectiveCap);
  const concurrency = Math.max(1, Math.min(params.concurrency ?? RECUT_CONCURRENCY, RECUT_CONCURRENCY));
  const pacingMs = Math.max(0, params.pacingMs ?? RECUT_PACING_MS);
  const probe = params.probe ?? fetchReelPreviewClip;

  const readyItems: ReelItem[] = [];
  const queuedIds: number[] = [];
  const failedIds: number[] = [];
  let checked = 0;
  let cursor = 0;

  const worker = async () => {
    while (cursor < batch.length) {
      if (params.signal?.aborted) return;
      const idx = cursor;
      cursor += 1;
      const candidate = batch[idx];
      if (!candidate) return;
      try {
        const result = await probe(candidate.mediaItemId, params.signal);
        checked += 1;
        if (isReadyClipItem(result)) {
          readyItems.push(result);
        } else {
          queuedIds.push(candidate.mediaItemId);
        }
      } catch {
        if (params.signal?.aborted) return;
        checked += 1;
        failedIds.push(candidate.mediaItemId);
      }
      if (cursor < batch.length && pacingMs > 0) {
        await sleepMs(pacingMs, params.signal);
      }
    }
  };

  const workers = Array.from({ length: Math.min(concurrency, batch.length) }, () => worker());
  await Promise.all(workers);

  return { checked, readyItems, queuedIds, failedIds, capped };
}
