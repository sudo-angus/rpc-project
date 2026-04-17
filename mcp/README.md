# rpc-mcp

MCP server that wraps rpc-project's iOS system-state capabilities (crashes, processes, accessibility, filesystem, preferences, keychain, os_log, HAR network capture) as tools for a Coding Agent — specifically, for closed-loop verification after an app change: build → deploy → UI action → inspect system state → iterate.

See [`DESIGN.md`](./DESIGN.md) for the design rationale and the HAR mechanism details.

## Architecture

```
Claude Code (or any MCP client)
    │ MCP stdio
    ▼
rpc-mcp (Python, this package)
    │ TCP 5910  (usbmux-forwarded)
    ▼
rpcserver_ios  (iOS device or vphone VM — pre-installed in iosbinpack)
```

A single long-lived `rpcclient` TCP connection is held per MCP server process and reused across every tool call, so each call is a ms-level RPC hop instead of a 1.5–3 s Python cold start.

## Prerequisites

- A running iOS target with `rpcserver_ios` listening on port 5910. The iosbinpack image bundled with vphone has it pre-installed.
- **macOS host** (`oslog_fetch` and `har_fetch_since` shell out to `/usr/bin/log show`).
- [`uv`](https://github.com/astral-sh/uv) for dependency management.
- `pymobiledevice3` on the host (for usbmux forwarding + syslog collect). rpc-mcp will auto-locate it in common install paths (`~/Library/Python/*/bin`, `~/.local/bin`, `/opt/homebrew/bin`, a sibling vphone-cli `.venv`) even if it's not on PATH.
- These two forwards running in the background on the host:
  ```bash
  python3 -m pymobiledevice3 usbmux forward 2222 22222   # dropbear SSH (optional)
  python3 -m pymobiledevice3 usbmux forward 5910 5910    # rpcserver (required)
  ```
- Generated Python protos for rpcclient (fresh-clone only; already generated in the in-tree checkout):
  ```bash
  cd ../src  # rpc-project/src
  protoc --python_out=rpcclient/rpcclient/protos --proto_path=protos protos/*.proto
  touch rpcclient/rpcclient/protos/__init__.py
  ```

## Install

```bash
cd <path>/rpc-project/mcp
uv sync
```

`uv sync` pulls `mcp[cli]` and the sibling editable `rpcclient` package via `[tool.uv.sources]`.

## Register with Claude Code

```bash
claude mcp add rpc -- uv --directory <absolute-path-to>/rpc-project/mcp run rpc-mcp
```

Or hand-edit `~/.claude/settings.json`:

```json
{
  "mcpServers": {
    "rpc": {
      "command": "uv",
      "args": ["--directory", "<absolute-path-to>/rpc-project/mcp", "run", "rpc-mcp"]
    }
  }
}
```

Tools show up as `mcp__rpc__<tool_name>` after a Claude Code reload (`/mcp` → rpc → reconnect, or restart the app).

## Configuration

| Env var        | Default       | Description                                      |
|----------------|---------------|--------------------------------------------------|
| `RPC_MCP_HOST` | `127.0.0.1`   | rpcserver_ios host (local usbmux forward target) |
| `RPC_MCP_PORT` | `5910`        | rpcserver_ios TCP port                           |
| `RPC_MCP_UDID` | *(unset)*     | Force a specific device UDID for `pymobiledevice3 syslog collect`. rpc-mcp auto-detects the target in most cases: single attached device → picked directly; a mix of devices with exactly one vphone (ProductType `iPhone99,*`, Identifier prefix `0000FE01-`) → vphone picked automatically. Only set this when more than one vphone is attached, or you're deliberately targeting a real iPhone alongside a vphone. |

## Tools

Crash reports
| Tool | Behavior |
|---|---|
| `crashes_list(prefix="")` | List matching `.ips` paths. |
| `crashes_read(path)` | Read one `.ips` report as text (includes symbolicated stack in debug builds). |
| `crashes_clear(prefix="")` | Delete reports; return count removed. |

Processes
| Tool | Behavior |
|---|---|
| `process_alive(basename)` | Bool — is the process running. |
| `process_list(grep=None)` | `[{pid, basename, path}]`, optional substring filter. |
| `process_backtraces(basename)` | Sample every thread's backtrace — use when the process is alive but the UI is frozen. |

Accessibility
| Tool | Behavior |
|---|---|
| `ax_press(label, timeout=10)` | Exact-label match + press. Returns `False` if not found. First call auto-enables accessibility. |
| `ax_insert_text(label, text, timeout=5)` | Press to focus, then type. |
| `ax_press_sequence(labels)` | Press each label in order; returns per-label success list. |
| `ax_find_by_label_contains(substring)` | Escape hatch for dynamic text: first element whose label contains `substring` → `{label, identifier, frame}` or `None`. |

Filesystem
| Tool | Behavior |
|---|---|
| `fs_exists(path)` | Bool. |
| `fs_listdir(path)` | Directory entries. |
| `fs_read(path, max_bytes=10_485_760)` | `{path, size, data_base64}`. |

Preferences
| Tool | Behavior |
|---|---|
| `prefs_get_dict(bundle_id)` | NSUserDefaults plist for a bundle, JSON-safe. |

Keychain
| Tool | Behavior |
|---|---|
| `keychain_query_generic()` | Generic password entries — sensitive (raw `v_Data` included). |

os_log (unified logging)
| Tool | Behavior |
|---|---|
| `oslog_fetch(seconds_ago=10, process=None, subsystem=None, level="default", include=None, exclude=None)` | Fetch entries from the last N seconds via `pymobiledevice3 syslog collect` + `log show`. See below. |

`oslog_fetch` typical usage:
```python
# Agent's action
ax_press("Send")
time.sleep(1)
# See what the app logged in the last 5 s
oslog_fetch(seconds_ago=5, process="MyApp",
            include=["PlayerController", "NetworkManager"],
            exclude=["didUpdateTime", "hit cache"])
```
- `level`: `"default"` (default + error + fault) | `"info"` (adds info) | `"debug"` (adds debug).
- `include` / `exclude`: substring match on `eventMessage`, case-insensitive, OR-matched. `exclude` wins over `include`.
- First call of the session flips the system `<private>` un-redaction preference (writes `/Library/Preferences/Logging/com.apple.system.logging.plist` + SIGKILLs `logd`), so Swift string interpolations like `"error=\(error.localizedDescription)"` show real content instead of `<private>`. Idempotent across the session.
- One call takes ~4–5 s (device → host tracev3 collect). Safe to invoke concurrently; each call uses its own temp directory.

HAR network capture
| Tool | Behavior |
|---|---|
| `har_enable(bundle_id)` | Resolve `bundle_id` → pid, enable CFNetwork HAR logging for that process, return a mark timestamp. |
| `har_fetch_since(bundle_id, since)` | Collect + `log show` HAR entries emitted since `since`. ~5 s per call. |
| `har_disable(bundle_id)` | Turn off HAR for this bundle; global CFPref disabled when no captures remain. |

HAR captures HTTPS request/response plaintext (URL, headers, body) at the CFNetwork layer — no MITM, no cert injection required. Limited to apps that route through CFNetwork / `URLSession`; see `DESIGN.md` §4.4 for details and limits.

## Troubleshooting

- **"rpc connection lost and retry failed"** — rpcserver_ios isn't listening. Check the `5910` usbmux forward is up and the VM is running.
- **"pymobiledevice3 not found"** — install via `pipx install pymobiledevice3`. rpc-mcp searches common install locations automatically; if yours is somewhere exotic, symlink into `~/.local/bin`.
- **`oslog_fetch` / `har_fetch_since` fail with `pymobiledevice3 syslog collect failed: rc=1`** — most commonly this means more than one iOS device is attached and pymobiledevice3 is trying to ask interactively which one to use. rpc-mcp normally auto-picks the vphone in this case; if you see the error anyway (e.g. two vphones attached, or you want to target a specific real iPhone), read the `Multiple iOS devices …` error that rpc-mcp prints — it includes a labeled table with each device's name, product, and iOS version so you can pick the right `Identifier` to set as `RPC_MCP_UDID` on the MCP server process.
- **HAR returns 0 entries** — the app's network requests might be failing before CFNetwork records them (TLS handshake / DNS). Verify the app can actually reach the network.
- **os_log entries are still `<private>`** — the first `oslog_fetch` of the session should have flipped the pref. If not, inspect `/Library/Preferences/Logging/com.apple.system.logging.plist` for `Enable-Private-Data = true`.

## License

Same as the parent rpc-project (GPL-3.0).
