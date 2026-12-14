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

import inspect
import json
import re
import threading
import types
from dataclasses import dataclass, fields as dataclass_fields, is_dataclass
from typing import (
    Annotated,
    Any,
    Callable,
    ClassVar,
    Iterable,
    Protocol,
    Sequence,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    runtime_checkable,
)


def _import_pydantic() -> Any | None:
    try:
        import pydantic  # type: ignore[import-not-found]
    except ImportError:
        return None
    if not hasattr(pydantic, "BaseModel") or not hasattr(pydantic, "TypeAdapter"):
        return None
    return pydantic


def _is_pydantic_model_class(cls: Any) -> bool:
    pydantic = _import_pydantic()
    if pydantic is None or not isinstance(cls, type):
        return False
    try:
        return issubclass(cls, pydantic.BaseModel)
    except TypeError:
        return False


def _is_pydantic_model_instance(obj: Any) -> bool:
    pydantic = _import_pydantic()
    if pydantic is None or isinstance(obj, type):
        return False
    return isinstance(obj, pydantic.BaseModel)


def _is_classvar_annotation(annotation: Any) -> bool:
    if annotation is ClassVar or get_origin(annotation) is ClassVar:
        return True
    if isinstance(annotation, str):
        stripped = annotation.strip()
        return stripped == "ClassVar" or stripped.startswith(("ClassVar[", "typing.ClassVar["))
    return False


def _resolve_model_annotations(cls: type[Any]) -> dict[str, Any]:
    """Return non-private field type annotations for a model class."""
    try:
        hints = get_type_hints(cls, include_extras=True)
        resolved: dict[str, Any] = {}
        for name, tp in hints.items():
            if name.startswith("_") or _is_classvar_annotation(tp):
                continue
            resolved[name] = tp
        if resolved or not getattr(cls, "__annotations__", None):
            return resolved
    except (NameError, TypeError, AttributeError):
        pass

    raw: dict[str, Any] = {}
    for base in reversed(cls.__mro__):
        if base in (object, Protocol) or base.__name__ == "KorModel" or base.__module__ == "typing":
            continue
        anns = base.__dict__.get("__annotations__", {})
        for name, tp in anns.items():
            if name.startswith("_") or _is_classvar_annotation(tp):
                continue
            raw[name] = tp
    return raw


def _validate_kor_columns(raw_cols: Any) -> list[str]:
    if isinstance(raw_cols, (str, bytes, bytearray)):
        raise TypeError("__kor_columns__ must be a sequence of column name strings, not a string.")
    try:
        cols = list(raw_cols)
    except TypeError as exc:
        raise TypeError("__kor_columns__ must be a sequence of column name strings.") from exc
    if not cols:
        raise ValueError("__kor_columns__ must not be empty.")
    seen: set[str] = set()
    for col in cols:
        if not isinstance(col, str) or not col:
            raise ValueError("Every entry in __kor_columns__ must be a non-empty string.")
        if col in seen:
            raise ValueError(f"Duplicate column name {col!r} in __kor_columns__.")
        seen.add(col)
    return cols


def kor_column_names(model_type: type[Any]) -> list[str]:
    """Return ordered field/column names for a KorModel dataclass, plain class, or Pydantic model."""
    if not isinstance(model_type, type):
        raise TypeError("model_type must be a class.")

    explicit = getattr(model_type, "__kor_columns__", None)
    if explicit is not None:
        return _validate_kor_columns(explicit)

    if is_dataclass(model_type):
        return [f.name for f in dataclass_fields(model_type)]

    if _is_pydantic_model_class(model_type):
        return list(model_type.model_fields.keys())

    return list(_resolve_model_annotations(model_type).keys())


def _serialize_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if _is_pydantic_model_instance(value):
        return value.model_dump()
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _serialize_value(getattr(value, f.name)) for f in dataclass_fields(value)}
    if isinstance(value, KorModel) and not isinstance(value, type):
        return value.to_dict()
    if isinstance(value, (list, tuple)):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _serialize_value(v) for k, v in value.items()}
    return value


