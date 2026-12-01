# Security Review

Date: 2026-11-08
Revised: 2026-11-09 (second pass)
Reviewer: Crouton Alpha (automated review); second pass by Hermes Agent
Scope: `/workspace/mblakele-solara` (Solara)
Authentication exists: data reads and writes are gated by OIDC (see `docs/AUTH.md`). No RCE was found, and no direct unauthenticated load-control route exists. The Tesla OAuth token write in M1 was an unauthenticated write to the Tesla control credential; it is now gated by an owner allowlist and a one-time initiation token.

## Attack surface

All endpoints are GET and read-only except Tesla OAuth token write. No POST/control route exists; plugs and Tesla only change via the background load-manager loop.

- `/` — HTML/JSON dashboard + per-second energy telemetry (`app.py:729`), load-management state
- `/health` — component health (`app.py:1145`)
- `/api/v1/tou` — Time-of-Use history, up to 366 days (`app.py:1156`)
- `/api/v1/load/status` — device states, pending effects (`app.py:1544`)
- `/api/v1/metrics` — cycle counters (`app.py:1119`)
- `/stream/status` — SSE stream of the above (`app.py:1634`, `sse_event.py`)
- `/api/v1/tesla/auth/initiate`, `/callback`, `/api/v1/tesla/status` — Tesla Fleet OAuth (`tesla_oauth.py`)

## Medium

### M1 — Unauthenticated Tesla OAuth can replace the deployment's Tesla credentials

Severity: Low after the 2026-11-09 fix.

- `/api/v1/tesla/auth/initiate` (`tesla_oauth.py`) previously had no auth;
  anyone on the network could get a login URL and a state entry.
- `/callback` (`tesla_oauth.py`) validates `state`
  (`secrets.token_urlsafe(32)`, 10-minute expiry, prune in
  `prune_expired_oauth_states`), then exchanges `code` and writes
  `.tesla-tokens.json` via `save_tesla_tokens`.
- Impact: an attacker who completes the flow with their own Tesla account
  replaces the deployment's OAuth credentials and breaks the owner's Tesla
  control (denial of service). It does not rebind the deployment to the
  attacker's car: the target vehicle comes from `TESLA_VEHICLE_ID`
  (`config_loader.py`, `load_controllers.py`), not from the OAuth account.
- The state token is global, not bound to a browser session. It prevents
  forged callbacks only.

Resolution (2026-11-09):

1. **Owner email allowlist.** `TESLA_OWNER_EMAILS` is a comma-separated,
   casefolded, exact-match list. The callback calls `api.user.me()` on the
   verified TLS session, compares the returned email, and rejects a mismatch
   with `403` before `save_tesla_tokens()`. An empty list rejects every
   account. The CLI flow (`--tesla-auth-cli`) enforces the same check.
2. **One-time initiation token.** `--tesla-auth-url` creates
   `secrets.token_urlsafe(32)` with a 10-minute TTL and stores only its
   SHA-256 hash in `.tesla-auth-token.json`. `/initiate` consumes the token
   atomically; missing, expired, mismatched, or reused tokens return `403`.
   The file is gitignored and project-root relative.

Residual risks:

- **Token in URL.** The initiation token can reach access logs and browser
  history. It is one-time and short-lived, and the app does not log the full
  URL.
- **Shared local file.** The token lock covers one process only. The CLI and
  the server must share the project directory for the handoff.
- `/initiate` still leaks `authenticated` and token expiry. `/callback` still
  places `code`/`state` in GET URLs, which proxies and browser history can
  log, and reflects `str(e)` on 500 (escaped). Keep those routes on a trusted
  network or behind reverse-proxy auth.

### M3 — Unauthenticated MQTT telemetry drives control decisions

Severity: Low in the documented setup (broker bound to loopback); Medium if `MQTT_HOST` points at a broker reachable by untrusted hosts.

- `start_mqtt_subscriber` (`mqtt_telemetry.py:273`): `mqtt.Client()` with no username/password/TLS, `client.connect(host, port)`, subscribes `{topic_base}/#`. Defaults `MQTT_HOST=localhost:1883` (`config.py:489`, `env.example`).
- The subscriber starts only when `LOAD_TESLA_CONTROLLER=real` (`app.py:1888-1889`). The documented broker binds to loopback (`docs/tesla-fleet-telemetry-setup.md:133-137`, `fleet-telemetry/compose.yaml.example:5`).
- `on_message` (`mqtt_telemetry.py:183`): trusts the last topic segment as field, `json.loads` with no size limit, stores arbitrary keys in `_telemetry_state`.
- `tesla_state_from_snapshot` (`mqtt_telemetry.py:421`) and `_compute_at_home` (`mqtt_telemetry.py:537`) use `Location` / `ChargeState` / `ChargeAmps` / `DetailedChargeState` to decide `at_home` and charging/amps.
- Impact: anyone who can publish to the broker (or spoof if the broker port is exposed) forges presence/charge state and influences plug/Tesla decisions.
- Mitigation: bind broker to loopback/docker network only, enable MQTT auth + TLS, whitelist expected fields, cap payload size, ignore unknown fields.

