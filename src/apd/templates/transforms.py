"""Deterministic whitelisted transforms for template field mapping."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

_EIN_DIGITS_RE = re.compile(r"^\d{9}$")
_TRUE_TOKENS = frozenset({"true", "1", "yes", "y", "on", "checked"})
_FALSE_TOKENS = frozenset({"false", "0", "no", "n", "off", "unchecked"})


def normalize_scalar_str(value: Any) -> str:
    """Convert a scalar value into a clean string representation without losing digits."""
    if isinstance(value, bool):
        return "Y" if value else "N"
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, datetime):
        return value.date().isoformat()
    return str(value).strip()


def format_ein(value: Any) -> str:
    """Format a 9-digit EIN preserving leading zeros as NN-NNNNNNN."""
    raw = normalize_scalar_str(value)
    digits = re.sub(r"[\s-]+", "", raw)
    if _EIN_DIGITS_RE.fullmatch(digits):
        return f"{digits[:2]}-{digits[2:]}"
    return raw


def format_date_iso(value: Any) -> str:
    """Format an ISO or unambiguous date value as YYYY-MM-DD."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, datetime):
        return value.date().isoformat()
    raw = normalize_scalar_str(value)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return raw
    for fmt in ("%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return raw


def normalize_bool_token(value: Any) -> bool | None:
    """Parse canonical boolean or Y/N/Yes/No tokens."""
    if isinstance(value, bool):
        return value
    token = normalize_scalar_str(value).lower()
    if token in _TRUE_TOKENS:
        return True
    if token in _FALSE_TOKENS:
        return False
    return None


def map_option_value(
    value: Any,
    *,
    option_map: dict[str, str] | None = None,
    export_values: list[str] | None = None,
    yes_label: str = "Y",
    no_label: str = "N",
) -> str | None:
    """Map boolean or enum value to target form spelling or widget export value."""
    raw = normalize_scalar_str(value)
    if option_map:
        for key, mapped in option_map.items():
            if key.lower() == raw.lower():
                return mapped

    bool_val = normalize_bool_token(value)
    if export_values:
        cleaned_exports = [ev.lstrip("/") for ev in export_values if ev.lstrip("/") != "Off"]
        if bool_val is True and cleaned_exports:
            for candidate in ("Yes", "Y", "True", "1", "On"):
                for ev in cleaned_exports:
                    if ev.lower() == candidate.lower():
                        return ev
            return cleaned_exports[0]
        if bool_val is False:
            for candidate in ("No", "N", "False", "0"):
                for ev in cleaned_exports:
                    if ev.lower() == candidate.lower():
                        return ev
            if "Off" in [ev.lstrip("/") for ev in export_values]:
                return "Off"
        for ev in cleaned_exports:
            if ev.lower() == raw.lower():
                return ev
        return None

    if bool_val is True:
        return yes_label
    if bool_val is False:
        return no_label
    return raw


def apply_transform(
    transform_id: str,
    values: list[tuple[str, Any]],
    *,
    parameters: dict[str, Any] | None = None,
    export_values: list[str] | None = None,
) -> str | None:
    """Apply a whitelisted deterministic transform to ordered (field_path, value) pairs."""
    params = parameters or {}
    if not values:
        return None

    if transform_id == "identity":
        _, val = values[0]
        return None if val is None else normalize_scalar_str(val)

    if transform_id == "ein_format":
        _, val = values[0]
        return None if val is None else format_ein(val)

    if transform_id == "date_iso":
        _, val = values[0]
        return None if val is None else format_date_iso(val)

    if transform_id == "bool_yn":
        _, val = values[0]
        if val is None:
            return None
        return map_option_value(
            val,
            option_map=params.get("option_map"),
            export_values=export_values,
            yes_label="Y",
            no_label="N",
        )

    if transform_id == "bool_yes_no":
        _, val = values[0]
        if val is None:
            return None
        return map_option_value(
            val,
            option_map=params.get("option_map"),
            export_values=export_values,
            yes_label="Yes",
            no_label="No",
        )

    if transform_id == "option_map":
        _, val = values[0]
        if val is None:
            return None
        return map_option_value(
            val,
            option_map=params.get("option_map"),
            export_values=export_values,
            yes_label=str(params.get("yes_label", "Y")),
            no_label=str(params.get("no_label", "N")),
        )

    if transform_id in ("format_join", "concat"):
        return _apply_format_join(values, params)

    if transform_id in ("split", "extract_part"):
        _, val = values[0]
        if val is None:
            return None
        raw = normalize_scalar_str(val)
        delimiter = str(params.get("delimiter", ","))
        index = int(params.get("index", 0))
        parts = [part.strip() for part in raw.split(delimiter)]
        if 0 <= index < len(parts):
            return parts[index] or None
        return None

    raise ValueError(f"Unsupported transform_id: {transform_id!r}")


def _apply_format_join(values: list[tuple[str, Any]], params: dict[str, Any]) -> str | None:
    str_by_path: dict[str, str] = {}
    ordered_strs: list[str] = []
    for path, val in values:
        text = "" if val is None else normalize_scalar_str(val)
        str_by_path[path] = text
        ordered_strs.append(text)

    optional_paths = set(params.get("optional_paths", []))
    for path, val in values:
        if path not in optional_paths and (val is None or not str_by_path[path]):
            return None

    template = params.get("template")
    if isinstance(template, str) and template:
        # Support positional {1}, {2} and named {city}, {state}, {zip}, {country}
        named: dict[str, str] = {}
        for idx, (path, _) in enumerate(values, start=1):
            text = str_by_path[path]
            named[f"p{idx}"] = text
            named[path] = text
            leaf = path.split(".")[-1]
            if leaf not in named:
                named[leaf] = text

        def _render_tpl(tpl: str) -> str:
            safe_tpl = re.sub(r"\{(\d+)\}", r"{p\1}", tpl)
            try:
                return safe_tpl.format(**named)
            except KeyError:
                return str(params.get("separator", ", ")).join(s for s in ordered_strs if s)

        if "optional_paths" in params and optional_paths:
            non_empty = [
                (idx + 1, path, str_by_path[path])
                for idx, (path, _) in enumerate(values)
                if str_by_path[path]
            ]
            if not non_empty:
                return None
            if len(values) == 4 and not ordered_strs[3]:
                compact_tpl = params.get("compact_template")
                if isinstance(compact_tpl, str) and compact_tpl:
                    return _clean_joined(_render_tpl(compact_tpl))
        return _clean_joined(_render_tpl(template)) or None

    separator = str(params.get("separator", ", "))
    joined = separator.join(s for s in ordered_strs if s)
    return joined or None


def _clean_joined(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    cleaned = re.sub(r"\s*,\s*,\s*", ", ", cleaned)
    cleaned = cleaned.strip(" ,")
    return cleaned
