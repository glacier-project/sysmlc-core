from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto

import syside


class StateKind(Enum):
    """Structural classification of a SysML state node."""

    COMPOSITE = auto()
    PARALLEL = auto()
    LEAF = auto()
    FINAL = auto()


class AttributeDirection(Enum):
    """SysML feature direction of a declared attribute.

    ``NONE`` means no direction keyword was written; ``IN``/``OUT``/
    ``INOUT`` mirror the SysML ``in``/``out``/``inout`` keywords.
    """

    NONE = auto()
    IN = auto()
    OUT = auto()
    INOUT = auto()


@dataclass(frozen=True)
class SignalTrigger:
    """A signal accepter: ``accept E [via port]``.

    ``signal_name`` is the accepted payload type's simple name;
    ``payload_name`` is the declared payload parameter name (``accept
    reading : Tick`` -> ``"reading"``); ``payload_feature`` is the
    transition-scoped reference feature that guard/effect expressions resolve
    to for that payload; ``via_port`` is the receiver port's simple name.
    ``accepted_type`` is the resolved nominal type used to identify the signal,
    independent of the local payload parameter name. ``accepted_types`` holds
    all effective constraints for conjunctive typed dispatch; ``value_bound``
    identifies accepts whose additional value restriction is unsupported there.
    ``declared_types`` retains explicitly written type references separately
    from effective constraints and their implied universal ancestors.
    """

    signal_name: str
    payload_name: str | None = None
    payload_feature: syside.Feature | None = None
    via_port: str | None = None
    accepted_type: syside.Type | None = None
    accepted_types: tuple[syside.Type, ...] = ()
    value_bound: bool = False
    declared_types: tuple[syside.Type, ...] = ()


@dataclass(frozen=True)
class AfterTrigger:
    """A relative time trigger: ``accept after <duration>``.

    ``duration`` is the duration in SI seconds (float) or a syside
    attribute-reference expression node to be rendered by the backend.
    """

    duration: syside.Expression | float


@dataclass(frozen=True)
class AtTrigger:
    """An absolute time trigger: ``accept at <instant>``.

    ``instant`` is the instant in SI seconds (float) or a syside
    attribute-reference expression node to be rendered by the backend.
    """

    instant: syside.Expression | float


@dataclass(frozen=True)
class WhenTrigger:
    """A change trigger: ``accept when <condition>``.

    ``condition`` is the monitored boolean expression node to be rendered
    by the backend.
    """

    condition: syside.Expression


type Trigger = SignalTrigger | AfterTrigger | AtTrigger | WhenTrigger


@dataclass(frozen=True)
class CompositeValue:
    """A structured attribute value: ordered ``(name, value)`` fields.

    ``type_name`` is the structured attribute definition's simple name and
    ``definition`` is that definition node, so the backend can render a
    named dataclass (instead of an anonymous ``SimpleNamespace``).
    """

    fields: tuple[tuple[str, AttributeValue], ...]
    type_name: str
    definition: syside.AttributeDefinition


# A neutral attribute value: a scalar expression node, an SI number, a
# structured value, or None (left unseeded).
type AttributeValue = (
    syside.Expression | int | float | str | CompositeValue | None
)


@dataclass(frozen=True)
class CompletionTarget:
    """A ``then done`` target: the scope whose completion is reached.

    ``scope`` is the owning scope's state path, or ``""`` for the root state
    definition.
    """

    scope: str


@dataclass(frozen=True)
class AttributeBinding:
    """One attribute seeded into a scope, with its neutral value and direction.

    ``direction`` reflects the SysML ``in``/``out``/``inout`` keyword;
    ``AttributeDirection.NONE`` means the attribute is undirected.
    ``feature`` is the attribute's or item's Syside usage, so a backend can recover
    its declared type (e.g. a fixed-width numeric type) from the binding.
    ``source_feature`` preserves declaration identity and its original value
    expression when ``value`` has been evaluated or materialized.
    """

    scope: str
    name: str
    value: AttributeValue
    direction: AttributeDirection = AttributeDirection.NONE
    type_name: str | None = None
    type_definition: syside.Definition | None = None
    feature: syside.AttributeUsage | syside.ItemUsage | None = None
    source_feature: syside.Feature | None = None
    initialize_on_activation: bool = False


@dataclass(frozen=True)
class ConstraintFact:
    """One asserted constraint, with its neutral boolean expression.

    ``scope`` is the owning scope's state path (``""`` = the root state
    def); ``name`` is the declared constraint name, or ``None`` when
    anonymous. Only ASSERTED constraints become facts: a plain
    ``constraint`` is not required to hold. ``is_negated`` is ``True``
    for ``assert not constraint``: the expression is asserted to be
    false rather than true.
    """

    scope: str
    name: str | None
    expression: syside.Expression
    is_negated: bool


@dataclass(frozen=True)
class StateFact:
    """A state, with its SysML slots delivered separately (never pre-fused).

    Attributes:
        name: Canonical state identity relative to the state definition.
        source_name: Semantic simple name supplied by Syside, without textual
            quoting or qualified-name escaping. None for manually supplied
            facts that omit source-name metadata.
    """

    name: str
    kind: StateKind
    parent: str | None
    initial_substate: str | None
    entry_action: syside.ActionUsage | None
    do_action: syside.ActionUsage | None
    exit_action: syside.ActionUsage | None
    source_name: str | None = None

    def executable_actions(self) -> tuple[syside.ActionUsage | None, ...]:
        """Return this state's executable action slots, in slot order.

        Backends that scan every action a state may run (for example to
        collect constructed send payloads) iterate this accessor instead
        of naming the slot fields, so a future slot is added here once.
        """
        return (self.entry_action, self.do_action, self.exit_action)


@dataclass(frozen=True)
class TransitionFact:
    """A transition between two states (or to a scope's completion).

    ``declaration_order`` is its semantic owned-member preorder ordinal within
    the state definition, independent of fact emission order. Manually supplied
    facts may leave it None to retain their supplied order.
    """

    source: str
    target: str | CompletionTarget
    trigger: Trigger | None
    guard: syside.Expression | None
    effect: syside.ActionUsage | None
    declaration_order: int | None = None
