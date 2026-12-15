"""Live runtime pane: collection, rendering and F5 integration."""

from __future__ import annotations

import socket
import threading
import time

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import ColorDepth, DummyOutput
from ptpython.repl import PythonRepl, run_config

from conftest import CONFIG_DIR, load

CONFIG = str(CONFIG_DIR / "config.py")


class _FakeOutput:
    def __init__(self, rows=40, columns=100):
        self.size = Size(rows=rows, columns=columns)

    def get_size(self):
        return self.size


class _FakeApp:
    def __init__(self):
        self.output = _FakeOutput()
        self.invalidated = 0

    def invalidate(self):
        self.invalidated += 1


class _FakeRepl:
    def __init__(self):
        self.app = _FakeApp()


def test_collect_snapshot_reports_threads_heap_sockets_and_coroutines():
    live = load("trace_live")

    async def probe_coro():
        return None

    coro = probe_coro()
    stop = threading.Event()
    started = threading.Event()

    def worker():
        started.set()
        stop.wait(5)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    thread = threading.Thread(target=worker, name="lens-worker")
    thread.start()
    try:
        assert started.wait(5)
        snapshot = live.collect_snapshot()
        assert any("lens-worker" in line and "worker" in line for line in snapshot.threads)
        assert any("127.0.0.1" in line for line in snapshot.sockets)
        assert any("coro" in line for line in snapshot.coroutines)
        assert "GC objects" in snapshot.heap
        assert snapshot.thread_info
        assert snapshot.heap_types
        assert snapshot.error == ""
    finally:
        stop.set()
        thread.join(5)
        sock.close()
        coro.close()


def test_library_only_worker_thread_is_hidden():
    live = load("trace_live")
    event = threading.Event()
    thread = threading.Thread(target=event.wait, args=(5,), name="lens-library-only")
    thread.start()
    try:
        time.sleep(0.05)
        snapshot = live.collect_snapshot()
        assert not any("lens-library-only" in line for line in snapshot.threads)
    finally:
        event.set()
        thread.join(5)


def test_asyncio_loop_socket_pair_is_recognized_as_internal():
    live = load("trace_live")
    left, right = socket.socketpair()

    loop = type("Loop", (), {})()
    loop._ssock = left
    loop._csock = right

    class App:
        pass

    app = App()
    app.loop = loop

    class Repl:
        pass

    repl = Repl()
    repl.app = app

    try:
        assert live._internal_socket_ids(repl) == {id(left), id(right)}
    finally:
        left.close()
        right.close()


def test_collect_snapshot_reports_a_pending_asyncio_task():
    live = load("trace_live")
    import asyncio

    async def probe(task):
        await asyncio.sleep(30)
        return task

    loop = asyncio.new_event_loop()
    task = loop.create_task(probe("pending"), name="lens-task")
    try:
        snapshot = live.collect_snapshot()
        assert any("lens-task" in line for line in snapshot.tasks)
        assert not any("probe" in line for line in snapshot.coroutines), \
            "the task's own coroutine must not be listed twice"
    finally:
        task.cancel()
        try:
            loop.run_until_complete(task)
        except BaseException:
            pass
        loop.close()


def test_live_window_renders_tabs_and_can_switch_them():
    live = load("trace_live")
    repl = _FakeRepl()
    inspector = live.LiveInspector(repl)
    inspector.refresh()
    text = "".join(fragment for _, fragment in inspector.render_text())
    assert "Live runtime" in text
    for section in ("Stack", "Heap", "Sockets", "Coroutines", "Files"):
        assert section in text
    assert len(inspector._render_lines(100, 20)) == 20

    inspector._set_tab("heap")
    text = "".join(fragment for _, fragment in inspector.render_text())
    assert "GC objects" in text
    assert "Heap" in text
    inspector._set_tab("stack")
    text = "".join(fragment for _, fragment in inspector.render_text())
    assert "* user frame" in text


def test_live_window_is_inserted_and_f5_toggles_it(monkeypatch):
    monkeypatch.setenv("PTPYTHON_LENS_HISTORY_DIR", "0")
    namespace: dict = {}
    with create_pipe_input() as inp:
        repl = PythonRepl(
            input=inp, output=DummyOutput(),
            get_globals=lambda: namespace, get_locals=lambda: namespace,
            color_depth=ColorDepth.DEPTH_24_BIT,
        )
        from prompt_toolkit.layout.containers import FloatContainer

        containers = [c for c in repl.app.layout.walk() if isinstance(c, FloatContainer)]
        before = len(containers[0].floats)
        run_config(repl, CONFIG)
        inspector = getattr(repl, "_lens_live", None)
        assert inspector is not None
        assert len(containers[0].floats) == before + 1
        assert inspector.visible is False
        bindings = [b for b in repl.extra_key_bindings.bindings if "f5" in str(b.keys)]
        assert bindings
        try:
            class Event:
                app = None

            bindings[-1].handler(Event())
            assert inspector.visible is True
            assert inspector.snapshot is not None
            text = "".join(fragment for _, fragment in inspector.render_text())
            assert "Live runtime" in text
            assert "Stack" in text
            assert "Sockets" in text
            bindings[-1].handler(Event())
            assert inspector.visible is False
        finally:
            inspector.close()
