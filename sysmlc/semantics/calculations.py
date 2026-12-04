"""Resolved inputs, result projections and dependencies of native calculations."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

import syside

from sysmlc.errors import UnsupportedConstructError
from sysmlc.semantics.multiplicity import require_single_occurrence
from sysmlc.sysml.queries import in_scope

type Call = syside.InvocationExpression | syside.CalculationUsage
type Calculation = syside.CalculationDefinition | syside.CalculationUsage


def result_expression(calc: Calculation) -> syside.Expression | None:
    """Get a final expression or an explicitly value-bound return parameter."""
    if calc.result_expression is not None:
        return calc.result_expression
    result = calc.result
    if result is not None and result.feature_value_expression is not None:
        return result.feature_value_expression
    inherited = [
        r.member_element
        for r in calc.inherited_memberships.collect()
        if isinstance(r, syside.ResultExpressionMembership)
        and isinstance(r.member_element, syside.Expression)
    ]
    if result is not None:
        inherited.extend(
            r.value
            for r in result.inherited_memberships.collect()
            if isinstance(r, syside.FeatureValue) and r.value is not None
        )
    if len(set(inherited)) > 1:
        raise UnsupportedConstructError(
            "multiple inherited calculation results", node=calc
        )
    return next(iter(inherited), None)


def implementation(call: Call) -> Calculation | None:
    """Select the usage's specialized result or the called definition."""
    if isinstance(call, syside.InvocationExpression) and isinstance(
        call.instantiated_type, syside.CalculationUsage
    ):
        return implementation(call.instantiated_type)
    if isinstance(call, syside.CalculationUsage) and (
        call.result_expression is not None
        or any(
            isinstance(member, syside.AttributeUsage | syside.CalculationUsage)
            and member.direction is None
            and member.name is not None
            for member in call.owned_features.collect()
        )
        or (
            call.result is not None
            and call.result.owning_type == call
            and call.result.feature_value_expression is not None
        )
    ):
        return call
    function = call.function
    return (
        function if isinstance(function, syside.CalculationDefinition) else None
    )


def redefines(feature: syside.Feature, original: syside.Feature) -> bool:
    """Match the declaration itself or a chain of resolved parameter redefinitions."""
    pending = [feature]
    seen: set[syside.Feature] = set()
    while pending:
        current = pending.pop()
        if current == original:
            return True
        if current not in seen:
            seen.add(current)
            pending.extend(
                r.redefined_feature
                for r in current.owned_redefinitions.collect()
                if r.redefined_feature is not None
            )
    return False


def effective_member(
    owner: Calculation | None, ref: syside.Feature
) -> syside.Feature | None:
    """Find the effective declaration of a parameter or local in this body."""
    if owner is None or not isinstance(
        ref.owning_type, syside.CalculationDefinition | syside.CalculationUsage
    ):
        return None
    return next(
        (p for p in owner.features.collect() if redefines(p, ref)), None
    )


def arguments(call: Call, function: Calculation) -> list[syside.Expression]:
    """Associate actual values by resolved redefinition, in formal order."""
    formals = function.inputs.collect()
    values: dict[syside.Feature, syside.Expression] = {}
    for actual in call.inputs.collect():
        value = actual.feature_value_expression
        matches = (
            [actual]
            if actual in formals
            else [p for p in formals if redefines(actual, p)]
        )
        if len(matches) != 1 or value is None or matches[0] in values:
            raise UnsupportedConstructError(
                "calculation requires a single value for each input",
                node=actual,
            )
        values[matches[0]] = value
    if len(values) != len(formals):
        raise UnsupportedConstructError("missing calculation input", node=call)
    return [values[p] for p in formals]


def active_state_attribute(
    expr: syside.FeatureChainExpression,
) -> syside.AttributeUsage | None:
    """Resolve a direct attribute projection of the currently active state."""
    root = expr.operands.collect()[0]
    if not isinstance(
        root, syside.FeatureReferenceExpression
    ) or not isinstance(root.referent, syside.StateUsage):
        return None
    state = root.referent
    field = expr.target_feature
    if (
        not isinstance(field, syside.AttributeUsage)
        or field.owning_type != state
    ):
        return None
    _require_active_state(expr, state)
    return field


