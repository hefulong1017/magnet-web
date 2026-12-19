/* 磁链云播前端主程序：路由、首页、任务详情、任务队列、弹窗、设置、SSE。 */
(function () {
  'use strict';

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  // =========================================================================
  // 基础工具
  // =========================================================================
  function esc(value) {
    return String(value === null || value === undefined ? '' : value)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function icon(name, cls = 'icon') {
    return `<svg class="${cls}" aria-hidden="true"><use href="#i-${esc(name)}"></use></svg>`;
  }
  function clamp01(v) { const n = Number(v); return Number.isFinite(n) ? Math.max(0, Math.min(1, n)) : 0; }
  function pctValue(p) { return clamp01(p) * 100; }
  function pctText(p) {
    const v = pctValue(p);
    if (v >= 99.999) return '100';
    if (v > 99.9) return '99.9';
    return String(Math.round(v * 10) / 10);
  }
  function fmtBytes(n) {
    const num = Number(n);
    if (!Number.isFinite(num) || num < 0) return '—';
    if (num < 1024) return `${Math.round(num)} B`;
    const units = ['KB', 'MB', 'GB', 'TB', 'PB'];
    let v = num / 1024, i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
    const digits = v >= 100 ? 0 : v >= 10 ? 1 : 2;
    return `${v.toFixed(digits)} ${units[i]}`;
  }
  function fmtSpeed(bps) {
    const num = Number(bps) || 0;
    if (num <= 0) return '0 B/s';
    return `${fmtBytes(num)}/s`;
  }
  function fmtEta(sec) {
    if (sec === null || sec === undefined || !Number.isFinite(Number(sec))) return '—';
    const s = Math.max(0, Math.round(Number(sec)));
    if (s <= 0) return '即将完成';
    if (s < 60) return `${s} 秒`;
    const m = Math.floor(s / 60);
    if (m < 60) return `${m} 分 ${s % 60} 秒`;
    const h = Math.floor(m / 60);
    if (h < 100) return `${h} 小时 ${m % 60} 分`;
    return '超过 99 小时';
  }
  function fmtClock(sec) {
    const s = Number.isFinite(sec) && sec > 0 ? Math.floor(sec) : 0;
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`
      : `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
  }
  function fmtDate(ts) {
    const n = Number(ts);
    if (!Number.isFinite(n) || n <= 0) return '';
    const d = new Date(n * 1000);
    const pad = x => String(x).padStart(2, '0');
    return `${d.getMonth() + 1}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  function stateInfo(state) {
    const map = {
      metadata: { label: '获取元数据', tone: 'amber', pulse: true },
      queued: { label: '排队中', tone: 'neutral', pulse: false },
      ready: { label: '已就绪', tone: 'accent', pulse: false },
      downloading: { label: '下载中', tone: 'accent', pulse: true },
      seeding: { label: '做种中', tone: 'accent', pulse: false },
      paused: { label: '已暂停', tone: 'neutral', pulse: false },
      error: { label: '出错', tone: 'danger', pulse: false },
    };
    return map[state] || { label: state || '未知', tone: 'neutral', pulse: false };
  }
  function isTaskPaused(task) {
    return task && (task.desired === 'paused' || task.state === 'paused' || task.state === 'error');
  }
  function kindIcon(kind) {
    return { video: 'film', audio: 'music', image: 'image', subtitle: 'subtitle', archive: 'archive' }[kind] || 'file';
  }
  function shortHash(hash) {
    const h = String(hash || '');
    return h.length > 18 ? `${h.slice(0, 10)}…${h.slice(-6)}` : h;
  }
  function routePrefix() { return location.hash || '#/'; }
  function parseRoute() {
    const raw = (location.hash || '').replace(/^#/, '') || '/';
    const parts = raw.split('/').filter(Boolean);
    if (parts[0] === 'task' && parts[1]) return { name: 'task', id: parts[1] };
    if (parts[0] === 'play' && parts[1] && parts[2] !== undefined && /^\d+$/.test(parts[2])) {
      return { name: 'play', id: parts[1], index: Number(parts[2]) };
    }
    if (!parts.length) return { name: 'home' };
    return { name: 'unknown' };
  }
  function navigate(path) {
    const target = `#${path}`;
    if (location.hash === target || (!location.hash && path === '/')) renderRoute();
    else location.hash = target;
  }

  // =========================================================================
  // 全局状态
  // =========================================================================
  const state = {
    tasks: new Map(),
    route: { name: 'home' },
    activeTaskId: null,
    sseState: 'connecting',
    sseConn: null,
    settings: null,
    settingsData: null,
    health: null,
    booted: false,
    dockOpen: false,
    dockSig: '',
    dockRenderTimer: null,
    modalState: null,
    parseCtx: null,
    taskView: null,
    loginOpen: false,
    homeBusy: false,
  };

  const viewEl = $('#view');
  const dockListEl = $('#dockList');
  const globalStatusEl = $('#globalStatus');
  const modalRoot = $('#modalRoot');
  const toastRoot = $('#toastRoot');

  // =========================================================================
  // Toast
  // =========================================================================
  function toast(message, type = 'info', duration = 4200) {
    if (!toastRoot) return;
    while (toastRoot.children.length >= 4) toastRoot.removeChild(toastRoot.firstElementChild);
    const el = document.createElement('div');
    el.className = `toast ${type === 'error' ? 'error' : type === 'warn' ? 'warn' : ''}`;
    el.setAttribute('role', type === 'error' ? 'alert' : 'status');
    el.innerHTML = `${icon(type === 'error' || type === 'warn' ? 'alert' : 'check')}<span></span>`;
    el.querySelector('span').textContent = String(message || '');
    toastRoot.appendChild(el);
    setTimeout(() => {
      el.classList.add('leaving');
      setTimeout(() => { if (el.parentNode) el.parentNode.removeChild(el); }, 240);
    }, Math.max(1800, duration));
  }

  // =========================================================================
  // 主题
  // =========================================================================
  function applyTheme(theme) {
    const value = theme === 'light' ? 'light' : 'dark';
    document.documentElement.dataset.theme = value;
    try { localStorage.setItem('mw-theme', value); } catch (_) {}
    const btn = $('#themeBtn');
    if (btn) btn.innerHTML = icon(value === 'dark' ? 'sun' : 'moon');
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', value === 'dark' ? '#0b0f13' : '#f2f5f3');
  }
  function initTheme() {
    let saved = null;
    try { saved = localStorage.getItem('mw-theme'); } catch (_) {}
    applyTheme(saved === 'light' ? 'light' : 'dark');
    const btn = $('#themeBtn');
    btn && btn.addEventListener('click', () => {
      applyTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light');
    });
  }

  // =========================================================================
  // 弹窗系统
  // =========================================================================
  function showModal(html, opts = {}) {
    const wide = opts.wide ? ' modal-wide' : '';
    modalRoot.innerHTML = `<div class="modal-backdrop" data-modal-backdrop><div class="modal${wide}" role="dialog" aria-modal="true">${html}</div></div>`;
    state.modalState = { locked: !!opts.locked, onClose: opts.onClose || null };
    document.body.style.overflow = 'hidden';
    const focusTarget = modalRoot.querySelector('[autofocus], input, button:not([data-close-modal])');
    if (focusTarget) setTimeout(() => { try { focusTarget.focus({ preventScroll: true }); } catch (_) {} }, 30);
  }
  function closeModal(force = false) {
    if (!force && state.modalState && state.modalState.locked) return;
    modalRoot.innerHTML = '';
    state.modalState = null;
    state.loginOpen = false;
    document.body.style.overflow = '';
  }
  function requestCloseModal() {
    const ms = state.modalState;
    if (!ms) return;
    if (ms.locked) return;
    if (ms.onClose) ms.onClose();
    else closeModal(true);
  }
  modalRoot.addEventListener('click', (e) => {
    if (e.target.matches('[data-modal-backdrop]')) { requestCloseModal(); return; }
    if (e.target.closest('[data-close-modal]')) requestCloseModal();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && state.modalState) {
      e.preventDefault();
      requestCloseModal();
    }
  });
  // 解析弹窗内按钮（事件委托，弹窗内容多次重绘仍然有效）
  modalRoot.addEventListener('click', (e) => {
    if (e.target.closest('[data-parse-cancel]')) { e.preventDefault(); cancelParseTask(); return; }
    if (e.target.closest('[data-parse-retry]')) { e.preventDefault(); retryParseTask(); return; }
    if (e.target.closest('[data-parse-close]')) {
      e.preventDefault();
      const ctx = state.parseCtx;
      cleanupParseTracking();
      closeModal(true);
      if (ctx) { toast('任务已保留，可稍后在任务队列中继续或删除。', 'info'); navigate(`/task/${ctx.taskId}`); }
      return;
    }
    if (e.target.closest('[data-parse-open]')) {
      const id = e.target.closest('[data-parse-open]').dataset.parseOpen;
      cleanupParseTracking();
      closeModal(true);
      navigate(`/task/${id}`);
    }
  });

  // =========================================================================
  // 任务队列（Map + 任务坞）
  // =========================================================================
  function setLocalTask(task) {
    if (!task || !task.id) return;
    const prev = state.tasks.get(task.id) || {};
    state.tasks.set(task.id, Object.assign({}, prev, task));
  }
  function sortedTasks() {
    return Array.from(state.tasks.values()).sort((a, b) => (Number(b.created_at) || 0) - (Number(a.created_at) || 0));
  }
  function scheduleDockRender() {
    if (state.dockRenderTimer) return;
    state.dockRenderTimer = setTimeout(() => {
      state.dockRenderTimer = null;
      renderDock();
    }, 180);
  }
  function dockCardHtml(t) {
    const info = stateInfo(t.state);
    const pct = pctText(t.progress);
    const active = state.activeTaskId === t.id ? ' active' : '';
    return `
      <div class="dock-card${active}" data-dock-task="${esc(t.id)}" role="button" tabindex="0" aria-label="${esc(t.name || '任务')}">
        <div class="dock-card-top">
          <div class="dock-card-title" data-dock-title>${esc(t.name || '正在获取元数据…')}</div>
          <div class="dock-card-actions">
            <button type="button" class="icon-btn sm" data-dock-act="toggle" title="${isTaskPaused(t) ? (t.state === 'error' ? '重试' : '继续') : '暂停'}" aria-label="${isTaskPaused(t) ? '继续任务' : '暂停任务'}">${icon(isTaskPaused(t) ? 'play' : 'pause')}</button>
            <button type="button" class="icon-btn sm danger" data-dock-act="remove" title="删除任务" aria-label="删除任务">${icon('trash')}</button>
          </div>
        </div>
        <div class="dock-card-meta">
          <span class="badge ${info.tone}${info.pulse ? ' pulse' : ''}" data-dock-badge><i class="dot"></i><span data-dock-state>${esc(info.label)}</span></span>
          <span data-dock-rate>${pct}%</span>
        </div>
        <div class="progress thin${t.state === 'error' ? ' amber' : ''}"><i data-dock-bar style="width:${pctValue(t.progress).toFixed(1)}%"></i></div>
        <div class="dock-card-err" data-dock-err${t.state === 'error' && t.error ? '' : ' hidden'}>${esc(t.state === 'error' ? (t.error || '') : '')}</div>
      </div>`;
  }
  function renderDock(force = false) {
    if (!dockListEl) return;
    const count = state.tasks.size;
    const countEl = $('#dockCount');
    if (countEl) countEl.textContent = String(count);
    const items = sortedTasks();
    const sig = items.map(t => t.id).join(',');
    if (force || sig !== state.dockSig || !dockListEl.children.length) {
      if (sig !== state.dockSig || items.length === 0) {
        state.dockSig = sig;
        dockListEl.innerHTML = items.length
          ? items.map(dockCardHtml).join('')
          : `<div class="dock-empty">${icon('list')}<div>还没有任务</div><div style="margin-top:4px;opacity:.75">粘贴磁力链接或上传 .torrent 后，任务会显示在这里。</div></div>`;
      }
    }
    // 增量更新每个卡片的动态字段，避免频繁替换 DOM 影响点击
    for (const t of items) {
      const card = dockListEl.querySelector(`[data-dock-task="${t.id}"]`);
      if (!card) continue;
      card.classList.toggle('active', state.activeTaskId === t.id);
      const title = card.querySelector('[data-dock-title]'); if (title) title.textContent = t.name || '正在获取元数据…';
      const info = stateInfo(t.state);
      const badge = card.querySelector('[data-dock-badge]');
      if (badge) badge.className = `badge ${info.tone}${info.pulse ? ' pulse' : ''}`;
      const stateEl = card.querySelector('[data-dock-state]'); if (stateEl) stateEl.textContent = info.label;
      const p = pctValue(t.progress);
      const rateEl = card.querySelector('[data-dock-rate]');
      if (rateEl) {
        const speed = t.state === 'downloading' ? ` · ${fmtSpeed(t.download_speed)}` : '';
        rateEl.textContent = `${pctText(t.progress)}%${speed}`;
      }
      const bar = card.querySelector('[data-dock-bar]'); if (bar) bar.style.width = `${p.toFixed(1)}%`;
      const err = card.querySelector('[data-dock-err]');
      const errText = t.state === 'error' ? (t.error || '任务出错') : '';
      if (err) { err.hidden = !errText; if (err.textContent !== errText) err.textContent = errText; }
      const toggleBtn = card.querySelector('[data-dock-act="toggle"]');
      if (toggleBtn) {
        const paused = isTaskPaused(t);
        const nextIcon = paused ? 'play' : 'pause';
        if (toggleBtn.dataset.icon !== nextIcon) {
          toggleBtn.dataset.icon = nextIcon;
          toggleBtn.innerHTML = icon(nextIcon);
          toggleBtn.title = paused ? (t.state === 'error' ? '重试' : '继续') : '暂停';
          toggleBtn.setAttribute('aria-label', paused ? '继续任务' : '暂停任务');
        }
      }
    }
    renderGlobalStatus();
  }
  function renderGlobalStatus() {
    if (!globalStatusEl) return;
    const connected = state.sseState === 'open';
    const items = Array.from(state.tasks.values());
    const running = items.filter(t => ['downloading', 'seeding', 'ready'].includes(t.state)).length;
    const paused = items.filter(t => isTaskPaused(t)).length;
    const errs = items.filter(t => t.state === 'error').length;
    const tools = state.health ? state.health.tools : null;
    let html = `<span class="status-chip${connected ? '' : ' warn'}"><i class="dot"></i>${connected ? '实时连接正常' : (state.sseState === 'closed' ? '实时连接已断开' : '实时连接重连中…')}</span>`;
    if (items.length) html += `<span class="status-chip">运行 ${running}</span>`;
    if (paused) html += `<span class="status-chip">暂停 ${paused}</span>`;
    if (errs) html += `<span class="status-chip bad">出错 ${errs}</span>`;
    if (tools && !tools.ffmpeg_available) html += `<span class="status-chip bad">ffmpeg 不可用</span>`;
    if (state.health && state.health.libtorrent_available === false) html += `<span class="status-chip bad">libtorrent 未安装</span>`;
    if (globalStatusEl.innerHTML !== html) globalStatusEl.innerHTML = html;
  }
  function openDock() {
    state.dockOpen = true;
    $('#taskDock').classList.add('open');
    $('#dockBackdrop').classList.add('show');
  }
  function closeDock() {
    state.dockOpen = false;
    const d = $('#taskDock'), b = $('#dockBackdrop');
    if (d) d.classList.remove('open');
    if (b) b.classList.remove('show');
  }

  // =========================================================================
  // 任务操作
  // =========================================================================
  async function apiTaskAction(id, payload) {
    return window.MWApi.post(`/api/torrents/${id}/action`, payload);
  }

  function openDeleteConfirm(id) {
    const task = state.tasks.get(id);
    const name = (task && task.name) || '该任务';
    showModal(`
      <div class="modal-head">
        <div><h2>删除任务</h2><p>请选择是否同时删除已下载的文件</p></div>
        <button class="icon-btn" type="button" data-close-modal aria-label="关闭">${icon('close')}</button>
      </div>
      <div class="modal-body">
        <div class="confirm-icon">${icon('trash', 'icon icon-lg')}</div>
        <p style="margin:0;font-size:14px;line-height:1.7">确定要删除任务 <strong>“${esc(name)}”</strong> 吗？</p>
        <label class="confirm-check">
          <input type="checkbox" id="confirmDeleteFiles">
          <span>同时删除该任务已下载到磁盘的文件（不可恢复，转码缓存也会一并清理）</span>
        </label>
        <div class="modal-actions">
          <button class="btn" type="button" data-close-modal>取消</button>
          <button class="btn btn-danger-solid" type="button" id="confirmDeleteBtn">${icon('trash')}<span>删除任务</span></button>
        </div>
      </div>`);
    const btn = $('#confirmDeleteBtn');
    btn.addEventListener('click', async () => {
      const deleteFiles = $('#confirmDeleteFiles').checked;
      btn.disabled = true;
      btn.querySelector('span').textContent = '正在删除…';
      try {
        await apiTaskAction(id, { action: 'remove', delete_files: deleteFiles });
        state.tasks.delete(id);
        closeModal(true);
        renderDock(true);
        toast(deleteFiles ? '任务及已下载文件已删除' : '任务已删除（已下载文件保留在磁盘）', 'success');
        const r = parseRoute();
        if ((r.name === 'task' || r.name === 'play') && r.id === id) navigate('/');
      } catch (err) {
        btn.disabled = false;
        btn.querySelector('span').textContent = '删除任务';
        toast(err.message || '删除失败', 'error');
      }
    });
  }

  dockListEl && dockListEl.addEventListener('click', async (e) => {
    const actBtn = e.target.closest('[data-dock-act]');
    const card = e.target.closest('[data-dock-task]');
    if (!card) return;
    const id = card.dataset.dockTask;
    if (actBtn) {
      e.stopPropagation();
      const act = actBtn.dataset.dockAct;
      if (act === 'remove') { openDeleteConfirm(id); return; }
      if (act === 'toggle') {
        const task = state.tasks.get(id) || {};
        const paused = isTaskPaused(task);
        actBtn.disabled = true;
        try {
          const result = await apiTaskAction(id, { action: paused ? 'resume' : 'pause' });
          if (result && result.id) setLocalTask(result);
          scheduleDockRender();
          if (state.taskView && state.taskView.taskId === id && state.taskView.detail) {
            Object.assign(state.taskView.detail, result || {});
            updateSummaryDom();
            refreshTaskSilently();
          }
          toast(paused ? '任务已继续' : '任务已暂停', 'info', 2200);
        } catch (err) {
          toast(err.message || '操作失败', 'error');
        } finally { actBtn.disabled = false; }
      }
      return;
    }
    closeDock();
    navigate(`/task/${id}`);
  });
  dockListEl && dockListEl.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    if (e.target.closest('[data-dock-act]')) return;
    const card = e.target.closest('[data-dock-task]');
    if (!card) return;
    e.preventDefault();
    closeDock();
    navigate(`/task/${card.dataset.dockTask}`);
  });

  // =========================================================================
  // 磁力解析与元数据等待
  // =========================================================================
  function updateMagnetCount() {
    const input = $('#magnetInput');
    const count = $('#magnetCount');
    if (input && count) {
      const len = input.value.length;
      const max = Number(state.settings && state.settings.max_input_chars) || 8192;
      count.textContent = `${len} / ${max}`;
      count.classList.toggle('text-danger', len > max);
    }
  }
  function updateInputLimit() {
    const input = $('#magnetInput');
    const max = Number(state.settings && state.settings.max_input_chars) || 8192;
    if (input) input.setAttribute('maxlength', String(max));
    const limitText = $('#inputLimitText');
    if (limitText) limitText.textContent = String(max);
    updateMagnetCount();
  }

  function parseWaitHtml(name) {
    return `
      <div class="modal-head">
        <div><p class="eyebrow" style="margin-bottom:2px">METADATA</p><h2>正在获取元数据</h2></div>
        <button class="icon-btn" type="button" data-close-modal aria-label="取消并关闭">${icon('close')}</button>
      </div>
      <div class="modal-body">
        <div class="parse-state">
          <div class="spinner lg"></div>
          <h3 id="parseTitle">正在获取元数据…</h3>
          <p id="parseText">正在向 DHT / Tracker 寻找持有该种子的节点并读取文件列表。${name ? `任务：${esc(name)}` : ''}</p>
          <div class="parse-timer">${icon('clock', 'icon')}<span id="parseTimer">最长等待 90 秒</span></div>
        </div>
        <div class="modal-actions">
          <button class="btn" type="button" data-parse-cancel>取消并移除任务</button>
        </div>
      </div>`;
  }
  function parseErrorHtml(title, message, opts = {}) {
    return `
      <div class="modal-head">
        <div><h2>${esc(title || '获取元数据失败')}</h2><p>${opts.subtitle ? esc(opts.subtitle) : '任务已保留，可重试或移除'}</p></div>
        <button class="icon-btn" type="button" data-close-modal aria-label="关闭">${icon('close')}</button>
      </div>
      <div class="modal-body">
        <div class="parse-state">
          <div class="parse-error-icon">${icon('alert', 'icon icon-lg')}</div>
          <p style="color:var(--text-soft);max-width:460px">${esc(message)}</p>
        </div>
        <div class="modal-actions">
          ${opts.openExisting ? `<button class="btn" type="button" data-parse-open="${esc(opts.openExisting)}">打开已有任务</button>` : ''}
          ${opts.cancelLabel ? `<button class="btn" type="button" data-parse-cancel">${esc(opts.cancelLabel)}</button>` : ''}
          ${opts.retry ? `<button class="btn btn-primary" type="button" data-parse-retry>${icon('refresh')}<span>重试获取</span></button>` : ''}
          ${opts.closeLabel ? `<button class="btn btn-primary" type="button" data-parse-close>${esc(opts.closeLabel)}</button>` : ''}
        </div>
      </div>`;
  }

  function cleanupParseTracking() {
    const ctx = state.parseCtx;
    if (!ctx) return;
    if (ctx.timerId) clearInterval(ctx.timerId);
    if (ctx.pollId) clearInterval(ctx.pollId);
    window.removeEventListener('mw:task-event', ctx.handler);
    state.parseCtx = null;
  }
  function refreshParseCountdown() {
    const ctx = state.parseCtx;
    const el = $('#parseTimer');
    if (!ctx || !el) return;
    const remaining = Math.ceil((ctx.deadline - Date.now()) / 1000);
    el.textContent = remaining > 0 ? `最长等待 ${remaining} 秒` : '已超过建议等待时间，正在等待引擎结果…';
  }
  function handleParseTask(task) {
    const ctx = state.parseCtx;
    if (!ctx || !task) return;
    if (task.has_metadata) { finishParseSuccess(ctx.taskId); return; }
    if (task.state === 'error') {
      const msg = task.error || '没有找到节点，获取元数据超时。请检查网络连接、DHT 是否可用，或换一个磁力链接重试。';
      showParseError(msg);
      return;
    }
    if (task.state === 'paused') {
      // 用户或其他端暂停了任务：显示暂停态，等待用户取消/关闭
      const title = $('#parseTitle'), text = $('#parseText');
      if (title) title.textContent = '任务已暂停';
      if (text) text.textContent = '任务当前处于暂停状态，不会继续获取元数据。可点击“取消并移除任务”，或到任务详情页继续。';
      return;
    }
    const title = $('#parseTitle'), text = $('#parseText');
    if (title && task.state === 'queued') title.textContent = '任务排队中，等待空闲名额…';
    else if (title) title.textContent = '正在获取元数据…';
    if (text) {
      if (task.num_peers > 0 || task.num_connections > 0) {
        text.textContent = `已连接 ${task.num_connections || 0} 个节点（peer ${task.num_peers || 0}），正在读取种子文件列表…`;
      } else if (task.state === 'queued') {
        text.textContent = '当前运行中的任务已达并发上限，前面的任务结束后会自动开始获取元数据。';
      }
    }
  }
  function showParseError(message, opts = {}) {
    const ctx = state.parseCtx;
    if (!ctx) return;
    const name = ctx.name || '';
    showModal(parseErrorHtml(opts.title || '获取元数据失败', message, {
      subtitle: '任务已保留，可重试获取或移除',
      retry: true, cancelLabel: '移除任务', closeLabel: '稍后再试',
      openExisting: opts.openExisting,
    }), { onClose: () => { /* 关闭等价于稍后再试：保留任务 */ cleanupParseTracking(); closeModal(true); if (ctx.taskId) navigate(`/task/${ctx.taskId}`); } });
    const title = $('#parseTitle'); // 保持 name 引用
    void name; void title;
  }
  function pickPlayableIndex(detail) {
    const files = (detail && detail.files) || [];
    const playable = files.filter(f => f && f.playable);
    if (!playable.length) return null;
    const bySize = (list) => list.reduce((a, b) => ((b.size || 0) > (a.size || 0) ? b : a));
    const videos = playable.filter(f => f.kind === 'video');
    if (videos.length) return bySize(videos).index;
    const audios = playable.filter(f => f.kind === 'audio');
    if (audios.length) return bySize(audios).index;
    return playable[0].index;
  }
  async function finishParseSuccess(taskId) {
    cleanupParseTracking();
    closeModal(true);
    toast('元数据获取成功，正在准备直接播放…', 'success');
    try {
      const detail = await window.MWApi.get(`/api/torrents/${taskId}?file_offset=0&file_limit=100`);
      const idx = pickPlayableIndex(detail);
      if (idx !== null && idx !== undefined) { navigate(`/play/${taskId}/${idx}`); return; }
    } catch (_) {}
    navigate(`/task/${taskId}`);
  }
  async function retryParseTask() {
    const ctx = state.parseCtx;
    if (!ctx) return;
    const btn = $('[data-parse-retry]');
    if (btn) btn.disabled = true;
    try {
      const result = await apiTaskAction(ctx.taskId, { action: 'resume' });
      if (result && result.id) setLocalTask(result);
      ctx.deadline = Date.now() + (Number(state.settings && state.settings.metadata_timeout_sec) || 90) * 1000;
      showModal(parseWaitHtml(ctx.name), { onClose: cancelParseTask });
      refreshParseCountdown();
      if (result && result.has_metadata) finishParseSuccess(ctx.taskId);
    } catch (err) {
      toast(err.message || '重试失败', 'error');
      if (btn) btn.disabled = false;
    }
  }
  async function cancelParseTask() {
    const ctx = state.parseCtx;
    if (!ctx) { closeModal(true); return; }
    cleanupParseTracking();
    closeModal(true);
    try {
      await apiTaskAction(ctx.taskId, { action: 'remove', delete_files: true });
      state.tasks.delete(ctx.taskId);
      renderDock(true);
      toast('已取消并移除任务', 'info');
    } catch (err) {
      if (err.status === 404) { state.tasks.delete(ctx.taskId); renderDock(true); }
      else toast(err.message || '移除任务失败，可在任务队列中手动删除', 'error');
    }
  }
  function startParseTracking(taskId, initialTask) {
    cleanupParseTracking();
    const timeoutSec = Number(state.settings && state.settings.metadata_timeout_sec) || 90;
    const ctx = {
      taskId,
      name: (initialTask && initialTask.name) || '',
      deadline: Date.now() + timeoutSec * 1000,
      timerId: null,
      pollId: null,
      handler: null,
      polling: false,
    };
    ctx.handler = (ev) => {
      const payload = ev.detail;
      if (!payload || payload.task_id !== taskId) return;
      if (payload.type === 'metadata_ready' || payload.type === 'task_update') {
        if (payload.data) handleParseTask(payload.data);
      } else if (payload.type === 'error') {
        handleParseTask(Object.assign({}, payload.data || {}, { state: 'error', has_metadata: false }));
      } else if (payload.type === 'task_removed') {
        cleanupParseTracking(); closeModal(true);
      }
    };
    state.parseCtx = ctx;
    window.addEventListener('mw:task-event', ctx.handler);
    showModal(parseWaitHtml(ctx.name), { onClose: cancelParseTask });
    refreshParseCountdown();
    ctx.timerId = setInterval(refreshParseCountdown, 500);
    ctx.pollId = setInterval(async () => {
      if (state.parseCtx !== ctx || ctx.polling) return;
      ctx.polling = true;
      try {
        const detail = await window.MWApi.get(`/api/torrents/${taskId}?file_offset=0&file_limit=1`);
        if (state.parseCtx === ctx) handleParseTask(detail);
      } catch (err) {
        if (err.status === 404 && state.parseCtx === ctx) {
          cleanupParseTracking(); closeModal(true);
          toast('任务已不存在（可能已被删除）', 'warn');
        }
      } finally { ctx.polling = false; }
    }, 1500);
    if (initialTask) handleParseTask(initialTask);
  }

  async function submitMagnet(raw) {
    if (state.homeBusy) return;
    const text = String(raw || '').replace(/\u0000/g, '').trim();
    if (!text) {
      toast('请先粘贴磁力链接或 40 位 info-hash', 'warn');
      const input = $('#magnetInput'); if (input) input.focus();
      return;
    }
    const maxChars = Number(state.settings && state.settings.max_input_chars) || 8192;
    if (text.length > maxChars) { toast(`输入内容过长（${text.length} 字符），最多 ${maxChars} 字符。`, 'error'); return; }
    state.homeBusy = true;
    showModal(`
      <div class="modal-head"><div><h2>正在提交磁力链接</h2><p>校验格式并创建下载任务</p></div></div>
      <div class="modal-body"><div class="parse-state"><div class="spinner lg"></div><h3>正在解析磁力…</h3><p>校验通过后会立即开始向 DHT / Tracker 获取元数据。</p></div></div>`, { locked: true });
    let data;
    try {
      data = await window.MWApi.post('/api/torrents', { kind: 'magnet', uri: text });
    } catch (err) {
      state.homeBusy = false;
      if (err.status === 401) { closeModal(true); return; }
      let openExisting = '';
      if (err.code === 'DUPLICATE_TASK') {
        const existing = Array.from(state.tasks.values()).find(t => err.message && err.message.includes(t.name));
        if (existing) openExisting = existing.id;
      }
      showModal(parseErrorHtml('无法添加该磁力链接', err.message || '磁力链接不合法', {
        subtitle: '请检查链接后重试', openExisting, closeLabel: openExisting ? '' : '返回修改',
      }));
      if (!openExisting && !$('[data-close-modal]')) { /* 无关闭按钮时确保可关闭 */ }
      return;
    }
    state.homeBusy = false;
    if (data.task) setLocalTask(data.task);
    renderDock();
    if (data.task && data.task.has_metadata) {
      finishParseSuccess(data.id);
      return;
    }
    startParseTracking(data.id, data.task || {});
  }

  async function uploadTorrentFile(file) {
    if (!file || state.homeBusy) return;
    if (!/\.torrent$/i.test(file.name || '')) { toast('请选择 .torrent 种子文件（扩展名必须是 .torrent）', 'error'); return; }
    if (file.size <= 0) { toast('种子文件为空，无法解析', 'error'); return; }
    const maxMb = Number(state.settings && state.settings.max_upload_mb) || 20;
    if (file.size > maxMb * 1024 * 1024) { toast(`种子文件过大（${fmtBytes(file.size)}），最多 ${maxMb} MB`, 'error'); return; }
    state.homeBusy = true;
    showModal(`
      <div class="modal-head"><div><h2>正在解析种子文件</h2><p>${esc(file.name)} · ${fmtBytes(file.size)}</p></div></div>
      <div class="modal-body"><div class="parse-state"><div class="spinner lg"></div><h3>正在读取 bencode 与文件树…</h3><p>自动识别 UTF-8 / GBK / Big5 / Shift_JIS 文件名，以及 v2 / hybrid 结构。单个种子最大 ${maxMb} MB。</p></div></div>`, { locked: true });
    try {
      const fd = new FormData();
      fd.append('file', file, file.name);
      const data = await window.MWApi.upload('/api/torrents', fd);
      state.homeBusy = false;
      if (data.task) setLocalTask(data.task);
      renderDock(true);
      closeModal(true);
      toast('种子解析成功，已加入任务队列', 'success');
      navigate(`/task/${data.id}`);
    } catch (err) {
      state.homeBusy = false;
      if (err.status === 401) { closeModal(true); return; }
      showModal(parseErrorHtml('无法解析该种子文件', err.message || '不是有效的 .torrent 文件', {
        subtitle: '请确认文件完整且符合 BEP-3 / v2 规范', closeLabel: '返回修改',
      }));
    }
  }

  // =========================================================================
  // 首页
  // =========================================================================
  function systemWarningsHtml() {
    const h = state.health;
    if (!h) return '';
    let html = '';
    if (h.libtorrent_available === false) {
      html += `<div class="info-banner" style="margin-top:0;margin-bottom:14px">${icon('alert')}<div class="banner-body"><strong>未检测到 python-libtorrent</strong><p>无法获取磁力元数据、下载或做种。请按 README 安装 libtorrent 2.0.x 后重启服务。</p></div></div>`;
    }
    if (h.tools && !h.tools.ffmpeg_available) {
      html += `<div class="info-banner" style="margin-top:0;margin-bottom:14px">${icon('alert')}<div class="banner-body"><strong>未检测到 ffmpeg / ffprobe</strong><p>浏览器原生支持的 MP4 / WebM 仍可直连和下载；AVI、RMVB、MKV(HEVC) 等格式将无法探测与转码播放。请安装 ffmpeg 并加入 PATH（或在设置中填写路径）。</p></div></div>`;
    }
    if (h.tools && h.tools.ffmpeg_available && !h.tools.can_transcode) {
      html += `<div class="info-banner" style="margin-top:0;margin-bottom:14px">${icon('alert')}<div class="banner-body"><strong>转码功能当前已关闭</strong><p>仅浏览器原生支持的格式可在线播放；可在“设置”中重新启用转码。</p></div></div>`;
    }
    return html;
  }
  function renderHome() {
    const maxChars = Number(state.settings && state.settings.max_input_chars) || 8192;
    const maxMb = Number(state.settings && state.settings.max_upload_mb) || 20;
    viewEl.innerHTML = `
      <section class="hero">
        <div class="hero-head">
          <p class="eyebrow">MAGNET · TORRENT · STREAM</p>
          <h1>粘贴一条磁力，<br>让文件<em>能播、能拖、能下载</em>。</h1>
          <p class="hero-lead">本地 libtorrent 引擎解析磁力与种子并边下边播；浏览器原生支持的格式走 Range 直连，其余由 ffmpeg 按 6 秒分片实时转码。所有数据只保存在这台机器上。</p>
        </div>
        <div class="hero-panel">
          <div id="sysWarnings">${systemWarningsHtml()}</div>
          <div class="input-label-row">
            <label class="input-label" for="magnetInput">${icon('link')}<span>磁力链接 / Info Hash / 含磁力的文本</span></label>
            <span class="input-meta" id="magnetCount">0 / ${maxChars}</span>
          </div>
          <div class="magnet-box">
            <textarea id="magnetInput" class="magnet-input" maxlength="${maxChars}" spellcheck="false" autocomplete="off"
              placeholder="粘贴 magnet:?xt=urn:btih:…（40 位 hex / 32 位 base32 / btmh v2）&#10;或直接粘贴 40 位 info-hash，或一整段夹带磁力链接的文本"></textarea>
          </div>
          <div class="hero-buttons">
            <button class="btn btn-primary btn-lg" id="parseBtn" type="button">${icon('play')}<span>解析并直接播放</span></button>
            <button class="btn btn-lg btn-clip" id="pasteParseBtn" type="button">${icon('clipboard')}<span>粘贴并解析</span></button>
            <button class="btn btn-lg btn-quiet" id="clearBtn" type="button" title="清空输入框">清空</button>
          </div>
          <p class="input-hint">支持 <code>xt=urn:btih:</code>（hex / base32）、<code>xt=urn:btmh:</code>（v2 / hybrid）、多个 tracker、缺 dn / 缺 tr 的纯 hash 磁力；输入最多 <span id="inputLimitText">${maxChars}</span> 字符。解析后将等待元数据，最长 90 秒。</p>
          <button type="button" class="dropzone" id="dropzone">
            <span class="dropzone-icon">${icon('upload', 'icon icon-lg')}</span>
            <span class="dropzone-text">
              <strong>拖放 .torrent 种子到此处，或点击选择文件</strong>
              <span>标准 BEP-3 / v2 / hybrid；GBK / GB18030 / Big5 / Shift_JIS / CP1252 老种子文件名自动识别；单个不超过 ${maxMb} MB</span>
            </span>
            <span class="dropzone-action">选择 .torrent</span>
          </button>
          <input type="file" id="torrentFile" accept=".torrent,application/x-bittorrent" hidden>
        </div>
        <div class="feature-grid">
          <div class="feature-card">${icon('cpu')}<h3>直连优先，按需转码</h3><p>MP4(H.264/AAC)、WebM 等走 Range 流式直连；AVI、WMV、RMVB、FLV、TS、HEVC、AC3/DTS 等自动切换 HLS 分片转码并缓存。</p></div>
          <div class="feature-card">${icon('folder')}<h3>只下需要的文件</h3><p>文件列表可逐项勾选、单文件暂停/继续；点播放会自动把目标文件提到最高优先级并顺序下载开头分片。</p></div>
          <div class="feature-card">${icon('clock')}<h3>任务可恢复</h3><p>任务列表、libtorrent fastresume 与暂停状态持久化到磁盘；刷新页面或重启服务后会继续之前的进度。</p></div>
        </div>
        <div class="legal-note">
          ${icon('alert')}
          <div>本工具只处理<strong>你自己提供的</strong>磁力链接或 .torrent 文件，不提供任何资源搜索、索引或推荐功能。请仅用于你拥有权利或获准传播的合法内容；不要用于侵权、违法或侵害他人权益的用途。<button type="button" class="btn btn-quiet btn-sm" id="homeFormatsBtn" style="padding:0 6px;min-height:0;color:var(--accent);text-decoration:underline;text-underline-offset:3px">查看支持的格式与限制</button></div>
        </div>
      </section>`;

    const input = $('#magnetInput');
    const fileInput = $('#torrentFile');
    const dropzone = $('#dropzone');
    const parseBtn = $('#parseBtn');
    const pasteBtn = $('#pasteParseBtn');
    const clearBtn = $('#clearBtn');
    const homeFormatsBtn = $('#homeFormatsBtn');

    input.addEventListener('input', updateMagnetCount);
    input.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); submitMagnet(input.value); }
    });
    parseBtn.addEventListener('click', () => submitMagnet(input.value));
    clearBtn.addEventListener('click', () => { input.value = ''; updateMagnetCount(); input.focus(); });
    pasteBtn.addEventListener('click', async () => {
      if (!navigator.clipboard || !navigator.clipboard.readText) {
        toast('当前浏览器不允许读取剪贴板（需要 HTTPS 或 localhost，且已授权）。请手动粘贴到输入框后点击“解析并查看文件”。', 'warn', 5600);
        input.focus();
        return;
      }
      try {
        const text = await navigator.clipboard.readText();
        if (!text || !text.trim()) { toast('剪贴板里没有文本', 'warn'); input.focus(); return; }
        input.value = text;
        updateMagnetCount();
        await submitMagnet(text);
      } catch (_) {
        toast('读取剪贴板被浏览器拒绝（非 HTTPS 局域网或未授权）。请手动粘贴到输入框后点击解析。', 'warn', 5600);
        input.focus();
      }
    });
    homeFormatsBtn && homeFormatsBtn.addEventListener('click', openFormatsModal);

    dropzone.addEventListener('click', () => fileInput.click());
    fileInput.addEventListener('change', () => {
      const file = fileInput.files && fileInput.files[0];
      fileInput.value = '';
      if (file) uploadTorrentFile(file);
    });
    let dragDepth = 0;
    dropzone.addEventListener('dragenter', (e) => { e.preventDefault(); dragDepth += 1; dropzone.classList.add('dragging'); });
    dropzone.addEventListener('dragover', (e) => { e.preventDefault(); if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy'; });
    dropzone.addEventListener('dragleave', (e) => { e.preventDefault(); dragDepth = Math.max(0, dragDepth - 1); if (dragDepth === 0) dropzone.classList.remove('dragging'); });
    dropzone.addEventListener('drop', (e) => {
      e.preventDefault(); dragDepth = 0; dropzone.classList.remove('dragging');
      const files = e.dataTransfer && e.dataTransfer.files;
      if (!files || !files.length) { toast('没有检测到文件，请拖放 .torrent 种子文件', 'warn'); return; }
      if (files.length > 1) toast('一次只能上传一个 .torrent 文件，已使用第一个文件', 'warn');
      uploadTorrentFile(files[0]);
    });
    const file = fileInput.value;
    void file;
  }

  // =========================================================================
  // 任务详情页
  // =========================================================================
  function summaryHtml(d) {
    const info = stateInfo(d.state);
    const paused = isTaskPaused(d);
    const pct = pctText(d.progress);
    const hasMeta = !!d.has_metadata || (d.files_total || 0) > 0;
    const totalFiles = d.num_files || d.files_total || 0;
    const hash = d.info_hash || d.v1_hash || d.v2_hash || '';
    const primaryLabel = d.state === 'error' ? '重试' : paused ? '继续' : '暂停';
    const primaryAct = paused ? 'resume' : 'pause';
    const primaryIcon = paused ? 'play' : 'pause';
    const isMetadataWait = !hasMeta && ['metadata', 'queued'].includes(d.state) && d.state !== 'error';
    const playIdx = hasMeta && d.state !== 'error' ? pickPlayableIndex(d) : null;
    return `
      <div class="task-title-row">
        <div style="min-width:0;flex:1 1 320px">
          <h2 class="task-title">${esc(d.name || (d.state === 'metadata' ? '正在获取元数据…' : '未命名任务'))}</h2>
          <div class="task-subline">
            <span class="badge ${info.tone}${info.pulse ? ' pulse' : ''}"><i class="dot"></i>${esc(info.label)}</span>
            <span>${totalFiles ? `${totalFiles} 个文件` : '文件列表待获取'}</span>
            <span>${d.total_size ? `总大小 ${fmtBytes(d.total_size)}` : '大小待定'}</span>
            <span>${(d.trackers || []).length} 个 Tracker</span>
            ${d.created_at ? `<span>添加于 ${fmtDate(d.created_at)}</span>` : ''}
            ${hash ? `<button type="button" class="hash-chip" data-act="copy-hash" title="点击复制 info-hash：${esc(hash)}">${icon('link')}<span>${esc(shortHash(hash))}</span></button>` : ''}
          </div>
        </div>
        <div class="task-head-actions">
          ${playIdx !== null && playIdx !== undefined ? `<button type="button" class="btn btn-primary" data-act="play-main" title="不下载整部文件，直接边下边播">${icon('play')}<span>直接播放</span></button>` : ''}
          <button type="button" class="btn${playIdx !== null && playIdx !== undefined ? '' : ' btn-primary'}" data-act="task-toggle" data-action="${primaryAct}">${icon(primaryIcon)}<span>${primaryLabel}</span></button>
          <button type="button" class="btn btn-danger" data-act="delete-task">${icon('trash')}<span>删除</span></button>
        </div>
      </div>
      <div class="task-progress-row">
        <div class="progress thick${d.state === 'error' ? ' amber' : ''}"><i style="width:${pctValue(d.progress).toFixed(1)}%"></i></div>
        <span class="progress-num">${pct}%</span>
      </div>
      <div class="stat-grid">
        <div class="stat"><label>已下载</label><strong>${fmtBytes(d.downloaded)}<small>/ ${fmtBytes(d.selected_size || d.total_size)}</small></strong></div>
        <div class="stat"><label>下载速度</label><strong>${fmtSpeed(d.download_speed)}</strong></div>
        <div class="stat"><label>上传速度</label><strong>${fmtSpeed(d.upload_speed)}</strong></div>
        <div class="stat"><label>剩余时间</label><strong>${d.state === 'seeding' ? '已完成' : fmtEta(d.eta)}</strong></div>
        <div class="stat"><label>连接 / Peers / Seeds</label><strong>${d.num_connections || 0}<small>peer ${d.num_peers || 0} · seed ${d.num_seeds || 0}</small></strong></div>
        <div class="stat"><label>已选文件</label><strong>${d.selected_files || 0}<small>/ ${totalFiles} 个</small></strong></div>
      </div>
      ${isMetadataWait ? `
        <div class="metadata-wait">
          <div class="spinner sm"></div>
          <div><strong>${d.state === 'queued' ? '任务排队中，等待空闲并发名额…' : '正在获取元数据…（最长 90 秒）'}</strong>
          <small>${d.num_peers > 0 ? `已发现 ${d.num_peers} 个 peer，正在读取种子信息…` : '正在通过 DHT / Tracker 寻找节点并读取文件列表，获取到后会自动显示。'}</small></div>
        </div>` : ''}
      ${d.state === 'error' ? `
        <div class="error-banner">
          ${icon('alert')}
          <div class="banner-body"><strong>任务出错</strong><p>${esc(d.error || '发生未知错误，请重试。')}</p></div>
          <button type="button" class="btn btn-sm banner-action" data-act="task-toggle" data-action="resume">${icon('refresh')}<span>重试</span></button>
        </div>` : ''}
      ${d.state === 'paused' && d.desired === 'paused' ? `
        <div class="info-banner">
          ${icon('pause')}
          <div class="banner-body"><strong>任务已暂停</strong><p>继续后会恢复已选择的文件与之前进度；已下载的数据不会丢失。</p></div>
          <button type="button" class="btn btn-sm banner-action" data-act="task-toggle" data-action="resume">${icon('play')}<span>继续</span></button>
        </div>` : ''}
      ${d.disk_free !== null && d.disk_free !== undefined && d.state !== 'error' ? `<div class="task-subline" style="margin-top:9px"><span>下载目录剩余空间约 ${fmtBytes(d.disk_free)}</span></div>` : ''}
    `;
  }

  function filesCardHtml(d, total, selectedCount, selectedSize) {
    const totalPages = Math.max(1, Math.ceil(total / (d.files_limit || 100)));
    const page = Math.floor((d.files_offset || 0) / (d.files_limit || 100)) + 1;
    const head = `
      <div class="files-head">
        <div>
          <h2 class="section-title">${icon('list')}<span>文件列表</span></h2>
          <div class="section-sub" style="margin-top:3px">共 ${total} 个 · 已选 ${selectedCount} 个 · 已选大小 ${fmtBytes(selectedSize)}</div>
        </div>
        <div class="files-tools">
          <span class="files-tools-label">快捷选择</span>
          <button type="button" class="btn btn-sm" data-act="select-mode" data-mode="video" title="选择所有视频文件与外挂字幕">视频 + 字幕</button>
          <button type="button" class="btn btn-sm" data-act="select-mode" data-mode="playable" title="选择所有可在线播放的音视频与字幕">仅可播放</button>
          <button type="button" class="btn btn-sm" data-act="select-mode" data-mode="all">全选</button>
          <button type="button" class="btn btn-sm btn-quiet" data-act="select-mode" data-mode="clear">清空</button>
        </div>
      </div>`;
    if (!total) {
      const waiting = !d.has_metadata && ['metadata', 'queued'].includes(d.state) && d.state !== 'error';
      return head + `<div class="files-empty"><div class="empty-state">
        ${waiting ? `<div class="spinner" style="margin:0 auto 12px"></div><h3>正在获取文件列表…</h3><p>元数据到达后，文件会自动出现在这里。获取元数据最长等待 90 秒。</p>`
          : `<div class="empty-icon">${icon('folder', 'icon icon-lg')}</div><h3>没有文件列表</h3><p>该任务目前没有可显示的文件；如果是磁力任务，请确认任务正在运行并已获取到元数据。</p>`}
      </div></div>`;
    }
    const rows = (d.files || []).map(f => {
      const pct = pctText(f.progress);
      const selected = !!f.selected;
      const media = (d.media || {})[String(f.index)];
      const modeTag = media && media.mode ? `<span class="tag accent">${media.mode === 'direct' ? '浏览器直连' : '需转码'}</span>` : '';
      return `
        <div class="file-row${selected ? '' : ' unselected'}" data-file-row="${f.index}" data-priority="${f.priority}">
          <label class="file-check" title="${selected ? '已勾选：会下载该文件' : '未勾选：不下载该文件'}">
            <input type="checkbox" data-file-check="${f.index}" ${selected ? 'checked' : ''} aria-label="选择文件 ${esc(f.path)}">
            <span class="check-ui">${icon('check')}</span>
          </label>
          <div class="file-main">
            <span class="kind-icon ${esc(f.kind)}">${icon(kindIcon(f.kind))}</span>
            <div class="file-name-wrap">
              <div class="file-name" title="${esc(f.path)}">${esc(f.path)}</div>
              <div class="file-tags">
                ${f.playable ? `<span class="tag accent">${icon('play')} 可播放</span>` : ''}
                ${f.kind === 'subtitle' ? `<span class="tag">外挂字幕</span>` : ''}
                ${modeTag}
                <span class="tag${selected ? '' : ''}" data-file-selected-tag>${selected ? `已选 · 优先级 ${f.priority}` : '不下载'}</span>
              </div>
            </div>
          </div>
          <div class="file-size">${fmtBytes(f.size)}</div>
          <div class="file-state">
            <div class="file-state-line"><b data-file-pct>${pct}%</b><span data-file-dl>${fmtBytes(f.downloaded)}</span></div>
            <div class="progress thin"><i data-file-bar style="width:${pctValue(f.progress).toFixed(1)}%"></i></div>
          </div>
          <div class="file-actions">
            ${f.playable ? `<button type="button" class="btn btn-sm btn-primary" data-act="play-file" data-index="${f.index}" title="边下边播">${icon('play')}<span>播放</span></button>` : ''}
            ${selected
              ? `<button type="button" class="icon-btn sm" data-act="file-pause" data-index="${f.index}" title="取消下载该文件（设为不下载）" aria-label="暂停下载该文件">${icon('pause')}</button>`
              : `<button type="button" class="icon-btn sm" data-act="file-resume" data-index="${f.index}" title="选择并下载该文件" aria-label="下载该文件">${icon('download')}</button>`}
            <a class="icon-btn sm" href="/api/download/${esc(d.id)}/${f.index}" download title="下载到本地（支持断点续传）" aria-label="下载文件到本地">${icon('download')}</a>
          </div>
        </div>`;
    }).join('');
    const pagination = total > (d.files_limit || 100) ? `
      <div class="files-pagination">
        <span class="page-info">第 ${page} / ${totalPages} 页 · 显示第 ${(d.files_offset || 0) + 1}–${Math.min(total, (d.files_offset || 0) + (d.files || []).length)} 个，共 ${total} 个</span>
        <div class="page-btns">
          <button type="button" class="btn btn-sm" data-act="page-prev" ${page <= 1 ? 'disabled' : ''}>${icon('chevron-left')}<span>上一页</span></button>
          <button type="button" class="btn btn-sm" data-act="page-next" ${page >= totalPages ? 'disabled' : ''}><span>下一页</span>${icon('chevron-right')}</button>
        </div>
      </div>` : '';
    return head + `<div class="file-table">
        <div class="file-row head"><span></span><span>文件名</span><span style="text-align:right">大小</span><span>下载进度</span><span style="text-align:right">操作</span></div>
        ${rows}
      </div>${pagination}`;
  }

  function updateSummaryDom() {
    const V = state.taskView;
    const el = $('#taskSummary');
    if (!V || !V.detail || !el) return;
    const html = summaryHtml(V.detail);
    if (el._lastHtml !== html) {
      el._lastHtml = html;
      el.innerHTML = html;
    }
    const crumb = $('.crumb-current');
    if (crumb) crumb.textContent = V.detail.name || '任务详情';
    document.title = `${V.detail.name || '任务详情'} · 磁链云播`;
  }
  function renderFilesCard() {
    const V = state.taskView;
    const el = $('#filesCard');
    if (!V || !V.detail || !el) return;
    const d = V.detail;
    el.innerHTML = filesCardHtml(d, d.files_total || 0, d.selected_files || 0, d.selected_size || 0);
    V.fileSig = (d.files || []).map(f => `${f.index}:${f.priority}`).join(',') + `|${d.files_total}|${(d.files || []).length}`;
  }
  function updateFileRowsProgress(files) {
    const V = state.taskView;
    if (!V) return;
    for (const f of files || []) {
      const row = viewEl.querySelector(`[data-file-row="${f.index}"]`);
      if (!row) continue;
      const pct = pctValue(f.progress).toFixed(1);
      const bar = row.querySelector('[data-file-bar]'); if (bar) bar.style.width = `${pct}%`;
      const p = row.querySelector('[data-file-pct]'); if (p) p.textContent = `${pctText(f.progress)}%`;
      const dl = row.querySelector('[data-file-dl]'); if (dl) dl.textContent = fmtBytes(f.downloaded);
    }
  }
  function applyTaskDetail(detail, forceRebuild = false) {
    const V = state.taskView;
    if (!V || V.taskId !== detail.id) return;
    V.detail = detail;
    V.loading = false;
    setLocalTask(detail);
    const sig = (detail.files || []).map(f => `${f.index}:${f.priority}`).join(',') + `|${detail.files_total}|${(detail.files || []).length}`;
    const needRebuild = forceRebuild || !$('#filesCard') || sig !== V.fileSig;
    if (!$('#taskSummary')) {
      viewEl.innerHTML = `
        <div class="page-head">
          <a class="back-link" href="#/">${icon('back')}<span>返回首页</span></a>
          <span class="crumb-sep">/</span>
          <span class="crumb-current"></span>
        </div>
        <section class="card task-summary" id="taskSummary"></section>
        <section class="card files-card" id="filesCard"></section>`;
    }
    updateSummaryDom();
    if (needRebuild) renderFilesCard();
    else updateFileRowsProgress(detail.files);
    renderDock();
  }
  function taskNotFound(message) {
    viewEl.innerHTML = `
      <div class="card not-found">
        <div class="empty-state" style="padding:10px 0">
          <div class="empty-icon">${icon('search', 'icon icon-lg')}</div>
          <h1 style="font-size:21px;margin-bottom:8px">任务不存在</h1>
          <p style="margin-bottom:16px">${esc(message || '该任务可能已被删除，或者任务 ID 不存在。')}</p>
          <a class="btn btn-primary" href="#/">${icon('back')}<span>返回首页</span></a>
        </div>
      </div>`;
  }
  function taskViewLoading() {
    viewEl.innerHTML = `<div class="player-loading"><div><div class="spinner lg" style="margin:0 auto 14px"></div><p class="muted">正在加载任务详情…</p></div></div>`;
  }
  async function refreshTaskSilently(forceRebuild = false) {
    const V = state.taskView;
    if (!V) return;
    // 请求序号：并发刷新（例如翻页与定时轮询重叠）时只应用最新一次请求的结果
    V.reqSeq = (V.reqSeq || 0) + 1;
    const seq = V.reqSeq;
    const token = V.token;
    try {
      const detail = await window.MWApi.get(`/api/torrents/${V.taskId}?file_offset=${V.offset}&file_limit=${V.limit}`);
      if (!state.taskView || state.taskView !== V || V.token !== token || V.reqSeq !== seq || state.route.name !== 'task') return;
      applyTaskDetail(detail, forceRebuild);
    } catch (err) {
      if (err.status === 404 && state.taskView === V && V.reqSeq === seq) {
        taskNotFound(err.message || '任务不存在或已被删除。');
        state.tasks.delete(V.taskId);
        renderDock(true);
      }
    }
  }
  async function loadFilesPage(offset) {
    const V = state.taskView;
    if (!V) return;
    V.offset = Math.max(0, offset);
    const card = $('#filesCard');
    if (card) card.innerHTML = `<div class="files-empty"><div class="empty-state"><div class="spinner" style="margin:0 auto 12px"></div><h3>正在载入文件列表…</h3></div></div>`;
    await refreshTaskSilently(true);
    if (state.taskView === V && $('#filesCard')) {
      const rect = $('#filesCard').getBoundingClientRect();
      if (rect.top < 70) $('#filesCard').scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  }
  function mountTaskView(taskId) {
    const V = { taskId, detail: null, offset: 0, limit: 100, token: 0, reqSeq: 0, actionBusy: false, fileSig: '', pollTimer: null };
    state.taskView = V;
    taskViewLoading();
    (async () => {
      V.token += 1;
      const token = V.token;
      try {
        const detail = await window.MWApi.get(`/api/torrents/${taskId}?file_offset=0&file_limit=${V.limit}`);
        if (state.taskView !== V || state.route.name !== 'task' || V.token !== token) return;
        applyTaskDetail(detail, true);
      } catch (err) {
        if (state.taskView !== V) return;
        if (err.status === 401) return;
        if (err.status === 404) { taskNotFound(err.message); return; }
        viewEl.innerHTML = `<div class="card not-found"><div class="empty-state"><div class="empty-icon">${icon('alert', 'icon icon-lg')}</div><h1 style="font-size:21px;margin-bottom:8px">加载任务失败</h1><p>${esc(err.message || '未知错误')}</p><div class="overlay-actions"><button class="btn btn-primary" type="button" id="retryLoadTask">${icon('refresh')}<span>重试</span></button></div></div></div>`;
        const btn = $('#retryLoadTask');
        btn && btn.addEventListener('click', () => mountTaskView(taskId));
        return;
      }
      V.pollTimer = setInterval(() => {
        if (state.taskView !== V || state.route.name !== 'task') return;
        const d = V.detail;
        if (!d) return;
        if (['downloading', 'ready', 'queued', 'metadata'].includes(d.state)) refreshTaskSilently(false);
      }, 4000);
    })();
  }

  // 任务页事件：统一委托在 #view 上（持久监听）
  viewEl.addEventListener('click', async (e) => {
    const copyHash = e.target.closest('[data-act="copy-hash"]');
    if (copyHash) {
      const d = state.taskView && state.taskView.detail;
      if (!d) return;
      const hash = d.info_hash || d.v1_hash || d.v2_hash || '';
      if (!hash) return;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) { await navigator.clipboard.writeText(hash); toast('info-hash 已复制', 'success', 2000); }
        else throw new Error('no clipboard');
      } catch (_) { toast('无法写入剪贴板，请手动复制：' + hash, 'warn', 5000); }
      return;
    }
    const btn = e.target.closest('[data-act]');
    if (!btn || !btn.closest('#view')) return;
    const act = btn.dataset.act;
    const V = state.taskView;
    if (!V || !V.detail) return;
    if (act === 'task-toggle') {
      if (V.actionBusy) return;
      V.actionBusy = true;
      const action = btn.dataset.action || 'pause';
      btn.disabled = true;
      try {
        const result = await apiTaskAction(V.taskId, { action });
        if (result && result.id) { Object.assign(V.detail, result); setLocalTask(result); }
        updateSummaryDom();
        scheduleDockRender();
        toast(action === 'pause' ? '任务已暂停' : '任务已开始/继续', 'info', 2200);
        setTimeout(() => { if (state.taskView === V) refreshTaskSilently(false); }, 500);
      } catch (err) { toast(err.message || '操作失败', 'error'); }
      finally { V.actionBusy = false; btn.disabled = false; }
    } else if (act === 'delete-task') {
      openDeleteConfirm(V.taskId);
    } else if (act === 'play-file') {
      const idx = Number(btn.dataset.index);
      navigate(`/play/${V.taskId}/${idx}`);
    } else if (act === 'play-main') {
      const idx = pickPlayableIndex(V.detail);
      if (idx !== null && idx !== undefined) navigate(`/play/${V.taskId}/${idx}`);
      else toast('还没有可在线播放的文件', 'warn');
    } else if (act === 'file-pause' || act === 'file-resume') {
      const idx = Number(btn.dataset.index);
      const priority = act === 'file-pause' ? 0 : 4;
      btn.disabled = true;
      try {
        await window.MWApi.post(`/api/torrents/${V.taskId}/files/${idx}/priority`, { priority });
        toast(priority === 0 ? '已取消下载该文件' : '已选择下载该文件', 'info', 2200);
        await refreshTaskSilently(true);
      } catch (err) { toast(err.message || '修改文件选择失败', 'error'); btn.disabled = false; }
    } else if (act === 'select-mode') {
      const mode = btn.dataset.mode;
      const tools = $('#filesCard') ? $('#filesCard .files-tools') : null;
      if (tools) $$('button', tools).forEach(b => { b.disabled = true; });
      try {
        const result = await window.MWApi.post(`/api/torrents/${V.taskId}/selection`, { mode });
        const changed = result && result.changed;
        toast(`已更新文件选择${changed !== undefined ? `（变更 ${changed} 个）` : ''}`, 'success', 2400);
        if (result && result.task) { Object.assign(V.detail, result.task); setLocalTask(result.task); }
        await refreshTaskSilently(true);
      } catch (err) {
        toast(err.message || '批量选择失败', 'error');
        if (tools) $$('button', tools).forEach(b => { b.disabled = false; });
      }
    } else if (act === 'page-prev') {
      const limit = V.limit || 100;
      loadFilesPage(Math.max(0, (V.offset || 0) - limit));
    } else if (act === 'page-next') {
      const limit = V.limit || 100;
      loadFilesPage((V.offset || 0) + limit);
    }
  });
  viewEl.addEventListener('change', async (e) => {
    const cb = e.target.closest('[data-file-check]');
    if (!cb) return;
    const V = state.taskView;
    if (!V || !V.detail) return;
    const idx = Number(cb.dataset.fileCheck);
    const priority = cb.checked ? 4 : 0;
    cb.disabled = true;
    try {
      await window.MWApi.post(`/api/torrents/${V.taskId}/files/${idx}/priority`, { priority });
      toast(priority > 0 ? '已勾选：将下载该文件' : '已取消勾选：不下载该文件', 'info', 2000);
      await refreshTaskSilently(true);
    } catch (err) {
      cb.checked = !cb.checked;
      cb.disabled = false;
      toast(err.message || '修改文件选择失败', 'error');
    }
  });
  // 兼容文件拖放到首页之外的情况：避免浏览器直接打开 .torrent
  window.addEventListener('dragover', (e) => { if (state.route.name === 'home' && e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files')) e.preventDefault(); });
  window.addEventListener('drop', (e) => {
    if (state.route.name !== 'home') return;
    if (e.defaultPrevented) return;
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
      e.preventDefault();
      uploadTorrentFile(e.dataTransfer.files[0]);
    }
  });

  // =========================================================================
  // 设置弹窗
  // =========================================================================
  const RESTART_LABELS = {
    host: '监听地址 host', port: '监听端口 port', bt_port: 'BT 监听端口 bt_port',
    download_dir: '下载目录', transcode_cache_dir: '转码缓存目录',
    ffmpeg_path: 'ffmpeg 路径', ffprobe_path: 'ffprobe 路径', max_upload_mb: '种子上传大小上限',
    max_input_chars: '输入长度上限',
  };
  function settingField(key, label, type, value, opts = {}) {
    const original = type === 'bool' ? String(!!value) : String(value === null || value === undefined ? '' : value);
    if (type === 'bool') {
      return `<div class="switch-row" style="grid-column:1/-1">
        <span>${esc(label)}<small>${esc(opts.hint || '')}</small></span>
        <label class="switch"><input type="checkbox" data-setting="${esc(key)}" data-type="bool" data-original="${esc(original)}" ${value ? 'checked' : ''}><i></i></label>
      </div>`;
    }
    if (type === 'select') {
      const options = (opts.options || []).map(([val, text]) => `<option value="${esc(val)}" ${String(value) === String(val) ? 'selected' : ''}>${esc(text)}</option>`).join('');
      return `<div class="field"><label for="set_${esc(key)}">${esc(label)}</label>
        <select id="set_${esc(key)}" data-setting="${esc(key)}" data-type="string" data-original="${esc(original)}">${options}</select>
        ${opts.hint ? `<small>${esc(opts.hint)}</small>` : ''}</div>`;
    }
    const inputType = type === 'number' ? 'number' : type === 'password' ? 'password' : 'text';
    const attrs = [];
    if (type === 'number') { attrs.push(`step="${esc(opts.step || '1')}"`); if (opts.min !== undefined) attrs.push(`min="${esc(opts.min)}"`); if (opts.max !== undefined) attrs.push(`max="${esc(opts.max)}"`); }
    if (type === 'password') attrs.push('autocomplete="new-password"');
    return `<div class="field${opts.full ? ' full' : ''}"><label for="set_${esc(key)}">${esc(label)}${opts.hint && (type === 'number' || type === 'text') ? `<span style="font-weight:400;color:var(--faint)">${esc(opts.hint)}</span>` : ''}</label>
      <input id="set_${esc(key)}" type="${inputType}" data-setting="${esc(key)}" data-type="${type === 'number' ? 'number' : 'string'}" data-original="${esc(original)}" value="${esc(value === null || value === undefined ? '' : value)}" placeholder="${esc(opts.placeholder || '')}" ${attrs.join(' ')}>
      ${type === 'password' && opts.help ? `<small>${esc(opts.help)}</small>` : ''}</div>`;
  }
  function settingsModalHtml(data) {
    const s = data.settings || {};
    const tools = data.tools || {};
    const cache = data.cache || {};
    const restart = data.restart_required || [];
    const restartNote = restart.length
      ? `<div class="restart-note">${icon('alert')} <strong>以下配置需要重启服务后才能生效：</strong>${esc(restart.map(k => RESTART_LABELS[k] || k).join('、'))}。其余配置已即时生效。${(s.is_public_bind && !s.access_password_set) ? ' 当前监听非本机地址但尚未设置访问口令，保存会被拒绝。' : ''}</div>` : '';
    const logoutBtn = s.access_password_set ? `<button type="button" class="btn btn-sm" id="logoutBtn">${icon('lock')}<span>退出登录</span></button>` : '';
    return `
      <div class="modal-head">
        <div><h2>设置</h2><p>修改后立即保存到 data/config.json；标有“需重启”的项在重启服务后生效</p></div>
        <button class="icon-btn" type="button" data-close-modal aria-label="关闭">${icon('close')}</button>
      </div>
      <div class="modal-body">
        <div class="form-section">
          <h3>${icon('link')}服务与访问</h3>
          <div class="form-grid">
            ${settingField('host', '监听地址 host', 'text', s.host, { hint: '默认 127.0.0.1；公网监听必须设置访问口令', placeholder: '127.0.0.1' })}
            ${settingField('port', '监听端口 port', 'number', s.port, { min: 1, max: 65535, hint: '需重启' })}
            ${settingField('access_password', '访问口令（可选）', 'password', '', { full: true, placeholder: s.access_password_set ? '已设置；留空保持不变' : '未设置（仅本机 127.0.0.1 使用）', help: '设置后所有 API、播放、下载都需要登录；留空保存表示保持当前口令不变。清空口令请直接编辑 data/config.json。' })}
            ${settingField('bt_port', 'BT 监听端口 bt_port', 'number', s.bt_port, { min: 1, max: 65535, hint: '需重启' })}
            ${settingField('max_parse_concurrent_per_ip', '每 IP 并发解析上限', 'number', s.max_parse_concurrent_per_ip, { min: 1, max: 50, hint: '防资源耗尽' })}
            ${settingField('encryption_mode', '协议加密模式', 'select', s.encryption_mode, { options: [['enabled', 'enabled（允许并优先加密）'], ['disabled', 'disabled（关闭）'], ['forced', 'forced（强制加密）']] })}
            ${settingField('dht_enabled', '启用 DHT（无 Tracker 磁力需要）', 'bool', s.dht_enabled, { hint: '关闭后只能靠 Tracker 或 PEX 发现节点；重启生效' })}
          </div>
        </div>
        <div class="form-section">
          <h3>${icon('download')}下载、限速与磁盘</h3>
          <div class="form-grid">
            ${settingField('max_concurrent_tasks', '最大并发任务数', 'number', s.max_concurrent_tasks, { min: 1, max: 20, hint: '超出后排队' })}
            ${settingField('download_limit_kb', '下载限速 (KB/s)', 'number', s.download_limit_kb, { min: 0, hint: '0 = 不限速' })}
            ${settingField('upload_limit_kb', '上传限速 (KB/s)', 'number', s.upload_limit_kb, { min: 0, hint: '0 = 不限速' })}
            ${settingField('metadata_timeout_sec', '元数据获取超时 (秒)', 'number', s.metadata_timeout_sec, { min: 15, max: 600 })}
            ${settingField('disk_reserve_mb', '磁盘保留空间 (MB)', 'number', s.disk_reserve_mb, { min: 0, hint: '低于该值时暂停/报磁盘不足' })}
            ${settingField('max_upload_mb', '种子上传大小上限 (MB)', 'number', s.max_upload_mb, { min: 1, max: 200, hint: '需重启' })}
            ${settingField('max_input_chars', '磁力输入长度上限 (字符)', 'number', s.max_input_chars, { min: 256, max: 65536, hint: '需重启' })}
          </div>
        </div>
        <div class="form-section">
          <h3>${icon('cpu')}转码与播放</h3>
          <div class="form-grid">
            ${settingField('transcode_enabled', '启用在线转码（需要 ffmpeg / ffprobe）', 'bool', s.transcode_enabled, { hint: '关闭后仅浏览器原生支持格式可直连播放' })}
            ${settingField('segment_seconds', 'HLS 分片时长 (秒)', 'number', s.segment_seconds, { min: 2, max: 20, hint: '默认 6 秒' })}
            ${settingField('stream_wait_sec', '流/分片等待下载超时 (秒)', 'number', s.stream_wait_sec, { min: 5, max: 300 })}
            ${settingField('probe_timeout_sec', 'ffprobe 探测超时 (秒)', 'number', s.probe_timeout_sec, { min: 5, max: 120 })}
            ${settingField('transcode_cache_max_gb', '转码缓存空间上限 (GB)', 'number', s.transcode_cache_max_gb, { min: 0.5, max: 1000, step: '0.5' })}
            ${settingField('transcode_cache_max_hours', '转码缓存保留时间 (小时)', 'number', s.transcode_cache_max_hours, { min: 1, max: 720, step: '1' })}
            ${settingField('ffmpeg_path', 'ffmpeg 路径', 'text', s.ffmpeg_path, { hint: '默认从 PATH 查找' })}
            ${settingField('ffprobe_path', 'ffprobe 路径', 'text', s.ffprobe_path, { hint: '默认从 PATH 查找' })}
          </div>
        </div>
        <div class="form-section">
          <h3>${icon('settings')}工具状态与缓存</h3>
          <div class="tool-grid">
            <div class="tool-item"><label>libtorrent</label><strong class="${state.health && state.health.libtorrent_available === false ? 'text-danger' : ''}">${state.health && state.health.libtorrent_available === false ? '未安装 / 不可用' : `已就绪 ${state.health && state.health.libtorrent_version ? 'v' + esc(state.health.libtorrent_version) : ''}`}</strong></div>
            <div class="tool-item"><label>ffmpeg</label><strong class="${tools.ffmpeg_available ? '' : 'text-danger'}">${tools.ffmpeg_available ? '可用' : '未找到'}</strong></div>
            <div class="tool-item"><label>ffprobe</label><strong class="${tools.ffprobe_available ? '' : 'text-danger'}">${tools.ffprobe_available ? '可用' : '未找到'}</strong></div>
          </div>
          <div class="cache-row">
            <span>转码缓存：${cache.files || 0} 个文件，共 ${fmtBytes(cache.bytes || 0)}（上限 ${s.transcode_cache_max_gb} GB / ${s.transcode_cache_max_hours} 小时）</span>
            <button type="button" class="btn btn-sm" id="cacheCleanupBtn">${icon('trash')}<span>清理缓存</span></button>
          </div>
          ${logoutBtn ? `<div class="cache-row"><span>已设置访问口令，当前浏览器已登录。</span>${logoutBtn}</div>` : ''}
          ${restartNote}
          <div class="modal-actions">
            <button type="button" class="btn" data-close-modal>关闭</button>
            <button type="button" class="btn btn-primary" id="settingsSaveBtn">${icon('check')}<span>保存设置</span></button>
          </div>
        </div>
      </div>`;
  }
  async function openSettingsModal() {
    showModal(`<div class="modal-head"><div><h2>设置</h2></div><button class="icon-btn" type="button" data-close-modal aria-label="关闭">${icon('close')}</button></div>
      <div class="modal-body"><div class="player-loading" style="min-height:160px"><div><div class="spinner" style="margin:0 auto 12px"></div><p class="muted">正在读取配置…</p></div></div></div>`, { wide: true });
    let data;
    try {
      data = await window.MWApi.get('/api/settings');
    } catch (err) {
      closeModal(true);
      if (err.status !== 401) toast(err.message || '读取设置失败', 'error');
      return;
    }
    state.settingsData = data;
    state.settings = data.settings;
    updateInputLimit();
    renderSettingsModal(data);
  }
  function renderSettingsModal(data) {
    showModal(settingsModalHtml(data), { wide: true });
    const saveBtn = $('#settingsSaveBtn');
    saveBtn && saveBtn.addEventListener('click', saveSettingsFromModal);
    const cleanupBtn = $('#cacheCleanupBtn');
    cleanupBtn && cleanupBtn.addEventListener('click', async () => {
      cleanupBtn.disabled = true;
      try {
        const res = await window.MWApi.post('/api/cache/cleanup', {});
        const result = res.result || {};
        data.cache = res.cache || data.cache;
        state.settingsData = data;
        toast(`缓存已清理：删除 ${result.removed_files || 0} 个文件，释放 ${fmtBytes(result.removed_bytes || 0)}`, 'success');
        renderSettingsModal(data);
      } catch (err) { cleanupBtn.disabled = false; toast(err.message || '清理缓存失败', 'error'); }
    });
    const logoutBtn = $('#logoutBtn');
    logoutBtn && logoutBtn.addEventListener('click', async () => {
      logoutBtn.disabled = true;
      try {
        await window.MWApi.logout();
      } catch (_) {}
      closeModal(true);
      state.tasks.clear();
      renderDock(true);
      if (state.sseConn) { state.sseConn.close(); state.sseConn = null; }
      toast('已退出登录', 'info');
      openLoginModal();
    });
  }
  async function saveSettingsFromModal() {
    const btn = $('#settingsSaveBtn');
    if (!btn || btn.disabled) return;
    const patch = {};
    for (const el of $$('[data-setting]', modalRoot)) {
      const key = el.dataset.setting;
      const type = el.dataset.type;
      const original = el.dataset.original;
      let value;
      if (type === 'bool') value = !!el.checked;
      else if (type === 'number') {
        if (el.value.trim() === '' || !Number.isFinite(Number(el.value))) {
          toast(`“${key}” 必须是有效数字`, 'error');
          el.focus();
          return;
        }
        value = Number(el.value);
      } else value = el.value;
      if (key === 'access_password') {
        if (el.value !== '') patch[key] = el.value;
        continue;
      }
      if (String(value) !== original) patch[key] = value;
    }
    if (!Object.keys(patch).length) { toast('没有修改任何配置', 'info'); return; }
    btn.disabled = true;
    btn.querySelector('span').textContent = '正在保存…';
    try {
      const data = await window.MWApi.put('/api/settings', patch);
      state.settingsData = data;
      state.settings = data.settings;
      updateInputLimit();
      await refreshHealth();
      toast('设置已保存', 'success');
      renderSettingsModal(data);
    } catch (err) {
      btn.disabled = false;
      btn.querySelector('span').textContent = '保存设置';
      toast(err.message || '保存设置失败', 'error');
    }
  }

  // =========================================================================
  // 格式支持弹窗
  // =========================================================================
  async function openFormatsModal() {
    showModal(`<div class="modal-head"><div><h2>格式支持</h2></div><button class="icon-btn" type="button" data-close-modal aria-label="关闭">${icon('close')}</button></div>
      <div class="modal-body"><div class="player-loading" style="min-height:160px"><div><div class="spinner" style="margin:0 auto 12px"></div><p class="muted">正在读取格式信息…</p></div></div></div>`, { wide: true });
    let data;
    try { data = await window.MWApi.get('/api/formats'); }
    catch (err) { closeModal(true); if (err.status !== 401) toast(err.message || '读取格式信息失败', 'error'); return; }
    const f = data.formats || {};
    const tools = data.tools || {};
    const chips = list => (list || []).map(x => `<span class="chip">${esc(x)}</span>`).join('');
    const toolWarn = tools.ffmpeg_available
      ? `<div class="chip accent" style="margin-bottom:12px">ffmpeg 已就绪 · 需要转码的格式可在线播放</div>`
      : `<div class="info-banner" style="margin-top:0">${icon('alert')}<div class="banner-body"><strong>未检测到 ffmpeg / ffprobe</strong><p>目前只能播放浏览器原生支持的 MP4 / WebM 与部分音频；请安装 ffmpeg 并加入 PATH 后重启服务。</p></div></div>`;
    showModal(`
      <div class="modal-head">
        <div><h2>格式支持与边界</h2><p>直连优先；浏览器不支持的容器/编码由 ffmpeg 转成 H.264 + AAC 的 ${Number(data.segment_seconds) || 6} 秒 HLS 分片</p></div>
        <button class="icon-btn" type="button" data-close-modal aria-label="关闭">${icon('close')}</button>
      </div>
      <div class="modal-body">
        ${toolWarn}
        <div class="format-block">
          <h3>${icon('play')}浏览器原生直连（Range 流式播放）</h3>
          <ul class="format-list">${(f.direct_browser || []).map(x => `<li>${esc(x)}</li>`).join('')}</ul>
        </div>
        <div class="format-block">
          <h3>${icon('cpu')}转码播放（ffmpeg → H.264 + AAC 分片）</h3>
          <p class="format-note" style="margin-top:0">${esc(f.transcoded || '')}</p>
          <div class="chips">${['MKV', 'AVI', 'WMV', 'FLV', 'MOV', 'TS', 'M2TS', 'MPG', 'RMVB', 'RM', 'OGV', 'OGM', '3GP', 'ASF', 'VOB'].map(x => `<span class="chip warn">${esc(x)}</span>`).join('')}</div>
        </div>
        <div class="format-block">
          <h3>${icon('archive')}容器</h3>
          <div class="chips">${chips(f.containers)}</div>
        </div>
        <div class="format-block">
          <h3>${icon('film')}视频编码</h3>
          <div class="chips">${chips(f.video_codecs)}</div>
        </div>
        <div class="format-block">
          <h3>${icon('music')}音频编码</h3>
          <div class="chips">${chips(f.audio_codecs)}</div>
        </div>
        <div class="format-block">
          <h3>${icon('subtitle')}字幕</h3>
          <p class="format-note" style="margin-top:0">${esc(f.subtitles || '')}</p>
          <p class="format-note">SRT / VTT 由服务端直接转换为 WebVTT 外挂字幕；ASS / SSA 先转为 WebVTT 再加载。字幕文件未勾选下载时会自动选择并等待下载；极端复杂样式（特效、字体嵌入）不会保留。</p>
        </div>
        <div class="format-block">
          <h3>${icon('alert')}明确不支持</h3>
          <ul class="format-list danger">${(f.unsupported || []).map(x => `<li>${esc(x)}</li>`).join('')}</ul>
        </div>
        <div class="format-block">
          <h3>${icon('link')}为什么不用纯前端 WebTorrent</h3>
          <p class="format-note" style="margin-top:0">${esc(f.legacy_webtransport || '')} 此外纯前端方案无法落盘持久化任务，也拿不到 ffmpeg 做全格式转码。</p>
        </div>
        <div class="modal-actions"><button type="button" class="btn btn-primary" data-close-modal>知道了</button></div>
      </div>`, { wide: true });
  }

  // =========================================================================
  // 登录弹窗（Cookie 会话，兼容 HTTP Basic）
  // =========================================================================
  function openLoginModal(message) {
    if (state.loginOpen) return;
    state.loginOpen = true;
    showModal(`
      <div class="modal-head">
        <div><p class="eyebrow" style="margin-bottom:2px">ACCESS CONTROL</p><h2>需要访问口令</h2><p>服务已设置访问口令，输入后才能管理任务、播放和下载</p></div>
      </div>
      <div class="modal-body">
        <div class="parse-state" style="padding:4px 0 2px">
          <div class="parse-error-icon" style="background:var(--accent-soft);color:var(--accent);border-color:var(--accent-line)">${icon('lock', 'icon icon-lg')}</div>
          <p>${esc(message || '请输入管理员在设置中配置的访问口令。')}</p>
        </div>
        <form id="loginForm" autocomplete="off">
          <div class="field" style="margin-top:10px">
            <label for="loginPassword">访问口令</label>
            <input type="password" id="loginPassword" placeholder="输入访问口令" autocomplete="current-password" maxlength="256" required>
            <small id="loginError" class="text-danger" hidden></small>
          </div>
          <div class="modal-actions">
            <button type="submit" class="btn btn-primary btn-block" id="loginSubmitBtn">${icon('lock')}<span>登录</span></button>
          </div>
        </form>
        <p class="format-note" style="text-align:center">登录成功后会在本浏览器保存 7 天的 HttpOnly 登录 Cookie；命令行也可使用 HTTP Basic（用户名任意）。</p>
      </div>`, { locked: true });
    const form = $('#loginForm');
    form && form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const pw = $('#loginPassword').value;
      const errEl = $('#loginError');
      const btn = $('#loginSubmitBtn');
      if (!pw) { errEl.hidden = false; errEl.textContent = '请输入访问口令'; return; }
      btn.disabled = true; btn.querySelector('span').textContent = '正在验证…'; errEl.hidden = true;
      try {
        await window.MWApi.login(pw);
        closeModal(true);
        toast('登录成功', 'success');
        await initData();
        connectSSE();
        renderRoute();
      } catch (err) {
        errEl.hidden = false;
        errEl.textContent = err.message || '访问口令不正确';
        btn.disabled = false; btn.querySelector('span').textContent = '登录';
        const input = $('#loginPassword'); if (input) { input.select(); input.focus(); }
      }
    });
  }

  // =========================================================================
  // SSE 与全局数据
  // =========================================================================
  function connectSSE() {
    if (state.sseConn) { try { state.sseConn.close(); } catch (_) {} }
    state.sseState = 'connecting';
    renderGlobalStatus();
    state.sseConn = window.MWApi.connectEvents((payload) => {
      handleGlobalEvent(payload);
      window.dispatchEvent(new CustomEvent('mw:task-event', { detail: payload }));
    }, (st) => {
      state.sseState = st === 'open' ? 'open' : 'error';
      renderGlobalStatus();
    });
  }
  function handleGlobalEvent(payload) {
    if (!payload) return;
    const type = payload.type;
    const id = payload.task_id;
    if (type === 'task_update' || type === 'metadata_ready') {
      if (id && payload.data && payload.data.id) {
        setLocalTask(payload.data);
        scheduleDockRender();
      }
      handleTaskViewEvent(payload);
    } else if (type === 'error') {
      if (id) {
        const prev = state.tasks.get(id) || { id };
        const msg = (payload.data && payload.data.message) || '任务出错';
        state.tasks.set(id, Object.assign({}, prev, { state: 'error', desired: 'paused', error: msg, download_speed: 0, upload_speed: 0, eta: null }));
        scheduleDockRender();
      }
      handleTaskViewEvent(payload);
    } else if (type === 'task_removed') {
      if (id) {
        state.tasks.delete(id);
        scheduleDockRender();
        const r = parseRoute();
        if (r.name === 'task' && r.id === id) {
          toast('该任务已被删除', 'warn');
          navigate('/');
        }
      }
    }
  }
  function handleTaskViewEvent(payload) {
    const V = state.taskView;
    if (!V || state.route.name !== 'task' || !V.detail || payload.task_id !== V.taskId) return;
    if (payload.type === 'task_update' && payload.data && payload.data.id) {
      const hadMeta = !!V.detail.has_metadata || (V.detail.files_total || 0) > 0;
      Object.assign(V.detail, payload.data);
      updateSummaryDom();
      if ((!hadMeta && payload.data.has_metadata) || (payload.data.num_files && payload.data.num_files !== (V.detail.files_total || 0) && (V.detail.files_total || 0) === 0)) {
        refreshTaskSilently(true);
      }
    } else if (payload.type === 'metadata_ready') {
      refreshTaskSilently(true);
    } else if (payload.type === 'error' && payload.data) {
      Object.assign(V.detail, { state: 'error', desired: 'paused', error: payload.data.message || '任务出错' });
      updateSummaryDom();
      refreshTaskSilently(false);
    }
  }
  async function loadTasks() {
    try {
      const data = await window.MWApi.get('/api/torrents');
      const list = (data && data.tasks) || [];
      state.tasks.clear();
      list.forEach(t => state.tasks.set(t.id, t));
      renderDock(true);
    } catch (err) {
      if (err.status !== 401) toast(err.message || '加载任务列表失败', 'error');
    }
  }
  async function refreshHealth() {
    try {
      const h = await window.MWApi.get('/api/health');
      state.health = h;
      const meta = $('#footerMeta');
      if (meta) {
        const lt = h.libtorrent_available ? `libtorrent ${h.libtorrent_version || ''}`.trim() : 'libtorrent 不可用';
        const ff = h.tools && h.tools.ffmpeg_available ? 'ffmpeg 就绪' : 'ffmpeg 缺失';
        const fp = h.tools && h.tools.ffprobe_available ? 'ffprobe 就绪' : 'ffprobe 缺失';
        meta.textContent = `${lt} · ${ff} · ${fp}`;
      }
      const sw = $('#sysWarnings');
      if (sw) sw.innerHTML = systemWarningsHtml();
      renderGlobalStatus();
    } catch (_) { /* 健康检查失败不阻塞主流程 */ }
  }
  async function loadSettings() {
    try {
      const data = await window.MWApi.get('/api/settings');
      state.settingsData = data;
      state.settings = data.settings;
      updateInputLimit();
    } catch (err) {
      if (err.status !== 401) { /* 允许在设置未加载时使用默认值 */ }
    }
  }
  async function initData() {
    await Promise.allSettled([loadTasks(), refreshHealth(), loadSettings()]);
    renderDock(true);
    updateInputLimit();
  }

  // =========================================================================
  // 路由渲染
  // =========================================================================
  function renderNotFound() {
    viewEl.innerHTML = `<div class="card not-found"><div class="empty-state"><div class="empty-icon">${icon('search', 'icon icon-lg')}</div><h1 style="font-size:21px;margin-bottom:8px">页面不存在</h1><p>你访问的地址没有对应页面。</p><a class="btn btn-primary" href="#/" style="margin-top:14px">${icon('back')}<span>返回首页</span></a></div></div>`;
  }
  const playerCtx = {
    esc,
    icon,
    fmtBytes,
    fmtClock,
    stateInfo,
    toast,
    navigate,
  };
  function renderRoute() {
    const route = parseRoute();
    state.route = route;
    closeDock();
    // 离开上一个视图：清理任务轮询 / 卸载播放器
    if (state.taskView) {
      if (state.taskView.pollTimer) clearInterval(state.taskView.pollTimer);
      state.taskView = null;
    }
    if (window.MWPlayer) window.MWPlayer.unmount();
    state.activeTaskId = route.name === 'task' || route.name === 'play' ? route.id : null;
    document.title = '磁链云播 · 磁力解析 / 在线播放 / 下载';
    window.scrollTo({ top: 0, behavior: 'auto' });

    if (route.name === 'home') renderHome();
    else if (route.name === 'task') mountTaskView(route.id);
    else if (route.name === 'play') {
      if (!window.MWPlayer) {
        viewEl.innerHTML = `<div class="card not-found"><h1>播放器脚本未加载</h1><p>请刷新页面重试。</p></div>`;
      } else {
        window.MWPlayer.mount(viewEl, {
          taskId: route.id,
          index: route.index,
          ctx: playerCtx,
        });
      }
    } else renderNotFound();
    renderDock();
  }

  // =========================================================================
  // 顶栏 / 任务坞开关
  // =========================================================================
  function bindChrome() {
    const formatsBtn = $('#formatsBtn'); formatsBtn && formatsBtn.addEventListener('click', openFormatsModal);
    const settingsBtn = $('#settingsBtn'); settingsBtn && settingsBtn.addEventListener('click', openSettingsModal);
    const dockToggle = $('#dockToggle'); dockToggle && dockToggle.addEventListener('click', () => { if (state.dockOpen) closeDock(); else openDock(); });
    const dockClose = $('#dockClose'); dockClose && dockClose.addEventListener('click', closeDock);
    const dockBackdrop = $('#dockBackdrop'); dockBackdrop && dockBackdrop.addEventListener('click', closeDock);
    window.addEventListener('mw:unauthorized', (e) => {
      // 登录过期：未配置口令时忽略；已配置则弹出登录
      openLoginModal(e && e.detail ? e.detail.message : undefined);
    });
    window.addEventListener('hashchange', renderRoute);
  }

  // =========================================================================
  // 启动
  // =========================================================================
  async function boot() {
    initTheme();
    bindChrome();
    let status = null;
    try {
      status = await window.MWApi.authStatus();
    } catch (err) {
      if (err.status !== 401) toast(err.message || '无法连接到本地服务', 'error', 5200);
    }
    if (status && status.auth_required && !status.authenticated) {
      renderHome(); // 作为登录后的背景
      openLoginModal();
      state.booted = true;
      return;
    }
    await initData();
    connectSSE();
    if (!state.booted) {
      state.booted = true;
      renderRoute();
    } else {
      renderRoute();
    }
  }

  boot();
})();