"""Lookups the AI asks for. No widgets here.

The prompt holds an overview of the loaded data (variations, recipes, statistics per variation
and the feature catalog). For anything else the model writes a fenced ```query block with one
JSON object (a QuerySpec): which table, which values, grouped by which features or columns,
filtered how. The app runs it with pandas on the tables already loaded and sends the result
table back; the model then answers. A query can only name a loaded table, its columns, the
sample columns, the feature ids and a fixed set of statistics: it reaches nothing outside the
loaded data, and nothing the model writes is run.
"""

import json
import logging
import re
from typing import Literal

import data_manager
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

QUERY_BLOCK = re.compile(r"```query[ \t]*\r?\n(.*?)```", re.DOTALL)
# A result longer than this is cut (the model can narrow the query down).
MAX_RESULT_ROWS = 60
STATS = ("count", "median", "mean", "min", "max", "std")
SAMPLE_COLUMNS = ("sample_id", "batch", "variation", "recipe", "description")


class QueryError(ValueError):
    """A query the app cannot answer; the message says why, in words for the model."""


class QuerySpec(BaseModel):
    """One lookup: which table, what to summarise, grouped and filtered by what."""

    model_config = ConfigDict(extra="forbid")

    table: Literal["jv", "eqe", "mppt", "samples"]
    values: list[str] = Field(default_factory=list, max_length=8)
    group_by: list[str] = Field(default_factory=list, max_length=4)
    where: dict[str, list[str | float | int | bool]] = Field(default_factory=dict)
    stats: list[Literal["count", "median", "mean", "min", "max", "std"]] = Field(
        default_factory=lambda: ["count", "median", "max"], min_length=1
    )
    best_cycle: bool = True
    include_excluded: bool = False


def extract_query_specs(text: str) -> tuple[str, list[QuerySpec], list[str]]:
    """(text without the query blocks, valid specs in order, one message per invalid block)."""
    specs, errors = [], []
    for number, match in enumerate(QUERY_BLOCK.finditer(text or ""), start=1):
        try:
            specs.append(QuerySpec.model_validate(json.loads(match.group(1))))
        except (json.JSONDecodeError, ValidationError) as exc:
            errors.append(f"query block {number} could not be read: {_short_error(exc)}")
    return QUERY_BLOCK.sub("", text or "").strip(), specs, errors


def _short_error(exc) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
    return str(exc)


def table_columns(dataset) -> dict[str, list[str]]:
    """The own columns of each loaded table a query can name (sample columns and feature ids
    come on top)."""
    return dataset.plot_columns()


def _example_feature(dataset) -> str:
    """A feature id for the example in the prompt: preferably a tool or machine that differs."""
    catalog = dataset.catalog
    if catalog.empty:
        return "F1"
    varying = catalog[catalog["values"].str.contains(r"\), ", regex=True)]
    for frame in (varying, catalog):
        tools = frame[frame["parameter"].str.contains("Tool|machine|name", case=False)]
        if not tools.empty:
            return str(tools.iloc[0]["feature"])
    return str((varying if not varying.empty else catalog).iloc[0]["feature"])


def query_help(dataset) -> str:
    """How to look data up, for the system prompt."""
    feature = _example_feature(dataset)
    columns = "\n".join(
        f"- {table}: " + ", ".join(cols) for table, cols in table_columns(dataset).items()
    )
    return (
        "The DATASET is an overview. For anything it does not show (single samples, pixels, "
        "cycles, EQE or MPPT measurements, or results grouped by any feature from `catalog`, "
        "e.g. the machine used for one layer), write a message that holds only fenced code "
        "blocks with the language `query`, each with ONE JSON object. The app runs them on the "
        "loaded data and replies with the result tables; then answer the user from them. "
        f"Example: PCE grouped by feature {feature}, reverse scans:\n"
        "```query\n"
        f'{{"table": "jv", "values": ["pce"], "group_by": ["{feature}"], '
        '"where": {"direction": ["reverse"]}}\n'
        "```\n"
        "Fields: table (jv, eqe, mppt, or samples: one row per sample), values (number columns "
        "to summarise; leave empty to count), group_by (up to 4 of: feature ids from `catalog`, "
        "variation, recipe, batch, sample_id, or columns of the table), where (column or "
        f"feature id -> list of values to keep), stats (any of {', '.join(STATS)}; default "
        "count, median, max), best_cycle (jv only, default true: each pixel's best cycle as in "
        "JV-Analysis; false keeps every cycle, e.g. to compare cycles), include_excluded (jv "
        "only, default false: curves failing the filter are left out; light curves only unless "
        "`where` names illumination). Every table also has the columns "
        f"{', '.join(SAMPLE_COLUMNS)} and all feature ids. The tables' own columns:\n{columns}"
    )


