"""AI_Assistant: what is loaded from NOMAD, the overview the AI gets, the lookups it can make,
the chart blocks, the KI-Toolbox backend (with a fake client) and the widgets, all without
network.

The security rules these tests pin down: the app only sends to the three KIT-hosted models and
only to an https address at kit.edu, the requests hold the loaded data and the questions and
nothing else (no NOMAD token, no API key in a message), lookups only read the loaded tables
through a closed schema, the API key never shows up in the chat, and nothing the AI writes is
run or rendered as live HTML in the app."""

from pathlib import Path
from types import SimpleNamespace

import openai
import plotly.graph_objects as go
import pytest

from perotf_utils.config import ENTRY_TYPES

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "demo_batch.json"

dm = pm = qm = lb = gc = app_module = None

SAMPLE_100 = "KIT_Demo_20261201_AnnealDemo_0_1"
SAMPLE_120 = "KIT_Demo_20261201_AnnealDemo_1_1"
SPIN = "peroTF_CR_SpinBox_SpinCoating"
# A light JV curve of a working cell (passes JV-Analysis' default filter).
WORKING = {"fill_factor": 0.7, "open_circuit_voltage": 1.1, "short_circuit_current_density": 20}
PROCESS_DEFS = [ENTRY_TYPES["base_process"]]
JV_DEFS = [ENTRY_TYPES["base_measurement"], ENTRY_TYPES["jv_baseclass"]]


@pytest.fixture(scope="module", autouse=True)
def _bind_app_modules(mods):
    global dm, pm, qm, lb, gc, app_module
    dm, pm, qm = mods["data_manager"], mods["plot_manager"], mods["query_manager"]
    lb, gc, app_module = mods["llm_backends"], mods["gui_components"], mods["app"]


def _feature(dataset, role, parameter) -> str:
    catalog = dataset.catalog
    rows = catalog[(catalog["role"] == role) & (catalog["parameter"] == parameter)]
    assert len(rows) == 1, f"{role}: {parameter} not in the catalog"
    return rows.iloc[0]["feature"]


def _entry(entry_id, entry_type, data, defs=()):
    metadata = {
        "entry_id": entry_id,
        "entry_type": entry_type,
        "section_defs": [{"definition_qualified_name": d} for d in defs],
    }
    return {"metadata": metadata, "data": data}


def _two_batches():
    """Batch A has its ETL at plan step 6, made in the Optivap; batch B at step 8, in the
    Angstrom; one JV curve per sample."""
    entries = [
        _entry("A", ENTRY_TYPES["batch"], {"lab_id": "A", "entities": [{"lab_id": "A_1"}]}),
        _entry("B", ENTRY_TYPES["batch"], {"lab_id": "B", "entities": [{"lab_id": "B_1"}]}),
    ]
    entries[0]["data"]["entities"].append({"lab_id": "A_2"})
    for sample, name in (("A_1", "ref"), ("A_2", "ref"), ("B_1", "new ETL")):
        data = {"lab_id": sample, "description": name}
        entries.append(_entry(f"s{sample}", ENTRY_TYPES["sample"], data))
    for entry_id, step, samples, tool in (
        ("pA", 6, ["A_1", "A_2"], "Optivap"),
        ("pB", 8, ["B_1"], "Angstrom"),
    ):
        data = {
            "name": "evaporation C60",
            "positon_in_experimental_plan": step,
            "samples": [{"lab_id": s} for s in samples],
            "location": tool,
            "layer": [{"layer_type": "ETL", "layer_material_name": "C60"}],
        }
        entries.append(_entry(entry_id, ENTRY_TYPES["evaporation"], data, PROCESS_DEFS))
    for sample, pce in (("A_1", 15.0), ("A_2", 16.0), ("B_1", 18.0)):
        curve = {**WORKING, "cell_name": "Current density [1]", "efficiency": pce}
        data = {
            "samples": [{"lab_id": sample}],
            "data_file": f"{sample}.px1.jv.csv",
            "jv_curve": [curve],
        }
        entries.append(_entry(f"jv{sample}", ENTRY_TYPES["jv"], data, JV_DEFS))
    return {"batch_ids": ["A", "B"], "entries": entries}


# ---------------------------------------------------------------------------
# data_manager: loading from NOMAD
# ---------------------------------------------------------------------------


def _archive(entry_id, entry_type, data, references=(), defs=()):
    metadata = {
        "entry_id": entry_id,
        "entry_type": entry_type,
        "entry_references": [{"target_entry_id": ref} for ref in references],
        "section_defs": [{"definition_qualified_name": d} for d in defs],
    }
    return {"entry_id": entry_id, "archive": {"metadata": metadata, "data": data}}


