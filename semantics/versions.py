"""Fail when a metric's definition changes under the same version, or a metric loses its version or
owner.

`make metric-versions` compares dbt's parse of `origin/main` with the working tree's."""

import hashlib
import json
import os
import posixpath
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO = Path(__file__).resolve().parents[1]
BASE = "origin/main"
PROJECT = "models"
PROJECT_FILE = f"{PROJECT}/dbt_project.yml"
MAX_VERSION = 2**53 - 1
WORDING = {"description", "label"}
PLACE = {"metadata"}
UNVERSIONED_META = {"version", "owner"}
Block = dict[str, Any]


# dbt skips the nodes it created before its parse began. A wall clock that steps back during the
# parse makes later nodes look older, so the run fails with errors that name no clock: an unset
# `node_relation`, an `IndexError`, or "unable to infer all dependencies".
CLOCK_STEP = 0.1


def again_after_clock_step[R](
    run: Callable[[], R],
    failed: Callable[[R], bool],
    wall: Callable[[], float] = time.time,
    steady: Callable[[], float] = time.monotonic,
) -> tuple[R, bool]:
    """Run `run`, and once more if it failed while the wall clock stepped back; say if it did."""
    wall_start, steady_start = wall(), steady()
    first = run()
    stepped_back = (steady() - steady_start) - (wall() - wall_start) > CLOCK_STEP
    if not (stepped_back and failed(first)):
        return first, False
    return run(), True


class GateError(Exception):
    """Raised when the comparison cannot be made."""


class Unreadable(Exception):
    """Raised when a tree's definitions cannot be read."""


@dataclass(frozen=True)
class Metric:
    version: object
    owner: object
    definition: Block

    @property
    def digest(self) -> str:
        text = json.dumps(self.definition, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], capture_output=True, cwd=repo)  # noqa: S603, S607


def first_line(result: subprocess.CompletedProcess[bytes]) -> str:
    lines = result.stderr.decode(errors="replace").strip().splitlines()
    return lines[0] if lines else f"exit status {result.returncode}"


def base_commit(repo: Path, base: str = BASE) -> str:
    """Return the commit `base` names; GateError when HEAD does not contain it."""
    found = git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    if found.returncode != 0:
        raise GateError(
            f"{base} is not in this clone, so the metrics cannot be compared with it:"
            f" run `git fetch origin main` and try again"
        )
    commit = found.stdout.decode().strip()
    if git(repo, "merge-base", "--is-ancestor", commit, "HEAD").returncode != 0:
        raise GateError(
            f"HEAD does not contain {base}, so a version another change published there could be"
            f" published again here: merge {base} into this branch and run the gate again"
        )
    return commit


def project_folders(text: str) -> list[str]:
    """The project folder and each folder a `*-paths` setting names."""
    project = yaml.safe_load(text) or {}
    folders = [PROJECT]
    for key, value in project.items():
        if str(key).endswith("-paths"):
            for entry in value if isinstance(value, list) else [value]:
                folders.append(posixpath.normpath(posixpath.join(PROJECT, entry)))
    return folders


def read_by_dbt(path: str, folders: list[str]) -> bool:
    return any(path == f or path.startswith(f + "/") for f in folders)


def export_commit(repo: Path, commit: str, into: Path) -> bool:
    """Write the files dbt reads from a commit, as stored (no git attributes apply); False when it
    has no dbt project."""
    listed = git(repo, "ls-tree", "-r", "-z", "--full-tree", commit)
    if listed.returncode != 0:
        raise Unreadable(f"git ls-tree of {commit} failed: {first_line(listed)}")
    entries = {}
    for line in filter(None, listed.stdout.decode().split("\0")):
        info, path = line.split("\t", 1)
        entries[path] = info.split()[2]
    if PROJECT_FILE not in entries:
        return False
    shown = git(repo, "cat-file", "blob", entries[PROJECT_FILE])
    folders = project_folders(shown.stdout.decode())
    for path in sorted(p for p in entries if read_by_dbt(p, folders)):
        blob = git(repo, "cat-file", "blob", entries[path])
        if blob.returncode != 0:
            raise Unreadable(f"git cannot read {path}: {first_line(blob)}")
        (into / path).parent.mkdir(parents=True, exist_ok=True)
        (into / path).write_bytes(blob.stdout)
    return True


def export_working(repo: Path, into: Path) -> None:
    """Write the files dbt reads from the working tree's tracked and new files into `into`."""
    if not (repo / PROJECT_FILE).is_file():
        raise Unreadable(f"there is no dbt project at {PROJECT_FILE}")
    folders = project_folders((repo / PROJECT_FILE).read_text())
    listed = git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    for name in sorted(set(listed.stdout.decode().split("\0")) - {""}):
        if read_by_dbt(name, folders) and (repo / name).is_file():
            (into / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repo / name, into / name)