def _require_active_state(
    expr: syside.FeatureChainExpression, state: syside.StateUsage
) -> None:
    owner = expr.owner
    while owner is not None:
        if owner == state or (
            isinstance(owner, syside.TransitionUsage)
            and owner.source is not None
            and (owner.source == state or in_scope(owner.source, state))
        ):
            return
        owner = owner.owner
    raise UnsupportedConstructError(
        "state-local attribute access outside its active owner is not supported",
        node=expr,
    )


def result_usage(
    expr: syside.FeatureChainExpression,
) -> syside.CalculationUsage | None:
    """Resolve a direct projection of a named calculation's return parameter."""
    root = expr.operands.collect()[0]
    if isinstance(root, syside.FeatureReferenceExpression) and isinstance(
        root.referent, syside.CalculationUsage
    ):
        usage = root.referent
        if not isinstance(usage.owner, syside.Package) and not in_scope(
            expr, usage.owner
        ):
            if isinstance(usage.owner, syside.StateUsage):
                _require_active_state(expr, usage.owner)
            else:
                raise UnsupportedConstructError(
                    "calculation result refers to another activation", node=expr
                )
        if expr.target_feature == usage.result:
            return usage
        raise UnsupportedConstructError(
            "only the result parameter of a named calculation is supported",
            node=expr,
        )
    tail = expr.target_feature
    if (
        tail is not None
        and isinstance(root, syside.FeatureReferenceExpression)
        and isinstance(root.referent, syside.StateUsage)
    ):
        chain = tail.chaining_features.collect()
        if len(chain) == 2 and isinstance(chain[0], syside.CalculationUsage):
            usage = chain[0]
            if usage.owning_type == root.referent and chain[1] == usage.result:
                _require_active_state(expr, root.referent)
                return usage
    if tail is not None and any(
        isinstance(f, syside.CalculationUsage)
        for f in tail.chaining_features.collect()
    ):
        raise UnsupportedConstructError(
            "calculation projection through another instance is unsupported",
            node=expr,
        )
    return None


def require_declarative_usage(usage: syside.CalculationUsage) -> None:
    """Admit result reads whose inputs are bound throughout the occurrence."""
    if isinstance(
        usage.owner, syside.ActionUsage | syside.ActionDefinition
    ) and not isinstance(
        usage.owner,
        (
            syside.StateUsage,
            syside.CalculationUsage,
            syside.StateDefinition,
            syside.CalculationDefinition,
        ),
    ):
        raise UnsupportedConstructError(
            "calculation step result is unavailable before its execution",
            node=usage,
        )
    if any(
        p.feature_value is not None and p.feature_value.is_initial
        for p in usage.inputs.collect()
    ):
        raise UnsupportedConstructError(
            "a declarative calculation result requires equality-bound inputs; an initial input needs a captured action step",
            node=usage,
        )


def package_value(feature: syside.Feature) -> syside.Expression | None:
    """A package-owned equality has no per-activation storage."""
    if isinstance(feature.owner, syside.Package):
        rel = feature.feature_value
        if rel is not None and not rel.is_initial and not rel.is_default:
            return rel.value
    return None


def needs_activation(
    reads: Iterable[syside.Element], activated: set[syside.Element]
) -> bool:
    """Whether an initializer calls a calculation or reads storage initialized by one."""
    return any(
        read in activated
        or (
            isinstance(
                read, syside.CalculationDefinition | syside.CalculationUsage
            )
            and not read.is_library_element
        )
        for read in reads
    )


def calls_calculation(
    expr: syside.Expression, external: frozenset[str] = frozenset()
) -> bool:
    """Whether evaluating an expression involves a user-defined calculation."""
    return needs_activation(dependencies(expr, external), set())


def dependencies(
    expr: syside.Expression, external: frozenset[str] = frozenset()
) -> Iterator[syside.Element]:
    """Yield calls and nonlocal reads, following bindings inside calculations.

    A call graph cycle may still be statically evaluable. Visit each body on
    the current path once, including the arguments on its recursive edges.
    """
    yield from _dependencies(expr, None, set(), external)


