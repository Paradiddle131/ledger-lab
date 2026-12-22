"""Offline checks of the lab project: fences inside the free tier, and no grant that moves one."""

import ast
import json
import re
from typing import Any

import pytest
import yaml
from fences import CONFIG, GCP, blocks, declared, local, one, same_workflow, unquote, variable

from access.row_policies import PUBLISHER
from semantics import catalog

REPO = GCP.parents[1]
QUOTA = "google_service_usage_consumer_quota_override"
FREE_REGIONS = {"us-west1", "us-central1", "us-east1"}
FREE_MONTHLY_QUERY_MIB = 1024 * 1024
# Every resource type the definitions may declare; none of them bills inside the free tier.
ALLOWED = {
    "google_billing_budget",
    "google_pubsub_topic",
    "google_pubsub_topic_iam_member",
    "google_service_usage_consumer_quota_override",
    "google_service_account",
    "google_project_iam_member",
    "google_workflows_workflow",
    "google_eventarc_trigger",
    "google_service_account_iam_member",
    "google_storage_bucket",
    "google_storage_bucket_iam_member",
    "google_bigquery_dataset",
    "google_bigquery_dataset_access",
    "google_project_iam_custom_role",
    "google_data_catalog_taxonomy",
    "google_data_catalog_policy_tag",
    "google_data_catalog_policy_tag_iam_member",
    "google_data_catalog_taxonomy_iam_member",
    # The native agent's APIs bill per token after the free window; `agent/native.py` stops first.
    "google_project_service",
    # The catalog bills metadata only past 1 MiB a month.
    "google_dataplex_entry_group_iam_member",
}
ACCOUNT_ID = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
AGENT_MEMBER = "serviceAccount:${data.google_service_account.agent.email}"
MINTER = "${google_project_iam_custom_role.token_minter.name}"


def test_only_allowlisted_resources_are_declared() -> None:
    declared = {rtype for rtype, _ in blocks("resource")}
    assert declared - ALLOWED == set()
    assert declared == ALLOWED, "a fence is missing"


def test_no_module_is_used() -> None:
    assert "module" not in CONFIG


def test_a_resource_read_as_single_refuses_count_and_for_each() -> None:
    with pytest.raises(LookupError, match="multiplied"):
        one("google_bigquery_dataset")


def test_providers_are_pinned_exactly() -> None:
    providers = CONFIG["terraform"][0]["required_providers"][0]
    for name in ("google", "google-beta"):
        assert re.fullmatch(r"\d+\.\d+\.\d+", unquote(providers[name]["version"])), name


def test_the_budget_alerts_from_the_first_cent_and_spans_the_lab_project_with_credits() -> None:
    budget = one("google_billing_budget")
    amount = budget["amount"][0]["specified_amount"][0]
    assert "data.google_billing_account.lab.currency_code" in amount["currency_code"]
    units = float(unquote(amount["units"]))
    assert units <= 1
    cents = sorted(round(r["threshold_percent"] * units * 100) for r in budget["threshold_rules"])
    assert cents[0] == 1, "the first alert is the first hundredth"
    assert all(c <= 5 for c in cents[:-1]), "alerts below the unit are a few hundredths"
    budget_filter = budget["budget_filter"][0]
    assert unquote(budget_filter["credit_types_treatment"]) == "INCLUDE_ALL_CREDITS"
    assert "data.google_project.lab.number" in budget_filter["projects"][0]
    assert "google_pubsub_topic.budget" in budget["all_updates_rule"][0]["pubsub_topic"]


def test_the_daily_query_cap_is_the_owners_and_a_day_stays_inside_the_free_month() -> None:
    quota = one("google_service_usage_consumer_quota_override")
    assert unquote(quota["service"]) == "bigquery.googleapis.com"
    assert "bigquery.googleapis.com/quota/query/usage" in quota["metric"]
    assert "/d/project" in quota["limit"]
    per_day_mib = int(unquote(quota["override_value"]))
    assert per_day_mib == 104858
    assert per_day_mib <= FREE_MONTHLY_QUERY_MIB


def test_regional_pieces_run_in_a_free_tier_region() -> None:
    region = variable("region")
    assert unquote(region["default"]) in FREE_REGIONS
    listed = re.search(r"\[.*?\]", region["validation"][0]["condition"])
    assert listed is not None
    assert set(ast.literal_eval(listed[0])) == FREE_REGIONS
    assert one("google_workflows_workflow")["region"] == "${var.region}"
    assert one("google_eventarc_trigger")["location"] == "${var.region}"


