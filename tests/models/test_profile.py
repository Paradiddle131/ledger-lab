"""The dbt profile's fences: it picks BigQuery only in the lab's own environment, refuses another
lab's session and regions outside the free tier, and caps every job's billed bytes at the cap the
contract test, the parity check, the cost check and the loader also use.

Each test renders `models/profiles.yml` against a given environment; none reaches BigQuery.
"""

import importlib
import re

import cost_check
import jinja2
import pytest
import yaml

from ingest import load
from ingest.load import free_regions
from models.contracts import warehouse
from tests.models import bigquery_parity
from tests.models.dbt_build import PROJECT


def target_for(env: dict[str, str]) -> str:
    """Render the profile's target line the way dbt does, against the given environment."""
    profile = yaml.safe_load((PROJECT / "profiles.yml").read_text())["ledger_lab"]
    template = jinja2.Environment(autoescape=False).from_string(profile["target"])  # noqa: S701
    return template.render(env_var=lambda name, default="": env.get(name, default))


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, "local"),
        ({"GCP_PROJECT": "another-lab"}, "local"),
        ({"LEDGER_LAB_GCP_PROJECT": ""}, "local"),
        ({"LEDGER_LAB_GCP_PROJECT": " "}, "local"),
        ({"LEDGER_LAB_GCP_PROJECT": "the-lab"}, "bigquery"),
        ({"LEDGER_LAB_GCP_PROJECT": "the-lab", "GCP_PROJECT": "another-lab"}, "local"),
        ({"LEDGER_LAB_GCP_PROJECT": "the-lab", "GCP_PROJECT": ""}, "bigquery"),
        ({"LEDGER_LAB_GCP_PROJECT": "the-lab", "GCP_PROJECT": " "}, "local"),
    ],
)
def test_the_profile_picks_bigquery_only_in_the_labs_own_environment(
    env: dict[str, str], expected: str
) -> None:
    assert target_for(env) == expected


# Not one of dbt-bigquery's methods (oauth, oauth-secrets, service-account, service-account-json,
# external-oauth-wif): `dbt parse --target bigquery` in another lab's session ends with
# "Credentials in profile ... invalid: 'refused-in-another-labs-session' is not one of [...]".
REFUSED = "refused-in-another-labs-session"
# The access token gcloud sends, which the profile sends too while the environment holds one.
FROM_GCLOUD = "oauth-secrets"


def render(field: str, env: dict[str, str]) -> str:
    """Render one of the bigquery output's fields the way dbt does, against the given
    environment."""
    output = yaml.safe_load((PROJECT / "profiles.yml").read_text())["ledger_lab"]["outputs"]
    template = jinja2.Environment(autoescape=False).from_string(output["bigquery"][field])  # noqa: S701
    return template.render(env_var=lambda name, default="": env.get(name, default))


# A free-tier region the lab's own environment may name.
IN_REGION = {"LEDGER_LAB_BQ_LOCATION": "us-central1"}


@pytest.mark.parametrize(
    ("env", "method"),
    [
        ({"LEDGER_LAB_GCP_PROJECT": "the-lab"} | IN_REGION, "oauth"),
        (
            {"LEDGER_LAB_GCP_PROJECT": "the-lab", "CLOUDSDK_AUTH_ACCESS_TOKEN": "stand-in"}
            | IN_REGION,
            FROM_GCLOUD,
        ),
        ({"LEDGER_LAB_GCP_PROJECT": "the-lab", "GCP_PROJECT": "another-lab"}, REFUSED),
        ({"LEDGER_LAB_GCP_PROJECT": "the-lab", "GCP_PROJECT": " "}, REFUSED),
        (
            {
                "LEDGER_LAB_GCP_PROJECT": "the-lab",
                "GCP_PROJECT": "another-lab",
                "CLOUDSDK_AUTH_ACCESS_TOKEN": "stand-in",
            },
            REFUSED,
        ),
    ],
)
def test_the_bigquery_output_renders_the_refused_method_in_another_labs_session(
    env: dict[str, str], method: str
) -> None:
    """The method the profile renders for each environment; that dbt refuses `REFUSED` is the next
    test, where the `bigquery` group is installed."""
    assert render("method", env) == method


def test_dbt_bigquerys_method_list_holds_the_labs_methods_and_neither_refusal() -> None:
    """dbt-bigquery's own list of connection methods holds `oauth` and `FROM_GCLOUD`, which the
    lab's own environment renders, and not `REFUSED` or `OUT_OF_REGION`. Skipped, and reported as
    skipped, where the `bigquery` group is not installed; fails if the module that holds the list
    has moved."""
    pytest.importorskip("dbt.adapters.bigquery")
    credentials = importlib.import_module("dbt.adapters.bigquery.credentials")
    accepted = {m.value for m in credentials.BigQueryConnectionMethod}
    assert {"oauth", FROM_GCLOUD} <= accepted, accepted
    assert REFUSED not in accepted, accepted
    assert OUT_OF_REGION not in accepted, accepted


