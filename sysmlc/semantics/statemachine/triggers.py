from __future__ import annotations

import math

import syside

from sysmlc.errors import UnsupportedConstructError
from sysmlc.semantics import calculations
from sysmlc.semantics.statemachine.facts import (
    AfterTrigger,
    AtTrigger,
    SignalTrigger,
    Trigger,
    WhenTrigger,
)


def trigger_invocation(
    trans: syside.TransitionUsage,
) -> syside.TriggerInvocationExpression | None:
    """Return the transition's trigger-invocation payload, or None.

    A time/change trigger (``accept after``/``at``/``when``) carries a
    ``TriggerInvocationExpression`` as its accepter payload argument: a signal
    accept or an eventless transition does not.
    """
    actions = list(trans.trigger_actions)
    if not actions:
        return None
    payload = actions[0].payload_argument
    if isinstance(payload, syside.TriggerInvocationExpression):
        return payload
    return None


def evaluate_to_number(
    expr: syside.Expression,
    compiler: syside.Compiler,
    stdlib: syside.Stdlib,
) -> int | float | None:
    """Evaluate ``expr`` to a number in SI base units, or None.

    Uses the syside compiler's quantity evaluation, so a quantity expression
    collapses to its SI base scalar (``2 [min]`` -> ``120.0``). A ``bool`` does
    not count as a number.
    """
    value, _report = compiler.evaluate(
        expr, stdlib=stdlib, experimental_quantities=True
    )
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def classify(
    trans: syside.TransitionUsage,
    compiler: syside.Compiler,
    stdlib: syside.Stdlib,
    *,
    strict_signals: bool = False,
    materialize_values: bool = True,
    external_calculations: frozenset[str] | None = None,
) -> Trigger | None:
    """Classify a transition's accepter into a neutral ``Trigger``, or None.

    - a signal ``accept E via port`` -> ``SignalTrigger``;
    - a relative ``accept after <d>`` -> ``AfterTrigger`` carrying the SI
      seconds, or the attr-ref node for a bare/chained reference;
    - an absolute ``accept at <t>`` -> ``AtTrigger`` carrying the SI
      seconds, or the attr-ref node for a bare/chained reference;
    - a change ``accept when <cond>`` -> ``WhenTrigger`` carrying the
      condition node;
    - an eventless transition -> None.

    Typed callers may set ``strict_signals`` to reject unresolved, untyped or
    value-bound signal accepts before they can be mistaken for eventless edges.

    Raises:
        UnsupportedConstructError: If strict signal classification encounters
            an unresolved, untyped or value-bound signal accept.
        ValueError: If an ``after`` duration does not evaluate to a finite,
            non-negative number, if an ``at`` instant does not evaluate to a
            finite number, or if an ``accept when`` condition does not resolve
            to an expression.
    """
    invocation = trigger_invocation(trans)
    if invocation is None:
        accepted_type = _accepted_type(trans)
        actions = list(trans.trigger_actions)
        if strict_signals and actions:
            action = actions[0]
            parameter = action.payload_parameter
            if action.payload_argument is not None:
                raise UnsupportedConstructError(
                    "value-bound signal accepts are not supported in typed dispatch",
                    node=action,
                )
            if (
                accepted_type is None
                or accepted_type.name is None
                or parameter is None
                or not parameter.types.collect()
                or not (
                    parameter.owned_typings.collect()
                    or any(
                        not subsetting.is_implied
                        for subsetting in parameter.owned_subsettings.collect()
                    )
                )
            ):
                raise UnsupportedConstructError(
                    "untyped signal accepts are not supported in typed dispatch",
                    node=action,
                )
        if accepted_type is None or accepted_type.name is None:
            return None
        payload_name = _payload_name(trans)
        action = next(iter(trans.trigger_actions))
        parameter = action.payload_parameter
        assert parameter is not None
        return SignalTrigger(
            signal_name=accepted_type.name,
            payload_name=payload_name,
            payload_feature=_payload_feature(trans, payload_name),
            via_port=_via_port(trans),
            accepted_type=accepted_type,
            accepted_types=(
                tuple(parameter.types.collect())
                if parameter.owned_typings.collect()
                or any(
                    not subsetting.is_implied
                    for subsetting in parameter.owned_subsettings.collect()
                )
                else ()
            ),
            value_bound=action.payload_argument is not None,
            declared_types=tuple(
                typing.general
                for typing in parameter.owned_typings.collect()
                if not typing.is_implied and typing.general is not None
            ),
        )
    if invocation.kind in (syside.TriggerKind.After, syside.TriggerKind.At):
        value = invocation.arguments.collect()[0]
        runtime = (
            not materialize_values
            or isinstance(
                value,
                (
                    syside.FeatureReferenceExpression,
                    syside.FeatureChainExpression,
                ),
            )
            or (
                external_calculations is not None
                and not calculations.is_static(
                    calculations.dependencies(value, external_calculations),
                    external_calculations,
                )
            )
        )
        if invocation.kind is syside.TriggerKind.After:
            return AfterTrigger(
                duration=value
                if runtime
                else _duration_seconds(value, compiler, stdlib)
            )
        return AtTrigger(
            instant=value
            if runtime
            else _finite_seconds(value, compiler, stdlib)
        )
    return WhenTrigger(condition=_change_condition(invocation))


