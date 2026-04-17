"""Lazy rpcclient connection management for the MCP server.

Semantics (per DESIGN.md §5.2):
- Don't connect when the server starts; connect on first tool call.
- Keep a single process-global client and share it across tools.
- On any transport-level failure, drop the cached client and reconnect once.
  If the second attempt also fails, surface a clear RuntimeError to the LLM.
- On the first successful connect, reset the global HAR CFPref so we recover
  from any prior crash that left it enabled (DESIGN.md §4.4 "crash recovery").
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Any, Callable, TypeVar

logger = logging.getLogger(__name__)

_CLIENT_LOCK = threading.Lock()
_CLIENT: Any | None = None
_STARTUP_RESET_DONE = False

T = TypeVar("T")


def _host_port() -> tuple[str, int]:
    host = os.environ.get("RPC_MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("RPC_MCP_PORT", "5910"))
    return host, port


def _new_client() -> Any:
    """Create a fresh rpcclient connected over TCP."""
    # Import lazily so that a missing rpcclient install only fails at first
    # tool invocation, not at server import time.
    from rpcclient.client_manager import ClientManager

    host, port = _host_port()
    logger.info("connecting rpcclient to %s:%s", host, port)
    client = ClientManager().create(mode="tcp", hostname=host, port=port)
    return client


def _startup_reset(client: Any) -> None:
    """Clear lingering HAR global CFPref from a previous server crash.

    This operation is idempotent and cheap; see DESIGN.md §4.4 "crash recovery
    and startup cleanup". If the reset itself fails (e.g. syslog subsystem not
    available on this rpcserver build) we log and continue — the server is
    still usable for non-HAR tools.
    """
    global _STARTUP_RESET_DONE
    if _STARTUP_RESET_DONE:
        return
    try:
        client.syslog.set_har_capture_global(False)
    except Exception as e:
        logger.warning("startup HAR reset failed (non-fatal): %s", e)
    _STARTUP_RESET_DONE = True


def get_client() -> Any:
    """Return the shared rpcclient, creating it on first call."""
    global _CLIENT
    with _CLIENT_LOCK:
        if _CLIENT is None:
            _CLIENT = _new_client()
            _startup_reset(_CLIENT)
        return _CLIENT


def _drop_client() -> None:
    global _CLIENT
    with _CLIENT_LOCK:
        _CLIENT = None


def with_client(fn: Callable[[Any], T]) -> T:
    """Run `fn(client)` with one automatic reconnect on connection loss."""
    try:
        return fn(get_client())
    except Exception as e:
        if not _is_connection_error(e):
            raise
        logger.warning("rpcclient connection lost (%s); reconnecting once", e)
        _drop_client()
        try:
            return fn(get_client())
        except Exception as e2:
            if _is_connection_error(e2):
                raise RuntimeError(f"rpc connection lost and retry failed: {e2}") from e2
            raise


def _is_connection_error(e: BaseException) -> bool:
    """Heuristic: transport-level failure that warrants a reconnect."""
    if isinstance(e, (ConnectionError, BrokenPipeError, OSError, EOFError)):
        return True
    try:
        from rpcclient.exceptions import FailedToConnectError, ServerDiedError

        if isinstance(e, (FailedToConnectError, ServerDiedError)):
            return True
    except Exception:
        pass
    # The rpcclient sometimes surfaces transport failures as plain
    # RpcClientException subclasses with "connection" / "died" in the message.
    msg = str(e).lower()
    return "connection" in msg and ("reset" in msg or "closed" in msg or "refused" in msg)


def shutdown() -> None:
    """Best-effort cleanup: turn off global HAR CFPref, then drop the client."""
    global _CLIENT
    with _CLIENT_LOCK:
        client = _CLIENT
        _CLIENT = None
    if client is None:
        return
    try:
        client.syslog.set_har_capture_global(False)
    except Exception as e:
        logger.warning("shutdown HAR reset failed (non-fatal): %s", e)
