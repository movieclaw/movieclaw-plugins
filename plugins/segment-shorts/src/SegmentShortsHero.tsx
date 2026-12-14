import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  BookmarkFillIcon,
  BrandLoader,
  ChevronLeftIcon,
  ChevronRightIcon,
  GearIcon,
  InfoIcon,
  PlayIcon,
  imageUrl,
  useIsMobile,
  usePermissions,
} from "@movieclaw/theme-sdk";
import {
  type ClipPolicy,
  INITIAL_SCAN_PAGES,
  RECUT_BATCH_COOLDOWN_MS,
  RECUT_DEFAULT_BATCH,
  type RecentLibraryItem,
  type ReelClipProgress,
  type ReelItem,
  fetchClipPolicy,
  fetchRecentLibraryItems,
  fetchReelClips,
  fetchReelClipsWindow,
  formatClipDuration,
  rankFreshClips,
  readClipRefreshState,
  resolveClipUrl,
  runBatchedClipRefresh,
  selectRecutCandidates,
  setFavoriteMark,
  writeClipRefreshState,
} from "./api";

const PAGE_LIMIT = 20;
const IDLE_HIDE_MS = 2400;
const DOCK_FADE_CLEANUP_MS = 700;
const MUTE_STORAGE_KEY = "segment-shorts.muted";

function readMutePref(): boolean {
  try {
    const saved = window.localStorage.getItem(MUTE_STORAGE_KEY);
    if (saved === "1") return true;
    if (saved === "0") return false;
  } catch {
    // Ignore restricted storage access.
  }
  return false;
}

function saveMutePref(value: boolean): void {
  try {
    window.localStorage.setItem(MUTE_STORAGE_KEY, value ? "1" : "0");
  } catch {
    // Ignore storage write errors.
  }
}

function buildMetaLine(item: ReelItem): string {
  const { title, segment } = item;
  const parts: string[] = [];
  if (title.year) parts.push(String(title.year));
  if (title.kind === "tv") {
    if (title.episode) {
      parts.push(`S${title.episode.season}E${title.episode.episode}`);
    } else {
      parts.push("剧集");
    }
  } else if (title.kind === "movie") {
    parts.push("电影");
  } else {
    parts.push("视频");
  }
  if (title.rating && title.rating > 0) parts.push(`★ ${title.rating.toFixed(1)}`);
  if (title.genres?.length) parts.push(title.genres.slice(0, 2).join(" / "));
  const dur = formatClipDuration(segment);
  if (dur) parts.push(`片段 ${dur}`);
  return parts.join(" · ");
}

function buildProgressText(
  progress: ReelClipProgress | null,
  loadedCount: number,
  loadingMore: boolean,
): string {
  if (loadingMore) return `正在加载更多片段（已加载 ${loadedCount} 部）…`;
  if (!progress) return `已就绪 ${loadedCount} 部预切片段`;
  const stateLabel =
    progress.state === "running"
      ? "后台预切中"
      : progress.state === "paused"
        ? "播放让路暂停"
        : "全部已就绪";
  return `已预切 ${progress.ready} / ${progress.total} 部 · ${stateLabel}`;
}

function FullscreenIcon() {
  return (
    <svg className="ss-btn-icon" viewBox="0 0 24 24" aria-hidden="true">
      <path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5" />
    </svg>
  );
}

function ExitFullscreenIcon() {
  return (
    <svg className="ss-btn-icon" viewBox="0 0 24 24" aria-hidden="true">
      <path d="M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5" />
    </svg>
  );
}

function PauseIcon() {
  return (
    <svg className="ss-btn-icon" viewBox="0 0 24 24" aria-hidden="true">
      <path d="M8 5v14M16 5v14" />
    </svg>
  );
}

function VolumeOnIcon() {
  return (
    <svg className="ss-btn-icon" viewBox="0 0 24 24" aria-hidden="true">
      <path d="M11 5L6 9H3v6h3l5 4V5zM15.5 8.5a5 5 0 0 1 0 7M18.5 6a8.5 8.5 0 0 1 0 12" />
    </svg>
  );
}

function VolumeOffIcon() {
  return (
    <svg className="ss-btn-icon" viewBox="0 0 24 24" aria-hidden="true">
      <path d="M11 5L6 9H3v6h3l5 4V5zM22 9l-6 6M16 9l6 6" />
    </svg>
  );
}

function HeartIcon({ filled }: { filled: boolean }) {
  return (
    <svg
      className="ss-btn-icon"
      viewBox="0 0 24 24"
      aria-hidden="true"
      style={filled ? { fill: "currentColor" } : undefined}
    >
      <path d="M12 20.5s-7-4.5-9.2-8.4C1.2 9.1 2.7 5.5 6.3 5.1c2-.2 3.8.8 5.7 2.8 1.9-2 3.7-3 5.7-2.8 3.6.4 5.1 4 3.5 7-2.2 3.9-9.2 8.4-9.2 8.4z" />
    </svg>
  );
}

