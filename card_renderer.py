"""Render the readable parts of Cowork Adaptive Cards in a terminal."""

from __future__ import annotations

import math
from urllib.parse import urlsplit

from rich.console import Group
from rich.markdown import Markdown
from rich.panel import Panel
from rich.rule import Rule
from rich.style import Style
from rich.table import Table
from rich.text import Text


def _warning(message: str) -> Text:
    return Text(f"[{message}]", style="yellow")


def _unsupported_marker() -> Text:
    return Text.assemble(("!", "bold #ffa500"))


def _style(element: dict) -> str:
    styles = []
    if str(element.get("weight", "")).lower() in {"bold", "bolder"}:
        styles.append("bold")
    if str(element.get("size", "")).lower() in {"large", "extralarge"}:
        styles.append("bold")
    if element.get("isSubtle"):
        styles.append("dim")
    if element.get("italic"):
        styles.append("italic")
    if element.get("strikethrough"):
        styles.append("strike")
    return " ".join(styles) or "none"


def _http_url(value: object) -> str | None:
    if not isinstance(value, str) or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme in {"http", "https"} and parsed.hostname:
            return value
    except ValueError:
        pass
    return None


def _actions(element: dict, key: str = "actions") -> list:
    actions = element.get(key, [])
    if not isinstance(actions, list):
        return [_warning("Invalid card actions; open in the browser")]
    return [
        part for action in actions
        if not isinstance(action, dict) or action.get("isVisible") is not False
        for part in _action(action)
    ]


def _action(action: object) -> list:
    if not isinstance(action, dict):
        return [_unsupported_marker()]
    kind = action.get("type")
    title = action.get("title")
    if not isinstance(title, str) or not title:
        title = "Open" if kind == "Action.OpenUrl" else str(kind or "Action")
    if kind == "Action.OpenUrl":
        url = _http_url(action.get("url"))
        if url:
            line = Text(f"{title}: ")
            line.append(url, style=Style(link=url, underline=True))
            return [line]
        value = action.get("url")
        label = f"{title}: {value}" if isinstance(value, str) and value else title
        return [Text.assemble(_unsupported_marker(), f" {label}")]
    if kind == "Action.ShowCard" and isinstance(action.get("card"), dict):
        return [Text(title, style="bold"), *_card_content(action["card"])]
    return [Text.assemble(_unsupported_marker(), f" {title}")]


def _children(element: dict, key: str) -> list:
    children = element.get(key, [])
    if not isinstance(children, list):
        return [_warning(f"Invalid card {key}; open in the browser")]
    rendered = []
    for child in children:
        if not isinstance(child, dict):
            rendered.append(_unsupported_marker())
            if isinstance(child, str):
                rendered.append(Text(child))
            continue
        if child.get("isVisible") is False:
            continue
        if child.get("separator") is True:
            rendered.append(Rule(style="dim"))
        rendered.extend(_element(child))
    return rendered


def _unsupported(element: dict) -> list:
    rendered = [_unsupported_marker()]
    for key in ("text", "title", "value", "label", "placeholder", "altText"):
        value = element.get(key)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool) and value != "":
            rendered.append(Text(str(value)))
    for key in ("items", "columns", "body", "children", "facts", "choices", "inlines", "rows", "cells"):
        if key in element:
            rendered.extend(_children(element, key))
    return rendered


def _rich_text(element: dict) -> list:
    inlines = element.get("inlines")
    if not isinstance(inlines, list):
        return _unsupported(element)
    text = Text()
    warnings = []
    for inline in inlines:
        if isinstance(inline, str):
            text.append(inline)
            continue
        if not isinstance(inline, dict) or inline.get("type") != "TextRun" or not isinstance(inline.get("text"), str):
            if isinstance(inline, dict):
                warnings.extend(_unsupported(inline))
            else:
                warnings.append(_unsupported_marker())
            continue
        style = Style.parse(_style(inline))
        action = inline.get("selectAction")
        if isinstance(action, dict) and action.get("type") == "Action.OpenUrl":
            url = _http_url(action.get("url"))
            if url:
                style += Style(link=url, underline=True)
            else:
                warnings.append(_unsupported_marker())
        elif action is not None:
            warnings.extend(_action(action))
        text.append(inline["text"], style=style)
    return [text, *warnings]


