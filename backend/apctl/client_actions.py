"""Client actions run on the APs: kick (deauth), optionally with a ban.

hostapd exposes ``del_client`` on each BSS's ubus object. The AP may have
several BSSes, so the command loops over every ``hostapd.*`` object; the MAC
is validated and the JSON payload quoted, so neither reaches the shell as
anything but data.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from apctl.models import Host
from apctl.ssh_runner import SshConfig, ssh_exec
from apctl.validation import mac_address

MAX_BAN_SECS = 86400


def kick_command(mac: str, ban_secs: int = 0) -> str:
    """Shell command deauthenticating ``mac`` on every hostapd BSS.

    ``ban_time`` is in milliseconds, as hostapd's ubus interface expects.
    """
    m = mac_address(mac)
    ban = max(0, min(int(ban_secs), MAX_BAN_SECS)) * 1000
    payload = json.dumps(
        {"addr": m, "deauth": True, "ban_time": ban, "reason": 5}, separators=(",", ":")
    )
    return f"for o in $(ubus list 'hostapd.*'); do ubus call \"$o\" del_client {shlex.quote(payload)}; done"


async def kick_client(
    hosts: list[Host], mac: str, *, ban_secs: int, ssh_cfg: SshConfig
) -> list[dict[str, Any]]:
    """Run the kick on each host; returns one result per host tried."""
    cmd = kick_command(mac, ban_secs)
    results: list[dict[str, Any]] = []
    for h in hosts:
        if not (h.enabled and h.ipaddr and h.username):
            continue
        code, out, err = await ssh_exec(
            cmd,
            user=h.username,
            host=h.ipaddr,
            port=h.port,
            use_key=h.usekeyfile,
            keyfile=Path(h.keyfile) if h.keyfile else None,
            password=h.password,
            cfg=ssh_cfg,
        )
        results.append(
            {"host": h.id, "ok": code == 0, "output": (err or out).strip()[-300:]}
        )
    return results