def test_loading_follows_the_references_without_a_type_filter(mods, monkeypatch):
    batch = _archive("b", ENTRY_TYPES["batch"], {"lab_id": "B1", "entities": [{"lab_id": "B1_1"}]})
    sample = _archive("s", ENTRY_TYPES["sample"], {"lab_id": "B1_1"}, references=["sub"])
    substrate = _archive("sub", ENTRY_TYPES["substrate"], {"lab_id": "ITO"})
    jv = _archive(
        "jv",
        ENTRY_TYPES["jv"],
        {"samples": [{"lab_id": "B1_1"}], "jv_curve": [{"cell_name": "x [1]", "efficiency": 9}]},
    )
    on_samples, measurement = {"samples": [{"lab_id": "B1_1"}]}, [ENTRY_TYPES["base_measurement"]]
    uvvis = _archive("uv", ENTRY_TYPES["uvvis"], on_samples, defs=measurement)
    queries = []

    def fake_query_all(url, token, endpoint, query):
        queries.append((endpoint, query))
        found = query["query"]
        if "entry_type" in found:
            return [batch]
        if "results.eln.lab_ids:any" in found:
            return [sample]
        if "entry_id:any" in found:
            return [substrate]
        return [jv, uvvis, batch]  # what refers to the samples (the batch again)

    monkeypatch.setattr(dm.api_calls, "query_all", fake_query_all)
    raw = dm.fetch_entries("https://oasis.example/api", "token", ["B1"])
    assert [_ for _ in queries if _[0] != "entries/archive/query"] == []
    assert all(q["required"] == {"metadata": "*", "data": "*"} for _e, q in queries)
    linked = queries[-1][1]["query"]
    assert linked == {"entry_references.target_entry_id:any": ["s"]}  # no type filter
    assert [e["metadata"]["entry_id"] for e in raw["entries"]] == ["b", "s", "sub", "jv", "uv"]

    dataset = dm.DataManager("https://oasis.example/api", "token").load(["B1"])
    assert dataset.jv["pce"].tolist() == [9]
    groups = {row["group"] for row in dataset.coverage}
    assert {"Substrates", "Other measurements", "JV measurements"} <= groups


def test_load_without_token_refuses(mods):
    with pytest.raises(PermissionError):
        dm.DataManager("https://oasis.example/api", None).load(["B1"])


def test_batch_without_samples_is_reported(mods, monkeypatch):
    monkeypatch.setattr(dm.api_calls, "query_all", lambda *args: [])
    with pytest.raises(LookupError):
        dm.fetch_entries("https://oasis.example/api", "token", ["B1"])


@pytest.mark.parametrize(
    "entry_type, defs, data, group",
    [
        ("peroTF_JVmeasurement", [], {}, "jv"),
        ("peroTF_NewTool_JV", ["baseclasses.solar_energy.jvmeasurement.JVMeasurement"], {}, "jv"),
        ("peroTF_Batch", [], {}, "batch"),
        ("peroTF_Substrate", [], {}, "substrate"),
        (
            "peroTF_CR_SpinBox_SpinCoating",
            ["baseclasses.BaseProcess"],
            {"positon_in_experimental_plan": 3, "samples": [{"lab_id": "S"}]},
            "process",
        ),
        ("peroTF_Process", ["baseclasses.BaseProcess"], {"samples": [{}]}, "process_unplanned"),
        ("peroTF_XRD_XY", ["baseclasses.BaseMeasurement"], {}, "measurement_other"),
        ("something_else", [], {}, "other"),
    ],
)
def test_every_entry_falls_into_a_group(mods, entry_type, defs, data, group):
    metadata = {
        "entry_type": entry_type,
        "section_defs": [{"definition_qualified_name": d} for d in defs],
    }
    assert dm.classify({"metadata": metadata, "data": data}) == group


# ---------------------------------------------------------------------------
# data_manager: the overview the AI gets
# ---------------------------------------------------------------------------


def test_demo_batch_builds_the_overview(demo):
    assert demo.demo
    assert demo.row_counts() == {
        "variations": 2,
        "recipes": 2,
        "jv_by_variation": 4,
        "jv_hysteresis": 2,
        "eqe_by_variation": 2,
        "mppt_by_variation": 2,
        "catalog": len(demo.catalog),
    }
    assert demo.measurement_counts() == {"jv": 24, "eqe": 4, "mppt": 2}


def test_every_process_parameter_is_a_feature(demo):
    catalog = demo.catalog.set_index("feature")
    anneal = _feature(demo, "Absorber", "Annealing temperature [°C]")
    assert catalog.loc[anneal, "values"] == "100 (3), 120 (3)"
    assert catalog.loc[anneal, "samples"] == 6
    time = _feature(demo, "Absorber", "Annealing time [s]")  # the Excel column says min
    assert catalog.loc[time, "values"] == "1800 (6)"
    assert catalog.loc[_feature(demo, "Cleaning", "Time 1 [min]"), "values"] == "10 (6)"
    assert "Layer type" not in set(catalog["parameter"])  # it names the role
    features = demo.features.set_index("sample_id")
    assert features.loc[SAMPLE_100, anneal] == 100.0
    assert features.loc[SAMPLE_120, anneal] == 120.0


def test_samples_get_their_variation_and_recipe(demo):
    assert demo.samples.columns.tolist() == [
        "sample_id",
        "batch",
        "variation",
        "recipe",
        "description",
    ]
    samples = demo.samples.set_index("sample_id")
    # the names the researcher gave (the Variation column of the experiment Excel)
    assert samples.loc[SAMPLE_100, "variation"] == "anneal 100 C"
    assert samples.loc[SAMPLE_120, "variation"] == "anneal 120 C"
    anneal = _feature(demo, "Absorber", "Annealing temperature [°C]")
    recipes = demo.recipes.set_index("recipe")
    assert recipes.loc["R1", anneal] == "100" and recipes.loc["R2", anneal] == "120"
    assert recipes.columns.tolist() == ["samples", "variations", "not_done", anneal]
    variations = demo.variations.set_index("variation")
    assert variations["recipe"].tolist() == ["R1", "R2"]
    assert variations["samples"].tolist() == [3, 3]


