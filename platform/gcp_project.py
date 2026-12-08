"""The one place that names the lab's GCP project, read only from `LEDGER_LAB_GCP_PROJECT`.

A session carrying another lab's `GCP_PROJECT` has no lab project: its credential may be that lab's.
"""

import os
from collections.abc import Mapping

VARIABLE = "LEDGER_LAB_GCP_PROJECT"
FOREIGN = "GCP_PROJECT"


class NoLabProjectError(RuntimeError):
    """The lab has no GCP project of its own in this environment."""


def foreign_session(env: Mapping[str, str] | None = None) -> bool:
    """Whether `GCP_PROJECT` is set to any non-empty value, as the autopilot profile checks it."""
    return bool((os.environ if env is None else env).get(FOREIGN, ""))


def lab_project_or_none(env: Mapping[str, str] | None = None) -> str | None:
    """The lab's project id, or None when unset or in another lab's session."""
    env = os.environ if env is None else env
    if foreign_session(env):
        return None
    return env.get(VARIABLE, "").strip() or None


def lab_project(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    if foreign_session(env):
        raise NoLabProjectError(
            f"{FOREIGN} is set: this session's GCP credential may belong to another lab, so no GCP "
            f"call is made, {VARIABLE} or not"
        )
    project = lab_project_or_none(env)
    if project is None:
        raise NoLabProjectError(f"{VARIABLE} is unset: the lab has no GCP project yet")
    return project


def main(env: Mapping[str, str] | None = None) -> int:
    print("own" if lab_project_or_none(env) is not None else "elsewhere")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
