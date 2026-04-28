#!/usr/bin/env python3
"""parameter_space.py — constraint system + mutation operators (Stage 4)

A parameter space defines the cage: types, ranges, and allowed values.
Mutations are deterministic operators applied within that cage.
Afonso no longer writes raw JSON. He writes mutation instructions,
and this module bakes them into concrete parameter dicts.
"""

from typing import Any, Dict, List, Optional, Tuple, Union
import datetime as dt
import copy
import json

# ── type registry ──

def _check_float(val: Any, spec: dict) -> Tuple[bool, str]:
    if not isinstance(val, (int, float)):
        return False, f"expected float, got {type(val).__name__}"
    mn = spec.get("min")
    mx = spec.get("max")
    if mn is not None and val < mn:
        return False, f"{val} < min {mn}"
    if mx is not None and val > mx:
        return False, f"{val} > max {mx}"
    return True, ""

def _check_int(val: Any, spec: dict) -> Tuple[bool, str]:
    if not isinstance(val, int) or isinstance(val, bool):
        return False, f"expected int, got {type(val).__name__}"
    mn = spec.get("min")
    mx = spec.get("max")
    if mn is not None and val < mn:
        return False, f"{val} < min {mn}"
    if mx is not None and val > mx:
        return False, f"{val} > max {mx}"
    return True, ""

def _check_str(val: Any, spec: dict) -> Tuple[bool, str]:
    if not isinstance(val, str):
        return False, f"expected str, got {type(val).__name__}"
    allowed = spec.get("allowed")
    if allowed and val not in allowed:
        return False, f"'{val}' not in allowed {allowed}"
    return True, ""

def _check_list(val: Any, spec: dict) -> Tuple[bool, str]:
    if not isinstance(val, list):
        return False, f"expected list, got {type(val).__name__}"
    item_spec = spec.get("item_type")
    mx_len = spec.get("max_len")
    mn_len = spec.get("min_len")
    if mn_len is not None and len(val) < mn_len:
        return False, f"len {len(val)} < min_len {mn_len}"
    if mx_len is not None and len(val) > mx_len:
        return False, f"len {len(val)} > max_len {mx_len}"
    if item_spec:
        item_type = item_spec.get("type")
        for i, v in enumerate(val):
            ok, err = _check_type(v, item_spec)
            if not ok:
                return False, f"item[{i}]: {err}"
    return True, ""

def _check_date(val: Any, spec: dict) -> Tuple[bool, str]:
    if not isinstance(val, str):
        return False, f"expected YYYY-MM-DD str, got {type(val).__name__}"
    try:
        dt.datetime.strptime(val, "%Y-%m-%d")
    except ValueError:
        return False, f"'{val}' not YYYY-MM-DD"
    return True, ""

_TYPE_CHECKS = {
    "float": _check_float,
    "int": _check_int,
    "str": _check_str,
    "list": _check_list,
    "date": _check_date,
}

def _check_type(val: Any, spec: dict) -> Tuple[bool, str]:
    t = spec.get("type", "str")
    fn = _TYPE_CHECKS.get(t)
    if fn is None:
        return True, f"unknown type '{t}'"
    return fn(val, spec)


# ── ParameterSpace class ──

class ParameterSpace:
    """Encodes the cage for one thesis."""

    def __init__(self, spec: dict):
        self.spec = spec

    def validate(self, values: dict) -> List[str]:
        """Validate a concrete parameter dict against the cage.
        Returns list of error strings (empty = valid)."""
        errors = []
        for field, fspec in self.spec.items():
            if fspec.get("locked", False):
                continue  # locked fields are checked by thesis_lock, not here
            if field not in values:
                if fspec.get("required", True):
                    errors.append(f"Missing field '{field}'")
                continue
            ok, err = _check_type(values[field], fspec)
            if not ok:
                errors.append(f"'{field}': {err}")
        return errors

    def clamp_value(self, field: str, value: Any) -> Any:
        """Clamp a single value to its spec bounds."""
        fspec = self.spec.get(field)
        if not fspec:
            return value
        t = fspec.get("type")
        mn = fspec.get("min")
        mx = fspec.get("max")
        if t in ("float", "int") and isinstance(value, (int, float)):
            if mn is not None:
                value = max(mn, value)
            if mx is not None:
                value = min(mx, value)
        if t == "int" and not isinstance(value, bool):
            value = int(round(value))
        return value


# ── mutation operators ──

def _resolve(values: dict, path: str) -> Tuple[Any, List[str], bool]:
    """Dive into values via dot-path. Returns (parent, keys, ok)."""
    parts = path.split(":")
    d = values
    for p in parts[:-1]:
        if p not in d or not isinstance(d[p], dict):
            return None, parts, False
        d = d[p]
    return d, parts, True


def _set_nested(values: dict, path: str, new_val: Any) -> None:
    parent, parts, ok = _resolve(values, path)
    if not ok:
        return
    parent[parts[-1]] = new_val