def _unwrap_type(annotation: Any) -> Any:
    if isinstance(annotation, str):
        text = annotation.strip()
        if text.startswith(("Annotated[", "typing.Annotated[")) and text.endswith("]"):
            inner = text[text.find("[") + 1 : -1]
            text = inner.split(",", 1)[0].strip()
        if text.startswith(("Optional[", "typing.Optional[")) and text.endswith("]"):
            text = text[text.find("[") + 1 : -1].strip()
        if "|" in text:
            parts = [p.strip() for p in text.split("|") if p.strip() not in ("None", "NoneType")]
            if len(parts) == 1:
                text = parts[0]
            else:
                return annotation
        primitives = {
            "bool": bool,
            "int": int,
            "float": float,
            "str": str,
            "bytes": bytes,
        }
        return primitives.get(text, annotation)

    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        return _unwrap_type(args[0]) if args else annotation
    if origin in (Union, types.UnionType):
        non_none = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(non_none) == 1:
            return _unwrap_type(non_none[0])
    return annotation


def _infer_index_type(annotation: Any) -> str | None:
    tp = _unwrap_type(annotation)
    if tp is bool:
        return "hash"
    if tp in (int, float):
        return "ordered"
    if isinstance(tp, type):
        if issubclass(tp, bool):
            return "hash"
        if issubclass(tp, (int, float)):
            return "ordered"
        if issubclass(tp, str):
            return "hash"
    return None


def _deserialize_nested(value: Any, annotation: Any) -> Any:
    if value is None or annotation is None:
        return value
    target = _unwrap_type(annotation)
    if isinstance(target, type) and isinstance(value, dict):
        if _is_pydantic_model_class(target):
            return target.model_validate(value)
        if target is not dict and callable(getattr(target, "from_dict", None)):
            return target.from_dict(value)
    return value


def _validate_basic_types(cls: type[Any], payload: dict[str, Any]) -> None:
    annotations = _resolve_model_annotations(cls)
    for field_name, annotation in annotations.items():
        if field_name not in payload:
            continue
        val = payload[field_name]
        if val is None:
            origin = get_origin(annotation)
            if origin in (Union, types.UnionType) and type(None) in get_args(annotation):
                continue
            if isinstance(annotation, str) and ("None" in annotation or "Optional" in annotation):
                continue
        expected = _unwrap_type(annotation)
        if not isinstance(expected, type):
            continue
        if expected is bool:
            if not isinstance(val, bool):
                raise TypeError(f"Field '{field_name}' expected bool, got {type(val).__name__}.")
        elif expected is int:
            if not isinstance(val, int) or isinstance(val, bool):
                raise TypeError(f"Field '{field_name}' expected int, got {type(val).__name__}.")
        elif expected is float:
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                raise TypeError(f"Field '{field_name}' expected float, got {type(val).__name__}.")
        elif expected is str:
            if not isinstance(val, str):
                raise TypeError(f"Field '{field_name}' expected str, got {type(val).__name__}.")


def validate_model_data(
    model_type: type[Any],
    data: dict[str, Any],
    *,
    validate: bool | None = None,
) -> dict[str, Any]:
    """Optionally validate a serialized dict using Pydantic v2 when available."""
    if not isinstance(data, dict):
        raise TypeError("Model payload must be a dict.")
    if validate is False:
        return data

    if _is_pydantic_model_class(model_type):
        validated = model_type.model_validate(data)
        return validated.model_dump()

    explicit_opt_in = bool(getattr(model_type, "__kor_validate__", False))
    pydantic = _import_pydantic()
    if pydantic is not None:
        adapter = None
        try:
            adapter = pydantic.TypeAdapter(model_type)
        except Exception:
            if validate or explicit_opt_in:
                _validate_basic_types(model_type, data)
            return data
        adapter.validate_python(data)
        return data

    if validate or explicit_opt_in:
        _validate_basic_types(model_type, data)
    return data


