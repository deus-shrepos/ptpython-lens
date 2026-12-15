"""Plain-language wording shared by the trace viewer and exception explorer.

Python's internal names are precise but noisy: `crunch.<locals>.<genexpr>`,
`<module>`, `<repl-3>:1`, `<Future pending cb=[...]>`. Everything shown to
the reader goes through these helpers so the same thing is always described
the same way.
"""

from __future__ import annotations

import re

__all__ = [
    "duration",
    "function_name",
    "place",
    "awaited",
    "event_verb",
    "GLOSSARY",
]


# ------------------------------------------------------------------- time


def duration(ns: int | None) -> str:
    """One unit for everything under a second, so values compare at a glance."""
    if ns is None:
        return "unfinished"
    ms = ns / 1_000_000
    if ms >= 1000:
        return f"{ms / 1000:.2f} s"
    if ms >= 100:
        return f"{ms:.0f} ms"
    if ms >= 10:
        return f"{ms:.1f} ms"
    if ms >= 0.01:
        return f"{ms:.2f} ms"
    return "<0.01 ms"


# ------------------------------------------------------------------ names

_SPECIAL = {
    "<genexpr>": "generator expression",
    "<listcomp>": "list comprehension",
    "<dictcomp>": "dict comprehension",
    "<setcomp>": "set comprehension",
    "<lambda>": "lambda",
}


def function_name(qualname: str, kind: str = "function") -> str:
    """'crunch.<locals>.<genexpr>' -> 'generator expression in crunch'."""
    if kind == "module" or qualname == "<module>":
        return "the command"
    parts = qualname.split(".<locals>.")
    last = parts[-1]
    outer = parts[-2].rsplit(".", 1)[-1] if len(parts) > 1 else None
    if last in _SPECIAL:
        base = _SPECIAL[last]
        return f"{base} in {outer}" if outer else base
    if outer:
        return f"{last} (inside {outer})"
    return last


_REPL_FILE = re.compile(r"<repl-(\d+)>")


def place(filename: str, line: int | None = None) -> str:
    """'<repl-3>', 1 -> 'input 3, line 1'; '/a/b/mod.py', 9 -> 'mod.py:9'."""
    m = _REPL_FILE.fullmatch(filename)
    if m:
        where = f"input {m.group(1)}"
        return f"{where}, line {line}" if line else where
    if filename == "<stdin>":
        return f"input, line {line}" if line else "input"
    if filename == "<string>":
        return f"exec'd code, line {line}" if line else "exec'd code"
    short = filename.rsplit("/", 1)[-1]
    return f"{short}:{line}" if line else short


# ------------------------------------------------------------ async waits

_TASK = re.compile(r"<Task (?:pending|finished|cancelled)? ?name='([^']*)'")


def awaited(text: str) -> str:
    """Describe what a coroutine is waiting on, from the repr of the object.

    Coroutines suspend by handing the event loop a Future; the repr says
    little to most readers, so name the common cases.
    """
    t = text.strip()
    if t in ("None", ""):
        return "nothing: it let other tasks run (sleep(0))"
    m = _TASK.match(t)
    if m:
        return f"task {m.group(1)} to finish"
    if t.startswith("<_GatheringFuture"):
        return "gather() to finish all its tasks"
    if t.startswith("<Future"):
        return "a timer or I/O (a Future)"
    if t.startswith("<Task"):
        return "another task to finish"
    return t


def event_verb(kind: str, is_async: bool) -> str:
    """Short verb for an event, chosen for what it means to the reader."""
    if kind == "yield":
        return "waits" if is_async else "yields"
    if kind == "resume":
        return "wakes" if is_async else "continues"
    return {
        "call": "call",
        "return": "returns",
        "raise": "raises",
        "unwind": "fails",
    }.get(kind, kind)


GLOSSARY = [
    ("call / return", "A function started, and returned a value."),
    ("yield / resume", "A generator or coroutine suspended, and continued. For a "
     "coroutine, yield means it is waiting at an await; the value is what it waits on."),
    ("raise", "An exception was raised in the function, or arrived there from a "
     "call (\"from <callee>\"). If the function then returns, it was caught."),
    ("unwind", "The function exited because an exception left it."),
    ("ccall", "A call into C code (a builtin, or a method of a C type such as "
     "deque.append or coroutine.send), with the time spent in it. Recorded when "
     "C calls are on (S)."),
    ("line", "A statement about to run, with the function's locals. Recorded when "
     "lines are on (S)."),
    ("op", "A bytecode instruction about to run: offset, opcode, argument. "
     "Recorded when bytecode is on (S). Steps always shows the current line's "
     "bytecode under Source."),
    ("suppress", "x on a row, or S then a: a function (Kernel.handle, *.event) or "
     "a statement location (file.py:42). Matching calls and everything they call "
     "are hidden now and not recorded next time; they still run."),
    ("total / self", "Total: wall time of a call, including its callees and any "
     "waiting. Self: time in its own code and untraced library calls only."),
    ("gap", "Time since the previous step. Highlighted gaps (over 5% of the run) "
     "show where time went between steps."),
    ("share", "A call's total time as a fraction of the whole run."),
    ("<module>", "The top-level code of the command typed at the prompt."),
    ("<repl-N>", "The Nth command typed. Functions keep the <repl-N> of the "
     "command that defined them."),
    ("<genexpr> etc.", "The hidden function behind a generator expression or "
     "comprehension (<listcomp>, <dictcomp>, <setcomp>)."),
    ("Task-N", "An asyncio task with an automatic name; create_task(..., name=...) "
     "names it."),
    ("<Future pending>", "What a coroutine waits on: an asyncio.sleep timer, I/O, "
     "or another task's result."),
    ("<idle: ...>", "Time when every coroutine was suspended, so the event loop "
     "had nothing to run."),
    ("times", "Recorded with tracing on, which slows Python code. Compare times "
     "within a trace, not with untraced runs."),
    ("Flow lifelines", "One per object of your classes (Kernel; Task(tid=1) when there "
     "are several, told apart by an attribute such as tid or name), one per task "
     "(main · Task(tid=1): the coroutine and the object holding it), the command, "
     "and asyncio's event loop. e splits tasks into one lifeline per coroutine."),
    ("Flow arrows", "Solid: control goes in (call, resume). Dashed: control comes "
     "back (return, yield, raise). A dot: something happening inside one lifeline, "
     "indented by nesting. A heavy line: that lifeline is on the call stack."),
    ("turn", "A separator each time a driver (your kernel, or asyncio's loop) starts "
     "or resumes a task. A turn ends when the task yields back."),
    ("trivial rows", "return None, __init__ returns and chain echoes are hidden in "
     "Flow; r shows them."),
    ("\u25c6", "The object's attributes changed at this step. Changes are noticed "
     "when the object is self or a local variable of traced code on the stack, so a "
     "value overwritten twice between two steps shows only its last value."),
]
