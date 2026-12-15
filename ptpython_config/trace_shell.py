"""Open the enhanced ptpython shell on an existing script, module or entry point.

The shell uses the same ptpython configuration (Helix key mode, F5/F8/F7/F9)
and can optionally record the initial target run before the prompt appears.
That is useful for whole programs: run them with ``--trace`` and press F7
afterwards; without ``--trace`` the target only populates the shell's globals.
"""

from __future__ import annotations

import argparse
import builtins
import importlib
import os
import runpy
import sys
import traceback
import types

__all__ = ["launch_shell", "execute_target", "report_exception"]


def _config_and_history() -> tuple[str, str]:
    """Find ptpython's config/history, falling back to the packaged config."""
    config_file = history_file = ""
    try:
        from ptpython.entry_points.run_ptpython import get_config_and_history_file
        config_file, history_file = get_config_and_history_file(
            argparse.Namespace(config_file=None, history_file=None))
    except Exception:
        try:
            import appdirs
            config_dir = os.environ.get(
                "PTPYTHON_CONFIG_HOME",
                appdirs.user_config_dir("ptpython", "prompt_toolkit"))
            data_dir = appdirs.user_data_dir("ptpython", "prompt_toolkit")
            config_file = os.path.join(config_dir, "config.py")
            history_file = os.path.join(data_dir, "history")
        except Exception:
            config_file = history_file = ""
    packaged = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
    if not config_file or not os.path.isfile(config_file):
        if os.path.isfile(packaged):
            config_file = packaged
    return config_file, history_file


def _label(kind: str, target: str) -> str:
    if kind == "module":
        return f"-m {target}"
    return target


def _run_script(target: str, namespace: dict, argv: list[str]) -> None:
    path = os.path.abspath(target)
    folder = os.path.dirname(path)
    if not sys.path or sys.path[0] != folder:
        sys.path.insert(0, folder)
    sys.argv = [path] + list(argv)
    namespace.update({
        "__file__": path,
        "__cached__": None,
        "__loader__": None,
        "__package__": None,
        "__spec__": None,
        "__name__": "__main__",
    })
    with open(path, "rb") as fh:
        code = compile(fh.read(), path, "exec")
    exec(code, namespace, namespace)


def _run_module(target: str, namespace: dict, argv: list[str]) -> None:
    sys.argv = [target] + list(argv)
    main = sys.modules.get("__main__")
    if main is not None and main.__dict__ is namespace:
        runpy._run_module_as_main(target, alter_argv=True)
    else:
        # Tests or embedders that do not own sys.modules["__main__"] still
        # get the module's globals copied into their namespace.
        result = runpy.run_module(target, run_name="__main__", alter_sys=True)
        namespace.update(result)


def _run_call(target: str, namespace: dict, argv: list[str]) -> object:
    module_name, separator, qualname = target.partition(":")
    if not separator or not module_name.strip() or not qualname.strip():
        raise ValueError("entry point must look like package.module:function")
    sys.argv = [target] + list(argv)
    module = importlib.import_module(module_name.strip())
    # Make the module's names available at the interactive prompt, but do
    # not overwrite module metadata like __name__/__file__.
    for name, value in module.__dict__.items():
        if name.startswith("__") and name.endswith("__"):
            continue
        namespace.setdefault(name, value)
    function = module
    for part in qualname.strip().split("."):
        function = getattr(function, part)
    return function()


def execute_target(kind: str, target: str, namespace: dict, argv=(),
                   restore: bool = False) -> None:
    """Execute a target into ``namespace`` (used by the shell).

    With ``restore`` the interpreter's sys.argv/sys.path are restored.
    The public TraceSession.run_module/run_script methods do their own
    isolated execution for non-interactive recordings.
    """
    old_argv = sys.argv[:]
    old_path = list(sys.path)
    try:
        if kind == "script":
            _run_script(target, namespace, list(argv))
        elif kind == "module":
            if not sys.path or sys.path[0] != os.getcwd():
                sys.path.insert(0, os.getcwd())
            _run_module(target, namespace, list(argv))
        elif kind == "call":
            if not sys.path or sys.path[0] != os.getcwd():
                sys.path.insert(0, os.getcwd())
            _run_call(target, namespace, list(argv))
        else:
            raise ValueError(f"unknown target kind: {kind}")
    finally:
        if restore:
            sys.argv = old_argv
            sys.path[:] = old_path


def report_exception(exc: BaseException) -> None:
    if isinstance(exc, SystemExit):
        code = exc.code
        if isinstance(code, str):
            print(code, file=sys.stderr)
        elif code not in (None, 0):
            print(f"Target exited with status {code}.", file=sys.stderr)
        return
    traceback.print_exception(type(exc), exc, exc.__traceback__)
    sys.last_exc = exc  # F9 can open the exception chain afterwards.


def launch_shell(kind: str | None = None, target: str | None = None, argv=(),
                 trace: bool = False, title: str | None = None) -> None:
    """Run the target in a namespace and then open the ptpython shell."""
    from ptpython.repl import embed, run_config

    config_file, history_file = _config_and_history()
    main = types.ModuleType("__main__")
    main.__dict__.update({
        "__name__": "__main__", "__builtins__": builtins,
        "__package__": None, "__doc__": None,
    })
    namespace = main.__dict__
    old_main = sys.modules.get("__main__")
    sys.modules["__main__"] = main
    label = _label(kind, target) if kind and target else ""

    def configure(repl) -> None:  # noqa: ANN001
        if config_file and os.path.isfile(config_file):
            try:
                run_config(repl, config_file)
            except Exception:
                traceback.print_exc()
        # If the user's config is not a ptpython-lens config, install the
        # packaged one as a fallback so F5/F7/F8/F9 and tracing exist.
        if "lens" not in namespace:
            packaged = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.py")
            if packaged != config_file and os.path.isfile(packaged):
                try:
                    run_config(repl, packaged)
                except Exception:
                    traceback.print_exc()
        if kind is None or target is None:
            return
        session = namespace.get("lens")
        started = False
        error = None
        if trace and session is not None:
            try:
                session.start(label)
                started = True
            except BaseException as exc:
                print(f"ptlens: could not start the initial trace: {exc}",
                      file=sys.stderr)
        try:
            execute_target(kind, target, namespace, argv, restore=False)
        except BaseException as exc:
            error = exc
            report_exception(exc)
        finally:
            if started:
                try:
                    session.stop(error)
                except BaseException:
                    traceback.print_exc()

    try:
        embed(
            globals=namespace, locals=namespace,
            configure=configure, history_filename=history_file or None,
            title=title or (f"Python REPL (ptpython-lens: {label})" if label
                            else "Python REPL (ptpython-lens)"),
        )
    finally:
        session = namespace.get("lens")
        if session is not None:
            try:
                session.close()
            except Exception:
                pass
        if old_main is not None:
            sys.modules["__main__"] = old_main
        else:
            sys.modules.pop("__main__", None)