def test_features_are_the_same_across_batches_and_plan_positions(mods):
    dataset = dm.DataManager()._build_from_raw(_two_batches())
    tool = _feature(dataset, "ETL", "Tool/GB name")  # step 6 in A, step 8 in B: one feature
    assert dataset.catalog.set_index("feature").loc[tool, "values"] == "Optivap (2), Angstrom (1)"
    result, _notes = qm.run_query(
        qm.QuerySpec(table="jv", values=["pce"], group_by=[tool], stats=["median"]), dataset
    )
    label = dataset.feature_labels[tool]
    assert result[[label, "pce_median"]].values.tolist() == [["Angstrom", 18.0], ["Optivap", 15.5]]


def test_a_reference_without_later_steps_is_a_recipe_of_its_own(mods):
    """Shaped like a real CSS batch: replicates of one recipe under their own names, and a
    reference that skipped the CSS step."""
    names = {"S1": "17min-1", "S2": "17min-1", "S3": "17min-2", "S4": "25min-1", "S5": "Ref-1"}
    processes = [
        _process(1, "Cleaning", list(names), annealing={"time": 600.0}),
        _process(5, "CSS", ["S1", "S2", "S3"], annealing={"time": 1020.0, "temperature": 120.0}),
        _process(5, "CSS", ["S4"], annealing={"time": 1500.0, "temperature": 120.0}),
    ]
    long = dm.pd.DataFrame(dm.process_rows(processes, list(names)), columns=dm.PROCESS_COLUMNS)
    assert "datetime" not in set(long["parameter"])  # NOMAD's time stamps are not parameters
    features, catalog = dm.build_features(long, list(names))
    base = dm.pd.DataFrame(
        {"sample_id": list(names), "batch": "B", "description": list(names.values())}
    )
    samples, recipes, variations = dm.recipes_and_variations(base, features, catalog)
    variations = variations.set_index("variation")
    assert list(variations.index) == ["17min-1", "17min-2", "25min-1", "Ref-1"]
    assert variations["recipe"].tolist() == ["R1", "R1", "R2", "R3"]  # same recipe: replicates
    recipes = recipes.set_index("recipe")
    assert recipes.loc["R3", "not_done"] == "CSS"
    time = catalog[(catalog["role"] == "CSS") & (catalog["parameter"] == "Annealing time [s]")]
    time = time.iloc[0]["feature"]
    # only the deposition time differs; the reference's missing step is no "different value"
    assert recipes.columns.tolist() == ["samples", "variations", "not_done", time]
    assert recipes[time].tolist() == ["1020", "1500", "-"]


def _process(step, name, samples, **fields):
    data = {
        "name": name,
        "positon_in_experimental_plan": step,
        "samples": [{"lab_id": s} for s in samples],
        "datetime": "2026-10-09T16:11:34.041000+00:00",  # NOMAD's time stamp, not a parameter
        **fields,
    }
    return data, {"entry_type": SPIN}


@pytest.mark.parametrize(
    "class_name, path, unit",
    [
        (SPIN, "annealing.time", "s"),
        (SPIN, "annealing.temperature", "°C"),
        (SPIN, "quenching.anti_solvent_dropping_time", "s"),  # declared in a subclass
        ("peroTF_TFL_PEROvap_Evaporation", "organic_evaporation[0].target_rate", "angstrom/s"),
        (SPIN, "layer[0].layer_type", None),
        (SPIN, "no.such.path", None),
        ("UnknownClass", "annealing.time", None),
    ],
)
def test_units_come_from_the_schema(mods, class_name, path, unit):
    assert dm.schema_unit(class_name, path) == unit


def test_jv_statistics_per_variation(demo):
    stats = demo.jv_variation.set_index(["variation", "direction"])
    low, high = ("anneal 100 C", "reverse"), ("anneal 120 C", "reverse")
    assert stats.loc[low, "pce_max"] == pytest.approx(18.9)
    assert stats.loc[high, "pce_max"] == pytest.approx(20.3)
    assert stats.loc[high, "pce_median"] > stats.loc[low, "pce_median"]
    assert stats.loc[low, "samples"] == 3
    assert stats.loc[low, "curves"] == 6
    assert stats.loc[low, "excluded"] == 0
    hysteresis = demo.jv_hysteresis.set_index("variation")
    assert hysteresis.loc["anneal 100 C", "pairs"] == 6
    assert 0 < hysteresis.loc["anneal 100 C", "hysteresis_index_median"] < 10


def _cycles_dataset():
    rows = dm.jv_rows(
        "S",
        [
            ({"data_file": f"S.px1Cycle_{cycle}.jv.csv", "jv_curve": [curve]}, {})
            for cycle, curve in (
                (0, {**WORKING, "cell_name": "c [1]", "efficiency": 18.0}),
                (1, {**WORKING, "cell_name": "c [1]", "efficiency": 15.0}),
            )
        ],
    )
    samples = dm.pd.DataFrame(
        {"sample_id": ["S"], "batch": ["B"], "variation": ["V1"], "recipe": ["R1"]}
    )
    samples["description"] = ""
    jv = dm._validated_frame(dm.JVRow, rows, "jv")
    return dm.Dataset(batch_ids=["B"], samples=samples, jv=jv)


def test_each_pixel_keeps_its_best_cycle_like_jv_analysis(mods):
    dataset = _cycles_dataset()
    stats = dm.jv_by_variation(dataset.jv, dataset.samples)
    assert stats["curves"].tolist() == [1] and stats["pce_max"].tolist() == [18.0]
    # every cycle on request
    spec = qm.QuerySpec(table="jv", values=["pce"], group_by=["cycle"], best_cycle=False)
    result, _notes = qm.run_query(spec, dataset)
    assert result["pce_max"].tolist() == [18.0, 15.0]


