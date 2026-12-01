# Copyright 2026 Pravanjan Roy (kingmon6996)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from typing import Any, Callable, Protocol, TypeVar, runtime_checkable


@runtime_checkable
class KorModel(Protocol):
    def to_dict(self) -> dict[str, Any]: ...

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> KorModel: ...


ModelT = TypeVar("ModelT", bound=KorModel)


class Filter(Protocol):
    def matches(self, value: Any) -> bool: ...


_COL_NAME_RE = re.compile(r"^(?:c|col|column)([1-9]\d*)$", re.IGNORECASE)


def parse_column_index(col: str) -> int | None:
    """Parse 1-based column aliases ('c1', 'col2', 'column3') into 0-based index."""
    match = _COL_NAME_RE.match(col)
    if match is None:
        return None
    return int(match.group(1)) - 1


def _field_value(value: Any, field: str) -> tuple[bool, Any]:
    if not isinstance(field, str) or not field:
        raise TypeError("Filter fields must be non-empty strings.")
    if isinstance(value, dict):
        return field in value, value.get(field)
    if isinstance(value, (list, tuple)):
        col_idx = parse_column_index(field)
        if col_idx is not None and 0 <= col_idx < len(value):
            return True, value[col_idx]
    return False, None


@dataclass(frozen=True)
class Eq:
    field: str
    value: Any

    def __post_init__(self) -> None:
        _field_value({}, self.field)

    def matches(self, value: Any) -> bool:
        present, actual = _field_value(value, self.field)
        return present and type(actual) is type(self.value) and actual == self.value


@dataclass(frozen=True)
class Range:
    field: str
    minimum: Any = None
    maximum: Any = None
    include_minimum: bool = True
    include_maximum: bool = True

    def __post_init__(self) -> None:
        _field_value({}, self.field)
        if self.minimum is None and self.maximum is None:
            raise ValueError("A range filter requires a minimum or maximum.")
        if not isinstance(self.include_minimum, bool) or not isinstance(self.include_maximum, bool):
            raise TypeError("Range inclusivity flags must be bool values.")
        bounds = [bound for bound in (self.minimum, self.maximum) if bound is not None]
        if any(isinstance(bound, bool) or not isinstance(bound, (int, float, str)) for bound in bounds):
            raise TypeError("Range bounds must be numbers or strings, excluding bool.")
        if len(bounds) == 2 and type(bounds[0]) is not type(bounds[1]):
            raise TypeError("Range bounds must have the same type.")
        if len(bounds) == 2 and bounds[0] > bounds[1]:
            raise ValueError("Range minimum must not exceed its maximum.")

    def matches(self, value: Any) -> bool:
        present, actual = _field_value(value, self.field)
        if not present or isinstance(actual, bool) or not isinstance(actual, (int, float, str)):
            return False
        bounds = [bound for bound in (self.minimum, self.maximum) if bound is not None]
        if any(type(actual) is not type(bound) for bound in bounds):
            return False
        if self.minimum is not None:
            if actual < self.minimum or (actual == self.minimum and not self.include_minimum):
                return False
        if self.maximum is not None:
            if actual > self.maximum or (actual == self.maximum and not self.include_maximum):
                return False
        return True


@dataclass(frozen=True)
class Exists:
    field: str
    expected: bool = True

    def __post_init__(self) -> None:
        _field_value({}, self.field)
        if not isinstance(self.expected, bool):
            raise TypeError("Exists expected must be a bool.")

    def matches(self, value: Any) -> bool:
        present, _ = _field_value(value, self.field)
        return present is self.expected


@dataclass(frozen=True)
class And:
    filters: tuple[Filter, ...]

    def __init__(self, *filters: Filter) -> None:
        if not filters:
            raise ValueError("And requires at least one filter.")
        object.__setattr__(self, "filters", filters)

    def matches(self, value: Any) -> bool:
        return all(item.matches(value) for item in self.filters)


@dataclass(frozen=True)
class Or:
    filters: tuple[Filter, ...]

    def __init__(self, *filters: Filter) -> None:
        if not filters:
            raise ValueError("Or requires at least one filter.")
        object.__setattr__(self, "filters", filters)

    def matches(self, value: Any) -> bool:
        return any(item.matches(value) for item in self.filters)


@dataclass(frozen=True)
class Not:
    filter: Filter

    def matches(self, value: Any) -> bool:
        return not self.filter.matches(value)


