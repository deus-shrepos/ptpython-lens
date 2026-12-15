"""Persistence, HTML/Markdown export, history and trace diffs."""

from __future__ import annotations

import json
import uuid

import pytest

from conftest import ROOT, load, needs_312

pytestmark = needs_312


@pytest.fixture
def store():
    return load("trace_store")


def test_roundtrip_keeps_the_model(record, store):
    ns = {"__name__": "__main__"}
    exec(compile(
        "def f(x):\n"
        "    y = x * 2\n"
        "    return y\n", "<repl-90>", "exec"), ns)
    result, trace = record("f(4)", ns, lines=True, memory=True, watchpoints=["y"])
    trace.bookmarks = (1,)
    trace.notes = {1: "the return"}
    data = store.trace_to_dict(trace)
    copy = store.trace_from_dict(data)
    assert result == 8
    assert len(copy.nodes) == len(trace.nodes)
    assert len(copy.events) == len(trace.events)
    assert copy.events[-1].full == trace.events[-1].full
    assert copy.watches == ("y",)
    assert copy.memory is not None
    assert copy.bookmarks == (1,)
    assert copy.notes == {1: "the return"}
    assert copy.levels == trace.levels
    assert copy.nodes[0].thread == trace.nodes[0].thread


def test_json_save_load(record, store):
    ns = {"__name__": "__main__"}
    exec(compile("def f():\n    return [1, 2, 3]\n", "<repl-91>", "exec"), ns)
    _, trace = record("f()", ns)
    folder = ROOT / f"_lens_store_{uuid.uuid4().hex}"
    path = folder / "trace.json"
    try:
        assert store.save_trace(trace, path) == str(path)
        loaded = store.load_trace(path)
        assert loaded.source == trace.source
        assert loaded.events[-1].value == trace.events[-1].value
        assert json.loads(path.read_text(encoding="utf-8"))["format"] == "ptpython-lens-trace"
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)


def test_html_and_markdown_export(record, store):
    ns = {"__name__": "__main__"}
    exec(compile("def f(n):\n    return 'x' * n\n", "<repl-92>", "exec"), ns)
    _, trace = record("f(3)", ns)
    trace.bookmarks = (0,)
    trace.notes = {0: "look <here>"}
    folder = ROOT / f"_lens_export_{uuid.uuid4().hex}"
    folder.mkdir()
    try:
        html = store.export_html(trace, folder / "report.html")
        text = open(html, encoding="utf-8").read()
        assert "Walkthrough" in text and "look &lt;here&gt;" in text
        assert "<script" in text  # the report's own small tab script
        assert "<h2>Tree</h2>" in text
        md = store.export_markdown(trace, folder / "report.md")
        md_text = open(md, encoding="utf-8").read()
        assert "## Call tree" in md_text and "look <here>" in md_text
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)


def test_repl_source_survives_save_and_load(record, store):
    import linecache
    source = "def f():\n    return 1\n"
    filename = "<repl-201>"
    linecache.cache[filename] = (len(source), None, source.splitlines(keepends=True), filename)
    ns = {"__name__": "__main__"}
    exec(compile(source, filename, "exec"), ns)
    try:
        _, trace = record("f()", ns)
        assert filename in trace.sources
        data = store.trace_to_json(trace)
        assert filename in data
        linecache.cache.pop(filename, None)
        loaded = store.trace_from_json(data)
        assert filename in loaded.sources
        assert filename in linecache.cache, "loading restores the REPL source"
        assert linecache.getline(filename, 1).startswith("def f")
    finally:
        linecache.cache.pop(filename, None)


def test_diff_finds_added_and_removed_functions(record, store):
    ns = {"__name__": "__main__"}
    exec(compile(
        "def helper():\n    return 7\n"
        "def choose(n):\n    if n:\n        return helper()\n    return 0\n",
        "<repl-93>", "exec"), ns)
    _, before = record("choose(1)", ns)
    _, after = record("choose(0)", ns)
    diff = store.diff_traces(before, after)
    assert any("helper" in name for name in diff.removed_functions)
    assert diff.duration_delta == after.duration_ns - before.duration_ns
    lines = diff.lines()
    assert any("Removed functions" in line for line in lines)
    assert store.diff_traces(before, before).empty


def test_history_store_limit_and_disk(record, store, recorder):
    folder = ROOT / f"_lens_history_{uuid.uuid4().hex}"
    try:
        hist = store.TraceStore(limit=2, directory=folder)
        ns = {"__name__": "__main__"}
        exec(compile("def f():\n    return 1\n", "<repl-94>", "exec"), ns)
        for i in range(4):
            tracer = recorder.Tracer()
            tracer.start(f"f() {i}")
            eval(compile("f()", "<repl-94>", "eval"), ns)
            hist.add(tracer.stop())
        assert len(hist) == 2
        assert len(list(folder.glob("*.json"))) == 4, "disk keeps the full history"
        loaded = store.TraceStore(limit=10, directory=folder)
        got = loaded.load_from_dir()
        assert len(got) == 4
    finally:
        import shutil
        shutil.rmtree(folder, ignore_errors=True)


def test_sampling_speedscope_and_summary(recorder, store):
    session_module = load("trace_session")
    s = session_module.TraceSession(
        recorder.TraceSettings(mode="both", sample_interval_ms=1.0),
        history=2, history_dir=None, autosave=False,
    )

    def work():
        import time
        time.sleep(0.06)
        return 5

    result, trace = s.run(work)
    data = store.trace_to_dict(trace)
    copy = store.trace_from_dict(data)
    assert copy.sampling is not None and copy.sampling.count == trace.sampling.count
    sampling = load("trace_sampling")
    doc = sampling.to_speedscope(copy.sampling)
    assert doc["profiles"][0]["type"] == "sampled"
    assert doc["shared"]["frames"]
    stats = sampling.summarize_samples(copy.sampling)
    assert stats and stats[0].self_samples >= 1