def test_jv_rows_are_converted_like_jv_analysis_shows_them(demo):
    first = demo.jv[demo.jv["sample_id"] == SAMPLE_100].iloc[0]
    assert first["direction"] == "reverse"  # "Current density [1]"
    assert first["illumination"] == "light"
    assert first["pixel"] == "px1"
    assert first["active_area"] == pytest.approx(0.105)
    assert first["pce"] == pytest.approx(18.4)
    assert first["jsc"] == pytest.approx(21.8)
    assert first["excluded"] == ""
    assert first["ff"] == pytest.approx(75.09, abs=0.01)  # stored as a fraction
    assert first["jmpp"] > 0
    assert set(demo.jv["direction"]) == {"reverse", "forward"}


def test_curves_of_cells_that_do_not_work_are_left_out(mods):
    dead = {"fill_factor": 0.25, "open_circuit_voltage": 0.016, "short_circuit_current_density": 8}
    rows = dm.jv_rows(
        "S1",
        [
            (
                {
                    "data_file": "S1.px1Cycle_0.jv.csv",
                    "jv_curve": [
                        {**WORKING, "cell_name": "Current density [1] [mA/cm^2]", "efficiency": 15},
                        {**dead, "cell_name": "Current density [2] [mA/cm^2]", "efficiency": 0.03},
                    ],
                },
                {},
            )
        ],
    )
    jv = dm._validated_frame(dm.JVRow, rows, "jv")
    assert jv["cell"].tolist() == ["Current density [1]", "Current density [2]"]  # unit dropped
    assert jv.loc[0, "excluded"] == ""
    assert "Voc 0.016 V outside" in jv.loc[1, "excluded"]
    samples = dm.pd.DataFrame({"sample_id": ["S1"], "variation": ["A"]})
    stats = dm.jv_by_variation(jv, samples).set_index("direction")
    assert stats.loc["reverse", "curves"] == 1 and stats.loc["reverse", "excluded"] == 0
    assert stats.loc["forward", "curves"] == 0 and stats.loc["forward", "excluded"] == 1
    # NOMAD stores Jsc positive for a working cell (JV-Analysis shows it negated)
    assert dm.jv_filter_reason(15, 70, 1.1, 20) == ""
    assert dm.jv_filter_reason(15, 70, 1.1, -5) == "Jsc <= 0 (no photocurrent)"


def test_internal_and_repeated_fields_are_not_sent(mods):
    data = {
        "name": "Spin Coating",
        "method": "Spin Coating",
        "layer": [{"layer_type": "Absorber", "layer_material": "Pb1I2"}],
        "solution": [
            {
                "solution_details": {
                    "solvent": [
                        {
                            "name": "Ethanol 0.08 milliliter",
                            "chemical_2": {"name": "Ethanol", "load_data": False},
                        }
                    ]
                }
            }
        ],
    }
    skipped = dm.Counter()
    parameters = dm._entry_parameters(data, {"entry_type": SPIN}, skipped)
    assert [(label, value) for label, _path, value in parameters] == [("Solvent 1 name", "Ethanol")]
    assert skipped["internal"] == 4 and skipped["repeated"] == 1
    assert dm._role(data) == "Absorber"


def test_variations_are_sorted_like_people_number_them(mods):
    frame = dm.pd.DataFrame({"variation": ["Ref-1", "17min-10", "17min-2", "25min-1"]})
    assert dm._variation_order(frame)["variation"].tolist() == [
        "17min-2",
        "17min-10",
        "25min-1",
        "Ref-1",
    ]


def test_mppt_summary_and_stored_fit_in_hours(demo):
    row = demo.mppt.set_index("sample_id").loc[SAMPLE_100]
    assert row["duration_h"] == pytest.approx(12.0)
    assert row["power_start"] == pytest.approx(18.0)  # sign made positive
    assert row["end_vs_max_percent"] == pytest.approx(85.0)
    assert row["T95_h"] == pytest.approx(30000 / 3600)


def test_invalid_values_become_empty_not_zero(mods):
    rows = dm.jv_rows(
        "S1",
        [({"jv_curve": [{"cell_name": "A", "efficiency": "n/a", "fill_factor": [1, 2]}]}, {})],
    )
    frame = dm._validated_frame(dm.JVRow, rows, "jv")
    assert frame.loc[0, "pce"] is None
    assert frame.loc[0, "ff"] is None
    assert frame.loc[0, "direction"] == ""


def test_empty_raw_data_gives_empty_tables(mods):
    dataset = dm.DataManager()._build_from_raw({"batch_ids": ["B"]})
    assert dataset.samples.empty
    assert dataset.jv.empty
    assert dataset.tables() == {}


def test_coverage_says_what_was_found_and_what_is_sent(demo):
    coverage = {row["group"]: row for row in demo.coverage}
    assert coverage["JV measurements"]["entries"] == 12
    assert coverage["JV measurements"]["not_sent"] == "the curve data points"
    process = coverage["Process steps of the experiment plan"]["sent"]
    assert process.startswith(f"{len(demo.processes)} parameter values as {len(demo.catalog)}")
    assert "datetime" in coverage["Samples"]["not_sent"]
    missing = demo.not_included()
    assert any("Storage in N2 glovebox" in text for text in missing)
    assert any("peroTF_UVvisMeasurement" in text for text in missing)
    text = demo.context_text(200_000)
    assert "Not in this dataset:" in text and "peroTF_UVvisMeasurement" in text