### M4 — Unauthenticated resource exhaustion: TOU + SSE

Severity: Medium; High for availability on a public deployment.

- TOU: `tou()` (`app.py:1156`), `_validate_dates` (`app.py:611`) caps to 366 days; `TOUReporter.fetch_usage_data` (`tou_reporter.py:114`) chunks 7 days at a time calling the Emporia API, and builds one dict per 15-minute period (~35k entries for 366 days). Budget 45s (`app.py:494`), 4-worker pool (`app.py:499`).
- SSE: `stream_status` (`app.py:1634`) + `SSEBroadcaster` (`sse_event.py:20`): each active connection holds a gthread thread indefinitely. The 64-deep queue is bounded and slow clients are evicted when it fills (`sse_event.py:105-113`); `close_all()` wakes them on shutdown (`sse_event.py:61-65`); the unbounded resource is the worker thread held by a client that keeps reading. Docs example runs `--threads=4`.
- No read rate limit or per-IP limit exists on TOU/SSE (the auth endpoints are rate-limited; see M5). An attacker can hold the TOU pool, burn Emporia API quota, or open many SSE connections to starve the worker pool.
- Mitigation: rate-limit `/api/v1/tou` and `/stream/status`, cap `details` / payload size, add per-IP SSE connection cap, or enforce concurrency limits at the reverse proxy.

### M5 — Public deployment exposes private energy and occupancy data

Moved to Resolved (mitigated 2026-11-09): data reads now require an
allowlisted OIDC session when `OIDC_ISSUER` is set, and loopback-only
anonymous reads when it is unset. `/health` remains public and still
exposes component state (error counts/types, MQTT/cache state), so keep
energy and credential data out of it. See the resolved entry below.

### M6 — `PROXY_TRUSTED_HOPS` lets a remote client spoof the loopback exception (mitigated 2026-11-10)

Severity: Medium when `OIDC_ISSUER` is unset; not applicable when OIDC is enabled.

- `create_app()` wraps the WSGI app in `ProxyFix(x_for=hops, x_proto=hops, x_host=hops)` when `PROXY_TRUSTED_HOPS > 0` (`app.py:2026-2032`).
- `_local_anonymous_read_allowed()` (`oidc_auth.py:213-224`) allows anonymous reads only when both `request.remote_addr` and the request hostname are loopback. ProxyFix replaces `REMOTE_ADDR` with `X-Forwarded-For` and `HTTP_HOST` with `X-Forwarded-Host`, taking the rightmost value, so a client that can reach the app directly controls both.
- Verified with a hand-built WSGI request (peer `203.0.113.5`, `PROXY_TRUSTED_HOPS=1`, `OIDC_ISSUER` unset): with `X-Forwarded-For: 127.0.0.1` and `X-Forwarded-Host: localhost`, `/api/v1/metrics` and `/api/v1/tesla/status` return `200` and `/` passes the read gate; the same request without those headers returns `503`. Either header alone is not enough.

Resolution (2026-11-10):

- **Unsafe combination is refused.** `create_app()` raises `RuntimeError`
  when `PROXY_TRUSTED_HOPS > 0` and `OIDC_ISSUER` is unset. A deployment
  can no longer trust forwarded headers while the loopback exception is
  still in force.
- **Safe use warns.** With OIDC enabled and hops > 0, startup logs a
  warning naming the trusted hop count and reminding the operator that
  the proxy must overwrite or append `X-Forwarded-For/Proto/Host/Prefix`.
- **Default is safe.** `PROXY_TRUSTED_HOPS=0` with OIDC unset keeps
  anonymous reads on loopback only. The gunicorn default bind is
  `127.0.0.1:8000`, so the default deployment matches that exception.

#### Configuration safety matrix

`N` is the real number of trusted proxies. `PROXY_TRUSTED_HOPS` is a
count, not a boolean; use the exact value, never a larger one.