# Not one of dbt-bigquery's methods either: the method while the location is not a free-tier region.
OUT_OF_REGION = "refused-outside-the-free-tier-regions"


@pytest.mark.parametrize(
    "where",
    [
        None,
        "",
        " ",
        "US",
        "us",
        "EU",
        "US-CENTRAL1",
        "Us-Central1",
        "us-east4",
        "europe-west2",
        "us-central1,us-east1",
        "us central1",
    ],
)
@pytest.mark.parametrize("token", [{}, {"CLOUDSDK_AUTH_ACCESS_TOKEN": "stand-in"}])
def test_the_bigquery_method_is_a_refused_one_outside_the_free_tier_regions(
    where: str | None, token: dict[str, str]
) -> None:
    """Unset, empty, a multi-region, another case or a region outside the list: the method is one
    dbt refuses when it reads the profile, while the default target is still `bigquery`."""
    env = {"LEDGER_LAB_GCP_PROJECT": "the-lab"} | token
    if where is not None:
        env["LEDGER_LAB_BQ_LOCATION"] = where
    assert target_for(env) == "bigquery"
    assert render("method", env) == OUT_OF_REGION


@pytest.mark.parametrize("where", ["us-central1", " us-central1 ", "\tus-east1\n", "us-west1"])
def test_the_bigquery_method_is_kept_for_a_free_tier_region_trimmed(where: str) -> None:
    env = {"LEDGER_LAB_GCP_PROJECT": "the-lab", "LEDGER_LAB_BQ_LOCATION": where}
    assert render("method", env) == "oauth"
    assert render("location", env) == where.strip()


def test_the_bigquery_location_defaults_to_nothing() -> None:
    assert render("location", {"LEDGER_LAB_GCP_PROJECT": "the-lab"}) == ""


@pytest.mark.parametrize("where", [None, "US", "us-central1"])
def test_another_labs_refused_method_comes_first_at_each_location(where: str | None) -> None:
    env = {"LEDGER_LAB_GCP_PROJECT": "the-lab", "GCP_PROJECT": "another-lab"}
    if where is not None:
        env["LEDGER_LAB_BQ_LOCATION"] = where
    assert render("method", env) == REFUSED


def test_the_profiles_regions_are_the_ones_the_region_validation_allows() -> None:
    """The profile lists the regions itself; the list must equal `platform/gcp/variables.tf`'s,
    as `ingest.load.free_regions` reads it, and each listed region must be taken."""
    output = yaml.safe_load((PROJECT / "profiles.yml").read_text())["ledger_lab"]["outputs"]
    listed = re.findall(r"not in \[([^\]]*)\]", output["bigquery"]["method"])
    assert len(listed) == 1, output["bigquery"]["method"]
    regions = tuple(re.findall(r"'([^']*)'", listed[0]))
    assert regions == free_regions()
    for region in regions:
        env = {"LEDGER_LAB_GCP_PROJECT": "the-lab", "LEDGER_LAB_BQ_LOCATION": region}
        assert render("method", env) == "oauth"


@pytest.mark.parametrize("env", [{}, {"LEDGER_LAB_BQ_DATASET": "scratch"}])
def test_the_bigquery_target_builds_in_the_declared_intermediate_dataset(
    env: dict[str, str],
) -> None:
    """The profile's one dataset, whatever the environment holds: the one the warehouse contract
    run reads, and the first of those the parity check reads."""
    assert render("dataset", env) == "intermediate"
    assert bigquery_parity.DATASET == warehouse.DATASET == "intermediate"
    assert bigquery_parity.DATASETS[0] == "intermediate"


def test_the_bigquery_target_sends_the_environments_access_token() -> None:
    assert render("token", {"CLOUDSDK_AUTH_ACCESS_TOKEN": "stand-in"}) == "stand-in"


def test_the_bigquery_target_caps_every_job() -> None:
    outputs = yaml.safe_load((PROJECT / "profiles.yml").read_text())["ledger_lab"]["outputs"]
    cap = outputs["bigquery"]["maximum_bytes_billed"]
    assert isinstance(cap, int) and not isinstance(cap, bool)
    assert 0 < cap <= 1_000_000_000
    assert "LEDGER_LAB_GCP_PROJECT" in outputs["bigquery"]["project"]


def profile_cap() -> int:
    outputs = yaml.safe_load((PROJECT / "profiles.yml").read_text())["ledger_lab"]["outputs"]
    return outputs["bigquery"]["maximum_bytes_billed"]


def test_the_scripts_cap_equals_the_profiles_cap() -> None:
    """The cap the contract test and the parity check give their BigQuery jobs (`CAP`) equals the
    profile's `maximum_bytes_billed`."""
    assert profile_cap() == warehouse.CAP
    assert profile_cap() == bigquery_parity.CAP


def test_the_cost_check_and_the_loads_caps_equal_the_profiles_cap() -> None:
    assert profile_cap() == cost_check.MAX_BYTES_BILLED
    assert profile_cap() == load.MAX_BYTES_BILLED