def test_the_prompt_holds_the_overview_not_every_curve(demo):
    text = demo.context_text(200_000)
    assert "Batches: KIT_Demo_20261201_AnnealDemo (demo data)" in text
    assert "Made-up demo" in text  # the batch description
    assert "Samples: 6 in 2 variation(s)" in text
    assert "Loaded for lookups: jv 24 rows, eqe 4 rows, mppt 2 rows" in text
    for name in demo.tables():
        assert f"=== table {name} " in text
    assert "Chlorobenzene" in text and "Annealing temperature [°C]" in text
    assert "=== table jv (" not in text and "process_steps" not in text  # on request only
    assert len(text) < 12_000
    assert "\r" not in text  # the same line ends on every platform


def test_the_prompt_shrinks_to_the_budget_and_names_what_is_left_out(demo):
    full = len(demo.context_text(200_000))
    text = demo.context_text(4_500)
    assert len(text) <= 4_500 < full
    assert "=== table variations " in text
    # what does not fit is always named, even when the last table is dropped whole
    assert dm.LEFT_OUT_MARK in text
    assert text.splitlines()[-1].endswith("catalog]")


def test_empty_columns_are_not_sent(demo):
    text = demo.context_text(200_000)
    recipes_header = text.split("=== table recipes (2 rows) ===\n", 1)[1].split("\n", 1)[0]
    assert "not_done" not in recipes_header  # no recipe lacks a step


# ---------------------------------------------------------------------------
# query_manager: the lookups the AI makes
# ---------------------------------------------------------------------------


def test_query_blocks_are_taken_out_and_checked(mods):
    text, specs, errors = qm.extract_query_specs(
        "Let me look.\n```query\n"
        '{"table": "jv", "values": ["pce"], "group_by": ["variation"]}\n'
        "```\n```query\n{not json}\n```\n```query\n"
        '{"table": "jv", "code": "import os"}\n```'
    )
    assert text == "Let me look."
    assert [spec.group_by for spec in specs] == [["variation"]]
    assert len(errors) == 2 and "code" in errors[1]


def test_a_query_gives_the_numbers_the_overview_gives(demo):
    anneal = _feature(demo, "Absorber", "Annealing temperature [°C]")
    spec = qm.QuerySpec(
        table="jv", values=["pce"], group_by=[anneal], where={"direction": ["reverse"]}
    )
    result, _notes = qm.run_query(spec, demo)
    label = demo.feature_labels[anneal]
    assert result[label].tolist() == [100.0, 120.0]
    assert result["pce_median"].tolist() == pytest.approx([18.2, 19.65])
    assert result["samples"].tolist() == [3, 3]


def test_samples_can_be_grouped_without_measurements(demo):
    anneal = _feature(demo, "Absorber", "Annealing temperature [°C]")
    result, _notes = qm.run_query(
        qm.QuerySpec(table="samples", group_by=["variation", anneal]), demo
    )
    assert result["variation"].tolist() == ["anneal 100 C", "anneal 120 C"]
    assert result["rows"].tolist() == [3, 3]


def test_a_failed_query_tells_the_model_what_exists(demo):
    message, shown = qm.lookup('```query\n{"table": "jv", "values": ["efficiency"]}\n```', demo)
    assert "failed" in message and "pce" in message and "feature ids" in message
    assert shown[0]["table"] is None and "efficiency" in shown[0]["error"]
    assert qm.lookup("No queries here.", demo) is None
    with pytest.raises(qm.QueryError, match="no rows"):
        qm.run_query(qm.QuerySpec(table="jv", where={"variation": ["nope"]}), demo)


def test_long_results_are_cut(demo, monkeypatch):
    monkeypatch.setattr(qm, "MAX_RESULT_ROWS", 3)
    result, notes = qm.run_query(qm.QuerySpec(table="jv", group_by=["sample_id"]), demo)
    assert len(result) == 3 and "only the first 3 of 6" in notes[-1]


def test_the_query_help_names_a_real_feature(demo):
    help_text = qm.query_help(demo)
    assert "```query" in help_text and "best_cycle" in help_text
    example = help_text.split('"group_by": ["', 1)[1].split('"', 1)[0]
    assert example in set(demo.catalog["feature"])


# ---------------------------------------------------------------------------
# plot_manager: the charts a model asks for
# ---------------------------------------------------------------------------


def test_plot_blocks_are_taken_out_and_checked(mods):
    text, specs, errors = pm.extract_plot_specs(
        "Result:\n```plot\n"
        '{"table": "jv", "kind": "box", "x": "description", "y": "pce", "color": "direction"}\n'
        "```\nDone.\n```plot\n{not json}\n```\n```plot\n"
        '{"table": "jv", "kind": "box", "y": "pce", "code": "import os"}\n```'
    )
    assert text == "Result:\n\nDone."
    assert [spec.y for spec in specs] == ["pce"]
    assert len(errors) == 2  # bad JSON, and an unknown field
    assert "code" in errors[1]


def test_a_plot_block_still_streaming_in_is_not_shown(mods):
    assert pm.streaming_text('PCE:\n```plot\n{"table": "jv", "ki') == "PCE:"
    assert pm.streaming_text('Looking.\n```query\n{"table": "jv"}\n```') == "Looking."
    assert pm.streaming_text('Looking.\n```query\n{"tab') == "Looking."
    assert pm.streaming_text("plain answer") == "plain answer"


def test_box_plot_of_pce_per_description(demo):
    spec = pm.PlotSpec(table="jv", kind="box", x="description", y="pce", color="direction")
    figure = pm.build_figure(spec, demo.plot_table("jv"))
    assert isinstance(figure, go.Figure)
    assert {trace.name for trace in figure.data} == {"reverse", "forward"}
    assert set(figure.data[0].x) == {"anneal 100 C", "anneal 120 C"}


