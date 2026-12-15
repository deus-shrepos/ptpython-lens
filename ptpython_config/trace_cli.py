"""``ptlens`` command line: record scripts/modules/programs, view or export traces."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile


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


def _settings(args):
    R = _sibling("trace_recorder")
    mode = "sample" if getattr(args, "profile", False) else args.mode
    settings = R.TraceSettings(
        c_calls=args.c_calls, lines=args.lines, bytecode=args.bytecode,
        suppress=args.suppress, focus=args.focus, memory=args.memory,
        mode=mode, watchpoints=args.watch, stop_conditions=args.stop,
        max_events=args.max_events, audit=args.audit,
        audit_patterns=tuple(args.audit_pattern) if args.audit_pattern else None,
        c_stacks=getattr(args, "c_stacks", False),
        perf_hz=getattr(args, "perf_hz", 99),
    )
    for pattern in args.tracepoint:
        settings.tracepoint(pattern)
    return settings


def _make_session(args):
    S = _sibling("trace_session")
    Store = _sibling("trace_store")
    return S.TraceSession(
        _settings(args),
        history=getattr(args, "history", 5),
        history_dir=getattr(args, "history_dir", None) or Store.default_history_dir(),
        autosave=getattr(args, "history_dir", None) is not None,
    )


def _add_target_options(parser) -> None:
    parser.add_argument("script", nargs="*",
                        help="Python file to run; extra words are its arguments")
    parser.add_argument("-m", "--module", metavar="MODULE",
                        help="run a module as __main__, like python -m")
    parser.add_argument("--call", metavar="MODULE:QUALNAME",
                        help="import and call a console entry point")


def _add_recording_options(parser) -> None:
    parser.add_argument("--mode", choices=("events", "sample", "both"), default="events")
    parser.add_argument("--lines", action="store_true", help="record executed statements")
    parser.add_argument("--c-calls", action="store_true", help="record calls into C code")
    parser.add_argument("--bytecode", action="store_true", help="record bytecode instructions")
    parser.add_argument("--memory", action="store_true", help="track Python allocations")
    parser.add_argument("--audit", action="store_true",
                        help="record Python-visible OS-facing audit events")
    parser.add_argument("--audit-pattern", action="append", default=[], metavar="GLOB",
                        help="override the audit event globs (repeatable)")
    parser.add_argument("--focus", action="append", default=[], metavar="MODULE",
                        help="also trace this library module/package (repeatable)")
    parser.add_argument("--suppress", action="append", default=[], metavar="PATTERN")
    parser.add_argument("--watch", action="append", default=[], metavar="EXPR")
    parser.add_argument("--stop", action="append", default=[], metavar="EXPR")
    parser.add_argument("--tracepoint", action="append", default=[], metavar="QUALNAME")
    parser.add_argument("--max-events", type=int, default=50_000)
    parser.add_argument("--history-dir", metavar="DIR",
                        help="also save this trace in DIR")
    parser.add_argument("--html", metavar="FILE", help="also write an HTML report")
    parser.add_argument("--md", metavar="FILE", help="also write a Markdown report")
    parser.add_argument("--json", metavar="FILE", help="also write the trace as JSON")
    parser.add_argument("--strace", action="store_true",
                        help="run the script under Linux strace and merge syscalls (WSL/Linux)")
    parser.add_argument("--strace-log", metavar="FILE",
                        help="keep the raw strace log at FILE")
    parser.add_argument("--c-stacks", action="store_true",
                        help="sample CPython/native C stacks with perf (Linux/WSL)")
    parser.add_argument("--perf-hz", type=int, default=99,
                        help="perf sampling frequency in Hz (default 99)")
    parser.add_argument("--speedscope", metavar="FILE",
                        help="write sampling data in speedscope format")
    parser.add_argument("--view", action="store_true", help="open the viewer (needs a terminal)")


def _report(trace, args) -> int:
    Store = _sibling("trace_store")
    print(f"[lens] {len(trace.nodes)} calls, {len(trace.events)} steps, "
          f"{trace.duration_ns / 1e6:.2f} ms"
          + (f", stopped: {trace.stop_reason}" if trace.stop_reason else ""))
    compiles = getattr(trace, "compile_events", ())
    if compiles:
        total = sum(c.dur_ns for c in compiles)
        print(f"[lens] bytecode generation: {len(compiles)} compile(s), "
              f"{total / 1e6:.2f} ms")
    if trace.os_events:
        audits = sum(1 for e in trace.os_events if e.source == "audit")
        syscalls = sum(1 for e in trace.os_events if e.source == "syscall")
        print(f"[lens] OS events: {audits} audit, {syscalls} syscall")
    if trace.c_stacks is not None:
        print(f"[lens] C stacks: {len(trace.c_stacks.samples)} samples"
              + (f" at {trace.c_stacks.frequency} Hz" if trace.c_stacks.frequency else ""))
    elif trace.c_stack_error:
        print(f"[lens] C stacks unavailable: {trace.c_stack_error}")
    if args.html:
        print(f"[lens] HTML: {Store.export_html(trace, args.html)}")
    if args.md:
        print(f"[lens] Markdown: {Store.export_markdown(trace, args.md)}")
    if args.json:
        print(f"[lens] JSON: {Store.save_trace(trace, args.json)}")
    if args.speedscope and trace.sampling is not None:
        S = _sibling("trace_sampling")
        path = args.speedscope
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(S.to_speedscope(trace.sampling), fh)
        print(f"[lens] speedscope: {path}")
    if args.view:
        _open_viewer(trace, args)
    return 0


def _open_viewer(trace, args=None) -> None:
    V = _sibling("trace_viewer")
    R = _sibling("trace_recorder")
    settings = _settings(args) if args is not None and hasattr(args, "mode") else R.TraceSettings()
    V.TraceViewer(trace, settings=settings).run()


def _target_child_argv(args) -> list[str]:
    if getattr(args, "module", None):
        return ["--module", args.module]
    if getattr(args, "call", None):
        return ["--call", args.call]
    return [args.script]


def _run_target(session, args):
    if getattr(args, "module", None):
        return session.run_module(args.module, argv=args.script_args)
    if getattr(args, "call", None):
        return session.run_entrypoint(args.call, argv=args.script_args)
    return session.run_script(args.script, argv=args.script_args)


def _strace_child_args(args, json_path: str) -> list[str]:
    command = ([sys.executable, "-m", "ptpython_config.trace_cli", "run"]
               + _target_child_argv(args))
    if args.mode != "events":
        command += ["--mode", args.mode]
    for flag, attribute in (
        ("--lines", "lines"), ("--c-calls", "c_calls"),
        ("--bytecode", "bytecode"), ("--memory", "memory"),
        ("--audit", "audit"), ("--c-stacks", "c_stacks"),
    ):
        if getattr(args, attribute):
            command.append(flag)
    if getattr(args, "c_stacks", False):
        command += ["--perf-hz", str(getattr(args, "perf_hz", 99))]
    for pattern in args.audit_pattern:
        command += ["--audit-pattern", pattern]
    for pattern in args.focus:
        command += ["--focus", pattern]
    for pattern in args.suppress:
        command += ["--suppress", pattern]
    for expression in args.watch:
        command += ["--watch", expression]
    for expression in args.stop:
        command += ["--stop", expression]
    for pattern in args.tracepoint:
        command += ["--tracepoint", pattern]
    command += ["--max-events", str(args.max_events), "--json", json_path]
    if args.script_args:
        command += ["--", *args.script_args]
    return command


def _run_with_strace(args) -> int:
    if os.name == "nt" or shutil.which("strace") is None:
        print("ptlens: --strace needs Linux strace (use it from WSL or Linux, "
              "after installing the strace package).", file=sys.stderr)
        return 2
    native = _sibling("trace_native")
    Store = _sibling("trace_store")
    folder = tempfile.mkdtemp(prefix="ptlens-strace-")
    log = os.path.abspath(args.strace_log) if args.strace_log else os.path.join(folder, "syscalls.log")
    trace_path = os.path.join(folder, "trace.json")
    command = native.strace_argv(_strace_child_args(args, trace_path), log)
    env = dict(os.environ)
    env["PTPLENS_STRACE_CHILD"] = "1"
    try:
        result = subprocess.run(command, env=env).returncode
        if not os.path.exists(trace_path):
            print("ptlens: the traced child did not produce a trace.", file=sys.stderr)
            return result or 1
        trace = Store.load_trace(trace_path)
        try:
            count = native.attach_strace(trace, log, window=True)
        except ValueError as error:
            print(f"ptlens: {error}", file=sys.stderr)
            count = 0
        if count:
            print(f"[lens] attached {count} syscall events from strace")
        _report(trace, args)
        return result
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _is_strace_child() -> bool:
    return os.environ.get("PTPLENS_STRACE_CHILD") == "1"


def _cmd_run(args) -> int:
    if getattr(args, "strace", False):
        return _run_with_strace(args)
    session = _make_session(args)
    try:
        _run_target(session, args)
    except SystemExit as error:
        code = error.code if isinstance(error.code, int) else 0
    except BaseException:
        import traceback

        traceback.print_exc()
        if session.last is not None:
            if _is_strace_child():
                if args.json:
                    _sibling("trace_store").save_trace(session.last, args.json)
            else:
                _report(session.last, args)
        return 1
    else:
        code = 0
    trace = session.last
    if trace is None:
        return code
    if _is_strace_child():
        if args.json:
            _sibling("trace_store").save_trace(trace, args.json)
        return code
    _report(trace, args)
    return code


def _cmd_view(args) -> int:
    Store = _sibling("trace_store")
    trace = Store.load_trace(args.trace)
    _open_viewer(trace)
    return 0


def _cmd_export(args) -> int:
    Store = _sibling("trace_store")
    trace = Store.load_trace(args.trace)
    if args.html:
        print(Store.export_html(trace, args.html, label=args.label))
    if args.md:
        print(Store.export_markdown(trace, args.md, label=args.label))
    if args.json:
        Store.save_trace(trace, args.json, label=args.label)
    return 0


def _cmd_import_native(args) -> int:
    Store = _sibling("trace_store")
    native = _sibling("trace_native")
    trace = Store.load_trace(args.trace)
    try:
        count = native.attach_strace(trace, args.log, window=not args.all)
    except ValueError as error:
        print(f"ptlens: {error}", file=sys.stderr)
        return 2
    print(f"[lens] attached {count} syscall events")
    out = args.out or str(__import__("pathlib").Path(args.trace).with_suffix(".native.json"))
    Store.save_trace(trace, out)
    print(f"[lens] JSON: {out}")
    if args.html:
        print(f"[lens] HTML: {Store.export_html(trace, args.html)}")
    if args.md:
        print(f"[lens] Markdown: {Store.export_markdown(trace, args.md)}")
    return 0


def _cmd_shell(args) -> int:
    shell = _sibling("trace_shell")
    kind = target = None
    if getattr(args, "module", None):
        kind, target = "module", args.module
    elif getattr(args, "call", None):
        kind, target = "call", args.call
    elif getattr(args, "script", None):
        kind, target = "script", args.script
    shell.launch_shell(kind, target, argv=args.script_args, trace=args.trace)
    return 0


def _cmd_import_cstacks(args) -> int:
    Store = _sibling("trace_store")
    C = _sibling("trace_cstacks")
    trace = Store.load_trace(args.trace)
    try:
        count = C.attach_perf(trace, args.source, window=not args.all)
    except (RuntimeError, ValueError) as error:
        print(f"ptlens: {error}", file=sys.stderr)
        return 2
    print(f"[lens] attached {count} C-stack samples")
    out = args.out or str(__import__("pathlib").Path(args.trace).with_suffix(".cstacks.json"))
    Store.save_trace(trace, out)
    print(f"[lens] JSON: {out}")
    if args.html:
        print(f"[lens] HTML: {Store.export_html(trace, args.html)}")
    if args.md:
        print(f"[lens] Markdown: {Store.export_markdown(trace, args.md)}")
    return 0


def _cmd_diff(args) -> int:
    Store = _sibling("trace_store")
    diff = Store.diff_traces(Store.load_trace(args.before), Store.load_trace(args.after))
    print("\n".join(diff.lines()))
    return 0


def _cmd_history(args) -> int:
    Store = _sibling("trace_store")
    folder = args.dir or Store.default_history_dir()
    for path in sorted(__import__("pathlib").Path(folder).glob("*.json")):
        try:
            trace = Store.load_trace(path)
        except Exception:
            continue
        print(f"{path.name}  {trace.duration_ns / 1e6:.2f} ms  "
              f"{len(trace.nodes)} calls  {(trace.source.splitlines() or [''])[0][:60]}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ptlens", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="record a Python script or module")
    _add_target_options(run)
    _add_recording_options(run)
    run.set_defaults(func=_cmd_run)

    profile = sub.add_parser("profile", help="sample-profile a Python script or module")
    _add_target_options(profile)
    profile.add_argument("--speedscope", metavar="FILE")
    profile.add_argument("--html", metavar="FILE")
    profile.add_argument("--view", action="store_true")
    profile.add_argument("--c-stacks", action="store_true",
                         help="also sample CPython/native C stacks with perf")
    profile.add_argument("--perf-hz", type=int, default=99)
    profile.set_defaults(func=_cmd_run, profile=True, mode="sample", lines=False,
                         c_calls=False, bytecode=False, memory=False, focus=[],
                         suppress=[], watch=[], stop=[], tracepoint=[], max_events=50_000,
                         history_dir=None, md=None, json=None, audit=False,
                         audit_pattern=[], c_stacks=False, perf_hz=99)

    shell = sub.add_parser("shell",
                           help="open ptpython with a script/module loaded")
    _add_target_options(shell)
    shell.add_argument("--trace", action="store_true",
                       help="record the initial target run before the prompt")
    shell.set_defaults(func=_cmd_shell)

    view = sub.add_parser("view", help="open a saved trace")
    view.add_argument("trace")
    view.set_defaults(func=_cmd_view)

    export = sub.add_parser("export", help="export a saved trace")
    export.add_argument("trace")
    export.add_argument("--html", metavar="FILE")
    export.add_argument("--md", metavar="FILE")
    export.add_argument("--json", metavar="FILE")
    export.add_argument("--label")
    export.set_defaults(func=_cmd_export)

    diff = sub.add_parser("diff", help="compare two saved traces")
    diff.add_argument("before")
    diff.add_argument("after")
    diff.set_defaults(func=_cmd_diff)

    native = sub.add_parser("import-native",
                            help="attach a Linux strace log to a saved trace")
    native.add_argument("trace")
    native.add_argument("log")
    native.add_argument("--out", "-o", metavar="FILE")
    native.add_argument("--all", action="store_true",
                        help="include syscalls outside the trace's time window")
    native.add_argument("--html", metavar="FILE")
    native.add_argument("--md", metavar="FILE")
    native.set_defaults(func=_cmd_import_native)

    cstacks = sub.add_parser("import-cstacks",
                             help="attach perf C stacks to a saved trace")
    cstacks.add_argument("trace")
    cstacks.add_argument("source", help="perf.data or perf script text")
    cstacks.add_argument("--out", "-o", metavar="FILE")
    cstacks.add_argument("--all", action="store_true",
                         help="include samples outside the trace's time window")
    cstacks.add_argument("--html", metavar="FILE")
    cstacks.add_argument("--md", metavar="FILE")
    cstacks.set_defaults(func=_cmd_import_cstacks)

    history = sub.add_parser("history", help="list saved traces")
    history.add_argument("--dir")
    history.set_defaults(func=_cmd_history)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, extras = parser.parse_known_args(argv)
    if args.command in ("run", "profile", "shell"):
        # Extra words after (or after options following) the target are the
        # target's own argv; ptlens options may appear before or after it.
        # argparse keeps a leading "--" separator in extras when options
        # preceded it; it is not an argument for the target.
        extras = extras[1:] if extras and extras[0] == "--" else extras
        positional = list(getattr(args, "script", None) or [])
        if getattr(args, "module", None) or getattr(args, "call", None):
            args.script_args = positional + extras
            args.script = None
        else:
            args.script = positional[0] if positional else None
            args.script_args = positional[1:] + extras
        targets = sum(bool(getattr(args, name, None))
                      for name in ("script", "module", "call"))
        if args.command == "shell":
            if targets > 1:
                parser.error("give at most one of script, --module and --call")
            if targets == 0 and args.script_args:
                parser.error("arguments were given without a target")
            if targets == 0 and getattr(args, "trace", False):
                parser.error("--trace needs a shell target")
        elif targets != 1:
            parser.error("give exactly one of script, --module and --call")
    elif extras:
        parser.error("unrecognized arguments: " + " ".join(extras))
    if getattr(args, "profile", False) and args.mode != "sample":
        args.mode = "sample"
    if args.command in ("run", "profile") and sys.version_info < (3, 12):
        print("ptlens recording needs Python 3.12+ (sys.monitoring).", file=sys.stderr)
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
