"""pytest integration: save a trace for failing tests.

Enable with ``pytest --ptlens-dir=traces``.  Only failing tests are written by
default; ``--ptlens-all`` writes every test.  The traces can be opened with
``ptlens view`` or exported with ``ptlens export --html``.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest


def _sibling(name: str):
    module_name = f"_ptpython_config_{name}"
    module = sys.modules.get(module_name)
    if module is not None:
        return module
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"{name}.py")
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def pytest_configure(config):
    if config.getoption("--ptlens-dir") and sys.version_info < (3, 12):
        config.issue_config_time_warning(
            pytest.PytestWarning("--ptlens-dir needs Python 3.12+; tracing is disabled"),
            stacklevel=2,
        )


def pytest_addoption(parser):
    group = parser.getgroup("ptlens")
    group.addoption("--ptlens-dir", action="store", default=None, metavar="DIR",
                    help="record traces for tests into DIR (enables the plugin)")
    group.addoption("--ptlens-all", action="store_true",
                    help="save passing test traces too (default: failures only)")
    group.addoption("--ptlens-lines", action="store_true",
                    help="record executed lines (more detail, slower)")
    group.addoption("--ptlens-sample", action="store_true",
                    help="sample stacks instead of event tracing")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    folder = item.config.getoption("--ptlens-dir")
    if not folder or sys.version_info < (3, 12):
        yield
        return
    S = _sibling("trace_session")
    R = _sibling("trace_recorder")
    settings = R.TraceSettings(
        lines=item.config.getoption("--ptlens-lines"),
        mode="sample" if item.config.getoption("--ptlens-sample") else "events",
    )
    session = S.TraceSession(settings, history=2, history_dir=None, autosave=False)
    item._ptlens_session = session
    session.start(item.nodeid)
    try:
        yield
    finally:
        try:
            session.stop()
        except Exception:
            pass


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    session = getattr(item, "_ptlens_session", None)
    trace = session.last if session is not None else None
    if trace is None or call.when != "call":
        return
    folder = item.config.getoption("--ptlens-dir")
    if not folder:
        return
    if not (report.failed or item.config.getoption("--ptlens-all")):
        return
    Store = _sibling("trace_store")
    folder = Path(folder)
    name = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in item.nodeid)
    path = folder / f"{name[:120]}.json"
    try:
        Store.save_trace(trace, path, label=item.nodeid)
        report.sections.append(("ptlens", f"saved {path}"))
    except OSError as error:
        report.sections.append(("ptlens", f"could not save {path}: {error}"))
