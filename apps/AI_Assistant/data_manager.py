"""Data side of the AI Assistant: load what NOMAD holds about the batches a user picked and turn
it into the tables the AI gets to see. No widgets here.

Loading follows the references, not the upload: the batch entries, their sample entries, the
entries the samples point to (substrates) and every entry that refers to a sample, of any type
and in any upload. Everything found is accounted for in `Dataset.coverage`: sent to the AI,
condensed (curves to their key numbers) or left out, with the reason.

The data is digested here, not left to the model. Every process parameter becomes a feature of
the samples (its role, i.e. layer type or step name, and its parameter), the same across
batches and plan positions, listed in a catalog; samples with the same features form a recipe,
and the names researchers gave form the variations; JV, EQE and MPPT statistics per variation
are computed. Every parameter has a readable name (the Excel column of
perotf_utils.process_specs) and the unit NOMAD stores it in (schema_units.json, made by
scripts/build_schema_units.py from the schema sources; the Excel label's unit is not always the
stored one). The prompt gets this overview only; query_manager answers the lookups the model
asks for on the full tables.

The AI never gets the NOMAD token or any other way to query NOMAD itself; every NOMAD request
goes through perotf_utils.api_calls with the user's own token, after the user clicked Load Data.
"""

import functools
import json
import logging
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
from pydantic import BaseModel, ValidationError, field_validator

from perotf_utils import api_calls, process_specs
from perotf_utils.config import ENTRY_TYPE_FAMILIES, ENTRY_TYPES
from perotf_utils.jv_naming import extract_px_and_cycle_info, extract_status_from_metadata

logger = logging.getLogger(__name__)

# Tables the model can look up and plot (each joined with the samples and their features).
PLOT_TABLES = ("jv", "eqe", "mppt", "samples")
MEASUREMENT_TABLES = ("jv", "eqe", "mppt")

# Units of the measurement columns (checked against the schema, see schema_units.json).
UNITS_NOTE = (
    "jv: pce in %, voc in V, jsc in mA/cm2 (positive), ff in %, vmpp in V, jmpp in mA/cm2 "
    "(positive), rs and rsh in Ohm*cm2, active_area in cm2, intensity in mW/cm2; one row per JV "
    "curve (cell and scan direction); pixel and cycle come from the file name (pxN, Cycle_M), "
    "status is a tag like L1 or D3 in the file name. "
    "eqe: bandgap_eqe and urbach_energy in eV, integrated_jsc in mA/cm2, voc_rad in V, "
    "light_bias in mW/cm2. "
    "mppt: one row per MPP tracking, duration in h, power density in mW/cm2 with the sign made "
    "positive, T80/T95/Ts80/Ts95 in h where a fit is stored."
)

# NOMAD requests: whole archives (data and metadata), a moderate page size because JV and
# MPPT entries carry their curves.
ARCHIVE_REQUIRED = {"metadata": "*", "data": "*"}
PAGE_SIZE = 50

# A list longer than this inside a process step is curve data, not a parameter.
MAX_PARAMETER_LIST = 20
# Process keys that identify or link an entry rather than describe the process.
_PROCESS_TOP_LEVEL_SKIP = {"samples", "positon_in_experimental_plan", "name", "lab_id"}
_LINK_PREFIXES = ("../uploads/", "#/", "/uploads/")
# Float format of every CSV the AI gets: 4 significant digits keep the text short.
CSV_FLOAT_FORMAT = "%.4g"
# A table cut shorter than this is left out instead (a few rows mislead more than none).
MIN_CUT_TABLE_CHARS = 400
# Markers in the prompt text when the data did not fit (the preview looks for them).
CUT_MARK = "cut off here"
LEFT_OUT_MARK = "left out, the prompt is too long"
LEFT_OUT_RESERVE = 200

SCHEMA_UNITS_PATH = Path(__file__).with_name("schema_units.json")
# Catalog types that describe no process step (the sample rows and the device stack).
_NOT_PROCESS_TYPES = {"Experiment Info", "Multijunction Info"}
_UNIT_IN_LABEL = re.compile(r"\s*\[[^\]]*\]")

# The groups every loaded entry falls into, in the order the coverage report lists them.
GROUP_LABELS = {
    "batch": "Batches",
    "sample": "Samples",
    "substrate": "Substrates",
    "process": "Process steps of the experiment plan",
    "process_unplanned": "Processes without a plan position",
    "jv": "JV measurements",
    "eqe": "EQE measurements",
    "mppt": "MPP trackings",
    "measurement_other": "Other measurements",
    "experiment": "Experiment entries",
    "other": "Other entries",
}
# Text values longer than this are cut in the overview tables (lookups see them whole).
MAX_CELL_TEXT = 40
# How many distinct values the catalog lists per feature before it summarises them.
CATALOG_TOP_VALUES = 5


def _noop(*_args):
    return None


