/* REST / SSE 客户端封装：统一错误结构 {code, message} 与 401 登录事件。 */
(function () {
  'use strict';

  class ApiError extends Error {
    constructor(status, code, message) {
      super(message || '请求失败');
      this.name = 'ApiError';
      this.status = status;
      this.code = code || 'REQUEST_FAILED';
    }
  }

  async function request(path, options = {}) {
    const init = {
      method: options.method || 'GET',
      credentials: 'same-origin',
      headers: Object.assign({ Accept: 'application/json' }, options.headers || {}),
      signal: options.signal,
    };
    if (options.body !== undefined) {
      if (options.body instanceof FormData) {
        init.body = options.body;
      } else {
        init.headers['Content-Type'] = 'application/json';
        init.body = JSON.stringify(options.body);
      }
    }
    let response;
    try {
      response = await fetch(path, init);
    } catch (err) {
      if (err && err.name === 'AbortError') throw err;
      throw new ApiError(0, 'NETWORK_ERROR', '无法连接到本地服务，请确认服务仍在运行后重试。');
    }
    const contentType = response.headers.get('content-type') || '';
    let payload = null;
    if (contentType.includes('application/json')) {
      try { payload = await response.json(); } catch (_) { payload = null; }
    } else {
      try { payload = await response.text(); } catch (_) { payload = ''; }
    }
    if (!response.ok) {
      const code = (payload && payload.code) || `HTTP_${response.status}`;
      const message = (payload && payload.message) || defaultMessage(response.status);
      if (response.status === 401) {
        window.dispatchEvent(new CustomEvent('mw:unauthorized', { detail: { message } }));
      }
      throw new ApiError(response.status, code, message);
    }
    return payload;
  }

  function defaultMessage(status) {
    const map = {
      400: '请求参数不合法', 401: '需要登录', 403: '没有权限', 404: '资源不存在',
      409: '当前状态下无法执行该操作', 413: '内容过大', 416: '请求范围不合法',
      422: '无法处理该请求', 425: '数据尚未准备好，请稍后重试', 429: '操作过于频繁，请稍后重试',
      500: '服务器内部错误', 503: '服务依赖不可用',
    };
    return map[status] || `请求失败（HTTP ${status}）`;
  }

  const api = {
    ApiError,
    request,
    get(path, options = {}) { return request(path, Object.assign({}, options, { method: 'GET' })); },
    post(path, body, options = {}) { return request(path, Object.assign({}, options, { method: 'POST', body: body === undefined ? {} : body })); },
    put(path, body, options = {}) { return request(path, Object.assign({}, options, { method: 'PUT', body })); },
    upload(path, formData, options = {}) { return request(path, Object.assign({}, options, { method: 'POST', body: formData })); },
    login(password) { return request('/api/auth/login', { method: 'POST', body: { password } }); },
    logout() { return request('/api/auth/logout', { method: 'POST', body: {} }); },
    authStatus() { return request('/api/auth/status', { method: 'GET' }); },

    /**
     * 连接全局 SSE。后台线程每 500ms 最多聚合推送一次，前端通过回调更新任务队列。
     * 返回 { close(), reconnect() }；EventSource 自身也会自动重连。
     */
    connectEvents(onEvent, onState) {
      let source = null;
      let closed = false;
      const types = ['hello', 'task_update', 'metadata_ready', 'error', 'task_removed', 'transcode_progress'];
      function open() {
        if (closed) return;
        if (source) { try { source.close(); } catch (_) {} }
        source = new EventSource('/api/events');
        source.onopen = () => { if (onState) onState('open'); };
        source.onerror = () => { if (onState) onState('error'); };
        types.forEach((type) => {
          source.addEventListener(type, (event) => {
            let payload = null;
            try { payload = JSON.parse(event.data); } catch (_) { return; }
            if (payload) onEvent(payload);
          });
        });
      }
      open();
      return {
        close() {
          closed = true;
          if (source) { try { source.close(); } catch (_) {} source = null; }
        },
        reconnect() { if (!closed) open(); },
      };
    },
  };

  window.MWApi = api;
})();