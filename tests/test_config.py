"""config.py inside a headless ptpython: Helix keys, editing modes, tracing hooks."""

from __future__ import annotations

import contextlib
import io
import sys

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.key_binding.vi_state import InputMode
from prompt_toolkit.output import DummyOutput
from ptpython.python_input import PythonInput
from ptpython.repl import PythonRepl, run_config

from conftest import CONFIG_DIR

CONFIG = str(CONFIG_DIR / "config.py")


@pytest.fixture(scope="module")
def cfg():
    import importlib.util

    spec = importlib.util.spec_from_file_location("_lens_config_under_test", CONFIG)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def type_keys(cfg, initial: str, keys: str, cursor: int = 0, mode: str = "Helix"):
    """Type keys in normal mode; return (text, selected text, input mode, clipboard)."""
    with create_pipe_input() as inp:
        pi = PythonInput(input=inp, output=DummyOutput())
        cfg.configure(pi)
        cfg.set_editing_mode(pi, mode)
        app = pi.app
        captured = {}

        def pre_run():
            buf = app.current_buffer
            buf.text, buf.cursor_position = initial, cursor
            app.vi_state.input_mode = InputMode.NAVIGATION

        @pi.extra_key_bindings.add("c-t", eager=True)
        def _(event):
            b = event.current_buffer
            sel = None
            if b.selection_state is not None:
                lo, hi = next(iter(b.document.selection_ranges()))
                sel = b.text[lo:hi]
            captured["r"] = (b.text, sel, app.vi_state.input_mode.value, app.clipboard.get_data().text)
            event.app.exit(result="")

        inp.send_text(keys + "\x14")
        app.run(pre_run=pre_run, handle_sigint=False)
        return captured["r"]


@pytest.mark.parametrize(
    "initial, keys, cursor, text, selection",
    [
        ("foo bar baz", "w", 0, "foo bar baz", "foo "),
        ("foo bar baz", "ww", 0, "foo bar baz", "bar "),
        ("foo bar baz", "wd", 0, "bar baz", None),
        ("foo bar baz", "e", 0, "foo bar baz", "foo"),
        ("foo bar baz", "b", 6, "foo bar baz", "bar"),
        ("a\nb\nc", "xxd", 0, "c", None),
        ("hello", "%d", 2, "", None),
        ("hello", "vlld", 0, "lo", None),
        ("hello", "%rz", 0, "zzzzz", None),
        ("foo bar", "2w", 0, "foo bar", "bar"),
    ],
)
def test_helix_keys(cfg, initial, keys, cursor, text, selection):
    got_text, got_selection, _, _ = type_keys(cfg, initial, keys, cursor)
    assert (got_text, got_selection) == (text, selection)


def test_change_enters_insert_and_yanks(cfg):
    text, _, mode, clipboard = type_keys(cfg, "foo bar baz", "ec", 0)
    assert (text, mode, clipboard) == (" bar baz", "vi-insert", "foo")


def test_vi_mode_is_plain_vi(cfg):
    text, selection, _, _ = type_keys(cfg, "foo bar", "dw", 0, mode="Vi")
    assert (text, selection) == ("bar", None)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="tracing needs 3.12+")
def test_tracing_hooks_record_a_command():
    namespace: dict = {}
    with create_pipe_input() as inp:
        repl = PythonRepl(input=inp, output=DummyOutput(),
                          get_globals=lambda: namespace, get_locals=lambda: namespace)
        run_config(repl, CONFIG)
        f8 = [b for b in repl.extra_key_bindings.bindings if "f8" in str(b.keys)][-1]
        repl.run_and_show_expression("def sq(x):\n    return x * x\n")
        assert "_trace" not in namespace

        class Event:
            app = None

        f8.handler(Event())  # recording on
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            repl.run_and_show_expression("sum(sq(i) for i in range(3))")
        assert out.getvalue().startswith("[trace]")
        trace = namespace["_trace"]
        assert [n.name for n in trace.nodes if n.name == "sq"] == ["sq"] * 3
        assert not any(n.filename == CONFIG for n in trace.nodes), "the config's own wrappers are not traced"
        assert repr(namespace["tracing"]).startswith("tracing: records calls")
        f8.handler(Event())
