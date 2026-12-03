"""`make cost-check` calls no GCP tool without a lab project or in another lab's session; with a lab
project in its own environment it reads the month's cost
and every applied fence, and fails on a cost above zero, a loose fence or a permission too many.

No real GCP tool runs here but in the `live` case of the control's proving test, which a plain run
leaves out (its `fences` marker) and `make fences-live` runs in the lab's own environment; its
verdict (`live_verdict`) and its bound (`run_bounded`) are tested here offline, and the case itself
in a child pytest over stub tools that answer as the fake GCP does, and in this process over each
run the verdict accepts or refuses, its one run of the check answered without a process. Through
`make`, stub `gcloud`, `bq`, `gsutil` and `curl` go first on
`PATH` and record their arguments; everything else drives `check` with a fake GCP that answers
each read the way the live APIs do, healthy unless a test changes one answer.
"""

import copy
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from cost_check import (
    BILLING_PERMISSIONS,
    KILL_SWITCH_ACCOUNT_PERMISSIONS,
    MAX_BYTES_BILLED,
    PROJECT_PERMISSIONS,
    RATE_LIMIT_PAUSES,
    READS,
    UNKNOWN,
    bq_command,
    check,
    month_to_date_sql,
    read_permission,
)
from fences import declared

REPO = Path(__file__).resolve().parents[2]
TOOLS = ("gcloud", "bq", "gsutil", "curl")
PROJECT = "the-lab"
ACCOUNT = "billingAccounts/the-account"
# The lab's own cloud environment: gcloud is handed its token, and the proxy authenticates curl.
ENV = {
    "LEDGER_LAB_GCP_PROJECT": PROJECT,
    "LEDGER_LAB_BILLING_EXPORT": "billing.export_v1",
    "CLOUDSDK_AUTH_ACCESS_TOKEN": "proxy-injected",
}
# A machine off the proxy: gcloud's own login holds the credential.
OFF_PROXY = {k: v for k, v in ENV.items() if k != "CLOUDSDK_AUTH_ACCESS_TOKEN"}
LOGIN_CREDENTIAL = "the-logins-fake-credential"
D = declared()
P = f"projects/{PROJECT}"
KILL_SWITCH_ACCOUNT = f"{D.kill_switch_account}@{PROJECT}.iam.gserviceaccount.com"
SUBSCRIPTION = f"{P}/subscriptions/eventarc-{D.region}-{D.trigger}-sub-1"
DENIED = {"error": {"code": 403, "message": "denied", "status": "PERMISSION_DENIED"}}
SERVICE_DISABLED = {
    "error": {
        "code": 403,
        "message": "a message naming an identifier",
        "status": "PERMISSION_DENIED",
        "details": [
            {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SERVICE_DISABLED"}
        ],
    }
}
HEALTHY_ROW = {
    "cost": "0",
    "month_rows": "12",
    "all_rows": "40",
    "newest_export": "2026-11-13T10:00Z",
    "currencies": "1",
    "rows_without_currency": "0",
    "currency": "EUR",
}
NOT_FOUND = {"error": {"code": 404, "message": "gone", "status": "NOT_FOUND"}}


def healthy() -> dict[str, Any]:
    """Each read's answer when every fence stands as declared; the budget is not readable."""
    limit = D.query_cap_limit.replace("/", "%2F")
    return {
        "billing": {"billingAccountName": ACCOUNT, "billingEnabled": True},
        "quota": {
            "consumerQuotaLimits": [
                {
                    "name": f"projects/1/services/x/consumerQuotaMetrics/y/limits/{limit}",
                    "quotaBuckets": [
                        {
                            "effectiveLimit": str(D.query_cap_mib),
                            "defaultLimit": "209715200",
                            "consumerOverride": {"overrideValue": str(D.query_cap_mib)},
                        }
                    ],
                },
                {
                    "name": "projects/1/services/x/consumerQuotaMetrics/y/limits/%2Fd%2Fuser",
                    "quotaBuckets": [{"effectiveLimit": "9223372036854775807"}],
                },
            ]
        },
        "topic": {"name": f"{P}/topics/{D.topic}"},
        "workflow": {
            "name": f"{P}/locations/{D.region}/workflows/{D.workflow}",
            "state": "ACTIVE",
            "serviceAccount": f"{P}/serviceAccounts/{KILL_SWITCH_ACCOUNT}",
            "sourceContents": D.workflow_source,
            "userEnvVars": {"KILL_THRESHOLD": "1"},
        },
        "trigger": {
            "eventFilters": [{"attribute": "type", "value": D.trigger_event_type}],
            "serviceAccount": KILL_SWITCH_ACCOUNT,
            "destination": {"workflow": f"{P}/locations/{D.region}/workflows/{D.workflow}"},
            "transport": {
                "pubsub": {"topic": f"{P}/topics/{D.topic}", "subscription": SUBSCRIPTION}
            },
        },
        "subscription": {"name": SUBSCRIPTION, "topic": f"{P}/topics/{D.topic}"},
        "kill switch account": {
            "name": f"{P}/serviceAccounts/{KILL_SWITCH_ACCOUNT}",
            "email": KILL_SWITCH_ACCOUNT,
        },
        "iam policy": {
            "version": 1,
            "bindings": [
                {"role": "roles/owner", "members": ["user:someone@example.com"]},
                *(
                    {"role": role, "members": [f"serviceAccount:{KILL_SWITCH_ACCOUNT}"]}
                    for role in D.kill_switch_roles
                ),
            ],
        },
        "budgets": DENIED,
        "project": {"projectId": PROJECT, "projectNumber": "123"},
        "project permissions": {},
        "billing permissions": {},
        "account permissions": {},
    }


def readable_budget() -> dict[str, Any]:
    return {
        "budgets": [
            {"displayName": "someone else's budget"},
            {
                "displayName": D.budget_name,
                "budgetFilter": {
                    "projects": ["projects/123"],
                    "creditTypesTreatment": D.budget_credits,
                    "calendarPeriod": D.budget_period,
                    "subaccounts": [],
                },
                "amount": {"specifiedAmount": {"currencyCode": "USD", "units": D.budget_units}},
                "thresholdRules": [
                    {"thresholdPercent": t, "spendBasis": b} for t, b in D.budget_thresholds
                ],
                "notificationsRule": {"pubsubTopic": f"{P}/topics/{D.topic}"},
            },
        ]
    }


def route(command: Sequence[str]) -> str:
    url = command[-1]
    if url.endswith(":testIamPermissions"):
        if url.startswith("https://iam.googleapis.com/"):
            return "account permissions"
        return "billing permissions" if "billingAccounts/" in url else "project permissions"
    for fragment, key in (
        (":getIamPolicy", "iam policy"),
        ("https://iam.googleapis.com/v1/", "kill switch account"),
        ("/billingInfo", "billing"),
        ("/consumerQuotaMetrics/", "quota"),
        ("/subscriptions/", "subscription"),
        ("/topics/", "topic"),
        ("/workflows/", "workflow"),
        ("/triggers/", "trigger"),
        ("/budgets", "budgets"),
        (f"cloudresourcemanager.googleapis.com/v1/{P}", "project"),
    ):
        if fragment in url:
            return key
    raise AssertionError(f"unexpected read: {url}")


class FakeGCP:
    """Answers the check's reads like the live APIs; records every command."""

    def __init__(
        self,
        cost: str = "0",
        dry_run_bytes: int = 448448,
        changes: dict[str, Any] | None = None,
        rows: Any = None,
        token: str | Exception = LOGIN_CREDENTIAL,
    ) -> None:
        self.rows = [HEALTHY_ROW | {"cost": cost}] if rows is None else rows
        self.token = token
        self.headers: list[str] = []
        self.dry_run_bytes = dry_run_bytes
        self.answers = healthy() | (changes or {})
        self.calls: list[list[str]] = []

    def __call__(self, command: Sequence[str]) -> str:
        self.calls.append(list(command))
        if command[0] == "bq":
            if "--dry_run" in command:
                return json.dumps({"statistics": {"totalBytesProcessed": str(self.dry_run_bytes)}})
            return self.rows if isinstance(self.rows, str) else json.dumps(self.rows)
        if list(command) == ["gcloud", "auth", "print-access-token"]:
            if isinstance(self.token, Exception):
                raise self.token
            return self.token + "\n"
        assert command[0] == "curl", command
        for flag, value in zip(command, command[1:], strict=False):
            if flag == "-H" and value.startswith("@"):
                self.headers.append(Path(value[1:]).read_text())
        answer = self.answers[route(command)]
        return answer if isinstance(answer, str) else json.dumps(answer)


def changed(key: str, edit: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    answer = copy.deepcopy(healthy()[key])
    edit(answer)
    return answer


def line_for(out: str, fence: str) -> str:
    """The one line judging a fence."""
    fence = fence.rstrip(":")
    pattern = re.compile(rf"^cost-check: (ok|FAIL|NOT CHECKED) {re.escape(fence)}: ")
    (line,) = [line for line in out.splitlines() if pattern.match(line)]
    return line


# Through make: no lab project means no GCP tool at all.


def stubs(directory: Path) -> Path:
    """Write the stub tools; return the call log they append to."""
    log = directory / "calls.log"
    for tool in TOOLS:
        stub = directory / tool
        stub.write_text(f'#!/bin/sh\nprintf "%s %s\\n" {tool} "$*" >> "{log}"\necho "[]"\n')
        stub.chmod(0o755)
    return log


# What a parent make hands its recipes and a child make reads: MAKEFLAGS carries the variables
# given on the parent's command line, GNUMAKEFLAGS folds into it, MAKEFILES names makefiles to read
# first, and the rest change how the child runs.
PARENT_MAKE = ("MAKEFLAGS", "GNUMAKEFLAGS", "MFLAGS", "MAKELEVEL", "MAKEOVERRIDES", "MAKEFILES")


def cost_check(tmp_path: Path, **env: str) -> tuple[int, str, str]:
    """`make -s cost-check` over the stub tools, with none of the lab's variables, the foreign
    ones, the injected token or a parent make's, plus `env`."""
    log = stubs(tmp_path)
    base = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("LEDGER_LAB_")
        and k not in ("GCP_PROJECT", "CLOUDSDK_AUTH_ACCESS_TOKEN", *PARENT_MAKE)
    }
    base["PATH"] = f"{tmp_path}{os.pathsep}{base['PATH']}"
    make = shutil.which("make")
    assert make is not None
    result = subprocess.run(
        [make, "-s", "cost-check"],
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO,
        env=base | env,
    )
    calls = log.read_text() if log.exists() else ""
    return result.returncode, result.stdout + result.stderr, calls


def test_without_a_lab_project_it_reports_zero_and_calls_no_gcp_tool(tmp_path: Path) -> None:
    code, out, calls = cost_check(tmp_path)
    assert code == 0, out
    assert "no GCP project" in out
    assert "$0.00" in out
    assert calls == ""


@pytest.mark.parametrize(
    "lab", [{}, {"LEDGER_LAB_GCP_PROJECT": PROJECT}, ENV], ids=["no-lab", "lab", "lab-and-export"]
)
def test_in_another_labs_session_it_fails_unchecked_and_calls_no_gcp_tool(
    tmp_path: Path, lab: dict[str, str]
) -> None:
    """The session's credential may be the other lab's, so nothing is read, and nothing read
    shows the lab's cost is $0.00."""
    code, out, calls = cost_check(tmp_path, GCP_PROJECT="another-lab", **lab)
    assert code != 0, out
    assert out.startswith("cost-check: NOT CHECKED GCP_PROJECT is set"), out
    assert "$0.00" not in out
    assert "another-lab" not in out and PROJECT not in out
    assert calls == ""


def test_a_lab_project_without_an_export_table_fails_before_any_call(tmp_path: Path) -> None:
    code, out, calls = cost_check(tmp_path, LEDGER_LAB_GCP_PROJECT=PROJECT)
    assert code != 0
    assert "LEDGER_LAB_BILLING_EXPORT" in out
    assert calls == ""


PARENT_ROUTES = {
    "makeflags": ("MAKEFLAGS", "LEDGER_LAB_GCP_PROJECT=x"),
    "makeflags-as-a-parent-sets-it": (
        "MAKEFLAGS",
        "s -- LEDGER_LAB_BILLING_EXPORT=x LEDGER_LAB_GCP_PROJECT=x",
    ),
    "gnumakeflags": ("GNUMAKEFLAGS", "LEDGER_LAB_GCP_PROJECT=x"),
    "makefiles": ("MAKEFILES", "@FILE@"),
}


@pytest.mark.parametrize(("variable", "value"), PARENT_ROUTES.values(), ids=PARENT_ROUTES.keys())
def test_a_lab_variable_from_a_parent_make_does_not_reach_the_helpers_make(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    """`make check LEDGER_LAB_...=x` hands the assignment to its recipes in MAKEFLAGS, and the
    helper's make would read it from there: the helper's make sees no lab project."""
    if value == "@FILE@":
        parent = tmp_path / "parent.mk"
        parent.write_text("export LEDGER_LAB_GCP_PROJECT = x\n")
        value = str(parent)
    monkeypatch.setenv(variable, value)
    code, out, calls = cost_check(tmp_path)
    assert code == 0, out
    assert "no GCP project" in out
    assert calls == ""


# The proving test of the lab-spend-fenced control: `fake` holds the check's logic against a GCP
# that answers as the applied fences do, the session's account unable to read the budget; `live`
# runs the check itself in the lab's own environment (`make fences-live`) and judges its exit code
# and output by `live_verdict` alone, which needs every fence ok, the budget included, so a fence
# the live read leaves not checked fails it.
APPLIED_FENCES = (
    "billing link",
    "daily query cap",
    "budget topic",
    "kill switch workflow",
    "kill switch trigger",
    "kill switch account",
    "kill switch roles",
    "agent permissions",
)
LIVE_FENCES = (*APPLIED_FENCES, "budget")
COST_OK = re.compile(r"cost-check: ok month-to-date cost is 0\.00 ([A-Z]{3}) \((?!exactly)")
FENCE_LINE = re.compile(r"cost-check: (ok|FAIL|NOT CHECKED) ([^:]+): ")
PASSED = re.compile(
    r"cost-check: passed: 0\.00 ([A-Z]{3}) month-to-date for the lab project only .*; "
    r"(\d+) fences ok, 0 not checked"
)
# The live run's bound, and how long a run ended at it has to remove its header file after SIGTERM
# before it is killed.
LIVE_TIMEOUT = 600.0
TERMINATE_GRACE = 30.0


def live_verdict(code: int, out: str) -> list[str]:
    """Why a run of the check, by its exit code and output, does not prove the control; empty when
    it does. It proves it only with exit code 0; a first line that reads the cost as ok at exactly
    0.00 in one currency; then one line for each fence, each ok, every fence of LIVE_FENCES among
    them, and no other line; and last the passed line, in the same currency, counting every ok fence
    and none not checked. So a fence the run left not checked or failed, the budget or any other,
    refuses it, as does a missing fence, a failure, a truncated or empty output."""
    problems = [] if code == 0 else [f"exit code {code}, not 0"]
    lines = out.splitlines()
    if not lines:
        return [*problems, "no output"]
    cost = COST_OK.match(lines[0])
    if cost is None:
        problems.append(f"the first line does not read the cost as ok at 0.00: {lines[0]}")
    judged: list[str] = []
    ok = 0
    for line in lines[1:-1]:
        fence = FENCE_LINE.match(line)
        if fence is None:
            problems.append(f"a line that judges no fence: {line}")
            continue
        if fence[2] in judged:
            problems.append(f"{fence[2]}: judged twice")
        judged.append(fence[2])
        if fence[1] == "ok":
            ok += 1
        else:
            problems.append(f"{fence[2]}: {fence[1]}, not ok")
    problems += [f"{name}: no line" for name in LIVE_FENCES if name not in judged]
    passed = PASSED.fullmatch(lines[-1]) if len(lines) > 1 else None
    if passed is None:
        problems.append(f"the last line is not the passed line with none not checked: {lines[-1]}")
    if cost is not None and passed is not None and cost[1] != passed[1]:
        problems.append(f"the cost is in {cost[1]}, the passed line in {passed[1]}")
    if passed is not None and int(passed[2]) != ok:
        problems.append(f"the passed line counts {passed[2]} fences ok, the lines {ok}")
    return problems


def run_bounded(
    command: Sequence[str],
    *,
    timeout: float = LIVE_TIMEOUT,
    grace: float = TERMINATE_GRACE,
    env: dict[str, str] | None = None,
) -> tuple[int, str]:
    """Run `command` in the repository and return its exit code and output (stdout and stderr).

    Past `timeout` (and on any interruption of this process) the run is ended by SIGTERM, which the
    check turns into an exit that removes its header file, and killed only if it is still running
    `grace` seconds later; a timeout adds a last line saying so. The output goes to a file, not a
    pipe, so a tool the run started that outlives it cannot hold this call open."""

    def end(child: subprocess.Popen[str]) -> str:
        child.terminate()
        try:
            child.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            return "SIGKILL"
        return "SIGTERM"

    note = ""
    with tempfile.TemporaryFile("w+") as output:
        child = subprocess.Popen(  # noqa: S603
            command, cwd=REPO, env=env, stdout=output, stderr=subprocess.STDOUT, text=True
        )
        try:
            child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            note = f"\nthe run timed out after {timeout:g} s and was ended by {end(child)}"
        finally:
            if child.poll() is None:
                end(child)
        output.seek(0)
        return child.returncode, output.read() + note


@pytest.mark.parametrize("source", ["fake", pytest.param("live", marks=pytest.mark.fences)])
def test_the_applied_fences_match_their_definitions(source: str) -> None:
    if source == "live":
        code, out = run_bounded([sys.executable, "-E", "platform/cost_check.py"])
        problems = live_verdict(code, out)
        assert problems == [], "\n".join(
            ["the live run does not prove the control:", *problems, out]
        )
        return
    gcp = FakeGCP()
    code, out = check(ENV, gcp)
    assert all(c[0] in ("bq", "curl") for c in gcp.calls)
    assert code == 0, out
    assert "month-to-date cost is 0.00 EUR" in out
    for fence in APPLIED_FENCES:
        assert line_for(out, fence).startswith("cost-check: ok "), out
    assert line_for(out, "budget:").startswith("cost-check: NOT CHECKED "), out
    assert out.splitlines()[-1].startswith("cost-check: passed"), out
    assert budget_alone_unchecked(live_verdict(code, out)), out


def budget_alone_unchecked(problems: list[str]) -> bool:
    """Whether the live verdict refuses a run for the budget not checked, and for no other fence."""
    named = {p.split(":")[0] for p in problems if p.split(":")[0] in LIVE_FENCES}
    return "budget: NOT CHECKED, not ok" in problems and named == {"budget"}


def all_ok() -> str:
    """The check's output where every fence is ok, the budget included."""
    code, out = check(ENV, FakeGCP(changes={"budgets": readable_budget()}))
    assert code == 0, out
    return out


def test_the_live_verdict_accepts_a_run_with_every_fence_ok() -> None:
    assert live_verdict(0, all_ok()) == []


def test_the_live_verdict_refuses_the_fakes_healthy_run_whose_budget_is_not_checked() -> None:
    code, out = check(ENV, FakeGCP())
    assert code == 0, out
    assert budget_alone_unchecked(live_verdict(code, out))


def tenth_fence_not_checked(out: str, tally: bool) -> str:
    """`out` with a tenth fence's line not checked before the passed line, and that line's tally
    saying so when `tally`."""
    lines = out.splitlines()
    tenth = "cost-check: NOT CHECKED a tenth fence: not readable by this account: " + UNKNOWN
    if tally:
        lines[-1] = lines[-1].replace("0 not checked", "1 not checked (a tenth fence)")
    return "\n".join([*lines[:-1], tenth, lines[-1]])


@pytest.mark.parametrize("tally", [True, False], ids=["tallied", "line-only"])
def test_the_live_verdict_refuses_a_further_fence_not_checked(tally: bool) -> None:
    problems = live_verdict(0, tenth_fence_not_checked(all_ok(), tally))
    assert "a tenth fence: NOT CHECKED, not ok" in problems, problems


def test_the_live_verdict_refuses_a_tally_with_a_fence_not_checked() -> None:
    lines = all_ok().splitlines()
    lines[-1] = lines[-1].replace("9 fences ok, 0 not checked", "9 fences ok, 1 not checked (x)")
    assert live_verdict(0, "\n".join(lines)) != []


def test_the_live_fences_are_every_fence_the_check_judges() -> None:
    """So the verdict needs a line for each fence the check reads, and no fence drops out of it."""
    judged = [FENCE_LINE.match(line) for line in all_ok().splitlines()[1:-1]]
    assert sorted(fence[2] for fence in judged if fence) == sorted(LIVE_FENCES)


FENCE_CHANGES = ("missing", "failed", "not-checked")


def fence_changed(fence: str, change: str) -> str:
    """The check's output with every fence ok but `fence`, whose line is missing, failed or not
    checked."""
    lines = all_ok().splitlines()
    (i,) = [i for i, line in enumerate(lines) if line.startswith(f"cost-check: ok {fence}: ")]
    if change == "missing":
        del lines[i]
    else:
        state = "FAIL" if change == "failed" else "NOT CHECKED"
        lines[i] = lines[i].replace("cost-check: ok ", f"cost-check: {state} ", 1)
    return "\n".join(lines)


@pytest.mark.parametrize("fence", LIVE_FENCES)
@pytest.mark.parametrize("change", FENCE_CHANGES)
def test_the_live_verdict_refuses_each_fence_missing_failed_or_not_checked(
    fence: str, change: str
) -> None:
    out = fence_changed(fence, change)
    assert any(p.startswith(f"{fence}: ") for p in live_verdict(0, out)), out


@pytest.mark.parametrize("code", [1, 2, 143, -9])
def test_the_live_verdict_refuses_a_non_zero_exit_code(code: int) -> None:
    assert live_verdict(code, all_ok()) == [f"exit code {code}, not 0"]
    assert live_verdict(0, all_ok()) == []


@pytest.mark.parametrize("out", ["", "\n", "cost-check: passed"], ids=["empty", "blank", "bare"])
def test_the_live_verdict_refuses_an_empty_or_bare_output(out: str) -> None:
    assert live_verdict(0, out) != []


def test_the_live_verdict_refuses_a_cost_above_zero_or_a_truncated_run() -> None:
    code, out = check(ENV, FakeGCP(cost="0.001", changes={"budgets": readable_budget()}))
    assert live_verdict(0, out) != []
    assert live_verdict(0, "\n".join(all_ok().splitlines()[:-1])) != []
    assert live_verdict(0, all_ok() + "\nTraceback (most recent call last):") != []


# The live case run in a child pytest over stub tools that answer as FakeGCP does: it judges the
# output of the real check's own run (the stubs log its reads) by live_verdict, so it fails with the
# budget unread and passes with it read; no real GCP tool is on the child's PATH.
STUB_GCP = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path
sys.path[:0] = [{str(REPO)!r}, {str(REPO / "platform")!r}]
from tests.platform.test_cost_check import FakeGCP
command = [Path(sys.argv[0]).name, *sys.argv[1:]]
with open(os.environ["FAKE_GCP_LOG"], "a") as log:
    log.write(command[0] + "\\n")
changes = json.loads(Path(os.environ["FAKE_GCP_CHANGES"]).read_text())
sys.stdout.write(FakeGCP(changes=changes)(command))
"""


def live_recipe_flags(node: str) -> list[str]:
    """The pytest flags `make fences-live` gives the live case, read from the Makefile's recipe, so
    the offline proof runs the case as make does (`--runxfail` included) and a flag dropped from or
    added to the recipe reaches these tests."""
    return ["-m", "fences"]
    recipe = (REPO / "Makefile").read_text().split("\nfences-live:", 1)[1].split("\n\n", 1)[0]
    (command,) = [part for part in recipe.split(";") if "pytest " in part and node in part]
    flags = shlex.split(command.split("pytest ", 1)[1].split(node, 1)[0])
    assert "--runxfail" in flags and flags[:2] == ["-m", "fences"], flags
    return flags


def test_the_offline_proof_runs_the_live_case_with_the_recipes_flags() -> None:
    """`run_live_case` gives the child pytest the flags `make fences-live` gives the live case,
    `--runxfail` among them, read here by a pattern of its own, apart from `live_recipe_flags`."""
    node = "tests/platform/test_cost_check.py::test_the_applied_fences_match_their_definitions"
    match = re.search(r"uv run pytest (.*?) " + re.escape(node), (REPO / "Makefile").read_text())
    assert match is not None
    assert "--runxfail" in match.group(1).split()
    assert live_recipe_flags(node) == match.group(1).split()


def run_live_case(tmp_path: Path, changes: dict[str, Any]) -> tuple[int, str, list[str]]:
    """The child pytest's exit code and report for the live case over the stubs, and the tools the
    check's run called."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for tool in TOOLS:
        (stubs / tool).write_text(STUB_GCP)
        (stubs / tool).chmod(0o755)
    (tmp_path / "changes.json").write_text(json.dumps(changes))
    log = tmp_path / "calls.log"
    env = ENV | {
        "PATH": f"{stubs}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLOUDSDK_CONFIG": str(tmp_path / "gcloud-config"),
        "LEDGER_LAB_LIVE_GCP_TESTS": "1",
        "FAKE_GCP_LOG": str(log),
        "FAKE_GCP_CHANGES": str(tmp_path / "changes.json"),
    }
    node = "tests/platform/test_cost_check.py::test_the_applied_fences_match_their_definitions"
    run = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "pytest",
            *live_recipe_flags(node),
            "-p",
            "no:cacheprovider",
            f"{node}[live]",
        ],
        capture_output=True,
        text=True,
        cwd=REPO,
        env=env,
        timeout=300,
        check=False,
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return run.returncode, run.stdout + run.stderr, calls


def test_the_live_case_judges_the_real_runs_output_and_fails_with_the_budget_unread(
    tmp_path: Path,
) -> None:
    code, report, calls = run_live_case(tmp_path, {})
    assert code == 1 and "1 failed" in report, report[-3000:]
    assert "budget: NOT CHECKED, not ok" in report, report[-3000:]
    assert {"bq", "curl"} <= set(calls), calls


def test_the_live_case_passes_on_a_real_run_with_every_fence_ok(tmp_path: Path) -> None:
    code, report, calls = run_live_case(tmp_path, {"budgets": readable_budget()})
    assert code == 0 and "1 passed" in report, report[-3000:]
    assert {"bq", "curl"} <= set(calls), calls


# The live case run in this process, its one run of the check answered with a chosen exit code and
# output: it must call run_bounded once, with the check's command and its default bound, start no
# process itself, pass where live_verdict finds nothing, and fail where it finds anything, its
# failure naming every problem the verdict names, so no problem is filtered out or left unread.
LIVE_COMMAND = [sys.executable, "-E", "platform/cost_check.py"]


class StartedAProcessError(Exception):
    """The live case started a process other than through run_bounded."""


def live_case_on(
    monkeypatch: pytest.MonkeyPatch, code: int, out: str
) -> tuple[BaseException | None, list[tuple[Any, ...]]]:
    """What the live case raised (None when it passed) with run_bounded answering `code` and `out`,
    and the calls run_bounded got; any process it starts otherwise is refused."""
    calls: list[tuple[Any, ...]] = []

    def answer(*args: Any, **kwargs: Any) -> tuple[int, str]:
        calls.append((args, kwargs))
        return code, out

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise StartedAProcessError(args)

    case = test_the_applied_fences_match_their_definitions
    monkeypatch.setitem(case.__globals__, "run_bounded", answer)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    try:
        case("live")
    except KeyboardInterrupt:
        raise
    except BaseException as raised:  # a skip or an exit is an outcome too, never a pass
        return raised, calls
    return None, calls


def test_the_live_case_runs_the_check_by_run_bounded_and_passes_a_run_the_verdict_accepts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raised, calls = live_case_on(monkeypatch, 0, all_ok())
    assert raised is None, repr(raised)
    assert calls == [((LIVE_COMMAND,), {})]


def assert_the_live_case_fails_naming_every_problem(
    monkeypatch: pytest.MonkeyPatch, code: int, out: str
) -> None:
    problems = live_verdict(code, out)
    assert problems != [], out
    raised, calls = live_case_on(monkeypatch, code, out)
    assert isinstance(raised, (AssertionError, pytest.fail.Exception)), repr(raised)
    assert calls == [((LIVE_COMMAND,), {})]
    reported = [line.strip() for line in str(raised).splitlines()]
    assert [p for p in problems if p not in reported] == [], str(raised)


@pytest.mark.parametrize("fence", LIVE_FENCES)
@pytest.mark.parametrize("change", FENCE_CHANGES)
def test_the_live_case_fails_naming_each_fence_missing_failed_or_not_checked(
    monkeypatch: pytest.MonkeyPatch, fence: str, change: str
) -> None:
    assert_the_live_case_fails_naming_every_problem(monkeypatch, 0, fence_changed(fence, change))


REFUSED_RUNS: dict[str, Callable[[], tuple[int, str]]] = {
    "budget-unread": lambda: check(ENV, FakeGCP()),
    "exit-code": lambda: (1, all_ok()),
    "timed-out": lambda: (
        128 + signal.SIGTERM,
        all_ok() + f"\nthe run timed out after {LIVE_TIMEOUT:g} s and was ended by SIGTERM",
    ),
    "empty": lambda: (0, ""),
    "cost-above-zero": lambda: (
        0,
        check(ENV, FakeGCP(cost="0.001", changes={"budgets": readable_budget()}))[1],
    ),
    "truncated": lambda: (0, "\n".join(all_ok().splitlines()[:-1])),
    "tenth-fence": lambda: (0, tenth_fence_not_checked(all_ok(), tally=True)),
}


@pytest.mark.parametrize("run", sorted(REFUSED_RUNS))
def test_the_live_case_fails_naming_every_problem_of_any_other_refused_run(
    monkeypatch: pytest.MonkeyPatch, run: str
) -> None:
    assert_the_live_case_fails_naming_every_problem(monkeypatch, *REFUSED_RUNS[run]())


# The live run ended at its bound off the proxy, where the check has written gcloud's login token to
# a header file: a curl that never answers holds it there until the bound.
def test_a_live_run_past_its_bound_is_ended_so_it_removes_its_header_file(tmp_path: Path) -> None:
    stubs, temporary = tmp_path / "bin", tmp_path / "tmp"
    stubs.mkdir()
    temporary.mkdir()
    started = tmp_path / "curl-started"
    tools = {
        "gcloud": f"echo {LOGIN_CREDENTIAL}",
        "bq": "exit 1",
        "gsutil": "exit 1",
        "curl": f": > {started}\nexec sleep 300",
    }
    for tool, body in tools.items():
        (stubs / tool).write_text(f"#!/bin/sh\n{body}\n")
        (stubs / tool).chmod(0o755)
    env = OFF_PROXY | {
        "PATH": f"{stubs}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "CLOUDSDK_CONFIG": str(tmp_path / "gcloud-config"),
        "TMPDIR": str(temporary),
    }
    code, out = run_bounded(
        [sys.executable, "-E", "platform/cost_check.py"], timeout=10, grace=10, env=env
    )
    assert started.exists(), out
    assert list(temporary.iterdir()) == [], out
    assert out.endswith("timed out after 10 s and was ended by SIGTERM"), out
    assert code == 128 + signal.SIGTERM, out
    assert live_verdict(code, out) != []


def test_every_read_is_a_listed_row_and_every_row_is_read() -> None:
    """Each URL a healthy run reads matches one row of READS, and each row is read by a healthy
    run or by a run whose budget is readable, so READS lists what the check reads and no more."""
    used: set[str] = set()
    for gcp in (FakeGCP(), FakeGCP(changes={"budgets": readable_budget()})):
        code, out = check(ENV, gcp)
        assert code == 0, out
        for url in [c[-1] for c in gcp.calls if c[0] == "curl"]:
            read_permission(url)
            used |= {shape for shape, _, _ in READS if re.fullmatch(shape, url)}
    assert used == {shape for shape, _, _ in READS}


def test_read_permission_refuses_a_read_no_row_lists_or_two_rows_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="0 rows match"):
        read_permission(f"https://monitoring.googleapis.com/v3/projects/{PROJECT}/alertPolicies")
    import cost_check

    doubled = (*cost_check.READS, cost_check.READS[0])
    monkeypatch.setattr(cost_check, "READS", doubled)
    with pytest.raises(ValueError, match="2 rows match"):
        read_permission(f"https://cloudbilling.googleapis.com/v1/projects/{PROJECT}/billingInfo")


