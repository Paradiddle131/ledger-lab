"""The metric-versions gate (`semantics/versions.py`) under invented edits of the committed project.

Each case runs the gate over a temporary git repository holding `origin/main`, so a changed
metric definition under the same version fails. Cases that depend on how dbt reads a tree
run it whole.
"""

import copy
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from semantics import versions
from tests.models.dbt_build import Build
from tests.semantics.metric_cli import manifest

FOLDER = "semantics/metricflow"
PROJECT_FILE = "models/dbt_project.yml"
GATE_FILES = ["semantics/versions.py"]


def tracked(*paths: str) -> dict[str, str]:
    listed = subprocess.run(
        ["git", "ls-files", "-z", *paths],  # noqa: S607
        cwd=versions.REPO,
        capture_output=True,
        check=True,
    ).stdout.decode()
    return {p: (versions.REPO / p).read_text() for p in listed.split("\0") if p}


REAL = tracked("models", FOLDER, *GATE_FILES)
CONTRACTS = f"{FOLDER}/contracts.yml"
PAYMENTS = f"{FOLDER}/payments.yml"
VERSIONS = {
    m["name"]: m["config"]["meta"]["version"]
    for path, text in REAL.items()
    if path.startswith(FOLDER)
    for m in yaml.safe_load(text).get("metrics") or []
}
CALENDARS = "models/models/calendars/calendars.yml"
Block = dict[str, Any]
Edit = Callable[[dict[str, str]], None]
GIT = ["git", "-c", "user.name=test", "-c", "user.email=test@example.com"]
GIT += ["-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main"]


def run(repo: Path, *args: str) -> str:
    done = subprocess.run([*GIT, *args], cwd=repo, check=True, capture_output=True, text=True)
    return done.stdout


