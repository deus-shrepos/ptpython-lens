"""CPython-internal native C stacks from perf."""

from __future__ import annotations

import contextlib
import io
import shutil
import time
import uuid

from prompt_toolkit.input import create_pipe_input

from conftest import ROOT, load, needs_312

pytestmark = needs_312


def perf_time(ns: int) -> str:
    seconds, fraction = divmod(int(ns), 1_000_000_000)
    return f"{seconds}.{fraction:09d}"


def perf_text(*samples: tuple[int, str, str]) -> str:
    out = []
    for ns, leaf, caller in samples:
        out.append(f"python3   12345 {perf_time(ns)}:   10101010 cpu-clock:u: \n")
        out.append(f"\t\t  55b260 {leaf} (/usr/bin/python3.14)\n")
        out.append(f"\t\t  68db19 {caller} (/usr/bin/python3.14)\n")
        out.append("\n")
    return "".join(out)


def test_cli_c_stack_options():
    cli = load("trace_cli")
    args = cli.build_parser().parse_args(
        ["run", "x.py", "--c-stacks", "--perf-hz", "123"])
    settings = cli._settings(args)
    assert settings.c_stacks and settings.perf_hz == 123
    args = cli.build_parser().parse_args(["profile", "x.py", "--c-stacks"])
    assert cli._settings(args).c_stacks


def test_parse_perf_script_keeps_cpython_frames():
    native = load("trace_cstacks")
    text = perf_text(
        (100_250_000_000, "_PyEval_EvalFrameDefault+0xe490", "PyEval_EvalCode+0x106"),
    )
    samples = native.parse_perf_script(text)
    assert len(samples) == 1
    sample = samples[0]
    assert sample.t_ns == 100_250_000_000
    assert sample.tid == 12345 and sample.comm == "python3"
    assert [frame.name for frame in sample.frames] == [
        "PyEval_EvalCode+0x106",
        "_PyEval_EvalFrameDefault+0xe490",
    ]
    assert sample.frames[-1].module == "/usr/bin/python3.14"


def test_attach_perf_filters_window_and_marks_steps(record):
    native = load("trace_cstacks")
    _, trace = record("1 + 1", {"__name__": "__main__"})
    in_time = trace.events[0].t_ns
    out_time = trace.end_ns + 1_000_000_000
    text = perf_text(
        (in_time, "_PyEval_EvalFrameDefault+0x1", "PyEval_EvalCode+0x2"),
        (out_time, "_PyEval_EvalFrameDefault+0x3", "PyEval_EvalCode+0x4"),
    )
    count = native.attach_perf(trace, text, window=True, frequency=99)
    assert count == 1
    assert trace.c_stacks is not None
    assert trace.c_stacks.frequency == 99
    sample = trace.c_stacks.samples[0]
    assert sample.step == 0
    assert sample.frames[-1].name == "_PyEval_EvalFrameDefault+0x1"


def test_session_starts_and_attaches_live_sampler(monkeypatch):
    recorder = load("trace_recorder")
    session_module = load("trace_session")
    cstacks = load("trace_cstacks")

    class FakeSampler:
        def __init__(self, frequency):
            self.frequency = frequency
            self.started = False
            self.t_ns = 0

        def start(self):
            self.started = True
            self.t_ns = time.perf_counter_ns()

        def stop(self):
            return [recorder.CStackSample(
                t_ns=self.t_ns, tid=7, comm="python",
                frames=(recorder.CFrame("_PyEval_EvalFrameDefault+0x1", "python", "0x1"),),
            )]

    monkeypatch.setattr(cstacks, "PerfSampler", FakeSampler)
    settings = recorder.TraceSettings(c_stacks=True, perf_hz=99)
    session = session_module.TraceSession(
        settings, history=2, history_dir=None, autosave=False)
    session.start("test")
    try:
        result = (lambda x: x + 1)(1)
        session._c_sampler.t_ns = time.perf_counter_ns()
    finally:
        trace = session.stop()
    assert result == 2
    assert trace.c_stacks is not None
    assert len(trace.c_stacks.samples) == 1
    assert "C stacks" in trace.levels
    assert trace.c_stack_error == ""


