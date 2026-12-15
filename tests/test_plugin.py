"""The pytest plugin saves failing tests and only failing tests by default."""

from __future__ import annotations

import os
import subprocess
import sys
import uuid

from conftest import ROOT, needs_312

pytestmark = needs_312


def test_pytest_plugin_saves_only_failures():
    name = f"_lens_plugin_{uuid.uuid4().hex}"
    test_file = ROOT / f"{name}.py"
    out = ROOT / name
    test_file.write_text(
        "def test_pass():\n    assert 1 + 1 == 2\n\n"
        "def test_fail():\n    assert 2 + 2 == 5\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env.pop("PYTEST_ADDOPTS", None)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", str(test_file), "-q",
             "-p", "ptpython_config.pytest_plugin", "--ptlens-dir", str(out),
             "-p", "no:cacheprovider"],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 1, result.stdout + result.stderr
        saved = list(out.glob("*.json"))
        assert len(saved) == 1
        assert "test_fail" in saved[0].name
        assert "test_pass" not in saved[0].name
        assert "saved" in result.stdout
    finally:
        test_file.unlink(missing_ok=True)
        import shutil
        shutil.rmtree(out, ignore_errors=True)
