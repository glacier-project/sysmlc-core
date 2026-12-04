"""Expand finite, sequential action performances into a single state behavior.

A step retains its source operation and the local values in scope before it.
Bound inputs retain their caller expression. Bound outputs share caller
storage during the call and retain their final value for later steps.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeGuard

import syside

from sysmlc.errors import UnsupportedConstructError
from sysmlc.semantics.multiplicity import require_single_occurrence
from sysmlc.semantics.statemachine.actions import ordered_actions
from sysmlc.sysml.queries import (
    effective_value_relationship,
    in_scope,
    is_attribute_feature,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

type Body = syside.ActionDefinition | syside.ActionUsage
type Path = tuple[syside.Feature, ...]


@dataclass(frozen=True)
class Local:
    """One scalar in a particular expansion of a call site."""

    name: str
    feature: syside.Feature
    effective: syside.Feature


@dataclass(frozen=True)
class BoundInput:
    """A bound expression and the caller names visible at its binding site."""

    value: syside.Expression
    scope: dict[Path, Local]


@dataclass(frozen=True)
class _OutputBinding:
    """Caller storage and the expression that reads it within this activation."""

    destination: Local | syside.Feature
    read: BoundInput


@dataclass(frozen=True)
class Write:
    """Assign a local or caller feature at one point in an action."""

    target: Local | syside.Feature
    value: Local | syside.Expression | syside.CalculationUsage


@dataclass(frozen=True)
class Step:
    """One executable operation and the activation it reads."""

    site: syside.ActionUsage
    operation: Write | syside.ActionUsage
    scope: dict[Path, Local]
    # Only values initialized by the time this statement runs can be read.
    values: dict[Local, Local | BoundInput]

    def require_storage(self, feature: syside.Feature) -> None:
        """A lexical reference cannot capture an unrelated instance by name."""
        owner = feature.owner
        if not isinstance(
            owner, (syside.StateUsage, syside.StateDefinition)
        ) or not in_scope(self.site, owner):
            raise UnsupportedConstructError(
                f"action refers to {feature.name!r} outside the caller's active state storage",
                node=feature,
            )


def _reference_path(expr: syside.Expression) -> Path:
    if isinstance(expr, syside.FeatureChainExpression):
        base = expr.operands.collect()[0]
        tail = expr.target_feature
        if (
            isinstance(base, syside.FeatureReferenceExpression)
            and tail is not None
        ):
            root = base.referent
            if root is not None:
                return (root, *(tail.chaining_features.collect() or [tail]))
    elif (
        isinstance(expr, syside.FeatureReferenceExpression)
        and expr.referent is not None
    ):
        return (expr.referent,)
    return ()


def resolve_local(
    step: Step | None, expr: syside.Expression
) -> Local | BoundInput | None:
    """Resolve scalar frame values and the outputs of prior calls."""
    path = _reference_path(expr)
    if not path:
        return None
    root = path[0]
    if step is not None and path in step.scope:
        local = step.values.get(step.scope[path])
        if local is None:
            raise UnsupportedConstructError(
                "action value is read before initialization", node=expr
            )
        return local
    if any(_is_body_usage(f) for f in path) or (
        step is not None
        and type(root.owner)
        in (
            syside.ActionUsage,
            syside.PerformActionUsage,
            syside.ActionDefinition,
        )
    ):
        raise UnsupportedConstructError(
            "action output or local is unavailable at this point in the enclosing behavior",
            node=expr,
        )
    if (
        step is not None
        and not isinstance(root, syside.EnumerationUsage)
        and is_attribute_feature(root)
    ):
        step.require_storage(root)
    return None


@dataclass
class _Expansion:
    site: syside.ActionUsage
    prefix: str
    steps: list[Step] = field(default_factory=list)
    values: dict[Local, Local | BoundInput] = field(default_factory=dict)
    output_bindings: dict[Local, _OutputBinding] = field(default_factory=dict)
    readonly: set[Local] = field(default_factory=set)
    next_local_index: int = 0

    def emit(
        self, op: Write | syside.ActionUsage, scope: dict[Path, Local]
    ) -> None:
        if isinstance(op, Write) and isinstance(op.target, Local):
            binding = self.output_bindings.get(op.target)
            if binding is not None:
                op = Write(binding.destination, op.value)
        if (
            isinstance(op, Write)
            and isinstance(op.target, Local)
            and op.target in self.readonly
        ):
            raise UnsupportedConstructError(
                "assignment to a bound or input action feature",
                node=op.target.feature,
            )
        self.steps.append(Step(self.site, op, scope.copy(), self.values.copy()))
        if isinstance(op, Write) and isinstance(op.target, Local):
            self.values[op.target] = op.target
        if self.output_bindings:
            target = None
            if isinstance(op, Write):
                target = op.target
            elif (
                isinstance(op, syside.AssignmentActionUsage)
                and op.target_argument is None
            ):
                target = op.referent
            for local, binding in self.output_bindings.items():
                if binding.destination == target:
                    self.values[local] = binding.read

    def call(
        self,
        site: syside.ActionUsage,
        caller: dict[Path, Local],
        active: tuple[Body, ...],
    ) -> None:
        """Bind one call, execute its linear body, then publish its outputs."""
        chain = _sources(site)
        body = chain[-1]
        if any(owner in active for owner in chain):
            raise UnsupportedConstructError(
                "recursive action performance needs a new activation", node=site
            )
        statements = _statements(body)
        active = (*active, *chain)
        scope = dict(caller)
        outputs = self.bind_parameters(chain, caller, scope)
        for stmt in statements:
            if _is_body_usage(stmt):
                self.call(stmt, scope, active)
            else:
                self.leaf(stmt, scope)
        self.publish_outputs(chain, outputs, scope, caller)

    def bind_parameters(
        self,
        chain: list[Body],
        caller: dict[Path, Local],
        scope: dict[Path, Local],
    ) -> list[Local]:
        """Bind parameters before emitting the action body's first statement."""
        slots = self.allocate(chain, scope)
        outputs: list[Local] = []
        # Caller inputs are available to local initializers regardless of declaration order.
        input_directions = (
            syside.FeatureDirectionKind.In,
            syside.FeatureDirectionKind.Inout,
        )
        for local in sorted(
            slots,
            key=lambda slot: slot.feature.direction not in input_directions,
        ):
            direction = local.feature.direction
            relationship = effective_value_relationship(local.effective)
            value = relationship.value if relationship is not None else None
            if direction in (
                syside.FeatureDirectionKind.Inout,
                syside.FeatureDirectionKind.Out,
            ):
                destination = _output_destination(local, relationship, caller)
                outputs.append(local)
                if destination is not None:
                    assert value is not None
                    if isinstance(destination, Local):
                        if destination in self.readonly:
                            raise UnsupportedConstructError(
                                "output requires a writable caller local",
                                node=local.effective,
                            )
                        if direction == syside.FeatureDirectionKind.Inout and (
                            destination not in self.values
                        ):
                            raise UnsupportedConstructError(
                                "inout requires an initialized writable caller local",
                                node=local.effective,
                            )
                        if destination in self.output_bindings:
                            destination = self.output_bindings[
                                destination
                            ].destination
                    else:
                        binding = effective_value_relationship(destination)
                        if binding is not None and not binding.is_initial:
                            raise UnsupportedConstructError(
                                "output binds to a fixed caller value",
                                node=destination,
                            )
                    source = BoundInput(value, caller.copy())
                    self.output_bindings[local] = _OutputBinding(
                        destination, source
                    )
                    if direction == syside.FeatureDirectionKind.Inout:
                        self.values[local] = source
                    continue
            if (
                direction == syside.FeatureDirectionKind.In
                and relationship is not None
                and not relationship.is_initial
                and value is not None
            ):
                self.require_completed_outputs(value, scope)
                self.values[local] = BoundInput(value, scope.copy())
            elif value is not None:
                self.emit(Write(local, value), scope)
            elif direction == syside.FeatureDirectionKind.In:
                raise UnsupportedConstructError(
                    "action input has no value at this call",
                    node=local.effective,
                )
            if direction == syside.FeatureDirectionKind.In:
                self.readonly.add(local)
        return outputs

    def publish_outputs(
        self,
        chain: list[Body],
        outputs: list[Local],
        scope: dict[Path, Local],
        caller: dict[Path, Local],
    ) -> None:
        """Expose the completed outputs to subsequent steps in the caller."""
        written = set()
        for local in outputs:
            binding = self.output_bindings.pop(local, None)
            if binding is not None:
                if binding.destination in written:
                    raise UnsupportedConstructError(
                        "multiple outputs cannot bind to the same caller feature",
                        node=local.effective,
                    )
                written.add(binding.destination)
                if local not in self.values:
                    raise UnsupportedConstructError(
                        "action output is uninitialized at completion",
                        node=local.effective,
                    )
                self.emit(Write(local, binding.read.value), binding.read.scope)
            aliases = [
                path[0]
                for path, slot in scope.items()
                if slot == local and len(path) == 1
            ]
            for owner in chain:
                if isinstance(owner, syside.ActionUsage):
                    for parameter in aliases:
                        caller[(owner, parameter)] = local

    def require_completed_outputs(
        self, expr: syside.Expression, scope: dict[Path, Local]
    ) -> None:
        """A binding can name an earlier output even when it is never read."""
        path = _reference_path(expr)
        if path and _is_body_usage(path[0]):
            if scope.get(path) not in self.values:
                raise UnsupportedConstructError(
                    "action output is unavailable at this input binding",
                    node=expr,
                )
        elif not path and isinstance(expr, syside.InvocationExpression):
            for argument in expr.arguments.collect():
                self.require_completed_outputs(argument, scope)

    def allocate(
        self, chain: list[Body], scope: dict[Path, Local]
    ) -> list[Local]:
        """Allocate every declaration before rendering its initializer."""
        overrides = _overrides(chain)
        slots: list[Local] = []
        for feature in chain[-1].owned_features.collect():
            if isinstance(
                feature, (syside.SuccessionAsUsage, syside.ActionUsage)
            ):
                continue
            if feature.direction is None and not is_attribute_feature(feature):
                raise UnsupportedConstructError(
                    "finite action bodies support scalar locals, parameters and linear actions",
                    node=feature,
                )
            actual = overrides.get(feature, feature)
            _require_scalar(feature)
            if actual is not feature:
                _require_scalar(actual)
            if (
                feature.feature_value is not None
                and not feature.feature_value.is_initial
                and (
                    feature.direction is None
                    or (
                        isinstance(chain[-1], syside.ActionDefinition)
                        and feature.direction != syside.FeatureDirectionKind.In
                    )
                )
            ):
                raise UnsupportedConstructError(
                    "a bound action-local or computed output requires maintaining its value expression; use an initializer or an assignment",
                    node=feature,
                )
            local = Local(
                f"{self.prefix}{self.next_local_index}", feature, actual
            )
            self.next_local_index += 1
            scope[(feature,)] = scope[(actual,)] = local
            slots.append(local)
        for inherited, effective in overrides.items():
            local = scope.get((effective,))
            if local is None or effective.direction != local.feature.direction:
                raise UnsupportedConstructError(
                    "action binding must redefine a parameter of the performed body with the same direction",
                    node=effective,
                )
            scope[(inherited,)] = local
        return slots

    def leaf(self, stmt: syside.ActionUsage, scope: dict[Path, Local]) -> None:
        require_single_occurrence(stmt)
        if isinstance(stmt, syside.CalculationUsage):
            result = stmt.result
            if result is None:
                raise UnsupportedConstructError(
                    "an ordered calculation needs a result parameter", node=stmt
                )
            _require_scalar(result)
            local = Local(
                f"{self.prefix}{self.next_local_index}", result, result
            )
            self.next_local_index += 1
            self.emit(Write(local, stmt), scope)
            scope[(stmt, result)] = local
            return
        if (
            isinstance(stmt, syside.AssignmentActionUsage)
            and stmt.referent is not None
        ):
            local = scope.get((stmt.referent,))
            if local is not None and stmt.target_argument is None:
                if stmt.value_expression is None:
                    raise UnsupportedConstructError(
                        "action assignment has no value", node=stmt
                    )
                self.emit(Write(local, stmt.value_expression), scope)
                return
        if isinstance(stmt, syside.AcceptActionUsage):
            raise UnsupportedConstructError(
                "waiting for a signal or time requires a resumable action activation",
                node=stmt,
            )
        if not isinstance(
            stmt, (syside.AssignmentActionUsage, syside.SendActionUsage)
        ):
            raise UnsupportedConstructError(
                f"{type(stmt).__name__} is unsupported in a finite action body; only `assign` and `send` leaves are supported",
                node=stmt,
            )
        self.emit(stmt, scope)


