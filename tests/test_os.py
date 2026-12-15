"""Audit events, bytecode-generation timing and strace import."""

from __future__ import annotations

import builtins
import contextlib
import io
import os
import uuid

from prompt_toolkit.input import create_pipe_input

from conftest import ROOT, load, needs_312

pytestmark = needs_312


def test_compile_cost_is_recorded_and_builtins_restored(record, recorder):
    before = builtins.compile
    _, trace = record("1 + 1", {"__name__": "__main__"})
    assert trace.compile_events
    event = trace.compile_events[0]
    assert event.filename == "<repl-99>"
    assert event.mode in ("eval", "exec")
    assert event.dur_ns >= 0
    assert event.source_chars > 0
    assert builtins.compile is before


def test_audit_layer_records_os_facing_events(record):
    namespace = {"__name__": "__main__"}
    _, trace = record(f"open({os.devnull!r}).close()", namespace, audit=True)
    events = [e for e in trace.os_events if e.source == "audit"]
    assert any(e.name == "open" for e in events)
    event = next(e for e in events if e.name == "open")
    assert os.devnull in event.args
    assert event.step >= 0 and event.node >= 0


def test_audit_layer_is_opt_in(record):
    namespace = {"__name__": "__main__"}
    _, trace = record(f"open({os.devnull!r}).close()", namespace)
    assert not [e for e in trace.os_events if e.source == "audit"]


def test_strace_parser_and_unfinished_calls():
    native = load("trace_native")
    text = (
        '1234 1700000000.100000 openat(AT_FDCWD, "/tmp/x", O_RDONLY) = 3</tmp/x> <0.000200>\n'
        '1235 1700000000.200000 write(1, "a", 1 <unfinished ...>\n'
        "1234 1700000000.250000 close(3) = 0 <0.000010>\n"
        "1235 1700000000.300000 <... write resumed>) = 1 <0.000050>\n"
    )
    records = native.parse_strace(text)
    assert [r.name for r in records] == ["openat", "close", "write"]
    openat = records[0]
    assert openat.tid == 1234 and openat.result == "3</tmp/x>"
    assert openat.dur_ns == 200_000
    write = records[-1]
    assert write.args == '1, "a", 1' and write.result == "1"


def test_attach_strace_aligns_and_filters(recorder):
    native = load("trace_native")
    trace = recorder.Trace(
        source="x", nodes=[], events=[], roots=[], start_ns=1_000_000_000,
        end_ns=2_000_000_000, truncated=False, internal_errors=0,
        wall_start_ns=1_000_000_000_000,
    )
    inside = '1234 1000.000500 openat(AT_FDCWD, "/tmp/x", O_RDONLY) = 3 <0.000200>\n'
    outside = '1234 1001.500000 close(3) = 0 <0.000010>\n'
    assert native.attach_strace(trace, inside) == 1
    assert trace.os_events[0].source == "syscall"
    assert trace.os_events[0].name == "openat"
    assert native.attach_strace(trace, outside, window=True) == 0
    assert native.attach_strace(trace, outside, window=False) == 1


def test_compile_and_os_views(record, viewer, recorder, screen):
    ns = {"__name__": "__main__", "os": os}
    exec(compile(
        "def f():\n    open(os.devnull).close()\n    return 1\n",
        "<repl-106>", "exec"), ns)
    _, trace = record("f()", ns, lines=True, audit=True)
    # The compile event for the command itself plus anything from the body.
    assert trace.compile_events
    with create_pipe_input() as inp:
        v = viewer.TraceViewer(trace, settings=recorder.TraceSettings(),
                               input=inp, output=screen)
        v._activate_view("os")
        assert v.os_rows and any(o.source == "audit" for o in v.os_rows)
        v._os_lines()
        v._os_details()
        summary = "".join(text for line in v._summary_lines() for _, text in line)
        assert "Bytecode generation" in summary
        v.view = "memory"
        v._left_pane()


def test_key_opens_os_view(record, viewer, recorder, screen):
    ns = {"__name__": "__main__"}
    _, trace = record(f"open({os.devnull!r}).close()", ns, audit=True)
    with create_pipe_input() as inp:
        v = viewer.TraceViewer(trace, settings=recorder.TraceSettings(),
                               input=inp, output=screen)
        inp.send_text("!q")
        v.app.run(handle_sigint=False)
    assert v.view == "os"


def test_codec_roundtrip_compile_and_os_events(record):
    store = load("trace_store")
    ns = {"__name__": "__main__"}
    _, trace = record(f"open({os.devnull!r}).close()", ns, audit=True)
    copy = store.trace_from_json(store.trace_to_json(trace))
    assert len(copy.compile_events) == len(trace.compile_events)
    assert len(copy.os_events) == len(trace.os_events)
    if trace.os_events:
        assert copy.os_events[0].name == trace.os_events[0].name


def test_cli_import_native():
    cli = load("trace_cli")
    store = load("trace_store")
    recorder = load("trace_recorder")
    folder = ROOT / f"_lens_native_{uuid.uuid4().hex}"
    folder.mkdir()
    try:
        trace = recorder.Trace(
            source="x", nodes=[], events=[], roots=[], start_ns=1_000_000_000,
            end_ns=2_000_000_000, truncated=False, internal_errors=0,
            wall_start_ns=1_000_000_000_000,
        )
        trace_path = folder / "trace.json"
        log_path = folder / "syscalls.log"
        out_path = folder / "merged.json"
        store.save_trace(trace, trace_path)
        log_path.write_text(
            '1234 1000.000500 openat(AT_FDCWD, "/tmp/x", O_RDONLY) = 3 <0.000200>\n',
            encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["import-native", str(trace_path), str(log_path),
                             "--out", str(out_path)])
        assert code == 0
        loaded = store.load_trace(out_path)
        assert loaded.os_events and loaded.os_events[0].name == "openat"
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)
