"""Write apps/AI_Assistant/schema_units.json: the unit NOMAD stores each schema quantity in.

NOMAD converts an assigned value to the unit its Quantity declares and stores that magnitude
(see the root CLAUDE.md), so the archive JSON holds numbers without units. The AI Assistant
uses this table to name the unit of every process parameter it sends. The Excel column labels
of process_specs.py are not good enough for that: "Annealing time [min]" is stored in s.

The script reads the schema sources as text (Python AST), it imports nothing from them. Per
class it records its base classes, the unit of each Quantity that declares one and the target
class of each SubSection, for nomad-baseclasses and nomad-perotf. The app resolves a parameter
path like annealing.time from the entry's class through these tables.

Usage (from the repo root, with the backend sources of the nomad-distro-dev checkout):
    python scripts/build_schema_units.py
    python scripts/build_schema_units.py --packages <nomad-distro-dev>/packages
Run it again after a schema change in nomad-baseclasses or nomad-perotf and commit the result.
"""

import argparse
import ast
import json
import subprocess
from datetime import date
from pathlib import Path

DEFAULT_PACKAGES = "//wsl$/Ubuntu/home/joshua/nomad-distro-dev/packages"
SOURCES = {
    "nomad-baseclasses": "src/baseclasses",
    "nomad-perotf": "src/nomad_perotf/schema_packages",
}
OUTPUT = Path(__file__).resolve().parent.parent / "apps" / "AI_Assistant" / "schema_units.json"
# Marks a quantity whose unit differs between two classes of the same name.
AMBIGUOUS = "?"


def _name(node) -> str | None:
    """Class name a base, a section_def or a call refers to."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        # Annealing.m_def -> Annealing; module.Annealing -> Annealing
        return _name(node.value) if node.attr == "m_def" else node.attr
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.replace("/", ".").rsplit(".", 1)[-1] or None
    return None


def _keyword(call: ast.Call, *names):
    for keyword in call.keywords:
        if keyword.arg in names:
            return keyword.value
    return None


def _read_class(node: ast.ClassDef) -> dict:
    units, subsections = {}, {}
    for statement in node.body:
        if not (isinstance(statement, ast.Assign) and isinstance(statement.value, ast.Call)):
            continue
        targets = [t.id for t in statement.targets if isinstance(t, ast.Name)]
        if len(targets) != 1:
            continue
        call, field = statement.value, targets[0]
        kind = _name(call.func)
        if kind == "Quantity":
            unit = _keyword(call, "unit")
            if isinstance(unit, ast.Constant) and isinstance(unit.value, str) and unit.value:
                units[field] = unit.value
        elif kind == "SubSection":
            target = _name(_keyword(call, "section_def", "sub_section"))
            if target:
                subsections[field] = target
    return {
        "bases": [b for b in (_name(base) for base in node.bases) if b],
        "units": units,
        "subsections": subsections,
    }


def _merge(old: dict, new: dict) -> dict:
    """Two classes of the same name: keep everything, mark units that disagree."""
    units = dict(old["units"])
    for field, unit in new["units"].items():
        units[field] = unit if units.get(field, unit) == unit else AMBIGUOUS
    return {
        "bases": old["bases"] + [b for b in new["bases"] if b not in old["bases"]],
        "units": units,
        "subsections": {**new["subsections"], **old["subsections"]},
    }


def _revision(path: Path) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def build(packages: Path) -> dict:
    classes: dict[str, dict] = {}
    revisions = {}
    for package, subdir in SOURCES.items():
        root = packages / package / subdir
        if not root.is_dir():
            raise SystemExit(f"not found: {root}")
        revisions[package] = _revision(packages / package)
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ClassDef):
                    entry = _read_class(node)
                    name = node.name
                    classes[name] = _merge(classes[name], entry) if name in classes else entry
    useful = {
        name: {key: value for key, value in entry.items() if value}
        for name, entry in sorted(classes.items())
        if entry["units"] or entry["subsections"] or entry["bases"]
    }
    return {
        "_comment": "Generated by scripts/build_schema_units.py; do not edit by hand.",
        "generated": date.today().isoformat(),
        "sources": revisions,
        "classes": useful,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--packages", default=DEFAULT_PACKAGES, help="nomad-distro-dev packages")
    parser.add_argument("--output", default=str(OUTPUT))
    args = parser.parse_args()
    table = build(Path(args.packages))
    Path(args.output).write_text(json.dumps(table, indent=1, ensure_ascii=False) + "\n", "utf-8")
    units = sum(len(c.get("units", {})) for c in table["classes"].values())
    print(f"{len(table['classes'])} classes, {units} quantities with a unit -> {args.output}")


if __name__ == "__main__":
    main()
