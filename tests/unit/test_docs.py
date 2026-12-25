"""Things the documentation repeats. They have to change together."""

import re
import runpy
from pathlib import Path

import mailcow_failover

ROOT = Path(__file__).parents[2]


def test_chart_shows_the_table_of_the_readme():
    script = runpy.run_path(str(ROOT / "docs/images/outages.py"))
    rows = script["outages"]((ROOT / "README.md").read_text())
    assert len(rows) == 12
    chart = (ROOT / "docs/images/outages.svg").read_text()
    assert chart == script["draw"](rows), "run docs/images/outages.py"


def test_installation_guide_names_the_current_version():
    guide = (ROOT / "docs/installation.md").read_text()
    assert set(re.findall(r"\bv(\d+\.\d+\.\d+)\b", guide)) == {mailcow_failover.__version__}
