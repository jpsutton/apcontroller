"""Static checks on the on-AP deploy agent (busybox ash, no test runner there).

Both bugs these catch shipped once: a helper that was called but never
defined, and a redirection to a variable set further down, which makes ash
exit on the spot and so silently skipped every deploy.
"""

import re
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "share" / "apcontroller" / "apcontroller-agent-setconfig"


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_every_called_helper_is_defined() -> None:
    text = _text()
    defined = set(re.findall(r"^function ([a-z_][a-z0-9_]*)\(\)", text, re.M))
    called = set()
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#") or s.startswith("function "):
            continue
        for m in re.finditer(r"(?:^|[;&|(]\s*|\bif\s+|\b!\s+|\$\()([a-z][a-z0-9]*_[a-z0-9_]+)\b(?!=)", s):
            called.add(m.group(1))
    # jshn helpers come from /usr/share/libubox/jshn.sh.
    missing = sorted(c for c in called if c not in defined and not c.startswith(("json_", "_json")))
    assert missing == []


def test_files_are_named_before_top_level_use() -> None:
    lines = _text().splitlines()
    for var in ("RATE_CONF", "SCHED_CONF"):
        assigned = next(i for i, ln in enumerate(lines) if ln.startswith(f"{var}="))
        used = next(i for i, ln in enumerate(lines) if not ln[:1].isspace() and f"${var}" in ln.replace("{", "").replace("}", "")
                    and not ln.startswith(f"{var}="))
        assert assigned < used, f"{var} used on line {used + 1} before it is set on line {assigned + 1}"