def test_charts_can_group_by_a_feature(demo):
    anneal = _feature(demo, "Absorber", "Annealing temperature [°C]")
    spec = pm.PlotSpec(
        table="jv",
        kind="bar",
        x=anneal,
        y="pce",
        aggregate="max",
        filters={"direction": ["reverse"]},
    )
    figure = pm.build_figure(spec, demo.plot_table("jv"), labels=demo.feature_labels)
    assert sorted(figure.data[0].y) == pytest.approx([18.9, 20.3])
    assert figure.layout.xaxis.title.text == demo.feature_labels[anneal]


def test_unknown_column_is_reported_not_drawn(demo):
    spec = pm.PlotSpec(table="jv", kind="scatter", x="voc", y="efficiency_percent")
    with pytest.raises(pm.PlotSpecError, match="efficiency_percent"):
        pm.build_figure(spec, demo.plot_table("jv"))


def test_table_that_was_not_loaded_is_reported(mods):
    dataset = dm.DataManager()._build_from_raw(_two_batches())  # no EQE measurements
    spec = pm.PlotSpec(table="eqe", kind="box", y="bandgap_eqe")
    with pytest.raises(pm.PlotSpecError, match="not loaded"):
        pm.build_figure(spec, dataset.plot_table("eqe"))


def test_spec_help_lists_the_loaded_columns(demo):
    help_text = pm.spec_help(demo.plot_columns())
    assert "```plot" in help_text
    assert "pce" in help_text and "feature ids" in help_text


# ---------------------------------------------------------------------------
# llm_backends: the KIT KI-Toolbox, KIT-hosted models only
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model, allowed",
    [
        ("alias.simple-local", True),  # Mistral 4 Small
        ("alias.medium-local", True),  # DeepSeek V4 Flash
        ("alias.complex-local", True),  # GLM-5.3 Flash
        ("kit.mistral-small-4-119b-a8b", False),  # KIT-hosted, but not on the list
        ("alias.standard-local", False),  # carries its own system prompt
        ("standard-local", False),
        ("alias.medium-claude", False),
        ("alias.simple-gpt", False),
        ("azure.gpt-6-luna", False),
        ("google.claude-sonnet-5.5", False),
        ("", False),
        (None, False),
    ],
)
def test_only_the_three_kit_hosted_models_are_allowed(mods, model, allowed):
    assert lb.is_allowed_model(model) is allowed


def test_the_model_list_is_the_three_local_aliases(mods):
    assert lb.MODELS == {
        "alias.simple-local": "Mistral 4 Small",
        "alias.medium-local": "DeepSeek V4 Flash",
        "alias.complex-local": "GLM-5.3 Flash",
    }
    assert all(m.endswith("-local") and "standard" not in m for m in lb.MODELS)
    assert lb.DEFAULT_MODEL in lb.MODELS


@pytest.mark.parametrize(
    "url, ok",
    [
        ("", True),  # the default
        ("https://ki-toolbox.scc.kit.edu/api/v1/", True),
        ("https://litellm.scc.kit.edu", True),
        ("http://ki-toolbox.scc.kit.edu/api/v1", False),  # not https
        ("https://api.openai.com/v1", False),
        ("https://ki-toolbox.scc.kit.edu.example.com/api/v1", False),
        ("https://notkit.edu/api", False),
    ],
)
def test_the_endpoint_must_be_at_kit(mods, monkeypatch, url, ok):
    monkeypatch.setenv("PEROTF_KIT_TOOLBOX_URL", url)
    if ok:
        assert lb.toolbox_url().startswith("https://") and not lb.toolbox_url().endswith("/")
    else:
        with pytest.raises(ValueError, match="kit.edu"):
            lb.toolbox_url()


class _FakeOpenAI:
    """chat.completions.create(stream=True) yields the given text in pieces."""

    def __init__(self, pieces=(), fail=None, served_by="deepseek-v4-flash", turns=None):
        self.requests = []
        self._pieces = pieces
        self._turns = list(turns or [])  # pieces per request, in order
        self._fail = fail
        self._served_by = served_by
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        # A copy: the backend appends the answer to the same list afterwards
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        if self._fail:
            raise self._fail
        pieces = self._turns.pop(0) if self._turns else self._pieces
        for index, piece in enumerate(pieces):
            finish = "stop" if index == len(pieces) - 1 else None
            delta = SimpleNamespace(content=piece)
            yield SimpleNamespace(
                model=self._served_by,
                choices=[SimpleNamespace(delta=delta, finish_reason=finish)],
            )


def test_backend_refuses_a_model_not_on_the_list(mods):
    with pytest.raises(ValueError, match="KIT-hosted"):
        lb.KitToolboxBackend("key", "alias.medium-gpt", client=_FakeOpenAI())


def test_backend_refuses_an_endpoint_outside_kit(mods, monkeypatch):
    monkeypatch.setenv("PEROTF_KIT_TOOLBOX_URL", "https://api.openai.com/v1")
    with pytest.raises(ValueError, match="kit.edu"):
        lb.KitToolboxBackend("key", "alias.medium-local")


def test_backend_checks_the_model_again_before_every_request(mods):
    client = _FakeOpenAI(["hi"])
    backend = lb.KitToolboxBackend("key", "alias.medium-local", client=client)
    backend.start("instructions", "DATASET")
    backend.model = "alias.medium-gpt"
    with pytest.raises(ValueError):
        backend.ask("question")
    assert client.requests == []


