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

interface ApiEnvelope<T> {
  success?: boolean;
  data?: T;
  message?: string;
  detail?: string;
}

const DEVICE_ID_KEY = "movieclaw.player-device-id";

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
