"""Guide, view chooser and responsive viewer chrome."""

from __future__ import annotations

from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input

from conftest import needs_312

pytestmark = needs_312


def make_viewer(viewer, recorder, trace, inp, screen):
    return viewer.TraceViewer(trace, settings=recorder.TraceSettings(),
                              input=inp, output=screen)


def test_guide_explains_views_and_scrolls(record, viewer, recorder, screen):
    _, trace = record("1 + 1", {"__name__": "__main__"})
    with create_pipe_input() as inp:
        v = make_viewer(viewer, recorder, trace, inp, screen)
        v.show_help = True
        first_page = "".join(text for _, text in v._single_pane())
        assert "Guide: understanding a trace" in first_page
        assert "Choose a view by the question" in first_page
        lines = v._help_lines()
        text = "".join(text for line in lines for _, text in line)
        assert "Glossary" in text and "C stacks" in text
        assert len(lines) > v._body_height(), "the guide must be longer than one page"
        v.help_top = 10
        v._single_pane()
        assert v.help_top == 10


def test_help_keys_scroll_and_close(record, viewer, recorder, screen):
    _, trace = record("1 + 1", {"__name__": "__main__"})
    with create_pipe_input() as inp:
        v = make_viewer(viewer, recorder, trace, inp, screen)
        inp.send_text("?jj?q")
        v.app.run(handle_sigint=False)
    assert not v.show_help
    assert v.help_top == 2


def test_view_menu_chooses_a_view(record, viewer, recorder, screen):
    _, trace = record("1 + 1", {"__name__": "__main__"})
    with create_pipe_input() as inp:
        v = make_viewer(viewer, recorder, trace, inp, screen)
        inp.send_text("Vj\rq")
        v.app.run(handle_sigint=False)
    assert v.view == "tree"


def test_narrow_header_and_footer_stay_readable(record, viewer, recorder, screen, monkeypatch):
    _, trace = record("1 + 1", {"__name__": "__main__"})
    with create_pipe_input() as inp:
        v = make_viewer(viewer, recorder, trace, inp, screen)
        monkeypatch.setattr(v, "_size", lambda: Size(rows=40, columns=70))
        header = "".join(text for _, text in v._header())
        footer = "".join(text for _, text in v._footer())
    assert "V views" in header
    assert "Profile" not in header, "the full tab bar is dropped on a narrow screen"
    assert "? guide" in footer
    assert len(footer) <= 70


def test_view_menu_renders_all_views(record, viewer, recorder, screen):
    _, trace = record("1 + 1", {"__name__": "__main__"})
    with create_pipe_input() as inp:
        v = make_viewer(viewer, recorder, trace, inp, screen)
        v.show_views = True
        text = "".join(text for _, text in v._single_pane())
    for name in viewer.VIEWS:
        assert viewer.VIEW_TITLES.get(name, name.capitalize()) in text
    assert "Enter opens" in text