def _freeze_for_hash(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return ("list", tuple(_freeze_for_hash(item) for item in value))
    if isinstance(value, dict):
        return ("dict", tuple(sorted((str(k), _freeze_for_hash(v)) for k, v in value.items())))
    if isinstance(value, (bytes, bytearray)):
        return ("bytes", bytes(value))
    return (type(value).__qualname__, value)


def _filter_signature(flt: Any) -> tuple[Any, ...] | None:
    if isinstance(flt, Eq):
        return ("eq", flt.field, _freeze_for_hash(flt.value))
    if isinstance(flt, Range):
        return (
            "range",
            flt.field,
            _freeze_for_hash(flt.minimum),
            _freeze_for_hash(flt.maximum),
            flt.include_minimum,
            flt.include_maximum,
        )
    if isinstance(flt, Exists):
        return ("exists", flt.field, flt.expected)
    if isinstance(flt, And):
        children = tuple(_filter_signature(item) for item in flt.filters)
        if any(child is None for child in children):
            return None
        return ("and", children)
    if isinstance(flt, Or):
        children = tuple(_filter_signature(item) for item in flt.filters)
        if any(child is None for child in children):
            return None
        return ("or", children)
    if isinstance(flt, Not):
        child = _filter_signature(flt.filter)
        if child is None:
            return None
        return ("not", child)
    return None


def filter_to_ast(flt: Filter) -> dict[str, Any] | None:
    """Convert built-in Filter AST to a C++ QueryInstruction dict, or None for custom filters."""
    if isinstance(flt, Eq):
        return {"op": "eq", "field": flt.field, "value": flt.value}
    if isinstance(flt, Range):
        return {
            "op": "range",
            "field": flt.field,
            "minimum": flt.minimum,
            "maximum": flt.maximum,
            "include_minimum": flt.include_minimum,
            "include_maximum": flt.include_maximum,
        }
    if isinstance(flt, Exists):
        return {"op": "exists", "field": flt.field, "expected": flt.expected}
    if isinstance(flt, And):
        children = [filter_to_ast(item) for item in flt.filters]
        if any(child is None for child in children):
            return None
        return {"op": "and", "children": children}
    if isinstance(flt, Or):
        children = [filter_to_ast(item) for item in flt.filters]
        if any(child is None for child in children):
            return None
        return {"op": "or", "children": children}
    if isinstance(flt, Not):
        child = filter_to_ast(flt.filter)
        if child is None:
            return None
        return {"op": "not", "children": [child]}
    return None


def _compile_python_evaluator(flt: Filter) -> Callable[[Any], bool]:
    if isinstance(flt, Eq):
        field = flt.field
        target = flt.value
        target_type = type(target)
        col_idx = parse_column_index(field)

        def eval_eq(value: Any) -> bool:
            if isinstance(value, dict):
                if field not in value:
                    return False
                actual = value[field]
                return type(actual) is target_type and actual == target
            if col_idx is not None and isinstance(value, (list, tuple)) and col_idx < len(value):
                actual = value[col_idx]
                return type(actual) is target_type and actual == target
            return False

        return eval_eq

    if isinstance(flt, Exists):
        field = flt.field
        expected = flt.expected
        col_idx = parse_column_index(field)

        def eval_exists(value: Any) -> bool:
            if isinstance(value, dict):
                return (field in value) is expected
            if col_idx is not None and isinstance(value, (list, tuple)):
                return (col_idx < len(value)) is expected
            return False is expected

        return eval_exists

    if isinstance(flt, Range):
        field = flt.field
        minimum = flt.minimum
        maximum = flt.maximum
        inc_min = flt.include_minimum
        inc_max = flt.include_maximum
        anchor_type = type(minimum) if minimum is not None else type(maximum)
        col_idx = parse_column_index(field)

        def eval_range(value: Any) -> bool:
            if isinstance(value, dict):
                if field not in value:
                    return False
                actual = value[field]
            elif col_idx is not None and isinstance(value, (list, tuple)) and col_idx < len(value):
                actual = value[col_idx]
            else:
                return False
            if type(actual) is not anchor_type:
                return False
            if minimum is not None:
                if actual < minimum or (actual == minimum and not inc_min):
                    return False
            if maximum is not None:
                if actual > maximum or (actual == maximum and not inc_max):
                    return False
            return True

        return eval_range

    if isinstance(flt, And):
        subs = tuple(_compile_python_evaluator(child) for child in flt.filters)

        def eval_and(value: Any) -> bool:
            for fn in subs:
                if not fn(value):
                    return False
            return True

        return eval_and

    if isinstance(flt, Or):
        subs = tuple(_compile_python_evaluator(child) for child in flt.filters)

        def eval_or(value: Any) -> bool:
            for fn in subs:
                if fn(value):
                    return True
            return False

        return eval_or

    if isinstance(flt, Not):
        sub = _compile_python_evaluator(flt.filter)
        return lambda value: not sub(value)

    return flt.matches


@dataclass(frozen=True)
class CompiledFilter:
    plan_hash: int
    ast: dict[str, Any] | None
    matches: Callable[[Any], bool]


class PlanCache:
    """Thread-safe plan cache mapping filter-AST structural hashes to CompiledFilter."""

    MAX_SIZE = 4096

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: dict[tuple[Any, ...], CompiledFilter] = {}

    def get_or_compile(self, flt: Filter) -> CompiledFilter:
        sig = _filter_signature(flt)
        if sig is None:
            return CompiledFilter(plan_hash=0, ast=None, matches=flt.matches)
        with self._lock:
            cached = self._cache.get(sig)
            if cached is not None:
                return cached
        plan_hash = hash(sig) & ((1 << 63) - 1)
        ast = filter_to_ast(flt)
        evaluator = _compile_python_evaluator(flt)
        compiled = CompiledFilter(plan_hash=plan_hash, ast=ast, matches=evaluator)
        with self._lock:
            if len(self._cache) >= self.MAX_SIZE:
                self._cache.clear()
            return self._cache.setdefault(sig, compiled)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._cache)