def _overrides(chain: list[Body]) -> dict[syside.Feature, syside.Feature]:
    """Follow Syside's parameter redefinitions from site to declaration."""
    overrides: dict[syside.Feature, syside.Feature] = {}
    for owner in chain[:-1]:
        for feature in owner.owned_features.collect():
            redefined = [
                r.redefined_feature
                for r in feature.owned_redefinitions.collect()
                if r.redefined_feature is not None
                and not r.redefined_feature.is_library_element
            ]
            if feature.direction is None or len(redefined) != 1:
                raise UnsupportedConstructError(
                    "combining a performed body with additional local behavior or storage is unsupported",
                    node=owner,
                )
            overrides[redefined[0]] = overrides.get(feature, feature)
    return overrides


def _output_destination(
    local: Local,
    relationship: syside.FeatureValue | None,
    caller: dict[Path, Local],
) -> syside.Feature | Local | None:
    """Resolve the writable storage for an equality-bound output."""
    if relationship is None or relationship.is_initial:
        if local.feature.direction == syside.FeatureDirectionKind.Inout:
            raise UnsupportedConstructError(
                "inout action parameter needs a writable caller binding",
                node=local.effective,
            )
        return None
    value = relationship.value
    if (
        not isinstance(value, syside.FeatureReferenceExpression)
        or value.referent is None
    ):
        raise UnsupportedConstructError(
            "action output binding requires a writable scalar feature",
            node=local.effective,
        )
    destination = caller.get((value.referent,), value.referent)
    if not isinstance(destination, Local) and not is_attribute_feature(
        destination
    ):
        raise UnsupportedConstructError(
            "action output must bind a caller attribute or action local",
            node=local.effective,
        )
    if isinstance(destination, syside.Feature):
        _require_scalar(destination)
    return destination


