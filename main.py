"""Entry point for hosting panels (KataBump and similar).

The panel runs ``python <PY FILE>`` from the server root, with the project
files and the ``.env`` file sitting next to this script.  ``python -m bot``
remains the canonical way to start the bot from a terminal; this file just
makes the same startup work for panels that expect a single ``main.py``.

Startup behavior is identical: ``.env`` from the working directory is
loaded, configuration is validated fail-fast, and the single polling loop
plus the single worker start (see ``bot/main.py``).
"""

from __future__ import annotations

from bot.main import run

if __name__ == "__main__":
    run()
