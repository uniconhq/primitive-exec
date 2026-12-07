"""Run exec's step over `/work` with the job a test wrote in `/work/env.json`,
the package store under `/work/server`. Mounted into the image."""

import json
import sys
from pathlib import Path

sys.path.insert(0, "/usr/local/lib/unicon-exec")

from exec.main import step

work = Path("/work")
env = json.loads((work / "env.json").read_text())
sys.exit(step(work, env | {"GITHUB_SERVER_URL": "file:///work/server"}))