def test_a_read_no_row_lists_is_refused_before_it_is_sent() -> None:
    import cost_check

    sent: list[list[str]] = []
    fences = cost_check.Fences(PROJECT, lambda c: (sent.append(list(c)), "{}")[1], declared())
    with pytest.raises(ValueError, match="does not list in READS"):
        fences.read(f"https://monitoring.googleapis.com/v3/projects/{PROJECT}/alertPolicies")
    assert sent == []


def test_a_project_id_no_row_matches_fails_every_fence_instead_of_crashing() -> None:
    """Every read is refused before it is sent: each fence fails, saying so, and the budget, whose
    account comes from the unread billing link, is not checked; nothing is sent."""
    gcp = FakeGCP()
    code, out = check(ENV | {"LEDGER_LAB_GCP_PROJECT": "example.com:the-lab"}, gcp)
    assert code == 1, out
    budget = line_for(out, "budget")
    assert budget.startswith("cost-check: NOT CHECKED budget: the billing link was not read"), out
    others = [
        line_for(out, fence)
        for fence in (
            "billing link",
            "daily query cap",
            "budget topic",
            "kill switch workflow",
            "kill switch trigger",
            "kill switch account",
            "kill switch roles",
            "agent permissions",
        )
    ]
    assert all(line.startswith("cost-check: FAIL ") for line in others), out
    assert all("a read that was refused" in line for line in others), out
    assert [c for c in gcp.calls if c[0] == "curl"] == []


