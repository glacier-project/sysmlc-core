"""Check multiplicity constraints on scalar executable behavior."""

import syside
from syside.query import MultiplicityBounds, multiplicity_bounds

from sysmlc.errors import UnsupportedConstructError


def require_single_occurrence(feature: syside.Feature) -> None:
    """Require the intersection of modeled multiplicity ranges to be [1]."""
    ranges: list[MultiplicityBounds] = []
    pending = [feature]
    seen: set[syside.Feature] = set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        declared = current.declared_multiplicity
        if declared is not None:
            bounds = multiplicity_bounds(current)
            if bounds is None or any(
                not expr.is_model_level_evaluable
                for expr in declared.bounds
                if expr is not None
            ):
                raise UnsupportedConstructError(
                    "multiplicity requires model-level constant bounds",
                    node=current,
                )
            ranges.append(bounds)
        # Implied links to the library classify even an unannotated parameter.
        for relation in current.owned_subsettings.collect():
            parent = relation.subsetted_feature
            if parent is not None and (
                not relation.is_implied or not parent.is_library_element
            ):
                pending.append(parent)
    if ranges and (
        max(r.lower for r in ranges) != 1 or min(r.upper for r in ranges) != 1
    ):
        raise UnsupportedConstructError(
            "effective multiplicity must be [1]", node=feature
        )
