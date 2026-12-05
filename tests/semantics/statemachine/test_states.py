from pathlib import Path

import pytest
import syside
from sysmlc_models.sm_examples import SM_EXAMPLES_DIR as SM_DIR

from sysmlc.errors import UnsupportedConstructError
from sysmlc.semantics.statemachine import states
from sysmlc.semantics.statemachine.facts import StateKind
from sysmlc.sysml.loading import load_model
from sysmlc.sysml.queries import resolve


def test_parallel_root_is_parallel_kind() -> None:
    model = load_model(SM_DIR / "sm09-parallel")
    machine = resolve(model, syside.StateDefinition, "SM09::MachineParallel")
    assert states.state_kind(machine) is StateKind.PARALLEL


def test_composite_and_leaf_kinds() -> None:
    model = load_model(SM_DIR / "sm08-nested-composite")
    machine = resolve(model, syside.StateDefinition, "SM08::MachineNested")
    assert states.state_kind(machine) is StateKind.COMPOSITE
    subs = {s.name: s for s in states.substates(machine)}
    assert states.state_kind(subs["running"]) is StateKind.COMPOSITE
    assert states.state_kind(subs["idle"]) is StateKind.LEAF


def test_state_path_strips_definition_prefix() -> None:
    model = load_model(SM_DIR / "sm08-nested-composite")
    machine = resolve(model, syside.StateDefinition, "SM08::MachineNested")
    running = next(s for s in states.substates(machine) if s.name == "running")
    assert states.state_path(machine, running) == "running"
    warming = next(s for s in states.substates(running) if s.name == "warming")
    assert states.state_path(machine, warming) == "running::warming"


def test_resolve_initial_returns_state_usage() -> None:
    model = load_model(SM_DIR / "sm08-nested-composite")
    machine = resolve(model, syside.StateDefinition, "SM08::MachineNested")
    initial = states.resolve_initial(machine)
    assert isinstance(initial, syside.StateUsage)
    assert initial.name == "idle"


def test_resolve_initial_does_not_treat_user_state_start_as_initial(
    tmp_path: Path,
) -> None:
    (tmp_path / "model.sysml").write_text(
        """
        package Test {
            state start;
            state def Machine {
                state idle;

                first Test::start then idle;
            }
        }
        """
    )
    model = load_model(tmp_path)
    machine = resolve(model, syside.StateDefinition, "Test::Machine")

    with pytest.raises(ValueError, match="No initial state for"):
        states.resolve_initial(machine)


@pytest.mark.parametrize("name", ["start", "done"])
def test_shadowed_state_boundary_is_rejected_upstream(
    tmp_path: Path, name: str
) -> None:
    (tmp_path / "model.sysml").write_text(
        f"package Test {{ state def Machine {{ state {name}; }} }}"
    )
    with pytest.raises(ValueError, match="namespace-distinguishability"):
        load_model(tmp_path)


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        ("", "zulu"),
        ("entry; then alpha;", "alpha"),
        ("entry; if false then zulu; if true then alpha;", None),
        ("entry; then done;", None),
        (
            "entry action select; then zulu; "
            "transition first select if true then alpha;",
            None,
        ),
    ],
)
def test_initial_route_precedes_first_child_fallback(
    tmp_path: Path, route: str, expected: str | None
) -> None:
    (tmp_path / "model.sysml").write_text(
        f"package P {{ state def M {{ state group {{ {route} "
        "state zulu; state alpha; } } }"
    )
    model = load_model(tmp_path)
    group = resolve(model, syside.StateUsage, "P::M::group")
    if expected is None:
        with pytest.raises(UnsupportedConstructError):
            states.resolve_initial(group, default_first_substate=True)
    else:
        assert (
            states.resolve_initial(group, default_first_substate=True).name
            == expected
        )


def test_initial_fallback_is_opt_in_and_nested_only(tmp_path: Path) -> None:
    (tmp_path / "model.sysml").write_text(
        "package P { state def M { state group { state child; } } }"
    )
    model = load_model(tmp_path)
    machine = resolve(model, syside.StateDefinition, "P::M")
    group = resolve(model, syside.StateUsage, "P::M::group")
    with pytest.raises(ValueError, match="No initial state"):
        states.resolve_initial(machine, default_first_substate=True)
    with pytest.raises(ValueError, match="No initial state"):
        states.resolve_initial(group)


def test_inherited_entry_route_is_not_replaced(tmp_path: Path) -> None:
    (tmp_path / "model.sysml").write_text(
        "package P { state def Base { entry; then b; state b; } "
        "state def M { state group : Base { state local; } } }"
    )
    model = load_model(tmp_path)
    group = resolve(model, syside.StateUsage, "P::M::group")
    with pytest.raises(UnsupportedConstructError, match="initial route"):
        states.resolve_initial(group, default_first_substate=True)
