"""Shared fixtures: load the config modules and record traces of the example kernel."""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "ptpython_config"
EXAMPLES = ROOT / "examples"

needs_312 = pytest.mark.skipif(sys.version_info < (3, 12), reason="tracing uses sys.monitoring (3.12+)")


def load(name: str):
    """Import ptpython_config/<name>.py the way config.py does."""
    module_name = f"_ptpython_config_{name}"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, CONFIG_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def recorder():
    return load("trace_recorder")


@pytest.fixture(scope="session")
def viewer():
    return load("trace_viewer")


@pytest.fixture(scope="session")
def kernel_ns():
    """The example kernel, executed as if typed at the prompt (__main__)."""
    path = EXAMPLES / "tinykernel.py"
    ns = {"__name__": "__main__"}
    exec(compile(path.read_text(), str(path), "exec"), ns)
    return ns


@pytest.fixture
def record(recorder):
    """record(source, namespace, **settings) -> (result, trace)."""

    def run(source: str, namespace: dict, **settings):
        tracer = recorder.Tracer(settings=recorder.TraceSettings(**settings))
        tracer.start(source)
        try:
            result = eval(compile(source, "<repl-99>", "eval"), namespace)
        finally:
            trace = tracer.stop()
        return result, trace

    return run


@pytest.fixture
def screen():
    """An output of a fixed size, for rendering viewer panes off-screen."""
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    return Vt100_Output(io.StringIO(), lambda: Size(rows=40, columns=150), term="xterm")