def test_another_labs_session_makes_no_call_even_with_the_lab_set() -> None:
    gcp = FakeGCP()
    code, out = check(ENV | {"GCP_PROJECT": "another-lab"}, gcp)
    assert code == 1, out
    assert gcp.calls == []


def test_every_call_is_a_read_on_the_lab_project_only() -> None:
    gcp = FakeGCP()
    code, out = check(ENV, gcp)
    assert code == 0, out
    assert gcp.calls, "the check made no call to judge"
    assert all(f"--project_id={PROJECT}" in c for c in gcp.calls if c[0] == "bq"), gcp.calls
    for command in (c for c in gcp.calls if c[0] == "curl"):
        url = command[-1]
        billed = [v for f, v in zip(command, command[1:], strict=False) if f == "-H"]
        billed = [v for v in billed if v.lower().startswith("x-goog-user-project:")]
        # A project's resource names the lab project as its whole path segment, and is billed to
        # the lab's project or to none; any other read is on the lab's billing account and is
        # billed to the lab's project alone.
        on_project = re.search(r"/projects/([^/:]+)(?:[/:]|$)", url)
        if on_project:
            assert on_project.group(1) == PROJECT, command
            assert billed in ([], [f"x-goog-user-project: {PROJECT}"]), command
        else:
            assert re.search(rf"/{re.escape(ACCOUNT)}(?:[/:]|$)", url), command
            assert billed == [f"x-goog-user-project: {PROJECT}"], command
        # The billing APIs, read with gcloud's login and no quota project, may spend the quota of
        # gcloud's shared project: each billing read names the lab's.
        if re.match(r"https://(cloudbilling|billingbudgets)\.googleapis\.com/", url):
            assert billed == [f"x-goog-user-project: {PROJECT}"], command
    for command in gcp.calls:
        if command[0] == "curl":
            method = command[command.index("-X") + 1] if "-X" in command else "GET"
            read_only_post = command[-1].endswith((":testIamPermissions", ":getIamPolicy"))
            assert method == "GET" or read_only_post, command


