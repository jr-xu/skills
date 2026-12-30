"""Read-only TaskBoard monitor."""

from pathlib import Path
import sys

# TaskBoard's standalone scripts import their siblings by module name.
_scripts = str(Path(__file__).resolve().parents[1] / "scripts")
if _scripts not in sys.path:
    sys.path.insert(0, _scripts)
