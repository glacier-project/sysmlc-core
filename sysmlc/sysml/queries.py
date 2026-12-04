from __future__ import annotations

import logging
from typing import TYPE_CHECKING, TypeGuard, overload

import syside

if TYPE_CHECKING:
    from collections.abc import Sequence

from sysmlc.sysml.names import QualifiedName, normalize_qualified_name

logger = logging.getLogger(__name__)

type AttributeFeature = syside.AttributeUsage | syside.ReferenceUsage


def in_scope(element: syside.Element, scope: syside.Element | None) -> bool:
    """Whether the use site belongs to the activation that owns a declaration."""
    owner = element.owner
    while owner is not None:
        if owner == scope:
            return True
        owner = owner.owner
    return False


def is_attribute_feature(
    feature: syside.Feature,
) -> TypeGuard[AttributeFeature]:
    """Whether a usage is an attribute or redefines an attribute feature.

    A reference merely typed by a data definition is not an attribute field.
    Shorthand attribute redefinitions are ReferenceUsage nodes whose resolved
    redefinition chain reaches an AttributeUsage.
    """
    if not isinstance(feature, (syside.AttributeUsage, syside.ReferenceUsage)):
        return False
    pending: list[syside.Feature] = [feature]
    seen: set[syside.Feature] = set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        if isinstance(current, syside.AttributeUsage):
            return True
        pending.extend(
            relation.redefined_feature
            for relation in current.owned_redefinitions.collect()
            if relation.redefined_feature is not None
        )
    return False


def definitions_of(
    attr: AttributeFeature | syside.ItemUsage,
) -> list[syside.Classifier]:
    """Return ``attr``'s type definitions regardless of usage kind.

    ``AttributeUsage`` exposes ``attribute_definitions``; ``ItemUsage`` has
    no such accessor and falls back to the generic ``definitions``.
    """
    defs_iter = getattr(attr, "attribute_definitions", None) or attr.definitions
    return defs_iter.collect()


def is_scalar_quantity(attr: AttributeFeature | syside.ItemUsage) -> bool:
    """Whether ``attr``'s type is a scalar quantity value.

    A scalar quantity value (like ``DurationValue``) is a subtype of
    ``Quantities::ScalarQuantityValue``: it carries a unit and reduces to one
    number once that unit is normalized to SI base units.
    """
    for definition in definitions_of(attr):
        if isinstance(
            definition, syside.AttributeDefinition
        ) and definition.specializes(("Quantities", "ScalarQuantityValue")):
            return True
    return False


def resolve[TElement: syside.Element](
    model: syside.Model,
    kind: type[TElement],
    qualified_name: QualifiedName,
) -> TElement:
    """Resolve a model element by kind and qualified name (MODEL-scoped)."""
    normalized = normalize_qualified_name(qualified_name)
    logger.info("Resolving %s %s", kind.__name__, "::".join(normalized))
    for element in model.elements(
        kind,
        include_subtypes=True,
        considered_document_kinds=syside.DocumentKind.MODEL,
    ):
        if element.matches_qualified_name(normalized):
            return element
    raise ValueError(f"{kind.__name__} {'::'.join(normalized)!r} not found")


@overload
def iter_elements(
    model: syside.Model,
    kind: None = ...,
    *,
    include_subtypes: bool = ...,
    considered_document_kinds: syside.DocumentKind = ...,
) -> Sequence[syside.Element]: ...


@overload
def iter_elements[TElement: syside.Element](
    model: syside.Model,
    kind: type[TElement],
    *,
    include_subtypes: bool = ...,
    considered_document_kinds: syside.DocumentKind = ...,
) -> Sequence[TElement]: ...


def iter_elements(
    model: syside.Model,
    kind: type[syside.Element] | None = None,
    *,
    include_subtypes: bool = True,
    considered_document_kinds: syside.DocumentKind = syside.DocumentKind.MODEL,
) -> Sequence[syside.Element]:
    """Return model elements of ``kind``, sorted for stable iteration."""
    if kind is None:
        kind = syside.Element
    return sorted(
        model.elements(
            kind,
            include_subtypes=include_subtypes,
            considered_document_kinds=considered_document_kinds,
        ),
        key=_element_sort_key,
    )


def state_definitions(model: syside.Model) -> Sequence[syside.StateDefinition]:
    """Return every state definition in the model, deterministically sorted."""
    return iter_elements(model, syside.StateDefinition)


def rig_definitions(model: syside.Model) -> Sequence[syside.PartDefinition]:
    """Part definitions that exhibit two named state usages (testbench rigs)."""
    rigs: list[syside.PartDefinition] = []
    for part_def in iter_elements(model, syside.PartDefinition):
        members = [
            member
            for member in part_def.owned_members.collect()
            if not isinstance(member, syside.Documentation | syside.Comment)
        ]
        exhibits = [
            member
            for member in members
            if isinstance(member, syside.ExhibitStateUsage)
        ]
        if (
            len(exhibits) == 2
            and len(members) == 2
            and all(exhibit.name for exhibit in exhibits)
        ):
            rigs.append(part_def)
    return rigs


