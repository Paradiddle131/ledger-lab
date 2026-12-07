"""The dbt profile's fences: it picks BigQuery only in the lab's own environment, refuses another
lab's session and regions outside the free tier, and caps every job's billed bytes at the cap the
cost check and the loader also use.

Each test renders `models/profiles.yml` against a given environment; none reaches BigQuery.
"""

import cost_check
import jinja2
import pytest
import yaml

from ingest import load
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
        ({"LEDGER_LAB_GCP_PROJECT": "the-lab"}, "bigquery"),
        ({"LEDGER_LAB_GCP_PROJECT": "the-lab", "GCP_PROJECT": "another-lab"}, "local"),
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
# Not one of dbt-bigquery's methods either: the method while the location is not a free-tier region.
OUT_OF_REGION = "refused-outside-the-free-tier-regions"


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
    ],
)
def test_the_bigquery_output_renders_the_refused_method_in_another_labs_session(
    env: dict[str, str], method: str
) -> None:
    """The method the profile renders for each environment; that dbt refuses `REFUSED` is the next
    test, where the `bigquery` group is installed."""
    assert render("method", env) == method


@pytest.mark.parametrize("where", [None, "us-east4"])
@pytest.mark.parametrize("token", [{}, {"CLOUDSDK_AUTH_ACCESS_TOKEN": "stand-in"}])
def test_the_bigquery_method_is_a_refused_one_outside_the_free_tier_regions(
    where: str | None, token: dict[str, str]
) -> None:
    """Unset or a region outside the free tier: the method is one dbt refuses when it reads the
    profile, while the default target is still `bigquery`."""
    env = {"LEDGER_LAB_GCP_PROJECT": "the-lab"} | token
    if where is not None:
        env["LEDGER_LAB_BQ_LOCATION"] = where
    assert target_for(env) == "bigquery"
    assert render("method", env) == OUT_OF_REGION


def test_the_bigquery_method_is_kept_for_a_free_tier_region_trimmed() -> None:
    env = {"LEDGER_LAB_GCP_PROJECT": "the-lab", "LEDGER_LAB_BQ_LOCATION": " us-central1 "}
    assert render("method", env) == "oauth"
    assert render("location", env) == "us-central1"


def test_the_bigquery_target_caps_every_job() -> None:
    outputs = yaml.safe_load((PROJECT / "profiles.yml").read_text())["ledger_lab"]["outputs"]
    cap = outputs["bigquery"]["maximum_bytes_billed"]
    assert isinstance(cap, int) and not isinstance(cap, bool)
    assert 0 < cap <= 1_000_000_000
    assert "LEDGER_LAB_GCP_PROJECT" in outputs["bigquery"]["project"]


def profile_cap() -> int:
    outputs = yaml.safe_load((PROJECT / "profiles.yml").read_text())["ledger_lab"]["outputs"]
    return outputs["bigquery"]["maximum_bytes_billed"]


def test_the_cost_check_and_the_loads_caps_equal_the_profiles_cap() -> None:
    assert profile_cap() == cost_check.MAX_BYTES_BILLED
    assert profile_cap() == load.MAX_BYTES_BILLED
