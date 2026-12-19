# Architecture

ptpython-lens keeps a **headless instrumentation core** separate from the
**prompt_toolkit presentation layer** and from the **ptpython adapter** in
`config.py`. That separation is why the same recorder can power F7/F8 in the
REPL, the `ptlens` command, `ptlens shell`, and the pytest plugin.

## At a glance

```text
 source of work                 orchestration                         result
 ──────────────                 ─────────────                         ──────
 prompt command ─┐
 script/module ──┼─▶ TraceSession ──▶ Tracer ──────────────┐
 pytest case ────┘        │        ├─ sampler ─────────────┤
                          │        ├─ perf C stacks ───────┤
                          │        └─ external strace/perf ┘
                          │
                          ▼
                        Trace ─────────────▶ TraceStore (JSON / history / export / diff)
                          │
                          └────────────▶ TraceViewer, ExceptionViewer
                                           (prompt_toolkit applications)

 ptpython process ── F5 ──▶ LiveInspector ──▶ collect_snapshot()
                                       └────▶ floating Stack / Heap / Sockets /
                                              Coroutines / Files tabs

 ptpython prompt ── F10 ──▶ Scratchpad ──▶ Notes TextArea
                                      └────▶ 120×30 ASCII sketch canvas
```

The live window is deliberately outside the trace pipeline: it measures the
current process directly. The trace pipeline is deliberately usable without
prompt_toolkit: `ptlens`, tests and the pytest plugin drive it headless.

## Layers and responsibilities

| Layer | Files | Responsibility |
| --- | --- | --- |
| Adapter | `config.py` | The composition root. Ptpython calls `configure(repl)`. It installs Helix/F4, key bindings, `<repl-N>` source support, the status bar, F5/F7/F8/F9, and exposes `tracing` and `lens` in the REPL namespace. |
| Session | `trace_session.py` | Owns the current `TraceSettings`, an arm mode (`off`/`next`/`on`), one active recorder, optional samplers, history and persistence. Provides `record()`, `run()`, `run_script()`, `run_module()`, `run_entrypoint()`, native attachment and history navigation. |
| Recorder | `trace_recorder.py` | `Tracer`: CPython `sys.monitoring` events, call/line/bytecode/C-call capture, library filtering, watches/tracepoints/stop conditions, memory snapshots, audit events and `compile()` timing. Defines `TraceSettings` and the trace data model. |
| Sampling | `trace_sampling.py` | Low-overhead stack sampler, flame tree and speedscope export. |
| Native bridges | `trace_cstacks.py`, `trace_native.py` | `perf` sampling/parsing and `strace` TTY parsing, plus time-window alignment with the Python trace. |
| Persistence | `trace_store.py` | Versioned JSON codec, bounded history store, HTML/Markdown export and structural trace diff. |
| Trace UI | `trace_viewer.py`, `exception_viewer.py` | Prompt_toolkit applications for the recorded trace and the exception chain. They read the trace model; the viewer works on a deep copy so labels and bookmarks do not contaminate history. |
| Live UI | `trace_live.py` | `collect_snapshot()` and `LiveInspector`. The latter inserts a focusable floating window into ptpython's existing prompt application. |
| Scratchpad UI | `scratchpad.py` | Standalone persistent notepad and ASCII sketchpad launched by F10; independent of the trace pipeline. |
| Interfaces | `trace_cli.py`, `trace_shell.py`, `pytest_plugin.py`, `__init__.py` | Argument parser and subcommands, target loading into ptpython, pytest hook, and public imports. |
| Helpers | `trace_source.py`, `pretty.py` | Syntax colouring and shared human-readable wording. |

## Recording a command

1. **The adapter replaces the eval path.** `_install_tracing()` wraps
   `repl.eval` and `repl.eval_async`. Commands are compiled as `<repl-N>` and
   their source is registered with `linecache`, so all later viewers and
   tracebacks can show the original text.
2. **F8 arms the session.** `session.cycle_arm()` changes
   `off -> next -> on -> off`. The status bar reads that state.
3. **`TraceSession.start()` starts the selected inputs.** For event mode it
   starts `Tracer`; sample mode starts `SamplingProfiler`; both do both. If
   `c_stacks` is enabled, it starts a `perf` attachment too. External
   `strace`/perf logs can be attached later.
4. **`Tracer` writes a `Trace`.** It records nodes, events, participants,
   attribute changes, task/memory metadata, compile and OS events, and the
   trace's time window. Library code is opaque unless focused or captured as
   stubs; suppressions remove whole call trees.
5. **`TraceSession.stop()` finalizes.** Samplers are stopped, their profiles
   and in-window C-stack samples are attached, the exception (if any) is kept
   with the trace, and `TraceStore.add()` writes history/JSON. A one-shot F8
   arm disarms itself here, but only when the REPL consumed it.
