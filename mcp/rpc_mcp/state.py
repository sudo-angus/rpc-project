"""Process-lifetime session state shared across MCP tool calls.

Everything here lives in the MCP server process memory only. When Claude Code
restarts the server, these values reset to their defaults — matching the
"every session is an independent verification loop" semantics.
"""

from dataclasses import dataclass, field


@dataclass
class SessionState:
    # Whether we have already flipped c.accessibility.enabled = True this session.
    ax_enabled: bool = False

    # bundle_id -> (pid, enabled_at_unix_ts) for currently-active HAR captures.
    # An empty dict means no HAR capture is active and the global CFPref can be
    # turned off on shutdown.
    har_active: dict[str, tuple[int, float]] = field(default_factory=dict)


STATE = SessionState()
