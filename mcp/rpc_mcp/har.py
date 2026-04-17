"""HAR capture helpers.

HAR entries are emitted as os_log messages under subsystem=com.apple.CFNetwork,
category=HAR. To retrieve them we:

1. Enable CFNetwork HAR for the target pid (rpcclient.syslog).
2. Run `pymobiledevice3 syslog collect --start-time <unix_ts>` to pull a
   tracev3 snapshot since a given mark.
3. Rename the collected dir to `*.logarchive` so `log show --archive` accepts it.
4. Run `log show --archive <dir>.logarchive --predicate '...' --info --debug
   --style ndjson` and parse the ndjson lines, extracting the embedded HAR JSON
   from each eventMessage.

See DESIGN.md §4.4 for the full mechanism and rationale.
"""

from __future__ import annotations

import json
import logging
import plistlib
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ._bin import find_pymobiledevice3, select_udid

logger = logging.getLogger(__name__)


def bundle_id_to_pid(client: Any, bundle_id: str) -> int:
    """Resolve a bundle identifier to its running pid on the device.

    Process basename ≠ bundle id in many real apps (e.g. the Pippit app ships
    as `Pippit`, bundle id `com.bytedance.commercepro`). We scan installed app
    bundles for Info.plist, match on CFBundleIdentifier, then look the
    resulting CFBundleExecutable up in the live process list.
    """
    bundles_root = "/private/var/containers/Bundle/Application"
    try:
        container_dirs = client.fs.listdir(bundles_root)
    except Exception as e:
        raise RuntimeError(f"failed to list {bundles_root}: {e}") from e

    executable: str | None = None
    for container in container_dirs:
        container_path = f"{bundles_root}/{container}"
        try:
            entries = client.fs.listdir(container_path)
        except Exception:
            continue
        app_dirs = [e for e in entries if e.endswith(".app")]
        for app_dir in app_dirs:
            plist_path = f"{container_path}/{app_dir}/Info.plist"
            try:
                plist_bytes = client.fs.read_file(plist_path)
            except Exception:
                continue
            try:
                info = plistlib.loads(bytes(plist_bytes))
            except Exception:
                continue
            if info.get("CFBundleIdentifier") == bundle_id:
                executable = info.get("CFBundleExecutable")
                break
        if executable:
            break

    if not executable:
        raise RuntimeError(f"no installed bundle matches CFBundleIdentifier={bundle_id!r}")

    try:
        proc = client.processes.get_by_basename(executable)
    except Exception as e:
        raise RuntimeError(
            f"bundle {bundle_id!r} (executable {executable!r}) is not currently running: {e}"
        ) from e
    return int(proc.pid)


def fetch_har_entries(since: float, bundle_id: str | None = None) -> list[dict]:
    """Collect os_log since `since` and extract HAR entries.

    If `bundle_id` is supplied, filter to entries whose processImagePath
    basename matches the bundle's executable name. With `bundle_id=None` we
    return every HAR entry in the window (useful for debugging).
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

    udid = select_udid(mobiledevice3)

    with tempfile.TemporaryDirectory(prefix="rpc_mcp_har_") as tmp:
        collect_dir = Path(tmp) / "collect"
        collect_dir.mkdir()
        # pymobiledevice3 syslog collect writes into the directory we pass,
        # and the directory must be renamed *.logarchive before `log show` will
        # accept it via --archive.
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
            timeout=120,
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

        show = subprocess.run(
            [
                log_cli,
                "show",
                "--archive",
                str(archive_dir),
                "--predicate",
                'subsystem == "com.apple.CFNetwork" AND category == "HAR"',
                "--info",
                "--debug",
                "--style",
                "ndjson",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if show.returncode != 0:
            raise RuntimeError(
                f"log show failed: rc={show.returncode} stderr={show.stderr.strip()[:400]}"
            )
        return _parse_log_show_ndjson(show.stdout, bundle_id)


def _parse_log_show_ndjson(output: str, bundle_id_executable: str | None) -> list[dict]:
    """Parse ndjson from `log show` and extract embedded HAR JSON entries."""
    entries: list[dict] = []
    for line in output.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            # `log show` emits a one-line "Filtering the log data..." banner.
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue

        if bundle_id_executable:
            image_path = record.get("processImagePath") or ""
            if Path(image_path).name != bundle_id_executable:
                continue

        event = record.get("eventMessage", "")
        # eventMessage is the HAR JSON itself for HAR category logs.
        try:
            har_entry = json.loads(event)
        except json.JSONDecodeError:
            # Occasionally non-HAR diagnostic lines slip through the predicate;
            # skip anything that isn't structured JSON.
            continue
        har_entry["_processImagePath"] = record.get("processImagePath")
        har_entry["_timestamp"] = record.get("timestamp")
        entries.append(har_entry)
    return entries