def test_c_stack_failure_is_kept_on_the_trace(monkeypatch):
    recorder = load("trace_recorder")
    session_module = load("trace_session")
    cstacks = load("trace_cstacks")

    class BrokenSampler:
        def __init__(self, frequency):
            pass

        def start(self):
            raise RuntimeError("perf is not available")

        def stop(self):
            return []

    monkeypatch.setattr(cstacks, "PerfSampler", BrokenSampler)
    session = session_module.TraceSession(
        recorder.TraceSettings(c_stacks=True), history=2,
        history_dir=None, autosave=False)
    session.start("test")
    try:
        (lambda x: x + 1)(1)
    finally:
        trace = session.stop()
    assert trace.c_stacks is None
    assert "perf is not available" in trace.c_stack_error


def test_cstacks_view(record, viewer, recorder, screen):
    _, trace = record("1 + 1", {"__name__": "__main__"})
    sample = recorder.CStackSample(
        t_ns=trace.events[0].t_ns, tid=7, comm="python3",
        frames=(
            recorder.CFrame("PyEval_EvalCode+0x1", "/usr/bin/python3.14", "1"),
            recorder.CFrame("_PyEval_EvalFrameDefault+0x2", "/usr/bin/python3.14", "2"),
        ),
    )
    trace.c_stacks = recorder.CStackProfile([sample], frequency=99)
    with create_pipe_input() as inp:
        v = viewer.TraceViewer(trace, settings=recorder.TraceSettings(),
                               input=inp, output=screen)
        v._activate_view("cstacks")
        assert v.c_rows and v.c_rows[0].tid == 7
        assert "_PyEval_EvalFrameDefault" in "".join(
            text for _, text in v._cstack_details())
        summary = "".join(text for line in v._summary_lines() for _, text in line)
        assert "C stacks" in summary and "_PyEval_EvalFrameDefault" in summary


def test_cstacks_key_and_codec(record, viewer, recorder, screen):
    store = load("trace_store")
    _, trace = record("1 + 1", {"__name__": "__main__"})
    sample = recorder.CStackSample(
        t_ns=trace.events[0].t_ns, tid=7, comm="python3",
        frames=(recorder.CFrame("PyEval_EvalCode+0x1", "python", "1"),),
    )
    trace.c_stacks = recorder.CStackProfile([sample], frequency=99)
    copy = store.trace_from_json(store.trace_to_json(trace))
    assert copy.c_stacks is not None
    assert copy.c_stacks.samples[0].frames[0].name == "PyEval_EvalCode+0x1"
    with create_pipe_input() as inp:
        v = viewer.TraceViewer(trace, settings=recorder.TraceSettings(),
                               input=inp, output=screen)
        inp.send_text("@q")
        v.app.run(handle_sigint=False)
    assert v.view == "cstacks"


def test_cli_import_cstacks(record):
    cli = load("trace_cli")
    store = load("trace_store")
    folder = ROOT / f"_lens_cstacks_{uuid.uuid4().hex}"
    folder.mkdir()
    try:
        _, trace = record("1 + 1", {"__name__": "__main__"})
        trace_path = folder / "trace.json"
        stack_path = folder / "perf.txt"
        out_path = folder / "merged.json"
        store.save_trace(trace, trace_path)
        stack_path.write_text(perf_text(
            (trace.events[0].t_ns, "_PyEval_EvalFrameDefault+0x1", "PyEval_EvalCode+0x2")),
            encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["import-cstacks", str(trace_path), str(stack_path),
                             "--out", str(out_path)])
        assert code == 0
        loaded = store.load_trace(out_path)
        assert loaded.c_stacks and loaded.c_stacks.samples
        assert loaded.c_stacks.samples[0].frames[-1].name.startswith("_PyEval")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
