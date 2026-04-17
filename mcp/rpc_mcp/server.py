"""rpc-mcp: MCP server exposing rpc-project system-state tools.

See ../DESIGN.md for the contract and rationale. Each tool is a thin wrapper
around the rpcclient sync API; connection management is delegated to
`connection.with_client`, which transparently handles a single reconnect on
transport failure.
"""

from __future__ import annotations

import atexit
import base64
import logging
import time
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from .connection import get_client, shutdown, with_client
from .har import bundle_id_to_pid, fetch_har_entries
from . import oslog
from .state import STATE


logger = logging.getLogger(__name__)
mcp = FastMCP("rpc")


# ---------------------------------------------------------------------------
# Crash reports
# ---------------------------------------------------------------------------


@mcp.tool()
def crashes_clear(prefix: str = "") -> int:
    """Delete crash reports whose filename starts with `prefix`.

    Returns the number of reports that were removed. Pass an empty prefix to
    clear every report in the device's CrashReporter directories.
    """

    def _do(c: Any) -> int:
        items = c.reports.crash_reports.list(prefixed=prefix)
        n = len(items)
        c.reports.crash_reports.clear(prefixed=prefix)
        return n

    return with_client(_do)


@mcp.tool()
def crashes_list(prefix: str = "") -> list[str]:
    """List the paths of crash reports (.ips) whose filename starts with `prefix`."""

    def _do(c: Any) -> list[str]:
        return [str(r.filename) for r in c.reports.crash_reports.list(prefixed=prefix)]

    return with_client(_do)


@mcp.tool()
def crashes_read(path: str) -> str:
    """Read a single crash report file from the device and return its text."""

    def _do(c: Any) -> str:
        data: bytes = c.fs.read_file(path)
        return bytes(data).decode("utf-8", errors="replace")

    return with_client(_do)


# ---------------------------------------------------------------------------
# Processes
# ---------------------------------------------------------------------------


@mcp.tool()
def process_alive(basename: str) -> bool:
    """Return True if any running process has the given executable basename."""

    def _do(c: Any) -> bool:
        for p in c.processes.list():
            if p.basename == basename:
                return True
        return False

    return with_client(_do)


@mcp.tool()
def process_list(grep: str | None = None) -> list[dict]:
    """List running processes. With `grep`, return only those whose basename contains the substring.

    Each entry has keys: pid, basename, path.
    """

    def _do(c: Any) -> list[dict]:
        result = []
        for p in c.processes.list():
            bn = p.basename
            if bn is None:
                continue
            if grep and grep not in bn:
                continue
            result.append({"pid": int(p.pid), "basename": bn, "path": p.path})
        return result

    return with_client(_do)


@mcp.tool()
def process_backtraces(basename: str) -> dict:
    """Sample all thread backtraces for the named process.

    Use when `process_alive(basename)` is True but the UI is unresponsive —
    the per-thread frames reveal whether the main thread is deadlocked,
    blocked on I/O, or stuck waiting on a semaphore.

    Returns {pid, threads: [{tid, frames: [str, ...]}]}.
    """

    def _do(c: Any) -> dict:
        p = c.processes.get_by_basename(basename)
        traces = p.backtraces()
        threads = []
        for bt in traces:
            threads.append({
                "tid": int(bt.thread_id),
                "frames": [
                    f"[{f.depth:3}] 0x{f.address:x} ({f.section} + 0x{f.offset:x}) {f.symbol_name}"
                    for f in bt.frames
                ],
            })
        return {"pid": int(p.pid), "threads": threads}

    return with_client(_do)


# ---------------------------------------------------------------------------
# Accessibility
# ---------------------------------------------------------------------------


def _ensure_ax(c: Any) -> None:
    if not STATE.ax_enabled:
        c.accessibility.enabled = True
        STATE.ax_enabled = True


@mcp.tool()
def ax_press(label: str, timeout: float = 10.0) -> bool:
    """Find an accessibility element by exact `label` and press it.

    Returns True on success, False if no element with that exact label was
    found within `timeout` seconds. The first call in a session automatically
    turns on `accessibility.enabled`.
    """
    from rpcclient.exceptions import ElementNotFoundError

    def _do(c: Any) -> bool:
        _ensure_ax(c)
        try:
            element = c.accessibility.wait_for_element_by_label(label, timeout=timeout)
        except ElementNotFoundError:
            return False
        element.press()
        return True

    return with_client(_do)


