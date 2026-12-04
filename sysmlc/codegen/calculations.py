"""Emit scalar SysML calculations with lexical parameters in Python or C."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import override

import syside

from sysmlc.codegen.expression import ExpressionCodeGen
from sysmlc.errors import UnsupportedConstructError
from sysmlc.semantics import calculations as calc
from sysmlc.sysml.quantities import QuantityProbe
from sysmlc.sysml.queries import in_scope


@dataclass(frozen=True)
class CalculationHelper:
    """One definition and the lexical values supplied by each call site."""

    symbol: str
    source: str
    captures: tuple[syside.Expression, ...]


type CalculationHelpers = dict[calc.Calculation, CalculationHelper]


@dataclass
class _Frame:
    owner: calc.Calculation
    names: dict[syside.Feature, str]
    in_branch: bool = False
    captures: dict[syside.Feature, syside.Expression] = field(
        default_factory=dict
    )
    locals: list[tuple[syside.Feature, str, str]] = field(default_factory=list)


@lru_cache(maxsize=128)
def _unit_scale(qualified_name: str) -> float:
    """Use Syside's SI conversion on a unit magnitude in a library unit."""
    probe = QuantityProbe(qualified_name, [("unit", f"1 [{qualified_name}]")])
    value = probe.quantity("unit")
    return value.si


