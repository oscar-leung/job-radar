"""What a log line may say.

GitHub shows the Actions logs of a public repo to everyone, the same as the code. So when a
lane runs there, a line may say how many and what kind, never which: no employer, role,
posting id, link, email subject, model-written text or raw error message. Run locally, the
same lines keep their detail, which is what you want when something breaks.

    log.warning("skipped %s: %s", ref(p.external_id), why(err))

evals/test_log_privacy.py fails if a log or print call in this package starts to pass a value
nobody has reviewed. Standard library only.
"""
from __future__ import annotations

import os
import sys
import traceback

HIDDEN = "[hidden]"
_ON = ("1", "true", "yes")


def public_logs() -> bool:
    """True when stdout and stderr end up in a log other people can read. GitHub sets
    GITHUB_ACTIONS on every run and a workflow cannot override it; CI covers other runners."""
    return any(os.getenv(k, "").strip().lower() in _ON for k in ("GITHUB_ACTIONS", "CI"))


def ref(value: object) -> str:
    """Something that names a posting, employer, role, tracker row or email, for a log line."""
    return HIDDEN if public_logs() else str(value)


def why(error: BaseException) -> str:
    """An error, for a log line. Error text can carry a posting link, a tracker page or a piece
    of a model reply, so a public log gets the error class and the HTTP status only."""
    if not public_logs():
        return str(error) or type(error).__name__
    status = getattr(error, "status_code", None)
    if not isinstance(status, int):
        status = getattr(getattr(error, "response", None), "status_code", None)
    return type(error).__name__ + (f" (HTTP {status})" if isinstance(status, int) else "")


def crash_report(error: BaseException) -> str:
    """Where an uncaught error happened (file, line, function, source line) and its class, for a
    public log. Python's own traceback would end with the error text."""
    frames = "".join(traceback.format_tb(error.__traceback__))
    return f"Traceback (error text hidden on a public log):\n{frames}{why(error)}\n"


def run_guarded(entry) -> None:
    """Run a command-line entry point. On a public log an uncaught error prints crash_report
    and exits 1; locally the normal traceback is left alone."""
    try:
        entry()
    except Exception as error:
        if not public_logs():
            raise
        sys.stderr.write(crash_report(error))
        raise SystemExit(1) from None
