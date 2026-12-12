"""Strict JSON Schema validation for ModelGateway outputs (AI design §3)."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any


class ModelSchemaValidationError(Exception):
    """Raised when raw model output violates JSON syntax, strict schema, or evidence bounds."""

    def __init__(self, json_path: str, reason: str) -> None:
        super().__init__(f"{json_path}: {reason}")
        self.json_path = json_path
        self.reason = reason


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ModelSchemaValidationError("$", f"Duplicate JSON key detected: {key!r}")
        obj[key] = value
    return obj


def _reject_nonfinite(constant: str) -> Any:
    raise ModelSchemaValidationError(
        "$", f"Non-finite JSON numeric constant {constant!r} forbidden"
    )


def _check_type(value: Any, expected: str, path: str) -> bool:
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
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if not math.isfinite(float(value)):
            raise ModelSchemaValidationError(path, "Non-finite number is forbidden")
        return True
    return True


def _validate_node(value: Any, schema: dict[str, Any], path: str) -> None:
    if "enum" in schema:
        allowed = schema["enum"]
        if value not in allowed:
            raise ModelSchemaValidationError(path, f"Value {value!r} not in enum {allowed!r}")

    expected_type = schema.get("type")
    if expected_type is not None:
        types = [expected_type] if isinstance(expected_type, str) else list(expected_type)
        if not any(_check_type(value, t, path) for t in types):
            raise ModelSchemaValidationError(
                path,
                f"Expected type {types!r}, got {type(value).__name__}",
            )

    if isinstance(value, str):
        min_len = schema.get("minLength")
        max_len = schema.get("maxLength")
        pattern = schema.get("pattern")
        if min_len is not None and len(value) < int(min_len):
            raise ModelSchemaValidationError(path, f"String shorter than minLength={min_len}")
        if max_len is not None and len(value) > int(max_len):
            raise ModelSchemaValidationError(path, f"String longer than maxLength={max_len}")
        if pattern is not None and re.search(str(pattern), value) is None:
            raise ModelSchemaValidationError(path, f"String does not match pattern {pattern!r}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(float(value)):
            raise ModelSchemaValidationError(path, "Non-finite number is forbidden")
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if minimum is not None and value < minimum:
            raise ModelSchemaValidationError(path, f"Number {value} < minimum {minimum}")
        if maximum is not None and value > maximum:
            raise ModelSchemaValidationError(path, f"Number {value} > maximum {maximum}")

    if isinstance(value, list):
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if min_items is not None and len(value) < int(min_items):
            raise ModelSchemaValidationError(path, f"Array length {len(value)} < {min_items}")
        if max_items is not None and len(value) > int(max_items):
            raise ModelSchemaValidationError(path, f"Array length {len(value)} > {max_items}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(value):
                _validate_node(item, item_schema, f"{path}[{idx}]")

    if isinstance(value, dict):
        props = schema.get("properties")
        required = schema.get("required")
        if isinstance(required, list):
            for req_key in required:
                if req_key not in value:
                    raise ModelSchemaValidationError(
                        f"{path}.{req_key}", f"Missing required property {req_key!r}"
                    )
        add_props = schema.get("additionalProperties")
        if isinstance(props, dict):
            for k, v in value.items():
                if k in props:
                    prop_schema = props[k]
                    if isinstance(prop_schema, dict):
                        _validate_node(v, prop_schema, f"{path}.{k}")
                else:
                    if add_props is False or add_props is None:
                        raise ModelSchemaValidationError(
                            f"{path}.{k}", f"Unknown property {k!r} is forbidden"
                        )
                    if isinstance(add_props, dict):
                        _validate_node(v, add_props, f"{path}.{k}")
        elif add_props is False and value:
            first_k = next(iter(value.keys()))
            raise ModelSchemaValidationError(
                f"{path}.{first_k}", f"Unknown property {first_k!r} is forbidden"
            )


def _validate_evidence_entry(
    ev: dict[str, Any],
    *,
    path: str,
    allowed_doc_ids: set[str] | None,
    max_page_by_doc: Mapping[str, int] | None,
) -> None:
    doc_id = ev.get("doc_id")
    page = ev.get("page")
    if allowed_doc_ids is not None and isinstance(doc_id, str) and doc_id not in allowed_doc_ids:
        raise ModelSchemaValidationError(
            f"{path}.doc_id",
            f"Unauthorized evidence doc_id {doc_id!r}",
        )
    if (
        max_page_by_doc is not None
        and isinstance(doc_id, str)
        and isinstance(page, int)
        and doc_id in max_page_by_doc
        and page > max_page_by_doc[doc_id]
    ):
        raise ModelSchemaValidationError(
            f"{path}.page",
            f"Evidence page {page} exceeds authorized page count {max_page_by_doc[doc_id]}",
        )


def _validate_extraction_fields(
    data: dict[str, Any],
    *,
    allowed_doc_ids: set[str] | None,
    max_page_by_doc: Mapping[str, int] | None,
    expected_field_paths: Sequence[str] | None,
) -> None:
    fields = data.get("fields")
    if not isinstance(fields, list):
        return
    seen_paths: list[str] = []
    for idx, entry in enumerate(fields):
        if not isinstance(entry, dict):
            continue
        f_path = entry.get("field_path")
        if isinstance(f_path, str):
            seen_paths.append(f_path)
        tier = entry.get("value_source_tier")
        val = entry.get("value")
        ev_list = entry.get("evidence")
        reason = entry.get("reason")
        if tier == "DOCUMENT_EXTRACTED":
            if val is None:
                raise ModelSchemaValidationError(
                    f"$.fields[{idx}].value",
                    "DOCUMENT_EXTRACTED value must not be null",
                )
            if not isinstance(ev_list, list) or not ev_list:
                raise ModelSchemaValidationError(
                    f"$.fields[{idx}].evidence",
                    "DOCUMENT_EXTRACTED requires at least one evidence item",
                )
        elif tier == "ABSTAIN_NULL":
            if val is not None:
                raise ModelSchemaValidationError(
                    f"$.fields[{idx}].value",
                    "ABSTAIN_NULL must have value=null",
                )
            if isinstance(ev_list, list) and ev_list:
                raise ModelSchemaValidationError(
                    f"$.fields[{idx}].evidence",
                    "ABSTAIN_NULL must have empty evidence",
                )
            if not isinstance(reason, str) or not reason.strip():
                raise ModelSchemaValidationError(
                    f"$.fields[{idx}].reason",
                    "ABSTAIN_NULL requires a non-empty reason",
                )
        if isinstance(ev_list, list):
            for ev_idx, ev in enumerate(ev_list):
                if isinstance(ev, dict):
                    _validate_evidence_entry(
                        ev,
                        path=f"$.fields[{idx}].evidence[{ev_idx}]",
                        allowed_doc_ids=allowed_doc_ids,
                        max_page_by_doc=max_page_by_doc,
                    )

    if expected_field_paths is not None:
        if len(set(seen_paths)) != len(seen_paths):
            raise ModelSchemaValidationError("$.fields", "Duplicate field_path in model output")
        missing = [p for p in expected_field_paths if p not in seen_paths]
        extra = [p for p in seen_paths if p not in expected_field_paths]
        if missing:
            raise ModelSchemaValidationError(
                "$.fields", f"Missing requested field_paths: {missing!r}"
            )
        if extra:
            raise ModelSchemaValidationError(
                "$.fields", f"Unexpected field_paths in model output: {extra!r}"
            )


def parse_and_validate_model_output(
    raw_text: str,
    schema: dict[str, Any],
    *,
    allowed_doc_ids: set[str] | None = None,
    max_page_by_doc: Mapping[str, int] | None = None,
    expected_field_paths: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Parse raw model text as strict JSON and validate schema, invariants, and evidence."""
    stripped = raw_text.strip()
    if not stripped:
        raise ModelSchemaValidationError("$", "Empty model output")
    if "```" in stripped:
        raise ModelSchemaValidationError("$", "Markdown code fences are forbidden in model output")
    if not stripped.startswith("{"):
        raise ModelSchemaValidationError("$", "Model output must be a single JSON object")

    try:
        parsed = json.loads(
            stripped,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_nonfinite,
        )
    except ModelSchemaValidationError:
        raise
    except json.JSONDecodeError as exc:
        raise ModelSchemaValidationError("$", f"Invalid JSON syntax: {exc.msg}") from exc

    if not isinstance(parsed, dict):
        raise ModelSchemaValidationError("$", "Top-level JSON value must be an object")

    _validate_node(parsed, schema, "$")
    _validate_extraction_fields(
        parsed,
        allowed_doc_ids=allowed_doc_ids,
        max_page_by_doc=max_page_by_doc,
        expected_field_paths=expected_field_paths,
    )
    return parsed


__all__ = [
    "ModelSchemaValidationError",
    "parse_and_validate_model_output",
]
