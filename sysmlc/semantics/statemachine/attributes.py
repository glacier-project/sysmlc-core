from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING, Final

import syside

from sysmlc.errors import UnsupportedConstructError
from sysmlc.semantics import calculations
from sysmlc.semantics.statemachine import bindings, states, triggers
from sysmlc.semantics.statemachine.facts import (
    AttributeDirection,
    AttributeValue,
    CompositeValue,
)
from sysmlc.sysml.queries import (
    AttributeFeature,
    definitions_of,
    feature_value,
    is_attribute_feature,
    is_scalar_quantity,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_DIRECTIONS: Final[dict[syside.FeatureDirectionKind, AttributeDirection]] = {
    syside.FeatureDirectionKind.In: AttributeDirection.IN,
    syside.FeatureDirectionKind.Out: AttributeDirection.OUT,
    syside.FeatureDirectionKind.Inout: AttributeDirection.INOUT,
}


def direction_of(
    attr: syside.AttributeUsage | syside.ItemUsage,
) -> AttributeDirection:
    """Classify the attribute's declared direction (NONE if undirected)."""
    if attr.direction is None:
        return AttributeDirection.NONE
    return _DIRECTIONS[attr.direction]


def nested_attributes(
    attr: AttributeFeature | syside.ItemUsage,
) -> list[AttributeFeature]:
    """Return the attributes of ``attr``'s structured definition.

    An attribute is structured when its type resolves to an
    ``AttributeDefinition`` or ``ItemDefinition`` that owns attributes; it is
    scalar when its type resolves to a primitive ``DataType``.

    Usage-local redefinitions replace their resolved definition fields,
    including shorthand ReferenceUsage nodes. Definition order is preserved.

    Raises:
        UnsupportedConstructError: A redefinition renames a field, which
            cannot be represented by the definition's generated field name.
    """
    nested: list[syside.AttributeUsage] = []
    for definition in definitions_of(attr):
        if isinstance(definition, syside.Definition):
            nested.extend(definition.owned_attributes.collect())
    if not nested:
        return []
    # owned_members (not owned_features): the latter is sema-derived and
    # blind to members created through the low-level editing API.
    local: dict[syside.Feature, AttributeFeature] = {}
    for member in attr.owned_members.collect():
        if not isinstance(member, syside.Feature) or not is_attribute_feature(
            member
        ):
            continue
        for relation in member.owned_redefinitions.collect():
            field = relation.redefined_feature
            if field is None or field not in nested:
                continue
            if member.name != field.name:
                raise UnsupportedConstructError(
                    "renamed structured field redefinitions are not supported",
                    node=member,
                )
            if (
                isinstance(member, syside.ReferenceUsage)
                and member.feature_value is None
                and not any(
                    isinstance(owned, syside.Feature)
                    for owned in member.owned_members.collect()
                )
            ):
                continue
            local[field] = member
    return [local.get(field, field) for field in nested]


def scope_attributes(
    container: syside.StateDefinition | syside.StateUsage,
) -> list[syside.AttributeUsage | syside.ItemUsage]:
    """Return the attributes and items directly declared in a state container.

    A ``StateDefinition`` exposes them as ``owned_attributes``/``owned_items``;
    a ``StateUsage`` exposes them as ``nested_attributes``/``nested_items``.
    Items are included alongside attributes because a context declaration
    whose type is an ``ItemDefinition`` (e.g. a whole-payload capture buffer)
    must use ``item``, not ``attribute`` -- SysML reserves ``attribute`` for
    values, not occurrences.
    """
    if isinstance(container, syside.StateDefinition):
        return [
            *container.owned_attributes.collect(),
            *container.owned_items.collect(),
        ]
    return [
        *container.nested_attributes.collect(),
        *container.nested_items.collect(),
    ]


def _initialization_order(
    features: list[syside.AttributeUsage | syside.ItemUsage],
    external: frozenset[str],
    activated: set[syside.Element],
) -> list[syside.AttributeUsage | syside.ItemUsage]:
    """Order per-activation initializers by the storage they actually read."""
    reads = {
        feature: set(calculations.dependencies(value, external))
        if (value := feature_value(feature)) is not None
        else set()
        for feature in features
    }
    if not any(
        calculations.needs_activation(deps, activated)
        for deps in reads.values()
    ):
        return features
    graph = TopologicalSorter[syside.AttributeUsage | syside.ItemUsage]()
    for feature, deps in reads.items():
        graph.add(feature, *(p for p in features if p in deps))
    try:
        return list(graph.static_order())
    except CycleError as error:
        raise UnsupportedConstructError(
            "cyclic attribute initialization in calculation inputs",
            node=error.args[1][0],
        ) from error


def iter_scope_attributes(
    container: syside.StateDefinition | syside.StateUsage,
    *,
    external_calculations: frozenset[str] | None = None,
    activated: set[syside.Element] | None = None,
) -> Iterator[
    tuple[
        syside.StateDefinition | syside.StateUsage,
        syside.AttributeUsage | syside.ItemUsage,
    ]
]:
    """Yield every ``(scope, attribute)`` pair under ``container``.

    Walks ``container`` and every substate; each yielded ``scope`` is the state
    container that directly declares the attribute.
    """
    declarations = scope_attributes(container)
    if external_calculations is not None:
        declarations = _initialization_order(
            declarations, external_calculations, activated or set()
        )
    for attr in declarations:
        yield container, attr
    for substate in states.substates(container):
        yield from iter_scope_attributes(
            substate,
            external_calculations=external_calculations,
            activated=activated,
        )


def bind_value(
    attr: AttributeFeature | syside.ItemUsage,
    compiler: syside.Compiler,
    stdlib: syside.Stdlib,
    *,
    external_calculations: frozenset[str] | None = None,
) -> AttributeValue:
    """Build an attribute's neutral runtime value.

    - a **scalar** attribute -> its initializer ``Expression`` node (or None);
    - a **scalar quantity** (``DurationValue`` and the like) -> its value in SI
      base units as a ``float`` (or None when it has no value);
    - a **composite** attribute -> a ``CompositeValue`` built recursively.
    - an **item** (an occurrence, not a value) -> always ``None``; items carry
      no KerML default-value semantics, unlike attributes, so a bare
      ``item captured : Measurement;`` is a write-only placeholder rather
      than something to default-materialize. The caller (``_field``) turns a
      ``None`` composite-typed binding into a zero-initialized struct field.

    Every bound (``=``) value, including a composite's fields, is admitted
    before it is rendered or evaluated; see ``bindings``.

    Raises:
        UnsupportedConstructError: If a bound value is outside the admitted
            constant subset, a scalar-quantity value does not evaluate to a
            number, or a composite field has no value to bind.
    """
    if isinstance(attr, syside.ItemUsage):
        bindings.require_supported_value(attr)
        return feature_value(attr)
    nested = nested_attributes(attr)
    quantity = bool(nested) and is_scalar_quantity(attr)
    expr = feature_value(attr)
    reads = (
        tuple(calculations.dependencies(expr, external_calculations))
        if (
            expr is not None
            and external_calculations is not None
            and (not nested or quantity)
        )
        else ()
    )
    is_static = external_calculations is not None and calculations.is_static(
        reads, external_calculations
    )
    is_static_calculation = is_static and any(
        isinstance(r, syside.CalculationDefinition | syside.CalculationUsage)
        for r in reads
    )
    folded_value = None
    if is_static_calculation and expr is not None:
        value, report = compiler.evaluate(
            expr, stdlib=stdlib, experimental_quantities=True
        )
        if (
            isinstance(value, (int, float, str))
            and not report.fatal
            and not any(
                d.severity == syside.DiagnosticSeverity.Error
                for d in report.diagnostics
            )
        ):
            folded_value = value
    bindings.require_supported_value(
        attr,
        structured=bool(nested) and not quantity,
        constant_calculation=folded_value is not None,
    )
    if folded_value is not None:
        return float(folded_value) if quantity else folded_value
    if not nested:
        return feature_value(attr)
    if quantity:
        expr = feature_value(attr)
        if expr is None:
            return None
        if reads and not is_static:
            return expr
        number = triggers.evaluate_to_number(expr, compiler, stdlib)
        if number is None:
            raise UnsupportedConstructError(
                "scalar-quantity attribute value does not evaluate to a number",
                node=attr,
            )
        return float(number)
    fields: list[tuple[str, AttributeValue]] = []
    for field in nested:
        assert field.name is not None
        value = bind_value(
            field, compiler, stdlib, external_calculations=external_calculations
        )
        if value is None:
            raise UnsupportedConstructError(
                f"composite attribute field {field.name!r} has no value to "
                "bind; give it a default.",
                node=attr,
            )
        fields.append((field.name, value))
    definition = next(
        (
            d
            for d in definitions_of(attr)
            if isinstance(d, syside.AttributeDefinition)
            and d.owned_attributes.collect()
        ),
        None,
    )
    if definition is None:
        raise UnsupportedConstructError(
            "composite attribute has fields but no structured definition "
            "could be resolved",
            node=attr,
        )
    assert definition.name is not None
    return CompositeValue(tuple(fields), definition.name, definition)
