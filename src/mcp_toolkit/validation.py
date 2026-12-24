"""A small, dependency-free JSON Schema validator.

Supports the subset tool inputs realistically need: ``type``, ``enum``,
``const``, the combinators ``allOf``/``anyOf``/``oneOf``/``not``,
``properties``, ``required``, ``dependentRequired``,
``additionalProperties``, ``propertyNames``,
``minProperties``/``maxProperties``, ``items``,
``minItems``/``maxItems``, ``uniqueItems``, ``minLength``/``maxLength``,
``pattern``, ``minimum``/``maximum``, exclusive bounds and
``multipleOf``. Non-finite numbers (NaN, infinities) are rejected, since
they are not valid JSON numbers. It is not a full JSON Schema
implementation and does not claim to be one.
"""

from __future__ import annotations

import math
import re
from typing import Any


def _strict_equal(left: Any, right: Any) -> bool:
    """JSON equality: ``true`` never equals ``1`` (unlike Python ``==``),
    while ``1`` and ``1.0`` are the same JSON number."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _strict_equal(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _strict_equal(a, b) for a, b in zip(left, right))
    return left == right


def _type_matches(expected: str, value: Any) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True  # unknown type names are ignored rather than failing closed


def validate(schema: dict[str, Any], value: Any, path: str = "$") -> list[str]:
    """Return a list of human-readable validation errors (empty = valid)."""
    errors: list[str] = []
    if not isinstance(schema, dict):
        return errors

    if "const" in schema and not _strict_equal(value, schema["const"]):
        errors.append(f"{path}: must equal {schema['const']!r}")
    if "enum" in schema and not any(
            _strict_equal(value, option) for option in schema["enum"]):
        errors.append(f"{path}: must be one of {schema['enum']!r}")

    for subschema in schema.get("allOf", []):
        errors.extend(validate(subschema, value, path))
    any_of = schema.get("anyOf")
    if any_of and all(validate(sub, value, path) for sub in any_of):
        errors.append(f"{path}: must match at least one schema in anyOf")
    one_of = schema.get("oneOf")
    if one_of:
        matches = sum(1 for sub in one_of if not validate(sub, value, path))
        if matches != 1:
            errors.append(
                f"{path}: must match exactly one schema in oneOf, matched {matches}")
    if "not" in schema and not validate(schema["not"], value, path):
        errors.append(f"{path}: must not match the schema in 'not'")

    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        if not any(_type_matches(t, value) for t in types):
            errors.append(f"{path}: expected type {'/'.join(types)}, got {type(value).__name__}")
            return errors  # deeper checks would only add noise

    if isinstance(value, dict):
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            errors.append(
                f"{path}: must contain at least {schema['minProperties']} properties")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            errors.append(
                f"{path}: must contain at most {schema['maxProperties']} properties")
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path}.{key}: is required")
        for key, dependents in schema.get("dependentRequired", {}).items():
            if key in value:
                for dependent in dependents:
                    if dependent not in value:
                        errors.append(
                            f"{path}.{dependent}: is required when {key!r} is present")
        name_schema = schema.get("propertyNames")
        if isinstance(name_schema, dict):
            for key in value:
                for error in validate(name_schema, key, path):
                    errors.append(f"{path}: property name {key!r} is invalid ({error})")
        properties = schema.get("properties", {})
        for key, subschema in properties.items():
            if key in value:
                errors.extend(validate(subschema, value[key], f"{path}.{key}"))
        additional = schema.get("additionalProperties")
        if additional is False:
            for key in value:
                if key not in properties:
                    errors.append(f"{path}.{key}: additional properties are not allowed")
        elif isinstance(additional, dict):
            # Schema form: every property not named in ``properties``
            # must match it (the usual way to type a string-keyed map).
            for key in value:
                if key not in properties:
                    errors.extend(validate(additional, value[key], f"{path}.{key}"))

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(f"{path}: must contain at least {schema['minItems']} items")
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(f"{path}: must contain at most {schema['maxItems']} items")
        if schema.get("uniqueItems"):
            for index, item in enumerate(value):
                if any(_strict_equal(item, earlier) for earlier in value[:index]):
                    errors.append(f"{path}: items must be unique")
                    break
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                errors.extend(validate(item_schema, item, f"{path}[{index}]"))

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: must be at least {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: must be at most {schema['maxLength']} characters")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            errors.append(f"{path}: must match pattern {schema['pattern']!r}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            errors.append(f"{path}: must be a finite number")
            return errors
        if "multipleOf" in schema:
            divisor = schema["multipleOf"]
            if (isinstance(divisor, bool)
                    or not isinstance(divisor, (int, float))
                    or not math.isfinite(divisor) or divisor <= 0):
                errors.append(f"{path}: multipleOf must be a positive number")
            elif not math.isclose(value / divisor, round(value / divisor),
                                  rel_tol=0.0, abs_tol=1e-9):
                errors.append(f"{path}: must be a multiple of {divisor}")
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: must be <= {schema['maximum']}")
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            errors.append(f"{path}: must be > {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            errors.append(f"{path}: must be < {schema['exclusiveMaximum']}")

    return errors
