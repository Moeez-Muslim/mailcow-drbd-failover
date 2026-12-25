"""Things the documentation repeats. They have to change together."""

import re
from pathlib import Path

import mailcow_failover

ROOT = Path(__file__).parents[2]


def test_installation_guide_names_the_current_version():
    guide = (ROOT / "docs/installation.md").read_text()
    assert set(re.findall(r"\bv(\d+\.\d+\.\d+)\b", guide)) == {mailcow_failover.__version__}