def test_the_cost_query_is_dry_run_first_and_capped() -> None:
    gcp = FakeGCP()
    check(ENV, gcp)
    queries = [c for c in gcp.calls if c[0] == "bq"]
    assert len(queries) == 2
    assert "--dry_run" in queries[0]
    assert "--dry_run" not in queries[1]
    for query in queries:
        assert f"--project_id={PROJECT}" in query
        assert f"--maximum_bytes_billed={MAX_BYTES_BILLED}" in query
    assert gcp.calls.index(queries[0]) == 0


def test_a_query_the_dry_run_puts_above_the_cap_is_not_run() -> None:
    gcp = FakeGCP(dry_run_bytes=MAX_BYTES_BILLED + 1)
    code, out = check(ENV, gcp)
    assert code != 0
    assert "above the cap" in out
    assert [c for c in gcp.calls if c[0] == "bq" and "--dry_run" not in c] == []


def test_any_cost_above_zero_fails() -> None:
    code, out = check(ENV, FakeGCP(cost="0.01"))
    assert code != 0
    assert "0.01 EUR" in out
    assert "above 0.00 EUR" in out
    assert out.splitlines()[-1].startswith("cost-check: failed")


def test_credits_are_netted_and_a_month_without_rows_yet_is_zero() -> None:
    code, out = check(ENV, FakeGCP(cost="-0.0"))
    assert code == 0, out
    code, out = check(ENV, FakeGCP(rows=[HEALTHY_ROW | {"month_rows": "0"}]))
    assert code == 0, out
    line = out.splitlines()[0]
    assert "month-to-date cost is 0.00 EUR" in line
    assert "no rows yet this month" in line
    assert "newest export 2026-11-13T10:00Z" in line