def model_to_dict(model: Any, *, validate: bool | None = None) -> dict[str, Any]:
    """Serialize any KorModel or Pydantic BaseModel instance to a plain string-keyed dict."""
    if _is_pydantic_model_instance(model):
        document = model.model_dump()
        if validate is not False:
            type(model).model_validate(document)
        return document
    if not isinstance(model, KorModel) or isinstance(model, type):
        raise TypeError("model must implement KorModel or inherit pydantic.BaseModel.")
    document = model.to_dict()
    if not isinstance(document, dict) or any(not isinstance(field, str) for field in document):
        raise TypeError("KorModel.to_dict() must return a string-keyed dict.")
    return validate_model_data(type(model), document, validate=validate)


def model_from_dict(
    model_type: type[ModelT],
    document: dict[str, Any],
    *,
    validate: bool | None = None,
) -> ModelT:
    """Deserialize and optionally validate a dict into an instance of model_type."""
    if not isinstance(model_type, type):
        raise TypeError("model_type must be a class.")
    if not isinstance(document, dict):
        raise TypeError("Stored value is not a mapping and cannot be decoded into model_type.")

    if _is_pydantic_model_class(model_type):
        return model_type.model_validate(document)

    if not callable(getattr(model_type, "from_dict", None)):
        raise TypeError("model_type must implement KorModel.from_dict() or inherit pydantic.BaseModel.")

    validated = validate_model_data(model_type, document, validate=validate)
    model = model_type.from_dict(validated)
    if not isinstance(model, model_type):
        raise TypeError("KorModel.from_dict() must return an instance of model_type.")
    return model


def model_to_columns(
    model: Any,
    *,
    expected_columns: int | None = None,
    validate: bool | None = None,
) -> list[Any]:
    """Serialize a KorModel or Pydantic BaseModel into positional fixed-column slots."""
    model_type = type(model)
    cols = kor_column_names(model_type)
    if not cols:
        raise ValueError(f"Model {model_type.__name__} defines no columns or annotated fields.")
    explicit = getattr(model_type, "__kor_columns__", None) is not None
    if expected_columns is not None:
        if len(cols) > expected_columns or (explicit and len(cols) != expected_columns):
            raise ValueError(
                f"Model {model_type.__name__} defines {len(cols)} columns {cols!r}, "
                f"expected {expected_columns}."
            )
    doc = model_to_dict(model, validate=validate)
    row = [doc.get(col) for col in cols]
    if expected_columns is not None and len(row) < expected_columns:
        row.extend([None] * (expected_columns - len(row)))
    return row


def model_from_columns(
    model_type: type[ModelT],
    row: Sequence[Any],
    *,
    validate: bool | None = None,
) -> ModelT:
    """Deserialize positional fixed-column values into an instance of model_type."""
    if not isinstance(model_type, type):
        raise TypeError("model_type must be a class.")
    if not isinstance(row, (list, tuple)):
        raise TypeError("Stored fixed-column value must be a list or tuple.")
    cols = kor_column_names(model_type)
    if not cols:
        raise ValueError(f"Model {model_type.__name__} defines no columns or annotated fields.")
    doc = {col: row[idx] if idx < len(row) else None for idx, col in enumerate(cols)}
    return model_from_dict(model_type, doc, validate=validate)


