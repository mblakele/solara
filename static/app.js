/* solara dashboard client.
 *
 * Two cooperating update paths:
 *
 *  1. Fallback — the server emits a <meta http-equiv="refresh"> plus a
 *     sleep-hint; the JS schedules a visibility-aware full reload. This is
 *     what keeps the page fresh when SSE is unavailable (no JS, old proxy,
 *     load management disabled).
 *
 *  2. Live — EventSource (stream/status resolved against the page path).
 *     Each metrics/load event triggers
 *     a small fragment fetch (`?partial=metrics`, `?partial=load`) and swaps
 *     the section's innerHTML in place. All markup stays server-rendered
 *     (single source of truth in the Jinja templates). Only a fragment that
 *     marks itself SSE-driven (`data-live="1"` — load management enabled)
 *     cancels the reload timer; without a driver the page keeps bouncing
 *     on its own cadence. (Live pages carry no <meta http-equiv="refresh">:
 *     the browser schedules it at parse time and later DOM removal cannot
 *     cancel it, so the server omits it when live.)
 *
 *  Watchdog — a live page has no refresh to fall back on, so every SSE
 *  event stamps lastEventAt and checkSilence() re-arms the reload timer
 *  when the stream goes quiet past silenceLimitMs (device sleep, server
 *  restart, dead proxy). A swapped fragment showing `data-live="0"`
 *  (load management went away across a restart) also drops live mode.
 *  Either way the page self-heals instead of sitting stale.
 *
 *  The metrics fragment also carries a data-freshness strip (`#data-freshness`):
 *  how old the per-second data is, when to expect the next update, and — once
 *  SSE proves live — the `#live-indicator` badge nested inside it. The server
 *  renders age and offsets once; this client ticks them forward per second.
 */