def _frame_for(spec: QuerySpec, dataset) -> tuple[pd.DataFrame, list[str]]:
    frame = dataset.frame(spec.table)
    if frame.empty:
        raise QueryError(f"no {spec.table} data was loaded")
    notes = []
    if spec.table == "jv":
        if "illumination" not in spec.where:
            frame = frame[frame["illumination"] == "light"]
        if not spec.include_excluded:
            frame = frame[frame["excluded"].map(data_manager._empty_value)]
        if spec.best_cycle and not frame["cycle"].map(data_manager._empty_value).all():
            frame = data_manager.best_cycle(frame)
            notes.append("each pixel's best cycle")
        notes.append("curves failing the filter left out" if not spec.include_excluded else "")
    return frame, [n for n in notes if n]


def _check_columns(spec: QuerySpec, frame: pd.DataFrame, dataset):
    named = [*spec.values, *spec.group_by, *spec.where]
    missing = [c for c in dict.fromkeys(named) if c not in frame.columns]
    if missing:
        own = ", ".join(table_columns(dataset).get(spec.table, []))
        raise QueryError(
            f"table {spec.table} has no column {', '.join(repr(c) for c in missing)}. It has: "
            f"{own}, {', '.join(SAMPLE_COLUMNS)} and the feature ids F1 to "
            f"F{len(dataset.catalog)}"
        )


def _filtered(spec: QuerySpec, frame: pd.DataFrame) -> pd.DataFrame:
    for column, wanted in spec.where.items():
        keep = {data_manager._format_value(v) for v in wanted}
        frame = frame[frame[column].map(data_manager._format_value).isin(keep)]
    return frame


def run_query(spec: QuerySpec, dataset) -> tuple[pd.DataFrame, list[str]]:
    """(result table, notes). Raises QueryError when the query cannot be answered."""
    frame, notes = _frame_for(spec, dataset)
    _check_columns(spec, frame, dataset)
    frame = _filtered(spec, frame)
    if frame.empty:
        raise QueryError("no rows are left after the filters in `where`")
    groups = frame.groupby(spec.group_by, dropna=False, sort=False) if spec.group_by else None
    parts = groups if groups is not None else [((), frame)]
    rows = []
    for key, group in parts:
        key = key if isinstance(key, tuple) else (key,)
        row = dict(zip(spec.group_by, key))
        row["samples"] = group["sample_id"].nunique()
        row["rows"] = len(group)
        for column in spec.values:
            numbers = pd.to_numeric(group[column], errors="coerce")
            for stat in spec.stats:
                row[f"{column}_{stat}"] = (
                    int(numbers.count()) if stat == "count" else getattr(numbers, stat)()
                )
        rows.append(row)
    result = pd.DataFrame(rows)
    if spec.group_by:
        order = sorted(
            range(len(result)),
            key=lambda i: [
                data_manager._natural_key(data_manager._format_value(result.iloc[i][c]))
                for c in spec.group_by
            ],
        )
        result = result.iloc[order].reset_index(drop=True)
    labels = dataset.feature_labels
    result = result.rename(columns={c: labels[c] for c in spec.group_by if c in labels})
    if len(result) > MAX_RESULT_ROWS:
        notes.append(f"only the first {MAX_RESULT_ROWS} of {len(result)} groups are shown")
        result = result.head(MAX_RESULT_ROWS)
    return result, notes


def _describe(spec: QuerySpec) -> str:
    return json.dumps(spec.model_dump(exclude_defaults=True), ensure_ascii=False)


def lookup(text: str, dataset) -> tuple[str, list[dict]] | None:
    """Run the query blocks in a model message. None when it has none; else (the message that
    goes back to the model, one entry per query for the chat: query, table or error)."""
    _rest, specs, errors = extract_query_specs(text)
    if not specs and not errors:
        return None
    parts, shown = [], []
    for number, spec in enumerate(specs, start=1):
        try:
            result, notes = run_query(spec, dataset)
        except QueryError as exc:
            parts.append(f"Query {number} {_describe(spec)} failed: {exc}")
            shown.append({"query": _describe(spec), "table": None, "error": str(exc)})
            continue
        note = f" ({'; '.join(notes)})" if notes else ""
        parts.append(
            f"Result of query {number} {_describe(spec)}{note}:\n"
            + data_manager._csv(result).strip()
        )
        shown.append({"query": _describe(spec), "table": result, "error": "", "notes": notes})
    for error in errors:
        parts.append(f"A {error}.")
        shown.append({"query": "", "table": None, "error": error})
    parts.append(
        "Answer the user's question from these results now, or send corrected queries if "
        "something failed or is missing."
    )
    return "\n\n".join(parts), shown
