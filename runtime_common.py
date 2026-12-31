"""Shared runtime constants and proxy-bypassing HTTP helpers for WinControl_MCP.

Pure stdlib module with zero heavy dependencies so lightweight modules like
`tunnel_manager.py` never need to lazy-import `delegate_cli.py`.
"""

from __future__ import annotations

import os
import urllib.request
from typing import Any

APP_VERSION = "0.6.14"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
DETACHED_PROCESS = 0x00000008 if os.name == "nt" else 0
CREATE_NEW_PROCESS_GROUP = 0x00000200 if os.name == "nt" else 0

NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def no_proxy_urlopen(req: urllib.request.Request | str, timeout: float = 6.0) -> Any:
    """Open an HTTP(S) request bypassing system/environment HTTP proxies."""
    return NO_PROXY_OPENER.open(req, timeout=timeout)