_DEFAULT_PLAN_CACHE = PlanCache()


def compile_filter(flt: Filter) -> CompiledFilter:
    """Compile (or fetch from PlanCache) a Filter AST."""
    return _DEFAULT_PLAN_CACHE.get_or_compile(flt)


def _parse_json_path(path: str) -> list[str | int]:
    if not isinstance(path, str) or not path:
        raise ValueError("JSON path must be a non-empty string.")
    pos = 0
    if path.startswith("$"):
        pos = 1
        if pos == len(path):
            return []
        if path[pos] not in (".", "["):
            raise ValueError("JSON path after '$' must start with '.' or '['.")

    segments: list[str | int] = []
    while pos < len(path):
        ch = path[pos]
        if ch == ".":
            pos += 1
            start = pos
            while pos < len(path) and path[pos] not in (".", "["):
                pos += 1
            if pos == start:
                raise ValueError("JSON path has empty segment.")
            segments.append(path[start:pos])
        elif ch == "[":
            pos += 1
            if pos >= len(path):
                raise ValueError("JSON path has unclosed '['.")
            if path[pos] in ("'", '"'):
                quote = path[pos]
                pos += 1
                start = pos
                while pos < len(path) and path[pos] != quote:
                    pos += 1
                if pos >= len(path) or path[pos + 1 : pos + 2] != "]":
                    raise ValueError("JSON path has malformed quoted key.")
                segments.append(path[start:pos])
                pos += 2
            else:
                end = path.find("]", pos)
                if end == -1:
                    raise ValueError("JSON path has unclosed '['.")
                idx_str = path[pos:end]
                if not idx_str.isdigit():
                    raise ValueError("JSON path array index must be a non-negative integer.")
                segments.append(int(idx_str))
                pos = end + 1
        else:
            start = pos
            while pos < len(path) and path[pos] not in (".", "["):
                pos += 1
            segments.append(path[start:pos])
    return segments


def extract_json_path(root: Any, path: str) -> Any:
    """Extract a nested value using a JSONPath subset (e.g. '$.address.city')."""
    segments = _parse_json_path(path)
    cur = root
    for seg in segments:
        if isinstance(cur, str):
            stripped = cur.lstrip()
            if stripped.startswith(("{", "[")):
                try:
                    cur = json.loads(stripped)
                except ValueError:
                    return None
        if isinstance(seg, str):
            if isinstance(cur, dict) and seg in cur:
                cur = cur[seg]
            else:
                return None
        else:
            if isinstance(cur, (list, tuple)) and 0 <= seg < len(cur):
                cur = cur[seg]
            else:
                return None
    return cur
