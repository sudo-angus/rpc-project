"""os_log fetching via pymobiledevice3 + `log show`.

Unlike HAR, os_log is always-on — the system streams messages into the tracev3
ring buffer under /var/db/diagnostics whether we ask or not. To read them we
just pull the window we care about retroactively:

    pymobiledevice3 syslog collect --start-time <unix_ts> <out_dir>
    # rename out_dir → *.logarchive
    /usr/bin/log show --archive <dir> --predicate '<filter>' --info --debug --style ndjson

One side-effect tax: Swift's `os.Logger` interpolates strings as `.private` by
default, so without unredaction, the Swift interpolation `"error=" + msg`
shows up in `log show` as literally `error=<private>`. We flip the system
unredaction pref lazily on the first fetch of the session (idempotent) so the
agent sees real content. See DESIGN.md §4.4 for the underlying mechanism
(same pipeline as HAR, different predicate).
"""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ._bin import find_pymobiledevice3, select_udid

logger = logging.getLogger(__name__)

_UNREDACT_LOCK = threading.Lock()
_UNREDACTED = False


def ensure_unredacted(client: Any) -> None:
    """Flip the system unredaction preference once per session.

    Writes Enable-Private-Data=True to the logging plist and SIGKILLs logd so
    the new pref is picked up. logd is a launchd job and restarts immediately.
    Subsequent calls are no-ops.
    """
    global _UNREDACTED
    with _UNREDACT_LOCK:
        if _UNREDACTED:
            return
        try:
            client.syslog.set_unredacted_logs(True)
            _UNREDACTED = True
            logger.info("os_log <private> redaction disabled for this session")
        except Exception as e:
            logger.warning("failed to disable <private> redaction (non-fatal): %s", e)
            # Still mark as tried so we don't kill logd repeatedly on every fetch.
            _UNREDACTED = True


def fetch(
    since: float,
    process: str | None = None,
    subsystem: str | None = None,
    level: str = "default",
    include: list[str] | None = None,
    exclude: list[str] | None = None,
) -> list[dict]:
    """Collect os_log for the window [since, now] and return parsed entries.

    level controls which `log show` verbosity flags we pass:
    - "default"  → default + error + fault only
    - "info"     → adds --info
    - "debug"    → adds --info --debug

    include/exclude are substring filters against `eventMessage`, applied
    after `log show` (Python side, case-insensitive). include is OR-matched;
    exclude wins over include.
    """
    mobiledevice3 = find_pymobiledevice3()
    if not mobiledevice3:
        raise RuntimeError(
            "pymobiledevice3 not found — required for syslog collect. "
            "Install it on the MCP host (`pipx install pymobiledevice3`)."
        )
    log_cli = "/usr/bin/log"
    if not Path(log_cli).exists():
        raise RuntimeError(f"{log_cli} missing — rpc-mcp must run on macOS")

    predicate = _build_predicate(process, subsystem)
    udid = select_udid(mobiledevice3)

    with tempfile.TemporaryDirectory(prefix="rpc_mcp_oslog_") as tmp:
        collect_dir = Path(tmp) / "collect"
        collect_dir.mkdir()
        collect_cmd = [mobiledevice3, "syslog", "collect"]
        if udid:
            # Pinning --udid avoids the interactive device picker pymobiledevice3
            # falls back to when more than one device is attached to the host.
            collect_cmd += ["--udid", udid]
        collect_cmd += ["--start-time", str(int(since)), str(collect_dir)]
        result = subprocess.run(
            collect_cmd,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "pymobiledevice3 syslog collect failed: "
                f"rc={result.returncode} stderr={result.stderr.strip()[:400]}. "
                "If multiple iOS devices are attached to this Mac, set "
                "RPC_MCP_UDID=<identifier> so pymobiledevice3 can target the "
                "right one non-interactively."
            )

        archive_dir = collect_dir.with_suffix(".logarchive")
        collect_dir.rename(archive_dir)

        cmd = [log_cli, "show", "--archive", str(archive_dir), "--style", "ndjson"]
        if predicate:
            cmd += ["--predicate", predicate]
        if level in ("info", "debug"):
            cmd.append("--info")
        if level == "debug":
            cmd.append("--debug")

        show = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if show.returncode != 0:
            raise RuntimeError(
                f"log show failed: rc={show.returncode} stderr={show.stderr.strip()[:400]}"
            )
        return _parse(show.stdout, since, include, exclude)


def _build_predicate(process: str | None, subsystem: str | None) -> str | None:
    clauses: list[str] = []
    if process:
        # `process` in `log show` matches the process name (basename of the
        # executable), which is what we get from `processes.list().basename`.
        clauses.append(f'process == "{_escape(process)}"')
    if subsystem:
        clauses.append(f'subsystem == "{_escape(subsystem)}"')
    if not clauses:
        return None
    return " AND ".join(clauses)


def _escape(value: str) -> str:
    # `log show` predicate strings are NSPredicate-ish; backslash-escape quotes.
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _parse(
    output: str,
    since: float,
    include: list[str] | None = None,
    exclude: list[str] | None = None,
) -> list[dict]:
    """Parse ndjson from `log show` into compact entries.

    `log show --archive` often returns the full archive's contents even when we
    collected a narrow window (the collect step does the real windowing, but
    tracev3 entries span chunk boundaries). We re-filter by timestamp here as
    insurance. include/exclude substring filters are applied against
    eventMessage case-insensitively.
    """
    inc = [p.casefold() for p in include] if include else None
    exc = [p.casefold() for p in exclude] if exclude else None
    entries: list[dict] = []
    for line in output.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts_str = record.get("timestamp")
        ts_epoch = _parse_timestamp(ts_str) if ts_str else None
        if ts_epoch is not None and ts_epoch < since:
            continue
        message = record.get("eventMessage") or ""
        if inc is not None or exc is not None:
            msg_f = message.casefold()
            if exc and any(pat in msg_f for pat in exc):
                continue
            if inc is not None and not any(pat in msg_f for pat in inc):
                continue
        entries.append({
            "ts": ts_str,
            "process": record.get("processImagePath", "").rsplit("/", 1)[-1] or None,
            "pid": record.get("processID"),
            "subsystem": record.get("subsystem"),
            "category": record.get("category"),
            "level": record.get("messageType"),
            "message": message,
        })
    return entries


def _parse_timestamp(ts: str) -> float | None:
    """Parse `log show` timestamps like `2026-04-17 12:34:56.123456-0700`.

    The ±HHMM suffix is critical: the device and host may be in different
    timezones (vphone defaults to PDT even when the host runs in HKT).
    `%z` makes strptime consume the offset and yield a tz-aware epoch.
    """
    try:
        import datetime as dt

        return dt.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S.%f%z").timestamp()
    except Exception:
        return None
