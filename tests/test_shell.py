"""Running a script/module/entry point inside an embedded ptpython shell."""

from __future__ import annotations

import builtins
import sys
import types
import uuid
from pathlib import Path

from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import ColorDepth, DummyOutput
from ptpython.repl import PythonRepl

from conftest import CONFIG_DIR, needs_312, load

pytestmark = needs_312


def target_file(body: str) -> Path:
    path = Path(__file__).with_name(f"_lens_shell_{uuid.uuid4().hex}.py")
    path.write_text(body, encoding="utf-8")
    return path


def test_execute_target_script_module_and_call(monkeypatch):
    shell = load("trace_shell")
    name = f"_lens_shell_target_{uuid.uuid4().hex}"
    source = Path(__file__).with_name(name + ".py")
    source.write_text(
        "VALUE = 11\n"
        "def main():\n"
        "    print('entry ran')\n"
        "if __name__ == '__main__':\n"
        "    print('script ran')\n",
        encoding="utf-8",
    )
    old_argv = sys.argv[:]
    try:
        monkeypatch.chdir(source.parent)
        namespace = {"__name__": "__main__", "__builtins__": builtins}
        shell.execute_target("script", str(source), namespace, ["a"], restore=True)
        assert namespace["VALUE"] == 11
        assert sys.argv == old_argv, "script execution restores argv"

        main = types.ModuleType("__main__")
        main.__dict__.update({"__name__": "__main__", "__builtins__": builtins})
        monkeypatch.setitem(sys.modules, "__main__", main)
        shell.execute_target("module", name, main.__dict__, ["b"], restore=True)
        assert main.__dict__["VALUE"] == 11
        assert main.__dict__["__file__"].endswith(source.name)

        source.write_text(
            "VALUE = 11\n"
            "def main():\n"
            "    print('entry ran')\n"
            "    return 22\n"
            "if __name__ == '__main__':\n"
            "    print('script ran')\n",
            encoding="utf-8",
        )
        sys.modules.pop(name, None)
        shell.execute_target("call", f"{name}:main", namespace, ["c"], restore=True)
        assert "VALUE" in namespace and namespace["VALUE"] == 11
        assert sys.argv == old_argv, "entry-point execution restores argv"
    finally:
        source.unlink(missing_ok=True)
        sys.modules.pop(name, None)


def test_shell_cli_passes_target_and_trace(monkeypatch):
    cli = load("trace_cli")
    shell = load("trace_shell")
    captured = {}

    def fake_launch(kind, target, argv=(), trace=False, title=None):
        captured.update(kind=kind, target=target, argv=argv, trace=trace)

    monkeypatch.setattr(shell, "launch_shell", fake_launch)
    code = cli.main(["shell", "-m", "package.module", "--trace", "--", "a", "b"])
    assert code == 0
    assert captured == {"kind": "module", "target": "package.module",
                        "argv": ["a", "b"], "trace": True}


def test_shell_traces_the_initial_target(monkeypatch):
    import ptpython.repl
    shell = load("trace_shell")
    monkeypatch.setenv("PTPYTHON_LENS_HISTORY_DIR", "0")
    monkeypatch.setattr(
        shell, "_config_and_history",
        lambda: (str(CONFIG_DIR / "config.py"), ""),
    )
    source = target_file("FLAG = 5\nprint('target ran')\n")
    captured = {}

    def fake_embed(globals, locals, configure=None, history_filename=None, title=None, **kw):
        with create_pipe_input() as inp:
            repl = PythonRepl(
                input=inp, output=DummyOutput(),
                get_globals=lambda: globals, get_locals=lambda: locals,
                color_depth=ColorDepth.DEPTH_24_BIT,
            )
            configure(repl)
        captured["globals"] = globals

    monkeypatch.setattr(ptpython.repl, "embed", fake_embed)
    try:
        shell.launch_shell("script", str(source), trace=True)
        namespace = captured["globals"]
        assert namespace["FLAG"] == 5
        session = namespace["lens"]
        assert session.last is not None
        assert session.last.nodes
        assert session.last.source.endswith(source.name)
        session.close()
    finally:
        source.unlink(missing_ok=True)
