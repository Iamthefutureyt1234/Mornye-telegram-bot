> **This file is the deployment manifest for KataBump.**
>
> It is **not** part of the bot's runtime. KataBump (free plan) expects a
> `requirements.txt` at the server root and a Python entry file configured in
> the panel's **Startup** tab; both already exist at the repository root
> (`requirements.txt`, `main.py`). This manifest only documents the panel
> settings and the renewal automation.

# KataBump free hosting

## What you get (free plan, as of the docs checked for this build)

| Resource | Free plan |
| --- | --- |
| RAM | 308 MB |
| Disk | 716 MB |
| CPU | 25% |
| Renewal | **manual, every 4 days** (paid plans auto-renew) |

Two consequences for this bot:

1. **Memory is tight but workable.** The bot's baseline (Python + aiogram +
   Mornye) is well under 308 MB, and downloads stream to disk rather than
   RAM. Avoid running anything else inside the same server.
2. **Disk is the real limit.** Finished audio files are deleted right after
   delivery (the bot already cleans `DOWNLOAD_TEMP_DIR` on every terminal
   path), so the steady-state disk users are the SQLite DB and the Mornye
   extension/cache directory. If the server ever hits the disk ceiling,
   prune `data/mornye/.cache` first (safe: it is a cache).

## Deploy steps

1. Create the server at <https://dashboard.katabump.com> (Python type,
   Python 3.11 or 3.12 — the pinned `mornye==2.0.6` requires ≥3.11).
2. Get the code onto the server. Easiest from the console:
   `git clone <your-repo-url> .` — or upload a ZIP of the project in the
   **Files** tab and unzip it there. `requirements.txt` and `main.py` must
   sit at the server root.
3. Put your `.env` at the server root (Files tab upload, or SFTP to
   `/home/container`). Minimum keys: `TELEGRAM_BOT_TOKEN`,
   `ALLOWED_TELEGRAM_USER_IDS` (your own ID once = owner), plus a Mornye
   extension source (`MORNYE_REGISTRIES` or `MORNYE_LOCAL_EXTENSIONS`).
4. In the **Startup** tab set **PY FILE** to `main.py`; leave additional
   packages empty (requirements.txt is installed automatically on start).
5. Start the server. The console should show the usual startup lines
   (`authorized as @YourBot`, `bot is up (long polling)`).

The bot reads `.env` from its working directory, which is the server root —
no code changes needed for the panel.

## Auto-renewal with GitHub Actions (free plan)

Free servers expire every 4 days and renewal is manual. The included
workflow `.github/workflows/katabump-renew.yml` automates it:

1. Push this repository to GitHub (a private repo is fine).
2. In the repo's **Settings → Secrets and variables → Actions**, add:
   - `KATABUMP_EMAIL`, `KATABUMP_PASSWORD` — the KataBump account;
   - `KATABUMP_SERVER_ID` — the last part of your server URL, e.g.
     `https://dashboard.katabump.com/server/abcd1234` → `abcd1234`;
   - optional: `RENEW_NOTIFY_BOT_TOKEN` + `RENEW_NOTIFY_CHAT_ID` to get a
     Telegram message when renewal succeeds or fails.
3. Enable **Actions** for the repository. The workflow runs every 2 days
   (renewal opens 2 days before expiry) and can also be started by hand
   ("Run workflow"). It logs into the dashboard with a real browser,
   presses "Renew now", confirms, and reports the result.

If you skip automation: renew manually every 4 days in the dashboard
(Renewal banner → Renew now). After expiry the server is suspended, and
deleted if still unrenewed 4 days later — files included.

## Notes

- **Single instance.** The bot's design assumes exactly one polling process
  per bot token; do not start it on two hosts at once.
- **KataBump's focus is bots** (Discord/WhatsApp/Telegram and similar);
  check their terms before relying on the free tier long-term.
- The renewal workflow is adapted from the public auto-renew approach used
  by this community (e.g. `eooce/katabump-renew`, `parham-01/panel-vps`);
  if KataBump changes their dashboard, the selectors in
  `deploy/katabump/renew_katabump.py` are the place to update.
