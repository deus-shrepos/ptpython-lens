"""Python source highlighting shared by the trace and exception viewers.

Pygments is optional: without it the viewers still render plain text, just
without colours.  Styles are prompt_toolkit style class names.
"""

from __future__ import annotations

try:
    from pygments import lex
    from pygments.lexers import PythonLexer
    from pygments.token import Token
except Exception:  # pragma: no cover - Pygments is normally installed with ptpython
    lex = None
    PythonLexer = None
    Token = None

__all__ = ["lex_lines", "line_tokens", "style_for", "SOURCE_STYLES"]

SOURCE_STYLES = {
    "syn.keyword": "#ff79c6",
    "syn.builtin": "#8be9fd",
    "syn.def": "#50fa7b",
    "syn.string": "#f1fa8c",
    "syn.number": "#bd93f9",
    "syn.comment": "#6272a4",
    "syn.operator": "#ffb86b",
    "syn.decorator": "#ffb86b",
    "syn.class": "#8be9fd",
    "syn.self": "#f8f8f2 italic",
    "syn.const": "#bd93f9",
}


def style_for(token) -> str:
    """Map a Pygments token to one of the viewer's class names."""
    if Token is None or token is None:
        return ""
    if token in Token.Keyword:
        return "class:syn.keyword"
    if token in Token.Name.Builtin:
        return "class:syn.builtin"
    if token in Token.Name.Function:
        return "class:syn.def"
    if token in Token.Name.Class:
        return "class:syn.class"
    if token in Token.Name.Decorator:
        return "class:syn.decorator"
    if token in Token.Literal.String:
        return "class:syn.string"
    if token in Token.Literal.Number:
        return "class:syn.number"
    if token in Token.Comment:
        return "class:syn.comment"
    if token in Token.Operator:
        return "class:syn.operator"
    return ""


def lex_lines(source: str) -> list[list[tuple[str, str]]]:
    """Lex source into one list of (style, text) fragments per line."""
    if lex is None:
        return [[("", line)] for line in source.splitlines()]
    try:
        out: list[list[tuple[str, str]]] = [[]]
        for token, text in lex(source, PythonLexer()):
            style = style_for(token)
            pieces = text.split("\n")
            for i, piece in enumerate(pieces):
                if piece:
                    out[-1].append((style, piece))
                if i < len(pieces) - 1:
                    out.append([])
        return out
    except Exception:
        return [[("", line)] for line in source.splitlines()]


def line_tokens(source: str, line_no: int) -> list[tuple[str, str]]:
    """Highlight just one 1-based line (falls back to plain text)."""
    if line_no <= 0:
        return []
    lines = lex_lines(source)
    if line_no <= len(lines):
        return lines[line_no - 1]
    return []
