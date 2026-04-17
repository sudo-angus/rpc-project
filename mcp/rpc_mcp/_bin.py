"""Locate CLI dependencies in a few common spots.

MCP subprocesses spawned by Claude Code don't inherit the user's interactive
shell PATH, so tools installed via `pip install --user` (into
~/Library/Python/X.Y/bin) or similar often aren't on `shutil.which`. Before
giving up we check a handful of well-known locations; any hit updates PATH
for the lifetime of the server so child subprocesses see it too.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


def find_pymobiledevice3() -> str | None:
    """Return a usable `pymobiledevice3` executable path, or None if absent."""
    if hit := shutil.which("pymobiledevice3"):
        return hit

    candidates: list[Path] = []
    home = Path.home()
    # Homebrew and system Python installs (pip install --user)
    for py_dir in (home / "Library" / "Python").glob("*/bin/pymobiledevice3"):
        candidates.append(py_dir)
    # pipx
    candidates.append(home / ".local" / "bin" / "pymobiledevice3")
    # vphone-cli's bundled venv (common sibling install on this repo)
    candidates.append(
        home / "workspace" / "OpenSource" / "vphone-cli" / ".venv" / "bin" / "pymobiledevice3"
    )
    candidates.append(Path("/opt/homebrew/bin/pymobiledevice3"))
    candidates.append(Path("/usr/local/bin/pymobiledevice3"))

    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            _prepend_path(str(cand.parent))
            return str(cand)
    return None


def _prepend_path(directory: str) -> None:
    current = os.environ.get("PATH", "")
    parts = current.split(os.pathsep) if current else []
    if directory in parts:
        return
    os.environ["PATH"] = os.pathsep.join([directory, *parts])


def list_connected_devices(pymobiledevice3_path: str) -> list[dict]:
    """Return the JSON device list from `pymobiledevice3 usbmux list`.

    On any failure (malformed output, enumeration error, no such subcommand)
    returns an empty list — callers treat that as "don't know" and fall back
    to pymobiledevice3's own resolution.
    """
    # NB: `--no-color` is a pymobiledevice3-level global flag, not a
    # subcommand option; it has to precede `usbmux`. We pass it to keep stdout
    # clean JSON with no ANSI escapes to trip up the parser.
    try:
        result = subprocess.run(
            [pymobiledevice3_path, "--no-color", "usbmux", "list"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception as e:
        logger.warning("pymobiledevice3 usbmux list failed to execute: %s", e)
        return []
    if result.returncode != 0:
        logger.warning(
            "pymobiledevice3 usbmux list returned rc=%s stderr=%r",
            result.returncode,
            result.stderr.strip()[:200],
        )
        return []
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError:
        return []
    return parsed if isinstance(parsed, list) else []


def _is_vphone_device(device: dict) -> bool:
    """Heuristic: does this usbmux entry look like a vphone VM rather than real hardware?

    vphone advertises itself with `ProductType` in the `iPhone99,x` / `iPad99,x`
    range (Apple's internal pre-release marker that no shipped device uses),
    and typically with a 0000FE01-prefixed Identifier. Real iPhones report
    `iPhone14,x`, `iPhone15,x`, etc. The ProductType check is the primary
    signal; the Identifier prefix is a belt-and-suspenders fallback.
    """
    ptype = str(device.get("ProductType", ""))
    if ptype.startswith(("iPhone99", "iPad99")):
        return True
    ident = str(device.get("Identifier") or device.get("UDID") or "")
    return ident.startswith("0000FE01-")


def _describe_device(device: dict) -> str:
    """Produce a one-line `<udid>  "<name>"  <model>  iOS <ver>  [vphone]` label.

    Used in the multi-device error message so the human reading the log can
    tell at a glance which UDID belongs to which physical/virtual device,
    rather than staring at two opaque hex strings.
    """
    ident = device.get("Identifier") or device.get("UDID") or "?"
    name = device.get("DeviceName") or "?"
    ptype = device.get("ProductType") or "?"
    pver = device.get("ProductVersion") or "?"
    tag = "  [vphone]" if _is_vphone_device(device) else ""
    return f'{ident}  "{name}"  {ptype}  iOS {pver}{tag}'


def select_udid(pymobiledevice3_path: str) -> str | None:
    """Decide which device UDID to pass to pymobiledevice3 subcommands.

    Precedence:
    1. `RPC_MCP_UDID` env var (explicit override — always wins).
    2. Exactly one device connected — auto-return its Identifier.
    3. Multiple devices and exactly one of them looks like a vphone — prefer
       that one silently (rpc-mcp's primary use case is driving vphone in the
       self-working closed-loop; users with a personal iPhone plugged in
       alongside the VM shouldn't have to hand-look-up the vphone UDID).
    4. Multiple devices with no clear vphone (or multiple vphones) — raise
       with a labeled list (name, product, iOS version) so the user can see
       which UDID is which without re-running `usbmux list` themselves.
    5. Zero devices or enumeration unavailable — return None so callers omit
       `--udid` and let pymobiledevice3 fall back to its default behavior.

    Passing `--udid` even with a single connected device is harmless and
    avoids the interactive-prompt trap if a second device is plugged in
    between enumeration and the collect call.
    """
    override = os.environ.get("RPC_MCP_UDID", "").strip()
    if override:
        return override

    devices = list_connected_devices(pymobiledevice3_path)
    usable = [
        d for d in devices
        if (d.get("Identifier") or d.get("SerialNumber") or d.get("UDID"))
    ]

    if len(usable) == 0:
        return None
    if len(usable) == 1:
        d = usable[0]
        return str(d.get("Identifier") or d.get("SerialNumber") or d.get("UDID"))

    vphones = [d for d in usable if _is_vphone_device(d)]
    if len(vphones) == 1:
        picked = vphones[0]
        ident = str(picked.get("Identifier") or picked.get("UDID"))
        logger.info(
            "multiple iOS devices connected; auto-selected vphone %s (%s)",
            ident,
            picked.get("ProductType"),
        )
        return ident

    labels = "\n  ".join(_describe_device(d) for d in usable)
    raise RuntimeError(
        f"Multiple iOS devices ({len(usable)}) are connected to this Mac and "
        f"rpc-mcp can't unambiguously pick one:\n  {labels}\n"
        "pymobiledevice3 would prompt interactively for selection and hang this "
        "MCP call. Set RPC_MCP_UDID=<identifier> on the MCP server process to "
        "pick one of the entries above."
    )