def test_the_kill_switch_fires_far_above_the_alerts_and_holds_one_billing_role() -> None:
    threshold = variable("kill_threshold")
    assert 1 <= threshold["default"] <= 10
    assert one("google_workflows_workflow")["user_env_vars"] == {
        "KILL_THRESHOLD": "${tostring(var.kill_threshold)}"
    }
    assert declared().kill_switch_roles == (
        "roles/billing.projectManager",
        "roles/eventarc.eventReceiver",
        "roles/workflows.invoker",
    )
    trigger = one("google_eventarc_trigger")
    assert "google_pubsub_topic.budget" in trigger["transport"][0]["pubsub"][0]["topic"]
    assert "google_workflows_workflow.kill_switch" in trigger["destination"][0]["workflow"]


def test_the_workflow_unlinks_billing_only_above_the_threshold_and_else_ends_in_one_step() -> None:
    main = yaml.safe_load((GCP / "kill_switch.workflow.yaml").read_text())["main"]
    assert main["params"] == ["event"]
    steps = main["steps"]
    by_name = {name: body for step in steps for name, body in step.items()}
    assert next(iter(steps[0])) == "decide"
    assert by_name["decide"]["next"] == "end"
    ((condition, then),) = [(c["condition"], c["next"]) for c in by_name["decide"]["switch"]]
    cost, threshold = condition.removeprefix("${").removesuffix("}").split(" > ")
    assert cost == "double(json.decode(base64.decode(event.data.message.data)).costAmount)"
    assert threshold == 'double(sys.get_env("KILL_THRESHOLD"))'
    assert then == "unlink"
    unlink = by_name["unlink"]
    assert unlink["call"] == "http.put"
    assert unlink["args"]["url"] == (
        '${"https://cloudbilling.googleapis.com/v1/projects/"'
        ' + sys.get_env("GOOGLE_CLOUD_PROJECT_ID") + "/billingInfo"}'
    )
    assert unlink["args"]["auth"] == {"type": "OAuth2"}
    assert unlink["args"]["body"] == {"billingAccountName": ""}


def providers() -> dict[str, dict[str, Any]]:
    """Provider bodies by name, an aliased one as `<name>.<alias>`."""
    found = {}
    for entry in CONFIG["provider"]:
        ((name, body),) = entry.items()
        alias = unquote(body.get("alias"))
        found[f"{unquote(name)}.{alias}" if alias else unquote(name)] = body
    return found


def test_billing_account_calls_are_billed_to_the_lab_project() -> None:
    billing = providers()["google.billing"]
    assert billing["billing_project"] == "${var.project}"
    assert billing["user_project_override"] is True
    assert unquote(one("google_billing_budget")["provider"]) == "${google.billing}"


def test_project_resources_carry_no_quota_override() -> None:
    # Eventarc forwards the override to Pub/Sub as its service agent, which is refused.
    for name in ("google", "google-beta"):
        assert "user_project_override" not in providers()[name]


def test_the_budget_refuses_an_account_whose_unit_is_far_from_a_dollar() -> None:
    (lifecycle,) = one("google_billing_budget")["lifecycle"]
    (check,) = lifecycle["precondition"]
    assert "local.dollar_like_currencies" in check["condition"]
    currencies = {unquote(c) for c in local("dollar_like_currencies")}
    assert currencies == {"USD", "EUR", "GBP", "CHF"}


@pytest.mark.parametrize("name", ["project", "billing_account", "agent_account_id"])
def test_identifiers_come_from_variables_with_no_default(name: str) -> None:
    assert "default" not in variable(name)


def test_the_live_check_reads_its_expected_values_from_these_definitions() -> None:
    expected = declared()
    assert expected.query_cap_mib == int(unquote(one(QUOTA)["override_value"]))
    assert expected.query_cap_metric == "bigquery.googleapis.com/quota/query/usage"
    assert expected.query_cap_limit == "/d/project"
    assert expected.region in FREE_REGIONS
    assert expected.kill_threshold_bounds == (1, 10)
    assert expected.budget_thresholds == tuple(
        (t, "CURRENT_SPEND") for t in (0.01, 0.03, 0.05, 1.0)
    )
    assert expected.budget_period == "MONTH"
    assert expected.kill_switch_roles == (
        "roles/billing.projectManager",
        "roles/eventarc.eventReceiver",
        "roles/workflows.invoker",
    )
    unresolved = [k for k, v in vars(expected).items() if k != "workflow_source" and "${" in str(v)]
    assert unresolved == []


