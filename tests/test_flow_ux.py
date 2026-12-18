"""Flow readability: visibility status, waiting details and learning aids."""

from __future__ import annotations

import re

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input

from conftest import needs_312

pytestmark = needs_312


def make_viewer(viewer, recorder, trace, input_, screen):
    return viewer.TraceViewer(trace, settings=recorder.TraceSettings(),
                              input=input_, output=screen)


def flow_view(viewer, recorder, trace, input_, screen):
    v = make_viewer(viewer, recorder, trace, input_, screen)
    v._activate_view("flow")
    v._apply_filter()
    return v


def test_flow_status_explains_rows_and_hidden_filters(record, kernel_ns, viewer,
                                                      recorder, screen):
    settings = dict(c_calls=True, lines=True, watchpoints=["task.state"])
    _, trace = record("Kernel().run(main())", kernel_ns, **settings)
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        text = "".join(text for _, text in v._flow_diagram())
    assert re.search(r"rows \d+/\d+", text)
    assert "changes" in text
    assert "hidden:" in text
    assert "trivial returns (r)" in text
    assert "non-change lines (s)" in text
    assert "▶ receiver" in text
    assert "▸" in text, "the selected row has a visible marker"


def test_flow_guide_has_a_flow_section(record, kernel_ns, viewer, recorder, screen):
    _, trace = record("Kernel().run(main())", kernel_ns)
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        text = "".join(text for line in v._help_lines() for _, text in line)
    assert "Flow at a glance" in text
    assert "h/l or [ ] lifeline" in text
    assert "▸ marks the selected row" in text
    assert "turn separator" in text
    assert "Replaying a trace" in text
    assert "P starts a replay" in text


def test_flow_state_pane_names_what_a_suspended_lifeline_waits_for(
        record, kernel_ns, viewer, recorder, screen):
    _, trace = record("Kernel().run(main())", kernel_ns)
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        found = False
        for cursor, event_index in enumerate(v.flow_ids):
            event = trace.events[event_index]
            row = v.flow_rows[event_index]
            if row.kind != "yield" or row.src < 0 or event.value in ("", "None"):
                continue
            v.flow_cursor = cursor
            v.flow_lane = row.src
            text = "".join(text for _, text in v._flow_state_pane())
            if "waiting on" in text:
                assert "suspended" in text
                found = True
                break
        assert found, "the kernel trace should contain a suspended coroutine"


def test_flow_footer_mentions_lifeline_navigation(record, kernel_ns, viewer,
                                                  recorder, screen, monkeypatch):
    _, trace = record("Kernel().run(main())", kernel_ns)
    with create_pipe_input() as inp:
        v = flow_view(viewer, recorder, trace, inp, screen)
        monkeypatch.setattr(v, "_size", lambda: Size(rows=40, columns=80))
        footer = "".join(text for _, text in v._footer())
    assert "h/l or [ ]" in footer
    assert "? guide" in footer
    assert len(footer) <= 80