@mcp.tool()
def ax_insert_text(label: str, text: str, timeout: float = 5.0) -> bool:
    """Press the element matching `label` to focus it, then type `text` into it."""
    from rpcclient.exceptions import ElementNotFoundError

    def _do(c: Any) -> bool:
        _ensure_ax(c)
        try:
            element = c.accessibility.wait_for_element_by_label(label, timeout=timeout)
        except ElementNotFoundError:
            return False
        element.press()
        element.insert_text(text)
        return True

    return with_client(_do)


@mcp.tool()
def ax_press_sequence(labels: list[str]) -> list[bool]:
    """Press a list of accessibility labels in order; return a per-label success list.

    Each entry is True if that label was found and pressed, False otherwise.
    The sequence does not stop on a False — it continues, so the caller can
    see exactly which step failed.
    """
    from rpcclient.exceptions import ElementNotFoundError

    def _do(c: Any) -> list[bool]:
        _ensure_ax(c)
        out: list[bool] = []
        for label in labels:
            try:
                element = c.accessibility.wait_for_element_by_label(label, timeout=5.0)
                element.press()
                out.append(True)
            except ElementNotFoundError:
                out.append(False)
        return out

    return with_client(_do)


@mcp.tool()
def ax_find_by_label_contains(substring: str) -> dict | None:
    """Walk the primary app's accessibility tree and return the first element whose label contains `substring`.

    Returned dict has keys: label, identifier, frame ({x, y, width, height}).
    Returns None if no such element is found. This tool does *not* press — it
    is the escape hatch for when exact-label matching fails (dynamic text,
    localized strings, etc.).
    """

    def _do(c: Any) -> dict | None:
        _ensure_ax(c)
        app = c.accessibility.primary_app
        try:
            element = app.first_element
        except Exception:
            return None
        while element is not None:
            try:
                lbl = element.label
            except Exception:
                lbl = None
            if lbl and substring in lbl:
                frame = element.frame
                return {
                    "label": lbl,
                    "identifier": element.identifier,
                    "frame": {
                        "x": frame.origin.x,
                        "y": frame.origin.y,
                        "width": frame.size.width,
                        "height": frame.size.height,
                    },
                }
            try:
                element = element.next()
            except Exception:
                break
        return None

    return with_client(_do)


# ---------------------------------------------------------------------------
# Filesystem
# ---------------------------------------------------------------------------


@mcp.tool()
def fs_read(path: str, max_bytes: int = 10_485_760) -> dict:
    """Read a file from the device and return {path, size, data_base64}.

    `max_bytes` (default 10 MiB) is enforced before decoding; exceeding it
    raises. The payload is returned base64-encoded so arbitrary binary content
    round-trips safely through MCP's JSON transport.
    """

    def _do(c: Any) -> dict:
        data: bytes = bytes(c.fs.read_file(path))
        if len(data) > max_bytes:
            raise RuntimeError(
                f"file {path} is {len(data)} bytes, exceeds max_bytes={max_bytes}"
            )
        return {
            "path": path,
            "size": len(data),
            "data_base64": base64.b64encode(data).decode("ascii"),
        }

    return with_client(_do)


@mcp.tool()
def fs_exists(path: str) -> bool:
    """Return True if `path` exists on the device."""

    def _do(c: Any) -> bool:
        return bool(c.fs.accessible(path))

    return with_client(_do)


@mcp.tool()
def fs_listdir(path: str) -> list[str]:
    """List directory entries at `path`."""

    def _do(c: Any) -> list[str]:
        return list(c.fs.listdir(path))

    return with_client(_do)


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------


@mcp.tool()
def prefs_get_dict(bundle_id: str) -> dict:
    """Read the NSUserDefaults plist for `bundle_id` and return it as a dict.

    Equivalent to `defaults export <bundle_id> -` on macOS. Keys with
    non-JSON-serializable values (e.g. binary plists, dates) are converted to
    strings so the result is always JSON-safe.
    """

    def _do(c: Any) -> dict:
        d = c.preferences.cf.get_dict(application_id=bundle_id)
        return _jsonify(d)

    return with_client(_do)


# ---------------------------------------------------------------------------
# Keychain
# ---------------------------------------------------------------------------


@mcp.tool()
def keychain_query_generic() -> list[dict]:
    """Return all kSecClassGenericPassword entries from the device keychain.

    Sensitive: entries include the raw `v_Data` password bytes. Use only in
    controlled verification flows. Non-JSON-safe values are coerced to
    strings.
    """

    def _do(c: Any) -> list[dict]:
        return [_jsonify(d) for d in c.keychain.query_generic_passwords()]

    return with_client(_do)


