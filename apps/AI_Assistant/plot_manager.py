"""Charts the AI asks for. No widgets here.

The KIT-hosted models cannot run code. To show a chart a model writes a fenced ```plot block
with one JSON object (a PlotSpec); this module takes those blocks out of the reply, checks them
and draws them with plotly from the tables the user loaded. A spec can only name a loaded table,
its columns and a fixed set of chart kinds, so nothing the model writes is ever executed.
"""

import json
import logging
import re
from typing import Literal

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

PLOT_BLOCK = re.compile(r"```plot[ \t]*\r?\n(.*?)```", re.DOTALL)
PLOT_HEIGHT = 460
# A chart needs no more categories than this on one axis to stay readable.
MAX_FILTER_VALUES = 200

CHART_KINDS = ("box", "violin", "strip", "scatter", "bar", "histogram", "line")
AGGREGATES = ("none", "mean", "median", "max", "min", "count")


class PlotSpecError(ValueError):
    """A plot block the app cannot draw; the message says why, in words for the user."""


class PlotSpec(BaseModel):
    """One chart: which table, which kind, which columns."""

    model_config = ConfigDict(extra="forbid")

    table: Literal["jv", "eqe", "mppt", "samples"]
    kind: Literal["box", "violin", "strip", "scatter", "bar", "histogram", "line"]
    x: str | None = None
    y: str | None = None
    color: str | None = None
    aggregate: Literal["none", "mean", "median", "max", "min", "count"] = "none"
    filters: dict[str, list[str | float | int | bool]] = Field(default_factory=dict)
    title: str = Field(default="", max_length=200)
    log_y: bool = False


def spec_help(plot_columns: dict[str, list[str]]) -> str:
    """How to ask for a chart, for the system prompt."""
    columns = "\n".join(f"- {table}: " + ", ".join(cols) for table, cols in plot_columns.items())
    return (
        "To show a chart, write a fenced code block with the language `plot` that holds ONE "
        "JSON object, for example:\n"
        "```plot\n"
        '{"table": "jv", "kind": "box", "x": "variation", "y": "pce", '
        '"color": "direction", "filters": {"illumination": ["light"]}, '
        '"title": "PCE per variation"}\n'
        "```\n"
        f"Fields: table (one of {', '.join(plot_columns) or 'none loaded'}), kind (one of "
        f"{', '.join(CHART_KINDS)}), x, y, color (columns of that table, the sample columns "
        "variation, recipe, batch, sample_id, or feature ids from `catalog`), aggregate "
        f"(one of {', '.join(AGGREGATES)}; for bar charts: y per x), filters (column -> list of "
        "values to keep), title, log_y (true/false). A jv chart shows the light curves that "
        "pass the filter, each pixel's best cycle. The app draws the chart below your text; "
        "you cannot run code and do not see the chart. The tables' own columns:\n"
        f"{columns}"
    )


def extract_plot_specs(text: str) -> tuple[str, list[PlotSpec], list[str]]:
    """(text without the plot blocks, valid specs in order, one message per invalid block)."""
    specs, errors = [], []
    for number, match in enumerate(PLOT_BLOCK.finditer(text), start=1):
        try:
            specs.append(PlotSpec.model_validate(json.loads(match.group(1))))
        except (json.JSONDecodeError, ValidationError) as exc:
            errors.append(f"Chart {number} could not be read: {_short_error(exc)}")
    return PLOT_BLOCK.sub("", text).strip(), specs, errors


# Blocks for the app, not for the reader: charts and lookups (query_manager).
_APP_BLOCK = re.compile(r"```(?:plot|query)[ \t]*\r?\n.*?```", re.DOTALL)
_APP_BLOCK_START = re.compile(r"```(?:plot|query)\b")


def streaming_text(text: str) -> str:
    """What to show of an answer that is still coming in: without its complete chart and lookup
    blocks and without such a block that has begun but not yet ended."""
    shown = _APP_BLOCK.sub("", text or "").strip()
    start = _APP_BLOCK_START.search(shown)
    return shown[: start.start()].rstrip() if start else shown