def _columns(element: dict) -> list:
    columns = element.get("columns")
    if not isinstance(columns, list) or not columns:
        return _unsupported(element)
    columns = [
        column for column in columns
        if not isinstance(column, dict) or column.get("isVisible") is not False
    ]
    if not columns:
        return []
    table = Table.grid(padding=(0, 1), expand=True)
    cells = []
    for column in columns:
        if not isinstance(column, dict):
            table.add_column(ratio=1)
            cells.append(_unsupported_marker())
            continue
        width = column.get("width")
        if isinstance(width, int) and not isinstance(width, bool):
            ratio = max(1, min(width, 100))
        elif isinstance(width, float) and math.isfinite(width):
            ratio = max(1, min(int(width), 100))
        else:
            ratio = 1 if width == "auto" else 3
        alignment = str(column.get("horizontalAlignment", "left")).lower()
        table.add_column(ratio=ratio, justify=alignment if alignment in {"left", "center", "right"} else "left")
        content = _children(column, "items")
        if column.get("selectAction") is not None:
            content.extend(_action(column["selectAction"]))
        cells.append(Group(*content) if content else Text(""))
    table.add_row(*cells)
    return [table]


def _facts(element: dict) -> list:
    facts = element.get("facts")
    if not isinstance(facts, list):
        return _unsupported(element)
    table = Table.grid(padding=(0, 1), expand=True)
    table.add_column(style="bold", ratio=1)
    table.add_column(ratio=3)
    for fact in facts:
        if not isinstance(fact, dict) or not isinstance(fact.get("title"), str) or not isinstance(fact.get("value"), str):
            return _unsupported(element)
        table.add_row(Text(fact["title"]), Markdown(fact["value"]))
    return [table]


def _table(element: dict) -> list:
    rows = element.get("rows")
    if not isinstance(rows, list) or not rows or any(
        not isinstance(row, dict) or not isinstance(row.get("cells"), list) for row in rows
    ):
        return _unsupported(element)
    column_count = max(len(row["cells"]) for row in rows)
    if not column_count:
        return _unsupported(element)
    table = Table.grid(padding=(0, 1), expand=True)
    for _ in range(column_count):
        table.add_column(ratio=1)
    for row in rows:
        cells = []
        for cell in row["cells"]:
            content = _children(cell, "items") if isinstance(cell, dict) else [_unsupported_marker()]
            cells.append(Group(*content) if content else Text(""))
        table.add_row(*cells, *(Text("") for _ in range(column_count - len(cells))))
    return [table]


def _element(element: dict) -> list:
    kind = element.get("type")
    if kind == "TextBlock" and isinstance(element.get("text"), str):
        rendered = [Markdown(element["text"], style=_style(element))]
    elif kind == "RichTextBlock":
        rendered = _rich_text(element)
    elif kind in {"Container", "Column", "TableCell"}:
        rendered = _children(element, "items")
    elif kind == "ColumnSet":
        rendered = _columns(element)
    elif kind == "FactSet":
        rendered = _facts(element)
    elif kind == "Table":
        rendered = _table(element)
    elif kind == "ImageSet":
        rendered = _children(element, "images")
    elif kind == "Image":
        alt = element.get("altText")
        rendered = [Text(f"[Image: {alt}]" if isinstance(alt, str) and alt else "[Image]", style="dim")]
    elif kind == "ActionSet":
        rendered = _actions(element)
    else:
        rendered = _unsupported(element)
    if element.get("selectAction") is not None:
        rendered.extend(_action(element["selectAction"]))
    return rendered


def _card_content(card: dict) -> list:
    if card.get("type", "AdaptiveCard") != "AdaptiveCard":
        return _unsupported(card)
    content = _children(card, "body") + _actions(card)
    if not content:
        fallback = card.get("fallbackText")
        content = [Text(fallback)] if isinstance(fallback, str) and fallback else [
            _warning("Empty or unsupported Cowork card; open in the browser")
        ]
    return content


def render_card(card: object) -> Panel:
    content = _card_content(card) if isinstance(card, dict) else [
        _warning("Invalid Cowork card; open in the browser")
    ]
    return Panel(Group(*content), border_style="dim", padding=(0, 1))