export function SegmentShortsHero() {
  const isMobile = useIsMobile();
  const { isAdmin } = usePermissions();

  const [policy, setPolicy] = useState<ClipPolicy | null>(null);
  const [items, setItems] = useState<ReelItem[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [progress, setProgress] = useState<ReelClipProgress | null>(null);
  const [seed, setSeed] = useState<number | null>(null);
  const [nextOffset, setNextOffset] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [refreshingClips, setRefreshingClips] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ text: string; tone: "info" | "error" } | null>(null);

  const [playing, setPlaying] = useState(false);
  const [userPaused, setUserPaused] = useState(false);
  const [preferredMuted, setPreferredMuted] = useState<boolean>(() => readMutePref());
  const [muted, setMuted] = useState<boolean>(() => readMutePref());
  const [autoplayMutedFallback, setAutoplayMutedFallback] = useState(false);
  const [heroVisible, setHeroVisible] = useState(true);
  const [immersiveOpen, setImmersiveOpen] = useState(false);
  const [fsHint, setFsHint] = useState<string>("");
  const [favPendingId, setFavPendingId] = useState<number | null>(null);

  // Desktop idle pure-opacity fade state (aligns with top50-trailers 0.1.25: 600ms out / 280ms in).
  const [dockHidden, setDockHidden] = useState(false);
  const [dockFading, setDockFading] = useState(false);
  const [heroHovered, setHeroHovered] = useState(false);
  const [canScrollPrev, setCanScrollPrev] = useState(false);
  const [canScrollNext, setCanScrollNext] = useState(false);

  const heroRef = useRef<HTMLElement | null>(null);
  const dockRef = useRef<HTMLDivElement | null>(null);
  const railRef = useRef<HTMLDivElement | null>(null);
  const inlineVideoRef = useRef<HTMLVideoElement | null>(null);
  const modalVideoRef = useRef<HTMLVideoElement | null>(null);
  const modalContainerRef = useRef<HTMLDivElement | null>(null);

  const idleTimerRef = useRef<number | null>(null);
  const fadeCleanupRef = useRef<number | null>(null);
  const noticeTimerRef = useRef<number | null>(null);
  const fsHintTimerRef = useRef<number | null>(null);
  const dockHoveringRef = useRef(false);
  const dockInteractingRef = useRef(false);
  const dockScrollTimerRef = useRef<number | null>(null);
  const mobileNativeFsRef = useRef(false);
  const loadingMoreRef = useRef(false);
  const refreshingClipsRef = useRef(false);
  const recentItemsRef = useRef<RecentLibraryItem[]>([]);
  const refreshAbortRef = useRef<AbortController | null>(null);

  const current = useMemo(() => {
    if (!items.length) return null;
    return items.find((it) => it.id === selectedId) ?? items[0];
  }, [items, selectedId]);

  const showNotice = useCallback((text: string, tone: "info" | "error" = "info") => {
    if (noticeTimerRef.current) window.clearTimeout(noticeTimerRef.current);
    setNotice({ text, tone });
    noticeTimerRef.current = window.setTimeout(() => {
      setNotice(null);
      noticeTimerRef.current = null;
    }, 4200);
  }, []);

  const showFsHint = useCallback((message: string) => {
    if (fsHintTimerRef.current) window.clearTimeout(fsHintTimerRef.current);
    setFsHint(message);
    if (message) {
      fsHintTimerRef.current = window.setTimeout(() => {
        setFsHint("");
        fsHintTimerRef.current = null;
      }, 3600);
    }
  }, []);

  // Load clip policy (gracefully degrading on 404), recent library items, and initial clip window.
  const loadInitial = useCallback(async (forceNewSeed = false) => {
    setLoading(true);
    setError(null);
    try {
      const nextPolicy = await fetchClipPolicy();
      setPolicy(nextPolicy);
      if (nextPolicy.supported && !nextPolicy.effective) {
        setItems([]);
        setSelectedId(null);
        setProgress(null);
        setHasMore(false);
        return;
      }
      const [recentItems, feed] = await Promise.all([
        fetchRecentLibraryItems(),
        fetchReelClipsWindow({
          limit: PAGE_LIMIT,
          maxPages: INITIAL_SCAN_PAGES,
          seed: forceNewSeed ? null : undefined,
        }),
      ]);
      recentItemsRef.current = recentItems;
      const ranked = rankFreshClips(feed.items, recentItems, {
        shuffleWithinFresh: forceNewSeed,
        shuffleSeed: feed.seed,
      });
      // Record initial observation timestamps for ready clips (used to spot later updates).
      const nowMs = Date.now();
      const refreshState = readClipRefreshState(nowMs);
      let stateChanged = false;
      for (const item of ranked) {
        const mediaId = item.title.media_item_id;
        if (!refreshState.seenClipAt[mediaId]) {
          refreshState.seenClipAt[mediaId] = nowMs;
          stateChanged = true;
        }
      }
      if (stateChanged) writeClipRefreshState(refreshState);

      setItems(ranked);
      setSelectedId(ranked[0]?.id ?? null);
      setProgress(feed.clips);
      setSeed(feed.seed);
      setNextOffset(feed.next_offset);
      setHasMore(feed.has_more);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载预切片段失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadInitial(false);
  }, [loadInitial]);

  const loadMore = useCallback(async () => {
    if (!hasMore || loadingMoreRef.current || seed == null) return;
    loadingMoreRef.current = true;
    setLoadingMore(true);
    try {
      const feed = await fetchReelClips({
        limit: PAGE_LIMIT,
        seed,
        offset: nextOffset,
      });
      setItems((prev) => {
        const seen = new Set(prev.map((it) => it.id));
        const added = feed.items.filter((it) => !seen.has(it.id));
        if (!added.length) return prev;
        const rankedAdded = rankFreshClips(added, recentItemsRef.current);
        return [...prev, ...rankedAdded];
      });
      setProgress(feed.clips);
      setNextOffset(feed.next_offset);
      setHasMore(feed.has_more);
    } catch {
      // Non-fatal pagination failure; keep already-loaded clips playable.
    } finally {
      loadingMoreRef.current = false;
      setLoadingMore(false);
    }
  }, [hasMore, nextOffset, seed]);

  // Rate-limited on-demand / stale clip refresh (capped per batch to avoid full-library transcoding).
  const handleRefreshClips = useCallback(async () => {
    if (refreshingClipsRef.current) return;
    const nowMs = Date.now();
    const state = readClipRefreshState(nowMs);
    const waitMs = RECUT_BATCH_COOLDOWN_MS - (nowMs - state.lastBatchAt);
    if (state.lastBatchAt > 0 && waitMs > 0) {
      const waitSec = Math.max(1, Math.ceil(waitMs / 1000));
      showNotice(`片段更新冷却中，请 ${waitSec} 秒后再试（单批上限 ${RECUT_DEFAULT_BATCH} 部）`);
      return;
    }

    refreshingClipsRef.current = true;
    setRefreshingClips(true);
    const controller = new AbortController();
    refreshAbortRef.current?.abort();
    refreshAbortRef.current = controller;

    try {
      const latestRecent = await fetchRecentLibraryItems(undefined, controller.signal);
      if (latestRecent.length) recentItemsRef.current = latestRecent;
      const { candidates, skippedCooldown, cappedTotal } = selectRecutCandidates({
        recentItems: recentItemsRef.current,
        readyItems: items,
        seenClipAt: state.seenClipAt,
        lastAttemptAt: state.lastAttemptAt,
        maxBatch: RECUT_DEFAULT_BATCH,
        nowMs,
      });

      if (!candidates.length) {
        showNotice(
          skippedCooldown > 0
            ? `近期 ${skippedCooldown} 部影片刚核验过，暂无需要补切的新片段`
            : "近期入库影片的片段均已是最新状态",
        );
        return;
      }

      const result = await runBatchedClipRefresh({
        candidates,
        maxBatch: RECUT_DEFAULT_BATCH,
        signal: controller.signal,
      });

      if (controller.signal.aborted) return;

      const doneMs = Date.now();
      const nextState = readClipRefreshState(doneMs);
      nextState.lastBatchAt = doneMs;
      for (const candidate of candidates) {
        nextState.lastAttemptAt[candidate.mediaItemId] = doneMs;
      }
      for (const readyItem of result.readyItems) {
        nextState.seenClipAt[readyItem.title.media_item_id] = doneMs;
      }
      writeClipRefreshState(nextState);

      let newlyAddedCount = 0;
      if (result.readyItems.length) {
        setItems((prev) => {
          const byId = new Map(prev.map((it) => [it.title.media_item_id, it]));
          for (const readyItem of result.readyItems) {
            const mediaId = readyItem.title.media_item_id;
            if (!byId.has(mediaId)) newlyAddedCount += 1;
            byId.set(mediaId, readyItem);
          }
          return rankFreshClips(Array.from(byId.values()), recentItemsRef.current);
        });
      }

      const summaryParts: string[] = [`已分批核验 ${result.checked} 部最新影片`];
      if (newlyAddedCount > 0) summaryParts.push(`新入列 ${newlyAddedCount} 部`);
      if (result.queuedIds.length > 0) {
        summaryParts.push(`按需排入重切/补切 ${result.queuedIds.length} 部（稍后刷新可见）`);
      } else if (newlyAddedCount === 0) {
        summaryParts.push("现有片段均未过期");
      }
      if (cappedTotal > RECUT_DEFAULT_BATCH) {
        summaryParts.push(`单批限流 ${RECUT_DEFAULT_BATCH} 部`);
      }
      showNotice(summaryParts.join(" · "));
    } catch (err) {
      if (!controller.signal.aborted) {
        showNotice(err instanceof Error ? err.message : "按需更新片段失败", "error");
      }
    } finally {
      if (refreshAbortRef.current === controller) refreshAbortRef.current = null;
      refreshingClipsRef.current = false;
      setRefreshingClips(false);
    }
  }, [items, showNotice]);

  // Idle opacity fade helpers (desktop only, pure opacity 600ms out / 280ms in).
  const cancelIdleHide = useCallback(() => {
    if (idleTimerRef.current) {
      window.clearTimeout(idleTimerRef.current);
      idleTimerRef.current = null;
    }
  }, []);

  const triggerDockHidden = useCallback((hidden: boolean) => {
    setDockHidden((prev) => {
      if (prev === hidden) return prev;
      if (fadeCleanupRef.current) window.clearTimeout(fadeCleanupRef.current);
      setDockFading(true);
      fadeCleanupRef.current = window.setTimeout(() => {
        setDockFading(false);
        fadeCleanupRef.current = null;
      }, DOCK_FADE_CLEANUP_MS);
      return hidden;
    });
  }, []);

  const canAutoHideDock = useCallback(() => {
    if (isMobile || immersiveOpen) return false;
    if (dockHoveringRef.current || dockInteractingRef.current) return false;
    const video = inlineVideoRef.current;
    return Boolean(video && !video.paused && !video.ended);
  }, [immersiveOpen, isMobile]);

  const scheduleIdleHide = useCallback(() => {
    cancelIdleHide();
    if (!canAutoHideDock()) return;
    idleTimerRef.current = window.setTimeout(() => {
      idleTimerRef.current = null;
      if (canAutoHideDock()) triggerDockHidden(true);
    }, IDLE_HIDE_MS);
  }, [canAutoHideDock, cancelIdleHide, triggerDockHidden]);

  const wakeDock = useCallback(() => {
    if (isMobile || immersiveOpen) return;
    cancelIdleHide();
    triggerDockHidden(false);
    scheduleIdleHide();
  }, [cancelIdleHide, immersiveOpen, isMobile, scheduleIdleHide, triggerDockHidden]);

  // Expose fade telemetry probe matching top50-trailers verification contract.
  useEffect(() => {
    const scope = window as unknown as {
      __segmentShortsFade?: () => { opacity: number; hidden: boolean };
    };
    scope.__segmentShortsFade = () => {
      const el = dockRef.current;
      const opacity = el ? Number(parseFloat(getComputedStyle(el).opacity || "1").toFixed(4)) : 1;
      return { opacity, hidden: dockHidden };
    };
    return () => {
      delete scope.__segmentShortsFade;
    };
  }, [dockHidden]);

  // Measure dock height into --ss-dock-h and sync rail prev/next button states.
  const syncRailNav = useCallback(() => {
    const rail = railRef.current;
    if (!rail || isMobile) {
      setCanScrollPrev(false);
      setCanScrollNext(false);
      return;
    }
    const maxScroll = Math.max(0, rail.scrollWidth - rail.clientWidth);
    setCanScrollPrev(rail.scrollLeft > 2);
    setCanScrollNext(rail.scrollLeft < maxScroll - 2 || hasMore);
  }, [hasMore, isMobile]);

  useEffect(() => {
    const dock = dockRef.current;
    const hero = heroRef.current;
    const rail = railRef.current;
    const updateMetrics = () => {
      if (dock && hero && !isMobile) {
        const h = dock.offsetHeight;
        if (h > 0) hero.style.setProperty("--ss-dock-h", `${h}px`);
      }
      syncRailNav();
    };
    updateMetrics();
    if (typeof ResizeObserver !== "function") return;
    const observer = new ResizeObserver(updateMetrics);
    if (dock) observer.observe(dock);
    if (rail) observer.observe(rail);
    return () => observer.disconnect();
  }, [isMobile, items.length, syncRailNav]);

  // Observe whether hero is scrolled into view so video auto-pauses when scrolling down to library rows.
  useEffect(() => {
    const node = heroRef.current;
    if (!node || typeof IntersectionObserver !== "function") return;
    const observer = new IntersectionObserver(
      ([entry]) => {
        setHeroVisible(Boolean(entry?.isIntersecting));
      },
      { threshold: 0.15 },
    );
    observer.observe(node);
    return () => observer.disconnect();
  }, [items.length]);

  const activeVideoRef = immersiveOpen ? modalVideoRef : inlineVideoRef;

  const attemptPlay = useCallback(
    (video: HTMLVideoElement) => {
      video.muted = muted;
      const attempt = video.play();
      if (!attempt || typeof attempt.catch !== "function") {
        setPlaying(!video.paused);
        return;
      }
      attempt
        .then(() => {
          setPlaying(true);
        })
        .catch((err: { name?: string }) => {
          if (err?.name === "AbortError") return;
          if (!muted && !preferredMuted) {
            setAutoplayMutedFallback(true);
            setMuted(true);
            video.muted = true;
            video
              .play()
              .then(() => setPlaying(true))
              .catch(() => setPlaying(false));
          } else {
            setPlaying(false);
          }
        });
    },
    [muted, preferredMuted],
  );

  // Sync playback on visibility, pause toggle, fullscreen transition, or clip switch.
  useEffect(() => {
    const video = activeVideoRef.current;
    const inactive = immersiveOpen ? inlineVideoRef.current : modalVideoRef.current;
    if (inactive && !inactive.paused) inactive.pause();
    if (!video || !current?.play.clip_url) return;

    const shouldPlay = !document.hidden && (immersiveOpen || heroVisible) && !userPaused;
    video.muted = muted;
    if (shouldPlay) {
      attemptPlay(video);
    } else {
      video.pause();
      setPlaying(false);
    }
  }, [activeVideoRef, attemptPlay, current?.id, current?.play.clip_url, heroVisible, immersiveOpen, muted, userPaused]);

  // Pause when tab hides, resume when tab returns.
  useEffect(() => {
    const onVisibility = () => {
      const video = activeVideoRef.current;
      if (!video) return;
      if (document.hidden) {
        video.pause();
        setPlaying(false);
      } else if (!userPaused && (immersiveOpen || heroVisible)) {
        attemptPlay(video);
      }
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, [activeVideoRef, attemptPlay, heroVisible, immersiveOpen, userPaused]);

  // Arm idle hide when video begins playing; cancel when paused.
  useEffect(() => {
    if (playing && !isMobile && !immersiveOpen) {
      scheduleIdleHide();
    } else {
      cancelIdleHide();
      if (!playing) triggerDockHidden(false);
    }
  }, [cancelIdleHide, immersiveOpen, isMobile, playing, scheduleIdleHide, triggerDockHidden]);

  // Restore sound on first user gesture if autoplay had to fall back to muted.
  useEffect(() => {
    if (!autoplayMutedFallback || preferredMuted) return;
    const restore = (event: Event) => {
      const target = event.target as HTMLElement | null;
      if (target?.closest?.("[data-ss-mute-btn]")) return;
      setAutoplayMutedFallback(false);
      setMuted(false);
      const video = activeVideoRef.current;
      if (video) {
        video.muted = false;
        if (video.paused && !userPaused && (immersiveOpen || heroVisible)) {
          video.play().catch(() => {});
        }
      }
    };
    window.addEventListener("pointerdown", restore, { capture: true, once: true });
    window.addEventListener("keydown", restore, { capture: true, once: true });
    return () => {
      window.removeEventListener("pointerdown", restore, { capture: true });
      window.removeEventListener("keydown", restore, { capture: true });
    };
  }, [activeVideoRef, autoplayMutedFallback, heroVisible, immersiveOpen, preferredMuted, userPaused]);

  // Cleanup timers on unmount.
  useEffect(() => {
    return () => {
      cancelIdleHide();
      if (fadeCleanupRef.current) window.clearTimeout(fadeCleanupRef.current);
      if (noticeTimerRef.current) window.clearTimeout(noticeTimerRef.current);
      if (fsHintTimerRef.current) window.clearTimeout(fsHintTimerRef.current);
      if (dockScrollTimerRef.current) window.clearTimeout(dockScrollTimerRef.current);
      refreshAbortRef.current?.abort();
    };
  }, [cancelIdleHide]);

  const handleSelectItem = useCallback(
    (item: ReelItem) => {
      setSelectedId(item.id);
      setUserPaused(false);
      wakeDock();
    },
    [wakeDock],
  );

  const handleEnded = useCallback(() => {
    if (!items.length || !current) return;
    const idx = items.findIndex((it) => it.id === current.id);
    const next = items[(idx + 1) % items.length];
    if (next) {
      setSelectedId(next.id);
      if (idx >= items.length - 4 && hasMore) void loadMore();
    }
  }, [current, hasMore, items, loadMore]);

  const handleTogglePlay = useCallback(() => {
    const video = activeVideoRef.current;
    if (!video) return;
    if (video.paused) {
      setUserPaused(false);
      attemptPlay(video);
    } else {
      setUserPaused(true);
      video.pause();
      setPlaying(false);
    }
    wakeDock();
  }, [activeVideoRef, attemptPlay, wakeDock]);

  const handleToggleMute = useCallback(() => {
    const video = activeVideoRef.current;
    if (autoplayMutedFallback) {
      setAutoplayMutedFallback(false);
      setPreferredMuted(false);
      setMuted(false);
      saveMutePref(false);
      if (video) video.muted = false;
    } else {
      const next = !muted;
      setPreferredMuted(next);
      setMuted(next);
      saveMutePref(next);
      if (video) video.muted = next;
    }
    wakeDock();
  }, [activeVideoRef, autoplayMutedFallback, muted, wakeDock]);

  const handleToggleFavorite = useCallback(async () => {
    if (!current || favPendingId === current.title.media_item_id) return;
    const mediaId = current.title.media_item_id;
    const prevFav = Boolean(current.title.favorite);
    const nextFav = !prevFav;
    setFavPendingId(mediaId);
    setItems((prev) =>
      prev.map((it) =>
        it.title.media_item_id === mediaId
          ? { ...it, title: { ...it.title, favorite: nextFav } }
          : it,
      ),
    );
    try {
      const res = await setFavoriteMark(mediaId, nextFav);
      setItems((prev) =>
        prev.map((it) =>
          it.title.media_item_id === mediaId
            ? { ...it, title: { ...it.title, favorite: res.is_favorite } }
            : it,
        ),
      );
      showNotice(res.is_favorite ? `已收藏《${current.title.name}》` : `已取消收藏《${current.title.name}》`);
    } catch (err) {
      setItems((prev) =>
        prev.map((it) =>
          it.title.media_item_id === mediaId
            ? { ...it, title: { ...it.title, favorite: prevFav } }
            : it,
        ),
      );
      showNotice(err instanceof Error ? err.message : "更新收藏失败", "error");
    } finally {
      setFavPendingId(null);
    }
  }, [current, favPendingId, showNotice]);

  // Explicit fullscreen portal (mobile & desktop).
  const closeImmersive = useCallback(() => {
    mobileNativeFsRef.current = false;
    showFsHint("");
    try {
      const orient = window.screen?.orientation as { unlock?: () => void } | undefined;
      orient?.unlock?.();
    } catch {
      // Ignore unsupported orientation unlock.
    }
    if (document.fullscreenElement) {
      document.exitFullscreen().catch(() => {});
    }
    setImmersiveOpen(false);
    setUserPaused(false);
  }, [showFsHint]);

  const openImmersive = useCallback(() => {
    if (!current) return;
    cancelIdleHide();
    triggerDockHidden(false);
    setImmersiveOpen(true);
    setUserPaused(false);
  }, [cancelIdleHide, current, triggerDockHidden]);

  useEffect(() => {
    if (!immersiveOpen) return;
    const prevOverflow = document.documentElement.style.overflow;
    document.documentElement.style.overflow = "hidden";

    const container = modalContainerRef.current;
    const lockLandscape = () => {
      try {
        const orient = window.screen?.orientation as { lock?: (mode: string) => Promise<void> } | undefined;
        orient?.lock?.("landscape")?.catch?.(() => {});
      } catch {
        // Ignore unsupported orientation lock.
      }
    };
    if (isMobile && container) {
      if (typeof container.requestFullscreen === "function" && document.fullscreenEnabled) {
        container
          .requestFullscreen()
          .then(() => {
            mobileNativeFsRef.current = true;
            lockLandscape();
          })
          .catch(() => {
            showFsHint("已进入全屏模式 · 横持设备或上滑可收起地址栏");
            lockLandscape();
          });
      } else {
        showFsHint("已进入全屏模式 · 横持设备或上滑可收起地址栏");
        lockLandscape();
      }
    }

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") closeImmersive();
    };
    const onFsChange = () => {
      if (!document.fullscreenElement && mobileNativeFsRef.current) {
        closeImmersive();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    document.addEventListener("fullscreenchange", onFsChange);
    return () => {
      document.documentElement.style.overflow = prevOverflow;
      window.removeEventListener("keydown", onKeyDown);
      document.removeEventListener("fullscreenchange", onFsChange);
    };
  }, [closeImmersive, immersiveOpen, isMobile, showFsHint]);

  const stepRail = useCallback(
    (direction: -1 | 1) => {
      const rail = railRef.current;
      if (!rail) return;
      wakeDock();
      const step = Math.max(320, Math.round(rail.clientWidth * 0.8));
      rail.scrollBy({ left: direction * step, behavior: "smooth" });
      if (direction > 0 && rail.scrollLeft + rail.clientWidth >= rail.scrollWidth - 400 && hasMore) {
        void loadMore();
      }
    },
    [hasMore, loadMore, wakeDock],
  );

  const handleRailScroll = useCallback(() => {
    dockInteractingRef.current = true;
    cancelIdleHide();
    triggerDockHidden(false);
    if (dockScrollTimerRef.current) window.clearTimeout(dockScrollTimerRef.current);
    dockScrollTimerRef.current = window.setTimeout(() => {
      dockScrollTimerRef.current = null;
      dockInteractingRef.current = false;
      scheduleIdleHide();
    }, 350);
    syncRailNav();
    const rail = railRef.current;
    if (rail && hasMore && rail.scrollLeft + rail.clientWidth >= rail.scrollWidth - 360) {
      void loadMore();
    }
  }, [cancelIdleHide, hasMore, loadMore, scheduleIdleHide, syncRailNav, triggerDockHidden]);

  const handleRailWheel = useCallback(
    (event: React.WheelEvent<HTMLDivElement>) => {
      if (isMobile) return;
      const rail = railRef.current;
      if (!rail) return;
      // Translate vertical wheel over the poster rail into horizontal scrolling, while leaving
      // vertical wheel outside the rail free to scroll down to the host library rows.
      if (Math.abs(event.deltaY) > Math.abs(event.deltaX) && event.deltaY !== 0) {
        const atStart = rail.scrollLeft <= 1 && event.deltaY < 0;
        const atEnd = rail.scrollLeft + rail.clientWidth >= rail.scrollWidth - 1 && event.deltaY > 0;
        if (!atStart && !atEnd) {
          event.preventDefault();
          rail.scrollLeft += event.deltaY;
          handleRailScroll();
        }
      }
    },
    [handleRailScroll, isMobile],
  );

  // --- Empty / Policy-gated states (compact banners so host library rows stay immediately reachable) ---
  if (loading) {
    return (
      <section className="ss-hero ss-hero--loading" aria-busy="true" data-testid="segment-shorts-hero">
        <div className="ss-loading-inner">
          <BrandLoader className="ss-loader" />
          <span>正在加载预切片段…</span>
        </div>
      </section>
    );
  }

  if (policy?.supported && !policy.effective) {
    if (!policy.allowed && !isAdmin) return null;
    return (
      <section className="ss-banner" data-testid="segment-shorts-policy-banner">
        <div className="ss-banner-body">
          <strong>{policy.allowed ? "你尚未开启个人「片段预切」偏好" : "服务端「片段预切」尚未开启"}</strong>
          <p>
            {policy.allowed
              ? "管理员已允许使用预切片段，但你的个人偏好默认为关闭。打开后即可在媒体库顶部直接沉浸式浏览预切片段。"
              : "开启「设置 → 播放 → 片段预切」后，服务端会离线切出 1080p 小片并在此处呈现。"}
          </p>
        </div>
        <a
          href={policy.allowed ? "/settings/profile" : "/settings/playback"}
          target="_top"
          className="ss-btn ss-btn-primary"
        >
          <GearIcon className="ss-btn-icon" />
          <span>{policy.allowed ? "去开启个人开关" : "去播放设置开启"}</span>
        </a>
      </section>
    );
  }

  if (error) {
    return (
      <section className="ss-banner" data-testid="segment-shorts-error">
        <div className="ss-banner-body">
          <strong>预切片段暂时无法加载</strong>
          <p>{error}</p>
        </div>
        <button type="button" className="ss-btn" onClick={() => void loadInitial(false)}>
          重试
        </button>
      </section>
    );
  }

  if (!items.length || !current) {
    if (progress && progress.total > 0 && progress.ready === 0) {
      return (
        <section className="ss-banner" data-testid="segment-shorts-preparing">
          <div className="ss-banner-body">
            <strong>片段正在后台预切中</strong>
            <p>{buildProgressText(progress, 0, false)}，切好首部后刷新即可沉浸播放。</p>
          </div>
          <button type="button" className="ss-btn" onClick={() => void loadInitial(true)}>
            刷新检查
          </button>
        </section>
      );
    }
    return null;
  }

  const clipSrc = current.play.clip_url ? resolveClipUrl(current.play.clip_url) : "";
  const posterArt = current.title.backdrop_url || current.cover_url || current.title.poster_url || "";
  const posterFallbackUrl = posterArt ? imageUrl(posterArt, { width: 1280 }) : "";
  const detailHref = `/library/${current.title.library_id}/item/${current.title.media_item_id}`;
  const isFav = Boolean(current.title.favorite);
  const metaLine = buildMetaLine(current);
  const overview = current.title.episode?.overview || current.title.overview || current.title.tagline || "";

  const muteLabel = autoplayMutedFallback
    ? "点击开启声音"
    : muted
      ? "取消静音"
      : "静音";

  const renderActionButtons = () => (
    <div className="ss-actions">
      <a
        href={detailHref}
        target="_top"
        className="ss-btn ss-btn-primary"
        data-testid="ss-detail-cta"
      >
        <InfoIcon className="ss-btn-icon" />
        <span>查看详情</span>
      </a>
      <button
        type="button"
        className={`ss-btn ${isFav ? "ss-btn-fav-active" : ""}`}
        onClick={() => void handleToggleFavorite()}
        disabled={favPendingId === current.title.media_item_id}
        aria-pressed={isFav}
      >
        <HeartIcon filled={isFav} />
        <span>{isFav ? "已收藏" : "收藏"}</span>
      </button>
    </div>
  );

  const renderControlBar = (inModal: boolean) => {
    // Mobile inline Hero: only show explicit "全屏观看" button (no pause/mute bar).
    if (!inModal && isMobile) {
      return (
        <div className="ss-controls ss-controls--mobile-fs">
          <button
            type="button"
            className="ss-btn"
            onClick={openImmersive}
            aria-label="全屏观看"
            data-testid="ss-expand-fullscreen"
          >
            <FullscreenIcon />
            <span>全屏观看</span>
          </button>
        </div>
      );
    }

    const groupHandlers =
      !inModal && !isMobile
        ? {
            onMouseEnter: () => {
              dockHoveringRef.current = true;
              cancelIdleHide();
              triggerDockHidden(false);
            },
            onMouseLeave: () => {
              dockHoveringRef.current = false;
              scheduleIdleHide();
            },
          }
        : undefined;

    return (
      <div className="ss-controls" data-testid="ss-controls-bar">
        <div
          className="ss-control-pill"
          role="group"
          aria-label="播放控制"
          data-testid="ss-control-pill"
          {...groupHandlers}
        >
          <button
            type="button"
            className="ss-control-btn"
            onClick={handleTogglePlay}
            aria-pressed={playing}
            aria-label={playing ? "暂停" : "播放"}
            title={playing ? "暂停" : "播放"}
          >
            {playing ? <PauseIcon /> : <PlayIcon className="ss-btn-icon" />}
            <span>{playing ? "暂停" : "播放"}</span>
          </button>
          <button
            type="button"
            className="ss-control-btn"
            data-ss-mute-btn="1"
            data-hint={autoplayMutedFallback ? "unmute" : undefined}
            onClick={handleToggleMute}
            aria-pressed={muted}
            aria-label={muteLabel}
            title={muteLabel}
          >
            {muted ? <VolumeOffIcon /> : <VolumeOnIcon />}
            <span>{muteLabel}</span>
          </button>
          {!inModal ? (
            <button
              type="button"
              className="ss-control-btn"
              onClick={openImmersive}
              aria-label="全屏观看"
              title="全屏观看"
              data-testid="ss-expand-fullscreen"
            >
              <FullscreenIcon />
              <span>全屏</span>
            </button>
          ) : (
            <button
              type="button"
              className="ss-control-btn"
              onClick={closeImmersive}
              aria-label="退出全屏"
              title="退出全屏"
              data-testid="ss-exit-fullscreen"
            >
              <ExitFullscreenIcon />
              <span>退出播放</span>
            </button>
          )}
          {!inModal && policy?.supported && (
            <a
              href="/settings/profile"
              target="_top"
              className="ss-control-btn ss-control-btn--icon"
              title="个人片段预切开关"
              aria-label="个人片段预切开关"
            >
              <GearIcon className="ss-btn-icon" />
            </a>
          )}
        </div>
      </div>
    );
  };

  const immersivePortal =
    immersiveOpen && typeof document !== "undefined"
      ? createPortal(
          <div
            ref={modalContainerRef}
            className="ss-immersive-modal"
            role="dialog"
            aria-modal="true"
            aria-label={current.title.name}
            data-testid="ss-immersive-modal"
          >
            <div className="ss-immersive-stage">
              <video
                ref={modalVideoRef}
                key={`modal-${current.id}`}
                src={clipSrc}
                poster={posterFallbackUrl || undefined}
                playsInline
                autoPlay
                muted={muted}
                preload="auto"
                onPlay={() => setPlaying(true)}
                onPause={() => setPlaying(false)}
                onEnded={handleEnded}
              />
            </div>
            {renderControlBar(true)}
            {fsHint && (
              <p className="ss-fs-hint" role="status">
                {fsHint}
              </p>
            )}
            <div className="ss-immersive-details">
              <div className="ss-heading-row">
                <div className="ss-heading-copy">
                  <h1>{current.title.name}</h1>
                  {metaLine && <p className="ss-meta">{metaLine}</p>}
                </div>
                {renderActionButtons()}
              </div>
              {overview && <p className="ss-summary">{overview}</p>}
            </div>
          </div>,
          document.body,
        )
      : null;

  return (
    <>
      <section
        ref={heroRef}
        className={`ss-hero ${heroHovered ? "ss-hero-hovered" : ""} ${dockHidden ? "ss-dock-is-hidden" : ""} ${dockFading ? "ss-dock-fading" : ""}`}
        aria-label="预切片段沉浸首屏"
        data-testid="segment-shorts-hero"
        onMouseEnter={() => {
          if (isMobile) return;
          setHeroHovered(true);
          wakeDock();
        }}
        onMouseLeave={() => {
          if (isMobile) return;
          setHeroHovered(false);
        }}
        onMouseMove={wakeDock}
        onPointerDown={wakeDock}
      >
        {/* Zero-displacement video stage */}
        <div className="ss-stage">
          {posterFallbackUrl && (
            <img
              src={posterFallbackUrl}
              alt=""
              aria-hidden="true"
              className="ss-stage-art"
            />
          )}
          {!immersiveOpen && clipSrc && (
            <video
              ref={inlineVideoRef}
              key={current.id}
              src={clipSrc}
              poster={posterFallbackUrl || undefined}
              playsInline
              autoPlay
              muted={muted}
              preload="auto"
              onPlay={() => setPlaying(true)}
              onPause={() => setPlaying(false)}
              onEnded={handleEnded}
            />
          )}
          <div className="ss-stage-vignette" aria-hidden="true" />
        </div>

        {/* Top-right controls (desktop overlay; mobile bar right below 16:9 stage) */}
        {renderControlBar(false)}

        {/* Current clip heading, overview & host actions */}
        <div className="ss-details">
          <div className="ss-heading-row">
            <div className="ss-heading-copy">
              <h1>{current.title.name}</h1>
              {metaLine && <p className="ss-meta">{metaLine}</p>}
            </div>
            {renderActionButtons()}
          </div>
          {overview && <p className="ss-summary">{overview}</p>}
        </div>

        {/* Single-row horizontal poster rail dock (pure opacity idle fade on desktop) */}
        <div
          ref={dockRef}
          className={`ss-dock ${dockHidden ? "ss-dock-hidden" : ""} ${dockFading ? "ss-dock-fading" : ""}`}
          onMouseEnter={() => {
            if (isMobile) return;
            dockHoveringRef.current = true;
            cancelIdleHide();
            triggerDockHidden(false);
          }}
          onMouseLeave={() => {
            if (isMobile) return;
            dockHoveringRef.current = false;
            scheduleIdleHide();
          }}
        >
          <div className="ss-dock-sheet">
            <div className="ss-dock-inner">
              <header className="ss-dock-header">
                <div className="ss-dock-title">
                  <h2>媒体库精彩片段</h2>
                  <p role="status">{buildProgressText(progress, items.length, loadingMore)}</p>
                </div>
                <div className="ss-dock-nav">
                  <button
                    type="button"
                    className="ss-btn ss-btn-sm"
                    onClick={() => void handleRefreshClips()}
                    disabled={refreshingClips}
                    data-testid="ss-refresh-clips"
                    title={`按需核验并分批补切/重切最近入库与过期片段（单批上限 ${RECUT_DEFAULT_BATCH} 部）`}
                  >
                    {refreshingClips ? "更新中…" : "更新片段"}
                  </button>
                  <button
                    type="button"
                    className="ss-btn ss-btn-sm"
                    onClick={() => void loadInitial(true)}
                    title="在新片池内随机换一批预切片段"
                  >
                    换一批
                  </button>
                  <button
                    type="button"
                    className="ss-btn ss-rail-nav"
                    aria-label="上一页片段"
                    disabled={!canScrollPrev}
                    onClick={() => stepRail(-1)}
                  >
                    <ChevronLeftIcon className="ss-btn-icon" />
                  </button>
                  <button
                    type="button"
                    className="ss-btn ss-rail-nav"
                    aria-label="下一页片段"
                    disabled={!canScrollNext}
                    onClick={() => stepRail(1)}
                  >
                    <ChevronRightIcon className="ss-btn-icon" />
                  </button>
                </div>
              </header>

              <div
                ref={railRef}
                className="ss-rail-viewport"
                role="region"
                aria-label="预切片段海报轨"
                onScroll={handleRailScroll}
                onWheel={handleRailWheel}
              >
                <div className="ss-rail-track">
                  {items.map((item) => {
                    const isSelected = item.id === current.id;
                    const cardPoster = item.title.poster_url || item.cover_url || item.title.backdrop_url || "";
                    const thumbUrl = cardPoster ? imageUrl(cardPoster, { width: 320 }) : "";
                    const clipDur = formatClipDuration(item.segment);
                    const subMeta = [
                      item.title.year ? String(item.title.year) : null,
                      item.title.episode ? `S${item.title.episode.season}E${item.title.episode.episode}` : null,
                      item.title.rating ? `★ ${item.title.rating.toFixed(1)}` : null,
                    ]
                      .filter(Boolean)
                      .join(" · ");

                    return (
                      <article
                        key={item.id}
                        className={`ss-card ${isSelected ? "ss-selected" : ""}`}
                        data-testid="ss-clip-card"
                        data-selected={isSelected ? "true" : "false"}
                        onClick={() => handleSelectItem(item)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault();
                            handleSelectItem(item);
                          }
                        }}
                        tabIndex={0}
                        role="button"
                        aria-pressed={isSelected}
                        aria-label={`原地播放《${item.title.name}》片段`}
                      >
                        <div className="ss-poster">
                          {thumbUrl ? (
                            <img src={thumbUrl} alt={item.title.name} loading="lazy" />
                          ) : (
                            <span className="ss-poster-fallback">{item.title.name}</span>
                          )}
                          {clipDur && <span className="ss-clip-badge">{clipDur}</span>}
                          {item.title.favorite && (
                            <span className="ss-fav-badge" aria-label="已收藏">
                              <BookmarkFillIcon className="ss-fav-badge-icon" />
                            </span>
                          )}
                          <div className="ss-poster-hover-overlay">
                            <span>{item.title.overview || item.title.tagline || subMeta || "点击原地播放片段"}</span>
                          </div>
                        </div>
                        <div className="ss-card-info">
                          <h3>{item.title.name}</h3>
                          <p className="ss-card-meta">{subMeta || "预切片段"}</p>
                        </div>
                      </article>
                    );
                  })}
                  {hasMore && (
                    <button
                      type="button"
                      className="ss-load-more-card"
                      onClick={() => void loadMore()}
                      disabled={loadingMore}
                    >
                      {loadingMore ? "加载中…" : "加载更多"}
                    </button>
                  )}
                </div>
              </div>
            </div>
          </div>
        </div>

        {notice && (
          <p className="ss-notice" data-tone={notice.tone} role="status">
            {notice.text}
          </p>
        )}
      </section>
      {immersivePortal}
    </>
  );
}
