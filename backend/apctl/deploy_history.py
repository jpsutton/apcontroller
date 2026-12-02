"""Remember when each AP group was last deployed, and with what config.

The UI uses this to flag groups whose saved config no longer matches what was
last pushed to the access points ("changes pending"). A group's fingerprint is
a hash of exactly what a deploy would send: the per-host command documents and,
when the group opts in, the additional script. Editing an SSID, VLAN or host
that the group doesn't use leaves it untouched.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from apctl.deploy_service import build_deploy_document
from apctl.models import Group, RootConfig

HISTORY_FILE = "deploy-history.json"

# deploy_group's verbose output: one unindented "<name> (<ip>): <RESULT>" line per host.
_RESULT_RE = re.compile(r"^\S.*\): (OK|ERROR|UNREACHABLE)\b")


def group_fingerprint(cfg: RootConfig, group: Group) -> str:
    hosts = {h.id: h for h in cfg.hosts}
    docs = []
    for hid in group.host:
        host = hosts.get(hid)
        if not host or not host.enabled or not host.ipaddr or not host.username:
            continue
        docs.append([hid, build_deploy_document(cfg, group, host)])
    payload = {
        "docs": docs,
        "script": cfg.additional_script if group.useadditionalscript else None,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def count_results(output: str) -> tuple[int, int]:
    """Return (succeeded, attempted) parsed from verbose deploy output."""
    ok = total = 0
    for line in output.splitlines():
        m = _RESULT_RE.match(line)
        if m:
            total += 1
            ok += m.group(1) == "OK"
    return ok, total


def _path(state_dir: Path) -> Path:
    return state_dir / HISTORY_FILE


def load_history(state_dir: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(_path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record_deploy(
    state_dir: Path,
    group_id: str,
    *,
    fingerprint: str,
    ok: int | None,
    total: int | None,
    at: int | None = None,
) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    history = load_history(state_dir)
    history[group_id] = {
        "at": int(at if at is not None else time.time()),
        "fingerprint": fingerprint,
        "ok": ok,
        "total": total,
    }
    path = _path(state_dir)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(history), encoding="utf-8")
    os.replace(tmp, path)


def deploy_status(cfg: RootConfig, state_dir: Path) -> dict[str, dict[str, Any]]:
    history = load_history(state_dir)
    out: dict[str, dict[str, Any]] = {}
    for g in cfg.groups:
        rec = history.get(g.id)
        if not isinstance(rec, dict):
            out[g.id] = {"last_deployed": None, "ok": None, "total": None, "pending": True}
            continue
        out[g.id] = {
            "last_deployed": rec.get("at"),
            "ok": rec.get("ok"),
            "total": rec.get("total"),
            "pending": rec.get("fingerprint") != group_fingerprint(cfg, g),
        }
    return out
