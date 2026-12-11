"use strict";

const pluginAPI = "/api/v1/plugins/top50-trailers";
const subscriptionsAPI = "/api/v1/subscriptions";
const view = document.querySelector("#view");
const posterDock = document.querySelector("#poster-dock");
const railPrev = document.querySelector("#rail-prev");
const railNext = document.querySelector("#rail-next");
const heroStage = document.querySelector(".hero-stage");
const heroDetails = document.querySelector(".hero-details");
const notice = document.querySelector("#notice");
const hero = document.querySelector("#hero");
const heroHome = document.querySelector("#hero-home");
const immersive = document.querySelector("#immersive");
const subscribeDialog = document.querySelector("#subscribe-dialog");
const closePlayer = document.querySelector("#close-player");
const expandPlayer = document.querySelector("#expand-player");
const fullscreen = document.querySelector("#fullscreen");
const fsHint = document.querySelector("#fs-hint");
const togglePlay = document.querySelector("#toggle-play");
const toggleMute = document.querySelector("#toggle-mute");
const player = document.querySelector("#player");
const currentTitle = document.querySelector("#current-title");
const currentMeta = document.querySelector("#current-meta");
const currentOverview = document.querySelector("#current-overview");
const currentAction = document.querySelector("#current-action");
const cacheProgress = document.querySelector("#cache-progress");
const skeleton = view.firstElementChild.cloneNode(true);
const subscribed = new Map();

const currentYear = new Intl.DateTimeFormat("en", {
  timeZone: "Asia/Shanghai", year: "numeric",
}).format(new Date());
const MUTE_STORAGE_KEY = "top50-trailers.muted";
const IDLE_GRACE_MS = 400;
const IDLE_FADE_OUT_MS = 2600;
const IDLE_FADE_IN_MS = 340;
const mobileMedia = window.matchMedia("(max-width: 768px), (pointer: coarse)");
const reducedMotionMedia = window.matchMedia("(prefers-reduced-motion: reduce)");

function isMobileLayout() {
  return mobileMedia.matches;
}

function readMutePref() {
  try {
    const saved = window.localStorage.getItem(MUTE_STORAGE_KEY);
    if (saved === "1") return true;
    if (saved === "0") return false;
  } catch {
    // Ignore storage access errors in restricted browsing contexts.
  }
  return false;
}

function saveMutePref(value) {
  try {
    window.localStorage.setItem(MUTE_STORAGE_KEY, value ? "1" : "0");
  } catch {
    // Ignore storage write failures.
  }
}

let cached = new Set();
let failed = new Set();
let youtubePaused = false;
let precacheError = false;
let titles = [];
let current = null;
let preparation;
let homeSelection;
let returnTarget;
let heroVisible = false;
let userPaused = false;
let preferredMuted = readMutePref();
let autoplayMutedFallback = false;
let muted = preferredMuted;
let dockHidden = false;
let dockFadeProgress = 0;
let dockFadeTarget = 0;
let dockFadeRaf = null;
let dockFadeLastTs = 0;
let idleGraceTimer = null;
let dockInteracting = false;
let dockHovering = false;
let dockScrollTimer = null;
let dockJustWokeUntil = 0;
let fsHintTimer = null;
let mobileNativeFullscreen = false;

function isVideoPlaying() {
  const video = player.querySelector("video");
  return Boolean(video && !video.paused && !video.ended);
}

function smoothstep(t) {
  return t * t * (3 - 2 * t);
}

function applyDockFade(progress) {
  const clamped = Math.min(1, Math.max(0, progress));
  const eased = smoothstep(clamped);
  const opacity = 1 - eased;
  dockHidden = clamped >= 0.999;
  posterDock.dataset.fadeProgress = clamped.toFixed(4);
  const syncDetails = !isMobileLayout() && !immersive.open;
  if (reducedMotionMedia.matches) {
    const val = dockHidden ? "0" : "1";
    posterDock.style.opacity = val;
    posterDock.style.transform = "none";
    posterDock.style.pointerEvents = dockHidden ? "none" : "auto";
    posterDock.classList.toggle("dock-hidden", dockHidden);
    document.body.classList.toggle("dock-is-hidden", dockHidden);
    if (syncDetails) {
      heroDetails.style.opacity = val;
      heroDetails.style.transform = "none";
      heroDetails.style.pointerEvents = dockHidden ? "none" : "auto";
    } else {
      heroDetails.style.opacity = "";
      heroDetails.style.transform = "";
      heroDetails.style.pointerEvents = "";
    }
    return;
  }
  const opStr = opacity.toFixed(4);
  const translateY = 14 * eased;
  const scale = 1 - 0.015 * eased;
  const pointer = opacity < 0.05 ? "none" : "auto";
  posterDock.style.opacity = opStr;
  posterDock.style.transform = `translate3d(0, ${translateY.toFixed(2)}px, 0) scale(${scale.toFixed(4)})`;
  posterDock.style.pointerEvents = pointer;
  posterDock.classList.toggle("dock-hidden", dockHidden);
  document.body.classList.toggle("dock-is-hidden", dockHidden);
  if (syncDetails) {
    heroDetails.style.opacity = opStr;
    heroDetails.style.transform = `translate3d(0, ${translateY.toFixed(2)}px, 0)`;
    heroDetails.style.pointerEvents = pointer;
  } else {
    heroDetails.style.opacity = "";
    heroDetails.style.transform = "";
    heroDetails.style.pointerEvents = "";
  }
}

window.__top50Fade = () => ({
  progress: Number(dockFadeProgress.toFixed(4)),
  opacity: Number(parseFloat(posterDock.style.opacity || "1").toFixed(4)),
  hidden: dockHidden,
});

function stopDockFadeLoop() {
  if (dockFadeRaf !== null) {
    window.cancelAnimationFrame(dockFadeRaf);
    dockFadeRaf = null;
  }
}

function cancelIdleHide() {
  if (idleGraceTimer) {
    window.clearTimeout(idleGraceTimer);
    idleGraceTimer = null;
  }
}

function canAutoHideDock() {
  return !immersive.open && !subscribeDialog.open && !dockInteracting
    && !dockHovering && isVideoPlaying();
}

