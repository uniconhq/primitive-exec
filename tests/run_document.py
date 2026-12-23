"""Run exec's step over `/work`, or the folder named, with the job a test wrote
in its `env.json`, the package store under its `server`. Mounted into the
image."""

import json
import sys
from pathlib import Path

sys.path.insert(0, "/usr/local/lib/unicon-exec")

from exec.main import step

work = Path(sys.argv[1] if len(sys.argv) > 1 else "/work")
env = json.loads((work / "env.json").read_text())
sys.exit(step(work, env | {"GITHUB_SERVER_URL": f"file://{work}/server"}))
