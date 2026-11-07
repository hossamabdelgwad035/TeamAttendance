"""Execute browser-controller unit tests using Node's built-in test runner."""
from pathlib import Path
import shutil
import subprocess

import pytest


def test_geolocation_browser_controller():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required only for the standalone browser-controller tests")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run([node, "--test", str(root / "tests/browser/test_attendance.cjs")],
                            capture_output=True, text=True, encoding="utf-8", timeout=20, cwd=root)
    assert result.returncode == 0, result.stdout + result.stderr
