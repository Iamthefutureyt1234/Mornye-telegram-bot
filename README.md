# Mornye Telegram Bot (private, self-hosted)

A small, single-instance Telegram bot that gives **you and explicitly
allowlisted users** a chat interface to the [Mornye-Python](https://github.com/mornyeapp/Mornye-Python)
music toolchain: send a supported music link, the bot queues the work,
downloads the audio through Mornye and sends the finished file back into the
same chat. Jobs, preferences and history survive restarts in SQLite.

**This is a private tool, not a service.** No public dashboard, no billing,
no multi-tenant anything. Exactly one polling process per bot token.

> **Independence & responsibility.** This bot is an independent hobby
> project. It is **not affiliated with, endorsed by or connected to Mornye,
> Mornye-Python, or any music provider** (Spotify, Tidal, Qobuz, Deezer,
> Apple, Amazon or others). The Mornye library ships **no providers by
> design** — every extension, registry and provider is something *you* choose
> and install yourself. You are solely responsible for complying with the
> laws that apply to you and with the terms of any provider you access, and
> for the extensions you trust enough to install. This bot is not a way to
> bypass subscriptions, access controls or copyright restrictions; use it
> only for content you are entitled to obtain.

## Contents

- [Prerequisites](#prerequisites)
- [Quick start (setup wizard)](#quick-start-setup-wizard)
- [BotFather setup](#botfather-setup)
- [Mornye installation and extension selection](#mornye-installation-and-extension-selection)
- [Where this bot can run (hosting)](#where-this-bot-can-run-hosting)
- [Free hosting on KataBump](#free-hosting-on-katabump)
- [Running behind a filtered network (proxy)](#running-behind-a-filtered-network-proxy)
- [Configuration](#configuration)
- [Local run](#local-run)
- [Docker run](#docker-run)
- [Persistent data and backups](#persistent-data-and-backups)
- [Commands and user guide](#commands-and-user-guide)
- [Job lifecycle](#job-lifecycle)
- [Privacy](#privacy)
- [Troubleshooting](#troubleshooting)
- [Shutdown](#shutdown)
- [Development and tests](#development-and-tests)

## Prerequisites

- **Python 3.11+** (the pinned `mornye==2.3.7` requires ≥3.11; 3.12 recommended).
- A Telegram account and a bot token from [@BotFather](https://t.me/BotFather).
- The numeric Telegram user ID of every person allowed to use the bot.
  **For a private bot that is just your own ID** — put it in once; the first
  (or only) ID in the list is automatically the owner/admin of this
  instance. There is no separate "owner" setting and you never list yourself
  twice. [@userinfobot](https://t.me/userinfobot) can tell you your numeric ID.
- [Mornye](https://github.com/mornyeapp/Mornye-Python) with **extensions you
  chose and installed yourself** — see the next section. Without them the bot
  runs, but every link fails with a clear message telling the operator to
  install them.
- Optional: Docker / Docker Compose.

Pinned dependencies (`requirements.txt`):

```
aiogram==3.32.0        # Telegram Bot API (long polling)
aiohttp-socks==0.9.2   # proxy support for the Telegram connection
aiosqlite==0.22.1      # async SQLite
mornye==2.3.7           # music lookup/download engine (adapter-verified)
python-dotenv==1.2.2   # loads .env written by the setup wizard
```

The bot was implemented against the **verified** `mornye==2.3.7` API surface
(`AsyncMornye`, `download_request`/`DownloadReport`, `get_playlist`,
`parse_catalogue_url`, `ExtensionManager`, `MORNYE_DATA_DIR`, the six
canonical quality tiers). If you upgrade `mornye`, re-read the adapter
module — it is the only file that talks to Mornye.

## Quick start (setup wizard)

The interactive wizard asks for the four things this bot needs and writes
the `.env` for you:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python setup.py
python -m bot
```

It asks for:

1. the **BotFather token** (validated on entry, re-asks on typos),
2. **who may use the bot** — numeric Telegram user IDs. For a private bot
   enter **your own ID once**; it is automatically the owner/admin (the
   first ID in the list). Add more IDs only to allow other people,
3. the **Mornye extension source** — this is the step most people miss:
   Mornye ships with *no providers*, so without extensions every link fails.
   Choose one of:
   - the **community extension registry** (default; the wizard lists its
     extensions and installs the ones you pick),
   - **any other `registry.json` URL** you trust (same flow),
   - a **local folder of extension archives** — e.g. your own clone of
     [mornyeapp/Mornye-Extension](https://github.com/mornyeapp/Mornye-Extension)
     (`git clone https://github.com/mornyeapp/Mornye-Extension`, then point
     the wizard at the repo root or its `extensions/` folder). Installs are
     then completely **offline**.
4. an **optional proxy for reaching Telegram** — leave empty when
   `api.telegram.org` is reachable directly; set it when your network
   blocks or degrades Telegram traffic (see
   [Running behind a filtered network](#running-behind-a-filtered-network-proxy)).

Everything the wizard writes can be edited later by hand or by re-running
`python setup.py` (previous `.env` is backed up to `.env.bak`). A
non-interactive mode exists for scripted setups:

```bash
python setup.py --token 123456:AbC... --users 111,222 \
    --registry https://example.com/registry.json --no-install
```

At startup `python -m bot` loads `.env` from the working directory
automatically (real environment variables always win — that is how Docker
still overrides anything).

## BotFather setup

1. Message [@BotFather](https://t.me/BotFather) → `/newbot`, follow the prompts.
2. Copy the **token** (`123456789:AA...`) into your `.env` as
   `TELEGRAM_BOT_TOKEN`. Never commit it; the repo's `.gitignore` excludes
   `.env`.
3. Leave privacy mode **on** (default). In groups the bot then only reacts
   to commands and messages that reply to the bot — exactly the behavior
   implemented here. Private chats are the intended usage.

## Mornye installation and extension selection

Mornye ships with **no providers and no default source** — every extension
is something *you* choose. The bot supports two operator-selected sources,
and both are first-class:

**A. Registry URL — `MORNYE_REGISTRIES`** (what the wizard's options 1/2
write). Comma-separated `https://` URLs of registry files, e.g. the
community registry the wizard suggests. Use the **unified** registry for
Mornye-Python: the plain `registry.json` is JavaScript-only and does not
include the Python `utilities` metadata extension, without which Spotify /
Tidal metadata resolution fails on a fresh install:

```
MORNYE_REGISTRIES=https://raw.githubusercontent.com/mornyeapp/Mornye-Extension/main/registry-unified.json
```

With URLs configured the bot passes them to every Mornye client
(`registries=[...]`, mornye's documented Python API) and lets Mornye's own
startup sync install/update **download-provider extensions** from them —
including checksum-verified updates while the bot keeps running (interval:
`MORNYE_EXT_UPDATE_INTERVAL`). Without URLs nothing is fetched: clients are
created with `sync_extensions=False` and the extension manager with
`auto_install_downloads=False`, exactly as before.

**B. Local archives — `MORNYE_LOCAL_EXTENSIONS`** (the wizard's option 3).
Folder(s) or file(s) containing `.sflx` / `.mornye-ext` / `.zip` archives:

```
MORNYE_LOCAL_EXTENSIONS=./Mornye-Extension/extensions
```

At every startup the bot installs these archives **offline** into its
`MORNYE_CONFIG_DIR` (default `data/mornye`) using mornye's
`ExtensionManager.install_from_file`. Point it at your own clone of an
extensions repository (a clone of `mornyeapp/Mornye-Extension` works — give
the repo root or its `extensions/` folder) to pin exactly the code you
reviewed, with no registry network access at all. Archives already
installed at the same version are skipped; a broken archive is logged and
skipped, never fatal.

Both sources can be combined; the local folder wins for anything it
contains. The `setup.py` wizard installs from either source immediately
(independent of the bot's startup sync), so you can verify your choice
before the first real link.

**Install several download providers, not one.** Mornye tries providers
with automatic fallback, but fallback only helps when more than one provider
is installed. Some providers (e.g. `qobuz-web`) talk to a third-party
gateway with a signed session: if device verification fails, the gateway
pauses verification for a cooldown ("verification paused after a failed
attempt") and that provider is unusable until it expires. With e.g.
`tidal-web`, `deezer`, `amazon` and `qobuz-web` all installed, one paused
gateway no longer fails the whole job. Respect cooldowns — retrying harder
does not shorten them. JavaScript providers also need **Node.js ≥ 16** on
the host (the included Dockerfile provides it; a bare Python host may not),
and gateway verification needs a **Chromium-based browser** for Mornye's
signed-session solver (Turnstile challenge): install Chromium or point
`CHROME_PATH` at a Chrome/Chromium binary. Without a browser, verification
fails on a headless host and every gateway provider ends up paused — the
Dockerfile installs Chromium for exactly this reason.

Notes that still apply:

1. Install the library: `pip install -r requirements.txt` (already pinned).
2. You typically want a metadata extension (`utilities`) plus one or more
   download providers (a Tidal/Qobuz/Deezer/… backend) — pick what you
   trust from the source you chose.
3. Configure provider credentials **outside Telegram** (Mornye config files
   or environment), never by sending them to the bot — the bot has no
   commands for credentials and will not accept them in chat.

The bot logs a warning at startup when it detects **no metadata extension
installed** (`metadata_ready()` is false), and `/help` shows the same hint to
users. Until extensions exist, link resolution will fail with a clear
operator-facing message; that is honest behavior, not a bug.

Supported link types are detected from three verified sources:
Mornye's built-in catalogue parser (Deezer, Qobuz, Tidal, Melon, Bugs, Genie
track/album/playlist links), the URL patterns of **installed extensions**,
and the built-in host families Mornye's resolver routes (Spotify links,
Apple Music, SoundCloud, YouTube, Pandora). Anything else is rejected before
a job is created — the bot never fetches arbitrary user URLs. Amazon links
are rejected the same way Mornye rejects them.

## Where this bot can run (hosting)

Two questions come up regularly:

**"Can Telegram host it?"** — No. Telegram's servers only relay messages
between users and your bot; the bot *code* always runs on infrastructure you
control (your PC, a home server, a VPS, a container somewhere). There is no
Telegram-side "deploy" option for bots.

**"Can it run on Cloudflare Workers / serverless?"** — Not this bot, not
without a rewrite that gives up the design goals. The bot is a single
long-running Python process with a **background worker** and a **local
SQLite database**; serverless platforms have no persistent local
filesystem, strict CPU/time limits per request, and would force the Mornye
Python extensions and the tens-of-megabytes audio pipeline to be ported to
JavaScript with an external database (D1) and object storage (R2) — plus a
webhook redesign instead of long polling. A server-based host is the right
fit.

Practical options, cheapest first:

| Option | Notes |
| --- | --- |
| Your own computer | Works fine with `TELEGRAM_PROXY_URL` when Telegram is blocked locally; must stay on to keep the bot alive. |
| A tiny VPS (any provider) | A 1 vCPU / 1 GB instance is plenty. A VPS *outside* a filtered network also makes the proxy unnecessary. ~$3-5/month. |
| Oracle Cloud "Always Free" | Free forever-tier ARM instances (1-4 vCPU, 1-24 GB) are more than enough; availability of signups varies by region. |
| [KataBump free plan](#free-hosting-on-katabump) | 308 MB RAM / 716 MB disk, Python supported, but the free server expires every 4 days unless renewed (an included GitHub Action automates this). |
| Docker anywhere | The included `Dockerfile` / `docker-compose.yml` run on any host with Docker; keep exactly **one** container per bot token. |

Wherever it runs, the persistent `data/` directory (SQLite + Mornye state)
must live on a real volume — that is the bot's memory.

## Free hosting on KataBump

[KataBump](https://dashboard.katabump.com) offers a free Python/Node.js bot
host (308 MB RAM, 716 MB disk, 25% CPU). The bot runs there as-is:

1. Create a **Python** server (choose Python 3.11/3.12 — `mornye==2.3.7`
   requires ≥3.11).
2. Get the code to the server root (`git clone <your repo> .` in the
   console, or upload a ZIP in the Files tab and unzip it).
3. Upload your `.env` to the server root (same keys as everywhere else).
4. In **Startup** set **PY FILE** to `main.py` — a panel-friendly entry
   point already included at the repo root (it just runs the same
   `bot.main` startup).
5. Start. You should see `authorized as @YourBot` and `bot is up (long
   polling)` in the console.

**The catch:** free servers expire **every 4 days** and must be renewed
manually (paid plans auto-renew). An included GitHub Actions workflow
(`.github/workflows/katabump-renew.yml`) automates this: push the repo to
GitHub, add the `KATABUMP_EMAIL` / `KATABUMP_PASSWORD` /
`KATABUMP_SERVER_ID` secrets, enable Actions — it renews every 2 days and
optionally notifies you on Telegram. Full details, limits and caveats:
[deploy/katabump/README.md](deploy/katabump/README.md).

This is the same idea as community projects like `eooce/katabump-renew`
and `parham-01/panel-vps` (which wraps renewal in a web panel), reduced to
a single script + workflow you can read in one sitting. If KataBump
changes their dashboard, the selectors to update live in
`deploy/katabump/renew_katabump.py`.

## Running behind a filtered network (proxy)

Some networks block or degrade traffic to `api.telegram.org` — the symptom
is the bot exiting at startup with `could not reach Telegram ... Bad
Gateway` even though the token is correct. The bot supports routing **all**
Telegram traffic through a proxy (both polling and audio uploads):

```
TELEGRAM_PROXY_URL=socks5://127.0.0.1:1080
```

Accepted URL forms: `http://`, `https://`, `socks4://`, `socks5://`,
`socks5://user:pass@host:port`. Credentials inside the URL are allowed and
are never written to logs. Local proxies exposed by VPN/anti-censorship
tools on `127.0.0.1` are the typical choice; point the bot at whatever
SOCKS5/HTTP proxy your setup already provides. `python setup.py` asks for
this as its last question.

Startup is resilient by default: the bot retries the Telegram handshake
`TELEGRAM_CONNECT_RETRIES` times (default 5) with exponential backoff
before giving up, so a one-off 502 from Telegram itself no longer kills
the process. Only the handshake is retried — a rejected *token* fails
immediately, and there is deliberately no background retry loop for a
network that is down the whole time (restart the bot when the network is
back; queued jobs survive).

## Configuration

`python -m bot` loads `.env` from the working directory at startup (the
wizard writes it; real environment variables win, so containers can
override). Every variable:

| Variable | Required | Default | Meaning |
| --- | --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | yes | — | BotFather token. Missing/malformed → clear startup error, exit 2. |
| `ALLOWED_TELEGRAM_USER_IDS` | yes | — | Comma-separated numeric IDs. **Put just your own ID for a private bot — the first (or only) ID is the owner/admin; there is no separate owner setting.** Empty/malformed → startup error. |
| `TELEGRAM_PROXY_URL` | no | empty (direct) | Proxy for all Telegram traffic, e.g. `socks5://127.0.0.1:1080` or `http://user:pass@10.0.0.1:8080`. Needed where `api.telegram.org` is blocked/degraded (see [the proxy section](#running-behind-a-filtered-network-proxy)). Credentials in the URL are never logged. |
| `TELEGRAM_CONNECT_RETRIES` | no | `5` | Startup handshake attempts with exponential backoff (2, 4, 8, 16, ... capped at 30 s). A rejected token is never retried. |
| `DATABASE_PATH` | no | `data/bot.sqlite3` | SQLite file for jobs, preferences, history. |
| `DOWNLOAD_TEMP_DIR` | no | `data/tmp` | Working dir for in-flight downloads; files are deleted after delivery. |
| `MORNYE_CONFIG_DIR` | no | `data/mornye` | Where the bot points Mornye's own state (`MORNYE_DATA_DIR`/`MORNYE_CACHE_DIR`): extensions, registry settings, caches. |
| `MORNYE_REGISTRIES` | no | empty | Comma-separated `https://` registry.json URLs. When set, Mornye installs/updates download-provider extensions from them at client start (see the Mornye section). |
| `MORNYE_LOCAL_EXTENSIONS` | no | empty | Folder(s)/file(s) with `.sflx`/`.mornye-ext`/`.zip` archives, installed offline at every startup. Paths must exist at startup (fail fast). |
| `LOG_LEVEL` | no | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`. |
| `MORNYE_SERVICES` | no | mornye default | Comma-separated Mornye service ids (e.g. `ext:tidal-web`). |
| `MORNYE_TIMEOUT_S` | no | none | Per-request timeout handed to Mornye. |
| `MAX_ACTIVE_PARENT_JOBS_PER_USER` | no | `5` | Per-user flood limit (enforced before persisting a job). |
| `MAX_QUEUED_ITEMS_GLOBAL` | no | `100` | Global queued-item limit. |
| `TELEGRAM_UPLOAD_LIMIT_MB` | no | `50` | Telegram bot upload ceiling; larger files fail with a clear message. |
| `SHUTDOWN_GRACE_S` | no | `20` | Seconds the shutdown waits for the active download. |
| `VNC_PASSWORD` | no | empty (off) | **Temporary debugging only.** Setting it opens a time-boxed VNC window onto the Mornye solver display for manual Turnstile verification (see [below](#temporary-vnc-window-for-manual-verification)). Remove it and restart immediately after use. |
| `VNC_PORT` | no | `PORT`, else `5901` | TCP port x11vnc listens on when `VNC_PASSWORD` is set. Explicit `VNC_PORT` wins over the platform-allocated `PORT`. |
| `VNC_TIMEOUT_MINUTES` | no | `30` | Minutes before the VNC window auto-closes (1–120). Xvfb stays up until shutdown so a live solve is not destroyed. |

All are read once at startup and validated **fail-fast** with
operator-facing messages. No real token ships in this repository; `.env`,
`data/` and media are git-ignored.

## Local run

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python setup.py             # interactive: token, IDs, extension source → .env
python -m bot            # or: python -m bot.main
```

(Manual alternative: copy `.env.example` to `.env` and fill it in — the bot
loads that `.env` itself, no extra exporting needed.)

Startup sequence you will see in the logs: config validated → logging with
secret redaction → database opened and migrated → stale `running` work
marked `interrupted` → leftover temp files purged → Mornye adapter ready
(with a warning if no metadata extensions are installed) → Telegram token
checked → commands registered → **one** polling loop and **one** worker
start. `Ctrl-C` (SIGINT/SIGTERM) triggers the graceful shutdown described
[below](#shutdown).

## Docker run

```bash
cp .env.example .env && $EDITOR .env      # or: run python setup.py once
                                           # secrets stay outside the image
docker compose up -d --build              # uses docker-compose.yml
```

or without compose:

```bash
docker build -t mornye-telegram-bot .
docker run -d --restart unless-stopped \
  --env-file .env \
  -v "$PWD/data:/app/data" \
  mornye-telegram-bot
```

The image runs as a non-root user, keeps nothing durable outside `/app/data`
(the bot DB, the Mornye state/extensions/cache, and the temp dir all live
there), and reads secrets only from the environment. **Only one container
per bot token** — Telegram rejects a second poller with 409 Conflict; the
compose file pins `replicas: 1` and must not be scaled.

## Persistent data and backups

Everything durable lives under `./data` (or wherever your env points):

| Path | Contents |
| --- | --- |
| `data/bot.sqlite3` (+WAL files) | parent/item jobs, statuses, history, user preferences, schema version |
| `data/mornye/` | Mornye's own state: installed extensions, registry/trust settings, caches (`data/mornye/.cache`), and **signed-session state** for gateway providers |

`MORNYE_CONFIG_DIR` (`data/mornye`) **must be on a persistent volume**.
Gateway providers keep their verified signed session there; if the directory
is wiped on every redeploy/renew (a classic free-host trap), every restart
re-runs device verification, which can fail or hit a browser challenge a
headless host cannot solve — surfacing as repeated "verification paused"
failures. The same applies to `DATABASE_PATH`; only `DOWNLOAD_TEMP_DIR` is
disposable.

Back up by stopping the bot and copying `data/` (or snapshot the volume).
Restoring = putting `data/` back and starting; queued jobs resume, running
work is reported as interrupted. `data/tmp` is disposable by design.

## Temporary VNC window for manual verification

Gateway providers verify the device through a Cloudflare Turnstile
challenge that Mornye's solver auto-clicks in a headed Chromium on an X
display. If Cloudflare distrusts the host's IP (common for datacenter
ranges), the auto-click never verifies and every attempt just extends the
"verification paused" cooldown. The remaining proof is a human clicking
the same checkbox **on the server itself**, so the verified signed session
lands in `MORNYE_CONFIG_DIR` and later jobs reuse it.

Setting `VNC_PASSWORD` opens a time-boxed window for exactly that:

1. Wait out any active verification cooldown first — a manual attempt
   during cooldown is refused before the browser even opens, and each
   failed attempt extends the pause.
2. Set a **fresh random** `VNC_PASSWORD` (at least 8 characters; classic
   VNC auth uses only the first 8, so make those random) and, on hosts
   that allocate one public port, `VNC_PORT` to that allocation (explicit
   `VNC_PORT` wins over the platform `PORT`; default 5901). Point the
   host panel's image/port field at the same number. Optionally set
   `VNC_TIMEOUT_MINUTES` (default 30).
3. Restart the bot. Startup logs `VNC debugging window OPEN on port ...`;
   the bot starts Xvfb (`:99`), exports `DISPLAY` + `TS_DEBUG_VISIBLE=1`
   before Mornye loads (so the solver browser stays on-screen), and serves
   the display with x11vnc, password-protected, one client at a time.
   You do **not** set `TS_DEBUG_VISIBLE` yourself.
4. Connect with a VNC viewer **before** sending a test link. For a
   non-standard port use the double-colon form, e.g. TigerVNC:
   `vncviewer host.example::26649` (`host:26649` would mean display
   26649, i.e. port 32549). The desktop is blank until a job starts the
   solver browser.
5. Send **one** test link to the bot and click the Turnstile checkbox in
   the VNC window when the challenge page appears. Do not retry in a loop
   if it fails — check the logs and the cooldown first.
6. Afterwards **remove `VNC_PASSWORD`** (and any `TS_DEBUG_VISIBLE` you set
   manually) and restart. The window also auto-closes after the timeout,
   but removing the password is what keeps it closed.

Security: classic VNC/RFB traffic is **unencrypted** and authentication
uses only the first 8 password characters. Treat this as a one-shot
debugging aid on a throwaway password, never a standing remote desktop.
The password is never logged or placed on a command line; it reaches
x11vnc through a `0600` file that x11vnc deletes right after reading.

## Optional personal proxy (Shadowsocks / VLESS-WS via sing-box)

Setting `PROXY_ENABLED=true` and a fresh random `PROXY_PASSWORD`
(16+ characters, no spaces) starts a personal Shadowsocks server
(sing-box, `aes-256-gcm` by default) beside the bot, exiting from the
host's IP. Port precedence: `PROXY_PORT`, then `VNC_PORT`, then the
platform `PORT`, else `26649`. The password is never logged and reaches
sing-box through a `0600` config file removed on shutdown.

Client link format (Hiddify, sing-box, Shadowsocks clients):
`ss://aes-256-gcm:<PROXY_PASSWORD>@<host>:<port>#mornye-proxy`
URL-encode the password in the link if it contains special characters.

**VLESS over WebSocket** (when raw TCP to the host is filtered but an
HTTPS domain fronts the same port): set `PROXY_MODE=vless-ws` and a
fresh random `PROXY_UUID` (optional `PROXY_WS_PATH`, default `/ws`)
instead of the password. Client link through the HTTPS domain:
`vless://<PROXY_UUID>@<domain>:443?encryption=none&security=tls&type=ws&host=<domain>&path=%2Fws#mornye-vless`
(no TLS on the sing-box side; the fronting domain terminates it).

**Single-port conflict:** on hosts allocating one public port (e.g.
Altare) the proxy and the temporary VNC window share that port and
cannot run together; startup refuses both on the same port. For a
manual VNC verification, remove `PROXY_ENABLED`, restart, verify, then
re-enable the proxy and remove `VNC_PASSWORD`.

**Telegram MTProto proxy (fake-TLS):** setting `MTPROXY_ENABLED=true`
and `MTPROXY_SECRET` (from `mtg generate-secret --hex <domain>`, where
the domain is a real HTTPS site related to this host (on Altare use
`altare.gg`, NOT the `*.go.altare.global` HTTPS-front domain: its
Cloudflare IP does not match the raw-TCP allocation host, so the
fake-TLS SNI/IP pair is mismatched and easily blocked; note fake-TLS
on a non-443 port can still be filtered, unlike VLESS-WS over real
HTTPS/443)) starts
an mtg MTProto proxy beside the bot. sing-box cannot speak MTProto, so
this is a second process needing raw TCP. On a single-public-port host
it shares the port with the **VLESS-WS** proxy: a demultiplexer peeks
at the first bytes (TLS ClientHello `0x16` vs plain HTTP from the HTTPS
front) and splices each connection to the right internal listener.
It cannot share with Shadowsocks (indistinguishable first bytes) or
the VNC window; startup refuses those combinations. Client link:
`tg://proxy?server=<host>&port=<port>&secret=<MTPROXY_SECRET>`.


## Commands and user guide

| Command | What it does |
| --- | --- |
| `/start` | Introduction, privacy/access expectations, disclaimer. |
| `/help` | Command list, link rules, link types known to this server. |
| `/settings` | Your preferences — audio quality, offered via inline buttons. Only choices the verified Mornye API supports (the six tiers `HI_RES_LOSSLESS`, `HI_RES`, `LOSSLESS`, `HIGH`, `LOW`, `DOLBY_ATMOS`). Unavailable settings are not offered. |
| `/queue` | Your active/pending jobs with per-job counts and a Cancel-pending button + refresh. |
| `/history` | Your recent jobs with outcome and request time (UTC). |
| `/cancel <job id>` | Cancel your own pending job (parent id or single item id). Unknown/finished/foreign jobs answer "not found" without leaking anything. The owner may cancel any user's job. |

To request music, send **exactly one** supported link per message (a message
containing exactly one URL is fine). Albums/playlists are expanded into one
item job per track, with per-item results and an aggregate summary
(`X delivered, Y failed, Z cancelled`). If a link type cannot be enumerated
by the current setup, you get a clear failure — never a silent partial
download. There is no search-by-title feature.

In **groups** the bot only answers commands and messages that reply to it,
and always delivers into the originating chat. Private chats are the
intended interface.

Unauthorized users get one short denial message (private chats) or silence
(groups) — no configuration details, no allowlist contents — and never
trigger a Mornye call or a database row.

## Job lifecycle

Statuses (documented legal transitions live in `bot/models.py`):

```
queued -> running -> completed | failed | cancelled | interrupted
queued -> cancelled                      (user cancels pending work)
queued(parent, pre-expansion) -> failed (link resolution failed)
```

- **queued → running → terminal** is persisted transactionally; repeated
  callback presses are idempotent (guarded `UPDATE ... WHERE status=...`).
- **Cancellation** of a queued item is immediate. Cancellation of the
  running item is **best-effort**: the worker cancels the in-flight
  coroutine and marks the item `cancelled` only *after* the operation truly
  terminated; if the provider call cannot be interrupted, the item
  completes normally and is reported as completed.
- **interrupted** is entered when the process died (detected at next
  startup) or on shutdown past the grace period. Interrupted work is
  **never retried automatically** (a blind retry could duplicate downloads);
  it is visible in `/history` with that explanation, and the user can
  resubmit deliberately. Queued work survives restarts and is processed
  after them.
- A single worker processes **one item at a time**; handlers only enqueue.
- Downloads write only into `DOWNLOAD_TEMP_DIR`; every terminal path
  (success, failure, cancellation, interruption, upload rejection) cleans
  the temp files it created. Telegram-undeliverable items (too large, etc.)
  are recorded as delivery failures with a clear message — no silent drops,
  no endless retries.
- Provider-supplied text is HTML-escaped everywhere; filenames shown to
  Telegram are generated by the bot from metadata, never from provider
  paths.

## Privacy

- Access is the operator's explicit allowlist only; authorization happens
  before parsing links, querying Mornye or writing any row.
- Job data (URLs, titles, statuses, delivery history) is stored **only on
  the operator's server**; no third-party analytics, no external logging.
- The bot uploads files only back to the chat that requested them and keeps
  no public download URLs.
- Server-side logs carry job ids, status transitions, timings and error
  categories; a redaction filter strips bot tokens, credential-shaped query
  parameters and bearer values. Raw exception text is never sent to users.
- The bot does not accept provider credentials via Telegram messages.

## Troubleshooting

| Symptom | Meaning / fix |
| --- | --- |
| Startup exits with a configuration problem | The message names the exact variable(s). Fill `.env` (see `.env.example`). |
| `Telegram rejected the bot token` | Wrong `TELEGRAM_BOT_TOKEN` — recreate with BotFather. |
| `could not reach Telegram ... Bad Gateway` (now retried 5× first) | `api.telegram.org` is unreachable: either a transient Telegram 502 (restart in a few minutes) or your network filtering Telegram — set `TELEGRAM_PROXY_URL` (see [Running behind a filtered network](#running-behind-a-filtered-network-proxy)). The final log line names both possibilities. |
| `409 Conflict` while polling | A second process is polling with the same token. Stop it; exactly one instance per token. |
| Warning: `no Mornye metadata extensions detected` | Run `python setup.py` and pick a registry URL or a local extensions folder (see the Mornye section). Users will see a per-link failure explaining the same thing. |
| Every link fails with "Mornye metadata extensions are not installed" | Same as above; install `utilities` plus a download provider from a source you choose. |
| Registry sync did not install anything / fetch failed | The URL in `MORNYE_REGISTRIES` was unreachable or its JSON malformed; the error names it. The bot keeps running; retry with `python setup.py` or check the URL. |
| Wizard says the local folder has no archives | The folder must contain `.sflx`/`.mornye-ext`/`.zip` files directly (a cloned repo's root works too — the wizard falls back to its `extensions/` subfolder). |
| Link answered "does not look like a link the server's Mornye setup can handle" | Host is not in the verified supported set (catalogue sites, installed extension patterns, Spotify/Apple/SoundCloud/YouTube/Pandora hosts). |
| `not found (or it is not one of yours)` on `/cancel` | The job is finished, unknown, or owned by another user (the owner can cancel anyone's). |
| Item "interrupted" after a restart | The process stopped mid-download; resubmit the link if you still want it. |
| Delivered files above ~50 MB fail | Telegram's bot upload limit; `TELEGRAM_UPLOAD_LIMIT_MB` makes the failure message explicit. Lossless FLAC can exceed it — consider the `HIGH`/`LOSSLESS` tiers or shorter items. |
| `data/mornye` grew after upgrades | Mornye caches live there; see Mornye's own docs for cache cleanup. Back it up with the DB. |
| Repeated "verification paused" on gateway providers | The signed-session Turnstile auto-click is not verifying (often host-IP distrust). Wait out the cooldown, then use the [temporary VNC window](#temporary-vnc-window-for-manual-verification) to click it manually once. Do not retry in a loop — failures extend the cooldown. |

## Shutdown

`Ctrl-C` / `SIGINT` / `SIGTERM` (aiogram's polling installs the handlers):

1. Stop accepting Telegram updates.
2. The worker finishes the running item within `SHUTDOWN_GRACE_S`; if it
   cannot finish, the item is cancelled and persisted as `interrupted`
   (never retried automatically).
3. Mornye clients, the Telegram session and the SQLite connection are
   closed in order; remaining temp files are purged.
4. The process exits cleanly. Queued jobs remain queued for the next start.

## Development and tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest          # 162 tests, no network, no credentials
ruff check bot tests setup.py      # lint
```

The suite runs the whole bot — dispatcher, middleware, handlers, worker,
repository — against a **fake Mornye adapter** and a **recording Telegram
session** (a mocked aiogram session that captures API calls). It covers:
startup validation and startup failures; unauthorized rejection with no
side effects; every command and callback (including ownership checks and
malformed payloads); link acceptance/rejection/multi-link rules and
album/playlist expansion with representative fake results; single-track
processing, metadata failure, one-failed-of-many and aggregate statuses;
queue/preference persistence across database reopen; running → interrupted
recovery without silent duplication; queued-job survival; queued and
best-effort-running cancellation; upload success and failure; temp cleanup
on every terminal path; graceful shutdown; HTML escaping and secret
redaction; proxy configuration and the startup retry loop (fake bot, no
network). Two offline contract tests exercise the *real* pinned
`mornye` 2.3.7 package (link detection, capability probes, and the
"utilities extension missing" translation) without network or credentials.
Additional suites cover the setup wizard (scripted answers, fake extension
manager, `.env` rendering/backup), the local-archive installer
(`prepare_extensions`: installs, version-skips, survives broken archives)
and the registry wiring handed to Mornye clients.