def _dependencies(
    expr: syside.Expression,
    owner: Calculation | None,
    active: set[syside.Element],
    external: frozenset[str],
) -> Iterator[syside.Element]:
    if expr in active:
        yield expr
        return
    active = active | {expr}
    if isinstance(expr, syside.FeatureChainExpression):
        usage = result_usage(expr)
        if usage is not None:
            require_declarative_usage(usage)
            yield from _call_dependencies(usage, owner, active, external)
            return
        tail = expr.target_feature
        if tail is not None:
            yield from tail.chaining_features.collect() or [tail]
    if isinstance(expr, syside.OperatorExpression):
        for operand in expr.operands.collect():
            yield from _dependencies(operand, owner, active, external)
    elif isinstance(expr, syside.InvocationExpression):
        yield from _call_dependencies(expr, owner, active, external)
    elif isinstance(expr, syside.FeatureReferenceExpression):
        ref = expr.referent
        if ref is None:
            yield expr
            return
        member = effective_member(owner, ref)
        if member is not None and owner is not None:
            if member in owner.inputs.collect():
                return
            ref = member
        if isinstance(ref, syside.CalculationUsage):
            yield expr
        elif isinstance(ref, syside.Expression):
            yield from _dependencies(ref, owner, active, external)
        elif (
            member is not None
            or ref.owning_type in active
            or isinstance(ref.owning_type, syside.CalculationUsage)
            or package_value(ref) is not None
        ):
            value = ref.feature_value_expression
            if value is None:
                yield ref
            else:
                yield from _dependencies(value, owner, active, external)
        elif not ref.is_library_element:
            yield ref
    elif not isinstance(expr, syside.LiteralExpression):
        yield expr


def _call_dependencies(
    call: Call,
    owner: Calculation | None,
    active: set[syside.Element],
    external: frozenset[str],
) -> Iterator[syside.Element]:
    calc = implementation(call)
    if calc is None:
        if not isinstance(call, syside.InvocationExpression):
            yield call
            return
        for arg in call.arguments.collect():
            yield from _dependencies(arg, owner, active, external)
        if call.function is None or not call.function.is_library_element:
            yield call
        return
    called_function = call.function
    has_external_implementation = False
    if (
        isinstance(called_function, syside.CalculationDefinition)
        and called_function.name in external
    ):
        calc = called_function
        has_external_implementation = True
    yield calc
    for arg in arguments(call, calc):
        yield from _dependencies(arg, owner, active, external)
    if has_external_implementation:
        return
    if isinstance(call, syside.CalculationUsage):
        validate_body(call)
    body = result_expression(calc)
    if body is None:
        yield call
    elif calc not in active:
        validate_body(calc)
        yield from _dependencies(body, calc, active | {calc}, external)


def is_static(
    reads: Iterable[syside.Element],
    external: frozenset[str],
    seen: frozenset[syside.Element] = frozenset(),
) -> bool:
    """Whether all dependencies have fixed values across activations."""
    for read in reads:
        if isinstance(
            read, syside.CalculationDefinition | syside.CalculationUsage
        ):
            if read.name in external or result_expression(read) is None:
                return False
        elif (
            isinstance(read, syside.AttributeUsage)
            and isinstance(
                read.owning_type, syside.StateDefinition | syside.StateUsage
            )
            and read.direction is None
            and read not in seen
            and (rel := read.feature_value) is not None
            and not rel.is_initial
            and rel.value is not None
        ):
            if not is_static(
                dependencies(rel.value, external), external, seen | {read}
            ):
                return False
        else:
            return False
    return True


def validate_body(
    calc: Calculation, active: frozenset[Calculation] = frozenset()
) -> None:
    """Admit scalar inputs, a single return and value-bound intermediate attributes."""
    if calc in active:
        raise UnsupportedConstructError(
            "recursive calculation usage", node=calc
        )
    inputs = calc.inputs.collect()
    result = calc.result
    for parameter in [*inputs, result]:
        if parameter is not None:
            require_single_occurrence(parameter)
    body = result_expression(calc)
    for member in calc.features.collect():
        if member.is_library_element:
            continue
        if (
            member in inputs
            and member.direction == syside.FeatureDirectionKind.In
        ):
            continue
        if member in (result, body):
            continue
        if (
            isinstance(member, syside.CalculationUsage)
            and member.name is not None
        ):
            validate_body(member, active | {calc})
            continue
        if (
            isinstance(member, syside.AttributeUsage)
            and member.direction is None
            and member.feature_value_expression is not None
        ):
            continue
        raise UnsupportedConstructError(
            "native calculation body requires inputs, value-bound locals and a single return",
            node=member,
        )
