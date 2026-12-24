"""The `images.json` a release gives unicon-platform, as `release.yaml` writes it."""

import json
import os
import subprocess
from pathlib import Path

import yaml

RELEASE = Path(__file__).parents[1] / ".github" / "workflows" / "release.yaml"
IMAGE = "ghcr.io/uniconhq/primitive-exec"
DIGEST = "sha256:" + "a" * 64


def test_a_release_names_its_image_exec_as_unicon_platform_reads_it(
    tmp_path: Path,
) -> None:
    steps = yaml.safe_load(RELEASE.read_text())["jobs"]["release"]["steps"]
    [write] = [step["run"] for step in steps if step.get("name") == "Write images.json"]

    given = {"IMAGE": IMAGE, "GITHUB_REF_NAME": "v5.0.1", "DIGEST": DIGEST}
    subprocess.run(
        ["bash", "-ec", write], cwd=tmp_path, env=os.environ | given, check=True
    )

    released = json.loads((tmp_path / "images.json").read_text())
    assert released["images"] == {"exec": f"{IMAGE}:v5.0.1@{DIGEST}"}