def kor_inferred_indexes(
    model_type: type[Any],
    *,
    columns_mode: bool = False,
    unique_fields: Iterable[str] = (),
    exclude: Iterable[str] = (),
) -> list[tuple[str, str, str, bool]]:
    """Infer secondary index specs ``(name, target_field, index_type, unique)`` from annotations.

    ``int``/``float`` (including Optional variants) map to ``"ordered"``;
    ``str``/``bool`` map to ``"hash"``.
    In ``columns_mode=True``, field targets map to positional ``"c1"``, ``"c2"``, ... aliases.
    """
    if not isinstance(model_type, type):
        raise TypeError("model_type must be a class.")
    unique_set = set(unique_fields)
    exclude_set = set(exclude)
    annotations = _resolve_model_annotations(model_type)
    col_names = kor_column_names(model_type)
    if not col_names:
        col_names = list(annotations.keys())

    specs: list[tuple[str, str, str, bool]] = []
    prefix = model_type.__name__.lower()
    for idx, field_name in enumerate(col_names):
        if field_name in exclude_set:
            continue
        ann = annotations.get(field_name)
        if ann is None and _is_pydantic_model_class(model_type):
            field_info = model_type.model_fields.get(field_name)
            ann = field_info.annotation if field_info is not None else None
        index_type = _infer_index_type(ann)
        if index_type is None:
            continue
        target_field = f"c{idx + 1}" if columns_mode else field_name
        index_name = f"{prefix}_{field_name}_idx"
        specs.append((index_name, target_field, index_type, field_name in unique_set))
    return specs


@runtime_checkable
class KorModel(Protocol):
    """Protocol and optional base class for type-safe Kor models.

    Classes can either inherit ``KorModel`` (for automatic ``to_dict``/``from_dict``
    and column mapping via ``__kor_columns__``) or implement ``to_dict()`` and
    ``from_dict()`` structurally without inheritance.
    """

    def to_dict(self) -> dict[str, Any]:
        if _is_pydantic_model_instance(self):
            return self.model_dump()
        if is_dataclass(self) and not isinstance(self, type):
            return {f.name: _serialize_value(getattr(self, f.name)) for f in dataclass_fields(self)}
        annotations = _resolve_model_annotations(type(self))
        if annotations:
            return {
                name: _serialize_value(getattr(self, name))
                for name in annotations
                if hasattr(self, name)
            }
        return {
            name: _serialize_value(val)
            for name, val in vars(self).items()
            if not name.startswith("_")
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> Any:
        if not isinstance(value, dict):
            raise TypeError("KorModel.from_dict() requires a dict.")
        if _is_pydantic_model_class(cls):
            return cls.model_validate(value)

        annotations = _resolve_model_annotations(cls)
        if is_dataclass(cls):
            kwargs: dict[str, Any] = {}
            post_fields: list[tuple[str, Any]] = []
            for f in dataclass_fields(cls):
                if f.name not in value:
                    continue
                decoded = _deserialize_nested(value[f.name], annotations.get(f.name, f.type))
                if f.init:
                    kwargs[f.name] = decoded
                else:
                    post_fields.append((f.name, decoded))
            instance = cls(**kwargs)
            for fname, fval in post_fields:
                setattr(instance, fname, fval)
            return instance

        try:
            sig = inspect.signature(cls.__init__)
        except (TypeError, ValueError):
            sig = None

        if sig is not None:
            params = list(sig.parameters.values())[1:]  # skip self
            accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            if accepts_varkw:
                decoded = {
                    k: _deserialize_nested(v, annotations.get(k))
                    for k, v in value.items()
                }
                return cls(**decoded)
            init_kwargs: dict[str, Any] = {}
            for param in params:
                if param.name in value and param.kind in (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.KEYWORD_ONLY,
                ):
                    init_kwargs[param.name] = _deserialize_nested(
                        value[param.name], annotations.get(param.name)
                    )
            if init_kwargs or not params:
                instance = cls(**init_kwargs)
                for k, v in value.items():
                    if k not in init_kwargs and k in annotations:
                        setattr(instance, k, _deserialize_nested(v, annotations.get(k)))
                return instance

        instance = cls.__new__(cls)
        for k, v in value.items():
            setattr(instance, k, _deserialize_nested(v, annotations.get(k)))
        return instance


ModelT = TypeVar("ModelT")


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