function tickDockFade(now) {
  const dt = Math.min(64, Math.max(0, now - dockFadeLastTs));
  dockFadeLastTs = now;
  if (dockFadeTarget === 1 && !canAutoHideDock()) {
    dockFadeTarget = 0;
  }
  if (dockFadeTarget === 1) {
    dockFadeProgress = Math.min(1, dockFadeProgress + dt / IDLE_FADE_OUT_MS);
  } else {
    dockFadeProgress = Math.max(0, dockFadeProgress - dt / IDLE_FADE_IN_MS);
  }
  applyDockFade(dockFadeProgress);
  if (Math.abs(dockFadeProgress - dockFadeTarget) > 0.0005) {
    dockFadeRaf = window.requestAnimationFrame(tickDockFade);
  } else {
    dockFadeProgress = dockFadeTarget;
    applyDockFade(dockFadeProgress);
    dockFadeRaf = null;
    if (dockFadeProgress === 0 && canAutoHideDock() && !idleGraceTimer) {
      scheduleIdleHide();
    }
  }
}

function startDockFadeLoop() {
  if (dockFadeRaf !== null) return;
  dockFadeLastTs = performance.now();
  dockFadeRaf = window.requestAnimationFrame(tickDockFade);
}

function scheduleIdleHide() {
  cancelIdleHide();
  if (!canAutoHideDock()) return;
  if (dockFadeProgress >= 1) return;
  idleGraceTimer = window.setTimeout(() => {
    idleGraceTimer = null;
    if (canAutoHideDock()) {
      dockFadeTarget = 1;
      startDockFadeLoop();
    }
  }, IDLE_GRACE_MS);
}

function wakeDock() {
  if (immersive.open) return;
  if (dockHidden || dockFadeProgress > 0.6) dockJustWokeUntil = performance.now() + 350;
  cancelIdleHide();
  dockFadeTarget = 0;
  if (dockFadeProgress > 0) {
    startDockFadeLoop();
  } else {
    scheduleIdleHide();
  }
}

function markDockScrolling() {
  dockInteracting = true;
  cancelIdleHide();
  if (!immersive.open) {
    dockFadeTarget = 0;
    if (dockFadeProgress > 0) startDockFadeLoop();
  }
  if (dockScrollTimer) window.clearTimeout(dockScrollTimer);
  dockScrollTimer = window.setTimeout(() => {
    dockScrollTimer = null;
    dockInteracting = false;
    scheduleIdleHide();
  }, 350);
}

function endDockInteraction() {
  dockInteracting = false;
  scheduleIdleHide();
}

function syncRailNav() {
  if (isMobileLayout()) {
    railPrev.disabled = railNext.disabled = true;
    return;
  }
  const maxScroll = Math.max(0, view.scrollWidth - view.clientWidth);
  railPrev.disabled = view.scrollLeft <= 2;
  railNext.disabled = view.scrollLeft >= maxScroll - 2;
}

function syncDockMetrics() {
  if (!isMobileLayout()) {
    const width = view.clientWidth;
    if (width > 0) {
      const gap = 14;
      const minCard = 160;
      const cols = Math.max(2, Math.floor((width + gap) / (minCard + gap)));
      const cardW = (width - gap * (cols - 1)) / cols;
      document.documentElement.style.setProperty("--rail-gap", `${gap}px`);
      document.documentElement.style.setProperty("--rail-card-w", `${cardW}px`);
      view.dataset.cols = String(cols);
    }
    const dockH = posterDock.offsetHeight;
    if (dockH > 0) {
      document.documentElement.style.setProperty("--dock-h", `${dockH}px`);
    }
  } else {
    view.dataset.cols = "2";
  }
  applyDockFade(dockFadeProgress);
  syncRailNav();
}

function stepRail(direction) {
  if (isMobileLayout()) return;
  wakeDock();
  markDockScrolling();
  const cols = Number(view.dataset.cols || 6);
  const gap = 14;
  const cardW = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--rail-card-w")) || 164;
  const pageStep = cols * (cardW + gap);
  view.scrollBy({
    left: direction * pageStep,
    behavior: reducedMotionMedia.matches ? "auto" : "smooth",
  });
}

function syncLayoutControls() {
  expandPlayer.hidden = immersive.open;
  syncDockMetrics();
}

function syncPlayback() {
  const video = player.querySelector("video");
  togglePlay.disabled = toggleMute.disabled = !video;
  const playing = Boolean(video && !video.paused);
  togglePlay.textContent = playing ? "暂停" : "播放";
  togglePlay.setAttribute("aria-pressed", String(playing));
  if (autoplayMutedFallback) {
    toggleMute.textContent = "点击开启声音";
    toggleMute.dataset.hint = "unmute";
  } else {
    toggleMute.textContent = muted ? "取消静音" : "静音";
    delete toggleMute.dataset.hint;
  }
  toggleMute.setAttribute("aria-pressed", String(muted));
  syncLayoutControls();
  // Never wake a hidden dock on video events; only arm grace timer when playback starts.
  if (playing) {
    if (!dockHidden && dockFadeTarget === 0 && !idleGraceTimer && canAutoHideDock()) {
      scheduleIdleHide();
    }
  } else {
    cancelIdleHide();
    if (dockFadeTarget === 1) {
      dockFadeTarget = 0;
      startDockFadeLoop();
    }
  }
}

function attemptPlay(video) {
  video.muted = muted;
  const attempt = video.play();
  if (!attempt || typeof attempt.catch !== "function") {
    syncPlayback();
    return;
  }
  attempt.then(syncPlayback).catch(error => {
    if (error?.name === "AbortError" || player.querySelector("video") !== video) return;
    if (!muted && !preferredMuted) {
      autoplayMutedFallback = true;
      muted = true;
      video.muted = true;
      syncPlayback();
      video.play().then(syncPlayback).catch(syncPlayback);
    } else {
      syncPlayback();
    }
  });
}

function updatePlayback() {
  const visible = !document.hidden && (immersive.open || heroVisible);
  const video = player.querySelector("video");
  if (video) {
    video.muted = muted;
    if (visible && !userPaused) {
      attemptPlay(video);
    } else {
      video.pause();
      syncPlayback();
    }
  } else if (visible && current && !preparation) {
    play(current);
  }
}

let lastViewportWidth = window.innerWidth;

function handleViewportChange(force = false) {
  const width = window.innerWidth;
  if (!force && isMobileLayout() && Math.abs(width - lastViewportWidth) < 2) return;
  lastViewportWidth = width;
  syncDockMetrics();
}

syncDockMetrics();
if (typeof ResizeObserver === "function") {
  const dockObserver = new ResizeObserver(() => syncDockMetrics());
  dockObserver.observe(posterDock);
  dockObserver.observe(view);
}
window.addEventListener("resize", () => handleViewportChange());
window.addEventListener("orientationchange", () => window.setTimeout(() => handleViewportChange(true), 120));
window.visualViewport?.addEventListener("resize", () => handleViewportChange());

