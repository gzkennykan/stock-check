"""Write a fund-flow snapshot for the latest trading day (daily-chain wrapper).

Why a wrapper instead of calling data.fund_flow directly
--------------------------------------------------------
``sync_daily.bat`` needs a **stable exit code** to decide whether to warn. Calling
``python -c "..."`` inline works but is brittle: a quoting mistake in the .bat
becomes a silent failure, and the exit code of a one-liner is easy to get wrong.
A real script keeps the contract testable.

Exit codes (deliberately mirrors tools/check_data_freshness.py's 0/4 style)
--------------------------------------------------------------------------
* ``0`` -- snapshot written, OR the run was a legitimate skip (pre-close /
  weekend / holiday / no-base-date). A skip is **normal** and must not be
  reported as a failure: the daily chain runs at 15:30-ish and during a holiday
  every run legitimately skips.
* ``4`` -- the snapshot could NOT be taken: the upstream (10jqka) call failed,
  returned empty, or the DB write failed. The daily chain treats this as a
  WARNING only (it must not block the selection/order steps that follow), but a
  non-zero code keeps it visible in the log and greppable by any sentinel.

Rationale for non-fatal
-----------------------
The fund-flow table is still unused by any factor/scoring path (audited: none of
``data/factors.py`` / ``data/ml_factors.py`` reference ``fund_flow_daily``). Its
collection is therefore **pure accumulation** for a future factor. Hard-failing
the whole daily chain on an external HTTP hiccup would lose the selection
signals and the order list -- exactly the silent-data-loss failure mode this
project has been fighting. Hence: warn loudly, continue.
"""
from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

EXIT_OK = 0        # written, or a legitimate skip
EXIT_FAILED = 4    # could not take the snapshot (upstream / DB error)


def main() -> int:
    from data.fund_flow import sync_fund_flow_snapshot

    try:
        res = sync_fund_flow_snapshot()
    except Exception as exc:  # never let an exception escape as a bare traceback
        print(f"[fund_flow] ERROR: unhandled exception: {exc!r}")
        return EXIT_FAILED

    if res is None or not isinstance(res, dict):
        print(f"[fund_flow] ERROR: unexpected return value: {res!r}")
        return EXIT_FAILED

    status = res.get("status")
    message = res.get("message", "")
    count = res.get("count", 0)
    date = res.get("date", "")

    if status == "ok":
        print(f"[fund_flow] ok date={date} count={count} :: {message}")
        return EXIT_OK
    if status == "skipped":
        # Normal on holidays / weekends / before close. Say so explicitly so
        # nobody greps a "skipped" line in the log and treats it as a defect.
        print(f"[fund_flow] skipped (normal, not a failure) :: {message}")
        return EXIT_OK

    print(f"[fund_flow] ERROR: status={status} date={date} :: {message}")
    return EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