6. **F7/F9 are independent viewers.** They are separate prompt_toolkit
   applications launched inside `in_terminal()`. A small loop in `config.py`
   follows return values between the trace viewer and exception viewer.

`ptlens run`, `run_module`, `run_entrypoint` and `ptlens shell` enter the same
session API; they only differ in how the target is loaded. `ptlens profile`
uses the same session in sample mode. The pytest plugin creates a short-history
session around each test and saves failing traces.

## The trace data model

`trace_recorder.py` is the source of truth for the serializable model:

- `TraceSettings` — what to record for the next command: C calls, lines,
  bytecode, memory, audit, C stacks, mode, event cap, focus/suppression,
  watches, tracepoints, stop conditions.
- `Trace` — one recording: source, nodes, events, roots, timestamps, levels,
  truncation/errors, sampling profile, compile events, OS events, C stacks.
- `Node` / `Event` / `Participant` / `Change` / `TaskState` — call tree,
  ordered chronological events, object/task identity, attribute transitions.
- `MemoryReport`, `CompileEvent`, `OsEvent`, `CStackProfile` — optional
  side-channel data.

`trace_store.py` serializes this model, with the exception of live objects and
code objects. Saved traces therefore keep structural/statistical information
but cannot reconstruct bytecode details.

## The viewer model

`TraceViewer` receives a `Trace`, a shared settings object and an optional
history. It deep-copies the trace first, then derives views from the model:

- tree/profile views aggregate nodes;
- steps/flow/source views consume the event stream;
- objects/timeline views use recorded holders and task state;
- OS and C-stack views merge the side-channel records;
- memory/flame views use the memory report and sampling profile.

Replay is a viewer-only state: it advances through the current Steps/Flow row
sequence and supplies an event cutoff to `build_flow`, so Flow has only the
history that has happened at that position. No new trace data is recorded.
The Flow map is another viewer-only projection: `build_flow_map` aggregates
the visible Flow rows into components and interaction counts, then
`render_flow_map` lays them out left to right as icon boxes and arrows
(maximum spanning tree plus cross-links). Object state lines come from
`ObjectStates.state_at` at the trace end, or at the replay cutoff.

`ExceptionViewer` is separate but links to the trace when one was attached to
the exception. `_debug_loop()` in the adapter handles the cross-navigation.
The `?` guide and `V` view chooser are presentation-layer features that explain
this model without adding recording logic.

## The live window

F5 is handled by `LiveInspector` in `trace_live.py`:

- `collect_snapshot()` scans the current process: every Python thread's frames,
  GC type counts, sockets, asyncio tasks/standalone coroutines and open files.
- The inspector inserts a focusable `Float` into the prompt application's
  existing `FloatContainer`. The window is part of the REPL application, not a
  second process or a separate viewer app.
- A daemon thread re-samples while the window is visible and invalidates the
  application. `Space` pauses, `r` refreshes manually, and `1`–`5` switch tabs.
- The event loop's self-pipe sockets are filtered. The Stack tab shows every
  thread, including library-only ones; `*` marks frames from user code. The
  compact `snapshot.threads` summary used by the programmatic API still hides
  library-only workers.

Because the prompt application is not running while the main thread executes a
blocking command, the live window cannot repaint during that interval. It
shows background threads/tasks while the prompt is idle and renders the next
sample when control returns. This is a UI constraint of in-process REPL
instrumentation, not a missing data source.

## Dependency rules

- `trace_recorder.py` and `trace_store.py` have no prompt_toolkit UI
  dependency; keep them that way so CLI, pytest and headless runs stay usable.
- `TraceSession` owns orchestration and history; viewers should not start
  recorders.
- `TraceViewer` and `ExceptionViewer` return navigation values to the adapter
  instead of importing/launching each other directly.
- REPL-specific integration is concentrated in `config.py` (key bindings,
  compile wrapper, status bar), with `trace_live.py` adding the floating
  layout window and `trace_shell.py` embedding a preloaded ptpython.
- `tracing` is a shared `TraceSettings`; `lens` is the live `TraceSession`.
  Viewers may edit settings for the *next* recording, but should not mutate the
  trace they are displaying.

## Where to extend

- **New recorder data:** add a setting, collect it in `Tracer`, add a field to
  `Trace`, serialize it in `trace_store.py`, then expose it in a viewer.
- **New trace view:** derive it from `Trace` inside `TraceViewer`, add a key and
  a row to the view chooser/guide, and document the one-line question it answers.
- **New live data:** add a collector field in `trace_live.py`, render it as a tab
  or a line, and keep the sampling safe for background threads.
- **New command:** add a subcommand in `trace_cli.py` and have it call the
  `TraceSession` API rather than reaching into `Tracer`.
- **New REPL integration:** add an installer in `config.py` and keep recording
  logic out of the adapter.