def _change_condition(
    invocation: syside.TriggerInvocationExpression,
) -> syside.Expression:
    """Return the monitored boolean condition of an ``accept when`` trigger.

    Raises:
        ValueError: If the wrapper does not resolve to an expression.
    """
    argument = invocation.arguments.collect()[0]
    if isinstance(argument, syside.FeatureReferenceExpression):
        referent = argument.referent
        if isinstance(referent, syside.Expression):
            return referent
    raise ValueError(
        "an `accept when` condition does not resolve to an expression."
    )


def _accepted_type(trans: syside.TransitionUsage) -> syside.Type | None:
    """Return a signal accepter's resolved nominal payload type, or None.

    Only called for a transition with no trigger invocation (so a time/change
    trigger has already been excluded).
    """
    actions = list(trans.trigger_actions)
    if not actions:
        return None
    param = actions[0].payload_parameter
    if param is None:
        return None
    types = param.types.collect()
    return types[0] if types else None


def _payload_name(trans: syside.TransitionUsage) -> str | None:
    """Return the accepter's declared payload parameter name, or None.

    ``accept reading : Tick`` declares ``reading``, a bare ``accept Tick``
    declares nothing.
    """
    actions = list(trans.trigger_actions)
    if not actions:
        return None
    param = actions[0].payload_parameter
    if param is None:
        return None
    return param.declared_name


def _payload_feature(
    trans: syside.TransitionUsage, payload_name: str | None
) -> syside.Feature | None:
    """Return the transition-scoped payload feature used by expressions."""
    if payload_name is None:
        return None
    return trans.payload


def _via_port(trans: syside.TransitionUsage) -> str | None:
    """Return the simple name of the accepter's ``via`` receiver, or None."""
    actions = list(trans.trigger_actions)
    if not actions:
        return None
    receiver = actions[0].receiver_argument
    if isinstance(receiver, syside.FeatureReferenceExpression):
        ref = receiver.referent
        if ref is not None:
            return ref.name
    return None


def _duration_seconds(
    value: syside.Expression,
    compiler: syside.Compiler,
    stdlib: syside.Stdlib,
) -> float:
    """Evaluate a relative time trigger's duration to SI base seconds.

    Raises:
        ValueError: If the duration does not evaluate to a finite, non-negative
            number.
    """
    seconds = _finite_seconds(value, compiler, stdlib)
    if seconds < 0:
        raise ValueError(
            f"an `accept after` duration evaluates to {seconds!r}; the "
            "duration must be finite, non-negative."
        )
    return seconds


def _finite_seconds(
    value: syside.Expression,
    compiler: syside.Compiler,
    stdlib: syside.Stdlib,
) -> float:
    """Evaluate a time trigger value to finite SI base seconds.

    Raises:
        ValueError: If the value does not evaluate to a finite number.
    """
    number = evaluate_to_number(value, compiler, stdlib)
    if number is None:
        raise ValueError("a time trigger value does not evaluate to a number.")
    seconds = float(number)
    if not math.isfinite(seconds):
        raise ValueError(
            f"a time trigger value evaluates to {seconds!r}; it must be finite."
        )
    return seconds