def _short_error(exc) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
    return str(exc)


def _check_columns(spec: PlotSpec, frame: pd.DataFrame):
    named = [c for c in (spec.x, spec.y, spec.color, *spec.filters) if c]
    missing = [c for c in named if c not in frame.columns]
    if missing:
        raise PlotSpecError(
            f"table {spec.table} has no column {', '.join(repr(c) for c in missing)}"
        )
    needs_y = spec.aggregate != "count"
    if spec.kind in ("scatter", "line", "bar") and (not spec.x or (needs_y and not spec.y)):
        raise PlotSpecError(f"a {spec.kind} chart needs x and y")
    if spec.kind in ("box", "violin", "strip") and not spec.y:
        raise PlotSpecError(f"a {spec.kind} chart needs y")
    if spec.kind == "histogram" and not (spec.x or spec.y):
        raise PlotSpecError("a histogram needs x")


def _apply_filters(spec: PlotSpec, frame: pd.DataFrame) -> pd.DataFrame:
    for column, values in spec.filters.items():
        wanted = {str(v) for v in values[:MAX_FILTER_VALUES]}
        frame = frame[frame[column].astype(str).isin(wanted)]
    return frame


def _aggregate(spec: PlotSpec, frame: pd.DataFrame) -> pd.DataFrame:
    keys = [c for c in (spec.x, spec.color) if c]
    if spec.aggregate == "count":
        return frame.groupby(keys, dropna=False).size().reset_index(name="count")
    numeric = pd.to_numeric(frame[spec.y], errors="coerce")
    grouped = frame.assign(**{spec.y: numeric}).groupby(keys, dropna=False)[spec.y]
    return grouped.agg(spec.aggregate).reset_index()


def build_figure(spec: PlotSpec, frame: pd.DataFrame, labels=None) -> go.Figure:
    """The chart `spec` asks for, drawn from `frame` (the table it names, already joined with
    the samples and their features). labels: axis and legend titles for column names (feature
    ids). Raises PlotSpecError when it cannot be drawn."""
    if frame.empty:
        raise PlotSpecError(f"table {spec.table} was not loaded")
    _check_columns(spec, frame)
    data = _apply_filters(spec, frame)
    if data.empty:
        raise PlotSpecError("no rows are left after the filters")

    y = spec.y
    if spec.aggregate != "none" and spec.kind in ("bar", "line", "scatter"):
        data = _aggregate(spec, data)
        y = "count" if spec.aggregate == "count" else spec.y
    common = {"color": spec.color, "title": spec.title or None}
    used = {c for c in (spec.x, y, spec.color) if c}
    if labels and used & set(labels):
        common["labels"] = {c: labels[c] for c in used if c in labels}
    if spec.color:
        data = data.assign(**{spec.color: data[spec.color].astype(str)})

    if spec.kind == "box":
        fig = px.box(data, x=spec.x, y=y, points="all", **common)
    elif spec.kind == "violin":
        fig = px.violin(data, x=spec.x, y=y, box=True, points="all", **common)
    elif spec.kind == "strip":
        fig = px.strip(data, x=spec.x, y=y, **common)
    elif spec.kind == "scatter":
        hover = ["sample_id"] if "sample_id" in data.columns else None
        fig = px.scatter(data, x=spec.x, y=y, hover_data=hover, **common)
    elif spec.kind == "bar":
        fig = px.bar(data, x=spec.x, y=y, barmode="group", **common)
    elif spec.kind == "line":
        fig = px.line(data.sort_values(spec.x), x=spec.x, y=y, markers=True, **common)
    else:
        fig = px.histogram(data, x=spec.x or y, **common)

    # No fixed width: the app fits the chart to the chat (gui_components.LAYOUT_SCRIPT).
    fig.update_layout(
        template="plotly_white", height=PLOT_HEIGHT, autosize=True, margin=dict(t=60, b=40)
    )
    if spec.log_y:
        fig.update_yaxes(type="log")
    return fig
