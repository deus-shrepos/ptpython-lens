"""Import native syscall traces and attach them to a Python trace.

The first backend reads Linux strace output produced with ``-f -ttt -T -yy``
(a follow mode, absolute timestamps, durations and fd paths).  This is the
usual way to get real kernel syscalls on Linux and WSL.  The Python trace
keeps a wall-clock start time so the two clocks can be aligned, and the
result is stored as OsEvent records alongside the audit events.

strace is an external tool: install it (for example ``sudo apt install
strace`` on Ubuntu/WSL) and run ptpython or the ptlens command under it.
"""

from __future__ import annotations

import bisect
import importlib.util
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

__all__ = ["StraceRecord", "parse_strace", "attach_strace", "strace_argv"]


def _sibling(name: str):
    module_name = f"_ptpython_config_{name}"
    module = sys.modules.get(module_name)
    if module is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), f"{name}.py")
        spec = importlib.util.spec_from_file_location(module_name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
    return module


@dataclass(slots=True)
class StraceRecord:
    epoch_ns: int
    tid: int | None
    name: str
    args: str
    result: str
    dur_ns: int | None = None


_PREFIX = r"^(?:(?:\[pid\s+(?P<bpid>\d+)\]\s+)|(?:(?P<tpid>\d+)\s+))?"
_TS = r"(?P<ts>\d+\.\d+)\s+"
_COMPLETE = re.compile(
    _PREFIX + _TS + r"(?P<name>[A-Za-z0-9_]+)\((?P<args>.*)\)\s+=\s+(?P<result>.*)$"
)
_UNFINISHED = re.compile(
    _PREFIX + _TS + r"(?P<name>[A-Za-z0-9_]+)\((?P<args>.*)\s+<unfinished \.\.\.>$"
)
_RESUMED = re.compile(
    _PREFIX + _TS + r"<\.\.\.\s+(?P<name>[A-Za-z0-9_]+)\s+resumed>(?P<rest>.*)$"
)


def _epoch_ns(text: str) -> int:
    sec, dot, frac = text.partition(".")
    if not dot:
        return int(sec) * 1_000_000_000
    return int(sec) * 1_000_000_000 + int((frac + "000000000")[:9])


def _duration_ns(text: str | None) -> int | None:
    if not text:
        return None
    sec, dot, frac = text.partition(".")
    if not dot:
        return int(sec) * 1_000_000_000
    return int(sec) * 1_000_000_000 + int((frac + "000000000")[:9])


def _split_duration(line: str) -> tuple[str, int | None]:
    match = re.search(r"\s+<(\d+\.\d+)>\s*$", line)
    if match is None:
        return line.rstrip(), None
    return line[: match.start()].rstrip(), _duration_ns(match.group(1))


def parse_strace(text: str) -> list[StraceRecord]:
    """Parse strace -f -ttt -T output.

    Complete lines become records.  Interleaved multi-thread calls split
    into ``<unfinished ...>`` + ``<... name resumed>`` pieces are paired by
    thread; unpaired pieces are left out.
    """
    out: list[StraceRecord] = []
    pending: dict[tuple[int | None, str], str] = {}
    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        # Drop strace's optional leading pid column when -o with -f writes
        #  12345 169...
        # (the regexes also understand [pid 12345]).
        rest, dur = _split_duration(line)
        unfinished = _UNFINISHED.match(rest)
        if unfinished:
            tid = int(unfinished.group("bpid") or unfinished.group("tpid") or 0) or None
            pending[(tid, unfinished.group("name"))] = unfinished.group("args")
            continue
        resumed = _RESUMED.match(rest)
        if resumed:
            tid = int(resumed.group("bpid") or resumed.group("tpid") or 0) or None
            name = resumed.group("name")
            args = pending.pop((tid, name), None)
            if args is None:
                continue
            tail = resumed.group("rest")
            # tail starts with the remainder of the argument list, usually
            # ")" or ", ... )".  The closing ")" is outside `rest`.
            result = ""
            if ")" in tail:
                more, _, after = tail.partition(")")
                after = after.lstrip()
                if after.startswith("="):
                    result = after[1:].strip()
                args = args + more
            out.append(StraceRecord(
                _epoch_ns(resumed.group("ts")), tid, name, args, result, dur,
            ))
            continue
        match = _COMPLETE.match(rest)
        if not match:
            continue
        tid = int(match.group("bpid") or match.group("tpid") or 0) or None
        out.append(StraceRecord(
            _epoch_ns(match.group("ts")), tid, match.group("name"),
            match.group("args"), match.group("result").strip(), dur,
        ))
    return out


def strace_argv(command: list[str], log_path: str) -> list[str]:
    """The strace invocation recommended by the docs and CLI."""
    return ["strace", "-f", "-ttt", "-T", "-yy", "-s", "300",
            "-o", str(log_path)] + list(command)


def attach_strace(trace, source, window: bool = True) -> int:
    """Attach syscalls from a strace log (path or text) to ``trace``.

    Returns the number of events attached.  With ``window`` true only
    syscalls starting inside the trace's own time interval are used, so a
    log from a whole ptpython session can be attached to one command trace.
    """
    R = _sibling("trace_recorder")
    text = Path(source).read_text(encoding="utf-8", errors="replace") if (
        isinstance(source, (str, os.PathLike)) and os.path.isfile(source)
    ) else str(source)
    records = parse_strace(text)
    if not records:
        return 0
    if not getattr(trace, "wall_start_ns", 0):
        raise ValueError("trace has no wall-clock start; cannot align strace timestamps")
    events = trace.events
    times = [e.t_ns for e in events]
    attached = 0
    for record in records:
        t_ns = trace.start_ns + (record.epoch_ns - trace.wall_start_ns)
        if window and not (trace.start_ns <= t_ns <= trace.end_ns):
            continue
        step = max(bisect.bisect_right(times, t_ns) - 1, -1) if times else -1
        node = events[step].node if step >= 0 else -1
        thread = f"tid={record.tid}" if record.tid is not None else ""
        trace.os_events.append(R.OsEvent(
            t_ns=t_ns, source="syscall", name=record.name,
            args=record.args[:2000], result=record.result[:1000],
            dur_ns=record.dur_ns, thread=thread, node=node, step=step,
        ))
        attached += 1
    trace.os_events.sort(key=lambda e: e.t_ns)
    return attached
