"""The access review (`python -m access.review`): every identity in the report with its kind,
owner, catalogue grants, the roles the configuration gives it, its tag reads and whom it can act
as; the duty check that refuses a persona holding both sides of a conflicting pair; and the
refusal to write a report from a configuration holding a grant the review cannot attribute.

What the report must say is stated here from the catalogues and from the grants the access rules
tests derive in `platform/gcp`, apart from the code under test. Nothing here calls GCP.
"""

import copy
import re
import subprocess
import sys
from typing import Any

import hcl2
import pytest
from cost_check import (
    BILLED_READ_PERMISSION,
    BILLING_PERMISSIONS,
    KILL_SWITCH_ACCOUNT_PERMISSIONS,
    PROJECT_PERMISSIONS,
    READS,
)

from access.review import (
    REPO,
    Conflict,
    Grant,
    conflicts,
    declared_grants,
    load_catalogues,
    load_config,
    render,
    review,
)
from tests.platform.test_access_rules import (
    RECORDED,
    expected_aggregate_grants,
    expected_built,
    expected_dataset_grants,
    expected_purpose_grants,
    expected_readers,
)

Doc = dict[str, Any]
Config = dict[str, list[Any]]
# The pairs the catalogues can state today, pinned here, so making another one checkable (or
# dropping this one) is a reviewed change to the data and to this line together.
CHECKABLE = {"enter-and-approve-entry"}
# The roles the owner granted the agent account by hand, as recorded on the tracker after the
# owner narrowed them; adding one is a reviewed change to the data and to these lines together.
# No predefined role on the project or on a table: narrow custom roles replaced service usage
# consumer and the cost view's data viewer role (below).
HAND_GRANTED: list[str] = []
HAND_GRANTED_BILLING = ["roles/billing.viewer"]
HAND_GRANTED_CUSTOM = ["labQueryRunner", "labFenceReader"]
HAND_GRANTED_TABLES: list[tuple[str, str]] = []
HAND_GRANTED_CUSTOM_TABLES = [("labViewReader", "the billing export's cost view")]
# What a custom role on the cost view may hold: reading the view and its rows.
VIEW_READ = {"bigquery.tables.get", "bigquery.tables.getData"}
# The project permissions the cost check's REST reads need, from its own table of every read.
CHECK_READS = {p for _, p, scope in READS if scope == "project" and p is not None}
# Billing a read to the project, which the check's billed reads need beside its READS.
BILLED = {BILLED_READ_PERMISSION}
# The only BigQuery permissions a project-wide hand grant may hold: running jobs, for the cost
# query, and reading BigQuery's settings.
QUERY_PERMISSIONS = {"bigquery.jobs.create", "bigquery.config.get"}
# Permissions no hand-granted role may hold: the cost check's fence-moving ones (minting a token
# and acting as an account among them) and setting anyone's access to anything.
REFUSED = {*PROJECT_PERMISSIONS, *BILLING_PERMISSIONS, *KILL_SWITCH_ACCOUNT_PERMISSIONS}
QUERY_ROLE = ("Runs BigQuery queries (custom role)", "the lab project")
# The native data agent's stateless chat, beside every query role a persona holds.
NATIVE_AGENT_ROLE = ("Asks the native data agent (custom role)", "the lab project")
VIEWER = "roles/bigquery.dataViewer"
CLEAR = "roles/datacatalog.categoryFineGrainedReader"
MASKED = "roles/bigquerydatapolicy.maskedReader"
TOKENS = "roles/iam.serviceAccountTokenCreator"
KINDS = {"human": "human persona", "agent": "agent persona"}
KILL_SWITCH_DECLARED = {
    ("roles/billing.projectManager", "the lab project"),
    ("roles/eventarc.eventReceiver", "the lab project"),
    ("roles/workflows.invoker", "the lab project"),
}


@pytest.fixture(scope="module")
def docs() -> dict[str, Doc]:
    return load_catalogues()


@pytest.fixture(scope="module")
def config() -> Config:
    return load_config()


@pytest.fixture(scope="module")
def written(tmp_path_factory: pytest.TempPathFactory) -> str:
    """The report as the command writes it."""
    path = tmp_path_factory.mktemp("review") / "access-review.md"
    subprocess.run(  # noqa: S603
        [sys.executable, "-m", "access.review", str(path)], cwd=REPO, check=True, timeout=120
    )
    return path.read_text()