def top_level_part_usages(
    model: syside.Model,
) -> Sequence[syside.PartUsage]:
    """Top-level part *usages* that compose nested parts (-> main reactors).

    A qualifying usage is owned by a ``Package`` (not nested inside another
    part) and owns at least one nested ``PartUsage``; a leaf usage merely
    typed by a part def (no children) does not qualify. Deterministically
    sorted, so single-usage auto-selection and ``--element`` are stable.
    """
    return [
        usage
        for usage in iter_elements(model, syside.PartUsage)
        if isinstance(usage.owner, syside.Package)
        and any(
            isinstance(feature, syside.PartUsage)
            for feature in usage.owned_features.collect()
        )
    ]


def exhibited_state_defs(
    model: syside.Model, rig: syside.PartDefinition
) -> list[tuple[str, syside.StateDefinition]]:
    """The rig's (usage name, exhibited state def) pairs, validated.

    A rig must hold exactly two named ``exhibit state`` usages, each
    typed by a state definition declared in the model (library
    supertypes in ``state_definitions`` heritage are filtered out), and
    nothing else (documentation aside).
    """
    model_defs = {str(sd.qualified_name): sd for sd in state_definitions(model)}
    pairs: list[tuple[str, syside.StateDefinition]] = []
    for member in rig.owned_members.collect():
        if isinstance(member, syside.Documentation | syside.Comment):
            continue
        if not isinstance(member, syside.ExhibitStateUsage):
            raise ValueError(
                f"rig {rig.name!r} owns {member.name or '<anonymous>'!r}, "
                "which is not an `exhibit state` usage; a rig holds two "
                "exhibits and nothing else"
            )
        if not member.name:
            raise ValueError(
                f"rig {rig.name!r} has an anonymous exhibit; name it — "
                "the name becomes the LF instance name"
            )
        declared = [
            sd
            for sd in member.state_definitions.collect()
            if isinstance(sd, syside.StateDefinition)
            and str(sd.qualified_name) in model_defs
        ]
        if len(declared) != 1:
            raise ValueError(
                f"exhibit {member.name!r} in rig {rig.name!r} resolves "
                f"{len(declared)} state defs declared in this model; it "
                "must be typed by exactly one (not a library type)"
            )
        pairs.append((member.name, declared[0]))
    if len(pairs) != 2:
        raise ValueError(
            f"rig {rig.name!r} exhibits {len(pairs)} machines; a rig "
            "composes exactly two"
        )
    if pairs[0][0] == pairs[1][0]:
        raise ValueError(
            f"rig {rig.name!r} exhibits two usages named {pairs[0][0]!r}; "
            "names must differ"
        )
    return pairs


def feature_value_relationship(
    feature: syside.Feature,
) -> syside.FeatureValue | None:
    """Return the ``FeatureValue`` owned by ``feature``, if any."""
    return feature.feature_value


def effective_value_relationship(
    feature: syside.Feature,
) -> syside.FeatureValue | None:
    """Return the ``FeatureValue`` that applies to ``feature``, if any.

    The feature's own value comes first, including one created through the
    low-level editing API; otherwise the nearest value inherited through a
    redefinition applies.
    """
    owned = feature_value_relationship(feature)
    if owned is not None:
        return owned
    for membership in feature.inherited_memberships.collect():
        if isinstance(membership, syside.FeatureValue):
            return membership
    return None


def feature_value(
    attr: AttributeFeature | syside.ItemUsage,
) -> syside.Expression | None:
    """Return the attribute's own value expression, if any."""
    return attr.feature_value_expression


def structured_fields(structure: syside.Type) -> list[syside.AttributeUsage]:
    """Return the effective attribute fields of a structured type.

    The fields are the type's attribute features as KerML resolves them:
    its owned attributes followed by the inherited ones. A redefinition
    replaces the attribute it redefines, and a private attribute of a
    general type is not inherited; for a usage, its own redefinitions of
    its definition's attributes apply. Distinct inherited fields may share
    a simple name.

    The built-in ``Items::Item::isSolid`` characteristic is not an
    application data field and is excluded, including its redefinitions.
    Attributes declared in library packages are otherwise kept.

    Args:
        structure: A structured definition, or a usage of one.
    """
    return [
        feature
        for feature in structure.features.collect()
        if isinstance(feature, syside.AttributeUsage)
        and not feature.specializes(("Items", "Item", "isSolid"))
    ]


def item_payload_features(
    item: syside.ItemDefinition, stdlib: syside.Stdlib
) -> list[syside.Feature]:
    """Return effective item features beyond universal item structure.

    Exclude only the exact features supplied by the standard ``Items::Item``
    base. Application features, including inherited members, library members,
    and redefinitions of standard features, remain visible. An empty result
    identifies an item with no additional payload structure.

    Args:
        item: The accepted item definition.
        stdlib: The standard library for the loaded model.

    Raises:
        ValueError: If the standard item base cannot be resolved.
    """
    base = stdlib.implicit_supertype_for(
        syside.ItemDefinition, syside.ImplicitSpecializationKind.Base
    )
    if base is None:
        raise ValueError("the standard Items::Item base cannot be resolved")
    baseline = set(base.features.collect())
    return [
        feature
        for feature in item.features.collect()
        if feature not in baseline
    ]


def _element_sort_key(element: syside.Element) -> tuple[str, str, str]:
    qualified_name = element.qualified_name
    path = element.path
    name = element.name
    return (
        "" if qualified_name is None else str(qualified_name),
        str(path),
        "" if name is None else str(name),
    )
