"""Programmatic API, session history, sampling, scripts and CLI."""

from __future__ import annotations

import contextlib
import io
import sys
import time
import uuid
from pathlib import Path

import pytest

from conftest import ROOT, needs_312

pytestmark = needs_312


@pytest.fixture
def session_module():
    from conftest import load
    return load("trace_session")


@pytest.fixture
def recorder():
    from conftest import load
    return load("trace_recorder")


def make_session(session_module, recorder, **settings):
    return session_module.TraceSession(
        recorder.TraceSettings(**settings), history=4, history_dir=None, autosave=False,
    )


def test_record_context_returns_handle_and_history(session_module, recorder):
    s = make_session(session_module, recorder)
    with s.record("solve") as rec:
        value = sum(range(4))
    assert value == 6
    assert rec.trace is s.last
    assert rec.trace.nodes
    assert len(s.history) == 1
    assert s.previous_trace() is None
    for n in range(5):
        with s.record(f"run-{n}"):
            pass
    assert len(s.history) == 4, "the history is bounded"
    assert rec.trace not in s.history, "the oldest traces were evicted"
    assert s.previous_trace() is not None


def test_record_context_stores_exception(session_module, recorder):
    s = make_session(session_module, recorder)
    with pytest.raises(ZeroDivisionError) as raised:
        with s.record("boom") as rec:
            1 / 0
    assert rec.trace is s.last
    assert s.last_exception is raised.value
    assert s.exception_for(rec.trace) is raised.value
    assert rec.trace.nodes, "the block's own frame is recorded when lines are forced"


def test_arm_mode_cycle_and_record_next(session_module, recorder):
    s = make_session(session_module, recorder)
    assert s.mode == "off" and not s.armed
    assert s.cycle_arm() == "next" and s.armed
    # A programmatic recording must not consume the REPL's pending F8 arm.
    s.run(lambda: 1)
    assert s.mode == "next"
    s.start("one", from_arm=True)
    s.stop()
    assert s.mode == "off", "next disarms after one REPL recording"
    assert s.cycle_arm() == "next"
    assert s.cycle_arm() == "on"
    s.start("two", from_arm=True)
    s.stop()
    assert s.mode == "on", "on stays armed"
    assert s.cycle_arm() == "off"


def test_run_callable(session_module, recorder):
    s = make_session(session_module, recorder)

    def add(a, b):
        return a + b

    result, trace = s.run(add, 2, 3)
    assert result == 5
    assert any(n.name.endswith(".add") and n.result == "5" for n in trace.nodes)


def test_run_script_and_history_file(session_module, recorder):
    s = make_session(session_module, recorder, lines=True)
    script = Path(__file__).with_name(f"_lens_script_{uuid.uuid4().hex}.py")
    script.write_text("def sq(x):\n    return x * x\nprint(sq(7))\n", encoding="utf-8")
    try:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            namespace, trace = s.run_script(script)
        assert out.getvalue().strip() == "49"
        assert (ROOT / "tests") in Path(script).resolve().parents
        names = [n.name for n in trace.nodes]
        assert "sq" in names
        assert s.last is trace
    finally:
        script.unlink(missing_ok=True)


def test_run_module_and_entrypoint(session_module, recorder, monkeypatch):
    s = make_session(session_module, recorder, lines=True)
    name = f"_lens_target_{uuid.uuid4().hex}"
    source = Path(__file__).with_name(name + ".py")
    source.write_text(
        "VALUE = 7\n"
        "def main():\n"
        "    print('called', VALUE)\n"
        "    return VALUE * 2\n"
        "if __name__ == '__main__':\n"
        "    print('main ran')\n",
        encoding="utf-8",
    )
    try:
        monkeypatch.chdir(source.parent)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            namespace, trace = s.run_module(name, argv=["one"])
        assert namespace["VALUE"] == 7
        assert "main ran" in out.getvalue()
        assert trace.nodes and s.last is trace
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            result, trace = s.run_entrypoint(f"{name}:main", argv=["two"])
        assert result == 14
        assert "called 7" in out.getvalue()
        assert trace.nodes and s.last is trace
        assert sys.argv[0] != f"{name}:main", "sys.argv is restored after a target"
    finally:
        source.unlink(missing_ok=True)
        sys.modules.pop(name, None)


