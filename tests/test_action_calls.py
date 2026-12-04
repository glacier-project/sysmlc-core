from pathlib import Path

import pytest
import syside

from sysmlc.codegen.python import PythonCodeGen
from sysmlc.errors import UnsupportedConstructError
from sysmlc.semantics.statemachine.action_calls import Write, action_steps
from sysmlc.semantics.statemachine.interface import machine_interface
from sysmlc.sysml.loading import load_model
from sysmlc.sysml.queries import resolve


@pytest.mark.parametrize(
    ("definition", "message"),
    [
        ("accept Signal;", "resumable"),
        ("accept after 1 [SI::s];", "resumable"),
        ("perform action again : Work;", "recursive"),
        ("action a; action b; first a then b; first b then a;", "acyclic"),
        ("action a[*];", "multiplicity"),
        (
            "first start; then fork; then a; then b; action a; action b;",
            "branching",
        ),
    ],
)
def test_ongoing_or_multiple_activations_are_diagnosed(
    tmp_path: Path, definition: str, message: str
) -> None:
    (tmp_path / "model.sysml").write_text(f"""
        package Boundary {{
            item def Signal;
            action def Work {{ {definition} }}
            state def Machine {{
                entry; then activeState;
                state activeState {{ do action run : Work; }}
                state interrupted;
                transition first activeState accept Signal then interrupted;
            }}
        }}
    """)
    model = load_model(tmp_path)
    with pytest.raises(UnsupportedConstructError, match=message):
        machine_interface(model, "Boundary::Machine")


@pytest.mark.parametrize(
    ("declaration", "binding", "message"),
    [
        (
            "attribute a : Integer = 3;",
            "inout n = a;",
            "fixed caller value",
        ),
        (
            "attribute a : Integer := 3;",
            "inout n = a + 1;",
            "writable scalar",
        ),
    ],
)
def test_writeback_requires_writable_storage(
    tmp_path: Path, declaration: str, binding: str, message: str
) -> None:
    (tmp_path / "model.sysml").write_text(f"""
        package Binding {{
            private import ScalarValues::*;
            action def Work {{ inout n : Integer; assign n := 4; }}
            state def Machine {{
                {declaration}
                entry; then working;
                state working {{ entry action run : Work {{ {binding} }} }}
            }}
        }}
    """)
    model = load_model(tmp_path)
    with pytest.raises(UnsupportedConstructError, match=message):
        machine_interface(model, "Binding::Machine")


@pytest.mark.parametrize("multiplicity", ["[0..1]", "[2]"])
def test_enum_local_requires_one_value(
    tmp_path: Path, multiplicity: str
) -> None:
    (tmp_path / "model.sysml").write_text(f"""
        package Boundary {{
            enum def Mode {{ idle; active; }}
            action def Work {{ attribute selected : Mode{multiplicity}; }}
            state def Machine {{
                entry; then working;
                state working {{ entry action run : Work; }}
            }}
        }}
    """)
    model = load_model(tmp_path)
    with pytest.raises(UnsupportedConstructError, match="multiplicity"):
        machine_interface(model, "Boundary::Machine")


def _run_binding_entry(
    tmp_path: Path, storage: dict[str, int]
) -> dict[str, int]:
    machine = resolve(
        load_model(tmp_path), syside.StateDefinition, "Binding::Machine"
    )
    slot = machine.owned_states.collect()[0].entry_action
    generator = PythonCodeGen()
    for step in action_steps(slot):
        scoped = generator.for_action_step(step)
        if isinstance(step.operation, Write):
            code = scoped.render_action_write(step.operation)
        else:
            code = scoped.render_action(step.operation)
        exec(code, {}, storage)
    return storage


