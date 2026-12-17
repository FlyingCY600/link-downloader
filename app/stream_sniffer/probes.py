"""Browser-side JavaScript probes adapted from StreamFirefly for CDP injection."""

BASE_PROBE_JS = r"""(() => {
  if (window.__ldFireflyProbeInstalled) {
    window.__ldFireflyProbeApi?.setActive?.(true);
    window.__ldFireflyProbeApi?.flush?.();
    return;
  }
  window.__ldFireflyProbeInstalled = true;

  let active = true;
  let generation = 0;
  let scriptObserver = null;
  let domObserver = null;
  let focusTimer = 0;
  let focusedUrl = '';
  const pendingBridge = [];
  const seenDom = new Set();
  const boundMedia = new WeakSet();
  const reportedTimings = new Set();
  const scannedScripts = new WeakMap();

  const BODY_LIMIT = 2 * 1024 * 1024;
  const INLINE_MANIFEST_LIMIT = 512 * 1024;
  const SCRIPT_LIMIT = 2 * 1024 * 1024;
  const encoder = new TextEncoder();
  const decoder = new TextDecoder();
  const joinLines = Array.prototype.join;

  const mediaExtension = /\.(?:m3u8?|mpd|mp4|webm|mov|mkv|flv|f4v|m4v|mpeg|mpg|avi|wmv|asf|ogv|3gp|mp3|m4a|aac|wav|flac|ogg|opus|wma|weba|ts|m4s|key)(?:$|[?#&])/i;
  const timedMedia = /\.(?:m3u8?|mpd|mp4|webm|mov|mkv|flv|f4v|m4v|mp3|m4a|aac|wav|flac|ogg|opus|weba)(?:$|[?#&])/i;
  const quotedMediaUrl = /(?:https?:\\?\/\\?\/|\/|\.\.\/|\.\/)?(?:\\\/|[^\s"'<>\\])+\.(?:m3u8?|mpd|mp4|webm|mov|mkv|flv|f4v|m4v|mpeg|mpg|avi|wmv|asf|ogv|3gp|mp3|m4a|aac|wav|flac|ogg|opus|wma|weba|ts|m4s|key)(?=$|[\s"'<>\\?#&])(?:\?(?:\\\/|[^\s"'<>\\])*)?/gi;
  const namespaceMediaReference = /^(?:[a-z_][a-z0-9_]*\.){4,}(?:m3u8?|mpd|mp4|webm|mov|mkv|flv|f4v|m4v|mpeg|mpg|avi|wmv|asf|ogv|3gp|mp3|m4a|aac|wav|flac|ogg|opus|wma|weba|ts|m4s|key)$/;

  let scannedScriptBytes = 0;
  let generatedManifestBytes = 0;

  const flush = () => {
    const fn = window.__ldStreamFirefly;
    if (typeof fn !== 'function') return;
    while (pendingBridge.length) {
      const item = pendingBridge.shift();
      try { fn(JSON.stringify(item)); } catch (_) {}
    }
  };

  const send = payload => {
    const fn = window.__ldStreamFirefly;
    if (typeof fn === 'function') {
      flush();
      try { fn(JSON.stringify(payload)); } catch (_) {}
    } else if (pendingBridge.length < 300) {
      pendingBridge.push(payload);
    }
  };

  const consumeGeneratedManifestBudget = bytes => {
    generatedManifestBytes = Math.min(16 * 1024 * 1024 + 1, generatedManifestBytes + bytes);
    return generatedManifestBytes <= 16 * 1024 * 1024;
  };

  const isNamespaceMediaReference = value => {
    const path = String(value || '').trim().split(/[?#]/, 1)[0];
    return !/[\\/]/.test(path) && namespaceMediaReference.test(path);
  };

  const absoluteUrl = (value, baseUrl = location.href) => {
    if (typeof value !== 'string' || !value.trim()) return null;
    try { return new URL(value.replace(/\\\//g, '/'), baseUrl).href; } catch (_) { return null; }
  };

  const pagePoster = () => {
    const value = document.querySelector('meta[property="og:image"], meta[name="twitter:image"]')?.content;
    if (!value) return null;
    try { return new URL(value, location.href).href; } catch (_) { return value; }
  };

  const emit = (url, mime = '', source = 'page-probe', extra = {}) => {
    if (!active) return;
    const resolved = absoluteUrl(url, extra.baseUrl || location.href);
    if (!resolved) return;
    send({
      type: 'media',
      candidate: {
        url: resolved,
        mime,
        pageTitle: document.title || '',
        pageUrl: location.href,
        source,
        ...extra
      }
    });
  };

  const normalizeManifest = (text, baseUrl) => {
    const resolve = value => {
      const trimmed = value.trim();
      if (!trimmed || /^(?:data:|blob:|skd:|urn:)/i.test(trimmed)) return trimmed;
      return absoluteUrl(trimmed, baseUrl) || trimmed;
    };
    const lines = String(text).replace(/URI=("([^"]+)"|'([^']+)')/gi, (whole, quoted, doubleValue, singleValue) => {
      const quote = quoted[0];
      return `URI=${quote}${resolve(doubleValue ?? singleValue)}${quote}`;
    }).split(/\r?\n/).map(line => {
      const trimmed = line.trim();
      return !trimmed || trimmed.startsWith('#') ? line : resolve(trimmed);
    });
    return Reflect.apply(joinLines, lines, ['\n']);
  };

  const emitManifestMembers = (text, baseUrl, source, parentUrl = baseUrl) => {
    let emitted = 0;
    let nextIsPlaylist = false;
    const isPlaylist = url => /\.m3u8?(?:$|[?#&])/i.test(url);
    for (const line of String(text).split(/\r?\n/)) {
      if (emitted >= 1000) return;
      const trimmed = line.trim();
      if (!trimmed) continue;
      if (!trimmed.startsWith('#')) {
        const url = absoluteUrl(trimmed, baseUrl);
        if (url && /^https?:/i.test(url)) {
          emit(
            url,
            nextIsPlaylist ? 'application/vnd.apple.mpegurl' : '',
            `${source}-member`,
            nextIsPlaylist || isPlaylist(url) ? { segmentKind: null, parentUrl } : { segmentKind: 'segment' }
          );
          emitted += 1;
        }
        nextIsPlaylist = false;
        continue;
      }
      if (/^#EXT-X-STREAM-INF:/i.test(trimmed)) { nextIsPlaylist = true; continue; }
      const rendition = /^#EXT-X-(?:MEDIA|I-FRAME-STREAM-INF):/i.test(trimmed);
      for (const match of trimmed.matchAll(/URI=(?:"([^"]+)"|'([^']+)')/gi)) {
        const url = absoluteUrl(match[1] ?? match[2], baseUrl);
        if (!url || !/^https?:/i.test(url)) continue;
        const segmentKind = /^#EXT-X-KEY:/i.test(trimmed) ? 'key' : /^#EXT-X-MAP:/i.test(trimmed) ? 'init' : null;
        emit(
          url,
          rendition ? 'application/vnd.apple.mpegurl' : '',
          `${source}-member`,
          segmentKind ? { segmentKind } : rendition ? { segmentKind: null, parentUrl } : isPlaylist(url) ? { parentUrl } : {}
        );
        emitted += 1;
      }
    }
  };

  const playlistDuration = text => {
    if (!/#EXT-X-ENDLIST/i.test(text) || /#EXT-X-STREAM-INF/i.test(text)) return {};
    let total = 0;
    for (const match of String(text).matchAll(/#EXTINF:\s*([\d.]+)/gi)) total += Number(match[1]) || 0;
    return total > 0 ? { duration: total } : {};
  };

  const emitInlineManifest = (text, baseUrl, sourceUrl, source) => {
    if (typeof text !== 'string') return false;
    const dash = /^\s*(?:<\?xml[^>]*>\s*)?(?:<!--[\s\S]*?-->\s*)*<(?:[\w.-]+:)?MPD(?:\s|>)/.test(text) && /<\/(?:[\w.-]+:)?MPD\s*>\s*$/.test(text);
    if (!dash && !/^\s*#EXTM3U(?:\s|$)/i.test(text)) return false;
    const resolvedBase = absoluteUrl(baseUrl || sourceUrl || location.href) || location.href;
    const normalized = dash ? text : normalizeManifest(text, resolvedBase);
    const byteLength = encoder.encode(normalized).byteLength;
    if (!byteLength || byteLength > INLINE_MANIFEST_LIMIT) return false;
    emit(
      sourceUrl || resolvedBase,
      dash ? 'application/dash+xml' : 'application/vnd.apple.mpegurl',
      source,
      {
        inlineManifest: { format: dash ? 'dash' : 'hls', text: normalized, baseUrl: resolvedBase, sourceUrl: sourceUrl || null },
        ...(dash ? {} : playlistDuration(normalized))
      }
    );
    if (!dash) emitManifestMembers(normalized, resolvedBase, source, sourceUrl || resolvedBase);
    return true;
  };

  const scanText = (text, baseUrl = location.href, source = 'page-probe-text') => {
    if (!active) return;
    if (typeof text !== 'string' || !text || encoder.encode(text).byteLength > BODY_LIMIT) return;
    const resolvedBase = absoluteUrl(baseUrl) || location.href;
    if (emitInlineManifest(text, resolvedBase, resolvedBase, source) && /<(?:[\w.-]+:)?MPD(?:\s|>)/.test(text)) return;
    let matches = 0;
    for (const match of text.matchAll(quotedMediaUrl)) {
      if (matches++ >= 1000) break;
      const value = match[0].replace(/\\\//g, '/');
      if (isNamespaceMediaReference(value)) continue;
      const resolved = absoluteUrl(value, resolvedBase);
      if (resolved && mediaExtension.test(resolved)) emit(resolved, '', source);
    }
    for (const match of text.matchAll(/data:([^;,]+)?(?:;charset=[^;,]+)?;base64,([A-Za-z0-9+/=\s]+)/gi)) {
      try {
        const decoded = atob(match[2].replace(/\s/g, ''));
        if (decoded.length <= INLINE_MANIFEST_LIMIT) emitInlineManifest(decoded, resolvedBase, resolvedBase, `${source}-data`);
      } catch (_) {}
    }
  };

  const scanValue = (value, baseUrl = location.href, source = 'page-probe-value', state = { nodes: 0, seen: new WeakSet() }, depth = 0) => {
    if (!active) return;
    if (state.nodes++ > 10000 || depth > 12 || value == null) return;
    if (typeof value === 'string') { scanText(value, baseUrl, source); return; }
    if (typeof value !== 'object' || state.seen.has(value)) return;
    state.seen.add(value);
    if (ArrayBuffer.isView(value)) {
      if (value.byteLength <= BODY_LIMIT) scanText(decoder.decode(value), baseUrl, source);
      return;
    }
    if (value instanceof ArrayBuffer) {
      if (value.byteLength <= BODY_LIMIT) scanText(decoder.decode(new Uint8Array(value)), baseUrl, source);
      return;
    }
    if (Array.isArray(value)) {
      for (let i = 0; i < value.length && state.nodes <= 10000; i += 1) scanValue(value[i], baseUrl, source, state, depth + 1);
    } else {
      for (const key in value) {
        if (state.nodes > 10000) break;
        if (Object.prototype.hasOwnProperty.call(value, key)) scanValue(value[key], baseUrl, source, state, depth + 1);
      }
    }
  };

  const readResponseTextBounded = async response => {
    const length = Number(response.headers?.get('content-length') || 0);
    if (length > BODY_LIMIT) return null;
    if (!response.body?.getReader) return length ? response.text() : null;
    const reader = response.body.getReader();
    const chunks = [];
    let total = 0;
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        total += value.byteLength;
        if (total > BODY_LIMIT) { await reader.cancel(); return null; }
        chunks.push(value);
      }
      const bytes = new Uint8Array(total);
      let offset = 0;
      for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
      return decoder.decode(bytes);
    } catch (_) { return null; }
  };

  const inspectResponse = async (response, requestUrl, method, source, requestGeneration) => {
    if (!active || requestGeneration !== generation) return;
    const url = response.url || absoluteUrl(requestUrl) || location.href;
    const mime = response.headers?.get('content-type')?.split(';', 1)[0] || '';
    if (mediaExtension.test(url) || /mpegurl|dash\+xml|^(?:video|audio)\//i.test(mime)) emit(url, mime, source);
    if (/^(?:video|audio|image|font)\//i.test(mime)) return;
    let text = null;
    try { text = await readResponseTextBounded(response.clone()); } catch (_) { text = null; }
    if (text == null || !active || requestGeneration !== generation) return;
    const isInlineHls = /^\s*#EXTM3U(?:\s|$)/i.test(text);
    if (isInlineHls) {
      if (method !== 'GET') emitInlineManifest(text, url, url, `${source}-body`);
      else {
        emit(url, 'application/vnd.apple.mpegurl', `${source}-body`, playlistDuration(text));
        emitManifestMembers(normalizeManifest(text, url), url, `${source}-body`);
      }
    } else {
      scanText(text, url, `${source}-body`);
    }
    if (/json/i.test(mime) || /^[\s\r\n]*[\[{]/.test(text)) {
      try { scanValue(JSON.parse(text), url, `${source}-json`); } catch (_) {}
    }
  };

  const originalFetch = window.fetch;
  if (typeof originalFetch === 'function') {
    window.fetch = function (...args) {
      if (!active) return originalFetch.apply(this, args);
      const requestGeneration = generation;
      const input = args[0];
      const init = args[1];
      const method = String(init?.method || input?.method || 'GET').toUpperCase();
      const requestUrl = typeof input === 'string' || input instanceof URL ? String(input) : input?.url;
      return originalFetch.apply(this, args).then(response => {
        if (active && requestGeneration === generation) void inspectResponse(response, requestUrl, method, 'fetch', requestGeneration);
        return response;
      });
    };
  }

  if (typeof XMLHttpRequest !== 'undefined') {
    const originalOpen = XMLHttpRequest.prototype.open;
    const originalSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function (method, url, ...rest) {
      this.__ldFireflyRequest = { method: String(method || 'GET').toUpperCase(), url: String(url || '') };
      return originalOpen.call(this, method, url, ...rest);
    };
    XMLHttpRequest.prototype.send = function (...args) {
      if (!active) return originalSend.apply(this, args);
      const requestGeneration = generation;
      this.addEventListener('load', () => {
        if (!active || requestGeneration !== generation) return;
        const request = this.__ldFireflyRequest || { method: 'GET', url: '' };
        const url = this.responseURL || absoluteUrl(request.url) || location.href;
        const mime = (this.getResponseHeader('content-type') || '').split(';', 1)[0];
        if (mediaExtension.test(url) || /mpegurl|dash\+xml|^(?:video|audio)\//i.test(mime)) emit(url, mime, 'xhr');
        try {
          if (this.responseType === 'json') scanValue(this.response, url, 'xhr-json');
          else if (this.responseType === '' || this.responseType === 'text') {
            const text = this.responseText;
            if (/^\s*#EXTM3U(?:\s|$)/i.test(text)) {
              if (request.method !== 'GET') emitInlineManifest(text, url, url, 'xhr-body');
              else {
                emit(url, 'application/vnd.apple.mpegurl', 'xhr-body', playlistDuration(text));
                emitManifestMembers(normalizeManifest(text, url), url, 'xhr-body');
              }
            } else {
              scanText(text, url, 'xhr-body');
            }
          } else if (this.responseType === 'arraybuffer' && this.response?.byteLength <= BODY_LIMIT) {
            scanValue(this.response, url, 'xhr-buffer');
          } else if (this.responseType === 'blob' && this.response?.size <= BODY_LIMIT && !/^(?:video|audio|image)\//i.test(this.response.type)) {
            this.response.text().then(text => scanText(text, url, 'xhr-blob')).catch(() => {});
          }
        } catch (_) {}
      }, { once: true });
      return originalSend.apply(this, args);
    };
  }

  const originalCreateObjectURL = URL.createObjectURL;
  if (typeof originalCreateObjectURL === 'function') {
    URL.createObjectURL = function (object) {
      const url = originalCreateObjectURL.call(this, object);
      if (active && typeof Blob !== 'undefined' && object instanceof Blob && object.size <= BODY_LIMIT && !/^(?:video|audio|image)\//i.test(object.type || '')) {
        const requestGeneration = generation;
        object.text().then(text => {
          if (!active || requestGeneration !== generation) return;
          if (!emitInlineManifest(text, location.href, url, 'blob-manifest')) scanText(text, location.href, 'blob-body');
        }).catch(() => {});
      }
      return url;
    };
  }

  const scanScript = script => {
    if (!active || !script || script.tagName !== 'SCRIPT' || script.src) return;
    const text = script.textContent || '';
    if (scannedScripts.get(script) === text) return;
    const bytes = encoder.encode(text).byteLength;
    if (!bytes || scannedScriptBytes + bytes > SCRIPT_LIMIT) return;
    scannedScripts.set(script, text);
    scannedScriptBytes += bytes;
    scanText(text, location.href, 'inline-script');
  };

  const scanScripts = root => {
    if (!root) return;
    if (root.tagName === 'SCRIPT') scanScript(root);
    root.querySelectorAll?.('script:not([src])').forEach(scanScript);
  };

  const reportDomElement = (element, force = false) => {
    if (!active || !element) return;
    const url = element.currentSrc || element.src;
    if (!url || (!force && seenDom.has(url))) return;
    seenDom.add(url);
    const media = element.tagName === 'SOURCE' ? element.parentElement : element;
    const isVideo = media?.tagName === 'VIDEO';
    emit(url, element.getAttribute('type') || media?.getAttribute('type') || (isVideo ? 'video/unknown' : 'audio/unknown'), 'dom', {
      poster: isVideo ? media.poster || pagePoster() : null,
      width: isVideo ? media.videoWidth || 0 : 0,
      height: isVideo ? media.videoHeight || 0 : 0,
      duration: Number.isFinite(media?.duration) && media.duration > 0 ? media.duration : 0
    });
  };

  const scanDom = () => {
    if (!active || !document.querySelectorAll) return;
    document.querySelectorAll('video, audio, source').forEach(element => {
      reportDomElement(element);
      const media = element.tagName === 'SOURCE' ? element.parentElement : element;
      if (media && !boundMedia.has(media) && (media.tagName === 'VIDEO' || media.tagName === 'AUDIO')) {
        boundMedia.add(media);
        media.addEventListener('loadedmetadata', () => reportDomElement(media, true), { once: true });
      }
    });
  };

  const reportTimedResources = () => {
    if (!active) return;
    let entries = [];
    try { entries = performance.getEntriesByType('resource') || []; } catch (_) { return; }
    let sent = 0;
    for (const entry of entries) {
      if (sent >= 200) break;
      const url = entry.name;
      if (!/^https?:/i.test(url)) continue;
      const key = `${url}|${entry.startTime}`;
      if (reportedTimings.has(key) || !timedMedia.test(url)) continue;
      reportedTimings.add(key);
      sent += 1;
      emit(url, '', 'timing');
    }
  };

  const visibleArea = video => {
    const rect = video.getBoundingClientRect();
    const width = Math.min(rect.right, innerWidth) - Math.max(rect.left, 0);
    const height = Math.min(rect.bottom, innerHeight) - Math.max(rect.top, 0);
    const mostlyVisible = rect.width >= 160 && rect.height >= 90 && width > 0 && height > 0 && width * height >= rect.width * rect.height * 0.5;
    return mostlyVisible ? width * height : 0;
  };

  const focusable = video => video?.tagName === 'VIDEO' && !video.paused && !video.ended && Boolean(video.currentSrc || video.src) && visibleArea(video) > 0;

  const reportFocus = video => {
    const url = video.currentSrc || video.src;
    if (!active || !url || url === focusedUrl) return;
    focusedUrl = url;
    send({
      type: 'focus',
      focus: {
        url,
        poster: video.poster || null,
        duration: Number.isFinite(video.duration) && video.duration > 0 ? video.duration : 0
      }
    });
  };

  const focusPlayingVideo = () => {
    if (!document.querySelectorAll) return;
    const playing = [...document.querySelectorAll('video')].filter(focusable).sort((a, b) => visibleArea(b) - visibleArea(a))[0];
    if (playing) reportFocus(playing);
  };

  document.addEventListener('playing', event => {
    const video = event.target;
    if (!active || !focusable(video)) return;
    clearTimeout(focusTimer);
    focusTimer = setTimeout(() => { if (active && focusable(video)) reportFocus(video); }, 1500);
  }, true);

  const observeRoot = () => {
    const target = document.documentElement || document;
    if (!target) return;
    if (!scriptObserver) {
      scriptObserver = new MutationObserver(records => records.forEach(record => {
        if (record.type === 'characterData') scanScript(record.target.parentElement);
        record.addedNodes.forEach(node => { if (node.nodeType === Node.ELEMENT_NODE) scanScripts(node); else scanScript(node.parentElement); });
      }));
    }
    if (!domObserver) domObserver = new MutationObserver(scanDom);
    scriptObserver.observe(target, { childList: true, characterData: true, subtree: true });
    domObserver.observe(target, { childList: true, subtree: true });
  };

  const startScans = () => {
    scanScripts(document);
    scanDom();
    reportTimedResources();
    focusPlayingVideo();
    observeRoot();
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', startScans, { once: true });
  } else {
    startScans();
  }

  function autoplay() {
    let n = 0;
    document.querySelectorAll('video,audio').forEach(v => {
      try { v.muted = true; v.volume = 0; const p = v.play(); if (p && p.catch) p.catch(() => {}); n++; } catch (_) {}
    });
    const sel = '.dplayer-play-icon,.dplayer-mobile-play,.vjs-big-play-button,.plyr__control--overlaid,.jw-icon-display,' +
      '.xgplayer-start,.prism-big-play-btn,.art-control-play,.fp-play,.mejs__overlay-button,.ckplayer-play,' +
      '[class*="play-btn"],[class*="playBtn"],[class*="btn-play"],[class*="big-play"],[aria-label="Play"],[aria-label="播放"]';
    document.querySelectorAll(sel).forEach(b => {
      if (b.dataset.vdClicked) return;
      b.dataset.vdClicked = '1';
      const a = b.closest('a[href]');
      if (a && !/^(#|javascript:)/i.test(a.getAttribute('href') || '')) return;
      try { b.click(); } catch (_) {}
    });
    return n;
  }

  function rescan() {
    if (!active) return;
    seenDom.clear();
    reportedTimings.clear();
    focusedUrl = '';
    scanScripts(document);
    scanDom();
    reportTimedResources();
    focusPlayingVideo();
  }

  function setActive(next) {
    if (active === next) return;
    active = Boolean(next);
    generation++;
    if (active) {
      rescan();
      observeRoot();
    } else {
      scriptObserver?.disconnect();
      domObserver?.disconnect();
    }
  }

  window.__ldFireflyProbeApi = Object.freeze({
    emit,
    emitInlineManifest,
    scanText,
    scanValue,
    consumeGeneratedManifestBudget,
    setActive,
    rescan,
    autoplay,
    flush,
    send
  });
})();
"""