| `OIDC_ISSUER` | `PROXY_TRUSTED_HOPS` | Proxy and bind | Read gate | Verdict |
|---|---|---|---|---|
| unset | `0` | gunicorn on `127.0.0.1` | Anonymous loopback only; remote reads `503` | **Safe default.** Local development only. |
| unset | `0` | Direct `0.0.0.0` bind | Remote reads `503`; no TLS | Safe for data by fail-closed, but the admin surface is exposed. Do not use publicly. |
| unset | `> 0` | Any | Spoofable loopback exception | **Unsafe. Startup now fails.** |
| set + non-empty `OIDC_ALLOWED_SUB` | `0` | TLS proxy in front, app on loopback | Allowlisted session only; loopback exception off | Data-safe. The app sees the proxy as the client, so auth rate limiting is shared. Set hops to `N` for the real client address. |
| set + non-empty allowlist | `N` | `N` proxies, each appends or overwrites the four headers; app on loopback | Allowlisted session only | **Safe.** Keep the app unreachable except through the first proxy. |
| set + non-empty allowlist | `> N` | Any | Session still required | **Unsafe.** An extra trusted hop lets a client supply the selected `X-Forwarded-*` value. Affects audit state, rate-limit keys, and host/proto. |
| set + non-empty allowlist | `N` | Proxy passes the client `X-Forwarded-For` unchanged | Session still required | **Unsafe.** The rightmost value can be client supplied. Append `$remote_addr`, never forward `$http_x_forwarded_for` alone. |
| set + empty `OIDC_ALLOWED_SUB` | any | Any | Every read and write denied | Safe by fail-closed, but unusable. Bootstrap the allowlist first. |

Safe nginx directives for one trusted proxy (`PROXY_TRUSTED_HOPS=1`):

```nginx
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header X-Forwarded-Host $host;
proxy_set_header X-Forwarded-Prefix /solara;  # only for a subpath mount
```

`$proxy_add_x_forwarded_for` appends the peer address. Do not replace it
with `$http_x_forwarded_for`, which copies a client-controlled header.
For more than one proxy, every hop must append, and `N` must equal the
number of such hops.

Residual risk: Low. The app cannot verify that the header chain really
came from `N` trusted proxies. The operator must keep the direct app
port private and keep `N` exact. OIDC remains the primary read gate; the
loopback exception is a development convenience.


## Resolved

### M2 — TLS verification for Tesla Fleet API (resolved 2026-11-09)

The runtime vehicle-command proxy was removed. `TESLA_VEHICLE_COMMAND_PROXY_URL`
is no longer read by `Config`, `load_tesla_config()`, or `TeslaConfig`, so the
serving process cannot route Tesla calls through a proxy or change TLS
verification. `_get_session()` takes only an `SSLContext` or `True`; no path
disables verification.

Provisioning (`--provision-fleet-telemetry`) now requires
`--tesla-vehicle-command-proxy`. It uses one verified `SSLContext` for both
Tesla OAuth and the proxy: system roots by default, plus
`--tesla-vehicle-command-proxy-ca` for a private proxy CA. A plain `http://`
loopback proxy leaves Tesla HTTPS verification on.

Residual risk: Low. The proxy URL appears in the provisioning process argument
list, visible to local process inspection. Do not embed credentials in the URL.

### M5 — Public deployment exposes private energy and occupancy data (mitigated 2026-11-09)

Data reads (`/`, `/api/v1/tou`, `/api/v1/load/status`,
`/api/v1/metrics`, `/api/v1/tesla/status`, `/stream/status`) now
require an allowlisted OIDC session (`_can_access()` on the `(iss, sub)`
allowlist in `oidc_auth.py`) whenever `OIDC_ISSUER` is set; anonymous
reads are loopback-only when it is unset, and non-loopback anonymous
reads fail closed with `503`. `FLASK_SECRET_KEY` is mandatory with
OIDC (no fixed fallback key), the callback uses Authlib's validated
`token["userinfo"]` without re-parsing, the issuer must be `https`
except for loopback, and `/oidc/signin` + `/oidc/callback` are
rate-limited per IP (20/60s in-process).

Residual risks:

- **Loopback exception.** Safe only when the WSGI server reports the
  real peer address and host. A proxy that rewrites both to loopback
  could weaken it; OIDC must be enabled behind a proxy. With
  `PROXY_TRUSTED_HOPS > 0` the forwarded headers are trusted, so a
  directly reachable client can spoof them — see M6.
- **Per-process rate limit.** Gunicorn workers each keep their own
  window; add a shared proxy-level limit for multi-worker deployments.
- **`/health` remains public.** It exposes component state (error
  counts/types, MQTT/cache state). Do not add energy or credential
  data to it.
- **CSRF depends on the custom header.** Writes require
  `X-Requested-With: fetch` plus `SameSite=Lax`; a permissive CORS
  policy would break that control. No CSRF token exists.
- **M4 remains.** `/api/v1/tou` and `/stream/status` have no read rate
  limit; an authenticated or loopback caller can still exhaust the
  TOU pool or hold SSE threads.