def parse(tree: Path, work: Path, which: str) -> tuple[Block, object]:
    """dbt's semantic manifest of an exported tree, and the project's vars; Unreadable on failure.
    The message never carries dbt's own output."""
    project = tree / PROJECT
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(work),
        "DBT_TARGET_PATH": str(work / "target"),
        "DBT_LOG_PATH": str(work / "logs"),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
        "LEDGER_LAB_DUCKDB_PATH": str(work / "ledger_lab.duckdb"),
    }
    dbt = Path(sys.executable).parent / "dbt"
    command = [str(dbt), "parse", "--no-partial-parse", "--quiet", "--project-dir", str(project)]
    command += ["--profiles-dir", str(project), "--target", "local"]
    done, _ = again_after_clock_step(
        lambda: subprocess.run(command, capture_output=True, text=True, env=env, cwd=work),  # noqa: S603
        lambda done: done.returncode != 0,
    )
    manifest = work / "target" / "semantic_manifest.json"
    if done.returncode != 0 or not manifest.is_file():
        raise Unreadable(
            f"dbt could not parse the {which} tree (the parse ended with exit status"
            f" {done.returncode})"
        )
    project_vars = (yaml.safe_load((project / "dbt_project.yml").read_text()) or {}).get("vars")
    return json.loads(manifest.read_text()), project_vars


def normal(value: Any, drop: Collection[str] = ()) -> Any:
    """The value as compared: `drop` keys and dbt's placements left out, strings stripped."""
    if isinstance(value, dict):
        return {
            str(k): normal(v, drop) for k, v in value.items() if k not in drop and k not in PLACE
        }
    if isinstance(value, list):
        return [normal(v, drop) for v in value]
    if isinstance(value, str):
        return value.strip()
    return value


@dataclass
class Parts:
    metrics: set[str]
    measures: set[str]
    semantic_models: set[str]


def parts(metric: object, granularities: list[str]) -> Parts:
    """The metrics, measures and semantic models a parsed metric names."""
    from metricflow_semantic_interfaces.implementations.filters.where_filter import (
        PydanticWhereFilter,
    )
    from metricflow_semantic_interfaces.implementations.metric import (
        PydanticMetricAggregationParams,
        PydanticMetricInput,
        PydanticMetricInputMeasure,
    )

    found = Parts(set(), set(), set())

    def visit(value: object) -> None:
        if isinstance(value, PydanticMetricInput):
            found.metrics.add(value.name)
        elif isinstance(value, PydanticMetricInputMeasure):
            found.measures.add(value.name)
        elif isinstance(value, PydanticMetricAggregationParams):
            found.semantic_models.add(value.semantic_model)
        elif isinstance(value, PydanticWhereFilter):
            calls = value.call_parameter_sets(granularities).metric_call_parameter_sets
            found.metrics |= {call.metric_reference.element_name for call in calls}
        if isinstance(value, (list, tuple, set)):
            for inner in value:
                visit(inner)
        elif hasattr(value, "__fields__"):
            for field in getattr(value, "__fields__"):  # noqa: B009
                visit(getattr(value, field))

    visit(metric)
    return found


def definitions(manifest: Block, project_vars: object = None) -> dict[str, Metric]:
    """Every metric's definition from a semantic manifest, with the vars it uses."""
    from metricflow_semantic_interfaces.implementations.semantic_manifest import (
        PydanticSemanticManifest,
    )

    parsed = PydanticSemanticManifest.parse_obj(manifest)
    spines = manifest.get("project_configuration") or {}
    granularities = [
        g.name for s in parsed.project_configuration.time_spines for g in s.custom_granularities
    ]
    raw_metrics = {m["name"]: m for m in manifest.get("metrics") or []}
    raw_models = {m["name"]: m for m in manifest.get("semantic_models") or []}
    built = {m.name: parts(m, granularities) for m in parsed.metrics}
    time = normal({k: spines.get(k) for k in ("time_spines", "time_spine_table_configurations")})
    found: dict[str, Metric] = {}
    for name, raw in raw_metrics.items():
        meta = (raw.get("config") or {}).get("meta") or {}
        closure = reached(name, built)
        own = normal(raw)
        own_meta = (own.get("config") or {}).get("meta")
        if isinstance(own_meta, dict):
            own["config"]["meta"] = {k: v for k, v in own_meta.items() if k not in UNVERSIONED_META}
        inputs = {}
        for each in sorted(closure - {name}):
            block = normal(raw_metrics[each], WORDING)
            (block.get("config") or {}).pop("meta", None)
            inputs[each] = block
        measures = set().union(*(built[m].measures for m in closure))
        definition = {
            "metric": own,
            "inputs": inputs,
            "semantic_models": semantic(closure, built, measures, raw_models),
            "time_spines": time,
            "vars": normal(project_vars),
        }
        found[name] = Metric(meta.get("version"), meta.get("owner"), definition)
    return found


