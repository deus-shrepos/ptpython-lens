"""Sample CPython-internal native C stacks with Linux ``perf``.

There are two paths:

* Live sampling: :class:`PerfSampler` starts ``perf record -p <this pid>``
  around a recording and parses the resulting call chains.  This is what
  ``tracing.c_stacks = True`` and ``ptlens --c-stacks`` use on Linux/WSL.
* Import: :func:`attach_perf` parses either ``perf script`` text or a
  ``perf.data`` file and filters samples to a trace's monotonic time window.

perf records user-space call chains with the same CLOCK_MONOTONIC clock as
``time.perf_counter_ns``, so samples line up with Python events and with each
other on the same machine and boot.  Frames are displayed as perf symbolized
them; CPython names such as ``_PyEval_EvalFrameDefault`` appear when the
interpreter binary retains symbols (and more with debug symbols installed).
"""

from __future__ import annotations

import bisect
import importlib.util
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

__all__ = [
    "PerfSampler", "parse_perf_script", "attach_perf", "attach_samples",
    "perf_record_argv", "perf_script_argv", "perf_executable", "perf_available",
]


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


def perf_executable() -> str | None:
    """The perf binary to use (override with PTPLENS_PERF)."""
    return os.environ.get("PTPLENS_PERF") or shutil.which("perf")


def perf_available() -> bool:
    return os.name != "nt" and perf_executable() is not None


def perf_record_argv(command: list[str], data_path: str,
                     frequency: int = 99) -> list[str]:
    """Run a child under perf and collect CPU-clock call chains."""
    perf = perf_executable() or "perf"
    return [perf, "record", "-e", "cpu-clock:u", "-g", "-F", str(int(frequency)),
            "-o", str(data_path), "--"] + list(command)


def perf_script_argv(data_path) -> list[str]:
    perf = perf_executable() or "perf"
    return [perf, "script", "--ns", "--no-inline", "-i", str(data_path)]


def _attach_argv(pid: int, data_path: str, frequency: int = 99) -> list[str]:
    perf = perf_executable() or "perf"
    return [perf, "record", "-p", str(pid), "-e", "cpu-clock:u", "-g",
            "-F", str(int(frequency)), "-o", str(data_path)]


_HEADER = re.compile(
    r"^(?P<comm>.*?)\s+(?P<pid>\d+)(?:/(?P<tid>\d+))?\s+"
    r"(?P<time>\d+\.\d+):\s+(?P<period>\d+)\s+(?P<event>.+):\s*$"
)
_FRAME = re.compile(
    r"^\s+(?P<addr>[0-9a-fA-F]+)\s+(?P<sym>.*?)\s+\((?P<mod>[^()]*)\)\s*$"
)


def _seconds_to_ns(text: str) -> int:
    sec, dot, frac = text.partition(".")
    if not dot:
        return int(sec) * 1_000_000_000
    return int(sec) * 1_000_000_000 + int((frac + "000000000")[:9])


def parse_perf_script(text: str) -> list:
    """Parse ``perf script --ns --no-inline`` output into CStackSample records.

    perf prints the innermost frame first.  Samples keep frames
    outermost-to-innermost (leaf last), matching the Python sampling profile.
    """
    R = _sibling("trace_recorder")
    samples = []
    current = None
    frames: list[tuple[str, str, str]] = []

    def finish():
        nonlocal current, frames
        if current is not None:
            samples.append(R.CStackSample(
                t_ns=current[0], tid=current[1], comm=current[2],
                frames=tuple(R.CFrame(name, module, address)
                             for address, name, module in reversed(frames)),
            ))
        current = None
        frames = []

    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        header = _HEADER.match(line)
        if header:
            finish()
            tid = header.group("tid") or header.group("pid")
            current = (_seconds_to_ns(header.group("time")), int(tid),
                       header.group("comm").strip())
            continue
        frame = _FRAME.match(line)
        if frame and current is not None:
            symbol = frame.group("sym").strip()
            frames.append((frame.group("addr"), symbol, frame.group("mod")))
    finish()
    return samples