railPrev.addEventListener("click", () => stepRail(-1));
railNext.addEventListener("click", () => stepRail(1));
view.addEventListener("scroll", () => {
  markDockScrolling();
  syncRailNav();
}, {passive: true});
posterDock.addEventListener("scroll", () => {
  markDockScrolling();
}, {passive: true});

document.addEventListener("mousemove", () => {
  if (immersive.open) return;
  wakeDock();
}, {capture: true, passive: true});
for (const evt of ["pointerdown", "touchstart", "keydown"]) {
  document.addEventListener(evt, wakeDock, {capture: true, passive: true});
}
posterDock.addEventListener("mouseenter", () => {
  if (isMobileLayout()) return;
  dockHovering = true;
  cancelIdleHide();
  dockFadeTarget = 0;
  if (dockFadeProgress > 0) startDockFadeLoop();
});
posterDock.addEventListener("mouseleave", () => {
  if (isMobileLayout()) return;
  dockHovering = false;
  scheduleIdleHide();
});
for (const container of [posterDock, view]) {
  container.addEventListener("pointerdown", () => {
    dockInteracting = true;
    cancelIdleHide();
  }, {passive: true});
  container.addEventListener("touchstart", () => {
    dockInteracting = true;
    cancelIdleHide();
  }, {passive: true});
}
for (const evt of ["pointerup", "pointercancel", "touchend", "touchcancel"]) {
  document.addEventListener(evt, () => {
    if (dockInteracting && !dockScrollTimer) endDockInteraction();
  }, {capture: true, passive: true});
}

// Desktop: translate vertical wheel anywhere into horizontal rail scrolling & wake dock.
document.addEventListener("wheel", event => {
  if (immersive.open || subscribeDialog.open) return;
  wakeDock();
  if (isMobileLayout()) return;
  if (Math.abs(event.deltaY) >= Math.abs(event.deltaX) && event.deltaY !== 0) {
    markDockScrolling();
    view.scrollLeft += event.deltaY;
    syncRailNav();
    event.preventDefault();
  }
}, {passive: false});

// Mobile: allow dragging vertically from the fixed top Hero area to scroll the poster dock.
let heroTouchY = null;
heroHome.addEventListener("touchstart", event => {
  if (immersive.open || !isMobileLayout() || event.touches.length !== 1) return;
  if (event.target.closest("button, a, input, select")) return;
  wakeDock();
  dockInteracting = true;
  cancelIdleHide();
  heroTouchY = event.touches[0].clientY;
}, {passive: true});
heroHome.addEventListener("touchmove", event => {
  if (heroTouchY === null || !isMobileLayout() || event.touches.length !== 1) return;
  const y = event.touches[0].clientY;
  const dy = heroTouchY - y;
  heroTouchY = y;
  if (Math.abs(dy) > 0) {
    markDockScrolling();
    posterDock.scrollTop += dy;
    event.preventDefault();
  }
}, {passive: false});
heroHome.addEventListener("touchend", () => {
  if (heroTouchY !== null) {
    heroTouchY = null;
    endDockInteraction();
  }
}, {passive: true});
heroHome.addEventListener("touchcancel", () => {
  if (heroTouchY !== null) {
    heroTouchY = null;
    endDockInteraction();
  }
}, {passive: true});

new IntersectionObserver(([entry]) => {
  heroVisible = entry.isIntersecting;
  updatePlayback();
}, {threshold: 0.12}).observe(heroStage);
document.addEventListener("visibilitychange", updatePlayback);
mobileMedia.addEventListener("change", () => {
  handleViewportChange(true);
  syncLayoutControls();
});
syncLayoutControls();

function restoreSoundOnInteraction(event) {
  if (!autoplayMutedFallback || preferredMuted) return;
  if (event?.target?.closest?.("#toggle-mute")) return;
  autoplayMutedFallback = false;
  muted = false;
  const video = player.querySelector("video");
  if (video) {
    video.muted = false;
    const visible = !document.hidden && (immersive.open || heroVisible);
    if (video.paused && !userPaused && visible) {
      video.play().then(syncPlayback).catch(syncPlayback);
    }
  }
  syncPlayback();
}
for (const eventName of ["pointerdown", "keydown"]) {
  document.addEventListener(eventName, restoreSoundOnInteraction, {capture: true});
}

togglePlay.addEventListener("click", () => {
  const video = player.querySelector("video");
  if (!video) return;
  userPaused = !video.paused;
  updatePlayback();
});
toggleMute.addEventListener("click", () => {
  const video = player.querySelector("video");
  if (!video) return;
  if (autoplayMutedFallback) {
    autoplayMutedFallback = false;
    preferredMuted = false;
    muted = false;
  } else {
    preferredMuted = !muted;
    muted = preferredMuted;
  }
  saveMutePref(preferredMuted);
  video.muted = muted;
  updatePlayback();
  syncPlayback();
});
expandPlayer.addEventListener("click", () => {
  if (!current || immersive.open) return;
  const index = titles.indexOf(current);
  openPlayer(current, index >= 0 ? index : 0, expandPlayer);
});

function enterHostFullscreen(frame) {
  const restores = [];
  if (!frame) return restores;
  const save = node => restores.push([node, node.getAttribute("style")]);
  save(frame);
  Object.assign(frame.style, {
    position: "fixed",
    inset: "0",
    width: "100vw",
    height: "100vh",
    maxWidth: "none",
    maxHeight: "none",
    margin: "0",
    border: "0",
    zIndex: "2147483647",
    background: "#000",
  });
  frame.style.height = "100dvh";
  try {
    // Elevate stacking ancestors (e.g. host .app-shell z-10) above sibling mobile tab bars.
    const parentView = frame.ownerDocument.defaultView;
    const root = frame.ownerDocument.documentElement;
    for (let node = frame.parentElement; node && node !== root; node = node.parentElement) {
      const style = parentView?.getComputedStyle(node);
      if (!style) continue;
      const liftsStack = style.zIndex !== "auto" || style.isolation === "isolate"
        || node.classList.contains("app-shell");
      const trapsFixed = style.transform !== "none" || style.filter !== "none"
        || style.perspective !== "none" || style.backdropFilter !== "none"
        || style.contain !== "none";
      if (liftsStack || trapsFixed) {
        save(node);
        if (liftsStack) node.style.zIndex = "2147483647";
        if (trapsFixed) {
          node.style.transform = "none";
          node.style.filter = "none";
          node.style.perspective = "none";
          node.style.backdropFilter = "none";
          node.style.contain = "none";
        }
      }
    }
  } catch {
    // Ignore cross-origin parent access errors.
  }
  return restores;
}