@pytest.mark.parametrize(("binding", "expected"), [("=", 8), (":=", 3)])
def test_input_read_after_nested_write(
    tmp_path: Path, binding: str, expected: int
) -> None:
    (tmp_path / "model.sysml").write_text(f"""
        package Binding {{
            private import ScalarValues::*;
            action def Scale {{
                in y : Integer;
                out result : Integer;
                assign result := 10 * y;
            }}
            state def Machine {{
                attribute n : Integer := 3;
                attribute beforeWrite : Integer;
                attribute afterWrite : Integer;
                attribute scaled : Integer;
                action mutate {{ assign n := 8; }}
                action observe {{
                    in x : Integer;
                    assign beforeWrite := x;
                    then perform mutate;
                    then assign afterWrite := x;
                    then perform action scale : Scale {{ in y = x + 1; }}
                    then assign scaled := scale.result;
                }}
                entry; then running;
                state running {{ entry observe {{ in x {binding} n; }} }}
            }}
        }}
    """)
    storage = _run_binding_entry(tmp_path, {"n": 3})
    assert storage["beforeWrite"] == 3
    assert storage["n"] == 8
    assert storage["afterWrite"] == expected
    assert storage["scaled"] == 10 * (expected + 1)


@pytest.mark.parametrize("cyclic", [False, True])
def test_bound_input_refers_to_later_declaration(
    tmp_path: Path, cyclic: bool
) -> None:
    later = "in y : Integer = x;" if cyclic else "attribute y : Integer := 3;"
    (tmp_path / "model.sysml").write_text(f"""
        package Binding {{
            private import ScalarValues::*;
            state def Machine {{
                attribute result : Integer;
                action observe {{
                    in x : Integer = y;
                    {later}
                    assign result := x;
                }}
                entry; then running;
                state running {{ entry observe; }}
            }}
        }}
    """)
    if cyclic:
        with pytest.raises(
            UnsupportedConstructError, match="cyclic action input binding"
        ):
            _run_binding_entry(tmp_path, {})
    else:
        assert _run_binding_entry(tmp_path, {})["result"] == 3


def test_unused_input_cannot_bind_future_output(tmp_path: Path) -> None:
    (tmp_path / "model.sysml").write_text("""
        package Binding {
            private import ScalarValues::*;
            action def Produce { out y : Integer; assign y := 8; }
            action def Ignore { in x : Integer; }
            state def Machine {
                entry; then running;
                state running {
                    entry action {
                        perform action sink : Ignore { in x = 1 + make.y; }
                        then perform action make : Produce;
                    }
                }
            }
        }
    """)
    model = load_model(tmp_path)
    with pytest.raises(
        UnsupportedConstructError, match="output is unavailable"
    ):
        machine_interface(model, "Binding::Machine")


@pytest.mark.parametrize("direction", ["out", "inout"])
def test_bound_output_shares_storage_until_call_completion(
    tmp_path: Path, direction: str
) -> None:
    (tmp_path / "model.sysml").write_text(
        f"""
        package Binding {{
            private import ScalarValues::*;
            state def Machine {{
                attribute n : Integer := 3;
                attribute observed : Integer;
                attribute viaParameter : Integer;
                attribute completed : Integer;
                action change {{
                    {direction} x : Integer;
                    assign x := 8;
                    then assign observed := n;
                    then assign n := 11;
                    then assign viaParameter := x;
                }}
                entry; then activeState;
                state activeState {{
                    entry action {{
                        perform change {{ {direction} x = n; }}
                        then assign n := 90;
                        then assign completed := change.x;
                    }}
                }}
            }}
        }}
    """
    )
    values = _run_binding_entry(tmp_path, {"n": 3})
    assert values["observed"] == 8
    assert values["viaParameter"] == 11
    assert values["completed"] == 11
    assert values["n"] == 90


def test_bound_output_requires_a_write_before_completion(
    tmp_path: Path,
) -> None:
    (tmp_path / "model.sysml").write_text("""
        package Binding {
            private import ScalarValues::*;
            action def Empty { out x : Integer; }
            state def Machine {
                attribute n : Integer := 3;
                entry; then activeState;
                state activeState { entry action run : Empty { out x = n; } }
            }
        }
    """)
    with pytest.raises(
        UnsupportedConstructError, match="uninitialized at completion"
    ):
        _run_binding_entry(tmp_path, {"n": 3})