### L1 — Upstream error body leaked by `tou()` (resolved 2026-11-09)

`tou()` now logs the Emporia response body server-side and returns only the
generic 500 message `Error fetching usage data`. Unauthenticated callers no
longer receive upstream response text.

## Low / hardening

- **No shell/command injection, eval/exec, pickle, unsafe YAML, template injection found.** Static scan for `os.system`, `shell=True`, `eval`, `exec`, `pickle.loads`, `yaml.load`, `render_template_string`, `verify=False` clean. Jinja autoescape is on; `templates/_metrics.html:73` `| safe` is numeric-only SVG from `chart.py:123`; `templates/tou.html:216` `innerHTML` uses only locally built `iso()` dates; `static/app.js:267` `innerHTML` uses numeric strings only. No reflected/stored XSS found. Werkzeug escapes `HTTPException` descriptions, so the dynamic `abort(500, f"...{e}")` in `tesla_oauth.py:230` is not an XSS vector.
- **Secrets hygiene mostly good.** `.env`, `.vue-keys.json`, `.tesla-tokens.json`, `.tesla-auth-token.json`, `devices*.json` are gitignored and not tracked (`git ls-files` clean). `atomic_write_json` (`util.py:714`) uses 0600 temp + replace for `.tesla-tokens.json`; controller lock (`app.py:1850`) is 0600. In this workspace `.tesla-tokens.json` and `.vue-keys.json` are mode 0600. Only hardcoded secret is the vendor constant `_VOCOLINC_JWT_SECRET` (`vocolinc.py:49`). Verify `pyemvue` writes `.vue-keys.json` as 0600.
- **`.homekit-pairings.json` is not gitignored.** `_save_pairing_data` (`load_controllers.py:1178`) writes HomeKit pairing keys with 0600 permissions, but `.gitignore` does not list the file (it lists `.tesla-tokens.json`, `.tesla-auth-token.json`, `.vue-keys.json`, `.env`, `devices*.json`). A `git add .` would commit pairing credentials. Add `.homekit-pairings.json` to `.gitignore`.
- **Auth rate-limit table is unbounded.** `_rate_limit_windows` (`oidc_auth.py:81`) is keyed by `request.remote_addr` and never pruned (only `reset_auth_rate_limits()` clears it). A client with many source addresses — or spoofed `X-Forwarded-For` values when ProxyFix is enabled — can grow it without bound. Bound the table or prune stale windows.
- **Exception text is forwarded to Telegram.** `_send_error_alert` (`app.py:1450-1464`) sends `f"{type(exc).__name__}: {exc}"` to the configured chat. Exception messages can contain request URLs, paths, or credential material. Redact or sanitize before sending.
- **`load_manage_api_key` is dead config.** `Config.load_manage_api_key` (`config.py:317-319`) reads `LOAD_MANAGE_API_KEY`, but no route uses it. Remove it or wire it to a real endpoint.
- **`validate_next` is hardened.** `validate_next` (`oidc_auth.py:285-309`) rejects protocol-relative URLs, encoded `//` prefixes, backslashes, control characters, and absolute URLs; `signin()` stores the result in the session and `callback()` redirects only to a local path. `_signin_redirect()` builds `next` from `request.full_path`. The signout page also uses the validated `_local_root()` for its links. No open-redirect vector found.
- **Error leak.** Resolved 2026-11-09; see L1 above.
- **Headers / transport.** Flask's built-in development server (`uv run python app.py`) binds `0.0.0.0:8000` without TLS (`app.py:2261`). Gunicorn defaults to loopback-only `127.0.0.1:8000` when no `--bind` is given, so a deployment such as the one in the example `ss` output is not reachable off-host; the Replit config instead binds `0.0.0.0:5000` (`.replit`). Neither server terminates TLS. Replit terminates HTTPS at its own edge proxy in front of the `0.0.0.0:5000` binding, so that public path is not cleartext; on other hosts TLS belongs at the platform or reverse proxy. `PROXY_TRUSTED_HOPS` must only be set when a trusted proxy sits in front (see M6). No `CSP`, `X-Frame-Options`, CORS policy, rate limiting, or `MAX_CONTENT_LENGTH` is set by the app. Add at the proxy.
- **Dependencies.** History shows active CVE/CWE bumps (`CVE-2026-114608`, `CWE-770` in commit subjects that changed `pyproject.toml` / `uv.lock`). The lockfile is currently fresh (gunicorn 26.2.0, certifi 2026.10.19, urllib3 2.8.0, requests 2.34.2, cryptography 50.0.2). Keep it fresh with `uv lock --upgrade`, or install the upgraded set with `uv sync --upgrade`.
