# ptpython-lens

A [ptpython](https://github.com/prompt-toolkit/ptpython) configuration that turns the REPL into a small graphical debugger:

- **Helix editing mode**, next to ptpython's Vi and Emacs modes.
- **An exception explorer (F9)** for the last error: the exception chain, each frame's source and its local variables.
- **A floating live runtime window (F5)** inside the REPL, with tabs for full stacks, heap types, open sockets, asyncio tasks/coroutines and open files, refreshed while open.
- **A trace viewer (F7)** for recorded commands: summary, call tree, step replay, flow diagram, object history, task timeline with wait-for edges, profile, source heat map, memory, sampled flame graph, OS audit/syscalls and native C stacks.
- **Trace history, save/load, HTML/Markdown export and before/after diffs.**
- **Watchpoints, conditional tracepoints and stop conditions** for narrowing a recording to the interesting moment.
- **A programmatic API, `ptlens` command line and pytest plugin** that use the same recorder outside the REPL.
- **Run any script, module or console entry point** under the tracer, or load it into an interactive enhanced ptpython shell with its globals and F5/F7/F8/F9 available.
- **OS visibility:** Python-visible audited actions (portable), Linux/WSL syscalls imported from `strace`, and bytecode-generation (`compile()`) cost per command.
- **CPython-internal C stacks:** Linux/WSL `perf` samples with native call chains, including interpreter internals, attached to the trace's timeline.
- **A viewer that teaches itself:** `?` opens a scrollable guided tour (workflow, what each view answers, keys, tips, glossary) and `V` opens a plain-language view chooser. Narrow terminals get a compact header and context footer instead of twelve clipped tabs.

It was written for reading coroutine runtimes, such as a hand-written kernel with traps, a ready queue and a sleep heap, and asyncio code, but it works on any Python you type at the prompt.

## Requirements

- ptpython 3.x with prompt_toolkit 3.x. Tested with ptpython 3.0.32 and prompt_toolkit 3.0.53.
- Python 3.12 or newer for event tracing (it uses `sys.monitoring`). Helix mode, the exception explorer and the F5 live window work on older Pythons (the package supports 3.10+), but the F7/F8 and CLI tracing paths need 3.12+.
- Linux, macOS, WSL or native Windows. Both installers are included.
- Pygments is optional: with it, source panes are syntax highlighted; without it they are plain text.
- Native syscall capture additionally needs `strace` on Linux/WSL. On Ubuntu/WSL: `sudo apt install strace`. The audit layer works without any external tool.
- CPython/native C stacks need `perf` on Linux/WSL. On Ubuntu/WSL: `sudo apt install linux-perf` (or `linux-tools-common` plus the kernel tools). Live sampling uses `perf record -p <this process>`; Windows has no perf backend yet.

## Install

### Configuration only

```sh
git clone https://github.com/<you>/ptpython-lens.git
cd ptpython-lens
./install.sh                 # symlink into ~/.config/ptpython
./install.sh --copy          # copy instead
```

On Windows use PowerShell:

```powershell
.\install.ps1                # copy into %LOCALAPPDATA%\prompt_toolkit\ptpython
.\install.ps1 -Dest C:\path\to\ptpython-config
.\install.ps1 -Link          # symbolic links (Developer Mode or elevated shell)
```

`install.ps1` honours `PTPYTHON_CONFIG_HOME`, the same variable ptpython itself uses. Existing files are renamed to `<name>.bak-<timestamp>` first.

### CLI and pytest plugin

Installing the package also creates the `ptlens` command and registers the pytest plugin:

```sh
python -m pip install -e .        # from a checkout
```

The configuration-only installs above do not install console entry points; they only copy the files ptpython loads.

`config.py` also holds ordinary ptpython settings. Edit `configure()` at the bottom to change them. Trace files are saved to:

- Linux/macOS: `~/.local/share/ptpython-lens/traces` (or `$XDG_DATA_HOME/ptpython-lens/traces`)
- Windows: `%LOCALAPPDATA%\ptpython-lens\traces`

Set `PTPYTHON_LENS_HISTORY_DIR` to another directory, or to `0` to keep only in-memory history.

## Editing modes

F4 cycles Emacs, Vi and Helix, and the F2 options menu lists all three. Helix is the default; change `set_editing_mode(repl, "Helix")` in `configure()` to start in another mode.

Helix mode selects first and then acts on the selection. Built on ptpython's vi mode, it uses vi's insert mode and falls through to vi for keys it does not define.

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

## F5 floating live window

**F5** opens a floating, tabbed window inside the REPL. It is a live snapshot of the current interpreter process, not a trace.

Tabs:

- **Stack** — every Python thread (the prompt's own asyncio worker included when present), with its full interesting frame chain. `*` marks frames from your code; unmarked frames are library/bootstrap frames. A thread with no user frames is marked `library-only`, and the main thread shows `idle at prompt` when it is parked in the event loop.
- **Heap** — GC-tracked object count, allocated blocks, a `tracemalloc` figure when tracing is active, and all GC-tracked object types sorted by count.
- **Sockets** — open sockets with address family/kind, local and peer addresses, and file descriptor. The prompt/event-loop self-pipe sockets are excluded.
- **Coroutines** — pending asyncio tasks (with their current coroutine and awaited future type) and standalone coroutine objects. Task-owned coroutine objects are not listed twice.
- **Files** — open, non-terminal files, excluding ptpython/prompt_toolkit internals.

Keys inside the window:

- `1`–`5` switch tabs; `Tab`/`Shift-Tab` cycle tabs.
- `j`/`k` scroll; `PgUp`/`PgDn` page; `g`/`G` go to the top/bottom.
- `r` refreshes now; `Space` pauses/resumes automatic sampling.
- `q`, `Esc` or `F5` closes the window.

The title shows the sample time, whether it is updating or `PAUSED`, and the close key. Tab counts show `Stack`, `Heap`, `Sockets`, `Coroutines` and `Files`. While open the snapshot refreshes about once per second. The status bar shows `[F5] Live` when closed and `LIVE` while open.

This is a live overview, not a pausing debugger. While the main thread is executing a blocking command, the prompt's UI cannot redraw; the next snapshot is rendered when the prompt returns. The window does show background threads/coroutines while the prompt is idle. Collection uses `gc.get_objects()`, so on very large heaps the refresh has a cost; close the window to stop sampling.

## F8, F7 and F9 at a glance

- **F8** cycles `off → record the next command → record every command → off`. The status bar shows `TRACE` / `SAMPLE` / `TRACE+SAMPLE` plus recording levels, with a `-NEXT` suffix while the next command is armed; F8 also prints a short message explaining the new state. A “next” recording disarms itself after the command, even if it raised. A programmatic `tracing.record()`/`session.run()` call does not consume a pending arm.
- **F7** opens the last trace. An exception raised by a traced command is attached to that trace and stays in history.
- **F9** opens the last exception. If the exception happened in a traced command, F9 shows `TRACE available (t)`; **t** opens the viewer at the selected frame's step. In the trace viewer, **Ctrl-E** goes back to the exception chain.
- The last trace is also available at the prompt as `_trace`; the session is `lens`, and the shared settings object is `tracing`.

## Running files, modules and whole programs

`ptlens run` and `ptlens profile` target three kinds of program:

```sh
ptlens run script.py --lines --html report.html
ptlens run -m package.module --c-stacks --json trace.json
ptlens run --call package.module:main -- arg1 arg2
ptlens profile -m package.module --speedscope profile.json
```

- A path records the script file.
- `-m` runs a module as `__main__`, exactly like `python -m` (packages use their `__main__.py`).
- `--call package.module:function` imports the module and calls a console entry point. Target arguments after the target (or after `--`) become `sys.argv[1:]`.

Scripts, modules and entry points are recorded with the same trace history, views and exports as prompt commands. The working directory is put first on `sys.path` for `-m`/`--call`, so local modules resolve.

### An interactive ptpython for any module or program

`ptlens shell` opens the same enhanced ptpython shell, with the target already loaded:

```sh
ptlens shell script.py
ptlens shell -m package.module
ptlens shell --call package.module:main
ptlens shell -m package.module --trace
```

- A script or module runs in the shell's own `__main__` namespace, so its top-level variables, classes and functions are available at the prompt.
- `--call` imports the module and calls the entry point; the module's names are also available in the shell.
- `--trace` records the initial run before the prompt appears. Press F7 afterwards to inspect it; an uncaught target exception is left in F9 (`sys.last_exc`). Without `--trace`, the target only populates the shell and you can use F8 for later commands.
- The shell always loads the ptpython-lens configuration. It uses the user's installed config if present, otherwise the packaged config.
- Target arguments follow the target; put `--` before arguments that could otherwise be parsed as ptlens options.

For a plain script, ptpython's own `ptpython -i script.py` behaves similarly but has no module/entry-point support and does not trace the initial run.

## Exception explorer (F9)

F9 opens the most recent exception. The left side shows the exception, one line on where it was raised and how it is chained, a table of the chain (causes, exceptions raised while handling another, ExceptionGroup members) and the traceback. The right side shows the source around the selected frame's line and its local variables with their types.

`j`/`k` move along the traceback, `n`/`p` switch between exceptions in the chain, and `q` closes it. It needs no recording, because a traceback keeps every frame and its variables alive. `t` is available when the exception has an attached trace and jumps to the selected frame's recorded step.

## Trace viewer

`Tab`, the number keys, `!` (OS) or `@` (C stacks) switch views; `V` opens a menu that explains what each view answers. `?` opens a scrollable guide (workflow, views, keys, tips and glossary), `S` opens the settings, and `q` closes it. The history list is **H**. On narrow terminals the tab bar collapses to the current view and `V views`; on narrow terminals the footer shows the context keys and the guide holds the full reference.

| Key | View | What it shows |
| --- | --- | --- |
| 1 | Summary | The result, tasks, elapsed time, where time went, errors and where they were caught, wait graph, marks and bookmarks, and an outline. |
| 2 | Tree | Every call under its caller, with total and self time, a bar for its share of the run, its arguments and its outcome. |
| 3 | Steps | Every recorded step in order: time, gap since the previous step (slow gaps highlighted), event, thread/task, function and value. The side pane shows source (highlighted), bytecode, stack, locals (changed values marked), tasks and marks. |
| 4 | Flow | A sequence diagram: one lifeline per object and per task (or per coroutine with `e`), arrows for calls, returns, yields and resumes, turn separators for the scheduler, and `◆` where attributes changed. Library stubs are hidden by default; see “Flow navigation” below. |
| 5 | Objects | Each object of your own classes: creator, holders, and each attribute's history with the step and statement of every change. |
| 6 | Timeline | One lane per task and per thread: run/wait spans, thread name in multi-thread traces, awaited objects, wait-for edges, overlap and critical wait chain. |
| 7 | Profile | Self time, total time and call count per function, including C functions when C calls are recorded, sortable with `s`. |
| 8 | Source | Whole-file heat map: hit count, time and marks per line, syntax highlighted; Enter opens the first step on that line. |
| 9 | Memory | Net allocations by line from `tracemalloc`, with peak, block count and approximate change per task/thread. |
| 0 | Flame | Text flame graph from the low-overhead sampling profiler. Requires `sample` or `both` recording mode. |
| ! | OS | Python-visible audit events and imported Linux/WSL syscalls, with args, result, duration and nearest Python step. |
| @ | C stacks | Perf samples of native C/C++ frames, including CPython internals such as `_PyEval_EvalFrameDefault`; shows time, tid/process and the full stack, with the nearest Python step. |

### Viewer keys that apply everywhere

| Keys | Action |
| --- | --- |
| `j`/`k` (`↑`/`↓`, mouse wheel) | move in the current list; use `g`/`G` for top/bottom, Ctrl-D/Ctrl-U for half pages |
| `/` | filter; uses a regular expression when valid, otherwise plain text |
| `Esc` | clear filter, close overlay, or leave the viewer |
| `x` | suppress the selected function (Tree, Steps, Flow, Profile), hidden now and skipped on the next recording |
| `.` / `,` | in Steps and Flow, cycle the event-kind filter forward/back |
| `m` | show only marked/bookmarked steps (works in Steps, Flow and Tree) |
| `B` | bookmark the selected step (lowercase `b` remains the bytecode toggle in Steps/Flow) |
| `a` | attach a note to the selected step |
| `v` | open the selected value in a horizontally-wrapped pager; `y` or `c` inside it copies via the terminal clipboard (OSC 52) |
| `:` | jump to a 1-based step, a percentage (`50%`) or an elapsed time (`1.5s`, `12ms`) |
| `H` | open the trace history; Enter selects a trace |
| `W` / `J` | write an HTML report (with the walkthrough) / a JSON trace; prompts for a path |
| `Ctrl-E` | open the exception chain when this trace is attached to an exception |
| `V` | open the view chooser: all views with a one-line “question this answers” |
| `?` | open/close the scrollable guide (j/k scroll; g/G top/bottom) |
| `S` | settings for the next recording |
| `q` | close the viewer |

### Flow navigation and decluttering

Flow is designed to show messages between objects and tasks, not the internals of every library call:

- **Library stubs are hidden in Flow by default**, even when `library_stubs` was on for the recording. This keeps stub lifelines out of the diagram. Press **u** to show them in Flow (for example, to select a library stub and press `i` to focus its module). Tree, Steps and Profile still always show the stubs.
- **The line above the rows always explains what is shown**: `rows N/M`, the change count, the focused lifeline, and which categories are hidden (`library stubs (u)`, `trivial returns (r)`, `non-change lines (s)`, …). Step numbers therefore make sense even when rows are filtered out.
- **n / N** jump to the next / previous attribute change. When the whole diagram is shown, the jump also selects the lifeline of the object that changed, so the state pane follows the switch. With **f** (only the selected lifeline) active, it stays on that lifeline.
- **C** filters Flow to attribute-change rows only. Combine it with `n`/`N` to walk through changes without the intervening calls.
- Attribute-change events (usually statements) are shown in Flow even when the `s` statement toggle is off; otherwise the `◆` markers would disappear when line recording is on.
- **f** shows only the selected lifeline, **e** expands await chains into per-coroutine lifelines, and **r** shows the trivial rows (returns of `None`, `__init__` returns, await-chain echoes). **h/l** or **[ ]** select a lifeline; **Enter** opens the selected row in Steps.
- A selected row is marked with `▸` as well as a highlight. For a suspended task/coroutine the state pane says what it is waiting on. The `?` guide has a dedicated **Flow at a glance** section explaining lifelines, arrows, turns, markers and defaults.

The **settings panel** (`S`) edits the next recording while you are looking at the last one:

- `c` / `l` / `b` / `m` / `u` / `A` / `n`: C calls, statements, bytecode, memory, library stubs, OS audit, C stacks (perf).
- `p`: recording mode `events → both → sample`.
- `i` focus a library module/package; `w` add a watch expression; `t` add a tracepoint; `o` add a stop condition; `a` add a suppression.
- `j`/`k` and `d` select and delete entries.

### Bytecode generation cost

While event tracing is active, every call to `compile()` that happens inside the trace window is timed (including compiles triggered by ptpython, user code and imports). The Summary has a **Bytecode generation** section with total, count, average and the slowest compilations: duration, source file, mode, source characters, generated bytecode size and any syntax error. The Profile header repeats the total. Compile events are saved in JSON and appear in HTML/Markdown exports.

This is *generation* cost, not execution cost per instruction. The timing lives inside CPython's compiler, so it is deliberately reported separately from the Python function profile. At the REPL ptpython first tries to compile a command as an expression and falls back to statement mode, so a `def` command normally shows the expected failed expression compile plus the successful statement compile. Compile timing is recorded by the event tracer; sample-only mode has no compiler timing.

## OS audit and native syscalls

Two complementary levels:

- **Audit (portable, no external tool):** `tracing.audit = True` installs a filtered `sys.addaudithook` while recording. It captures Python-visible OS-facing actions: files (`open`, `os.*`, `shutil.*`, `tempfile.*`), processes (`subprocess.Popen`, `os.system`, `os.exec*`), network (`socket.*`, `http.client.connect`, `urllib.Request`), plus `ctypes.*`, Windows registry/msvcrt and syslog/webbrowser actions. Set `tracing.audit_patterns = ("open", "socket.*")` to narrow it. This is not raw syscall tracing: it sees the Python operation that led there, not every kernel transition. It works on Windows and WSL.
- **Native syscalls (Linux/WSL):** import real kernel syscalls from `strace`. Each event records name, arguments, return value, duration, thread/tid and timestamp, and is aligned to the Python trace using the trace's wall-clock start. The log is filtered to the trace's own time window.

The **OS** view (`!`) shows both kinds together. Filter with `/`; Enter jumps to the nearest Python step. The right pane shows the full arguments, result, duration and nearest Python step.

### Capturing syscalls

For a script:

```sh
ptlens run script.py --strace --json trace.json --strace-log /tmp/lens.strace
ptlens run script.py --strace --html report.html
```

`--strace` launches the recorded child under strace (using the Linux/WSL `strace` binary), merges its syscalls into the Python trace, then runs the normal reports. `--strace-log` keeps the raw log. On Windows the option reports how to use the equivalent route from WSL.

For an interactive ptpython session, launch it under strace once:

```sh
strace -f -ttt -T -yy -s 300 -o /tmp/lens.strace ptpython
```

Then after an F8 command has been recorded, attach the log to that trace from the prompt:

```python
>>> lens.attach_strace("/tmp/lens.strace")
```

The command tracer's time window is used, so the earlier terminal and startup syscalls are ignored. Press F7, then `!`, to inspect. To merge into an existing exported trace:

```sh
ptlens import-native trace.json /tmp/lens.strace --out merged.json --html report.html
```

The strace reader handles follow mode with pids, absolute timestamps, durations, `-yy` fd paths and interleaved unfinished/resumed calls. It is Linux-only by nature: Windows ETW/WPR/Procmon import is not implemented, and driver dispatch calls cannot be seen from an in-process Python tracer. Audit events remain available on Windows.

## CPython-internal C stacks

Python tracing can only see Python frames and a thin C boundary. For the real native stack through CPython itself, ptpython-lens samples the process with Linux `perf` and imports the call chains:

```python
>>> tracing.c_stacks = True        # or F7, then S then n
>>> tracing.perf_hz = 99           # default sampling frequency
```

From the CLI:

```sh
ptlens run script.py --c-stacks --perf-hz 99 --json trace.json
ptlens profile script.py --c-stacks --html profile.html
```

Live sampling starts a `perf record -p <this pid> -e cpu-clock:u -g -F <hz>` child around each recording, stops it at the end, and filters samples to that trace's monotonic time window. Frames become `CStackSample` records (timestamp, tid, process, native frames); the **C stacks** view (`@`) lists samples with their leaf frame and the right pane shows the full outermost-to-innermost stack, including CPython internals such as `_PyEval_EvalFrameDefault`, `PyEval_EvalCode`, `PyObject_Call*` and C extension frames. The nearest Python step is shown and Enter jumps to it.

This is *sampling*, not per-call instrumentation: at 99 Hz short commands may produce no samples, and the view reflects where the process spent CPU time, not every C call. Increase `--perf-hz` for short workloads at the cost of more overhead. User-space frames come from perf's symbolization; missing local symbols appear as `[unknown]` (installing CPython debug symbols gives more names). Perf's CLOCK_MONOTONIC timestamps line up directly with `time.perf_counter_ns` on the same machine/boot.

For a perf run started outside ptpython, attach its result to the last trace:

```python
>>> lens.attach_cstacks("/tmp/perf.data")     # or a `perf script` text file
```

or merge it into a saved trace:

```sh
ptlens import-cstacks trace.json /tmp/perf.data --out merged.json --html report.html
```

CPython/native C stacks require Linux/WSL `perf` and its `perf_event` permissions. If perf is missing or cannot attach, the trace still records normally and the Summary/CLI reports the C-stack error. There is no live Windows perf backend yet; a `perf script` text file can still be imported on any platform.

## Trace history, save/load, export and diff

Every recorded command is kept in a bounded in-memory history (50 traces by default) and saved as a versioned JSON file. Viewer display labels are kept out of the stored trace because the viewer works on a copy; bookmarks and notes are copied back so they survive in history and in exports.

```python
>>> lens.history                    # newest last
>>> lens.previous_trace()
>>> lens.select(lens.history[-2])
```

From the viewer, **H** opens the history; Enter switches to that trace. Markdown and HTML exports include bookmarked steps and notes as a Walkthrough section.

```sh
ptlens run script.py --lines --html report.html --md report.md
ptlens view saved.json
ptlens export saved.json --html report.html --label "after the fix"
ptlens diff before.json after.json
ptlens history
```

The diff compares function identities (file, line, qualname), call counts and total time, new/removed exceptions, marks, tasks and stop reasons. It is a structural diff, not a textual source diff.

Saved traces do not contain code objects, so bytecode instructions in the source pane are available immediately after recording but not after reloading a trace.

## Watchpoints, tracepoints and stop conditions

These are restricted expressions evaluated in the current frame at every recorded step (except bytecode instructions for most rules). They may use names, attributes, subscripts, literals, boolean/arithmetic/comparison expressions and a whitelist of builtin calls (`len`, `str`, `min`, `max`, `sum`, `any`, `all`, ...); arbitrary calls, lambdas, keyword arguments, dunder attributes and the key function of `sorted`/`min`/`max` are rejected. The whitelist cannot be shadowed by a local variable of the same name. This is not a sandbox: attribute access, subscripts, comparisons and those builtins can still run user-defined methods (`__getattr__`, `__eq__`, `__len__`, `__iter__`, ...), so watch expressions are for inspecting your own code, not hostile objects.

At the prompt:

```python
>>> tracing.add_watch("task.state")
>>> tracing.add_watch("len(queue) == 0")
>>> tracing.tracepoint("Kernel.spawn", "task.tid > 3", action="mark")
>>> tracing.tracepoint("tinyloop.py:42", action="log")
>>> tracing.tracepoint("Kernel.spawn", "task.tid > 3", action="pause")
>>> tracing.stop_when("task.state == 'done'")
>>> tracing.remove_watch("task.state")
>>> tracing.clear_stop_conditions()
```

- **Watchpoints** mark a step when the expression's rendered value changes. The initial value and every transition are shown in Steps and Flow.
- **Tracepoints** mark (`mark`), annotate (`log`), end the recording (`stop`) or enter `pdb` at the frame (`pause`) at a function entry (qualified-name pattern, wildcards allowed) or at a line (`file.py:42` or `<repl-3>:5`). A condition makes them conditional. The pause action only enters `pdb` when a real terminal is attached; without a TTY it does nothing. `pause_handler` can be replaced on a `Tracer` for a custom front end.
- **Stop conditions** end the recording at the first step where the expression is true. The traced program keeps running; only recording stops. The Summary reports the reason.

The recorder deliberately never lets a malformed condition break the traced program; runtime expression errors (usually a watch such as `task.state` evaluated in a frame with no `task`) are counted in `trace.rule_errors`, not as tracer failures. A watch expression in two different functions tracks the two variables separately.

The settings panel can add the same watchpoints, focus entries, tracepoints, stop conditions and suppressions interactively.

## Suppressing and focusing calls

Suppression works as before. Press `x` on a row in Tree, Steps, Flow or Profile, or use settings `a`, to hide that function and everything it calls. Suppressed code still runs. In the settings panel `d` removes entries. Patterns are function qualified names with `*` wildcards (`Kernel.handle`, `TinyLoop.event`, `*.event`, `Kernel.*`) or statement locations (`tinyloop.py:42`, `<repl-3>:5`).

**Focus** is the opposite: by default standard-library and site-packages code is opaque (its time is charged to your caller). Add modules/packages that should be recorded as well:

```python
>>> tracing.focus_on("asyncio")
>>> tracing.focus_on("json")
>>> tracing.unfocus("asyncio")
```

or use `i` in the settings panel. Focus patterns can also be filename globs. Focused library code is recorded normally, while unfocused libraries remain opaque. The config argument `_install_tracing(..., focus=("asyncio",))` sets starting focus patterns; `include_libraries=True` records every library.

To find a library call you want to inspect, enable **library stubs** (`tracing.library_stubs = True`, settings `u`, or `_install_tracing(..., library_stubs=True)`). The next recording then contains a call/return outline for library code without its lines or locals. Select a stub in Tree, Steps, Profile or Source and press `i`: the viewer adds that module/package to `focus`, and the next recording traces it fully. In Flow, press **u** first to reveal the library-stub rows. This is the “step into this call” workflow.

## Sampling, memory, threads and asyncio causality

### Low-overhead sampling

The event recorder is a microscope: about 5–10 microseconds per recorded event and a cap of 50,000 events. For long runs choose another mode:

```python
>>> tracing.mode = "sample"     # only sample stacks, no event tracing
>>> tracing.mode = "both"       # event trace plus stack samples
>>> tracing.sample_interval_ms = 5.0
```

`sample` has much lower overhead and is intended for long runs or quick profiling. A background thread samples the Python stacks every interval (Windows timer resolution and the GIL can make the effective interval larger). Short commands may capture no samples; use `events`/`both` for those. Sampling records only the thread that started the recording.

- The **Flame** view (`0`) draws an inclusive sampled flame tree, with siblings ordered by sample count.
- The Summary shows sampled functions after a sample-only run.
- `ptlens profile script.py --speedscope out.json` writes speedscope format for speedscope.app; `tracing` sessions can export it too.

### Memory

```python
>>> tracing.memory = True
>>> tracing.c_calls = True
```

With memory recording on, the recorder takes a `tracemalloc` snapshot before and after the command. The **Memory** view (`9`) shows net bytes and block count per source line, plus peak and approximate net change while each task (or the main thread) held control. It is net growth, not allocation volume, and the per-task figures are sampled at outermost suspensions. Memory is captured by the event tracer; in `sample`-only mode there is no Memory view data, so use `events` or `both`.

### Threads

The event recorder now records all threads that run while the recorder is active, not just the command thread. Each Node and Event has a thread label, the Timeline (`6`) shows a thread column when more than one thread appears, and viewer overlays show both task and thread. When C calls are recorded (and for library stubs/focused libraries), the Timeline also identifies **observed blocking calls**: a long `lock.acquire`, `Queue.get`, `Thread.join`, `sleep` or similar interval that spans events on another thread is shown as “this thread was blocked while that thread ran”. This is timestamp-based observation, not lock instrumentation; it cannot attribute every wake-up or every library-internal wait.

### Asyncio wait-for graph and critical chain

Task snapshots already record what each task is waiting on. When an asyncio task is directly awaiting another Task, the recorder follows the task's internal future waiter to record the awaited task's name. The viewer uses that to draw **A → B** wait-for edges, the longest observed wait chain, and the tasks that overlapped a lane's lifetime in the Timeline details. Indirect waits (`gather`, `wait_for`, futures) are usually shown as futures, and the chain is a chain of waiting, not a claim about CPU scheduling. The Summary and Timeline list the edges.

### Library names and object identity

Tasks are named after their coroutine and the object holding it (`main · Task(tid=1)`), or their asyncio task name (`fetch · fetch-1`). An object whose class has one instance is shown by its type; several are told apart by an identifying attribute. The heuristic that pairs a task's coroutine with a holding object still matches attribute values in order of appearance, so two tasks running the same coroutine function can be paired with the wrong holder. The wait-for graph uses the real Task objects where asyncio exposes them.

## Programmatic API

Inside ptpython the config exposes `tracing` and `lens`. The same classes work from ordinary Python:

```python
from ptpython_config import TraceSession
from ptpython_config.trace_recorder import TraceSettings

settings = TraceSettings(lines=True, memory=True, watchpoints=["task.state"])
session = TraceSession(settings, history=20, autosave=False)

with settings.record("solve") as rec:      # context blocks get line events
    value = solve(data)

result, trace = session.run(worker, 3)     # record one callable
namespace, trace = session.run_script("script.py")
namespace, trace = session.run_module("package.module", argv=["--flag"])
result, trace = session.run_entrypoint("package.module:main", argv=[])

from ptpython_config import launch_shell, collect_snapshot
launch_shell("module", "package.module", trace=True)   # interactive shell
snapshot = collect_snapshot()                          # live F5 data, same collector
```

`TraceSettings.record(label)` is a shortcut for `session.record(label)` on the attached session. It is a context manager; the handle has a `.trace` attribute after the block exits. Context blocks force line events so statements in the already-running frame are visible; this does not change the `lines` setting for future runs.

Other useful settings: `.c_calls`, `.lines`, `.bytecode`, `.memory`, `.audit`, `.audit_patterns`, `.c_stacks`, `.perf_hz`, `.mode` (`"events"`, `"sample"`, `"both"`), `.max_events`, `.focus`, `.watchpoints`, `.tracepoints`, `.stop_conditions`, `.suppress`, `.include_libraries`, `.library_stubs`, plus `.add`, `.add_watch`, `.tracepoint`, `.focus_on`, `.stop_when` and their removal methods. A recorded `Trace` carries `.compile_events`, `.os_events`, `.c_stacks`, `.c_stack_error` and `.wall_start_ns`; `session.attach_strace(path)` merges a strace log into `.last`, and `session.attach_cstacks(path)` merges perf.data or `perf script` text.

The session exposes `.mode` (`off`/`next`/`on`), `.cycle_arm()`, `.start()`, `.stop()`, `.history`, `.last`, `.last_exception`, `.previous_trace()`, `.next_trace()`, `.select()`, `.store`, `.record()`, `.run()`, `.run_script()`, `.run_module()` and `.run_entrypoint()`. `session.close()` releases the recorder. Use `ptlens shell` or `trace_shell.launch_shell()` when the target should keep its globals at an interactive prompt.

The `ptlens` command can record scripts, modules and entry points with the same options:

```sh
ptlens run examples/tinykernel.py --lines --watch task.state --focus asyncio
ptlens run -m mypackage.cli --c-stacks --json trace.json
ptlens run --call mypackage.cli:main -- --help
ptlens profile long_job.py --speedscope profile.json --html profile.html
ptlens shell -m mypackage.cli --trace
ptlens view trace.json
ptlens export trace.json --html report.html
ptlens diff before.json after.json
```

## pytest plugin

With the package installed, enable tracing for a test run:

```sh
pytest --ptlens-dir=traces
```

By default only failing tests are written as `traces/<test-name>.json`; the report gains a `ptlens` section with the path. Options:

- `--ptlens-all` save passing tests too.
- `--ptlens-lines` record statements.
- `--ptlens-sample` use sampling mode instead of event tracing.

The hook records `pytest_runtest_call` with a two-trace history and no autosave; it does not alter pass/fail results. On Python 3.10/3.11 the option warns and tracing is disabled, so the test run itself is unaffected.

## Limits

- Only code outside the standard library and site-packages is recorded by default. Focus a module/package or pass `include_libraries=True` to change that. Unknown library calls still appear only as time spent in them (or as C calls when `c_calls` is on).
- All threads are recorded for event tracing; sampling records the thread that started the recording. Cross-thread blocking is inferred from timestamps when C calls or library stubs are available; lock/queue ownership and wake-up edges are not instrumented.
- Recording slows the traced code down, about 5–10 microseconds per recorded event. Tight loops in your own code run hundreds of times slower. Compare times within a trace, not with untraced runs.
- A trace stops after 50,000 events (configurable) and is marked as truncated. Bytecode recording reaches that quickly.
- An object's attributes are compared at each step while it is `self` or a local variable of traced code on the stack. A value overwritten twice between two steps shows only its last value.
- Normal values are shown with `reprlib` (short); a larger representation is kept for the value pager (`v`), capped at 20,000 characters. `repr()` runs your `__repr__` methods; recording pauses while it does. Saved traces store only the recorded strings, not live objects.
- For C calls, Python reports only the receiver or the first argument, so `deque.append on deque([...])` shows the deque, not the appended item.
- Top-level `await` needs `ptpython --asyncio`; in plain mode use `asyncio.run(...)`.
- Stop conditions stop recording, not the traced program. A tracepoint with action `pause` calls the configured pause handler (`pdb` by default in a TTY); it is synchronous and blocks the traced program while `pdb` is at the prompt.
- Wait-for edges are direct asyncio Task waits visible through the task's future waiter; `gather`, `wait_for`, shields and arbitrary futures may appear as opaque futures. The critical chain is a sampled wait chain, not a scheduler analysis.
- Sampling mode can miss short commands, and its effective interval on Windows is limited by timer resolution and GIL scheduling. Memory recording is performed by the event tracer, not in sample-only mode.
- Saved traces do not preserve code objects, so bytecode details are unavailable after reload.
- `--call module:function` invokes a synchronous, zero-argument entry point (the usual console-script shape); arguments are read from `sys.argv`. Async entry points and functions requiring positional arguments are not wrapped automatically.
- `ptlens shell` loads the target before the prompt. It is not an attach mode for an already running process; use the programmatic API or the external strace/perf import paths for that.
- Audit events are Python-visible actions, not raw syscalls. The audit hook is permanent once installed (it only forwards while an audit-enabled trace is active), because `sys.addaudithook` cannot be removed.
- Native syscall import currently supports Linux/WSL `strace` logs only. Windows ETW/WPR/Procmon import and driver/kernel-function tracing are not implemented. WSL attaching to an already running ptpython may be restricted by `ptrace_scope`; launching under strace (`ptlens run --strace` or `strace ... ptpython`) is the reliable route.
- CPython-internal C stacks are sampled through Linux/WSL `perf` (`cpu-clock:u`, user-space call chains), not instrumented per call. Windows has no live perf backend yet. Kernel stacks and driver/IRP internals are separate from these user-space perf samples; kernel call chains may need privilege and are not imported by the default `perf record` command.
- Bytecode-generation timing covers `compile()` calls while the event tracer is active. It is not available in sample-only mode, and timing includes the wrapper's own small overhead.

## Example

`examples/tinykernel.py` is a small kernel built from `types.coroutine` traps, a ready deque, a sleep heap and spawn/join.

```python
>>> import sys; sys.path.insert(0, "examples")
>>> from tinykernel import Kernel, main
>>> tracing.add_watch("task.state")      # optional
# press F8 (record next command)
>>> Kernel().run(main())
[trace] 24 calls in 4.50 ms. Press F7 to explore.
30
# press F7, then 4 for Flow, 5 for Objects, or 8 for the source heat map
```

For sampling on a longer job:

```sh
ptlens profile long_job.py --speedscope profile.json
```

## Tests

```sh
python -m pytest
```

The suite loads the config and its modules without installing ptpython-lens, types Helix keys, records the example kernel and asyncio code at every level, checks suppression/focus/watches/stop conditions/threads/memory/sampling, round-trips and diffs traces, renders every view, tests the exception-to-trace link, tests the F5 live collector/floating window, and runs a nested pytest against the plugin. It needs Python 3.12+ for the tracing tests.

## Layout

```
ptpython_config/
  config.py             ptpython settings, Helix, F4/F5/F8/F7/F9 keys, <repl-N> source
  trace_recorder.py     recorder (sys.monitoring), TraceSettings, watches/points/stop
  trace_session.py      history, APIs, F8 arm modes, sampling orchestration
  trace_sampling.py     low-overhead stack sampler, flame data, speedscope
  trace_store.py        JSON codec, history store, HTML/Markdown export, diff
  trace_native.py       strace log parser and syscall-to-trace alignment
  trace_cstacks.py      perf C-stack sampler, perf script parser and alignment
  trace_shell.py        interactive ptpython shell preloaded with a target
  trace_live.py         F5 floating live stack/heap/socket/coroutine window
  trace_viewer.py       F7 viewer, all ten views and overlays
  trace_source.py       shared Pygments highlighting
  exception_viewer.py   F9 explorer and trace cross-link
  pretty.py             shared wording and glossary
  trace_cli.py          ptlens command
  pytest_plugin.py      pytest integration
  __init__.py           package/API surface
examples/tinykernel.py
install.sh
install.ps1
tests/
```