def _get_nested(values: dict, path: str) -> Any:
    parent, parts, ok = _resolve(values, path)
    if not ok:
        raise KeyError(path)
    return parent[parts[-1]]


def op_multiply(values: dict, field: str, spec: dict, kwargs: dict) -> Tuple[Any, str]:
    factor = float(kwargs.get("factor", 1.0))
    old = _get_nested(values, field)
    new = old * factor
    new = ParameterSpace(spec).clamp_value(field, new)
    _set_nested(values, field, new)
    return new, f"{field} *= {factor:.3g}  →  {old} → {new}"


def op_shift(values: dict, field: str, spec: dict, kwargs: dict) -> Tuple[Any, str]:
    amount = float(kwargs.get("amount", 0.0))
    old = _get_nested(values, field)
    new = old + amount
    new = ParameterSpace(spec).clamp_value(field, new)
    _set_nested(values, field, new)
    return new, f"{field} += {amount:.3g}  →  {old} → {new}"


def op_replace(values: dict, field: str, spec: dict, kwargs: dict) -> Tuple[Any, str]:
    value = kwargs.get("value")
    old = _get_nested(values, field)
    _set_nested(values, field, value)
    return value, f"{field} = {value!r}  (was {old!r})"


def op_subset(values: dict, field: str, spec: dict, kwargs: dict) -> Tuple[Any, str]:
    """For list fields: keep only indices specified (or subset by value match)."""
    subset = kwargs.get("subset")
    if subset is None:
        return _get_nested(values, field), "no-op (subset=None)"
    _set_nested(values, field, list(subset))
    return list(subset), f"{field} = {subset!r}"


def op_shift_date(values: dict, field: str, spec: dict, kwargs: dict) -> Tuple[Any, str]:
    days = int(kwargs.get("days", 0))
    old_str = _get_nested(values, field)
    old = dt.datetime.strptime(old_str, "%Y-%m-%d")
    new = old + dt.timedelta(days=days)
    new_str = new.strftime("%Y-%m-%d")
    _set_nested(values, field, new_str)
    return new_str, f"{field} += {days}d  →  {old_str} → {new_str}"


_OPS = {
    "multiply": op_multiply,
    "shift": op_shift,
    "replace": op_replace,
    "subset": op_subset,
    "shift_date": op_shift_date,
}


# ── MutationEngine ──

class MutationEngine:
    """Apply Afonso's mutation instructions deterministically."""

    def __init__(self, parameter_space: dict):
        self.ps = ParameterSpace(parameter_space)

    def apply(self, seed_params: dict, instructions: List[dict]) -> Tuple[dict, List[str]]:
        """Apply a list of mutation dicts to seed_params.

        Parameters
        ----------
        seed_params : dict
            The current (parent or default) parameter dict.
        instructions : list of dict
            Each dict: {"operator": str, "field": str, ...kwargs}

        Returns
        -------
        (result, log) : (dict, list of str)
            result is a deep copy; seed_params is untouched.
        """
        result = copy.deepcopy(seed_params)
        log = []
        for i, inst in enumerate(instructions):
            op = inst.get("operator")
            field = inst.get("field")
            if not op or not field:
                log.append(f"[{i}] SKIP: missing operator/field")
                continue
            fn = _OPS.get(op)
            if fn is None:
                log.append(f"[{i}] SKIP: unknown operator '{op}'")
                continue
            try:
                new_val, note = fn(result, field, self.ps.spec, inst)
                # Validate against cage
                ok, err = _check_type(new_val, self.ps.spec.get(field, {}))
                if not ok:
                    log.append(f"[{i}] REJECT {op} on {field}: {err}")
                    continue
                log.append(f"[{i}] {note}")
            except Exception as exc:
                log.append(f"[{i}] ERROR: {exc}")
        return result, log


# ── Convenience: build default params from parameter_space ──

def build_defaults(parameter_space: dict) -> dict:
    """Build a concrete default dict from the parameter_space spec.
    Also fills required proposal-schema keys that are NOT in parameter_space."""
    out = {}
    for field, spec in parameter_space.items():
        t = spec.get("type", "str")
        default = spec.get("default")
        if default is not None:
            out[field] = default
        elif t == "float":
            out[field] = float(spec.get("min", 0.0))
        elif t == "int":
            out[field] = int(spec.get("min", 0))
        elif t == "str":
            out[field] = ""
        elif t == "list":
            out[field] = list(spec.get("default", []))
        elif t == "date":
            out[field] = "2023-01-01"
        else:
            out[field] = None

    # ── Stage 4: extra keys required by the proposal schema but not in PS ──
    if "symbol_filter" not in out:
        out["symbol_filter"] = None
    if "time_range" not in out:
        out["time_range"] = {"start": "2023-06-01", "end": "2025-06-01"}
    if "exit_horizons" not in out:
        out["exit_horizons"] = [6, 24, 48]
    if "rationale" not in out:
        out["rationale"] = "Default rationale for thesis seed."
    if "expected_output_dir" not in out:
        out["expected_output_dir"] = "artifacts/run_default"
    return out
