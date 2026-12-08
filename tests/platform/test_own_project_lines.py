"""The agent rules hold the own-project guardrail and defer to `platform/gcp_project.py`.

The decider is the one statement of the own environment: the rules name it rather than restate
its condition, so a wrong restatement has nowhere to live.
"""

from pathlib import Path

from gcp_project import FOREIGN, VARIABLE

REPO = Path(__file__).resolve().parents[2]
AGENTS = REPO / "AGENTS.md"
AUTOPILOT = REPO / "docs" / "agents" / "autopilot.md"

GUARDRAIL_PHRASES = (
    f"configures to set `{VARIABLE}` and no `{FOREIGN}`",
    "is made only in this lab's own environment",
    "no GCP call is made",
)
DECIDER = "`uv run python platform/gcp_project.py`"


def test_the_guardrail_names_the_own_environment() -> None:
    (guardrail,) = [
        line
        for line in AGENTS.read_text().splitlines()
        if line.startswith("- **Own project only:**")
    ]
    missing = [phrase for phrase in GUARDRAIL_PHRASES if phrase not in guardrail]
    assert missing == [], f"the own-project guardrail lacks {missing}"


def test_the_profile_defers_to_the_decider_and_parks_on_needs_gcp() -> None:
    profile = AUTOPILOT.read_text()
    assert DECIDER in profile
    assert "`needs-gcp`" in profile
