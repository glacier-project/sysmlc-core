from __future__ import annotations

import syside

from sysmlc.errors import UnsupportedConstructError
from sysmlc.semantics.statemachine.facts import StateKind


def substates(
    container: syside.StateDefinition | syside.StateUsage,
) -> list[syside.StateUsage]:
    """Return the immediate substates of a state container.

    A ``StateDefinition`` exposes them as ``owned_states``, while a composite
    ``StateUsage`` exposes them as ``nested_states``.
    """
    if isinstance(container, syside.StateDefinition):
        return container.owned_states.collect()
    return container.nested_states.collect()


def state_path(state_def: syside.StateDefinition, state: syside.Feature) -> str:
    """Return a state's path relative to the state definition.

    The path is the state's qualified name with the state definition's own
    qualified name stripped off.
    """
    prefix = f"{state_def.qualified_name}::"
    return str(state.qualified_name).removeprefix(prefix)


def state_kind(
    container: syside.StateDefinition | syside.StateUsage,
    children: list[syside.StateUsage] | None = None,
) -> StateKind:
    """Classify a state container as COMPOSITE, PARALLEL, or LEAF.

    Never returns FINAL: final (``done``) states are synthesized by a backend,
    not read from the source.

    Args:
        container: State definition or usage to classify.
        children: Immediate substates in declaration order, if already read.
    """
    if container.is_parallel:
        return StateKind.PARALLEL
    if children is None:
        children = substates(container)
    if children:
        return StateKind.COMPOSITE
    return StateKind.LEAF


def is_done_target(feature_target: syside.Feature) -> bool:
    """Whether a transition target is the standard-library ``done``."""
    return str(feature_target.qualified_name) == "States::StateAction::done"


def is_initial_source(
    entry: syside.ActionUsage | None,
    source: syside.Feature | None,
) -> bool:
    """Whether a route starts at the entry action or the standard start."""
    return source is not None and (
        source == entry
        or str(source.qualified_name) == "States::StateAction::start"
    )


def _target_state(
    succession: syside.SuccessionAsUsage,
) -> syside.StateUsage | None:
    """Return the first StateUsage target of a succession, if any."""
    for target_feature in succession.target_features.collect():
        target = target_feature.feature_target
        if isinstance(target, syside.StateUsage):
            return target
    return None


def declared_initial(
    container: syside.StateDefinition | syside.StateUsage,
    *,
    check_all_routes: bool = False,
) -> syside.StateUsage | None:
    """Find a direct initial target, checking effective routes for fallback.

    Args:
        container: State whose initial substate is required.
        check_all_routes: Reject inherited, conditional or competing initial
            routes before choosing a first-child default.

    Raises:
        UnsupportedConstructError: If an explicit target is not a direct
            substate or a checked route cannot be lowered.
    """
    initial = None
    features = (
        container.features if check_all_routes else container.owned_features
    )
    for feature in features.collect():
        if isinstance(feature, syside.SuccessionAsUsage):
            source = feature.source_feature
        elif check_all_routes and isinstance(feature, syside.TransitionUsage):
            source = feature.source
        else:
            continue
        owner = feature.owning_type
        if not isinstance(owner, (syside.StateUsage, syside.StateDefinition)):
            continue
        if not is_initial_source(owner.entry_action, source):
            continue
        target = (
            _target_state(feature)
            if owner == container
            and isinstance(feature, syside.SuccessionAsUsage)
            else None
        )
        if target is None or (initial is not None and target != initial):
            if check_all_routes:
                raise UnsupportedConstructError(
                    "Unsupported explicit initial route", node=feature
                )
            continue
        if target.owner != container:
            raise UnsupportedConstructError(
                f"Initial target {target.qualified_name} is not a direct "
                f"substate of {container.qualified_name}. Only direct "
                "initial substates are supported."
            )
        if not check_all_routes:
            return target
        initial = target
    return initial


def resolve_initial(
    container: syside.StateDefinition | syside.StateUsage,
    *,
    default_first_substate: bool = False,
    children: list[syside.StateUsage] | None = None,
) -> syside.StateUsage:
    """Select a declared initial state or an opted-in nested default.

    Args:
        container: State whose initial substate is required.
        default_first_substate: Use the first declared child of a sequential
            state usage when no initial route is modeled.
        children: Immediate substates in declaration order, if already read.

    Raises:
        UnsupportedConstructError: If an explicit route cannot be lowered.
        ValueError: If no initial state can be selected.
    """
    allow_fallback = (
        default_first_substate
        and isinstance(container, syside.StateUsage)
        and not container.is_parallel
    )
    target = declared_initial(container, check_all_routes=allow_fallback)
    if target is not None:
        return target
    if allow_fallback:
        if children is None:
            children = substates(container)
        if children:
            return children[0]
    raise ValueError(f"No initial state for {container.qualified_name}")
