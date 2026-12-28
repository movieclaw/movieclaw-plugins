'use strict';
// Adapt native mpv state to the media interface used by the existing controls.
// The DOM video remains an event/gesture target; it never receives a media URL.
window.createNativeVideoAdapter = function(element) {
  const bridge = window.HGApp;
  if (!bridge || !bridge.supportsNativePlayback || !bridge.supportsNativePlayback()) return null;
  const player = document.getElementById('player');
  const box = element.parentElement;
  let generation = 0, id = '', src = '', opened = false, raf = 0, lastBounds = '';
  let boundsFrozen = false;
  let rate = 1, volume = 1, muted = false;
  let state = { paused: true, ended: false, time: 0, duration: 0, width: 0, height: 0, loaded: false };
  let metadata = false, playing = false, failed = false;
  const emit = name => element.dispatchEvent(new Event(name));
  function visible(on) {
    document.documentElement.classList.toggle('native-playing', on);
    document.body.classList.toggle('native-playing', on);
  }
  function normalize(value) {
    const url = new URL(value, location.href);
    url.searchParams.set('native', '1');
    return url.href;
  }
  function preloadState(url) {
    if (!url || typeof bridge.nativePreloadState !== 'function') return -1;
    try { return Number(bridge.nativePreloadState(normalize(url))); } catch (e) { return -1; }
  }
  function syncBounds() {
    if (!opened || player.hidden) { raf = 0; return; }
    if (!boundsFrozen) {
      const r = box.getBoundingClientRect();
      const key = [r.x, r.y, r.width, r.height, innerWidth].map(Math.round).join(',');
      if (key !== lastBounds) {
        lastBounds = key;
        bridge.nativeBounds(r.x, r.y, r.width, r.height, innerWidth);
      }
    }
    raf = requestAnimationFrame(syncBounds);
  }
  function stop() {
    opened = false; playing = false;
    id = String(++generation);
    bridge.nativeStop();
    cancelAnimationFrame(raf); raf = 0; lastBounds = '';
    visible(false);
  }
  window.HGNativePlayer = {
    state: {},
    onState(next) {
      if (!opened || next.id !== id) return;
      const wasPaused = state.paused, wasEnded = state.ended;
      state = { ...state, ...next };
      if (state.ended) state.paused = true;
      this.state = { ...state };
      if (next.error) {
        if (!failed) { failed = true; emit('error'); }
        return;
      }
      if (!metadata && state.width > 0 && state.duration > 0) {
        metadata = true;
        emit('loadedmetadata'); emit('loadeddata'); emit('canplay');
      }
      if (wasPaused !== state.paused) emit(state.paused ? 'pause' : 'play');
      const nowPlaying = metadata && !state.paused && !state.buffering && !state.ended;
      if (nowPlaying && !playing) emit('playing');
      if (state.buffering && playing) emit('waiting');
      playing = nowPlaying;
      if (metadata) emit('timeupdate');
      if (!wasEnded && state.ended) emit('ended');
    },
  };
  new MutationObserver(() => { if (player.hidden) stop(); })
    .observe(player, { attributes: true, attributeFilter: ['hidden'] });
  const adapter = {
    native: true,
    addEventListener: (...args) => element.addEventListener(...args),
    removeEventListener: (...args) => element.removeEventListener(...args),
    canPlayType: () => 'probably',
    removeAttribute(name) {
      if (name === 'src') { src = ''; stop(); }
      else element.removeAttribute(name);
    },
    load() { if (!src) stop(); },
    play() {
      if (!src) return Promise.reject(new Error('No source'));
      if (state.ended) {
        id = String(++generation); opened = false; metadata = false; failed = false;
        state = { paused: true, ended: false, time: 0, duration: 0, width: 0, height: 0, loaded: false };
      }
      if (!opened) {
        opened = true; state.paused = false;
        visible(true);
        // Native swaps from the preloaded standby to the active slot when ready;
        // the previous frame stays visible until then (no black gap).
        bridge.nativeOpen(id, src, rate, muted ? 0 : volume);
        if (!raf) syncBounds();
      } else { bridge.nativePause(false); }
      return Promise.resolve();
    },
    pause() { bridge.nativePause(true); state.paused = true; playing = false; emit('pause'); },
    /** Keep the native video surface fixed while CSS swipe animations move the DOM box. */
    setBoundsFrozen(frozen) {
      boundsFrozen = !!frozen;
      if (!boundsFrozen) {
        lastBounds = '';
        if (opened && !raf) syncBounds();
      }
    },
    /** Ask the native player to prepare the next episode on its standby surface. */
    preload(value) {
      if (!value || !src || typeof bridge.nativePreload !== 'function') return;
      const target = normalize(value);
      if (target === src) return;
      try { bridge.nativePreload(target, rate, muted ? 0 : volume); } catch (e) { /* 预加载失败不影响当前播放 */ }
    },
    /** True when the standby episode is decoded and ready for an instant swap. */
    isPreloadReady(value) {
      return value ? preloadState(value) === 1 : false;
    },
    get src() { return src; },
    set src(value) {
      // Do not stop the native player here: when switching episodes the old
      // frame/audio is kept until the next episode is ready, avoiding black.
      const next = normalize(value);
      id = String(++generation);
      src = next;
      opened = false; playing = false; metadata = false; failed = false;
      state = { paused: true, ended: false, time: 0, duration: 0, width: 0, height: 0, loaded: false };
      if (preloadState(next) !== 1) emit('waiting');
    },
    get paused() { return state.paused; },
    get ended() { return state.ended; },
    get readyState() { return metadata ? 4 : 0; },
    get videoWidth() { return state.width || 0; },
    get videoHeight() { return state.height || 0; },
    get duration() { return state.duration || 0; },
    get currentTime() { return state.time || 0; },
    set currentTime(value) { if (Number.isFinite(value)) { state.time = value; state.ended = false; bridge.nativeSeek(value); } },
    get playbackRate() { return rate; },
    set playbackRate(value) { rate = value; bridge.nativeSpeed(value); emit('ratechange'); },
    get volume() { return volume; },
    set volume(value) { volume = Math.max(0, Math.min(1, value)); bridge.nativeVolume(muted ? 0 : volume); },
    get muted() { return muted; },
    set muted(value) { muted = !!value; bridge.nativeVolume(muted ? 0 : volume); },
    get buffered() { return { length: state.duration > 0 ? 1 : 0, end: () => state.duration || 0 }; },
  };
  return adapter;
};
