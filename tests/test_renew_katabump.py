from __future__ import annotations

import sys
from types import SimpleNamespace

from deploy.katabump import renew_katabump


def test_notification_failure_does_not_log_bot_token(monkeypatch, capsys) -> None:
    token = "123456789:secret-token-value"

    def fail_with_url(*args, **kwargs):
        raise RuntimeError(f"request failed for https://api.telegram.org/bot{token}/sendMessage")

    monkeypatch.setenv("RENEW_NOTIFY_BOT_TOKEN", token)
    monkeypatch.setenv("RENEW_NOTIFY_CHAT_ID", "123")
    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(post=fail_with_url))

    renew_katabump._notify("renewal failed")

    assert token not in capsys.readouterr().err