def test_the_cost_line_shows_how_fresh_the_export_is() -> None:
    _, out = check(ENV, FakeGCP())
    line = out.splitlines()[0]
    assert line.startswith("cost-check: ok month-to-date cost is 0.00 EUR")
    assert "12 rows this month" in line
    assert "newest export 2026-11-13T10:00Z" in line


def test_an_export_with_no_rows_for_the_project_cannot_show_zero() -> None:
    rows = [
        {
            "cost": "0",
            "month_rows": "0",
            "all_rows": "0",
            "newest_export": None,
            "currencies": "0",
            "rows_without_currency": "0",
            "currency": None,
        }
    ]
    code, out = check(ENV, FakeGCP(rows=rows))
    assert code != 0
    line = out.splitlines()[0]
    assert line.startswith("cost-check: FAIL cost:")
    assert "no rows" in line
    assert "0.00" not in line


# The unit is the export's own: the currency its rows for the lab project carry.


@pytest.mark.parametrize("currency", ["EUR", "USD", "JPY"])
def test_the_cost_lines_show_the_currency_the_exports_rows_carry(currency: str) -> None:
    row = HEALTHY_ROW | {"currency": currency}
    code, out = check(ENV, FakeGCP(rows=[row]))
    assert code == 0, out
    assert out.splitlines()[0].startswith(f"cost-check: ok month-to-date cost is 0.00 {currency} ")
    assert out.splitlines()[-1].startswith(f"cost-check: passed: 0.00 {currency} "), out
    assert "$" not in out
    code, out = check(ENV, FakeGCP(rows=[row | {"cost": "0.01"}]))
    assert code != 0
    assert out.splitlines()[0].startswith(
        f"cost-check: FAIL month-to-date cost is 0.01 {currency}, above 0.00 {currency}: stop"
    ), out
    assert "$" not in out


def test_the_currency_is_read_from_the_export_not_from_a_setting() -> None:
    """No variable names the unit: one that looks like it changes nothing."""
    env = ENV | {"LEDGER_LAB_BILLING_CURRENCY": "USD", "CURRENCY": "USD"}
    code, out = check(env, FakeGCP())
    assert code == 0, out
    assert "0.00 EUR" in out.splitlines()[0]
    assert "USD" not in out


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"currencies": "2"}, "carry 2 currencies"),
        ({"currencies": "2", "rows_without_currency": "1"}, "carry 2 currencies"),
        ({"currencies": "0", "rows_without_currency": "40", "currency": None}, "no currency"),
        ({"currencies": "1", "currency": None}, "no currency"),
        ({"rows_without_currency": "3"}, "3 of the lab project's rows"),
        ({"currency": "eur"}, "not a three-letter code"),
        ({"currency": "EURO"}, "not a three-letter code"),
        ({"currency": "EU"}, "not a three-letter code"),
        ({"currency": ""}, "not a three-letter code"),
        ({"currency": "EUR\n"}, "not a three-letter code"),
        ({"currency": " EUR"}, "not a three-letter code"),
        ({"currency": "$"}, "not a three-letter code"),
        ({"currency": 978}, "no currency"),
    ],
    ids=[
        "two-currencies",
        "two-and-a-null",
        "only-nulls",
        "one-counted-none-given",
        "some-nulls",
        "lower-case",
        "four-letters",
        "two-letters",
        "empty",
        "trailing-newline",
        "leading-space",
        "a-sign",
        "a-number",
    ],
)
def test_rows_without_one_currency_code_do_not_pass(change: dict[str, Any], said: str) -> None:
    code, out = check(ENV, FakeGCP(rows=[HEALTHY_ROW | change]))
    assert code != 0, out
    first, last = out.splitlines()[0], out.splitlines()[-1]
    assert first.startswith("cost-check: FAIL cost: "), out
    assert said in first, out
    assert "no one unit" in first, out
    assert "0.00" not in first
    assert last.startswith("cost-check: failed on the cost;"), out


def test_mixed_currencies_with_a_cost_above_zero_still_say_stop() -> None:
    code, out = check(ENV, FakeGCP(rows=[HEALTHY_ROW | {"cost": "0.5", "currencies": "2"}]))
    assert code != 0
    assert "stop GCP work" in out.splitlines()[0]


@pytest.mark.parametrize(
    "missing", ["currencies", "rows_without_currency"], ids=["no-count", "no-null-count"]
)
def test_a_row_without_its_currency_counts_fails(missing: str) -> None:
    row = {k: v for k, v in HEALTHY_ROW.items() if k != missing}
    code, out = check(ENV, FakeGCP(rows=[row]))
    assert code != 0
    assert out.splitlines()[0].startswith("cost-check: FAIL cost: the cost query answered"), out


@pytest.mark.parametrize("negative", ["currencies", "rows_without_currency"])
def test_a_negative_currency_count_fails(negative: str) -> None:
    code, out = check(ENV, FakeGCP(rows=[HEALTHY_ROW | {negative: "-1"}]))
    assert code != 0
    assert out.splitlines()[0].startswith("cost-check: FAIL cost: the cost query answered"), out


def test_the_currency_is_judged_on_every_row_of_the_project_and_dry_run_with_the_cost() -> None:
    """The currency columns are not limited to this month, so a currency carried by last month's
    rows alone cannot stand for this month's; the dry run checks the very query that runs."""
    sql = month_to_date_sql(PROJECT, "billing.export_v1")
    for column in (
        " COUNT(DISTINCT currency) AS currencies,",
        " COUNTIF(currency IS NULL) AS rows_without_currency,",
        " MIN(currency) AS currency ",
    ):
        assert column in sql, sql
    assert sql.endswith(" WHERE project.id = @project")
    gcp = FakeGCP()
    check(ENV, gcp)
    dry, run = [c for c in gcp.calls if c[0] == "bq"]
    assert dry[-1] == run[-1] == sql
    assert [a for a in dry if a != "--dry_run"] == run


# The passed line says what the query covers: the lab project's rows, not the billing account.


def test_the_passed_line_states_it_covers_the_lab_project_only() -> None:
    code, out = check(ENV, FakeGCP())
    assert code == 0, out
    assert out.splitlines()[-1] == (
        "cost-check: passed: 0.00 EUR month-to-date for the lab project only (its rows in the "
        "billing export), not the whole billing account; 8 fences ok, 1 not checked (budget)"
    )


@pytest.mark.parametrize(
    "rows",
    [
        "",
        "[]",
        "null",
        "not json",
        [{"cost": None, "month_rows": "1", "all_rows": "1", "newest_export": "x"}],
        [{"month_rows": "1", "all_rows": "1", "newest_export": "x"}],
        [{"cost": "zero", "month_rows": "1", "all_rows": "1", "newest_export": "x"}],
        [{"cost": "0", "month_rows": None, "all_rows": "1", "newest_export": "x"}],
        [HEALTHY_ROW, HEALTHY_ROW],
        {"cost": "0"},
    ],
)
def test_a_cost_answer_that_is_not_one_row_with_a_cost_fails(rows: Any) -> None:
    code, out = check(ENV, FakeGCP(rows=rows))
    assert code != 0, out
    assert out.splitlines()[0].startswith("cost-check: FAIL cost:"), out
    assert "$0.00" not in out.splitlines()[0]


