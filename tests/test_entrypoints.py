"""The panel entry point (``main.py``) must import the bot without side effects.

Hosting panels like KataBump run ``python main.py``; importing the module in
a test must therefore not start polling - only calling ``run()`` may.
"""

from __future__ import annotations

from pathlib import Path

import main


def test_panel_entrypoint_imports_bot_run() -> None:
    assert callable(main.run)
    # Importing must not have started a polling loop: bot.main exposes run()
    # as a plain function, and the guard below keeps execution at __main__.
    source = Path(main.__file__).read_text(encoding="utf-8")
    assert 'if __name__ == "__main__":' in source
