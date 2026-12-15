"""Live runtime inspector for the ptpython REPL (F5).

The inspector is a floating, tabbed window inside the prompt (F5): Stack,
Heap, Sockets, Coroutines and Files.  It samples the current process:
Python stacks by thread (full frames), GC-tracked object counts by type,
open sockets, asyncio tasks/coroutines and open files.  A daemon thread
refreshes the snapshot while the window is visible.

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


def _scan_stack(frame) -> tuple[tuple[str, ...], tuple[tuple[bool, str], ...], bool]:
    """Scan a frame chain once.

    Returns ``(compact, frames, has_user_frame)``. The compact form is used by
    the lightweight summary API; ``frames`` keeps every interesting frame and
    a user/library marker for the detailed live window.
    """
    entries: list[tuple[str, bool]] = []
    current = frame
    while current is not None and len(entries) < 200:
        filename = current.f_code.co_filename
        if _keep_frame(filename):
            entries.append((_frame_label(current), _is_user_frame(filename)))
        current = current.f_back
    has_user = any(user for _, user in entries)
    if has_user:
        labels: list[str] = []
        # At the top of the stack the immediate library call is useful
        # ("awaiting socket.recv"); library frames between user frames are
        # hidden to keep the compact stack short.
        if entries and not entries[0][1]:
            labels.append(entries[0][0])
        labels.extend(label for label, user in entries if user)
        compact = tuple(labels[:8])
    else:
        compact = tuple(label for label, _ in entries[:8])
    frames = tuple((user, label) for label, user in entries)
    return compact, frames, has_user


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
class LiveThread:
    name: str
    is_main: bool
    daemon: bool
    has_user: bool
    compact: tuple[str, ...]
    frames: tuple[tuple[bool, str], ...]


@dataclass(slots=True)
class LiveHeapType:
    name: str
    qualified: str
    count: int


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
    thread_info: tuple[LiveThread, ...] = ()
    heap_types: tuple[LiveHeapType, ...] = ()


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
    thread_info: list[LiveThread] = []
    for ident, frame in frames.items():
        if ident in excluded:
            continue
        thread = thread_by_id.get(ident)
        name = (thread.name if thread is not None and thread.name else f"thread-{ident}")
        if name == _MONITOR_NAME or name.startswith(_MONITOR_NAME + "-"):
            continue
        compact, detailed_frames, has_user = _scan_stack(frame)
        thread_info.append(LiveThread(
            name=name, is_main=ident == main_id,
            daemon=bool(thread.daemon) if thread is not None else False,
            has_user=has_user, compact=compact, frames=detailed_frames,
        ))
        if has_user:
            text = f"{name}: " + _STACK_JOIN.join(compact)
        elif ident == main_id:
            # The prompt's main thread is usually parked inside the event
            # loop. Showing asyncio's poll frames there is noise in the
            # compact summary; call it what it is.
            text = f"{name}: idle at prompt"
        else:
            # The compact summary keeps internal library-only workers out;
            # the detailed live window still shows every thread.
            continue
        thread_lines.append((ident == main_id, text))
    thread_lines.sort(key=lambda item: (not item[0], item[1]))
    thread_info.sort(key=lambda item: (not item.is_main, not item.has_user, item.name))
    threads = tuple(text for _, text in thread_lines)

    # -- heap summary (one GC pass also feeds socket/coroutine/file discovery)
    counts = Counter(type(obj).__name__ for obj in objects)
    type_counts = Counter(type(obj) for obj in objects)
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
    heap_types = tuple(
        LiveHeapType(
            name=type_.__name__,
            qualified=(
                type_.__qualname__
                if getattr(type_, "__module__", "") in ("builtins", "__main__")
                else f"{type_.__module__}.{type_.__qualname__}"
            ),
            count=count,
        )
        for type_, count in type_counts.most_common()
    )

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
        error="; ".join(errors), thread_info=tuple(thread_info),
        heap_types=heap_types,
    )


class LiveInspector:
    """Floating, scrollable live runtime window inside the ptpython REPL."""

    TABS = ("stack", "heap", "sockets", "coroutines", "files")
    TAB_TITLES = {
        "stack": "Stack",
        "heap": "Heap",
        "sockets": "Sockets",
        "coroutines": "Coroutines",
        "files": "Files",
    }

    def __init__(self, repl, interval: float = 1.0) -> None:
        self._repl = repl
        self.interval = max(float(interval), 0.1)
        self.visible = False
        self.paused = False
        self.tab = "stack"
        self.scroll = 0
        self._snapshot: LiveSnapshot | None = None
        self._snapshot_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._window = None
        self._float = None
        self._float_container = None
        self._control = None
        self._key_bindings = None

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
            if not self.visible or self.paused:
                continue
            try:
                self.refresh()
            except Exception:
                continue
            self._invalidate()

    def _start_monitor(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._monitor_loop, name=_MONITOR_NAME, daemon=True,
        )
        self._thread.start()

    def _invalidate(self) -> None:
        try:
            self._repl.app.invalidate()
        except Exception:
            pass

    def _focus_window(self) -> None:
        if self._window is None:
            return
        try:
            self._repl.app.layout.focus(self._window)
        except Exception:
            pass

    def _focus_prompt(self) -> None:
        try:
            self._repl.app.layout.focus(self._repl.default_buffer)
        except Exception:
            pass

    def show(self) -> None:
        self.visible = True
        self.paused = False
        self._start_monitor()
        try:
            self.refresh()
        except Exception:
            pass
        self._focus_window()
        self._invalidate()

    def hide(self) -> None:
        if not self.visible:
            return
        self.visible = False
        self._focus_prompt()
        self._invalidate()

    def toggle(self) -> bool:
        if self.visible:
            self.hide()
        else:
            self.show()
        return self.visible

    # -- view state -----------------------------------------------------------

    def _window_width(self) -> int:
        try:
            cols = self._repl.app.output.get_size().columns
        except Exception:
            cols = 100
        return max(24, cols - 4)

    def _window_height(self) -> int:
        try:
            rows = self._repl.app.output.get_size().rows
        except Exception:
            rows = 30
        # Keep some of the REPL visible around the floating window.
        return max(9, min(30, rows - 4))

    def _body_height(self) -> int:
        return max(1, self._window_height() - 5)

    def _set_tab(self, tab: str) -> None:
        if tab in self.TABS:
            self.tab = tab
            self.scroll = 0
            self._invalidate()

    def _cycle_tab(self, direction: int) -> None:
        index = self.TABS.index(self.tab)
        self._set_tab(self.TABS[(index + direction) % len(self.TABS)])

    def _toggle_pause(self) -> None:
        self.paused = not self.paused
        if not self.paused:
            try:
                self.refresh()
            except Exception:
                pass
        self._invalidate()

    # -- presentation ---------------------------------------------------------

    @staticmethod
    def _pad(text: str, width: int) -> str:
        if width <= 0:
            return ""
        text = _shorten(text, width)
        return text + " " * (width - len(text))

    def _bordered(self, text: str, width: int) -> str:
        inner = max(width - 2, 0)
        return "│" + self._pad(text, inner) + "│"

    def _title(self, snapshot: LiveSnapshot | None) -> str:
        current = time.strftime("%H:%M:%S", time.localtime(snapshot.when if snapshot else time.time()))
        state = "PAUSED" if self.paused else f"updates every {self.interval:g}s"
        return f" Live runtime  {current}  ·  {state}  ·  F5 hide"

    def _tab_bar(self, snapshot: LiveSnapshot | None) -> str:
        if snapshot is None:
            counts = {tab: 0 for tab in self.TABS}
        else:
            counts = {
                "stack": len(snapshot.thread_info) or len(snapshot.threads),
                "heap": len(snapshot.heap_types),
                "sockets": len(snapshot.sockets),
                "coroutines": len(snapshot.tasks) + len(snapshot.coroutines),
                "files": len(snapshot.files),
            }
        parts = []
        for index, tab in enumerate(self.TABS, 1):
            label = f"{index} {self.TAB_TITLES[tab]} {counts[tab]}"
            if tab == self.tab:
                label = f"[{label}]"
            parts.append(label)
        return "  ".join(parts)

    def _stack_lines(self, snapshot: LiveSnapshot):
        lines: list[tuple[str, str]] = [
            ("fg:ansibrightblack", " * user frame; unmarked frames are library/bootstrap"),
        ]
        if not snapshot.thread_info:
            lines.append(("", "No live threads."))
            return lines
        for thread in snapshot.thread_info:
            state = ("user frames" if thread.has_user
                     else ("idle at prompt" if thread.is_main else "library-only"))
            flags = [state]
            if thread.is_main:
                flags.append("main")
            if thread.daemon:
                flags.append("daemon")
            lines.append(("bold", f" {thread.name}  [{', '.join(flags)}]"))
            if not thread.frames:
                lines.append(("fg:ansibrightblack", "    (no Python frames)"))
                continue
            for is_user, label in thread.frames:
                marker = "* " if is_user else "  "
                style = "fg:ansigreen" if is_user else "fg:ansibrightblack"
                lines.append((style, f"    {marker}{label}"))
        return lines

    def _heap_lines(self, snapshot: LiveSnapshot):
        lines: list[tuple[str, str]] = [("fg:ansibrightblack", snapshot.heap)]
        if not snapshot.heap_types:
            lines.append(("", "No GC-tracked objects."))
            return lines
        lines.append(("", ""))
        for item in snapshot.heap_types:
            lines.append(("", f"{item.count:>8,}  {item.qualified}"))
        return lines

    def _socket_lines(self, snapshot: LiveSnapshot):
        if not snapshot.sockets:
            return [("", "No open Python socket objects.")]
        lines: list[tuple[str, str]] = [
            ("fg:ansibrightblack", _plural(len(snapshot.sockets), "open socket")),
        ]
        lines.extend(("", "  " + line) for line in snapshot.sockets)
        return lines

    def _coroutine_lines(self, snapshot: LiveSnapshot):
        lines: list[tuple[str, str]] = []
        if snapshot.tasks:
            lines.append(("bold", f" Tasks ({len(snapshot.tasks)})"))
            lines.extend(("", "   " + line) for line in snapshot.tasks)
        if snapshot.coroutines:
            lines.append(("bold", f" Standalone coroutines ({len(snapshot.coroutines)})"))
            lines.extend(("", "   " + line) for line in snapshot.coroutines)
        if not lines:
            lines.append(("", "No pending asyncio tasks or standalone coroutines."))
        return lines

    def _file_lines(self, snapshot: LiveSnapshot):
        if not snapshot.files:
            return [("", "No open user files.")]
        lines: list[tuple[str, str]] = [
            ("fg:ansibrightblack", _plural(len(snapshot.files), "open file")),
        ]
        lines.extend(("", "  " + path) for path in snapshot.files)
        return lines

    def _body_lines(self, snapshot: LiveSnapshot | None):
        if snapshot is None:
            return [("", "Collecting live runtime…")]
        if self.tab == "heap":
            lines = self._heap_lines(snapshot)
        elif self.tab == "sockets":
            lines = self._socket_lines(snapshot)
        elif self.tab == "coroutines":
            lines = self._coroutine_lines(snapshot)
        elif self.tab == "files":
            lines = self._file_lines(snapshot)
        else:
            lines = self._stack_lines(snapshot)
        if snapshot.error:
            lines.append(("fg:ansired", "Collection error: " + snapshot.error))
        return lines or [("", "No data.")]

    def _render_lines(self, width: int, height: int):
        width = max(width, 12)
        height = max(height, 6)
        snapshot = self.snapshot
        inner = width - 2
        top = "┌" + _BORDER * inner + "┐"
        bottom = "└" + _BORDER * inner + "┘"
        title = self._title(snapshot)
        tabs = self._tab_bar(snapshot)
        footer = " 1-5 tabs  j/k scroll  PgUp/PgDn  r refresh  space pause  q/Esc close"
        body_h = max(height - 5, 0)
        all_lines = self._body_lines(snapshot)
        max_scroll = max(0, len(all_lines) - body_h)
        self.scroll = min(max(self.scroll, 0), max_scroll)
        body = all_lines[self.scroll:self.scroll + body_h]
        lines: list[tuple[str, str]] = [
            ("fg:ansibrightblack", top),
            ("bold fg:ansigreen", self._bordered(title, width)),
            ("", self._bordered(tabs, width)),
        ]
        for style, text in body:
            lines.append((style, self._bordered(text, width)))
        while len(lines) < height - 2:
            lines.append(("", self._bordered("", width)))
        lines.append(("fg:ansibrightblack", self._bordered(footer, width)))
        lines.append(("fg:ansibrightblack", bottom))
        return lines[:height]

    def render_text(self):
        width = self._window_width()
        height = self._window_height()
        out = []
        for style, text in self._render_lines(width, height):
            out.append((style, text + "\n"))
        return out

    # -- keys and layout ------------------------------------------------------

    def _make_key_bindings(self):
        from prompt_toolkit.key_binding import KeyBindings

        kb = KeyBindings()

        def scroll(amount: int):
            def handler(event):
                self.scroll = max(0, self.scroll + amount)
                self._invalidate()
            return handler

        @kb.add("j")
        @kb.add("down")
        def _(event):
            scroll(1)(event)

        @kb.add("k")
        @kb.add("up")
        def _(event):
            scroll(-1)(event)

        @kb.add("pagedown")
        def _(event):
            scroll(max(1, self._body_height() - 1))(event)

        @kb.add("pageup")
        def _(event):
            scroll(-max(1, self._body_height() - 1))(event)

        @kb.add("g")
        def _(event):
            self.scroll = 0
            self._invalidate()

        @kb.add("G")
        def _(event):
            self.scroll = 10 ** 9
            self._invalidate()

        @kb.add("r")
        def _(event):
            try:
                self.refresh()
            except Exception:
                pass
            self._invalidate()

        @kb.add("space")
        def _(event):
            self._toggle_pause()

        @kb.add("q")
        @kb.add("escape")
        def _(event):
            self.hide()

        for index, tab in enumerate(self.TABS, 1):
            @kb.add(str(index))
            def _(event, tab=tab):
                self._set_tab(tab)

        @kb.add("tab")
        def _(event):
            self._cycle_tab(1)

        @kb.add("s-tab")
        def _(event):
            self._cycle_tab(-1)

        return kb

    def install(self) -> bool:
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.layout.containers import (
            ConditionalContainer, Float, FloatContainer, Window,
        )
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.layout.dimension import Dimension

        if self._float is not None:
            return True
        self._key_bindings = self._make_key_bindings()
        self._control = FormattedTextControl(
            self.render_text, focusable=True, show_cursor=False,
            key_bindings=self._key_bindings,
        )
        self._window = Window(
            self._control,
            width=lambda: Dimension.exact(self._window_width()),
            height=lambda: Dimension.exact(self._window_height()),
            wrap_lines=False,
        )
        self._float = Float(
            ConditionalContainer(self._window, filter=Condition(lambda: self.visible)),
            top=1,
            left=1,
            width=lambda: self._window_width(),
            height=lambda: self._window_height(),
            z_index=20,
        )
        containers = [c for c in self._repl.app.layout.walk() if isinstance(c, FloatContainer)]
        if not containers:
            return False
        containers[0].floats.append(self._float)
        self._float_container = containers[0]
        return True

    def close(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.2)
        self._thread = None
        if self.visible:
            self._focus_prompt()
        self.visible = False