DEEP_PROBE_JS = r"""(() => {
  if (window.__ldFireflyDeepProbe) return;
  const api = window.__ldFireflyProbeApi;
  if (!api) return;
  let active = true;
  const restorers = [];

  function installGeneratedManifestHooks(scope, emit, consume, baseUrl = scope.location.href) {
    let enabled = true, scanning = false;
    const encoder = new scope.TextEncoder();
    const restore = [];
    for (const [owner, name, source] of [[scope.String, 'fromCharCode', 'from-char-code'], [scope.Array.prototype, 'join', 'array-join']]) {
      const original = owner[name];
      const wrapped = new Proxy(original, {
        apply(target, receiver, args) {
          const result = Reflect.apply(target, receiver, args);
          if (!enabled || scanning || typeof result !== 'string' || result.length > 512 * 1024 || !/^\s*(?:#EXTM3U(?:\r?\n)|<)/.test(result.slice(0, 32))) return result;
          scanning = true;
          try {
            const bytes = encoder.encode(result).byteLength;
            if (bytes > 512 * 1024 || !consume(bytes)) return result;
            if (/^\s*</.test(result)) {
              if (/^\s*(?:<\?xml[^>]*>\s*)?(?:<!--[\s\S]*?-->\s*)*<(?:[\w.-]+:)?MPD(?:\s|>)/.test(result) && /<\/(?:[\w.-]+:)?MPD\s*>\s*$/.test(result)) emit(result, source);
              return result;
            }
            const lines = result.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
            let entries = 0;
            for (let index = 1; index < lines.length; index++) {
              if (/^#EXTINF:/.test(lines[index]) || /^#EXT-X-STREAM-INF:/.test(lines[index])) {
                if (/^#EXTINF:/.test(lines[index]) && !/^#EXTINF:\d+(?:\.\d+)?,/.test(lines[index])) return result;
                const next = lines[++index];
                if (!next || next.startsWith('#')) return result;
                const url = new scope.URL(next, baseUrl);
                if (!/^https?:$/.test(url.protocol) || url.username || url.password) return result;
                entries++;
              } else if (!lines[index].startsWith('#')) return result;
            }
            if (entries) emit(result, source);
          } catch (_) {
          } finally { scanning = false; }
          return result;
        }
      });
      owner[name] = wrapped;
      restore.push(() => { if (owner[name] === wrapped) owner[name] = original; });
    }
    return () => { enabled = false; for (const operation of restore) operation(); };
  }

  const reportedKeys = new Set();
  window.__ldFireflyDeepProbe = {
    dispose() {
      active = false;
      for (const restore of restorers.reverse()) restore();
      reportedKeys.clear();
      window.__ldFireflyDeepProbe = null;
    }
  };

  function findKeys(value, source, seen = new WeakSet(), depth = 0, budget = { nodes: 0 }) {
    if (!active || depth > 8 || ++budget.nodes > 1000 || reportedKeys.size >= 64 || value == null) return;
    let bytes;
    if (typeof value === 'string') {
      if (/^[a-f0-9]{32}$/i.test(value)) bytes = Uint8Array.from(value.match(/../g), byte => parseInt(byte, 16));
      else if (value.length === 16 && [...value].every(char => char.charCodeAt(0) <= 255)) bytes = Uint8Array.from(value, char => char.charCodeAt(0));
    } else if (value instanceof ArrayBuffer && value.byteLength === 16) {
      bytes = new Uint8Array(value);
    } else if (ArrayBuffer.isView(value) && value.byteLength === 16) {
      bytes = new Uint8Array(value.buffer, value.byteOffset, value.byteLength);
    }
    if (bytes) {
      const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
      if (!reportedKeys.has(hex)) {
        reportedKeys.add(hex);
        api.send({ type: 'key', hex, foundBy: source });
      }
      return;
    }
    if (typeof value !== 'object' || seen.has(value)) return;
    seen.add(value);
    for (const key of Object.keys(value).slice(0, 1000)) {
      const descriptor = Object.getOwnPropertyDescriptor(value, key);
      if (descriptor && 'value' in descriptor) findKeys(descriptor.value, source, seen, depth + 1, budget);
    }
  }

  const scan = (value, source) => {
    if (!active) return;
    try { api.scanValue(value, location.href, source); findKeys(value, source); } catch (_) {}
  };

  const wrapFunction = (owner, name, after) => {
    const original = owner?.[name];
    if (typeof original !== 'function') return;
    const wrapped = function (...args) {
      const result = Reflect.apply(original, this, args);
      try { after(result, args); } catch (_) {}
      return result;
    };
    try { Object.defineProperty(wrapped, 'name', { value: original.name, configurable: true }); } catch (_) {}
    try { Object.defineProperty(wrapped, 'length', { value: original.length, configurable: true }); } catch (_) {}
    owner[name] = wrapped;
    restorers.push(() => { if (owner[name] === wrapped) owner[name] = original; });
  };

  wrapFunction(JSON, 'parse', result => scan(result, 'json-parse'));
  wrapFunction(window, 'atob', result => scan(result, 'atob'));
  if (window.TextDecoder?.prototype) wrapFunction(TextDecoder.prototype, 'decode', result => scan(result, 'text-decoder'));
  if (window.Response?.prototype?.arrayBuffer) {
    wrapFunction(Response.prototype, 'arrayBuffer', result => {
      result.then(value => scan(value, 'response-buffer')).catch(() => {});
    });
  }
  restorers.push(
    installGeneratedManifestHooks(
      window,
      (text, source) => api.emitInlineManifest(text, location.href, location.href, source),
      api.consumeGeneratedManifestBudget
    )
  );

  const OriginalWorker = window.Worker;
  if (typeof OriginalWorker !== 'function' || typeof URL.createObjectURL !== 'function') return;
  const marker = `ld-firefly-worker-${Math.random().toString(36).slice(2)}`;
  const workers = new Set();
  const bootstrapUrls = new Map();
  restorers.push(() => {
    for (const reference of workers) {
      try { reference.deref()?.postMessage({ __ldFireflyWorkerControl: marker }); } catch (_) {}
    }
    for (const [url, timer] of bootstrapUrls) { clearTimeout(timer); URL.revokeObjectURL(url); }
    workers.clear();
    bootstrapUrls.clear();
  });

  const workerPrelude = (markerValue, workerUrl) => `
    (() => {
      const marker = ${JSON.stringify(markerValue)};
      const workerBase = ${JSON.stringify(workerUrl)};
      let active = true, reports = 0;
      const report = value => { if (!active || ++reports > 1000) return; try { self.postMessage({ __ldFireflyWorkerProbe: marker, value }); } catch (_) {} };
      const walk = (value, seen = new WeakSet(), depth = 0, state = { nodes: 0 }) => {
        if (!active || state.nodes++ > 10000 || depth > 10 || value == null) return;
        if (typeof value === 'string') {
          if (value.length <= 65536 && (/^[a-f0-9]{32}$/i.test(value) || value.length === 16 || /\\.(?:m3u8?|mpd|mp4|webm|m4s|ts|key)(?:$|[?#&])/i.test(value) || value.includes('#EXTM3U') || /<(?:[\\w.-]+:)?MPD(?:\\s|>)/.test(value))) report(value);
          return;
        }
        if ((value instanceof ArrayBuffer || ArrayBuffer.isView(value)) && value.byteLength === 16) { report(value); return; }
        if (typeof value !== 'object' || seen.has(value)) return;
        seen.add(value);
        if (Array.isArray(value)) { for (let i = 0; i < value.length && state.nodes <= 10000; i += 1) walk(value[i], seen, depth + 1, state); }
        else { for (const key in value) { if (state.nodes > 10000) break; if (Object.prototype.hasOwnProperty.call(value, key)) walk(value[key], seen, depth + 1, state); } }
      };
      const originalParse = JSON.parse;
      let generatedBytes = 0;
      const stopGeneratedManifest = (${installGeneratedManifestHooks.toString()})(self, text => {
        if (!active || ++reports > 1000) return;
        self.postMessage({ __ldFireflyWorkerProbe: marker, generatedManifest: text });
      }, bytes => { generatedBytes = Math.min(16 * 1024 * 1024 + 1, generatedBytes + bytes); return generatedBytes <= 16 * 1024 * 1024; }, workerBase);
      JSON.parse = function (...args) { const result = Reflect.apply(originalParse, this, args); try { walk(result); } catch (_) {} return result; };
      const originalAtob = self.atob;
      if (originalAtob) self.atob = function (...args) { const result = Reflect.apply(originalAtob, this, args); try { walk(result); } catch (_) {} return result; };
      const originalDecode = self.TextDecoder?.prototype?.decode;
      if (originalDecode) TextDecoder.prototype.decode = function (...args) { const result = Reflect.apply(originalDecode, this, args); try { walk(result); } catch (_) {} return result; };
      const originalResponseText = self.Response?.prototype?.text;
      if (originalResponseText) Response.prototype.text = function (...args) { return Reflect.apply(originalResponseText, this, args).then(result => { if (result.length <= ${2 * 1024 * 1024}) walk(result); return result; }); };
      const originalResponseBuffer = self.Response?.prototype?.arrayBuffer;
      if (originalResponseBuffer) Response.prototype.arrayBuffer = function (...args) { return Reflect.apply(originalResponseBuffer, this, args).then(result => { walk(result); return result; }); };
      const originalImportScripts = self.importScripts?.bind(self);
      if (originalImportScripts) self.importScripts = (...urls) => originalImportScripts(...urls.map(url => new URL(String(url), workerBase).href));
      const wrappers = { parse: JSON.parse, atob: self.atob, decode: self.TextDecoder?.prototype?.decode, text: self.Response?.prototype?.text, buffer: self.Response?.prototype?.arrayBuffer };
      self.addEventListener('message', event => {
        if (event.data?.__ldFireflyWorkerControl !== marker) return;
        event.stopImmediatePropagation(); active = false; stopGeneratedManifest();
        if (JSON.parse === wrappers.parse) JSON.parse = originalParse;
        if (self.atob === wrappers.atob) self.atob = originalAtob;
        if (originalDecode && TextDecoder.prototype.decode === wrappers.decode) TextDecoder.prototype.decode = originalDecode;
        if (originalResponseText && Response.prototype.text === wrappers.text) Response.prototype.text = originalResponseText;
        if (originalResponseBuffer && Response.prototype.arrayBuffer === wrappers.buffer) Response.prototype.arrayBuffer = originalResponseBuffer;
      });
    })();
  `;

  function WrappedWorker(scriptUrl, options) {
    if (!new.target) return Reflect.apply(OriginalWorker, this, [scriptUrl, options]);
    let resolved;
    try { resolved = new URL(String(scriptUrl), location.href); } catch (_) { return new OriginalWorker(scriptUrl, options); }
    if (options?.type === 'module' || resolved.origin !== location.origin || !/^https?:$/.test(resolved.protocol)) return new OriginalWorker(scriptUrl, options);
    for (const reference of workers) if (!reference.deref()) workers.delete(reference);
    if (workers.size >= 64) return new OriginalWorker(scriptUrl, options);
    let bootstrapUrl;
    try {
      const bootstrap = `${workerPrelude(marker, resolved.href)}\nimportScripts(${JSON.stringify(resolved.href)});`;
      bootstrapUrl = URL.createObjectURL(new Blob([bootstrap], { type: 'text/javascript' }));
      const worker = new OriginalWorker(bootstrapUrl, options);
      if (typeof WeakRef !== 'undefined') workers.add(new WeakRef(worker));
      worker.addEventListener('message', event => {
        if (event.data?.__ldFireflyWorkerProbe !== marker) return;
        event.stopImmediatePropagation();
        if (typeof event.data.generatedManifest === 'string') {
          const text = event.data.generatedManifest;
          if (active && text.length <= 512 * 1024 && api.consumeGeneratedManifestBudget(new TextEncoder().encode(text).byteLength)) {
            api.emitInlineManifest(text, resolved.href, resolved.href, 'worker-generated-hls');
          }
        } else if (active) {
          api.scanValue(event.data.value, resolved.href, 'worker');
          findKeys(event.data.value, 'worker');
        }
      });
      const timer = setTimeout(() => { URL.revokeObjectURL(bootstrapUrl); bootstrapUrls.delete(bootstrapUrl); }, 30000);
      bootstrapUrls.set(bootstrapUrl, timer);
      return worker;
    } catch (_) {
      if (bootstrapUrl) URL.revokeObjectURL(bootstrapUrl);
      return new OriginalWorker(scriptUrl, options);
    }
  }
  Object.setPrototypeOf(WrappedWorker, OriginalWorker);
  WrappedWorker.prototype = OriginalWorker.prototype;
  window.Worker = WrappedWorker;
  restorers.push(() => { if (window.Worker === WrappedWorker) window.Worker = OriginalWorker; });
})();
"""

