"""Application wiring, startup recovery and graceful shutdown.

Run with ``python -m bot``.  Startup order matters:

1. load ``.env`` (if present) into the environment - real environment
   variables always win - then validate configuration (fail fast with an
   operator-facing message),
2. configure logging (before Mornye import so it sees a host setup),
3. open the database, apply migrations, mark stale 'running' work as
   'interrupted' and purge leftover temp files,
4. build the Mornye adapter (points MORNYE_DATA_DIR at MORNYE_CONFIG_DIR)
   and install operator-supplied local extension archives,
5. start the single worker and the single long-polling loop.

Shutdown (SIGINT/SIGTERM): aiogram's ``start_polling`` stops accepting
updates; the worker then finishes the running item within the grace period
or marks it 'interrupted'; adapters, the Telegram session and the database
are closed; the temp directory is purged again.

Only ONE process may poll with a given bot token (Telegram rejects a second
poller) - this project is single-instance by design.
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import sys
from pathlib import Path

from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.types import BotCommand

import bot
from bot.config import ConfigurationError, load_config
from bot.db import open_database
from bot.delivery import TelegramDelivery, authorize_bot, build_bot
from bot.handlers import build_dispatcher
from bot.logsetup import setup_logging
from bot.mornye import RealMornyeAdapter
from dataclasses import replace as _dc_replace

from bot.mtproxy import (
    MtProxyConfigurationError,
    MtProxyServer,
    TcpDemux,
    parse_mtproxy_settings,
)
from bot.proxy import ProxyConfigurationError, ProxyServer, parse_proxy_settings
from bot.repo import Repository
from bot.service import JobService
from bot.vnc import TemporaryVncServer, VncConfigurationError, parse_vnc_settings
from bot.worker import Worker, purge_temp_dir


def _load_env_file() -> bool:
    """Load ``.env`` from the working directory when present.

    The path is explicit (the CWD ``.env``) so no ``.env`` from some parent
    directory is ever picked up by accident, and ``python-dotenv`` never
    overrides variables that already exist in the real environment, so
    container-provided values keep precedence.  Returns whether a file was
    found.  The ``setup.py`` wizard writes this file.
    """
    try:
        from dotenv import load_dotenv

        return load_dotenv(dotenv_path=Path.cwd() / ".env")
    except ImportError:  # pragma: no cover - dependency missing
        return False


logger = logging.getLogger("bot.main")


async def _startup_failure(adapter, bot_instance, repo) -> None:
    """Close everything opened before the Telegram check failed."""
    await adapter.aclose()
    await bot_instance.session.close()
    await repo.close()


COMMAND_DESCRIPTIONS = (
    ("start", "شروع و معرفی"),
    ("help", "راهنما و لینک‌های پشتیبانی‌شده"),
    ("queue", "صف و کارهای در حال انجام"),
    ("history", "کارهای قبلی"),
    ("settings", "کیفیت صدا"),
    ("cancel", "لغو کار (دکمه‌ی روی کارت راحت‌تره)"),
)


async def main() -> None:
    # ---- 1. configuration ------------------------------------------------
    env_loaded = _load_env_file()
    try:
        cfg = load_config()
    except ConfigurationError as exc:
        print(f"Configuration problem:\n\n{exc}", file=sys.stderr)
        hint = (
            "The values are already in .env - install the pinned requirements "
            "(python-dotenv missing?) so it can be loaded."
            if env_loaded
            else "No .env file was found. Run 'python setup.py' to create one "
            "interactively, or copy .env.example to .env and fill it in."
        )
        print(f"\n{hint} Then start again.", file=sys.stderr)
        raise SystemExit(2)

    # Temporary VNC debugging window (bot/vnc.py): only when the operator
    # set VNC_PASSWORD.  Parsed before logging so the password joins the
    # redaction list; started before the Mornye adapter so DISPLAY /
    # TS_DEBUG_VISIBLE are exported before the solver is ever imported.
    try:
        vnc_settings = parse_vnc_settings(os.environ)
        proxy_settings = parse_proxy_settings(os.environ)
        mtproxy_settings = parse_mtproxy_settings(os.environ)
    except (VncConfigurationError, ProxyConfigurationError,
            MtProxyConfigurationError) as exc:
        print(f"Configuration problem:\n\n{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    # Single-public-port sharing: VLESS-WS (plain HTTP behind the HTTPS
    # front) and MTProto fake-TLS (TLS ClientHello) demultiplex by first
    # bytes; Shadowsocks and VNC cannot share.
    demux_plan = None
    if (proxy_settings is not None and mtproxy_settings is not None
            and proxy_settings.port == mtproxy_settings.port):
        if proxy_settings.mode != "vless-ws":
            print(
                "Configuration problem:\n\nThe MTProto proxy and the "
                "Shadowsocks proxy both want port "
                f"{proxy_settings.port} and cannot be demultiplexed. Use "
                "PROXY_MODE=vless-ws to share the port, give MTPROXY_PORT "
                "its own public allocation, or disable one of them.",
                file=sys.stderr,
            )
            raise SystemExit(2)
        public = proxy_settings.port
        if public > 65533:
            print("Configuration problem:\n\nPort too high to demultiplex.",
                  file=sys.stderr)
            raise SystemExit(2)
        demux_plan = (public, public + 1, public + 2)
        proxy_settings = _dc_replace(proxy_settings, port=public + 1,
                                     listen_host="127.0.0.1")
        mtproxy_settings = _dc_replace(mtproxy_settings, port=public + 2,
                                       listen_host="127.0.0.1")
    for other, label in ((proxy_settings, "personal proxy"),
                         (mtproxy_settings, "MTProto proxy")):
        if (vnc_settings is not None and other is not None
                and vnc_settings.port == other.port):
            print(
                "Configuration problem:\n\nThe temporary VNC window and "
                f"the {label} both want port {other.port}. On a "
                "single-public-port host they cannot run together: remove "
                "PROXY_ENABLED/MTPROXY_ENABLED for the VNC restart, then "
                "re-enable afterwards.",
                file=sys.stderr,
            )
            raise SystemExit(2)
    if demux_plan and vnc_settings is not None and vnc_settings.port == demux_plan[0]:
        print(
            "Configuration problem:\n\nThe temporary VNC window wants the "
            f"shared proxy port {demux_plan[0]}; disable the proxies for "
            "the VNC restart.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    setup_logging(
        cfg.log_level,
        secrets=(cfg.telegram_bot_token,)
        + ((cfg.telegram_proxy_url,) if cfg.telegram_proxy_url else ())
        + ((vnc_settings.password,) if vnc_settings else ())
        + ((proxy_settings.secret,) if proxy_settings else ())
        + ((mtproxy_settings.secret,) if mtproxy_settings else ()),
    )
    logger.info("starting mornye-telegram-bot %s (single instance)", bot.__version__)

    vnc_server: TemporaryVncServer | None = None
    if vnc_settings is not None:
        vnc_server = TemporaryVncServer(vnc_settings)
        try:
            vnc_server.start()
        except Exception as exc:
            # Fail fast: the operator explicitly asked for the manual
            # window; polling without it would invite a test link that
            # burns another gateway verification cooldown.
            logger.error("temporary VNC window failed to start: %s", exc)
            raise SystemExit(2) from exc
        # Backstop for startup-failure exits below; the normal shutdown
        # path stops it explicitly and stop() is idempotent.
        atexit.register(vnc_server.stop)
    proxy_server: ProxyServer | None = None
    if proxy_settings is not None:
        proxy_server = ProxyServer(proxy_settings)
        try:
            proxy_server.start()
        except Exception as exc:
            logger.error("personal proxy failed to start: %s", exc)
            raise SystemExit(2) from exc
        atexit.register(proxy_server.stop)
    mtproxy_server: MtProxyServer | None = None
    if mtproxy_settings is not None:
        mtproxy_server = MtProxyServer(mtproxy_settings)
        try:
            mtproxy_server.start()
        except Exception as exc:
            logger.error("MTProto proxy failed to start: %s", exc)
            raise SystemExit(2) from exc
        atexit.register(mtproxy_server.stop)
    demux: TcpDemux | None = None
    if demux_plan is not None:
        demux = TcpDemux(demux_plan[0], http_port=demux_plan[1],
                         mtproxy_port=demux_plan[2])
        try:
            demux.start()
        except Exception as exc:
            logger.error("port demultiplexer failed to start: %s", exc)
            raise SystemExit(2) from exc
        atexit.register(demux.stop)
    if cfg.telegram_proxy_url:
        # The URL itself is never logged - it may contain credentials.
        logger.info("Telegram traffic is routed through the configured proxy")

    cfg.download_temp_dir.mkdir(parents=True, exist_ok=True)
    cfg.mornye_config_dir.mkdir(parents=True, exist_ok=True)

    # ---- 2. persistence + startup recovery --------------------------------
    database = await open_database(cfg.database_path)
    repo = Repository(database)
    marked_parents, marked_items = await repo.startup_recover()
    if marked_parents or marked_items:
        logger.info(
            "startup recovery marked %d parent(s) / %d item(s) interrupted",
            marked_parents,
            marked_items,
        )
    purged = purge_temp_dir(cfg.download_temp_dir)
    if purged:
        logger.info("purged %d leftover temp file(s) from a previous run", purged)

    # ---- 3. Mornye adapter ------------------------------------------------
    adapter = RealMornyeAdapter(
        output_dir=cfg.download_temp_dir,
        config_dir=cfg.mornye_config_dir,
        services=cfg.mornye_services,
        registries=cfg.mornye_registries,
        local_extensions=cfg.mornye_local_extensions,
        timeout_s=cfg.mornye_timeout_s,
    )
    if cfg.mornye_registries:
        logger.info(
            "mornye registry sync enabled for %d URL(s) - extensions are "
            "installed/updated from them when the first job runs",
            len(cfg.mornye_registries),
        )
    if cfg.mornye_local_extensions:
        installed = await asyncio.to_thread(adapter.prepare_extensions)
        if installed:
            logger.info(
                "installed %d local extension(s): %s",
                len(installed),
                ", ".join(installed),
            )
    if not adapter.metadata_ready():
        logger.warning(
            "no Mornye metadata extensions detected - link resolution will "
            "fail until extensions are installed. Run 'python setup.py' and "
            "pick a registry URL or a local extensions folder "
            "(README: 'Mornye installation and extension selection')"
        )

    # ---- 4. Telegram + services -------------------------------------------
    bot_instance = build_bot(cfg.telegram_bot_token, proxy=cfg.telegram_proxy_url)
    try:
        me = await authorize_bot(bot_instance, attempts=cfg.telegram_connect_retries)
    except TelegramUnauthorizedError:
        logger.error("Telegram rejected the bot token - check TELEGRAM_BOT_TOKEN.")
        await _startup_failure(adapter, bot_instance, repo)
        raise SystemExit(3)
    except Exception as exc:
        logger.error(
            "could not reach Telegram after %d attempt(s): %s",
            max(1, cfg.telegram_connect_retries),
            exc,
        )
        if cfg.telegram_proxy_url is None:
            logger.error(
                "Telegram was contacted directly and never answered. If "
                "api.telegram.org is blocked or degraded on this network "
                "(a common cause of 'Bad Gateway'), set TELEGRAM_PROXY_URL in "
                ".env - e.g. socks5://127.0.0.1:1080 for a local proxy - and "
                "restart. See README 'Running behind a filtered network'."
            )
        else:
            logger.error(
                "The configured TELEGRAM_PROXY_URL did not get through to "
                "Telegram either - check that the proxy is running and "
                "reachable from this machine."
            )
        logger.error(
            "Transient Telegram-side 502s also happen; retrying in a few "
            "minutes usually works. Increase patience with "
            "TELEGRAM_CONNECT_RETRIES."
        )
        await _startup_failure(adapter, bot_instance, repo)
        raise SystemExit(3)
    logger.info("authorized as @%s", me.username)

    delivery = TelegramDelivery(bot_instance)
    from bot.cards import CardEditor
    from bot.notify import startup_terminal_fixup

    cards = CardEditor(repo, delivery)
    service = JobService(repo, adapter, cfg)
    worker = Worker(repo, adapter, delivery, cfg, cards=cards)
    service.bind_worker(worker)
    dispatcher = build_dispatcher(cfg, service, cards=cards, notifier=worker.notifier)
    # Startup fixup: interrupted cards fixed in place + still-owed terminal
    # summaries sent exactly once (persisted claims; restart-safe).
    await startup_terminal_fixup(repo, delivery, cards)

    try:
        await bot_instance.set_my_commands(
            [
                BotCommand(command=command, description=description)
                for command, description in COMMAND_DESCRIPTIONS
            ]
        )
    except Exception:
        logger.warning("could not register command list with Telegram", exc_info=True)

    # ---- 5. run ------------------------------------------------------------
    worker_task = asyncio.create_task(worker.run_forever(), name="mornye-worker")
    logger.info("bot is up (long polling); jobs, prefs and history in %s", cfg.database_path)
    try:
        await dispatcher.start_polling(
            bot_instance,
            allowed_updates=["message", "callback_query"],
        )
    finally:
        logger.info("polling stopped - shutting down")
        await worker.stop(cfg.shutdown_grace_s)
        try:
            await asyncio.wait_for(worker_task, timeout=cfg.shutdown_grace_s + 10)
        except TimeoutError:
            worker_task.cancel()
            await asyncio.gather(worker_task, return_exceptions=True)
        await adapter.aclose()
        await bot_instance.session.close()
        await repo.close()
        purge_temp_dir(cfg.download_temp_dir)
        if vnc_server is not None:
            vnc_server.stop()
        if proxy_server is not None:
            proxy_server.stop()
        if mtproxy_server is not None:
            mtproxy_server.stop()
        if demux is not None:
            demux.stop()
        logger.info("shutdown complete")


def run() -> None:
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        # aiogram handles SIGINT internally; this is just belt and braces.
        pass


if __name__ == "__main__":
    run()
