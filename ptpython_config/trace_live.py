"""Live runtime inspector for the ptpython REPL (F5).

The inspector is a small, always-visible-at-the-bottom window.  It samples the
current process on demand while the prompt is idle: Python stacks by thread,
a GC-tracked heap summary, open sockets, asyncio tasks/coroutines and open
files.  A daemon thread refreshes the snapshot while the window is visible.

It is a live *overview*, not a historical trace and not a pausing debugger.
While the main thread is executing a blocking command the prompt's UI cannot
redraw; the next snapshot is rendered as soon as the prompt returns.  This
still catches work happening in background threads and asyncio tasks.
"""

from __future__ import annotations

import functools
import gc
import io
import os
import socket
import sys
import sysconfig
import threading
import time
import types
from collections import Counter
from dataclasses import dataclass

__all__ = ["LiveSnapshot", "LiveInspector", "collect_snapshot"]

_UI_ROOTS: tuple[str, ...] | None = None
_LIBRARY_ROOTS: tuple[str, ...] | None = None
_MONITOR_NAME = "ptpython-lens-live"
_BORDER = "─"
_STACK_JOIN = " ← "


def _ui_roots() -> tuple[str, ...]:
    """Interpreter/UI paths whose frames are not interesting in a live stack."""
    global _UI_ROOTS
    if _UI_ROOTS is None:
        roots: set[str] = set()
        try:
            import prompt_toolkit
            import ptpython
            for module in (ptpython, prompt_toolkit):
                filename = getattr(module, "__file__", None)
                if filename:
                    roots.add(os.path.dirname(os.path.realpath(filename)))
        except Exception:
            pass
        roots.add(os.path.dirname(os.path.realpath(__file__)))
        _UI_ROOTS = tuple(sorted(roots))
    return _UI_ROOTS


def _is_ui_path(filename: str) -> bool:
    path = os.path.realpath(filename)
    for root in _ui_roots():
        if path == root or path.startswith(root + os.sep):
            return True
    return False


def _library_roots() -> tuple[str, ...]:
    global _LIBRARY_ROOTS
    if _LIBRARY_ROOTS is None:
        roots: set[str] = set()
        for key in ("stdlib", "platstdlib", "purelib", "platlib"):
            path = sysconfig.get_paths().get(key)
            if path:
                roots.add(os.path.realpath(path))
        for path in sys.path:
            if path.endswith(("site-packages", "dist-packages")):
                roots.add(os.path.realpath(path))
        _LIBRARY_ROOTS = tuple(sorted(roots))
    return _LIBRARY_ROOTS


@functools.lru_cache(maxsize=1024)
def _is_user_frame(filename: str) -> bool:
    """True for code the user is likely to call 'their program'."""
    if filename.startswith("<"):
        # Commands typed at the prompt and dynamic code are interesting;
        # importlib/frozen bootstrap frames are not.
        return filename.startswith(("<repl-", "<stdin>", "<string>"))
    path = os.path.realpath(filename)
    if _is_ui_path(path):
        return False
    for root in _library_roots():
        if path == root or path.startswith(root + os.sep):
            return False
    return True


def _keep_frame(filename: str) -> bool:
    if filename.startswith("<"):
        return _is_user_frame(filename)
    return not _is_ui_path(filename)


def _stack_frames(frame) -> tuple[list[str], bool]:
    """A compact stack: user frames plus the immediate library call.

    Returns ``(labels, has_user_frame)``. Library-only stacks are not shown
    for the prompt's own asyncio worker threads; the caller decides what to
    do with an idle/live library stack.
    """
    entries: list[tuple[str, bool]] = []
    current = frame
    while current is not None and len(entries) < 32:
        filename = current.f_code.co_filename
        if _keep_frame(filename):
            entries.append((_frame_label(current), _is_user_frame(filename)))
        current = current.f_back
    has_user = any(user for _, user in entries)
    if has_user:
        labels: list[str] = []
        # At the top of the stack the immediate library call is useful
        # ("awaiting socket.recv"); library frames between user frames are
        # hidden to keep the live pane compact.
        if entries and not entries[0][1]:
            labels.append(entries[0][0])
        labels.extend(label for label, user in entries if user)
        return labels[:8], True
    return [label for label, _ in entries[:8]], False


