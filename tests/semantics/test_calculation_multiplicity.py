import pytest
import syside

from sysmlc.errors import UnsupportedConstructError
from sysmlc.semantics.multiplicity import require_single_occurrence
from sysmlc.sysml.loading import load_model
from sysmlc.sysml.queries import resolve


@pytest.fixture(scope="module")
def calculations(tmp_path_factory: pytest.TempPathFactory) -> syside.Model:
    directory = tmp_path_factory.mktemp("multiplicity")
    (directory / "model.sysml").write_text("""
        library package SampleLibrary {
            private import ScalarValues::*;
            calc def LibraryPair { in x : Integer[2]; return y : Integer = 4; }
        }
        package Ranges {
            private import ScalarValues::*;
            calc def Pair {
                in x : Integer[2];
                return y : Integer = 4;
            }
            calc def FromLibrary :> SampleLibrary::LibraryPair { in redefines x : Integer; }
            calc def PairResult { return y : Integer[2] = 4; }
            calc def DerivedResult :> PairResult { return redefines y : Integer; }
            calc def Middle :> Pair { in redefines x : Integer; }
            calc def Derived :> Middle { in redefines x : Integer; }
            calc def Optional {
                in x : Integer[0..1];
                return y : Integer = 4;
            }
            calc def AtLeastOne { in other : Integer[1..*]; }
            calc def Intersect :> Optional, AtLeastOne {
                in x : Integer :>> Optional::x, AtLeastOne::other;
            }
            calc def Narrow :> Optional { in redefines x : Integer[1]; }
            calc def InheritOne :> Narrow { in redefines x : Integer; }
            calc def InheritOptional :> Optional { in redefines x : Integer; }
            calc def Conflict :> Pair { in redefines x : Integer[1]; }
            calc def Sized {
                in n : Integer default 1;
                in x : Integer[n];
                return y : Integer = 4;
            }
            calc def InheritSized :> Sized { in redefines x : Integer; }
        }
    """)
    return load_model(directory)


@pytest.mark.parametrize("name", ["Intersect", "Narrow", "InheritOne"])
def test_accepts_effective_scalar_range(
    calculations: syside.Model, name: str
) -> None:
    calculation = resolve(
        calculations, syside.CalculationDefinition, f"Ranges::{name}"
    )
    for parameter in calculation.inputs.collect():
        require_single_occurrence(parameter)


@pytest.mark.parametrize(
    "name",
    [
        "Derived",
        "DerivedResult",
        "FromLibrary",
        "InheritOptional",
        "Conflict",
        "InheritSized",
    ],
)
def test_rejects_non_scalar_or_dependent_range(
    calculations: syside.Model, name: str
) -> None:
    calculation = resolve(
        calculations, syside.CalculationDefinition, f"Ranges::{name}"
    )
    with pytest.raises(UnsupportedConstructError, match="multiplicity"):
        for parameter in [*calculation.inputs.collect(), calculation.result]:
            if parameter is not None:
                require_single_occurrence(parameter)