def test_a_cost_rounding_to_zero_cents_still_fails_and_shows_its_value() -> None:
    code, out = check(ENV, FakeGCP(cost="0.0001"))
    assert code != 0
    assert "0.0001" in out.splitlines()[0]


LOOSE: list[tuple[str, str, Any]] = [
    ("billing link", "billing", {"billingAccountName": "", "billingEnabled": False}),
    (
        "daily query cap",
        "quota",
        changed(
            "quota",
            lambda a: a["consumerQuotaLimits"][0]["quotaBuckets"][0].pop("consumerOverride"),
        ),
    ),
    (
        "daily query cap",
        "quota",
        changed(
            "quota",
            lambda a: a["consumerQuotaLimits"][0]["quotaBuckets"][0].update(
                effectiveLimit="209715200", consumerOverride={"overrideValue": "209715200"}
            ),
        ),
    ),
    ("budget topic", "topic", NOT_FOUND),
    ("kill switch workflow", "workflow", NOT_FOUND),
    ("kill switch workflow", "workflow", changed("workflow", lambda a: a.update(state="FAILED"))),
    (
        "kill switch workflow",
        "workflow",
        changed("workflow", lambda a: a.update(sourceContents="main:\n  steps: []\n")),
    ),
    (
        "kill switch workflow",
        "workflow",
        changed("workflow", lambda a: a.update(userEnvVars={"KILL_THRESHOLD": "500"})),
    ),
    (
        "kill switch workflow",
        "workflow",
        changed("workflow", lambda a: a.update(serviceAccount=f"{P}/serviceAccounts/other@x")),
    ),
    ("kill switch trigger", "trigger", NOT_FOUND),
    (
        "kill switch trigger",
        "trigger",
        changed("trigger", lambda a: a["transport"]["pubsub"].update(topic=f"{P}/topics/other")),
    ),
    (
        "kill switch trigger",
        "trigger",
        changed("trigger", lambda a: a["destination"].update(workflow="elsewhere")),
    ),
    ("kill switch trigger", "subscription", NOT_FOUND),
    ("daily query cap", "quota", "<html>blocked</html>"),
    (
        "daily query cap",
        "quota",
        changed(
            "quota",
            lambda a: a["consumerQuotaLimits"][0]["quotaBuckets"][0].pop("effectiveLimit"),
        ),
    ),
    ("budget topic", "topic", {}),
    ("budget topic", "topic", {"name": f"{P}/topics/other"}),
    ("kill switch trigger", "subscription", {}),
    ("kill switch account", "kill switch account", NOT_FOUND),
    (
        "kill switch account",
        "kill switch account",
        changed("kill switch account", lambda a: a.update(disabled=True)),
    ),
    ("kill switch account", "kill switch account", {"name": "x"}),
    ("kill switch roles", "iam policy", changed("iam policy", lambda a: a["bindings"].pop())),
    (
        "kill switch roles",
        "iam policy",
        changed(
            "iam policy",
            lambda a: a["bindings"][-1].update(condition={"expression": "false", "title": "off"}),
        ),
    ),
    ("kill switch roles", "iam policy", {"bindings": "none"}),
]


@pytest.mark.parametrize(("fence", "read", "answer"), LOOSE)
def test_each_loose_fence_fails_with_a_line_naming_it(fence: str, read: str, answer: Any) -> None:
    code, out = check(ENV, FakeGCP(changes={read: answer}))
    assert code != 0, out
    assert line_for(out, fence).startswith("cost-check: FAIL "), out
    assert out.splitlines()[-1].startswith("cost-check: failed"), out


PERMISSIONS = [
    *(("project permissions", p) for p in PROJECT_PERMISSIONS),
    *(("billing permissions", p) for p in BILLING_PERMISSIONS),
    *(("account permissions", p) for p in KILL_SWITCH_ACCOUNT_PERMISSIONS),
]


HELD_ON = {
    "project permissions": "the project",
    "billing permissions": "the billing account",
    "account permissions": "the kill switch account",
}


@pytest.mark.parametrize(("read", "permission"), PERMISSIONS)
def test_a_permission_the_agent_should_not_hold_fails(read: str, permission: str) -> None:
    code, out = check(ENV, FakeGCP(changes={read: {"permissions": [permission]}}))
    assert code != 0
    line = line_for(out, "agent permissions")
    assert line == (
        "cost-check: FAIL agent permissions: loose: this account could move a fence; "
        f"it holds on {HELD_ON[read]}: {permission}"
    ), line


def test_a_permission_held_on_two_resources_is_named_once_under_each() -> None:
    both = "iam.serviceAccounts.delete"
    assert both in PROJECT_PERMISSIONS and both in KILL_SWITCH_ACCOUNT_PERMISSIONS
    gcp = FakeGCP(
        changes={
            # Unsorted and repeated, as an answer could come.
            "project permissions": {"permissions": ["serviceusage.services.enable", both, both]},
            "account permissions": {"permissions": [both, "iam.serviceAccounts.actAs"]},
            "billing permissions": {"permissions": ["billing.budgets.update"]},
        }
    )
    code, out = check(ENV, gcp)
    assert code != 0
    line = line_for(out, "agent permissions")
    assert line == (
        "cost-check: FAIL agent permissions: loose: this account could move a fence; it holds "
        f"on the project: {both}, serviceusage.services.enable; "
        f"on the kill switch account: iam.serviceAccounts.actAs, {both}; "
        "on the billing account: billing.budgets.update"
    ), line
    assert line.count(both) == 2
    for identifier in (PROJECT, "the-account", "billingAccounts", KILL_SWITCH_ACCOUNT, "123"):
        assert identifier not in out


@pytest.mark.parametrize(
    "named",
    ["billing.budgets.update", f"{P}/serviceAccounts/{KILL_SWITCH_ACCOUNT}"],
    ids=["another-resources-permission", "a-name-carrying-identifiers"],
)
def test_an_answer_naming_a_permission_not_asked_fails_without_printing_it(named: str) -> None:
    gcp = FakeGCP(changes={"project permissions": {"permissions": [named]}})
    code, out = check(ENV, gcp)
    assert code != 0
    line = line_for(out, "agent permissions")
    assert line.startswith("cost-check: FAIL agent permissions: loose: an answer of unexpected"), (
        line
    )
    assert named not in out
    assert PROJECT not in out


def test_the_fence_moving_permissions_include_every_known_route() -> None:
    assert {
        "cloudquotas.quotas.update",
        "iam.serviceAccounts.disable",
        "pubsub.topics.setIamPolicy",
        "pubsub.topics.detachSubscription",
        "pubsub.subscriptions.update",
    } <= set(PROJECT_PERMISSIONS)
    assert "billing.accounts.setIamPolicy" in BILLING_PERMISSIONS
    assert {
        "iam.serviceAccounts.getAccessToken",
        "iam.serviceAccountKeys.create",
        "iam.serviceAccounts.actAs",
    } <= set(KILL_SWITCH_ACCOUNT_PERMISSIONS)


def test_each_permission_is_only_tested_on_its_own_resource() -> None:
    gcp = FakeGCP()
    check(ENV, gcp)
    asked = {
        c[-1]: set(json.loads(c[c.index("-d") + 1])["permissions"])
        for c in gcp.calls
        if c[-1].endswith(":testIamPermissions")
    }
    assert asked == {
        f"https://cloudresourcemanager.googleapis.com/v1/{P}:testIamPermissions": set(
            PROJECT_PERMISSIONS
        ),
        f"https://cloudbilling.googleapis.com/v1/{ACCOUNT}:testIamPermissions": set(
            BILLING_PERMISSIONS
        ),
        f"https://iam.googleapis.com/v1/{P}/serviceAccounts/{KILL_SWITCH_ACCOUNT}"
        ":testIamPermissions": set(KILL_SWITCH_ACCOUNT_PERMISSIONS),
    }


def test_an_unreadable_budget_is_reported_and_neither_passes_nor_fails() -> None:
    code, out = check(ENV, FakeGCP())
    line = line_for(out, "budget:")
    assert line.startswith("cost-check: NOT CHECKED ")
    assert "not readable by this account" in line
    assert " ok" not in line
    assert code == 0
    assert "1 not checked (budget)" in out.splitlines()[-1]
    failing, failed = check(ENV, FakeGCP(cost="0.01"))
    assert failing != 0
    assert line_for(failed, "budget:").startswith("cost-check: NOT CHECKED ")


def test_a_budget_refused_for_another_reason_names_it() -> None:
    code, out = check(ENV, FakeGCP(changes={"budgets": SERVICE_DISABLED}))
    line = line_for(out, "budget")
    assert line.startswith("cost-check: NOT CHECKED ")
    assert "PERMISSION_DENIED" in line
    assert "SERVICE_DISABLED" in line
    assert "not readable by this account" not in line
    assert "identifier" not in out
    assert code == 0


