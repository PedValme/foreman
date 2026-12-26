"""A notice of the computer's own when something new waits for the person (docs/rules.md, rule 19): off until they turn it
on with ``notify on``, per harness. It says how many things wait and no more: no repository, file or finding, because a
notice is read on a locked screen. The harness's part decides when; this module only knows how."""
from __future__ import annotations

import os
import subprocess
import sys

from foreman import detector

from . import core

KEY = "notify_computer"
SECONDS = 10


def is_on(host: core.Host) -> bool:
    from . import reviewer  # late: it loads the review
    chosen = reviewer._config().get(KEY)
    return host.notices and isinstance(chosen, dict) and chosen.get(host.name) is True


def _save(host: core.Host, on: bool) -> None:
    from . import reviewer
    data = reviewer._config()
    chosen = data.get(KEY) if isinstance(data.get(KEY), dict) else {}
    chosen.pop(host.name, None)
    if on:
        chosen[host.name] = True
    data[KEY] = chosen
    reviewer._write_config(data)


def _command(text: str) -> list:
    if sys.platform == "darwin":
        return ["/usr/bin/osascript", "-e", "on run argv", "-e", 'display notification (item 1 of argv) with title "Foreman"',
                "-e", "end run", text]
    if os.name != "nt":
        return [detector.program("notify-send"), "--app-name=Foreman", "Foreman", text]
    raise OSError("not available on Windows yet")


def send(text: str) -> str:
    """Shows it; "" or why it could not."""
    try:
        ran = subprocess.run(_command(text), stdin=subprocess.DEVNULL, capture_output=True, timeout=SECONDS)
    except (OSError, subprocess.SubprocessError) as e:
        return str(e)
    return "" if ran.returncode == 0 else ran.stderr.decode("utf-8", "replace").strip()[-200:] or "exit code %d" % ran.returncode


def arrived(host: core.Host, count) -> None:
    """Something new waits, ``count`` in all."""
    if isinstance(count, int) and not isinstance(count, bool) and count > 0 and is_on(host):
        problem = send("%d waiting for you" % count)
        if problem:
            core.logger.warning("foreman: the computer's notice could not be shown: %s", problem)


def configure(host: core.Host, rest: str) -> str:
    """``notify``, ``notify on``, ``notify off`` and, for a panel's one key, ``notify switch``."""
    choice = rest.strip().lower()
    if choice not in ("", "on", "off", "switch"):
        return "Foreman: `%s` or `%s`." % (host.person("notify on"), host.person("notify off"))
    if choice and not host.attended():
        return ("Foreman: notices on this computer are yours to turn on or off, and nobody is attending this session. "
                "Nothing was changed.")
    on = is_on(host)
    if choice:
        on = not on if choice == "switch" else choice == "on"
        problem = send("Notices are on") if on else ""
        if problem:
            return "Foreman: this computer could not show a notice, so they stay off: %s." % problem
        _save(host, on)
    return ("Foreman: notices on this computer are on in %s: one when something new waits for your decision. If you did not "
            "just see one, allow them in your system's settings. `%s` stops them." % (host.label, host.person("notify off"))
            if on and choice else "Foreman: notices on this computer are %s in %s. `%s` turns them %s." % (
                "on" if on else "off", host.label, host.person("notify " + ("off" if on else "on")), "off" if on else "on"))
