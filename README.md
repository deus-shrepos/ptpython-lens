# ptpython-lens

A [ptpython](https://github.com/prompt-toolkit/ptpython) configuration that adds three things to the REPL:

- **Helix editing mode**, next to ptpython's Vi and Emacs modes.
- **An exception explorer (F9)** for the last error: the exception chain, each frame's source and its local variables.
- **A trace viewer (F8 to record, F7 to view)** that records what a command did and shows it as a summary, a call tree, a step-by-step replay, a sequence diagram between objects and tasks, the attribute history of your objects, an asyncio task timeline, and a profile.

It was written for reading coroutine runtimes, such as a hand-written kernel with traps, a ready queue and a sleep heap, and asyncio code, but it works on any Python you type at the prompt.

## Requirements

- ptpython 3.x with prompt_toolkit 3.x. Tested with ptpython 3.0.32 and prompt_toolkit 3.0.53.
- Python 3.12 or newer for the trace viewer, which records with `sys.monitoring`. Helix mode and the exception explorer are written for 3.10 and newer, but have only been run on 3.13. On a Python older than 3.12, F7 and F8 print a message instead.
- Linux, macOS or WSL. `install.sh` needs bash.

## Install

```sh
git clone https://github.com/<you>/ptpython-lens.git
cd ptpython-lens
./install.sh
```

`install.sh` symlinks the files in `ptpython_config/` into `~/.config/ptpython` (or `$XDG_CONFIG_HOME/ptpython`), so a `git pull` updates the REPL. Any file it would replace is renamed to `<name>.bak-<timestamp>` first. Use `./install.sh --copy` to copy the files instead of linking them.

`config.py` also holds ordinary ptpython settings (completion, colour scheme, pager). Edit the `configure()` function at the bottom to change them.

## Editing modes

F4 cycles Emacs, Vi and Helix, and the F2 options menu lists all three. Helix is the default; change the `set_editing_mode(repl, "Helix")` line in `configure()` to start in another mode.

Helix mode selects first and then acts on the selection. It is built on ptpython's vi mode, so insert mode is vi's insert mode and keys Helix mode does not define fall through to vi.

| Keys | Action |
| --- | --- |
| `h j k l` | move; extend the selection in select mode |
| `w b e`, `W B E` | select to the next word start, previous word start, word end |
| `x` | select the line; repeat to extend down |
| `%` | select everything |
| `v` | toggle select (extend) mode |
| `;`, `Alt-;` | collapse the selection; flip its direction |
| `d`, `Alt-d` | delete the selection, with or without yanking |
| `c`, `Alt-c` | change the selection, with or without yanking |
| `y`, `p`, `P` | yank; paste after or before |
| `r<char>` | replace every selected character |
| `i a I A o O` | enter insert mode at the selection, line start or end, or a new line |
| `u`, `U` | undo, redo |
| `gh gl gs gg ge` | line start, line end, first non-blank, buffer start, buffer end |

There are no multiple cursors, and the `m`, `space`, `t` and `f` menus are not implemented. Yanks go to ptpython's clipboard, not the system one.

## Source for code typed at the prompt

ptpython compiles every command under the name `<stdin>`, so tracebacks cannot show the source of a function you defined in an earlier command. This config compiles each command as `<repl-N>` and registers its text with `linecache`. Tracebacks, `pdb.pm()`, the exception explorer and the trace viewer can then show those lines.

## Exception explorer (F9)

F9 opens the most recent exception. The left side shows the exception, one line on where it was raised and how it is chained, a table of the chain (causes, exceptions raised while handling another, ExceptionGroup members) and the traceback. The right side shows the source around the selected frame's line and its local variables with their types.

`j`/`k` move along the traceback, `n`/`p` switch between exceptions in the chain, and `q` closes it. It needs no recording, because a traceback keeps every frame and its variables alive.

## Trace viewer

Press F8 to turn recording on. The status bar shows `TRACE`, and every command you run is recorded until you press F8 again. After each recorded command ptpython prints a line such as `[trace] 24 calls in 4.50 ms. Press F7 to explore.` The last trace is also available at the prompt as `_trace`.

F7 opens the viewer. `Tab` or `1` to `7` switch views, `?` shows a glossary, `S` opens the settings, and `q` closes it.

| View | What it shows |
| --- | --- |
| 1 Summary | The result, which tasks ran concurrently, where the time went, which exceptions were raised and where they were caught, and an outline of the calls. |
| 2 Tree | Every call under its caller, with total and self time, a bar for its share of the run, its arguments and its outcome. |
| 3 Steps | Every recorded step in order: time, gap since the previous step (slow gaps highlighted), event, task, function and value. The side pane shows the source, the current line's bytecode, the stack, the locals (changed values marked with `*`) and the asyncio tasks. |
| 4 Flow | A sequence diagram: one lifeline per object and per task, arrows for calls, returns, yields and resumes, a separator for each turn of the scheduler, and a `◆` where an object's attributes changed. |
| 5 Objects | Each object of your own classes: who created it, where it was held, and each attribute's history as a sequence of values, with the step, method and statement of every change. |
| 6 Timeline | One row per asyncio task across the run: when it ran and when it waited, and on what. |
| 7 Profile | Self time, total time and call count per function, including C functions when C calls are recorded. |

### Names in Flow and Objects

An object whose class has one instance is shown by its type, such as `Kernel`. Several instances are told apart by an identifying attribute such as `tid`, `id` or `name` (`Task(tid=1)`), and otherwise by number (`Task 2`).

In Flow, every coroutine in an await chain shares the lifeline of the task it belongs to. The lifeline is named after the coroutine and the object that holds it (`main · Task(tid=1)`), or after the asyncio task name (`fetch · fetch-1`). A trap yielded through several coroutines is drawn as one arrow, with the chain written in the message. Press `e` to give every coroutine its own lifeline again. Rows that rarely matter (`return None`, `__init__` returns, repeated chain hops) are hidden; `r` shows them.

The object that holds a task's coroutine is found by matching its attribute values against the coroutine's name, in order of appearance. That is correct for the usual `Task(coro)` design, but two tasks running the same coroutine function can be paired with the wrong objects.

### What to record

By default a recording has calls, returns, yields, resumes and exceptions. Three more levels can be turned on in the viewer's settings (`S`, then `c`, `l` or `b`) or at the prompt through the `tracing` object:

```python
>>> tracing
tracing: records calls; suppresses nothing
>>> tracing.c_calls = True    # calls into C code, such as deque.append and coroutine.send, with their duration
>>> tracing.lines = True      # every statement, with locals; attribute changes are tied to the exact statement
>>> tracing.bytecode = True   # every bytecode instruction (very detailed and slow)
```

The settings apply to the next recording. In Steps and Flow, `c`, `s` and `b` show or hide C calls, statements and bytecode.

### Suppressing calls

Press `x` on a row in Tree, Steps, Flow or Profile to suppress that function. Its calls, and everything they call, disappear from the current trace, and later recordings in the same session skip them. The code still runs.

In the settings panel (`S`), `a` adds a pattern and `d` removes one. A pattern is either a function's qualified name, with `*` wildcards (`Kernel.handle`, `TinyLoop.event`, `*.event`, `Kernel.*`), or a statement's location (`tinyloop.py:42`, `<repl-3>:5`), which suppresses the calls made on that line. The same works at the prompt with `tracing.add("Kernel.handle")` and `tracing.remove(...)`. The Summary page reports how many calls each pattern skipped.

Patterns to apply from the start go in `config.py`:

```python
_install_tracing(repl, c_calls=False, lines=False, bytecode=False, suppress=("TinyLoop.event",))
```

### Limits

- Only code outside the standard library and site-packages is recorded, so library code shows up only as the time spent in it.
- Only the thread that ran the command is recorded.
- Recording slows the traced code down: about 10 microseconds per recorded event. Tight loops in your own code run hundreds of times slower. Compare times within a trace, not with untraced runs.
- A trace stops after 50,000 events and is marked as truncated. Bytecode recording reaches that quickly.
- An object's attributes are compared at each step while it is `self` or a local variable of traced code on the stack. A value overwritten twice between two steps shows only its last value.
- Values are shown with `reprlib`, so long ones are cut short. `repr()` runs your `__repr__` methods; recording pauses while it does.
- For C calls, Python reports only the receiver or the first argument, so `deque.append on deque([...])` shows the deque, not the item appended.
- Top-level `await` needs `ptpython --asyncio`. That is a ptpython limit; in plain mode, use `asyncio.run(...)`.

## Example

`examples/tinykernel.py` is a small kernel built from `types.coroutine` traps, a ready deque, a sleep heap and spawn/join. To try the viewer on it:

```python
>>> import sys; sys.path.insert(0, "examples")
>>> from tinykernel import Kernel, main
# press F8
>>> Kernel().run(main())
[trace] 24 calls in 4.50 ms. Press F7 to explore.
30
# press F7, then 4 for Flow or 5 for Objects
```

## Tests

```sh
pip install pytest
python -m pytest
```

The tests load the config into a headless ptpython, type Helix keys, record traces of the example kernel and of asyncio code at each recording level, check suppression and object tracking, and render every view of the trace viewer.

## Layout

```
ptpython_config/
  config.py            ptpython settings, Helix mode, F4/F8/F7/F9 keys, <repl-N> source registration
  trace_recorder.py    the recorder (sys.monitoring), TraceSettings and suppression
  trace_viewer.py      the F7 viewer
  exception_viewer.py  the F9 explorer
  pretty.py            wording shared by the viewers: names, durations, glossary
examples/tinykernel.py
tests/
install.sh
```
