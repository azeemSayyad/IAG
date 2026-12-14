;;(function () {
  'use strict';

  var isFile = location.protocol === 'file:';
  var isLocal = isFile || location.hostname === 'localhost' || location.hostname === '127.0.0.1';
  var isDirectFrontend = location.port === '13000';
  var localApiUrl = isFile
    ? 'http://127.0.0.1:18000'
    : (isDirectFrontend ? location.protocol + '//' + location.hostname + ':18000' : '');
  var API_URL =
    window.LAUNCHPAD_API_URL ||
    (isLocal ? localApiUrl : (localStorage.getItem('ebApiUrl') || location.origin));

  // In-flight GET dedup map + response cache with TTL
  var inFlight = {};
  var responseCache = {};
  var CACHE_TTL = 30000; // 30 seconds

  function cacheKey(url) {
    return url;
  }

  function getCached(url) {
    var key = cacheKey(url);
    var entry = responseCache[key];
    if (entry && Date.now() - entry.ts < CACHE_TTL) {
      return entry.data;
    }
    delete responseCache[key];
    return null;
  }

  // Bumped on every successful write. A GET that started BEFORE a write may
  // carry the old data, so it is not cached (see api.get).
  var cacheGen = 0;

  function setCached(url, data, gen) {
    if (gen !== cacheGen) return;
    responseCache[cacheKey(url)] = { data: data, ts: Date.now() };
  }

  // Any write (POST / PATCH / DELETE / upload) changes data, so the cached GETs
  // are stale: drop them, or a list reloaded right after e.g. removing a user
  // would still show that user for up to CACHE_TTL.
  function invalidating(p) {
    return p.then(function (data) {
      responseCache = {};
      inFlight = {};
      cacheGen++;
      return data;
    });
  }

  var api = {
    get: function (path, params) {
      var url = API_URL + '/api/v1' + path;
      if (params) {
        var qs = Object.keys(params)
          .filter(function (k) { return params[k] !== undefined && params[k] !== null; })
          .map(function (k) { return encodeURIComponent(k) + '=' + encodeURIComponent(params[k]); })
          .join('&');
        if (qs) url += '?' + qs;
      }
      // Check cache first
      var cached = getCached(url);
      if (cached) return Promise.resolve(cached);
      // Deduplicate in-flight GETs
      if (inFlight[url]) return inFlight[url];
      var gen = cacheGen;
      var p = makeRequest('GET', url).then(function(data){
        setCached(url, data, gen);
        delete inFlight[url];
        return data;
      }).catch(function(err){
        delete inFlight[url];
        throw err;
      });
      inFlight[url] = p;
      return p;
    },

    post: function (path, body) {
      return invalidating(makeRequest('POST', API_URL + '/api/v1' + path, body));
    },

    patch: function (path, body) {
      return invalidating(makeRequest('PATCH', API_URL + '/api/v1' + path, body));
    },

    del: function (path) {
      return invalidating(makeRequest('DELETE', API_URL + '/api/v1' + path));
    },

    // Invalidate the GET response cache so the next reads fetch fresh data.
    // Called automatically when realtime events arrive (see emitRealtimeEvent)
    // so live updates never render stale cached responses.
    clearCache: function () {
      responseCache = {};
    },

    upload: function (path, formData) {
      return invalidating(makeUpload(API_URL + '/api/v1' + path, formData));
    },
  };

  function getTokens() {
    return {
      access_token: localStorage.getItem('access_token'),
      refresh_token: localStorage.getItem('refresh_token'),
    };
  }

  function setTokens(access, refresh) {
    if (access) localStorage.setItem('access_token', access);
    if (refresh) localStorage.setItem('refresh_token', refresh);
  }

  function clearTokens() {
    localStorage.removeItem('access_token');
    localStorage.removeItem('refresh_token');
    // Also drop the cached role so stale agent/admin state can't drive
    // role-specific logic (e.g. the agent lead poll) after a session is lost.
    try { localStorage.removeItem('ebRole'); } catch (e) {}
  }

  // Bounce an unauthenticated request back to login — but NEVER when we're
  // already on the login page, otherwise a failed auth call there reloads it
  // forever (the infinite-refresh loop).
  function redirectToLogin() {
    try {
      if ((location.pathname || '').toLowerCase().indexOf('/login') !== -1) return;
    } catch (e) {}
    window.location.href = '/login.html';
  }

  // Two kinds of refresh failure, and only ONE of them ends the session:
  //   sessionLost — the server REJECTED the refresh token (401/403) or there
  //                 is none: the 7-day session really is over → login page.
  //   transient   — anything else: a 5xx / 502 while the API restarts or
  //                 redeploys, a 429, a dropped connection. The tokens are
  //                 still perfectly good, so they are KEPT and the caller just
  //                 sees a failed request; the next request retries the refresh.
  // Before this split every non-OK refresh (including a 502 during a Railway
  // restart) wiped the tokens and threw the user out to login. Agents and head
  // managers were hit far more than admins simply because their pages poll
  // (queue offer every 6s, inbox badge, notifications) and they navigate more —
  // so a restart or blip was far more likely to land on one of their requests
  // right after the access token had aged out.
  function sessionLostError(msg) {
    var e = new Error(msg || 'Session expired');
    e.status = 401;
    e.sessionLost = true;
    return e;
  }
  function transientError(msg) {
    var e = new Error(msg || 'Could not refresh the session — please try again');
    e.transient = true;
    return e;
  }

  // ONE refresh at a time. A page load fires many requests in parallel; when
  // the access token has aged out they ALL 401 at once, and each used to start
  // its own POST /auth/refresh (7+ per page load). They now share a single
  // in-flight refresh and simply await its result.
  var refreshInFlight = null;

  function refreshAccessToken() {
    if (refreshInFlight) return refreshInFlight;
    var tokens = getTokens();
    if (!tokens.refresh_token) return Promise.reject(sessionLostError('Unauthorized'));
    refreshInFlight = fetch(API_URL + '/api/v1/auth/refresh', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ refresh_token: tokens.refresh_token }),
    }).then(function (refreshRes) {
      if (refreshRes.ok) {
        return refreshRes.json().then(function (data) {
          if (!data || !data.access_token) throw transientError('Refresh returned no token');
          setTokens(data.access_token, data.refresh_token);
          return data.access_token;
        }, function () { throw transientError('Refresh returned an unreadable response'); });
      }
      if (refreshRes.status === 401 || refreshRes.status === 403) throw sessionLostError('Session expired');
      throw transientError('Refresh failed (' + refreshRes.status + ')');
    }, function () {
      throw transientError('Refresh failed (network)');
    }).finally(function () { refreshInFlight = null; });
    return refreshInFlight;
  }

  function handleRefresh(url, method, headers, body) {
    // A request that was already in flight when another one refreshed the token
    // comes back 401 carrying the OLD token. Nothing is wrong with the session —
    // it just missed the swap. Replay it with the current token instead of
    // starting a second refresh (this is what kept an extra POST /auth/refresh
    // trailing every page load).
    var used = (headers['Authorization'] || '').replace(/^Bearer /, '');
    var currentToken = getTokens().access_token;
    if (currentToken && used && currentToken !== used) {
      headers['Authorization'] = 'Bearer ' + currentToken;
      return fetch(url, { method: method, headers: headers, body: body });
    }
    return refreshAccessToken().then(function (accessToken) {
      headers['Authorization'] = 'Bearer ' + accessToken;
      return fetch(url, { method: method, headers: headers, body: body });
    }, function (err) {
      if (err && err.sessionLost) {
        clearTokens();
        redirectToLogin();
      }
      throw err;
    });
  }

  // Auth endpoints must NOT trigger the refresh-then-redirect flow: a 401 here
  // means "bad credentials / expired reset", not "session expired". Let it fall
  // through to a normal thrown error so the login page can show a clear message
  // instead of reloading (which looks like the page "refreshing" on bad login).
  function isAuthEndpoint(url) {
    return /\/auth\/(login|refresh|password-reset|mfa)/.test(url || '');
  }

  function parseBody(res) {
    // Never assume JSON: a 502 from the edge while the API restarts is an HTML
    // page, and an empty 200 body is valid. A parse failure must not masquerade
    // as a session problem.
    return res.text().then(function (text) {
      if (!text) return null;
      try { return JSON.parse(text); } catch (e) { return null; }
    }, function () { return null; });
  }

  function handleResponse(res, url, method, headers, body, retried) {
    if (res.status === 204) return null;
    // Refresh + replay exactly once. A 401 on the replay (with a token the
    // server itself just minted) is that endpoint's own verdict, not a dead
    // session — surface it as an error instead of refreshing forever.
    if (res.status === 401 && !isAuthEndpoint(url) && !retried) {
      return handleRefresh(url, method, headers, body).then(function (retryRes) {
        return handleResponse(retryRes, url, method, headers, body, true);
      });
    }
    return parseBody(res).then(function (data) {
      if (!res.ok) {
        var detail = data && (data.detail || data.message);
        var msg = typeof detail === 'string' ? detail
          : (detail ? JSON.stringify(detail) : ('Request failed (' + res.status + ')'));
        var err = new Error(msg);
        err.status = res.status;
        err.data = data || {};
        throw err;
      }
      return data;
    });
  }

  function makeRequest(method, url, body) {
    var tokens = getTokens();
    var headers = { 'Content-Type': 'application/json' };
    if (tokens.access_token) {
      headers['Authorization'] = 'Bearer ' + tokens.access_token;
    }

    var opts = {
      method: method,
      headers: headers,
    };
    if (body) opts.body = JSON.stringify(body);

    return fetch(url, opts).then(function (res) {
      return handleResponse(res, url, method, headers, opts.body);
    });
  }

  function makeUpload(url, formData) {
    var tokens = getTokens();
    var headers = {};
    if (tokens.access_token) {
      headers['Authorization'] = 'Bearer ' + tokens.access_token;
    }

    var opts = {
      method: 'POST',
      headers: headers,
      body: formData,
    };

    return fetch(url, opts).then(function (res) {
      return handleResponse(res, url, 'POST', headers, formData);
    });
  }

  window.__ebAPI = api;
  window.__ebAPI.baseUrl = API_URL;
  try {
    document.documentElement.setAttribute('data-eb-api', 'ready');
  } catch(e) {}

  var realtime = {
    socket: null,
    loading: false,
    connected: false,
    connect: connectRealtime,
    disconnect: disconnectRealtime,
  };
  window.__ebRealtime = realtime;
  try {
    document.documentElement.setAttribute('data-eb-realtime', 'ready');
  } catch(e) {}

  function emitRealtimeEvent(name, detail) {
    try {
      // Data changed somewhere — drop the GET cache so realtime-triggered
      // reloads fetch fresh data instead of a stale cached response.
      if (name !== 'connected' && name !== 'connect') { responseCache = {}; }
    } catch(e) {}
    try {
      window.dispatchEvent(new CustomEvent('launchpad:realtime', {
        detail: { type: name, data: detail || {} },
      }));
      window.dispatchEvent(new CustomEvent('launchpad:realtime:' + name, {
        detail: detail || {},
      }));
    } catch(e) {}
  }

  function loadSocketClient() {
    if (window.io) return Promise.resolve();
    if (window.__ebSocketClientPromise) return window.__ebSocketClientPromise;
    window.__ebSocketClientPromise = new Promise(function(resolve, reject) {
      var script = document.createElement('script');
      script.src = 'vendor/socket.io.min.js';
      script.async = true;
      script.onload = function(){ resolve(); };
      script.onerror = function(){ reject(new Error('Socket.IO client failed to load')); };
      document.head.appendChild(script);
    });
    return window.__ebSocketClientPromise;
  }

  function connectRealtime() {
    var tokens = getTokens();
    if (!tokens.access_token || realtime.loading || realtime.socket) return;
    realtime.loading = true;
    loadSocketClient().then(function() {
      if (!window.io || realtime.socket) return;
      var socket = window.io(API_URL, {
        path: '/socket.io',
        transports: ['websocket', 'polling'],
        // A callback, not a literal: socket.io re-runs it on every reconnect,
        // so a reconnect after the access token was refreshed presents the
        // NEW token instead of the expired one captured at page load.
        auth: function (cb) { cb({ token: getTokens().access_token }); },
        reconnection: true,
        reconnectionAttempts: 10,
        reconnectionDelay: 1000,
        reconnectionDelayMax: 10000,
      });
      realtime.socket = socket;
      [
        'connected',
        'notification',
        'booking_created',
        'booking_cancelled',
        'lead_created',
        'lead_updated',
        'lead_replied',
        'engage_cloud_inbound_processed',
        'conversation_message_created',
        'appointment_created',
        'call_now_request',
        'appointment_disposition_saved',
        'message_delivery_updated',
        'appointment_updated',
        'dashboard_updated',
        'analytics_updated',
        'state_license_created',
        'state_license_updated',
        'carrier_appointment_created',
        'carrier_appointment_updated',
        'carrier_appointments_imported',
        'deal_approved',
        'deal_not_approved',
        'appointment_expiring',
        'appointment_expired',
        'compliance_event_created',
        'compliance_event_resolved',
        'compliance_scan_completed',
        // SMS queue — so the lead popup + alerts work on every portal page,
        // not only inside the standalone /sms app.
        'sms:lead_assigned',
        'sms:new_message',
        'sms:queue_updated',
        'sms:ping',
        // In-app admin↔agent direct messaging (Inbox / Admin Inbox).
        'inapp_message',
      ].forEach(function(eventName) {
        socket.on(eventName, function(data) {
          emitRealtimeEvent(eventName, data);
        });
      });
      socket.on('connect', function() {
        realtime.connected = true;
        emitRealtimeEvent('socket_connected', { id: socket.id });
      });
      socket.on('disconnect', function(reason) {
        realtime.connected = false;
        emitRealtimeEvent('socket_disconnected', { reason: reason });
      });
      socket.on('connect_error', function(error) {
        realtime.connected = false;
        emitRealtimeEvent('socket_error', { message: error && error.message ? error.message : 'Connection failed' });
      });
    }).catch(function(err) {
      emitRealtimeEvent('socket_error', { message: err.message });
    }).finally(function() {
      realtime.loading = false;
    });
  }

  function disconnectRealtime() {
    if (realtime.socket) {
      realtime.socket.disconnect();
      realtime.socket = null;
    }
    realtime.connected = false;
  }

  if (getTokens().access_token) {
    connectRealtime();
  }
  window.addEventListener('storage', function(evt) {
    if (evt.key !== 'access_token') return;
    // Token REMOVED in another tab (logout / session lost): drop the socket.
    // Token REFRESHED in another tab: the live socket is still authenticated
    // (the server checked it at handshake) and the auth callback above hands
    // the new token to any future reconnect — no need to tear it down.
    if (!evt.newValue) { disconnectRealtime(); return; }
    if (!realtime.socket) connectRealtime();
  });

  // Draft backup helpers — persists wizard draft to the API for recovery
  var draftTimer = null;
  window.__ebSaveDraft = function(key, data) {
    try {
      var payload = { draft_key: key, draft_data: data, updated_at: new Date().toISOString() };
      api.post('/leads/draft', payload).catch(function(){ /* silent — fallback is sessionStorage */ });
    } catch(e) {}
  };
  window.__ebLoadDraft = function(key) {
    return api.get('/leads/draft?key=' + encodeURIComponent(key)).then(function(res){
      if (res && res.draft_data) {
        try { return typeof res.draft_data === 'string' ? JSON.parse(res.draft_data) : res.draft_data; }
        catch(e) { return res.draft_data; }
      }
      return null;
    }).catch(function(){ return null; });
  };
  window.__ebAutoSaveDraft = function(key, getDataFn, intervalMs) {
    if (draftTimer) clearInterval(draftTimer);
    intervalMs = intervalMs || 30000; // default 30s
    draftTimer = setInterval(function(){
      try {
        var data = typeof getDataFn === 'function' ? getDataFn() : getDataFn;
        if (data) window.__ebSaveDraft(key, data);
      } catch(e) {}
    }, intervalMs);
  };
  window.__ebStopAutoSave = function() {
    if (draftTimer) { clearInterval(draftTimer); draftTimer = null; }
  };
})();
