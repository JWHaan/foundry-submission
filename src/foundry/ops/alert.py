"""Optional push alert for host jobs that need a human before the open.

Disabled unless ``FOUNDRY_ALERT_URL`` is set (in ``/etc/foundry/foundry.env``). The URL
receives a plain-text POST with a ``Title`` header, the shape ntfy.sh topics accept; most
webhook relays take it as well. Messages carry job names, exit codes and check names only,
never tokens, account numbers or order details. Sending is best effort: an alert failure
is printed and never changes a job's exit code.

    python -m foundry.ops.alert <job> <exit_code>
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence

ALERT_ENV = "FOUNDRY_ALERT_URL"

#: Why a non-zero exit matters, per job (shown in the alert body).
MEANING = {
    ("cycle", 3): "cycle stopped before completing (see journalctl -u foundry-cycle)",
    ("cycle", 4): (
        "cycle completed on a degraded cloud seat; if it sealed with no_orders, "
        "a signed retry can still run before the executor deadline"
    ),
    ("eod", 2): "EOD refused: reconciliation or kill switch needs attention",
    ("rehearsal", 3): "nightly rehearsal stopped before S6",
    ("rehearsal", 4): "nightly rehearsal: a real cloud seat defaulted or timed out",
}


def send_alert(title: str, lines: Sequence[str], *, url: str | None = None) -> bool:
    target = url if url is not None else os.environ.get(ALERT_ENV, "")
    if not target:
        return False
    body = "\n".join(lines)[:2000]
    try:
        import httpx

        response = httpx.post(
            target,
            content=body.encode("utf-8"),
            headers={"Title": title[:200], "Priority": "high"},
            timeout=10,
        )
        response.raise_for_status()
    except Exception as exc:
        print(f"alert: delivery failed: {type(exc).__name__}", file=sys.stderr)
        return False
    return True


def job_alert(job: str, code: int) -> bool:
    meaning = MEANING.get((job, code), "job failed (see journalctl)")
    return send_alert(f"Foundry {job} exit {code}", [meaning])


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2 or not args[1].lstrip("-").isdigit():
        print("usage: python -m foundry.ops.alert <job> <exit_code>", file=sys.stderr)
        return 0
    job_alert(args[0], int(args[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
