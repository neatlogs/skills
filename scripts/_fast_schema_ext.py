#!/usr/bin/env python3
"""Lazy Draft 2020-12 JSON Schema compiler and error localizer extension."""

from __future__ import annotations

import _thread
import functools
import hashlib
import json
import math
import numbers
import re
import sys
import weakref
from collections import OrderedDict
from decimal import Decimal, InvalidOperation
from urllib.parse import urldefrag, urljoin

_core = sys.modules.get("_validate_skills_core")
if _core is None:
    import _validate_skills_core as _core

_PRIMARY_CORE = _core
_UNCOMPILED = _core._UNCOMPILED
_ORIG_GET_VALIDATOR_FNS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
if getattr(_core, "_get_draft202012_validator", None) is not None:
    _ORIG_GET_VALIDATOR_FNS[_core] = _core._get_draft202012_validator


def _bind_core_module(core_mod) -> None:
    global _core, _PRIMARY_CORE
    _core = core_mod
    if (
        _PRIMARY_CORE is None
        or getattr(core_mod, "__name__", "") == "_validate_skills_core"
    ):
        _PRIMARY_CORE = core_mod
    if (
        core_mod not in _ORIG_GET_VALIDATOR_FNS
        and getattr(core_mod, "_get_draft202012_validator", None) is not None
    ):
        _ORIG_GET_VALIDATOR_FNS[core_mod] = core_mod._get_draft202012_validator


def _active_core():
    cname = getattr(_core, "__name__", "")
    if cname != "_validate_skills_core" and sys.modules.get(cname) is not _core:
        return sys.modules.get("_validate_skills_core") or _PRIMARY_CORE or _core
    return _core

_SIMPLE_SCHEMA_TYPES = frozenset("array boolean integer null number object string".split())
_CONCRETE_JSON_TYPES = (dict, list, str, int, float, bool, type(None))
_SCALAR_JSON_TYPES = (str, int, float, bool, type(None))
_STD_JSON_NON_NUM = (bool, str, list, dict, type(None))
_BUCKET_TO_TYPES = {
    "null": (type(None),),
    "boolean": (bool,),
    "number": (int, float),
    "string": (str,),
    "array": (list,),
    "object": (dict,),
}
_META_ID_RE = re.compile(r"^[^#]*#?$")
_META_ANCHOR_RE = re.compile(r"^[A-Za-z_][-A-Za-z0-9._]*$")
_META_BAILOUT_KEYS = frozenset(("$vocabulary",))
_OFFICIAL_202012_META_PROPS = frozenset(
    "$id $schema $ref $anchor $dynamicRef $dynamicAnchor $vocabulary $comment $defs "
    "prefixItems items contains additionalProperties properties patternProperties "
    "dependentSchemas propertyNames if then else allOf anyOf oneOf not "
    "unevaluatedItems unevaluatedProperties "
    "type const enum multipleOf maximum exclusiveMaximum minimum exclusiveMinimum "
    "maxLength minLength pattern maxItems minItems uniqueItems maxContains minContains "
    "maxProperties minProperties required dependentRequired "
    "title description default deprecated readOnly writeOnly examples "
    "format contentEncoding contentMediaType contentSchema "
    "definitions dependencies $recursiveAnchor $recursiveRef".split()
)
_META_SINGLE_SUBSCHEMA_KEYS = frozenset(
    "items contains additionalProperties propertyNames if then else not "
    "unevaluatedItems unevaluatedProperties contentSchema".split()
)
_META_NONEMPTY_SCHEMA_ARRAY_KEYS = frozenset("allOf anyOf oneOf prefixItems".split())
_META_NONNEG_INT_KEYS = frozenset(
    "maxLength minLength maxItems minItems maxContains minContains maxProperties minProperties".split()
)
_META_NUM_KEYS = frozenset("maximum exclusiveMaximum minimum exclusiveMinimum".split())
_META_BOOL_KEYS = frozenset("uniqueItems deprecated readOnly writeOnly".split())
_META_STR_KEYS = frozenset(
    "$comment title description format contentEncoding contentMediaType".split()
)
_DRAFT202012_SCHEMA_URIS: tuple[str, str] = (
    "https://json-schema.org/draft/2020-12/schema",
    "https://json-schema.org/draft/2020-12/schema#",
)
_PURE_REF_ALLOWED_KEYS = frozenset("$ref $comment title description".split())
_SUPPORTED_COMPILE_KEYS = frozenset(
    "$schema $id $defs definitions dependencies $anchor $dynamicAnchor $dynamicRef "
    "$comment title description default deprecated readOnly writeOnly "
    "examples format contentEncoding contentMediaType contentSchema then else minContains "
    "maxContains $ref type const enum minimum maximum exclusiveMinimum exclusiveMaximum "
    "multipleOf minLength maxLength pattern minItems maxItems uniqueItems prefixItems items "
    "contains minProperties maxProperties required dependentRequired dependentSchemas "
    "propertyNames properties patternProperties additionalProperties "
    "unevaluatedItems unevaluatedProperties allOf anyOf oneOf not if".split()
)

_ANNOTATION_ONLY_KEYS: frozenset[str] = frozenset(
    "$comment title description default deprecated readOnly writeOnly examples "
    "format contentEncoding contentMediaType contentSchema dependencies".split()
)
_FAST_LEAF_COMPILABLE_KEYS: frozenset[str] = _SUPPORTED_COMPILE_KEYS - frozenset(
    "$id $schema $defs definitions $anchor $dynamicAnchor $dynamicRef $ref "
    "pattern prefixItems items contains dependentSchemas propertyNames "
    "properties patternProperties additionalProperties unevaluatedItems "
    "unevaluatedProperties allOf anyOf oneOf not if then else".split()
)
_FAST_SIMPLE_OBJ_COMPILABLE_KEYS: frozenset[str] = (
    _FAST_LEAF_COMPILABLE_KEYS | frozenset(("properties",))
)
_FAST_INT_FLOAT_TYPES: frozenset[type] = frozenset((int, float))
_FAST_STR_TYPES: frozenset[type] = frozenset((str,))
_FAST_BOOL_TYPES: frozenset[type] = frozenset((bool,))
_SCALAR_JSON_TYPES_SET: frozenset[type] = frozenset(_SCALAR_JSON_TYPES)


@functools.lru_cache(maxsize=512)
def _compile_cached_regex(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern)
    except re.error:
        return None


def _is_json_int(x: object) -> bool:
    tx = type(x)
    if tx is int:
        return True
    if tx is float:
        return x.is_integer()
    return not isinstance(x, bool) and (
        isinstance(x, int) or (isinstance(x, float) and x.is_integer())
    )


def _is_json_num(x: object) -> bool:
    tx = type(x)
    if tx is int or tx is float:
        return True
    if isinstance(x, _STD_JSON_NON_NUM):
        return False
    import numbers

    return isinstance(x, numbers.Number)


def _is_finite_schema_num(val: object) -> bool:
    return not isinstance(val, bool) and (
        isinstance(val, int) or (isinstance(val, float) and math.isfinite(val))
    )


def _is_non_neg_schema_int(val: object) -> bool:
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return val >= 0
    return isinstance(val, float) and math.isfinite(val) and val.is_integer() and val >= 0


def _is_unique_str_array(val: object) -> bool:
    if type(val) is not list and not isinstance(val, list):
        return False
    assert isinstance(val, list)
    n = len(val)
    if n == 0:
        return True
    if n == 1:
        v0 = val[0]
        return type(v0) is str or isinstance(v0, str)
    if set(map(type, val)) == {str}:
        return len(set(val)) == n
    return all(isinstance(item, str) for item in val) and len(set(val)) == n


def _fast_is_valid_draft202012_schema(
    schema: object,
    _depth: int = 0,
    _is_root: bool = True,
    _verified: set[int] | None = None,
) -> bool:
    """Return True only when ``schema`` is provably valid under Draft 2020-12."""
    if _depth > 128:
        return False
    if isinstance(schema, bool):
        return True
    if not isinstance(schema, dict):
        return False
    sid = id(schema)
    if _is_root:
        if "$vocabulary" in schema:
            return False
        sc = schema.get("$schema")
        if sc is not None and sc not in (
            "https://json-schema.org/draft/2020-12/schema",
            "https://json-schema.org/draft/2020-12/schema#",
        ):
            return False
        _verified = set()
    elif _verified is not None and sid in _verified:
        return True
    nd = _depth + 1
    for k, v in schema.items():
        if not isinstance(k, str):
            return False
        if k == "$vocabulary":
            if not isinstance(v, dict) or not all(
                isinstance(vk, str)
                and "://" in vk
                and not any(c.isspace() for c in vk)
                and isinstance(vv, bool)
                for vk, vv in v.items()
            ):
                return False
            continue
        if k not in _OFFICIAL_202012_META_PROPS:
            continue
        if k in _META_STR_KEYS:
            ok = isinstance(v, str)
        elif k in _META_BOOL_KEYS:
            ok = isinstance(v, bool)
        elif k in _META_NONNEG_INT_KEYS:
            ok = _is_non_neg_schema_int(v)
        elif k in _META_NUM_KEYS:
            ok = _is_finite_schema_num(v)
        elif k == "multipleOf":
            ok = _is_finite_schema_num(v) and v > 0
        elif k == "type":
            ok = (v in _SIMPLE_SCHEMA_TYPES if isinstance(v, str) else False) or (
                isinstance(v, list)
                and bool(v)
                and all(isinstance(t, str) and t in _SIMPLE_SCHEMA_TYPES for t in v)
                and len(set(v)) == len(v)
            )
        elif k == "pattern":
            ok = isinstance(v, str) and _compile_cached_regex(v) is not None
        elif k == "required":
            ok = _is_unique_str_array(v)
        elif k == "dependentRequired":
            ok = isinstance(v, dict) and all(
                isinstance(dk, str) and _is_unique_str_array(dv) for dk, dv in v.items()
            )
        elif k in ("const", "default"):
            ok = True
        elif k in ("enum", "examples"):
            ok = isinstance(v, list)
        elif k in _META_SINGLE_SUBSCHEMA_KEYS:
            ok = _fast_is_valid_draft202012_schema(v, nd, False, _verified)
        elif k in _META_NONEMPTY_SCHEMA_ARRAY_KEYS:
            ok = (
                isinstance(v, list)
                and bool(v)
                and all(
                    _fast_is_valid_draft202012_schema(el, nd, False, _verified)
                    for el in v
                )
            )
        elif k in ("properties", "$defs", "definitions", "dependentSchemas"):
            ok = isinstance(v, dict) and all(
                isinstance(pk, str)
                and _fast_is_valid_draft202012_schema(pv, nd, False, _verified)
                for pk, pv in v.items()
            )
        elif k == "patternProperties":
            ok = isinstance(v, dict) and all(
                isinstance(pk, str)
                and _compile_cached_regex(pk) is not None
                and _fast_is_valid_draft202012_schema(pv, nd, False, _verified)
                for pk, pv in v.items()
            )
        elif k == "dependencies":
            ok = isinstance(v, dict) and all(
                isinstance(dk, str)
                and (
                    _is_unique_str_array(dv)
                    or _fast_is_valid_draft202012_schema(dv, nd, False, _verified)
                )
                for dk, dv in v.items()
            )
        elif k == "$id":
            ok = (
                isinstance(v, str)
                and not any(ch.isspace() for ch in v)
                and _META_ID_RE.search(v) is not None
            )
        elif k == "$schema":
            ok = isinstance(v, str) and "://" in v and not any(ch.isspace() for ch in v)
        elif k in ("$ref", "$dynamicRef", "$recursiveRef"):
            ok = isinstance(v, str) and not any(ch.isspace() for ch in v)
        elif k in ("$anchor", "$dynamicAnchor", "$recursiveAnchor"):
            ok = isinstance(v, str) and _META_ANCHOR_RE.search(v) is not None
        else:
            ok = False
        if not ok:
            return False
    if _verified is not None and _depth <= 64:
        _verified.add(sid)
    return True


def _is_valid_schema_keyword_leaf(k: str, v: object) -> bool | None:
    """Return True/False for non-recursive Draft 2020-12 keywords, or None if recursive/unknown."""
    if k in _META_STR_KEYS:
        return isinstance(v, str)
    if k in _META_BOOL_KEYS:
        return isinstance(v, bool)
    if k in _META_NONNEG_INT_KEYS:
        return _is_non_neg_schema_int(v)
    if k in _META_NUM_KEYS:
        return _is_finite_schema_num(v)
    if k == "multipleOf":
        return _is_finite_schema_num(v) and v > 0  # type: ignore[operator]
    if k == "type":
        return (v in _SIMPLE_SCHEMA_TYPES if isinstance(v, str) else False) or (
            isinstance(v, list)
            and bool(v)
            and all(isinstance(t, str) and t in _SIMPLE_SCHEMA_TYPES for t in v)
            and len(set(v)) == len(v)
        )
    if k == "pattern":
        return isinstance(v, str) and _compile_cached_regex(v) is not None
    if k == "required":
        return _is_unique_str_array(v)
    if k in ("const", "default"):
        return True
    if k in ("enum", "examples"):
        return isinstance(v, list)
    if k == "$id":
        return (
            isinstance(v, str)
            and not any(ch.isspace() for ch in v)
            and _META_ID_RE.search(v) is not None
        )
    if k == "$schema":
        return isinstance(v, str) and "://" in v and not any(ch.isspace() for ch in v)
    if k in ("$ref", "$dynamicRef", "$recursiveRef"):
        return isinstance(v, str) and not any(ch.isspace() for ch in v)
    if k in ("$anchor", "$dynamicAnchor", "$recursiveAnchor"):
        return isinstance(v, str) and _META_ANCHOR_RE.search(v) is not None
    return None


def _prune_inner(node: object, depth: int = 0) -> tuple[bool, bool, object]:
    """Bottom-up O(N) Draft 2020-12 meta-schema validator returning (ok, has_bailout, pruned)."""
    if depth > 128:
        return (False, True, node)
    if isinstance(node, bool):
        return (True, False, node)
    if not isinstance(node, dict):
        return (False, False, node)
    if depth == 0 and (
        "$vocabulary" in node
        or node.get("$schema")
        not in (
            None,
            "https://json-schema.org/draft/2020-12/schema",
            "https://json-schema.org/draft/2020-12/schema#",
        )
    ):
        return (False, True, node)
    nd = depth + 1
    out: dict[object, object] = {}
    all_ok = True
    has_bailout = False
    for k, v in node.items():
        if not isinstance(k, str):
            all_ok = False
            has_bailout = True
            out[k] = v
            continue
        if k == "$vocabulary":
            ok_voc = isinstance(v, dict) and all(
                isinstance(vk, str)
                and "://" in vk
                and not any(c.isspace() for c in vk)
                and isinstance(vv, bool)
                for vk, vv in v.items()
            )
            if not ok_voc:
                all_ok = False
                if isinstance(v, dict) and all(
                    isinstance(vk, str) and isinstance(vv, bool)
                    for vk, vv in v.items()
                ):
                    has_bailout = True
                out[k] = v
            continue
        if k not in _OFFICIAL_202012_META_PROPS:
            continue
        if k in ("$anchor", "$dynamicAnchor", "$recursiveAnchor"):
            if not (isinstance(v, str) and _META_ANCHOR_RE.search(v) is not None):
                all_ok = False
                out[k] = v
            continue
        if k in ("$ref", "$dynamicRef", "$recursiveRef"):
            if not isinstance(v, str):
                all_ok = False
                out[k] = v
            elif any(ch.isspace() for ch in v):
                all_ok = False
                has_bailout = True
                out[k] = v
            continue
        if k == "pattern":
            if not (isinstance(v, str) and _compile_cached_regex(v) is not None):
                all_ok = False
                out[k] = v
            continue
        leaf_ok = _is_valid_schema_keyword_leaf(k, v)
        if leaf_ok is not None:
            if not leaf_ok:
                all_ok = False
                if (k in ("$id", "$schema") and isinstance(v, str)) or (
                    k in (*_META_NUM_KEYS, "multipleOf")
                    and isinstance(v, float)
                    and not math.isfinite(v)
                ):
                    has_bailout = True
                out[k] = v
            continue
        if k == "dependencies":
            if not isinstance(v, dict):
                all_ok = False
                out[k] = v
            else:
                bad_deps: dict[object, object] = {}
                non_str_deps = [dk for dk in v if not isinstance(dk, str)]
                for dk, dv in v.items():
                    if isinstance(dk, str) and not (
                        _is_unique_str_array(dv)
                        or _fast_is_valid_draft202012_schema(dv, nd, False)
                    ):
                        bad_deps[dk] = dv
                if bad_deps:
                    all_ok = False
                    if len(bad_deps) == 1:
                        out[k] = bad_deps
                    else:
                        first_dk = next(
                            dk for dk in set(mk for mk in v) if dk in bad_deps
                        )
                        out[k] = {first_dk: bad_deps[first_dk]}
                elif non_str_deps:
                    all_ok = False
                    has_bailout = True
                    out[k] = {dk: [] for dk in non_str_deps}
            continue
        if k == "dependentRequired":
            if not isinstance(v, dict):
                all_ok = False
                out[k] = v
            else:
                bad_dep_vals = {
                    dk: dv
                    for dk, dv in v.items()
                    if not _is_unique_str_array(dv)
                }
                non_str_dks = [dk for dk in v if not isinstance(dk, str)]
                if bad_dep_vals:
                    all_ok = False
                    if len(bad_dep_vals) == 1:
                        out[k] = bad_dep_vals
                    else:
                        first_dk = next(
                            dk for dk in set(mk for mk in v) if dk in bad_dep_vals
                        )
                        out[k] = {first_dk: bad_dep_vals[first_dk]}
                elif non_str_dks:
                    all_ok = False
                    has_bailout = True
                    out[k] = {dk: [] for dk in non_str_dks}
            continue
        if k in _META_SINGLE_SUBSCHEMA_KEYS:
            sub_ok, sub_bail, sub_pruned = _prune_inner(v, nd)
            if not sub_ok:
                all_ok = False
                if sub_bail:
                    has_bailout = True
                out[k] = sub_pruned
            continue
        if k in _META_NONEMPTY_SCHEMA_ARRAY_KEYS:
            if not isinstance(v, list) or not v:
                all_ok = False
                out[k] = v
            else:
                el_results = [_prune_inner(el, nd) for el in v]
                if not all(ok for ok, _, _ in el_results):
                    all_ok = False
                    if any(bail for _, bail, _ in el_results):
                        has_bailout = True
                    out[k] = [
                        True if ok else pruned for ok, _, pruned in el_results
                    ]
            continue
        if k in ("properties", "$defs", "definitions", "dependentSchemas"):
            if not isinstance(v, dict):
                all_ok = False
                out[k] = v
            else:
                bad_map: dict[object, object] = {}
                sub_bail = False
                non_str_pks: list[object] = []
                for pk, pv in v.items():
                    pv_ok, pv_bail, pv_pruned = _prune_inner(pv, nd)
                    if not pv_ok:
                        bad_map[pk] = pv_pruned
                        if pv_bail:
                            sub_bail = True
                    elif not isinstance(pk, str):
                        non_str_pks.append(pk)
                if bad_map:
                    all_ok = False
                    if sub_bail:
                        has_bailout = True
                        out[k] = {
                            pk: (bad_map[pk] if pk in bad_map else True)
                            for pk in v
                        }
                    elif len(bad_map) == 1:
                        out[k] = bad_map
                    else:
                        first_pk = next(
                            pk for pk in set(mk for mk in v) if pk in bad_map
                        )
                        out[k] = {first_pk: bad_map[first_pk]}
                elif non_str_pks:
                    all_ok = False
                    has_bailout = True
                    out[k] = {pk: True for pk in non_str_pks}
            continue
        if k == "patternProperties":
            if not isinstance(v, dict):
                all_ok = False
                out[k] = v
            else:
                bad_pat_vals: dict[object, object] = {}
                bad_pat_keys: list[object] = []
                sub_bail = False
                for pk, pv in v.items():
                    pk_ok = (
                        isinstance(pk, str)
                        and _compile_cached_regex(pk) is not None
                    )
                    pv_ok, pv_bail, pv_pruned = _prune_inner(pv, nd)
                    if not pv_ok:
                        bad_pat_vals[pk] = pv_pruned
                        if pv_bail:
                            sub_bail = True
                    if not pk_ok:
                        bad_pat_keys.append(pk)
                        if not isinstance(pk, str):
                            sub_bail = True
                if bad_pat_vals:
                    all_ok = False
                    if sub_bail:
                        has_bailout = True
                        out[k] = {
                            pk: (
                                bad_pat_vals[pk]
                                if pk in bad_pat_vals
                                else True
                            )
                            for pk in v
                        }
                    elif len(bad_pat_vals) == 1:
                        out[k] = bad_pat_vals
                    else:
                        first_pk = next(
                            pk
                            for pk in set(mk for mk in v)
                            if pk in bad_pat_vals
                        )
                        out[k] = {first_pk: bad_pat_vals[first_pk]}
                elif bad_pat_keys:
                    all_ok = False
                    if sub_bail:
                        has_bailout = True
                        out[k] = {pk: True for pk in v}
                    else:
                        out[k] = {pk: True for pk in bad_pat_keys}
            continue
    return (all_ok, has_bailout, out)


def _prune_bottom_up(node: object, depth: int = 0) -> tuple[bool, object]:
    """Single-pass bottom-up O(N) Draft 2020-12 meta-schema validator and sibling pruner."""
    all_ok, _, pruned = _prune_inner(node, depth)
    return (all_ok, pruned)


def _collect_valid_draft202012_node_ids(
    node: object, valid_ids: set[int], _depth: int = 0
) -> bool:
    """Single-pass bottom-up O(N) meta-validator recording every valid dict subschema id."""
    if _depth > 128:
        return False
    if isinstance(node, bool):
        return True
    if not isinstance(node, dict):
        return False
    nd = _depth + 1
    all_ok = True
    for k, v in node.items():
        if not isinstance(k, str):
            all_ok = False
            continue
        if k == "$vocabulary":
            if not isinstance(v, dict) or not all(
                isinstance(vk, str)
                and "://" in vk
                and not any(c.isspace() for c in vk)
                and isinstance(vv, bool)
                for vk, vv in v.items()
            ):
                all_ok = False
            continue
        if k not in _OFFICIAL_202012_META_PROPS:
            continue
        leaf_ok = _is_valid_schema_keyword_leaf(k, v)
        if leaf_ok is not None:
            if not leaf_ok:
                all_ok = False
            continue
        if k == "dependencies":
            if not isinstance(v, dict):
                all_ok = False
            else:
                for dk, dv in v.items():
                    if isinstance(dv, dict):
                        dv_ok = _collect_valid_draft202012_node_ids(
                            dv, valid_ids, nd
                        )
                    else:
                        dv_ok = isinstance(dv, bool) or _is_unique_str_array(dv)
                    if not (isinstance(dk, str) and dv_ok):
                        all_ok = False
            continue
        if k == "dependentRequired":
            if not isinstance(v, dict) or not all(
                isinstance(dk, str) and _is_unique_str_array(dv)
                for dk, dv in v.items()
            ):
                all_ok = False
            continue
        if k in _META_SINGLE_SUBSCHEMA_KEYS:
            if not _collect_valid_draft202012_node_ids(v, valid_ids, nd):
                all_ok = False
            continue
        if k in _META_NONEMPTY_SCHEMA_ARRAY_KEYS:
            if not isinstance(v, list) or not v:
                all_ok = False
            else:
                for el in v:
                    if not _collect_valid_draft202012_node_ids(el, valid_ids, nd):
                        all_ok = False
            continue
        if k in ("properties", "$defs", "definitions", "dependentSchemas"):
            if not isinstance(v, dict):
                all_ok = False
            else:
                for pk, pv in v.items():
                    pv_ok = _collect_valid_draft202012_node_ids(pv, valid_ids, nd)
                    if not (isinstance(pk, str) and pv_ok):
                        all_ok = False
            continue
        if k == "patternProperties":
            if not isinstance(v, dict):
                all_ok = False
            else:
                for pk, pv in v.items():
                    pk_ok = (
                        isinstance(pk, str)
                        and _compile_cached_regex(pk) is not None
                    )
                    pv_ok = _collect_valid_draft202012_node_ids(pv, valid_ids, nd)
                    if not (pk_ok and pv_ok):
                        all_ok = False
            continue
    if all_ok:
        valid_ids.add(id(node))
    return all_ok


def _prune_valid_subschemas(schema: dict, _depth: int = 0) -> dict:
    """Prune provably valid sibling Draft 2020-12 keywords/subschemas while preserving SchemaError parity."""
    _, has_bailout, pruned = _prune_inner(schema, _depth)
    if has_bailout:
        return schema
    return pruned  # type: ignore[return-value]


_CACHED_META_VALIDATOR_TRIPLE: tuple[object, object, object] | None = None


def _is_safe_meta_dict(val: object) -> bool:
    tv = type(val)
    return tv is dict or _classify_safe_uniq_subclass(tv) == "dict"


def _is_safe_meta_list(val: object) -> bool:
    tv = type(val)
    return tv is list or _classify_safe_uniq_subclass(tv) == "list"


def _is_meta_number(val: object) -> bool:
    tv = type(val)
    if tv is int or tv is float:
        return True
    if tv is bool or isinstance(val, _STD_JSON_NON_NUM):
        return False
    return isinstance(val, numbers.Number)


def _is_meta_non_neg_int(val: object) -> bool:
    tv = type(val)
    if tv is int:
        return val >= 0
    if tv is float:
        return val.is_integer() and val >= 0
    if tv is bool:
        return False
    try:
        return (
            isinstance(val, int)
            or (isinstance(val, float) and val.is_integer())
        ) and not (val < 0)
    except Exception:
        return False


def _is_meta_unique_str_array(val: object) -> bool:
    if not _is_safe_meta_list(val):
        return False
    assert isinstance(val, list)
    n = len(val)
    if n == 0:
        return True
    tset = set(map(type, val))
    if tset == {str}:
        return len(set(val)) == n
    if not all(isinstance(item, str) for item in val):
        return False
    if any(_classify_safe_uniq_subclass(t) != "str" for t in (tset - {str})):
        return False
    return len({str(item) for item in val}) == n


def _get_meta_format_hooks():
    js_mod = sys.modules.get("jsonschema")
    if js_mod is None:
        return (True, None, None, None)
    v_cls = getattr(js_mod, "Draft202012Validator", None)
    if v_cls is None:
        return (True, None, None, None)
    fc = getattr(v_cls, "FORMAT_CHECKER", None)
    if fc is None:
        return (True, None, None, False)
    checkers = getattr(fc, "checkers", None)
    if not isinstance(checkers, dict) or not hasattr(fc, "conforms"):
        return (False, None, None, None)
    conforms = fc.conforms
    uri_fn = conforms if "uri" in checkers else None
    uri_ref_fn = conforms if "uri-reference" in checkers else None
    rx_ent = checkers.get("regex")
    if rx_ent is None:
        rx_fn: object = False
    elif getattr(rx_ent[0], "__name__", "") == "is_regex":
        rx_fn = None
    else:
        rx_fn = conforms
    return (True, uri_fn, uri_ref_fn, rx_fn)


def _fast_is_valid_draft202012_meta_for_check(schema: object) -> bool:
    """Sound full-coverage Draft 2020-12 meta-schema validator across all 7 vocabularies."""
    hooks_ok, uri_fn, uri_ref_fn, rx_fn = _get_meta_format_hooks()
    if not hooks_ok:
        return False
    verified_heights: dict[int, int] = {}

    def _chk_fmt(fn, val: str, fmt_name: str) -> bool:
        try:
            return bool(fn(val, fmt_name))
        except Exception:
            return False

    def _chk_regex(pat: str, use_direct: bool = False) -> bool:
        if rx_fn is None:
            return (
                _compile_regex_direct(pat)
                if use_direct
                else _compile_cached_regex(pat)
            ) is not None
        if rx_fn is False:
            return True
        return _chk_fmt(rx_fn, pat, "regex")

    def _walk(node: object, depth: int) -> int:
        """Return non-negative subtree height if valid within depth <= 64, else -1."""
        if depth > 64:
            return -1
        if isinstance(node, bool):
            return 0
        if not _is_safe_meta_dict(node):
            return -1
        assert isinstance(node, dict)
        sid = id(node)
        prev_h = verified_heights.get(sid)
        if prev_h is not None:
            return prev_h if (depth + prev_h) <= 64 else -1
        nd = depth + 1
        max_child_h = 0
        for k, v in node.items():
            if type(k) is not str and not isinstance(k, str):
                continue
            if k not in _OFFICIAL_202012_META_PROPS:
                continue
            if k in _META_STR_KEYS:
                if not isinstance(v, str):
                    return -1
            elif k in _META_BOOL_KEYS:
                if not isinstance(v, bool):
                    return -1
            elif k in _META_NONNEG_INT_KEYS:
                if not _is_meta_non_neg_int(v):
                    return -1
            elif k in _META_NUM_KEYS:
                if not _is_meta_number(v):
                    return -1
            elif k == "multipleOf":
                if not _is_meta_number(v):
                    return -1
                try:
                    if not (not (v <= 0)):  # type: ignore[operator]
                        return -1
                except Exception:
                    return -1
            elif k == "type":
                if isinstance(v, str):
                    if v not in _SIMPLE_SCHEMA_TYPES:
                        return -1
                elif _is_safe_meta_list(v) and v:  # type: ignore[truthy-bool]
                    assert isinstance(v, list)
                    tset = set(map(type, v))
                    if tset == {str}:
                        if not (
                            set(v) <= _SIMPLE_SCHEMA_TYPES
                            and len(set(v)) == len(v)
                        ):
                            return -1
                    else:
                        if not all(isinstance(t, str) for t in v):
                            return -1
                        if any(
                            _classify_safe_uniq_subclass(t) != "str"
                            for t in (tset - {str})
                        ):
                            return -1
                        norm_ts = [str(t) for t in v]
                        if not (
                            set(norm_ts) <= _SIMPLE_SCHEMA_TYPES
                            and len(set(norm_ts)) == len(norm_ts)
                        ):
                            return -1
                else:
                    return -1
            elif k == "pattern":
                if not (isinstance(v, str) and _chk_regex(v)):
                    return -1
            elif k == "required":
                if not _is_meta_unique_str_array(v):
                    return -1
            elif k == "dependentRequired":
                if not _is_safe_meta_dict(v):
                    return -1
                assert isinstance(v, dict)
                for dk, dv in v.items():
                    if not (
                        isinstance(dk, str) and _is_meta_unique_str_array(dv)
                    ):
                        return -1
            elif k in ("const", "default"):
                continue
            elif k in ("enum", "examples"):
                if not _is_safe_meta_list(v):
                    return -1
            elif k in _META_SINGLE_SUBSCHEMA_KEYS:
                ch = _walk(v, nd)
                if ch < 0:
                    return -1
                if ch + 1 > max_child_h:
                    max_child_h = ch + 1
            elif k in _META_NONEMPTY_SCHEMA_ARRAY_KEYS:
                if not _is_safe_meta_list(v) or not v:  # type: ignore[truthy-bool]
                    return -1
                assert isinstance(v, list)
                for el in v:
                    ch = _walk(el, nd)
                    if ch < 0:
                        return -1
                    if ch + 1 > max_child_h:
                        max_child_h = ch + 1
            elif k in ("properties", "$defs", "definitions", "dependentSchemas"):
                if not _is_safe_meta_dict(v):
                    return -1
                assert isinstance(v, dict)
                for pk, pv in v.items():
                    if not isinstance(pk, str):
                        return -1
                    ch = _walk(pv, nd)
                    if ch < 0:
                        return -1
                    if ch + 1 > max_child_h:
                        max_child_h = ch + 1
            elif k == "patternProperties":
                if not _is_safe_meta_dict(v):
                    return -1
                assert isinstance(v, dict)
                use_dir = len(v) > 64
                for pk, pv in v.items():
                    if not (isinstance(pk, str) and _chk_regex(pk, use_dir)):
                        return -1
                    ch = _walk(pv, nd)
                    if ch < 0:
                        return -1
                    if ch + 1 > max_child_h:
                        max_child_h = ch + 1
            elif k == "dependencies":
                if not _is_safe_meta_dict(v):
                    return -1
                assert isinstance(v, dict)
                for dk, dv in v.items():
                    if not isinstance(dk, str):
                        return -1
                    if _is_meta_unique_str_array(dv):
                        continue
                    ch = _walk(dv, nd)
                    if ch < 0:
                        return -1
                    if ch + 1 > max_child_h:
                        max_child_h = ch + 1
            elif k == "$vocabulary":
                if not _is_safe_meta_dict(v):
                    return -1
                assert isinstance(v, dict)
                for vk, vv in v.items():
                    if not (isinstance(vk, str) and isinstance(vv, bool)):
                        return -1
                    if uri_fn is not None and not _chk_fmt(uri_fn, vk, "uri"):
                        return -1
            elif k == "$id":
                if not (
                    isinstance(v, str) and _META_ID_RE.search(v) is not None
                ):
                    return -1
                if uri_ref_fn is not None and not _chk_fmt(
                    uri_ref_fn, v, "uri-reference"
                ):
                    return -1
            elif k == "$schema":
                if not isinstance(v, str):
                    return -1
                if uri_fn is not None and not _chk_fmt(uri_fn, v, "uri"):
                    return -1
            elif k in ("$ref", "$dynamicRef", "$recursiveRef"):
                if not isinstance(v, str):
                    return -1
                if uri_ref_fn is not None and not _chk_fmt(
                    uri_ref_fn, v, "uri-reference"
                ):
                    return -1
            elif k in ("$anchor", "$dynamicAnchor", "$recursiveAnchor"):
                if not (
                    isinstance(v, str)
                    and _META_ANCHOR_RE.search(v) is not None
                ):
                    return -1
            else:
                return -1
        verified_heights[sid] = max_child_h
        return max_child_h

    return _walk(schema, 0) >= 0


def _run_stock_check_schema(validator_cls, target: object) -> None:
    global _CACHED_META_VALIDATOR_TRIPLE
    chk_fn = getattr(getattr(validator_cls, "check_schema", None), "__func__", None)
    if chk_fn is not None and hasattr(validator_cls, "META_SCHEMA"):
        triple = _CACHED_META_VALIDATOR_TRIPLE
        cur_fc = getattr(validator_cls, "FORMAT_CHECKER", None)
        if (
            triple is None
            or triple[0] is not validator_cls
            or triple[1] is not chk_fn
            or getattr(triple[2], "format_checker", None) is not cur_fc
        ):
            from jsonschema.validators import validator_for

            v_cls = validator_for(validator_cls.META_SCHEMA, default=validator_cls)
            meta_v = v_cls(
                schema=validator_cls.META_SCHEMA,
                format_checker=v_cls.FORMAT_CHECKER,
            )
            triple = (validator_cls, chk_fn, meta_v)
            _CACHED_META_VALIDATOR_TRIPLE = triple
        from jsonschema.exceptions import SchemaError

        for error in triple[2].iter_errors(target):  # type: ignore[attr-defined]
            raise SchemaError.create_from(error)
        return
    validator_cls.check_schema(target)


def _fast_check_schema(schema: object) -> None:
    cm = _active_core()
    custom_is_valid = (
        cm._fast_is_valid_draft202012_schema
        is not cm._DEFAULT_FAST_IS_VALID_DRAFT202012_SCHEMA
    )
    orig_get_v = _ORIG_GET_VALIDATOR_FNS.get(cm)
    validator_patched = "Draft202012Validator" in cm.__dict__ or (
        orig_get_v is not None
        and getattr(cm, "_get_draft202012_validator", None) is not orig_get_v
    )
    if not custom_is_valid and not validator_patched:
        if _fast_is_valid_draft202012_meta_for_check(schema):
            return
    else:
        is_valid_fn = (
            cm._fast_is_valid_draft202012_schema
            if custom_is_valid
            else _fast_is_valid_draft202012_schema
        )
        if not validator_patched and is_valid_fn(schema):
            return
    prune_fn = (
        cm._prune_valid_subschemas
        if cm._prune_valid_subschemas
        is not cm._DEFAULT_PRUNE_VALID_SUBSCHEMAS
        else _prune_valid_subschemas
    )
    run_stock_fn = (
        cm._run_stock_check_schema
        if cm._run_stock_check_schema
        is not cm._DEFAULT_RUN_STOCK_CHECK_SCHEMA
        else _run_stock_check_schema
    )
    target = prune_fn(schema) if isinstance(schema, dict) else schema
    validator_cls = cm._get_draft202012_validator()
    run_stock_fn(validator_cls, target)
    if target is not schema:
        run_stock_fn(validator_cls, schema)


def _always_true(_x: object) -> bool:
    return True


def _always_false(_x: object) -> bool:
    return False


def _fast_json_value(x: object) -> bool:
    tx = type(x)
    if tx in _SCALAR_JSON_TYPES:
        return True
    if tx is dict:
        for v in x.values():
            if type(v) not in _SCALAR_JSON_TYPES and not _fast_json_value(v):
                return False
        return True
    if tx is list:
        if not x or set(map(type, x)) <= _SCALAR_JSON_TYPES_SET:
            return True
        for el in x:
            if type(el) not in _SCALAR_JSON_TYPES and not _fast_json_value(el):
                return False
        return True
    if isinstance(x, (str, bool)) or _is_json_num(x):
        return True
    if isinstance(x, dict):
        for v in x.values():
            if not _fast_json_value(v):
                return False
        return True
    if isinstance(x, list):
        for el in x:
            if not _fast_json_value(el):
                return False
        return True
    return False


def _is_recursive_json_value_def(node: object, def_name: str) -> bool:
    if not isinstance(node, dict):
        return False
    core = {k: v for k, v in node.items() if k not in ("$comment", "title", "description")}
    comb = core.get("oneOf") if core.keys() == {"oneOf"} else core.get("anyOf") if core.keys() == {"anyOf"} else None
    if not isinstance(comb, list) or len(comb) != 6:
        return False
    self_ref = {"$ref": f"#/$defs/{def_name}"}
    expected = [
        {"type": "null"},
        {"type": "boolean"},
        {"type": "number"},
        {"type": "string"},
        {"type": "array", "items": self_ref},
        {"type": "object", "additionalProperties": self_ref},
    ]
    cleaned = [
        {k: v for k, v in arm.items() if k not in ("$comment", "title", "description")}
        for arm in comb
        if isinstance(arm, dict)
    ]
    return len(cleaned) == 6 and all(req in cleaned for req in expected)




def _json_equal(one: object, two: object) -> bool:
    if one is two:
        return True
    t1, t2 = type(one), type(two)
    if t1 is bool or t2 is bool:
        return t1 is t2 and one == two
    if t1 is str or t2 is str:
        return isinstance(one, str) and isinstance(two, str) and one == two
    if isinstance(one, (list, tuple)) and isinstance(two, (list, tuple)):
        return len(one) == len(two) and all(_json_equal(a, b) for a, b in zip(one, two))
    if (t1 is dict or t1 is OrderedDict) and (t2 is dict or t2 is OrderedDict):
        return (
            len(one) == len(two)  # type: ignore[arg-type]
            and one.keys() == two.keys()  # type: ignore[union-attr]
            and all(_json_equal(one[k], two[k]) for k in one)  # type: ignore[index,union-attr]
        )
    if isinstance(one, dict) and isinstance(two, dict):
        return len(one) == len(two) and all(
            k in two and _json_equal(v, two[k]) for k, v in one.items()
        )
    return not (isinstance(one, bool) or isinstance(two, bool)) and one == two


_UNBOOL_TRUE = object()
_UNBOOL_FALSE = object()
_PURE_DYN_REF_ALLOWED_KEYS = frozenset("$dynamicRef $comment title description".split())
_FAST_DICT_TYPES: frozenset[type] = frozenset((dict, OrderedDict))
_SCALAR_JSON_TYPES_SET: frozenset[type] = frozenset(_SCALAR_JSON_TYPES)
_EXTENDED_UNIQ_TYPES_SET: frozenset[type] = frozenset(
    (dict, OrderedDict, list, tuple, str, int, float, Decimal, bool, type(None))
)
_SAFE_UNIQ_SUBCLASS_METHODS: tuple[str, ...] = (
    "items",
    "keys",
    "values",
    "get",
    "__len__",
    "__getitem__",
    "__contains__",
    "__iter__",
    "__eq__",
    "__ne__",
    "__lt__",
    "__le__",
    "__gt__",
    "__ge__",
    "__hash__",
)
_SAFE_UNIQ_SUBCLASS_BASES: tuple[tuple[type, str], ...] = (
    (dict, "dict"),
    (list, "list"),
    (tuple, "tuple"),
    (str, "str"),
    (int, "int"),
)
_SAFE_UNIQ_SUBCLASS_CACHE: dict[type, str | None] = {}
_MISSING_METHOD = object()


def _classify_safe_uniq_subclass(tp: type) -> str | None:
    cached = _SAFE_UNIQ_SUBCLASS_CACHE.get(tp, _UNCOMPILED)
    if cached is not _UNCOMPILED:
        return cached  # type: ignore[return-value]
    res: str | None = None
    if type(tp) is type and not issubclass(tp, (bool, float)):
        for base_cls, kind in _SAFE_UNIQ_SUBCLASS_BASES:
            if issubclass(tp, base_cls):
                if all(
                    getattr(tp, m, _MISSING_METHOD)
                    is getattr(base_cls, m, _MISSING_METHOD)
                    for m in _SAFE_UNIQ_SUBCLASS_METHODS
                ):
                    res = kind
                break
    if len(_SAFE_UNIQ_SUBCLASS_CACHE) >= 512:
        _SAFE_UNIQ_SUBCLASS_CACHE.clear()
    _SAFE_UNIQ_SUBCLASS_CACHE[tp] = res
    return res


def _unbool_elem(
    val: object,
    _t: object = _UNBOOL_TRUE,
    _f: object = _UNBOOL_FALSE,
) -> object:
    if val is True:
        return _t
    if val is False:
        return _f
    return val


def _lazy_stock_uniq(seq: list) -> bool:
    from jsonschema._utils import uniq as _stock_uniq

    return _stock_uniq(seq)


def _uniq_key(val: object) -> object:
    try:
        return _strict_uniq_key(val)
    except _UniqBailout as exc:
        raise TypeError from exc


def _json_uniq(seq: list) -> bool:
    return _fast_uniq_parity(seq, _lazy_stock_uniq)


def _is_int_or_null(x: object) -> bool:
    if x is None or type(x) is int:
        return True
    return _is_json_int(x)


def _is_num_or_null(x: object) -> bool:
    tx = type(x)
    if x is None or tx is int or tx is float:
        return True
    return _is_json_num(x)


_FAST_INT_TYPES: frozenset[type] = frozenset((int,))
_FAST_NULL_TYPES: frozenset[type] = frozenset((type(None),))
_CONCRETE_JSON_TYPES_SET: frozenset[type] = frozenset(_CONCRETE_JSON_TYPES)
_DEFINITE_NON_NUM_EXACT: frozenset[type] = frozenset(
    {bool, str, list, dict, type(None), bytes, tuple, set, frozenset}
)
_DEFINITE_NON_STR_EXACT: frozenset[type] = frozenset(
    {int, float, bool, list, dict, type(None), bytes, tuple, set, frozenset}
)
_SCALAR_ITEM_ALLOWED_TYPES: dict[str, frozenset[type]] = {
    "number": _FAST_INT_FLOAT_TYPES,
    "integer": _FAST_INT_TYPES,
    "string": _FAST_STR_TYPES,
    "boolean": _FAST_BOOL_TYPES,
    "null": _FAST_NULL_TYPES,
}
_LOCALIZER_SUBRESOURCE_KEYS: frozenset[str] = frozenset(
    ("$id", "$schema", "$recursiveAnchor", "$vocabulary")
)
_LOCALIZER_DIRECT_FALLBACK_KEYS: frozenset[str] = frozenset(
    (
        "type",
        "const",
        "enum",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "multipleOf",
        "minLength",
        "maxLength",
        "pattern",
        "minItems",
        "maxItems",
        "minProperties",
        "maxProperties",
        "required",
        "format",
    )
)
_FAILED_DEF_SLOT: list[object] = [None]


class _UniqBailout(Exception):
    pass


def _strict_uniq_key(val: object) -> object:
    tv = type(val)
    if tv is str:
        return ("s", val)
    if tv is int:
        return ("d", val)
    if tv is float:
        if math.isnan(val):
            raise _UniqBailout
        return ("d", val)
    if tv is bool:
        return ("b", val)
    if val is None:
        return ("n",)
    if tv is Decimal:
        if val.is_nan():
            raise _UniqBailout
        return ("d", val)
    if tv is list or tv is tuple:
        return ("a", tuple(_strict_uniq_key(el) for el in val))
    if tv is dict or tv is OrderedDict:
        has_sub_k = False
        for k in val:
            tk = type(k)
            if tk is not str:
                if _classify_safe_uniq_subclass(tk) == "str":
                    has_sub_k = True
                else:
                    raise _UniqBailout
        if not has_sub_k:
            return ("o", tuple((k, _strict_uniq_key(val[k])) for k in sorted(val)))
        return (
            "o",
            tuple(
                (str(k) if type(k) is not str else k, _strict_uniq_key(val[k]))
                for k in sorted(val)
            ),
        )
    sub_kind = _classify_safe_uniq_subclass(tv)
    if sub_kind is not None:
        if sub_kind == "str":
            return ("s", str(val))
        if sub_kind == "int":
            return ("d", int(val))
        if sub_kind == "list" or sub_kind == "tuple":
            return ("a", tuple(_strict_uniq_key(el) for el in val))
        if sub_kind == "dict":
            has_sub_k = False
            for k in val:  # type: ignore[union-attr]
                tk = type(k)
                if tk is not str:
                    if _classify_safe_uniq_subclass(tk) == "str":
                        has_sub_k = True
                    else:
                        raise _UniqBailout
            if not has_sub_k:
                return (
                    "o",
                    tuple((k, _strict_uniq_key(val[k])) for k in sorted(val)),  # type: ignore[index,arg-type]
                )
            return (
                "o",
                tuple(
                    (
                        str(k) if type(k) is not str else k,
                        _strict_uniq_key(val[k]),  # type: ignore[index]
                    )
                    for k in sorted(val)  # type: ignore[arg-type]
                ),
            )
    raise _UniqBailout


def _uniq_key_qnan(
    val: object,
    allow_dec_qnan: bool,
    live_nans: list[object],
    hit_qnan: list[bool],
) -> object:
    tv = type(val)
    if tv is str:
        return ("s", val)
    if tv is int:
        return ("d", val)
    if tv is float:
        if math.isnan(val):
            hit_qnan[0] = True
            live_nans.append(val)
            return ("q", id(val))
        return ("d", val)
    if tv is bool:
        return ("b", val)
    if val is None:
        return ("n",)
    if tv is Decimal:
        if val.is_nan():
            if not allow_dec_qnan or val.is_snan():
                raise _UniqBailout
            hit_qnan[0] = True
            live_nans.append(val)
            return ("q", id(val))
        return ("d", val)
    if tv is list or tv is tuple:
        return (
            "a",
            tuple(
                _uniq_key_qnan(el, allow_dec_qnan, live_nans, hit_qnan)
                for el in val
            ),
        )
    if tv is dict or tv is OrderedDict:
        has_sub_k = False
        for k in val:
            tk = type(k)
            if tk is not str:
                if _classify_safe_uniq_subclass(tk) == "str":
                    has_sub_k = True
                else:
                    raise _UniqBailout
        if not has_sub_k:
            return (
                "o",
                tuple(
                    (
                        k,
                        _uniq_key_qnan(
                            val[k], allow_dec_qnan, live_nans, hit_qnan
                        ),
                    )
                    for k in sorted(val)
                ),
            )
        return (
            "o",
            tuple(
                (
                    str(k) if type(k) is not str else k,
                    _uniq_key_qnan(
                        val[k], allow_dec_qnan, live_nans, hit_qnan
                    ),
                )
                for k in sorted(val)
            ),
        )
    sub_kind = _classify_safe_uniq_subclass(tv)
    if sub_kind is not None:
        if sub_kind == "str":
            return ("s", str(val))
        if sub_kind == "int":
            return ("d", int(val))
        if sub_kind == "list" or sub_kind == "tuple":
            return (
                "a",
                tuple(
                    _uniq_key_qnan(el, allow_dec_qnan, live_nans, hit_qnan)
                    for el in val  # type: ignore[union-attr]
                ),
            )
        if sub_kind == "dict":
            has_sub_k = False
            for k in val:  # type: ignore[union-attr]
                tk = type(k)
                if tk is not str:
                    if _classify_safe_uniq_subclass(tk) == "str":
                        has_sub_k = True
                    else:
                        raise _UniqBailout
            if not has_sub_k:
                return (
                    "o",
                    tuple(
                        (
                            k,
                            _uniq_key_qnan(
                                val[k], allow_dec_qnan, live_nans, hit_qnan  # type: ignore[index]
                            ),
                        )
                        for k in sorted(val)  # type: ignore[arg-type]
                    ),
                )
            return (
                "o",
                tuple(
                    (
                        str(k) if type(k) is not str else k,
                        _uniq_key_qnan(
                            val[k], allow_dec_qnan, live_nans, hit_qnan  # type: ignore[index]
                        ),
                    )
                    for k in sorted(val)  # type: ignore[arg-type]
                ),
            )
    raise _UniqBailout


def _fast_uniq_parity(seq: list, fallback_uniq) -> bool:
    n = len(seq)
    if n <= 1:
        return True
    tset = set(map(type, seq))
    if (
        tset <= _FAST_STR_TYPES
        or tset <= _FAST_INT_TYPES
        or tset <= _FAST_BOOL_TYPES
        or tset <= _FAST_NULL_TYPES
    ):
        return len(set(seq)) == n
    if tset <= _FAST_INT_FLOAT_TYPES:
        try:
            if not math.isnan(sum(seq)):
                return len(set(seq)) == n
        except OverflowError:
            pass
    extra_types = tset - _EXTENDED_UNIQ_TYPES_SET
    if extra_types:
        for et in extra_types:
            if _classify_safe_uniq_subclass(et) is None:
                return fallback_uniq(seq)
    dict_mode = (
        (tset <= _FAST_DICT_TYPES)
        if not extra_types
        else all(
            (t in _FAST_DICT_TYPES or _classify_safe_uniq_subclass(t) == "dict")
            for t in tset
        )
    )
    pure_scalar_mode = (not extra_types) and (tset <= _SCALAR_JSON_TYPES_SET)
    try:
        seen: set[object] = set()
        for idx, item in enumerate(seq):
            key = _strict_uniq_key(item)
            if key in seen:
                if not dict_mode and not pure_scalar_mode:
                    for rem in seq[idx + 1 :]:
                        _strict_uniq_key(rem)
                return False
            seen.add(key)
        return True
    except _UniqBailout:
        pass

    if not dict_mode:
        try:
            sort = sorted(_unbool_elem(i) for i in seq)
        except (NotImplementedError, TypeError):
            pass
        else:
            for idx_s in range(len(sort) - 1):
                if _json_equal(sort[idx_s], sort[idx_s + 1]):
                    return False
            return True

    live_nans: list[object] = []
    hit_qnan = [False]
    try:
        seen_q: set[object] = set()
        for item in seq:
            key = _uniq_key_qnan(item, True, live_nans, hit_qnan)
            if key in seen_q:
                return False
            seen_q.add(key)
        return True
    except _UniqBailout:
        return fallback_uniq(seq)


class _LocalizerCacheTLS(_thread._local):
    """Per-thread container evaluation cache cleared before every yield and on exit."""

    __slots__ = ("active", "cache", "fail_idx", "current_cache", "current_fail_idx")

    def __init__(self) -> None:
        self.active: bool = False
        self.cache: dict[tuple[int, int], tuple[object, bool]] = {}
        self.fail_idx: dict[tuple[int, int], tuple[object, int]] = {}
        self.current_cache: dict[tuple[int, int], tuple[object, bool]] | None = None
        self.current_fail_idx: dict[tuple[int, int], tuple[object, int]] | None = None


def _check_num_array(x: object) -> bool:
    if not isinstance(x, list):
        return False
    if not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_INT_FLOAT_TYPES:
        return True
    if tset & _DEFINITE_NON_NUM_EXACT:
        return False
    for el in x:
        if not _is_json_num(el):
            return False
    return True


def _check_int_array(x: object) -> bool:
    if not isinstance(x, list):
        return False
    if not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_INT_TYPES:
        return True
    if tset & _DEFINITE_NON_NUM_EXACT:
        return False
    for el in x:
        if not _is_json_int(el):
            return False
    return True


def _check_str_array(x: object) -> bool:
    if not isinstance(x, list):
        return False
    if not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_STR_TYPES:
        return True
    if tset & _DEFINITE_NON_STR_EXACT:
        return False
    for el in x:
        if not isinstance(el, str):
            return False
    return True


def _check_bool_array(x: object) -> bool:
    return isinstance(x, list) and (not x or set(map(type, x)) <= _FAST_BOOL_TYPES)


def _check_num_items_only(x: object) -> bool:
    if not isinstance(x, list) or not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_INT_FLOAT_TYPES:
        return True
    if tset & _DEFINITE_NON_NUM_EXACT:
        return False
    for el in x:
        if not _is_json_num(el):
            return False
    return True


def _check_int_items_only(x: object) -> bool:
    if not isinstance(x, list) or not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_INT_TYPES:
        return True
    if tset & _DEFINITE_NON_NUM_EXACT:
        return False
    for el in x:
        if not _is_json_int(el):
            return False
    return True


def _check_str_items_only(x: object) -> bool:
    if not isinstance(x, list) or not x:
        return True
    tset = set(map(type, x))
    if tset <= _FAST_STR_TYPES:
        return True
    if tset & _DEFINITE_NON_STR_EXACT:
        return False
    for el in x:
        if not isinstance(el, str):
            return False
    return True


def _check_bool_items_only(x: object) -> bool:
    return (not isinstance(x, list)) or (not x) or (set(map(type, x)) <= _FAST_BOOL_TYPES)


def _has_subresource_bailout(node: dict) -> bool:
    if (
        "$id" in node
        or "$vocabulary" in node
        or "$recursiveAnchor" in node
        or "$recursiveRef" in node
    ):
        return True
    sc = node.get("$schema")
    return sc is not None and sc not in _DRAFT202012_SCHEMA_URIS


def _pure_simple_type_of_subschema(sub: object) -> str | None:
    if not isinstance(sub, dict) or "type" not in sub:
        return None
    if _has_subresource_bailout(sub):
        return None
    tv = sub["type"]
    if not isinstance(tv, str):
        return None
    for k in sub:
        if (
            k != "type"
            and k != "$schema"
            and k not in _ANNOTATION_ONLY_KEYS
            and not k.startswith("x-")
        ):
            return None
    return tv


def _slow_multi_type_predicate(ts: list[str]):
    preds = tuple(_check_type_predicate(t) for t in ts)
    if len(preds) == 2:
        p0, p1 = preds
        return lambda x, _p0=p0, _p1=p1: _p0(x) or _p1(x)
    if len(preds) == 3:
        p0, p1, p2 = preds
        return lambda x, _p0=p0, _p1=p1, _p2=p2: _p0(x) or _p1(x) or _p2(x)

    def _multi_type(x: object, _p=preds) -> bool:
        for fn in _p:
            if fn(x):
                return True
        return False

    return _multi_type


def _check_type_predicate(ts: str | list[str]):
    if isinstance(ts, str):
        if ts == "string":
            return lambda x: isinstance(x, str)
        if ts == "object":
            return lambda x: isinstance(x, dict)
        if ts == "array":
            return lambda x: isinstance(x, list)
        if ts == "boolean":
            return lambda x: isinstance(x, bool)
        if ts == "null":
            return lambda x: x is None
        return _is_json_int if ts == "integer" else _is_json_num
    tset = frozenset(ts)
    if len(tset) == 2 and "null" in tset:
        if "string" in tset:
            return lambda x: x is None or isinstance(x, str)
        if "integer" in tset:
            return _is_int_or_null
        if "number" in tset:
            return _is_num_or_null
        if "boolean" in tset:
            return lambda x: x is None or isinstance(x, bool)
        if "object" in tset:
            return lambda x: x is None or isinstance(x, dict)
        if "array" in tset:
            return lambda x: x is None or isinstance(x, list)
    slow = _slow_multi_type_predicate(ts)
    exact: set[type] = set()
    if "string" in tset:
        exact.add(str)
    if "boolean" in tset:
        exact.add(bool)
    if "null" in tset:
        exact.add(type(None))
    if "object" in tset:
        exact.add(dict)
    if "array" in tset:
        exact.add(list)
    if "number" in tset:
        exact.add(int)
        exact.add(float)
        ok_num = frozenset(exact)

        def _tset_num(
            x: object,
            _ok: frozenset = ok_num,
            _cjs: frozenset = _CONCRETE_JSON_TYPES_SET,
            _fb=slow,
        ) -> bool:
            tx = type(x)
            if tx in _ok:
                return True
            if tx in _cjs:
                return False
            return _fb(x)

        return _tset_num
    if "integer" in tset:
        exact.add(int)
        ok_int = frozenset(exact)

        def _tset_int(
            x: object,
            _ok: frozenset = ok_int,
            _cjs: frozenset = _CONCRETE_JSON_TYPES_SET,
            _fb=slow,
        ) -> bool:
            tx = type(x)
            if tx in _ok:
                return True
            if tx is float:
                return x.is_integer()
            if tx in _cjs:
                return False
            return _fb(x)

        return _tset_int
    ok_other = frozenset(exact)

    def _tset_other(
        x: object,
        _ok: frozenset = ok_other,
        _cjs: frozenset = _CONCRETE_JSON_TYPES_SET,
        _fb=slow,
    ) -> bool:
        tx = type(x)
        if tx in _ok:
            return True
        if tx in _cjs:
            return False
        return _fb(x)

    return _tset_other


_SCALAR4_EXACT_TYPES: frozenset[type] = frozenset((str, int, float, bool))


def _unconditional_exact_types(sub: object) -> frozenset[type]:
    """Return concrete scalar Python types unconditionally valid under ``sub``."""
    if sub is True:
        return _CONCRETE_JSON_TYPES_SET
    if not isinstance(sub, dict) or _has_subresource_bailout(sub):
        return frozenset()
    vkeys = {
        k
        for k in sub
        if k != "$schema"
        and k not in _ANNOTATION_ONLY_KEYS
        and not k.startswith("x-")
    }
    if not vkeys:
        return _CONCRETE_JSON_TYPES_SET
    if vkeys != {"type"}:
        return frozenset()
    tv = sub["type"]
    tlist = (tv,) if isinstance(tv, str) else tv
    if not isinstance(tlist, (list, tuple)):
        return frozenset()
    out: set[type] = set()
    for t in tlist:
        if t == "string":
            out.add(str)
        elif t == "integer":
            out.add(int)
        elif t == "number":
            out.update((int, float))
        elif t == "boolean":
            out.add(bool)
        elif t == "null":
            out.add(type(None))
    return frozenset(out)


def _build_c_set_prop_names_validator(pn_fn):
    """Lock-free bounded ``x.keys() <= valid_keys`` memoizer for ``propertyNames``."""
    vk_box: list[frozenset[str]] = [frozenset()]

    def _pn_check(x: object, _fn=pn_fn, _box=vk_box) -> bool:
        if type(x) is dict:
            vk = _box[0]
            if x.keys() <= vk:
                return True
            added: list[str] = []
            for k in x:
                if type(k) is str and k in vk:
                    continue
                if not _fn(k):
                    return False
                if type(k) is str and len(k) <= 256:
                    added.append(k)
            if added:
                _box[0] = (
                    frozenset(added)
                    if (len(vk) + len(added) > 4096)
                    else (vk | frozenset(added))
                )
            return True
        if not isinstance(x, dict):
            return True
        vk = _box[0]
        for k in x:
            if type(k) is str and k in vk:
                continue
            if not _fn(k):
                return False
        return True

    return _pn_check


def _scalar_bucket(val: object) -> str | None:
    for py_t, b in (
        (type(None), "null"),
        (bool, "boolean"),
        ((int, float), "number"),
        (str, "string"),
        (list, "array"),
        (dict, "object"),
    ):
        if isinstance(val, py_t):
            return b
    return None


_BUCKET_IN_PROGRESS = object()
_DISC_IN_PROGRESS = object()


def _compile_enum_matcher_info(ev: list) -> tuple[object, bool]:
    """Compile Draft 2020-12 ``enum`` list into a type-partitioned O(1) matcher + pure-JSON flag."""
    if not ev:
        return (_always_false, True)
    tset = set(map(type, ev))
    if tset == {str}:
        ss = frozenset(ev)
        return ((lambda x, _s=ss: isinstance(x, str) and x in _s), True)
    if tset == {str, type(None)}:
        ss_null = frozenset(v for v in ev if v is not None)
        return (
            (lambda x, _s=ss_null: x is None or (isinstance(x, str) and x in _s)),
            True,
        )
    if tset <= _FAST_INT_FLOAT_TYPES:
        ns_pure = frozenset(ev)

        def _num_enum(x: object, _ns: frozenset = ns_pure) -> bool:
            tx = type(x)
            if tx is int or tx is float:
                return x in _ns
            if tx is bool or not _is_json_num(x):
                return False
            try:
                return x in _ns
            except TypeError:
                return any(x == v for v in _ns)

        return (_num_enum, True)

    strs: list[str] = []
    nums: list[object] = []
    has_none = False
    has_true = False
    has_false = False
    struct_keys_list: list[object] = []
    struct_orig_list: list[object] = []
    fallback_list: list[object] = []
    all_json_items = True

    for v in ev:
        tv = type(v)
        if v is None:
            has_none = True
        elif tv is bool:
            if v:
                has_true = True
            else:
                has_false = True
        elif tv is str:
            strs.append(v)
        elif tv is int or tv is float:
            nums.append(v)
        elif tv is dict or tv is list:
            try:
                struct_keys_list.append(_strict_uniq_key(v))
                struct_orig_list.append(v)
            except _UniqBailout:
                all_json_items = False
                fallback_list.append(v)
        elif isinstance(v, str):
            strs.append(v)
        elif _is_json_num(v):
            all_json_items = False
            try:
                hash(v)
            except TypeError:
                vt_bail = tuple(ev)

                def _linear_enum(x: object, _vs=vt_bail) -> bool:
                    for item in _vs:
                        if _json_equal(x, item):
                            return True
                    return False

                return (_linear_enum, False)
            nums.append(v)
        else:
            all_json_items = False
            fallback_list.append(v)

    ss_mix = frozenset(strs)
    ns_mix = frozenset(nums)
    sk_mix = frozenset(struct_keys_list)
    so_mix = tuple(struct_orig_list)
    fb_mix = tuple(fallback_list)

    def _mixed_enum(
        x: object,
        _ss: frozenset = ss_mix,
        _ns: frozenset = ns_mix,
        _hn: bool = has_none,
        _ht: bool = has_true,
        _hf: bool = has_false,
        _sk: frozenset = sk_mix,
        _so: tuple = so_mix,
        _fb: tuple = fb_mix,
    ) -> bool:
        tx = type(x)
        if tx is str:
            return x in _ss
        if tx is int or tx is float:
            return x in _ns
        if x is None:
            return _hn
        if tx is bool:
            return _ht if x else _hf
        if tx is dict or tx is list:
            if _sk:
                try:
                    if _strict_uniq_key(x) in _sk:
                        return True
                except _UniqBailout:
                    for sv in _so:
                        if _json_equal(x, sv):
                            return True
            if _fb:
                for fv in _fb:
                    if _json_equal(x, fv):
                        return True
            return False
        if isinstance(x, str):
            return x in _ss
        if _is_json_num(x):
            if _ns:
                try:
                    if x in _ns:
                        return True
                except TypeError:
                    for nv in _ns:
                        if x == nv:
                            return True
            if _fb:
                for fv in _fb:
                    if _json_equal(x, fv):
                        return True
            return False
        if isinstance(x, (dict, list, tuple)):
            for sv in _so:
                if _json_equal(x, sv):
                    return True
        for fv in _fb:
            if _json_equal(x, fv):
                return True
        return False

    return (_mixed_enum, all_json_items)


def _compile_enum_matcher(ev: list):
    return _compile_enum_matcher_info(ev)[0]


_INVALID_JSON_PTR_TILDE_RE = re.compile(r"~(?![01])")
_PY_TYPE_TO_SCHEMA_BUCKET: dict[type, str] = {
    type(None): "null",
    bool: "boolean",
    int: "number",
    float: "number",
    str: "string",
    list: "array",
    dict: "object",
}


def _unquote_fragment(s: str) -> str:
    if "%" not in s:
        return s
    from urllib.parse import unquote as _uq

    return _uq(s)


def _subtree_has_nested_id(node: object) -> bool:
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if "$id" in cur:
                return True
            stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            stack.extend(el for el in cur if isinstance(el, (dict, list)))
    return False


def _index_schema_anchors_and_ids(
    root_schema: dict,
) -> tuple[dict[str, dict], bool]:
    """Index official Draft 2020-12 ``$anchor``/``$dynamicAnchor`` targets and detect non-``$defs`` nested ``$id``."""
    anchors: dict[str, dict] = {}
    dup_names: set[str] = set()
    has_nested_id = False
    stack: list[tuple[dict, bool, bool]] = [(root_schema, True, False)]
    seen_ids: set[int] = set()
    while stack:
        d, is_root, in_defs = stack.pop()
        did = id(d)
        if did in seen_ids:
            continue
        seen_ids.add(did)
        if not is_root and "$id" in d:
            if not in_defs:
                has_nested_id = True
            continue
        for ak in ("$anchor", "$dynamicAnchor"):
            av = d.get(ak)
            if isinstance(av, str):
                prev = anchors.get(av)
                if prev is not None and prev is not d:
                    dup_names.add(av)
                else:
                    anchors[av] = d
        for sk in _META_SINGLE_SUBSCHEMA_KEYS:
            sv = d.get(sk)
            if isinstance(sv, dict):
                stack.append((sv, False, in_defs))
        for lk in _META_NONEMPTY_SCHEMA_ARRAY_KEYS:
            lv = d.get(lk)
            if isinstance(lv, list):
                for el in lv:
                    if isinstance(el, dict):
                        stack.append((el, False, in_defs))
        for mk in (
            "properties",
            "$defs",
            "definitions",
            "dependentSchemas",
            "patternProperties",
        ):
            mv = d.get(mk)
            if isinstance(mv, dict):
                next_in_defs = in_defs or mk in ("$defs", "definitions")
                for el in mv.values():
                    if isinstance(el, dict):
                        stack.append((el, False, next_in_defs))
        if not in_defs:
            for k, kv in d.items():
                if (
                    isinstance(k, str)
                    and k.startswith("x-")
                    and isinstance(kv, (dict, list))
                ):
                    if _subtree_has_nested_id(kv):
                        has_nested_id = True
    for dn in dup_names:
        anchors.pop(dn, None)
    return anchors, has_nested_id


def _resolve_internal_ref(
    root_schema: dict,
    ref: object,
    anchors: dict[str, dict] | None = None,
    has_nested_id: bool = False,
    *,
    is_dynamic: bool = False,
    anchors_box: list[tuple[dict[str, dict], bool] | None] | None = None,
) -> dict | bool | None:
    """Resolve ``#``, ``#anchor``, ``#/json/pointer``, or self-URI safely within a single Draft 2020-12 resource."""
    if not isinstance(ref, str) or any(ch.isspace() for ch in ref):
        return None
    if not ref.startswith("#"):
        root_id = root_schema.get("$id")
        if not isinstance(root_id, str) or any(ch.isspace() for ch in root_id):
            return None
        if root_id.count("#") > 1:
            return None
        base_id = root_id.rstrip("#")
        if "://" not in base_id or "?" in base_id or "#" in base_id:
            return None
        joined_base, raw_frag = urldefrag(urljoin(base_id, ref))
        if joined_base != base_id:
            return None
        ref = "#" + raw_frag
    if ref == "#" and not is_dynamic:
        return root_schema
    frag = _unquote_fragment(ref[1:])
    if is_dynamic or not frag.startswith("/"):
        if anchors is None:
            if anchors_box is not None:
                cached_anc = anchors_box[0]
                if cached_anc is None:
                    cached_anc = _index_schema_anchors_and_ids(root_schema)
                    anchors_box[0] = cached_anc
                anchors, has_nested_id = cached_anc
            else:
                anchors, has_nested_id = _index_schema_anchors_and_ids(
                    root_schema
                )
        if is_dynamic and has_nested_id:
            return None
        if ref == "#":
            return root_schema
        if not frag.startswith("/"):
            if has_nested_id:
                return None
            return anchors.get(frag)
    cur: object = root_schema
    for raw_part in frag[1:].split("/"):
        if "~" in raw_part:
            if _INVALID_JSON_PTR_TILDE_RE.search(raw_part) is not None:
                return None
            part = raw_part.replace("~1", "/").replace("~0", "~")
        else:
            part = raw_part
        if isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif isinstance(cur, list):
            if not (
                part == "0"
                or (part.isascii() and part.isdigit() and part[0] != "0")
            ):
                return None
            p_i = int(part)
            if p_i < 0 or p_i >= len(cur):
                return None
            cur = cur[p_i]
        else:
            return None
        if isinstance(cur, dict) and cur is not root_schema and "$id" in cur:
            return None
    return cur if isinstance(cur, (dict, bool)) else None


def _lookup_ref_for_analysis(
    ref: object,
    root_defs: dict[str, object],
    resolve_ref=None,
    *,
    is_dynamic: bool = False,
) -> object:
    if resolve_ref is not None:
        if is_dynamic:
            try:
                return resolve_ref(ref, is_dynamic=True)
            except TypeError:
                return None
        return resolve_ref(ref)
    if (
        not is_dynamic
        and isinstance(ref, str)
        and ref.startswith("#/$defs/")
        and "/" not in ref[8:]
        and "~" not in ref[8:]
        and "%" not in ref[8:]
    ):
        return root_defs.get(ref[8:])
    return None


def _inferred_type_buckets(
    sub: object,
    root_defs: dict[str, object],
    depth: int = 0,
    memo: dict[int, object] | None = None,
    resolve_ref=None,
) -> set[str] | frozenset[str] | None:
    if depth > 64 or not isinstance(sub, dict):
        return None
    if depth > 0 and "$id" in sub:
        return None
    sid = id(sub)
    if memo is not None:
        cached = memo.get(sid, _UNCOMPILED)
        if cached is _BUCKET_IN_PROGRESS:
            return None
        if cached is not _UNCOMPILED:
            return cached  # type: ignore[return-value]
        memo[sid] = _BUCKET_IN_PROGRESS
    res: frozenset[str] | None = None
    if "type" in sub:
        tv = sub["type"]
        raw = (tv,) if isinstance(tv, str) else tv
        if (
            isinstance(raw, (tuple, list))
            and raw
            and all(isinstance(t, str) for t in raw)
        ):
            res = frozenset(
                "number" if t in ("integer", "number") else t for t in raw
            )
    if res is None and "const" in sub:
        b = _scalar_bucket(sub["const"])
        if b is not None:
            res = frozenset((b,))
    if res is None and "enum" in sub and isinstance(sub["enum"], list) and sub["enum"]:
        eb: set[str] = set()
        for ev in sub["enum"]:
            b = _scalar_bucket(ev)
            if b is None:
                eb.clear()
                break
            eb.add(b)
        if eb:
            res = frozenset(eb)
    if res is None:
        for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
            if rk in sub:
                tgt = _lookup_ref_for_analysis(
                    sub.get(rk), root_defs, resolve_ref, is_dynamic=is_dyn
                )
                if tgt is not None:
                    rb = _inferred_type_buckets(
                        tgt, root_defs, depth + 1, memo, resolve_ref
                    )
                    if rb:
                        res = (
                            frozenset(rb)
                            if res is None
                            else (res & frozenset(rb))
                        )
    if res is None:
        a_arms = sub.get("allOf")
        if isinstance(a_arms, list) and a_arms:
            inter: set[str] | None = None
            for arm in a_arms:
                ab = _inferred_type_buckets(
                    arm, root_defs, depth + 1, memo, resolve_ref
                )
                if ab:
                    inter = set(ab) if inter is None else (inter & set(ab))
            if inter:
                res = frozenset(inter)
    if res is None:
        for comb_k in ("oneOf", "anyOf"):
            arms = sub.get(comb_k)
            if isinstance(arms, list) and arms:
                ub: set[str] = set()
                ok_arms = True
                for arm in arms:
                    ab = _inferred_type_buckets(
                        arm, root_defs, depth + 1, memo, resolve_ref
                    )
                    if not ab:
                        ok_arms = False
                        break
                    ub |= ab
                if ok_arms and ub:
                    res = frozenset(ub)
                    break
    if memo is not None:
        memo[sid] = res
    return res


def _disc_compile_tag_key(val: object) -> object:
    tv = type(val)
    if tv is str:
        return ("s", val)
    if tv is int:
        return ("n", val)
    if tv is float:
        return ("n", val) if math.isfinite(val) else _UNCOMPILED
    if tv is bool:
        return ("b", val)
    if val is None:
        return ("z",)
    return _UNCOMPILED


def _disc_runtime_tag_key(dv: object, has_num: bool) -> object:
    tdv = type(dv)
    if tdv is str:
        return ("s", dv)
    if tdv is int:
        return ("n", dv)
    if tdv is float:
        return _UNCOMPILED if math.isnan(dv) else ("n", dv)
    if tdv is bool:
        return ("b", dv)
    if dv is None:
        return ("z",)
    if isinstance(dv, str):
        return ("s", dv)
    if has_num and _is_json_num(dv):
        if dv != dv:
            return _UNCOMPILED
        return ("n", dv)
    return _UNCOMPILED


def _extract_conjunctive_prop_tags(
    psub: object,
    root_defs: dict[str, object],
    depth: int = 0,
    resolve_ref=None,
) -> dict[object, object] | None:
    """Return finite scalar tag map ``{tag_key: raw_val}`` required by ``psub``, or None."""
    if depth > 5 or not isinstance(psub, dict):
        return None
    if _has_subresource_bailout(psub):
        return None
    tags: dict[object, object] | None = None
    type_pred = None
    if "type" in psub:
        tv = psub["type"]
        if (isinstance(tv, str) and tv in _SIMPLE_SCHEMA_TYPES) or (
            isinstance(tv, list)
            and tv
            and all(isinstance(t, str) and t in _SIMPLE_SCHEMA_TYPES for t in tv)
        ):
            type_pred = _check_type_predicate(tv)
    if "const" in psub:
        cv = psub["const"]
        tk = _disc_compile_tag_key(cv)
        if tk is _UNCOMPILED:
            return None
        tags = {tk: cv}
    if "enum" in psub and isinstance(psub["enum"], list):
        etags: dict[object, object] = {}
        ok_e = True
        for ev in psub["enum"]:
            tk = _disc_compile_tag_key(ev)
            if tk is _UNCOMPILED:
                ok_e = False
                break
            etags.setdefault(tk, ev)
        if ok_e:
            tags = (
                etags
                if tags is None
                else {tk: rv for tk, rv in tags.items() if tk in etags}
            )
    for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
        if rk in psub:
            rtgt = _lookup_ref_for_analysis(
                psub.get(rk), root_defs, resolve_ref, is_dynamic=is_dyn
            )
            if rtgt is not None:
                rtags = _extract_conjunctive_prop_tags(
                    rtgt, root_defs, depth + 1, resolve_ref
                )
                if rtags is not None:
                    tags = (
                        dict(rtags)
                        if tags is None
                        else {tk: rv for tk, rv in tags.items() if tk in rtags}
                    )
    aof = psub.get("allOf")
    if isinstance(aof, list):
        for arm in aof:
            atags = _extract_conjunctive_prop_tags(
                arm, root_defs, depth + 1, resolve_ref
            )
            if atags is not None:
                tags = (
                    dict(atags)
                    if tags is None
                    else {tk: rv for tk, rv in tags.items() if tk in atags}
                )
    if tags is not None and type_pred is not None:
        tags = {tk: rv for tk, rv in tags.items() if type_pred(rv)}
    return tags


def _extract_conjunctive_arm_shape(
    node: object,
    root_defs: dict[str, object],
    memo: dict[int, object] | None = None,
    depth: int = 0,
    resolve_ref=None,
) -> tuple[bool, frozenset[str], tuple[dict[str, object], ...]] | None:
    """Collect conjunctive ``(requires_object, required_keys, properties_dicts)`` across ``$ref``/``allOf``."""
    if depth > 6 or not isinstance(node, dict):
        return None
    if _has_subresource_bailout(node):
        return None
    nid = id(node)
    if memo is not None:
        cached = memo.get(nid, _UNCOMPILED)
        if cached is _DISC_IN_PROGRESS:
            return None
        if cached is not _UNCOMPILED:
            return cached  # type: ignore[return-value]
        memo[nid] = _DISC_IN_PROGRESS

    req_obj = node.get("type") == "object"
    raw_req = node.get("required")
    req_set: set[str] = (
        {rk for rk in raw_req if isinstance(rk, str)}
        if isinstance(raw_req, list)
        else set()
    )
    prop_dicts: list[dict[str, object]] = []
    raw_props = node.get("properties")
    if isinstance(raw_props, dict) and raw_props:
        prop_dicts.append(raw_props)

    for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
        if rk in node:
            rtgt = _lookup_ref_for_analysis(
                node.get(rk), root_defs, resolve_ref, is_dynamic=is_dyn
            )
            if rtgt is not None:
                rshape = _extract_conjunctive_arm_shape(
                    rtgt, root_defs, memo, depth + 1, resolve_ref
                )
                if rshape is not None:
                    req_obj = req_obj or rshape[0]
                    req_set |= rshape[1]
                    prop_dicts.extend(rshape[2])

    aof = node.get("allOf")
    if isinstance(aof, list):
        for arm in aof:
            ashape = _extract_conjunctive_arm_shape(
                arm, root_defs, memo, depth + 1, resolve_ref
            )
            if ashape is not None:
                req_obj = req_obj or ashape[0]
                req_set |= ashape[1]
                prop_dicts.extend(ashape[2])

    res = (req_obj, frozenset(req_set), tuple(prop_dicts))
    if memo is not None:
        if depth <= 4:
            memo[nid] = res
        else:
            memo.pop(nid, None)
    return res


def _resolve_pure_null_arm(
    sub: object, root_defs: dict[str, object], resolve_ref=None
) -> bool:
    cur = sub
    for _ in range(4):
        if isinstance(cur, dict) and "$id" not in cur:
            if "$ref" in cur and cur.keys() <= _PURE_REF_ALLOWED_KEYS:
                nxt = _lookup_ref_for_analysis(
                    cur["$ref"], root_defs, resolve_ref, is_dynamic=False
                )
                if nxt is not None:
                    cur = nxt
                    continue
            if "$dynamicRef" in cur and cur.keys() <= _PURE_DYN_REF_ALLOWED_KEYS:
                nxt = _lookup_ref_for_analysis(
                    cur["$dynamicRef"], root_defs, resolve_ref, is_dynamic=True
                )
                if nxt is not None:
                    cur = nxt
                    continue
        break
    return _pure_simple_type_of_subschema(cur) == "null"


def _analyze_discriminator_union(
    subs: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
) -> tuple[str, dict[object, tuple[object, tuple[int, ...]]], bool, tuple[int, ...], int] | None:
    """Analyze ``oneOf``/``anyOf`` arms for a sound O(1) scalar property discriminator."""
    if len(subs) < 2:
        return None
    u_key = -id(subs)
    if disc_memo is not None and u_key in disc_memo:
        return disc_memo[u_key]  # type: ignore[return-value]
    null_indices: list[int] = []
    obj_arms: list[tuple[int, bool, frozenset[str], tuple[dict[str, object], ...]]] = []
    for idx, sub in enumerate(subs):
        if _resolve_pure_null_arm(sub, root_defs, resolve_ref):
            null_indices.append(idx)
            continue
        shape = _extract_conjunctive_arm_shape(
            sub, root_defs, disc_memo, 0, resolve_ref
        )
        if shape is None or not shape[1] or not shape[2]:
            return None
        obj_arms.append((idx, shape[0], shape[1], shape[2]))
    if len(obj_arms) < 2:
        return None
    common_req = set(obj_arms[0][2])
    for _, _, rset, _ in obj_arms[1:]:
        common_req &= rset
        if not common_req:
            return None

    all_req_obj = all(ro for _, ro, _, _ in obj_arms)
    best_choice: tuple[
        str, dict[object, tuple[object, tuple[int, ...]]], bool, tuple[int, ...], int
    ] | None = None

    for disc_key in sorted(common_req):
        buckets: dict[object, tuple[object, list[int]]] = {}
        ok = True
        for arm_idx, _, _, pdicts in obj_arms:
            arm_tags: dict[object, object] | None = None
            for pd in pdicts:
                if disc_key in pd:
                    pt = _extract_conjunctive_prop_tags(
                        pd[disc_key], root_defs, 0, resolve_ref
                    )
                    if pt is not None:
                        arm_tags = (
                            dict(pt)
                            if arm_tags is None
                            else {
                                tk: rv
                                for tk, rv in arm_tags.items()
                                if tk in pt
                            }
                        )
            if arm_tags is None:
                ok = False
                break
            for tk, raw_v in arm_tags.items():
                entry = buckets.get(tk)
                if entry is None:
                    buckets[tk] = (raw_v, [arm_idx])
                else:
                    entry[1].append(arm_idx)
        if not ok or not buckets:
            continue
        max_b = max(len(entry[1]) for entry in buckets.values())
        if max_b > 1 and not (max_b <= 4 and len(obj_arms) >= 6 and max_b < len(obj_arms)):
            continue
        frozen_buckets = {
            tk: (raw_v, tuple(idxs)) for tk, (raw_v, idxs) in buckets.items()
        }
        candidate = (
            disc_key,
            frozen_buckets,
            all_req_obj,
            tuple(null_indices),
            max_b,
        )
        if max_b == 1:
            if disc_memo is not None:
                disc_memo[u_key] = candidate
            return candidate
        if best_choice is None or max_b < best_choice[4]:
            best_choice = candidate
    if disc_memo is not None:
        disc_memo[u_key] = best_choice
    return best_choice


def _eval_one_of_fns(x: object, fns: tuple) -> bool:
    m = 0
    for fn in fns:
        if fn(x):
            m += 1
            if m > 1:
                return False
    return m == 1


def _extract_2lvl_or_opt_arm_info(
    node: object,
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    shape = _extract_conjunctive_arm_shape(
        node, root_defs, disc_memo, 0, resolve_ref
    )
    if shape is None:
        return None
    req_obj, req_keys, pdicts = shape
    lvl1_tags: dict[str, dict[object, object]] = {}
    lvl2_tags: dict[tuple[str, str], tuple[bool, bool, dict[object, object]]] = {}
    lvl1_obj_flags: dict[str, bool] = {}
    lvl1_sub_reqs: dict[str, set[str]] = {}
    for pd in pdicts:
        for pk, psub in pd.items():
            pt = _extract_conjunctive_prop_tags(psub, root_defs, 0, resolve_ref)
            if pt is not None:
                lvl1_tags[pk] = (
                    dict(pt)
                    if pk not in lvl1_tags
                    else {tk: rv for tk, rv in lvl1_tags[pk].items() if tk in pt}
                )
            else:
                sub_shape = _extract_conjunctive_arm_shape(
                    psub, root_defs, disc_memo, 0, resolve_ref
                )
                if sub_shape is not None:
                    sub_ro, sub_req, sub_pds = sub_shape
                    if sub_ro:
                        lvl1_obj_flags[pk] = True
                    if sub_req:
                        lvl1_sub_reqs.setdefault(pk, set()).update(sub_req)
                    for spd in sub_pds:
                        for spk, spsub in spd.items():
                            spt = _extract_conjunctive_prop_tags(
                                spsub, root_defs, 0, resolve_ref
                            )
                            if spt is not None:
                                pair = (pk, spk)
                                prev = lvl2_tags.get(pair)
                                if prev is None:
                                    lvl2_tags[pair] = (False, False, dict(spt))
                                else:
                                    lvl2_tags[pair] = (
                                        False,
                                        False,
                                        {
                                            tk: rv
                                            for tk, rv in prev[2].items()
                                            if tk in spt
                                        },
                                    )
    for (pk, spk), (_, _, tmap) in list(lvl2_tags.items()):
        lvl2_tags[(pk, spk)] = (
            lvl1_obj_flags.get(pk, False),
            spk in lvl1_sub_reqs.get(pk, ()),
            tmap,
        )
    return (req_obj, req_keys, lvl1_tags, lvl2_tags)


def _analyze_generalized_hybrid_union(
    subs: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    """Analyze hybrid type-bucket + optional/parent-required + 2-level nested discriminator union."""
    if len(subs) < 4:
        return None
    m_key = ("gen_hybrid", id(subs))
    if disc_memo is not None and m_key in disc_memo:
        return disc_memo[m_key]

    bucket_memo: dict[int, object] = {}
    by_bucket: dict[str, list[int]] = {
        b: [] for b in ("null", "boolean", "number", "string", "array", "object")
    }
    unknown_idxs: list[int] = []
    for idx, sub in enumerate(subs):
        bs = _inferred_type_buckets(sub, root_defs, 0, bucket_memo, resolve_ref)
        if not bs:
            unknown_idxs.append(idx)
        else:
            for b in bs:
                by_bucket[b].append(idx)

    if unknown_idxs:
        u_set = set(unknown_idxs)
        for b in by_bucket:
            by_bucket[b] = sorted(set(by_bucket[b]) | u_set)

    obj_idxs = by_bucket["object"]
    obj_cand_lookup = None
    if len(obj_idxs) >= 4:
        infos = []
        ok_obj = True
        for i in obj_idxs:
            inf = _extract_2lvl_or_opt_arm_info(
                subs[i], root_defs, disc_memo, resolve_ref
            )
            if inf is None:
                ok_obj = False
                break
            infos.append((i, *inf))
        if ok_obj:
            cand_k1s = set(infos[0][3].keys())
            for _, _, _, l1, _ in infos[1:]:
                cand_k1s &= l1.keys()
                if not cand_k1s:
                    break
            for dk in sorted(cand_k1s):
                buckets1: dict[object, list[int]] = {}
                not_req_idxs: list[int] = []
                for arm_i, _, rkeys, l1, _ in infos:
                    if dk not in rkeys:
                        not_req_idxs.append(arm_i)
                    for tk in l1[dk]:
                        buckets1.setdefault(tk, []).append(arm_i)
                if buckets1 and max(len(v) for v in buckets1.values()) <= 4 and max(
                    len(v) for v in buckets1.values()
                ) < len(obj_idxs):
                    has_num1 = any(tk[0] == "n" for tk in buckets1)  # type: ignore[index]
                    frz1 = {tk: tuple(v) for tk, v in buckets1.items()}
                    nreq1_t = tuple(not_req_idxs)

                    def _l1_cands(
                        d: dict,
                        _k: str = dk,
                        _b: dict = frz1,
                        _nr: tuple = nreq1_t,
                        _hn: bool = has_num1,
                    ) -> tuple[int, ...]:
                        if _k not in d:
                            return _nr
                        tk = _disc_runtime_tag_key(d[_k], _hn)
                        if tk is _UNCOMPILED:
                            return ()
                        return _b.get(tk, ())

                    obj_cand_lookup = _l1_cands
                    break

            if obj_cand_lookup is None:
                cand_k2s = set(infos[0][4].keys())
                for _, _, _, _, l2 in infos[1:]:
                    cand_k2s &= l2.keys()
                    if not cand_k2s:
                        break
                for k1, k2 in sorted(cand_k2s):
                    buckets2: dict[object, list[int]] = {}
                    k1_not_req: list[int] = []
                    k1_non_obj_ok: list[int] = []
                    k2_not_req: list[int] = []
                    for arm_i, _, rkeys, _, l2 in infos:
                        sub_ro, spk_req, tag_map = l2[(k1, k2)]
                        if k1 not in rkeys:
                            k1_not_req.append(arm_i)
                        if not sub_ro:
                            k1_non_obj_ok.append(arm_i)
                        if not spk_req:
                            k2_not_req.append(arm_i)
                        for tk in tag_map:
                            buckets2.setdefault(tk, []).append(arm_i)
                    if buckets2 and max(
                        len(v) for v in buckets2.values()
                    ) <= 4 and max(len(v) for v in buckets2.values()) < len(
                        obj_idxs
                    ):
                        has_num2 = any(tk[0] == "n" for tk in buckets2)  # type: ignore[index]
                        frz2 = {tk: tuple(v) for tk, v in buckets2.items()}
                        k1_nr_t = tuple(k1_not_req)
                        k1_no_t = tuple(k1_non_obj_ok)
                        k2_nr_t = tuple(k2_not_req)

                        def _l2_cands(
                            d: dict,
                            _k1: str = k1,
                            _k2: str = k2,
                            _b: dict = frz2,
                            _hn: bool = has_num2,
                            _k1nr: tuple = k1_nr_t,
                            _k1no: tuple = k1_no_t,
                            _k2nr: tuple = k2_nr_t,
                        ) -> tuple[int, ...]:
                            if _k1 not in d:
                                return _k1nr
                            sub_d = d[_k1]
                            if not isinstance(sub_d, dict):
                                return _k1no
                            if _k2 not in sub_d:
                                return _k2nr
                            tk = _disc_runtime_tag_key(sub_d[_k2], _hn)
                            if tk is _UNCOMPILED:
                                return ()
                            return _b.get(tk, ())

                        obj_cand_lookup = _l2_cands
                        break

    if obj_cand_lookup is None and (
        len(subs) < 6 or max(len(v) for v in by_bucket.values()) >= len(subs)
    ):
        if disc_memo is not None:
            disc_memo[m_key] = None
        return None

    res = (
        {b: tuple(idxs) for b, idxs in by_bucket.items()},
        obj_cand_lookup,
    )
    if disc_memo is not None:
        disc_memo[m_key] = res
    return res


def _build_generalized_hybrid_union(
    subs: list[object],
    fns: list[object],
    root_defs: dict[str, object],
    *,
    is_one_of: bool,
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    gen_info = _analyze_generalized_hybrid_union(
        subs, root_defs, disc_memo, resolve_ref
    )
    if gen_info is None:
        return None
    by_bucket, obj_cand_lookup = gen_info
    bucket_fns = {b: tuple(fns[i] for i in idxs) for b, idxs in by_bucket.items()}
    idx_to_fn = tuple(fns)

    def _eval_gen_union(
        x: object,
        _ptb: dict = _PY_TYPE_TO_SCHEMA_BUCKET,
        _bfns: dict = bucket_fns,
        _ocl=obj_cand_lookup,
        _ifn: tuple = idx_to_fn,
        _is_one: bool = is_one_of,
    ) -> bool:
        b = _ptb.get(type(x))
        if b is not None:
            if b == "object" and _ocl is not None:
                c_idxs = _ocl(x)
                if _is_one:
                    m = 0
                    for ci in c_idxs:
                        if _ifn[ci](x):
                            m += 1
                            if m > 1:
                                return False
                    return m == 1
                for ci in c_idxs:
                    if _ifn[ci](x):
                        return True
                return False
            cfns = _bfns[b]
            if _is_one:
                return _eval_one_of_fns(x, cfns)
            for fn in cfns:
                if fn(x):
                    return True
            return False
        if isinstance(x, dict) and _ocl is not None:
            c_idxs = _ocl(x)
            if _is_one:
                m = 0
                for ci in c_idxs:
                    if _ifn[ci](x):
                        m += 1
                        if m > 1:
                            return False
                return m == 1
            for ci in c_idxs:
                if _ifn[ci](x):
                    return True
            return False
        if _is_one:
            return _eval_one_of_fns(x, _ifn)
        for fn in _ifn:
            if fn(x):
                return True
        return False

    return _eval_gen_union


def _build_localizer_generalized_hybrid_candidates_fn(
    subs: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    gen_info = _analyze_generalized_hybrid_union(
        subs, root_defs, disc_memo, resolve_ref
    )
    if gen_info is None:
        return None
    by_bucket, obj_cand_lookup = gen_info
    idx_to_pair = tuple((i, subs[i]) for i in range(len(subs)))
    bucket_pairs = {
        b: tuple(idx_to_pair[i] for i in idxs) for b, idxs in by_bucket.items()
    }

    def _lookup_gen_cands(
        subinstance: object,
        _ptb: dict = _PY_TYPE_TO_SCHEMA_BUCKET,
        _bp: dict = bucket_pairs,
        _ocl=obj_cand_lookup,
        _ip: tuple = idx_to_pair,
    ) -> tuple:
        b = _ptb.get(type(subinstance))
        if b is not None:
            if b == "object" and _ocl is not None:
                return tuple(_ip[ci] for ci in _ocl(subinstance))
            return _bp[b]
        if isinstance(subinstance, dict) and _ocl is not None:
            return tuple(_ip[ci] for ci in _ocl(subinstance))
        return _ip

    return _lookup_gen_cands


def _build_discriminator_union(
    subs: list[object],
    fns: list[object],
    root_defs: dict[str, object],
    *,
    is_one_of: bool,
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    info = _analyze_discriminator_union(
        subs, root_defs, disc_memo, resolve_ref
    )
    if info is None:
        sc_fn = _build_scalar_const_union(
            subs, root_defs, is_one_of=is_one_of, resolve_ref=resolve_ref
        )
        if sc_fn is not None:
            return sc_fn
        rp_fn = _build_required_partition_union(
            subs,
            fns,
            root_defs,
            is_one_of=is_one_of,
            disc_memo=disc_memo,
            resolve_ref=resolve_ref,
        )
        if rp_fn is not None:
            return rp_fn
        return _build_generalized_hybrid_union(
            subs,
            fns,
            root_defs,
            is_one_of=is_one_of,
            disc_memo=disc_memo,
            resolve_ref=resolve_ref,
        )
    disc_key, buckets, all_req_obj, null_indices, max_b = info
    all_fns = tuple(fns)
    n_null = len(null_indices)
    has_null = n_null > 0

    def _non_dict_result(
        x: object,
        _req_obj: bool = all_req_obj,
        _is_one: bool = is_one_of,
        _n_null: int = n_null,
        _has_null: bool = has_null,
        _afns: tuple = all_fns,
    ) -> bool:
        if _req_obj:
            if x is None:
                return (_n_null == 1) if _is_one else _has_null
            return False
        if _is_one:
            return _eval_one_of_fns(x, _afns)
        for fn in _afns:
            if fn(x):
                return True
        return False

    tag_kinds = {tk[0] for tk in buckets}  # type: ignore[index]
    single_arm = max_b == 1

    if tag_kinds == {"s"}:
        if single_arm:
            str_tbl = {raw_v: fns[idxs[0]] for raw_v, idxs in buckets.values()}

            def _disc_str_single(
                x: object,
                _k: str = disc_key,
                _t: dict = str_tbl,
                _nd=_non_dict_result,
            ) -> bool:
                if type(x) is dict:
                    dv = x.get(_k)
                    if type(dv) is not str:
                        if not isinstance(dv, str) or _k not in x:
                            return False
                    fn = _t.get(dv)
                    return fn is not None and fn(x)  # type: ignore[operator]
                if not isinstance(x, dict):
                    return _nd(x)
                if _k not in x:
                    return False
                dv = x[_k]
                if not isinstance(dv, str):
                    return False
                fn = _t.get(dv)
                return fn is not None and fn(x)  # type: ignore[operator]

            return _disc_str_single

        str_multi = {
            raw_v: tuple(fns[i] for i in idxs) for raw_v, idxs in buckets.values()
        }

        def _disc_str_multi(
            x: object,
            _k: str = disc_key,
            _t: dict = str_multi,
            _is_one: bool = is_one_of,
            _nd=_non_dict_result,
        ) -> bool:
            if not isinstance(x, dict):
                return _nd(x)
            if _k not in x:
                return False
            dv = x[_k]
            if not isinstance(dv, str):
                return False
            bfns = _t.get(dv)
            if bfns is None:
                return False
            if _is_one:
                return _eval_one_of_fns(x, bfns)
            return any(fn(x) for fn in bfns)

        return _disc_str_multi

    if tag_kinds == {"n"}:
        if single_arm:
            num_tbl = {raw_v: fns[idxs[0]] for raw_v, idxs in buckets.values()}

            def _disc_num_single(
                x: object,
                _k: str = disc_key,
                _t: dict = num_tbl,
                _nd=_non_dict_result,
            ) -> bool:
                if type(x) is dict:
                    dv = x.get(_k, _UNCOMPILED)
                    if dv is _UNCOMPILED:
                        return False
                else:
                    if not isinstance(x, dict):
                        return _nd(x)
                    if _k not in x:
                        return False
                    dv = x[_k]
                tdv = type(dv)
                if tdv is int:
                    fn = _t.get(dv)
                elif tdv is float:
                    fn = None if math.isnan(dv) else _t.get(dv)
                elif tdv is bool or not _is_json_num(dv):
                    return False
                else:
                    if dv != dv:
                        return False
                    fn = _t.get(dv)
                return fn is not None and fn(x)  # type: ignore[operator]

            return _disc_num_single

        num_multi = {
            raw_v: tuple(fns[i] for i in idxs) for raw_v, idxs in buckets.values()
        }

        def _disc_num_multi(
            x: object,
            _k: str = disc_key,
            _t: dict = num_multi,
            _is_one: bool = is_one_of,
            _nd=_non_dict_result,
        ) -> bool:
            if not isinstance(x, dict):
                return _nd(x)
            if _k not in x:
                return False
            dv = x[_k]
            tdv = type(dv)
            if tdv is int:
                bfns = _t.get(dv)
            elif tdv is float:
                bfns = None if math.isnan(dv) else _t.get(dv)
            elif tdv is bool or not _is_json_num(dv):
                return False
            else:
                if dv != dv:
                    return False
                bfns = _t.get(dv)
            if bfns is None:
                return False
            if _is_one:
                return _eval_one_of_fns(x, bfns)
            return any(fn(x) for fn in bfns)

        return _disc_num_multi

    has_num_tag = "n" in tag_kinds
    if single_arm:
        mix_tbl = {tk: fns[idxs[0]] for tk, (_, idxs) in buckets.items()}

        def _disc_mix_single(
            x: object,
            _k: str = disc_key,
            _t: dict = mix_tbl,
            _hn: bool = has_num_tag,
            _nd=_non_dict_result,
        ) -> bool:
            if not isinstance(x, dict):
                return _nd(x)
            if _k not in x:
                return False
            tk = _disc_runtime_tag_key(x[_k], _hn)
            if tk is _UNCOMPILED:
                return False
            fn = _t.get(tk)
            return fn is not None and fn(x)  # type: ignore[operator]

        return _disc_mix_single

    mix_multi = {
        tk: tuple(fns[i] for i in idxs) for tk, (_, idxs) in buckets.items()
    }

    def _disc_mix_multi(
        x: object,
        _k: str = disc_key,
        _t: dict = mix_multi,
        _hn: bool = has_num_tag,
        _is_one: bool = is_one_of,
        _nd=_non_dict_result,
    ) -> bool:
        if not isinstance(x, dict):
            return _nd(x)
        if _k not in x:
            return False
        tk = _disc_runtime_tag_key(x[_k], _hn)
        if tk is _UNCOMPILED:
            return False
        bfns = _t.get(tk)
        if bfns is None:
            return False
        if _is_one:
            return _eval_one_of_fns(x, bfns)
        return any(fn(x) for fn in bfns)

    return _disc_mix_multi


def _extract_pure_scalar_const_arm(
    sub: object, root_defs: dict[str, object], resolve_ref=None
) -> tuple[bool, object]:
    cur = sub
    for _ in range(4):
        if isinstance(cur, dict) and "$id" not in cur:
            if "$ref" in cur and cur.keys() <= _PURE_REF_ALLOWED_KEYS:
                nxt = _lookup_ref_for_analysis(
                    cur["$ref"], root_defs, resolve_ref, is_dynamic=False
                )
                if nxt is not None:
                    cur = nxt
                    continue
            if "$dynamicRef" in cur and cur.keys() <= _PURE_DYN_REF_ALLOWED_KEYS:
                nxt = _lookup_ref_for_analysis(
                    cur["$dynamicRef"], root_defs, resolve_ref, is_dynamic=True
                )
                if nxt is not None:
                    cur = nxt
                    continue
        break
    if isinstance(cur, dict) and _has_subresource_bailout(cur):
        return (False, None)
    if _pure_simple_type_of_subschema(cur) == "null":
        return (True, None)
    if not isinstance(cur, dict) or "const" not in cur:
        return (False, None)
    cv = cur["const"]
    tcv = type(cv)
    if tcv not in (str, int, float, Decimal, bool, type(None)):
        return (False, None)
    if tcv is Decimal and cv.is_snan():
        return (False, None)
    for k, kv in cur.items():
        if (
            k == "const"
            or k == "$schema"
            or k in _ANNOTATION_ONLY_KEYS
            or k.startswith("x-")
        ):
            continue
        if k == "type" and (
            (kv == "string" and tcv is str)
            or (kv == "boolean" and tcv is bool)
            or (kv == "null" and cv is None)
        ):
            continue
        return (False, None)
    return (True, cv)


def _build_scalar_const_union(
    subs: list[object],
    root_defs: dict[str, object],
    *,
    is_one_of: bool,
    resolve_ref=None,
):
    if len(subs) < 16:
        return None
    vals: list[object] = []
    for sub in subs:
        ok, cv = _extract_pure_scalar_const_arm(sub, root_defs, resolve_ref)
        if not ok:
            return None
        vals.append(cv)
    if not is_one_of:
        return _compile_enum_matcher(vals)

    str_counts: dict[str, int] = {}
    num_counts: dict[object, int] = {}
    nan_id_counts: dict[int, int] = {}
    nan_keep: list[object] = []
    none_count = 0
    true_count = 0
    false_count = 0
    for v in vals:
        tv = type(v)
        if v is None:
            none_count += 1
        elif tv is bool:
            if v:
                true_count += 1
            else:
                false_count += 1
        elif tv is str:
            str_counts[v] = str_counts.get(v, 0) + 1
        elif tv is float and math.isnan(v):
            nan_keep.append(v)
            vid = id(v)
            nan_id_counts[vid] = nan_id_counts.get(vid, 0) + 1
        elif tv is Decimal and v.is_qnan():
            nan_keep.append(v)
            vid = id(v)
            nan_id_counts[vid] = nan_id_counts.get(vid, 0) + 1
        else:
            num_counts[v] = num_counts.get(v, 0) + 1

    ustrs = frozenset(s for s, c in str_counts.items() if c == 1)
    unums = frozenset(nv for nv, c in num_counts.items() if c == 1)
    unans = frozenset(nid for nid, c in nan_id_counts.items() if c == 1)
    has_num = bool(num_counts or nan_id_counts)
    ok_none = none_count == 1
    ok_true = true_count == 1
    ok_false = false_count == 1

    if not has_num and not none_count and not true_count and not false_count:
        return lambda x, _s=ustrs: isinstance(x, str) and x in _s
    if not has_num and not true_count and not false_count and ok_none:
        return lambda x, _s=ustrs: x is None or (isinstance(x, str) and x in _s)
    keep_t = tuple(nan_keep)

    def _scalar_const_one_of(
        x: object,
        _us: frozenset = ustrs,
        _un: frozenset = unums,
        _uq: frozenset = unans,
        _hn: bool = has_num,
        _on: bool = ok_none,
        _ot: bool = ok_true,
        _of: bool = ok_false,
        _kp: tuple = keep_t,
    ) -> bool:
        tx = type(x)
        if tx is str:
            return x in _us
        if tx is int:
            return x in _un
        if tx is float:
            return (id(x) in _uq) if math.isnan(x) else (x in _un)
        if x is None:
            return _on
        if tx is bool:
            return _ot if x else _of
        if tx is Decimal:
            if x.is_snan():
                if _hn:
                    _ = x == 0
                return False
            if x.is_qnan():
                return id(x) in _uq
            return x in _un
        if isinstance(x, str):
            return x in _us
        if _is_json_num(x):
            if x != x:
                return id(x) in _uq
            return x in _un
        return False

    return _scalar_const_one_of


def _build_localizer_scalar_const_candidates_fn(
    subs: list[object],
    root_defs: dict[str, object],
    resolve_ref=None,
):
    if len(subs) < 16:
        return None
    str_map: dict[str, list[tuple[int, object]]] = {}
    num_map: dict[object, list[tuple[int, object]]] = {}
    nan_map: dict[int, list[tuple[int, object]]] = {}
    nan_keep: list[object] = []
    none_list: list[tuple[int, object]] = []
    true_list: list[tuple[int, object]] = []
    false_list: list[tuple[int, object]] = []
    for idx, sub in enumerate(subs):
        ok, cv = _extract_pure_scalar_const_arm(sub, root_defs, resolve_ref)
        if not ok:
            return None
        pair = (idx, sub)
        tcv = type(cv)
        if cv is None:
            none_list.append(pair)
        elif tcv is bool:
            if cv:
                true_list.append(pair)
            else:
                false_list.append(pair)
        elif tcv is str:
            str_map.setdefault(cv, []).append(pair)
        elif (tcv is float and math.isnan(cv)) or (
            tcv is Decimal and cv.is_qnan()
        ):
            nan_keep.append(cv)
            nan_map.setdefault(id(cv), []).append(pair)
        else:
            num_map.setdefault(cv, []).append(pair)

    s_tbl = {k: tuple(v) for k, v in str_map.items()}
    n_tbl = {k: tuple(v) for k, v in num_map.items()}
    q_tbl = {k: tuple(v) for k, v in nan_map.items()}
    has_num = bool(n_tbl or q_tbl)
    n_tup = tuple(none_list)
    t_tup = tuple(true_list)
    f_tup = tuple(false_list)
    keep_t = tuple(nan_keep)

    def _lookup_scalar_const(
        subinstance: object,
        _st: dict = s_tbl,
        _nt: dict = n_tbl,
        _qt: dict = q_tbl,
        _hn: bool = has_num,
        _none: tuple = n_tup,
        _true: tuple = t_tup,
        _false: tuple = f_tup,
        _kp: tuple = keep_t,
    ) -> tuple:
        tx = type(subinstance)
        if tx is str:
            return _st.get(subinstance, ())
        if tx is int:
            return _nt.get(subinstance, ())
        if tx is float:
            return (
                _qt.get(id(subinstance), ())
                if math.isnan(subinstance)
                else _nt.get(subinstance, ())
            )
        if subinstance is None:
            return _none
        if tx is bool:
            return _true if subinstance else _false
        if tx is Decimal:
            if subinstance.is_snan():
                if _hn:
                    _ = subinstance == 0
                return ()
            if subinstance.is_qnan():
                return _qt.get(id(subinstance), ())
            return _nt.get(subinstance, ())
        if isinstance(subinstance, str):
            return _st.get(subinstance, ())
        if _is_json_num(subinstance):
            if subinstance != subinstance:
                return _qt.get(id(subinstance), ())
            return _nt.get(subinstance, ())
        return ()

    return _lookup_scalar_const


def _analyze_required_partition_union(
    subs: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
) -> tuple[dict[str, tuple[int, ...]], tuple[int, ...], bool, tuple[int, ...]] | None:
    """Partition ``>= 16`` object union arms by rarest conjunctive ``required`` key."""
    if len(subs) < 16:
        return None
    m_key = ("req_part", id(subs))
    if disc_memo is not None and m_key in disc_memo:
        return disc_memo[m_key]  # type: ignore[return-value]

    null_indices: list[int] = []
    always_indices: list[int] = []
    req_arms: list[tuple[int, bool, frozenset[str]]] = []
    for idx, sub in enumerate(subs):
        if _resolve_pure_null_arm(sub, root_defs, resolve_ref):
            null_indices.append(idx)
            continue
        shape = _extract_conjunctive_arm_shape(
            sub, root_defs, disc_memo, 0, resolve_ref
        )
        if shape is None or not shape[1]:
            always_indices.append(idx)
            if len(always_indices) > 2:
                if disc_memo is not None:
                    disc_memo[m_key] = None
                return None
            continue
        req_arms.append((idx, shape[0], shape[1]))

    if len(req_arms) < 8:
        if disc_memo is not None:
            disc_memo[m_key] = None
        return None

    arm_freq: dict[str, int] = {}
    for _, _, rset in req_arms:
        for rk in rset:
            arm_freq[rk] = arm_freq.get(rk, 0) + 1

    buckets: dict[str, list[int]] = {}
    for arm_idx, _, rset in req_arms:
        sig_k = min(rset, key=lambda rk: (arm_freq[rk], rk))
        buckets.setdefault(sig_k, []).append(arm_idx)

    max_b = max(len(v) for v in buckets.values())
    if len(buckets) < 2 or max_b > (len(req_arms) >> 1):
        if disc_memo is not None:
            disc_memo[m_key] = None
        return None

    all_req_obj = (not always_indices) and all(ro for _, ro, _ in req_arms)
    res = (
        {k: tuple(idxs) for k, idxs in buckets.items()},
        tuple(always_indices),
        all_req_obj,
        tuple(null_indices),
    )
    if disc_memo is not None:
        disc_memo[m_key] = res
    return res


def _build_required_partition_union(
    subs: list[object],
    fns: list[object],
    root_defs: dict[str, object],
    *,
    is_one_of: bool,
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    info = _analyze_required_partition_union(
        subs, root_defs, disc_memo, resolve_ref
    )
    if info is None:
        return None
    buckets, always_indices, all_req_obj, null_indices = info
    all_fns = tuple(fns)
    n_null = len(null_indices)
    has_null = n_null > 0

    def _non_dict_result(
        x: object,
        _req_obj: bool = all_req_obj,
        _is_one: bool = is_one_of,
        _n_null: int = n_null,
        _has_null: bool = has_null,
        _afns: tuple = all_fns,
    ) -> bool:
        if _req_obj:
            if x is None:
                return (_n_null == 1) if _is_one else _has_null
            return False
        if _is_one:
            return _eval_one_of_fns(x, _afns)
        for fn in _afns:
            if fn(x):
                return True
        return False

    fn_tbl = {k: tuple(fns[i] for i in idxs) for k, idxs in buckets.items()}
    fn_tbl_items = tuple(fn_tbl.items())
    always_fns = tuple(fns[i] for i in always_indices)
    half_tbl = len(fn_tbl) >> 1

    if not is_one_of:

        def _req_part_any_of(
            x: object,
            _t: dict = fn_tbl,
            _ti: tuple = fn_tbl_items,
            _af: tuple = always_fns,
            _half: int = half_tbl,
            _nd=_non_dict_result,
        ) -> bool:
            if type(x) is dict:
                for fn in _af:
                    if fn(x):
                        return True
                if len(x) < _half:
                    for k in x:
                        bfns = _t.get(k)
                        if bfns is not None:
                            for fn in bfns:
                                if fn(x):
                                    return True
                    return False
                for k, bfns in _ti:
                    if k in x:
                        for fn in bfns:
                            if fn(x):
                                return True
                return False
            if not isinstance(x, dict):
                return _nd(x)
            for fn in _af:
                if fn(x):
                    return True
            for k, bfns in _ti:
                if k in x:
                    for fn in bfns:
                        if fn(x):
                            return True
            return False

        return _req_part_any_of

    def _req_part_one_of(
        x: object,
        _t: dict = fn_tbl,
        _ti: tuple = fn_tbl_items,
        _af: tuple = always_fns,
        _half: int = half_tbl,
        _nd=_non_dict_result,
    ) -> bool:
        if type(x) is dict:
            m = 0
            for fn in _af:
                if fn(x):
                    m += 1
                    if m > 1:
                        return False
            if len(x) < _half:
                for k in x:
                    bfns = _t.get(k)
                    if bfns is not None:
                        for fn in bfns:
                            if fn(x):
                                m += 1
                                if m > 1:
                                    return False
                return m == 1
            for k, bfns in _ti:
                if k in x:
                    for fn in bfns:
                        if fn(x):
                            m += 1
                            if m > 1:
                                return False
            return m == 1
        if not isinstance(x, dict):
            return _nd(x)
        m = 0
        for fn in _af:
            if fn(x):
                m += 1
                if m > 1:
                    return False
        for k, bfns in _ti:
            if k in x:
                for fn in bfns:
                    if fn(x):
                        m += 1
                        if m > 1:
                            return False
        return m == 1

    return _req_part_one_of


def _build_discriminator_one_of(
    one_subs: list[object],
    one_fns: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    return _build_discriminator_union(
        one_subs,
        one_fns,
        root_defs,
        is_one_of=True,
        disc_memo=disc_memo,
        resolve_ref=resolve_ref,
    )


def _build_localizer_union_candidates_fn(
    subs: list[object],
    root_defs: dict[str, object],
    disc_memo: dict[int, object] | None = None,
    resolve_ref=None,
):
    """Build an O(1) dict->candidate ``((arm_idx, arm_subschema), ...)`` lookup for ``iter_errors``."""
    info = _analyze_discriminator_union(subs, root_defs, disc_memo, resolve_ref)
    if info is None:
        req_info = _analyze_required_partition_union(
            subs, root_defs, disc_memo, resolve_ref
        )
        if req_info is None:
            return None
        buckets_rp, always_idxs_rp, _, _ = req_info
        cand_tbl = {
            k: tuple((i, subs[i]) for i in idxs)
            for k, idxs in buckets_rp.items()
        }
        cand_tbl_items = tuple(cand_tbl.items())
        always_cands = tuple((i, subs[i]) for i in always_idxs_rp)
        half_cand = len(cand_tbl) >> 1

        def _lookup_req_part(
            subinstance: dict,
            _t: dict = cand_tbl,
            _ti: tuple = cand_tbl_items,
            _ac: tuple = always_cands,
            _half: int = half_cand,
        ) -> tuple | list:
            if not _ac and type(subinstance) is dict and len(subinstance) == 1:
                (only_k,) = subinstance
                return _t.get(only_k, ())
            out: list[tuple[int, object]] = list(_ac) if _ac else []
            if type(subinstance) is dict and len(subinstance) < _half:
                for k in subinstance:
                    bc = _t.get(k)
                    if bc is not None:
                        out.extend(bc)
            else:
                for k, bc in _ti:
                    if k in subinstance:
                        out.extend(bc)
            if len(out) > 1:
                out.sort(key=lambda item: item[0])
            return out

        return _lookup_req_part
    disc_key, buckets, _, _, _ = info
    tag_kinds = {tk[0] for tk in buckets}  # type: ignore[index]
    if tag_kinds == {"s"}:
        str_cands = {
            raw_v: tuple((i, subs[i]) for i in idxs)
            for raw_v, idxs in buckets.values()
        }

        def _lookup_str(
            subinstance: dict, _k: str = disc_key, _t: dict = str_cands
        ) -> tuple:
            if _k not in subinstance:
                return ()
            dv = subinstance[_k]
            if not isinstance(dv, str):
                return ()
            return _t.get(dv, ())

        return _lookup_str

    if tag_kinds == {"n"}:
        num_cands = {
            raw_v: tuple((i, subs[i]) for i in idxs)
            for raw_v, idxs in buckets.values()
        }

        def _lookup_num(
            subinstance: dict, _k: str = disc_key, _t: dict = num_cands
        ) -> tuple:
            if _k not in subinstance:
                return ()
            dv = subinstance[_k]
            tdv = type(dv)
            if tdv is int:
                return _t.get(dv, ())
            if tdv is float:
                return () if math.isnan(dv) else _t.get(dv, ())
            if tdv is bool or not _is_json_num(dv):
                return ()
            if dv != dv:
                return ()
            return _t.get(dv, ())

        return _lookup_num

    has_num_tag = "n" in tag_kinds
    mix_cands = {
        tk: tuple((i, subs[i]) for i in idxs)
        for tk, (_, idxs) in buckets.items()
    }

    def _lookup_mix(
        subinstance: dict,
        _k: str = disc_key,
        _t: dict = mix_cands,
        _hn: bool = has_num_tag,
    ) -> tuple:
        if _k not in subinstance:
            return ()
        tk = _disc_runtime_tag_key(subinstance[_k], _hn)
        if tk is _UNCOMPILED:
            return ()
        return _t.get(tk, ())

    return _lookup_mix


class _DirectKeywordValidatorStub:
    """Zero-allocation validator stub satisfying leaf Draft 2020-12 keyword functions."""

    __slots__ = ("_is_type", "_get_fb", "format_checker")

    def __init__(self, type_checker, get_fb) -> None:
        self._is_type = type_checker.is_type
        self._get_fb = get_fb
        self.format_checker = None

    def is_type(self, instance: object, type_name: str) -> bool:
        try:
            return self._is_type(instance, type_name)
        except Exception:
            return self._get_fb().is_type(instance, type_name)


def _extract_allof_if_then_disc_arm(
    sub: object,
) -> tuple[str, tuple[str, ...], object] | None:
    if not isinstance(sub, dict) or "if" not in sub or "then" not in sub or "else" in sub:
        return None
    for k in sub:
        if k not in ("if", "then") and k not in _ANNOTATION_ONLY_KEYS and not k.startswith("x-"):
            return None
    if_node = sub["if"]
    if not isinstance(if_node, dict) or "properties" not in if_node:
        return None
    for k in if_node:
        if (
            k not in ("type", "properties", "required")
            and k not in _ANNOTATION_ONLY_KEYS
            and not k.startswith("x-")
        ):
            return None
    if "type" in if_node and if_node["type"] != "object":
        return None
    props = if_node["properties"]
    if not isinstance(props, dict) or len(props) != 1:
        return None
    ((disc_key, prop_schema),) = props.items()
    if "required" in if_node and if_node["required"] != [disc_key]:
        return None
    if not isinstance(prop_schema, dict):
        return None
    for k in prop_schema:
        if (
            k not in ("type", "const", "enum")
            and k not in _ANNOTATION_ONLY_KEYS
            and not k.startswith("x-")
        ):
            return None
    if "type" in prop_schema and prop_schema["type"] != "string":
        return None
    if "const" in prop_schema and "enum" not in prop_schema and type(prop_schema["const"]) is str:
        vals: tuple[str, ...] = (prop_schema["const"],)
    elif (
        "enum" in prop_schema
        and "const" not in prop_schema
        and isinstance(prop_schema["enum"], list)
        and prop_schema["enum"]
        and all(type(v) is str for v in prop_schema["enum"])
    ):
        vals = tuple(prop_schema["enum"])
    else:
        return None
    return (disc_key, vals, sub["then"])


def _extract_allof_if_then_req_arm(
    sub: object,
) -> tuple[tuple[str, ...], bool, object] | None:
    """Extract ``(required_keys, has_type_object, then_sub)`` for pure ``if: {type?: object, required: [...]} / then``."""
    if not isinstance(sub, dict) or "if" not in sub or "then" not in sub or "else" in sub:
        return None
    for k in sub:
        if k not in ("if", "then") and k not in _ANNOTATION_ONLY_KEYS and not k.startswith("x-"):
            return None
    if_node = sub["if"]
    if not isinstance(if_node, dict) or "required" not in if_node or "properties" in if_node:
        return None
    for k in if_node:
        if (
            k not in ("type", "required")
            and k not in _ANNOTATION_ONLY_KEYS
            and not k.startswith("x-")
        ):
            return None
    has_type_obj = "type" in if_node
    if has_type_obj and if_node["type"] != "object":
        return None
    reqs = if_node["required"]
    if not isinstance(reqs, list) or not reqs or not all(isinstance(rk, str) for rk in reqs):
        return None
    return (tuple(reqs), has_type_obj, sub["then"])


_PAT_QUANT_LENGTHS: tuple[int, ...] = (16, 12, 8, 6, 4, 3, 2, 1)
_PAT_BACKREF_RE = re.compile(r"\\[1-9]")


def _compile_regex_direct(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern)
    except re.error:
        return None


def _quantize_pat_lit_len(n_chars: int) -> int:
    for ql in _PAT_QUANT_LENGTHS:
        if n_chars >= ql:
            return ql
    return 1


def _has_unsafe_qmark_group(pat: str) -> bool:
    """Return True if ``pat`` has any unescaped ``(?...)`` group other than pure ``(?:...)``."""
    if "(?" not in pat:
        return False
    n = len(pat)
    i = 0
    while i < n:
        ch = pat[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "[":
            i += 1
            if i < n and pat[i] == "^":
                i += 1
            if i < n and pat[i] == "]":
                i += 1
            while i < n and pat[i] != "]":
                i += 2 if pat[i] == "\\" else 1
            i += 1
            continue
        if ch == "(" and i + 1 < n and pat[i + 1] == "?":
            if i + 2 >= n or pat[i + 2] != ":":
                return True
            i += 3
            continue
        i += 1
    return False


def _classify_pattern_for_router(pat: str) -> tuple[str, object, bool]:
    """Classify regex ``pat`` into ``('prefix'|'suffix'|'substr'|'fallback', literal_or_lits, is_exact_prefix)``."""
    if not pat or _has_unsafe_qmark_group(pat):
        return ("fallback", None, False)
    n = len(pat)
    tokens: list[tuple[str, str]] = []
    i = 0
    while i < n:
        ch = pat[i]
        if ch == "|":
            return ("fallback", None, False)
        if ch in "*+?":
            i += 1
            while i < n and pat[i] in "?+":
                i += 1
            if tokens and tokens[-1][0] == "lit":
                tokens[-1] = ("wild", "")
            elif not tokens or tokens[-1][0] != "wild":
                tokens.append(("wild", ""))
            continue
        if ch == "{":
            j = i + 1
            while j < n and pat[j] in "0123456789,":
                j += 1
            if j > i + 1 and j < n and pat[j] == "}" and pat[i + 1 : j] != ",":
                i = j + 1
                while i < n and pat[i] in "?+":
                    i += 1
                if tokens and tokens[-1][0] == "lit":
                    tokens[-1] = ("wild", "")
                elif not tokens or tokens[-1][0] != "wild":
                    tokens.append(("wild", ""))
                continue
            tokens.append(("wild", ""))
            i += 1
            continue
        if ch == "^":
            tokens.append(("anchor_start", "") if i == 0 else ("wild", ""))
            i += 1
            continue
        if ch == "$":
            tokens.append(("anchor_end", "$") if i == n - 1 else ("wild", ""))
            i += 1
            continue
        if ch == ".":
            tokens.append(("wild", ""))
            i += 1
            continue
        if ch == "[":
            i += 1
            if i < n and pat[i] == "^":
                i += 1
            if i < n and pat[i] == "]":
                i += 1
            while i < n and pat[i] != "]":
                i += 2 if pat[i] == "\\" else 1
            i += 1
            tokens.append(("wild", ""))
            continue
        if ch == "(":
            depth = 1
            i += 1
            while i < n and depth > 0:
                c2 = pat[i]
                if c2 == "\\":
                    i += 2
                    continue
                if c2 == "[":
                    i += 1
                    if i < n and pat[i] == "^":
                        i += 1
                    if i < n and pat[i] == "]":
                        i += 1
                    while i < n and pat[i] != "]":
                        i += 2 if pat[i] == "\\" else 1
                    i += 1
                    continue
                if c2 == "(":
                    depth += 1
                elif c2 == ")":
                    depth -= 1
                i += 1
            tokens.append(("wild", ""))
            continue
        if ch == "\\":
            if i + 1 >= n:
                return ("fallback", None, False)
            nxt = pat[i + 1]
            if nxt == "A" and i == 0 and not (i + 2 < n and pat[i + 2] in "*+?{"):
                tokens.append(("anchor_start", ""))
            elif nxt in ("Z", "z") and i + 2 == n:
                tokens.append(("anchor_end", nxt))
            elif nxt in "AbBdDsSwWZzafnrtv":
                tokens.append(("wild", ""))
            elif "!" <= nxt <= "~" and not nxt.isalnum():
                tokens.append(("lit", nxt))
            else:
                return ("fallback", None, False)
            i += 2
            continue
        if ch in "\n\r)":
            tokens.append(("wild", ""))
            i += 1
            continue
        tokens.append(("lit", ch))
        i += 1

    runs: list[tuple[str, str]] = []
    for kind, val in tokens:
        if kind == "lit" and runs and runs[-1][0] == "lit":
            runs[-1] = ("lit", runs[-1][1] + val)
        elif kind == "wild" and runs and runs[-1][0] == "wild":
            pass
        else:
            runs.append((kind, val))

    if not runs:
        return ("fallback", None, False)
    if runs[0][0] == "anchor_start" and len(runs) >= 2 and runs[1][0] == "lit":
        return ("prefix", runs[1][1], len(runs) == 2)
    if runs[-1][0] == "anchor_end" and len(runs) >= 2 and runs[-2][0] == "lit":
        return ("suffix", runs[-2][1], False)
    lits = tuple(val for kind, val in runs if kind == "lit" and len(val) >= 4)
    if lits:
        return ("substr", lits, False)
    return ("fallback", None, False)


def _build_indexed_pattern_tables(
    raw_entries: list[tuple[int, str, object, object]]
) -> tuple[tuple, tuple, tuple, dict[str, tuple], tuple]:
    """Partition ``(pat_idx, pat_str, search_fn, payload)`` into prefix/suffix/4-gram/fallback tables."""
    raw_prefixes: list[tuple[str, bool, tuple]] = []
    raw_suffixes: list[tuple[str, tuple]] = []
    raw_substrs: list[tuple[tuple[str, ...], tuple]] = []
    fallbacks: list[tuple] = []

    for pidx, pat_str, sfn, payload in raw_entries:
        ent = (pidx, pat_str, sfn, payload)
        kind, info, is_exact = _classify_pattern_for_router(pat_str)
        if kind == "prefix":
            raw_prefixes.append((info, is_exact, ent))  # type: ignore[arg-type]
        elif kind == "suffix":
            raw_suffixes.append((info, ent))  # type: ignore[arg-type]
        elif kind == "substr":
            raw_substrs.append((info, ent))  # type: ignore[arg-type]
        else:
            fallbacks.append(ent)

    p_lens = {len(lit) for lit, _, _ in raw_prefixes}
    quant_p = len(p_lens) > 8
    p_by_len: dict[int, dict[str, list]] = {}
    for lit, is_exact, ent in raw_prefixes:
        blen = _quantize_pat_lit_len(len(lit)) if quant_p else len(lit)
        bkey = lit if blen == len(lit) else lit[:blen]
        exact_ok = is_exact and (blen == len(lit))
        p_by_len.setdefault(blen, {}).setdefault(bkey, []).append((exact_ok, ent))
    prefix_groups = tuple(
        (plen, {bk: tuple(elist) for bk, elist in bmap.items()})
        for plen, bmap in sorted(p_by_len.items())
    )

    s_lens = {len(lit) for lit, _ in raw_suffixes}
    quant_s = len(s_lens) > 8
    s_by_len: dict[int, dict[str, list]] = {}
    for lit, ent in raw_suffixes:
        blen = _quantize_pat_lit_len(len(lit)) if quant_s else len(lit)
        bkey = lit if blen == len(lit) else lit[-blen:]
        s_by_len.setdefault(blen, {}).setdefault(bkey, []).append(ent)
    suffix_groups = tuple(
        (slen, {bk: tuple(elist) for bk, elist in bmap.items()})
        for slen, bmap in sorted(s_by_len.items())
    )

    gram_freq: dict[str, int] = {}
    for lits, _ in raw_substrs:
        seen_g: set[str] = set()
        for lit in lits:
            for j in range(len(lit) - 3):
                seen_g.add(lit[j : j + 4])
        for g in seen_g:
            gram_freq[g] = gram_freq.get(g, 0) + 1

    gram_map: dict[str, list] = {}
    for lits, ent in raw_substrs:
        best_g: str | None = None
        best_c = 1 << 30
        for lit in lits:
            for j in range(len(lit) - 3):
                g = lit[j : j + 4]
                c = gram_freq[g]
                if c < best_c:
                    best_c = c
                    best_g = g
                    if c == 1:
                        break
            if best_c == 1:
                break
        assert best_g is not None
        gram_map.setdefault(best_g, []).append(ent)
    gram_tbl = {g: tuple(ents) for g, ents in gram_map.items()}
    gram_keys = list(gram_tbl)
    prefilter_searches = tuple(
        re.compile("|".join(re.escape(g) for g in gram_keys[c : c + 200])).search
        for c in range(0, len(gram_keys), 200)
    )
    return (
        prefix_groups,
        suffix_groups,
        prefilter_searches,
        gram_tbl,
        tuple(fallbacks),
    )


def _build_pattern_key_matcher_from_tables(tables: tuple):
    pg, sg, pf, gt, fb = tables

    def _matches_any(
        k: str,
        _pg: tuple = pg,
        _sg: tuple = sg,
        _pf: tuple = pf,
        _gt: dict = gt,
        _fb: tuple = fb,
    ) -> bool:
        nk = len(k)
        for plen, ptbl in _pg:
            if nk >= plen:
                hits = ptbl.get(k[:plen])
                if hits is not None:
                    for exact_ok, (_, _, sfn, _) in hits:
                        if exact_ok or sfn(k) is not None:
                            return True
        if _sg:
            if nk and k[-1] == "\n":
                k_nl = k[:-1]
                nk_nl = nk - 1
                for slen, stbl in _sg:
                    if nk >= slen:
                        hits = stbl.get(k[-slen:])
                        if hits is not None:
                            for _, _, sfn, _ in hits:
                                if sfn(k) is not None:
                                    return True
                    if nk_nl >= slen:
                        hits2 = stbl.get(k_nl[-slen:])
                        if hits2 is not None:
                            for _, _, sfn, _ in hits2:
                                if sfn(k) is not None:
                                    return True
            else:
                for slen, stbl in _sg:
                    if nk >= slen:
                        hits = stbl.get(k[-slen:])
                        if hits is not None:
                            for _, _, sfn, _ in hits:
                                if sfn(k) is not None:
                                    return True
        if _pf and nk >= 4:
            min_s = nk
            for pfs in _pf:
                m = pfs(k)
                if m is not None:
                    ms = m.start()
                    if ms < min_s:
                        min_s = ms
                        if min_s == 0:
                            break
            if min_s <= nk - 4:
                seen_gm: set[str] | None = set() if (nk - min_s) > 4 else None
                for j in range(min_s, nk - 3):
                    g = k[j : j + 4]
                    if seen_gm is not None:
                        if g in seen_gm:
                            continue
                        seen_gm.add(g)
                    hits = _gt.get(g)
                    if hits is not None:
                        for _, _, sfn, _ in hits:
                            if sfn(k) is not None:
                                return True
        for _, _, sfn, _ in _fb:
            if sfn(k) is not None:
                return True
        return False

    return _matches_any


def _build_fast_pat_key_matcher(
    pat_pairs: list[tuple[str, re.Pattern[str]]],
):
    """Build an O(1) indexed or combined ``callable(key) -> bool`` matcher for ``patternProperties`` keys."""
    n_p = len(pat_pairs)
    if n_p == 1:
        s0 = pat_pairs[0][1].search
        return lambda k, _s0=s0: _s0(k) is not None
    can_combine = not any(
        _has_unsafe_qmark_group(ps) or (_PAT_BACKREF_RE.search(ps) is not None)
        for ps, _ in pat_pairs
    )
    if can_combine and n_p >= 8:
        tables = _build_indexed_pattern_tables(
            [
                (idx, ps, rx.search, None)
                for idx, (ps, rx) in enumerate(pat_pairs)
            ]
        )
        idx_m = _build_pattern_key_matcher_from_tables(tables)
        s0_fb = pat_pairs[0][1].search
        return lambda k, _im=idx_m, _s0=s0_fb: (
            _im(k) if isinstance(k, str) else (_s0(k) is not None)
        )
    if can_combine:
        joined = "|".join(ps for ps, _ in pat_pairs)
        comb_rx = (
            _compile_regex_direct(joined)
            if n_p > 16
            else _compile_cached_regex(joined)
        )
        if comb_rx is not None:
            cs = comb_rx.search
            return lambda k, _cs=cs: _cs(k) is not None
    rxs_t = tuple(rx.search for _, rx in pat_pairs)
    return lambda k, _rs=rxs_t: any(s(k) is not None for s in _rs)


def _build_pat_evaluated_keys_collector(
    pat_pairs: list[tuple[str, re.Pattern[str]]],
):
    """Build ``callable(inst_dict, out_set) -> None`` with C ``x.keys() <= known_ks`` memoization on ``dict``."""
    matcher = _build_fast_pat_key_matcher(pat_pairs)
    pbox: list[tuple[frozenset[str], frozenset[str]]] = [
        (frozenset(), frozenset())
    ]

    def _collect_pat_keys(
        x: dict,
        out: set,
        _m=matcher,
        _box: list = pbox,
    ) -> None:
        if type(x) is dict:
            known_ks, matched_ks = _box[0]
            xks = x.keys()
            if xks <= known_ks:
                if matched_ks:
                    if xks <= matched_ks:
                        out.update(x)
                    else:
                        out.update(xks & matched_ks)
                return
            can_cache = len(known_ks) < 4096
            add_known: list[str] | None = None
            add_matched: list[str] | None = None
            for k in x:
                if type(k) is str and k in known_ks:
                    if k in matched_ks:
                        out.add(k)
                    continue
                is_m = _m(k)
                if is_m:
                    out.add(k)
                if can_cache and type(k) is str and len(k) <= 256:
                    if add_known is None:
                        add_known = [k]
                    else:
                        add_known.append(k)
                    if is_m:
                        if add_matched is None:
                            add_matched = [k]
                        else:
                            add_matched.append(k)
                    if len(known_ks) + len(add_known) >= 4096:
                        can_cache = False
            if add_known is not None:
                cur_k, cur_m = _box[0]
                if len(cur_k) < 4096:
                    rem = 4096 - len(cur_k)
                    keep_k = frozenset(add_known[:rem])
                    next_k = cur_k | keep_k
                    next_m = (
                        (cur_m | (frozenset(add_matched) & keep_k))
                        if add_matched is not None
                        else cur_m
                    )
                    _box[0] = (next_k, next_m)
            return
        for k in x:
            if _m(k):
                out.add(k)

    return _collect_pat_keys


def _build_fused_pattern_and_ap_validator(
    all_entries: list[tuple[int, str, object, object]],
    known_keys: frozenset[str],
    ap_fn_or_false: object,
    fallback_pair: tuple,
):
    pg, sg, pf, gt, fb = _build_indexed_pattern_tables(all_entries)
    fb_pat_fn, fb_ap_fn = fallback_pair
    ap_is_false = ap_fn_or_false is False

    def _fused_pat_ap(
        x: object,
        _pg: tuple = pg,
        _sg: tuple = sg,
        _pf: tuple = pf,
        _gt: dict = gt,
        _fb: tuple = fb,
        _kk: frozenset = known_keys,
        _ap_false: bool = ap_is_false,
        _ap_fn=ap_fn_or_false,
        _fb1=fb_pat_fn,
        _fb2=fb_ap_fn,
    ) -> bool:
        if type(x) is not dict:
            if not isinstance(x, dict):
                return True
            return (_fb1 is None or _fb1(x)) and _fb2(x)
        for k, v in x.items():
            matched_any = False
            nk = len(k)
            for plen, ptbl in _pg:
                if nk >= plen:
                    hits = ptbl.get(k[:plen])
                    if hits is not None:
                        for exact_ok, (_, _, sfn, vfn) in hits:
                            if exact_ok or sfn(k) is not None:
                                matched_any = True
                                if vfn is not _always_true and not vfn(v):
                                    return False
            if _sg:
                if nk and k[-1] == "\n":
                    k_nl = k[:-1]
                    nk_nl = nk - 1
                    seen_sfx: set[int] = set()
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for pidx, _, sfn, vfn in hits:
                                    seen_sfx.add(pidx)
                                    if sfn(k) is not None:
                                        matched_any = True
                                        if vfn is not _always_true and not vfn(v):
                                            return False
                        if nk_nl >= slen:
                            hits2 = stbl.get(k_nl[-slen:])
                            if hits2 is not None:
                                for pidx, _, sfn, vfn in hits2:
                                    if pidx not in seen_sfx and sfn(k) is not None:
                                        matched_any = True
                                        if vfn is not _always_true and not vfn(v):
                                            return False
                else:
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for _, _, sfn, vfn in hits:
                                    if sfn(k) is not None:
                                        matched_any = True
                                        if vfn is not _always_true and not vfn(v):
                                            return False
            if _pf and nk >= 4:
                min_s = nk
                for pfs in _pf:
                    m = pfs(k)
                    if m is not None:
                        ms = m.start()
                        if ms < min_s:
                            min_s = ms
                            if min_s == 0:
                                break
                if min_s <= nk - 4:
                    seen_gm: set[str] | None = set() if (nk - min_s) > 4 else None
                    for j in range(min_s, nk - 3):
                        g = k[j : j + 4]
                        if seen_gm is not None:
                            if g in seen_gm:
                                continue
                            seen_gm.add(g)
                        hits = _gt.get(g)
                        if hits is not None:
                            for _, _, sfn, vfn in hits:
                                if sfn(k) is not None:
                                    matched_any = True
                                    if vfn is not _always_true and not vfn(v):
                                        return False
            for _, _, sfn, vfn in _fb:
                if sfn(k) is not None:
                    matched_any = True
                    if vfn is not _always_true and not vfn(v):
                        return False
            if not matched_any and k not in _kk:
                if _ap_false or not _ap_fn(v):  # type: ignore[operator]
                    return False
        return True

    return _fused_pat_ap


def _build_fast_pattern_props_validator(
    raw_entries: list[tuple[int, str, object, object]]
):
    pg, sg, pf, gt, fb = _build_indexed_pattern_tables(raw_entries)

    def _pat_props_indexed(
        x: object,
        _pg: tuple = pg,
        _sg: tuple = sg,
        _pf: tuple = pf,
        _gt: dict = gt,
        _fb: tuple = fb,
    ) -> bool:
        if not isinstance(x, dict):
            return True
        for k, v in x.items():
            nk = len(k)
            for plen, ptbl in _pg:
                if nk >= plen:
                    hits = ptbl.get(k[:plen])
                    if hits is not None:
                        for exact_ok, (_, _, sfn, vfn) in hits:
                            if (exact_ok or sfn(k) is not None) and not vfn(v):
                                return False
            if _sg:
                if nk and k[-1] == "\n":
                    k_nl = k[:-1]
                    nk_nl = nk - 1
                    seen_sfx: set[int] = set()
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for pidx, _, sfn, vfn in hits:
                                    seen_sfx.add(pidx)
                                    if sfn(k) is not None and not vfn(v):
                                        return False
                        if nk_nl >= slen:
                            hits2 = stbl.get(k_nl[-slen:])
                            if hits2 is not None:
                                for pidx, _, sfn, vfn in hits2:
                                    if (
                                        pidx not in seen_sfx
                                        and sfn(k) is not None
                                        and not vfn(v)
                                    ):
                                        return False
                else:
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for _, _, sfn, vfn in hits:
                                    if sfn(k) is not None and not vfn(v):
                                        return False
            if _pf and nk >= 4:
                min_s = nk
                for pfs in _pf:
                    m = pfs(k)
                    if m is not None:
                        ms = m.start()
                        if ms < min_s:
                            min_s = ms
                            if min_s == 0:
                                break
                if min_s <= nk - 4:
                    seen_gm: set[str] | None = set() if (nk - min_s) > 4 else None
                    for j in range(min_s, nk - 3):
                        g = k[j : j + 4]
                        if seen_gm is not None:
                            if g in seen_gm:
                                continue
                            seen_gm.add(g)
                        hits = _gt.get(g)
                        if hits is not None:
                            for _, _, sfn, vfn in hits:
                                if sfn(k) is not None and not vfn(v):
                                    return False
            for _, _, sfn, vfn in _fb:
                if sfn(k) is not None and not vfn(v):
                    return False
        return True

    return _pat_props_indexed


def _build_localizer_pattern_props_router(
    raw_entries: list[tuple[int, str, object, object]]
):
    pg, sg, pf, gt, fb = _build_indexed_pattern_tables(raw_entries)

    def _collect_failing(
        subinstance: dict,
        _pg: tuple = pg,
        _sg: tuple = sg,
        _pf: tuple = pf,
        _gt: dict = gt,
        _fb: tuple = fb,
    ) -> list[tuple[int, int, str, object, str, object, bool]]:
        failing: list[tuple[int, int, str, object, str, object, bool]] = []
        for key_idx, (prop, p_val) in enumerate(subinstance.items()):
            nk = len(prop)
            for plen, ptbl in _pg:
                if nk >= plen:
                    hits = ptbl.get(prop[:plen])
                    if hits is not None:
                        for exact_ok, (pidx, pat_str, sfn, payload) in hits:
                            if exact_ok or sfn(prop) is not None:
                                p_sub, raw_pfn = payload
                                was_false = False
                                if raw_pfn is not None:
                                    try:
                                        if raw_pfn(p_val):
                                            continue
                                        was_false = True
                                    except (
                                        RecursionError,
                                        ArithmeticError,
                                        ValueError,
                                        TypeError,
                                    ):
                                        pass
                                failing.append(
                                    (
                                        pidx,
                                        key_idx,
                                        prop,
                                        p_val,
                                        pat_str,
                                        p_sub,
                                        was_false,
                                    )
                                )
            if _sg:
                if nk and prop[-1] == "\n":
                    k_nl = prop[:-1]
                    nk_nl = nk - 1
                    seen_sfx: set[int] = set()
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(prop[-slen:])
                            if hits is not None:
                                for pidx, pat_str, sfn, payload in hits:
                                    seen_sfx.add(pidx)
                                    if sfn(prop) is not None:
                                        p_sub, raw_pfn = payload
                                        was_false = False
                                        if raw_pfn is not None:
                                            try:
                                                if raw_pfn(p_val):
                                                    continue
                                                was_false = True
                                            except (
                                                RecursionError,
                                                ArithmeticError,
                                                ValueError,
                                                TypeError,
                                            ):
                                                pass
                                        failing.append(
                                            (
                                                pidx,
                                                key_idx,
                                                prop,
                                                p_val,
                                                pat_str,
                                                p_sub,
                                                was_false,
                                            )
                                        )
                        if nk_nl >= slen:
                            hits2 = stbl.get(k_nl[-slen:])
                            if hits2 is not None:
                                for pidx, pat_str, sfn, payload in hits2:
                                    if pidx not in seen_sfx and sfn(prop) is not None:
                                        p_sub, raw_pfn = payload
                                        was_false = False
                                        if raw_pfn is not None:
                                            try:
                                                if raw_pfn(p_val):
                                                    continue
                                                was_false = True
                                            except (
                                                RecursionError,
                                                ArithmeticError,
                                                ValueError,
                                                TypeError,
                                            ):
                                                pass
                                        failing.append(
                                            (
                                                pidx,
                                                key_idx,
                                                prop,
                                                p_val,
                                                pat_str,
                                                p_sub,
                                                was_false,
                                            )
                                        )
                else:
                    for slen, stbl in _sg:
                        if nk >= slen:
                            hits = stbl.get(prop[-slen:])
                            if hits is not None:
                                for pidx, pat_str, sfn, payload in hits:
                                    if sfn(prop) is not None:
                                        p_sub, raw_pfn = payload
                                        was_false = False
                                        if raw_pfn is not None:
                                            try:
                                                if raw_pfn(p_val):
                                                    continue
                                                was_false = True
                                            except (
                                                RecursionError,
                                                ArithmeticError,
                                                ValueError,
                                                TypeError,
                                            ):
                                                pass
                                        failing.append(
                                            (
                                                pidx,
                                                key_idx,
                                                prop,
                                                p_val,
                                                pat_str,
                                                p_sub,
                                                was_false,
                                            )
                                        )
            if _pf and nk >= 4 and any(pfs(prop) is not None for pfs in _pf):
                seen_gm: set[str] | None = set() if nk > 4 else None
                for j in range(nk - 3):
                    g = prop[j : j + 4]
                    if seen_gm is not None:
                        if g in seen_gm:
                            continue
                        seen_gm.add(g)
                    hits = _gt.get(g)
                    if hits is not None:
                        for pidx, pat_str, sfn, payload in hits:
                            if sfn(prop) is not None:
                                p_sub, raw_pfn = payload
                                was_false = False
                                if raw_pfn is not None:
                                    try:
                                        if raw_pfn(p_val):
                                            continue
                                        was_false = True
                                    except (
                                        RecursionError,
                                        ArithmeticError,
                                        ValueError,
                                        TypeError,
                                    ):
                                        pass
                                failing.append(
                                    (
                                        pidx,
                                        key_idx,
                                        prop,
                                        p_val,
                                        pat_str,
                                        p_sub,
                                        was_false,
                                    )
                                )
            for pidx, pat_str, sfn, payload in _fb:
                if sfn(prop) is not None:
                    p_sub, raw_pfn = payload
                    was_false = False
                    if raw_pfn is not None:
                        try:
                            if raw_pfn(p_val):
                                continue
                            was_false = True
                        except (
                            RecursionError,
                            ArithmeticError,
                            ValueError,
                            TypeError,
                        ):
                            pass
                    failing.append(
                        (pidx, key_idx, prop, p_val, pat_str, p_sub, was_false)
                    )
        if len(failing) > 1:
            failing.sort(key=lambda item: (item[0], item[1]))
        return failing

    return _collect_failing


def _combine_check_list(checks: list):
    n_c = len(checks)
    if n_c == 0:
        return _always_true
    if n_c == 1:
        return checks[0]
    if n_c == 2:
        c0, c1 = checks
        return lambda x, _f0=c0, _f1=c1: _f0(x) and _f1(x)
    if n_c == 3:
        c0, c1, c2 = checks
        return lambda x, _f0=c0, _f1=c1, _f2=c2: _f0(x) and _f1(x) and _f2(x)
    ct = tuple(checks)

    def _run_all(x: object, _cs=ct) -> bool:
        for fn in _cs:
            if not fn(x):
                return False
        return True

    return _run_all


_FUSED_KEY_PLAN_MISS = object()


def _build_c_fused_prop_pat_ap_validator(
    pn_fn,
    props_compiled: dict[str, tuple[object, frozenset[type]]],
    pats_compiled: list[tuple[int, str, object, object, frozenset[type]]],
    has_ap: bool,
    ap_forbid: bool,
    ap_fn,
    ap_uncond: frozenset[type],
    comb_match_fn,
    dict_subclass_fallback,
):
    """Fused C-level ``x.keys() <= all_vk`` + per-key dispatch plan cache for ``type(x) is dict``."""
    use_indexed_pats = len(pats_compiled) >= 8
    idx_tables = (
        _build_indexed_pattern_tables(
            [
                (pidx, pk, sfn, (vfn, vu))
                for pidx, pk, sfn, vfn, vu in pats_compiled
            ]
        )
        if use_indexed_pats
        else None
    )
    pats_tuple = tuple(pats_compiled)
    state_box: list[
        tuple[
            dict[str, object],
            frozenset[str],
            frozenset[str],
            frozenset[str],
            frozenset[str],
        ]
    ] = [({}, frozenset(), frozenset(), frozenset(), frozenset())]

    def _resolve_key(k: object) -> tuple[object, frozenset[type]]:
        if pn_fn is not _always_true and not pn_fn(k):
            return (False, frozenset())
        if not isinstance(k, str):
            return (False, frozenset()) if ap_forbid else (ap_fn, ap_uncond)
        fns = []
        uncond = _CONCRETE_JSON_TYPES_SET
        in_props = k in props_compiled
        if in_props:
            pfn, pu = props_compiled[k]
            uncond = uncond & pu
            if pfn is not _always_true:
                fns.append(pfn)
        if idx_tables is not None:
            pg, sg, pf, gt, fb_t = idx_tables
            nk = len(k)
            seen_pidx: set[int] = set()
            matched_hits: list[tuple[int, object, frozenset[type]]] = []
            for plen, ptbl in pg:
                if nk >= plen:
                    hits = ptbl.get(k[:plen])
                    if hits is not None:
                        for exact_ok, (pidx, _, sfn, (vfn, vu)) in hits:
                            if pidx not in seen_pidx and (
                                exact_ok or sfn(k) is not None
                            ):
                                seen_pidx.add(pidx)
                                matched_hits.append((pidx, vfn, vu))
            if sg:
                if nk and k[-1] == "\n":
                    k_nl = k[:-1]
                    nk_nl = nk - 1
                    for slen, stbl in sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for pidx, _, sfn, (vfn, vu) in hits:
                                    if pidx not in seen_pidx and sfn(k) is not None:
                                        seen_pidx.add(pidx)
                                        matched_hits.append((pidx, vfn, vu))
                        if nk_nl >= slen:
                            hits2 = stbl.get(k_nl[-slen:])
                            if hits2 is not None:
                                for pidx, _, sfn, (vfn, vu) in hits2:
                                    if pidx not in seen_pidx and sfn(k) is not None:
                                        seen_pidx.add(pidx)
                                        matched_hits.append((pidx, vfn, vu))
                else:
                    for slen, stbl in sg:
                        if nk >= slen:
                            hits = stbl.get(k[-slen:])
                            if hits is not None:
                                for pidx, _, sfn, (vfn, vu) in hits:
                                    if pidx not in seen_pidx and sfn(k) is not None:
                                        seen_pidx.add(pidx)
                                        matched_hits.append((pidx, vfn, vu))
            if pf and nk >= 4 and any(pfs(k) is not None for pfs in pf):
                for j in range(nk - 3):
                    hits = gt.get(k[j : j + 4])
                    if hits is not None:
                        for pidx, _, sfn, (vfn, vu) in hits:
                            if pidx not in seen_pidx and sfn(k) is not None:
                                seen_pidx.add(pidx)
                                matched_hits.append((pidx, vfn, vu))
            for pidx, _, sfn, (vfn, vu) in fb_t:
                if pidx not in seen_pidx and sfn(k) is not None:
                    seen_pidx.add(pidx)
                    matched_hits.append((pidx, vfn, vu))
            if len(matched_hits) > 1:
                matched_hits.sort(key=lambda item: item[0])
            for _, vfn, vu in matched_hits:
                uncond = uncond & vu
                if vfn is not _always_true:
                    fns.append(vfn)
        else:
            for _, _, sfn, vfn, vu in pats_tuple:
                if sfn(k) is not None:  # type: ignore[operator]
                    uncond = uncond & vu
                    if vfn is not _always_true:
                        fns.append(vfn)
        if has_ap and not in_props and (comb_match_fn is None or not comb_match_fn(k)):
            if ap_forbid:
                return (False, frozenset())
            uncond = uncond & ap_uncond
            if ap_fn is not _always_true:
                fns.append(ap_fn)
        if not fns:
            return (True, _CONCRETE_JSON_TYPES_SET)
        return (_combine_check_list(fns), uncond)

    def _check_fused_obj(
        x: object,
        _sbox: list = state_box,
        _rk=_resolve_key,
        _sub_fb=dict_subclass_fallback,
        _str_only: frozenset = _FAST_STR_TYPES,
        _sc4: frozenset = _SCALAR4_EXACT_TYPES,
        _miss: object = _FUSED_KEY_PLAN_MISS,
    ) -> bool:
        if type(x) is not dict:
            if not isinstance(x, dict):
                return True
            return _sub_fb(x)
        plans, all_vk, str_uk, sc4_uk, bad_vk = _sbox[0]
        xks = x.keys()
        if xks <= all_vk:
            if xks <= str_uk:
                vtypes = set(map(type, x.values()))
                if vtypes <= _str_only:
                    return True
                if xks <= sc4_uk and vtypes <= _sc4:
                    return True
            for k, v in x.items():
                p = plans[k]
                if p is not True and not p(v):  # type: ignore[operator]
                    return False
            return True

        can_cache_valid = len(plans) < 4096
        can_cache_bad = len(bad_vk) < 1024
        delta_plans: dict[str, object] | None = None
        delta_vk: list[str] | None = None
        delta_str: list[str] | None = None
        delta_sc4: list[str] | None = None
        delta_bad: list[str] | None = None
        ok_all = True
        for k, v in x.items():
            if type(k) is str:
                if k in bad_vk or (delta_bad is not None and k in delta_bad):
                    ok_all = False
                    break
                p = plans.get(k, _miss)
                if p is _miss and delta_plans is not None:
                    p = delta_plans.get(k, _miss)
                if p is _miss:
                    p, unc = _rk(k)
                    if len(k) <= 256:
                        if p is False:
                            if can_cache_bad:
                                if delta_bad is None:
                                    delta_bad = [k]
                                else:
                                    delta_bad.append(k)
                                if len(bad_vk) + len(delta_bad) >= 1024:
                                    can_cache_bad = False
                        elif can_cache_valid:
                            if delta_plans is None:
                                delta_plans = {k: p}
                                delta_vk = [k]
                            else:
                                delta_plans[k] = p
                                delta_vk.append(k)  # type: ignore[union-attr]
                            if str in unc:
                                if delta_str is None:
                                    delta_str = [k]
                                else:
                                    delta_str.append(k)
                            if _sc4 <= unc:
                                if delta_sc4 is None:
                                    delta_sc4 = [k]
                                else:
                                    delta_sc4.append(k)
                            if len(plans) + len(delta_plans) >= 4096:
                                can_cache_valid = False
            else:
                p, _ = _rk(k)
            if p is False or (p is not True and not p(v)):  # type: ignore[operator]
                ok_all = False
                break
        if delta_plans is not None or delta_bad is not None:
            cur_plans, cur_vk, cur_str, cur_sc4, cur_bad = _sbox[0]
            if delta_plans is not None and len(cur_plans) < 4096:
                rem_v = 4096 - len(cur_plans)
                if len(delta_plans) <= rem_v:
                    next_plans = {**cur_plans, **delta_plans}
                    next_vk = cur_vk | frozenset(delta_vk)  # type: ignore[arg-type]
                    next_str = (
                        (cur_str | frozenset(delta_str))
                        if delta_str is not None
                        else cur_str
                    )
                    next_sc4 = (
                        (cur_sc4 | frozenset(delta_sc4))
                        if delta_sc4 is not None
                        else cur_sc4
                    )
                else:
                    keep_ks = delta_vk[:rem_v]  # type: ignore[index]
                    keep_set = frozenset(keep_ks)
                    next_plans = {
                        **cur_plans,
                        **{dk: delta_plans[dk] for dk in keep_ks},
                    }
                    next_vk = cur_vk | keep_set
                    next_str = (
                        (cur_str | (frozenset(delta_str) & keep_set))
                        if delta_str is not None
                        else cur_str
                    )
                    next_sc4 = (
                        (cur_sc4 | (frozenset(delta_sc4) & keep_set))
                        if delta_sc4 is not None
                        else cur_sc4
                    )
            else:
                next_plans = cur_plans
                next_vk = cur_vk
                next_str = cur_str
                next_sc4 = cur_sc4
            if delta_bad is not None and len(cur_bad) < 1024:
                rem_b = 1024 - len(cur_bad)
                next_bad = cur_bad | frozenset(delta_bad[:rem_b])
            else:
                next_bad = cur_bad
            if next_plans is not cur_plans or next_bad is not cur_bad:
                _sbox[0] = (
                    next_plans,
                    next_vk,
                    next_str,
                    next_sc4,
                    next_bad,
                )
        return ok_all

    return _check_fused_obj


class _SchemaMemoTLS(_thread._local):
    """Per-thread generation-counted ``$defs``/``$ref`` memo state with O(1) entry/teardown and zero object retention."""

    __slots__ = ("active", "gen", "cur_gen", "cells", "pool")

    def __init__(self) -> None:
        self.active: bool = False
        self.gen: int = 0
        self.cur_gen: int = 0
        self.cells: list[list[object]] | None = None
        self.pool: list[list[object]] | None = None


def _count_internal_ref_targets(
    root_schema: dict,
    anchors: dict[str, dict],
    has_nested_id: bool,
) -> dict[int, int]:
    """Iteratively count reference multiplicities by ``id(target_node)`` without deep Python stack recursion."""
    counts: dict[int, int] = {}
    stack: list[object] = [root_schema]
    seen: set[int] = set()
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            cid = id(cur)
            if cid in seen:
                continue
            seen.add(cid)
            for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
                if rk in cur:
                    tgt = _resolve_internal_ref(
                        root_schema,
                        cur[rk],
                        anchors,
                        has_nested_id,
                        is_dynamic=is_dyn,
                    )
                    if isinstance(tgt, dict):
                        tid = id(tgt)
                        counts[tid] = counts.get(tid, 0) + 1
            for k, v in cur.items():
                if k not in ("const", "enum", "default", "examples") and isinstance(
                    v, (dict, list)
                ):
                    stack.append(v)
        elif isinstance(cur, list):
            for el in cur:
                if isinstance(el, (dict, list)):
                    stack.append(el)
    return counts


def _compile_fast_draft202012(
    schema: object,
    *,
    _prevalidated: bool = False,
    _localizer_ctx: dict[str, object] | None = None,
):
    """Compile self-contained Draft 2020-12 ``schema`` into a fast bool closure."""
    partial_mode = _localizer_ctx is not None
    if not partial_mode:
        if not _prevalidated and not _fast_is_valid_draft202012_schema(schema):
            return None
        if isinstance(schema, bool):
            return _always_true if schema else _always_false
    else:
        if isinstance(schema, bool):
            return _always_true if schema else _always_false
    if not isinstance(schema, dict):
        return None
    if schema.get("$schema") not in (
        None,
        "https://json-schema.org/draft/2020-12/schema",
        "https://json-schema.org/draft/2020-12/schema#",
    ):
        return None
    if "$vocabulary" in schema or "$recursiveAnchor" in schema or "$recursiveRef" in schema:
        return None
    if not partial_mode:
        all_meta_valid = True
        valid_node_ids: set[int] | None = None
    elif _prevalidated:
        all_meta_valid = True
        valid_node_ids = None
    else:
        assert _localizer_ctx is not None
        if "valid_node_ids" in _localizer_ctx:
            valid_node_ids = _localizer_ctx["valid_node_ids"]  # type: ignore[assignment]
            all_meta_valid = bool(_localizer_ctx["all_meta_valid"])
        else:
            valid_node_ids = set()
            all_meta_valid = _collect_valid_draft202012_node_ids(
                schema, valid_node_ids
            )
            _localizer_ctx["valid_node_ids"] = valid_node_ids
            _localizer_ctx["all_meta_valid"] = all_meta_valid

    anchors_box: list[tuple[dict[str, dict], bool] | None] = (
        _localizer_ctx.setdefault("anchors_box", [None])  # type: ignore[assignment]
        if partial_mode
        else [None]
    )

    raw_defs = schema.get("$defs")
    root_defs: dict[str, object] = raw_defs if isinstance(raw_defs, dict) else {}
    raw_definitions = schema.get("definitions")
    root_definitions: dict[str, object] = (
        raw_definitions if isinstance(raw_definitions, dict) else {}
    )
    def_name_by_id: dict[int, tuple[str, str]] = {}
    for dn, dv in root_defs.items():
        if isinstance(dv, dict):
            def_name_by_id[id(dv)] = ("$defs", dn)
    for dn, dv in root_definitions.items():
        if isinstance(dv, dict) and id(dv) not in def_name_by_id:
            def_name_by_id[id(dv)] = ("definitions", dn)

    def _resolve_static_ref(ref_str: object, *, is_dynamic: bool = False):
        return _resolve_internal_ref(
            schema, ref_str, is_dynamic=is_dynamic, anchors_box=anchors_box
        )

    bucket_memo: dict[int, object] = {}
    disc_memo: dict[int, object] = (
        _localizer_ctx.setdefault("disc_memo", {})  # type: ignore[assignment]
        if partial_mode
        else {}
    )

    root_slot: list[object] = [None]
    ref_slots: dict[int, list[object]] = {}
    promoted_targets: set[int] = set()
    pending_targets: list[tuple[dict, list[object]]] = []
    ref_stack_depth: list[int] = [0]
    inline_node_memo: dict[int, object] = {}
    eval_props_fns: dict[int, object] = {}
    eval_items_fns: dict[int, object] = {}
    memo_tls = _SchemaMemoTLS()
    memo_count: list[int] = [0]
    allow_memo_alloc: list[bool] = [True]
    saw_wide_props: list[bool] = [False]
    skip_wide_subtree_check = (
        bool(_localizer_ctx.get("skip_wide_subtree_check"))
        if partial_mode
        else False
    )
    compilable_memo: dict[int, bool] = {}
    visiting_comp: set[int] = set()

    loc_node_fns: dict[int, object] | None = (
        _localizer_ctx["node_fns"] if partial_mode else None  # type: ignore[index,assignment]
    )
    loc_raw_fns: dict[int, object] | None = (
        _localizer_ctx["raw_fns"] if partial_mode else None  # type: ignore[index,assignment]
    )
    loc_kept: list[object] | None = (
        _localizer_ctx["kept_nodes"] if partial_mode else None  # type: ignore[index,assignment]
    )
    loc_tls: _LocalizerCacheTLS | None = (
        _localizer_ctx["tls"] if partial_mode else None  # type: ignore[index,assignment]
    )
    forbid_root_ref = bool(_localizer_ctx.get("forbid_root_ref")) if partial_mode else False  # type: ignore[union-attr]
    forbid_target_ids: frozenset[int] = (
        _localizer_ctx.get("forbid_target_ids", frozenset()) if partial_mode else frozenset()  # type: ignore[union-attr,assignment]
    )
    allow_root_ref = (not forbid_root_ref) and not any(
        k not in _SUPPORTED_COMPILE_KEYS and not k.startswith("x-") for k in schema
    )
    used_lazy_root: list[bool] = [False]
    used_lazy_targets: set[int] = set()
    failed_partial_ids: set[int] = set()

    def _is_recursive_json_value_target(tgt: dict) -> bool:
        info = def_name_by_id.get(id(tgt))
        if info is None:
            return False
        sec, dn = info
        if sec == "$defs":
            return _is_recursive_json_value_def(tgt, dn)
        core = {
            k: v
            for k, v in tgt.items()
            if k not in ("$comment", "title", "description")
        }
        comb = (
            core.get("oneOf")
            if core.keys() == {"oneOf"}
            else core.get("anyOf")
            if core.keys() == {"anyOf"}
            else None
        )
        if not isinstance(comb, list) or len(comb) != 6:
            return False
        self_ref = {"$ref": f"#/{sec}/{dn}"}
        expected = [
            {"type": "null"},
            {"type": "boolean"},
            {"type": "number"},
            {"type": "string"},
            {"type": "array", "items": self_ref},
            {"type": "object", "additionalProperties": self_ref},
        ]
        cleaned = [
            {
                k: v
                for k, v in arm.items()
                if k not in ("$comment", "title", "description")
            }
            for arm in comb
            if isinstance(arm, dict)
        ]
        return len(cleaned) == 6 and all(req in cleaned for req in expected)

    def _make_memo_wrapper(inner_fn):
        cell_idx = memo_count[0]
        memo_count[0] = cell_idx + 1

        def _memo_fn(
            x: object,
            _fn=inner_fn,
            _idx: int = cell_idx,
            _tls: _SchemaMemoTLS = memo_tls,
        ) -> bool:
            cells = _tls.cells
            if cells is not None:
                cell = cells[_idx]
                g = _tls.cur_gen
                oid = id(x)
                if cell[0] == g:
                    if cell[1] == oid:
                        return cell[2]  # type: ignore[return-value]
                    ov = cell[3]
                    if ov is not None and oid in ov:  # type: ignore[operator]
                        return ov[oid]  # type: ignore[index]
                res = _fn(x)
                if cell[0] != g:
                    cell[0] = g
                    cell[1] = oid
                    cell[2] = res
                    cell[3] = None
                else:
                    ov2 = cell[3]
                    if ov2 is None:
                        ov2 = {cell[1]: cell[2]}
                        cell[3] = ov2
                    elif len(ov2) >= 4096:  # type: ignore[arg-type]
                        ov2.clear()  # type: ignore[union-attr]
                    ov2[oid] = res  # type: ignore[index]
                    cell[1] = oid
                    cell[2] = res
                return res
            return _fn(x)

        return _memo_fn

    def _promote_target_slot(tgt_node: dict, slot: list[object]) -> None:
        tid = id(tgt_node)
        promoted_targets.add(tid)
        if not allow_memo_alloc[0] or slot[2]:
            return
        cur_fn = slot[0]
        if cur_fn is None or cur_fn in (
            _always_true,
            _always_false,
            _fast_json_value,
        ):
            return
        inner_fn = (
            loc_raw_fns.get(tid, cur_fn)
            if (partial_mode and loc_raw_fns is not None)
            else cur_fn
        )
        m_fn = _make_memo_wrapper(inner_fn)
        slot[0] = m_fn
        slot[2] = True
        if partial_mode:
            assert loc_raw_fns is not None and loc_node_fns is not None
            loc_raw_fns[tid] = m_fn
            loc_node_fns[tid] = m_fn

    def _finalize_target_slot(tgt_node: dict, slot: list[object]) -> object:
        tid = id(tgt_node)
        c_def = _compile_node(tgt_node, is_root=False)
        if c_def is None:
            ref_slots[tid] = _FAILED_DEF_SLOT
            return None
        slot[0] = c_def
        if c_def in (_always_true, _always_false):
            return c_def
        if tid in promoted_targets:
            _promote_target_slot(tgt_node, slot)
        return slot[1]

    def _compile_ref(ref: object, *, is_dynamic: bool = False):
        tgt = _resolve_static_ref(ref, is_dynamic=is_dynamic)
        if tgt is None:
            return None
        if isinstance(tgt, bool):
            return _always_true if tgt else _always_false
        if tgt is schema:
            if not allow_root_ref:
                return None
            if root_slot[0] is None:
                used_lazy_root[0] = True
            return root_slot[0] or (lambda x, _s=root_slot: _s[0](x))
        tid = id(tgt)
        if tid in forbid_target_ids:
            return None
        if tid in ref_slots:
            s = ref_slots[tid]
            if s is _FAILED_DEF_SLOT:
                return None
            if s[0] is None:
                used_lazy_targets.add(tid)
                promoted_targets.add(tid)
            elif not s[2]:
                _promote_target_slot(tgt, s)
            if s[0] in (_always_true, _always_false, _fast_json_value):
                return s[0]
            return s[1]
        slot: list[object] = [None, None, False]
        slot[1] = lambda x, _s=slot: _s[0](x)
        ref_slots[tid] = slot
        if _is_recursive_json_value_target(tgt):
            slot[0] = _fast_json_value
            if partial_mode:
                _record_partial_fn(tgt, _fast_json_value)
                _walk_partial_children(tgt)
            return _fast_json_value
        if ref_stack_depth[0] >= 32:
            used_lazy_targets.add(tid)
            pending_targets.append((tgt, slot))
            return slot[1]
        ref_stack_depth[0] += 1
        try:
            return _finalize_target_slot(tgt, slot)
        finally:
            ref_stack_depth[0] -= 1

    def _record_partial_fn(node: dict, raw_fn: object) -> object:
        assert loc_node_fns is not None and loc_raw_fns is not None
        assert loc_kept is not None and loc_tls is not None
        nid = id(node)
        existing = loc_node_fns.get(nid)
        if existing is not None:
            return existing
        loc_kept.append(node)
        loc_raw_fns[nid] = raw_fn
        if raw_fn in (_always_true, _always_false):
            loc_node_fns[nid] = raw_fn
            return raw_fn
        if ("$ref" in node and node.keys() <= _PURE_REF_ALLOWED_KEYS) or (
            "$dynamicRef" in node and node.keys() <= _PURE_DYN_REF_ALLOWED_KEYS
        ):
            loc_node_fns[nid] = raw_fn
            return raw_fn
        tv_r = node.get("type")
        if isinstance(tv_r, str):
            if tv_r not in ("object", "array"):
                loc_node_fns[nid] = raw_fn
                return raw_fn
            if (
                tv_r == "object"
                and node.get("additionalProperties") is False
                and "patternProperties" not in node
                and len(node.get("properties", ())) < 32
            ):
                loc_node_fns[nid] = raw_fn
                return raw_fn
        elif "const" in node and type(node["const"]) not in (dict, list):
            loc_node_fns[nid] = raw_fn
            return raw_fn
        else:
            nbuckets = _inferred_type_buckets(
                node, root_defs, 0, bucket_memo, _resolve_static_ref
            )
            if (
                nbuckets is not None
                and "object" not in nbuckets
                and "array" not in nbuckets
            ):
                loc_node_fns[nid] = raw_fn
                return raw_fn
        cid = nid
        if "$ref" in node and node.keys() <= _PURE_REF_ALLOWED_KEYS:
            rtgt_c = _resolve_static_ref(node["$ref"], is_dynamic=False)
            if isinstance(rtgt_c, dict):
                cid = id(rtgt_c)

        def _cached_loc_fn(
            x: object,
            _fn=raw_fn,
            _cid: int = cid,
            _tls: _LocalizerCacheTLS = loc_tls,
        ) -> bool:
            tx = type(x)
            if (tx is list or tx is dict) and len(x) >= 32:
                c = _tls.current_cache
                if c is not None:
                    ck = (_cid, id(x))
                    hit = c.get(ck)
                    if hit is not None:
                        return hit[1]
                    res = _fn(x)  # type: ignore[operator]
                    if len(c) >= 4096:
                        c.clear()
                    c[ck] = (x, res)
                    return res
            return _fn(x)  # type: ignore[operator]

        loc_node_fns[nid] = _cached_loc_fn
        return _cached_loc_fn

    def _walk_partial_children(d: dict) -> None:
        for sk in (
            "items",
            "contains",
            "additionalProperties",
            "propertyNames",
            "not",
            "if",
            "then",
            "else",
            "unevaluatedItems",
            "unevaluatedProperties",
        ):
            sv = d.get(sk)
            if isinstance(sv, dict):
                _compile_node(sv, is_root=False)
        for lk in ("prefixItems", "allOf", "anyOf", "oneOf"):
            lv = d.get(lk)
            if isinstance(lv, list):
                for el in lv:
                    if isinstance(el, dict):
                        _compile_node(el, is_root=False)
        for mk in (
            "properties",
            "patternProperties",
            "dependentSchemas",
            "$defs",
            "definitions",
        ):
            mv = d.get(mk)
            if isinstance(mv, dict):
                if mk == "properties" and len(mv) >= 32:
                    continue
                for el in mv.values():
                    if isinstance(el, dict):
                        _compile_node(el, is_root=False)

    def _can_compile_subtree(sub: object) -> bool:
        if isinstance(sub, bool):
            return True
        if not isinstance(sub, dict):
            return False
        if not partial_mode or all_meta_valid:
            sks = sub.keys()
            if sks <= _FAST_LEAF_COMPILABLE_KEYS:
                return True
            if sks <= _FAST_SIMPLE_OBJ_COMPILABLE_KEYS:
                pm_fast = sub["properties"]
                return isinstance(pm_fast, dict) and all(
                    _can_compile_subtree(pv_f) for pv_f in pm_fast.values()
                )
        sid = id(sub)
        cached_c = compilable_memo.get(sid)
        if cached_c is not None:
            return cached_c
        if sid in visiting_comp:
            return True
        if sub is not schema and _has_subresource_bailout(sub):
            compilable_memo[sid] = False
            return False
        if partial_mode and not all_meta_valid and (
            valid_node_ids is None or sid not in valid_node_ids
        ):
            compilable_memo[sid] = False
            return False
        if not (sub.keys() <= _SUPPORTED_COMPILE_KEYS) and any(
            not (isinstance(k, str) and k.startswith("x-"))
            for k in (sub.keys() - _SUPPORTED_COMPILE_KEYS)
        ):
            compilable_memo[sid] = False
            return False
        if "unevaluatedProperties" in sub or "unevaluatedItems" in sub:
            ok_u = _compile_node(sub, is_root=False) is not None
            compilable_memo[sid] = ok_u
            return ok_u
        visiting_comp.add(sid)
        try:
            if "$ref" in sub and _compile_ref(sub["$ref"], is_dynamic=False) is None:
                compilable_memo[sid] = False
                return False
            if (
                "$dynamicRef" in sub
                and _compile_ref(sub["$dynamicRef"], is_dynamic=True) is None
            ):
                compilable_memo[sid] = False
                return False
            if "pattern" in sub:
                pat_v = sub["pattern"]
                if not isinstance(pat_v, str) or _compile_cached_regex(pat_v) is None:
                    compilable_memo[sid] = False
                    return False
            patm_s = sub.get("patternProperties")
            if patm_s is not None:
                if not isinstance(patm_s, dict):
                    compilable_memo[sid] = False
                    return False
                if patm_s:
                    use_dir_s = len(patm_s) > 64
                    for pk_s, pv_s in patm_s.items():
                        rx_s = (
                            _compile_regex_direct(pk_s)
                            if use_dir_s
                            else _compile_cached_regex(pk_s)
                        ) if isinstance(pk_s, str) else None
                        if rx_s is None or not _can_compile_subtree(pv_s):
                            compilable_memo[sid] = False
                            return False
                    if "additionalProperties" in sub:
                        joined_s = "|".join(patm_s)
                        if joined_s:
                            crx_s = (
                                _compile_regex_direct(joined_s)
                                if len(patm_s) > 16
                                else _compile_cached_regex(joined_s)
                            )
                            if crx_s is None:
                                compilable_memo[sid] = False
                                return False
            for sk_s in (
                "items",
                "contains",
                "additionalProperties",
                "propertyNames",
                "not",
                "if",
                "then",
                "else",
            ):
                if sk_s in sub and not _can_compile_subtree(sub[sk_s]):
                    compilable_memo[sid] = False
                    return False
            for lk_s in ("prefixItems", "allOf", "anyOf", "oneOf"):
                if lk_s in sub:
                    lv_s = sub[lk_s]
                    if not isinstance(lv_s, list) or not all(
                        _can_compile_subtree(el_s) for el_s in lv_s
                    ):
                        compilable_memo[sid] = False
                        return False
            for mk_s in ("properties", "dependentSchemas"):
                if mk_s in sub:
                    mv_s = sub[mk_s]
                    if not isinstance(mv_s, dict) or not all(
                        _can_compile_subtree(pv_s) for pv_s in mv_s.values()
                    ):
                        compilable_memo[sid] = False
                        return False
        finally:
            visiting_comp.discard(sid)
        compilable_memo[sid] = True
        return True

    stat_ep_memo: dict[
        tuple[int, bool],
        tuple[bool, frozenset[str], tuple[tuple[str, re.Pattern[str]], ...]],
    ] = {}

    def _static_evaluated_props_inner(
        node: object, visited: set[int] | None, allow_allof: bool = True
    ) -> tuple[bool, bool, set[str], list[tuple[str, re.Pattern[str]]]]:
        if isinstance(node, bool):
            return (True, False, set(), [])
        if not isinstance(node, dict):
            return (False, False, set(), [])
        nid = id(node)
        mkey = (nid, allow_allof)
        is_sub = visited is not None
        if is_sub:
            assert visited is not None
            if nid in visited:
                return (False, True, set(), [])
            cached_ep = stat_ep_memo.get(mkey)
            if cached_ep is not None:
                ok_m, ks_m, ps_m = cached_ep
                return (ok_m, False, set(ks_m), list(ps_m))
            if node is not schema and _has_subresource_bailout(node):
                stat_ep_memo[mkey] = (False, frozenset(), ())
                return (False, False, set(), [])
            up_c = node.get("unevaluatedProperties")
            if up_c is not None and up_c is not False:
                stat_ep_memo[mkey] = (False, frozenset(), ())
                return (False, False, set(), [])
            next_vis = visited | {nid}
        else:
            next_vis = {nid}
        for dyn_kw in ("anyOf", "oneOf", "if", "dependentSchemas"):
            if dyn_kw in node:
                if is_sub:
                    stat_ep_memo[mkey] = (False, frozenset(), ())
                return (False, False, set(), [])
        if not allow_allof and "allOf" in node:
            if is_sub:
                stat_ep_memo[mkey] = (False, frozenset(), ())
            return (False, False, set(), [])
        ap_c = node.get("additionalProperties")
        if ap_c is not None and ap_c is not False:
            if is_sub:
                stat_ep_memo[mkey] = (False, frozenset(), ())
            return (False, False, set(), [])
        keys: set[str] = set()
        pats: list[tuple[str, re.Pattern[str]]] = []
        seen_pstrs: set[str] = set()
        pm_c = node.get("properties")
        if isinstance(pm_c, dict):
            keys.update(pm_c.keys())
        patm_c = node.get("patternProperties")
        if isinstance(patm_c, dict):
            use_dir_ep = len(patm_c) > 64
            for pk in patm_c:
                rx = (
                    _compile_regex_direct(pk)
                    if use_dir_ep
                    else _compile_cached_regex(pk)
                )
                if rx is None:
                    if is_sub:
                        stat_ep_memo[mkey] = (False, frozenset(), ())
                    return (False, False, set(), [])
                if pk not in seen_pstrs:
                    seen_pstrs.add(pk)
                    pats.append((pk, rx))
        for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
            if rk in node:
                tgt = _resolve_static_ref(node[rk], is_dynamic=is_dyn)
                if tgt is None:
                    if is_sub:
                        stat_ep_memo[mkey] = (False, frozenset(), ())
                    return (False, False, set(), [])
                ok_r, cyc_r, r_k, r_p = _static_evaluated_props_inner(
                    tgt, next_vis, allow_allof
                )
                if not ok_r:
                    if is_sub and not cyc_r:
                        stat_ep_memo[mkey] = (False, frozenset(), ())
                    return (False, cyc_r, set(), [])
                keys |= r_k
                for pk_r, rx_r in r_p:
                    if pk_r not in seen_pstrs:
                        seen_pstrs.add(pk_r)
                        pats.append((pk_r, rx_r))
        if "allOf" in node:
            for arm in node["allOf"]:
                ok_a, cyc_a, a_k, a_p = _static_evaluated_props_inner(
                    arm, next_vis, allow_allof
                )
                if not ok_a:
                    if is_sub and not cyc_a:
                        stat_ep_memo[mkey] = (False, frozenset(), ())
                    return (False, cyc_a, set(), [])
                keys |= a_k
                for pk_a, rx_a in a_p:
                    if pk_a not in seen_pstrs:
                        seen_pstrs.add(pk_a)
                        pats.append((pk_a, rx_a))
        if is_sub:
            stat_ep_memo[mkey] = (True, frozenset(keys), tuple(pats))
        return (True, False, keys, pats)

    def _static_evaluated_props(
        node: object, allow_allof: bool = True
    ) -> tuple[bool, set[str], list[tuple[str, re.Pattern[str]]]]:
        ok_s, _, ks_s, ps_s = _static_evaluated_props_inner(
            node, None, allow_allof
        )
        return (ok_s, ks_s, ps_s)

    def _compile_sub_for_collector(sub: object):
        if sub is schema:
            if not allow_root_ref:
                return None
            if root_slot[0] is None:
                used_lazy_root[0] = True
            return root_slot[0] or (lambda x, _s=root_slot: _s[0](x))
        return _compile_node(sub, is_root=False)

    def _build_eval_props_collector(node: object):
        if isinstance(node, bool):
            return lambda _x, _out, _done: None
        if not isinstance(node, dict):
            return None
        if node is not schema and _has_subresource_bailout(node):
            return None
        nid = id(node)
        existing_c = eval_props_fns.get(nid)
        if existing_c is not None:
            return None if existing_c is False else existing_c
        box: list[object] = [None]
        fn_proxy = lambda x, out, done, _b=box: _b[0](x, out, done)
        eval_props_fns[nid] = fn_proxy

        def _fail():
            eval_props_fns[nid] = False
            return None

        steps = []
        for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
            if rk in node:
                tgt = _resolve_static_ref(node[rk], is_dynamic=is_dyn)
                if tgt is None:
                    return _fail()
                sub_c = _build_eval_props_collector(tgt)
                if sub_c is None:
                    return _fail()
                steps.append(sub_c)
        pm_c = node.get("properties")
        if isinstance(pm_c, dict) and pm_c:
            pks = frozenset(pm_c.keys())
            steps.append(
                lambda x, out, _done, _pks=pks: out.update(_pks & x.keys())
                if type(x) is dict
                else out.update(_pks & set(x.keys()))
            )
        for kw in ("additionalProperties", "unevaluatedProperties"):
            if kw in node and node[kw] is not False:
                sub_vfn = _compile_sub_for_collector(node[kw])
                if sub_vfn is None:
                    return _fail()
                if sub_vfn is _always_true:
                    steps.append(
                        lambda x, out, _done: out.update(x)
                        if type(x) is dict
                        else out.update(k for k, _ in x.items())
                    )
                else:
                    steps.append(
                        lambda x, out, _done, _vf=sub_vfn: out.update(
                            k for k, v in x.items() if _vf(v)
                        )
                    )
        patm_c = node.get("patternProperties")
        if isinstance(patm_c, dict) and patm_c:
            use_dir_c = len(patm_c) > 64
            pat_pairs_c: list[tuple[str, re.Pattern[str]]] = []
            for pk in patm_c:
                rx = (
                    _compile_regex_direct(pk)
                    if use_dir_c
                    else _compile_cached_regex(pk)
                )
                if rx is None:
                    return _fail()
                pat_pairs_c.append((pk, rx))
            pat_col_fn = _build_pat_evaluated_keys_collector(pat_pairs_c)
            steps.append(lambda x, out, _done, _pcf=pat_col_fn: _pcf(x, out))
        ds_c = node.get("dependentSchemas")
        if isinstance(ds_c, dict) and ds_c:
            ds_pairs = []
            for dk, dv in ds_c.items():
                dcf = _build_eval_props_collector(dv)
                if dcf is None:
                    return _fail()
                ds_pairs.append((dk, dcf))
            ds_t = tuple(ds_pairs)
            if len(ds_t) >= 8:
                ds_map_c = dict(ds_t)
                ds_half_c = len(ds_map_c) >> 1

                def _ds_step_wide(
                    x: dict,
                    out: set,
                    done: set[int],
                    _dsc: tuple = ds_t,
                    _dsm: dict = ds_map_c,
                    _half: int = ds_half_c,
                ) -> None:
                    if type(x) is dict and len(x) < _half:
                        for k in x:
                            cf = _dsm.get(k)
                            if cf is not None:
                                cf(x, out, done)
                        return
                    for dk, cf in _dsc:
                        if dk in x:
                            cf(x, out, done)

                steps.append(_ds_step_wide)
            else:

                def _ds_step(
                    x: dict, out: set, done: set[int], _dsc: tuple = ds_t
                ) -> None:
                    for dk, cf in _dsc:
                        if dk in x:
                            cf(x, out, done)

                steps.append(_ds_step)
        if "allOf" in node:
            a_raw = node["allOf"]
            arms_pairs_a = []
            for arm in a_raw:
                avf = _compile_sub_for_collector(arm)
                acf = _build_eval_props_collector(arm)
                if avf is None or acf is None:
                    return _fail()
                arms_pairs_a.append((avf, acf))
            arms_ta = tuple(arms_pairs_a)
            used_part_a = False
            if len(a_raw) >= 4:
                d_groups_c: dict[str, list[tuple[int, tuple[str, ...], bool]]] = {}
                r_entries_c: list[tuple[int, tuple[str, ...]]] = []
                oth_idxs_c: list[int] = []
                for a_idx, arm in enumerate(a_raw):
                    da = _extract_allof_if_then_disc_arm(arm)
                    if da is not None:
                        d_groups_c.setdefault(da[0], []).append(
                            (a_idx, da[1], "required" in arm["if"])  # type: ignore[index]
                        )
                        continue
                    ra = _extract_allof_if_then_req_arm(arm)
                    if ra is not None:
                        r_entries_c.append((a_idx, ra[0]))
                        continue
                    oth_idxs_c.append(a_idx)
                act_dgs_c = []
                for dk_c, ents_c in d_groups_c.items():
                    if len(ents_c) >= 2:
                        vm_c: dict[str, list[int]] = {}
                        ms_c: list[int] = []
                        for a_idx, vals_c, req_c in ents_c:
                            for vc in vals_c:
                                vm_c.setdefault(vc, []).append(a_idx)
                            if not req_c:
                                ms_c.append(a_idx)
                        act_dgs_c.append(
                            (
                                dk_c,
                                {vc: tuple(il) for vc, il in vm_c.items()},
                                tuple(ms_c),
                            )
                        )
                    else:
                        oth_idxs_c.append(ents_c[0][0])
                req_part_c = None
                if len(r_entries_c) >= 8:
                    rk_f_c: dict[str, int] = {}
                    for _, rks_c in r_entries_c:
                        for rk_c in set(rks_c):
                            rk_f_c[rk_c] = rk_f_c.get(rk_c, 0) + 1
                    bk_c: dict[str, list[int]] = {}
                    for a_idx, rks_c in r_entries_c:
                        sig_c = min(rks_c, key=lambda rk_c: (rk_f_c[rk_c], rk_c))
                        bk_c.setdefault(sig_c, []).append(a_idx)
                    if len(bk_c) >= 2:
                        fr_c = {k_c: tuple(v_c) for k_c, v_c in bk_c.items()}
                        req_part_c = (fr_c, tuple(fr_c.items()), len(fr_c) >> 1)
                if req_part_c is None and r_entries_c:
                    oth_idxs_c.extend(a_idx for a_idx, _ in r_entries_c)
                if act_dgs_c or req_part_c is not None:
                    used_part_a = True
                    oth_t_c = tuple(arms_ta[i] for i in sorted(oth_idxs_c))
                    dgs_t_c = tuple(act_dgs_c)

                    def _allof_part_step(
                        x: dict,
                        out: set,
                        done: set[int],
                        _ac: tuple = arms_ta,
                        _oth: tuple = oth_t_c,
                        _dgs: tuple = dgs_t_c,
                        _rp=req_part_c,
                    ) -> None:
                        if type(x) is not dict:
                            for vf, cf in _ac:
                                if vf(x):
                                    cf(x, out, done)
                            return
                        for vf, cf in _oth:
                            if vf(x):
                                cf(x, out, done)
                        for dk_c, vm_c, ms_c in _dgs:
                            if dk_c not in x:
                                idxs_c = ms_c
                            else:
                                dv_c = x[dk_c]
                                idxs_c = (
                                    vm_c.get(dv_c, ())
                                    if isinstance(dv_c, str)
                                    else ()
                                )
                            for ci in idxs_c:
                                vf, cf = _ac[ci]
                                if vf(x):
                                    cf(x, out, done)
                        if _rp is not None:
                            rtbl, ritems, rhalf = _rp
                            if len(x) < rhalf:
                                for pk in x:
                                    b_idxs = rtbl.get(pk)
                                    if b_idxs is not None:
                                        for ci in b_idxs:
                                            vf, cf = _ac[ci]
                                            if vf(x):
                                                cf(x, out, done)
                            else:
                                for pk, b_idxs in ritems:
                                    if pk in x:
                                        for ci in b_idxs:
                                            vf, cf = _ac[ci]
                                            if vf(x):
                                                cf(x, out, done)

                    steps.append(_allof_part_step)
            if not used_part_a:

                def _allof_step(
                    x: dict, out: set, done: set[int], _ac: tuple = arms_ta
                ) -> None:
                    for vf, cf in _ac:
                        if vf(x):
                            cf(x, out, done)

                steps.append(_allof_step)
        for comb_kw in ("oneOf", "anyOf"):
            if comb_kw in node:
                u_arms = node[comb_kw]
                arms_pairs = []
                for arm in u_arms:
                    avf = _compile_sub_for_collector(arm)
                    acf = _build_eval_props_collector(arm)
                    if avf is None or acf is None:
                        return _fail()
                    arms_pairs.append((avf, acf))
                arms_t = tuple(arms_pairs)
                u_cand_fn = None
                if len(u_arms) >= 4:
                    u_cand_fn = _build_localizer_union_candidates_fn(
                        u_arms, root_defs, disc_memo, _resolve_static_ref
                    )
                    if u_cand_fn is None:
                        u_cand_fn = (
                            _build_localizer_generalized_hybrid_candidates_fn(
                                u_arms,
                                root_defs,
                                disc_memo,
                                _resolve_static_ref,
                            )
                        )
                if u_cand_fn is not None:

                    def _union_disc_step(
                        x: dict,
                        out: set,
                        done: set[int],
                        _ac: tuple = arms_t,
                        _cfn=u_cand_fn,
                    ) -> None:
                        if type(x) is dict:
                            for arm_idx, _ in _cfn(x):
                                vf, cf = _ac[arm_idx]
                                if vf(x):
                                    cf(x, out, done)
                            return
                        for vf, cf in _ac:
                            if vf(x):
                                cf(x, out, done)

                    steps.append(_union_disc_step)
                else:

                    def _comb_step(
                        x: dict, out: set, done: set[int], _ac: tuple = arms_t
                    ) -> None:
                        for vf, cf in _ac:
                            if vf(x):
                                cf(x, out, done)

                    steps.append(_comb_step)
        if "if" in node:
            if_vf = _compile_sub_for_collector(node["if"])
            if_cf = _build_eval_props_collector(node["if"])
            if if_vf is None or if_cf is None:
                return _fail()
            th_cf = None
            if "then" in node:
                th_cf = _build_eval_props_collector(node["then"])
                if th_cf is None:
                    return _fail()
            el_cf = None
            if "else" in node:
                el_cf = _build_eval_props_collector(node["else"])
                if el_cf is None:
                    return _fail()

            def _if_step(
                x: dict,
                out: set,
                done: set[int],
                _iv=if_vf,
                _ic=if_cf,
                _tc=th_cf,
                _ec=el_cf,
            ) -> None:
                if _iv(x):
                    _ic(x, out, done)
                    if _tc is not None:
                        _tc(x, out, done)
                elif _ec is not None:
                    _ec(x, out, done)

            steps.append(_if_step)
        st = tuple(steps)

        def _run_collect_memo(
            x: dict,
            out: set,
            done: set[int],
            _st: tuple = st,
            _nid: int = nid,
        ) -> None:
            if _nid in done:
                return
            for s in _st:
                s(x, out, done)
            done.add(_nid)

        run_c_fn = _run_collect_memo
        box[0] = run_c_fn
        eval_props_fns[nid] = run_c_fn
        return run_c_fn

    def _build_eval_items_collector(node: object):
        if isinstance(node, bool):
            return lambda _x, _out, _done: None
        if not isinstance(node, dict):
            return None
        if node is not schema and _has_subresource_bailout(node):
            return None
        nid = id(node)
        existing_i = eval_items_fns.get(nid)
        if existing_i is not None:
            return None if existing_i is False else existing_i
        if (
            "items" in node
            and "$ref" not in node
            and "$dynamicRef" not in node
        ):
            fn_all = lambda x, out, _done: out.update(range(len(x)))
            eval_items_fns[nid] = fn_all
            return fn_all
        box: list[object] = [None]
        eval_items_fns[nid] = lambda x, out, done, _b=box: _b[0](x, out, done)

        def _fail_i():
            eval_items_fns[nid] = False
            return None

        steps = []
        for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
            if rk in node:
                tgt = _resolve_static_ref(node[rk], is_dynamic=is_dyn)
                if tgt is None:
                    return _fail_i()
                sub_ic = _build_eval_items_collector(tgt)
                if sub_ic is None:
                    return _fail_i()
                steps.append(sub_ic)
        if "items" in node:
            steps.append(lambda x, out, _done: out.update(range(len(x))))
        if "prefixItems" in node:
            plen_c = len(node["prefixItems"])
            steps.append(
                lambda x, out, _done, _p=plen_c: out.update(
                    range(min(_p, len(x)))
                )
            )
        if "if" in node:
            if_vf = _compile_sub_for_collector(node["if"])
            if_cf = _build_eval_items_collector(node["if"])
            if if_vf is None or if_cf is None:
                return _fail_i()
            th_cf = None
            if "then" in node:
                th_cf = _build_eval_items_collector(node["then"])
                if th_cf is None:
                    return _fail_i()
            el_cf = None
            if "else" in node:
                el_cf = _build_eval_items_collector(node["else"])
                if el_cf is None:
                    return _fail_i()

            def _if_i(
                x: list,
                out: set,
                done: set[int],
                _iv=if_vf,
                _ic=if_cf,
                _tc=th_cf,
                _ec=el_cf,
            ) -> None:
                if _iv(x):
                    _ic(x, out, done)
                    if _tc is not None:
                        _tc(x, out, done)
                elif _ec is not None:
                    _ec(x, out, done)

            steps.append(_if_i)
        for kw in ("contains", "unevaluatedItems"):
            if kw in node and node[kw] is not False:
                cvf = _compile_sub_for_collector(node[kw])
                if cvf is None:
                    return _fail_i()
                steps.append(
                    lambda x, out, _done, _vf=cvf: out.update(
                        i for i, el in enumerate(x) if _vf(el)
                    )
                )
        for comb_kw in ("allOf", "oneOf", "anyOf"):
            if comb_kw in node:
                arms_pairs_i = []
                for arm in node[comb_kw]:
                    avf = _compile_sub_for_collector(arm)
                    acf = _build_eval_items_collector(arm)
                    if avf is None or acf is None:
                        return _fail_i()
                    arms_pairs_i.append((avf, acf))
                arms_ti = tuple(arms_pairs_i)

                def _comb_i(
                    x: list, out: set, done: set[int], _ac: tuple = arms_ti
                ) -> None:
                    for vf, cf in _ac:
                        if vf(x):
                            cf(x, out, done)

                steps.append(_comb_i)
        st_i = tuple(steps)

        def _run_items_memo(
            x: list,
            out: set,
            done: set[int],
            _st: tuple = st_i,
            _nid: int = nid,
        ) -> None:
            if _nid in done:
                return
            for s in _st:
                s(x, out, done)
            done.add(_nid)

        run_i_fn = _run_items_memo
        box[0] = run_i_fn
        eval_items_fns[nid] = run_i_fn
        return run_i_fn

    def _compile_fused_leaf(node: dict) -> tuple[bool, object]:
        vkeys = node.keys() - _ANNOTATION_ONLY_KEYS
        if "$schema" in vkeys:
            vkeys = vkeys - {"$schema"}
        if not (node.keys() <= _SUPPORTED_COMPILE_KEYS):
            vkeys = {k for k in vkeys if not k.startswith("x-")}
        if not vkeys:
            return (True, _always_true)
        if vkeys == {"type"}:
            return (True, _check_type_predicate(node["type"]))
        if vkeys == {"enum"}:
            return (True, _compile_enum_matcher(node["enum"]))
        if vkeys == {"type", "enum"}:
            ev = node["enum"]
            efn = _compile_enum_matcher(ev)
            tv_e = node["type"]
            ev_types = set(map(type, ev))
            if tv_e == "string" and ev_types <= {str}:
                return (True, efn)
            if (
                isinstance(tv_e, list)
                and len(tv_e) == 2
                and frozenset(tv_e) == frozenset(("string", "null"))
                and ev_types <= {str, type(None)}
            ):
                return (True, efn)
            tfn_e = _check_type_predicate(tv_e)
            return (True, lambda x, _t=tfn_e, _e=efn: _t(x) and _e(x))
        if "type" in vkeys:
            tv = node["type"]
            if tv == "string":
                if vkeys == {"type", "minLength"}:
                    ml = int(node["minLength"])
                    if ml <= 0:
                        return (True, lambda x: isinstance(x, str))
                    if ml == 1:
                        return (True, lambda x: isinstance(x, str) and bool(x))
                    return (True, lambda x, _n=ml: isinstance(x, str) and len(x) >= _n)
                if vkeys == {"type", "maxLength"}:
                    hi = int(node["maxLength"])
                    return (True, lambda x, _hi=hi: isinstance(x, str) and len(x) <= _hi)
                if vkeys == {"type", "minLength", "maxLength"}:
                    lo = int(node["minLength"])
                    hi = int(node["maxLength"])
                    return (
                        True,
                        lambda x, _lo=lo, _hi=hi: isinstance(x, str)
                        and _lo <= len(x) <= _hi,
                    )
                if vkeys == {"type", "pattern"}:
                    rx = _compile_cached_regex(node["pattern"])
                    if rx is None:
                        return (True, None)
                    return (
                        True,
                        lambda x, _m=rx.search: isinstance(x, str) and _m(x) is not None,
                    )
            elif tv == "integer" and vkeys == {"type", "minimum"}:
                mn = node["minimum"]

                def _int_min(x: object, _m=mn) -> bool:
                    if type(x) is int:
                        return x >= _m
                    return _is_json_int(x) and not (x < _m)

                return (True, _int_min)
            elif tv == "array" and vkeys == {"type", "items"}:
                isub = node["items"]
                if isub is True:
                    return (True, lambda x: isinstance(x, list))
                if isub is False:
                    return (True, lambda x: isinstance(x, list) and not x)
                pure_t = _pure_simple_type_of_subschema(isub)
                if pure_t in ("number", "integer", "string", "boolean"):
                    if partial_mode and isinstance(isub, dict):
                        _compile_node(isub, is_root=False)
                    if pure_t == "number":
                        return (True, _check_num_array)
                    if pure_t == "integer":
                        return (True, _check_int_array)
                    if pure_t == "string":
                        return (True, _check_str_array)
                    return (True, _check_bool_array)
                ifn = _compile_node(isub, is_root=False)
                if ifn is None:
                    return (True, None)
                if ifn is _always_true:
                    return (True, lambda x: isinstance(x, list))
                if partial_mode and isinstance(isub, dict):
                    assert loc_tls is not None
                    isub_id = id(isub)

                    def _typed_arr_loc(
                        x: object,
                        _fn=ifn,
                        _iid: int = isub_id,
                        _tls: _LocalizerCacheTLS = loc_tls,
                    ) -> bool:
                        if not isinstance(x, list):
                            return False
                        for idx, el in enumerate(x):
                            if not _fn(el):
                                if type(x) is list and len(x) >= 32:
                                    fi = _tls.current_fail_idx
                                    if fi is not None:
                                        if len(fi) >= 1024:
                                            fi.clear()
                                        fi[(_iid, id(x))] = (x, idx)
                                return False
                        return True

                    return (True, _typed_arr_loc)

                def _typed_arr(x: object, _fn=ifn) -> bool:
                    if not isinstance(x, list):
                        return False
                    for el in x:
                        if not _fn(el):
                            return False
                    return True

                return (True, _typed_arr)
            elif isinstance(tv, list) and len(tv) == 2 and "null" in tv:
                tset = frozenset(tv)
                if tset == frozenset(("integer", "null")) and vkeys == {"type", "minimum"}:
                    mn = node["minimum"]

                    def _null_int_min(x: object, _m=mn) -> bool:
                        if x is None:
                            return True
                        if type(x) is int:
                            return x >= _m
                        return _is_json_int(x) and not (x < _m)

                    return (True, _null_int_min)
                if tset == frozenset(("number", "null")) and vkeys == {"type", "minimum"}:
                    mn = node["minimum"]

                    def _null_num_min(x: object, _m=mn) -> bool:
                        if x is None:
                            return True
                        tx = type(x)
                        if tx is int or tx is float:
                            return not (x < _m)
                        return _is_json_num(x) and not (x < _m)

                    return (True, _null_num_min)
                if tset == frozenset(("string", "null")) and vkeys == {"type", "maxLength"}:
                    hi = int(node["maxLength"])
                    return (
                        True,
                        lambda x, _hi=hi: x is None
                        or (isinstance(x, str) and len(x) <= _hi),
                    )
        return (False, None)

    def _compile_node(node: object, *, is_root: bool):
        if isinstance(node, bool):
            return _always_true if node else _always_false
        if not isinstance(node, dict):
            return None
        if not partial_mode:
            if not is_root:
                nid = id(node)
                cached_in = inline_node_memo.get(nid, _UNCOMPILED)
                if cached_in is not _UNCOMPILED:
                    return cached_in
                res_in = _compile_dict_inner(node, is_root=False)
                inline_node_memo[nid] = res_in
                return res_in
            return _compile_dict_inner(node, is_root=True)
        assert loc_node_fns is not None
        if not is_root and _has_subresource_bailout(node):
            return None
        nid = id(node)
        cached_loc = loc_node_fns.get(nid)
        if cached_loc is not None:
            return cached_loc
        if nid in failed_partial_ids:
            return None
        if not all_meta_valid and (
            valid_node_ids is None or nid not in valid_node_ids
        ):
            failed_partial_ids.add(nid)
            _walk_partial_children(node)
            return None
        built_fn = _compile_dict_inner(node, is_root=is_root)
        if built_fn is None:
            failed_partial_ids.add(nid)
            _walk_partial_children(node)
            return None
        return _record_partial_fn(node, built_fn)

    def _compile_dict_inner(node: dict, *, is_root: bool):
        if not is_root and _has_subresource_bailout(node):
            return None
        if not (node.keys() <= _SUPPORTED_COMPILE_KEYS) and any(
            not k.startswith("x-") for k in (node.keys() - _SUPPORTED_COMPILE_KEYS)
        ):
            return None
        if not is_root:
            matched_leaf, leaf_fn = _compile_fused_leaf(node)
            if matched_leaf:
                return leaf_fn

        checks = []
        closed_obj = False
        if (
            node.get("type") == "object"
            and node.get("additionalProperties") is False
            and "patternProperties" not in node
        ):
            pm = node.get("properties", {})
            req_s = frozenset(node.get("required", ()))
            all_s = frozenset(pm.keys())
            if req_s <= all_s:
                if len(pm) >= 32:
                    saw_wide_props[0] = True
                    prop_fn_cache_c: dict[str, object] = {}
                    if not skip_wide_subtree_check:
                        for pk, pv in pm.items():
                            if pv is True:
                                prop_fn_cache_c[pk] = _always_true
                            elif pv is False:
                                prop_fn_cache_c[pk] = _always_false
                            elif not _can_compile_subtree(pv):
                                return None
                    closed_obj = True
                    chalf_lazy = len(pm) >> 1

                    def _get_closed_prop_fn(
                        k: str,
                        _pm: dict = pm,
                        _cache: dict = prop_fn_cache_c,
                    ):
                        fn = _cache.get(k)
                        if fn is None:
                            fn = _compile_node(_pm[k], is_root=False)
                            assert fn is not None
                            _cache[k] = fn
                        return fn

                    def _closed_lazy_wide(
                        x: object,
                        _pm: dict = pm,
                        _rq: frozenset = req_s,
                        _al: frozenset = all_s,
                        _half: int = chalf_lazy,
                        _cache: dict = prop_fn_cache_c,
                        _gpf=_get_closed_prop_fn,
                        _at=_always_true,
                    ) -> bool:
                        if type(x) is dict:
                            if not (_rq <= x.keys() <= _al):
                                return False
                            if len(x) < _half:
                                for k, v in x.items():
                                    fn = _cache.get(k)
                                    if fn is None:
                                        fn = _gpf(k)
                                    if fn is not _at and not fn(v):
                                        return False
                                return True
                            for k in _pm:
                                if k in x:
                                    fn = _cache.get(k)
                                    if fn is None:
                                        fn = _gpf(k)
                                    if fn is not _at and not fn(x[k]):
                                        return False
                            return True
                        if not isinstance(x, dict):
                            return False
                        if not all(k in x for k in _rq) or not all(
                            k in _al for k in x
                        ):
                            return False
                        for k in _pm:
                            if k in x:
                                fn = _gpf(k)
                                if fn is not _at and not fn(x[k]):
                                    return False
                        return True

                    checks.append(_closed_lazy_wide)
                else:
                    cps = []
                    checked_names: set[str] = set()
                    for pk, pv in pm.items():
                        pf = _compile_node(pv, is_root=False)
                        if pf is None:
                            return None
                        if pf is not _always_true:
                            cps.append((pk, pf))
                            checked_names.add(pk)
                    closed_obj = True
                    if req_s == all_s:
                        pt = tuple(cps)
                        uk = tuple(pk for pk in pm if pk not in checked_names)
                        n_keys = len(all_s)

                        def _closed_req_obj(
                            x: object,
                            _n: int = n_keys,
                            _ks: frozenset = all_s,
                            _ps: tuple = pt,
                            _uk: tuple = uk,
                        ) -> bool:
                            if type(x) is dict:
                                if len(x) != _n:
                                    return False
                                try:
                                    for k in _uk:
                                        x[k]
                                    for k, fn in _ps:
                                        if not fn(x[k]):
                                            return False
                                except KeyError:
                                    return False
                                return True
                            if (
                                not isinstance(x, dict)
                                or len(x) != _n
                                or not all(k in x for k in _ks)
                            ):
                                return False
                            for k, fn in _ps:
                                if not fn(x[k]):
                                    return False
                            return True

                        checks.append(_closed_req_obj)
                    else:
                        rp = tuple((pk, fn) for pk, fn in cps if pk in req_s)
                        op = tuple((pk, fn) for pk, fn in cps if pk not in req_s)
                        if len(cps) >= 8:
                            cpd = dict(cps)
                            chalf = len(cps) >> 1

                            def _closed_opt_wide(
                                x: object,
                                _rq: frozenset = req_s,
                                _al: frozenset = all_s,
                                _rp: tuple = rp,
                                _op: tuple = op,
                                _pd: dict = cpd,
                                _half: int = chalf,
                            ) -> bool:
                                if type(x) is dict:
                                    if not (_rq <= x.keys() <= _al):
                                        return False
                                    if len(x) < _half:
                                        for k, v in x.items():
                                            fn = _pd.get(k)
                                            if fn is not None and not fn(v):
                                                return False
                                        return True
                                else:
                                    if not isinstance(x, dict):
                                        return False
                                    if not all(k in x for k in _rq) or not all(
                                        k in _al for k in x
                                    ):
                                        return False
                                    if len(x) < _half:
                                        for k in x:
                                            fn = _pd.get(k)
                                            if fn is not None and not fn(x[k]):
                                                return False
                                        return True
                                for k, fn in _rp:
                                    if not fn(x[k]):
                                        return False
                                for k, fn in _op:
                                    if k in x and not fn(x[k]):
                                        return False
                                return True

                            checks.append(_closed_opt_wide)
                        else:

                            def _closed_opt_obj(
                                x: object,
                                _rq: frozenset = req_s,
                                _al: frozenset = all_s,
                                _rp: tuple = rp,
                                _op: tuple = op,
                            ) -> bool:
                                if type(x) is dict:
                                    if not (_rq <= x.keys() <= _al):
                                        return False
                                else:
                                    if not isinstance(x, dict):
                                        return False
                                    if not all(k in x for k in _rq) or not all(
                                        k in _al for k in x
                                    ):
                                        return False
                                for k, fn in _rp:
                                    if not fn(x[k]):
                                        return False
                                for k, fn in _op:
                                    if k in x and not fn(x[k]):
                                        return False
                                return True

                            checks.append(_closed_opt_obj)

        if "$ref" in node:
            rf = _compile_ref(node["$ref"], is_dynamic=False)
            if rf is None:
                return None
            if rf is not _always_true:
                checks.append(rf)
        if "$dynamicRef" in node:
            drf = _compile_ref(node["$dynamicRef"], is_dynamic=True)
            if drf is None:
                return None
            if drf is not _always_true:
                checks.append(drf)
        if not closed_obj and "type" in node:
            checks.append(_check_type_predicate(node["type"]))
        if "const" in node:
            cv = node["const"]
            if cv is None:
                checks.append(lambda x: x is None)
            elif isinstance(cv, bool):
                checks.append(lambda x, _c=cv: isinstance(x, bool) and x == _c)
            elif isinstance(cv, str):
                checks.append(lambda x, _c=cv: isinstance(x, str) and x == _c)
            elif type(cv) is int or (type(cv) is float and not math.isnan(cv)):
                checks.append(lambda x, _c=cv: _is_json_num(x) and x == _c)
            else:
                checks.append(lambda x, _c=cv: _json_equal(x, _c))
        if "enum" in node:
            checks.append(_compile_enum_matcher(node["enum"]))

        if "minimum" in node:
            checks.append(lambda x, _m=node["minimum"]: (not _is_json_num(x)) or not (x < _m))
        if "maximum" in node:
            checks.append(lambda x, _m=node["maximum"]: (not _is_json_num(x)) or not (x > _m))
        if "exclusiveMinimum" in node:
            checks.append(
                lambda x, _m=node["exclusiveMinimum"]: (not _is_json_num(x)) or not (x <= _m)
            )
        if "exclusiveMaximum" in node:
            checks.append(
                lambda x, _m=node["exclusiveMaximum"]: (not _is_json_num(x)) or not (x >= _m)
            )
        if "multipleOf" in node:
            div = node["multipleOf"]
            if isinstance(div, float):

                def _mult_f(x: object, _d: float = div) -> bool:
                    if not _is_json_num(x):
                        return True
                    q = x / _d
                    return int(q) == q

                checks.append(_mult_f)
            else:
                checks.append(lambda x, _d=div: (not _is_json_num(x)) or (x % _d) == 0)

        if "minLength" in node and int(node["minLength"]) > 0:
            checks.append(
                lambda x, _n=int(node["minLength"]): (not isinstance(x, str)) or len(x) >= _n
            )
        if "maxLength" in node:
            checks.append(
                lambda x, _n=int(node["maxLength"]): (not isinstance(x, str)) or len(x) <= _n
            )
        if "pattern" in node:
            rx = _compile_cached_regex(node["pattern"])
            if rx is None:
                return None
            checks.append(
                lambda x, _m=rx.search: (not isinstance(x, str)) or _m(x) is not None
            )

        if "minItems" in node and int(node["minItems"]) > 0:
            checks.append(
                lambda x, _n=int(node["minItems"]): (not isinstance(x, list)) or len(x) >= _n
            )
        if "maxItems" in node:
            checks.append(
                lambda x, _n=int(node["maxItems"]): (not isinstance(x, list)) or len(x) <= _n
            )
        if node.get("uniqueItems") is True:
            checks.append(lambda x: (not isinstance(x, list)) or _json_uniq(x))

        plen = 0
        if "prefixItems" in node:
            pfs = [_compile_node(ps, is_root=False) for ps in node["prefixItems"]]
            if any(f is None for f in pfs):
                return None
            plen = len(pfs)
            pft = tuple(pfs)

            def _pref_items(x: object, _pf=pft) -> bool:
                if not isinstance(x, list):
                    return True
                lim = len(_pf) if len(_pf) < len(x) else len(x)
                for idx in range(lim):
                    if not _pf[idx](x[idx]):
                        return False
                return True

            checks.append(_pref_items)
        if "items" in node:
            isub = node["items"]
            if isub is False:
                checks.append(lambda x, _p=plen: (not isinstance(x, list)) or len(x) <= _p)
            elif isub is not True:
                pure_it = _pure_simple_type_of_subschema(isub) if plen == 0 else None
                if pure_it in ("number", "integer", "string", "boolean"):
                    if partial_mode and isinstance(isub, dict):
                        _compile_node(isub, is_root=False)
                    if pure_it == "number":
                        checks.append(_check_num_items_only)
                    elif pure_it == "integer":
                        checks.append(_check_int_items_only)
                    elif pure_it == "string":
                        checks.append(_check_str_items_only)
                    else:
                        checks.append(_check_bool_items_only)
                else:
                    ifn = _compile_node(isub, is_root=False)
                    if ifn is None:
                        return None
                    if ifn is not _always_true:
                        if plen == 0:
                            if partial_mode and isinstance(isub, dict):
                                assert loc_tls is not None
                                isub_id = id(isub)

                                def _items_all_loc(
                                    x: object,
                                    _fn=ifn,
                                    _iid: int = isub_id,
                                    _tls: _LocalizerCacheTLS = loc_tls,
                                ) -> bool:
                                    if not isinstance(x, list):
                                        return True
                                    for idx, el in enumerate(x):
                                        if not _fn(el):
                                            if type(x) is list and len(x) >= 32:
                                                fi = _tls.current_fail_idx
                                                if fi is not None:
                                                    if len(fi) >= 1024:
                                                        fi.clear()
                                                    fi[(_iid, id(x))] = (x, idx)
                                            return False
                                    return True

                                checks.append(_items_all_loc)
                            else:

                                def _items_all(x: object, _fn=ifn) -> bool:
                                    if not isinstance(x, list):
                                        return True
                                    for el in x:
                                        if not _fn(el):
                                            return False
                                    return True

                                checks.append(_items_all)
                        else:

                            def _items_tail(x: object, _fn=ifn, _p: int = plen) -> bool:
                                if not isinstance(x, list):
                                    return True
                                for idx in range(_p, len(x)):
                                    if not _fn(x[idx]):
                                        return False
                                return True

                            checks.append(_items_tail)
        if "contains" in node:
            cfn = _compile_node(node["contains"], is_root=False)
            if cfn is None:
                return None
            min_c = int(node.get("minContains", 1))
            max_c = int(node["maxContains"]) if "maxContains" in node else None
            if min_c == 0 and max_c is None:
                pass
            elif max_c is not None and max_c < min_c:
                checks.append(lambda x: not isinstance(x, list))
            elif max_c is None:
                if min_c == 1:

                    def _contains_one(x: object, _fn=cfn) -> bool:
                        if not isinstance(x, list):
                            return True
                        if not x:
                            return False
                        for el in x:
                            if _fn(el):
                                return True
                        return False

                    checks.append(_contains_one)
                else:

                    def _contains_min(
                        x: object, _fn=cfn, _min: int = min_c
                    ) -> bool:
                        if not isinstance(x, list):
                            return True
                        n = len(x)
                        if n < _min:
                            return False
                        cnt = 0
                        rem_needed = _min
                        for idx, el in enumerate(x):
                            if _fn(el):
                                cnt += 1
                                if cnt >= _min:
                                    return True
                                rem_needed = _min - cnt
                            if n - 1 - idx < rem_needed:
                                return False
                        return False

                    checks.append(_contains_min)
            else:

                def _contains_min_max(
                    x: object, _fn=cfn, _min: int = min_c, _max: int = max_c
                ) -> bool:
                    if not isinstance(x, list):
                        return True
                    n = len(x)
                    if n < _min:
                        return False
                    cnt = 0
                    rem_needed = _min
                    for idx, el in enumerate(x):
                        if _fn(el):
                            cnt += 1
                            if cnt > _max:
                                return False
                            rem_needed = (_min - cnt) if cnt < _min else 0
                        if rem_needed and (n - 1 - idx < rem_needed):
                            return False
                    return cnt >= _min

                checks.append(_contains_min_max)

        if "minProperties" in node and int(node["minProperties"]) > 0:
            checks.append(
                lambda x, _n=int(node["minProperties"]): (not isinstance(x, dict)) or len(x) >= _n
            )
        if "maxProperties" in node:
            checks.append(
                lambda x, _n=int(node["maxProperties"]): (not isinstance(x, dict)) or len(x) <= _n
            )
        if not closed_obj and "required" in node and node["required"]:
            req_t = tuple(node["required"])
            n_req = len(req_t)
            if n_req == 1:
                rk0 = req_t[0]
                checks.append(
                    lambda x, _k0=rk0: (not isinstance(x, dict)) or (_k0 in x)
                )
            elif n_req == 2:
                rk0, rk1 = req_t
                checks.append(
                    lambda x, _k0=rk0, _k1=rk1: (not isinstance(x, dict))
                    or (_k0 in x and _k1 in x)
                )
            elif n_req == 3:
                rk0, rk1, rk2 = req_t
                checks.append(
                    lambda x, _k0=rk0, _k1=rk1, _k2=rk2: (not isinstance(x, dict))
                    or (_k0 in x and _k1 in x and _k2 in x)
                )
            else:
                req_fs = frozenset(req_t)

                def _req_chk(
                    x: object, _rfs: frozenset = req_fs, _rt: tuple = req_t
                ) -> bool:
                    if type(x) is dict:
                        return _rfs <= x.keys()
                    if not isinstance(x, dict):
                        return True
                    return all(k in x for k in _rt)

                checks.append(_req_chk)
        if "dependentRequired" in node:
            dr = tuple((dk, tuple(dv)) for dk, dv in node["dependentRequired"].items() if dv)
            if dr:
                if len(dr) >= 8:
                    dr_map = dict(dr)
                    dr_half = len(dr_map) >> 1

                    def _dep_req_wide(
                        x: object,
                        _dr: tuple = dr,
                        _dm: dict = dr_map,
                        _half: int = dr_half,
                    ) -> bool:
                        if type(x) is dict:
                            if len(x) < _half:
                                for k in x:
                                    deps = _dm.get(k)
                                    if deps is not None:
                                        for rk in deps:
                                            if rk not in x:
                                                return False
                                return True
                            for dk, deps in _dr:
                                if dk in x:
                                    for rk in deps:
                                        if rk not in x:
                                            return False
                            return True
                        if not isinstance(x, dict):
                            return True
                        for dk, deps in _dr:
                            if dk in x:
                                for rk in deps:
                                    if rk not in x:
                                        return False
                        return True

                    checks.append(_dep_req_wide)
                else:

                    def _dep_req(x: object, _dr=dr) -> bool:
                        if not isinstance(x, dict):
                            return True
                        for dk, deps in _dr:
                            if dk in x:
                                for rk in deps:
                                    if rk not in x:
                                        return False
                        return True

                    checks.append(_dep_req)
        if "dependentSchemas" in node:
            ds = []
            for dk, dv in node["dependentSchemas"].items():
                dfn = _compile_node(dv, is_root=False)
                if dfn is None:
                    return None
                if dfn is not _always_true:
                    ds.append((dk, dfn))
            if ds:
                dst = tuple(ds)
                if len(dst) >= 8:
                    ds_map = dict(dst)
                    ds_half = len(ds_map) >> 1

                    def _dep_sch_wide(
                        x: object,
                        _ds: tuple = dst,
                        _dm: dict = ds_map,
                        _half: int = ds_half,
                    ) -> bool:
                        if type(x) is dict:
                            if len(x) < _half:
                                for k in x:
                                    fn = _dm.get(k)
                                    if fn is not None and not fn(x):
                                        return False
                                return True
                            for dk, fn in _ds:
                                if dk in x and not fn(x):
                                    return False
                            return True
                        if not isinstance(x, dict):
                            return True
                        for dk, fn in _ds:
                            if dk in x and not fn(x):
                                return False
                        return True

                    checks.append(_dep_sch_wide)
                else:

                    def _dep_sch(x: object, _ds=dst) -> bool:
                        if not isinstance(x, dict):
                            return True
                        for dk, fn in _ds:
                            if dk in x and not fn(x):
                                return False
                        return True

                    checks.append(_dep_sch)
        pnf = _always_true
        pn_chk_fn = None
        if "propertyNames" in node:
            pnf = _compile_node(node["propertyNames"], is_root=False)
            if pnf is None:
                return None
            if pnf is not _always_true:
                pn_chk_fn = _build_c_set_prop_names_validator(pnf)
                if closed_obj or not isinstance(node.get("patternProperties"), dict) or not node.get("patternProperties"):
                    checks.append(pn_chk_fn)

        if not closed_obj:
            pm = node.get("properties")
            patm = node.get("patternProperties")
            has_patm = isinstance(patm, dict) and bool(patm)
            props_compiled_map: dict[str, tuple[object, frozenset[type]]] = {}
            open_props_fn = None
            if isinstance(pm, dict) and pm:
                if not has_patm and len(pm) >= 32:
                    saw_wide_props[0] = True
                    prop_fn_cache_o: dict[str, object] = {}
                    has_nontrivial_o = False
                    if skip_wide_subtree_check:
                        has_nontrivial_o = any(
                            pv is not True for pv in pm.values()
                        )
                    else:
                        for pk, pv in pm.items():
                            if pv is True:
                                prop_fn_cache_o[pk] = _always_true
                            elif pv is False:
                                prop_fn_cache_o[pk] = _always_false
                                has_nontrivial_o = True
                            else:
                                if not _can_compile_subtree(pv):
                                    return None
                                has_nontrivial_o = True
                    if has_nontrivial_o:
                        pm_keys_o = frozenset(pm.keys())
                        ohalf_lazy = len(pm) >> 1

                        def _get_open_prop_fn(
                            k: str,
                            _pm: dict = pm,
                            _cache: dict = prop_fn_cache_o,
                        ):
                            fn = _cache.get(k)
                            if fn is None:
                                fn = _compile_node(_pm[k], is_root=False)
                                assert fn is not None
                                _cache[k] = fn
                            return fn

                        def _open_props_lazy_wide(
                            x: object,
                            _pm: dict = pm,
                            _pks: frozenset = pm_keys_o,
                            _half: int = ohalf_lazy,
                            _cache: dict = prop_fn_cache_o,
                            _gpf=_get_open_prop_fn,
                            _at=_always_true,
                        ) -> bool:
                            if type(x) is dict:
                                if len(x) < _half:
                                    for k, v in x.items():
                                        if k in _pks:
                                            fn = _cache.get(k)
                                            if fn is None:
                                                fn = _gpf(k)
                                            if fn is not _at and not fn(v):
                                                return False
                                    return True
                                for k in _pm:
                                    if k in x:
                                        fn = _cache.get(k)
                                        if fn is None:
                                            fn = _gpf(k)
                                        if fn is not _at and not fn(x[k]):
                                            return False
                                return True
                            if not isinstance(x, dict):
                                return True
                            if len(x) < _half:
                                for k in x:
                                    if k in _pks:
                                        fn = _gpf(k)
                                        if fn is not _at and not fn(x[k]):
                                            return False
                                return True
                            for k in _pm:
                                if k in x:
                                    fn = _gpf(k)
                                    if fn is not _at and not fn(x[k]):
                                        return False
                            return True

                        open_props_fn = _open_props_lazy_wide
                        checks.append(open_props_fn)
                else:
                    pl = []
                    for pk, pv in pm.items():
                        pf = _compile_node(pv, is_root=False)
                        if pf is None:
                            return None
                        if has_patm:
                            props_compiled_map[pk] = (
                                pf,
                                _unconditional_exact_types(pv),
                            )
                        if pf is not _always_true:
                            pl.append((pk, pf))
                    if pl:
                        plt = tuple(pl)
                        if len(plt) >= 8:
                            opd = dict(plt)
                            ohalf = len(plt) >> 1

                            def _open_props_wide(
                                x: object,
                                _pt: tuple = plt,
                                _pd: dict = opd,
                                _half: int = ohalf,
                            ) -> bool:
                                if type(x) is dict:
                                    if len(x) < _half:
                                        for k, v in x.items():
                                            fn = _pd.get(k)
                                            if fn is not None and not fn(v):
                                                return False
                                        return True
                                else:
                                    if not isinstance(x, dict):
                                        return True
                                    if len(x) < _half:
                                        for k in x:
                                            fn = _pd.get(k)
                                            if fn is not None and not fn(x[k]):
                                                return False
                                        return True
                                for k, fn in _pt:
                                    if k in x and not fn(x[k]):
                                        return False
                                return True

                            open_props_fn = _open_props_wide
                        else:

                            def _open_props(x: object, _pt=plt) -> bool:
                                if not isinstance(x, dict):
                                    return True
                                for k, fn in _pt:
                                    if k in x and not fn(x[k]):
                                        return False
                                return True

                            open_props_fn = _open_props
                        if not has_patm:
                            checks.append(open_props_fn)

            compiled_pat_all: list[tuple[int, str, re.Pattern[str], object, frozenset[type]]] = []
            pat_check_fn = None
            if has_patm:
                assert isinstance(patm, dict)
                use_direct_rx = len(patm) > 64
                patl = []
                pat_idx_entries_valid: list[tuple[int, str, object, object]] = []
                for pidx, (pk, pv) in enumerate(patm.items()):
                    rx = (
                        _compile_regex_direct(pk)
                        if use_direct_rx
                        else _compile_cached_regex(pk)
                    )
                    pf = _compile_node(pv, is_root=False)
                    if rx is None or pf is None:
                        return None
                    compiled_pat_all.append(
                        (pidx, pk, rx, pf, _unconditional_exact_types(pv))
                    )
                    if pf is not _always_true:
                        patl.append((rx, pf))
                        pat_idx_entries_valid.append((pidx, pk, rx.search, pf))
                if patl:
                    if len(pat_idx_entries_valid) >= 8:
                        pat_check_fn = _build_fast_pattern_props_validator(
                            pat_idx_entries_valid
                        )
                    else:
                        ppt = tuple(patl)

                        def _pat_props(x: object, _pp=ppt) -> bool:
                            if not isinstance(x, dict):
                                return True
                            for rx, fn in _pp:
                                for k, v in x.items():
                                    if rx.search(k) and not fn(v):
                                        return False
                            return True

                        pat_check_fn = _pat_props

            has_ap_kw = "additionalProperties" in node
            ap = node.get("additionalProperties", True)
            ap_check_fn = None
            apf = _always_true
            comb_match_fn = None
            if has_ap_kw:
                kk = frozenset(pm.keys()) if isinstance(pm, dict) else frozenset()
                if has_patm:
                    assert isinstance(patm, dict)
                    joined_pat = "|".join(patm)
                    if joined_pat:
                        comb_rx = (
                            _compile_regex_direct(joined_pat)
                            if len(patm) > 16
                            else _compile_cached_regex(joined_pat)
                        )
                        if comb_rx is None:
                            return None
                        if (
                            len(compiled_pat_all) >= 8
                            and (
                                "(?" not in joined_pat
                                or not any(
                                    _has_unsafe_qmark_group(pk) for pk in patm
                                )
                            )
                            and not _PAT_BACKREF_RE.search(joined_pat)
                        ):
                            ap_tables = _build_indexed_pattern_tables(
                                [
                                    (pidx, pk, rx.search, None)
                                    for pidx, pk, rx, _, _ in compiled_pat_all
                                ]
                            )
                            comb_match_fn = _build_pattern_key_matcher_from_tables(
                                ap_tables
                            )
                        else:
                            comb_match_fn = comb_rx.search
                if ap is False:
                    if comb_match_fn is None:

                        def _ap_false(x: object, _kk: frozenset = kk) -> bool:
                            if type(x) is dict:
                                return x.keys() <= _kk
                            if not isinstance(x, dict):
                                return True
                            return all(k in _kk for k in x)

                        ap_check_fn = _ap_false
                    else:

                        def _ap_false_pat(
                            x: object, _kk=kk, _cm=comb_match_fn
                        ) -> bool:
                            if not isinstance(x, dict):
                                return True
                            for k in x:
                                if k not in _kk and not _cm(k):
                                    return False
                            return True

                        ap_check_fn = _ap_false_pat
                elif isinstance(ap, dict):
                    apf = _compile_node(ap, is_root=False)
                    if apf is None:
                        return None
                    if apf is not _always_true:
                        if comb_match_fn is None:

                            def _ap_schema(x: object, _kk=kk, _fn=apf) -> bool:
                                if type(x) is dict:
                                    for k, v in x.items():
                                        if k not in _kk and not _fn(v):
                                            return False
                                    return True
                                if not isinstance(x, dict):
                                    return True
                                for k in x:
                                    if k not in _kk and not _fn(x[k]):
                                        return False
                                return True

                            ap_check_fn = _ap_schema
                        else:

                            def _ap_schema_pat(
                                x: object, _kk=kk, _cm=comb_match_fn, _fn=apf
                            ) -> bool:
                                if type(x) is dict:
                                    for k, v in x.items():
                                        if (
                                            k not in _kk
                                            and not _cm(k)
                                            and not _fn(v)
                                        ):
                                            return False
                                    return True
                                if not isinstance(x, dict):
                                    return True
                                for k in x:
                                    if (
                                        k not in _kk
                                        and not _cm(k)
                                        and not _fn(x[k])
                                    ):
                                        return False
                                return True

                            ap_check_fn = _ap_schema_pat

            if has_patm:
                sub_checks = [
                    fn
                    for fn in (pn_chk_fn, open_props_fn, pat_check_fn, ap_check_fn)
                    if fn is not None
                ]
                if sub_checks:
                    checks.append(
                        _build_c_fused_prop_pat_ap_validator(
                            pnf,
                            props_compiled_map,
                            [
                                (pidx, pk, rx.search, pf, pu)
                                for pidx, pk, rx, pf, pu in compiled_pat_all
                            ],
                            has_ap=(has_ap_kw and ap is not True),
                            ap_forbid=(ap is False),
                            ap_fn=apf,
                            ap_uncond=_unconditional_exact_types(ap),
                            comb_match_fn=comb_match_fn,
                            dict_subclass_fallback=_combine_check_list(sub_checks),
                        )
                    )
            elif ap_check_fn is not None:
                checks.append(ap_check_fn)

        if "allOf" in node:
            asubs = node["allOf"]
            disc_groups: dict[str, list[tuple[tuple[str, ...], object, dict]]] = {}
            req_if_entries: list[tuple[tuple[str, ...], bool, object, dict]] = []
            pure_mixin_targets: list[dict] = []
            other_afns = []
            for s in asubs:
                arm = _extract_allof_if_then_disc_arm(s)
                if arm is not None:
                    dk, vals, then_sub = arm
                    tfn = _compile_node(then_sub, is_root=False)
                    if tfn is None:
                        return None
                    if partial_mode and _compile_node(s, is_root=False) is None:
                        return None
                    if tfn is not _always_true:
                        disc_groups.setdefault(dk, []).append((vals, tfn, s))
                    continue
                req_arm = _extract_allof_if_then_req_arm(s)
                if req_arm is not None:
                    req_keys, has_type_obj, then_sub_r = req_arm
                    tfn_r = _compile_node(then_sub_r, is_root=False)
                    if tfn_r is None:
                        return None
                    if partial_mode and _compile_node(s, is_root=False) is None:
                        return None
                    if tfn_r is not _always_true:
                        req_if_entries.append((req_keys, has_type_obj, tfn_r, s))
                    continue
                if not partial_mode and isinstance(s, dict):
                    cand_m: object = s
                    if "$ref" in s and s.keys() <= _PURE_REF_ALLOWED_KEYS:
                        cand_m = _resolve_static_ref(s["$ref"], is_dynamic=False)
                    if (
                        isinstance(cand_m, dict)
                        and cand_m is not schema
                        and (
                            cand_m.keys()
                            - _ANNOTATION_ONLY_KEYS
                            - {"type", "required", "properties"}
                        )
                        <= {k for k in cand_m if k.startswith("x-")}
                        and ("type" not in cand_m or cand_m["type"] == "object")
                    ):
                        pure_mixin_targets.append(cand_m)
                        continue
                fn = _compile_node(s, is_root=False)
                if fn is None:
                    return None
                if fn is not _always_true:
                    other_afns.append(fn)

            if len(pure_mixin_targets) >= 2:
                mix_req: set[str] = set()
                mix_any_obj = False
                mix_props: dict[str, list] = {}
                for mt in pure_mixin_targets:
                    if mt.get("type") == "object":
                        mix_any_obj = True
                    if "required" in mt and mt["required"]:
                        mix_req.update(mt["required"])
                    mpm = mt.get("properties")
                    if isinstance(mpm, dict):
                        for mpk, mpv in mpm.items():
                            mpf = _compile_node(mpv, is_root=False)
                            if mpf is None:
                                return None
                            if mpf is not _always_true:
                                mix_props.setdefault(mpk, []).append(mpf)
                m_rfs = frozenset(mix_req)
                m_rt = tuple(mix_req)
                m_pt = tuple(
                    (mpk, _combine_check_list(mfl))
                    for mpk, mfl in mix_props.items()
                )

                def _flat_allof_mixins(
                    x: object,
                    _ro: bool = mix_any_obj,
                    _rfs: frozenset = m_rfs,
                    _rt: tuple = m_rt,
                    _pt: tuple = m_pt,
                ) -> bool:
                    if type(x) is dict:
                        if _rfs and not (_rfs <= x.keys()):
                            return False
                        for k, fn in _pt:
                            if k in x and not fn(x[k]):
                                return False
                        return True
                    if not isinstance(x, dict):
                        return not _ro
                    if _rt and not all(k in x for k in _rt):
                        return False
                    for k, fn in _pt:
                        if k in x and not fn(x[k]):
                            return False
                    return True

                other_afns.append(_flat_allof_mixins)
            elif len(pure_mixin_targets) == 1:
                only_mfn = _compile_node(pure_mixin_targets[0], is_root=False)
                if only_mfn is None:
                    return None
                if only_mfn is not _always_true:
                    other_afns.append(only_mfn)

            final_afns = []
            for dk, entries in disc_groups.items():
                if len(entries) >= 2:
                    by_val: dict[str, list] = {}
                    orig_list = []
                    for vals, tfn, s_raw in entries:
                        for v in vals:
                            by_val.setdefault(v, []).append(tfn)
                        ofn_d = _compile_node(s_raw, is_root=False)
                        if ofn_d is None:
                            return None
                        orig_list.append(ofn_d)
                    val_table = {
                        v: _combine_check_list(flist) for v, flist in by_val.items()
                    }
                    orig_tuple = tuple(orig_list)

                    def _allof_disc(
                        x: object,
                        _k: str = dk,
                        _t: dict = val_table,
                        _orig: tuple = orig_tuple,
                    ) -> bool:
                        if not isinstance(x, dict) or _k not in x:
                            for fn in _orig:
                                if not fn(x):
                                    return False
                            return True
                        dv = x[_k]
                        if not isinstance(dv, str):
                            return True
                        tfn_hit = _t.get(dv)
                        return True if tfn_hit is None else tfn_hit(x)

                    final_afns.append(_allof_disc)
                else:
                    ofn_single = _compile_node(entries[0][2], is_root=False)
                    if ofn_single is None:
                        return None
                    if ofn_single is not _always_true:
                        final_afns.append(ofn_single)
            if len(req_if_entries) >= 8:
                rk_freq: dict[str, int] = {}
                for rks, _, _, _ in req_if_entries:
                    for rk in set(rks):
                        rk_freq[rk] = rk_freq.get(rk, 0) + 1
                by_sig: dict[str, list[tuple[tuple[str, ...], object, dict]]] = {}
                for rks, _, tfn_r, s_raw_r in req_if_entries:
                    sig_rk = min(rks, key=lambda rk: (rk_freq[rk], rk))
                    by_sig.setdefault(sig_rk, []).append((rks, tfn_r, s_raw_r))
                if len(by_sig) >= 2:
                    req_tbl_allof: dict[str, object] = {}
                    for sig_rk, g_list in by_sig.items():
                        compiled_g = []
                        for rks, tfn_r, s_raw_r in g_list:
                            if len(set(rks)) == 1:
                                compiled_g.append(tfn_r)
                            else:
                                ofn_r = _compile_node(s_raw_r, is_root=False)
                                if ofn_r is None:
                                    return None
                                compiled_g.append(ofn_r)
                        req_tbl_allof[sig_rk] = _combine_check_list(compiled_g)
                    req_items_allof = tuple(req_tbl_allof.items())
                    req_half_allof = len(req_tbl_allof) >> 1
                    nd_tfns = tuple(
                        tfn_r
                        for _, has_to, tfn_r, _ in req_if_entries
                        if not has_to
                    )

                    def _allof_req_if(
                        x: object,
                        _rt: dict = req_tbl_allof,
                        _rti: tuple = req_items_allof,
                        _half: int = req_half_allof,
                        _nd: tuple = nd_tfns,
                    ) -> bool:
                        if type(x) is dict:
                            if len(x) < _half:
                                for k in x:
                                    fn_r = _rt.get(k)
                                    if fn_r is not None and not fn_r(x):
                                        return False
                                return True
                            for k, fn_r in _rti:
                                if k in x and not fn_r(x):
                                    return False
                            return True
                        if not isinstance(x, dict):
                            for fn_r in _nd:
                                if not fn_r(x):
                                    return False
                            return True
                        for k, fn_r in _rti:
                            if k in x and not fn_r(x):
                                return False
                        return True

                    final_afns.append(_allof_req_if)
                else:
                    for _, _, _, s_raw_r in req_if_entries:
                        ofn_r = _compile_node(s_raw_r, is_root=False)
                        if ofn_r is None:
                            return None
                        if ofn_r is not _always_true:
                            final_afns.append(ofn_r)
            else:
                for _, _, _, s_raw_r in req_if_entries:
                    ofn_r = _compile_node(s_raw_r, is_root=False)
                    if ofn_r is None:
                        return None
                    if ofn_r is not _always_true:
                        final_afns.append(ofn_r)
            final_afns.extend(other_afns)
            if len(final_afns) == 1:
                checks.append(final_afns[0])
            elif final_afns:
                checks.append(_combine_check_list(final_afns))
        if "anyOf" in node:
            ysubs = node["anyOf"]
            yfns = [_compile_node(s, is_root=False) for s in ysubs]
            if any(f is None for f in yfns):
                return None
            nullable_any = False
            if len(ysubs) == 2:
                for null_idx in (0, 1):
                    if _pure_simple_type_of_subschema(ysubs[null_idx]) == "null":
                        other_idx = 1 - null_idx
                        ob = _inferred_type_buckets(
                            ysubs[other_idx],
                            root_defs,
                            0,
                            bucket_memo,
                            _resolve_static_ref,
                        )
                        if ob and "null" not in ob:
                            ofn = yfns[other_idx]
                            checks.append(
                                lambda x, _f=ofn: True if x is None else _f(x)
                            )
                            nullable_any = True
                            break
            if not nullable_any:
                seen_yb: set[str] = set()
                ytmap: dict[type, object] = {}
                ydisjoint = True
                for sub, fn in zip(ysubs, yfns):
                    bs = (
                        _inferred_type_buckets(
                            sub, root_defs, 0, bucket_memo, _resolve_static_ref
                        )
                        if ydisjoint
                        else None
                    )
                    if not bs or (bs & seen_yb):
                        ydisjoint = False
                    else:
                        seen_yb |= bs
                        for b in bs:
                            for py_t in _BUCKET_TO_TYPES[b]:
                                ytmap[py_t] = fn
                yt = tuple(yfns)
                if ydisjoint:

                    def _tmap_any_of(x: object, _tm=ytmap, _fns=yt) -> bool:
                        tx = type(x)
                        if tx in _CONCRETE_JSON_TYPES:
                            fn = _tm.get(tx)
                            return fn is not None and fn(x)  # type: ignore[operator]
                        for fn in _fns:
                            if fn(x):
                                return True
                        return False

                    checks.append(_tmap_any_of)
                else:
                    ydisc_fn = _build_discriminator_union(
                        ysubs,
                        yfns,
                        root_defs,
                        is_one_of=False,
                        disc_memo=disc_memo,
                        resolve_ref=_resolve_static_ref,
                    )
                    if ydisc_fn is not None:
                        checks.append(ydisc_fn)
                    else:

                        def _any_of(x: object, _fns=yt) -> bool:
                            for fn in _fns:
                                if fn(x):
                                    return True
                            return False

                        checks.append(_any_of)
        if "oneOf" in node:
            osubs = node["oneOf"]
            ofns = [_compile_node(s, is_root=False) for s in osubs]
            if any(f is None for f in ofns):
                return None
            nullable_one = False
            if len(osubs) == 2:
                for null_idx in (0, 1):
                    if _pure_simple_type_of_subschema(osubs[null_idx]) == "null":
                        other_idx = 1 - null_idx
                        ob = _inferred_type_buckets(
                            osubs[other_idx],
                            root_defs,
                            0,
                            bucket_memo,
                            _resolve_static_ref,
                        )
                        if ob and "null" not in ob:
                            ofn = ofns[other_idx]
                            checks.append(
                                lambda x, _f=ofn: True if x is None else _f(x)
                            )
                            nullable_one = True
                            break
            if not nullable_one:
                seen_b: set[str] = set()
                tmap: dict[type, object] = {}
                disjoint = True
                for sub, fn in zip(osubs, ofns):
                    bs = (
                        _inferred_type_buckets(
                            sub, root_defs, 0, bucket_memo, _resolve_static_ref
                        )
                        if disjoint
                        else None
                    )
                    if not bs or (bs & seen_b):
                        disjoint = False
                    else:
                        seen_b |= bs
                        for b in bs:
                            for py_t in _BUCKET_TO_TYPES[b]:
                                tmap[py_t] = fn
                ot = tuple(ofns)
                if disjoint:

                    def _tmap_one_of(x: object, _tm=tmap, _fns=ot) -> bool:
                        tx = type(x)
                        if tx in _CONCRETE_JSON_TYPES:
                            fn = _tm.get(tx)
                            return fn is not None and fn(x)  # type: ignore[operator]
                        m = 0
                        for fn in _fns:
                            if fn(x):
                                m += 1
                                if m > 1:
                                    return False
                        return m == 1

                    checks.append(_tmap_one_of)
                else:
                    disc_fn = _build_discriminator_union(
                        osubs,
                        ofns,
                        root_defs,
                        is_one_of=True,
                        disc_memo=disc_memo,
                        resolve_ref=_resolve_static_ref,
                    )
                    if disc_fn is not None:
                        checks.append(disc_fn)
                    else:

                        def _gen_one_of(x: object, _fns=ot) -> bool:
                            m = 0
                            for fn in _fns:
                                if fn(x):
                                    m += 1
                                    if m > 1:
                                        return False
                            return m == 1

                        checks.append(_gen_one_of)
        if "not" in node:
            nfn = _compile_node(node["not"], is_root=False)
            if nfn is None:
                return None
            checks.append(lambda x, _fn=nfn: not _fn(x))
        if "if" in node:
            ifn = _compile_node(node["if"], is_root=False)
            if ifn is None:
                return None
            if "then" in node or "else" in node:
                tfn = _compile_node(node["then"], is_root=False) if "then" in node else _always_true
                efn = _compile_node(node["else"], is_root=False) if "else" in node else _always_true
                if tfn is None or efn is None:
                    return None
                if efn is _always_true:
                    if tfn is not _always_true:
                        checks.append(lambda x, _i=ifn, _t=tfn: (not _i(x)) or _t(x))
                elif tfn is _always_true:
                    checks.append(lambda x, _i=ifn, _e=efn: _i(x) or _e(x))
                else:
                    checks.append(lambda x, _i=ifn, _t=tfn, _e=efn: _t(x) if _i(x) else _e(x))

        if "unevaluatedProperties" in node:
            up = node["unevaluatedProperties"]
            up_fn = (
                _always_false
                if up is False
                else (_always_true if up is True else _compile_node(up, is_root=False))
            )
            if up_fn is None:
                return None
            if up_fn is not _always_true:
                is_stat, stat_keys, stat_pats = _static_evaluated_props(node)
                if is_stat and not stat_pats:
                    sk_fs = frozenset(stat_keys)
                    if up is False:

                        def _up_static_false(
                            x: object, _sk: frozenset = sk_fs
                        ) -> bool:
                            if type(x) is dict:
                                return x.keys() <= _sk
                            if not isinstance(x, dict):
                                return True
                            ev_k = _sk & set(x.keys())
                            return all(k in ev_k for k in x)

                        checks.append(_up_static_false)
                    else:

                        def _up_static_fn(
                            x: object, _sk: frozenset = sk_fs, _fn=up_fn
                        ) -> bool:
                            if type(x) is dict:
                                for k, v in x.items():
                                    if k not in _sk and not _fn(v):
                                        return False
                                return True
                            if not isinstance(x, dict):
                                return True
                            ev_k = (_sk & set(x.keys())) | {
                                k for k, v in x.items() if _fn(v)
                            }
                            return all((k in ev_k or _fn(x[k])) for k in x)

                        checks.append(_up_static_fn)
                elif is_stat and stat_pats:
                    sk_fs = frozenset(stat_keys)
                    stat_pat_m = _build_fast_pat_key_matcher(stat_pats)
                    if up is False:
                        up_box_f: list[
                            tuple[frozenset[str], frozenset[str]]
                        ] = [(sk_fs, frozenset())]

                        def _up_static_pat_false(
                            x: object,
                            _sk: frozenset = sk_fs,
                            _pm=stat_pat_m,
                            _box: list = up_box_f,
                        ) -> bool:
                            if type(x) is dict:
                                vk, bk = _box[0]
                                if x.keys() <= vk:
                                    return True
                                can_v = len(vk) < 4096
                                can_b = len(bk) < 1024
                                add_v: list[str] | None = None
                                add_b: list[str] | None = None
                                ok_u = True
                                for k in x:
                                    if type(k) is str:
                                        if k in vk:
                                            continue
                                        if k in bk:
                                            ok_u = False
                                            break
                                        if _pm(k):
                                            if can_v and len(k) <= 256:
                                                if add_v is None:
                                                    add_v = [k]
                                                else:
                                                    add_v.append(k)
                                                if len(vk) + len(add_v) >= 4096:
                                                    can_v = False
                                            continue
                                        if can_b and len(k) <= 256:
                                            if add_b is None:
                                                add_b = [k]
                                            else:
                                                add_b.append(k)
                                            if len(bk) + len(add_b) >= 1024:
                                                can_b = False
                                        ok_u = False
                                        break
                                    if k not in _sk and not _pm(k):
                                        ok_u = False
                                        break
                                if add_v is not None or add_b is not None:
                                    c_vk, c_bk = _box[0]
                                    n_vk = (
                                        (
                                            c_vk
                                            | frozenset(
                                                add_v[: 4096 - len(c_vk)]
                                            )
                                        )
                                        if (add_v is not None and len(c_vk) < 4096)
                                        else c_vk
                                    )
                                    n_bk = (
                                        (
                                            c_bk
                                            | frozenset(
                                                add_b[: 1024 - len(c_bk)]
                                            )
                                        )
                                        if (add_b is not None and len(c_bk) < 1024)
                                        else c_bk
                                    )
                                    if n_vk is not c_vk or n_bk is not c_bk:
                                        _box[0] = (n_vk, n_bk)
                                return ok_u
                            if not isinstance(x, dict):
                                return True
                            ev_k = (_sk & set(x.keys())) | {
                                k for k in x if _pm(k)
                            }
                            return all(k in ev_k for k in x)

                        checks.append(_up_static_pat_false)
                    else:
                        up_box_fn: list[frozenset[str]] = [sk_fs]

                        def _up_static_pat_fn(
                            x: object,
                            _sk: frozenset = sk_fs,
                            _pm=stat_pat_m,
                            _fn=up_fn,
                            _box: list = up_box_fn,
                        ) -> bool:
                            if type(x) is dict:
                                vk = _box[0]
                                if x.keys() <= vk:
                                    return True
                                can_v = len(vk) < 4096
                                add_v: list[str] | None = None
                                ok_u = True
                                for k, v in x.items():
                                    if type(k) is str:
                                        if k in vk:
                                            continue
                                        if _pm(k):
                                            if can_v and len(k) <= 256:
                                                if add_v is None:
                                                    add_v = [k]
                                                else:
                                                    add_v.append(k)
                                                if len(vk) + len(add_v) >= 4096:
                                                    can_v = False
                                            continue
                                    elif k in _sk or _pm(k):
                                        continue
                                    if not _fn(v):
                                        ok_u = False
                                        break
                                if add_v is not None:
                                    c_vk = _box[0]
                                    if len(c_vk) < 4096:
                                        _box[0] = c_vk | frozenset(
                                            add_v[: 4096 - len(c_vk)]
                                        )
                                return ok_u
                            if not isinstance(x, dict):
                                return True
                            ev_k = (
                                (_sk & set(x.keys()))
                                | {k for k in x if _pm(k)}
                                | {k for k, v in x.items() if _fn(v)}
                            )
                            return all((k in ev_k or _fn(x[k])) for k in x)

                        checks.append(_up_static_pat_fn)
                else:
                    col_p = _build_eval_props_collector(node)
                    if col_p is None:
                        return None
                    if up is False:

                        def _up_dyn_false(x: object, _col=col_p) -> bool:
                            if not isinstance(x, dict):
                                return True
                            ev: set = set()
                            _col(x, ev, set())
                            return all(k in ev for k in x)

                        checks.append(_up_dyn_false)
                    else:

                        def _up_dyn_fn(
                            x: object, _col=col_p, _fn=up_fn
                        ) -> bool:
                            if not isinstance(x, dict):
                                return True
                            ev: set = set()
                            _col(x, ev, set())
                            return all((k in ev or _fn(x[k])) for k in x)

                        checks.append(_up_dyn_fn)

        if "unevaluatedItems" in node:
            ui = node["unevaluatedItems"]
            ui_fn = (
                _always_false
                if ui is False
                else (_always_true if ui is True else _compile_node(ui, is_root=False))
            )
            if ui_fn is None:
                return None
            if ui_fn is not _always_true and "items" not in node:
                has_dyn_items = any(
                    kw in node
                    for kw in (
                        "$ref",
                        "$dynamicRef",
                        "if",
                        "contains",
                        "allOf",
                        "oneOf",
                        "anyOf",
                    )
                )
                if not has_dyn_items:
                    if ui is False:
                        checks.append(
                            lambda x, _p=plen: (not isinstance(x, list))
                            or len(x) <= _p
                        )
                    else:
                        checks.append(
                            lambda x, _p=plen, _fn=ui_fn: (
                                not isinstance(x, list)
                            )
                            or all(_fn(x[i]) for i in range(_p, len(x)))
                        )
                else:
                    icol = _build_eval_items_collector(node)
                    if icol is None:
                        return None

                    def _ui_dyn(x: object, _ic=icol) -> bool:
                        if not isinstance(x, list):
                            return True
                        ev_i: set[int] = set()
                        _ic(x, ev_i, set())
                        return len(ev_i) == len(x)

                    checks.append(_ui_dyn)

        return _combine_check_list(checks)

    compiled_root = _compile_node(schema, is_root=True)
    while pending_targets:
        tgt_p, slot_p = pending_targets.pop()
        c_p = _finalize_target_slot(tgt_p, slot_p)
        if c_p is None and not partial_mode:
            return None
    if used_lazy_root[0] and compiled_root not in (
        None,
        _always_true,
        _always_false,
    ):
        inner_root_fn = (
            loc_raw_fns.get(id(schema), compiled_root)
            if (partial_mode and loc_raw_fns is not None)
            else compiled_root
        )
        memo_root_fn = _make_memo_wrapper(inner_root_fn)
        compiled_root = memo_root_fn
        root_slot[0] = memo_root_fn
        if partial_mode:
            assert loc_raw_fns is not None and loc_node_fns is not None
            sid_r = id(schema)
            loc_raw_fns[sid_r] = memo_root_fn
            loc_node_fns[sid_r] = memo_root_fn
    else:
        root_slot[0] = compiled_root

    if partial_mode:
        assert _localizer_ctx is not None
        if failed_partial_ids:
            for d_sec in (root_defs, root_definitions):
                if len(d_sec) <= 64:
                    for dv in d_sec.values():
                        if isinstance(dv, dict) and id(dv) not in ref_slots:
                            _compile_node(dv, is_root=False)
                            while pending_targets:
                                tgt_p, slot_p = pending_targets.pop()
                                _finalize_target_slot(tgt_p, slot_p)
        bad_target_ids = frozenset(
            tid
            for tid, s in ref_slots.items()
            if s is _FAILED_DEF_SLOT or s[0] is None
        )
        if (used_lazy_root[0] and compiled_root is None) or (
            used_lazy_targets & bad_target_ids
        ):
            _localizer_ctx["needs_retry"] = True
            _localizer_ctx["retry_forbid_root_ref"] = compiled_root is None
            _localizer_ctx["retry_forbid_target_ids"] = (
                forbid_target_ids | bad_target_ids
            )
        allow_memo_alloc[0] = False

        def _compile_partial_subnode(sub: object):
            res_sub = _compile_node(sub, is_root=False)
            while pending_targets:
                tgt_p2, slot_p2 = pending_targets.pop()
                _finalize_target_slot(tgt_p2, slot_p2)
            return res_sub

        _localizer_ctx["memo_tls"] = memo_tls
        _localizer_ctx["n_memo_cells"] = memo_count[0]
        _localizer_ctx["failed_partial_ids"] = failed_partial_ids
        _localizer_ctx["compile_subnode"] = _compile_partial_subnode
        _localizer_ctx["static_evaluated_props"] = _static_evaluated_props
        _localizer_ctx["build_eval_props_collector"] = (
            _build_eval_props_collector
        )
        return compiled_root
    allow_memo_alloc[0] = False
    if compiled_root is None:
        return None
    n_memo_cells = memo_count[0]
    if n_memo_cells == 0:
        if (
            saw_wide_props[0]
            and not ref_slots
            and not used_lazy_root[0]
            and compiled_root not in _SHARED_MODULE_VALIDATOR_FNS
        ):
            try:
                with _LOCALIZER_CACHE_LOCK:
                    _VERIFIED_NO_REF_WIDE_CLOSURES.add(compiled_root)
            except TypeError:
                pass
        return compiled_root

    root_req_py_t = (
        dict
        if schema.get("type") == "object"
        else (list if schema.get("type") == "array" else None)
    )

    def _entry_with_memo(
        instance: object,
        _root=compiled_root,
        _tls: _SchemaMemoTLS = memo_tls,
        _n_cells: int = n_memo_cells,
        _req_t=root_req_py_t,
    ) -> bool:
        if _req_t is not None and not isinstance(instance, _req_t):
            return False
        if _tls.active:
            prev_cells = _tls.cells
            prev_gen = _tls.cur_gen
            g = _tls.gen + 1
            _tls.gen = g
            _tls.cur_gen = g
            _tls.cells = [[0, 0, False, None] for _ in range(_n_cells)]
            try:
                return _root(instance)
            finally:
                _tls.cells = prev_cells
                _tls.cur_gen = prev_gen
        cur_cells = _tls.pool
        if cur_cells is None:
            cur_cells = [[0, 0, False, None] for _ in range(_n_cells)]
            _tls.pool = cur_cells
        g = _tls.gen + 1
        _tls.gen = g
        _tls.cur_gen = g
        _tls.active = True
        _tls.cells = cur_cells
        try:
            return _root(instance)
        finally:
            _tls.active = False
            _tls.cells = None

    return _entry_with_memo


_SHARED_MODULE_VALIDATOR_FNS: frozenset[object] = frozenset(
    (
        _always_true,
        _always_false,
        _is_json_int,
        _is_json_num,
        _is_int_or_null,
        _is_num_or_null,
        _fast_json_value,
        _check_num_array,
        _check_int_array,
        _check_str_array,
        _check_bool_array,
        _check_num_items_only,
        _check_int_items_only,
        _check_str_items_only,
        _check_bool_items_only,
    )
)
_LOCALIZER_CACHE_LOCK = _thread.RLock()
_COMPILED_LOCALIZER_CACHE: weakref.WeakKeyDictionary = (
    weakref.WeakKeyDictionary()
)
_VERIFIED_NO_REF_WIDE_CLOSURES: weakref.WeakSet = weakref.WeakSet()


def _build_schema_localizer_core(
    root_schema: dict,
    *,
    _prevalidated: bool = False,
    _skip_wide_subtree_check: bool = False,
):
    """Compile a reusable validator-instance-free error localizer core for ``root_schema``."""
    anchors_box_loc: list[tuple[dict[str, dict], bool] | None] = [None]

    def _resolve_loc_ref(ref_str: object, *, is_dynamic: bool = False):
        return _resolve_internal_ref(
            root_schema,
            ref_str,
            is_dynamic=is_dynamic,
            anchors_box=anchors_box_loc,
        )

    loc_tls = _LocalizerCacheTLS()
    node_fns: dict[int, object] = {}
    raw_fns: dict[int, object] = {}
    kept_nodes: list[object] = []
    loc_disc_memo: dict[int, object] = {}
    ctx: dict[str, object] = {
        "node_fns": node_fns,
        "raw_fns": raw_fns,
        "kept_nodes": kept_nodes,
        "tls": loc_tls,
        "forbid_root_ref": False,
        "forbid_target_ids": frozenset(),
        "disc_memo": loc_disc_memo,
        "anchors_box": anchors_box_loc,
        "skip_wide_subtree_check": _skip_wide_subtree_check,
    }
    forbid_root_acc = False
    forbid_targets_acc: frozenset[int] = frozenset()
    try:
        _compile_fast_draft202012(
            root_schema, _prevalidated=_prevalidated, _localizer_ctx=ctx
        )
        retries = 0
        while ctx.get("needs_retry") and retries < 64:
            retries += 1
            next_forbid_root = forbid_root_acc or bool(
                ctx.get("retry_forbid_root_ref")
            )
            next_forbid_targets = forbid_targets_acc | ctx.get(  # type: ignore[operator]
                "retry_forbid_target_ids", frozenset()
            )
            if (
                next_forbid_root == forbid_root_acc
                and next_forbid_targets == forbid_targets_acc
            ):
                break
            forbid_root_acc = next_forbid_root
            forbid_targets_acc = next_forbid_targets
            node_fns = {}
            raw_fns = {}
            kept_nodes = []
            prev_valid_ids = ctx.get("valid_node_ids")
            prev_all_valid = ctx.get("all_meta_valid")
            ctx = {
                "node_fns": node_fns,
                "raw_fns": raw_fns,
                "kept_nodes": kept_nodes,
                "tls": loc_tls,
                "forbid_root_ref": forbid_root_acc,
                "forbid_target_ids": forbid_targets_acc,
                "disc_memo": loc_disc_memo,
                "anchors_box": anchors_box_loc,
            }
            if prev_valid_ids is not None:
                ctx["valid_node_ids"] = prev_valid_ids
                ctx["all_meta_valid"] = prev_all_valid
            _compile_fast_draft202012(
                root_schema, _prevalidated=_prevalidated, _localizer_ctx=ctx
            )
    except RecursionError:
        return None

    memo_tls: _SchemaMemoTLS = ctx["memo_tls"]  # type: ignore[assignment]
    n_memo_cells: int = int(ctx["n_memo_cells"])  # type: ignore[arg-type]
    failed_partial_ids_loc: set[int] = ctx["failed_partial_ids"]  # type: ignore[assignment]
    compile_subnode = ctx["compile_subnode"]  # type: ignore[assignment]
    static_eval_props_fn = ctx["static_evaluated_props"]  # type: ignore[assignment]
    build_eval_props_col_fn = ctx["build_eval_props_collector"]  # type: ignore[assignment]
    lazy_compile_lock = _thread.RLock()

    raw_defs = root_schema.get("$defs")
    root_defs: dict[str, object] = raw_defs if isinstance(raw_defs, dict) else {}
    prop_idx_cache: dict[int, dict[str, int]] = {}
    dep_req_map_cache: dict[int, dict[str, tuple[int, str, tuple[object, ...]]]] = {}
    dep_sch_idx_cache: dict[int, dict[str, int]] = {}
    pat_router_cache: dict[int, tuple[bool, object]] = {}
    ap_pat_cache: dict[int, object] = {}
    up_pat_cache: dict[int, object] = {}
    up_eval_plan_cache: dict[int, tuple[str, object, object]] = {}
    loc_ref_cache: dict[tuple[int, bool], object] = {}
    allof_part_cache: dict[int, object] = {}
    enum_info_cache: dict[int, list[object]] = {}
    req_set_cache: dict[int, frozenset[str]] = {}
    union_disc_cache: dict[int, object] = {}
    pn_valid_keys_cache: dict[int, list[frozenset[str]]] = {}

    if n_memo_cells == 0:

        def _invoke_fn(fn, x: object) -> bool:
            return bool(fn(x))

    else:

        def _invoke_fn(
            fn,
            x: object,
            _mtls: _SchemaMemoTLS = memo_tls,
            _nc: int = n_memo_cells,
        ) -> bool:
            if _mtls.cells is not None:
                return bool(fn(x))
            pcells = _mtls.pool
            if pcells is None:
                pcells = [[0, 0, False, None] for _ in range(_nc)]
                _mtls.pool = pcells
            g = _mtls.gen + 1
            _mtls.gen = g
            _mtls.cur_gen = g
            _mtls.active = True
            _mtls.cells = pcells
            try:
                return bool(fn(x))
            finally:
                _mtls.active = False
                _mtls.cells = None

    def _get_loc_node_fn(sub_d: dict) -> object:
        sid = id(sub_d)
        fn = node_fns.get(sid)
        if fn is None and sid not in failed_partial_ids_loc:
            with lazy_compile_lock:
                fn = node_fns.get(sid)
                if fn is None and sid not in failed_partial_ids_loc:
                    fn = compile_subnode(sub_d)  # type: ignore[operator]
        return fn

    def _get_loc_raw_fn(sub_d: dict) -> object:
        sid = id(sub_d)
        fn = raw_fns.get(sid)
        if fn is None and sid not in failed_partial_ids_loc:
            with lazy_compile_lock:
                fn = raw_fns.get(sid)
                if fn is None and sid not in failed_partial_ids_loc:
                    compile_subnode(sub_d)  # type: ignore[operator]
                    fn = raw_fns.get(sid)
        return fn

    def _resolve_cached_loc_ref(
        holder: dict, ref_val: object, is_dynamic: bool
    ) -> object:
        ck = (id(holder), is_dynamic)
        tgt = loc_ref_cache.get(ck, _UNCOMPILED)
        if tgt is _UNCOMPILED:
            tgt = _resolve_loc_ref(ref_val, is_dynamic=is_dynamic)
            loc_ref_cache[ck] = tgt
        return tgt

    def _get_up_eval_plan(subschema: dict) -> tuple[str, object, object]:
        sid = id(subschema)
        plan = up_eval_plan_cache.get(sid)
        if plan is not None:
            return plan
        with lazy_compile_lock:
            plan = up_eval_plan_cache.get(sid)
            if plan is not None:
                return plan
            is_stat, stat_keys, stat_pats = static_eval_props_fn(
                subschema, False
            )  # type: ignore[operator]
            if is_stat:
                sk_fs = frozenset(stat_keys)
                if not stat_pats:
                    plan = ("stat_pure", sk_fs, None)
                else:
                    pat_col = _build_pat_evaluated_keys_collector(stat_pats)
                    plan = ("stat_pat", sk_fs, pat_col)
            else:
                col_p = build_eval_props_col_fn(subschema)  # type: ignore[operator]
                if col_p is not None:
                    fast_clean_info: object = None
                    is_stat_all, stat_keys_all, stat_pats_all = (
                        static_eval_props_fn(subschema, True)  # type: ignore[operator]
                    )
                    if is_stat_all:
                        n_ra_kws = (
                            ("$ref" in subschema)
                            + ("$dynamicRef" in subschema)
                            + ("allOf" in subschema)
                        )
                        sk_fs_all = frozenset(stat_keys_all)
                        pat_col_all = (
                            _build_pat_evaluated_keys_collector(stat_pats_all)
                            if stat_pats_all
                            else None
                        )
                        fast_clean_info = (n_ra_kws, sk_fs_all, pat_col_all)
                    plan = ("compiled", col_p, fast_clean_info)
                else:
                    plan = ("fallback", None, None)
            up_eval_plan_cache[sid] = plan
            return plan

    def _safe_check(subschema: object, subinstance: object) -> bool | None:
        if isinstance(subschema, bool):
            return subschema
        if not isinstance(subschema, dict):
            return None
        fn = _get_loc_node_fn(subschema)
        if fn is None:
            return None
        if fn is _always_true:
            return True
        if fn is _always_false:
            return False
        try:
            return _invoke_fn(fn, subinstance)
        except (RecursionError, ArithmeticError, ValueError, TypeError):
            return None

    def _get_union_cand_fn(arms: list) -> object:
        aid = id(arms)
        cached = union_disc_cache.get(aid, _UNCOMPILED)
        if cached is not _UNCOMPILED:
            return cached
        if len(arms) < 4 or not all(
            isinstance(a, bool)
            or (isinstance(a, dict) and _get_loc_node_fn(a) is not None)
            for a in arms
        ):
            union_disc_cache[aid] = False
            return False
        built_cands = _build_localizer_union_candidates_fn(
            arms, root_defs, loc_disc_memo, _resolve_loc_ref
        )
        if built_cands is not None:
            res: object = (True, built_cands)
        else:
            sc_cands = _build_localizer_scalar_const_candidates_fn(
                arms, root_defs, _resolve_loc_ref
            )
            if sc_cands is not None:
                res = (False, sc_cands)
            else:
                gen_cands = _build_localizer_generalized_hybrid_candidates_fn(
                    arms, root_defs, loc_disc_memo, _resolve_loc_ref
                )
                res = False if gen_cands is None else (False, gen_cands)
        union_disc_cache[aid] = res
        return res

    def _get_pat_router(pat_dict: dict) -> tuple[bool, object]:
        vid = id(pat_dict)
        cached = pat_router_cache.get(vid)
        if cached is not None:
            return cached
        use_direct = len(pat_dict) > 64
        if len(pat_dict) >= 8:
            raw_entries: list[tuple[int, str, object, object]] = []
            for pidx, (pat, p_sub) in enumerate(pat_dict.items()):
                rx = (
                    _compile_regex_direct(pat)
                    if use_direct
                    else _compile_cached_regex(pat)
                )
                sfn = (
                    rx.search
                    if rx is not None
                    else (lambda s, _p=pat: re.search(_p, s))
                )
                raw_pfn = (
                    _get_loc_raw_fn(p_sub)
                    if isinstance(p_sub, dict)
                    else None
                )
                raw_entries.append((pidx, pat, sfn, (p_sub, raw_pfn)))
            res_p: tuple[bool, object] = (
                True,
                _build_localizer_pattern_props_router(raw_entries),
            )
        else:
            small_entries = []
            for pat, p_sub in pat_dict.items():
                rx = _compile_cached_regex(pat)
                sfn = (
                    rx.search
                    if rx is not None
                    else (lambda s, _p=pat: re.search(_p, s))
                )
                raw_pfn = (
                    _get_loc_raw_fn(p_sub)
                    if isinstance(p_sub, dict)
                    else None
                )
                small_entries.append((pat, p_sub, sfn, raw_pfn))
            res_p = (False, tuple(small_entries))
        pat_router_cache[vid] = res_p
        return res_p

    def _get_ap_pat_matcher(pat_dict: dict) -> object:
        """Return ``None`` (empty), ``False`` (invalid regex), or ``callable(str) -> bool``."""
        pid = id(pat_dict)
        cached = ap_pat_cache.get(pid, _UNCOMPILED)
        if cached is not _UNCOMPILED:
            return cached
        joined_pat = "|".join(pat_dict)
        if not joined_pat:
            ap_pat_cache[pid] = None
            return None
        comb_rx = (
            _compile_regex_direct(joined_pat)
            if len(pat_dict) > 16
            else _compile_cached_regex(joined_pat)
        )
        if comb_rx is None:
            ap_pat_cache[pid] = False
            return False
        if (
            len(pat_dict) >= 8
            and (
                "(?" not in joined_pat
                or not any(_has_unsafe_qmark_group(pat) for pat in pat_dict)
            )
            and not _PAT_BACKREF_RE.search(joined_pat)
        ):
            use_direct = len(pat_dict) > 64
            ap_entries: list[tuple[int, str, object, object]] = []
            ok_all = True
            for pidx, pat in enumerate(pat_dict):
                rx = (
                    _compile_regex_direct(pat)
                    if use_direct
                    else _compile_cached_regex(pat)
                )
                if rx is None:
                    ok_all = False
                    break
                ap_entries.append((pidx, pat, rx.search, None))
            if ok_all:
                matcher: object = _build_pattern_key_matcher_from_tables(
                    _build_indexed_pattern_tables(ap_entries)
                )
                ap_pat_cache[pid] = matcher
                return matcher
        matcher = comb_rx.search
        ap_pat_cache[pid] = matcher
        return matcher

    def _get_up_pat_collector(pat_dict: dict) -> object:
        """Return ``False`` if any regex is invalid, else ``callable(inst_dict, out_set) -> None``."""
        pid = id(pat_dict)
        cached = up_pat_cache.get(pid, _UNCOMPILED)
        if cached is not _UNCOMPILED:
            return cached
        use_direct = len(pat_dict) > 64
        pat_pairs_l: list[tuple[str, re.Pattern[str]]] = []
        for pat in pat_dict:
            rx = (
                _compile_regex_direct(pat)
                if use_direct
                else _compile_cached_regex(pat)
            )
            if rx is None:
                up_pat_cache[pid] = False
                return False
            pat_pairs_l.append((pat, rx))
        col_fn = _build_pat_evaluated_keys_collector(pat_pairs_l)
        up_pat_cache[pid] = col_fn
        return col_fn

    def _get_allof_partition(arms: list) -> object:
        aid = id(arms)
        cached = allof_part_cache.get(aid, _UNCOMPILED)
        if cached is not _UNCOMPILED:
            return cached
        if len(arms) < 4:
            allof_part_cache[aid] = False
            return False
        disc_groups_raw: dict[str, list[tuple[int, tuple[str, ...], bool, object]]] = {}
        req_entries: list[tuple[int, tuple[str, ...], object]] = []
        other_arms: list[tuple[int, object]] = []
        for idx, arm in enumerate(arms):
            if isinstance(arm, dict) and _get_loc_node_fn(arm) is not None:
                d_arm = _extract_allof_if_then_disc_arm(arm)
                if d_arm is not None:
                    disc_groups_raw.setdefault(d_arm[0], []).append(
                        (idx, d_arm[1], "required" in arm["if"], arm)
                    )
                    continue
                r_arm = _extract_allof_if_then_req_arm(arm)
                if r_arm is not None:
                    req_entries.append((idx, r_arm[0], arm))
                    continue
            other_arms.append((idx, arm))
        active_dgs: list[
            tuple[
                str,
                dict[str, tuple[tuple[int, object], ...]],
                tuple[tuple[int, object], ...],
            ]
        ] = []
        for dk, ents in disc_groups_raw.items():
            if len(ents) >= 2:
                v_map: dict[str, list[tuple[int, object]]] = {}
                m_list: list[tuple[int, object]] = []
                for idx, vals, req_dk, arm in ents:
                    for val in vals:
                        v_map.setdefault(val, []).append((idx, arm))
                    if not req_dk:
                        m_list.append((idx, arm))
                active_dgs.append(
                    (
                        dk,
                        {val: tuple(al) for val, al in v_map.items()},
                        tuple(m_list),
                    )
                )
            else:
                idx0, _, _, arm0 = ents[0]
                other_arms.append((idx0, arm0))
        req_part_loc = None
        if len(req_entries) >= 8:
            rk_freq: dict[str, int] = {}
            for _, rks, _ in req_entries:
                for rk in set(rks):
                    rk_freq[rk] = rk_freq.get(rk, 0) + 1
            buckets_a: dict[str, list[tuple[int, object]]] = {}
            for idx, rks, arm in req_entries:
                sig_rk = min(rks, key=lambda rk: (rk_freq[rk], rk))
                buckets_a.setdefault(sig_rk, []).append((idx, arm))
            if len(buckets_a) >= 2:
                frozen_a = {k: tuple(v) for k, v in buckets_a.items()}
                req_part_loc = (
                    frozen_a,
                    tuple(frozen_a.items()),
                    len(frozen_a) >> 1,
                )
        if req_part_loc is None and req_entries:
            other_arms.extend((idx, arm) for idx, _, arm in req_entries)
        if not active_dgs and req_part_loc is None:
            allof_part_cache[aid] = False
            return False
        if len(other_arms) > 1:
            other_arms.sort(key=lambda item: item[0])
        if (
            len(active_dgs) == 1
            and req_part_loc is None
            and not other_arms
        ):
            only_dk, only_vmap, only_missing = active_dgs[0]

            def _select_single_allof_disc(
                d: dict,
                _dk: str = only_dk,
                _vm: dict = only_vmap,
                _ms: tuple = only_missing,
            ) -> tuple:
                if _dk not in d:
                    return _ms
                dv = d[_dk]
                if not isinstance(dv, str):
                    return ()
                return _vm.get(dv, ())

            allof_part_cache[aid] = _select_single_allof_disc
            return _select_single_allof_disc

        dgs_t = tuple(active_dgs)
        oth_t = tuple(other_arms)

        def _select_allof_arms(
            d: dict,
            _dgs: tuple = dgs_t,
            _rp=req_part_loc,
            _oth: tuple = oth_t,
        ) -> list[tuple[int, object]]:
            hits: list[tuple[int, object]] = list(_oth) if _oth else []
            for dk, vmap, ms in _dgs:
                if dk not in d:
                    if ms:
                        hits.extend(ms)
                else:
                    dv = d[dk]
                    if isinstance(dv, str):
                        ba = vmap.get(dv)
                        if ba is not None:
                            hits.extend(ba)
            if _rp is not None:
                a_tbl, a_items, a_half = _rp
                if type(d) is dict and len(d) < a_half:
                    for pk in d:
                        ba = a_tbl.get(pk)
                        if ba is not None:
                            hits.extend(ba)
                else:
                    for pk, ba in a_items:
                        if pk in d:
                            hits.extend(ba)
            if len(hits) > 1:
                hits.sort(key=lambda item: item[0])
            return hits

        allof_part_cache[aid] = _select_allof_arms
        return _select_allof_arms

    def _localize_errors(instance: object, get_fallback_fn):
        from jsonschema._utils import (
            extras_msg as _stock_extras_msg,
            find_additional_properties,
            uniq as _stock_uniq,
        )
        from jsonschema.exceptions import ValidationError, _unset

        validator_cls = _active_core()._get_draft202012_validator()
        validators_map = validator_cls.VALIDATORS
        type_checker = validator_cls.TYPE_CHECKER
        fb_box: list[object] = []

        def _get_fb():
            if not fb_box:
                fb_box.append(get_fallback_fn())
            return fb_box[0]

        direct_stub = _DirectKeywordValidatorStub(type_checker, _get_fb)

        def _eval_bool(subschema: object, subinstance: object) -> bool:
            chk = _safe_check(subschema, subinstance)
            if chk is not None:
                return chk
            return _get_fb().evolve(schema=subschema).is_valid(subinstance)

        def _descend(
            subinstance: object,
            subschema: object,
            path: str | int | None = None,
            schema_path: str | int | None = None,
            skip_safe_check: bool = False,
            known_false: bool = False,
        ):
            if subschema is True:
                return
            if subschema is False:
                yield ValidationError(
                    f"False schema does not allow {subinstance!r}",
                    validator=None,
                    validator_value=None,
                    instance=subinstance,
                    schema=subschema,
                    type_checker=type_checker,
                )
                return
            chk_res = (
                None
                if skip_safe_check
                else _safe_check(subschema, subinstance)
            )
            if chk_res is True:
                return
            if not isinstance(subschema, dict) or (
                subschema is not root_schema
                and _has_subresource_bailout(subschema)
            ):
                yield from _get_fb().descend(
                    subinstance,
                    subschema,
                    path=path,
                    schema_path=schema_path,
                )
                return
            for error in _iter_dict_errors(
                subinstance,
                subschema,
                checked_false=(
                    known_false if skip_safe_check else (chk_res is False)
                ),
            ):
                if path is not None:
                    error.path.appendleft(path)
                if schema_path is not None:
                    error.schema_path.appendleft(schema_path)
                yield error

        err_seq = 0

        def _finish_kw_error(
            error, k: str, v: object, subinstance: object, subschema: dict
        ):
            nonlocal err_seq
            err_seq += 1
            if error.validator is _unset or error._type_checker is _unset:
                error._set(
                    validator=k,
                    validator_value=v,
                    instance=subinstance,
                    schema=subschema,
                    type_checker=type_checker,
                )
            if k not in ("if", "$ref"):
                error.schema_path.appendleft(k)
            return error

        def _iter_dict_errors(
            subinstance: object, subschema: dict, checked_false: bool = False
        ):
            evolved_box: list[object] = []
            clean_ra_count = 0
            first_ra_seq = 0
            for k, v in subschema.items():
                vfn = validators_map.get(k)
                if vfn is None:
                    continue
                if k == "properties":
                    if isinstance(subinstance, dict):
                        if len(v) >= 8 and len(subinstance) < (len(v) >> 1):
                            if type(subinstance) is dict and len(subinstance) == 1:
                                (only_p,) = subinstance
                                if only_p in v:
                                    p_sub = v[only_p]
                                    if p_sub is True:
                                        continue
                                    p_val = subinstance[only_p]
                                    raw_ok_1: bool | None = None
                                    if isinstance(p_sub, dict):
                                        raw_pfn_1 = _get_loc_raw_fn(p_sub)
                                        if raw_pfn_1 is not None:
                                            try:
                                                raw_ok_1 = _invoke_fn(
                                                    raw_pfn_1, p_val
                                                )
                                            except (
                                                RecursionError,
                                                ArithmeticError,
                                                ValueError,
                                                TypeError,
                                            ):
                                                raw_ok_1 = None
                                            if raw_ok_1 is True:
                                                continue
                                    for err in _descend(
                                        p_val,
                                        p_sub,
                                        path=only_p,
                                        schema_path=only_p,
                                        skip_safe_check=(raw_ok_1 is False),
                                        known_false=(raw_ok_1 is False),
                                    ):
                                        yield _finish_kw_error(
                                            err, k, v, subinstance, subschema
                                        )
                                continue
                            vid = id(v)
                            p_idx_map = prop_idx_cache.get(vid)
                            if p_idx_map is None:
                                p_idx_map = {
                                    prop: idx for idx, prop in enumerate(v)
                                }
                                prop_idx_cache[vid] = p_idx_map
                            hits = [
                                (p_idx_map[p], p)
                                for p in subinstance
                                if p in p_idx_map
                            ]
                            if len(hits) > 1:
                                hits.sort(key=lambda item: item[0])
                            for _, prop in hits:
                                if prop not in subinstance:
                                    continue
                                p_sub = v[prop]
                                if p_sub is True:
                                    continue
                                p_val = subinstance[prop]
                                raw_ok_w: bool | None = None
                                if isinstance(p_sub, dict):
                                    raw_pfn = _get_loc_raw_fn(p_sub)
                                    if raw_pfn is not None:
                                        try:
                                            raw_ok_w = _invoke_fn(
                                                raw_pfn, p_val
                                            )
                                        except (
                                            RecursionError,
                                            ArithmeticError,
                                            ValueError,
                                            TypeError,
                                        ):
                                            raw_ok_w = None
                                        if raw_ok_w is True:
                                            continue
                                for err in _descend(
                                    p_val,
                                    p_sub,
                                    path=prop,
                                    schema_path=prop,
                                    skip_safe_check=(raw_ok_w is False),
                                    known_false=(raw_ok_w is False),
                                ):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                        else:
                            for prop, p_sub in v.items():
                                if prop in subinstance:
                                    if p_sub is True:
                                        continue
                                    p_val = subinstance[prop]
                                    raw_ok_s: bool | None = None
                                    if isinstance(p_sub, dict):
                                        raw_pfn_s = _get_loc_raw_fn(p_sub)
                                        if raw_pfn_s is not None:
                                            try:
                                                raw_ok_s = _invoke_fn(
                                                    raw_pfn_s, p_val
                                                )
                                            except (
                                                RecursionError,
                                                ArithmeticError,
                                                ValueError,
                                                TypeError,
                                            ):
                                                raw_ok_s = None
                                            if raw_ok_s is True:
                                                continue
                                    for err in _descend(
                                        p_val,
                                        p_sub,
                                        path=prop,
                                        schema_path=prop,
                                        skip_safe_check=(raw_ok_s is False),
                                        known_false=(raw_ok_s is False),
                                    ):
                                        yield _finish_kw_error(
                                            err, k, v, subinstance, subschema
                                        )
                elif k == "patternProperties":
                    if isinstance(subinstance, dict) and v:
                        is_indexed, router_obj = _get_pat_router(v)
                        if is_indexed:
                            failing_hits = router_obj(subinstance)  # type: ignore[operator]
                            for (
                                _,
                                _,
                                prop,
                                p_val,
                                pat,
                                p_sub,
                                raw_was_false,
                            ) in failing_hits:
                                cur_val = (
                                    subinstance[prop]
                                    if (
                                        type(subinstance) is dict
                                        and prop in subinstance
                                    )
                                    else p_val
                                )
                                skip_p = raw_was_false and (cur_val is p_val)
                                for err in _descend(
                                    cur_val,
                                    p_sub,
                                    path=prop,
                                    schema_path=pat,
                                    skip_safe_check=skip_p,
                                    known_false=skip_p,
                                ):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                        else:
                            for pat, p_sub, sfn, raw_pfn in router_obj:  # type: ignore[union-attr]
                                for prop, p_val in subinstance.items():
                                    if sfn(prop):
                                        raw_ok_p: bool | None = None
                                        if raw_pfn is not None:
                                            try:
                                                raw_ok_p = _invoke_fn(
                                                    raw_pfn, p_val
                                                )
                                            except (
                                                RecursionError,
                                                ArithmeticError,
                                                ValueError,
                                                TypeError,
                                            ):
                                                raw_ok_p = None
                                            if raw_ok_p is True:
                                                continue
                                        for err in _descend(
                                            p_val,
                                            p_sub,
                                            path=prop,
                                            schema_path=pat,
                                            skip_safe_check=(raw_ok_p is False),
                                            known_false=(raw_ok_p is False),
                                        ):
                                            yield _finish_kw_error(
                                                err, k, v, subinstance, subschema
                                            )
                elif k == "additionalProperties":
                    if isinstance(subinstance, dict):
                        pat_d = subschema.get("patternProperties")
                        ap_matcher = (
                            _get_ap_pat_matcher(pat_d)
                            if isinstance(pat_d, dict) and pat_d
                            else None
                        )
                        if v is True and ap_matcher is not False:
                            continue
                        props_d = subschema.get("properties", {})
                        if ap_matcher is None:
                            extras_list = [
                                prop for prop in subinstance if prop not in props_d
                            ]
                        elif ap_matcher is not False:
                            extras_list = [
                                prop
                                for prop in subinstance
                                if prop not in props_d and not ap_matcher(prop)  # type: ignore[operator]
                            ]
                        else:
                            extras_list = list(
                                find_additional_properties(
                                    subinstance, subschema
                                )
                            )
                        if isinstance(v, dict):
                            bad_keys = [
                                ek
                                for ek in extras_list
                                if _safe_check(v, subinstance[ek]) is not True
                            ]
                            if len(bad_keys) == 1:
                                bk = bad_keys[0]
                                for err in _descend(subinstance[bk], v, path=bk):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                            elif len(bad_keys) > 1:
                                bad_set = set(bad_keys)
                                for ek in set(extras_list):
                                    if ek in bad_set:
                                        for err in _descend(
                                            subinstance[ek], v, path=ek
                                        ):
                                            yield _finish_kw_error(
                                                err, k, v, subinstance, subschema
                                            )
                        elif v is False and extras_list:
                            extras_set = set(extras_list)
                            if "patternProperties" in subschema:
                                verb = "does" if len(extras_set) == 1 else "do"
                                joined_ex = ", ".join(
                                    repr(each) for each in sorted(extras_set)
                                )
                                pats_ex = ", ".join(
                                    repr(each)
                                    for each in sorted(
                                        subschema["patternProperties"]
                                    )
                                )
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"{joined_ex} {verb} not match any of the regexes: {pats_ex}"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                            elif len(extras_set) == 1:
                                (only_ex,) = extras_set
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"Additional properties are not allowed ({only_ex!r} was unexpected)"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                            else:
                                yield _finish_kw_error(
                                    ValidationError(
                                        "Additional properties are not allowed (%s %s unexpected)"
                                        % _stock_extras_msg(
                                            sorted(extras_set, key=str)
                                        )
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                        elif not v and extras_list:
                            for err in vfn(direct_stub, v, subinstance, subschema) or ():
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                elif k == "propertyNames":
                    if isinstance(subinstance, dict):
                        raw_pn_fn = (
                            _get_loc_raw_fn(v) if isinstance(v, dict) else None
                        )
                        if raw_pn_fn is not None:
                            vid_pn = id(v)
                            vk_box_loc = pn_valid_keys_cache.get(vid_pn)
                            if vk_box_loc is None:
                                vk_box_loc = [frozenset()]
                                pn_valid_keys_cache[vid_pn] = vk_box_loc
                            vk_cur = vk_box_loc[0]
                            if (
                                type(subinstance) is dict
                                and subinstance.keys() <= vk_cur
                            ):
                                continue
                            added_pn: list[str] = []
                            for prop in subinstance:
                                if type(prop) is str and prop in vk_cur:
                                    continue
                                ok_pn: bool | None = None
                                try:
                                    ok_pn = _invoke_fn(raw_pn_fn, prop)
                                except (
                                    RecursionError,
                                    ArithmeticError,
                                    ValueError,
                                    TypeError,
                                ):
                                    ok_pn = None
                                if ok_pn is True:
                                    if type(prop) is str and len(prop) <= 256:
                                        added_pn.append(prop)
                                    continue
                                for err in _descend(
                                    prop,
                                    v,
                                    skip_safe_check=(ok_pn is False),
                                    known_false=(ok_pn is False),
                                ):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                            if added_pn:
                                vk_box_loc[0] = (
                                    frozenset(added_pn)
                                    if (len(vk_cur) + len(added_pn) > 4096)
                                    else (vk_cur | frozenset(added_pn))
                                )
                        else:
                            for prop in subinstance:
                                for err in _descend(prop, v):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                elif k == "dependentSchemas":
                    if isinstance(subinstance, dict):
                        if (
                            type(subinstance) is dict
                            and len(v) >= 8
                            and len(subinstance) < (len(v) >> 1)
                        ):
                            vid = id(v)
                            ds_idx_map = dep_sch_idx_cache.get(vid)
                            if ds_idx_map is None:
                                ds_idx_map = {
                                    prop: idx for idx, prop in enumerate(v)
                                }
                                dep_sch_idx_cache[vid] = ds_idx_map
                            hits_ds = [
                                (ds_idx_map[p], p)
                                for p in subinstance
                                if p in ds_idx_map
                            ]
                            if len(hits_ds) > 1:
                                hits_ds.sort(key=lambda item: item[0])
                            for _, prop in hits_ds:
                                if prop not in subinstance:
                                    continue
                                d_sub = v[prop]
                                if d_sub is True:
                                    continue
                                raw_ok_d: bool | None = None
                                if isinstance(d_sub, dict):
                                    raw_dfn = _get_loc_raw_fn(d_sub)
                                    if raw_dfn is not None:
                                        try:
                                            raw_ok_d = _invoke_fn(
                                                raw_dfn, subinstance
                                            )
                                        except (
                                            RecursionError,
                                            ArithmeticError,
                                            ValueError,
                                            TypeError,
                                        ):
                                            raw_ok_d = None
                                        if raw_ok_d is True:
                                            continue
                                for err in _descend(
                                    subinstance,
                                    d_sub,
                                    schema_path=prop,
                                    skip_safe_check=(raw_ok_d is False),
                                    known_false=(raw_ok_d is False),
                                ):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                        else:
                            for prop, d_sub in v.items():
                                if prop in subinstance:
                                    if d_sub is True:
                                        continue
                                    raw_ok_ds: bool | None = None
                                    if isinstance(d_sub, dict):
                                        raw_dfn_s = _get_loc_raw_fn(d_sub)
                                        if raw_dfn_s is not None:
                                            try:
                                                raw_ok_ds = _invoke_fn(
                                                    raw_dfn_s, subinstance
                                                )
                                            except (
                                                RecursionError,
                                                ArithmeticError,
                                                ValueError,
                                                TypeError,
                                            ):
                                                raw_ok_ds = None
                                            if raw_ok_ds is True:
                                                continue
                                    for err in _descend(
                                        subinstance,
                                        d_sub,
                                        schema_path=prop,
                                        skip_safe_check=(raw_ok_ds is False),
                                        known_false=(raw_ok_ds is False),
                                    ):
                                        yield _finish_kw_error(
                                            err, k, v, subinstance, subschema
                                        )
                elif k == "prefixItems":
                    if isinstance(subinstance, list):
                        for (idx, item), p_sub in zip(enumerate(subinstance), v):
                            for err in _descend(
                                item, p_sub, path=idx, schema_path=idx
                            ):
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                elif k == "items":
                    if isinstance(subinstance, list):
                        prefix = len(subschema.get("prefixItems", []))
                        total = len(subinstance)
                        extra = total - prefix
                        if extra <= 0:
                            continue
                        if v is False:
                            for err in vfn(direct_stub, v, subinstance, subschema) or ():
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                        elif v is not True:
                            start_idx = prefix
                            fi_map = loc_tls.current_fail_idx
                            if (
                                fi_map is not None
                                and type(subinstance) is list
                                and total >= 32
                                and isinstance(v, dict)
                            ):
                                f_hit = fi_map.get((id(v), id(subinstance)))
                                if f_hit is not None and f_hit[1] > start_idx:
                                    start_idx = f_hit[1]
                            pure_t = _pure_simple_type_of_subschema(v)
                            allowed_t = (
                                _SCALAR_ITEM_ALLOWED_TYPES.get(pure_t)
                                if pure_t is not None
                                else None
                            )
                            if allowed_t is not None:
                                for c_start in range(start_idx, total, 8192):
                                    c_end = (
                                        c_start + 8192
                                        if c_start + 8192 < total
                                        else total
                                    )
                                    chunk = subinstance[c_start:c_end]
                                    if set(map(type, chunk)) <= allowed_t:
                                        continue
                                    for idx in range(c_start, c_end):
                                        el = subinstance[idx]
                                        if type(el) in allowed_t:
                                            continue
                                        for err in _descend(el, v, path=idx):
                                            yield _finish_kw_error(
                                                err, k, v, subinstance, subschema
                                            )
                            else:
                                raw_ifn = (
                                    _get_loc_raw_fn(v)
                                    if isinstance(v, dict)
                                    else None
                                )
                                if raw_ifn is not None:
                                    for idx in range(start_idx, total):
                                        if idx >= len(subinstance):
                                            break
                                        el = subinstance[idx]
                                        raw_ok_i: bool | None = None
                                        try:
                                            raw_ok_i = _invoke_fn(raw_ifn, el)
                                        except (
                                            RecursionError,
                                            ArithmeticError,
                                            ValueError,
                                            TypeError,
                                        ):
                                            raw_ok_i = None
                                        if raw_ok_i is True:
                                            continue
                                        for err in _descend(
                                            el,
                                            v,
                                            path=idx,
                                            skip_safe_check=(raw_ok_i is False),
                                            known_false=(raw_ok_i is False),
                                        ):
                                            yield _finish_kw_error(
                                                err, k, v, subinstance, subschema
                                            )
                                else:
                                    for idx in range(start_idx, total):
                                        if idx >= len(subinstance):
                                            break
                                        for err in _descend(
                                            subinstance[idx], v, path=idx
                                        ):
                                            yield _finish_kw_error(
                                                err, k, v, subinstance, subschema
                                            )
                elif k == "contains":
                    if isinstance(subinstance, list):
                        min_c = subschema.get("minContains", 1)
                        has_max_c = "maxContains" in subschema
                        if min_c == 0 and not has_max_c:
                            continue
                        n_sub = len(subinstance)
                        if n_sub == 0:
                            if min_c > 0:
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"{subinstance!r} does not contain items "
                                        "matching the given schema"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                            continue
                        if (
                            checked_false
                            and not has_max_c
                            and min_c == 1
                            and subschema.get("type", "array") == "array"
                            and all(
                                sk in ("type", "contains", "minContains")
                                or sk in _ANNOTATION_ONLY_KEYS
                                or sk.startswith("x-")
                                for sk in subschema
                            )
                        ):
                            yield _finish_kw_error(
                                ValidationError(
                                    f"{subinstance!r} does not contain items "
                                    "matching the given schema"
                                ),
                                k,
                                v,
                                subinstance,
                                subschema,
                            )
                            continue
                        max_c = subschema["maxContains"] if has_max_c else n_sub
                        matches = 0
                        over_max = False
                        raw_cfn = (
                            (_always_true if v else _always_false)
                            if isinstance(v, bool)
                            else (
                                _get_loc_raw_fn(v)
                                if isinstance(v, dict)
                                else None
                            )
                        )
                        if raw_cfn is _always_true:
                            if has_max_c and n_sub > max_c:
                                yield _finish_kw_error(
                                    ValidationError(
                                        "Too many items match the given schema "
                                        f"(expected at most {max_c})",
                                        validator="maxContains",
                                        validator_value=max_c,
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                                over_max = True
                            else:
                                matches = n_sub
                        elif raw_cfn is _always_false:
                            matches = 0
                        elif raw_cfn is not None:
                            if not has_max_c and min_c == 1:
                                try:
                                    matches = (
                                        1
                                        if any(map(raw_cfn, subinstance))  # type: ignore[arg-type]
                                        else 0
                                    )
                                except (
                                    RecursionError,
                                    ArithmeticError,
                                    ValueError,
                                    TypeError,
                                ):
                                    matches = (
                                        1
                                        if any(
                                            _eval_bool(v, el)
                                            for el in subinstance
                                        )
                                        else 0
                                    )
                            else:
                                c_idx = 0
                                try:
                                    if not has_max_c:
                                        while c_idx < n_sub:
                                            if raw_cfn(subinstance[c_idx]):  # type: ignore[operator]
                                                matches += 1
                                                if matches >= min_c:
                                                    break
                                            c_idx += 1
                                    else:
                                        while c_idx < n_sub:
                                            if raw_cfn(subinstance[c_idx]):  # type: ignore[operator]
                                                matches += 1
                                                if matches > max_c:
                                                    yield _finish_kw_error(
                                                        ValidationError(
                                                            "Too many items match the given schema "
                                                            f"(expected at most {max_c})",
                                                            validator="maxContains",
                                                            validator_value=max_c,
                                                        ),
                                                        k,
                                                        v,
                                                        subinstance,
                                                        subschema,
                                                    )
                                                    over_max = True
                                                    break
                                            c_idx += 1
                                except (
                                    RecursionError,
                                    ArithmeticError,
                                    ValueError,
                                    TypeError,
                                ):
                                    while c_idx < n_sub:
                                        if _eval_bool(v, subinstance[c_idx]):
                                            matches += 1
                                            if matches > max_c:
                                                yield _finish_kw_error(
                                                    ValidationError(
                                                        "Too many items match the given schema "
                                                        f"(expected at most {max_c})",
                                                        validator="maxContains",
                                                        validator_value=max_c,
                                                    ),
                                                    k,
                                                    v,
                                                    subinstance,
                                                    subschema,
                                                )
                                                over_max = True
                                                break
                                            if not has_max_c and matches >= min_c:
                                                break
                                        c_idx += 1
                        else:
                            for each in subinstance:
                                if _eval_bool(v, each):
                                    matches += 1
                                    if matches > max_c:
                                        yield _finish_kw_error(
                                            ValidationError(
                                                "Too many items match the given schema "
                                                f"(expected at most {max_c})",
                                                validator="maxContains",
                                                validator_value=max_c,
                                            ),
                                            k,
                                            v,
                                            subinstance,
                                            subschema,
                                        )
                                        over_max = True
                                        break
                                    if not has_max_c and matches >= min_c:
                                        break
                        if not over_max and matches < min_c:
                            if not matches:
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"{subinstance!r} does not contain items "
                                        "matching the given schema"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                            else:
                                yield _finish_kw_error(
                                    ValidationError(
                                        "Too few items match the given schema (expected at least "
                                        f"{min_c} but only {matches} matched)",
                                        validator="minContains",
                                        validator_value=min_c,
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                elif k == "uniqueItems":
                    if (
                        v
                        and isinstance(subinstance, list)
                        and not _fast_uniq_parity(subinstance, _stock_uniq)
                    ):
                        yield _finish_kw_error(
                            ValidationError(f"{subinstance!r} has non-unique elements"),
                            k,
                            v,
                            subinstance,
                            subschema,
                        )
                elif k == "allOf":
                    if clean_ra_count == 0:
                        first_ra_seq = err_seq
                    ra_seq_before = err_seq
                    apart_cands = None
                    if isinstance(subinstance, dict):
                        apart_fn = _get_allof_partition(v)
                        if apart_fn:
                            apart_cands = apart_fn(subinstance)  # type: ignore[operator]
                    arm_iter = (
                        apart_cands
                        if apart_cands is not None
                        else enumerate(v)
                    )
                    for idx, arm in arm_iter:
                        if arm is True:
                            continue
                        raw_ok_a: bool | None = None
                        if isinstance(arm, dict):
                            raw_afn = _get_loc_raw_fn(arm)
                            if raw_afn is not None:
                                try:
                                    raw_ok_a = _invoke_fn(raw_afn, subinstance)
                                except (
                                    RecursionError,
                                    ArithmeticError,
                                    ValueError,
                                    TypeError,
                                ):
                                    raw_ok_a = None
                                if raw_ok_a is True:
                                    continue
                        for err in _descend(
                            subinstance,
                            arm,
                            schema_path=idx,
                            skip_safe_check=(raw_ok_a is False),
                            known_false=(raw_ok_a is False),
                        ):
                            yield _finish_kw_error(
                                err, k, v, subinstance, subschema
                            )
                    if err_seq == ra_seq_before:
                        clean_ra_count += 1
                    else:
                        clean_ra_count = -999
                elif k == "anyOf":
                    cand_info = _get_union_cand_fn(v)
                    if cand_info and (
                        not cand_info[0] or isinstance(subinstance, dict)  # type: ignore[index]
                    ):
                        cands = cand_info[1](subinstance)  # type: ignore[index]
                        if any(_eval_bool(arm, subinstance) for _, arm in cands):
                            continue
                        all_errors = []
                        for idx, arm in enumerate(v):
                            all_errors.extend(
                                _descend(
                                    subinstance,
                                    arm,
                                    schema_path=idx,
                                    skip_safe_check=True,
                                )
                            )
                        yield _finish_kw_error(
                            ValidationError(
                                f"{subinstance!r} is not valid under any of the given schemas",
                                context=all_errors,
                            ),
                            k,
                            v,
                            subinstance,
                            subschema,
                        )
                        continue
                    fast_matched = False
                    for arm in v:
                        chk = _safe_check(arm, subinstance)
                        if chk is None:
                            break
                        if chk is True:
                            fast_matched = True
                            break
                    if not fast_matched:
                        all_errors = []
                        for idx, arm in enumerate(v):
                            if _safe_check(arm, subinstance) is True:
                                break
                            errs = list(_descend(subinstance, arm, schema_path=idx))
                            if not errs:
                                break
                            all_errors.extend(errs)
                        else:
                            yield _finish_kw_error(
                                ValidationError(
                                    f"{subinstance!r} is not valid under any of the given schemas",
                                    context=all_errors,
                                ),
                                k,
                                v,
                                subinstance,
                                subschema,
                            )
                elif k == "oneOf":
                    cand_info = _get_union_cand_fn(v)
                    if cand_info and (
                        not cand_info[0] or isinstance(subinstance, dict)  # type: ignore[index]
                    ):
                        cands = cand_info[1](subinstance)  # type: ignore[index]
                        matched = [
                            (idx, arm)
                            for idx, arm in cands
                            if _eval_bool(arm, subinstance)
                        ]
                        if len(matched) == 1:
                            continue
                        if len(matched) >= 2:
                            more_valid = [arm for _, arm in matched[1:]]
                            more_valid.append(matched[0][1])
                            reprs = ", ".join(repr(s) for s in more_valid)
                            yield _finish_kw_error(
                                ValidationError(
                                    f"{subinstance!r} is valid under each of {reprs}"
                                ),
                                k,
                                v,
                                subinstance,
                                subschema,
                            )
                            continue
                        all_errors = []
                        for idx, arm in enumerate(v):
                            all_errors.extend(
                                _descend(
                                    subinstance,
                                    arm,
                                    schema_path=idx,
                                    skip_safe_check=True,
                                )
                            )
                        yield _finish_kw_error(
                            ValidationError(
                                f"{subinstance!r} is not valid under any of the given schemas",
                                context=all_errors,
                            ),
                            k,
                            v,
                            subinstance,
                            subschema,
                        )
                        continue
                    first_valid_idx: int | None = None
                    first_valid_sub: object = None
                    prefix_det = True
                    for idx, arm in enumerate(v):
                        chk = _safe_check(arm, subinstance)
                        if chk is None:
                            prefix_det = False
                            break
                        if chk is True:
                            first_valid_idx = idx
                            first_valid_sub = arm
                            break
                    if first_valid_idx is None and not prefix_det:
                        all_errors = []
                        for idx, arm in enumerate(v):
                            if _safe_check(arm, subinstance) is True:
                                first_valid_idx = idx
                                first_valid_sub = arm
                                break
                            errs = list(_descend(subinstance, arm, schema_path=idx))
                            if not errs:
                                first_valid_idx = idx
                                first_valid_sub = arm
                                break
                            all_errors.extend(errs)
                        else:
                            yield _finish_kw_error(
                                ValidationError(
                                    f"{subinstance!r} is not valid under any of the given schemas",
                                    context=all_errors,
                                ),
                                k,
                                v,
                                subinstance,
                                subschema,
                            )
                    elif first_valid_idx is None:
                        all_errors = []
                        for idx, arm in enumerate(v):
                            all_errors.extend(
                                _descend(subinstance, arm, schema_path=idx)
                            )
                        yield _finish_kw_error(
                            ValidationError(
                                f"{subinstance!r} is not valid under any of the given schemas",
                                context=all_errors,
                            ),
                            k,
                            v,
                            subinstance,
                            subschema,
                        )
                    if first_valid_idx is not None:
                        more_valid = [
                            arm
                            for arm in v[first_valid_idx + 1 :]
                            if _eval_bool(arm, subinstance)
                        ]
                        if more_valid:
                            more_valid.append(first_valid_sub)
                            reprs = ", ".join(repr(s) for s in more_valid)
                            yield _finish_kw_error(
                                ValidationError(
                                    f"{subinstance!r} is valid under each of {reprs}"
                                ),
                                k,
                                v,
                                subinstance,
                                subschema,
                            )
                elif k == "not":
                    if _eval_bool(v, subinstance):
                        yield _finish_kw_error(
                            ValidationError(
                                f"{subinstance!r} should not be valid under {v!r}"
                            ),
                            k,
                            v,
                            subinstance,
                            subschema,
                        )
                elif k == "if":
                    if _eval_bool(v, subinstance):
                        if "then" in subschema:
                            for err in _descend(
                                subinstance, subschema["then"], schema_path="then"
                            ):
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                    elif "else" in subschema:
                        for err in _descend(
                            subinstance, subschema["else"], schema_path="else"
                        ):
                            yield _finish_kw_error(
                                err, k, v, subinstance, subschema
                            )
                elif k in ("$ref", "$dynamicRef"):
                    if clean_ra_count == 0:
                        first_ra_seq = err_seq
                    ra_seq_before_r = err_seq
                    is_dyn_r = k == "$dynamicRef"
                    tgt_r = _resolve_cached_loc_ref(subschema, v, is_dyn_r)
                    if tgt_r is not None:
                        if isinstance(tgt_r, dict):
                            is_pure_r = (
                                (not is_dyn_r)
                                and subschema.keys() <= _PURE_REF_ALLOWED_KEYS
                            ) or (
                                is_dyn_r
                                and subschema.keys()
                                <= _PURE_DYN_REF_ALLOWED_KEYS
                            )
                            if checked_false and is_pure_r:
                                for err in _descend(
                                    subinstance,
                                    tgt_r,
                                    skip_safe_check=True,
                                    known_false=True,
                                ):
                                    yield _finish_kw_error(
                                        err, k, v, subinstance, subschema
                                    )
                            else:
                                raw_ok_r: bool | None = None
                                raw_tfn = _get_loc_raw_fn(tgt_r)
                                if raw_tfn is not None:
                                    try:
                                        raw_ok_r = _invoke_fn(
                                            raw_tfn, subinstance
                                        )
                                    except (
                                        RecursionError,
                                        ArithmeticError,
                                        ValueError,
                                        TypeError,
                                    ):
                                        raw_ok_r = None
                                if raw_ok_r is not True:
                                    for err in _descend(
                                        subinstance,
                                        tgt_r,
                                        skip_safe_check=(raw_ok_r is False),
                                        known_false=(raw_ok_r is False),
                                    ):
                                        yield _finish_kw_error(
                                            err, k, v, subinstance, subschema
                                        )
                        else:
                            for err in _descend(subinstance, tgt_r):
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                    else:
                        if not evolved_box:
                            fb = _get_fb()
                            evolved_box.append(
                                fb
                                if subschema is root_schema
                                else fb.evolve(schema=subschema)
                            )
                        for err in evolved_box[0]._validate_reference(  # type: ignore[attr-defined]
                            ref=v, instance=subinstance
                        ):
                            yield _finish_kw_error(
                                err, k, v, subinstance, subschema
                            )
                    if err_seq == ra_seq_before_r:
                        clean_ra_count += 1
                    else:
                        clean_ra_count = -999
                elif k == "unevaluatedProperties":
                    if isinstance(subinstance, dict):
                        if v is True:
                            continue
                        plan_kind, plan_a, plan_b = _get_up_eval_plan(
                            subschema
                        )
                        ev_keys: set = set()
                        col_ok = False
                        if type(subinstance) is dict and plan_kind != "fallback":
                            if plan_kind == "stat_pure":
                                sk_up: frozenset = plan_a  # type: ignore[assignment]
                                if v is False and subinstance.keys() <= sk_up:
                                    continue
                                ev_keys = sk_up  # type: ignore[assignment]
                                col_ok = True
                            elif plan_kind == "stat_pat":
                                sk_up = plan_a  # type: ignore[assignment]
                                ev_keys = set(sk_up & subinstance.keys())
                                plan_b(subinstance, ev_keys)  # type: ignore[operator]
                                col_ok = True
                            elif plan_kind == "compiled":
                                if (
                                    plan_b is not None
                                    and clean_ra_count == plan_b[0]  # type: ignore[index]
                                    and err_seq == first_ra_seq
                                ):
                                    sk_all_up: frozenset = plan_b[1]  # type: ignore[index,assignment]
                                    pat_col_all_up = plan_b[2]  # type: ignore[index]
                                    if pat_col_all_up is None:
                                        if (
                                            v is False
                                            and subinstance.keys() <= sk_all_up
                                        ):
                                            continue
                                        ev_keys = sk_all_up  # type: ignore[assignment]
                                    else:
                                        ev_keys = set(
                                            sk_all_up & subinstance.keys()
                                        )
                                        pat_col_all_up(subinstance, ev_keys)  # type: ignore[operator]
                                    col_ok = True
                                else:
                                    try:
                                        plan_a(subinstance, ev_keys, set())  # type: ignore[operator]
                                        col_ok = True
                                    except (
                                        RecursionError,
                                        ArithmeticError,
                                        ValueError,
                                        TypeError,
                                    ):
                                        ev_keys = set()
                                        col_ok = _collect_eval_props_loc(
                                            subschema, subinstance, ev_keys
                                        )
                        else:
                            col_ok = _collect_eval_props_loc(
                                subschema, subinstance, ev_keys
                            )
                        if col_ok:
                            uneval_keys = []
                            for prop in subinstance:
                                if prop not in ev_keys:
                                    if v is False:
                                        uneval_keys.append(prop)
                                    elif v is not True:
                                        chk_up = _safe_check(
                                            v, subinstance[prop]
                                        )
                                        if chk_up is True:
                                            continue
                                        for _ in _descend(
                                            subinstance[prop],
                                            v,
                                            path=prop,
                                            schema_path=prop,
                                            skip_safe_check=(chk_up is False),
                                            known_false=(chk_up is False),
                                        ):
                                            uneval_keys.append(prop)
                            if uneval_keys:
                                if v is False:
                                    msg_up = (
                                        "Unevaluated properties are not allowed (%s %s unexpected)"
                                        % _stock_extras_msg(
                                            sorted(uneval_keys, key=str)
                                        )
                                    )
                                else:
                                    msg_up = (
                                        "Unevaluated properties are not valid under the given schema (%s %s unevaluated and invalid)"
                                        % _stock_extras_msg(uneval_keys)
                                    )
                                yield _finish_kw_error(
                                    ValidationError(msg_up),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                        else:
                            if not evolved_box:
                                fb = _get_fb()
                                evolved_box.append(
                                    fb
                                    if subschema is root_schema
                                    else fb.evolve(schema=subschema)
                                )
                            for err in vfn(evolved_box[0], v, subinstance, subschema) or ():
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                elif k == "unevaluatedItems":
                    if isinstance(subinstance, list):
                        ev_idxs: set[int] = set()
                        if _collect_eval_items_loc(subschema, subinstance, ev_idxs):
                            if len(ev_idxs) < len(subinstance):
                                uneval_items = [
                                    item
                                    for idx, item in enumerate(subinstance)
                                    if idx not in ev_idxs
                                ]
                                if uneval_items:
                                    yield _finish_kw_error(
                                        ValidationError(
                                            "Unevaluated items are not allowed (%s %s unexpected)"
                                            % _stock_extras_msg(uneval_items)
                                        ),
                                        k,
                                        v,
                                        subinstance,
                                        subschema,
                                    )
                        else:
                            if not evolved_box:
                                fb = _get_fb()
                                evolved_box.append(
                                    fb
                                    if subschema is root_schema
                                    else fb.evolve(schema=subschema)
                                )
                            for err in vfn(evolved_box[0], v, subinstance, subschema) or ():
                                yield _finish_kw_error(
                                    err, k, v, subinstance, subschema
                                )
                elif k == "enum":
                    if isinstance(v, list):
                        vid = id(v)
                        einfo = enum_info_cache.get(vid)
                        if einfo is None:
                            efn, pure_json = _compile_enum_matcher_info(v)
                            einfo = [efn, None, pure_json]
                            enum_info_cache[vid] = einfo
                        matched_enum: bool | None = None
                        try:
                            matched_enum = bool(einfo[0](subinstance))  # type: ignore[operator]
                        except (
                            RecursionError,
                            ArithmeticError,
                            ValueError,
                            TypeError,
                        ):
                            matched_enum = None
                        if matched_enum is True:
                            continue
                        if matched_enum is False and einfo[2]:
                            tsub = type(subinstance)
                            can_direct_msg = tsub in _SCALAR_JSON_TYPES_SET
                            if not can_direct_msg and (
                                tsub is dict or tsub is list
                            ):
                                try:
                                    _strict_uniq_key(subinstance)
                                    can_direct_msg = True
                                except _UniqBailout:
                                    can_direct_msg = False
                            if can_direct_msg:
                                if einfo[1] is None:
                                    einfo[1] = repr(v)
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"{subinstance!r} is not one of {einfo[1]}"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                                continue
                    for err in vfn(direct_stub, v, subinstance, subschema) or ():
                        yield _finish_kw_error(err, k, v, subinstance, subschema)
                elif k == "required":
                    if isinstance(subinstance, dict) and isinstance(v, list):
                        if (
                            type(subinstance) is dict
                            and len(v) >= 4
                            and all(isinstance(rk, str) for rk in v)
                        ):
                            vid = id(v)
                            rfs = req_set_cache.get(vid)
                            if rfs is None:
                                rfs = frozenset(v)
                                req_set_cache[vid] = rfs
                            if rfs <= subinstance.keys():
                                continue
                        for req_prop in v:
                            if req_prop not in subinstance:
                                yield _finish_kw_error(
                                    ValidationError(
                                        f"{req_prop!r} is a required property"
                                    ),
                                    k,
                                    v,
                                    subinstance,
                                    subschema,
                                )
                    elif not isinstance(subinstance, dict):
                        continue
                    else:
                        for err in vfn(direct_stub, v, subinstance, subschema) or ():
                            yield _finish_kw_error(
                                err, k, v, subinstance, subschema
                            )
                elif k == "dependentRequired":
                    if isinstance(subinstance, dict) and isinstance(v, dict):
                        if (
                            type(subinstance) is dict
                            and len(v) >= 8
                            and len(subinstance) < (len(v) >> 1)
                        ):
                            vid = id(v)
                            dr_map = dep_req_map_cache.get(vid)
                            if dr_map is None:
                                dr_map = {
                                    prop: (idx, prop, tuple(deps))
                                    for idx, (prop, deps) in enumerate(
                                        v.items()
                                    )
                                    if deps
                                }
                                dep_req_map_cache[vid] = dr_map
                            hits_dr = [
                                dr_map[p] for p in subinstance if p in dr_map
                            ]
                            if len(hits_dr) > 1:
                                hits_dr.sort(key=lambda item: item[0])
                            for _, prop, deps in hits_dr:
                                if prop not in subinstance:
                                    continue
                                for each in deps:
                                    if each not in subinstance:
                                        yield _finish_kw_error(
                                            ValidationError(
                                                f"{each!r} is a dependency of {prop!r}"
                                            ),
                                            k,
                                            v,
                                            subinstance,
                                            subschema,
                                        )
                        else:
                            for prop, deps in v.items():
                                if prop not in subinstance:
                                    continue
                                for each in deps:
                                    if each not in subinstance:
                                        yield _finish_kw_error(
                                            ValidationError(
                                                f"{each!r} is a dependency of {prop!r}"
                                            ),
                                            k,
                                            v,
                                            subinstance,
                                            subschema,
                                        )
                    elif not isinstance(subinstance, dict):
                        continue
                    else:
                        for err in vfn(direct_stub, v, subinstance, subschema) or ():
                            yield _finish_kw_error(
                                err, k, v, subinstance, subschema
                            )
                elif k == "type":
                    if isinstance(v, str):
                        tsub_t = type(subinstance)
                        if (
                            (v == "object" and isinstance(subinstance, dict))
                            or (v == "string" and isinstance(subinstance, str))
                            or (v == "array" and isinstance(subinstance, list))
                            or (v == "integer" and tsub_t is int)
                            or (
                                v == "number"
                                and (tsub_t is int or tsub_t is float)
                            )
                            or (v == "boolean" and tsub_t is bool)
                            or (v == "null" and subinstance is None)
                        ):
                            continue
                    for err in vfn(direct_stub, v, subinstance, subschema) or ():
                        yield _finish_kw_error(err, k, v, subinstance, subschema)
                elif k in _LOCALIZER_DIRECT_FALLBACK_KEYS:
                    for err in vfn(direct_stub, v, subinstance, subschema) or ():
                        yield _finish_kw_error(err, k, v, subinstance, subschema)
                else:
                    if not evolved_box:
                        fb = _get_fb()
                        evolved_box.append(
                            fb
                            if subschema is root_schema
                            else fb.evolve(schema=subschema)
                        )
                    for err in vfn(evolved_box[0], v, subinstance, subschema) or ():
                        yield _finish_kw_error(err, k, v, subinstance, subschema)

        def _collect_eval_props_loc(
            s_node: object,
            inst_d: dict,
            out_k: set,
            done_nodes: set[int] | None = None,
        ) -> bool:
            if isinstance(s_node, bool):
                return True
            if not isinstance(s_node, dict):
                return False
            if s_node is not root_schema and _has_subresource_bailout(s_node):
                return False
            snid = id(s_node)
            if done_nodes is not None and snid in done_nodes:
                return True
            if done_nodes is None:
                done_nodes = set()
            for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
                if rk in s_node:
                    rtgt = _resolve_cached_loc_ref(s_node, s_node[rk], is_dyn)
                    if rtgt is None or not _collect_eval_props_loc(
                        rtgt, inst_d, out_k, done_nodes
                    ):
                        return False
            pm_l = s_node.get("properties")
            if isinstance(pm_l, dict):
                if type(inst_d) is dict:
                    out_k.update(pm_l.keys() & inst_d.keys())
                else:
                    out_k.update(pm_l.keys() & set(inst_d.keys()))
            for kw_l in ("additionalProperties", "unevaluatedProperties"):
                sub_l = s_node.get(kw_l)
                if sub_l is not None and sub_l is not False:
                    if sub_l is True:
                        if type(inst_d) is dict:
                            out_k.update(inst_d)
                        else:
                            out_k.update(mk for mk, _ in inst_d.items())
                    else:
                        for mk, mv in inst_d.items():
                            if _eval_bool(sub_l, mv):
                                out_k.add(mk)
            patm_l = s_node.get("patternProperties")
            if isinstance(patm_l, dict) and patm_l:
                up_pcol = _get_up_pat_collector(patm_l)
                if up_pcol is False:
                    return False
                up_pcol(inst_d, out_k)  # type: ignore[operator]
            ds_l = s_node.get("dependentSchemas")
            if isinstance(ds_l, dict):
                for dk, dv in ds_l.items():
                    if dk in inst_d and not _collect_eval_props_loc(
                        dv, inst_d, out_k, done_nodes
                    ):
                        return False
            aof_l = s_node.get("allOf")
            if isinstance(aof_l, list):
                apart_l = (
                    _get_allof_partition(aof_l)
                    if type(inst_d) is dict
                    else False
                )
                if apart_l:
                    for _, arm_l in apart_l(inst_d):  # type: ignore[operator]
                        if _eval_bool(
                            arm_l, inst_d
                        ) and not _collect_eval_props_loc(
                            arm_l, inst_d, out_k, done_nodes
                        ):
                            return False
                else:
                    for arm_l in aof_l:
                        if _eval_bool(
                            arm_l, inst_d
                        ) and not _collect_eval_props_loc(
                            arm_l, inst_d, out_k, done_nodes
                        ):
                            return False
            for comb_l in ("oneOf", "anyOf"):
                arms_l = s_node.get(comb_l)
                if isinstance(arms_l, list):
                    cand_l = (
                        _get_union_cand_fn(arms_l)
                        if type(inst_d) is dict
                        else False
                    )
                    if cand_l:
                        for _, arm_l in cand_l[1](inst_d):  # type: ignore[index]
                            if _eval_bool(
                                arm_l, inst_d
                            ) and not _collect_eval_props_loc(
                                arm_l, inst_d, out_k, done_nodes
                            ):
                                return False
                    else:
                        for arm_l in arms_l:
                            if _eval_bool(
                                arm_l, inst_d
                            ) and not _collect_eval_props_loc(
                                arm_l, inst_d, out_k, done_nodes
                            ):
                                return False
            if "if" in s_node:
                if _eval_bool(s_node["if"], inst_d):
                    if not _collect_eval_props_loc(
                        s_node["if"], inst_d, out_k, done_nodes
                    ):
                        return False
                    if "then" in s_node and not _collect_eval_props_loc(
                        s_node["then"], inst_d, out_k, done_nodes
                    ):
                        return False
                elif "else" in s_node and not _collect_eval_props_loc(
                    s_node["else"], inst_d, out_k, done_nodes
                ):
                    return False
            done_nodes.add(snid)
            return True

        def _collect_eval_items_loc(
            s_node: object,
            inst_a: list,
            out_i: set[int],
            done_nodes: set[int] | None = None,
        ) -> bool:
            if isinstance(s_node, bool):
                return True
            if not isinstance(s_node, dict):
                return False
            if s_node is not root_schema and _has_subresource_bailout(s_node):
                return False
            snid = id(s_node)
            if done_nodes is not None and snid in done_nodes:
                return True
            if done_nodes is None:
                done_nodes = set()
            if (
                "items" in s_node
                and "$ref" not in s_node
                and "$dynamicRef" not in s_node
            ):
                out_i.update(range(len(inst_a)))
                done_nodes.add(snid)
                return True
            for rk, is_dyn in (("$ref", False), ("$dynamicRef", True)):
                if rk in s_node:
                    rtgt = _resolve_cached_loc_ref(s_node, s_node[rk], is_dyn)
                    if rtgt is None or not _collect_eval_items_loc(
                        rtgt, inst_a, out_i, done_nodes
                    ):
                        return False
            if "items" in s_node:
                out_i.update(range(len(inst_a)))
            if "prefixItems" in s_node and isinstance(s_node["prefixItems"], list):
                out_i.update(
                    range(min(len(s_node["prefixItems"]), len(inst_a)))
                )
            if "if" in s_node:
                if _eval_bool(s_node["if"], inst_a):
                    if not _collect_eval_items_loc(
                        s_node["if"], inst_a, out_i, done_nodes
                    ):
                        return False
                    if "then" in s_node and not _collect_eval_items_loc(
                        s_node["then"], inst_a, out_i, done_nodes
                    ):
                        return False
                elif "else" in s_node and not _collect_eval_items_loc(
                    s_node["else"], inst_a, out_i, done_nodes
                ):
                    return False
            for kw_i in ("contains", "unevaluatedItems"):
                if kw_i in s_node and s_node[kw_i] is not False:
                    sub_i = s_node[kw_i]
                    for idx_i, el_i in enumerate(inst_a):
                        if _eval_bool(sub_i, el_i):
                            out_i.add(idx_i)
            for comb_i in ("allOf", "oneOf", "anyOf"):
                arms_i = s_node.get(comb_i)
                if isinstance(arms_i, list):
                    for arm_i in arms_i:
                        if _eval_bool(
                            arm_i, inst_a
                        ) and not _collect_eval_items_loc(
                            arm_i, inst_a, out_i, done_nodes
                        ):
                            return False
            done_nodes.add(snid)
            return True

        if loc_tls.active:
            prev_c = loc_tls.current_cache
            prev_fi = loc_tls.current_fail_idx
            local_c: dict[tuple[int, int], tuple[object, bool]] = {}
            local_fi: dict[tuple[int, int], tuple[object, int]] = {}
            loc_tls.current_cache = local_c
            loc_tls.current_fail_idx = local_fi
            own_tls = False
        else:
            prev_c = None
            prev_fi = None
            loc_tls.active = True
            local_c = loc_tls.cache
            local_fi = loc_tls.fail_idx
            local_c.clear()
            local_fi.clear()
            loc_tls.current_cache = local_c
            loc_tls.current_fail_idx = local_fi
            own_tls = True

        own_memo = False
        prev_m_cells = None
        prev_m_gen = 0
        local_m_cells: list[list[object]] | None = None
        if n_memo_cells > 0:
            if memo_tls.active:
                prev_m_cells = memo_tls.cells
                prev_m_gen = memo_tls.cur_gen
                local_m_cells = [
                    [0, 0, False, None] for _ in range(n_memo_cells)
                ]
                mg = memo_tls.gen + 1
                memo_tls.gen = mg
                memo_tls.cur_gen = mg
                memo_tls.cells = local_m_cells
            else:
                local_m_cells = memo_tls.pool
                if local_m_cells is None:
                    local_m_cells = [
                        [0, 0, False, None] for _ in range(n_memo_cells)
                    ]
                    memo_tls.pool = local_m_cells
                mg = memo_tls.gen + 1
                memo_tls.gen = mg
                memo_tls.cur_gen = mg
                memo_tls.active = True
                memo_tls.cells = local_m_cells
                own_memo = True

        try:
            for top_err in _iter_dict_errors(instance, root_schema):
                local_c.clear()
                local_fi.clear()
                loc_tls.current_cache = prev_c
                loc_tls.current_fail_idx = prev_fi
                if own_tls:
                    loc_tls.active = False
                if n_memo_cells > 0:
                    memo_tls.cells = prev_m_cells
                    memo_tls.cur_gen = prev_m_gen
                    if own_memo:
                        memo_tls.active = False
                yield top_err
                if own_tls:
                    if loc_tls.active:
                        prev_c = loc_tls.current_cache
                        prev_fi = loc_tls.current_fail_idx
                        local_c = {}
                        local_fi = {}
                        own_tls = False
                    else:
                        loc_tls.active = True
                loc_tls.current_cache = local_c
                loc_tls.current_fail_idx = local_fi
                if n_memo_cells > 0:
                    if own_memo:
                        if memo_tls.active:
                            prev_m_cells = memo_tls.cells
                            prev_m_gen = memo_tls.cur_gen
                            local_m_cells = [
                                [0, 0, False, None] for _ in range(n_memo_cells)
                            ]
                            own_memo = False
                        else:
                            memo_tls.active = True
                    mg2 = memo_tls.gen + 1
                    memo_tls.gen = mg2
                    memo_tls.cur_gen = mg2
                    memo_tls.cells = local_m_cells
        finally:
            local_c.clear()
            local_fi.clear()
            if own_tls:
                loc_tls.current_cache = None
                loc_tls.current_fail_idx = None
                loc_tls.active = False
            else:
                loc_tls.current_cache = prev_c
                loc_tls.current_fail_idx = prev_fi
            if n_memo_cells > 0:
                if own_memo:
                    memo_tls.cells = None
                    memo_tls.active = False
                else:
                    memo_tls.cells = prev_m_cells
                    memo_tls.cur_gen = prev_m_gen

    return _localize_errors


def _schemas_equal_exact_order(one: object, two: object) -> bool:
    if one is two:
        return True
    t1, t2 = type(one), type(two)
    if t1 is not t2:
        return False
    if t1 is dict or t1 is OrderedDict:
        if len(one) != len(two):  # type: ignore[arg-type]
            return False
        for (k1, v1), (k2, v2) in zip(one.items(), two.items()):  # type: ignore[union-attr]
            if k1 != k2 or not _schemas_equal_exact_order(v1, v2):
                return False
        return True
    if t1 is list:
        return len(one) == len(two) and all(  # type: ignore[arg-type]
            _schemas_equal_exact_order(x, y) for x, y in zip(one, two)  # type: ignore[arg-type]
        )
    if t1 is float and math.isnan(one):  # type: ignore[arg-type]
        return math.isnan(two)  # type: ignore[arg-type]
    try:
        return bool(one == two)
    except Exception:
        return False


def _compile_schema_localizer(
    root_schema: object, get_fallback, *, _prevalidated: bool = False
):
    """Compile or fetch cached weak-keyed error localizer matching stock Draft202012Validator."""
    if not isinstance(root_schema, dict):
        return None
    if root_schema.get("$schema") not in (
        None,
        "https://json-schema.org/draft/2020-12/schema",
        "https://json-schema.org/draft/2020-12/schema#",
    ):
        return None
    if (
        "$vocabulary" in root_schema
        or "$recursiveAnchor" in root_schema
        or "$recursiveRef" in root_schema
    ):
        return None

    v_inst = getattr(get_fallback, "__self__", None)
    fast_fn = getattr(v_inst, "_fast_fn", None) if v_inst is not None else None
    can_cache = (
        callable(fast_fn) and fast_fn not in _SHARED_MODULE_VALIDATOR_FNS
    )
    skip_wide_chk = False
    if can_cache:
        try:
            with _LOCALIZER_CACHE_LOCK:
                hit = _COMPILED_LOCALIZER_CACHE.get(fast_fn)
                if (
                    hit is None
                    and _prevalidated
                    and root_schema is getattr(v_inst, "schema", None)
                    and fast_fn in _VERIFIED_NO_REF_WIDE_CLOSURES
                ):
                    skip_wide_chk = True
        except TypeError:
            can_cache = False
            hit = None
        if hit is not None:
            cached_schema, cached_core_loc = hit
            if root_schema is cached_schema or _schemas_equal_exact_order(
                root_schema, cached_schema
            ):
                if cached_core_loc is None:
                    return None
                return lambda instance, _cl=cached_core_loc, _gf=get_fallback: _cl(
                    instance, _gf
                )

    core_loc = _build_schema_localizer_core(
        root_schema,
        _prevalidated=_prevalidated,
        _skip_wide_subtree_check=skip_wide_chk,
    )
    if can_cache:
        try:
            with _LOCALIZER_CACHE_LOCK:
                if fast_fn not in _COMPILED_LOCALIZER_CACHE:
                    _COMPILED_LOCALIZER_CACHE[fast_fn] = (
                        root_schema,
                        core_loc,
                    )
        except TypeError:
            pass
    if core_loc is None:
        return None
    return lambda instance, _cl=core_loc, _gf=get_fallback: _cl(instance, _gf)


def _x_subtree_has_anchor_or_id(node: object) -> bool:
    if isinstance(node, dict):
        if (
            "$anchor" in node
            or "$dynamicAnchor" in node
            or "$recursiveAnchor" in node
            or "$id" in node
            or "$vocabulary" in node
        ):
            return True
        return any(_x_subtree_has_anchor_or_id(v) for v in node.values())
    if isinstance(node, list):
        return any(_x_subtree_has_anchor_or_id(el) for el in node)
    return False


def _can_safely_strip_x_metadata(schema: object) -> bool:
    has_x = False
    has_unsafe_ref = False

    def _scan(node: object) -> bool:
        nonlocal has_x, has_unsafe_ref
        if isinstance(node, dict):
            if "$vocabulary" in node:
                return False
            for k, v in node.items():
                if not isinstance(k, str):
                    continue
                if k.startswith("x-"):
                    has_x = True
                    if _x_subtree_has_anchor_or_id(v):
                        return False
                    continue
                if k in ("$ref", "$dynamicRef", "$recursiveRef"):
                    if not isinstance(v, str) or (
                        v != "#"
                        and not (
                            v.startswith("#/$defs/")
                            and "/" not in v[8:]
                            and "%" not in v[8:]
                        )
                    ):
                        has_unsafe_ref = True
                    continue
                if k in ("const", "enum", "default", "examples"):
                    continue
                if (
                    k
                    in (
                        "properties",
                        "$defs",
                        "definitions",
                        "dependencies",
                        "patternProperties",
                        "dependentSchemas",
                        "dependentRequired",
                    )
                    and isinstance(v, dict)
                ):
                    for mv in v.values():
                        if isinstance(mv, (dict, list)) and not _scan(mv):
                            return False
                elif isinstance(v, (dict, list)):
                    if not _scan(v):
                        return False
            return not (has_x and has_unsafe_ref)
        if isinstance(node, list):
            for el in node:
                if isinstance(el, (dict, list)) and not _scan(el):
                    return False
            return not (has_x and has_unsafe_ref)
        return True

    return _scan(schema)


def _strip_x_metadata_inner(node: object) -> object:
    if isinstance(node, dict):
        if "$vocabulary" in node:
            return node
        changed = False
        out: dict[object, object] = {}
        for k, v in node.items():
            if isinstance(k, str) and k.startswith("x-"):
                changed = True
                continue
            if k in ("const", "enum", "default", "examples"):
                nv = v
            elif k in (
                "properties",
                "$defs",
                "definitions",
                "dependencies",
                "patternProperties",
                "dependentSchemas",
                "dependentRequired",
            ) and isinstance(v, dict):
                sub_c = False
                sub_o: dict[object, object] = {}
                for mk, mv in v.items():
                    nmv = _strip_x_metadata_inner(mv)
                    if nmv is not mv:
                        sub_c = True
                    sub_o[mk] = nmv
                nv = sub_o if sub_c else v
            else:
                nv = _strip_x_metadata_inner(v)
            if nv is not v:
                changed = True
            out[k] = nv
        return out if changed else node
    if isinstance(node, list):
        changed = False
        out_l: list[object] = []
        for el in node:
            nel = _strip_x_metadata_inner(el)
            if nel is not el:
                changed = True
            out_l.append(nel)
        return out_l if changed else node
    return node


def _strip_x_metadata(node: object) -> object:
    if not _can_safely_strip_x_metadata(node):
        return node
    return _strip_x_metadata_inner(node)


def _has_multi_pattern_properties(node: object) -> bool:
    if isinstance(node, dict):
        patm = node.get("patternProperties")
        if isinstance(patm, dict) and len(patm) >= 2:
            return True
        for k, v in node.items():
            if k in ("properties", "$defs", "dependentSchemas", "patternProperties") and isinstance(
                v, dict
            ):
                for sv in v.values():
                    if _has_multi_pattern_properties(sv):
                        return True
            elif isinstance(v, (dict, list)) and _has_multi_pattern_properties(v):
                return True
    elif isinstance(node, list):
        for el in node:
            if _has_multi_pattern_properties(el):
                return True
    return False


def _compute_validation_schema_digest(
    schema: object, raw_digest: str | None = None
) -> str | None:
    cm = _active_core()
    if raw_digest is not None:
        cached = cm._lru_get(
            cm._RAW_TO_VALIDATION_SCHEMA_DIGESTS, raw_digest, _UNCOMPILED
        )
        if cached is not _UNCOMPILED:
            return cached  # type: ignore[return-value]
    strip_fn = (
        cm._strip_x_metadata
        if cm._strip_x_metadata is not cm._DEFAULT_STRIP_X_METADATA
        else _strip_x_metadata
    )
    try:
        stripped = strip_fn(schema)
        canonical = json.dumps(
            stripped,
            sort_keys=not _has_multi_pattern_properties(stripped),
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None
    digest = hashlib.sha256(canonical).hexdigest()
    if raw_digest is not None:
        cm._lru_put(
            cm._RAW_TO_VALIDATION_SCHEMA_DIGESTS,
            raw_digest,
            digest,
            cm._MAX_PASSED_SCHEMA_DIGESTS,
        )
    return digest


_validation_schema_digest = _compute_validation_schema_digest