def test_backend_streams_and_keeps_the_conversation(mods):
    client = _FakeOpenAI(["<think>private</think>The ", "best is ", "120 C."])
    backend = lb.KitToolboxBackend("key", "alias.medium-local", client=client)
    backend.start("instructions", "DATASET text")
    seen = []
    reply = backend.ask("Which is best?", on_text=seen.append)
    assert reply.text == "The best is 120 C."
    assert reply.model == "deepseek-v4-flash"
    assert seen[-1] == "The best is 120 C."
    request = client.requests[0]
    assert request["model"] == "alias.medium-local"
    assert request["stream"] is True
    assert request["messages"][0] == {"role": "system", "content": "instructions\n\nDATASET text"}
    assert backend.messages[-1] == {"role": "assistant", "content": "The best is 120 C."}

    backend.model = "alias.complex-local"  # another model answers the next question
    backend.ask("And why?")
    assert client.requests[1]["model"] == "alias.complex-local"
    roles = [m["role"] for m in client.requests[1]["messages"]]
    assert roles == ["system", "user", "assistant", "user"]


def test_backend_runs_lookups_and_answers_again(mods):
    query = '```query\n{"table": "jv", "values": ["pce"]}\n```'
    client = _FakeOpenAI(turns=[["Let me look.\n", query], ["PCE is 19 %."]])
    backend = lb.KitToolboxBackend("key", "alias.medium-local", client=client)
    backend.start("instructions", "DATASET")

    def lookup(text):
        if "```query" not in text:
            return None
        return "RESULT pce_median 19", [{"query": "q", "table": None, "error": ""}]

    reply = backend.ask("PCE?", lookup=lookup)
    assert reply.text == "PCE is 19 %." and len(reply.lookups) == 1
    assert len(client.requests) == 2
    assert client.requests[1]["messages"][-1] == {"role": "user", "content": "RESULT pce_median 19"}
    roles = [m["role"] for m in backend.messages]
    assert roles == ["system", "user", "assistant", "user", "assistant"]


def test_backend_stops_after_the_allowed_lookup_rounds(mods):
    query = '```query\n{"table": "jv"}\n```'
    client = _FakeOpenAI(turns=[[query]] * (lb.MAX_LOOKUP_ROUNDS + 1))
    backend = lb.KitToolboxBackend("key", "alias.medium-local", client=client)
    backend.start("instructions", "DATASET")
    reply = backend.ask("PCE?", lookup=lambda text: ("result", [{}]))
    assert len(client.requests) == lb.MAX_LOOKUP_ROUNDS + 1
    assert any("more lookups than allowed" in note for note in reply.notes)


def test_reasoning_is_not_shown(mods):
    assert lb.strip_reasoning("<think>a\nb</think>\nAnswer") == "Answer"
    assert lb.strip_reasoning('<details type="reasoning" done="true">x</details>Answer') == "Answer"
    assert lb.strip_reasoning("<think>still thinking") == ""


def test_backend_failure_leaves_the_conversation_unchanged(mods):
    backend = lb.KitToolboxBackend(
        "key", "alias.medium-local", client=_FakeOpenAI(fail=RuntimeError("down"))
    )
    backend.start("instructions", "DATASET")
    with pytest.raises(RuntimeError):
        backend.ask("question")
    assert len(backend.messages) == 1


def test_requests_hold_the_tables_and_the_question_only(demo):
    token, key = "nomad-secret-token", "toolbox-secret-key"
    client = _FakeOpenAI(["ok"])
    backend = lb.KitToolboxBackend(key, "alias.simple-local", client=client)
    backend.start(
        lb.system_prompt(pm.spec_help(demo.plot_columns()), qm.query_help(demo)),
        demo.context_text(lb.CONTEXT_CHARS),
    )
    backend.ask("Which is best?")
    sent = repr(client.requests)
    assert token not in sent and key not in sent
    assert "anneal 120 C" in sent and "Which is best?" in sent and "```query" in sent


def test_api_key_comes_from_the_environment(mods, monkeypatch):
    assert lb.api_key_from_env() is None
    monkeypatch.setenv("PEROTF_KIT_TOOLBOX_API_KEY", "  kit-key ")
    assert lb.api_key_from_env() == "kit-key"


def _bare(error_class):
    """An instance of an openai error class without its HTTP response (only the type counts)."""
    return error_class.__new__(error_class)


def test_errors_are_described_in_words_without_the_key(mods):
    assert "does not know this model" in lb.describe_error(_bare(openai.NotFoundError))
    assert "rejected the API key" in lb.describe_error(_bare(openai.AuthenticationError))
    assert "limits how many" in lb.describe_error(_bare(openai.RateLimitError))
    assert "took too long" in lb.describe_error(_bare(openai.APITimeoutError))
    assert "could not be reached" in lb.describe_error(_bare(openai.APIConnectionError))
    assert lb.describe_error(ValueError("bad model")) == "bad model"
    leaked = lb.describe_error(RuntimeError("Bearer sk-12345 refused"), secret="sk-12345")
    assert "sk-12345" not in leaked and "[API key]" in leaked


# ---------------------------------------------------------------------------
# gui_components
# ---------------------------------------------------------------------------


def test_markdown_is_rendered_without_live_html(mods):
    rendered = gc.render_markdown(
        "**bold** <script>alert(1)</script> [x](javascript:alert(1)) ![p](https://e.x/?d=1)"
    )
    assert "<strong>bold</strong>" in rendered
    assert "<script>" not in rendered
    assert "javascript:" not in rendered
    assert "<img" not in rendered


