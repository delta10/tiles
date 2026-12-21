"""Guard that the Docker base images use the Python version the lock file pins."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_docker_python_images_match_locked_version() -> None:
    lock = (ROOT / "uv.lock").read_text()
    locked = re.search(r'requires-python = "==(\d+\.\d+)\.\*"', lock)
    assert locked, "uv.lock must pin a Python minor version"

    dockerfile = (ROOT / "Dockerfile").read_text()
    images = re.findall(r"^FROM python:(\d+\.\d+)", dockerfile, flags=re.MULTILINE)
    assert len(images) == 2, "expected a Python base image for both builder and runtime stages"
    assert set(images) == {locked.group(1)}