def test_cli_run_module_and_entrypoint(monkeypatch):
    from conftest import load
    cli = load("trace_cli")
    name = f"_lens_cli_target_{uuid.uuid4().hex}"
    source = Path(__file__).with_name(name + ".py")
    source.write_text(
        "import sys\n"
        "VALUE = 3\n"
        "def main():\n"
        "    print('entry', VALUE, sys.argv[1:])\n"
        "if __name__ == '__main__':\n"
        "    print('module', VALUE, sys.argv[1:])\n",
        encoding="utf-8",
    )
    try:
        monkeypatch.chdir(source.parent)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["run", "--module", name, "--lines", "one", "--", "--two"])
        assert code == 0
        assert "module 3 ['one', '--two']" in out.getvalue()
        assert "calls" in out.getvalue()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["run", "--call", f"{name}:main", "--lines", "--", "three"])
        assert code == 0
        assert "entry 3 ['three']" in out.getvalue()
    finally:
        source.unlink(missing_ok=True)
        sys.modules.pop(name, None)


def test_sampling_mode_records_samples(session_module, recorder):
    s = make_session(session_module, recorder, mode="sample", sample_interval_ms=1.0)

    def work():
        time.sleep(0.08)
        return 3

    result, trace = s.run(work)
    assert result == 3
    assert trace.sampling is not None
    assert trace.sampling.count >= 1
    assert trace.events == []
    assert "sample" in trace.levels


def test_both_mode_records_events_and_samples(session_module, recorder):
    s = make_session(session_module, recorder, mode="both", sample_interval_ms=1.0)

    def work():
        time.sleep(0.05)
        return 1

    _, trace = s.run(work)
    assert trace.events
    assert trace.sampling is not None
    assert "sample" in trace.levels


def test_sampler_start_failure_stops_event_tracer(session_module, recorder, monkeypatch):
    from conftest import load
    sampling = load("trace_sampling")
    s = make_session(session_module, recorder, mode="both")

    def fail(self, target_thread=None):
        raise RuntimeError("cannot start sampler")

    monkeypatch.setattr(sampling.SamplingProfiler, "start", fail)
    with pytest.raises(RuntimeError, match="sampler"):
        s.start("fail")
    assert not s._active
    assert not s.tracer._started
    assert s.tracer._tool_id is None


def test_settings_record_hook(session_module, recorder):
    s = make_session(session_module, recorder)
    with s.settings.record("hook") as rec:
        pass
    assert rec.trace is s.last


def test_cli_run_and_export():
    from conftest import load
    cli = load("trace_cli")
    script = Path(__file__).with_name(f"_lens_cli_{uuid.uuid4().hex}.py")
    script.write_text("def f(n):\n    return n + 1\nprint(f(4))\n", encoding="utf-8")
    folder = ROOT / f"_lens_cli_{uuid.uuid4().hex}" / "out"
    try:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["run", str(script), "--lines", "--html", str(folder / "report.html"),
                             "--md", str(folder / "report.md")])
        assert code == 0
        assert (folder / "report.html").exists()
        assert (folder / "report.md").exists()
        assert "calls" in out.getvalue()
    finally:
        script.unlink(missing_ok=True)
        import shutil
        shutil.rmtree(folder.parent, ignore_errors=True)


def test_cli_profile_speedscope():
    from conftest import load
    cli = load("trace_cli")
    script = Path(__file__).with_name(f"_lens_profile_{uuid.uuid4().hex}.py")
    script.write_text(
        "import time\n"
        "def work():\n    time.sleep(0.06)\n    return 1\n"
        "print(work())\n", encoding="utf-8")
    folder = ROOT / f"_lens_profile_{uuid.uuid4().hex}"
    folder.mkdir()
    try:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["profile", str(script), "--speedscope", str(folder / "p.json")])
        assert code == 0
        import json
        document = json.loads((folder / "p.json").read_text(encoding="utf-8"))
        assert document["profiles"][0]["samples"]
    finally:
        script.unlink(missing_ok=True)
        import shutil
        shutil.rmtree(folder, ignore_errors=True)


def test_public_package_api():
    from ptpython_config import TraceSession, TraceSettings

    settings = TraceSettings(lines=True, memory=False)
    session = TraceSession(settings, history=2, autosave=False)

    def add(a, b):
        return a + b

    result, trace = session.run(add, 2, 4)
    assert result == 6
    assert trace.nodes
    session.close()


def test_close_is_idempotent(session_module, recorder):
    s = make_session(session_module, recorder)
    s.close()
    s.close()
    assert s.settings.session is None
