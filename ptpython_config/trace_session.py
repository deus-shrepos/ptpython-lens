"""The session behind F8/F7 and the programmatic ``tracing.record()`` API.

One object owns the event tracer, the optional sampling profiler and a bounded
trace history.  The REPL wrappers and scripts/tests both go through it, so a
trace is recorded and stored exactly the same way in every environment.
Scripts, modules and console entry points can be recorded from code or from
``ptlens run``; ``ptlens shell`` loads one into an interactive ptpython.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import runpy
import sys
import threading
import time
from contextlib import contextmanager

__all__ = ["TraceSession", "Recording", "ArmMode"]


# Load siblings through their private names, matching config.py and tests.
def _ensure(name: str):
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


class Recording:
    """Context manager returned by ``TraceSession.record`` / ``tracing.record``."""

    def __init__(self, session: "TraceSession", label: str | None = None) -> None:
        self.session = session
        self.label = label
        self.trace = None
        self._entered = False

    def __enter__(self) -> "Recording":
        if self._entered:
            raise RuntimeError("this recording is already active")
        self._entered = True
        # A context block lives in a frame that is already running before
        # monitoring starts, so ask for LINE events to see its statements.
        self.session.start(self.label or "recorded block", force_lines=True)
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.trace = self.session.stop(exc if exc is not None else None)
        self._entered = False
        return False


class TraceSession:
    """Record commands, keep history, and run code with or without a REPL.

    mode is the F8 state: "off", "next" (record one command then disarm) or
    "on" (record every command until changed).  settings.mode independently
    chooses "events", "sample" or "both".
    """

    def __init__(self, settings=None, *, history: int = 50, history_dir=None,
                 autosave: bool = True, exclude_files=()) -> None:
        R = _ensure("trace_recorder")
        self._recorder = R
        if settings is None:
            settings = R.TraceSettings()
        self.settings = settings
        settings.session = self
        self.store = self._make_store(history, history_dir, autosave)
        folder = os.path.dirname(os.path.abspath(__file__))
        excluded = list(exclude_files)
        for name in ("config.py", "trace_session.py", "trace_sampling.py",
                     "trace_store.py", "trace_cli.py", "trace_viewer.py",
                     "exception_viewer.py", "pretty.py", "trace_source.py",
                     "trace_native.py", "trace_cstacks.py", "trace_shell.py",
                     "trace_live.py", "pytest_plugin.py"):
            excluded.append(os.path.join(folder, name))
        self.tracer = R.Tracer(settings=settings, exclude_files=tuple(excluded))
        self.mode = "off"
        self._active = False
        self._from_arm = False
        self._kind: str | None = None  # events / sample / both
        self._source = ""
        self._sampler = None
        self._sample_profile = None
        self._c_sampler = None
        self._c_frequency = int(getattr(settings, "perf_hz", 99))
        self._c_sampler_error = ""
        self.last = None
        self.last_exception: BaseException | None = None
        self._history_index = 0
        self._closed = False

    @staticmethod
    def _make_store(history, history_dir, autosave):
        Store = _ensure("trace_store")
        return Store.TraceStore(limit=history, directory=history_dir, autosave=autosave)

    # -- public state -------------------------------------------------------

    @property
    def armed(self) -> bool:
        return self.mode != "off"

    @property
    def history(self) -> list:
        return self.store.traces

    def cycle_arm(self) -> str:
        """F8: off -> next -> on -> off."""
        self.mode = {"off": "next", "next": "on", "on": "off"}[self.mode]
        return self.mode

    def set_mode(self, mode: str) -> None:
        if mode not in ("off", "next", "on"):
            raise ValueError("mode must be off, next or on")
        self.mode = mode

    # -- recording ----------------------------------------------------------

    def start(self, source: str, force_lines: bool = False, from_arm: bool = False) -> None:
        if self._active:
            raise RuntimeError("a recording is already in progress")
        mode = self.settings.mode
        if mode not in ("events", "sample", "both"):
            raise ValueError("settings.mode must be events, sample or both")
        self._source = source
        self._kind = mode
        self._sample_profile = None
        self._sampler = None
        self._c_sampler = None
        self._c_sampler_error = ""
        self._c_frequency = int(getattr(self.settings, "perf_hz", 99))
        self._from_arm = from_arm
        self._start_ns = time.perf_counter_ns()
        if getattr(self.settings, "c_stacks", False):
            try:
                C = _ensure("trace_cstacks")
                self._c_sampler = C.PerfSampler(self._c_frequency)
                self._c_sampler.start()
            except BaseException as error:
                self._c_sampler = None
                self._c_sampler_error = str(error)
        event_started = False
        try:
            if mode in ("events", "both"):
                self.tracer.start(source, force_lines=force_lines)
                event_started = True
            if mode in ("sample", "both"):
                S = _ensure("trace_sampling")
                excluded = tuple(self.tracer.exclude_files)
                self._sampler = S.SamplingProfiler(
                    interval_ms=self.settings.sample_interval_ms,
                    exclude_files=excluded,
                )
                self._sampler.start(threading.get_ident())
        except BaseException:
            if event_started:
                self.tracer.stop()
            self._sampler = None
            if self._c_sampler is not None:
                try:
                    self._c_sampler.stop()
                except Exception:
                    pass
                self._c_sampler = None
            raise
        self._active = True

    def stop(self, exception: BaseException | None = None):
        if not self._active:
            raise RuntimeError("no recording is in progress")
        R = _ensure("trace_recorder")
        profile = None
        if self._sampler is not None:
            profile = self._sampler.stop()
            self._sampler = None
        if self._kind in ("events", "both"):
            trace = self.tracer.stop()
        else:
            now = time.perf_counter_ns()
            trace = R.Trace(
                source=self._source, nodes=[], events=[], roots=[],
                start_ns=self._start_ns, end_ns=now,
                truncated=profile.dropped > 0 if profile else False,
                internal_errors=0, levels=("sample",),
                threads=profile.threads if profile else (),
            )
        if profile is not None:
            trace.sampling = profile
            if profile.dropped:
                trace.truncated = True
            if "sample" not in trace.levels:
                trace.levels = trace.levels + ("sample",)
        # perf runs outside the Python interpreter; stop it after the trace's
        # end time and keep only samples that fall inside that window.
        sampler = self._c_sampler
        self._c_sampler = None
        c_samples = None
        if sampler is not None:
            try:
                c_samples = sampler.stop()
            except BaseException as error:
                self._c_sampler_error = str(error)
        if c_samples is not None:
            try:
                C = _ensure("trace_cstacks")
                C.attach_samples(trace, c_samples, window=True,
                                 frequency=self._c_frequency)
            except BaseException as error:
                self._c_sampler_error = str(error)
        if trace.c_stacks is not None and "C stacks" not in trace.levels:
            trace.levels = trace.levels + ("C stacks",)
        if self._c_sampler_error:
            trace.c_stack_error = self._c_sampler_error
        self._active = False
        self.last = trace
        self.last_exception = exception
        self.store.add(trace, exception=exception)
        # A "record the next command" arm disarms itself only when the REPL
        # wrapper consumed it; programmatic record()/run() calls must not eat
        # the pending F8 arm.
        if self.mode == "next" and getattr(self, "_from_arm", False):
            self.mode = "off"
        self._from_arm = False
        return trace

    @contextmanager
    def _recording(self, label: str | None = None):
        recording = Recording(self, label)
        with recording:
            yield recording

    def record(self, label: str | None = None) -> Recording:
        """``with session.record("solve"): ...``.

        The returned handle has a ``trace`` attribute after the block exits.
        """
        return Recording(self, label)

    # -- code outside the REPL ---------------------------------------------

    def run_script(self, path, argv: list[str] | None = None, label: str | None = None):
        """Run a Python script under the current tracing settings."""
        path = os.path.abspath(os.fspath(path))
        folder = os.path.dirname(path)
        old_argv = sys.argv[:]
        sys.argv = [path] + list(argv or [])
        sys.path.insert(0, folder)
        self.start(label or path)
        error = None
        try:
            namespace = runpy.run_path(path, run_name="__main__")
        except BaseException as exc:
            error = exc
            raise
        finally:
            sys.argv = old_argv
            try:
                sys.path.remove(folder)
            except ValueError:
                pass
            trace = self.stop(error)
        return namespace, trace

    def run(self, function, *args, label: str | None = None, **kwargs):
        """Record one callable and return (its result, the trace)."""
        name = label or getattr(function, "__qualname__", getattr(function, "__name__", "call"))
        self.start(name)
        error = None
        try:
            result = function(*args, **kwargs)
        except BaseException as exc:
            error = exc
            raise
        finally:
            trace = self.stop(error)
        return result, trace

    def run_module(self, module: str, argv: list[str] | None = None,
                   label: str | None = None):
        """Record ``python -m module`` and return (module globals, trace)."""
        module = module.strip()
        if not module:
            raise ValueError("module name is empty")
        old_argv = sys.argv[:]
        cwd = os.getcwd()
        # ``python -m`` puts the working directory first on sys.path; the
        # console-script launcher does not.
        added = not sys.path or sys.path[0] != cwd
        if added:
            sys.path.insert(0, cwd)
        sys.argv = [module] + list(argv or [])
        self.start(label or f"-m {module}")
        error = None
        try:
            namespace = runpy.run_module(module, run_name="__main__", alter_sys=True)
        except BaseException as exc:
            error = exc
            raise
        finally:
            sys.argv = old_argv
            if added:
                try:
                    sys.path.remove(cwd)
                except ValueError:
                    pass
            trace = self.stop(error)
        return namespace, trace

    def run_entrypoint(self, spec: str, argv: list[str] | None = None,
                       label: str | None = None):
        """Record a console entry point ``module:qualname`` and return (result, trace)."""
        module_name, separator, qualname = spec.partition(":")
        if not separator or not module_name.strip() or not qualname.strip():
            raise ValueError("entry point must look like package.module:function")
        old_argv = sys.argv[:]
        cwd = os.getcwd()
        added = not sys.path or sys.path[0] != cwd
        if added:
            sys.path.insert(0, cwd)
        sys.argv = [spec] + list(argv or [])
        self.start(label or spec)
        error = None
        try:
            module = importlib.import_module(module_name.strip())
            target = module
            for part in qualname.strip().split("."):
                target = getattr(target, part)
            result = target()
        except BaseException as exc:
            error = exc
            raise
        finally:
            sys.argv = old_argv
            if added:
                try:
                    sys.path.remove(cwd)
                except ValueError:
                    pass
            trace = self.stop(error)
        return result, trace

    # -- history ------------------------------------------------------------

    def previous_trace(self):
        return self.store.relative(self.last, -1)

    def next_trace(self):
        return self.store.relative(self.last, +1)

    def select(self, trace):
        self.last = trace
        self.last_exception = self.store.exceptions.get(id(trace))
        return trace

    def exception_for(self, trace) -> BaseException | None:
        return self.store.exceptions.get(id(trace))

    def attach_strace(self, path, trace=None, window: bool = True) -> int:
        """Merge syscalls from a strace log into the latest trace.

        Useful when ptpython itself was started under strace:
        ``strace -f -ttt -T -yy -s 300 -o /tmp/lens.strace ptpython``.
        The log is filtered to the trace's time window.
        """
        target = trace if trace is not None else self.last
        if target is None:
            raise RuntimeError("no trace to attach syscalls to")
        native = _ensure("trace_native")
        count = native.attach_strace(target, path, window=window)
        return count

    def attach_cstacks(self, path, trace=None, window: bool = True) -> int:
        """Attach CPython/native C stacks from perf data or ``perf script`` text.

        Use this for a perf run started outside ptpython.  Samples are filtered
        to the trace's monotonic time window and added to the C stacks view.
        """
        target = trace if trace is not None else self.last
        if target is None:
            raise RuntimeError("no trace to attach C stacks to")
        C = _ensure("trace_cstacks")
        count = C.attach_perf(target, path, window=window)
        if target.c_stacks is not None and "C stacks" not in target.levels:
            target.levels = target.levels + ("C stacks",)
        return count

    def failed(self, trace=None) -> bool:
        trace = self.last if trace is None else trace
        return self.exception_for(trace) is not None

    # -- lifecycle ----------------------------------------------------------

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._active:
            try:
                self.stop()
            except Exception:
                pass
        if self._sampler is not None:
            try:
                self._sampler.stop()
            except Exception:
                pass
        self.settings.session = None


class ArmMode:
    """Names for the three F8 states (kept for readable tests/imports)."""

    OFF = "off"
    NEXT = "next"
    ON = "on"