function exitHostFullscreen(restores) {
  if (!restores) return;
  for (let i = restores.length - 1; i >= 0; i -= 1) {
    const [node, style] = restores[i];
    if (style === null) node.removeAttribute("style");
    else node.setAttribute("style", style);
  }
}

function showFsHint(message) {
  if (fsHintTimer) window.clearTimeout(fsHintTimer);
  fsHint.textContent = message;
  fsHint.hidden = !message;
  if (message) {
    fsHintTimer = window.setTimeout(() => {
      fsHint.hidden = true;
      fsHintTimer = null;
    }, 3500);
  }
}

function unlockOrientation() {
  try {
    window.screen?.orientation?.unlock?.();
  } catch {
    // Ignore browsers without screen orientation lock support.
  }
}

function lockLandscapeInFullscreen() {
  if (!immersive.open) return;
  try {
    const attempt = window.screen?.orientation?.lock?.("landscape");
    if (attempt && typeof attempt.catch === "function") attempt.catch(() => {});
  } catch {
    // Ignore unsupported orientation locks (e.g. iOS Safari / desktop).
  }
}

function openPlayer(movie, index, trigger) {
  if (immersive.open) return;
  cancelIdleHide();
  stopDockFadeLoop();
  dockFadeTarget = 0;
  dockFadeProgress = 0;
  heroDetails.style.opacity = "";
  heroDetails.style.transform = "";
  heroDetails.style.pointerEvents = "";
  const mobile = isMobileLayout();
  const frame = window.frameElement;
  const scrollLeft = view.scrollLeft;
  const scrollTop = posterDock.scrollTop;
  // MovieClaw embeds plugin apps in a same-origin iframe beside its navigation.
  const restores = enterHostFullscreen(frame);
  let pushedHistory = false;
  try {
    if (!window.history.state?.top50Fullscreen) {
      window.history.pushState({top50Fullscreen: true}, "");
      pushedHistory = true;
    }
  } catch {
    // Ignore restricted history APIs.
  }
  mobileNativeFullscreen = false;
  returnTarget = {trigger, scrollLeft, scrollTop, restores, pushedHistory, mobile};
  immersive.append(hero);
  expandPlayer.hidden = true;
  closePlayer.hidden = false;
  fullscreen.hidden = mobile || !document.fullscreenEnabled;
  immersive.showModal();
  document.documentElement.classList.add("playback-open");
  selectMovie(movie, index);
  userPaused = false;
  updatePlayback();
  if (mobile) {
    const requestFs = immersive.requestFullscreen || document.documentElement.requestFullscreen;
    if (typeof requestFs === "function" && document.fullscreenEnabled) {
      Promise.resolve(requestFs.call(immersive)).then(() => {
        if (!immersive.open) return;
        mobileNativeFullscreen = true;
        lockLandscapeInFullscreen();
      }).catch(() => {
        if (!immersive.open) return;
        showFsHint("已进入全屏模式 · 横持设备或上滑可收起地址栏");
        lockLandscapeInFullscreen();
      });
    } else {
      // iOS Safari fallback: pseudo-fullscreen fixed viewport + address-bar hint.
      showFsHint("已进入全屏模式 · 横持设备或上滑可收起地址栏");
      lockLandscapeInFullscreen();
    }
  }
  closePlayer.focus({preventScroll: true});
}

function restorePlayer(fromPopstate = false) {
  if (!returnTarget) return;
  const {trigger, scrollLeft, scrollTop, restores, pushedHistory} = returnTarget;
  returnTarget = null;
  mobileNativeFullscreen = false;
  showFsHint("");
  unlockOrientation();
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  heroHome.append(hero);
  closePlayer.hidden = fullscreen.hidden = true;
  expandPlayer.hidden = false;
  document.documentElement.classList.remove("playback-open");
  exitHostFullscreen(restores);
  if (pushedHistory && !fromPopstate && window.history.state?.top50Fullscreen) {
    try {
      window.history.back();
    } catch {
      // Ignore history navigation errors.
    }
  }
  void document.documentElement.offsetHeight;
  syncDockMetrics();
  view.scrollLeft = scrollLeft ?? 0;
  posterDock.scrollTop = scrollTop ?? 0;
  syncRailNav();
  trigger?.focus?.({preventScroll: true});
  window.requestAnimationFrame(() => {
    if (Math.abs(view.scrollLeft - (scrollLeft ?? 0)) > 1) {
      view.scrollLeft = scrollLeft ?? 0;
    }
    if (Math.abs(posterDock.scrollTop - (scrollTop ?? 0)) > 1) {
      posterDock.scrollTop = scrollTop ?? 0;
    }
    syncRailNav();
    if (!immersive.open) trigger?.focus?.({preventScroll: true});
  });
  const bounds = heroStage.getBoundingClientRect();
  heroVisible = bounds.height > 0 && bounds.bottom > 0 && bounds.top < window.innerHeight;
  userPaused = false;
  if (homeSelection) selectMovie(...homeSelection);
  updatePlayback();
  wakeDock();
}

closePlayer.addEventListener("click", () => {
  immersive.close();
  restorePlayer();
});
fullscreen.addEventListener("click", async () => {
  try {
    if (document.fullscreenElement) {
      unlockOrientation();
      await document.exitFullscreen();
    } else {
      await document.documentElement.requestFullscreen();
      lockLandscapeInFullscreen();
    }
  } catch {
    fullscreen.hidden = true;
  }
});
document.addEventListener("fullscreenchange", () => {
  const active = Boolean(document.fullscreenElement);
  fullscreen.textContent = active ? "退出全屏" : "全屏";
  if (active && !immersive.open) {
    // Guard against unexpected browser/host fullscreen outside explicit fullscreen mode.
    unlockOrientation();
    document.exitFullscreen().catch(() => {});
  } else if (!active && immersive.open && mobileNativeFullscreen) {
    mobileNativeFullscreen = false;
    immersive.close();
    restorePlayer();
  }
});
window.addEventListener("popstate", () => {
  if (immersive.open) {
    immersive.close();
    restorePlayer(true);
  }
});
window.addEventListener("pagehide", () => {
  unlockOrientation();
  if (returnTarget?.restores) {
    exitHostFullscreen(returnTarget.restores);
    returnTarget.restores = null;
  }
});
immersive.addEventListener("cancel", () => restorePlayer());
immersive.addEventListener("close", () => restorePlayer());
let noticeTimer;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (className) node.className = className;
  return node;
}

