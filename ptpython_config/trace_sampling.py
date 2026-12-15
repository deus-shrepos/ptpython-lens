"""Low-overhead sampling profiler for ptpython-lens.

The event tracer (trace_recorder.py) is a microscope: it gives exact calls,
yields and attribute changes, but instruments every event.  This module is the
telescope: a background thread periodically takes a snapshot of the Python
stacks, which costs much less and can run for a long time.

The result is deliberately the same lightweight object wherever it is used
(REPL fast mode, scripts, the CLI and speedscope export).
"""

from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass, field

__all__ = [
    "SampleFrame", "Sample", "SamplingProfile", "SamplingProfiler",
    "SampleStat", "FlameNode", "summarize_samples", "build_flame", "to_speedscope",
]


@dataclass(slots=True, frozen=True)
class SampleFrame:
    name: str
    filename: str
    lineno: int


@dataclass(slots=True, frozen=True)
class Sample:
    t_ns: int
    frames: tuple[SampleFrame, ...]  # outermost first
    thread: str = ""


@dataclass(slots=True)
class SamplingProfile:
    samples: list[Sample]
    interval_ns: int
    duration_ns: int
    threads: tuple[str, ...] = ()
    dropped: int = 0

    @property
    def count(self) -> int:
        return len(self.samples)


@dataclass(slots=True)
class SampleStat:
    name: str
    location: str
    self_ns: int = 0
    total_ns: int = 0
    self_samples: int = 0
    total_samples: int = 0


class SamplingProfiler:
    """Sample the Python stacks of a thread (or all threads) at an interval."""

    def __init__(self, interval_ms: float = 5.0, all_threads: bool = False,
                 max_samples: int = 200_000, exclude_files: tuple[str, ...] = ()) -> None:
        self.interval_ns = max(int(interval_ms * 1_000_000), 100_000)
        self.all_threads = all_threads
        self.max_samples = max_samples
        self.exclude_files = frozenset(os.path.realpath(f) for f in exclude_files)
        self._samples: list[Sample] = []
        self._threads: list[str] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._target: int | None = None
        self._start_ns = 0
        self._dropped = 0
        self._sampler_ident: int | None = None

    def start(self, target_thread: int | None = None) -> None:
        if self._thread is not None:
            raise RuntimeError("sampling is already running")
        self._samples = []
        self._threads = []
        self._dropped = 0
        self._stop = threading.Event()
        self._target = target_thread
        self._start_ns = time.perf_counter_ns()
        self._thread = threading.Thread(
            target=self._run, name="ptpython-lens-sampler", daemon=True)
        self._thread.start()

    def _frame(self, frame) -> SampleFrame | None:
        code = frame.f_code
        filename = code.co_filename
        if filename.startswith("<"):
            if not (filename == "<stdin>" or filename.startswith("<repl-")):
                return None
        elif os.path.realpath(filename) in self.exclude_files:
            return None
        return SampleFrame(getattr(code, "co_qualname", code.co_name), filename, frame.f_lineno)

    def _snapshot(self, ident: int, frame) -> Sample | None:
        frames: list[SampleFrame] = []
        f = frame
        while f is not None:
            item = self._frame(f)
            if item is not None:
                frames.append(item)
            f = f.f_back
        if not frames:
            return None
        frames.reverse()
        name = ""
        for t in threading.enumerate():
            if t.ident == ident:
                name = f"{t.name}#{ident}"
                break
        return Sample(time.perf_counter_ns(), tuple(frames), name)

    def _run(self) -> None:
        self._sampler_ident = threading.get_ident()
        sleep_s = self.interval_ns / 1_000_000_000
        while not self._stop.wait(sleep_s):
            frames = sys._current_frames()
            targets = (
                [(ident, frame) for ident, frame in frames.items() if ident != self._sampler_ident]
                if self.all_threads
                else ([(self._target, frames.get(self._target))] if self._target in frames else [])
            )
            for ident, frame in targets:
                if frame is None:
                    continue
                sample = self._snapshot(ident, frame)
                if sample is None:
                    continue
                if len(self._samples) >= self.max_samples:
                    self._dropped += 1
                    continue
                self._samples.append(sample)
                if sample.thread and sample.thread not in self._threads:
                    self._threads.append(sample.thread)

    def stop(self) -> SamplingProfile:
        if self._thread is None:
            raise RuntimeError("sampling is not running")
        self._stop.set()
        self._thread.join()
        duration = time.perf_counter_ns() - self._start_ns
        profile = SamplingProfile(
            self._samples, self.interval_ns, duration,
            tuple(self._threads), self._dropped,
        )
        self._samples = []
        self._thread = None
        return profile


def _key(frame: SampleFrame) -> tuple[str, str]:
    return frame.name, f"{frame.filename}:{frame.lineno}"


def summarize_samples(profile: SamplingProfile) -> list[SampleStat]:
    """Self and inclusive sample time per function (line-level keys)."""
    stats: dict[tuple[str, str], SampleStat] = {}
    for sample in profile.samples:
        if not sample.frames:
            continue
        leaf = sample.frames[-1]
        key = _key(leaf)
        st = stats.get(key)
        if st is None:
            st = stats[key] = SampleStat(leaf.name, key[1])
        st.self_ns += profile.interval_ns
        st.self_samples += 1
        for frame in {f for f in sample.frames}:
            key = _key(frame)
            st = stats.get(key)
            if st is None:
                st = stats[key] = SampleStat(frame.name, key[1])
            st.total_ns += profile.interval_ns
            st.total_samples += 1
    return sorted(stats.values(), key=lambda s: s.self_ns, reverse=True)


@dataclass(slots=True)
class FlameNode:
    name: str
    samples: int = 0
    children: dict[str, "FlameNode"] = field(default_factory=dict)

    def child(self, name: str) -> "FlameNode":
        node = self.children.get(name)
        if node is None:
            node = self.children[name] = FlameNode(name)
        return node


def build_flame(profile: SamplingProfile) -> FlameNode:
    root = FlameNode("<all samples>", profile.count)
    for sample in profile.samples:
        node = root
        for frame in sample.frames:
            node = node.child(frame.name)
            node.samples += 1
    return root


def to_speedscope(profile: SamplingProfile, name: str = "ptpython-lens") -> dict:
    """speedscope.app's sampled-profile JSON format."""
    frames: list[dict] = []
    index: dict[tuple[str, str, int], int] = {}
    samples: list[list[int]] = []
    for sample in profile.samples:
        stack: list[int] = []
        for frame in sample.frames:
            key = (frame.name, frame.filename, frame.lineno)
            i = index.get(key)
            if i is None:
                i = index[key] = len(frames)
                frames.append({
                    "name": frame.name,
                    "file": frame.filename,
                    "line": frame.lineno,
                    "col": 0,
                })
            stack.append(i)
        if stack:
            samples.append(stack)
    return {
        "$schema": "https://www.speedscope.app/file-format-schema.json",
        "name": name,
        "shared": {"frames": frames},
        "profiles": [{
            "type": "sampled",
            "name": "sampling",
            "unit": "nanoseconds",
            "startValue": 0,
            "endValue": profile.duration_ns,
            "samples": samples,
            "weights": [profile.interval_ns] * len(samples),
        }],
        "activeProfileIndex": 0,
        "exporter": "ptpython-lens",
    }