class CalculationCodeGen(ExpressionCodeGen):
    """Opt in to native calculation lowering while retaining backend call hooks."""

    def bind_calculations(self, helpers: CalculationHelpers) -> None:
        """Share emitted definitions and start rendering in the caller's scope."""
        self._helpers = helpers
        self._frame: _Frame | None = None
        self._calculating: set[syside.Element] = set()

    @property
    def external_calculations(self) -> frozenset[str]:
        """Names whose explicit implementations prevent native constant folding."""
        return frozenset().union(*self._external_symbols.values())

    @override
    def _emit(self, expr: syside.Expression, parent_precedence: int = 0) -> str:
        if isinstance(expr, syside.FeatureChainExpression):
            field = calc.active_state_attribute(expr)
            if field is not None:
                frame = self._frame
                if frame is not None:
                    if not isinstance(frame.owner, syside.CalculationUsage):
                        raise UnsupportedConstructError(
                            "native calculation reads an unbound state feature",
                            node=field,
                        )
                    return self._capture(frame, field, expr)
                return self._state_attribute(field)
            usage = calc.result_usage(expr)
            if usage is not None:
                # A finite action can supply the result captured by an earlier step.
                captured = self.action_local(expr)
                if captured is not None:
                    return captured
                calc.require_declarative_usage(usage)
                if expr in self._calculating:
                    raise UnsupportedConstructError(
                        "cyclic calculation usage", node=usage
                    )
                self._calculating.add(expr)
                try:
                    return self.render_calculation_usage(usage)
                finally:
                    self._calculating.remove(expr)
        if isinstance(expr, syside.FeatureReferenceExpression):
            value = self._calculation_reference(expr, parent_precedence)
            if value is not None:
                return value
        if isinstance(expr, syside.OperatorExpression):
            if expr.operator in {
                syside.Operator.If,
                syside.Operator.Or,
                syside.Operator.LogicalOr,
                syside.Operator.And,
                syside.Operator.LogicalAnd,
            }:
                frame = self._frame
                previous = frame.in_branch if frame is not None else False
                if frame is not None:
                    frame.in_branch = True
                try:
                    if expr.operator != syside.Operator.If:
                        return super()._emit(expr, parent_precedence)
                    condition, yes, no = map(
                        self._emit, expr.operands.collect()
                    )
                    return self._conditional_template.format(
                        condition=condition, yes=yes, no=no
                    )
                finally:
                    if frame is not None:
                        frame.in_branch = previous
            if expr.operator == syside.Operator.Quantity:
                magnitude, unit = expr.operands.collect()
                if not isinstance(unit, syside.FeatureReferenceExpression) or (
                    unit.referent is None
                    or not unit.referent.is_library_element
                    or not any(
                        t.specializes(
                            ("MeasurementReferences", "MeasurementUnit")
                        )
                        for t in unit.referent.types.collect()
                    )
                ):
                    raise UnsupportedConstructError(
                        "runtime quantity needs a resolved library unit",
                        node=unit,
                    )
                scale = _unit_scale(str(unit.referent.qualified_name))
                return f"(({self._emit(magnitude)}) * {scale!r})"
        elif isinstance(expr, syside.InvocationExpression):
            if isinstance(expr.function, syside.CalculationDefinition) and (
                not expr.function.is_library_element
                or isinstance(expr.instantiated_type, syside.CalculationUsage)
            ):
                return self._calculation_call(expr)
        return super()._emit(expr, parent_precedence)

    def _calculation_reference(
        self, expr: syside.FeatureReferenceExpression, parent_precedence: int
    ) -> str | None:
        """Resolve lexical references before falling through to machine storage."""
        ref = expr.referent
        if isinstance(ref, syside.CalculationUsage):
            raise UnsupportedConstructError(
                "a calculation usage denotes an occurrence; select its result parameter",
                node=expr,
            )
        if isinstance(ref, syside.Expression):
            return self._bound_expression(ref, ref, parent_precedence)
        if ref is not None:
            frame = self._frame
            if frame is not None:
                member = calc.effective_member(frame.owner, ref)
                if member is not None:
                    ref = member
                if ref in frame.names:
                    return frame.names[ref]
            value = calc.package_value(ref)
            if (
                value is None
                and isinstance(ref.owning_type, syside.CalculationUsage)
                and (frame is None or ref.owning_type != frame.owner)
            ):
                value = ref.feature_value_expression
            if value is not None:
                return self._bound_expression(ref, value, parent_precedence)
            if frame is not None:
                if (
                    ref in frame.owner.features.collect()
                    and ref.feature_value_expression is not None
                ):
                    if frame.in_branch:
                        # A partial expression must execute only on its selected branch.
                        return self._bound_expression(
                            ref,
                            ref.feature_value_expression,
                            parent_precedence,
                        )
                    value_code = self._bound_expression(
                        ref, ref.feature_value_expression, 0
                    )
                    name = self._private_name(f"v{len(frame.locals)}")
                    frame.names[ref] = name
                    frame.locals.append((ref, name, value_code))
                    return name
                if isinstance(
                    frame.owner, syside.CalculationUsage
                ) and in_scope(frame.owner, ref.owning_type):
                    return self._capture(frame, ref, expr)
                raise UnsupportedConstructError(
                    "native calculation reads an unbound feature; pass it as an input",
                    node=ref,
                )
            if isinstance(ref.owning_type, syside.CalculationDefinition):
                raise UnsupportedConstructError(
                    "a calculation default depending on another formal requires an explicit argument",
                    node=ref,
                )
        return None

    def _capture(
        self, frame: _Frame, feature: syside.Feature, expr: syside.Expression
    ) -> str:
        if feature not in frame.captures:
            frame.names[feature] = self._private_name(f"c{len(frame.captures)}")
            frame.captures[feature] = expr
        return frame.names[feature]

    def _state_attribute(self, field: syside.AttributeUsage) -> str:
        """Read a resolved active state attribute in a flat machine context."""
        assert field.name is not None
        return field.name

    def _bound_expression(
        self, feature: syside.Feature, value: syside.Expression, precedence: int
    ) -> str:
        if feature in self._calculating:
            raise UnsupportedConstructError(
                "cyclic calculation binding", node=feature
            )
        self._calculating.add(feature)
        try:
            return self._emit(value, precedence)
        finally:
            self._calculating.remove(feature)

    @override
    def render_calculation_usage(self, usage: syside.CalculationUsage) -> str:
        """Evaluate the usage's bound inputs in the current activation."""
        return self._calculation_call(usage)

    def _calculation_call(self, call: calc.Call) -> str:
        if (
            isinstance(call.function, syside.CalculationDefinition)
            and call.function.name in self.external_calculations
        ):
            return self._emit_invocation(call)
        function = calc.implementation(call)
        assert function is not None
        if isinstance(call, syside.CalculationUsage):
            calc.validate_body(call)
        body = calc.result_expression(function)
        if body is None:
            return self._emit_invocation(call)
        calc.validate_body(function)
        arguments = [self._emit(arg) for arg in calc.arguments(call, function)]
        helper = self._helpers.get(function)
        if helper is None:
            helper = self._build_helper(function, body)
            self._helpers[function] = helper
        arguments.extend(self._emit(ref) for ref in helper.captures)
        return f"{helper.symbol}({', '.join(arguments)})"

    def _build_helper(
        self, function: calc.Calculation, body: syside.Expression
    ) -> CalculationHelper:
        if function in self._calculating:
            raise UnsupportedConstructError(
                f"recursive runtime calculation {function.qualified_name!s} has no bounded call depth",
                node=function,
            )
        self._calculating.add(function)
        params = {
            p: self._private_name(f"p{i}")
            for i, p in enumerate(function.inputs.collect())
        }
        frame = _Frame(function, params.copy())
        previous, self._frame = self._frame, frame
        try:
            result = self._emit(body)
        finally:
            self._frame = previous
            self._calculating.remove(function)
        symbol = self._private_name(f"_sysmlc_calc_{len(self._helpers)}")
        params.update((p, frame.names[p]) for p in frame.captures)
        source = self._define_calculation(
            function, symbol, params, frame.locals, result
        )
        return CalculationHelper(symbol, source, tuple(frame.captures.values()))

    def _private_name(self, name: str) -> str:
        while name in self.external_calculations:
            name += "_"
        return name
