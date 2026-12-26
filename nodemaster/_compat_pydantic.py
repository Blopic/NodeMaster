"""Thin Pydantic v1/v2 compatibility layer.

Desktop Windows builds run Pydantic v2 (>=2.10,<3) directly with zero overhead.
Android Chaquopy builds run Pydantic v1 (<2) where pydantic-core has no Android wheel.
"""

from __future__ import annotations

import datetime
import enum
import math
import types
from pathlib import Path
from typing import Annotated, Any, Union, get_args, get_origin

import pydantic
from pydantic import BaseModel as _BaseModel
from pydantic import Field, ValidationError

PYDANTIC_V2 = int(pydantic.__version__.split(".", 1)[0]) >= 2


if PYDANTIC_V2:
    from pydantic import ConfigDict, field_validator, model_validator

    CompatBaseModel = _BaseModel

    def pattern_field(pattern: str, **kwargs: Any) -> Any:
        return Field(pattern=pattern, **kwargs)

    def collection_field(*, min_length: int | None = None, max_length: int | None = None, **kwargs: Any) -> Any:
        if min_length is not None:
            kwargs["min_length"] = min_length
        if max_length is not None:
            kwargs["max_length"] = max_length
        return Field(**kwargs)

    def strict_int_type(*, ge: int | None = None, le: int | None = None) -> Any:
        return Annotated[int, Field(strict=True, ge=ge, le=le)]