def sections(report: str) -> dict[str, str]:
    """Each identity's section of the report, by identity id."""
    parts = re.split(r"^## `([a-z0-9-]+)`$", report, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def table(section: str, header: str) -> list[list[str]]:
    """The rows of the table in the section whose header starts with `header`."""
    lines = section.splitlines()
    if f"| {header}" not in [line[: len(header) + 2] for line in lines]:
        return []
    start = next(i for i, line in enumerate(lines) if line.startswith(f"| {header}"))
    rows = []
    for line in lines[start + 2 :]:
        if not line.startswith("| "):
            break
        rows.append(line.strip("| ").split(" | "))
    return rows


def roles(section: str) -> dict[tuple[str, str], str]:
    return {(role, on): source for role, on, source in table(section, "Role")}


def expected_roles(persona: str) -> set[tuple[str, str]]:
    """What the configuration gives a persona, as the access rules tests derive it."""
    grants = {
        (r, f"warehouse dataset {d}") for p, d, r in expected_dataset_grants() if p == persona
    }
    grants |= {
        (VIEWER, f"warehouse dataset {d}") for p, d in expected_aggregate_grants() if p == persona
    }
    grants |= {
        (VIEWER, f"warehouse dataset {d}") for p, d in expected_purpose_grants() if p == persona
    }
    query: set[tuple[str, str]] = {QUERY_ROLE} if grants else set()
    # The native agent's chat goes only to a persona shown a table: one with a purpose's views or
    # an aggregate view.
    shown = {p for p, _ in expected_aggregate_grants()} | {p for p, _ in expected_purpose_grants()}
    if persona in shown:
        query.add(NATIVE_AGENT_ROLE)
    clear = {(CLEAR, f"policy tag {t}") for t, p in expected_readers("clear") if p == persona}
    masked = {(MASKED, f"masking rule {t}") for t, p in expected_readers("masked") if p == persona}
    return grants | query | clear | masked


def test_the_report_covers_every_persona_with_its_kind_owner_grants_roles_and_tags(
    written: str, docs: dict[str, Doc]
) -> None:
    found = sections(written)
    owners = docs["review"]["owners"]
    for persona in docs["access"]["personas"]:
        section = found.pop(persona["id"])
        assert f"- Kind: {KINDS[persona['kind']]}\n" in section, persona["id"]
        assert f"- Owner: `{owners[persona['id']]}`\n" in section, persona["id"]
        assert {tuple(row) for row in table(section, "Product")} == {
            (g["product"], g.get("entity", "group"), g["access"])
            for g in docs["access"]["grants"]
            if g["persona"] == persona["id"]
        }, persona["id"]
        assert set(roles(section).values()) <= {"declared"}, persona["id"]
        assert set(roles(section)) == expected_roles(persona["id"]), persona["id"]
        for tag in docs["columns"]["tags"]:
            read = (
                "clear"
                if persona["id"] in tag["clear"]
                else f"masked ({tag['masking']})"
                if persona["id"] in tag["masked"]
                else "no role"
            )
            assert f"{tag['id']} {read}" in section, (persona["id"], tag["id"])
        assert "- Acts as: nobody\n" in section, persona["id"]
    assert set(found) == {a["id"] for a in docs["review"]["accounts"]}


def test_the_agent_account_shows_its_roles_its_reach_and_the_conflict_it_holds(
    written: str, docs: dict[str, Doc]
) -> None:
    section = sections(written)["agent"]
    personas = [p["id"] for p in docs["access"]["personas"]]
    rows = roles(section)
    assert {k for k, source in rows.items() if source == "declared"} == {
        *{
            ("Builds the warehouse models (custom role)", f"warehouse dataset {d}")
            for d in expected_built()
        },
        (CLEAR, "every policy tag"),
        ("roles/datacatalog.viewer", "the policy-tag taxonomy"),
        ("roles/storage.objectUser", "the landing bucket"),
        *{(TOKENS, f"account {p}") for p in [*personas, "publisher"]},
        ("Reads one Pub/Sub topic (custom role)", "Pub/Sub topic budget"),
        ("Reads one service account (custom role)", "account kill-switch"),
    }
    assert {k for k, source in rows.items() if source == "granted by hand, not declared"} == {
        ("Runs BigQuery queries (custom role)", "the lab project"),
        ("Reads the lab's spend fences (custom role)", "the lab project"),
        ("Reads the cost view (custom role)", "the billing export's cost view"),
        ("roles/billing.viewer", "the lab project's billing account"),
    }
    acts = ", ".join(f"`{p}`" for p in sorted([*personas, "publisher"]))
    assert f"- Acts as: {acts}, holding each one's grants in turn\n" in section
    assert (
        "- Acts as its own owner, `agent-operator`, and every other owner "
        "(`auditor`, `group-controller`)\n"
    ) in section
    for tag in docs["columns"]["tags"]:
        assert f"{tag['id']} clear" in section
    assert (
        "- **Conflict acting as others, not refused:** `enter-and-approve-entry` on chicago: "
        "draft ledger as `proposer`; post ledger as `approver`\n"
    ) in section
    assert "- Conflicts: none" not in section


def test_a_purpose_persona_reaches_its_purposes_views_and_no_product_dataset_with_tables(
    written: str, docs: dict[str, Doc]
) -> None:
    """Each persona's section names the purpose datasets it reads, and none of the datasets of a
    product with tables, which its purposes' views read for it."""
    found = sections(written)
    tabled = {
        f"warehouse dataset {p['id'].replace('-', '_')}"
        for p in docs["access"]["data_products"]
        if p.get("tables")
    }
    for persona in docs["access"]["personas"]:
        reached = {on for _, on in roles(found[persona["id"]])}
        purposes = {
            f"warehouse dataset {u['id'].replace('-', '_')}"
            for u in docs["purposes"]["purposes"]
            if persona["id"] in u["personas"]
        }
        assert purposes <= reached, persona["id"]
        assert not reached & tabled, persona["id"]
    assert tabled == {"warehouse dataset payments", "warehouse dataset group_totals"}


def test_the_publisher_writes_the_governed_copies_reads_the_marts_and_acts_as_nobody(
    written: str,
) -> None:
    section = sections(written)["publisher"]
    assert {k for k, source in roles(section).items() if source == "declared"} == {
        ("Publishes the governed copies (custom role)", "warehouse dataset payments"),
        ("Runs BigQuery queries (custom role)", "the lab project"),
        ("roles/bigquery.dataViewer", "warehouse dataset intermediate"),
    }
    assert "- Acts as: nobody\n" in section
    assert "- Owner: `group-controller`\n" in section


def test_the_kill_switch_shows_its_project_roles_and_reads_nothing(written: str) -> None:
    section = sections(written)["kill-switch"]
    assert set(roles(section)) == KILL_SWITCH_DECLARED
    assert "- Acts as: nobody\n" in section
    assert "clear" not in section.split("- Tagged columns:")[1].splitlines()[0]


def test_the_report_is_the_same_bytes_each_time_and_names_no_account_or_project(
    written: str,
) -> None:
    again = subprocess.run(  # noqa: S603
        [sys.executable, "-c", "import access.review as r; print(r.report(), end='')"],
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    ).stdout
    assert again == written
    for leak in ("@", "gserviceaccount", "projects/", "${", "var.", "each."):
        assert leak not in written, leak


def summary(report: str) -> list[list[str]]:
    return table(report.split("\n## ")[0], "Identity")


def test_every_identity_has_one_owner_a_human_persona_other_than_itself(
    docs: dict[str, Doc],
) -> None:
    humans = {p["id"] for p in docs["access"]["personas"] if p["kind"] == "human"}
    identities = [p["id"] for p in docs["access"]["personas"]]
    identities += [a["id"] for a in docs["review"]["accounts"]]
    owners = docs["review"]["owners"]
    assert sorted(owners) == sorted(identities)
    for identity, owner in owners.items():
        assert owner in humans, identity
        assert owner != identity, identity


HAND_FIELDS = (
    "project_roles_granted_by_hand",
    "billing_account_roles_granted_by_hand",
    "custom_roles_granted_by_hand",
    "table_roles_granted_by_hand",
    "custom_table_roles_granted_by_hand",
)


def agent_entry(docs: dict[str, Doc]) -> Doc:
    (agent,) = [a for a in docs["review"]["accounts"] if a["id"] == "agent"]
    return agent


def test_the_cost_views_custom_role_only_reads_the_view(docs: dict[str, Doc]) -> None:
    for role in agent_entry(docs)["custom_table_roles_granted_by_hand"]:
        assert set(role["permissions"]) <= VIEW_READ, role["id"]
    others = [a for a in docs["review"]["accounts"] if a["id"] != "agent"]
    assert all(field not in a for a in others for field in HAND_FIELDS)


def hand_granted_permissions(docs: dict[str, Doc]) -> dict[str, set[str]]:
    """Each role the agent holds by hand with the permissions it holds; an unrecorded predefined
    role holds a marker the pin and the token and access checks refuse."""
    agent = agent_entry(docs)
    held = {r["id"]: set(r["permissions"]) for r in agent["custom_roles_granted_by_hand"]}
    held |= {r["id"]: set(r["permissions"]) for r in agent["custom_table_roles_granted_by_hand"]}
    for role in [
        *agent.get("project_roles_granted_by_hand", []),
        *agent.get("billing_account_roles_granted_by_hand", []),
        *(g["role"] for g in agent.get("table_roles_granted_by_hand", [])),
    ]:
        held[role] = set(RECORDED.get(role, ["<no recorded permission list>"]))
    return held


# Permissions ending in one of these verbs on a BigQuery or Cloud Storage resource other than jobs
# (what a job may write is granted on the datasets); a backstop beside the allowlist of what a
# project-wide hand role may hold, not a list of every write.


def test_no_project_wide_hand_role_holds_a_bigquery_or_storage_permission_but_running_queries(
    docs: dict[str, Doc],
) -> None:
    """A project-wide hand grant holds no BigQuery permission but running jobs and reading
    BigQuery's settings, and no Cloud Storage permission."""
    held = hand_granted_permissions(docs)
    data = {
        p
        for role in [*HAND_GRANTED, *HAND_GRANTED_CUSTOM]
        for p in held[role]
        if p.split(".")[0] in ("bigquery", "storage") and p not in QUERY_PERMISSIONS
    }
    assert data == set()


def test_a_hand_made_custom_role_holds_only_the_checks_reads_and_running_queries(
    docs: dict[str, Doc],
) -> None:
    """An allowlist: a custom role granted by hand on the project holds only permissions the cost
    check's listed reads need or the two that run queries, so a token, access or data permission
    cannot be added to one without a row in the cost check's READS."""
    allowed = CHECK_READS | QUERY_PERMISSIONS | BILLED
    for role in agent_entry(docs)["custom_roles_granted_by_hand"]:
        assert set(role["permissions"]) <= allowed, role["id"]


def refused_permissions(role: str) -> set[str]:
    """What a role holds that no hand-granted role may: a fence-moving permission, minting a
    token or acting as an account, or setting anyone's access; an unrecorded role is refused."""
    if role not in RECORDED:
        return {"<no recorded permission list>"}
    held = set(RECORDED[role])
    return (held & REFUSED) | {p for p in held if p.endswith(".setIamPolicy")}


def test_no_hand_granted_predefined_role_mints_tokens_sets_access_or_moves_a_fence() -> None:
    for role in [*HAND_GRANTED, *HAND_GRANTED_BILLING, *(r for r, _ in HAND_GRANTED_TABLES)]:
        assert refused_permissions(role) == set(), role


@pytest.mark.parametrize(
    "role", [*HAND_GRANTED_CUSTOM, *(r for r, _ in HAND_GRANTED_CUSTOM_TABLES)]
)
def test_no_hand_granted_custom_role_mints_tokens_sets_access_or_moves_a_fence(
    docs: dict[str, Doc], role: str
) -> None:
    held = hand_granted_permissions(docs)[role]
    assert (held & REFUSED) | {p for p in held if p.endswith(".setIamPolicy")} == set()


def test_a_service_account_the_review_does_not_list_is_refused(
    docs: dict[str, Doc], config: Config
) -> None:
    planted = copy.deepcopy(config)
    planted["resource"].append({"google_service_account": {"unlisted": {"account_id": "x"}}})
    with pytest.raises(ValueError, match="does not list"):
        declared_grants(docs, planted)
    ghost = copy.deepcopy(docs)
    account = {**ghost["review"]["accounts"][0], "id": "ghost"}
    ghost["review"]["accounts"].append({**account, "declared": "google_service_account.ghost"})
    with pytest.raises(ValueError, match="undeclared"):
        declared_grants(ghost, config)


def planted(config: Config, hcl: str) -> Config:
    """The configuration with the blocks of `hcl` added, as a `.tf` file beside the others."""
    added = hcl2.loads(hcl)
    merged = copy.deepcopy(config)
    for kind, value in added.items():
        if isinstance(value, list):
            merged.setdefault(kind, []).extend(value)
    return merged


AGENT = "serviceAccount:${data.google_service_account.agent.email}"
APPROVER = 'serviceAccount:${google_service_account.persona["approver"].email}'
# Grants the review cannot attribute or read, each of which must stop the report.
REFUSED_PLANTS = {
    "anyone on the internet on the bucket": """
resource "google_storage_bucket_iam_member" "public" {
  bucket = google_storage_bucket.landing.name
  role   = "roles/storage.objectViewer"
  member = "allUsers"
}""",
    "a person's account as data owner of a dataset": """
resource "google_bigquery_dataset_iam_member" "someone" {
  dataset_id = google_bigquery_dataset.warehouse["payments"].dataset_id
  role       = "roles/bigquery.dataOwner"
  member     = "user:${var.someone}"
}""",
    "one purpose's views authorized on a source only another purpose reads": """
resource "google_bigquery_dataset_access" "payment_review_reads_group_totals" {
  for_each   = local.purpose_sources
  dataset_id = google_bigquery_dataset.warehouse["group_totals"].dataset_id
  dataset {
    dataset {
      project_id = var.project
      dataset_id = google_bigquery_dataset.warehouse["payment_review"].dataset_id
    }
    target_types = ["VIEWS"]
  }
}""",
    "an authoritative project policy": f"""
data "google_iam_policy" "admin" {{
  binding {{
    role    = "roles/owner"
    members = ["{AGENT}"]
  }}
}}
resource "google_project_iam_policy" "agent_policy" {{
  project     = data.google_project.lab.project_id
  policy_data = data.google_iam_policy.admin.policy_data
}}""",
    "a grant on a resource the review has no words for": f"""
resource "google_workflows_workflow_iam_member" "agent_invokes" {{
  workflow = google_workflows_workflow.kill_switch.name
  role     = "roles/workflows.invoker"
  member   = "{AGENT}"
}}""",
}


@pytest.mark.parametrize("plant", sorted(REFUSED_PLANTS))
def test_a_grant_the_review_cannot_attribute_or_read_stops_the_report(
    docs: dict[str, Doc], config: Config, plant: str
) -> None:
    with pytest.raises(ValueError, match="refuses the configuration"):
        review(docs, planted(config, REFUSED_PLANTS[plant]))


# Grants the review attributes, each with a line the report then holds in that identity's section.
SHOWN_PLANTS = {
    "the project owner role for the approver": (
        f"""
resource "google_project_iam_member" "approver_owner" {{
  project = data.google_project.lab.project_id
  role    = "roles/owner"
  member  = "{APPROVER}"
}}""",
        "approver",
        "| roles/owner | the lab project | declared |",
    ),
    "the agent acting as the kill switch": (
        f"""
resource "google_service_account_iam_member" "agent_acts_as_ks" {{
  service_account_id = google_service_account.kill_switch.name
  role               = "roles/iam.serviceAccountUser"
  member             = "{AGENT}"
}}""",
        "agent",
        "`kill-switch`",
    ),
    "the kill switch acting as the agent, and through it as every persona": (
        """
resource "google_service_account_iam_member" "ks_acts_as_agent" {
  service_account_id = data.google_service_account.agent.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.kill_switch.email}"
}""",
        "kill-switch",
        "`agent`, `agent-operator`, `approver`",
    ),
    "the agent as masked reader of every rule": (
        f"""
resource "google_bigquery_datapolicy_data_policy_iam_member" "agent_masked" {{
  for_each       = google_bigquery_datapolicy_data_policy.masking
  data_policy_id = each.value.data_policy_id
  role           = "roles/bigquerydatapolicy.maskedReader"
  member         = "{AGENT}"
}}""",
        "agent",
        "| roles/bigquerydatapolicy.maskedReader | every masking rule | declared |",
    ),
}


def test_a_basic_role_is_reported_as_the_value_the_entry_sends(
    docs: dict[str, Doc], config: Config
) -> None:
    """`local.basic_roles` maps a predefined role to the basic form an entry sends; the review
    reports what is sent, so a map that sends OWNER for data viewer shows data owner."""
    changed = copy.deepcopy(config)
    for entry in changed["locals"]:
        if "basic_roles" in entry:
            entry["basic_roles"] = {k: '"OWNER"' for k in entry["basic_roles"]}
    report = render(docs, review(docs, changed))
    line = "| roles/bigquery.dataOwner | warehouse dataset payments_aggregates | declared |"
    assert line in sections(report)["metric-owner"]
    assert "roles/bigquery.dataViewer" not in sections(report)["metric-owner"]


def test_a_basic_role_whose_value_is_no_basic_role_stops_the_report(
    docs: dict[str, Doc], config: Config
) -> None:
    """A `local.basic_roles` value BigQuery would not read as a basic role is refused, never
    reported as the map's key."""
    changed = copy.deepcopy(config)
    for entry in changed["locals"]:
        if "basic_roles" in entry:
            entry["basic_roles"] = {k: '"roles/bigquery.dataOwner"' for k in entry["basic_roles"]}
    with pytest.raises(ValueError, match="a dataset role the review cannot read"):
        review(docs, changed)


@pytest.mark.parametrize("plant", sorted(SHOWN_PLANTS))
def test_a_grant_the_review_attributes_shows_in_its_identitys_section(
    docs: dict[str, Doc], config: Config, written: str, plant: str
) -> None:
    hcl, identity, line = SHOWN_PLANTS[plant]
    report = render(docs, review(docs, planted(config, hcl)))
    assert line in sections(report)[identity]
    assert line not in sections(written)[identity]


def test_no_persona_holds_a_conflicting_pair(docs: dict[str, Doc]) -> None:
    rules = docs["review"]["conflicts"]
    for persona in docs["access"]["personas"]:
        held = [
            Grant(g["product"], g.get("entity"), g["access"])
            for g in docs["access"]["grants"]
            if g["persona"] == persona["id"]
        ]
        assert conflicts(held, rules) == [], persona["id"]


def plant(docs: dict[str, Doc], rule_id: str, entities: tuple[str, str]) -> tuple[Doc, str]:
    """A copy of the catalogue whose first persona holding neither side gains both, the first on
    `entities[0]` and the second on `entities[1]` where the product is entity-scoped."""
    access = copy.deepcopy(docs["access"])
    (rule,) = [r for r in docs["review"]["conflicts"] if r["id"] == rule_id]
    scope = {p["id"]: p["scope"] for p in access["data_products"]}
    sides = {(s["product"], s["access"]) for s in rule["sides"]}
    persona = next(
        p["id"]
        for p in access["personas"]
        if not any(
            (g["product"], g["access"]) in sides
            for g in access["grants"]
            if g["persona"] == p["id"]
        )
    )
    for side, entity in zip(rule["sides"], entities, strict=True):
        grant = {"persona": persona, "product": side["product"], "access": side["access"]}
        if scope[side["product"]] == "entity":
            grant["entity"] = entity
        access["grants"].append(grant)
    return access, persona


@pytest.mark.parametrize("rule_id", sorted(CHECKABLE))
def test_a_planted_conflict_fails_the_duty_check(
    docs: dict[str, Doc], config: Config, rule_id: str
) -> None:
    entity = docs["access"]["entities"][0]["id"]
    access, persona = plant(docs, rule_id, (entity, entity))
    (rule,) = [r for r in docs["review"]["conflicts"] if r["id"] == rule_id]
    scope = {p["id"]: p["scope"] for p in access["data_products"]}
    on = entity if scope[rule["sides"][0]["product"]] == "entity" else None
    reviewed = {r.id: r for r in review({**docs, "access": access}, config)}
    assert reviewed[persona].conflicts == (Conflict(rule_id, (on,)),)
    assert [r.id for r in reviewed.values() if r.conflicts] == [persona]
    with pytest.raises(AssertionError, match=persona):
        test_no_persona_holds_a_conflicting_pair({**docs, "access": access})
    report = render({**docs, "access": access}, list(reviewed.values()))
    assert (
        f"- **Conflict:** holds `{rule_id}` on {on or 'the group'}\n" in sections(report)[persona]
    )
    (row,) = [row for row in summary(report) if row[0] == f"`{persona}`"]
    assert row[4] == f"`{rule_id}` on {on or 'the group'}"


@pytest.mark.parametrize("scope", ["any-entity", "same-entity"])
def test_sides_on_two_entities_conflict_only_in_an_any_entity_pair(
    docs: dict[str, Doc], scope: str
) -> None:
    first, second = (e["id"] for e in docs["access"]["entities"][:2])
    rules = copy.deepcopy(docs["review"]["conflicts"])
    for rule in rules:
        if "sides" in rule:
            rule["scope"] = scope
    for rule_id in sorted(CHECKABLE):
        access, persona = plant(docs, rule_id, (first, second))
        held = [
            Grant(g["product"], g.get("entity"), g["access"])
            for g in access["grants"]
            if g["persona"] == persona
        ]
        found = conflicts(held, rules)
        assert found == ([Conflict(rule_id, (first, second))] if scope == "any-entity" else [])