PICKER_JS = r"""(() => {
  if (window.__ldFireflyPicker) return;
  const pickableTags = new Set(['VIDEO', 'AUDIO', 'IMG']);
  const swallowedEvents = ['pointerdown', 'pointerup', 'mousedown', 'mouseup', 'click', 'dblclick'];
  let picker = null;
  let listenersInstalled = false;

  const send = payload => {
    const api = window.__ldFireflyProbeApi;
    if (api?.send) { api.send(payload); return; }
    try { window.__ldStreamFirefly?.(JSON.stringify(payload)); } catch (_) {}
  };

  const mediaAt = (x, y) => {
    const stack = document.elementsFromPoint?.(x, y) || [];
    const seen = new Set();
    const search = (elements, depth) => {
      for (const element of elements) {
        if (seen.has(element)) continue;
        seen.add(element);
        if (pickableTags.has(element.tagName)) return element;
        if (element.shadowRoot && depth < 4) {
          const found = search(element.shadowRoot.elementsFromPoint?.(x, y) || [], depth + 1);
          if (found) return found;
        }
      }
      return null;
    };
    return search(stack, 0) || [...document.querySelectorAll('video')].find(video => {
      const rect = video.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0 && x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
    }) || null;
  };

  const mediaSize = element => ({
    width: element.videoWidth || element.naturalWidth || 0,
    height: element.videoHeight || element.naturalHeight || 0
  });

  const clock = seconds => {
    const whole = Math.round(seconds);
    const hours = Math.floor(whole / 3600);
    const rest = `${String(Math.floor(whole / 60) % 60).padStart(2, '0')}:${String(whole % 60).padStart(2, '0')}`;
    return hours ? `${hours}:${rest}` : rest;
  };

  const pickLabel = element => {
    const { width, height } = mediaSize(element);
    const duration = element.duration === Infinity ? '直播' : Number.isFinite(element.duration) && element.duration > 0 ? clock(element.duration) : '';
    return [element.tagName.toLowerCase(), [width && height ? `${width}×${height}` : '', duration].filter(Boolean).join(' · ')];
  };

  const pickOf = element => {
    const urls = [];
    const add = value => {
      if (typeof value !== 'string' || !value.trim() || urls.length >= 32) return;
      let url;
      try { url = new URL(value.trim(), document.baseURI).href; } catch (_) { return; }
      if (/^(?:https?|blob):/i.test(url) && url.length <= 4096 && !urls.includes(url)) urls.push(url);
    };
    const addSrcset = value => {
      const input = String(value || '');
      let i = 0;
      while (i < input.length) {
        while (i < input.length && /[\s,]/.test(input[i])) i += 1;
        const start = i;
        while (i < input.length && !/\s/.test(input[i])) i += 1;
        const url = input.slice(start, i);
        if (/,$/.test(url)) { add(url.replace(/,+$/, '')); continue; }
        let parens = 0;
        while (i < input.length && (input[i] !== ',' || parens > 0)) {
          if (input[i] === '(') parens += 1;
          else if (input[i] === ')') parens -= 1;
          i += 1;
        }
        i += 1;
        add(url);
      }
    };
    add(element.currentSrc);
    add(element.src);
    if (element.tagName === 'IMG') {
      addSrcset(element.srcset);
      if (element.parentElement?.tagName === 'PICTURE') element.parentElement.querySelectorAll('source').forEach(s => addSrcset(s.srcset));
    } else {
      element.querySelectorAll('source').forEach(s => add(s.src));
    }
    const kind = element.tagName === 'IMG' ? 'image' : element.tagName === 'AUDIO' ? 'audio' : 'video';
    return {
      kind,
      urls,
      poster: kind === 'video' ? element.poster || null : null,
      duration: Number.isFinite(element.duration) && element.duration > 0 ? element.duration : 0,
      ...mediaSize(element)
    };
  };

  function ensureListeners() {
    if (listenersInstalled) return;
    listenersInstalled = true;
    for (const type of ['pointermove', 'scroll', 'keydown', ...swallowedEvents]) {
      window.addEventListener(type, event => { picker?.handlers.get(event.type)?.(event); }, true);
    }
  }

  function stop() {
    if (!picker) return;
    const { host, cursor } = picker;
    picker = null;
    host.remove();
    cursor.remove();
  }

  function start() {
    ensureListeners();
    stop();
    const host = document.createElement('div');
    const shadow = host.attachShadow({ mode: 'closed' });
    shadow.innerHTML = '<style>:host{all:initial;position:fixed;inset:0;z-index:2147483645;pointer-events:none}.box{position:fixed;display:none;box-sizing:border-box;border:2px solid #2a8b76;border-radius:3px;background:rgba(42,139,118,.2)}.label{position:fixed;display:none;padding:3px 7px;border-radius:4px;background:#2a8b76;color:#fff;font:600 11px/1.4 "Segoe UI",system-ui,sans-serif;white-space:nowrap;box-shadow:0 2px 6px rgba(0,0,0,.25)}.label span{font-weight:400;opacity:.85;margin-left:6px}</style><div class="box"></div><div class="label"></div>';
    const box = shadow.querySelector('.box');
    const label = shadow.querySelector('.label');
    const cursor = document.createElement('style');
    cursor.textContent = '*,*::before,*::after{cursor:crosshair!important}';
    let point = null;
    const highlight = () => {
      const element = point && mediaAt(point.x, point.y);
      if (!element) { box.style.display = label.style.display = 'none'; return; }
      const rect = element.getBoundingClientRect();
      Object.assign(box.style, { display: 'block', left: `${rect.left}px`, top: `${rect.top}px`, width: `${rect.width}px`, height: `${rect.height}px` });
      const [tag, detail] = pickLabel(element);
      label.textContent = tag;
      if (detail) { const span = document.createElement('span'); span.textContent = detail; label.append(span); }
      Object.assign(label.style, {
        display: 'block',
        left: `${Math.max(4, rect.left)}px`,
        top: `${rect.top > 30 ? rect.top - 26 : Math.min(rect.bottom + 6, innerHeight - 26)}px`
      });
    };
    const finish = element => {
      stop();
      send({ type: 'pick', pick: pickOf(element) });
    };
    const swallow = event => {
      if (!event.isTrusted) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      if (event.type !== 'click') return;
      const element = mediaAt(event.clientX, event.clientY);
      if (element) finish(element);
    };
    const handlers = new Map([
      ['pointermove', event => { if (!event.isTrusted) return; point = { x: event.clientX, y: event.clientY }; highlight(); }],
      ['scroll', highlight],
      ['keydown', event => {
        if (!event.isTrusted || event.key !== 'Escape') return;
        event.preventDefault();
        event.stopImmediatePropagation();
        stop();
        send({ type: 'pick_cancel' });
      }],
      ...swallowedEvents.map(type => [type, swallow])
    ]);
    (document.documentElement || document.body).append(host, cursor);
    picker = { host, cursor, handlers };
  }

  window.__ldFireflyPicker = Object.freeze({ start, stop });
})();
"""