# ---------------------------------------------------------------------------
# HAR capture
# ---------------------------------------------------------------------------


@mcp.tool()
def har_enable(bundle_id: str) -> float:
    """Enable CFNetwork HAR capture for the app with `bundle_id` and return a mark timestamp.

    Keep the returned unix timestamp; pass it to `har_fetch_since` later to
    retrieve HAR entries recorded since this moment. Resolves the bundle id to
    a running pid via Info.plist scanning (see har.bundle_id_to_pid).
    """

    def _do(c: Any) -> float:
        pid = bundle_id_to_pid(c, bundle_id)
        c.syslog.set_harlogger_for_process(True, pid)
        mark = time.time()
        STATE.har_active[bundle_id] = (pid, mark)
        return mark

    return with_client(_do)


@mcp.tool()
def har_fetch_since(bundle_id: str, since: float) -> list[dict]:
    """Pull HAR entries for `bundle_id` emitted on the device since the unix timestamp `since`.

    Must be preceded by `har_enable(bundle_id)`. Runs `pymobiledevice3 syslog
    collect` plus `log show` on the MCP host; each call takes ~5 seconds.
    Safe to call repeatedly with advancing `since` values for incremental
    polling.
    """
    if bundle_id not in STATE.har_active:
        raise RuntimeError(
            f"har_enable({bundle_id!r}) must be called before har_fetch_since"
        )
    pid = STATE.har_active[bundle_id][0]

    def _resolve_executable(c: Any) -> str | None:
        try:
            proc = c.processes.get_by_pid(pid)
            return proc.basename
        except Exception:
            return None

    executable = with_client(_resolve_executable)
    return fetch_har_entries(since=since, bundle_id=executable)


# ---------------------------------------------------------------------------
# os_log (unified logging)
# ---------------------------------------------------------------------------


@mcp.tool()
def oslog_fetch(
    seconds_ago: float = 10.0,
    process: str | None = None,
    subsystem: str | None = None,
    level: str = "default",
    include: list[str] | None = None,
    exclude: list[str] | None = None,
) -> list[dict]:
    """Return os_log entries emitted on the device in the last `seconds_ago` seconds.

    Typical use: do your UI action, sleep briefly, then call this to see what
    the target process logged. Unlike HAR, os_log is always-on — no enable
    step required. The first call of the session auto-flips the system
    preference that un-redacts `<private>` strings (Swift interpolations
    default to `.private`), so you see real content.

    Args:
      seconds_ago: time window size; look back this many seconds from now.
      process: optional process-name filter (e.g. "MyApp").
      subsystem: optional os_log subsystem filter (e.g. "com.you.foo").
      level: "default" | "info" | "debug" — controls verbosity. "default"
        returns only default/error/fault events; "info" also returns info;
        "debug" returns everything including debug-level.
      include: optional list of substrings; only keep entries whose message
        contains at least one of them (OR-matched, case-insensitive).
      exclude: optional list of substrings; drop any entry whose message
        contains one of them. exclude wins over include.

    Returns a list of {ts, process, pid, subsystem, category, level, message}.
    Each call takes ~4-5 seconds (device → host log-archive collect).
    """
    since = time.time() - max(seconds_ago, 0.1)

    def _prepare(c: Any) -> None:
        oslog.ensure_unredacted(c)

    with_client(_prepare)
    return oslog.fetch(
        since=since,
        process=process,
        subsystem=subsystem,
        level=level,
        include=include,
        exclude=exclude,
    )


# ---------------------------------------------------------------------------
# HAR shutdown
# ---------------------------------------------------------------------------


@mcp.tool()
def har_disable(bundle_id: str) -> None:
    """Disable HAR capture for `bundle_id`. Turns off the global CFPref when no captures remain."""

    def _do(c: Any) -> None:
        entry = STATE.har_active.pop(bundle_id, None)
        if entry is None:
            return
        pid = entry[0]
        try:
            c.syslog.set_harlogger_for_process(False, pid)
        except Exception as e:
            logger.warning("per-process HAR disable failed for %s: %s", bundle_id, e)
        if not STATE.har_active:
            c.syslog.set_har_capture_global(False)

    with_client(_do)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _jsonify(value: Any) -> Any:
    """Recursively coerce rpc return values into JSON-safe primitives."""
    if isinstance(value, dict):
        return {str(k): _jsonify(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonify(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    return str(value)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    atexit.register(shutdown)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