def _read_source(source) -> str:
    """Read a perf script text, converting a binary perf.data when needed."""
    if isinstance(source, os.PathLike) or (
       isinstance(source, str) and os.path.isfile(source)):
        path = os.fspath(source)
        with open(path, "rb") as fh:
            head = fh.read(16)
        binary = head.startswith(b"PERFILE2") or b"\x00" in head
        if not binary:
            return Path(path).read_text(encoding="utf-8", errors="replace")
        if not perf_available():
            raise RuntimeError(
                "this is a perf.data file; perf is needed to convert it. "
                "Install linux-perf (or set PTPLENS_PERF), or give `perf script` text.")
        proc = subprocess.run(perf_script_argv(path), capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(
                "perf script failed: " + (proc.stderr.strip() or f"exit {proc.returncode}"))
        return proc.stdout
    return str(source)


def attach_samples(trace, samples, window: bool = True,
                   frequency: int | None = None) -> int:
    """Attach already parsed C-stack samples to a trace."""
    R = _sibling("trace_recorder")
    times = [e.t_ns for e in trace.events]
    profile = trace.c_stacks
    if profile is None:
        profile = R.CStackProfile(frequency=frequency)
        trace.c_stacks = profile
    elif frequency is not None:
        profile.frequency = frequency
    trace.c_stack_error = ""
    attached = 0
    for sample in samples:
        if window and not (trace.start_ns <= sample.t_ns <= trace.end_ns):
            continue
        sample.step = max(bisect.bisect_right(times, sample.t_ns) - 1, -1) if times else -1
        sample.node = trace.events[sample.step].node if sample.step >= 0 else -1
        profile.samples.append(sample)
        attached += 1
    profile.samples.sort(key=lambda s: s.t_ns)
    return attached


def attach_perf(trace, source, window: bool = True, frequency: int | None = None) -> int:
    """Attach perf C-stack samples from text or a perf.data file to ``trace``.

    With ``window`` true only samples inside the trace's own monotonic time
    interval are kept.  Sample times are CLOCK_MONOTONIC like perf_counter_ns.
    """
    return attach_samples(trace, parse_perf_script(_read_source(source)),
                          window=window, frequency=frequency)


class PerfSampler:
    """Live perf child that samples the current process during a trace."""

    def __init__(self, frequency: int = 99) -> None:
        self.frequency = int(frequency)
        self._folder: str | None = None
        self._data: str | None = None
        self._proc: subprocess.Popen | None = None

    def start(self) -> None:
        if not perf_available():
            raise RuntimeError(
                "C stacks need Linux/WSL perf. Install it (Ubuntu: sudo apt install "
                "linux-perf), then enable tracing.c_stacks.")
        self._folder = tempfile.mkdtemp(prefix="ptlens-cstacks-")
        self._data = os.path.join(self._folder, "perf.data")
        try:
            self._proc = subprocess.Popen(
                _attach_argv(os.getpid(), self._data, self.frequency),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, text=True,
            )
        except BaseException:
            folder, self._folder, self._data = self._folder, None, None
            shutil.rmtree(folder, ignore_errors=True)
            raise
        # Do not wait for perf to attach: for short REPL commands the wait
        # would dominate the measurement.  A startup failure is surfaced
        # when the sampler stops.
        if self._proc.poll() is not None:
            _, err = self._proc.communicate()
            code = self._proc.returncode
            folder = self._folder
            self._proc = None
            self._folder = None
            self._data = None
            shutil.rmtree(folder, ignore_errors=True)
            raise RuntimeError("perf record failed: " +
                               (err.strip() or f"exit {code}"))

    def stop(self):
        """Stop perf, parse the samples and clean the temporary files."""
        if self._proc is None or self._data is None:
            return []
        proc = self._proc
        self._proc = None
        if proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
            except OSError:
                pass
        try:
            _, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                _, err = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                _, err = proc.communicate()
        data = self._data
        folder = self._folder
        self._data = None
        self._folder = None
        try:
            if not os.path.exists(data):
                raise RuntimeError("perf record produced no data: " +
                                   (err.strip() or f"exit {proc.returncode}"))
            run = subprocess.run(perf_script_argv(data), capture_output=True, text=True)
            if run.returncode != 0:
                raise RuntimeError("perf script failed: " +
                                   (run.stderr.strip() or f"exit {run.returncode}"))
            return parse_perf_script(run.stdout)
        finally:
            if folder:
                shutil.rmtree(folder, ignore_errors=True)


# The sampler needs the trace module to be loaded; nothing else at import time.