def test_an_unreadable_iam_policy_leaves_the_roles_not_checked() -> None:
    code, out = check(ENV, FakeGCP(changes={"iam policy": DENIED}))
    line = line_for(out, "kill switch roles")
    assert line.startswith("cost-check: NOT CHECKED ")
    assert "not readable by this account" in line
    assert code == 0
    assert "2 not checked (kill switch roles, budget)" in out.splitlines()[-1]


def narrowed(edit: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    answer = readable_budget()
    edit(answer["budgets"][1])
    return answer


@pytest.mark.parametrize(
    "budget",
    [
        narrowed(lambda b: b["budgetFilter"].update(services=["services/bigquery"])),
        narrowed(lambda b: b["budgetFilter"].update(labels={"team": {"values": ["x"]}})),
        narrowed(lambda b: b["budgetFilter"].update(calendarPeriod="QUARTER")),
        narrowed(
            lambda b: b["budgetFilter"].update(
                customPeriod={"startDate": {"year": 2026, "month": 1, "day": 1}}
            )
        ),
        narrowed(lambda b: b["thresholdRules"][0].update(spendBasis="FORECASTED_SPEND")),
        narrowed(lambda b: b["budgetFilter"].update(projects=["projects/123", "projects/9"])),
        narrowed(lambda b: b.update(amount={"lastPeriodAmount": {}})),
        narrowed(lambda b: b.update(thresholdRules=None)),
    ],
)
def test_a_readable_budget_narrower_than_its_definition_fails(budget: dict[str, Any]) -> None:
    code, out = check(ENV, FakeGCP(changes={"budgets": budget}))
    assert code != 0, out
    assert line_for(out, "budget").startswith("cost-check: FAIL "), out


def test_a_readable_budget_is_compared_with_its_definition() -> None:
    code, out = check(ENV, FakeGCP(changes={"budgets": readable_budget()}))
    assert code == 0, out
    assert line_for(out, "budget:").startswith("cost-check: ok ")
    loose = readable_budget()
    loose["budgets"][1]["amount"]["specifiedAmount"]["units"] = "100"
    loose["budgets"][1]["thresholdRules"] = [{"thresholdPercent": 0.5}]
    code, out = check(ENV, FakeGCP(changes={"budgets": loose}))
    assert code != 0
    assert line_for(out, "budget:").startswith("cost-check: FAIL ")
    code, out = check(ENV, FakeGCP(changes={"budgets": {"budgets": []}}))
    assert code != 0
    assert line_for(out, "budget:").startswith("cost-check: FAIL ")


FENCE_OF = {
    "billing": "billing link",
    "quota": "daily query cap",
    "topic": "budget topic",
    "workflow": "kill switch workflow",
    "trigger": "kill switch trigger",
    "subscription": "kill switch trigger",
    "kill switch account": "kill switch account",
    "iam policy": "kill switch roles",
    "project permissions": "agent permissions",
    "billing permissions": "agent permissions",
    "account permissions": "agent permissions",
}


@pytest.mark.parametrize("read", sorted(FENCE_OF))
@pytest.mark.parametrize("answer", ["", "null", "[]", '"text"', '{"error": "flat"}'])
def test_an_unreadable_answer_fails_its_own_fence(read: str, answer: str) -> None:
    code, out = check(ENV, FakeGCP(changes={read: answer}))
    assert code != 0, out
    assert line_for(out, FENCE_OF[read]).startswith("cost-check: FAIL "), out
    assert out.splitlines()[-1].startswith("cost-check: failed"), out


@pytest.mark.parametrize(
    ("read", "answer"),
    [
        ("quota", {"consumerQuotaLimits": "none"}),
        ("quota", {"consumerQuotaLimits": [{"name": None}]}),
        ("workflow", {"state": "ACTIVE", "userEnvVars": None}),
        ("trigger", {"transport": None}),
        ("project permissions", {"permissions": "everything"}),
        ("budgets", {"budgets": [None]}),
    ],
)
def test_an_answer_of_the_wrong_shape_fails_its_own_fence(read: str, answer: Any) -> None:
    fence = FENCE_OF.get(read, "budget")
    code, out = check(ENV, FakeGCP(changes={read: answer}))
    assert code != 0, out
    assert line_for(out, fence).startswith("cost-check: FAIL "), out


@pytest.mark.parametrize(
    "failure",
    [FileNotFoundError(2, "No such file"), subprocess.CalledProcessError(7, ["tool"], "", "")],
)
def test_a_missing_or_failing_tool_fails_every_line_without_a_traceback(
    failure: Exception,
) -> None:
    def broken(command: Sequence[str]) -> str:
        raise failure

    code, out = check(ENV, broken)
    assert code != 0
    assert out.splitlines()[0].startswith("cost-check: FAIL cost:")
    for fence in ("billing link", "daily query cap", "kill switch workflow", "agent permissions"):
        assert line_for(out, fence).startswith("cost-check: FAIL "), out
    assert "Traceback" not in out


def test_the_output_names_fences_by_role_never_by_identifier() -> None:
    for gcp in (FakeGCP(), FakeGCP(cost="1", changes={"workflow": NOT_FOUND})):
        _, out = check(ENV, gcp)
        assert PROJECT not in out
        assert "the-account" not in out
        assert "iam.gserviceaccount.com" not in out


def test_a_failing_tool_fails_the_check_without_leaking_its_identifiers() -> None:
    def broken(command: Sequence[str]) -> str:
        if command[0] == "bq":
            raise subprocess.CalledProcessError(2, command, "", f"Not found: {PROJECT}:billing")
        return FakeGCP()(command)

    code, out = check(ENV, broken)
    assert code != 0
    assert "cost query failed" in out
    assert PROJECT not in out


@pytest.mark.parametrize("export", ["billing", "a.b.c", "b.t`; DROP", ""])
def test_an_export_name_that_is_not_dataset_table_is_refused(export: str) -> None:
    with pytest.raises(ValueError, match="dataset.table"):
        month_to_date_sql(PROJECT, export)


def test_a_project_id_that_is_not_one_is_refused() -> None:
    with pytest.raises(ValueError, match="project id"):
        month_to_date_sql("the-lab`; x", "billing.export_v1")


def test_the_query_is_capped_and_scoped_to_the_project() -> None:
    command = bq_command(PROJECT, "billing.export_v1")
    assert f"--maximum_bytes_billed={MAX_BYTES_BILLED}" in command
    assert f"--parameter=project:STRING:{PROJECT}" in command
    assert f"`{PROJECT}.billing.export_v1`" in command[-1]


# Off the proxy: curl sends the token of gcloud's own login.


def test_behind_the_proxy_curl_sends_no_credential_and_gcloud_is_not_asked() -> None:
    gcp = FakeGCP()
    code, out = check(ENV, gcp)
    assert code == 0, out
    assert [c for c in gcp.calls if c[0] == "gcloud"] == []
    assert not any("-H" in c and any(a.startswith("@") for a in c) for c in gcp.calls)


def test_off_the_proxy_every_read_sends_the_logins_token_from_a_file() -> None:
    gcp = FakeGCP()
    code, out = check(OFF_PROXY, gcp)
    assert code == 0, out
    curls = [c for c in gcp.calls if c[0] == "curl"]
    assert len(gcp.headers) == len(curls) > 0
    assert set(gcp.headers) == {f"Authorization: Bearer {LOGIN_CREDENTIAL}\n"}
    assert [c for c in gcp.calls if c[0] == "gcloud"] == [["gcloud", "auth", "print-access-token"]]
    assert not any(LOGIN_CREDENTIAL in " ".join(c) for c in gcp.calls)
    assert LOGIN_CREDENTIAL not in out


def test_the_header_file_is_readable_by_this_user_only_and_removed_after() -> None:
    seen: list[tuple[Path, int, int]] = []
    gcp = FakeGCP()

    def run(command: Sequence[str]) -> str:
        for value in command:
            if value.startswith("@"):
                header = Path(value[1:])
                modes = header.stat().st_mode & 0o777, header.parent.stat().st_mode & 0o777
                seen.append((header, *modes))
        return gcp(command)

    check(OFF_PROXY, run)
    assert seen
    assert {(file, folder) for _, file, folder in seen} == {(0o600, 0o700)}
    assert len({path for path, _, _ in seen}) == 1
    assert not any(path.exists() or path.parent.exists() for path, _, _ in seen)


@pytest.mark.parametrize(
    "token",
    [
        subprocess.CalledProcessError(1, ["gcloud"], "", "a message naming an account"),
        FileNotFoundError(2, "No such file"),
        "",
        "two words",
    ],
    ids=["gcloud-fails", "no-gcloud", "empty", "not-one-token"],
)
def test_off_the_proxy_without_a_login_token_every_read_fence_fails_and_nothing_is_sent(
    token: str | Exception,
) -> None:
    gcp = FakeGCP(token=token)
    code, out = check(OFF_PROXY, gcp)
    assert code != 0, out
    assert line_for(out, "billing link").startswith(
        "cost-check: FAIL billing link: could not be read (no login token"
    )
    for fence in ("daily query cap", "kill switch workflow", "kill switch account"):
        assert "no login token" in line_for(out, fence), out
    assert [c for c in gcp.calls if c[0] == "curl"] == []
    assert len([c for c in gcp.calls if c[0] == "gcloud"]) == 1
    assert "account" not in out.split("no login token")[1].split(")")[0]


PERMISSION_READS = {"project permissions", "billing permissions", "account permissions"}


def test_off_the_proxy_the_agents_permissions_are_not_checked_and_not_asked() -> None:
    """testIamPermissions answers for the caller, which off the proxy is the machine's login."""
    gcp = FakeGCP(changes={"project permissions": {"permissions": list(PROJECT_PERMISSIONS)}})
    code, out = check(OFF_PROXY, gcp)
    assert code == 0, out
    line = line_for(out, "agent permissions")
    assert line.startswith("cost-check: NOT CHECKED agent permissions: off the proxy"), out
    assert not [c for c in gcp.calls if c[-1].endswith(":testIamPermissions")]


@pytest.mark.parametrize("read", sorted(set(FENCE_OF) - PERMISSION_READS))
def test_off_the_proxy_a_read_the_login_is_refused_is_not_checked(read: str) -> None:
    code, out = check(OFF_PROXY, FakeGCP(changes={read: DENIED}))
    line = line_for(out, FENCE_OF[read])
    assert line.startswith(
        f"cost-check: NOT CHECKED {FENCE_OF[read]}: not readable by this account"
    ), out
    assert code == 0, out


@pytest.mark.parametrize("read", sorted(set(FENCE_OF) - {"iam policy"}))
def test_behind_the_proxy_a_refused_read_still_fails(read: str) -> None:
    """The agent account is granted every read but the roles' and the budget's (their tests
    above), so a refusal behind the proxy means a grant has gone."""
    code, out = check(ENV, FakeGCP(changes={read: DENIED}))
    assert code != 0, out
    assert line_for(out, FENCE_OF[read]).startswith("cost-check: FAIL "), out


@pytest.mark.parametrize("read", sorted(set(FENCE_OF) - PERMISSION_READS))
def test_off_the_proxy_an_unauthenticated_read_still_fails(read: str) -> None:
    unauthenticated = {"error": {"code": 401, "message": "m", "status": "UNAUTHENTICATED"}}
    code, out = check(OFF_PROXY, FakeGCP(changes={read: unauthenticated}))
    assert code != 0, out
    assert line_for(out, FENCE_OF[read]).startswith("cost-check: FAIL "), out


def test_off_the_proxy_curl_reads_no_curlrc_and_behind_it_the_command_is_unchanged() -> None:
    """`-q` must come first; a curlrc's trace or header-dump options would write the token out."""
    off, behind = FakeGCP(), FakeGCP()
    check(OFF_PROXY, off)
    check(ENV, behind)
    assert {c[1] for c in off.calls if c[0] == "curl"} == {"-q"}
    assert {tuple(c[1:4]) for c in behind.calls if c[0] == "curl"} == {("-sS", "--max-time", "60")}


@pytest.mark.parametrize("reason", ["SERVICE_DISABLED", "USER_PROJECT_DENIED", "ACCESS_DENIED"])
@pytest.mark.parametrize("read", sorted(set(FENCE_OF) - PERMISSION_READS - {"iam policy"}))
def test_off_the_proxy_a_refusal_that_is_not_a_missing_permission_still_fails(
    read: str, reason: str
) -> None:
    refused = copy.deepcopy(SERVICE_DISABLED)
    refused["error"]["details"][0]["reason"] = reason
    code, out = check(OFF_PROXY, FakeGCP(changes={read: refused}))
    assert code != 0, out
    assert line_for(out, FENCE_OF[read]).startswith("cost-check: FAIL "), out


def test_off_the_proxy_a_loose_trigger_fails_though_its_subscription_is_refused() -> None:
    loose = changed(
        "trigger",
        lambda t: t.update(serviceAccount=f"another-account@{PROJECT}.iam.gserviceaccount.com"),
    )
    code, out = check(OFF_PROXY, FakeGCP(changes={"trigger": loose, "subscription": DENIED}))
    assert code != 0, out
    assert line_for(out, "kill switch trigger").startswith("cost-check: FAIL "), out


@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_injected_token_is_not_the_proxy(value: str) -> None:
    gcp = FakeGCP()
    check(OFF_PROXY | {"CLOUDSDK_AUTH_ACCESS_TOKEN": value}, gcp)
    assert len(gcp.headers) == len([c for c in gcp.calls if c[0] == "curl"]) > 0


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_terminated_run_removes_the_header_file_and_restores_the_handlers(signum: int) -> None:
    before = signal.getsignal(signum)
    seen: list[Path] = []
    gcp = FakeGCP()

    def run(command: Sequence[str]) -> str:
        seen.extend(Path(v[1:]) for v in command if v.startswith("@"))
        if seen:
            os.kill(os.getpid(), signum)
        return gcp(command)

    with pytest.raises(SystemExit) as stopped:
        check(OFF_PROXY, run)
    assert stopped.value.code == 128 + signum
    assert seen
    assert not any(path.exists() or path.parent.exists() for path in seen)
    assert signal.getsignal(signum) == before


# A read the API refuses for a rate limit is sent again after a pause, a bounded number of times.

RATE_LIMITED = {
    "error": {
        "code": 429,
        "message": "quota exceeded",
        "status": "RESOURCE_EXHAUSTED",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "RATE_LIMIT_EXCEEDED",
                "domain": "googleapis.com",
            }
        ],
    }
}