(function () {
  'use strict'

  var defaultMax = 2 * 60 * 1000 // 2 minutes — fallback
  var sleepHintEl = document.getElementById('sleep-hint')
  var sleepHintAtEl = document.getElementById('sleep-hint-at')
  var millisMax = sleepHintEl
    ? Math.max(15 * 1000, (parseFloat(sleepHintEl.dataset.value) || 0) * 1000)
    : defaultMax

  // Validate freshness: if the hint was computed long ago, it may be stale.
  if (sleepHintAtEl) {
    var hintAt = new Date(sleepHintAtEl.dataset.value).getTime()
    var hintAge = Date.now() - hintAt
    if (hintAge > millisMax) {
      console.log('sleep hint stale (age=%dms), using 15s fallback', hintAge)
      millisMax = 15 * 1000
    }
  }

  var reloadTimer = null
  var live = false
  // Last wall-clock time an SSE event arrived (page load counts: the
  // server just rendered). The watchdog compares against this; normal
  // cadence (≤30 s cycles, 60 s idle heartbeats) stays far below the
  // limit of twice the reload horizon with a 90 s floor.
  var lastEventAt = Date.now()
  var silenceLimitMs = Math.max(2 * millisMax, 90 * 1000)

  // One redirect guard for both fragment 401s and SSE error probes, so the
  // two paths cannot race into a reload loop.
  var signinRedirected = false

  function timestamp() {
    return new Date(Date.now()).toLocaleTimeString()
  }

  function log(label, extra) {
    if (window.console && console.log) {
      console.log(label, extra || '', timestamp())
    }
  }

  function reloadIfVisible() {
    if (document.visibilityState === 'hidden') {
      // Reload later — the timer is throttled in background tabs.
      reloadTimer = setTimeout(reloadIfVisible, 1000)
      return
    }
    log('reloading dashboard')
    window.location.reload()
  }

  function scheduleReload() {
    reloadTimer = setTimeout(reloadIfVisible, millisMax)
  }

  // Send the browser to the OIDC signin once, preserving the current page
  // (path and query) as `next`.
  function redirectToSignin() {
    if (signinRedirected) {
      return
    }
    signinRedirected = true
    window.location.href = 'oidc/signin?next=' +
      encodeURIComponent(window.location.pathname + window.location.search)
  }

  // Data-freshness strip (templates/_metrics.html): the server renders the
  // age, next-update offsets, and the mode-aware warn/stale thresholds
  // (constants.py FRESHNESS_{RELOAD,LIVE}_*_SECS); this ticks age forward
  // every second and shifts data-status fresh -> aging -> stale.
  function tickFreshness() {
    var el = document.getElementById('data-freshness')
    if (!el) {
      return
    }
    var lagAtMs = parseInt(el.getAttribute('data-lag-at'), 10)
    if (!isFinite(lagAtMs)) {
      return
    }
    var lag = parseFloat(el.getAttribute('data-lag')) || 0
    var next = parseFloat(el.getAttribute('data-next')) || 0
    var warn = parseFloat(el.getAttribute('data-warn'))
    var stale = parseFloat(el.getAttribute('data-stale'))
    if (!isFinite(warn)) {
      warn = 300
    }
    if (!isFinite(stale)) {
      stale = 420
    }
    var elapsed = Math.max(0, (Date.now() - lagAtMs) / 1000)
    var age = lag + elapsed
    var ageEl = el.querySelector('.freshness__age')
    if (ageEl) {
      ageEl.textContent = Math.round(age) + 's'
    }
    var status = age >= stale ? 'stale' : age >= warn ? 'aging' : 'fresh'
    if (el.getAttribute('data-status') !== status) {
      el.setAttribute('data-status', status)
    }
    var remain = next - elapsed
    var nextEl = el.querySelector('.freshness__next')
    if (nextEl) {
      nextEl.textContent = (remain >= 0 ? Math.ceil(remain) : 0) + 's'
    }
    syncConnection()
  }

  setInterval(tickFreshness, 1000)

  // Silence watchdog: live pages have no meta refresh, so a quiet stream
  // (device sleep, server restart, dead proxy) must re-arm the reload
  // fallback instead of sitting stale.
  setInterval(checkSilence, 10 * 1000)

  function cancelAutoRefresh() {
    var meta = document.querySelector('meta[http-equiv="refresh"]')
    if (meta && meta.parentNode) {
      meta.parentNode.removeChild(meta)
    }
    if (reloadTimer !== null) {
      window.clearTimeout(reloadTimer)
      reloadTimer = null
    }
  }

  document.addEventListener('visibilitychange', function () {
    log('visibilitychange', document.visibilityState)
    if (document.visibilityState === 'visible') {
      // Refresh the tick immediately (intervals are throttled while
      // hidden) and reload at once if SSE died while we were away.
      tickFreshness()
      if (checkSilence()) {
        log('reloading after silent sse')
        window.location.reload()
      }
    }
  })

  window.addEventListener('focus', function () {
    var millis = Date.now() - window.__solaraTimePrev
    log('focus after', millis + 'ms')
    if (checkSilence()) {
      log('reloading after silent sse')
      window.location.reload()
      return
    }
    if (!live && millis > millisMax) {
      log('reloading via focus')
      window.location.reload()
    }
  })
  window.__solaraTimePrev = Date.now()

  // The live badge lives inside the metrics fragment, which is swapped out on
  // every SSE update — so always re-query it and re-apply the connected state.
  function applyLiveBadge() {
    var el = document.getElementById('live-indicator')
    if (el) {
      el.removeAttribute('hidden')
      el.setAttribute('data-state', 'connected')
    }
  }

  function markLive() {
    if (live) {
      return
    }
    live = true
    cancelAutoRefresh()
    applyLiveBadge()
    syncConnection()
    log('live updates active via /stream/status')
  }

  function unlive(reason) {
    if (!live) {
      return
    }
    live = false
    log('sse driver lost, fallback reload rearmed', reason)
    scheduleReload()
    syncConnection()
  }

  function noteEvent() {
    lastEventAt = Date.now()
  }

  function checkSilence() {
    if (live && Date.now() - lastEventAt > silenceLimitMs) {
      unlive('silent sse')
      return true
    }
    return false
  }

  // Mirror fragment freshness onto the header connection dot. The
  // in-fragment strip is a hidden state carrier; this paints the only
  // visible indicator: dot-only when live+fresh, text when troubled
  // (aging/stale data, reload mode, or a silent stream). Never touches
  // data-show-text: the user's tap-to-reveal choice sticks across ticks
  // and swaps.
  function syncConnection() {
    var conn = document.getElementById('connection')
    var strip = document.getElementById('data-freshness')
    if (!conn || !strip) {
      return
    }
    var status = strip.getAttribute('data-status') || 'fresh'
    var driven = strip.getAttribute('data-live') === '1'
    var silent = Date.now() - lastEventAt > silenceLimitMs
    var state = silent ? 'reconnecting' : (!driven ? 'reload' : (status === 'fresh' ? 'live' : status))
    if (conn.getAttribute('data-state') !== state) {
      conn.setAttribute('data-state', state)
    }
    var ageEl = strip.querySelector('.freshness__age')
    var nextEl = strip.querySelector('.freshness__next')
    var age = ageEl ? ageEl.textContent : ''
    var next = nextEl ? nextEl.textContent : ''
    var label = state === 'live' ? 'Live'
      : state === 'reconnecting' ? 'Reconnecting, data age ' + age
      : !driven ? 'Data age ' + age + ', next update in ' + next
      : 'Data age ' + age
    conn.setAttribute('aria-label', label)
    var textEl = document.getElementById('connection-text')
    if (textEl) {
      var key = state + '|' + age + '|' + next + '|' + driven
      if (textEl.getAttribute('data-rendered') !== key) {
        var html = 'data age <b class="connection__age">' + age + '</b>'
        if (!driven) {
          html += ' · next ~<b class="connection__next">' + next + '</b>'
        }
        textEl.innerHTML = html
        textEl.setAttribute('data-rendered', key)
      }
    }
  }

  function swapSection(id, url, selector) {
    window.solaraFetch(url, { headers: { Accept: 'text/html' } })
      .then(function (resp) {
        return resp.ok ? resp.text() : ''
      })
      .then(function (html) {
        var node = document.getElementById(id)
        if (!node) {
          return
        }
        node.innerHTML = html
        // The fresh fragment re-hides the live badge (it is server-rendered
        // hidden), so re-apply the connected state when we're already live.
        if (live) {
          applyLiveBadge()
        }
        // Only switch to live updates once a swap proves the page is
        // SSE-driven ([data-live="1"]): load management is enabled and the
        // background loop keeps pushing events. With load management off,
        // SSE is a one-shot snapshot — keep the server auto-refresh / reload
        // timer alive so the page keeps self-healing.
        if (!live && node.querySelector('[data-live="1"]') && node.querySelector(selector)) {
          markLive()
        }
        // Leaving live mode: the fragment is no longer SSE-driven
        // ([data-live="0"] — load management went away, e.g. disabled
        // across a server restart). Drop live and re-arm the reload timer;
        // a later live fragment re-marks live and cancels it again, so
        // flaps self-correct instead of sticking.
        if (live && node.querySelector('[data-live="0"]')) {
          unlive('fragment left live mode')
        }
        syncConnection()
      })
      .catch(function (err) {
        // Keep the auto-refresh fallback in place.
        log('partial fetch failed', err)
      })
  }

  // Resolve the SSE endpoint against the page path so the dashboard works
  // behind a subpath proxy (e.g. /solara/ -> /solara/stream/status) as well
  // as at the site root (/ -> /stream/status). The index page always lives
  // at the app root directory, so the directory containing the page is the
  // app root.
  function sseUrl() {
    var base = window.location.pathname
    if (base.slice(-1) !== '/') {
      base += '/'
    }
    return base + 'stream/status'
  }

  if (window.EventSource) {
    var source = new EventSource(sseUrl())
    source.addEventListener('initial_metrics', function () {
      noteEvent()
      swapSection('metrics-section', '?partial=metrics', '.forecast')
    })
    source.addEventListener('metrics_update', function () {
      noteEvent()
      swapSection('metrics-section', '?partial=metrics', '.forecast')
    })
    source.addEventListener('initial_load_state', function () {
      noteEvent()
      swapSection('load-management-section', '?partial=load', '.load-management')
    })
    source.addEventListener('load_cycle', function () {
      noteEvent()
      swapSection('load-management-section', '?partial=load', '.load-management')
    })
    // Heartbeats carry no swap but prove the stream is alive; without
    // this a healthy idle stream would trip the silence watchdog.
    source.addEventListener('heartbeat', function () {
      noteEvent()
    })
    // EventSource reconnects automatically. On error, probe the auth state:
    // an expired session returns 401 for the stream, which the browser
    // cannot act on. Redirect only when signin_required is true, so a local
    // read-only session does not bounce. Other transient errors just log
    // and let EventSource retry; a permanently dead stream still trips the
    // silence watchdog above.
    source.onerror = function () {
      log('sse connection error, checking signin state')
      fetch('api/me', { headers: { Accept: 'application/json' } })
        .then(function (resp) {
          return resp.ok ? resp.json() : null
        })
        .then(function (me) {
          if (me && me.signin_required) {
            redirectToSignin()
          }
        })
        .catch(function () { /* transient; EventSource retries */ })
    }
  }

  // Request wrapper: the server gate requires the same-origin fetch
  // marker on every non-read request, and fragment reads need the same
  // 401 handling. Write calls must go through this rather than bare
  // fetch(). On 401 (session expired or anonymous data read) it sends the
  // user to the OIDC signin with the current page as `next`.
  window.solaraFetch = function (url, options) {
    var opts = options || {}
    var headers = {}
    for (var k in (opts.headers || {})) {
      if (Object.prototype.hasOwnProperty.call(opts.headers, k)) {
        headers[k] = opts.headers[k]
      }
    }
    headers['X-Requested-With'] = 'fetch'
    opts.headers = headers
    return fetch(url, opts).then(function (resp) {
      if (resp.status === 401) {
        redirectToSignin()
      }
      return resp
    })
  }

  // Cosmetic auth state for the header sign-in link. Read and write access
  // are separate: can_read reflects the allowlist for data, while can_write
  // also needs the same-origin fetch marker. An authenticated user with no
  // read access sees the signout link, not a signin loop.
  fetch('api/me', { headers: { Accept: 'application/json' } })
    .then(function (resp) {
      return resp.ok ? resp.json() : null
    })
    .then(function (me) {
      var host = document.getElementById('auth-state')
      var link = document.getElementById('auth-link')
      if (!host || !link) {
        return
      }
      host.removeAttribute('hidden')
      if (me && me.can_write) {
        link.textContent = 'Sign out'
        link.href = 'oidc/signout'
      } else if (me && me.can_read) {
        link.textContent = 'Signed in (read-only)'
        link.href = 'oidc/signout'
      } else if (me && me.authenticated) {
        link.textContent = 'Signed in (no access)'
        link.href = 'oidc/signout'
      } else {
        link.textContent = 'Sign in'
        link.href = 'oidc/signin?next='
          + encodeURIComponent(window.location.pathname + window.location.search)
      }
    })
    .catch(function () { /* keep the server-rendered hidden state */ })

  // Tapping the connection dot reveals/hides the age text when the
  // indicator is otherwise dot-only (live+fresh). Pure display toggle on
  // #connection (a <button>, so tap and keyboard come free).
  var connToggle = document.getElementById('connection')
  if (connToggle) {
    connToggle.addEventListener('click', function () {
      var shown = connToggle.getAttribute('data-show-text') === 'true'
      connToggle.setAttribute('data-show-text', shown ? 'false' : 'true')
      connToggle.setAttribute('aria-expanded', shown ? 'false' : 'true')
    })
  }

  // Hamburger menu: collapse after a link, an outside click, or Escape.
  // <details> handles the open/close toggle itself; this only adds the
  // dismiss affordances users expect from a menu.
  var appMenu = document.querySelector('.app-bar__menu')
  if (appMenu) {
    var closeMenu = function () { appMenu.removeAttribute('open') }
    appMenu.addEventListener('click', function (ev) {
      if (ev.target.closest && ev.target.closest('a')) { closeMenu() }
    })
    document.addEventListener('click', function (ev) {
      if (appMenu.hasAttribute('open') && !appMenu.contains(ev.target)) {
        closeMenu()
      }
    })
    document.addEventListener('keydown', function (ev) {
      if (ev.key === 'Escape' && appMenu.hasAttribute('open')) {
        closeMenu()
        var toggle = appMenu.querySelector('summary')
        if (toggle) { toggle.focus() }
      }
    })
  }

  syncConnection()
  scheduleReload()
})()