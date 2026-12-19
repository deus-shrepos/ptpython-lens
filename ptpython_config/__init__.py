"""ptpython-lens: graphical debugging and tracing for ptpython.

The interesting entry points are:

    from ptpython_config.trace_session import TraceSession
    from ptpython_config.trace_recorder import TraceSettings, Tracer

or, at a ptpython prompt installed by install.sh / install.ps1, the ``tracing``
object and ``lens`` session the configuration exposes, plus F5 for the
floating live runtime window.  The CLI entry point is ``ptlens``.
"""

__version__ = "0.13.0"

__all__ = [
    "__version__", "TraceSession", "TraceSettings", "Tracer", "TraceViewer",
    "ExceptionViewer", "LiveInspector", "LiveSnapshot", "collect_snapshot",
    "launch_shell",
]


def __getattr__(name):
    if name == "TraceSession":
        from .trace_session import TraceSession
        return TraceSession
    if name in ("TraceSettings", "Tracer"):
        from . import trace_recorder
        return getattr(trace_recorder, name)
    if name == "TraceViewer":
        from .trace_viewer import TraceViewer
        return TraceViewer
    if name == "ExceptionViewer":
        from .exception_viewer import ExceptionViewer
        return ExceptionViewer
    if name in ("LiveInspector", "LiveSnapshot", "collect_snapshot"):
        from . import trace_live
        return getattr(trace_live, name)
    if name == "launch_shell":
        from .trace_shell import launch_shell
        return launch_shell
    raise AttributeError(name)
