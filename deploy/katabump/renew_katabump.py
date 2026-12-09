#!/usr/bin/env python3
"""Renew a free KataBump server from CI (GitHub Actions).

KataBump's free plan expires every 4 days and renewal is manual by design
(only paid plans auto-renew). This script performs the same clicks a human
would: log into the dashboard, open the server page, press "Renew now" and
confirm the modal. The login is protected by Cloudflare Turnstile, so a
real (headless-capable) browser is used via SeleniumBase's UC mode - the
same approach used by the public auto-renew projects in this ecosystem.

Environment variables (all required unless noted):

    KATABUMP_EMAIL         account email
    KATABUMP_PASSWORD      account password
    KATABUMP_SERVER_ID     last path segment of the server URL on
                           dashboard.katabump.com (e.g. .../server/abcd1234)

Optional failure/success notifications (Telegram):

    RENEW_NOTIFY_BOT_TOKEN bot token allowed to message the chat below
    RENEW_NOTIFY_CHAT_ID   numeric chat id

Exit codes: 0 = renewed (or already fine), 3 = renewal window not open
yet (not an error - the next scheduled run will retry), 1 = failure.
"""

from __future__ import annotations

import os
import sys
import time

DASHBOARD = "https://dashboard.katabump.com"
SERVER_PAGE = DASHBOARD + "/server/"


def _notify(message: str) -> None:
    """Best-effort Telegram notification; never changes the exit code."""
    token = os.environ.get("RENEW_NOTIFY_BOT_TOKEN", "")
    chat_id = os.environ.get("RENEW_NOTIFY_CHAT_ID", "")
    if not token or not chat_id:
        return
    try:
        import requests

        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message},
            timeout=15,
        ).raise_for_status()
    except Exception as exc:  # notification is strictly optional
        # requests exceptions can include the request URL, which embeds the
        # bot token in Telegram's API path.
        print(
            f"[notify] could not send Telegram message ({type(exc).__name__})",
            file=sys.stderr,
        )


def _alert_text(sb) -> str:
    try:
        return sb.execute_script(
            """
            const els = document.querySelectorAll('.alert, .toast-body');
            return Array.from(els).map(e => e.innerText).join(' | ');
            """
        )
    except Exception:
        return ""


def _login(sb, email: str, password: str) -> bool:
    print("[1/4] opening the login page")
    sb.open(DASHBOARD + "/auth/login")
    sb.wait_for_element('input[name="email"], input[type="email"]', timeout=30)
    sb.send_keys('input[name="email"], input[type="email"]', email)
    sb.send_keys('input[name="password"], input[type="password"]', password)
    sb.click('button[type="submit"]')

    # Cloudflare Turnstile may appear; UC mode can click it.
    for attempt in range(1, 6):
        if "/login" not in sb.get_current_url():
            return True
        print(f"[2/4] waiting for the captcha check (attempt {attempt}/5)")
        try:
            sb.uc_gui_click_captcha()
        except Exception as exc:
            print(f"      captcha helper: {type(exc).__name__}: {exc}")
        time.sleep(5)
        if "/login" not in sb.get_current_url():
            return True
    return "/login" not in sb.get_current_url()


def _open_server(sb, server_id: str) -> bool:
    print(f"[3/4] opening server {server_id}")
    sb.open(SERVER_PAGE + server_id)
    sb.sleep(3)
    if "/login" in sb.get_current_url():
        print("[!] bounced back to the login page - session not valid")
        return False
    return True


def _renew(sb) -> int:
    print("[4/4] looking for the Renew button")
    try:
        sb.execute_script(
            """
            const btn = document.querySelector(
                'button[data-bs-target="#renew-modal"]');
            if (btn) { btn.scrollIntoView({block: 'center'}); }
            """
        )
        renew_btn = sb.find_element(
            'button[data-bs-target="#renew-modal"]', timeout=15
        )
    except Exception:
        alert = _alert_text(sb).lower()
        if "renew" in alert:
            print(f"[i] dashboard says: {alert}")
            return 3
        print("[!] no Renew button on the server page")
        print(
            "    The renewal window opens 2 days before expiry; the server "
            "page's 'Expires on' field (Overview > Information) shows the date."
        )
        return 3

    renew_btn.click()
    print("    renewal dialog opened, confirming")
    try:
        submit = sb.find_element(
            '#renew-modal button[type="submit"], '
            '#renew-modal .btn-primary, '
            '#renew-modal button:not([data-bs-dismiss])',
            timeout=15,
        )
        submit.click()
    except Exception as exc:
        print(f"[!] could not press the confirm button: {exc}")
        return 1

    sb.sleep(5)
    alert = _alert_text(sb)
    lowered = alert.lower()
    if "success" in lowered or "renewed" in lowered:
        print(f"[+] renewed: {alert}")
        return 0
    if "already" in lowered or "can't renew" in lowered or "cannot renew" in lowered:
        # Window not open yet or already renewed - both are fine.
        print(f"[i] nothing to do right now: {alert}")
        return 0 if "already" in lowered else 3
    if alert:
        print(f"[!] dashboard responded: {alert}")
    else:
        print("[!] no confirmation message appeared - check the dashboard")
    return 1


def main() -> int:
    email = os.environ.get("KATABUMP_EMAIL", "")
    password = os.environ.get("KATABUMP_PASSWORD", "")
    server_id = os.environ.get("KATABUMP_SERVER_ID", "").strip().rstrip("/")
    server_id = server_id.rsplit("/", 1)[-1]  # tolerate a full URL pasted in
    missing = [
        name
        for name, value in (
            ("KATABUMP_EMAIL", email),
            ("KATABUMP_PASSWORD", password),
            ("KATABUMP_SERVER_ID", server_id),
        )
        if not value
    ]
    if missing:
        print(f"Missing environment variable(s): {', '.join(missing)}", file=sys.stderr)
        return 1

    from seleniumbase import SB

    # uc_gui_click_captcha needs a real (virtual) display; the workflow runs
    # under xvfb, so headless stays off there. Set RENEW_HEADLESS=1 to
    # override when no display is available (captcha clicking may fail).
    headless = os.environ.get("RENEW_HEADLESS", "0") == "1"
    with SB(uc=True, headless=headless, ads_skip=True) as sb:
        if not _login(sb, email, password):
            print("[!] login did not complete (wrong credentials or captcha)")
            _notify("KataBump renewal FAILED: could not log in.")
            return 1
        if not _open_server(sb, server_id):
            _notify("KataBump renewal FAILED: could not open the server page.")
            return 1
        result = _renew(sb)
        if result == 0:
            _notify("KataBump server renewed successfully.")
        elif result == 3:
            _notify("KataBump renewal window not open yet - will retry next run.")
        else:
            _notify("KataBump renewal FAILED - check the workflow logs.")
        return result


if __name__ == "__main__":
    sys.exit(main())