def _require_scalar(feature: syside.Feature) -> None:
    require_single_occurrence(feature)
    for definition in feature.types.collect():
        if isinstance(definition, syside.EnumerationDefinition):
            return
        if definition.is_library_element and str(definition.qualified_name) in (
            "ScalarValues::Boolean",
            "ScalarValues::Integer",
            "ScalarValues::Natural",
            "ScalarValues::Positive",
            "ScalarValues::Rational",
            "ScalarValues::Real",
            "ScalarValues::Number",
            "ScalarValues::String",
        ):
            return
    raise UnsupportedConstructError(
        "action activation storage requires a scalar parameter or local, including enumerations",
        node=feature,
    )


def _is_body_usage(feature: syside.Feature) -> TypeGuard[syside.ActionUsage]:
    """Plain action/perform wrappers have bodies. Their semantic subclasses are operations."""
    return type(feature) in (syside.ActionUsage, syside.PerformActionUsage)


def _sources(site: syside.ActionUsage) -> list[Body]:
    """Follow the performed usage to the single declaration supplying its body."""
    chain: list[Body] = []
    owner = site
    while True:
        if owner in chain:
            raise UnsupportedConstructError(
                "recursive action reference", node=site
            )
        chain.append(owner)
        require_single_occurrence(owner)
        target = (
            owner.performed_action
            if isinstance(owner, syside.PerformActionUsage)
            else None
        )
        if target is not None and target is not owner:
            reference = owner.referenced_feature
            if owner.owned_typings.collect():
                raise UnsupportedConstructError(
                    "combining reference performance and additional typing is unsupported",
                    node=owner,
                )
            if reference is None or reference.chaining_features.collect():
                raise UnsupportedConstructError(
                    "performing a feature chain requires cross-instance action storage",
                    node=owner,
                )
            if not _is_body_usage(target):
                raise UnsupportedConstructError(
                    "a referenced action must have a finite supported body",
                    node=target,
                )
            target_container = target.owner
            if isinstance(
                target_container,
                (
                    syside.StateUsage,
                    syside.StateDefinition,
                    syside.PartUsage,
                    syside.PartDefinition,
                ),
            ) and not in_scope(site, target_container):
                raise UnsupportedConstructError(
                    "referenced action belongs to another activation",
                    node=owner,
                )
            owner = target
            continue
        if any(not r.is_implied for r in owner.owned_subsettings.collect()):
            raise UnsupportedConstructError(
                "action subsetting requires an explicit supported performance",
                node=owner,
            )
        typings = owner.owned_typings.collect()
        if typings:
            definition = typings[0].type
            if (
                len(typings) != 1
                or type(definition) is not syside.ActionDefinition
                or definition.is_library_element
                or any(
                    not base.is_library_element
                    for base in definition.owned_subclassification_types.collect()
                )
            ):
                raise UnsupportedConstructError(
                    "only one model action definition without inherited behavior is supported",
                    node=owner,
                )
            if definition.is_abstract:
                raise UnsupportedConstructError(
                    "an abstract action needs a concrete implementation",
                    node=owner,
                )
            chain.append(definition)
        return chain


def _statements(body: Body) -> list[syside.ActionUsage]:
    statements = (
        body.owned_actions.collect()
        if isinstance(body, syside.ActionDefinition)
        else body.nested_actions.collect()
    )
    return ordered_actions(
        body,
        [stmt for stmt in statements if isinstance(stmt, syside.ActionUsage)],
    )


def action_steps(
    slot: syside.ActionUsage | None, prefix: str = "_sysmlc_call_"
) -> list[Step]:
    """Lower a state action slot, preserving lexical bindings and call order."""
    if slot is None:
        return []
    plan = _Expansion(slot, prefix)
    if _is_body_usage(slot):
        plan.call(slot, {}, ())
    else:
        plan.leaf(slot, {})
    return plan.steps


def executable_actions(
    slot: syside.ActionUsage | None,
) -> Iterator[syside.ActionUsage]:
    """Find executable leaves, including sends inside any finite call."""
    for step in action_steps(slot):
        if isinstance(step.operation, syside.ActionUsage):
            yield step.operation