def persona_ids() -> list[str]:
    personas = yaml.safe_load((REPO / "access/personas.yaml").read_text())["personas"]
    return [p["id"] for p in personas]


def test_every_persona_id_is_a_valid_service_account_id() -> None:
    assert [i for i in persona_ids() if not ACCOUNT_ID.fullmatch(i)] == []


PERSONAS_FROM_FILE = re.compile(
    r"\$\{\{for (\w+) in "
    r'yamldecode\(file\("\$\{path\.module\}/\.\./\.\./access/personas\.yaml"\)\)\.personas'
    r" : \1\.id => \1\.name\}\}"
)


def test_one_service_account_per_persona_the_publisher_and_no_more() -> None:
    accounts = {
        name: body
        for (rtype, name), body in blocks("resource").items()
        if rtype == "google_service_account"
    }
    assert set(accounts) == {"kill_switch", "persona", "publisher"}
    persona = accounts["persona"]
    assert persona["for_each"] == "${local.personas}"
    assert persona["account_id"] == "${each.key}"
    assert PERSONAS_FROM_FILE.fullmatch(local("personas"))
    kill_switch = unquote(accounts["kill_switch"]["account_id"])
    assert declared().kill_switch_account == kill_switch
    assert kill_switch not in persona_ids()
    publisher = unquote(accounts["publisher"]["account_id"])
    assert publisher == PUBLISHER
    assert publisher not in persona_ids()
    assert attributes(accounts["publisher"]) == {"account_id", "display_name"}


def test_the_agent_account_is_referenced_by_a_variable_never_managed_here() -> None:
    agent = blocks("data")[("google_service_account", "agent")]
    assert agent["account_id"] == "${var.agent_account_id}"


def attributes(body: dict[str, Any]) -> set[str]:
    return set(body) - {"__is_block__"}


def test_only_the_agent_mints_tokens_and_only_for_persona_accounts_and_the_publisher() -> None:
    grants = {
        n: b for (t, n), b in blocks("resource").items() if t == "google_service_account_iam_member"
    }
    assert set(grants) == {
        "agent_mints_persona_tokens",
        "agent_mints_publisher_token",
        "agent_reads_kill_switch_account",
    }
    reads = grants["agent_reads_kill_switch_account"]
    assert reads["service_account_id"] == "${google_service_account.kill_switch.name}"
    assert unquote(reads["role"]) == "${google_project_iam_custom_role.account_reader.name}"
    assert unquote(reads["member"]) == AGENT_MEMBER
    reader = blocks("resource")[("google_project_iam_custom_role", "account_reader")]
    assert [unquote(p) for p in reader["permissions"]] == ["iam.serviceAccounts.get"]
    publisher = grants["agent_mints_publisher_token"]
    assert attributes(publisher) == {"service_account_id", "role", "member"}
    assert publisher["service_account_id"] == "${google_service_account.publisher.name}"
    assert unquote(publisher["role"]) == MINTER
    assert unquote(publisher["member"]) == AGENT_MEMBER
    grant = grants["agent_mints_persona_tokens"]
    assert attributes(grant) == {"for_each", "service_account_id", "role", "member"}
    assert grant["for_each"] == "${google_service_account.persona}"
    assert grant["service_account_id"] == "${each.value.name}"
    assert unquote(grant["role"]) == MINTER
    assert unquote(grant["member"]) == AGENT_MEMBER
    minter = blocks("resource")[("google_project_iam_custom_role", "token_minter")]
    assert [unquote(p) for p in minter["permissions"]] == ["iam.serviceAccounts.getAccessToken"]


def test_project_level_roles_reach_the_kill_switch_and_the_agent_only_to_read_operations() -> None:
    members = {
        (unquote(body["role"]), unquote(body["member"]))
        for (rtype, name), body in blocks("resource").items()
        if rtype == "google_project_iam_member"
        and name
        not in {"persona_runs_queries", "publisher_runs_queries", "persona_asks_native_agent"}
    }
    kill_switch = "serviceAccount:${google_service_account.kill_switch.email}"
    reader = "${google_project_iam_custom_role.catalog_operation_reader.name}"
    assert {m for _, m in members} == {kill_switch, AGENT_MEMBER}
    assert {r for r, m in members if m == AGENT_MEMBER} == {reader}


USER = "roles/storage.objectUser"
BUCKETS = {
    "landing": {"agent_lands_objects": USER},
    "eval_runs": {"agent_keeps_eval_runs": USER},
    # Create and read only: a head can be neither overwritten nor removed.
    "audit_heads": {
        "agent_anchors_heads": "roles/storage.objectCreator",
        "agent_reads_heads": "roles/storage.objectViewer",
    },
}