def _frame_label(frame) -> str:
    code = frame.f_code
    filename = code.co_filename
    short = filename if filename.startswith("<") else os.path.basename(filename)
    return f"{short}:{frame.f_lineno} {code.co_name}"


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def _shorten(text: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(text) <= width:
        return text
    if width == 1:
        return "…"
    return text[: width - 1] + "…"


def _format_addr(addr) -> str:
    if isinstance(addr, tuple) and len(addr) >= 2:
        host, port = addr[0], addr[1]
        if isinstance(host, bytes):
            try:
                host = os.fsdecode(host)
            except Exception:
                host = type(host).__name__
        elif not isinstance(host, str):
            host = type(host).__name__
        if not host:
            host = "*"
        if ":" in host:
            host = f"[{host}]"
        return f"{host}:{port}"
    if isinstance(addr, bytes):
        try:
            return os.fsdecode(addr)
        except Exception:
            return type(addr).__name__
    if isinstance(addr, str):
        return addr
    return type(addr).__name__


def _enum_name(value, prefix: str) -> str:
    name = getattr(value, "name", None)
    if isinstance(name, str) and name.startswith(prefix):
        return name[len(prefix):].lower()
    return str(value)


def _socket_line(obj) -> str | None:
    try:
        fd = obj.fileno()
    except Exception:
        return None
    if fd < 0:
        return None
    family = {
        "inet": "IPv4", "inet6": "IPv6", "unix": "Unix", "packet": "packet",
    }.get(_enum_name(obj.family, "AF_"), _enum_name(obj.family, "AF_"))
    kind = {
        "stream": "stream", "dgram": "dgram", "raw": "raw",
    }.get(_enum_name(obj.type, "SOCK_"), _enum_name(obj.type, "SOCK_"))
    try:
        local = _format_addr(obj.getsockname())
    except Exception:
        local = "?"
    try:
        peer = _format_addr(obj.getpeername())
    except Exception:
        peer = ""
    arrow = f" → {peer}" if peer else ""
    return f"{family} {kind} {local}{arrow} (fd {fd})"


def _file_name(obj) -> str | None:
    try:
        name = obj.name
    except Exception:
        return None
    if isinstance(name, (str, os.PathLike)):
        try:
            path = os.fspath(name)
        except Exception:
            return None
        if isinstance(path, bytes):
            try:
                path = os.fsdecode(path)
            except Exception:
                return None
        if not isinstance(path, str) or not path or path.startswith("<"):
            return None
        if path in ("/dev/tty", "/dev/stdin", "/dev/stdout", "/dev/stderr"):
            return None
        if _is_ui_path(path):
            return None
        return path
    return None


def _task_coro_chain(coro):
    """Yield a Task's outer coroutine and every nested coroutine in its await."""
    seen: set[int] = set()
    current = coro
    while isinstance(current, types.CoroutineType) and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = getattr(current, "cr_await", None)


def _task_line(task) -> str | None:
    try:
        if task.done():
            return None
        coro = task.get_coro()
        code = getattr(coro, "cr_code", None)
        if code is not None and not _keep_frame(code.co_filename):
            return None
        name = task.get_name()
        coro_name = getattr(coro, "__qualname__", type(coro).__name__)
        frame = getattr(coro, "cr_frame", None)
        where = _frame_label(frame) if frame is not None else "?"
        waiter = getattr(task, "_fut_waiter", None)
        waiting = f" · waiting on {type(waiter).__name__}" if waiter is not None else ""
        return f"task {name}: {coro_name} at {where}{waiting}"
    except Exception:
        return None


def _coroutine_line(coro) -> str | None:
    try:
        code = getattr(coro, "cr_code", None)
        if code is None or not _keep_frame(code.co_filename):
            return None
        frame = getattr(coro, "cr_frame", None)
        if frame is None:
            return None
        name = getattr(coro, "__qualname__", type(coro).__name__)
        awaiting = getattr(coro, "cr_await", None)
        waiting = f" · awaiting {type(awaiting).__name__}" if awaiting is not None else ""
        return f"coroutine {name} at {_frame_label(frame)}{waiting}"
    except Exception:
        return None


@dataclass(slots=True)
class LiveSnapshot:
    when: float
    threads: tuple[str, ...]
    heap: str
    sockets: tuple[str, ...]
    tasks: tuple[str, ...]
    coroutines: tuple[str, ...]
    files: tuple[str, ...]
    error: str = ""


def _internal_socket_ids(repl) -> set[int]:
    """Sockets owned by the prompt's asyncio event loop (its self-pipe)."""
    ids: set[int] = set()
    try:
        loop = repl.app.loop
        attrs = vars(loop)
    except Exception:
        return ids
    for value in attrs.values():
        if isinstance(value, socket.socket):
            ids.add(id(value))
    return ids


def collect_snapshot(exclude_thread_ids=(), exclude_socket_ids=()) -> LiveSnapshot:
    """Take one safe snapshot of the current interpreter process."""
    when = time.time()
    excluded = set(exclude_thread_ids)
    excluded_sockets = set(exclude_socket_ids)
    errors: list[str] = []
    objects: list = []
    try:
        objects = list(gc.get_objects())
    except BaseException as exc:
        errors.append(f"heap scan: {type(exc).__name__}: {exc}")

    # -- thread stacks
    thread_by_id = {t.ident: t for t in threading.enumerate()}
    frames = sys._current_frames()
    main_id = threading.main_thread().ident
    thread_lines: list[tuple[bool, str]] = []
    for ident, frame in frames.items():
        if ident in excluded:
            continue
        thread = thread_by_id.get(ident)
        name = (thread.name if thread is not None and thread.name else f"thread-{ident}")
        if name == _MONITOR_NAME or name.startswith(_MONITOR_NAME + "-"):
            continue
        chain, has_user = _stack_frames(frame)
        if has_user:
            text = f"{name}: " + _STACK_JOIN.join(chain)
        elif ident == main_id:
            # The prompt's main thread is usually parked inside the event
            # loop. Showing asyncio's poll frames there is noise; call it
            # what it is. The same thread shows real frames while user code
            # is running.
            text = f"{name}: idle at prompt"
        else:
            # Library-only worker threads (for example the prompt's own
            # asyncio executor) are internal plumbing, not the user's work.
            continue
        thread_lines.append((ident == main_id, text))
    thread_lines.sort(key=lambda item: (not item[0], item[1]))
    threads = tuple(text for _, text in thread_lines)

    # -- heap summary (one GC pass also feeds socket/coroutine/file discovery)
    counts = Counter(type(obj).__name__ for obj in objects)
    top = ", ".join(f"{name} {count:,}" for name, count in counts.most_common(5))
    heap = f"{len(objects):,} GC objects"
    try:
        blocks = sys.getallocatedblocks()
        heap += f" · {blocks:,} allocated blocks"
    except Exception:
        pass
    try:
        import tracemalloc
        if tracemalloc.is_tracing():
            current_bytes, peak_bytes = tracemalloc.get_traced_memory()
            heap += f" · {current_bytes / 1e6:.1f} MB tracked ({peak_bytes / 1e6:.1f} MB peak)"
    except Exception:
        pass
    if top:
        heap += " · top: " + top

    # -- sockets
    socket_entries: list[tuple[int, str]] = []
    for obj in objects:
        if isinstance(obj, socket.socket) and id(obj) not in excluded_sockets:
            try:
                line = _socket_line(obj)
            except Exception:
                line = None
            if line:
                try:
                    fd = obj.fileno()
                except Exception:
                    fd = 0
                socket_entries.append((fd, line))
    socket_entries.sort(key=lambda item: item[0])
    sockets = tuple(line for _, line in socket_entries)

    # -- tasks and standalone coroutines
    asyncio_module = sys.modules.get("asyncio")
    task_type = getattr(asyncio_module, "Task", None) if asyncio_module is not None else None
    task_coro_ids: set[int] = set()
    tasks: list[str] = []
    if task_type is not None:
        for obj in objects:
            if not isinstance(obj, task_type):
                continue
            try:
                coro = obj.get_coro()
            except Exception:
                coro = None
            if isinstance(coro, types.CoroutineType):
                for nested in _task_coro_chain(coro):
                    task_coro_ids.add(id(nested))
            line = _task_line(obj)
            if line:
                tasks.append(line)
    coroutines: list[str] = []
    for obj in objects:
        if id(obj) in task_coro_ids or not isinstance(obj, types.CoroutineType):
            continue
        line = _coroutine_line(obj)
        if line:
            coroutines.append(line)

    # -- open files
    file_entries: list[str] = []
    seen_files: set[tuple[str, int | None]] = set()
    for obj in objects:
        if not isinstance(obj, io.IOBase):
            continue
        path = _file_name(obj)
        if not path:
            continue
        try:
            fd = obj.fileno()
        except Exception:
            fd = None
        key = (path, fd)
        if key in seen_files:
            continue
        seen_files.add(key)
        file_entries.append(path + (f" (fd {fd})" if fd is not None else ""))
    file_entries.sort()

    return LiveSnapshot(
        when=when, threads=threads, heap=heap, sockets=sockets,
        tasks=tuple(tasks), coroutines=tuple(coroutines), files=tuple(file_entries),
        error="; ".join(errors),
    )


class LiveInspector:
    """Persistent bottom pane in the ptpython layout, refreshed while visible."""

    def __init__(self, repl, interval: float = 1.0) -> None:
        self._repl = repl
        self.interval = max(float(interval), 0.1)
        self.visible = False
        self._snapshot: LiveSnapshot | None = None
        self._snapshot_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._window = None
        self._container = None

    # -- data -----------------------------------------------------------------

    @property
    def snapshot(self) -> LiveSnapshot | None:
        with self._snapshot_lock:
            return self._snapshot

    def refresh(self) -> LiveSnapshot:
        with self._refresh_lock:
            monitor = self._thread
            excluded = {monitor.ident} if monitor is not None and monitor.ident else set()
            snapshot = collect_snapshot(excluded, _internal_socket_ids(self._repl))
            with self._snapshot_lock:
                self._snapshot = snapshot
            return snapshot

    def _monitor_loop(self) -> None:
        while not self._stop.wait(self.interval):
            if not self.visible:
                continue
            try:
                self.refresh()
            except Exception:
                continue
            self._invalidate()

    def _start_monitor(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._monitor_loop, name=_MONITOR_NAME, daemon=True,
        )
        self._thread.start()

    def _invalidate(self) -> None:
        try:
            self._repl.app.invalidate()
        except Exception:
            pass

    def toggle(self) -> bool:
        self.visible = not self.visible
        if self.visible:
            self._start_monitor()
            try:
                self.refresh()
            except Exception:
                pass
        self._invalidate()
        return self.visible

    # -- presentation ---------------------------------------------------------

    def panel_height(self) -> int:
        try:
            rows = self._repl.app.output.get_size().rows
        except Exception:
            rows = 30
        return max(6, min(12, rows // 4))

    def _title(self, snapshot: LiveSnapshot | None, width: int) -> str:
        current = time.strftime("%H:%M:%S", time.localtime(snapshot.when if snapshot else time.time()))
        title = f" Live [F5 hide]  {current}"
        if snapshot is not None:
            parts = []
            if snapshot.threads:
                parts.append(_plural(len(snapshot.threads), "thread"))
            if snapshot.tasks:
                parts.append(_plural(len(snapshot.tasks), "task"))
            if snapshot.coroutines:
                parts.append(_plural(len(snapshot.coroutines), "coroutine"))
            if snapshot.sockets:
                parts.append(_plural(len(snapshot.sockets), "socket"))
            if snapshot.files:
                parts.append(_plural(len(snapshot.files), "file"))
            if parts:
                title += "  ·  " + "  ·  ".join(parts)
            if snapshot.error:
                title += f"  ·  error: {snapshot.error}"
        return _shorten(title, width)

    @staticmethod
    def _section_lines(sections, height: int):
        """Choose entries per section so every core section stays visible."""
        limit = {name: 1 for name, entries in sections}
        remaining = max(height - 2 - len(sections), 0)
        # Do not let Heap consume extra slots; it is always one line.
        order = [name for name, _ in sections if name != "Heap"]
        while remaining > 0:
            changed = False
            for name in order:
                entries = dict(sections)[name]
                if limit[name] < len(entries) and remaining > 0:
                    limit[name] += 1
                    remaining -= 1
                    changed = True
            if not changed:
                break
        return limit

    def _render_lines(self, width: int, height: int):
        width = max(width, 20)
        height = max(height, 4)
        snapshot = self.snapshot
        lines: list[list[tuple[str, str]]] = [
            [("fg:ansibrightblack", _BORDER * width)],
            [("bold fg:ansigreen", self._title(snapshot, width))],
        ]
        if snapshot is None:
            lines.append([("fg:ansibrightblack", " collecting…")])
            return lines

        sections = [
            ("Stack", list(snapshot.threads) or ["(no threads)"]),
            ("Heap", [snapshot.heap]),
            ("Sockets", list(snapshot.sockets) or ["(none)"]),
            ("Coroutines", (list(snapshot.tasks) + list(snapshot.coroutines)) or ["(none)"]),
        ]
        if snapshot.files and height >= 7:
            sections.append(("Files", list(snapshot.files)))
        if snapshot.error:
            sections.append(("Error", [snapshot.error]))

        limits = self._section_lines(sections, height)
        label_w = 11
        text_w = max(width - label_w - 1, 8)
        for name, entries in sections:
            take = limits.get(name, 0)
            for index, entry in enumerate(entries[:take]):
                if len(lines) >= height:
                    break
                label = f"{name:<{label_w}}" if index == 0 else " " * label_w
                lines.append([
                    ("bold fg:ansiyellow" if index == 0 else "", label + " "),
                    ("", _shorten(entry, text_w)),
                ])
        while len(lines) < height:
            lines.append([("", "")])
        return lines[:height]

    def render_text(self):
        try:
            width = self._repl.app.output.get_size().columns
        except Exception:
            width = 80
        out = []
        for line in self._render_lines(width, self.panel_height()):
            out.extend(line)
            out.append(("", "\n"))
        return out

    # -- layout ---------------------------------------------------------------

    def install(self) -> bool:
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.layout.containers import ConditionalContainer, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import Dimension

        self._window = Window(
            FormattedTextControl(self.render_text, focusable=False, show_cursor=False),
            height=lambda: Dimension.exact(self.panel_height()),
            wrap_lines=False,
        )
        self._container = ConditionalContainer(
            self._window, filter=Condition(lambda: self.visible),
        )
        try:
            root = self._repl.ptpython_layout.root_container
            children = root.children
            children.insert(len(children) - 1, self._container)
            return True
        except Exception:
            return False

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.2)
        self._thread = None
        self.visible = False