async function request(url, options) {
  const response = await fetch(url, options);
  const result = await response.json().catch(() => ({}));
  if (!response.ok || result.success === false) {
    const detail = typeof result.detail === "string" && result.detail;
    throw new Error(detail || result.message || `请求失败（${response.status}）`);
  }
  return result.data ?? result;
}

function feedback(message, error = false) {
  window.clearTimeout(noticeTimer);
  notice.dataset.tone = error ? "error" : "info";
  notice.textContent = message;
  if (message) noticeTimer = window.setTimeout(() => { notice.textContent = ""; }, 5000);
}

function subscriptionIcon(done) {
  const namespace = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(namespace, "svg");
  const path = document.createElementNS(namespace, "path");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("fill", "none");
  icon.setAttribute("stroke", "currentColor");
  icon.setAttribute("stroke-width", "1.8");
  icon.setAttribute("stroke-linecap", "round");
  icon.setAttribute("stroke-linejoin", "round");
  icon.setAttribute("aria-hidden", "true");
  path.setAttribute("d", done ? "M5 12.5l4 4 10-10" : "M12 5v14M5 12h14");
  icon.append(path);
  return icon;
}

function updateButtons() {
  for (const link of document.querySelectorAll("[data-subscribe]")) {
    const id = subscribed.get(link.dataset.subscribe);
    const done = id !== undefined;
    link.href = done ? `/subscriptions/${id}` : "#subscribe-dialog";
    link.classList.toggle("btn-accent", !done);
    link.classList.toggle("media-cta", !done);
    link.dataset.state = done ? "subscribed" : "available";
    link.title = done ? "管理订阅" : "打开预告片榜单的订阅选项";
    link.replaceChildren(subscriptionIcon(done), document.createTextNode(done ? "已订阅" : "订阅影片"));
  }
}

function subscribeButton(movie) {
  const link = element("a", "", "subscribe");
  link.target = "_top";
  link.dataset.subscribe = movie.title_ref;
  link.addEventListener("click", event => {
    if (!subscribed.has(movie.title_ref)) {
      event.preventDefault();
      openSubscription(movie);
    }
  });
  return link;
}

const dialog = subscribeDialog;
const form = document.querySelector("#subscribe-form");
const library = document.querySelector("#subscription-library");
const quality = document.querySelector("#subscription-quality");
const libraryField = document.querySelector("#library-field");
const qualityField = document.querySelector("#quality-field");
const subscriptionStatus = document.querySelector("#subscribe-status");
const confirmSubscription = document.querySelector("#subscription-confirm");
const closeSubscription = document.querySelector("#subscription-cancel");
const manageSubscription = document.querySelector("#subscription-manage");
let subscriptionTarget;
let submitting = false;

function showManage(id) {
  manageSubscription.href = `/subscriptions/${id}`;
  manageSubscription.hidden = false;
  confirmSubscription.hidden = true;
}

async function openSubscription(movie) {
  const target = {movie, kind: movie.title_ref.split(":")[1]};
  subscriptionTarget = target;
  document.querySelector("#subscribe-movie").textContent = movie.title;
  libraryField.hidden = qualityField.hidden = manageSubscription.hidden = confirmSubscription.hidden = true;
  library.replaceChildren();
  quality.value = "";
  subscriptionStatus.textContent = "正在读取订阅选项…";
  cancelIdleHide();
  dialog.showModal();
  try {
    const [preview, session] = await Promise.all([
      request(`${subscriptionsAPI}/title-preview`, {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({title_ref: movie.title_ref}),
      }),
      request("/api/v1/auth/me"),
    ]);
    if (subscriptionTarget !== target) return;
    if (preview.existing_subscription_id != null) {
      subscribed.set(movie.title_ref, preview.existing_subscription_id);
      updateButtons();
      subscriptionStatus.textContent = "这部影片已订阅。";
      showManage(preview.existing_subscription_id);
      return;
    }
    if (preview.status !== "ready") throw new Error("宿主未能确认这个影片条目。");
    const admin = session.role === "admin";
    if (admin) {
      const libraries = await request(`/api/v1/libraries?scope=all&kind=${target.kind}`);
      if (subscriptionTarget !== target) return;
      library.add(new Option("按宿主规则选库", ""));
      for (const option of libraries) library.add(new Option(option.name, option.id));
      libraryField.hidden = false;
    }
    target.smart = preview.smart?.configured ? preview.smart : null;
    qualityField.hidden = !(admin && target.smart?.can_edit);
    subscriptionStatus.textContent = !admin ? "将按宿主规则选库和画质。" :
      qualityField.hidden ? "画质沿用宿主订阅规则。" : "";
    if (target.kind === "tv") subscriptionStatus.textContent += " 本次订阅将追踪未来播出的新集。";
    confirmSubscription.hidden = false;
  } catch (error) {
    if (subscriptionTarget === target) subscriptionStatus.textContent = error.message;
  }
}

closeSubscription.addEventListener("click", () => dialog.close());
dialog.addEventListener("cancel", event => {
  if (submitting) event.preventDefault();
});
dialog.addEventListener("close", () => {
  if (!dialog.open) {
    subscriptionTarget = null;
    scheduleIdleHide();
  }
});
form.addEventListener("submit", async event => {
  event.preventDefault();
  if (!subscriptionTarget || submitting || confirmSubscription.hidden) return;
  const {movie, smart, kind} = subscriptionTarget;
  const payload = {title_ref: movie.title_ref};
  if (kind === "tv") payload.follow_future = true;
  if (!libraryField.hidden && library.value) payload.library_id = Number(library.value);
  if (smart) {
    payload.selection_mode = "smart";
    payload.smart_profile_revision = smart.profile_revision;
    if (smart.can_edit) {
      payload.smart_memory_revision = smart.memory_revision;
      if (!qualityField.hidden && quality.value) {
        payload.smart_resolution = quality.value;
        payload.smart_scope = "only";
      }
    }
  }
  submitting = true;
  closeSubscription.disabled = confirmSubscription.disabled = true;
  subscriptionStatus.textContent = "正在创建订阅…";
  try {
    const {subscription} = await request(subscriptionsAPI, {
      method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
    });
    subscribed.set(movie.title_ref, subscription.id);
    updateButtons();
    const jobs = subscription.wanted.map(row => row.wanted_id ?? row.id).filter(Number.isInteger);
    subscriptionStatus.textContent = `订阅 #${subscription.id} 已保存。` +
      (jobs.length ? `追踪工单 #${jobs.join("、#")}。` : "宿主未返回追踪工单。");
    showManage(subscription.id);
  } catch (error) {
    subscriptionStatus.textContent = error.message;
  } finally {
    submitting = false;
    closeSubscription.disabled = confirmSubscription.disabled = false;
  }
});