def _to_float(value):
    """A finite float, or None for anything that is not a single number."""
    if value is None or isinstance(value, (bool, list, tuple, dict)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


# ---------------------------------------------------------------------------
# Loading from NOMAD
# ---------------------------------------------------------------------------


def _archives(url, token, query) -> list[dict]:
    found = api_calls.query_all(
        url,
        token,
        "entries/archive/query",
        {
            "owner": "visible",
            "query": query,
            "required": ARCHIVE_REQUIRED,
            "pagination": {"page_size": PAGE_SIZE},
        },
    )
    return [
        {
            "metadata": item["archive"].get("metadata") or {},
            "data": item["archive"].get("data") or {},
        }
        for item in found
        if isinstance(item.get("archive"), dict)
    ]


def _entry_id(entry) -> str:
    return str((entry.get("metadata") or {}).get("entry_id") or "")


def fetch_entries(url, token, batch_ids, progress=_noop) -> dict:
    """Everything NOMAD holds about the batches: {"batch_ids", "entries" [{metadata, data}]}.

    The batch entries, their sample entries, what the samples point to and every entry that
    refers to one of the samples, of any type and in any upload."""
    progress("Reading the batches ...")
    batches = _archives(
        url, token, {"results.eln.lab_ids:any": batch_ids, "entry_type": ENTRY_TYPES["batch"]}
    )
    sample_ids = sorted(
        {
            entity["lab_id"]
            for batch in batches
            for entity in batch["data"].get("entities") or []
            if isinstance(entity, dict) and entity.get("lab_id")
        }
    )
    if not sample_ids:
        raise LookupError("NOMAD returned no samples for the selected batches")
    progress(f"Reading {len(sample_ids)} samples ...")
    samples = _archives(url, token, {"results.eln.lab_ids:any": sample_ids})
    sample_entry_ids = [_entry_id(entry) for entry in samples if _entry_id(entry)]
    known = {_entry_id(entry) for entry in batches + samples}
    targets = sorted(
        {
            str(ref.get("target_entry_id"))
            for entry in samples
            for ref in entry["metadata"].get("entry_references") or []
            if isinstance(ref, dict) and ref.get("target_entry_id")
        }
        - known
    )
    pointed = _archives(url, token, {"entry_id:any": targets}) if targets else []
    progress("Reading every entry that refers to the samples ...")
    linked = (
        _archives(url, token, {"entry_references.target_entry_id:any": sample_entry_ids})
        if sample_entry_ids
        else []
    )
    entries = {}
    for entry in batches + samples + pointed + linked:
        entries.setdefault(_entry_id(entry) or f"unnamed-{len(entries)}", entry)
    return {"batch_ids": list(batch_ids), "entries": list(entries.values())}


# ---------------------------------------------------------------------------
# What an entry is
# ---------------------------------------------------------------------------


def entry_class(data, metadata) -> str:
    """The schema class of an entry (e.g. the spin coating class of one tool), or ""."""
    name = (metadata or {}).get("entry_type") or str((data or {}).get("m_def") or "")
    return name.rsplit(".", 1)[-1] if name else ""


def classify(entry) -> str:
    """The GROUP_LABELS key of one loaded entry."""
    metadata, data = entry.get("metadata") or {}, entry.get("data") or {}
    entry_type = metadata.get("entry_type") or ""
    definitions = {
        d.get("definition_qualified_name")
        for d in metadata.get("section_defs") or []
        if isinstance(d, dict)
    }
    for kind in ("jv", "eqe", "mppt"):
        if entry_type in ENTRY_TYPE_FAMILIES[kind]:
            return kind
    if ENTRY_TYPES["jv_baseclass"] in definitions:
        return "jv"
    if entry_type == ENTRY_TYPES["batch"]:
        return "batch"
    if entry_type == ENTRY_TYPES["sample"]:
        return "sample"
    if entry_type in ENTRY_TYPE_FAMILIES["substrate"]:
        return "substrate"
    if entry_type == ENTRY_TYPES["experiment"]:
        return "experiment"
    is_process = ENTRY_TYPES["base_process"] in definitions
    if "positon_in_experimental_plan" in data and data.get("samples"):
        if is_process or not definitions:
            return "process"
    if is_process:
        return "process_unplanned"
    if ENTRY_TYPES["base_measurement"] in definitions:
        return "measurement_other"
    return "other"


def count_fields(value) -> int:
    """Number of filled fields below a value (a list of numbers or text counts as one)."""
    if isinstance(value, dict):
        return sum(count_fields(v) for k, v in value.items() if not str(k).startswith("m_"))
    if isinstance(value, list):
        if value and all(isinstance(item, dict) for item in value):
            return sum(count_fields(item) for item in value)
        return 1 if value else 0
    return 0 if value is None or value == "" else 1


# ---------------------------------------------------------------------------
# Readable parameter names and units
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def _schema_classes() -> dict:
    try:
        return json.loads(SCHEMA_UNITS_PATH.read_text(encoding="utf-8"))["classes"]
    except (OSError, ValueError, KeyError) as exc:
        logger.warning("No schema units (%s): parameters are sent without units", exc)
        return {}


def _lookup(class_name, table, key, seen=None):
    """`key` in the units or subsections of a class or of one of its base classes."""
    seen = seen if seen is not None else set()
    if class_name in seen:
        return None
    seen.add(class_name)
    entry = _schema_classes().get(class_name) or {}
    if key in entry.get(table, {}):
        return entry[table][key]
    for base in entry.get("bases", []):
        found = _lookup(base, table, key, seen)
        if found is not None:
            return found
    return None


@functools.lru_cache(maxsize=1)
def _children() -> dict[str, list[str]]:
    children: dict[str, list[str]] = {}
    for name, entry in _schema_classes().items():
        for base in entry.get("bases", []):
            children.setdefault(base, []).append(name)
    return children


# Base sections nearly every class derives from: their subclasses say nothing about a field.
_GENERIC_CLASSES = {"ArchiveSection", "EntryData", "Entity", "Activity", "Process", "Measurement"}


def _find(class_name, table, key):
    """Like _lookup; when the class does not have `key`, the value its subclasses agree on. A
    subsection may hold a subclass of its declared section (an AntiSolventQuenching in the
    `quenching` slot declared as Quenching), whose fields the declared class lacks."""
    found = _lookup(class_name, table, key)
    if found is not None or class_name in _GENERIC_CLASSES:
        return found
    values, seen = set(), set()
    stack = list(_children().get(class_name, []))
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        entry = _schema_classes().get(name) or {}
        if key in entry.get(table, {}):
            values.add(entry[table][key])
        stack.extend(_children().get(name, []))
    return values.pop() if len(values) == 1 else None


def _pretty_unit(unit: str) -> str:
    return unit.replace(" ", "").replace("**", "^").replace("minute", "min")


@functools.lru_cache(maxsize=4096)
def schema_unit(class_name, path) -> str | None:
    """The unit NOMAD stores a parameter in, e.g. (<a spin coating class>, "annealing.time")
    -> "s"; None when the schema gives none or the path is not found."""
    segments = [s for s in re.findall(r"[^.\[\]]+", path or "") if not s.isdigit()]
    current = class_name
    for index, segment in enumerate(segments):
        if not current:
            return None
        if index == len(segments) - 1:
            unit = _find(current, "units", segment)
            return _pretty_unit(unit) if unit and unit != "?" else None
        current = _find(current, "subsections", segment)
    return None


def _path_string(path) -> str:
    text = ""
    for segment in path:
        text += f"[{segment}]" if isinstance(segment, int) else (f".{segment}" if text else segment)
    return text


@functools.lru_cache(maxsize=1)
def _catalog_labels() -> dict[str, dict[str, str]]:
    """{archive path: {process type: Excel column name without its unit}}."""
    index: dict[str, dict[str, str]] = {}
    for process_type, fields in process_specs.build_field_paths().items():
        if process_type in _NOT_PROCESS_TYPES:
            continue
        for excel_key, (paths, _unit_verified) in fields.items():
            label = _UNIT_IN_LABEL.sub("", excel_key).strip()
            for path in paths:
                index.setdefault(_path_string(path), {})[process_type] = label
    return index


def _letters(text) -> str:
    return re.sub(r"[^a-z]", "", str(text).lower())


def parameter_label(path, step_name="", class_name="") -> str:
    """Readable name of a process parameter with the unit NOMAD stores it in, e.g.
    "Annealing time [s]"; the archive path itself when the catalog has no name for it."""
    candidates = _catalog_labels().get(path, {})
    label = path
    if candidates:
        step = _letters(step_name)
        matching = [
            text
            for process_type, text in candidates.items()
            if step and (_letters(process_type) in step or step in _letters(process_type))
        ]
        label = (matching or [Counter(candidates.values()).most_common(1)[0][0]])[0]
    unit = schema_unit(class_name, path) if class_name else None
    return f"{label} [{unit}]" if unit else label


# ---------------------------------------------------------------------------
# Rows of the measurement tables
# ---------------------------------------------------------------------------


class _NumericRow(BaseModel):
    """Every float field of a row model accepts None, strings and arrays (as None)."""

    @field_validator("*", mode="before")
    @classmethod
    def _coerce(cls, value, info):
        annotation = cls.model_fields[info.field_name].annotation
        if annotation == (float | None):
            return _to_float(value)
        if annotation is str:
            return "" if value is None else str(value)
        return value


class JVRow(_NumericRow):
    sample_id: str
    measurement: str = ""
    pixel: str = ""
    cycle: float | None = None
    status: str = ""
    cell: str = ""
    direction: str = ""
    illumination: str = ""
    pce: float | None = None
    voc: float | None = None
    jsc: float | None = None
    ff: float | None = None
    vmpp: float | None = None
    jmpp: float | None = None
    rs: float | None = None
    rsh: float | None = None
    active_area: float | None = None
    intensity: float | None = None
    excluded: str = ""


class EQERow(_NumericRow):
    sample_id: str
    measurement: str = ""
    multijunction_position: str = ""
    light_bias: float | None = None
    bandgap_eqe: float | None = None
    integrated_jsc: float | None = None
    integrated_j0rad: float | None = None
    voc_rad: float | None = None
    urbach_energy: float | None = None


class MPPTRow(_NumericRow):
    sample_id: str
    measurement: str = ""
    duration_h: float | None = None
    power_start: float | None = None
    power_max: float | None = None
    power_end: float | None = None
    end_vs_max_percent: float | None = None
    T80_h: float | None = None
    T95_h: float | None = None
    Ts80_h: float | None = None
    Ts95_h: float | None = None


EQE_FIELDS = [
    "multijunction_position",
    "light_bias",
    "bandgap_eqe",
    "integrated_jsc",
    "integrated_j0rad",
    "voc_rad",
    "urbach_energy",
]


def _validated_frame(model, rows, what) -> pd.DataFrame:
    """DataFrame of the rows that pass `model`; a row that does not is logged and skipped."""
    valid = []
    for row in rows:
        try:
            valid.append(model(**row).model_dump())
        except ValidationError as exc:
            logger.warning("Skipping an invalid %s row: %s", what, exc)
    return pd.DataFrame(valid, columns=list(model.model_fields))


def _measurement_name(data, metadata) -> str:
    name = data.get("name") or data.get("data_file") or (metadata or {}).get("mainfile") or ""
    return str(name).rsplit("/", 1)[-1]


def _scan_direction(cell_name: str, curve_name: str) -> str:
    """forward/reverse from the curve's cell name or name, "" when neither says."""
    cell = cell_name.lower()
    curve = curve_name.lower()
    if "[1]" in cell or "reverse" in curve:
        return "reverse"
    if "[2]" in cell or "forward" in curve:
        return "forward"
    if "fwd" in cell or "for" in cell:
        return "forward"
    if "rev" in cell or "back" in cell:
        return "reverse"
    return ""


# JV-Analysis' "Default" filter preset (apps/JV-Analysis/gui_components.py, FilterUI; the same
# in Process_JV_Overview): curves outside these limits are not working cells. JV-Analysis shows
# Jsc as the negative of the stored value (data_manager: -short_circuit_current_density), so
# its "-30 < Jsc < 0" means 0 < stored Jsc < 30: NOMAD stores Jsc positive for a working cell.
JV_FILTER_TEXT = (
    "PCE < 40 %, 24 % < FF < 89 %, 0.5 V < Voc < 2.5 V, 0 < Jsc < 30 mA/cm2 "
    "(JV-Analysis' default filter)"
)
_CELL_UNIT = re.compile(r"\s*\[[^\]]*/[^\]]*\]\s*$")


def jv_filter_reason(pce, ff, voc, jsc_stored) -> str:
    """Why a light JV curve fails JV-Analysis' default filter, "" when it passes. jsc_stored is
    the value as NOMAD stores it (positive for a cell that generates current)."""
    reasons = []
    if pce is None or not pce < 40:
        reasons.append("PCE >= 40 %" if pce is not None else "no PCE")
    if ff is None or not 24 < ff < 89:
        reasons.append(f"FF {ff:.3g} % outside 24-89 %" if ff is not None else "no FF")
    if voc is None or not 0.5 < voc < 2.5:
        reasons.append(f"Voc {voc:.3g} V outside 0.5-2.5 V" if voc is not None else "no Voc")
    if jsc_stored is None:
        reasons.append("no Jsc")
    elif jsc_stored <= 0:
        reasons.append("Jsc <= 0 (no photocurrent)")
    elif jsc_stored >= 30:
        reasons.append("Jsc >= 30 mA/cm2")
    return "; ".join(reasons)


def jv_rows(sample_id, entries) -> list[dict]:
    """One row per JV curve of the sample's JV entries ((data, metadata) pairs from NOMAD).

    NOMAD stores Jsc and Jmpp positive for a working cell (JV-Analysis shows them negated); the
    tables give their magnitude. A fill factor stored as a fraction is turned into percent.
    Pixel, cycle and status are read from the file name and description as JV-Analysis reads
    them. A light curve that fails JV-Analysis' default filter says why in `excluded`."""
    rows = []
    for data, metadata in entries:
        data, metadata = data or {}, metadata or {}
        pixel, cycle = extract_px_and_cycle_info(
            data.get("description"), data.get("data_file"), metadata.get("mainfile")
        )
        status = extract_status_from_metadata(data, metadata)
        for curve in data.get("jv_curve") or []:
            cell_name = str(curve.get("cell_name") or "")
            ff = _to_float(curve.get("fill_factor"))
            ff = ff * 100 if ff is not None and ff <= 1.0 else ff
            jsc = _to_float(curve.get("short_circuit_current_density"))
            # the schema spells it "maximun"
            jmpp = _to_float(curve.get("current_density_at_maximun_power_point"))
            dark = "dark" in cell_name.lower()
            pce, voc = (
                _to_float(curve.get("efficiency")),
                _to_float(curve.get("open_circuit_voltage")),
            )
            rows.append(
                {
                    "sample_id": sample_id,
                    "measurement": _measurement_name(data, metadata),
                    "pixel": pixel or "",
                    "cycle": cycle,
                    "status": "" if status == "N/A" else status,
                    "cell": _CELL_UNIT.sub("", cell_name),
                    "direction": _scan_direction(cell_name, str(curve.get("name") or "")),
                    "illumination": "dark" if dark else "light",
                    "pce": pce,
                    "voc": voc,
                    "jsc": abs(jsc) if jsc is not None else None,
                    "ff": ff,
                    "vmpp": curve.get("potential_at_maximum_power_point"),
                    "jmpp": abs(jmpp) if jmpp is not None else None,
                    "rs": curve.get("series_resistance"),
                    "rsh": curve.get("shunt_resistance"),
                    "active_area": data.get("active_area"),
                    "intensity": data.get("intensity"),
                    "excluded": "" if dark else jv_filter_reason(pce, ff, voc, jsc),
                }
            )
    return rows


def eqe_rows(sample_id, entries) -> list[dict]:
    """One row per EQE measurement: the entry's eqe_data list, or the entry itself when the
    values sit at its top level (older entries, as EQE_Analysis reads them)."""
    rows = []
    for data, metadata in entries:
        data = data or {}
        measurements = data.get("eqe_data")
        if not isinstance(measurements, list) or not measurements:
            measurements = [data]
        for measurement in measurements:
            if not isinstance(measurement, dict):
                continue
            row = {field: measurement.get(field) for field in EQE_FIELDS}
            row["sample_id"] = sample_id
            row["measurement"] = _measurement_name(data, metadata)
            rows.append(row)
    return rows


def _hours(value):
    number = _to_float(value)
    return number / 3600 if number is not None else None


def mppt_rows(sample_id, entries) -> list[dict]:
    """One summary row per MPP tracking: duration, power at start, maximum and end, and the
    T80/T95 times of a fit already stored in the entry (NOMAD stores them in seconds)."""
    rows = []
    for data, metadata in entries:
        data = data or {}
        times = [_to_float(t) for t in data.get("time") or []]
        powers = [_to_float(p) for p in data.get("power_density") or []]
        pairs = [(t, p) for t, p in zip(times, powers) if t is not None and p is not None]
        row = {"sample_id": sample_id, "measurement": _measurement_name(data, metadata)}
        if pairs:
            sign = -1.0 if sorted(p for _, p in pairs)[len(pairs) // 2] < 0 else 1.0
            values = [sign * p for _, p in pairs]
            row.update(
                duration_h=(pairs[-1][0] - pairs[0][0]) / 3600,
                power_start=values[0],
                power_max=max(values),
                power_end=values[-1],
                end_vs_max_percent=100 * values[-1] / max(values) if max(values) > 0 else None,
            )
        results = data.get("results")
        fit = results[0] if isinstance(results, list) and results else {}
        if isinstance(fit, dict):
            for key in ("T80", "T95", "Ts80", "Ts95"):
                row[f"{key}_h"] = _hours(fit.get(key))
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Process steps
# ---------------------------------------------------------------------------


def _flatten(value, prefix="", skipped=None):
    """(parameter path, value) pairs of the scalar leaves below a process step's value.

    Links to other entries, NOMAD's own m_ keys and long lists (curves) are left out (counted in
    `skipped`, a Counter, when given); a short list of numbers or text becomes one
    comma-separated value."""
    if isinstance(value, dict):
        pairs = []
        for key, item in value.items():
            if key.startswith("m_"):
                continue
            pairs.extend(_flatten(item, f"{prefix}.{key}" if prefix else key, skipped))
        return pairs
    if isinstance(value, list):
        if not value:
            return []
        if len(value) > MAX_PARAMETER_LIST:
            if skipped is not None:
                skipped["long list"] += 1
            return []
        if all(isinstance(item, dict) for item in value):
            pairs = []
            for index, item in enumerate(value):
                pairs.extend(_flatten(item, f"{prefix}[{index}]", skipped))
            return pairs
        return [(prefix, ", ".join(str(item) for item in value))]
    if isinstance(value, str):
        text = value.strip()
        if text.startswith(_LINK_PREFIXES):
            if skipped is not None:
                skipped["link"] += 1
            return []
        return [(prefix, text)] if text else []
    if value is None or isinstance(value, float) and not math.isfinite(value):
        return []
    return [(prefix, value)]


def _step_headers(entries) -> dict:
    """{plan position: step name, with the layer role when all its processes share one}."""
    names: dict = {}
    roles: dict = {}
    for data, _metadata in entries:
        step = data.get("positon_in_experimental_plan")
        names.setdefault(step, Counter())[str(data.get("name") or "").strip()] += 1
        for layer in data.get("layer") or []:
            if isinstance(layer, dict) and layer.get("layer_type"):
                roles.setdefault(step, set()).add(str(layer["layer_type"]).strip())
    headers = {}
    for step, counter in names.items():
        name = counter.most_common(1)[0][0] or "Step"
        role = roles.get(step, set())
        headers[step] = f"{name} ({next(iter(role))})" if len(role) == 1 else name
    return headers


# Leaf fields that say nothing new about the process: NOMAD's time stamps of the parsed entry,
# the PubChem lookup flag, the method name (the step name says it), formulas NOMAD derives and
# the layer type (it names the step's role, see _role).
_NOISE_FIELDS = {"datetime", "load_data", "method", "layer_material", "lab_id", "layer_type"}
_LIST_PARENT = re.compile(r"^(.*\[\d+\])")


def _echo_scope(path) -> str:
    """The part of a path a derived name belongs to: up to its last list index, or else its
    top-level key (solution[0].solution_details.solvent[0], process, ...)."""
    match = _LIST_PARENT.match(path)
    return match.group(1) if match else path.split(".", 1)[0]


def _entry_parameters(data, metadata, skipped=None) -> list[tuple]:
    """(readable name, path, value) of one process entry. Noise fields are left out, and so are
    values that only repeat another parameter of the entry: a second field with the same name
    and value, or a name NOMAD derived from a named field (solvent[0].name "Ethanol 0.08
    milliliter" next to "Solvent 1 name" "Ethanol")."""
    skipped = skipped if skipped is not None else Counter()
    name = str(data.get("name") or "")
    class_name = entry_class(data, metadata)
    top = {k: v for k, v in data.items() if k not in _PROCESS_TOP_LEVEL_SKIP}
    rows = []
    for path, value in _flatten(top, skipped=skipped):
        if path.rsplit(".", 1)[-1] in _NOISE_FIELDS:
            skipped["internal"] += 1
            continue
        rows.append((parameter_label(path, name, class_name), path, value))
    named_texts = [
        (path, value.strip())
        for label, path, value in rows
        if label != path and isinstance(value, str) and value.strip()
    ]
    kept, seen = [], set()
    for label, path, value in rows:
        key = (label, json.dumps(value, default=str))
        derived = (
            label == path
            and path.endswith(".name")
            and isinstance(value, str)
            and any(
                other.startswith(_echo_scope(path)) and value.startswith(text)
                for other, text in named_texts
            )
        )
        if key in seen or derived:
            skipped["repeated"] += 1
            continue
        seen.add(key)
        kept.append((label, path, value))
    return kept


def _role(data) -> str:
    """What a process step made: its layer type(s) (Absorber, ETL+Buffer, ...), else its name
    (Cleaning, Thermal Annealing, ...)."""
    types = [
        str(layer["layer_type"]).strip()
        for layer in data.get("layer") or []
        if isinstance(layer, dict) and str(layer.get("layer_type") or "").strip()
    ]
    if types:
        return " + ".join(dict.fromkeys(types))
    return str(data.get("name") or "").strip() or "Step"


def process_rows(entries, sample_ids=None, skipped=None) -> list[dict]:
    """Long table of the process steps ((data, metadata) pairs): one row per step, parameter
    and value, with the step's role and the samples it was done on, sorted by plan position."""
    headers = _step_headers(entries)
    wanted = set(sample_ids) if sample_ids is not None else None
    rows = []
    ordered = sorted(
        entries, key=lambda pair: _to_float(pair[0].get("positon_in_experimental_plan")) or 0
    )
    for data, metadata in ordered:
        samples = [
            s.get("lab_id")
            for s in data.get("samples") or []
            if isinstance(s, dict) and s.get("lab_id")
        ]
        if wanted is not None:
            samples = [s for s in samples if s in wanted]
        if not samples:
            continue
        step = data.get("positon_in_experimental_plan")
        role = _role(data)
        for label, path, value in _entry_parameters(data, metadata, skipped):
            rows.append(
                {
                    "step": step,
                    "step_name": headers.get(step, str(data.get("name") or "")),
                    "role": role,
                    "parameter": label,
                    "path": path,
                    "value": value,
                    "samples": "; ".join(samples),
                }
            )
    return rows


PROCESS_COLUMNS = ["step", "step_name", "role", "parameter", "path", "value", "samples"]
CATALOG_COLUMNS = ["feature", "role", "parameter", "steps", "samples", "values"]


def _natural_key(text):
    """Sort key that puts "17min-2" before "17min-10" and "V2" before "V10"."""
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", str(text))]


def _format_value(value) -> str:
    number = _to_float(value)
    if number is not None and not isinstance(value, bool):
        return f"{number:.4g}"
    return str(value)


def _short(value) -> str:
    text = _format_value(value)
    return text if len(text) <= MAX_CELL_TEXT else text[: MAX_CELL_TEXT - 3] + "..."


def _joined(values):
    """A sample's value of a feature: None, the value, or several (two steps of one role)."""
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    return " + ".join(_format_value(v) for v in values)


def _values_summary(present: pd.Series) -> str:
    """The values of a feature with how many samples have each: "Optivap (27), Angstrom (12)",
    or their range when there are many numbers."""
    counts = Counter(_short(v) for v in present)
    if len(counts) <= CATALOG_TOP_VALUES:
        ordered = sorted(counts.items(), key=lambda item: (-item[1], _natural_key(item[0])))
        return ", ".join(f"{value} ({n})" for value, n in ordered)
    numbers = [_to_float(v) for v in present]
    if all(n is not None for n in numbers):
        return f"{min(numbers):.4g} to {max(numbers):.4g} ({len(counts)} different values)"
    top = ", ".join(f"{value} ({n})" for value, n in counts.most_common(CATALOG_TOP_VALUES))
    return f"{top}, ... ({len(counts)} different values)"


def build_features(processes_long: pd.DataFrame, sample_ids) -> tuple:
    """(features, catalog): every process parameter as a feature of the samples.

    A feature is a role (the layer type a step made, or the step's name) with a parameter: the
    same parameter of the same kind of step, wherever it sits in the plan and in whichever batch
    (the ETL can be step 6 in one batch and step 8 in another). features: one row per sample,
    one column per feature id (F1, F2, ... in plan order); a sample with two steps of the same
    role has their values joined with " + ". catalog: per feature its role, parameter, the steps
    it comes from, how many samples have it and its values."""
    features = pd.DataFrame({"sample_id": list(sample_ids)})
    if processes_long.empty:
        return features, pd.DataFrame(columns=CATALOG_COLUMNS)
    ids: dict[tuple, str] = {}
    per_feature: dict[str, dict[str, list]] = {}
    step_names: dict[str, list] = {}
    for row in processes_long.itertuples(index=False):  # in plan order
        feature = ids.setdefault((row.role, row.parameter), f"F{len(ids) + 1}")
        names = step_names.setdefault(feature, [])
        if row.step_name not in names:
            names.append(row.step_name)
        for sample in row.samples.split("; "):
            values = per_feature.setdefault(feature, {}).setdefault(sample, [])
            if not any(_format_value(v) == _format_value(row.value) for v in values):
                values.append(row.value)
    columns = {
        feature: [_joined(per_feature[feature].get(s)) for s in features["sample_id"]]
        for feature in ids.values()
    }
    features = pd.concat([features, pd.DataFrame(columns, index=features.index)], axis=1)
    catalog = []
    for (role, parameter), feature in ids.items():
        present = features[feature][~features[feature].map(_empty_value)]
        steps = " | ".join(step_names[feature])
        catalog.append(
            {
                "feature": feature,
                "role": role,
                "parameter": parameter,
                "steps": steps if len(steps) <= 80 else steps[:77] + "...",
                "samples": len(present),
                "values": _values_summary(present),
            }
        )
    return features, pd.DataFrame(catalog, columns=CATALOG_COLUMNS)


def _feature_columns(features: pd.DataFrame) -> list[str]:
    return [c for c in features.columns if c != "sample_id"]


def recipes_and_variations(base: pd.DataFrame, features: pd.DataFrame, catalog: pd.DataFrame):
    """(samples, recipes, variations).

    A recipe is a set of samples with the same value in every feature; a feature a sample lacks
    counts too (a reference that skipped the ETL is a recipe of its own). samples gets `recipe`
    (R1, R2, ...) and `variation`: the name the researcher gave the sample (the Variation column
    of the experiment Excel, stored as the sample description; JV-Analysis groups by the same
    names), or the recipe (V1, V2, ...) when no sample has a name. recipes: per recipe its
    samples and variations, the roles it lacks (`not_done`) and the features that differ
    between recipes; variations: per variation its batches, samples and recipe."""
    columns = _feature_columns(features)
    empty = features[columns].map(_empty_value) if columns else pd.DataFrame(index=features.index)
    varying = [
        c
        for c in columns
        if empty[c].any() != empty[c].all()
        or features.loc[~empty[c], c].map(_format_value).nunique() > 1
    ]
    keys = [
        json.dumps([None if empty.at[i, c] else _format_value(features.at[i, c]) for c in varying])
        for i in features.index
    ]
    recipe_of_key: dict = {}
    for key in keys:
        recipe_of_key.setdefault(key, f"R{len(recipe_of_key) + 1}")
    recipe_ids = [recipe_of_key[k] for k in keys]
    names = [str(d or "").strip() for d in base["description"]]
    if any(names):
        variations = [n or f"(no name) {r}" for n, r in zip(names, recipe_ids)]
    else:
        variations = [r.replace("R", "V", 1) for r in recipe_ids]
    samples = base.copy()
    samples.insert(2, "variation", variations)
    samples.insert(3, "recipe", recipe_ids)

    role_of = dict(zip(catalog["feature"], catalog["role"]))
    roles = list(dict.fromkeys(role_of[c] for c in columns))
    first = {r: recipe_ids.index(r) for r in dict.fromkeys(recipe_ids)}
    not_done = {
        r: [
            role
            for role in roles
            if all(empty.at[i, c] for c in columns if role_of[c] == role)
            and not all(empty[c].all() for c in columns if role_of[c] == role)
        ]
        for r, i in first.items()
    }
    shown = [
        c
        for c in varying
        if features.loc[~empty[c], c].map(_format_value).nunique() > 1
        or any(empty.at[i, c] and role_of[c] not in not_done[r] for r, i in first.items())
    ]
    recipe_rows = []
    for recipe, index in first.items():
        members = samples[samples["recipe"] == recipe]
        row = {
            "recipe": recipe,
            "samples": len(members),
            "variations": ", ".join(sorted(dict.fromkeys(members["variation"]), key=_natural_key)),
            "not_done": ", ".join(not_done[recipe]),
        }
        for c in shown:
            row[c] = "-" if empty.at[index, c] else _short(features.at[index, c])
        recipe_rows.append(row)
    recipes = pd.DataFrame(recipe_rows)

    variation_rows = []
    for variation, group in samples.groupby("variation", sort=False):
        texts = [t for t in dict.fromkeys(group["description"]) if t and t != variation]
        variation_rows.append(
            {
                "variation": variation,
                "batches": ", ".join(dict.fromkeys(group["batch"])),
                "samples": len(group),
                "recipe": ", ".join(dict.fromkeys(group["recipe"])),
                "descriptions": " | ".join(_short(t) for t in texts[:3]),
            }
        )
    variations = _variation_order(pd.DataFrame(variation_rows)).reset_index(drop=True)
    return samples, recipes, variations


def _variation_order(frame: pd.DataFrame, *columns) -> pd.DataFrame:
    """Rows sorted by variation name ("17min-2" before "17min-10"), then by `columns` (missing
    values last)."""
    if frame.empty:
        return frame

    def key(index):
        row = frame.iloc[index]
        rest = [(1, "") if _empty_value(row[c]) else (0, row[c]) for c in columns]
        return (_natural_key(row["variation"]), *rest)

    return frame.iloc[sorted(range(len(frame)), key=key)]


# ---------------------------------------------------------------------------
# Statistics per variation
# ---------------------------------------------------------------------------

JV_SUMMARY_PARAMS = ["pce", "voc", "jsc", "ff"]
BEST_CYCLE_KEYS = ["sample_id", "pixel", "cell", "direction", "illumination"]


def included_light_curves(jv: pd.DataFrame) -> pd.DataFrame:
    """The light curves that pass JV-Analysis' default filter."""
    if jv.empty:
        return jv
    return jv[(jv["illumination"] == "light") & jv["excluded"].map(_empty_value)]


def best_cycle(curves: pd.DataFrame) -> pd.DataFrame:
    """Per sample, pixel, cell, scan direction and illumination the curve of the cycle with the
    highest PCE, as JV-Analysis' "Best Cycle Only" keeps it; unchanged without cycle numbers."""
    if curves.empty or curves["cycle"].map(_empty_value).all():
        return curves
    pce = pd.to_numeric(curves["pce"], errors="coerce")
    ordered = curves.assign(_pce=pce).sort_values("_pce", ascending=False, na_position="last")
    return ordered.drop_duplicates(subset=BEST_CYCLE_KEYS).drop(columns="_pce").sort_index()


def jv_by_variation(jv: pd.DataFrame, samples: pd.DataFrame) -> pd.DataFrame:
    """Per variation (and status where it differs) and scan direction, from the light curves
    that pass the filter, each pixel's best cycle: samples, curves, median and maximum of PCE,
    Voc, Jsc and FF, the best curve's sample and cell, and the curves the filter excluded."""
    if jv.empty or samples.empty:
        return pd.DataFrame()
    variation_of = samples[["sample_id", "variation"]]
    light = jv[jv["illumination"] == "light"].merge(variation_of, on="sample_id", how="left")
    used = best_cycle(included_light_curves(jv)).merge(variation_of, on="sample_id", how="left")
    keys = ["variation"]
    values = light.loc[~light["status"].map(_empty_value), "status"]
    if values.nunique() > 1:
        keys.append("status")
    keys.append("direction")
    rows = []
    for key, everything in light.groupby(keys, dropna=False, sort=False):
        row = dict(zip(keys, key if isinstance(key, tuple) else (key,)))
        mask = pd.Series(True, index=used.index)
        for column, value in row.items():
            mask &= used[column].astype(str) == str(value)
        group = used[mask]
        row["samples"] = group["sample_id"].nunique()
        row["curves"] = len(group)
        row["excluded"] = int((~everything["excluded"].map(_empty_value)).sum())
        for param in JV_SUMMARY_PARAMS:
            numbers = pd.to_numeric(group[param], errors="coerce")
            row[f"{param}_median"] = numbers.median()
            row[f"{param}_max"] = numbers.max()
        pce = pd.to_numeric(group["pce"], errors="coerce")
        if pce.notna().any():
            best = group.loc[pce.idxmax()]
            row["best_sample"] = best["sample_id"]
            row["best_cell"] = " ".join(str(t) for t in (best["pixel"], best["cell"]) if t)
        rows.append(row)
    frame = pd.DataFrame(rows)
    return _variation_order(frame, *keys[1:]).reset_index(drop=True)


def jv_hysteresis(jv: pd.DataFrame, samples: pd.DataFrame) -> pd.DataFrame:
    """Per variation: pairs of a reverse and a forward scan of the same cell and cycle (both
    passing the filter), and the median hysteresis index 100 * (PCE reverse - PCE forward) /
    PCE reverse."""
    light = included_light_curves(jv)
    if light.empty or samples.empty:
        return pd.DataFrame()
    light = light.merge(samples[["sample_id", "variation"]], on="sample_id", how="left")
    # Plain strings: pandas' string arithmetic turns a missing cycle into a missing key.
    parts = zip(light["sample_id"], light["measurement"], light["pixel"], light["cycle"])
    cells = (re.sub(r"\s*\[\d+\]", "", str(cell)) for cell in light["cell"])
    pair = [
        "|".join("" if _empty_value(v) else str(v) for v in (*values, cell))
        for values, cell in zip(parts, cells)
    ]
    light = light.assign(pair=pair, pce=pd.to_numeric(light["pce"], errors="coerce"))
    table = light.pivot_table(
        index=["variation", "pair"], columns="direction", values="pce", aggfunc="first"
    )
    if not {"reverse", "forward"} <= set(table.columns):
        return pd.DataFrame()
    pairs = table.dropna(subset=["reverse", "forward"])
    pairs = pairs[pairs["reverse"] > 0]
    if pairs.empty:
        return pd.DataFrame()
    pairs = pairs.assign(hi=100 * (pairs["reverse"] - pairs["forward"]) / pairs["reverse"])
    summary = (
        pairs.reset_index()
        .groupby("variation")
        .agg(
            pairs=("hi", "size"),
            hysteresis_index_median=("hi", "median"),
            pce_reverse_median=("reverse", "median"),
            pce_forward_median=("forward", "median"),
        )
        .reset_index()
    )
    return _variation_order(summary).reset_index(drop=True)


def _summary_by_variation(table, samples, medians, maxima=(), split=()) -> pd.DataFrame:
    """Per variation (and per `split` column where it differs): measurements, samples, and the
    median (and maximum) of the given columns."""
    if table.empty or samples.empty:
        return pd.DataFrame()
    frame = table.merge(samples[["sample_id", "variation"]], on="sample_id", how="left")
    keys = ["variation"] + [
        c for c in split if frame.loc[~frame[c].map(_empty_value), c].map(str).nunique() > 1
    ]
    rows = []
    for key, group in frame.groupby(keys, dropna=False, sort=False):
        row = dict(zip(keys, key if isinstance(key, tuple) else (key,)))
        row["measurements"] = len(group)
        row["samples"] = group["sample_id"].nunique()
        for column in medians:
            row[f"{column}_median"] = pd.to_numeric(group[column], errors="coerce").median()
        for column in maxima:
            row[f"{column}_max"] = pd.to_numeric(group[column], errors="coerce").max()
        rows.append(row)
    return _variation_order(pd.DataFrame(rows), *keys[1:]).reset_index(drop=True)


def eqe_by_variation(eqe, samples) -> pd.DataFrame:
    return _summary_by_variation(
        eqe,
        samples,
        ["bandgap_eqe", "integrated_jsc", "voc_rad", "urbach_energy"],
        ["integrated_jsc"],
        split=("multijunction_position", "light_bias"),
    )


def mppt_by_variation(mppt, samples) -> pd.DataFrame:
    return _summary_by_variation(
        mppt, samples, ["duration_h", "end_vs_max_percent", "T80_h"], ["power_max"]
    )


# ---------------------------------------------------------------------------
# The dataset
# ---------------------------------------------------------------------------


@dataclass
class Dataset:
    """Everything loaded for one chat: the overview for the prompt, the full tables for lookups
    and charts, and what NOMAD holds that the AI does not get."""

    batch_ids: list[str]
    samples: pd.DataFrame  # sample_id, batch, variation, recipe, description
    features: pd.DataFrame = field(default_factory=pd.DataFrame)
    catalog: pd.DataFrame = field(default_factory=pd.DataFrame)
    recipes: pd.DataFrame = field(default_factory=pd.DataFrame)
    variations: pd.DataFrame = field(default_factory=pd.DataFrame)
    processes: pd.DataFrame = field(default_factory=pd.DataFrame)
    jv: pd.DataFrame = field(default_factory=pd.DataFrame)
    jv_variation: pd.DataFrame = field(default_factory=pd.DataFrame)
    jv_hysteresis: pd.DataFrame = field(default_factory=pd.DataFrame)
    eqe: pd.DataFrame = field(default_factory=pd.DataFrame)
    eqe_variation: pd.DataFrame = field(default_factory=pd.DataFrame)
    mppt: pd.DataFrame = field(default_factory=pd.DataFrame)
    mppt_variation: pd.DataFrame = field(default_factory=pd.DataFrame)
    batch_descriptions: dict = field(default_factory=dict)
    coverage: list[dict] = field(default_factory=list)
    demo: bool = False

    @property
    def sample_ids(self) -> list[str]:
        return list(self.samples["sample_id"]) if not self.samples.empty else []

    @property
    def variation_count(self) -> int:
        return len(self.variations)

    @property
    def feature_labels(self) -> dict[str, str]:
        """{"F7": "F7 ETL: Tool/GB name", ...}, for result tables and chart axes."""
        if self.catalog.empty:
            return {}
        return {
            row.feature: f"{row.feature} {row.role}: {row.parameter}"
            for row in self.catalog.itertuples(index=False)
        }

    def measurement_counts(self) -> dict[str, int]:
        return {name: len(getattr(self, name)) for name in MEASUREMENT_TABLES}

    def tables(self) -> dict[str, pd.DataFrame]:
        """The overview the prompt holds, by name, in prompt order (what matters most first:
        what the prompt has no room for is left out from the end), without empty tables. Every
        single curve and measurement stays out: the model looks them up."""
        tables = {
            "variations": self.variations,
            "recipes": self.recipes,
            "jv_by_variation": self.jv_variation,
            "jv_hysteresis": self.jv_hysteresis,
            "eqe_by_variation": self.eqe_variation,
            "mppt_by_variation": self.mppt_variation,
            "catalog": self.catalog,
        }
        return {name: table for name, table in tables.items() if not table.empty}

    def row_counts(self) -> dict[str, int]:
        return {name: len(table) for name, table in self.tables().items()}

    def frame(self, name: str) -> pd.DataFrame:
        """A table joined with the samples (batch, variation, recipe, description) and their
        features (F1, F2, ...): what lookups and charts work on. `samples` is one row per
        sample; empty when that table was not loaded."""
        if name not in PLOT_TABLES:
            return pd.DataFrame()
        per_sample = self.samples
        if not self.features.empty:
            per_sample = per_sample.merge(self.features, on="sample_id", how="left")
        if name == "samples":
            return per_sample
        table = getattr(self, name)
        if table.empty:
            return pd.DataFrame()
        return table.merge(per_sample, on="sample_id", how="left")

    def plot_table(self, name: str) -> pd.DataFrame:
        """What a chart of `name` draws from: for jv the light curves that pass the filter,
        each pixel's best cycle, like the statistics."""
        if name == "jv" and not self.jv.empty:
            curves = best_cycle(included_light_curves(self.jv))
            return curves.merge(self.frame("samples"), on="sample_id", how="left")
        return self.frame(name)

    def plot_columns(self) -> dict[str, list[str]]:
        """The own columns of each loaded table (feature ids and the sample columns come on
        top of them)."""
        columns = {"samples": ["sample_id", "batch", "variation", "recipe", "description"]}
        for name in MEASUREMENT_TABLES:
            table = getattr(self, name)
            if not table.empty:
                columns[name] = [c for c in table.columns if c != "sample_id"]
        return columns

    def not_included(self) -> list[str]:
        """What NOMAD holds about these samples that the AI cannot get, in short phrases."""
        return [row["missing"] for row in self.coverage if row.get("missing")]

    def context_text(self, max_chars: int) -> str:
        """The overview as text for the AI's prompt, at most max_chars long; what does not fit
        is cut from the end, with a note."""
        tables = self.tables()
        header = [
            "DATASET",
            f"Batches: {', '.join(self.batch_ids)}" + (" (demo data)" if self.demo else ""),
        ]
        for batch, text in self.batch_descriptions.items():
            header.append(f"Batch {batch}: {text}")
        counts = self.measurement_counts()
        header += [
            f"Samples: {len(self.samples)} in {max(self.variation_count, 1)} variation(s)",
            "Overview tables: "
            + ", ".join(f"{n} ({c} rows)" for n, c in self.row_counts().items()),
            "Loaded for lookups: "
            + ", ".join(f"{name} {count} rows" for name, count in counts.items())
            + ", samples with all their features.",
            f"Units: {UNITS_NOTE}",
            "How to read it: " + " ".join(_READING_HINTS[n] for n in tables if n in _READING_HINTS),
        ]
        missing = self.not_included()
        if missing:
            header.append("Not in this dataset: " + "; ".join(missing) + ".")
        blocks = ["\n".join(header)]
        separator = 2  # the blank line between blocks
        # Room kept for the closing note, so a left-out table is always named.
        budget = max_chars - len(blocks[0]) - LEFT_OUT_RESERVE
        names = list(tables)
        left_out = []
        for index, name in enumerate(names):
            text = _csv_block(name, tables[name])
            if len(text) + separator > budget:
                note = f"\n[table {name} {CUT_MARK}: too long for this prompt]"
                keep = budget - separator - len(note)
                if keep < MIN_CUT_TABLE_CHARS:
                    left_out.extend(names[index:])
                    break
                text = text[:keep].rsplit("\n", 1)[0] + note
            blocks.append(text)
            budget -= len(text) + separator
        if left_out:
            note = f"[{LEFT_OUT_MARK}: tables {', '.join(left_out)}]"
            blocks.append(note[: LEFT_OUT_RESERVE - separator])
        return "\n\n".join(blocks)


_READING_HINTS = {
    "variations": "`variations`: one row per variation, named as the researcher named it (the "
    "Variation column of the experiment Excel; use these names), with its recipe. Variations "
    "with the same recipe are replicates as far as NOMAD knows.",
    "recipes": "`recipes`: samples with the same value in every process feature; `not_done` "
    "lists the roles those samples did not get; the other columns are the features (ids from "
    "`catalog`) that differ between recipes.",
    "jv_by_variation": "`jv_by_variation`: statistics the app computed per variation and scan "
    f"direction from the light JV curves that pass {JV_FILTER_TEXT}, keeping each pixel's best "
    "cycle as JV-Analysis does; `excluded` counts the curves that failed the filter. Use these "
    "numbers instead of computing your own.",
    "jv_hysteresis": "`jv_hysteresis`: the reverse and forward scan of each cell and cycle "
    "paired (filtered curves only); hysteresis index = 100 * (PCE reverse - PCE forward) / PCE "
    "reverse.",
    "eqe_by_variation": "`eqe_by_variation`: medians of the EQE results NOMAD computed per "
    "measurement.",
    "mppt_by_variation": "`mppt_by_variation`: medians of the MPP trackings.",
    "catalog": "`catalog`: every process parameter as a feature (F1, F2, ...): its role (the "
    "layer type the step made, or the step's name), the parameter with the unit NOMAD stores it "
    "in, the steps it comes from, how many samples have it and its values as 'value (number of "
    "samples)'. The same role and parameter in different batches or plan positions is one "
    "feature. A sample lacking a feature did not get that step or parameter.",
}


def _empty_value(value) -> bool:
    """None, "", NaN or pandas' NA (a list or array is not empty in this sense)."""
    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _entries(count) -> str:
    return f"{count} entr{'y' if count == 1 else 'ies'}"


def _without_empty_columns(table: pd.DataFrame) -> pd.DataFrame:
    if table.empty:
        return table
    keep = [c for c in table.columns if not table[c].map(_empty_value).all()]
    return table[keep]


def _csv(table) -> str:
    """CSV text with LF line ends on every platform (pandas uses os.linesep)."""
    return table.to_csv(index=False, float_format=CSV_FLOAT_FORMAT, lineterminator="\n")


def _csv_block(name, table, note="") -> str:
    note = f"\n{note}" if note else ""
    table = _without_empty_columns(table)
    return f"=== table {name} ({len(table)} rows) ==={note}\n{_csv(table).strip()}"


# ---------------------------------------------------------------------------
# Coverage: what was found and what the AI gets
# ---------------------------------------------------------------------------


def _other_fields(entries, used) -> str:
    names = Counter(
        key
        for entry in entries
        for key, value in (entry.get("data") or {}).items()
        if key not in used and not key.startswith("m_") and count_fields(value)
    )
    if not names:
        return "nothing else"
    shown = ", ".join(name for name, _count in names.most_common(5))
    more = ", ..." if len(names) > 5 else ""
    return f"{len(names)} other fields ({shown}{more})"


def _types(entries) -> str:
    counts = Counter(entry_class(e.get("data"), e.get("metadata")) or "unknown" for e in entries)
    return ", ".join(f"{name} {count}" for name, count in counts.most_common())


def _coverage(groups, stats) -> list[dict]:
    """One row per group of loaded entries: entries, fields, what the AI gets and what not."""
    rows = []
    for group, label in GROUP_LABELS.items():
        entries = groups.get(group, [])
        if not entries:
            continue
        row = {
            "group": label,
            "entries": len(entries),
            "fields": sum(count_fields(e.get("data")) for e in entries),
            "sent": "nothing",
            "not_sent": "",
            "missing": "",
        }
        if group == "batch":
            row["sent"] = "batch id, description, its list of samples"
            row["not_sent"] = _other_fields(entries, {"lab_id", "description", "entities", "name"})
        elif group == "sample":
            row["sent"] = "lab id, batch, variation name (description)"
            row["not_sent"] = _other_fields(entries, {"lab_id", "description", "name"})
        elif group == "process":
            row["sent"] = (
                f"{stats['parameters']} parameter values as {stats['features']} features "
                "(catalog, recipes; per sample on request)"
            )
            skipped = stats["skipped"]
            parts = []
            if skipped["link"]:
                parts.append(f"{skipped['link']} links to other entries")
            if skipped["long list"]:
                parts.append(f"{skipped['long list']} lists with more than 20 values")
            if skipped["internal"]:
                parts.append(
                    f"{skipped['internal']} internal fields (time stamps of the entry, lookup "
                    "flags, method names, formulas NOMAD derives, layer types: they name the "
                    "role)"
                )
            if skipped["repeated"]:
                parts.append(
                    f"{skipped['repeated']} values that repeat another parameter of the step"
                )
            # names, plan positions and sample lists are not sent as values: they build the tables
            row["not_sent"] = ", ".join(parts) or "nothing"
        elif group == "jv":
            row["sent"] = (
                "statistics per variation; on request the key numbers of all "
                f"{stats['jv_curves']} curves (PCE, Voc, Jsc, FF, Vmpp, Jmpp, Rs, Rsh, pixel, "
                "cycle, status, area, intensity)"
            )
            row["not_sent"] = "the curve data points"
        elif group == "eqe":
            row["sent"] = (
                "statistics per variation; on request bandgap, integrated Jsc, Voc,rad, Urbach "
                "energy and light bias of every measurement"
            )
            row["not_sent"] = "the spectra"
        elif group == "mppt":
            row["sent"] = (
                "statistics per variation; on request duration, power at the start, maximum "
                "and end and stored T80/T95 of every tracking"
            )
            row["not_sent"] = "the time series"
        else:
            row["not_sent"] = f"everything: no summary for these yet ({_types(entries)})"
            detail = _types(entries)
            if group == "process_unplanned":
                names = [str(e["data"].get("name") or "") for e in entries]
                detail = ", ".join(n for n in dict.fromkeys(names) if n) or detail
            row["missing"] = f"{label.lower()} ({_entries(len(entries))}: {detail})"
        rows.append(row)
    return rows


class DataManager:
    """Loads the selected batches (from NOMAD, or the bundled demo file) into a Dataset."""

    def __init__(self, url=None, token=None):
        self.url = url
        self.token = token
        self.dataset: Dataset | None = None

    def load(self, batch_ids, progress=None) -> Dataset:
        """Read everything NOMAD holds about the selected batches, with the user's token.

        progress: optional callable(str) for status messages."""
        if not self.token:
            raise PermissionError("Not logged in to NOMAD")
        raw = fetch_entries(self.url, self.token, list(batch_ids), progress or _noop)
        return self._build_from_raw(raw)

    def load_offline(self, fixture_path) -> Dataset:
        """Load the bundled demo batch (same shape as `fetch_entries` returns)."""
        raw = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
        return self._build_from_raw(raw, demo=True)

    def _build_from_raw(self, raw, demo=False) -> Dataset:
        """Dataset from {"batch_ids", "entries" [{metadata, data}]}."""
        batch_ids = list(raw.get("batch_ids", []))
        groups: dict[str, list] = {}
        for entry in raw.get("entries", []):
            groups.setdefault(classify(entry), []).append(entry)

        sample_batches, batch_descriptions = {}, {}
        for entry in groups.get("batch", []):
            data = entry["data"]
            batch_id = str(data.get("lab_id") or "")
            if batch_id not in batch_ids:
                continue  # another batch that also lists some of these samples
            if str(data.get("description") or "").strip():
                batch_descriptions[batch_id] = str(data["description"]).strip()
            for entity in data.get("entities") or []:
                if isinstance(entity, dict) and entity.get("lab_id"):
                    sample_batches.setdefault(entity["lab_id"], batch_id)
        sample_ids = list(sample_batches)
        descriptions = {
            e["data"]["lab_id"]: str(e["data"].get("description") or "").strip()
            for e in groups.get("sample", [])
            if e["data"].get("lab_id") in sample_batches
        }
        base = pd.DataFrame(
            {
                "sample_id": sample_ids,
                "batch": [sample_batches[s] for s in sample_ids],
                "description": [descriptions.get(s, "") for s in sample_ids],
            }
        )

        skipped = Counter()
        process_entries = [(e["data"], e["metadata"]) for e in groups.get("process", [])]
        processes = pd.DataFrame(
            process_rows(process_entries, sample_ids, skipped), columns=PROCESS_COLUMNS
        )
        features, catalog = build_features(processes, sample_ids)
        samples, recipes, variations = recipes_and_variations(base, features, catalog)

        def measurement_table(kind, rows_of, model):
            by_sample = api_calls._index_linked_data_by_sample(
                [{"archive": entry} for entry in groups.get(kind, [])]
            )
            rows = []
            for sample_id in sample_ids:
                rows.extend(rows_of(sample_id, by_sample.get(sample_id, [])))
            frame = _validated_frame(model, rows, kind)
            return frame if not frame.empty else pd.DataFrame()

        jv = measurement_table("jv", jv_rows, JVRow)
        eqe = measurement_table("eqe", eqe_rows, EQERow)
        mppt = measurement_table("mppt", mppt_rows, MPPTRow)
        stats = {
            "parameters": len(processes),
            "features": len(catalog),
            "skipped": skipped,
            "jv_curves": len(jv),
        }
        self.dataset = Dataset(
            batch_ids=batch_ids,
            samples=samples,
            features=features,
            catalog=catalog,
            recipes=recipes,
            variations=variations,
            processes=processes,
            jv=jv,
            jv_variation=jv_by_variation(jv, samples),
            jv_hysteresis=jv_hysteresis(jv, samples),
            eqe=eqe,
            eqe_variation=eqe_by_variation(eqe, samples),
            mppt=mppt,
            mppt_variation=mppt_by_variation(mppt, samples),
            batch_descriptions=batch_descriptions,
            coverage=_coverage(groups, stats),
            demo=demo,
        )
        logger.info("Dataset built: %s", self.dataset.row_counts())
        return self.dataset
