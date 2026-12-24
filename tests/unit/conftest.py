"""Load the tool from the role that installs it. It is a script, not a package."""

import importlib.util
import sys
from pathlib import Path

SOURCE = Path(__file__).parents[2] / "roles/failover/files/mailcow_failover.py"

spec = importlib.util.spec_from_file_location("mailcow_failover", SOURCE)
module = importlib.util.module_from_spec(spec)
sys.modules["mailcow_failover"] = module
spec.loader.exec_module(module)
