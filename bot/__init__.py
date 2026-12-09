"""Private Mornye Telegram bot.

Layered application:

- :mod:`bot.config`      - environment configuration, validated at startup
- :mod:`bot.logsetup`    - logging setup with secret redaction
- :mod:`bot.models`      - job statuses and domain dataclasses
- :mod:`bot.db`          - SQLite connection and migrations
- :mod:`bot.repo`        - persistence repository (all SQL lives here)
- :mod:`bot.mornye`      - Mornye adapter boundary (provider-specific code only)
- :mod:`bot.service`    - job lifecycle service used by Telegram handlers
- :mod:`bot.worker`      - single background worker that runs items one at a time
- :mod:`bot.ui`          - user-facing text building, keyboards, escaping
- :mod:`bot.handlers`    - aiogram routers (commands, links, callbacks)
- :mod:`bot.delivery`    - Telegram delivery boundary (text + documents)
- :mod:`bot.main`        - wiring, startup recovery, graceful shutdown
"""

__version__ = "0.1.0"