else:
    from pydantic import root_validator, validator

    def ConfigDict(**kwargs: Any) -> dict[str, Any]:
        return dict(kwargs)

    def field_validator(*fields: str, **kwargs: Any):
        mode = kwargs.pop("mode", "after")
        if mode == "before":
            kwargs["pre"] = True
        elif mode != "after":
            raise NotImplementedError(f"Unsupported field_validator mode={mode!r} in Pydantic v1 compat")
        if kwargs.get("check_fields") is None:
            kwargs.pop("check_fields", None)
        decorator = validator(*fields, allow_reuse=True, **kwargs)

        def _wrap(fn: Any):
            if isinstance(fn, classmethod):
                fn = fn.__func__
            return decorator(fn)

        return _wrap

    def model_validator(*, mode: str = "after"):
        if mode != "after":
            raise NotImplementedError(f"Unsupported model_validator mode={mode!r} in Pydantic v1 compat")

        def decorator(fn):
            # Mark method so CompatBaseModel.__init_subclass__ wraps it as a v1 root_validator.
            fn._compat_after_model_validator = True
            return fn

        return decorator

    def pattern_field(pattern: str, **kwargs: Any) -> Any:
        return Field(regex=pattern, **kwargs)

    def collection_field(*, min_length: int | None = None, max_length: int | None = None, **kwargs: Any) -> Any:
        extra: dict[str, Any] = {}
        if min_length is not None:
            extra["compat_min_length"] = min_length
        if max_length is not None:
            extra["compat_max_length"] = max_length
        kwargs.update(extra)
        return Field(**kwargs)

    def strict_int_type(*, ge: int | None = None, le: int | None = None) -> Any:
        from pydantic import conint

        return conint(strict=True, ge=ge, le=le)

    class _AttrView:
        """Lightweight attribute view over validated field dict for v2-style after model validators."""

        def __init__(self, values: dict[str, Any]):
            self._values = values

        def __getattr__(self, name: str) -> Any:
            try:
                return self._values[name]
            except KeyError as exc:
                raise AttributeError(name) from exc

        def model_dump(self, **kwargs: Any) -> dict[str, Any]:
            result = {}
            for k, v in self._values.items():
                result[k] = v.model_dump(**kwargs) if hasattr(v, "model_dump") else v
            return result

    class _CompatMeta(type(_BaseModel)):
        def __new__(mcs, name: str, bases: tuple[type, ...], namespace: dict[str, Any], **kwargs: Any):
            model_cfg = namespace.pop("model_config", None)
            if isinstance(model_cfg, dict):
                base_cfg = namespace.get("Config")
                cfg_attrs: dict[str, Any] = {}
                if "extra" in model_cfg:
                    cfg_attrs["extra"] = model_cfg["extra"]
                if model_cfg.get("populate_by_name"):
                    cfg_attrs["allow_population_by_field_name"] = True
                if base_cfg is not None:
                    namespace["Config"] = type("Config", (base_cfg,), cfg_attrs)
                else:
                    namespace["Config"] = type("Config", (), cfg_attrs)

            # Convert marked v2 @model_validator(mode="after") methods to v1 root_validators
            for attr_name, attr_val in list(namespace.items()):
                if callable(attr_val) and getattr(attr_val, "_compat_after_model_validator", False):
                    def _make_root_val(fn, unique_name: str):
                        def _wrapped(cls, values: dict[str, Any]) -> dict[str, Any]:
                            fn(_AttrView(values))
                            return values

                        _wrapped.__name__ = unique_name
                        _wrapped.__qualname__ = unique_name
                        return root_validator(skip_on_failure=True, allow_reuse=True)(_wrapped)

                    unique_attr = f"_compat_root_{name}_{attr_name}"
                    namespace[unique_attr] = _make_root_val(attr_val, unique_attr)
                    del namespace[attr_name]

            return super().__new__(mcs, name, bases, namespace, **kwargs)

    def _is_int_type(tp: Any) -> bool:
        return isinstance(tp, type) and issubclass(tp, int) and tp is not bool

    def _is_int_annotation(annotation: Any) -> bool:
        if _is_int_type(annotation):
            return True
        origin = get_origin(annotation)
        if origin in (Union, types.UnionType):
            non_none = [arg for arg in get_args(annotation) if arg is not type(None)]
            return len(non_none) == 1 and _is_int_type(non_none[0])
        return False

    def _to_jsonable(value: Any) -> Any:
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
            return value.isoformat()
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, enum.Enum):
            return _to_jsonable(value.value)
        if isinstance(value, dict):
            return {str(k): _to_jsonable(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [_to_jsonable(v) for v in value]
        if hasattr(value, "model_dump"):
            return _to_jsonable(value.model_dump())
        if hasattr(value, "dict"):
            return _to_jsonable(value.dict())
        return value

    class CompatBaseModel(_BaseModel, metaclass=_CompatMeta):
        @root_validator(pre=True, allow_reuse=True)
        def _reject_lossy_int_floats(cls, values: Any) -> Any:
            if not isinstance(values, dict):
                return values
            for field_name, model_field in cls.__fields__.items():
                if not (_is_int_annotation(model_field.outer_type_) or (_is_int_type(model_field.type_) and model_field.shape == 1)):
                    continue
                key = model_field.alias if model_field.alias in values else (
                    field_name if field_name in values else None
                )
                if key is None:
                    continue
                val = values[key]
                if isinstance(val, float) and (not math.isfinite(val) or not val.is_integer()):
                    raise ValueError(f"{field_name} must be an integer, got non-integral float")
            return values

        @root_validator(skip_on_failure=True, allow_reuse=True)
        def _enforce_collection_lengths(cls, values: dict[str, Any]) -> dict[str, Any]:
            for field_name, model_field in cls.__fields__.items():
                extra = model_field.field_info.extra
                if not extra:
                    continue
                val = values.get(field_name)
                if val is None:
                    continue
                min_len = extra.get("compat_min_length")
                max_len = extra.get("compat_max_length")
                if min_len is not None and len(val) < min_len:
                    raise ValueError(f"{field_name} requires at least {min_len} items")
                if max_len is not None and len(val) > max_len:
                    raise ValueError(f"{field_name} allows at most {max_len} items")
            return values

        @classmethod
        def model_validate(cls, obj: Any):
            return cls.parse_obj(obj)

        @classmethod
        def model_validate_json(cls, data: str | bytes | bytearray):
            return cls.parse_raw(data)

        def model_dump(self, **kwargs: Any) -> dict[str, Any]:
            mode = kwargs.pop("mode", None)
            data = self.dict(**kwargs)
            if mode == "json":
                return _to_jsonable(data)
            return data

        def model_copy(self, *, update: dict[str, Any] | None = None, deep: bool = False):
            return self.copy(update=update, deep=deep)


__all__ = [
    "CompatBaseModel",
    "ConfigDict",
    "Field",
    "PYDANTIC_V2",
    "ValidationError",
    "collection_field",
    "field_validator",
    "model_validator",
    "pattern_field",
    "strict_int_type",
]