def git_repo(tmp_path: Path, main: dict[str, str] | None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    run(repo, "init", "--quiet")
    (repo / "README.md").write_text("a clone\n")
    write(repo, main or {})
    commit(repo, "main")
    if main is not None:
        run(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def commit(repo: Path, message: str) -> None:
    run(repo, "add", "-A")
    run(repo, "commit", "--quiet", "--allow-empty", "-m", message)


def write(repo: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)


def apply(repo: Path, edit: Edit, files: dict[str, str]) -> None:
    changed = dict(files)
    edit(changed)
    for path in files.keys() - changed.keys():
        (repo / path).unlink()
    write(repo, {p: t for p, t in changed.items() if files.get(p) != t})


def working(tmp_path: Path, edit: Edit, main: dict[str, str] = REAL) -> Path:
    repo = git_repo(tmp_path, main)
    apply(repo, edit, main)
    return repo


def changed_from(main: dict[str, str], edit: Edit) -> dict[str, str]:
    files = dict(main)
    edit(files)
    return files


def replaced(path: str, old: str, new: str) -> Edit:

    def edit(files: dict[str, str]) -> None:
        assert files[path].count(old) == 1, f"{path} no longer holds {old!r} once"
        files[path] = files[path].replace(old, new)

    return edit


def on(path: str, kind: str, name: str, change: Callable[[Block], None]) -> Edit:
    """Writes the block back as YAML; key order and folding are not a change."""

    def edit(files: dict[str, str]) -> None:
        content = yaml.safe_load(files[path])
        (block,) = [b for b in content[kind] if b["name"] == name]
        change(block)
        files[path] = yaml.safe_dump(content, sort_keys=True)

    return edit


def metric(name: str, change: Callable[[Block], None], path: str = CONTRACTS) -> Edit:
    return on(path, "metrics", name, change)


def setting(key: str, value: object) -> Callable[[Block], None]:
    return lambda block: block.update({key: value})


def measure(model: str, name: str, key: str, value: object, path: str = CONTRACTS) -> Edit:
    def change(block: Block) -> None:
        (found,) = [m for m in block["measures"] if m["name"] == name]
        found[key] = value

    return on(path, "semantic_models", model, change)


def bump(name: str, path: str = CONTRACTS) -> Edit:
    """Raises the version in its own text line, so two such edits merge; through the YAML where
    another edit rewrote the file."""

    def edit(files: dict[str, str]) -> None:
        text = files[path]
        was, to = VERSIONS[name], VERSIONS[name] + 1
        line = f"version: {was}}}"
        if f"\n  - name: {name}\n" not in text:
            metric(name, lambda b: b["config"]["meta"].update(version=to), path)(files)
            return
        at = text.index(line, text.index(f"\n  - name: {name}\n"))
        files[path] = text[:at] + f"version: {to}}}" + text[at + len(line) :]

    return edit


def both(*edits: Edit) -> Edit:
    def edit(files: dict[str, str]) -> None:
        for each in edits:
            each(files)

    return edit


def moved(old: str, new: str) -> Edit:
    def edit(files: dict[str, str]) -> None:
        files[new] = files.pop(old)

    return edit


def lines(report: str) -> list[str]:
    return [line for line in report.splitlines() if line.startswith("- ")]


def still(*names: str, raised: int = 0) -> list[str]:
    """The gate's lines for metrics left at the version the repo gives them, plus `raised`."""
    promise = "definition changed and its version is still"
    return [f"- metric {m}'s {promise} {VERSIONS.get(m, 1) + raised}" for m in names]


def all_still() -> list[str]:
    return still(*ALL_METRICS)


FIXED_AWARD_EXPR = "expr: case when award_held_to > 0 then award_held_to end"
NEW_EXPR = "expr: case when award_held_to > 1 then award_held_to end"
PAID_AGAINST_EXPR = "expr: case when award_held_to > 0 then paid end"
REPEATS = "{{ Dimension('payment__entity_id') }} = 'uk-transport'"
PAYMENT_METRICS = [
    "chicago_payment_amount",
    "chicago_payment_rows",
    "chicago_repeat_amount",
    "chicago_repeat_rows",
    "duplicate_payment_amount_rate",
    "duplicate_payment_rate",
]
ALL_METRICS = sorted(
    [
        "constant_currency_spend",
        "extended_contracts",
        "fixed_award",
        "paid_against_fixed_award",
        "paid_over_award",
        "pay_against_appropriation",
        "posted_amount",
        "recalls_after_complaints",
        "recalls_after_complaints_rate",
        "recalls_since_complaints_begin",
        "remaining_commitment",
        "spend_against_award",
        "spend_bases_in_periods",
        "spend_bases_in_years",
        "spend_in_periods",
        "spend_in_years",
        "vehicle_complaints",
        "vehicle_complaints_by_part",
        *PAYMENT_METRICS,
    ]
)

UNPAID = "      measure: unpaid_award\n    config:\n"
READS_A_METRIC = replaced(
    CONTRACTS,
    UNPAID,
    "      measure: unpaid_award\n"
    "    filter: \"{{ Metric('paid_over_award', group_by=['contract']) }} = 0\"\n"
    "    config:\n",
)
OVER_AWARD_EXPR = (
    "        expr: >\n"
    "          case when award_held_to > 0 then\n"
    "            case when difference > 0 then difference else 0 end\n"
    "          end\n"
)


def spine_moved(files: dict[str, str]) -> None:
    text = files[CALENDARS].replace(
        "    time_spine:\n      standard_granularity_column: date_day\n", ""
    )
    columns = (
        "    columns:\n      - name: entity_id\n        data_tests:\n          - not_null\n"
        "      - name: calendar_date\n"
    )
    assert text.count(columns) == 1, "the fiscal calendar's columns moved: update the test"
    files[CALENDARS] = text.replace(
        columns,
        "    time_spine:\n      standard_granularity_column: calendar_date\n"
        + columns
        + "        granularity: day\n",
    )


FAILS: dict[str, tuple[Edit, list[str]]] = {
    "a measure's expression changed, no version": (
        replaced(CONTRACTS, FIXED_AWARD_EXPR, NEW_EXPR),
        still("fixed_award", "spend_against_award"),
    ),
    "the time spine moved": (spine_moved, all_still()),
}


@pytest.mark.parametrize("name", list(FAILS))
def test_a_changed_definition_under_the_same_version_fails_the_gate(
    tmp_path: Path, name: str
) -> None:
    edit, expected = FAILS[name]
    ok, report = versions.check(working(tmp_path, edit))
    assert not ok, report
    assert lines(report) == expected, report


HIDDEN_BY_ATTRIBUTES: dict[str, tuple[dict[str, str], str | None]] = {
    "the metric file export-ignored by the tree's attributes": (
        {".gitattributes": f"{CONTRACTS} export-ignore\n"},
        None,
    ),
}


@pytest.mark.parametrize("name", list(HIDDEN_BY_ATTRIBUTES))
def test_git_attributes_cannot_hide_a_change_on_main(
    tmp_path: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    extra, info = HIDDEN_BY_ATTRIBUTES[name]
    main = {**REAL, **extra}
    edit = (
        (
            lambda files: files.update(
                {CONTRACTS: REAL[CONTRACTS].replace(FIXED_AWARD_EXPR, NEW_EXPR)}
            )
        )
        if CONTRACTS not in extra
        else (lambda files: files.update({CONTRACTS: REAL[CONTRACTS]}))
    )
    repo = working(tmp_path, edit, main)
    if info is not None:
        (repo / ".git/info").mkdir(exist_ok=True)
        (repo / ".git/info/attributes").write_text(info)
    monkeypatch.setattr(versions, "_PUBLISHED", {})
    ok, report = versions.check(repo)
    assert not ok, report
    assert lines(report) == still("fixed_award", "spend_against_award"), report


VAR_EDITS: dict[str, Edit] = {
    "the reporting currency": replaced(
        PROJECT_FILE, "reporting_currency: EUR", "reporting_currency: USD"
    ),
}


def every_version_bumped(files: dict[str, str]) -> None:
    for path in [p for p in files if p.startswith(FOLDER)]:
        files[path] = re.sub(r"(?<=version: )\d+(?=\})", lambda m: str(int(m[0]) + 1), files[path])


@pytest.mark.parametrize("name", list(VAR_EDITS))
def test_a_project_var_is_part_of_every_definition(tmp_path: Path, name: str) -> None:
    ok, report = versions.check(working(tmp_path, VAR_EDITS[name]))
    assert not ok, report
    assert lines(report) == all_still(), report


def test_project_vars_changed_with_every_version_bumped_pass(tmp_path: Path) -> None:
    ok, report = versions.check(working(tmp_path, both(*VAR_EDITS.values(), every_version_bumped)))
    assert ok, report


def test_a_metric_read_in_a_filter_is_part_of_the_definition(tmp_path: Path) -> None:
    main = changed_from(REAL, READS_A_METRIC)
    edit = both(
        replaced(CONTRACTS, OVER_AWARD_EXPR, "        expr: award_held_to\n"),
        bump("paid_over_award"),
    )
    ok, report = versions.check(working(tmp_path, edit, main))
    assert not ok, report
    assert lines(report) == still("remaining_commitment"), report


PAYMENTS_MODEL = "models/models/marts/payments/_payments__models.yml"


def v2_metric(files: dict[str, str]) -> None:
    content = yaml.safe_load(files[PAYMENTS_MODEL])
    (model,) = [m for m in content["models"] if m["name"] == "payments"]
    model["semantic_model"] = {"name": "payments_on_the_model"}
    model["agg_time_dimension"] = "payment_date"
    for column in model["columns"]:
        if column["name"] == "payment_key":
            column["entity"] = {"type": "primary", "name": "payment_on_the_model"}
        if column["name"] == "payment_date":
            column["dimension"] = {"type": "time"}
            column["granularity"] = "day"
    meta = {"owner": "payables-clerk", "term": "award", "role": "input", "version": 1}
    model["metrics"] = [
        {
            "name": "amount_on_the_model",
            "label": "Amount",
            "description": "Not for direct use: invented for a test.",
            "type": "simple",
            "agg": "sum",
            "expr": "amount",
            "config": {"meta": meta},
        }
    ]
    files[PAYMENTS_MODEL] = yaml.safe_dump(content, sort_keys=False)


def v2_dimension_added(files: dict[str, str]) -> None:
    content = yaml.safe_load(files[PAYMENTS_MODEL])
    (model,) = [m for m in content["models"] if m["name"] == "payments"]
    (column,) = [c for c in model["columns"] if c["name"] == "currency"]
    column["dimension"] = {"type": "categorical"}
    files[PAYMENTS_MODEL] = yaml.safe_dump(content, sort_keys=False)


def test_a_metric_on_a_model_entry_is_compared_too(tmp_path: Path) -> None:
    main = changed_from(REAL, v2_metric)
    ok, report = versions.check(working(tmp_path, v2_dimension_added, main))
    assert not ok, report
    assert lines(report) == still("amount_on_the_model"), report


PROBE = "invented-probe-value"


REFUSED: dict[str, tuple[Edit, list[str]]] = {
    "metrics turned off by the project's configuration": (
        lambda files: files.update(
            {PROJECT_FILE: files[PROJECT_FILE] + "\nmetrics:\n  ledger_lab:\n    +enabled: false\n"}
        ),
        [f"metric {m} (origin/main defines it) is gone or renamed" for m in ALL_METRICS],
    ),
    "a file dbt cannot parse": (
        lambda files: files.update({"models/models/probe.sql": f"select '{PROBE}' as a {{{{ \n"}),
        ["the working tree's metrics cannot be read: dbt could not parse the working tree ("],
    ),
}


@pytest.mark.parametrize("name", list(REFUSED))
def test_a_definition_dbt_reads_otherwise_or_cannot_read_fails_the_gate(
    tmp_path: Path, name: str
) -> None:
    edit, expected = REFUSED[name]
    ok, report = versions.check(working(tmp_path, edit))
    assert not ok, report
    for each in expected:
        assert each in report, report
    assert PROBE not in report


def test_a_metric_reading_a_dbt_var_fails_even_when_only_the_var_changes(tmp_path: Path) -> None:
    main = changed_from(
        REAL,
        both(
            replaced(
                CONTRACTS,
                FIXED_AWARD_EXPR,
                "expr: \"case when award_held_to > {{ var('award_floor') }} then"
                ' award_held_to end"',
            ),
            replaced(PROJECT_FILE, "vars:\n", "vars:\n  award_floor: 0\n"),
        ),
    )
    edit = replaced(PROJECT_FILE, "  award_floor: 0\n", "  award_floor: 1000000\n")
    ok, report = versions.check(working(tmp_path, edit, main))
    assert not ok, report
    assert still("fixed_award", "spend_against_award")[0] in lines(report), report


def test_only_what_dbt_reads_is_exported_and_judged(tmp_path: Path) -> None:
    repo = git_repo(tmp_path / "clone", REAL)
    (repo / "docs").mkdir()
    (repo / "docs/readme-link.md").symlink_to("../README.md")
    commit(repo, "a link outside what dbt reads")
    run(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    (repo / ".envrc").write_text(f"export TOKEN={PROBE}\n")
    for where, export in (
        ("working", lambda into: versions.export_working(repo, into)),
        ("base", lambda into: versions.export_commit(repo, "HEAD", into)),
    ):
        into = tmp_path / where
        into.mkdir()
        export(into)
        assert (into / PROJECT_FILE).is_file()
        assert (into / CONTRACTS).is_file()
        assert not (into / "docs").exists()
        assert not (into / ".envrc").exists()


def meta_of(manifest_metrics: list[Block], name: str) -> Block:
    (found,) = [m for m in manifest_metrics if m["name"] == name]
    return found["config"]["meta"]


@pytest.fixture(scope="module")
def committed_once(tmp_path_factory: pytest.TempPathFactory) -> Block:
    work = tmp_path_factory.mktemp("committed")
    repo = git_repo(work, REAL)
    tree = work / "tree"
    tree.mkdir()
    versions.export_working(repo, tree)
    return versions.parse(tree, work, "working")[0]


@pytest.fixture
def committed(committed_once: Block) -> Block:
    """A copy per case, so an edit to the manifest never leaks into the next case."""
    return copy.deepcopy(committed_once)


Change = Callable[[Block], None]


def on_meta(name: str, **values: object) -> Change:
    def change(parsed: Block) -> None:
        meta = meta_of(parsed["metrics"], name)
        for key, value in values.items():
            if value is None:
                meta.pop(key)
            else:
                meta[key] = value

    return change


def on_metric(name: str, key: str, value: object) -> Change:
    def change(parsed: Block) -> None:
        (found,) = [m for m in parsed["metrics"] if m["name"] == name]
        found[key] = value

    return change


def on_measure(name: str, key: str, value: object) -> Change:
    def change(parsed: Block) -> None:
        (found,) = [
            x for s in parsed["semantic_models"] for x in s["measures"] if x["name"] == name
        ]
        found[key] = value

    return change


def changes(*each: Change) -> Change:
    def change(parsed: Block) -> None:
        for one in each:
            one(parsed)

    return change


def renamed(name: str, to: str) -> Change:
    return on_metric(name, "name", to)


def removed(name: str) -> Change:
    def change(parsed: Block) -> None:
        parsed["metrics"] = [m for m in parsed["metrics"] if m["name"] != name]

    return change


def added(parsed: Block) -> None:
    (source,) = [m for m in parsed["metrics"] if m["name"] == "remaining_commitment"]
    new = copy.deepcopy(source)
    new["name"] = "remaining_commitment_again"
    parsed["metrics"].append(new)


def compared(committed: Block, change: Change, before: Change | None = None) -> tuple[bool, str]:
    base, after = copy.deepcopy(committed), copy.deepcopy(committed)
    if before is not None:
        before(base)
        before(after)
    change(after)
    return versions.compare(versions.definitions(base), versions.definitions(after))


def relation_moved(parsed: Block) -> None:
    (found,) = [s for s in parsed["semantic_models"] if s["name"] == "chicago_contracts"]
    found["node_relation"]["alias"] = "another_model"


NO_VERSION = "metric remaining_commitment has no version that is an integer from 1 to 2^53 - 1"
RULE_FAILS: dict[str, tuple[Change, str]] = {
    "a version gone": (on_meta("remaining_commitment", version=None), NO_VERSION),
    "a version of 0": (on_meta("remaining_commitment", version=0), NO_VERSION),
    "a semantic version": (on_meta("remaining_commitment", version="1.1.0"), NO_VERSION),
    "a version that is true": (on_meta("remaining_commitment", version=True), NO_VERSION),
    "a version past 2^53 - 1": (on_meta("remaining_commitment", version=2**53), NO_VERSION),
    "an owner gone": (
        on_meta("remaining_commitment", owner=None),
        "metric remaining_commitment has no owner",
    ),
    "an owner gone with a change and a new version": (
        on_meta(
            "remaining_commitment",
            owner=None,
            version=VERSIONS["remaining_commitment"] + 1,
            term="award",
        ),
        "metric remaining_commitment has no owner",
    ),
    "a metric removed": (
        removed("paid_over_award"),
        "metric paid_over_award (origin/main defines it) is gone or renamed",
    ),
    "a metric renamed": (
        renamed("paid_over_award", "overpaid"),
        "metric paid_over_award (origin/main defines it) is gone or renamed",
    ),
    "a metric's description changed, no version": (
        on_metric("spend_against_award", "description", "Said otherwise."),
        still("spend_against_award")[0][2:],
    ),
    "a metric's label changed, no version": (
        on_metric("spend_against_award", "label", "Award spent"),
        still("spend_against_award")[0][2:],
    ),
    "a metric's role changed, no version": (
        on_meta("fixed_award", role="headline"),
        still("fixed_award")[0][2:],
    ),
    "a semantic model's relation changed, no version": (
        relation_moved,
        still("remaining_commitment")[0][2:],
    ),
    "a measure's aggregation changed, no version": (
        on_measure("unpaid_award", "agg", "max"),
        still("remaining_commitment")[0][2:],
    ),
}


@pytest.mark.parametrize("name", list(RULE_FAILS))
def test_a_metric_without_a_version_an_owner_or_its_promise_fails_the_comparison(
    committed: Block, name: str
) -> None:
    change, expected = RULE_FAILS[name]
    ok, report = compared(committed, change)
    assert not ok, report
    assert f"- {expected}" in report.splitlines(), report


def test_a_version_that_goes_down_fails_the_comparison(committed: Block) -> None:
    ok, report = compared(
        committed, on_meta("paid_over_award", version=8), on_meta("paid_over_award", version=9)
    )
    assert not ok, report
    assert lines(report) == ["- metric paid_over_award's version went down from 9 to 8"], report


RULE_PASSES: dict[str, Change] = {
    "a version raised with no change": on_meta("paid_over_award", version=9),
    "an owner changed alone": on_meta("paid_over_award", owner="group-controller"),
    "a new metric": added,
}


@pytest.mark.parametrize("name", list(RULE_PASSES))
def test_a_change_that_keeps_every_version_passes_the_comparison(
    committed: Block, name: str
) -> None:
    ok, report = compared(committed, RULE_PASSES[name])
    assert ok, report


def unversioned(parsed: Block) -> None:
    for each in parsed["metrics"]:
        each["config"]["meta"].pop("version")


def test_the_first_versions_pass_against_a_main_without_versions(committed: Block) -> None:
    before = copy.deepcopy(committed)
    unversioned(before)
    ok, report = versions.compare(versions.definitions(before), versions.definitions(committed))
    assert ok, report


KEEPS = both(
    replaced(CONTRACTS, "\nmetrics:", "\n# A comment.\nmetrics:"),
    metric("remaining_commitment", lambda b: None),
    moved(CONTRACTS, "models/macros/contracts.yml"),
)


def test_a_change_that_keeps_every_version_passes_the_gate(tmp_path: Path) -> None:
    """Comments, another key order and folding, and a file moved to another folder dbt reads."""
    ok, report = versions.check(working(tmp_path, KEEPS))
    assert ok, report


def on_model(name: str, change: Callable[[Block], None]) -> Change:
    def edit(parsed: Block) -> None:
        (found,) = [m for m in parsed["semantic_models"] if m["name"] == name]
        change(found)

    return edit


def with_filter(name: str, where: str) -> Change:
    return on_metric(name, "filter", {"where_filters": [{"where_sql_template": where}]})


def joined_model(parsed: Block) -> None:
    (contracts,) = [m for m in parsed["semantic_models"] if m["name"] == "chicago_contracts"]
    entity = contracts["entities"][0]
    assert entity["name"] == "contract", "the contract entity moved: update the test"
    bridge = {**entity, "name": "bridge", "type": "foreign", "expr": "x"}
    near = {**copy.deepcopy(contracts), "name": "contract_bridge", "measures": [], "dimensions": []}
    near["entities"] = [{**entity, "type": "foreign"}, bridge]
    far = {**copy.deepcopy(contracts), "name": "contract_extras", "measures": []}
    far["entities"] = [{**bridge, "type": "primary"}]
    far["dimensions"] = [{**contracts["dimensions"][0], "name": "probe_dim", "expr": "x"}]
    parsed["semantic_models"] += [near, far]


def probe_dimension_changed(parsed: Block) -> None:
    on_model("contract_extras", lambda m: m["dimensions"][0].update(expr="upper(x)"))(parsed)


CONTRACT_METRICS = [
    "extended_contracts",
    "fixed_award",
    "paid_against_fixed_award",
    "paid_over_award",
    "remaining_commitment",
    "spend_against_award",
]
INPUT_FAILS: dict[str, tuple[Change, Change | None, list[str]]] = {
    "a measure changed, only the metric over it bumped": (
        changes(
            on_measure("fixed_award", "expr", "award_held_to"),
            on_meta("fixed_award", version=VERSIONS["fixed_award"] + 1),
        ),
        None,
        still("spend_against_award"),
    ),
    "an input's filter changed, only the input bumped": (
        changes(
            with_filter("chicago_repeat_rows", REPEATS), on_meta("chicago_repeat_rows", version=2)
        ),
        None,
        still("duplicate_payment_rate"),
    ),
    "a dimension's expression changed": (
        on_model("payments", lambda m: m["dimensions"][1].update(expr="lower(entity_id)")),
        None,
        still(*PAYMENT_METRICS),
    ),
    "a dimension changed on a semantic model joined through an entity": (
        probe_dimension_changed,
        joined_model,
        still(*CONTRACT_METRICS),
    ),
}


@pytest.mark.parametrize("name", list(INPUT_FAILS))
def test_a_change_reaches_every_metric_built_on_it(committed: Block, name: str) -> None:
    change, before, expected = INPUT_FAILS[name]
    ok, report = compared(committed, change, before)
    assert not ok, report
    assert lines(report) == expected, report


def test_a_clone_without_main_fails_and_says_how_to_fetch_it(tmp_path: Path) -> None:
    repo = git_repo(tmp_path, None)
    write(repo, REAL)
    with pytest.raises(versions.GateError, match="git fetch origin main"):
        versions.check(repo)


def test_a_main_whose_project_cannot_be_parsed_fails_the_gate(tmp_path: Path) -> None:
    main = changed_from(REAL, lambda files: files.update({CONTRACTS: "metrics: [\n"}))
    with pytest.raises(versions.GateError, match="origin/main's metrics cannot be read"):
        versions.check(working(tmp_path, lambda files: None, main))


def test_two_branches_publishing_one_version_cannot_both_pass(tmp_path: Path) -> None:
    repo = git_repo(tmp_path, REAL)
    start = run(repo, "rev-parse", "HEAD").strip()
    run(repo, "checkout", "--quiet", "-b", "a")
    edit_a = both(
        replaced(CONTRACTS, FIXED_AWARD_EXPR, NEW_EXPR),
        bump("fixed_award"),
        bump("spend_against_award"),
    )
    apply(repo, edit_a, REAL)
    commit(repo, "a")
    ok, report = versions.check(repo)
    assert ok, report
    run(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    run(repo, "checkout", "--quiet", "-b", "b", start)
    edit_b = both(
        replaced(CONTRACTS, PAID_AGAINST_EXPR, "expr: case when award_held_to > 9 then paid end"),
        bump("paid_against_fixed_award"),
        bump("spend_against_award"),
    )
    apply(repo, edit_b, REAL)
    commit(repo, "b")
    with pytest.raises(versions.GateError, match="HEAD does not contain origin/main"):
        versions.check(repo)
    run(repo, "merge", "--quiet", "--no-edit", "origin/main")
    ok, report = versions.check(repo)
    assert not ok, report
    assert lines(report) == still("spend_against_award", raised=1), report


GATE_ENV = {k: v for k, v in os.environ.items() if k != "LEDGER_LAB_GCP_PROJECT"}


def command(repo: Path) -> list[str]:
    return [sys.executable, "-I", str(repo / "semantics/versions.py")]


def test_the_command_exits_non_zero_on_a_break_and_zero_without(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = working(tmp_path / "broken", replaced(CONTRACTS, FIXED_AWARD_EXPR, NEW_EXPR))
    done = subprocess.run(command(broken), cwd=broken, capture_output=True, text=True, env=GATE_ENV)
    assert done.returncode == 1, done.stdout
    assert still("fixed_award", "spend_against_award") == lines(done.stderr)
    same = working(tmp_path / "same", lambda files: None)
    done = subprocess.run(command(same), cwd=same, capture_output=True, text=True, env=GATE_ENV)
    assert done.returncode == 0, done.stderr
    assert (
        done.stdout == "metric-versions: 24 metrics compared with origin/main keep their versions\n"
    )

    def cannot() -> tuple[bool, str]:
        raise versions.GateError("cannot")

    assert versions.main(run=cannot) == 1
    assert capsys.readouterr().err == "metric-versions: cannot\n"


def test_every_metric_carries_a_version(build: Build) -> None:
    for each in manifest(build)["metrics"]:
        assert versions.valid_version(each["config"]["meta"].get("version")), each["name"]


def test_the_gate_reads_the_metrics_dbt_parses(build: Build) -> None:
    parsed = manifest(build)
    read = versions.definitions(parsed)
    assert sorted(read) == ALL_METRICS
    for each in parsed["metrics"]:
        assert read[each["name"]].version == each["config"]["meta"]["version"]
    assert read["spend_against_award"].definition["inputs"].keys() == {
        "fixed_award",
        "paid_against_fixed_award",
    }
    assert read["constant_currency_spend"].definition["inputs"].keys() == {
        "spend_in_periods",
        "spend_in_years",
        "spend_bases_in_periods",
        "spend_bases_in_years",
    }


def clocks(wall_step: float) -> tuple[Callable[[], float], Callable[[], float]]:
    """A wall clock and a steady clock that both read 0, then 10: the wall one plus `wall_step`."""
    wall, steady = iter([0.0, 10.0 + wall_step]), iter([0.0, 10.0])
    return lambda: next(wall), lambda: next(steady)


@pytest.mark.parametrize(
    ("wall_step", "first_fails", "runs"),
    [(-2.6, True, 2), (0.0, True, 1), (-2.6, False, 1), (2.6, True, 1)],
    ids=["failed-while-stepping-back", "failed-steady", "passed-stepping-back", "stepped-forward"],
)
def test_dbt_runs_again_only_when_it_failed_while_the_wall_clock_stepped_back(
    wall_step: float, first_fails: bool, runs: int
) -> None:
    outcomes = iter([not first_fails, True])
    done, second = versions.again_after_clock_step(
        lambda: next(outcomes), lambda ok: not ok, *clocks(wall_step)
    )
    assert second == (runs == 2)
    assert done is (runs == 2 or not first_fails)
