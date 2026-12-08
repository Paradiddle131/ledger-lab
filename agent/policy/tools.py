"""The tool policy: whether an identity may call one of the agent's tools on a resource.

`authorize` evaluates `tools.cedar` against `tools.cedarschema`, and denies by default: a decision
is allowed only when the engine allows it, reports no error and names a policy. Entities carry no
attributes or parents, so no policy reads them.
"""

import functools
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import cedarpy

POLICIES = Path(__file__).with_name("tools.cedar")
SCHEMA = Path(__file__).with_name("tools.cedarschema")


@dataclass(frozen=True)
class Entity:
    """A Cedar entity by its type and id: `Entity("Persona", "auditor")`."""

    type: str
    id: str


@dataclass(frozen=True)
class Decision:
    """Allowed or not, with the deciding policies and the reasons for a denial."""

    allowed: bool
    policies: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return self.allowed


class PolicyInvalid(ValueError):
    """Policies that do not validate against the schema."""


class RequestMalformed(TypeError):
    """A request argument of the wrong Python type."""


class AnswerMalformed(TypeError):
    """An engine answer whose diagnostics are not of the shape `cedarpy` documents."""


def _deny(*reasons: str, policies: tuple[str, ...] = ()) -> Decision:
    return Decision(allowed=False, policies=policies, reasons=reasons)


def _entity(value: object, role: str) -> dict[str, str]:
    if not (
        isinstance(value, Entity) and isinstance(value.type, str) and isinstance(value.id, str)
    ):
        raise RequestMalformed(f"the {role} must be an Entity of two strings, not {value!r}")
    return {"type": value.type, "id": value.id}


def _strings(value: object, what: str) -> tuple[str, ...]:
    """The engine's list of strings as a tuple; any other shape raises `AnswerMalformed`."""
    if not (isinstance(value, list) and all(isinstance(item, str) for item in value)):
        raise AnswerMalformed(f"the engine's {what} are not a list of strings: {value!r}")
    return tuple(value)


class ToolPolicy:
    """A loaded policy set and its schema; raises on policies that do not load or validate."""

    def __init__(self, policies: str, schema: str) -> None:
        validation = cedarpy.validate_policies(policies, schema)
        if not validation.validation_passed:
            errors = "; ".join(str(error) for error in validation.errors) or "no error given"
            raise PolicyInvalid(f"the policies do not validate against the schema: {errors}")
        self._policies = cedarpy.PolicySet.from_str(policies)
        self._schema = cedarpy.Schema.from_str(schema)

    @classmethod
    def from_files(cls, policies: Path | None = None, schema: Path | None = None) -> "ToolPolicy":
        policies_text = (policies or POLICIES).read_text(encoding="utf-8")
        schema_text = (schema or SCHEMA).read_text(encoding="utf-8")
        return cls(policies_text, schema_text)

    def authorize(
        self, principal: Entity, action: str, resource: Entity, context: Mapping[str, object]
    ) -> Decision:
        """Whether `principal` may call the tool `action` on `resource`; any failure is a denial."""
        try:
            return self._decide(principal, action, resource, context)
        except RequestMalformed as error:
            return _deny(f"the request is malformed: {error}")
        except Exception as error:
            return _deny(f"the engine raised {type(error).__name__}: {error}")

    def _decide(
        self, principal: object, action: object, resource: object, context: object
    ) -> Decision:
        if not isinstance(action, str):
            raise RequestMalformed(f"the action must be a string, not {action!r}")
        if not isinstance(context, Mapping):
            raise RequestMalformed(f"the context must be a mapping, not {context!r}")
        request = {
            "principal": _entity(principal, "principal"),
            "action": {"type": "Action", "id": action},
            "resource": _entity(resource, "resource"),
            "context": dict(context),
        }
        result = cedarpy.is_authorized(request, self._policies, [], schema=self._schema)
        diagnostics = result.diagnostics
        errors = _strings(diagnostics.errors, "errors")
        reasons = _strings(diagnostics.reasons, "reasons")
        annotations = diagnostics.id_annotations_by_reason
        if not isinstance(annotations, dict):
            raise AnswerMalformed(f"the engine's annotations are not a dict: {annotations!r}")
        named = _strings([annotations.get(r, r) for r in reasons], "policy names")
        decision = result.decision
        if decision is not cedarpy.Decision.Allow:
            if errors:
                return _deny(*errors, policies=named)
            if decision is cedarpy.Decision.Deny and named:
                return _deny("a forbid matched", policies=named)
            return _deny(f"no policy permits {action} ({decision.value})", policies=named)
        if errors:
            return _deny("the engine allowed with errors", *errors, policies=named)
        if not named:
            return _deny("the engine allowed with no policy as its reason")
        return Decision(allowed=True, policies=named)


@functools.cache
def default_policy() -> ToolPolicy:
    """The `tools.cedar` policy, loaded once; a failed load is retried on the next call."""
    return ToolPolicy.from_files()


def authorize(
    principal: Entity, action: str, resource: Entity, context: Mapping[str, object]
) -> Decision:
    """Whether `principal` may call the tool `action` on `resource`; denied by default."""
    try:
        policy = default_policy()
    except Exception as error:
        return _deny(f"the tool policy did not load: {type(error).__name__}: {error}")
    return policy.authorize(principal, action, resource, context)