def test_the_buckets_are_the_landing_eval_runs_and_audit_heads_ones() -> None:
    names = {n for (t, n) in blocks("resource") if t == "google_storage_bucket"}
    assert names == set(BUCKETS)


@pytest.mark.parametrize("name", sorted(BUCKETS))
def test_each_bucket_is_free_tier_standard_private_and_named_from_the_project(name: str) -> None:
    bucket = blocks("resource")[("google_storage_bucket", name)]
    assert not {"count", "for_each"} & set(bucket)
    # Exactly these bucket settings; any other would move it off the free allowance or out of reach.
    retained = {"retention_policy"} if name == "audit_heads" else set()
    assert attributes(bucket) == {
        "name",
        "location",
        "storage_class",
        "uniform_bucket_level_access",
        "public_access_prevention",
        "soft_delete_policy",
        *retained,
    }
    (soft_delete,) = bucket["soft_delete_policy"]
    assert attributes(soft_delete) == {"retention_duration_seconds"}
    assert bucket["location"] == "${var.region}"
    assert unquote(bucket["storage_class"]) == "STANDARD"
    assert bucket["uniform_bucket_level_access"] is True
    assert unquote(bucket["public_access_prevention"]) == "enforced"
    assert unquote(bucket["name"]) == "${var.project}-" + name.replace("_", "-")
    # Soft-deleted bytes bill as storage, so none may be kept.
    assert soft_delete["retention_duration_seconds"] == 0


def test_the_heads_retention_policy_is_unlocked() -> None:
    (policy,) = blocks("resource")[("google_storage_bucket", "audit_heads")]["retention_policy"]
    assert attributes(policy) == {"retention_period", "is_locked"}
    # A locked policy can never be shortened or removed, the bucket never deleted before it ends.
    assert policy["is_locked"] is False


def test_the_only_grants_on_each_bucket_are_the_agents_object_rights() -> None:
    grants = {
        n: b for (t, n), b in blocks("resource").items() if t == "google_storage_bucket_iam_member"
    }
    assert set(grants) == {grant for roles in BUCKETS.values() for grant in roles}
    for bucket, roles in BUCKETS.items():
        for grant, role in roles.items():
            access = grants[grant]
            assert attributes(access) == {"bucket", "role", "member"}
            assert access["bucket"] == f"${{google_storage_bucket.{bucket}.name}}"
            assert unquote(access["role"]) == role
            assert unquote(access["member"]) == AGENT_MEMBER


def test_the_heads_grants_hold_no_right_to_overwrite_or_delete() -> None:
    recorded = json.loads((REPO / "tests/platform/predefined_roles.json").read_text())["roles"]
    for role in BUCKETS["audit_heads"].values():
        assert recorded[role], role
        # Replacing an object takes storage.objects.delete as well as create.
        assert not {"storage.objects.delete", "storage.objects.update"} & set(recorded[role])


def test_the_agent_edits_the_context_set_alone_and_holds_no_iam_write_or_group_delete() -> None:
    (grant,) = [b for (t, _), b in blocks("resource").items() if t.startswith("google_dataplex_")]
    reader = blocks("resource")[("google_project_iam_custom_role", "catalog_operation_reader")]
    assert [unquote(p) for p in reader["permissions"]] == ["dataplex.operations.get"]
    assert unquote(grant["entry_group_id"]) == catalog.CONTEXT_SET
    assert grant["location"] == "${var.region}"
    assert unquote(grant["member"]) == AGENT_MEMBER
    role = unquote(grant["role"])
    recorded = json.loads((REPO / "tests/platform/predefined_roles.json").read_text())["roles"]
    assert recorded[role], role
    assert not {p for p in recorded[role] if p.endswith("setIamPolicy")}
    assert "dataplex.entryGroups.delete" not in recorded[role]


def test_a_deployed_workflow_matches_on_its_steps_not_its_comments_or_layout() -> None:
    source = declared().workflow_source
    restyled = "# another comment\n" + source.replace("\n", "  # note\n\n")
    assert same_workflow(restyled, source)
    assert not same_workflow(source.replace(") > double", ") >= double"), source)
    assert not same_workflow(source.replace("billingAccountName", "displayName"), source)
    assert not same_workflow("main: [", source)
    assert not same_workflow(None, source)
    assert not same_workflow("", "")
    assert not same_workflow('a: ""\na: "x"\n', 'a: "x"\n')
    assert not same_workflow("a: 1\n", "a: true\n")
