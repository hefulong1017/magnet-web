/* 自定义播放器：直连 Range 播放 / hls.js 分片转码 / 字幕 / 多音轨 / 清晰度切换。 */
(function () {
  'use strict';

  let active = null; // 当前挂载实例，供 unmount 调用

  function mount(container, options) {
    if (active) active.destroy();
    const ctx = options.ctx;
    const taskId = options.taskId;
    let currentIndex = Number(options.index);
    const esc = ctx.esc;
    const icon = ctx.icon;

    const S = {
      destroyed: false,
      root: container,
      playback: null,
      task: null,
      quality: 'direct',        // direct | hls
      audioIndex: 0,
      subtitleIndex: null,
      media: null,
      hls: null,
      mediaToken: 0,
      hlsRetries: 0,
      hlsRetryTimer: null,
      pollingTimer: null,
      probeRetryTimer: null,
      overlayActions: {},
      playableFiles: [],
      sideTotal: 0,
      keyHandler: null,
      eventHandler: null,
      fullscreenHandler: null,
    };

    // ------------------------------------------------------------------
    // 基础工具
    // ------------------------------------------------------------------
    function clock(sec) {
      const s = Number.isFinite(sec) && sec > 0 ? Math.floor(sec) : 0;
      const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
      return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`
        : `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
    }
    function $(sel) { return S.root.querySelector(sel); }
    function setIcon(btn, name) {
      if (!btn) return;
      const use = btn.querySelector('use');
      if (use) use.setAttribute('href', `#i-${name}`);
      else btn.innerHTML = icon(name);
    }
    function clearTimer(key) {
      if (S[key]) { clearTimeout(S[key]); S[key] = null; }
    }
    function currentTime() {
      return S.media && Number.isFinite(S.media.currentTime) ? S.media.currentTime : 0;
    }
    function currentDuration() {
      if (S.media && Number.isFinite(S.media.duration) && S.media.duration > 0) return S.media.duration;
      return Number(S.playback && S.playback.probe && S.playback.probe.duration) || 0;
    }
    function isAudioMode() {
      return !!(S.playback && S.playback.probe && S.playback.probe.has_video === false);
    }
    function downloadUrl() { return `/api/download/${taskId}/${currentIndex}`; }

    function fileName() {
      return (S.playback && S.playback.file && S.playback.file.path)
        || (S.task && S.task.name) || `文件 ${currentIndex}`;
    }

    // ------------------------------------------------------------------
    // 遮罩层 / 缓冲 / 错误
    // ------------------------------------------------------------------
    function showOverlay(opts) {
      const overlay = $('#videoOverlay');
      if (!overlay) return;
      S.overlayActions = {};
      const actions = opts.actions || [];
      const buttons = actions.map((action, i) => {
        const key = `a${i}`;
        S.overlayActions[key] = action;
        if (action.href) {
          return `<a class="btn ${action.primary ? 'btn-primary' : ''}" href="${esc(action.href)}">${esc(action.label)}</a>`;
        }
        return `<button type="button" class="btn ${action.primary ? 'btn-primary' : ''}" data-overlay-action="${key}">${esc(action.label)}</button>`;
      }).join('');
      overlay.className = `video-overlay${opts.error ? ' error' : ''}`;
      const visual = opts.spinner
        ? '<div class="spinner lg"></div>'
        : `<div class="overlay-icon">${icon(opts.error ? 'alert' : 'play', 'icon icon-lg')}</div>`;
      overlay.innerHTML = `${visual}<h3>${esc(opts.title || '')}</h3><p>${esc(opts.text || '')}</p>${buttons ? `<div class="overlay-actions">${buttons}</div>` : ''}`;
      overlay.hidden = false;
      const center = $('#centerPlay');
      if (center) center.hidden = true;
    }

    function hideOverlay() {
      const overlay = $('#videoOverlay');
      if (overlay) overlay.hidden = true;
    }

    function showBuffer(show, text) {
      const tag = $('#bufferingTag');
      if (!tag) return;
      if (text) { const span = tag.querySelector('.buffering-text'); if (span) span.textContent = text; }
      tag.hidden = !show;
    }

    function updateCenterPlay() {
      const center = $('#centerPlay');
      if (!center || !S.media) return;
      const overlay = $('#videoOverlay');
      const overlayVisible = overlay && !overlay.hidden;
      const shouldShow = S.media.paused && !S.media.ended && !overlayVisible
        && S.media.readyState >= 2 && !S.media.error;
      center.hidden = !shouldShow;
    }

    function mediaErrorText() {
      const err = S.media && S.media.error;
      if (!err) return '播放器遇到未知错误。';
      if (err.code === 2) return '读取视频数据失败：所需位置可能尚未下载完成、任务已暂停，或网络连接中断。';
      if (err.code === 3) return '浏览器解码视频失败：文件可能损坏，当前编码无法由浏览器处理。可尝试切换到“转码”。';
      if (err.code === 4) return '视频格式或地址不受浏览器支持。可尝试切换到“转码”，或下载后用本地播放器打开。';
      return '播放器遇到未知错误。';
    }

    function showMediaError(title, text) {
      if (S.destroyed) return;
      clearTimer('hlsRetryTimer');
      showBuffer(false);
      const canHls = S.playback && S.playback.transcode_available && S.quality !== 'hls';
      const actions = [{ label: '重试', action: 'retry-media', primary: true }, { label: '下载文件', href: downloadUrl() }];
      if (canHls) actions.unshift({ label: '切换到转码', action: 'switch-hls', primary: false });
      showOverlay({ title: title || '播放失败', text: text || '请稍后重试，或下载文件后使用本地播放器。', error: true, actions });
    }

    // ------------------------------------------------------------------
    // 页面骨架
    // ------------------------------------------------------------------
    function headerHtml(statusText, statusClass) {
      const shown = statusText || '加载中';
      return `
        <div class="player-head">
          <div class="player-head-left">
            <a class="back-link" href="#/task/${esc(taskId)}">${icon('back')}<span>返回任务</span></a>
            <span class="crumb-sep">/</span>
            <h1 class="player-title" title="${esc(fileName())}">${esc(fileName())}</h1>
          </div>
          <div class="player-head-right">
            <span class="badge ${statusClass || 'neutral'}" id="taskStateBadge"><i class="dot"></i><span id="taskStateText">${esc(shown)}</span></span>
            <button class="btn btn-sm" id="taskToggleBtn" type="button" hidden>${icon('pause')}<span>暂停任务</span></button>
            <a class="btn btn-sm" id="headDownload" href="${esc(downloadUrl())}" download>${icon('download')}<span>下载</span></a>
          </div>
        </div>`;
    }

    function sideHtml() {
      return `
        <aside class="player-side">
          <div class="player-side-head">
            <h3>${icon('list')}可播放文件</h3>
            <span id="playlistCount"></span>
          </div>
          <div class="playlist" id="playlist"></div>
        </aside>`;
    }

    function renderWaitingShell(overlayOpts) {
      S.root.innerHTML = `
        ${headerHtml('准备中', 'amber')}
        <div class="player-layout">
          <div class="player-main">
            <div class="player-stage">
              <div class="video-viewport" id="viewport">
                <div class="video-overlay" id="videoOverlay"></div>
              </div>
            </div>
            <p class="player-footnote" id="playerFootnote">正在准备播放数据。任务运行中时，播放会自动把当前文件设为最高优先级并按顺序下载。</p>
          </div>
          ${sideHtml()}
        </div>`;
      showOverlay(overlayOpts);
      renderPlaylist();
      updateTaskHeader();
    }

    function renderPlayerShell() {
      const p = S.playback;
      const audioMode = isAudioMode();
      const video = (p.probe && p.probe.video) || null;
      const canDirect = p.mode === 'direct';
      const canHls = !!p.transcode_available;
      const qualityOptions = [];
      qualityOptions.push(`<option value="direct" ${S.quality === 'direct' ? 'selected' : ''} ${canDirect ? '' : 'disabled'}>${canDirect ? '原画（直连）' : '原画（当前格式不支持）'}</option>`);
      if (canHls) qualityOptions.push(`<option value="hls" ${S.quality === 'hls' ? 'selected' : ''}>即时转码（HLS）</option>`);
      const tracks = p.audio_tracks || [];
      const audioOptions = tracks.map(t => {
        const label = `音轨 ${t.index + 1}${t.language && t.language !== 'und' ? ' · ' + t.language : ''}${t.title ? ' · ' + t.title : ''} · ${(t.codec || '').toUpperCase()}`;
        return `<option value="${t.index}" ${t.index === S.audioIndex ? 'selected' : ''}>${esc(label)}</option>`;
      }).join('') || '<option value="0">无音轨</option>';
      const subs = p.subtitles || [];
      const subtitleOptions = `<option value="">字幕：关闭</option>` + subs.map(s =>
        `<option value="${s.index}">${esc(s.label)}${s.match ? '（匹配）' : ''}</option>`).join('');
      const audioArt = audioMode ? `
        <div class="audio-art" id="audioArt">
          <div class="audio-art-disc">${icon('music', 'icon icon-lg')}</div>
          <strong>${esc(fileName().split('/').pop())}</strong>
          <span>${esc(((p.audio_tracks || [])[0] || {}).codec || '音频').toUpperCase()} · ${Math.round((p.file.size || 0) / 1024)} KB</span>
        </div>` : '';
      const resBadge = video ? `${video.width}×${video.height}${video.codec ? ' · ' + video.codec.toUpperCase() : ''}` : ((p.audio_tracks || [])[0] ? ((p.audio_tracks[0].codec || '').toUpperCase()) : '音视频');

      S.root.innerHTML = `
        ${headerHtml('', 'neutral')}
        <div class="player-layout">
          <div class="player-main">
            <div class="player-stage" id="stage">
              <div class="video-viewport${audioMode ? ' audio-mode' : ''}" id="viewport">
                ${audioArt}
                <div class="video-top-badges">
                  <span class="vbadge" id="badgeMode">${S.quality === 'hls' ? '转码 HLS' : '原画直连'}</span>
                  <span class="vbadge">${esc(resBadge)}</span>
                </div>
                <div class="buffering-tag" id="bufferingTag" hidden><span class="spinner"></span><span class="buffering-text">缓冲中…</span></div>
                <button type="button" class="center-play" id="centerPlay" aria-label="播放" hidden>${icon('play', 'icon icon-xl')}</button>
                <div class="video-overlay" id="videoOverlay" hidden></div>
              </div>
              <div class="player-controls">
                <div class="seek-row">
                  <span class="time-text"><b id="timeCur">00:00</b> / <span id="timeDur">00:00</span></span>
                  <input type="range" class="range seek" id="seek" min="0" max="1000" step="1" value="0" aria-label="播放进度" style="--p:0%">
                </div>
                <div class="controls-row">
                  <button type="button" class="icon-btn control-play" id="playBtn" aria-label="播放/暂停">${icon('play')}</button>
                  <button type="button" class="icon-btn" id="back10Btn" aria-label="后退 10 秒" title="后退 10 秒">${icon('back10')}</button>
                  <button type="button" class="icon-btn" id="fwd10Btn" aria-label="前进 10 秒" title="前进 10 秒">${icon('forward10')}</button>
                  <div class="volume-wrap">
                    <button type="button" class="icon-btn" id="muteBtn" aria-label="静音" title="静音">${icon('volume')}</button>
                    <input type="range" class="range volume" id="volumeRange" min="0" max="1" step="0.02" value="1" aria-label="音量" style="--p:100%">
                  </div>
                  <span class="ctrl-spacer"></span>
                  <label class="ctrl-label"><span>倍速</span>
                    <select class="ctrl-select" id="speedSel" aria-label="播放倍速">
                      <option value="0.5">0.5×</option><option value="0.75">0.75×</option><option value="1" selected>1.0×</option>
                      <option value="1.25">1.25×</option><option value="1.5">1.5×</option><option value="1.75">1.75×</option><option value="2">2.0×</option>
                    </select>
                  </label>
                  <label class="ctrl-label"><span>清晰度</span>
                    <select class="ctrl-select" id="qualitySel" aria-label="清晰度">${qualityOptions.join('')}</select>
                  </label>
                  <label class="ctrl-label" id="audioLabel" ${tracks.length <= 1 ? 'hidden' : ''}><span>音轨</span>
                    <select class="ctrl-select" id="audioSel" aria-label="音轨">${audioOptions}</select>
                  </label>
                  <label class="ctrl-label" id="subtitleLabel" ${(subs.length === 0 || audioMode) ? 'hidden' : ''}><span>字幕</span>
                    <select class="ctrl-select" id="subtitleSel" aria-label="字幕">${subtitleOptions}</select>
                  </label>
                  <a class="icon-btn download-ctrl" href="${esc(downloadUrl())}" download aria-label="下载当前文件" title="下载当前文件">${icon('download')}</a>
                  <button type="button" class="icon-btn" id="fullscreenBtn" aria-label="全屏" title="全屏">${icon('fullscreen')}</button>
                </div>
              </div>
            </div>
            <p class="player-footnote" id="playerFootnote">
              ${S.playback.mode === 'hls' || canHls ? '拖动到尚未转码的位置时，后端会按 6 秒分片即时转码；若数据未下载到该位置，会先等待下载。' : '原画直连由浏览器原生播放；若需切换音轨或遇到兼容问题，可切换到“转码”。'}
            </p>
          </div>
          ${sideHtml()}
        </div>`;
      renderPlaylist();
      bindControls();
      updateTaskHeader();
    }

    function renderPlaylist() {
      const box = $('#playlist');
      if (!box) return;
      const countEl = $('#playlistCount');
      const list = S.playableFiles || [];
      if (countEl) countEl.textContent = S.sideTotal > list.length ? `${list.length} / ${S.sideTotal}` : `${list.length} 个`;
      if (!list.length) {
        box.innerHTML = `<div class="player-side-empty">没有可在线播放的音视频文件。</div>`;
        return;
      }
      box.innerHTML = list.map(item => `
        <button type="button" class="playlist-item${item.index === currentIndex ? ' current' : ''}" data-file-index="${item.index}" title="${esc(item.path)}">
          <span class="kind-icon ${esc(item.kind)}">${icon(item.kind === 'audio' ? 'music' : 'film')}</span>
          <span class="playlist-info">
            <span class="playlist-name">${esc(item.path)}</span>
            <span class="playlist-meta">${ctx.fmtBytes(item.size)} · ${item.selected ? '已选择下载' : '未选择'}</span>
          </span>
        </button>`).join('') + (S.sideTotal > list.length ? `<div class="player-side-empty">文件过多，仅显示前 ${list.length} 个可播放文件。</div>` : '');
    }

    async function loadSideList() {
      try {
        const detail = await window.MWApi.get(`/api/torrents/${taskId}?file_offset=0&file_limit=500`);
        const total = detail.files_total || 0;
        let all = detail.files || [];
        if (total > 500) {
          const maxFetch = Math.min(total, 2000);
          for (let offset = 500; offset < maxFetch; offset += 500) {
            const page = await window.MWApi.get(`/api/torrents/${taskId}?file_offset=${offset}&file_limit=500`);
            all = all.concat(page.files || []);
            if (!page.files || !page.files.length) break;
          }
        }
        if (S.destroyed) return;
        S.sideTotal = all.filter(f => f.playable).length;
        S.playableFiles = all.filter(f => f.playable).slice(0, 2000);
        S.task = Object.assign({}, S.task || {}, detail);
        renderPlaylist();
        updateTaskHeader();
      } catch (err) {
        if (S.destroyed) return;
        if (err.status === 404) {
          ctx.navigate('/');
        }
      }
    }

    function updateTaskHeader() {
      const badge = $('#taskStateBadge');
      const text = $('#taskStateText');
      const btn = $('#taskToggleBtn');
      if (!badge || !text || !S.task) return;
      const info = ctx.stateInfo(S.task.state);
      badge.className = `badge ${info.tone}`;
      let label = info.label;
      if (S.task.state === 'downloading' || S.task.state === 'seeding') {
        label += ` · ${Math.round((S.task.progress || 0) * 100)}%`;
      }
      text.textContent = label;
      const canToggle = ['paused', 'error', 'queued', 'ready', 'downloading', 'seeding', 'metadata'].includes(S.task.state);
      btn.hidden = !canToggle;
      const paused = S.task.desired === 'paused' || S.task.state === 'paused' || S.task.state === 'error';
      btn.innerHTML = `${icon(paused ? 'play' : 'pause')}<span>${paused ? '继续任务' : '暂停任务'}</span>`;
      btn.dataset.action = paused ? 'resume' : 'pause';
    }

    // ------------------------------------------------------------------
    // 媒体初始化与切换
    // ------------------------------------------------------------------
    function buildHlsUrl() {
      const p = S.playback;
      const audio = Math.max(0, Math.min(Number(S.audioIndex) || 0, Math.max(0, (p.audio_tracks || []).length - 1)));
      const force = p.mode === 'direct' ? 1 : 0;
      return `${p.hls_url}?audio=${audio}${force ? '&force=1' : ''}`;
    }

    function destroyMedia() {
      clearTimer('hlsRetryTimer');
      clearTimer('pollingTimer');
      clearTimer('probeRetryTimer');
      if (S.hls) {
        try { S.hls.destroy(); } catch (_) {}
        S.hls = null;
      }
      if (S.media) {
        const old = S.media;
        try { old.pause(); } catch (_) {}
        try { old.removeAttribute('src'); old.load(); } catch (_) {}
        try { old.remove(); } catch (_) {}
      }
      S.media = null;
    }

    function initMedia(resumeTime, autoplay) {
      const p = S.playback;
      if (!p || S.destroyed) return;
      destroyMedia();
      const token = ++S.mediaToken;
      const viewport = $('#viewport');
      if (!viewport) return;
      const audioMode = isAudioMode();
      const old = viewport.querySelector('#mediaEl');
      if (old) old.remove();

      const media = document.createElement(audioMode ? 'audio' : 'video');
      media.id = 'mediaEl';
      media.setAttribute('playsinline', '');
      media.setAttribute('webkit-playsinline', '');
      media.preload = 'auto';
      if (!audioMode) media.poster = '';
      viewport.insertBefore(media, viewport.firstChild);
      S.media = media;

      let seekApplied = false;
      const wantedResume = Math.max(0, Number(resumeTime) || 0);

      function applyResume(forceSet) {
        if (seekApplied && !forceSet) return;
        const d = Number.isFinite(media.duration) && media.duration > 0 ? media.duration : currentDuration();
        if (wantedResume > 0.2 && d > 0) {
          seekApplied = true;
          try { media.currentTime = Math.min(wantedResume, Math.max(0, d - 0.15)); } catch (_) {}
        } else if (wantedResume <= 0.2) {
          seekApplied = true;
        }
      }

      let autoStarted = false;
      function tryPlay() {
        if (S.destroyed || token !== S.mediaToken) return;
        const promise = media.play();
        if (promise && promise.catch) {
          promise.catch(() => {
            if (token !== S.mediaToken) return;
            showBuffer(false);
            updateCenterPlay();
          });
        }
      }
      function maybeAutoPlay() {
        // 只在首次准备好时自动播放一次；之后用户暂停/拖动不会被强行恢复播放
        if (!autoplay || autoStarted) return;
        autoStarted = true;
        tryPlay();
      }

      media.addEventListener('loadedmetadata', () => {
        if (token !== S.mediaToken) return;
        applyResume(false);
        hideOverlay();
        showBuffer(true, '缓冲中…');
        updateTimeUI();
        maybeAutoPlay();
      });
      media.addEventListener('durationchange', () => { if (token === S.mediaToken) updateTimeUI(); });
      media.addEventListener('canplay', () => {
        if (token !== S.mediaToken) return;
        hideOverlay();
        showBuffer(false);
        if (autoplay && wantedResume > 0.2 && !seekApplied) applyResume(false);
        updateCenterPlay();
        maybeAutoPlay();
      });
      media.addEventListener('loadeddata', () => { if (token === S.mediaToken) { hideOverlay(); updateCenterPlay(); } });
      media.addEventListener('playing', () => {
        if (token !== S.mediaToken) return;
        S.hlsRetries = 0;
        hideOverlay();
        showBuffer(false);
        const art = $('#audioArt'); if (art) art.classList.add('playing');
        updatePlayButton();
        updateCenterPlay();
      });
      media.addEventListener('play', () => { if (token === S.mediaToken) { updatePlayButton(); updateCenterPlay(); } });
      media.addEventListener('pause', () => {
        if (token !== S.mediaToken) return;
        const art = $('#audioArt'); if (art) art.classList.remove('playing');
        updatePlayButton(); updateCenterPlay();
      });
      media.addEventListener('waiting', () => {
        if (token !== S.mediaToken || media.ended) return;
        showBuffer(true, S.quality === 'hls' ? '缓冲中 / 正在转码或下载…' : '缓冲中 / 正在下载…');
      });
      media.addEventListener('stalled', () => {
        if (token !== S.mediaToken || media.ended) return;
        showBuffer(true, '网络较慢，正在等待数据…');
      });
      media.addEventListener('seeking', () => {
        if (token !== S.mediaToken) return;
        if (S.quality === 'hls') showBuffer(true, '正在定位并转码…');
      });
      media.addEventListener('seeked', () => {
        if (token !== S.mediaToken) return;
        if (media.readyState >= 3) showBuffer(false);
      });
      media.addEventListener('timeupdate', () => { if (token === S.mediaToken) updateTimeUI(); });
      media.addEventListener('progress', () => { if (token === S.mediaToken) updateTimeUI(); });
      media.addEventListener('ended', () => {
        if (token !== S.mediaToken) return;
        showBuffer(false); updatePlayButton(); updateCenterPlay();
      });
      media.addEventListener('error', () => {
        if (token !== S.mediaToken || S.destroyed) return;
        // hls.js 自己会先处理错误并尝试恢复；只有非 HLS 或 hls 已销毁时才显示底层错误
        if (S.quality === 'hls' && S.hls) return;
        showMediaError('无法播放该文件', mediaErrorText());
      });
      media.addEventListener('volumechange', () => { if (token === S.mediaToken) updateVolumeUI(); });
      media.addEventListener('ratechange', () => {
        if (token !== S.mediaToken) return;
        const sel = $('#speedSel'); if (sel) sel.value = String(media.playbackRate);
      });

      if (S.quality === 'hls') {
        const url = buildHlsUrl();
        const HlsCtor = window.Hls;
        if (HlsCtor && HlsCtor.isSupported && HlsCtor.isSupported()) {
          const hls = new HlsCtor({
            enableWorker: true,
            lowLatencyMode: false,
            backBufferLength: 90,
            maxBufferLength: 30,
            maxMaxBufferLength: 90,
            startPosition: wantedResume > 0.2 ? wantedResume : -1,
            manifestLoadingMaxRetry: 3,
            manifestLoadingRetryDelay: 1500,
            levelLoadingMaxRetry: 3,
            levelLoadingRetryDelay: 1500,
            fragLoadingMaxRetry: 3,
            fragLoadingRetryDelay: 1200,
          });
          S.hls = hls;
          hls.on(HlsCtor.Events.MANIFEST_PARSED, () => {
            if (token !== S.mediaToken) return;
            applyResume(false);
            maybeAutoPlay();
          });
          hls.on(HlsCtor.Events.FRAG_BUFFERED, () => {
            if (token !== S.mediaToken) return;
            S.hlsRetries = 0;
            if (media.readyState >= 2) { showBuffer(false); hideOverlay(); updateCenterPlay(); }
          });
          hls.on(HlsCtor.Events.FRAG_LOADING, () => {
            if (token !== S.mediaToken) return;
            if (media.readyState < 3 || media.paused) showBuffer(true, '正在获取/转码分片…');
          });
          hls.on(HlsCtor.Events.ERROR, (_evt, data) => {
            if (token !== S.mediaToken || S.destroyed) return;
            if (!data || !data.fatal) return;
            handleHlsFatal(data);
          });
          hls.loadSource(url);
          hls.attachMedia(media);
        } else if (media.canPlayType('application/vnd.apple.mpegurl')) {
          media.src = url;
          media.addEventListener('loadedmetadata', () => { applyResume(false); hideOverlay(); maybeAutoPlay(); }, { once: true });
          media.load();
        } else {
          showOverlay({
            title: '浏览器不支持 HLS 播放',
            text: '当前浏览器未加载 hls.js，也不支持原生 HLS。请使用新版 Chrome / Edge / Firefox / Safari，或下载文件后本地播放。',
            error: true,
            actions: [{ label: '下载文件', href: downloadUrl(), primary: true }],
          });
          return;
        }
      } else {
        media.src = p.stream_url;
        media.load();
        // 直连流若迟到才拿到元数据，loadedmetadata / canplay 中会继续 applyResume + tryPlay
      }

      media.playbackRate = parseFloat(($('#speedSel') || {}).value || '1') || 1;
      applySubtitle();
      updatePlayButton();
      updateVolumeUI();
      updateTimeUI();
    }

    function handleHlsFatal(data) {
      const HlsCtor = window.Hls;
      const hls = S.hls;
      showBuffer(true, '正在等待数据并重试…');
      if (data.type === HlsCtor.ErrorTypes.MEDIA_ERROR) {
        if (S.hlsRetries < 4) {
          S.hlsRetries += 1;
          try { hls.recoverMediaError(); } catch (_) {}
          clearTimer('hlsRetryTimer');
          S.hlsRetryTimer = setTimeout(() => {
            if (S.destroyed || S.quality !== 'hls') return;
            const resume = currentTime();
            const wasPlaying = S.media ? !S.media.paused : true;
            if (S.hlsRetries >= 4) {
              showOverlay({
                title: '转码流解码失败',
                text: '浏览器反复无法解码转码后的视频。可重试、切换到原画（若支持），或下载后用本地播放器打开。',
                error: true,
                actions: [{ label: '重试', action: 'retry-media', primary: true }, { label: '下载文件', href: downloadUrl() }],
              });
            } else {
              initMedia(resume, wasPlaying);
            }
          }, 700);
        } else {
          showOverlay({
            title: '转码流解码失败',
            text: '浏览器无法解码转码后的视频。请重试或下载后用本地播放器打开。',
            error: true,
            actions: [{ label: '重试', action: 'retry-media', primary: true }, { label: '下载文件', href: downloadUrl() }],
          });
        }
        return;
      }
      if (data.type === HlsCtor.ErrorTypes.NETWORK_ERROR) {
        if (S.hlsRetries < 30) {
          S.hlsRetries += 1;
          clearTimer('hlsRetryTimer');
          const delay = Math.min(1200 + S.hlsRetries * 300, 3500);
          S.hlsRetryTimer = setTimeout(() => {
            if (S.destroyed || S.quality !== 'hls') return;
            const resume = currentTime();
            const wasPlaying = S.media ? !S.media.paused : true;
            if (S.hlsRetries > 3) {
              // 连续多次失败后重建 HLS 实例；S.hlsRetries 保留，避免无限自动重试
              initMedia(resume, wasPlaying);
            } else {
              try { S.hls.startLoad(resume || -1); } catch (_) { initMedia(resume, wasPlaying); }
            }
          }, delay);
          return;
        }
        showOverlay({
          title: '分片加载失败',
          text: '所需片段可能尚未下载完成、任务已暂停，或转码失败。请确认任务正在运行后重试；也可以先下载文件再用本地播放器观看。',
          error: true,
          actions: [
            { label: '重试', action: 'retry-media', primary: true },
            { label: '继续任务', action: 'resume-task' },
            { label: '下载文件', href: downloadUrl() },
          ],
        });
        return;
      }
      showOverlay({
        title: '播放出错',
        text: data.details || 'HLS 播放器遇到未知错误，请重试。',
        error: true,
        actions: [{ label: '重试', action: 'retry-media', primary: true }, { label: '下载文件', href: downloadUrl() }],
      });
    }

    function switchQuality(newQuality) {
      const p = S.playback;
      if (!p || newQuality === S.quality) return;
      if (newQuality === 'direct' && p.mode !== 'direct') {
        ctx.toast('当前容器/编码浏览器无法直接播放，只能使用转码。', 'warn');
        const sel = $('#qualitySel'); if (sel) sel.value = S.quality;
        return;
      }
      if (newQuality === 'hls' && !p.transcode_available) {
        ctx.toast('转码不可用：请先安装 ffmpeg 并在设置中启用转码。', 'warn');
        const sel = $('#qualitySel'); if (sel) sel.value = S.quality;
        return;
      }
      const resume = currentTime();
      const wasPlaying = S.media ? !S.media.paused && !S.media.ended : true;
      S.quality = newQuality;
      S.hlsRetries = 0;
      const badge = $('#badgeMode'); if (badge) badge.textContent = newQuality === 'hls' ? '转码 HLS' : '原画直连';
      showOverlay({ title: '正在切换清晰度…', text: newQuality === 'hls' ? '将按 6 秒分片即时转码，并从当前位置继续播放。' : '正在切换回浏览器直连播放。', spinner: true });
      initMedia(resume, wasPlaying);
    }

    // ------------------------------------------------------------------
    // 字幕 / 时间 / 音量 / 控件
    // ------------------------------------------------------------------
    function applySubtitle() {
      const media = S.media;
      if (!media) return;
      const old = media.querySelector('#subTrack');
      if (old) old.remove();
      if (S.subtitleIndex === null || S.subtitleIndex === undefined || isAudioMode()) return;
      const sub = (S.playback.subtitles || []).find(s => String(s.index) === String(S.subtitleIndex));
      if (!sub) return;
      const track = document.createElement('track');
      track.id = 'subTrack';
      track.kind = 'subtitles';
      track.label = sub.label;
      track.srclang = 'zh';
      track.src = sub.url;
      track.default = true;
      track.addEventListener('load', () => {
        try { if (track.track) track.track.mode = 'showing'; } catch (_) {}
      });
      track.addEventListener('error', () => {
        if (S.destroyed) return;
        ctx.toast('字幕加载失败：字幕可能尚未下载完成、尚未勾选，或格式转换失败。', 'error');
        S.subtitleIndex = null;
        const sel = $('#subtitleSel'); if (sel) sel.value = '';
        try { track.remove(); } catch (_) {}
      });
      media.appendChild(track);
      try { if (track.track) track.track.mode = 'showing'; } catch (_) {}
    }

    function updatePlayButton() {
      const btn = $('#playBtn');
      if (!btn || !S.media) return;
      setIcon(btn, S.media.paused ? 'play' : 'pause');
      btn.setAttribute('aria-label', S.media.paused ? '播放' : '暂停');
    }

    function updateTimeUI() {
      const dur = currentDuration();
      const cur = currentTime();
      const curEl = $('#timeCur'), durEl = $('#timeDur'), seek = $('#seek');
      if (curEl) curEl.textContent = clock(cur);
      if (durEl) durEl.textContent = dur > 0 ? clock(dur) : '--:--';
      if (seek && document.activeElement !== seek) {
        const ratio = dur > 0 ? Math.max(0, Math.min(1, cur / dur)) : 0;
        seek.value = String(Math.round(ratio * 1000));
        const pct = (ratio * 100).toFixed(2) + '%';
        seek.style.setProperty('--p', pct);
      }
    }

    function setSeekVisual(ratio) {
      const seek = $('#seek');
      if (!seek) return;
      seek.style.setProperty('--p', (Math.max(0, Math.min(1, ratio)) * 100).toFixed(2) + '%');
      const curEl = $('#timeCur');
      if (curEl) curEl.textContent = clock(ratio * currentDuration());
    }

    function updateVolumeUI() {
      const media = S.media;
      const range = $('#volumeRange');
      const btn = $('#muteBtn');
      const vol = media ? (media.muted ? 0 : media.volume) : 1;
      if (range) { range.value = String(vol); range.style.setProperty('--p', `${Math.round(vol * 100)}%`); }
      if (btn) {
        setIcon(btn, vol <= 0.001 ? 'mute' : 'volume');
        btn.setAttribute('aria-label', vol <= 0.001 ? '取消静音' : '静音');
      }
    }

    function togglePlay() {
      if (!S.media) return;
      const overlay = $('#videoOverlay');
      if (overlay && !overlay.hidden) return;
      if (S.media.paused || S.media.ended) {
        if (S.media.ended) S.media.currentTime = 0;
        const p = S.media.play();
        if (p && p.catch) p.catch(() => { showBuffer(false); updateCenterPlay(); });
      } else {
        S.media.pause();
      }
    }

    function seekTo(seconds) {
      if (!S.media) return;
      const dur = currentDuration();
      if (!(dur > 0)) return;
      const target = Math.max(0, Math.min(dur - 0.05, seconds));
      try {
        S.media.currentTime = target;
        if (S.quality === 'hls') showBuffer(true, '正在定位并转码…');
      } catch (_) {}
      updateTimeUI();
    }

    function toggleFullscreen() {
      const stage = $('#stage');
      if (!stage) return;
      if (document.fullscreenElement === stage || document.webkitFullscreenElement === stage) {
        (document.exitFullscreen || document.webkitExitFullscreen || function () {}).call(document);
        return;
      }
      const media = S.media;
      if (stage.requestFullscreen) stage.requestFullscreen().catch(() => {});
      else if (stage.webkitRequestFullscreen) stage.webkitRequestFullscreen();
      else if (media && media.webkitEnterFullscreen && !isAudioMode()) media.webkitEnterFullscreen();
      else ctx.toast('当前浏览器不支持全屏 API。', 'warn');
    }

    function bindControls() {
      const stage = $('#stage');
      const viewport = $('#viewport');
      const seek = $('#seek');
      const playBtn = $('#playBtn');
      const centerPlay = $('#centerPlay');
      const back10 = $('#back10Btn'), fwd10 = $('#fwd10Btn');
      const muteBtn = $('#muteBtn'), volumeRange = $('#volumeRange');
      const speedSel = $('#speedSel'), qualitySel = $('#qualitySel');
      const audioSel = $('#audioSel'), subtitleSel = $('#subtitleSel');
      const fsBtn = $('#fullscreenBtn');
      const overlay = $('#videoOverlay');
      const taskBtn = $('#taskToggleBtn');

      playBtn && playBtn.addEventListener('click', togglePlay);
      centerPlay && centerPlay.addEventListener('click', (e) => { e.stopPropagation(); togglePlay(); });
      viewport && viewport.addEventListener('click', (e) => {
        if (e.target.closest('button, a, select, input, label')) return;
        if (overlay && !overlay.hidden) return;
        togglePlay();
      });
      viewport && viewport.addEventListener('dblclick', (e) => {
        if (e.target.closest('button, a, select, input, label')) return;
        if (overlay && !overlay.hidden) return;
        toggleFullscreen();
      });
      back10 && back10.addEventListener('click', () => seekTo(currentTime() - 10));
      fwd10 && fwd10.addEventListener('click', () => seekTo(currentTime() + 10));

      let seekPreview = null;
      seek && seek.addEventListener('input', () => {
        const ratio = Number(seek.value) / 1000;
        seekPreview = ratio;
        setSeekVisual(ratio);
      });
      seek && seek.addEventListener('change', () => {
        const ratio = Number(seek.value) / 1000;
        seekPreview = null;
        seekTo(ratio * currentDuration());
      });
      seek && seek.addEventListener('pointerup', () => { /* change 事件负责真正 seek */ });

      muteBtn && muteBtn.addEventListener('click', () => {
        if (!S.media) return;
        if (S.media.muted || S.media.volume === 0) {
          S.media.muted = false;
          if (S.media.volume === 0) S.media.volume = 0.8;
        } else {
          S.media.muted = true;
        }
      });
      volumeRange && volumeRange.addEventListener('input', () => {
        if (!S.media) return;
        const v = Math.max(0, Math.min(1, Number(volumeRange.value)));
        S.media.volume = v;
        S.media.muted = v === 0;
        volumeRange.style.setProperty('--p', `${Math.round(v * 100)}%`);
      });
      speedSel && speedSel.addEventListener('change', () => {
        if (S.media) S.media.playbackRate = parseFloat(speedSel.value) || 1;
        try { localStorage.setItem('mw-speed', speedSel.value); } catch (_) {}
      });
      qualitySel && qualitySel.addEventListener('change', () => switchQuality(qualitySel.value));
      audioSel && audioSel.addEventListener('change', () => {
        const newAudio = parseInt(audioSel.value, 10) || 0;
        if (newAudio === S.audioIndex) return;
        S.audioIndex = newAudio;
        if (S.quality === 'hls') {
          const resume = currentTime();
          const wasPlaying = S.media ? !S.media.paused : true;
          S.hlsRetries = 0;
          showOverlay({ title: '正在切换音轨…', text: '将重新加载转码分片，并从当前位置继续播放。', spinner: true });
          initMedia(resume, wasPlaying);
        } else {
          ctx.toast('原画模式由浏览器自动选择音轨；切换到“转码”后可手动切换音轨。', 'info');
        }
      });
      subtitleSel && subtitleSel.addEventListener('change', () => {
        const val = subtitleSel.value;
        S.subtitleIndex = val === '' ? null : Number(val);
        if (!S.media) return;
        applySubtitle();
        if (S.subtitleIndex !== null) ctx.toast('已开启字幕；若字幕尚未下载，会先自动选择并等待下载。', 'info');
      });
      fsBtn && fsBtn.addEventListener('click', toggleFullscreen);
      document.addEventListener('fullscreenchange', S.fullscreenHandler = () => {
        if (S.destroyed) return;
        setIcon(fsBtn, (document.fullscreenElement === $('#stage')) ? 'exit-fullscreen' : 'fullscreen');
      });

      overlay && overlay.addEventListener('click', async (e) => {
        const btn = e.target.closest('[data-overlay-action]');
        if (!btn) return;
        const action = S.overlayActions[btn.dataset.overlayAction];
        if (!action) return;
        if (action.action === 'retry-media') {
          S.hlsRetries = 0;
          showOverlay({ title: '正在重新加载…', text: '保留当前进度，重新连接播放源。', spinner: true });
          initMedia(currentTime(), true);
        } else if (action.action === 'switch-hls') {
          const sel = $('#qualitySel'); if (sel) sel.value = 'hls';
          switchQuality('hls');
        } else if (action.action === 'resume-task') {
          btn.disabled = true;
          try {
            await window.MWApi.post(`/api/torrents/${taskId}/action`, { action: 'resume' });
            ctx.toast('已继续任务，正在等待数据…', 'info');
            setTimeout(() => { if (!S.destroyed) { S.hlsRetries = 0; initMedia(currentTime(), true); } }, 800);
          } catch (err) {
            btn.disabled = false;
            ctx.toast(err.message || '继续任务失败', 'error');
          }
        } else if (typeof action.run === 'function') {
          action.run();
        }
      });

      taskBtn && taskBtn.addEventListener('click', async () => {
        if (!S.task) return;
        const act = taskBtn.dataset.action === 'resume' ? 'resume' : 'pause';
        taskBtn.disabled = true;
        try {
          const result = await window.MWApi.post(`/api/torrents/${taskId}/action`, { action: act });
          if (result && result.state) { S.task = Object.assign(S.task, result); updateTaskHeader(); }
          ctx.toast(act === 'pause' ? '任务已暂停' : '任务已继续', 'info');
        } catch (err) {
          ctx.toast(err.message || '操作失败', 'error');
        } finally {
          taskBtn.disabled = false;
        }
      });

      // 侧栏切换文件
      const playlist = $('#playlist');
      playlist && playlist.addEventListener('click', (e) => {
        const item = e.target.closest('[data-file-index]');
        if (!item) return;
        const idx = Number(item.dataset.fileIndex);
        if (idx === currentIndex) return;
        ctx.navigate(`/play/${taskId}/${idx}`);
      });

      // 恢复上次倍速
      const speedSelNow = $('#speedSel');
      if (speedSelNow) {
        let saved = null;
        try { saved = localStorage.getItem('mw-speed'); } catch (_) {}
        if (saved && Array.from(speedSelNow.options).some(o => o.value === saved)) {
          speedSelNow.value = saved;
          if (S.media) S.media.playbackRate = parseFloat(saved) || 1;
        }
      }
      S.keyHandler = (e) => {
        if (S.destroyed) return;
        const tag = (e.target && e.target.tagName || '').toLowerCase();
        if (['input', 'select', 'textarea', 'button', 'a'].includes(tag) || (e.target && e.target.isContentEditable)) return;
        if (e.ctrlKey || e.metaKey || e.altKey) return;
        if (e.code === 'Space' || e.key === 'k' || e.key === 'K') { e.preventDefault(); togglePlay(); }
        else if (e.key === 'ArrowLeft') { e.preventDefault(); seekTo(currentTime() - 5); }
        else if (e.key === 'ArrowRight') { e.preventDefault(); seekTo(currentTime() + 5); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); if (S.media) { S.media.muted = false; S.media.volume = Math.min(1, S.media.volume + 0.05); } }
        else if (e.key === 'ArrowDown') { e.preventDefault(); if (S.media) S.media.volume = Math.max(0, S.media.volume - 0.05); }
        else if (e.key === 'm' || e.key === 'M') { if (S.media) S.media.muted = !S.media.muted; }
        else if (e.key === 'f' || e.key === 'F') { toggleFullscreen(); }
      };
      document.addEventListener('keydown', S.keyHandler);
    }

    // ------------------------------------------------------------------
    // 事件 / 加载流程
    // ------------------------------------------------------------------
    function onTaskEvent(event) {
      const payload = event.detail;
      if (S.destroyed || !payload || payload.task_id !== taskId) return;
      if (payload.type === 'task_update' && payload.data) {
        S.task = Object.assign({}, S.task || {}, payload.data);
        updateTaskHeader();
      } else if (payload.type === 'error' && payload.data) {
        // 正在播放已完整下载的文件时不受影响；只更新头部状态
        if (S.task) { S.task.state = 'error'; S.task.desired = 'paused'; S.task.error = payload.data.message || ''; updateTaskHeader(); }
        ctx.toast(`任务出错：${payload.data.message || '未知错误'}`, 'error');
      } else if (payload.type === 'task_removed') {
        ctx.toast('该任务已被删除', 'warn');
        ctx.navigate('/');
      }
    }

    async function loadPlayback() {
      if (S.destroyed) return;
      clearTimer('probeRetryTimer');
      let data;
      try {
        data = await window.MWApi.get(`/api/torrents/${taskId}/files/${currentIndex}/playback`);
      } catch (err) {
        if (S.destroyed) return;
        if (err.status === 401) {
          renderWaitingShell({ title: '需要登录', text: '访问口令已更改或登录已过期，请登录后重试。', error: true, actions: [] });
          return;
        }
        if (err.status === 404) {
          S.root.innerHTML = `<div class="card not-found"><div class="empty-icon">${icon('alert', 'icon icon-xl')}</div><h1>任务或文件不存在</h1><p>${esc(err.message || '任务可能已被删除。')}</p><a class="btn btn-primary" href="#/">返回首页</a></div>`;
          return;
        }
        const actions = [{ label: '重试', action: 'reload', primary: true }, { label: '返回任务', href: `#/task/${taskId}` }];
        if (err.status === 503 || err.code === 'FFMPEG_MISSING') {
          actions.unshift({ label: '下载文件', href: downloadUrl() });
        }
        S.root.innerHTML = `<div class="card not-found"><div class="empty-icon">${icon('alert', 'icon icon-xl')}</div><h1>无法开始播放</h1><p>${esc(err.message || '播放准备失败')}</p><div class="overlay-actions">${actions.map(a => a.href ? `<a class="btn" href="${esc(a.href)}">${esc(a.label)}</a>` : `<button type="button" class="btn btn-primary" data-reload-playback>${esc(a.label)}</button>`).join('')}</div></div>`;
        const retryBtn = S.root.querySelector('[data-reload-playback]');
        retryBtn && retryBtn.addEventListener('click', () => { S.root.innerHTML = `<div class="player-loading"><div><div class="spinner lg" style="margin:0 auto 14px"></div><p class="muted">正在重新准备播放…</p></div></div>`; loadPlayback(); });
        return;
      }
      if (S.destroyed) return;
      if (!data || data.ready === false) {
        S.playback = null;
        S.task = Object.assign({}, S.task || {}, { state: data && data.state, error: data && data.error });
        const reason = (data && data.reason) || '正在等待可播放数据…';
        const st = data && data.state;
        let overlay;
        if (st === 'paused' || st === 'error') {
          overlay = {
            title: st === 'error' ? '任务出错，暂时无法播放' : '任务已暂停',
            text: (data.error || reason) + (st === 'error' ? '' : ' 继续任务后会自动准备播放。'),
            error: st === 'error',
            actions: [{ label: '继续任务并重试', action: 'resume-and-reload', primary: true }, { label: '返回任务', href: `#/task/${taskId}` }],
          };
        } else {
          overlay = { title: '正在准备播放…', text: reason + ' 下载到足够数据后会自动开始。', spinner: true, actions: [] };
        }
        renderWaitingShell(overlay);
        const ov = $('#videoOverlay');
        if (ov) {
          ov.onclick = async (e) => {
            const btn = e.target.closest('[data-overlay-action]');
            if (!btn) return;
            btn.disabled = true;
            try {
              await window.MWApi.post(`/api/torrents/${taskId}/action`, { action: 'resume' });
              ctx.toast('已继续任务，正在重新准备播放…', 'info');
              if (ov) ov.onclick = null;
              loadPlayback();
            } catch (err) { btn.disabled = false; ctx.toast(err.message || '继续任务失败', 'error'); }
          };
        }
        clearTimer('probeRetryTimer');
        S.probeRetryTimer = setTimeout(() => { if (!S.destroyed) loadPlayback(); }, 1600);
        return;
      }
      // 已就绪
      S.playback = data;
      S.task = Object.assign({}, S.task || {}, { state: (S.task && S.task.state) || 'ready' });
      S.quality = data.mode === 'hls' ? 'hls' : 'direct';
      const tracks = data.audio_tracks || [];
      const defaultTrack = tracks.find(t => t.is_default) || tracks[0];
      S.audioIndex = defaultTrack ? defaultTrack.index : 0;
      S.subtitleIndex = null;
      renderPlayerShell();
      showOverlay({ title: '正在加载播放器…', text: '下载到足够数据后即可开始播放；如数据未就绪会自动等待。', spinner: true });
      initMedia(0, true);
      loadSideList();
    }

    // ------------------------------------------------------------------
    // 启动 / 销毁
    // ------------------------------------------------------------------
    S.root.innerHTML = `<div class="player-loading"><div><div class="spinner lg" style="margin:0 auto 14px"></div><p class="muted">正在准备播放器…</p></div></div>`;
    window.addEventListener('mw:task-event', S.eventHandler = onTaskEvent);
    loadPlayback();
    if (S.task === null) {
      // 先用一次轻量详情请求拿到任务状态，便于头部显示；不阻塞播放准备
      window.MWApi.get(`/api/torrents/${taskId}?file_offset=0&file_limit=1`).then(detail => {
        if (S.destroyed) return;
        S.task = detail;
        updateTaskHeader();
      }).catch(() => {});
    }

    active = {
      destroy() {
        if (S.destroyed) return;
        S.destroyed = true;
        clearTimer('hlsRetryTimer'); clearTimer('pollingTimer'); clearTimer('probeRetryTimer');
        if (S.eventHandler) window.removeEventListener('mw:task-event', S.eventHandler);
        if (S.keyHandler) document.removeEventListener('keydown', S.keyHandler);
        if (S.fullscreenHandler) document.removeEventListener('fullscreenchange', S.fullscreenHandler);
        destroyMedia();
        if (document.fullscreenElement) {
          try { document.exitFullscreen(); } catch (_) {}
        }
        S.root.innerHTML = '';
      },
      destroyMedia,
    };
  }

  window.MWPlayer = {
    mount,
    unmount() {
      if (active) { active.destroy(); active = null; }
    },
  };
})();