function metadata(movie) {
  return [movie.channel, `${new Intl.NumberFormat("zh-CN").format(movie.view_count ?? 0)} 次播放`]
    .filter(Boolean).join(" · ");
}

function releaseDate(movie) {
  const date = /^(\d{4})-(\d{2})-(\d{2})$/.exec(movie.release_date || "");
  if (!date) return "待定";
  const [, year, month, day] = date;
  return `${year === currentYear ? "" : `${year}年`}${Number(month)}月${Number(day)}日`;
}

function unavailable(id) {
  return !cached.has(id) && (youtubePaused || failed.has(id));
}

function updateCacheBadges() {
  for (const card of view.querySelectorAll(".card")) {
    const id = card.dataset.movieId;
    const ready = cached.has(id);
    const missing = !ready && (unavailable(id) || precacheError);
    const poster = card.querySelector(".poster");
    const title = card.querySelector("h2 a").textContent;
    poster.setAttribute("aria-label", missing ? `查看《${title}》资料，预告暂不可播` : `播放《${title}》预告片`);
    poster.querySelector(".poster-label").textContent = ready ? "播放预告" : missing ? "暂不可播" : "待缓存";
    const badge = card.querySelector(".cache-badge");
    badge.hidden = !ready && !missing;
    badge.textContent = ready ? "已缓存" : "暂不可播";
  }
}

function applyCacheStatus(status) {
  cached = new Set(status.cached_ids.map(String));
  failed = new Set((status.failed_ids || []).map(String));
  youtubePaused = status.youtube_retry_after > 0;
  precacheError = status.phase === "error" && status.active === 0;
  updateCacheBadges();
}

const FIRST_PAGE_SIZE = 12;
const perfState = {
  assets_bytes: null,
  assets_ms: null,
  ranking_api_ms: null,
  ranking_source: null,
  cards10_ms: null,
  video_prepare_ms: null,
  video_first_frame_ms: null,
  first_screen_ms: null,
  viewport_w: window.innerWidth,
  viewport_h: window.innerHeight,
};
window.__top50Perf = perfState;
let perfReported = false;
let perfFallbackTimer = null;

function collectAssetPerf() {
  const entries = performance.getEntriesByType?.("resource") || [];
  let bytes = 0;
  let maxEnd = 0;
  let minStart = Infinity;
  for (const entry of entries) {
    if (!entry.name.includes("/top50-trailers/assets/") && !entry.name.includes("/top50-trailers/web/")) {
      continue;
    }
    bytes += entry.transferSize || entry.encodedBodySize || 0;
    if (entry.startTime < minStart) minStart = entry.startTime;
    if (entry.responseEnd > maxEnd) maxEnd = entry.responseEnd;
  }
  perfState.assets_bytes = bytes;
  perfState.assets_ms = Number.isFinite(minStart) ? Math.round((maxEnd - minStart) * 10) / 10 : 0;
}

function flushClientPerf(force = false) {
  if (perfReported) return;
  if (!force && (perfState.cards10_ms === null || perfState.video_first_frame_ms === null)) return;
  perfReported = true;
  if (perfFallbackTimer) window.clearTimeout(perfFallbackTimer);
  collectAssetPerf();
  const ready = [perfState.cards10_ms, perfState.video_first_frame_ms].filter(v => typeof v === "number");
  if (ready.length) perfState.first_screen_ms = Math.round(Math.max(...ready) * 10) / 10;
  fetch(`${pluginAPI}/perf/client`, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(perfState),
    keepalive: true,
  }).catch(() => {});
}

let pollTimer = null;
let rankingGrid = null;
let loadMoreSentinel = null;
let loadMoreObserver = null;
let totalTitles = 0;
let hasMoreTitles = false;
let loadingMore = false;

function renderCacheProgress(status) {
  const progress = [`已缓存 ${cached.size}/${status.total}`];
  let delay = 12000;
  if (youtubePaused) progress.push("YouTube 新下载暂缓");
  if (status.active > 0) {
    progress.push(`正在下载 ${status.active} 部 · 处理至第 ${status.position} 部`);
    delay = 3000;
  } else if (status.phase === "checking") {
    progress.push(`正在检查第 ${status.position} 部`);
    delay = 3000;
  } else if (status.phase === "quota") {
    progress.push("缓存配额不足");
  } else if (status.phase === "waiting") {
    progress.push("夜间继续");
  } else if (status.phase === "disabled") {
    progress.push("后台预缓存已关闭");
  } else if (status.phase === "error") {
    progress.push("本轮更新失败");
  }
  if (status.unavailable) progress.push(`${status.unavailable} 部暂无预告片`);
  if (status.skipped) progress.push(`暂缓 ${status.skipped} 部`);
  const label = progress.join(" · ");
  if (cacheProgress.textContent !== label) cacheProgress.textContent = label;
  return delay;
}

function scheduleCachePoll(delay) {
  if (pollTimer) window.clearTimeout(pollTimer);
  pollTimer = window.setTimeout(pollCache, delay);
}

async function pollCache() {
  let delay = 12000;
  try {
    const status = await request(`${pluginAPI}/cache/status`);
    applyCacheStatus(status);
    delay = renderCacheProgress(status);
  } catch {
    cacheProgress.textContent = "暂时无法读取缓存进度";
  }
  scheduleCachePoll(delay);
}

function imageURL(url, width) {
  return `/api/v1/images/proxy?w=${width}&url=${encodeURIComponent(url)}`;
}

function selectInPlace(movie, index) {
  if (performance.now() < dockJustWokeUntil) return;
  homeSelection = [movie, index];
  heroVisible = true;
  if (current === movie) {
    userPaused = false;
    updatePlayback();
    return;
  }
  selectMovie(movie, index);
}