class Limited(FakeGCP):
    """The live answers, but each read of `key` refused for a rate limit `times` times first."""

    def __init__(self, key: str, times: int, refusal: dict[str, Any] = RATE_LIMITED) -> None:
        super().__init__()
        self.key, self.left, self.refusal = key, times, refusal
        self.tries = 0

    def __call__(self, command: Sequence[str]) -> str:
        if command[0] == "curl" and route(command) == self.key:
            self.tries += 1
            if self.left:
                self.left -= 1
                self.calls.append(list(command))
                return json.dumps(self.refusal)
        return super().__call__(command)


def test_a_rate_limited_billing_read_passes_on_the_next_attempt() -> None:
    gcp, paused = Limited("billing", 1), []
    code, out = check(ENV, gcp, paused.append)
    assert code == 0, out
    assert gcp.tries == 2
    assert paused == [RATE_LIMIT_PAUSES[0]]
    assert line_for(out, "billing link").startswith("cost-check: ok billing link:"), out


def test_a_billing_read_rate_limited_on_every_attempt_fails_the_check() -> None:
    """An unread billing link leaves the budget unchecked, so the retries end in a failure."""
    gcp, paused = Limited("billing", len(RATE_LIMIT_PAUSES) + 1), []
    code, out = check(ENV, gcp, paused.append)
    assert code == 1, out
    assert gcp.tries == len(RATE_LIMIT_PAUSES) + 1
    assert paused == list(RATE_LIMIT_PAUSES)
    assert line_for(out, "billing link") == (
        "cost-check: FAIL billing link: could not be read (RESOURCE_EXHAUSTED, reason "
        f"RATE_LIMIT_EXCEEDED, on each of {len(RATE_LIMIT_PAUSES) + 1} attempts)"
    )
    assert out.splitlines()[-1].startswith("cost-check: failed on billing link;"), out


def info(reason: str) -> list[dict[str, str]]:
    return [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]


@pytest.mark.parametrize(
    "refusal",
    [
        {"error": {"code": 429, "message": "m"}},
        {"error": {"code": 429, "message": "m", "status": "RESOURCE_EXHAUSTED"}},
        {
            "error": {
                "code": 403,
                "message": "m",
                "status": "X",
                "details": info("RATE_LIMIT_EXCEEDED"),
            }
        },
    ],
    ids=["only-the-code", "only-the-status", "only-the-reason"],
)
def test_each_sign_of_a_rate_limit_alone_is_retried(refusal: dict[str, Any]) -> None:
    gcp, paused = Limited("topic", 1, refusal), []
    code, out = check(ENV, gcp, paused.append)
    assert code == 0, out
    assert gcp.tries == 2 and paused == [RATE_LIMIT_PAUSES[0]]


def test_the_retries_are_the_two_pauses_the_architecture_names() -> None:
    assert RATE_LIMIT_PAUSES == (5.0, 15.0)
    assert (
        "sent twice more after pauses of 5 and 15 seconds" in (REPO / "ARCHITECTURE.md").read_text()
    )


def test_a_refusal_that_is_no_rate_limit_is_not_retried() -> None:
    gcp, paused = Limited("billing", 1, DENIED), []
    _, out = check(ENV, gcp, paused.append)
    assert gcp.tries == 1 and paused == []
    assert "attempts" not in line_for(out, "billing link"), out
