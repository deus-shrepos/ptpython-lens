"""``ptlens`` command line: record a script, view or export saved traces."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys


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
        max_events=args.max_events,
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


def _add_recording_options(parser) -> None:
    parser.add_argument("--mode", choices=("events", "sample", "both"), default="events")
    parser.add_argument("--lines", action="store_true", help="record executed statements")
    parser.add_argument("--c-calls", action="store_true", help="record calls into C code")
    parser.add_argument("--bytecode", action="store_true", help="record bytecode instructions")
    parser.add_argument("--memory", action="store_true", help="track Python allocations")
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
    parser.add_argument("--speedscope", metavar="FILE",
                        help="write sampling data in speedscope format")
    parser.add_argument("--view", action="store_true", help="open the viewer (needs a terminal)")


def _report(trace, args) -> int:
    Store = _sibling("trace_store")
    print(f"[lens] {len(trace.nodes)} calls, {len(trace.events)} steps, "
          f"{trace.duration_ns / 1e6:.2f} ms"
          + (f", stopped: {trace.stop_reason}" if trace.stop_reason else ""))
    if args.html:
        print(f"[lens] HTML: {Store.export_html(trace, args.html)}")
    if args.md:
        print(f"[lens] Markdown: {Store.export_markdown(trace, args.md)}")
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


def _cmd_run(args) -> int:
    session = _make_session(args)
    try:
        session.run_script(args.script, argv=args.script_args)
    except SystemExit as error:
        code = error.code if isinstance(error.code, int) else 0
    except BaseException:
        import traceback

        traceback.print_exc()
        if session.last is not None:
            _report(session.last, args)
        return 1
    else:
        code = 0
    trace = session.last
    if trace is None:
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

    run = sub.add_parser("run", help="record a Python script")
    run.add_argument("script")
    _add_recording_options(run)
    run.set_defaults(func=_cmd_run)

    profile = sub.add_parser("profile", help="sample-profile a Python script")
    profile.add_argument("script")
    profile.add_argument("--speedscope", metavar="FILE")
    profile.add_argument("--html", metavar="FILE")
    profile.add_argument("--view", action="store_true")
    profile.set_defaults(func=_cmd_run, profile=True, mode="sample", lines=False,
                         c_calls=False, bytecode=False, memory=False, focus=[],
                         suppress=[], watch=[], stop=[], tracepoint=[], max_events=50_000,
                         history_dir=None, md=None)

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

    history = sub.add_parser("history", help="list saved traces")
    history.add_argument("--dir")
    history.set_defaults(func=_cmd_history)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, extras = parser.parse_known_args(argv)
    if args.command in ("run", "profile"):
        # Extra words after (or after options following) the script are the
        # script's own argv; ptlens options may appear before or after it.
        args.script_args = extras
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