function card(movie, index) {
  const article = element("article", "", "card");
  article.dataset.movieId = movie.cache_id;
  const select = event => {
    event.preventDefault();
    selectInPlace(movie, index);
  };
  const link = element("a", "", "poster");
  link.href = `#movie-${movie.cache_id}`;
  link.addEventListener("click", select);
  link.setAttribute("aria-label", `播放《${movie.title}》预告片`);
  link.append(element("span", "待缓存", "poster-label"));
  if (movie.poster_url) {
    const image = element("img");
    image.src = imageURL(movie.poster_url, 360);
    image.alt = "";
    image.decoding = "async";
    if (index >= 6) image.loading = "lazy";
    image.addEventListener("error", () => image.remove(), {once: true});
    link.append(image);
  }
  const cachedBadge = element("span", "已缓存", "cache-badge");
  cachedBadge.hidden = !cached.has(movie.cache_id);
  link.append(cachedBadge);
  const hoverOverlay = element("div", "", "poster-hover-overlay");
  hoverOverlay.setAttribute("aria-hidden", "true");
  hoverOverlay.append(element("span", movie.overview || "点击播放预告"));
  link.append(hoverOverlay);
  const info = element("div", "", "card-info");
  const title = element("h2");
  const titleLink = element("a", movie.title);
  titleLink.href = link.href;
  titleLink.title = movie.title;
  titleLink.addEventListener("click", select);
  article.addEventListener("click", event => {
    if (!event.target.closest("a, button")) select(event);
  });
  title.append(titleLink);
  const meta = element("p", `榜单第 ${index + 1} 名 · ${metadata(movie)}`, "meta");
  meta.title = meta.textContent;
  const release = element("p", "", "release");
  release.append(element("span", releaseDate(movie), "release-date"));
  release.append(element("span", "YouTube", "release-region"));
  if (movie.country) release.append(element("span", movie.country, "release-region"));
  info.append(title, release, meta,
    element("p", movie.overview || "暂无简介", "summary"), subscribeButton(movie));
  article.append(link, info);
  return article;
}

async function play(movie, manual = false) {
  preparation?.abort();
  const controller = new AbortController();
  preparation = controller;
  const {signal} = controller;
  const previous = player.querySelector("video");
  previous?.pause();

  const preview = element("div", "", "player-preview");
  const artwork = movie.backdrop_url ? imageURL(movie.backdrop_url, 960) : "";
  if (artwork) {
    const image = element("img", "", "player-art");
    image.alt = "";
    image.addEventListener("error", () => image.remove(), {once: true});
    image.src = artwork;
    preview.append(image);
  }
  const status = element("p", "正在准备预告片…", "player-message");
  status.setAttribute("role", "status");
  preview.append(status);
  player.replaceChildren(preview);
  syncPlayback();
  if ((!manual || youtubePaused) && unavailable(movie.cache_id)) {
    status.textContent = youtubePaused ? "暂不可播 · YouTube 暂时限制新下载" : "暂不可播";
    if (!youtubePaused) {
      const retry = element("button", "重试", "button");
      retry.type = "button";
      retry.addEventListener("click", () => play(movie, true));
      preview.append(retry);
    }
    return;
  }

  try {
    const directCacheHit = !manual && cached.has(movie.cache_id);
    let url;
    if (directCacheHit) {
      url = `${pluginAPI}/video/${movie.cache_id}`;
      if (perfState.video_prepare_ms === null) perfState.video_prepare_ms = 0;
    } else {
      const prepareStarted = performance.now();
      const prepared = await request(`${pluginAPI}/prepare/${movie.cache_id}`, {
        method: "POST", signal
      });
      if (signal.aborted) return;
      if (perfState.video_prepare_ms === null) {
        perfState.video_prepare_ms = Math.round((performance.now() - prepareStarted) * 10) / 10;
      }
      url = prepared.url;
      cached.add(movie.cache_id);
      updateCacheBadges();
    }
    const video = element("video");
    video.loop = true;
    video.playsInline = true;
    video.setAttribute("playsinline", "");
    video.setAttribute("webkit-playsinline", "");
    video.setAttribute("x5-playsinline", "true");
    video.disableRemotePlayback = true;
    video.controls = false;
    video.muted = muted;
    video.preload = "auto";
    if (artwork) video.poster = artwork;
    video.setAttribute("aria-label", `《${movie.title}》预告片`);
    video.addEventListener("webkitbeginfullscreen", () => {
      // Prevent iOS Safari from hijacking inline playback into native landscape fullscreen.
      if (!immersive.open && typeof video.webkitExitFullscreen === "function") {
        video.webkitExitFullscreen();
      }
    });
    for (const event of ["play", "pause", "volumechange"]) video.addEventListener(event, syncPlayback);
    video.addEventListener("loadeddata", () => {
      preview.remove();
      if (perfState.video_first_frame_ms === null) {
        perfState.video_first_frame_ms = Math.round(performance.now() * 10) / 10;
        flushClientPerf();
        if (hasMoreTitles) loadMore();
      }
    }, {once: true});
    video.addEventListener("error", () => {
      if (!signal.aborted) {
        if (directCacheHit) {
          cached.delete(movie.cache_id);
          play(movie, true);
          return;
        }
        cached.delete(movie.cache_id);
        failed.add(movie.cache_id);
        updateCacheBadges();
        playbackError(movie, "无法播放本地预告片");
      }
    }, {once: true});
    player.prepend(video);
    video.src = url;
    syncPlayback();
    updatePlayback();
  } catch (error) {
    if (!signal.aborted) {
      failed.add(movie.cache_id);
      updateCacheBadges();
      playbackError(movie, error.message);
    }
  }
}

function playbackError(movie, message) {
  const body = element("div", "", "player-message");
  const retry = element("button", "重试", "button");
  retry.type = "button";
  retry.addEventListener("click", () => play(movie, true));
  const text = message && message.includes("暂不可播")
    ? message
    : `暂不可播${message ? ` · ${message}` : ""}`;
  body.append(element("p", text), retry);
  player.replaceChildren(body);
  syncPlayback();
}

