# ptpython-lens

A [ptpython](https://github.com/prompt-toolkit/ptpython) configuration that turns the REPL into a graphical debugger: trace Python and coroutine execution, inspect a whole program, and watch live process state without leaving the terminal.

## Features

- **Helix editing mode** alongside ptpython's Vi and Emacs modes.
- **F5 floating live window** — stacks, heap types, sockets, coroutines and open files.
- **F7 trace viewer** — summary, tree, steps, flow, objects, timeline, profile, source heat map, memory, flame, OS audit/syscalls and native C stacks.
- **F10 notepad and sketchpad** — persistent multiline notes plus an ASCII drawing canvas with pen, line, box, arrow and text tools.
- **Replay** — play the recorded Steps/Flow sequence with Flow growing historically up to the current event.
- **Flow map** — switch Flow to a left-to-right architecture-style map of components and aggregated interactions.
- **F8 recording modes** — off / next command / every command, with event and low-overhead sampling modes.
- **F9 exception explorer** with cross-links to the recorded trace.
- **Focused debugging** — watchpoints, tracepoints, stop conditions, library focus, suppression and library stubs.
- **History, JSON, HTML/Markdown export and structural diffs.**
- **One recorder everywhere** — REPL, `ptlens` CLI, `ptlens shell` and pytest plugin.
- **Native visibility** — Python audit events, Linux/WSL `strace` syscalls, `perf` C stacks and `compile()` timing.

The [Architecture](ARCHITECTURE.md) document explains the layers and data flow.

## Requirements

- Python 3.10+; event tracing needs **Python 3.12+** (`sys.monitoring`). F5, Helix and F9 work on older Pythons.
- ptpython 3.x and prompt_toolkit 3.x (tested with 3.0.32 and 3.0.53).
- Linux, macOS, WSL or Windows.
- Optional: Pygments for highlighting; `strace` for native syscalls; `perf` for C stacks on Linux/WSL.

## Install

Configuration only:

```sh
git clone https://github.com/deus-shrepos/ptpython-lens.git
cd ptpython-lens
./install.sh                 # symlink into ~/.config/ptpython
./install.sh --copy          # copy instead
```

Windows:

```powershell
.\install.ps1                # copy into %LOCALAPPDATA%\prompt_toolkit\ptpython
.\install.ps1 -Dest C:\path\to\ptpython-config
.\install.ps1 -Link          # symbolic links (Developer Mode or elevated)
```

For the `ptlens` command and pytest plugin:

```sh
python -m pip install -e .
```

Config-only installs copy the files ptpython loads; the package install also creates console entry points and registers the plugin. Trace history is saved under `~/.local/share/ptpython-lens/traces` (Linux/macOS) or `%LOCALAPPDATA%\ptpython-lens\traces` (Windows). Set `PTPYTHON_LENS_HISTORY_DIR` to change it, or `0` for in-memory history.

## Keys at a glance

| Key | Action |
| --- | --- |
| `F4` | Cycle Emacs / Vi / Helix |
| `F5` | Toggle the floating live runtime window |
| `F10` | Open the notepad / sketchpad |
| `F7` | Open the last trace |
| `F8` | Cycle recording: off → next command → every command |
| `F9` | Open the last exception |
| `F2` | ptpython options sidebar |
| `P` | In Steps/Flow: start/stop replay; `Space` pauses/resumes, `+`/`-` change speed |
| `M` | In Flow: toggle the component architecture map |
| `?` | Viewer guide (scrollable; explains every view and key) |
| `V` | Viewer view chooser |
| `S` | Viewer settings for the next recording |
| `H` | Trace history |
| `q` | Close the current window/viewer |

Inside the trace viewer, `j`/`k`, `/`, `x`, `B`, `a`, `v`, `:`, `W`/`J`, `Ctrl-E` and the number/`!`/`@` view keys are available. The built-in `?` guide is the authoritative key reference.

## Live window (F5)

F5 opens a focusable, floating window inside the prompt. It samples the process about once per second and provides five tabs:

- **Stack** — every Python thread, including the prompt's asyncio worker, with full frame chains. `*` marks frames from your code; unmarked frames are library/bootstrap. `library-only` and `idle at prompt` are labelled.
- **Heap** — GC-tracked object count, allocated blocks, `tracemalloc` when active, and all GC-tracked types sorted by count.
- **Sockets** — open Python sockets, with the prompt's internal self-pipe sockets filtered out.
- **Coroutines** — pending asyncio tasks and standalone coroutines.
- **Files** — open user files (ptpython/prompt_toolkit internals filtered out).

`1`–`5` switch tabs, `Tab`/`Shift-Tab` cycle, `j`/`k` scroll, `PgUp`/`PgDn` page, `g`/`G` jump, `r` refreshes, `Space` pauses sampling, and `q`/`Esc`/`F5` closes.

The title shows the sample time, update/pause state and close hint. Closing stops sampling. The main-thread UI cannot repaint while a blocking command is executing; background threads/coroutines still appear as soon as the prompt returns.

## Notepad and sketchpad (F10)

F10 opens a persistent full-screen pad with two tabs:

- **Notes** — an ordinary multiline text editor. `F5` or `Ctrl-S` saves; `F10` saves and closes.
- **Sketch** — a keyboard and mouse ASCII canvas. The pen is the starting tool; arrow keys draw with it. Press `v` to move without drawing; tools are `p` pen, `l` line, `r` box, `a` arrow, `t` text, `e` erase and `v` select. `Space` sets and draws line/box/arrow points; `u`/`y` undo/redo; `[`/`]` cycle the pen brush; `Ctrl-L` clears the sketch. **Left-drag draws with the current tool** (pen, erase, line, box or arrow); click the Notes/Sketch tabs to switch views. `F1` shows the full key guide, `F2` switches tabs, and `Esc` cancels a shape or tool.

The canvas is 120×30 cells and follows the cursor when the terminal is smaller. Notes and the canvas are saved together under `%LOCALAPPDATA%\ptpython-lens\pad.json` on Windows or `~/.local/share/ptpython-lens/pad.json` on Linux/WSL. Set `PTPYTHON_LENS_PAD_PATH` to use another file.

## Recording and the trace viewer

F8 cycles `off → record next command → record every command → off`. A "next" recording disarms after the command. The status bar shows the recording mode and level. F7 opens the latest trace; F9 opens the last exception, with `t` jumping to an attached trace.

Set the next recording in the settings panel (`S`) or through the `tracing` object:

```python
tracing.mode = "events"       # "events", "sample" or "both"
tracing.memory = True
tracing.c_calls = True
```

Sampling mode uses a background stack sampler for long runs and feeds the Flame view; event mode gives line, object, flow and async detail. Both modes can be combined. Event traces are capped at 50,000 events by default.

Views: `1` Summary, `2` Tree, `3` Steps, `4` Flow, `5` Objects, `6` Timeline, `7` Profile, `8` Source, `9` Memory, `0` Flame, `!` OS, `@` C stacks. Use `?` for the full guide and `V` for a plain-language view chooser; the header/footer become compact on narrow terminals.

In **Steps** or **Flow**, `P` replays from the selected row (and `Space` starts replay too). `Space` pauses/resumes, `+`/`-` change speed, and `P` exits. While replaying, **Flow shows only the history up to the current replay position**, so rows and lifelines appear as the recorded events happen; exiting restores the full Flow. Playback follows recorded timing with a small minimum per step so millisecond traces remain watchable. At the end, `Space` restarts. Replay works on the current trace and on traces loaded from history (`H`).

Press **`M`** in Flow for a left-to-right architecture map: each component is an icon box and arrows connect linked components. Labels count calls, resumes, yields, returns, unwinds and raises in each direction (`→` parent to child, `←` child to parent) using short codes (`c` call, `r` resume, `y` yield, `t` return, `u` unwind, `e` raise); both legends are shown at the top. Object boxes add a state line: `state`/`status` when present, otherwise the most recently changed attribute. Outside replay it shows the final state; during replay it follows the replay position. Cycles show their extra interactions under **Cross-links**. The map uses the visible Flow rows, so search filters, suppression, focus and replay all apply. `M` returns to the sequence; `j`/`k` scroll, `h`/`l` pan horizontally.

## Focused debugging

```python
tracing.add_watch("task.state")                    # mark when the value changes
tracing.tracepoint("Kernel.spawn", "task.tid > 3", action="mark")
tracing.stop_when("task.state == 'done'")          # stop recording (not the program)
tracing.focus_on("asyncio")                        # trace library code normally
tracing.add("Kernel.handle")                       # hide a call tree
```

Watch/trace/stop expressions are restricted (no arbitrary calls, lambdas, keyword arguments or dunder access) and evaluation errors are counted in `trace.rule_errors` rather than breaking the program. Suppress a selected function with `x` in Tree/Steps/Flow/Profile; it is hidden in those views and skipped when recording, and Flow also drops lifelines left empty. Library stubs (`u` in settings, or `tracing.library_stubs = True`) show library call boundaries so you can select one and press `i` to focus its module on the next run.

## Running programs and shells

```sh
ptlens run script.py --lines --html report.html
ptlens run -m package.module --json trace.json
ptlens run --call package.module:main -- arg1 arg2
ptlens profile long_job.py --speedscope profile.json
ptlens shell script.py
ptlens shell -m package.module --trace
```

`run` records a script, module or zero-argument synchronous entry point in the current process. `profile` uses the sampling mode. `shell` loads the target into the enhanced ptpython prompt with its globals; `--trace` records the initial run. Target arguments follow the target (use `--` before arguments that look like ptlens options). Scripts/modules/entry points use the same history, viewer and export pipeline as prompt commands.

## Native visibility and sampling

- **Audit** (`tracing.audit = True`): portable Python audit events for file, process, network and related actions. This is Python-visible activity, not raw syscalls.
- **Syscalls** (Linux/WSL): `ptlens run --strace` launches under `strace`; `lens.attach_strace(path)` attaches an existing log; `ptlens import-native` merges one into a saved trace.
- **C stacks** (Linux/WSL): `tracing.c_stacks = True` or `--c-stacks` samples with `perf`, including CPython internals; `lens.attach_cstacks(path)` and `ptlens import-cstacks` attach external perf data.
- **Sampling**: `tracing.mode = "sample"` (or `--mode sample`) for long runs; `tracing.sample_interval_ms` controls the interval. `--speedscope` writes a speedscope profile.
- **Bytecode generation**: while event tracing is active, `compile()` is timed and reported in Summary/Profile and exports. This is compiler time, not execution time.

## Programmatic API

```python
from ptpython_config import TraceSession, collect_snapshot, launch_shell
from ptpython_config.trace_recorder import TraceSettings

settings = TraceSettings(lines=True, memory=True, watchpoints=["task.state"])
session = TraceSession(settings, history=20, autosave=False)

with settings.record("solve"):
    value = solve(data)

result, trace = session.run(worker, 3)
namespace, trace = session.run_script("script.py")
namespace, trace = session.run_module("package.module", argv=["--flag"])
result, trace = session.run_entrypoint("package.module:main", argv=[])
launch_shell("module", "package.module", trace=True)
snapshot = collect_snapshot()
```

From the prompt, `lens` is the session, `tracing` the shared recording settings, and `_trace` the latest trace. Also useful: `session.attach_strace()`, `session.attach_cstacks()`, `session.previous_trace()`, `session.select()`, and the CLI commands `view`, `export`, `diff` and `history`.

## Architecture

ptpython-lens is a headless recorder/storage core with a thin ptpython adapter and separate prompt_toolkit presentations:

```text
prompt command ─┐
script/module ──┼─▶ TraceSession ──▶ Tracer (sys.monitoring) ──▶ Trace
pytest case ────┘         │              ├─ sampler / perf / strace ◀── external
                           │              └─ TraceStore (JSON, history, exports)
                           ▼
                     TraceViewer / ExceptionViewer

ptpython prompt ── F5 ──▶ LiveInspector ──▶ collect_snapshot() ──▶ floating tabs
```

- `config.py` is the composition root: it wires ptpython keys, Helix, status bar, source registration and the `tracing`/`lens` objects to the rest.
- `trace_recorder.py` defines `TraceSettings`, `Tracer` and the serializable `Trace` model. `trace_session.py` owns arming, start/stop, history, run APIs and native attachments.
- `trace_store.py` handles JSON, history, HTML/Markdown and diffs. `trace_viewer.py` and `exception_viewer.py` are independent prompt_toolkit applications driven by the trace model. The live F5 window is separate and reads the current process directly.
- The CLI, shell and pytest plugin use the same session/recorder API; recording stays independent of ptpython.

[ARCHITECTURE.md](ARCHITECTURE.md) has the layer table, data model, recording pipeline, dependency rules and extension points.

## Limits

- User code is recorded by default; standard library and site-packages are opaque unless focused or captured as stubs. All threads are recorded for event tracing; sampling records only the starting thread.
- Event tracing costs roughly 5–10 µs per recorded event and stops at the event cap (default 50,000). Tight loops can be hundreds of times slower; compare times within a trace, not against untraced runs.
- Sampling can miss short commands and is limited by timer resolution/GIL scheduling. Memory views need event tracing.
- The F5 window cannot repaint while the main thread is busy in a blocking command; it catches background work and refreshes when control returns.
- Audit events are not raw syscalls; native syscall import is Linux/WSL `strace` only; live C stacks use Linux/WSL `perf` (no live Windows perf backend). Windows ETW/WPR import is not implemented.
- `ptlens shell` loads a target before the prompt; it is not an attach mode. `ptlens run --call` invokes a synchronous zero-argument entry point.
- Saved traces do not preserve code objects, so bytecode details require the original recording. Values are shown with `reprlib`; rendering values can run user `__repr__` methods.
- Stop conditions stop recording, not the program. Tracepoint `pause` enters `pdb` only in an attached terminal.

## Tests

```sh
python -m pytest
```

The suite exercises Helix keys, every recording level, filters/rules, memory/sampling/threads, the views, exports/diffs, the exception-to-trace link, the F5 live window and the pytest plugin. It needs Python 3.12+ for tracing tests. Module-level details live in [ARCHITECTURE.md](ARCHITECTURE.md).