class _FakeBackend:
    def __init__(self, key, model):
        self.key, self.model, self.questions = key, model, []

    def start(self, instructions, dataset_text):
        self.instructions, self.dataset_text = instructions, dataset_text

    def ask(self, question, on_text, on_status, lookup=None):
        self.questions.append(question)
        _message, shown = lookup(
            '```query\n{"table": "jv", "values": ["pce"], "group_by": ["variation"]}\n```'
        )
        return lb.Reply(
            text='Better at 120 C.\n```plot\n{"table": "jv", "kind": "box", '
            '"x": "description", "y": "pce"}\n```',
            model="deepseek-v4-flash",
            lookups=shown,
        )

    def close(self):
        pass


def test_app_starts_without_nomad_and_runs_a_chat(mods, monkeypatch):
    monkeypatch.setattr(lb, "KitToolboxBackend", _FakeBackend)
    ui = gc.AssistantApp(None, None, FIXTURE_PATH)
    assert [value for _label, value in ui.model.options] == list(lb.MODELS)
    assert ui.model.value == "alias.medium-local"  # a model is selected from the start
    assert ui.start_button.disabled  # no data, no key
    ui._on_load_demo(None)
    assert "Samples:</b> 6" in ui.preview.value
    ui.preview_toggle.value = True
    assert "Chlorobenzene" in ui.preview_text.value
    ui.key_input.value = "session-key"
    assert not ui.start_button.disabled

    ui._start_chat()
    assert ui.backend.key == "session-key"
    assert "Chlorobenzene" in ui.backend.dataset_text
    ui._ask("Which annealing is better?")
    assert ui.backend.questions == ["Which annealing is better?"]
    figures = [w for w in ui.chat_log.children if isinstance(w, go.FigureWidget)]
    assert len(figures) == 1
    meta = ui.chat_log.children[-1].value
    assert "DeepSeek V4 Flash" in meta and "deepseek-v4-flash" in meta
    lookups = ui.chat_log.children[-2].value  # what the AI looked up, folded
    assert "Data the AI looked up (1 lookup)" in lookups and "anneal 120 C" in lookups
    assert ui.transcript[-1]["text"] == "Better at 120 C."
    page = gc.transcript_html(ui.transcript, "chat")
    assert "Which annealing is better?" in page and "plotly" in page
    assert "Data the AI looked up" in page

    ui.model.value = "alias.complex-local"  # the chat goes on with the other model
    assert ui.backend.model == "alias.complex-local"


def test_preview_shows_what_nomad_has(mods):
    ui = gc.AssistantApp(None, None, FIXTURE_PATH)
    assert not hasattr(ui, "kinds")  # no ticks: the AI looks up what it needs
    ui._on_load_demo(None)
    assert "Samples:</b> 6 in 2 variations" in ui.preview.value
    assert "Found in NOMAD: 33 entries" in ui.preview.value
    assert "Other measurements" in ui.preview.value  # the UV-Vis entry is not sent
    assert "33 NOMAD entries" in ui.load_status.value


def test_a_failed_question_never_shows_the_key(mods, monkeypatch):
    class _Failing(_FakeBackend):
        def ask(self, question, on_text, on_status, lookup=None):
            raise RuntimeError(f"401 for key {self.key}")

    monkeypatch.setattr(lb, "KitToolboxBackend", _Failing)
    ui = gc.AssistantApp(None, None, FIXTURE_PATH)
    ui._on_load_demo(None)
    ui.key_input.value = "very-secret-key"
    ui._start_chat()
    ui._ask("q")
    shown = " ".join(getattr(w, "value", "") for w in ui.chat_log.children)
    assert "very-secret-key" not in shown and "[API key]" in shown


def test_a_configured_key_hides_the_key_field(mods, monkeypatch):
    monkeypatch.setenv("PEROTF_KIT_TOOLBOX_API_KEY", "oasis-key")
    ui = gc.AssistantApp(None, None, FIXTURE_PATH)
    assert ui.key_input.layout.display == "none"
    assert "configured on this Oasis" in ui.key_note.value
    ui._on_load_demo(None)
    assert not ui.start_button.disabled


def test_initialize_ui_without_login_builds_the_app(mods, monkeypatch):
    class _NoLogin:
        def __init__(self, *args):
            self.api_client = SimpleNamespace(get_api_url=lambda: "https://oasis.example/api")

        def authenticate_with_token(self, token):
            raise ValueError("no token")

    monkeypatch.setattr(app_module, "AuthenticationManager", _NoLogin)
    ui = app_module.initialize_ui()
    assert ui.children  # manual panel and the assistant
    assert app_module.DEMO_FIXTURE_PATH == FIXTURE_PATH


def test_the_layout_adapts_to_the_screen(mods):
    ui = gc.AssistantApp(None, None, FIXTURE_PATH)
    columns = next(
        w for w in ui.widget.children if isinstance(w, gc.widgets.HBox) and ui._left in w.children
    )
    left, splitter, right = columns.children
    assert "ai-left" in left._dom_classes and "ai-splitter" in splitter._dom_classes
    assert ui.chat_log.layout.height is None  # the CSS sizes it to the window
    assert "ai-chat-log" in ui.chat_log._dom_classes and "resize: vertical" in gc.STYLE
    # the script runs in the browser from an Output in the tree (it is empty outside a kernel)
    assert any(isinstance(w, gc.widgets.Output) for w in ui.widget.children)
    assert "Plotly.Plots.resize" in gc.LAYOUT_SCRIPT and "ai-splitter" in gc.LAYOUT_SCRIPT