function selectMovie(movie, index) {
  if (current === movie) return;
  current = movie;
  hero.hidden = false;
  document.body.classList.add("hero-ready");
  if (!immersive.open) {
    const bounds = heroStage.getBoundingClientRect();
    heroVisible = bounds.height > 0 && bounds.bottom > 0 && bounds.top < window.innerHeight;
  }
  currentTitle.textContent = movie.title;
  const date = releaseDate(movie);
  currentMeta.textContent = [
    date === "待定" ? "上映待定" : `${date}上映`,
    movie.country || "",
    `榜单第 ${index + 1} 名`,
    metadata(movie),
  ].filter(Boolean).join(" · ");
  currentOverview.textContent = movie.overview || "暂无简介";
  currentAction.replaceChildren(subscribeButton(movie));
  for (const card of view.querySelectorAll(".card")) {
    const selected = card.dataset.movieId === movie.cache_id;
    card.classList.toggle("selected", selected);
    card.querySelector(".poster").setAttribute("aria-current", String(selected));
  }
  updateButtons();
  preparation?.abort();
  preparation = null;
  const video = player.querySelector("video");
  if (video) {
    video.pause();
    video.removeAttribute("src");
    video.load();
  }
  player.replaceChildren();
  userPaused = false;
  muted = preferredMuted || autoplayMutedFallback;
  syncPlayback();
  updatePlayback();
}

function selectFromHash() {
  const id = /^#movie-(\d+)$/.exec(location.hash)?.[1];
  const match = titles.findIndex(movie => movie.cache_id === id);
  if (id && match === -1 && hasMoreTitles) {
    loadMore().then(() => selectFromHash());
    return;
  }
  if (id && match === -1) feedback("该影片已离开榜单");
  const index = match >= 0 ? match : Math.max(0, titles.findIndex(movie => cached.has(movie.cache_id)));
  if (titles.length) {
    homeSelection = [titles[index], index];
    if (!immersive.open) selectMovie(...homeSelection);
  }
}

async function loadMore() {
  if (!hasMoreTitles || loadingMore || !rankingGrid) return;
  loadingMore = true;
  try {
    const offset = titles.length;
    const remaining = Math.max(20, totalTitles - offset);
    const page = await request(`${pluginAPI}/ranking?limit=${remaining}&offset=${offset}`, {
      headers: {"Accept-Language": "zh-Hans"},
    });
    const fragment = document.createDocumentFragment();
    page.titles.forEach((movie, idx) => {
      const index = titles.length;
      titles.push(movie);
      fragment.append(card(movie, index));
    });
    if (loadMoreSentinel && loadMoreSentinel.parentElement === rankingGrid) {
      rankingGrid.insertBefore(fragment, loadMoreSentinel);
    } else {
      rankingGrid.append(fragment);
    }
    hasMoreTitles = Boolean(page.has_more);
    if (!hasMoreTitles && loadMoreSentinel) {
      loadMoreObserver?.disconnect();
      loadMoreSentinel.remove();
      loadMoreSentinel = null;
    }
    updateCacheBadges();
    updateButtons();
    syncDockMetrics();
  } catch {
    // Keep already-rendered cards intact if background page load fails.
  } finally {
    loadingMore = false;
  }
}

async function load() {
  feedback("");
  view.setAttribute("aria-busy", "true");
  view.replaceChildren(skeleton.cloneNode(true));
  loadMoreObserver?.disconnect();
  rankingGrid = null;
  loadMoreSentinel = null;
  try {
    const apiStarted = performance.now();
    const ranking = await request(`${pluginAPI}/ranking?limit=${FIRST_PAGE_SIZE}&offset=0`, {
      headers: {"Accept-Language": "zh-Hans"},
    });
    if (perfState.ranking_api_ms === null) {
      perfState.ranking_api_ms = Math.round((performance.now() - apiStarted) * 10) / 10;
      perfState.ranking_source = ranking.stale ? "stale" : ranking.pending ? "pending" : "snapshot";
    }
    if (ranking.pending && !ranking.titles.length) {
      feedback("正在整理预告片榜单…");
      window.setTimeout(load, 5000);
      return;
    }
    titles = ranking.titles;
    totalTitles = ranking.total ?? titles.length;
    hasMoreTitles = Boolean(ranking.has_more);
    if (ranking.cache_status) {
      applyCacheStatus(ranking.cache_status);
      scheduleCachePoll(renderCacheProgress(ranking.cache_status));
    } else {
      await request(`${pluginAPI}/cache/status`).then(status => {
        applyCacheStatus(status);
        scheduleCachePoll(renderCacheProgress(status));
      }).catch(() => scheduleCachePoll(12000));
    }
    if (ranking.stale) feedback("正在显示上一次成功生成的榜单");
    const grid = element("div", "", "grid");
    const fragment = document.createDocumentFragment();
    titles.forEach((movie, index) => fragment.append(card(movie, index)));
    grid.append(fragment);
    rankingGrid = grid;
    if (titles.length) {
      if (hasMoreTitles) {
        loadMoreSentinel = element("div");
        loadMoreSentinel.id = "load-more";
        loadMoreSentinel.setAttribute("aria-hidden", "true");
        grid.append(loadMoreSentinel);
        const mobile = isMobileLayout();
        loadMoreObserver = new IntersectionObserver(entries => {
          if (entries.some(entry => entry.isIntersecting)) loadMore();
        }, {root: mobile ? posterDock : view, rootMargin: mobile ? "400px" : "0px 400px 0px 0px"});
        loadMoreObserver.observe(loadMoreSentinel);
      }
      view.replaceChildren(grid);
    } else {
      view.replaceChildren(element("p", "近 30 天暂无符合条件的电影预告", "state-panel"));
    }
    updateCacheBadges();
    updateButtons();
    syncDockMetrics();
    if (perfState.cards10_ms === null && titles.length) {
      perfState.cards10_ms = Math.round(performance.now() * 10) / 10;
    }
    selectFromHash();
    if (!perfFallbackTimer) {
      perfFallbackTimer = window.setTimeout(() => {
        flushClientPerf(true);
        if (hasMoreTitles) loadMore();
      }, 600);
    }
  } catch (error) {
    const panel = element("div", "", "state-panel");
    const retry = element("button", "重新加载榜单", "button");
    retry.addEventListener("click", load);
    panel.append(element("p", error.message || "暂时无法加载电影预告"), retry);
    view.replaceChildren(panel);
  } finally {
    view.setAttribute("aria-busy", "false");
  }
}

window.addEventListener("hashchange", selectFromHash);

async function refreshSubscriptions() {
  try {
    const rows = await request(subscriptionsAPI);
    subscribed.clear();
    for (const row of rows) subscribed.set(`tmdb:${row.media.kind}:${row.media.tmdb_id}`, row.id);
    updateButtons();
  } catch {
    feedback("暂时无法读取订阅状态，请在宿主影片详情中查看", true);
  }
}

window.addEventListener("pageshow", refreshSubscriptions);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshSubscriptions();
});

load();