def reached(name: str, built: dict[str, Parts]) -> set[str]:
    """The metric and every metric it is built from, transitively."""
    closure: set[str] = set()
    pending = [name]
    while pending:
        current = pending.pop()
        if current in closure:
            continue
        if current not in built:
            raise Unreadable(f"metric {name} is built from metric {current}, which is not defined")
        closure.add(current)
        pending += sorted(built[current].metrics - closure)
    return closure


def semantic(
    closure: set[str], built: dict[str, Parts], measures: set[str], models: dict[str, Block]
) -> dict[str, Block]:
    """The semantic models the metrics read, and those they join through a shared entity."""
    owners = {
        m["name"]: name for name, model in models.items() for m in model.get("measures") or []
    }
    entities = {
        name: {e["name"] for e in model.get("entities") or []} for name, model in models.items()
    }
    reach = {owners[m] for m in measures} | set().union(
        *(built[m].semantic_models for m in closure)
    )
    grown = True
    while grown:
        shared = set().union(*(entities[m] for m in reach))
        joined = {m for m, own in entities.items() if own & shared}
        grown = not joined <= reach
        reach |= joined
    found: dict[str, Block] = {}
    for name in sorted(reach):
        model = normal(models[name], WORDING)
        model["measures"] = [m for m in model.get("measures") or [] if m.get("name") in measures]
        found[name] = model
    return found


def read(tree: Path, work: Path, which: str) -> dict[str, Metric]:
    return definitions(*parse(tree, work, which))


def valid_version(version: object) -> bool:
    return (
        isinstance(version, int) and not isinstance(version, bool) and 1 <= version <= MAX_VERSION
    )


def compare(
    published: dict[str, Metric], current: dict[str, Metric], base: str = BASE
) -> tuple[bool, str]:
    """Whether every metric of `current` keeps its version's promise against `published`."""
    found: list[str] = []
    for name, metric in sorted(current.items()):
        if not valid_version(metric.version):
            found.append(f"metric {name} has no version that is an integer from 1 to 2^53 - 1")
        if not isinstance(metric.owner, str) or not metric.owner.strip():
            found.append(f"metric {name} has no owner")
    changed: list[str] = []
    for name, old in sorted(published.items()):
        new = current.get(name)
        if new is None:
            found.append(f"metric {name} ({base} defines it) is gone or renamed")
            continue
        if not isinstance(new.version, int) or not valid_version(new.version):
            continue
        was = old.version if isinstance(old.version, int) and valid_version(old.version) else 0
        now = new.version
        if now < was:
            found.append(f"metric {name}'s version went down from {was} to {now}")
        elif new.digest != old.digest:
            if now == was:
                found.append(f"metric {name}'s definition changed and its version is still {was}")
            else:
                changed.append(f"{name} {was} to {now}")
    if found:
        lines = "\n".join(f"- {line}" for line in found)
        return (
            False,
            f"metric-versions: these metrics break their versions against {base}:\n{lines}",
        )
    if not published:
        return True, f"metric-versions: {base} defines no metric, so the first ones pass"
    report = f"metric-versions: {len(published)} metrics compared with {base} keep their versions"
    if changed:
        report += f"; changed with a new version: {', '.join(changed)}"
    new = sorted(current.keys() - published.keys())
    return True, report + (f"; new: {', '.join(new)}" if new else "")


# Main's metrics by commit, so tests over one main parse it once.
_PUBLISHED: dict[str, dict[str, Metric]] = {}


def check(repo: Path = REPO, base: str = BASE) -> tuple[bool, str]:
    """Compare the working tree's metrics with `base`'s."""
    commit = base_commit(repo, base)
    with tempfile.TemporaryDirectory(prefix="metric-versions-") as scratch:
        for folder in ("base", "base/tree", "work", "work/tree"):
            (Path(scratch) / folder).mkdir()
        if commit not in _PUBLISHED:
            try:
                has_project = export_commit(repo, commit, Path(scratch) / "base/tree")
                _PUBLISHED[commit] = (
                    read(Path(scratch) / "base/tree", Path(scratch) / "base", f"{base}'s")
                    if has_project
                    else {}
                )
            except Unreadable as e:
                raise GateError(
                    f"{base}'s metrics cannot be read, so nothing is compared: {e}"
                ) from e
        try:
            export_working(repo, Path(scratch) / "work/tree")
            current = read(Path(scratch) / "work/tree", Path(scratch) / "work", "working")
        except Unreadable as e:
            return False, f"metric-versions: the working tree's metrics cannot be read: {e}"
    return compare(_PUBLISHED[commit], current, base)


def main(run: Callable[[], tuple[bool, str]] = check) -> int:
    try:
        ok, report = run()
    except GateError as e:
        print(f"metric-versions: {e}", file=sys.stderr)
        return 1
    print(report, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
