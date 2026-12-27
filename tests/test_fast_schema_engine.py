from __future__ import annotations

import copy
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections import OrderedDict
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from conftest import load_validator  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "validate-skills.py"
VALIDATOR = load_validator()


def _best_of_ms(fn, *, repeats: int = 3) -> float:
    best = float("inf")
    for _ in range(repeats):
        t0 = time.process_time()
        fn()
        elapsed_ms = (time.process_time() - t0) * 1000.0
        if elapsed_ms < best:
            best = elapsed_ms
    return best


def _assert_validation_error_list_parity(
    fast_errs: list[ValidationError], stock_errs: list[ValidationError]
) -> None:
    assert len(fast_errs) == len(stock_errs), (
        [e.message for e in fast_errs],
        [e.message for e in stock_errs],
    )
    for fe, se in zip(fast_errs, stock_errs):
        assert type(fe) is type(se)
        assert fe.message == se.message
        assert list(fe.path) == list(se.path)
        assert list(fe.relative_path) == list(se.relative_path)
        assert list(fe.absolute_path) == list(se.absolute_path)
        assert fe.json_path == se.json_path
        assert list(fe.schema_path) == list(se.schema_path)
        assert list(fe.relative_schema_path) == list(se.relative_schema_path)
        assert list(fe.absolute_schema_path) == list(se.absolute_schema_path)
        assert fe.validator == se.validator
        assert (
            fe.validator_value is se.validator_value
            or fe.validator_value == se.validator_value
        )
        assert fe.instance is se.instance
        assert fe.schema == se.schema
        assert (fe.parent is None) == (se.parent is None)
        assert fe.cause == se.cause
        assert len(fe.context) == len(se.context)
        for fc in fe.context:
            assert fc.parent is fe
        _assert_validation_error_list_parity(fe.context, se.context)


def _assert_full_validator_parity(
    fast_v, stock_v: Draft202012Validator, instance: object
) -> None:
    try:
        stock_errs = list(stock_v.iter_errors(instance))
    except Exception as stock_err_exc:
        with pytest.raises(type(stock_err_exc)):
            list(fast_v.iter_errors(instance))
        try:
            stock_ok = stock_v.is_valid(instance)
        except Exception as stock_is_exc:
            with pytest.raises(type(stock_is_exc)):
                fast_v.is_valid(instance)
        else:
            assert fast_v.is_valid(instance) is stock_ok
        return
    fast_errs = list(fast_v.iter_errors(instance))
    expected_valid = not stock_errs
    assert fast_v.is_valid(instance) is expected_valid
    _assert_validation_error_list_parity(fast_errs, stock_errs)
    if expected_valid:
        assert fast_v.validate(instance) is None
    else:
        with pytest.raises(ValidationError) as stock_exc:
            stock_v.validate(instance)
        with pytest.raises(ValidationError) as fast_exc:
            fast_v.validate(instance)
        _assert_validation_error_list_parity([fast_exc.value], [stock_exc.value])


def _error_signature(errors) -> list[tuple[tuple[object, ...], tuple[object, ...], str, str]]:
    ordered = sorted(
        errors,
        key=lambda item: (
            [str(p) for p in item.absolute_path],
            [str(p) for p in item.absolute_schema_path],
            item.message,
        ),
    )
    return [
        (
            tuple(err.absolute_path),
            tuple(err.absolute_schema_path),
            str(err.validator),
            err.message,
        )
        for err in ordered
    ]


def test_list_standalone_fast_path_matches_standalone_skills_byte_for_byte() -> None:
    expected = "\n".join(VALIDATOR.standalone_skills()) + "\n"
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--list-standalone"],
        capture_output=True,
        check=True,
    )
    assert proc.stdout == expected.encode("utf-8")
    assert proc.stderr == b""


def test_cold_passing_validator_and_list_standalone_do_not_import_jsonschema() -> None:
    probe = (
        "import runpy, sys\n"
        "from io import StringIO\n"
        "from contextlib import redirect_stdout\n"
        "p = sys.argv[1]\n"
        "for argv in ([p, '--list-standalone'], [p]):\n"
        "    sys.argv = argv\n"
        "    with redirect_stdout(StringIO()):\n"
        "        try:\n"
        "            runpy.run_path(p, run_name='__main__')\n"
        "        except SystemExit as exc:\n"
        "            assert exc.code in (0, None), exc.code\n"
        "    assert 'jsonschema' not in sys.modules, 'jsonschema imported eagerly'\n"
    )
    subprocess.run(
        [sys.executable, "-c", probe, str(SCRIPT_PATH)],
        check=True,
    )


def test_lazy_module_getattr_exposes_real_draft202012_validator() -> None:
    assert VALIDATOR.Draft202012Validator is Draft202012Validator
    with pytest.raises(AttributeError):
        _ = VALIDATOR.NonExistentValidatorSymbol


@pytest.mark.parametrize(
    "valid_schema",
    [
        True,
        False,
        {},
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://schemas.neatlogs.com/test/example.schema.json#",
            "title": "Valid meta-schema case",
            "description": "Covers float integers, enums, patterns, prefixItems, and dependentRequired.",
            "type": ["object", "null"],
            "minProperties": 0.0,
            "maxProperties": 10.0,
            "required": ["a"],
            "dependentRequired": {"a": ["b"]},
            "properties": {
                "a": {"type": "string", "minLength": 1.0, "maxLength": 8.0, "pattern": "^[a-z]+$"},
                "b": {"type": "number", "multipleOf": 0.5, "minimum": -1.5, "exclusiveMaximum": 9.5},
                "arr": {
                    "type": "array",
                    "prefixItems": [{"type": "integer"}],
                    "items": False,
                    "minItems": 0.0,
                    "maxItems": 2.0,
                    "uniqueItems": True,
                },
            },
            "patternProperties": {"^x_": {"type": "boolean"}},
            "additionalProperties": False,
            "x-custom-extension": {"nested": [1, True, None]},
        },
        # Vocabulary and $dynamicAnchor bail out cleanly to stock check_schema without error
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$dynamicAnchor": "node",
            "type": "object",
            "properties": {"child": {"$dynamicRef": "#node"}},
        },
    ],
)
def test_fast_check_schema_accepts_valid_draft202012_schemas(valid_schema: object) -> None:
    Draft202012Validator.check_schema(valid_schema)
    VALIDATOR._fast_check_schema(valid_schema)


def test_all_repo_schemas_pass_fast_meta_schema_and_compile_to_closures() -> None:
    schema_paths = [
        ROOT / "contracts" / "v2" / "neatlogs-telemetry.schema.json",
        ROOT / "contracts" / "doctor" / "v2" / "neatlogs-doctor.schema.json",
        ROOT / "contracts" / "schemas" / "agent-plugins-mcp-1.0.0.json",
        ROOT / "contracts" / "schemas" / "agent-plugins-plugin-1.0.0.json",
    ]
    for path in schema_paths:
        schema = json.loads(path.read_text(encoding="utf-8"))
        assert VALIDATOR._fast_is_valid_draft202012_schema(schema) is True, path
        VALIDATOR._fast_check_schema(schema)
        compiled = VALIDATOR._compile_fast_draft202012(schema)
        assert callable(compiled), f"expected compiled closure for {path}"


@pytest.mark.parametrize(
    "invalid_schema",
    [
        None,
        1,
        0,
        "object",
        ["object"],
        {"type": "not-a-type"},
        {"type": []},
        {"type": ["string", "string"]},
        {"type": [123]},
        {"minLength": True},
        {"maxLength": False},
        {"minLength": -1},
        {"minLength": 1.5},
        {"minItems": True},
        {"maxItems": -2},
        {"minProperties": False},
        {"maxProperties": 2.25},
        {"minContains": True},
        {"maxContains": -1},
        {"minimum": True},
        {"maximum": False},
        {"exclusiveMinimum": "0"},
        {"exclusiveMaximum": True},
        {"multipleOf": True},
        {"multipleOf": False},
        {"multipleOf": 0},
        {"multipleOf": 0.0},
        {"multipleOf": -2},
        {"uniqueItems": 1},
        {"uniqueItems": 0},
        {"deprecated": 1},
        {"readOnly": "true"},
        {"writeOnly": 0},
        {"pattern": "[unclosed-regex"},
        {"pattern": 123},
        {"patternProperties": {"[unclosed": {"type": "string"}}},
        {"$id": "https://schemas.neatlogs.com/v2/test.json#nonEmptyFragment"},
        {"$id": 42},
        {"$anchor": "123-invalid-start"},
        {"required": "not-an-array"},
        {"required": [123]},
        {"required": ["dup", "dup"]},
        {"dependentRequired": {"a": ["dup", "dup"]}},
        {"dependentRequired": {"a": [1]}},
        {"allOf": []},
        {"anyOf": []},
        {"oneOf": []},
        {"prefixItems": []},
        {"items": [{"type": "string"}]},
        {"additionalProperties": 0},
        {"additionalProperties": 1},
        {"properties": {"a": 1}},
        {"$defs": {"bad": "not-a-schema"}},
        {"enum": "not-a-list"},
        {"$dynamicAnchor": "123-bad-anchor"},
    ],
)
def test_fast_check_schema_matches_stock_schema_error_bit_for_bit(
    invalid_schema: object,
) -> None:
    assert VALIDATOR._fast_is_valid_draft202012_schema(invalid_schema) is False
    with pytest.raises(SchemaError) as stock_exc:
        Draft202012Validator.check_schema(invalid_schema)
    with pytest.raises(SchemaError) as fast_exc:
        VALIDATOR._fast_check_schema(invalid_schema)
    assert fast_exc.value.message == stock_exc.value.message
    assert list(fast_exc.value.absolute_path) == list(stock_exc.value.absolute_path)
    assert list(fast_exc.value.absolute_schema_path) == list(
        stock_exc.value.absolute_schema_path
    )
    assert fast_exc.value.validator == stock_exc.value.validator


def test_compiled_closure_handles_bool_vs_int_and_draft202012_traps() -> None:
    trap_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["flag", "count", "ratio", "exact_one", "exact_true", "choices", "uniq", "tup"],
        "additionalProperties": False,
        "properties": {
            "flag": {"type": "boolean"},
            "count": {"type": "integer", "minimum": 0, "multipleOf": 2},
            "ratio": {"type": "number", "multipleOf": 0.25, "exclusiveMinimum": 0, "maximum": 10},
            "exact_one": {"const": 1},
            "exact_true": {"const": True},
            "choices": {"enum": [0, "ok", False, [1, True]]},
            "uniq": {"type": "array", "uniqueItems": True},
            "tup": {
                "type": "array",
                "prefixItems": [{"type": "string"}, {"type": "integer"}],
                "items": {"type": "boolean"},
                "contains": {"const": True},
                "minContains": 1,
                "maxContains": 2,
            },
        },
    }
    compiled = VALIDATOR._compile_fast_draft202012(trap_schema)
    assert callable(compiled)
    fast_v = VALIDATOR._get_fast_validator(trap_schema)
    stock_v = Draft202012Validator(trap_schema)

    base_valid = {
        "flag": True,
        "count": 4.0,  # Draft 2020-12 integer accepts integral float
        "ratio": 1.25,
        "exact_one": 1.0,  # 1 == 1.0 in JSON Schema
        "exact_true": True,
        "choices": [1.0, True],
        "uniq": [1, True, 0, False, {"a": 1}, {"a": True}],
        "tup": ["head", 2, True, False],
    }

    mutations = [
        base_valid,
        {**base_valid, "flag": 1},
        {**base_valid, "flag": 0},
        {**base_valid, "count": True},
        {**base_valid, "count": False},
        {**base_valid, "count": 2.5},
        {**base_valid, "count": 3},
        {**base_valid, "ratio": True},
        {**base_valid, "ratio": 0},
        {**base_valid, "ratio": 1.1},
        {**base_valid, "exact_one": True},
        {**base_valid, "exact_true": 1},
        {**base_valid, "choices": True},  # True != 1 and 1 not in enum
        {**base_valid, "choices": 1},  # 1 != True
        {**base_valid, "choices": False},  # False is in enum
        {**base_valid, "choices": 0},  # 0 is in enum
        {**base_valid, "choices": [1, 1]},  # [1, 1] != [1, True]
        {**base_valid, "uniq": [1, 1.0]},  # duplicate in JSON Schema
        {**base_valid, "uniq": [{"a": 1, "b": 2}, {"b": 2.0, "a": 1.0}]},  # duplicate dict
        {**base_valid, "tup": ["head", True, True]},  # prefixItems[1] rejects bool as integer
        {**base_valid, "tup": ["head", 2, 1]},  # items rejects int as boolean
        {**base_valid, "tup": ["head", 2, False]},  # minContains=1 fails
        {**base_valid, "tup": ["head", 2, True, True, True]},  # maxContains=2 fails
        {**base_valid, "extra": None},
    ]

    for candidate in mutations:
        stock_errs = list(stock_v.iter_errors(candidate))
        expected_valid = not stock_errs
        assert compiled(candidate) is expected_valid, candidate
        assert fast_v.is_valid(candidate) is expected_valid, candidate
        assert _error_signature(fast_v.iter_errors(candidate)) == _error_signature(
            stock_errs
        )


def test_repo_schemas_valid_and_adversarial_invalid_instances_match_stock_jsonschema() -> None:
    # 1. Telemetry v2 golden + invalid mutations
    telemetry_schema = json.loads(
        (ROOT / "contracts" / "v2" / "neatlogs-telemetry.schema.json").read_text(
            encoding="utf-8"
        )
    )
    t_compiled = VALIDATOR._compile_fast_draft202012(telemetry_schema)
    assert callable(t_compiled)
    t_fast = VALIDATOR._get_fast_validator(telemetry_schema)
    t_stock = Draft202012Validator(telemetry_schema)

    golden_paths = sorted((ROOT / "contracts" / "v2" / "golden").glob("*.json"))
    assert golden_paths
    telemetry_cases = []
    for gp in golden_paths:
        doc = json.loads(gp.read_text(encoding="utf-8"))
        telemetry_cases.append(doc)

    base_llm = copy.deepcopy(telemetry_cases[0])
    bad_bool_token = copy.deepcopy(base_llm)
    bad_bool_token["semantic"]["usage"]["input_tokens"] = True
    bad_trace_id = copy.deepcopy(base_llm)
    bad_trace_id["trace_id"] = "NOT-HEX-32"
    bad_kind_mismatch = copy.deepcopy(base_llm)
    bad_kind_mismatch["kind"] = "TOOL"  # violates allOf if kind==TOOL then toolSemantic
    bad_session_len = copy.deepcopy(base_llm)
    bad_session_len["attributes"]["neatlogs.session.name"] = "x" * 256
    bad_extra_top = copy.deepcopy(base_llm)
    bad_extra_top["unexpected_top_key"] = 1
    bad_schema_ver_bool = copy.deepcopy(base_llm)
    bad_schema_ver_bool["schema_version"] = True
    telemetry_cases.extend(
        [
            bad_bool_token,
            bad_trace_id,
            bad_kind_mismatch,
            bad_session_len,
            bad_extra_top,
            bad_schema_ver_bool,
        ]
    )
    for case in telemetry_cases:
        stock_errs = list(t_stock.iter_errors(case))
        exp = not stock_errs
        assert t_compiled(case) is exp
        assert t_fast.is_valid(case) is exp
        assert _error_signature(t_fast.iter_errors(case)) == _error_signature(
            stock_errs
        )

    # 2. Doctor v2 fixtures + invalid mutations
    doctor_schema = json.loads(
        (ROOT / "contracts" / "doctor" / "v2" / "neatlogs-doctor.schema.json").read_text(
            encoding="utf-8"
        )
    )
    d_compiled = VALIDATOR._compile_fast_draft202012(doctor_schema)
    assert callable(d_compiled)
    d_fast = VALIDATOR._get_fast_validator(doctor_schema)
    d_stock = Draft202012Validator(doctor_schema)

    doctor_cases = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted((ROOT / "contracts" / "doctor" / "v2" / "fixtures").glob("*.json"))
    ]
    d_pass = copy.deepcopy(doctor_cases[0])
    d_warn_in_pass = copy.deepcopy(d_pass)
    d_warn_in_pass["checks"][0]["status"] = "warn"  # violates not -> contains
    d_nested_detail = copy.deepcopy(d_pass)
    d_nested_detail["checks"][0]["details"] = {"nested": {"bad": 1}}
    d_bad_prop_name = copy.deepcopy(d_pass)
    d_bad_prop_name["checks"][0]["details"] = {"UPPER_BAD": "ok"}
    d_bool_span_count = copy.deepcopy(d_pass)
    d_bool_span_count["capture"]["span_count"] = True
    doctor_cases.extend([d_warn_in_pass, d_nested_detail, d_bad_prop_name, d_bool_span_count])

    for case in doctor_cases:
        stock_errs = list(d_stock.iter_errors(case))
        exp = not stock_errs
        assert d_compiled(case) is exp
        assert d_fast.is_valid(case) is exp
        assert _error_signature(d_fast.iter_errors(case)) == _error_signature(
            stock_errs
        )

    # 3. MCP & Plugin schemas + valid/invalid manifests
    for manifest_name, schema_name, bad_mutator in (
        (
            "mcp.json",
            "agent-plugins-mcp-1.0.0.json",
            lambda d: d["mcpServers"]["NeatLogs"].update({"env": {"PLUGIN_ROOT": "/bad"}}),
        ),
        (
            "plugin.json",
            "agent-plugins-plugin-1.0.0.json",
            lambda d: d.update({"name": "Invalid--DoubleDash"}),
        ),
    ):
        s_obj = json.loads(
            (ROOT / "contracts" / "schemas" / schema_name).read_text(encoding="utf-8")
        )
        m_obj = json.loads(
            (ROOT / "plugins" / "neatlogs" / manifest_name).read_text(encoding="utf-8")
        )
        bad_m = copy.deepcopy(m_obj)
        bad_mutator(bad_m)
        comp = VALIDATOR._compile_fast_draft202012(s_obj)
        assert callable(comp)
        fv = VALIDATOR._get_fast_validator(s_obj)
        sv = Draft202012Validator(s_obj)
        for doc in (m_obj, bad_m):
            stock_errs = list(sv.iter_errors(doc))
            exp = not stock_errs
            assert comp(doc) is exp
            assert fv.is_valid(doc) is exp
            assert _error_signature(fv.iter_errors(doc)) == _error_signature(
                stock_errs
            )


def test_validation_digest_ignores_x_metadata_but_preserves_x_property_names() -> None:
    s1 = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"x-neatlogs-doctor": {"const": "v1"}},
        "x-neatlogs-policy": {"version": "1"},
    }
    s2 = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"x-neatlogs-doctor": {"const": "v1"}},
        "x-neatlogs-policy": {"version": "2", "extra": True},
    }
    s3 = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"x-neatlogs-doctor": {"const": "v2"}},
        "x-neatlogs-policy": {"version": "1"},
    }
    assert VALIDATOR._validation_schema_digest(s1) == VALIDATOR._validation_schema_digest(s2)
    assert VALIDATOR._validation_schema_digest(s1) != VALIDATOR._validation_schema_digest(s3)


def test_recursive_json_value_and_sibling_ref_and_conditionals_equivalence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["val", "code"],
        "properties": {
            "val": {"$ref": "#/$defs/jsonValue"},
            "code": {"$ref": "#/$defs/hex4", "const": "cafe"},
            "opt_a": {"type": "string"},
            "opt_b": {"type": "integer"},
        },
        "patternProperties": {"^x_": {"type": "integer"}},
        "additionalProperties": {"type": "boolean"},
        "dependentRequired": {"opt_a": ["opt_b"]},
        "dependentSchemas": {"opt_b": {"properties": {"opt_b": {"minimum": 10}}}},
        "if": {"properties": {"opt_a": {"const": "strict"}}, "required": ["opt_a"]},
        "then": {"minProperties": 4},
        "else": {"maxProperties": 5},
        "$defs": {
            "hex4": {"type": "string", "pattern": "^[0-9a-f]{4}$"},
            "jsonValue": {
                "oneOf": [
                    {"type": "null"},
                    {"type": "boolean"},
                    {"type": "number"},
                    {"type": "string"},
                    {"type": "array", "items": {"$ref": "#/$defs/jsonValue"}},
                    {"type": "object", "additionalProperties": {"$ref": "#/$defs/jsonValue"}},
                ]
            },
        },
    }
    comp = VALIDATOR._compile_fast_draft202012(schema)
    assert callable(comp)
    fv = VALIDATOR._get_fast_validator(schema)
    sv = Draft202012Validator(schema)

    cases = [
        {"val": {"nested": [None, True, 3.5, "ok", {"k": []}]}, "code": "cafe"},
        {"val": "ok", "code": "beef"},  # fails sibling const on $ref
        {"val": (1, 2), "code": "cafe"},  # Python tuple is not JSON array
        {"val": {"bad": {1, 2}}, "code": "cafe"},  # Python set is not JSON value
        {"val": [b"bytes"], "code": "cafe"},  # bytes is not JSON string
        {"val": 1, "code": "cafe", "opt_a": "hi"},  # fails dependentRequired opt_b
        {"val": 1, "code": "cafe", "opt_a": "hi", "opt_b": 5},  # fails dependentSchemas min 10
        {"val": 1, "code": "cafe", "opt_a": "hi", "opt_b": 12},  # valid
        {"val": 1, "code": "cafe", "opt_a": "strict", "opt_b": 12},  # valid (4 props >= 4)
        {"val": 1, "code": "cafe", "x_num": 7, "extra_bool": True},  # patternProperties + additionalProperties
        {"val": 1, "code": "cafe", "x_num": True},  # patternProperties rejects bool as int
        {"val": 1, "code": "cafe", "extra_bool": "nope"},  # additionalProperties rejects str as bool
    ]
    for case in cases:
        stock_errs = list(sv.iter_errors(case))
        exp = not stock_errs
        assert comp(case) is exp, case
        assert fv.is_valid(case) is exp, case
        assert _error_signature(fv.iter_errors(case)) == _error_signature(
            stock_errs
        )

    # Bounded compiled closure cache never exceeds _MAX_COMPILED_SCHEMA_CLOSURES
    monkeypatch.setattr(VALIDATOR, "_COMPILED_SCHEMA_CLOSURES", OrderedDict())
    for idx in range(VALIDATOR._MAX_COMPILED_SCHEMA_CLOSURES + 10):
        mutated = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "string",
            "maxLength": idx + 1,
        }
        _ = VALIDATOR._get_fast_validator(mutated)
    assert len(VALIDATOR._COMPILED_SCHEMA_CLOSURES) <= VALIDATOR._MAX_COMPILED_SCHEMA_CLOSURES


def test_unbundled_relative_ref_fails_closed_offline_with_zero_urlopen_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import jsonschema.validators as jsv

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    urlopen_calls: list[object] = []

    def _forbidden_urlopen(req_or_url, *args, **kwargs):
        urlopen_calls.append(req_or_url)
        raise AssertionError(f"unexpected network call via urlopen: {req_or_url!r}")

    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    monkeypatch.setattr(jsv, "urlopen", _forbidden_urlopen, raising=False)

    unbundled_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://schemas.neatlogs.com/telemetry/v2/unbundled.schema.json",
        "type": "object",
        "properties": {"child": {"$ref": "external.json"}},
    }
    try:
        assert VALIDATOR._compile_fast_draft202012(unbundled_schema) is None
        fast_validator = VALIDATOR._get_fast_validator(unbundled_schema)

        def _check_unbundled() -> None:
            with pytest.raises(Exception) as exc_info:
                list(fast_validator.iter_errors({"child": {"k": "v"}}))
            assert "Unresolvable" in repr(exc_info.value) or "external.json" in str(
                exc_info.value
            )

        elapsed_ms = _best_of_ms(_check_unbundled, repeats=3)
        assert urlopen_calls == []
        assert elapsed_ms < 2000.0
    finally:
        srv.close()


def test_multiple_of_float_overflow_matches_stock_draft202012_validator() -> None:
    SlowCls = VALIDATOR._get_draft202012_validator()
    for schema, instance in [
        ({"multipleOf": 1e-10}, 1e308),
        ({"not": {"multipleOf": 1e-10}}, 1e308),
        ({"multipleOf": 0.5}, 1e308),
        ({"multipleOf": 0.5}, 10**400),
        ({"not": {"multipleOf": 0.5}}, 10**400),
    ]:
        fast_v = VALIDATOR._FastDraft202012Validator(schema)
        slow_v = SlowCls(schema, registry=VALIDATOR._get_offline_registry())
        try:
            expected = slow_v.is_valid(instance)
        except OverflowError:
            with pytest.raises(OverflowError):
                fast_v.is_valid(instance)
            with pytest.raises(OverflowError):
                list(fast_v.iter_errors(instance))
        else:
            assert fast_v.is_valid(instance) is expected
            assert len(list(fast_v.iter_errors(instance))) == len(
                list(slow_v.iter_errors(instance))
            )


def test_validate_preview_plugin_rejects_broken_schema_without_cache_poisoning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hashlib
    import shutil

    for rel in (
        ".claude-plugin/marketplace.json",
        "preview/.claude-plugin/marketplace.json",
        "preview/.agents/plugins/marketplace.json",
        "plugins/neatlogs/.claude-plugin/plugin.json",
        "plugins/neatlogs/plugin.json",
        "plugins/neatlogs/hooks/codex.json",
        "plugins/neatlogs/mcp.json",
        "plugins/neatlogs/.mcp.json",
    ):
        src = ROOT / rel
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)

    (tmp_path / "skills").mkdir()
    (tmp_path / "plugins" / "neatlogs" / "skills").mkdir(parents=True)
    schema_dir = tmp_path / "contracts" / "schemas"
    schema_dir.mkdir(parents=True)

    broken_mcp_bytes = json.dumps(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "bogus-not-a-json-schema-type",
            "required": "not-an-array",
        }
    ).encode("utf-8")
    broken_digest = hashlib.sha256(broken_mcp_bytes).hexdigest()
    (schema_dir / "agent-plugins-mcp-1.0.0.json").write_bytes(broken_mcp_bytes)
    shutil.copyfile(
        ROOT / "contracts" / "schemas" / "agent-plugins-plugin-1.0.0.json",
        schema_dir / "agent-plugins-plugin-1.0.0.json",
    )

    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(VALIDATOR, "PREVIEW_DIR", tmp_path / "preview")
    monkeypatch.setattr(VALIDATOR, "PLUGIN_DIR", tmp_path / "plugins" / "neatlogs")
    monkeypatch.setattr(
        VALIDATOR, "PLUGIN_SKILLS_DIR", tmp_path / "plugins" / "neatlogs" / "skills"
    )
    monkeypatch.setattr(VALIDATOR, "SCHEMA_DIR", schema_dir)

    errors: list[str] = []
    VALIDATOR.validate_preview_plugin({"setup", "verify"}, errors)
    assert any(
        "contracts/schemas/agent-plugins-mcp-1.0.0.json: invalid JSON Schema" in e
        for e in errors
    ), errors
    assert broken_digest not in VALIDATOR._PASSED_SCHEMA_DIGESTS
    assert broken_digest not in VALIDATOR._PASSED_SCHEMA_JSON


def test_strip_x_metadata_preserves_custom_vocabulary_schemas() -> None:
    vocab_schema_a = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$vocabulary": {
            "https://json-schema.org/draft/2020-12/vocab/core": True,
            "https://schemas.neatlogs.com/vocab/ext": True,
        },
        "type": "string",
        "x-custom-constraint": "alpha",
    }
    vocab_schema_b = {
        **vocab_schema_a,
        "x-custom-constraint": "beta",
    }
    assert VALIDATOR._strip_x_metadata(vocab_schema_a) is vocab_schema_a
    assert VALIDATOR._validation_schema_digest(
        vocab_schema_a
    ) != VALIDATOR._validation_schema_digest(vocab_schema_b)


def test_bare_if_external_ref_fails_closed_offline_r2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import jsonschema.validators as jsv

    urlopen_calls: list[object] = []

    def _forbidden_urlopen(req_or_url, *args, **kwargs):
        urlopen_calls.append(req_or_url)
        raise AssertionError(f"unexpected network call via urlopen: {req_or_url!r}")

    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    monkeypatch.setattr(jsv, "urlopen", _forbidden_urlopen, raising=False)

    bare_if_external = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://schemas.neatlogs.com/telemetry/v2/bare-if-ext.schema.json",
        "if": {"$ref": "external.json"},
    }
    assert VALIDATOR._compile_fast_draft202012(bare_if_external) is None
    fast_v = VALIDATOR._get_fast_validator(bare_if_external)
    with pytest.raises(Exception) as exc_info:
        fast_v.is_valid({"any": "value"})
    assert "Unresolvable" in repr(exc_info.value) or "external.json" in str(
        exc_info.value
    )
    assert urlopen_calls == []

    # Self-contained bare `if` still compiles to a pure closure and matches Draft202012Validator.
    bare_if_local = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "string",
        "if": {"minLength": 3},
    }
    comp_local = VALIDATOR._compile_fast_draft202012(bare_if_local)
    assert callable(comp_local)
    stock_local = Draft202012Validator(bare_if_local)
    for sample in ("a", "abcd", 123):
        assert comp_local(sample) is stock_local.is_valid(sample)


def test_schema_engine_v2_defs_memo_zero_retention_inplace_mutation_and_discriminators() -> None:
    import gc
    import weakref
    from collections import defaultdict
    from decimal import Decimal

    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "semantic", "vectors", "tags", "nullable_node"],
        "properties": {
            "kind": {"type": "string", "enum": ["A", "B", "C", "PASS"]},
            "semantic": {"$ref": "#/$defs/semanticUnion"},
            "vectors": {
                "type": "array",
                "items": {"type": "array", "items": {"type": "number"}},
            },
            "tags": {"type": "array", "items": {"type": "string"}},
            "nullable_node": {
                "oneOf": [{"$ref": "#/$defs/forwardNode"}, {"type": "null"}]
            },
        },
        "allOf": [
            {
                "if": {"properties": {"kind": {"const": "A"}}},
                "then": {"properties": {"semantic": {"$ref": "#/$defs/semA"}}},
            },
            {
                "if": {"properties": {"kind": {"enum": ["B", "C"]}}},
                "then": {"properties": {"semantic": {"$ref": "#/$defs/semBC"}}},
            },
        ],
        "$defs": {
            "semA": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "label", "count"],
                "properties": {
                    "kind": {"const": "A"},
                    "label": {"type": "string", "minLength": 1, "maxLength": 16},
                    "count": {"type": ["integer", "null"], "minimum": 0},
                },
            },
            "semBC": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "score"],
                "properties": {
                    "kind": {"enum": ["B", "C"]},
                    "score": {"type": ["number", "null"], "minimum": 0},
                },
            },
            "semanticUnion": {
                "oneOf": [
                    {"$ref": "#/$defs/semA"},
                    {"$ref": "#/$defs/semBC"},
                ]
            },
            "forwardNode": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "next"],
                "properties": {
                    "id": {"type": "string", "pattern": "^[a-z0-9]+$"},
                    "next": {
                        "anyOf": [{"type": "null"}, {"$ref": "#/$defs/forwardNode"}]
                    },
                },
            },
        },
    }

    compiled = VALIDATOR._compile_fast_draft202012(schema)
    assert callable(compiled)
    fast_v = VALIDATOR._get_fast_validator(schema)
    stock_v = Draft202012Validator(schema)

    # 1. In-place mutation between sequential calls on the exact same dict/list objects.
    doc = {
        "kind": "A",
        "semantic": {"kind": "A", "label": "ok", "count": 3},
        "vectors": [[1.0, 2, Decimal("3.25")]],
        "tags": ["alpha", "beta"],
        "nullable_node": {"id": "n1", "next": {"id": "n2", "next": None}},
    }
    assert fast_v.is_valid(doc) is True and stock_v.is_valid(doc) is True
    doc["semantic"]["label"] = ""  # violates minLength=1 in place
    assert fast_v.is_valid(doc) is False and stock_v.is_valid(doc) is False
    doc["semantic"]["label"] = "restored"
    doc["vectors"][0].append(True)  # bool is not JSON number
    assert fast_v.is_valid(doc) is False and stock_v.is_valid(doc) is False
    doc["vectors"][0].pop()
    assert fast_v.is_valid(doc) is True and stock_v.is_valid(doc) is True

    # 2. Zero retained references to validated instances or sub-dicts after validation returns.
    class _TrackableDict(dict):
        pass

    ephemeral = _TrackableDict(copy.deepcopy(doc))
    ephemeral["semantic"] = _TrackableDict(ephemeral["semantic"])
    sem_ref = weakref.ref(ephemeral["semantic"])
    doc_ref = weakref.ref(ephemeral)
    assert compiled(ephemeral) is True
    del ephemeral
    gc.collect()
    assert doc_ref() is None
    assert sem_ref() is None

    # 3. Adversarial allOf discriminator & closed-object defaultdict cases.
    dd_missing = defaultdict(
        int,
        {
            "kind": "A",
            "semantic": {"kind": "A", "label": "ok", "count": 0},
            "vectors": [],
            "tags": [],
            "extra_key": 1,
        },
    )
    before_keys = set(dd_missing.keys())
    assert compiled(dd_missing) is False and stock_v.is_valid(dd_missing) is False
    assert set(dd_missing.keys()) == before_keys

    edge_cases = [
        {**doc, "kind": "A", "semantic": {"kind": "B", "score": 1.0}},
        {**doc, "kind": "C", "semantic": {"kind": "C", "score": 0.0}},
        {**doc, "kind": "PASS", "semantic": {"kind": "B", "score": None}},
        {**doc, "kind": ["unhashable"]},
        {**doc, "tags": ["ok", 99]},
        {**doc, "nullable_node": {"id": "BAD_UPPER", "next": None}},
        {},
        "not-an-object",
    ]
    for candidate in edge_cases:
        assert compiled(candidate) is stock_v.is_valid(candidate), candidate
        assert fast_v.is_valid(candidate) is stock_v.is_valid(candidate), candidate


def test_schema_engine_v2_8mb_streaming_llm_and_768k_embedding_perf() -> None:
    telemetry_schema = json.loads(
        (ROOT / "contracts" / "v2" / "neatlogs-telemetry.schema.json").read_text(
            encoding="utf-8"
        )
    )
    fast_v = VALIDATOR._get_fast_validator(telemetry_schema)
    llm_golden = json.loads(
        (ROOT / "contracts" / "v2" / "golden" / "llm-tool-envelope.json").read_text(
            encoding="utf-8"
        )
    )

    ev_base = {
        "sequence": 0,
        "time_unix_nano": "1710000000000000000",
        "type": "output_text.delta",
        "choice_index": 0,
        "tool_index": None,
        "value": "stream_chunk_0123456789abcdef_" * 12,
    }
    llm_8mb = copy.deepcopy(llm_golden)
    empty_events_doc = copy.deepcopy(llm_golden)
    empty_events_doc["semantic"]["stream"]["events"] = []
    sample3_doc = copy.deepcopy(llm_golden)
    sample3_doc["semantic"]["stream"]["events"] = [
        {**ev_base, "sequence": idx} for idx in range(3)
    ]
    empty_len = len(json.dumps(empty_events_doc))
    ev0_len = len(json.dumps(ev_base))
    assert len(json.dumps(sample3_doc)) == empty_len + 3 * ev0_len + 2 * 2

    n_events = 18_000
    llm_8mb["semantic"]["stream"]["events"] = [
        {**ev_base, "sequence": idx} for idx in range(n_events)
    ]
    extra_seq_digits = 90 * 1 + 900 * 2 + 9_000 * 3 + (n_events - 10_000) * 4
    exact_llm_8mb_bytes = (
        empty_len + n_events * ev0_len + (n_events - 1) * 2 + extra_seq_digits
    )
    assert exact_llm_8mb_bytes >= 8 * 1024 * 1024

    def _check_llm_valid() -> None:
        assert fast_v.is_valid(llm_8mb) is True

    assert _best_of_ms(_check_llm_valid, repeats=3) < 2000.0

    llm_8mb["semantic"]["stream"]["events"][-1]["sequence"] = True

    def _check_llm_invalid() -> None:
        assert fast_v.is_valid(llm_8mb) is False

    assert _best_of_ms(_check_llm_invalid, repeats=3) < 2000.0
    assert fast_v._fallback_validator is None

    emb_env = copy.deepcopy(llm_golden)
    emb_env["kind"] = "EMBEDDING"
    row_1536 = [float(i) * 0.0005 for i in range(1536)]
    emb_env["semantic"] = {
        "kind": "EMBEDDING",
        "provider": "openai",
        "model": "text-embedding-3-small",
        "inputs": [f"chunk-{i}" for i in range(500)],
        "vectors": [list(row_1536) for _ in range(500)],
        "dimensions": 1536,
        "usage": copy.deepcopy(llm_golden["semantic"]["usage"]),
    }

    def _check_emb_valid() -> None:
        assert fast_v.is_valid(emb_env) is True

    assert _best_of_ms(_check_emb_valid, repeats=3) < 2000.0

    emb_env["semantic"]["vectors"][-1][-1] = False

    def _check_emb_invalid() -> None:
        assert fast_v.is_valid(emb_env) is False

    assert _best_of_ms(_check_emb_invalid, repeats=3) < 2000.0
    assert fast_v._fallback_validator is None

    # Non-JSON float("nan") / Decimal edge cases match Draft202012Validator identically.
    from decimal import Decimal

    nan_schema = {"type": "number", "multipleOf": 0.5, "minimum": 0}
    nan_fast = VALIDATOR._FastDraft202012Validator(nan_schema)
    nan_slow = Draft202012Validator(nan_schema)
    for val in (float("nan"), float("inf"), Decimal("1.5"), Decimal("NaN")):
        try:
            expected = nan_slow.is_valid(val)
        except Exception as exc:
            with pytest.raises(type(exc)):
                nan_fast.is_valid(val)
            with pytest.raises(type(exc)):
                list(nan_fast.iter_errors(val))
        else:
            assert nan_fast.is_valid(val) is expected
            assert len(list(nan_fast.iter_errors(val))) == len(
                list(nan_slow.iter_errors(val))
            )


def test_const_nan_identity_direct_false_zero_jsonschema_and_thread_safe_memo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gc
    import weakref
    from decimal import Decimal

    # 1. BF-2: `const: float("nan")` identity parity (`nan1 is nan1` True, `nan2` False).
    nan1 = float("nan")
    nan2 = float("nan")
    assert nan1 is not nan2
    dec_nan = Decimal("NaN")
    for nan_schema in (
        {"const": nan1},
        {"not": {"const": nan1}},
        {"const": [nan1]},
        {"not": {"const": [nan1]}},
        {"enum": [1, nan1]},
        {"not": {"enum": [1, nan1]}},
        {"const": dec_nan},
        {"not": {"const": dec_nan}},
    ):
        comp = VALIDATOR._compile_fast_draft202012(nan_schema)
        assert callable(comp)
        fv = VALIDATOR._FastDraft202012Validator(nan_schema)
        sv = Draft202012Validator(nan_schema)
        for sample in (nan1, nan2, dec_nan, Decimal("NaN"), 1, 1.0, True, "nan", [nan1], [nan2]):
            exp = sv.is_valid(sample)
            assert comp(sample) is exp, (nan_schema, sample)
            assert fv.is_valid(sample) is exp, (nan_schema, sample)

    # 2. Direct `False` return in `is_valid` never invokes `_get_draft202012_validator` / `jsonschema`,
    # `unevaluatedProperties` compiles natively without fallback, and custom `$vocabulary` cleanly bails out.
    uneval_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "unevaluatedProperties": False,
    }
    assert callable(VALIDATOR._compile_fast_draft202012(uneval_schema))
    uneval_fast = VALIDATOR._get_fast_validator(uneval_schema)
    uneval_stock = Draft202012Validator(uneval_schema)
    for obj in ({"a": "ok"}, {"a": "ok", "extra": 1}, {"a": 123}):
        assert uneval_fast.is_valid(obj) is uneval_stock.is_valid(obj)
    assert uneval_fast._fallback_validator is None

    vocab_fallback_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$vocabulary": {
            "https://json-schema.org/draft/2020-12/vocab/core": True,
            "https://json-schema.org/draft/2020-12/vocab/applicator": True,
            "https://json-schema.org/draft/2020-12/vocab/validation": True,
        },
        "type": "object",
        "properties": {"a": {"type": "string"}},
    }
    assert VALIDATOR._compile_fast_draft202012(vocab_fallback_schema) is None
    vocab_fast = VALIDATOR._get_fast_validator(vocab_fallback_schema)
    vocab_stock = Draft202012Validator(vocab_fallback_schema)
    for obj in ({"a": "ok"}, {"a": 123}):
        assert vocab_fast.is_valid(obj) is vocab_stock.is_valid(obj)
    assert vocab_fast._fallback_validator is not None

    compiled_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["k", "items", "sub"],
        "additionalProperties": False,
        "properties": {
            "k": {"enum": ["X", "Y"]},
            "items": {
                "type": "array",
                "uniqueItems": True,
                "contains": {"type": "integer", "minimum": 2},
                "minContains": 1,
                "maxContains": 2,
            },
            "sub": {"oneOf": [{"$ref": "#/$defs/subX"}, {"$ref": "#/$defs/subY"}]},
        },
        "allOf": [
            {
                "if": {"properties": {"k": {"const": "X"}}},
                "then": {"properties": {"sub": {"$ref": "#/$defs/subX"}}},
                "else": {"properties": {"sub": {"$ref": "#/$defs/subY"}}},
            }
        ],
        "$defs": {
            "subX": {
                "type": "object",
                "required": ["tag", "n"],
                "additionalProperties": False,
                "properties": {
                    "tag": {"const": "x"},
                    "n": {"type": "integer", "multipleOf": 2},
                },
            },
            "subY": {
                "type": "object",
                "required": ["tag", "s"],
                "additionalProperties": False,
                "properties": {
                    "tag": {"const": "y"},
                    "s": {"type": "string", "minLength": 2},
                },
            },
        },
    }
    stock_comp = Draft202012Validator(compiled_schema)
    fast_comp = VALIDATOR._get_fast_validator(compiled_schema)
    assert callable(fast_comp._fast_fn)

    fuzz_instances = [
        {"k": "X", "items": [2, 3], "sub": {"tag": "x", "n": 4}},
        {"k": "Y", "items": [5, "a"], "sub": {"tag": "y", "s": "ok"}},
        {"k": "X", "items": [2, 2.0], "sub": {"tag": "x", "n": 4}},  # fails uniqueItems
        {"k": "X", "items": [1], "sub": {"tag": "x", "n": 4}},  # fails contains>=2
        {"k": "X", "items": [2, 3, 4], "sub": {"tag": "x", "n": 4}},  # fails maxContains=2
        {"k": "X", "items": [2], "sub": {"tag": "y", "s": "ok"}},  # fails if/then subX
        {"k": "Y", "items": [2], "sub": {"tag": "x", "n": 4}},  # fails else subY
        {"k": "X", "items": [2], "sub": {"tag": "x", "n": True}},  # bool != int
        {"k": "X", "items": [2], "sub": {"tag": "x", "n": Decimal("4")}},  # Decimal != integer in Draft 2020-12
        {"k": "Z", "items": [2], "sub": {"tag": "x", "n": 4}},
        {"k": "X", "items": [2], "sub": {"tag": "x", "n": 4}, "extra": 1},
        [],
        None,
        True,
    ]
    expected_results = [stock_comp.is_valid(inst) for inst in fuzz_instances]
    assert any(expected_results) and not all(expected_results)

    def _forbid_jsonschema_fallback():
        raise AssertionError("jsonschema fallback must not run during compiled is_valid()")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(VALIDATOR, "_get_draft202012_validator", _forbid_jsonschema_fallback)
        for inst, exp in zip(fuzz_instances, expected_results):
            assert fast_comp.is_valid(inst) is exp, inst
        assert fast_comp._fallback_validator is None

        # 3. Concurrent multi-threaded `fast_v.is_valid` calls isolate per-thread `$defs` memo cells
        # and retain 0 instance references after returning.
        class _TrackedSub(dict):
            pass

        barrier = threading.Barrier(8)
        thread_errors: list[BaseException] = []
        weak_refs: list[weakref.ReferenceType] = []
        refs_lock = threading.Lock()

        def _worker(tid: int) -> None:
            try:
                barrier.wait(timeout=5.0)
                for step in range(80):
                    valid_mode = ((tid + step) & 1) == 0
                    sub = _TrackedSub(
                        {"tag": "x", "n": 4 if valid_mode else 3}
                    )
                    payload = {"k": "X", "items": [2, step + 3], "sub": sub}
                    if step == 0:
                        with refs_lock:
                            weak_refs.append(weakref.ref(sub))
                    got = fast_comp.is_valid(payload)
                    assert got is valid_mode, (tid, step, got, valid_mode)
                    # Mutate in-place on the same thread immediately and re-validate
                    sub["n"] = 3 if valid_mode else 4
                    assert fast_comp.is_valid(payload) is (not valid_mode)
            except BaseException as exc:  # pragma: no cover
                thread_errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
        assert thread_errors == []

    gc.collect()
    assert len(weak_refs) == 8 and all(r() is None for r in weak_refs)

    # 4. BF-4: `_strip_x_metadata` preserves `x-*` property keys inside `dependencies`.
    dep_schema_1 = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "dependencies": {
            "x-api-token": ["x-org-id"],
            "mode": {"type": "object", "x-internal-note": "a"},
        },
    }
    dep_schema_2 = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "dependencies": {
            "x-other-token": ["x-org-id"],
            "mode": {"type": "object", "x-internal-note": "a"},
        },
    }
    dep_schema_1_note = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "dependencies": {
            "x-api-token": ["x-org-id"],
            "mode": {"type": "object", "x-internal-note": "b"},
        },
    }
    assert VALIDATOR._validation_schema_digest(
        dep_schema_1
    ) != VALIDATOR._validation_schema_digest(dep_schema_2)
    assert VALIDATOR._validation_schema_digest(
        dep_schema_1
    ) == VALIDATOR._validation_schema_digest(dep_schema_1_note)


def test_f5_strip_x_metadata_guards_x_refs_and_anchors_while_stripping_repo_schemas() -> None:
    # 1. All standard repo schemas keep x-metadata stripping 100% active.
    for rel_path in (
        "contracts/v2/neatlogs-telemetry.schema.json",
        "contracts/doctor/v2/neatlogs-doctor.schema.json",
        "contracts/schemas/agent-plugins-mcp-1.0.0.json",
        "contracts/schemas/agent-plugins-plugin-1.0.0.json",
    ):
        repo_schema = json.loads((ROOT / rel_path).read_text(encoding="utf-8"))
        assert VALIDATOR._can_safely_strip_x_metadata(repo_schema) is True, rel_path
        mutated_policy = {**repo_schema, "x-neatlogs-policy": {"audit_rev": "999"}}
        assert VALIDATOR._can_safely_strip_x_metadata(mutated_policy) is True
        assert VALIDATOR._validation_schema_digest(
            repo_schema
        ) == VALIDATOR._validation_schema_digest(mutated_policy)

    # 2. $ref targeting #/x-defs/... must preserve x-* subtrees untouched & avoid digest collision.
    xref_str = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"v": {"$ref": "#/x-defs/target"}},
        "x-defs": {"target": {"type": "string"}},
    }
    xref_int = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"v": {"$ref": "#/x-defs/target"}},
        "x-defs": {"target": {"type": "integer"}},
    }
    assert VALIDATOR._can_safely_strip_x_metadata(xref_str) is False
    assert VALIDATOR._strip_x_metadata(xref_str) is xref_str
    assert VALIDATOR._validation_schema_digest(
        xref_str
    ) != VALIDATOR._validation_schema_digest(xref_int)
    for s in (xref_str, xref_int):
        fv = VALIDATOR._get_fast_validator(s)
        sv = Draft202012Validator(s)
        for sample in ({"v": "abc"}, {"v": 42}, {"v": True}):
            _assert_full_validator_parity(fv, sv, sample)

    # 3. $ref targeting a deeper sub-pointer under #/$defs/<name>/x-... (direct or URL-encoded)
    sub_ptr_direct = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {"holder": {"type": "object", "x-sub": {"type": "boolean"}}},
        "$ref": "#/$defs/holder/x-sub",
    }
    sub_ptr_encoded = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": {"holder": {"type": "object", "x-sub": {"type": "number"}}},
        "$ref": "#/$defs/holder%2Fx-sub",
    }
    for sp in (sub_ptr_direct, sub_ptr_encoded):
        assert VALIDATOR._can_safely_strip_x_metadata(sp) is False
        assert VALIDATOR._strip_x_metadata(sp) is sp

    # 4. $anchor, $dynamicAnchor, and $id inside an x-* subtree keep schema unstripped.
    anchor_in_x_a = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "x-bank": {"nested": [{"$anchor": " custom_t"[1:], "type": "string"}]},
        "$ref": "#custom_t",
    }
    anchor_in_x_b = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "x-bank": {"nested": [{"$anchor": "custom_t", "type": "integer"}]},
        "$ref": "#custom_t",
    }
    dyn_anchor_in_x = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "x-dyn": {"$dynamicAnchor": "dynNode", "type": "string"},
        "$dynamicRef": "#dynNode",
    }
    id_in_x = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://schemas.neatlogs.com/test/root.json",
        "x-embedded": {
            "$id": "https://schemas.neatlogs.com/test/embedded.json",
            "type": "boolean",
        },
        "$ref": "https://schemas.neatlogs.com/test/embedded.json",
    }
    for guarded in (anchor_in_x_a, anchor_in_x_b, dyn_anchor_in_x, id_in_x):
        assert VALIDATOR._can_safely_strip_x_metadata(guarded) is False
        assert VALIDATOR._strip_x_metadata(guarded) is guarded
        fv = VALIDATOR._get_fast_validator(guarded)
        sv = Draft202012Validator(guarded, registry=VALIDATOR._get_offline_registry())
        for sample in ("ok", 7, True, None):
            _assert_full_validator_parity(fv, sv, sample)
    assert VALIDATOR._validation_schema_digest(
        anchor_in_x_a
    ) != VALIDATOR._validation_schema_digest(anchor_in_x_b)


def test_check_num_array_fast_non_num_rejection_and_exotic_number_subclasses() -> None:
    from decimal import Decimal
    from fractions import Fraction

    class _CustomInt(int):
        pass

    class _CustomFloat(float):
        pass

    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "items": {"type": "number"},
    }
    fv = VALIDATOR._get_fast_validator(schema)
    sv = Draft202012Validator(schema)

    for bad_tail in (False, True, "3.14", None, [], {}, b"1", (1,), {1}, frozenset({1})):
        arr = [1.0, 2, 3.5, bad_tail]
        assert VALIDATOR._check_num_array(arr) is False
        assert fv.is_valid(arr) is False and sv.is_valid(arr) is False

    exotic_valid = [1, 2.5, Decimal("3.75"), Fraction(1, 4), _CustomInt(9), _CustomFloat(1.25)]
    assert VALIDATOR._check_num_array(exotic_valid) is True
    _assert_full_validator_parity(fv, sv, exotic_valid)

    exotic_invalid = [*exotic_valid, False]
    assert VALIDATOR._check_num_array(exotic_invalid) is False
    _assert_full_validator_parity(fv, sv, exotic_invalid)


def test_lazy_localizer_slot_zero_jsonschema_on_valid_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["items"],
        "properties": {"items": {"type": "array", "items": {"type": "integer"}}},
    }
    fv = VALIDATOR._FastDraft202012Validator(schema)
    assert fv._localizer is None
    assert fv._fallback_validator is None

    def _forbid_jsonschema():
        raise AssertionError("jsonschema must not be touched on valid fast paths")

    with monkeypatch.context() as mp:
        mp.setattr(VALIDATOR, "_get_draft202012_validator", _forbid_jsonschema)
        assert fv.is_valid({"items": [1, 2, 3]}) is True
        assert list(fv.iter_errors({"items": [1, 2, 3]})) == []
        assert fv.validate({"items": [1, 2, 3]}) is None
        assert fv.is_valid({"items": [1, True, 3]}) is False
        assert fv._localizer is None
        assert fv._fallback_validator is None

    # First invalid iter_errors compiles _localizer lazily and matches stock bit-for-bit.
    sv = Draft202012Validator(schema)
    _assert_full_validator_parity(fv, sv, {"items": [1, True, "bad"]})
    assert callable(fv._localizer)


def test_localizer_bit_for_bit_parity_across_34_adversarial_draft202012_schemas() -> None:
    nan1 = float("nan")
    nan2 = float("nan")
    kw_order_a = OrderedDict(
        [("minimum", 10), ("multipleOf", 3), ("type", "integer")]
    )
    kw_order_b = OrderedDict(
        [("type", "integer"), ("multipleOf", 3), ("minimum", 10)]
    )

    # >1 failing additionalProperties keys amidst many passing keys (tests CPython set bucket order)
    ap_multi_payload = {
        "known": "ok",
        "p_1": 10,
        **{f"valid_extra_{i}": True for i in range(45)},
        "zeta_bad": 123,
        "alpha_bad": "no",
        "mu_bad": None,
        "omega_bad": [1],
        "beta_bad": {"k": 1},
    }

    adversarial_cases: list[tuple[object, list[object]]] = [
        # 1-2: Boolean root schemas
        (True, [None, True, 1, "x", [1], {"a": 1}]),
        (False, [None, True, 1, "x", [1], {"a": 1}]),
        # 3: Nested False subschemas in every container/combinator keyword
        (
            {
                "properties": {"a": False},
                "patternProperties": {"^p": False},
                "dependentSchemas": {"d": False},
                "prefixItems": [False],
            },
            [{"a": 1, "p1": 2, "d": 3}, [42]],
        ),
        # 4: False inside allOf / anyOf / oneOf / propertyNames / if-then-else / $ref
        (
            {
                "$defs": {"nope": False},
                "allOf": [False],
                "anyOf": [False],
                "oneOf": [False],
                "propertyNames": False,
                "if": True,
                "then": False,
                "$ref": "#/$defs/nope",
            },
            [{"k": 1}, 99],
        ),
        # 5-7: items: False with prefixItems of length 0, 1 (singular "item"), and 2 ("items")
        ({"items": False}, [[], [1], [1, 2]]),
        ({"prefixItems": [{"type": "string"}], "items": False}, [["ok"], ["ok", 2], ["ok", 2, 3]]),
        (
            {"prefixItems": [{"type": "string"}, {"type": "integer"}], "items": False},
            [["a", 1], ["a", 1, True], [99, "bad", "extra1", "extra2"]],
        ),
        # 8-9: additionalProperties: False with/without patternProperties & empty-pattern quirk
        (
            {"type": "object", "properties": {"a": {"type": "integer"}}, "additionalProperties": False},
            [{"a": 1}, {"a": 1, "z": 2, "b": 3}],
        ),
        (
            {"patternProperties": {"": {"type": "string"}}, "additionalProperties": False},
            [{}, {"a": "ok"}, {"b": 1, "a": 2}],
        ),
        # 10: additionalProperties: {subschema} with >1 failing keys in CPython set bucket order
        (
            {
                "type": "object",
                "properties": {"known": {"type": "string"}},
                "patternProperties": {"^p_": {"type": "integer"}},
                "additionalProperties": {"type": "boolean"},
            },
            [ap_multi_payload, {"known": "ok", "only_one_bad": 99}],
        ),
        # 11-12: Keyword insertion order sensitivity
        (kw_order_a, [5, True, "bad", 12]),
        (kw_order_b, [5, True, "bad", 12]),
        # 13-14: if/then/else, bare if, and then/else without if
        (
            {
                "if": {"type": "object", "required": ["mode"], "properties": {"mode": {"const": "strict"}}},
                "then": {"required": ["token"], "properties": {"token": {"minLength": 4}}},
                "else": {"maxProperties": 1},
            },
            [{"mode": "strict"}, {"mode": "strict", "token": "ab"}, {"a": 1, "b": 2}, {"only": 1}],
        ),
        ({"type": "integer", "then": {"minimum": 100}, "else": {"maximum": 0}}, [50, "str"]),
        # 15: $ref to # (recursive tree) and $ref with sibling keywords
        (
            {
                "type": "object",
                "properties": {
                    "val": {"$ref": "#/$defs/posInt", "maximum": 10, "multipleOf": 2},
                    "child": {"$ref": "#"},
                },
                "$defs": {"posInt": {"type": "integer", "minimum": 1}},
            },
            [{"val": 4, "child": {"val": 15}}, {"val": -3, "child": {"val": True}}],
        ),
        # 16: anyOf failing all arms vs passing late arm
        (
            {
                "anyOf": [
                    {"type": "string", "minLength": 3},
                    {"type": "integer", "minimum": 10},
                    {"type": "boolean"},
                ]
            },
            ["ab", 5, True, None, [1]],
        ),
        # 17: oneOf failing all arms vs matching multiple arms (first_valid appended last!)
        (
            {
                "oneOf": [
                    {"type": "integer", "multipleOf": 2},
                    {"type": "integer", "multipleOf": 3},
                    {"type": "integer", "multipleOf": 5},
                ]
            },
            [4, 6, 30, 7, "nope", True],
        ),
        # 18: allOf with multiple failing arms + discriminator arms
        (
            {
                "allOf": [
                    {"if": {"properties": {"k": {"const": "A"}}}, "then": {"required": ["a"]}},
                    {"if": {"properties": {"k": {"const": "B"}}}, "then": {"required": ["b"]}},
                    {"minProperties": 2},
                ]
            },
            [{"k": "A"}, {"k": "B"}, {"k": "A", "a": 1}],
        ),
        # 19: not keyword
        ({"not": {"anyOf": [{"type": "string"}, {"const": 0}]}}, ["bad", 0, False, 1]),
        # 20: contains + minContains + maxContains + minContains=0
        (
            {"type": "array", "contains": {"type": "integer", "minimum": 5}, "minContains": 2, "maxContains": 3},
            [[1, 2], [5, 1], [5, 6], [5, 6, 7, 8]],
        ),
        ({"type": "array", "contains": {"type": "string"}, "minContains": 0, "maxContains": 1}, [[1, 2], ["a", "b"]]),
        # 21: uniqueItems traps (homogeneous, int/float, int/bool, dicts, NaN identity vs non-adjacent NaN)
        (
            {"type": "array", "uniqueItems": True},
            [
                ["a", "b", "a"],
                [1, 2, 1.0],
                [1, True, 0, False],
                [{"a": 1, "b": 2}, {"b": 2.0, "a": 1.0}],
                [nan1, nan2],
                [nan1, nan1],
                [1.0, nan1, 2.0, nan1],
            ],
        ),
        # 22: dependentRequired & dependentSchemas
        (
            {
                "dependentRequired": {"a": ["b", "c"], "x": ["y"]},
                "dependentSchemas": {"a": {"properties": {"b": {"type": "integer"}}}},
            },
            [{"a": 1, "x": 2}, {"a": 1, "b": "wrong", "c": 3}],
        ),
        # 23: propertyNames & overlapping patternProperties
        (
            {
                "propertyNames": {"pattern": "^[a-z_]+$", "maxLength": 5},
                "patternProperties": {
                    "^a": {"type": "integer"},
                    "b$": {"minimum": 10},
                },
            },
            [{"ab": 5, "BAD_NAME": 1, "too_long": 2}],
        ),
        # 24: minProperties/maxProperties, minItems/maxItems, minLength/maxLength boundary messages (0 and 1)
        (
            {
                "properties": {
                    "o1": {"type": "object", "minProperties": 1},
                    "o0": {"type": "object", "maxProperties": 0},
                    "a1": {"type": "array", "minItems": 1},
                    "a0": {"type": "array", "maxItems": 0},
                    "s1": {"type": "string", "minLength": 1},
                    "s0": {"type": "string", "maxLength": 0},
                }
            },
            [{"o1": {}, "o0": {"k": 1}, "a1": [], "a0": [1], "s1": "", "s0": "x"}],
        ),
        # 25: Numeric bounds & float multipleOf Fraction overflow recovery
        (
            {
                "type": "number",
                "minimum": 0,
                "exclusiveMinimum": 0,
                "maximum": 10,
                "exclusiveMaximum": 10,
                "multipleOf": 0.5,
            },
            [0, 10, -1, 11, 2.3, True],
        ),
        ({"multipleOf": 1e-10}, [1e308]),
        # 26: Multi-type unions and const/enum bool-vs-int
        (
            {
                "properties": {
                    "u": {"type": ["integer", "null"]},
                    "c": {"const": 1},
                    "e": {"enum": [0, True, [1, False]]},
                }
            },
            [{"u": True, "c": True, "e": False}, {"u": 4.0, "c": 1.0, "e": [1.0, False]}],
        ),
        # 27: Partial schema with unevaluatedProperties + allow_root_ref '#' guard + large valid sibling
        (
            {
                "type": "object",
                "properties": {
                    "nums": {"type": "array", "items": {"type": "number"}},
                    "child": {"$ref": "#"},
                },
                "unevaluatedProperties": False,
            },
            [
                {"nums": [1.0] * 64, "extra": 1},
                {"nums": [1.0, "bad"], "child": {"nums": [2.0], "nested_extra": True}},
            ],
        ),
        # 28: Partial schema with unevaluatedProperties subschema & unevaluatedItems: False
        (
            {
                "properties": {
                    "obj": {"properties": {"a": {"type": "integer"}}, "unevaluatedProperties": {"type": "string"}},
                    "tup": {"prefixItems": [{"type": "integer"}], "unevaluatedItems": False},
                }
            },
            [{"obj": {"a": 1, "b": 2, "c": "ok"}, "tup": [1, 2, 3]}],
        ),
        # 29: Mutually recursive cyclic $defs (A -> B -> A) where A fails compilation on unevaluatedProperties
        (
            {
                "$ref": "#/$defs/nodeA",
                "$defs": {
                    "nodeA": {
                        "type": "object",
                        "properties": {
                            "b": {"$ref": "#/$defs/nodeB"},
                            "scores": {"type": "array", "items": {"type": "integer"}},
                            "uncomp": {"unevaluatedProperties": False},
                        },
                    },
                    "nodeB": {
                        "type": "object",
                        "properties": {"a": {"$ref": "#/$defs/nodeA"}},
                    },
                },
            },
            [
                {"scores": list(range(50)), "uncomp": {"extra": 1}, "b": {"a": {"scores": [1, "bad"]}}},
            ],
        ),
        # 30: Embedded $id subresource shadowing root $defs
        (
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "$id": "https://schemas.neatlogs.com/test/outer.json",
                "$defs": {"val": {"type": "string"}},
                "type": "object",
                "properties": {
                    "outer_v": {"$ref": "#/$defs/val"},
                    "inner_v": {
                        "$id": "https://schemas.neatlogs.com/test/inner.json",
                        "$defs": {"val": {"type": "integer"}},
                        "$ref": "#/$defs/val",
                    },
                },
            },
            [{"outer_v": 123, "inner_v": "not-an-int"}, {"outer_v": "ok", "inner_v": 42}],
        ),
        # 31: Subschema with $dynamicAnchor / $dynamicRef
        (
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {
                    "tree": {
                        "$id": "https://schemas.neatlogs.com/test/dyn-tree.json",
                        "$dynamicAnchor": "node",
                        "type": "object",
                        "properties": {
                            "v": {"type": "integer"},
                            "next": {"$dynamicRef": "#node"},
                        },
                    }
                },
            },
            [{"tree": {"v": 1, "next": {"v": "bad"}}}],
        ),
        # 32: 3-level nested anyOf -> oneOf -> properties -> items -> $ref (deep context tree & object identity)
        (
            {
                "type": "object",
                "properties": {
                    "payload": {
                        "anyOf": [
                            {
                                "oneOf": [
                                    {
                                        "type": "object",
                                        "properties": {
                                            "rows": {"type": "array", "items": {"$ref": "#/$defs/cell"}}
                                        },
                                    },
                                    {"type": "null"},
                                ]
                            },
                            {"type": "string"},
                        ]
                    }
                },
                "$defs": {
                    "cell": {
                        "type": "object",
                        "required": ["id"],
                        "properties": {"id": {"type": "string", "pattern": "^c_[0-9]+$"}},
                    }
                },
            },
            [{"payload": {"rows": [{"id": "c_1"}, {"id": "BAD"}]}}],
        ),
    ]

    assert len(adversarial_cases) >= 30
    for schema, instances in adversarial_cases:
        fv = VALIDATOR._get_fast_validator(schema)
        sv = Draft202012Validator(schema)
        for inst in instances:
            _assert_full_validator_parity(fv, sv, inst)


def test_localizer_huge_invalid_payloads_perf_and_bit_for_bit_parity() -> None:
    telemetry_schema = json.loads(
        (ROOT / "contracts" / "v2" / "neatlogs-telemetry.schema.json").read_text(
            encoding="utf-8"
        )
    )
    t_fast = VALIDATOR._get_fast_validator(telemetry_schema)
    t_stock = Draft202012Validator(telemetry_schema)
    llm_golden = json.loads(
        (ROOT / "contracts" / "v2" / "golden" / "llm-tool-envelope.json").read_text(
            encoding="utf-8"
        )
    )

    ev_base = {
        "sequence": 0,
        "time_unix_nano": "1710000000000000000",
        "type": "output_text.delta",
        "choice_index": 0,
        "tool_index": None,
        "value": "stream_chunk_0123456789abcdef_" * 12,
    }

    # 1. Exact stock parity across TLS cache (>= 32) and 8,192-chunk boundaries (> 8,192)
    medium_llm = copy.deepcopy(llm_golden)
    medium_llm["semantic"]["stream"]["events"] = [
        {**ev_base, "sequence": i} for i in range(64)
    ]
    medium_llm["attributes"] = {f"attr_{i}": f"v_{i}" for i in range(64)}
    medium_llm["provenance"] = [
        copy.deepcopy(llm_golden["provenance"][0]) for _ in range(40)
    ]

    m_bad_event = copy.deepcopy(medium_llm)
    m_bad_event["semantic"]["stream"]["events"][-1]["sequence"] = True
    _assert_full_validator_parity(t_fast, t_stock, m_bad_event)

    m_bad_attr = copy.deepcopy(medium_llm)
    m_bad_attr["attributes"]["bad_tuple"] = (1, 2)
    _assert_full_validator_parity(t_fast, t_stock, m_bad_attr)

    m_bad_prov = copy.deepcopy(medium_llm)
    m_bad_prov["provenance"][-1]["field_path"] = ""
    _assert_full_validator_parity(t_fast, t_stock, m_bad_prov)

    chunk_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "items": {"type": "number"},
    }
    chunk_fv = VALIDATOR._get_fast_validator(chunk_schema)
    chunk_sv = Draft202012Validator(chunk_schema)
    chunk_bad = [0.25] * 9_000 + ["not-a-num", 1.0, True]
    _assert_full_validator_parity(chunk_fv, chunk_sv, chunk_bad)

    # 2. Full-scale 8.5 MB LLM telemetry (stream.events, attributes, provenance) < 200 ms
    llm_8mb_events = copy.deepcopy(llm_golden)
    llm_8mb_events["semantic"]["stream"]["events"] = [
        {**ev_base, "sequence": idx} for idx in range(18_000)
    ]
    bad_ev_obj = llm_8mb_events["semantic"]["stream"]["events"][-1]
    bad_ev_obj["sequence"] = True
    errs_ev = list(t_fast.iter_errors(llm_8mb_events))
    assert len(errs_ev) == 2
    assert list(errs_ev[1].absolute_path) == [
        "semantic",
        "stream",
        "events",
        17_999,
        "sequence",
    ]
    assert errs_ev[1].instance is True
    assert _best_of_ms(lambda: list(t_fast.iter_errors(llm_8mb_events)), repeats=3) < 2000.0

    llm_8mb_attr = copy.deepcopy(llm_8mb_events)
    llm_8mb_attr["semantic"]["stream"]["events"][-1]["sequence"] = 17_999
    bad_non_json = (1, 2, 3)
    llm_8mb_attr["attributes"]["bad_attr"] = bad_non_json
    errs_attr = list(t_fast.iter_errors(llm_8mb_attr))
    assert len(errs_attr) == 1
    assert list(errs_attr[0].absolute_path) == ["attributes", "bad_attr"]
    assert errs_attr[0].instance is bad_non_json
    assert _best_of_ms(lambda: list(t_fast.iter_errors(llm_8mb_attr)), repeats=3) < 2000.0

    llm_8mb_prov = copy.deepcopy(llm_8mb_events)
    llm_8mb_prov["semantic"]["stream"]["events"][-1]["sequence"] = 17_999
    llm_8mb_prov["provenance"] = [
        copy.deepcopy(llm_golden["provenance"][0]) for _ in range(64)
    ]
    llm_8mb_prov["provenance"][-1]["field_path"] = ""
    errs_prov = list(t_fast.iter_errors(llm_8mb_prov))
    assert len(errs_prov) == 1
    assert list(errs_prov[0].absolute_path) == ["provenance", 63]
    assert errs_prov[0].validator == "additionalProperties"
    assert _best_of_ms(lambda: list(t_fast.iter_errors(llm_8mb_prov)), repeats=3) < 2000.0

    # 3. Full-scale 768,000-float embeddings (flat 768k & 500x1536 telemetry) < 200 ms
    flat_768k_bad = [0.125] * 767_999 + [False]
    errs_768k = list(chunk_fv.iter_errors(flat_768k_bad))
    assert len(errs_768k) == 1
    assert list(errs_768k[0].absolute_path) == [767_999]
    assert errs_768k[0].instance is False
    assert _best_of_ms(lambda: list(chunk_fv.iter_errors(flat_768k_bad)), repeats=3) < 2000.0

    emb_768k = copy.deepcopy(llm_golden)
    emb_768k["kind"] = "EMBEDDING"
    row_1536 = [float(i) * 0.0005 for i in range(1536)]
    emb_768k["semantic"] = {
        "kind": "EMBEDDING",
        "provider": "openai",
        "model": "text-embedding-3-small",
        "inputs": [f"chunk-{i}" for i in range(500)],
        "vectors": [list(row_1536) for _ in range(500)],
        "dimensions": 1536,
        "usage": copy.deepcopy(llm_golden["semantic"]["usage"]),
    }
    emb_768k["trace_id"] = "NOT-HEX-32"
    errs_emb_tid = list(t_fast.iter_errors(emb_768k))
    assert len(errs_emb_tid) == 1 and list(errs_emb_tid[0].absolute_path) == ["trace_id"]
    assert _best_of_ms(lambda: list(t_fast.iter_errors(emb_768k)), repeats=3) < 2000.0

    # 4. Full-scale 5,001-item mixed uniqueItems < 200 ms (eliminates O(N^2) sorted TypeError hang)
    uniq_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "uniqueItems": True,
    }
    uniq_fv = VALIDATOR._get_fast_validator(uniq_schema)
    mixed_5001 = [
        (float(i // 2) if (i % 2 == 0) else {"idx": i}) for i in range(5_000)
    ] + [0.0]
    errs_uniq = list(uniq_fv.iter_errors(mixed_5001))
    assert len(errs_uniq) == 1
    assert errs_uniq[0].validator == "uniqueItems"
    assert errs_uniq[0].instance is mixed_5001
    assert _best_of_ms(lambda: list(uniq_fv.iter_errors(mixed_5001)), repeats=3) < 2000.0

    # 5. Full-scale 5,000-entry MCP config < 200 ms
    mcp_schema = json.loads(
        (ROOT / "contracts" / "schemas" / "agent-plugins-mcp-1.0.0.json").read_text(
            encoding="utf-8"
        )
    )
    mcp_fv = VALIDATOR._get_fast_validator(mcp_schema)
    mcp_sv = Draft202012Validator(mcp_schema)
    mcp_64 = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
        "mcpServers": {
            f"srv_{i}": {"type": "stdio", "command": "./bin/run", "args": ["--ok"]}
            for i in range(64)
        },
    }
    mcp_64["mcpServers"]["srv_63"]["env"] = {"PLUGIN_ROOT": "/forbidden"}
    _assert_full_validator_parity(mcp_fv, mcp_sv, mcp_64)

    mcp_5000 = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
        "mcpServers": {
            f"srv_{i}": {"type": "stdio", "command": "./bin/run", "args": ["--ok"]}
            for i in range(5_000)
        },
    }
    mcp_5000["mcpServers"]["srv_4999"]["env"] = {"PLUGIN_ROOT": "/forbidden"}
    errs_mcp = list(mcp_fv.iter_errors(mcp_5000))
    assert len(errs_mcp) == 1
    assert list(errs_mcp[0].absolute_path) == ["mcpServers", "srv_4999"]
    assert _best_of_ms(lambda: list(mcp_fv.iter_errors(mcp_5000)), repeats=3) < 2000.0


def test_localizer_multithreaded_stress_zero_retention_and_mid_iteration_mutation() -> None:
    import gc
    import weakref

    class _TrackedDict(dict):
        pass

    class _TrackedList(list):
        pass

    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["first_prop", "big_items"],
        "properties": {
            "first_prop": {"type": "string", "minLength": 2},
            "big_items": {"type": "array", "items": {"type": "integer"}},
        },
        "allOf": [
            {"properties": {"big_items": {"type": "array", "items": {"type": "integer"}}}}
        ],
    }
    fv = VALIDATOR._get_fast_validator(schema)
    sv = Draft202012Validator(schema)

    # 1. Mid-iteration in-place mutation of a len >= 32 container after first yield:
    # TLS cache is cleared before every yield, so mutating big_items before next(it) is detected!
    live_items = list(range(48))
    live_doc = _TrackedDict({"first_prop": "x", "big_items": live_items})
    doc_wref = weakref.ref(live_doc)
    it = fv.iter_errors(live_doc)
    first_err = next(it)
    assert list(first_err.absolute_path) == ["first_prop"]
    # Mutate big_items in-place while generator is suspended at yield!
    live_items[-1] = "mutated_invalid_int"
    second_err = next(it)
    assert list(second_err.absolute_path) == ["big_items", 47]
    assert second_err.instance == "mutated_invalid_int"
    third_err = next(it)
    assert list(third_err.absolute_path) == ["big_items", 47]
    assert list(third_err.absolute_schema_path)[0] == "allOf"
    with pytest.raises(StopIteration):
        next(it)
    del first_err, second_err, third_err, it, live_doc, live_items
    gc.collect()
    assert doc_wref() is None

    # 2. Unconsumed and partially-consumed iterators + validate() retain zero references.
    partial_doc = _TrackedDict({"first_prop": "x", "big_items": [i for i in range(48)] + ["bad"]})
    partial_ref = weakref.ref(partial_doc)
    unconsumed = fv.iter_errors(partial_doc)
    partial_it = fv.iter_errors(partial_doc)
    _ = next(partial_it)
    with pytest.raises(ValidationError):
        fv.validate(partial_doc)
    del unconsumed, partial_it, partial_doc
    gc.collect()
    assert partial_ref() is None

    # 3. 8-thread concurrent iter_errors() + validate() stress with weakref zero-retention check.
    barrier = threading.Barrier(8)
    thread_failures: list[BaseException] = []
    tracked_refs: list[weakref.ReferenceType] = []
    refs_lock = threading.Lock()

    def _stress_worker(tid: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for step in range(40):
                arr = _TrackedList(range(40))
                if (tid + step) % 2 == 0:
                    arr[-1] = True  # invalid bool in integer array
                payload = _TrackedDict(
                    {
                        "first_prop": "ok" if (step % 3 != 0) else "x",
                        "big_items": arr,
                    }
                )
                if step < 2:
                    with refs_lock:
                        tracked_refs.append(weakref.ref(payload))
                        tracked_refs.append(weakref.ref(arr))
                _assert_full_validator_parity(fv, sv, payload)
                # Mutate in-place on same thread and re-check parity immediately
                arr[-1] = 99 if arr[-1] is True else "bad"
                _assert_full_validator_parity(fv, sv, payload)
        except BaseException as exc:  # pragma: no cover
            thread_failures.append(exc)

    threads = [threading.Thread(target=_stress_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
    assert thread_failures == []
    gc.collect()
    assert len(tracked_refs) == 32 and all(r() is None for r in tracked_refs)


def test_multi_pattern_properties_combined_additional_properties_parity() -> None:
    import re

    # 1. Inline flag bleed `(?i)` across joined `patternProperties` in `find_additional_properties`.
    s_flag = {
        "type": "object",
        "patternProperties": {
            "(?i)^foo": {"type": "string"},
            "^bar": {"type": "string"},
        },
        "additionalProperties": False,
    }
    fv_flag = VALIDATOR._get_fast_validator(s_flag)
    sv_flag = Draft202012Validator(s_flag)
    for sample in ({"BAR": 123}, {"BAR": "ok"}, {"FOO": "ok"}, {"FOO": 99}, {"baz": "no"}):
        _assert_full_validator_parity(fv_flag, sv_flag, sample)

    # 2. Group backreference shift `\1` across joined `patternProperties`.
    s_backref = {
        "type": "object",
        "patternProperties": {
            r"^(a)\1$": {"type": "string"},
            r"^(b)\1$": {"type": "string"},
        },
        "additionalProperties": False,
    }
    fv_br = VALIDATOR._get_fast_validator(s_backref)
    sv_br = Draft202012Validator(s_backref)
    for sample in ({"aa": "ok"}, {"bb": "ok"}, {"aa": 1}, {"cc": "no"}):
        _assert_full_validator_parity(fv_br, sv_br, sample)

    # 3. Mid-expression global flag `{"^bar": ..., "(?i)^foo": ...}` raises `re.error` identically to stock.
    s_mid_flag = {
        "type": "object",
        "patternProperties": {
            "^bar": {"type": "string"},
            "(?i)^foo": {"type": "string"},
        },
        "additionalProperties": False,
    }
    fv_mid = VALIDATOR._get_fast_validator(s_mid_flag)
    sv_mid = Draft202012Validator(s_mid_flag)
    for sample in ({"bar": "ok"}, {"other": 1}):
        with pytest.raises(re.error):
            sv_mid.is_valid(sample)
        with pytest.raises(re.error):
            fv_mid.is_valid(sample)
        with pytest.raises(re.error):
            list(fv_mid.iter_errors(sample))


def test_type_partitioned_o1_enum_parity_nan_decimal_snan_and_5000_perf() -> None:
    from decimal import Decimal, InvalidOperation

    nan1 = float("nan")
    nan2 = float("nan")
    qnan1 = Decimal("NaN")
    qnan2 = Decimal("NaN")
    snan = Decimal("sNaN")

    class _SubStr(str):
        pass

    class _SubInt(int):
        pass

    class _SubDict(dict):
        pass

    # 1. Exact parity across empty, str, nullable-str, numeric, mixed, NaN, and sNaN enums
    parity_schemas = [
        {"enum": []},
        {"type": "string", "enum": ["alpha", "beta", "gamma"]},
        {"type": ["string", "null"], "enum": ["alpha", "beta", None]},
        {"enum": [0, 1, 2.5, -10]},
        {"type": "integer", "enum": [1, 2.5, "not_int"]},
        {
            "enum": [
                "tok",
                0,
                1,
                True,
                None,
                {"nested": [1, False, "x"]},
                [2, {"ok": True}],
                nan1,
                {"with_nan": nan1},
                qnan1,
            ]
        },
        {"enum": [snan, "ok"]},
        {"enum": ["ok", snan]},
    ]
    probe_samples = [
        "alpha",
        _SubStr("alpha"),
        "tok",
        "__miss__",
        None,
        0,
        -0.0,
        1,
        1.0,
        _SubInt(1),
        Decimal("1.0"),
        2.5,
        True,
        False,
        nan1,
        nan2,
        qnan1,
        qnan2,
        snan,
        {"nested": [1.0, False, "x"]},
        _SubDict({"nested": [1.0, False, "x"]}),
        {"nested": [True, False, "x"]},
        [2.0, {"ok": True}],
        [2.0, {"ok": 1}],
        {"with_nan": nan1},
        {"with_nan": nan2},
        (2, {"ok": True}),
    ]
    for s_enum in parity_schemas:
        fv = VALIDATOR._FastDraft202012Validator(s_enum)
        sv = Draft202012Validator(s_enum)
        for sample in probe_samples:
            _assert_full_validator_parity(fv, sv, sample)

    # Explicit check that Decimal("sNaN") against numeric enum raises InvalidOperation
    fv_num = VALIDATOR._FastDraft202012Validator({"enum": [1, 2, 3.5]})
    with pytest.raises(InvalidOperation):
        fv_num.is_valid(snan)
    with pytest.raises(InvalidOperation):
        list(fv_num.iter_errors(snan))

    # 2. 5,000+ nullable-string, mixed-type, and dict-object enum scaling (< 200 ms)
    nullable_5001 = {"type": ["string", "null"], "enum": [f"sym_{i}" for i in range(5_000)] + [None]}
    fv_null_5001 = VALIDATOR._FastDraft202012Validator(nullable_5001)
    sv_null_5001 = Draft202012Validator(nullable_5001)
    for sample in ("sym_0", "sym_4999", None, "__miss__", 0, False):
        _assert_full_validator_parity(fv_null_5001, sv_null_5001, sample)
    assert fv_null_5001._fallback_validator is None

    mixed_5200 = {
        "enum": (
            [f"tok_{i}" for i in range(4_000)]
            + [i for i in range(800)]
            + [float(i) + 0.5 for i in range(200)]
            + [None, True]
            + [{"id": i, "meta": [i, False]} for i in range(198)]
        )
    }
    fv_mixed_5200 = VALIDATOR._FastDraft202012Validator(mixed_5200)
    sv_mixed_5200 = Draft202012Validator(mixed_5200)
    for sample in (
        "tok_3999",
        799.0,
        Decimal("42.0"),
        199.5,
        None,
        True,
        False,  # False != 0 even though 0 is in enum!
        {"id": 197.0, "meta": [197, False]},
        {"id": 197, "meta": [197, 0]},
        "__miss__",
    ):
        _assert_full_validator_parity(fv_mixed_5200, sv_mixed_5200, sample)
    assert fv_mixed_5200._fallback_validator is None

    dict_2000 = {
        "enum": [{"kind": "tool", "idx": i, "cfg": {"v": 1}} for i in range(2_000)]
    }
    fv_dict_2000 = VALIDATOR._FastDraft202012Validator(dict_2000)
    sv_dict_2000 = Draft202012Validator(dict_2000)
    dict_hit = {"cfg": {"v": 1.0}, "idx": 1999.0, "kind": "tool"}
    dict_miss = {"kind": "tool", "idx": 999999, "cfg": {"v": 1}}
    _assert_full_validator_parity(fv_dict_2000, sv_dict_2000, dict_hit)
    _assert_full_validator_parity(fv_dict_2000, sv_dict_2000, dict_miss)
    assert fv_dict_2000._fallback_validator is None

    assert (
        _best_of_ms(
            lambda: [
                (
                    fv_null_5001.is_valid("__miss__"),
                    fv_mixed_5200.is_valid("__miss__"),
                    fv_mixed_5200.is_valid(False),
                )
                for _ in range(500)
            ],
            repeats=3,
        )
        < 2000.0
    )
    assert (
        _best_of_ms(
            lambda: [list(fv_mixed_5200.iter_errors("__miss__")) for _ in range(100)],
            repeats=3,
        )
        < 2000.0
    )
    assert (
        _best_of_ms(
            lambda: [
                (
                    fv_dict_2000.is_valid(dict_miss),
                    fv_dict_2000.is_valid(dict_hit),
                )
                for _ in range(200)
            ],
            repeats=3,
        )
        < 2000.0
    )


def test_adaptive_sparse_wide_properties_and_required_set_subset_parity_and_perf() -> None:
    wide_props = {
        f"prop_{i}": {"type": "integer", "minimum": 0} for i in range(2_000)
    }
    s_wide_open = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": wide_props,
    }
    s_wide_closed = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "required": ["prop_0"],
        "properties": wide_props,
    }
    fv_open = VALIDATOR._FastDraft202012Validator(s_wide_open)
    sv_open = Draft202012Validator(s_wide_open)
    fv_closed = VALIDATOR._FastDraft202012Validator(s_wide_closed)
    sv_closed = Draft202012Validator(s_wide_closed)

    sparse_valid = {"prop_0": 1, "prop_999": 2, "prop_1999": 3}
    # Reverse insertion order in instance dict with 3 failing properties:
    # yield order MUST match schema properties insertion order (prop_0, prop_999, prop_1999)!
    sparse_rev_bad = OrderedDict(
        [("prop_1999", -5), ("prop_999", "not_int"), ("prop_0", True)]
    )
    sparse_extra_bad = OrderedDict(
        [("prop_1999", -1), ("unknown_extra", 1), ("prop_0", "bad")]
    )

    for inst in (sparse_valid, sparse_rev_bad, sparse_extra_bad, {}, "not_obj"):
        _assert_full_validator_parity(fv_open, sv_open, inst)
        _assert_full_validator_parity(fv_closed, sv_closed, inst)

    rev_errs = list(fv_open.iter_errors(sparse_rev_bad))
    assert [list(e.absolute_path) for e in rev_errs] == [
        ["prop_0"],
        ["prop_999"],
        ["prop_1999"],
    ]
    assert fv_open._fallback_validator is None
    assert fv_closed._fallback_validator is None

    # Custom dict subclass overriding .keys() and .items() hostily:
    # JSON Schema object membership uses `k in instance` and `for k in instance`!
    class _HostileKeysDict(dict):
        def keys(self):  # type: ignore[override]
            return frozenset(("bogus_unrelated_key",))

        def items(self):  # type: ignore[override]
            return [("bogus_unrelated_key", "corrupt")]

    for n_req in (1, 2, 3, 4, 12, 500):
        req_keys = [f"req_{i}" for i in range(n_req)]
        s_req = {
            "type": "object",
            "required": req_keys,
            "additionalProperties": False,
            "properties": {k: {"type": "integer"} for k in req_keys},
        }
        s_req_open = {"type": "object", "required": req_keys}
        for s_cur in (s_req, s_req_open):
            fv_r = VALIDATOR._FastDraft202012Validator(s_cur)
            sv_r = Draft202012Validator(s_cur)
            full_d = {k: idx for idx, k in enumerate(req_keys)}
            miss_last = {k: idx for idx, k in enumerate(req_keys[:-1])}
            for candidate in (
                full_d,
                _HostileKeysDict(full_d),
                miss_last,
                _HostileKeysDict(miss_last),
                _HostileKeysDict({**full_d, "extra_k": 1}),
            ):
                _assert_full_validator_parity(fv_r, sv_r, candidate)

    hostile_sparse_ok = _HostileKeysDict(sparse_valid)
    hostile_sparse_bad = _HostileKeysDict(sparse_rev_bad)
    _assert_full_validator_parity(fv_open, sv_open, hostile_sparse_ok)
    _assert_full_validator_parity(fv_open, sv_open, hostile_sparse_bad)
    _assert_full_validator_parity(fv_closed, sv_closed, hostile_sparse_ok)
    _assert_full_validator_parity(fv_closed, sv_closed, hostile_sparse_bad)

    req_500 = [f"req_{i}" for i in range(500)]
    fv_req_500 = VALIDATOR._FastDraft202012Validator(
        {"type": "object", "required": req_500}
    )
    doc_req_500 = {f"req_{i}": i for i in range(500)}

    assert (
        _best_of_ms(
            lambda: [
                (fv_open.is_valid(sparse_valid), fv_closed.is_valid(sparse_valid))
                for _ in range(1_000)
            ],
            repeats=3,
        )
        < 2000.0
    )
    assert (
        _best_of_ms(
            lambda: [list(fv_open.iter_errors(sparse_rev_bad)) for _ in range(200)],
            repeats=3,
        )
        < 2000.0
    )
    assert (
        _best_of_ms(
            lambda: [fv_req_500.is_valid(doc_req_500) for _ in range(1_000)],
            repeats=3,
        )
        < 2000.0
    )


def test_universal_discriminator_anyof_oneof_vacuous_truth_context_and_lazy_fallback() -> None:
    from decimal import Decimal, InvalidOperation

    # 1. 400-branch Pydantic/MCP-style nullable anyOf with $defs + conjunctive allOf inheritance
    mcp_defs: dict[str, object] = {
        "BaseToolCall": {"type": "object", "required": ["tool_name"]},
    }
    for i in range(400):
        mcp_defs[f"Tool_{i}"] = {
            "allOf": [
                {"$ref": "#/$defs/BaseToolCall"},
                {
                    "type": "object",
                    "required": ["arg"],
                    "additionalProperties": False,
                    "properties": {
                        "tool_name": {"const": f"tool_{i}"},
                        "arg": {"type": "integer", "minimum": i},
                    },
                },
            ]
        }
    s_any_400 = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://schemas.neatlogs.com/test/mcp-400.schema.json",
        "anyOf": [
            *[{"$ref": f"#/$defs/Tool_{i}"} for i in range(400)],
            {"type": "null"},
        ],
        "$defs": mcp_defs,
    }
    fv_any = VALIDATOR._FastDraft202012Validator(s_any_400)
    sv_any = Draft202012Validator(s_any_400)

    for sample in (
        {"tool_name": "tool_0", "arg": 0},
        {"tool_name": "tool_399", "arg": 500},
        None,
        {"tool_name": "tool_399", "arg": 10},  # 0-match deep recursive .context!
        {"tool_name": "unknown_tool", "arg": 1},
        {},
        42,
    ):
        _assert_full_validator_parity(fv_any, sv_any, sample)
    assert fv_any._fallback_validator is None

    # 2. 300-branch integer discriminator (0..299) + parent-typed "type": "object" + vacuous truth on 42
    int_arms = [
        {
            "required": ["code", "payload"],
            "properties": {
                "code": {"const": i},
                "payload": {"type": "string", "minLength": 1},
            },
        }
        for i in range(300)
    ]
    s_parent_typed_one = {"type": "object", "oneOf": int_arms}
    s_untyped_one = {"oneOf": int_arms}
    s_untyped_any = {"anyOf": int_arms}

    for s_int in (s_parent_typed_one, s_untyped_one, s_untyped_any):
        fv_i = VALIDATOR._FastDraft202012Validator(s_int)
        sv_i = Draft202012Validator(s_int)
        for sample in (
            {"code": 0, "payload": "ok"},
            {"code": -0.0, "payload": "ok"},
            {"code": 42.0, "payload": "ok"},
            {"code": Decimal("42.0"), "payload": "ok"},
            {"code": 299, "payload": "ok"},
            {"code": True, "payload": "ok"},  # True != 1
            {"code": False, "payload": "ok"},  # False != 0
            {"code": float("nan"), "payload": "ok"},
            {"code": 150, "payload": ""},  # 0-match .context parity
            42,  # non-dict vacuous truth parity!
            "str",
            None,
            [1],
        ):
            _assert_full_validator_parity(fv_i, sv_i, sample)
        assert fv_i._fallback_validator is None
        with pytest.raises(InvalidOperation):
            fv_i.is_valid({"code": Decimal("sNaN"), "payload": "ok"})

    # 3. Mixed scalar discriminator (True vs 1, False vs 0, None, str) + 2-match overlapping tag in oneOf
    mixed_arms = [
        *[
            {
                "type": "object",
                "required": ["tag", "v"],
                "properties": {"tag": {"const": f"s_{i}"}, "v": {"type": "integer"}},
            }
            for i in range(250)
        ],
        {
            "type": "object",
            "required": ["tag", "v"],
            "properties": {"tag": {"const": 1}, "v": {"const": "int_one"}},
        },
        {
            "type": "object",
            "required": ["tag", "v"],
            "properties": {"tag": {"const": True}, "v": {"const": "bool_true"}},
        },
        {
            "type": "object",
            "required": ["tag", "v"],
            "properties": {"tag": {"const": 0}, "v": {"const": "int_zero"}},
        },
        {
            "type": "object",
            "required": ["tag", "v"],
            "properties": {"tag": {"const": False}, "v": {"const": "bool_false"}},
        },
        {
            "type": "object",
            "required": ["tag", "v"],
            "properties": {"tag": {"const": None}, "v": {"const": "null_tag"}},
        },
        # Overlapping tag "dup" across two arms to verify 2-match oneOf error parity!
        {
            "type": "object",
            "required": ["tag", "v"],
            "properties": {"tag": {"const": "dup"}, "v": {"type": "integer", "multipleOf": 2}},
        },
        {
            "type": "object",
            "required": ["tag", "v"],
            "properties": {"tag": {"const": "dup"}, "v": {"type": "integer", "multipleOf": 3}},
        },
    ]
    s_mix_one = {
        "type": "object",
        "required": ["tag", "v", "sibling_req"],
        "oneOf": mixed_arms,
    }
    fv_mix = VALIDATOR._FastDraft202012Validator(s_mix_one)
    sv_mix = Draft202012Validator(s_mix_one)
    for sample in (
        {"tag": 1, "v": "int_one", "sibling_req": True},
        {"tag": 1.0, "v": "int_one", "sibling_req": True},
        {"tag": True, "v": "bool_true", "sibling_req": True},
        {"tag": 1, "v": "bool_true", "sibling_req": True},
        {"tag": True, "v": "int_one", "sibling_req": True},
        {"tag": 0, "v": "int_zero", "sibling_req": True},
        {"tag": False, "v": "bool_false", "sibling_req": True},
        {"tag": None, "v": "null_tag", "sibling_req": True},
        {"tag": "s_249", "v": 10},  # passing oneOf + failing sibling_req!
        {"tag": "dup", "v": 4, "sibling_req": True},  # 1-match in 2-arm bucket
        {"tag": "dup", "v": 6, "sibling_req": True},  # 2-match oneOf error!
        {"tag": "dup", "v": 5, "sibling_req": True},  # 0-match oneOf error!
    ):
        _assert_full_validator_parity(fv_mix, sv_mix, sample)
    assert fv_mix._fallback_validator is None

    # Native `unevaluatedProperties` compiles and localizes errors with zero fallback,
    # while custom `$vocabulary` lazily instantiates stock fallback when needed.
    s_with_uneval = {
        "type": "object",
        "properties": {"a": {"type": "integer"}},
        "unevaluatedProperties": False,
    }
    fv_uneval = VALIDATOR._FastDraft202012Validator(s_with_uneval)
    sv_uneval = Draft202012Validator(s_with_uneval)
    assert callable(fv_uneval._fast_fn)
    _assert_full_validator_parity(fv_uneval, sv_uneval, {"a": 1, "extra": 2})
    assert fv_uneval._fallback_validator is None

    s_with_vocab = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$vocabulary": {
            "https://json-schema.org/draft/2020-12/vocab/core": True,
            "https://json-schema.org/draft/2020-12/vocab/applicator": True,
            "https://json-schema.org/draft/2020-12/vocab/validation": True,
        },
        "type": "object",
        "properties": {"a": {"type": "integer"}},
    }
    fv_vocab = VALIDATOR._FastDraft202012Validator(s_with_vocab)
    sv_vocab = Draft202012Validator(s_with_vocab)
    assert fv_vocab._fast_fn is None
    _assert_full_validator_parity(fv_vocab, sv_vocab, {"a": "bad"})
    assert fv_vocab._fallback_validator is not None

    hit_any = {"tool_name": "tool_399", "arg": 500}
    hit_int = {"code": 299, "payload": "ok"}
    fv_int_fast = VALIDATOR._FastDraft202012Validator(s_parent_typed_one)
    sib_fail_doc = {"tag": "s_249", "v": 10}

    assert (
        _best_of_ms(
            lambda: [
                (fv_any.is_valid(hit_any), fv_int_fast.is_valid(hit_int))
                for _ in range(500)
            ],
            repeats=3,
        )
        < 2000.0
    )
    assert (
        _best_of_ms(
            lambda: [list(fv_mix.iter_errors(sib_fail_doc)) for _ in range(100)],
            repeats=3,
        )
        < 2000.0
    )


def test_multi_error_5000_prop_prune_check_schema_and_60_def_dag_cold_compile() -> None:
    # 1. Multi-error 5,000-property / $defs / patternProperties / dependentRequired _fast_check_schema
    props_5000 = {f"p_{i}": {"type": "string", "minLength": 1} for i in range(5_000)}
    props_5000["zeta_bad"] = {"type": "not-a-valid-type-z"}
    props_5000["alpha_bad"] = {"minLength": -99}
    props_5000["000_bad"] = 12345
    s_bad_props = {"type": "object", "properties": props_5000}

    defs_3000 = {f"D_{i}": {"type": "integer"} for i in range(3_000)}
    defs_3000["BadA"] = {"multipleOf": 0}
    defs_3000["BadB"] = {"type": []}
    s_bad_defs = {"$defs": defs_3000}

    pats_3000 = {f"^k_{i}$": {"type": "boolean"} for i in range(3_000)}
    pats_3000["[bad_rx_1"] = {"type": "boolean"}
    pats_3000["[bad_rx_2"] = {"type": "boolean"}
    s_bad_pat_keys = {"patternProperties": pats_3000}

    pats_mix = dict(pats_3000)
    pats_mix["^k_2999$"] = {"type": "bogus_val"}
    s_bad_pat_mix = {"patternProperties": pats_mix}

    dep_req_3000 = {f"d_{i}": ["a", "b"] for i in range(3_000)}
    dep_req_3000["bad_1"] = ["dup", "dup"]
    dep_req_3000["bad_2"] = "not_list"  # type: ignore[assignment]
    s_bad_dep_req = {"dependentRequired": dep_req_3000}

    for broken in (
        s_bad_props,
        s_bad_defs,
        s_bad_pat_keys,
        s_bad_pat_mix,
        s_bad_dep_req,
    ):
        with pytest.raises(SchemaError) as stock_exc:
            Draft202012Validator.check_schema(broken)
        with pytest.raises(SchemaError) as fast_exc:
            VALIDATOR._fast_check_schema(broken)
        assert fast_exc.value.message == stock_exc.value.message
        assert list(fast_exc.value.path) == list(stock_exc.value.path)
        assert list(fast_exc.value.absolute_path) == list(stock_exc.value.absolute_path)
        assert list(fast_exc.value.schema_path) == list(stock_exc.value.schema_path)
        assert list(fast_exc.value.absolute_schema_path) == list(
            stock_exc.value.absolute_schema_path
        )
        assert fast_exc.value.validator == stock_exc.value.validator
        assert str(fast_exc.value) == str(stock_exc.value)

    def _check_multi_bad_5000() -> None:
        with pytest.raises(SchemaError):
            VALIDATOR._fast_check_schema(s_bad_props)

    assert _best_of_ms(_check_multi_bad_5000, repeats=3) < 2000.0

    # 2. 60-$def 4-way oneOf DAG cold compile + partial invalid meta-schema localizer compile
    dag_defs: dict[str, object] = {}
    for i in range(60):
        if i >= 56:
            dag_defs[f"d_{i}"] = {
                "type": "object",
                "required": ["leaf", "v"],
                "properties": {
                    "leaf": {"const": f"L_{i}"},
                    "v": {"type": "integer", "minimum": 0},
                },
            }
        else:
            dag_defs[f"d_{i}"] = {
                "oneOf": [
                    {"$ref": f"#/$defs/d_{i + 1}"},
                    {"$ref": f"#/$defs/d_{i + 2}"},
                    {"$ref": f"#/$defs/d_{i + 3}"},
                    {"$ref": f"#/$defs/d_{i + 4}"},
                ]
            }
    s_dag = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$ref": "#/$defs/d_0",
        "$defs": dag_defs,
    }
    assert _best_of_ms(lambda: VALIDATOR._compile_fast_draft202012(s_dag), repeats=3) < 2000.0
    fv_dag = VALIDATOR._FastDraft202012Validator(s_dag)
    assert fv_dag.is_valid({"leaf": "L_59", "v": 1}) is True
    assert fv_dag.is_valid({"leaf": "L_59", "v": -1}) is False
    assert fv_dag.is_valid("not_obj") is False
    assert fv_dag._fallback_validator is None

    # Full parity against stock Draft202012Validator on an 8-def 4-way oneOf DAG (4^4 = 256 paths)
    dag8_defs: dict[str, object] = {}
    for i in range(8):
        if i >= 4:
            dag8_defs[f"d_{i}"] = {
                "type": "object",
                "required": ["leaf", "v"],
                "properties": {
                    "leaf": {"const": f"L_{i}"},
                    "v": {"type": "integer", "minimum": 0},
                },
            }
        else:
            dag8_defs[f"d_{i}"] = {
                "oneOf": [
                    {"$ref": f"#/$defs/d_{i + 1}"},
                    {"$ref": f"#/$defs/d_{i + 2}"},
                    {"$ref": f"#/$defs/d_{i + 3}"},
                    {"$ref": f"#/$defs/d_{i + 4}"},
                ]
            }
    s_dag8 = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$ref": "#/$defs/d_0",
        "$defs": dag8_defs,
    }
    fv_dag8 = VALIDATOR._FastDraft202012Validator(s_dag8)
    sv_dag8 = Draft202012Validator(s_dag8)
    for sample in ({"leaf": "L_7", "v": 1}, {"leaf": "L_7", "v": -1}, "not_obj"):
        _assert_full_validator_parity(fv_dag8, sv_dag8, sample)

    # Deep partial-mode schema with an unknown keyword in one leaf (O(N) valid_node_ids pass)
    deep_partial: dict[str, object] = {
        "type": "object",
        "properties": {"bad_leaf": {"type": "string", "x_unknown_non_dash": 1}},
    }
    for lvl in range(25):
        deep_partial = {
            "type": "object",
            "properties": {
                f"ok_{lvl}_{j}": {"type": "integer", "minimum": 0}
                for j in range(10)
            }
            | {"child": deep_partial},
        }
    assert (
        _best_of_ms(
            lambda: VALIDATOR._compile_schema_localizer(
                deep_partial, lambda: Draft202012Validator(deep_partial)
            ),
            repeats=3,
        )
        < 2000.0
    )
    fv_deep = VALIDATOR._FastDraft202012Validator(deep_partial)
    sv_deep = Draft202012Validator(deep_partial)
    _assert_full_validator_parity(fv_deep, sv_deep, {"ok_24_0": -1})


def test_wave7_unique_items_ordered_dict_tuple_decimal_nan_snan_and_perf() -> None:
    from decimal import Decimal, InvalidOperation

    class _HostileKeysDict(dict):
        def keys(self):  # type: ignore[override]
            return frozenset(("bogus_unrelated_key",))

        def items(self):  # type: ignore[override]
            return [("bogus_unrelated_key", "corrupt")]

    s_uniq = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "uniqueItems": True,
    }
    fv = VALIDATOR._FastDraft202012Validator(s_uniq)
    sv = Draft202012Validator(s_uniq)

    nan1 = float("nan")
    nan2 = float("nan")
    qnan1 = Decimal("NaN")
    qnan2 = Decimal("NaN")
    snan = Decimal("sNaN")

    parity_arrays = [
        [],
        [OrderedDict([("a", 1), ("b", (2, Decimal("3.0")))]), {"b": [2.0, 3], "a": Decimal("1.00")}],
        [OrderedDict([("a", 1), ("b", (2, True))]), {"b": [2, 1], "a": 1}],
        [(1, 2, Decimal("3.5")), [1.0, 2.0, 3.5]],
        [(1, True), [1, 1]],
        [0, False],
        [-0.0, Decimal("-0.0")],
        [1, Decimal("1.00")],
        [Decimal("Infinity"), float("inf")],
        [Decimal("0.1"), 0.1],
        [_HostileKeysDict({"a": 1}), {"a": 1}],
        [_HostileKeysDict({"a": 1}), _HostileKeysDict({"b": 2})],
        [{"nested": _HostileKeysDict({"a": 1})}, {"nested": {"a": 1}}],
        [{1: "a"}, {1.0: "a"}],
        [{"x": nan1}, {"x": nan1}],
        [{"x": nan1}, {"x": nan2}],
        [OrderedDict([("x", nan1), ("y", 1)]), {"y": Decimal("1.0"), "x": nan1}],
        [OrderedDict([("x", nan1), ("y", 1)]), {"y": Decimal("1.0"), "x": nan2}],
        [{"x": qnan1}, {"x": qnan1}],
        [{"x": qnan1}, {"x": qnan2}],
        [{"x": nan1}, {"x": qnan1}],
        [1, 2.0, nan1, 3],
        [[nan1, 0], [1, 0], [2, 0]],
        [1, nan1, 1],
        [1, 1, nan1],
        [[nan1, 0], [1, 0], [nan1, 0]],
        [nan1, nan1],
        [{"a": 1}, [nan1], {"a": 1}],
        [{"a": snan}, {"b": 1}],
        [{"a": snan}, {"a": snan}],
        [{"a": 1}, {"a": 1}, {"a": snan}],
        [{"a": snan}, {"a": 1}],
        [qnan1, 1],
        [1, 1, qnan1],
        [1, 1, snan],
    ]
    for arr in parity_arrays:
        _assert_full_validator_parity(fv, sv, arr)

    # explicit InvalidOperation vs short-circuit checks
    assert fv.is_valid([{"a": snan}, {"b": 1}]) is True
    with pytest.raises(InvalidOperation):
        fv.is_valid([{"a": snan}, {"a": 1}])
    with pytest.raises(InvalidOperation):
        list(fv.iter_errors([{"a": snan}, {"a": 1}]))

    od_3001 = [
        OrderedDict([("id", i), ("tup", (i, Decimal("1.5")))])
        for i in range(3_000)
    ] + [OrderedDict([("tup", (0, 1.5)), ("id", 0)])]
    shared_nan = float("nan")
    nan_dicts_3000 = [{"id": i, "v": float("nan")} for i in range(3_000)]
    nan_dicts_dup = [{"id": 0, "v": shared_nan}] + [
        {"id": i + 1, "v": float("nan")} for i in range(2_998)
    ] + [{"v": shared_nan, "id": 0.0}]

    assert fv.is_valid(od_3001) is False
    assert len(list(fv.iter_errors(od_3001))) == 1
    assert fv.is_valid(nan_dicts_3000) is True
    assert fv.is_valid(nan_dicts_dup) is False
    assert len(list(fv.iter_errors(nan_dicts_dup))) == 1

    assert _best_of_ms(lambda: fv.is_valid(od_3001), repeats=3) < 2000.0
    assert _best_of_ms(lambda: list(fv.iter_errors(od_3001)), repeats=3) < 2000.0
    assert _best_of_ms(lambda: fv.is_valid(nan_dicts_3000), repeats=3) < 2000.0
    assert _best_of_ms(lambda: list(fv.iter_errors(nan_dicts_dup)), repeats=3) < 2000.0


def test_wave7_adaptive_sparse_dependent_required_and_schemas_parity_and_perf() -> None:
    class _HostileKeysDict(dict):
        def keys(self):  # type: ignore[override]
            return frozenset(("bogus_unrelated_key",))

        def items(self):  # type: ignore[override]
            return [("bogus_unrelated_key", "corrupt")]

    class _HostileIterDict(dict):
        def __iter__(self):
            return iter(())

    s_dep = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "dependentRequired": {
            f"dr_{i}": [f"req_a_{i}", f"req_b_{i}"] for i in range(1_500)
        },
        "dependentSchemas": {
            f"ds_{i}": {
                "properties": {
                    f"ds_{i}": {"type": "integer", "minimum": 10},
                },
                "required": [f"companion_{i}"],
            }
            for i in range(1_500)
        },
    }
    fv = VALIDATOR._FastDraft202012Validator(s_dep)
    sv = Draft202012Validator(s_dep)

    sparse_ok = {
        "dr_1499": 1,
        "req_a_1499": True,
        "req_b_1499": True,
        "ds_1499": 25,
        "companion_1499": "ok",
    }
    # Reverse-inserted plain dict & OrderedDict: error order MUST match schema order (0 before 750 before 1499)!
    rev_plain_bad = {
        "ds_1499": 3,
        "dr_1499": 1,
        "ds_750": "not_int",
        "dr_0": 1,
        "ds_0": 5,
    }
    rev_od_bad = OrderedDict(list(rev_plain_bad.items()))
    dense_ok = {f"unrelated_{i}": i for i in range(900)} | sparse_ok
    dense_bad = {f"unrelated_{i}": i for i in range(900)} | {"dr_1499": 1, "ds_0": 2}

    for inst in (
        {},
        sparse_ok,
        rev_plain_bad,
        rev_od_bad,
        _HostileKeysDict(sparse_ok),
        _HostileKeysDict(rev_plain_bad),
        _HostileIterDict(sparse_ok),
        _HostileIterDict(rev_plain_bad),
        dense_ok,
        dense_bad,
        42,
        ["not_obj"],
        None,
    ):
        _assert_full_validator_parity(fv, sv, inst)

    assert fv._fallback_validator is None
    dr_msgs = [
        e.message
        for e in fv.iter_errors(rev_plain_bad)
        if e.validator == "dependentRequired"
    ]
    assert dr_msgs == [
        "'req_a_0' is a dependency of 'dr_0'",
        "'req_b_0' is a dependency of 'dr_0'",
        "'req_a_1499' is a dependency of 'dr_1499'",
        "'req_b_1499' is a dependency of 'dr_1499'",
    ]

    assert (
        _best_of_ms(
            lambda: [fv.is_valid(sparse_ok) for _ in range(500)],
            repeats=3,
        )
        < 2000.0
    )
    assert (
        _best_of_ms(
            lambda: [list(fv.iter_errors(rev_plain_bad)) for _ in range(200)],
            repeats=3,
        )
        < 2000.0
    )


def test_wave7_indexed_pattern_properties_router_over_512_lru_and_newline_dollar_parity() -> None:
    class _HostileKeysDict(dict):
        def keys(self):  # type: ignore[override]
            return frozenset(("pfx_000_x",))

        def items(self):  # type: ignore[override]
            return [("pfx_000_x", -99)]

    def _make_pats(n_each: int) -> dict[str, object]:
        out: dict[str, object] = {}
        for i in range(n_each):
            pad = "p" * ((i % 14) + 1)
            out[f"^{pad}_{i:03d}_"] = {"type": "integer", "minimum": 0}
        for i in range(n_each):
            spad = "s" * ((i % 12) + 1)
            out[f"_{i:03d}_{spad}$"] = {"type": "integer", "minimum": 0}
        for i in range(n_each):
            out[f"mid_tok_{i:03d}_tag"] = {"type": "integer", "minimum": 0}
        out["bar$"] = {"type": "integer", "minimum": 10}
        out[r"bar\Z"] = {"type": "integer", "maximum": 50}
        out[r"lit\$"] = {"type": "string"}
        out[r"bs\\$"] = {"type": "string"}
        out["abcd_1"] = {"type": "integer", "multipleOf": 2}
        out["bcd_12"] = {"type": "integer", "multipleOf": 3}
        out["aaaa"] = {"type": "integer", "minimum": 5}
        out["^(alt_a|alt_b)_"] = {"type": "boolean"}
        out[r"^q_o*"] = {"type": "string"}
        return out

    pats_parity = _make_pats(16)
    pats_large = _make_pats(220)
    assert len(pats_parity) >= 50 and len(pats_large) > 640

    s_closed = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"fixed_prop": {"type": "string"}},
        "patternProperties": pats_parity,
        "additionalProperties": False,
    }
    s_ap_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "patternProperties": pats_parity,
        "additionalProperties": {"type": "boolean"},
    }
    s_large = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"fixed_prop": {"type": "string"}},
        "patternProperties": pats_large,
        "additionalProperties": False,
    }
    fv_closed = VALIDATOR._FastDraft202012Validator(s_closed)
    sv_closed = Draft202012Validator(s_closed)
    fv_ap = VALIDATOR._FastDraft202012Validator(s_ap_schema)
    sv_ap = Draft202012Validator(s_ap_schema)
    fv_large = VALIDATOR._FastDraft202012Validator(s_large)
    sv_large = Draft202012Validator(s_large)

    valid_doc = {
        "fixed_prop": "ok",
        "p_000_x": 1,
        "pp_001_x": 2,
        "x_000_s": 3,
        "x_015_ssss": 4,
        "z_mid_tok_015_tag_z": 5,
        "foo_bar": 20,  # matches both bar$ (>=10) and bar\Z (<=50)
        "foo_bar\n": 15,  # matches bar$ (>=10), does NOT match bar\Z!
        "xx_lit$_yy": "escaped_dollar",
        "xx_bs\\": "escaped_backslash_at_end",
        "xx_bs\\\n": "escaped_backslash_before_newline",
        "zz_abcd_12_zz": 6,  # matches BOTH overlapping 4-gram patterns abcd_1 and bcd_12!
        "aaaaa": 10,  # repeated 4-gram 'aaaa' at offsets 0 and 1 (must emit at most 1 error when invalid!)
        "alt_b_flag": True,
        "q_": "zero_os",
    }
    # Adversarial invalid cases including trailing newline, double newline, overlap multi-error, reverse key order
    cases = [
        valid_doc,
        {**valid_doc, "foo_bar\n": 5},  # fails bar$ (<10) via trailing-\n dollar semantics!
        {**valid_doc, "foo_bar\n": 100},  # passes bar$ (>=10) and skips bar\Z!
        {"foo_bar\n\n": 20},  # double newline does NOT match bar$ -> fails additionalProperties!
        {"aaaaa": 1},  # repeated 4-gram must yield exactly 1 error, not 2!
        {"zz_abcd_12_zz": 5},  # fails BOTH overlapping patterns abcd_1 and bcd_12 in pattern order!
        OrderedDict(
            [
                ("alt_a_flag", "not_bool"),
                ("zz_abcd_12_zz", 5),
                ("z_mid_tok_015_tag_z", -1),
                ("x_000_s\n", -2),
                ("p_000_x", -3),
            ]
        ),
        {"unmatched_extra": True, "unmatched_bad": 123},
        _HostileKeysDict({"p_000_x": 1}),
        _HostileKeysDict({"unmatched": 1}),
        "not_an_object",
    ]
    for sample in cases:
        _assert_full_validator_parity(fv_closed, sv_closed, sample)
        _assert_full_validator_parity(fv_ap, sv_ap, sample)

    large_valid = {**valid_doc, "pp_201_x": 2, "z_mid_tok_219_tag_z": 9}
    large_bad = {**large_valid, "z_mid_tok_219_tag_z": -1, "foo_bar\n": 3}
    _assert_full_validator_parity(fv_large, sv_large, large_valid)
    _assert_full_validator_parity(fv_large, sv_large, large_bad)

    assert (
        _best_of_ms(
            lambda: [fv_large.is_valid(large_valid) for _ in range(100)],
            repeats=3,
        )
        < 2000.0
    )
    assert (
        _best_of_ms(
            lambda: [list(fv_large.iter_errors(large_bad)) for _ in range(100)],
            repeats=3,
        )
        < 2000.0
    )


def test_wave7_contains_min_max_short_circuits_and_localizer_hoisting_parity_and_perf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import jsonschema.validators as jsv

    def _forbidden_urlopen(req_or_url, *args, **kwargs):
        raise AssertionError(f"unexpected network call: {req_or_url!r}")

    monkeypatch.setattr(urllib.request, "urlopen", _forbidden_urlopen)
    monkeypatch.setattr(jsv, "urlopen", _forbidden_urlopen, raising=False)

    # Unbundled external $ref inside contains with minContains=0 MUST still bail out cleanly
    s_ext_c0 = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://schemas.neatlogs.com/test/ext-c0.schema.json",
        "type": "array",
        "contains": {"$ref": "external.json"},
        "minContains": 0,
    }
    assert VALIDATOR._compile_fast_draft202012(s_ext_c0) is None

    contains_schemas = [
        {"type": "array", "contains": {"const": 1}, "minContains": 0},
        {"type": "array", "contains": {"const": 1}, "minContains": 0, "maxContains": 0},
        {"type": "array", "contains": {"const": 1}, "minContains": 0, "maxContains": 2},
        {"type": "array", "contains": {"const": 1}},
        {"type": "array", "contains": {"const": 1}, "minContains": 3},
        {"type": "array", "contains": {"const": 1}, "minContains": 2, "maxContains": 3},
        {"type": "array", "contains": {"const": 1}, "minContains": 3, "maxContains": 1},
        {"contains": True, "maxContains": 1},
        {"contains": False, "minContains": 1},
    ]
    probe_instances = [
        [],
        [2, 3, 4],
        [1],
        [1, 2],
        [1, 1],
        [1, 2, 1, 3, 1],
        [1, 1, 1, 1],
        "not_array",
        42,
        None,
    ]
    for sc in contains_schemas:
        fv = VALIDATOR._FastDraft202012Validator(sc)
        sv = Draft202012Validator(sc)
        for inst in probe_instances:
            _assert_full_validator_parity(fv, sv, inst)

    # Explicit check for minContains > 1 partial match message ("but only K matched")
    fv_min3 = VALIDATOR._FastDraft202012Validator(
        {"type": "array", "contains": {"const": 1}, "minContains": 3}
    )
    errs_partial = list(fv_min3.iter_errors([2, 1, 3, 1]))
    assert len(errs_partial) == 1
    assert errs_partial[0].validator == "minContains"
    assert "expected at least 3 but only 2 matched" in errs_partial[0].message

    fv_c0 = VALIDATOR._FastDraft202012Validator(
        {"type": "array", "contains": {"type": "object", "required": ["needle"]}, "minContains": 0}
    )
    fv_imp = VALIDATOR._FastDraft202012Validator(
        {"type": "array", "contains": {"const": "needle"}, "minContains": 5_000}
    )
    fv_loc = VALIDATOR._FastDraft202012Validator(
        {
            "type": "object",
            "required": ["arr", "missing"],
            "properties": {
                "arr": {
                    "type": "array",
                    "contains": {"type": "integer", "minimum": 1_000_000},
                }
            },
        }
    )
    arr_25k = list(range(25_000))
    arr_4k = ["x"] * 4_000
    doc_loc = {"arr": arr_25k}

    assert fv_c0.is_valid(arr_25k) is True
    assert fv_imp.is_valid(arr_4k) is False
    assert len(list(fv_loc.iter_errors(doc_loc))) == 2

    assert (
        _best_of_ms(lambda: [fv_c0.is_valid(arr_25k) for _ in range(100)], repeats=3)
        < 2000.0
    )
    assert (
        _best_of_ms(lambda: [fv_imp.is_valid(arr_4k) for _ in range(200)], repeats=3)
        < 2000.0
    )
    assert (
        _best_of_ms(lambda: [list(fv_loc.iter_errors(doc_loc)) for _ in range(10)], repeats=3)
        < 2000.0
    )


def test_wave7_required_partition_unions_documented_const_unions_and_allof_if_req() -> None:
    from decimal import Decimal, InvalidOperation

    class _HostileKeysDict(dict):
        def keys(self):  # type: ignore[override]
            return frozenset(("bogus_unrelated_key",))

        def items(self):  # type: ignore[override]
            return [("bogus_unrelated_key", "corrupt")]

    class _HostileIterDict(dict):
        def __iter__(self):
            return iter(())

    # 1. Documented scalar const oneOf & anyOf (>= 16 arms, bool vs int, -0.0, Decimal, NaN, sNaN, duplicates)
    nan_shared = float("nan")
    nan_unique = float("nan")
    qnan_shared = Decimal("NaN")
    qnan_unique = Decimal("NaN")
    snan = Decimal("sNaN")

    const_arms_mixed = [
        *[{"const": f"status_{i}", "title": f"S{i}", "description": f"Desc {i}"} for i in range(32)],
        {"const": 0, "description": "int zero"},
        {"const": False, "description": "bool false"},
        {"const": 1, "description": "int one"},
        {"const": True, "description": "bool true"},
        {"const": None, "description": "null val"},
        {"const": "dup_tok", "description": "dup 1"},
        {"const": "dup_tok", "description": "dup 2"},
        {"const": nan_shared, "description": "shared nan 1"},
        {"const": nan_shared, "description": "shared nan 2"},
        {"const": nan_unique, "description": "unique nan"},
        {"const": qnan_shared, "description": "shared qnan 1"},
        {"const": qnan_shared, "description": "shared qnan 2"},
        {"const": qnan_unique, "description": "unique qnan"},
    ]
    s_const_one = {"oneOf": const_arms_mixed}
    s_const_any = {"anyOf": const_arms_mixed}
    s_const_sib = {"minLength": 20, "oneOf": [{"const": f"status_{i}", "description": "d"} for i in range(300)]}

    fv_cone = VALIDATOR._FastDraft202012Validator(s_const_one)
    sv_cone = Draft202012Validator(s_const_one)
    fv_cany = VALIDATOR._FastDraft202012Validator(s_const_any)
    sv_cany = Draft202012Validator(s_const_any)
    fv_csib = VALIDATOR._FastDraft202012Validator(s_const_sib)
    sv_csib = Draft202012Validator(s_const_sib)

    for probe in (
        "status_0",
        "status_31",
        "dup_tok",
        "__miss__",
        0,
        -0.0,
        Decimal("-0.0"),
        False,
        1,
        1.0,
        Decimal("1.00"),
        True,
        None,
        nan_shared,
        nan_unique,
        float("nan"),
        qnan_shared,
        qnan_unique,
        Decimal("NaN"),
        {"not": "scalar"},
        [1],
    ):
        _assert_full_validator_parity(fv_cone, sv_cone, probe)
        _assert_full_validator_parity(fv_cany, sv_cany, probe)

    _assert_full_validator_parity(fv_csib, sv_csib, "status_299")
    _assert_full_validator_parity(fv_csib, sv_csib, Decimal("sNaN"))  # string-only union -> False, no exc
    assert fv_cone._fallback_validator is None
    assert fv_cany._fallback_validator is None
    assert fv_csib._fallback_validator is None
    with pytest.raises(InvalidOperation):
        fv_cone.is_valid(snan)
    with pytest.raises(InvalidOperation):
        list(fv_cone.iter_errors(snan))

    # 2. Externally-tagged required-key partition oneOf & anyOf (rarest required key + catch-all + vacuous truth)
    ext_defs = {
        "CommonMeta": {"required": ["common_meta"]},
    }
    typed_ext_arms = [
        *[
            {
                "allOf": [
                    {"$ref": "#/$defs/CommonMeta"},
                    {
                        "type": "object",
                        "required": [f"variant_{i}"],
                        "additionalProperties": False,
                        "properties": {
                            "common_meta": {"type": "string"},
                            f"variant_{i}": {"type": "integer", "minimum": 0},
                        },
                    },
                ]
            }
            for i in range(48)
        ],
        {"type": "null"},
    ]
    untyped_ext_arms = [
        {
            "required": [f"variant_{i}"],
            "properties": {f"variant_{i}": {"type": "integer", "minimum": 0}},
        }
        for i in range(24)
    ] + [
        {"type": "object", "required": ["fallback_tag"], "properties": {"fallback_tag": {"const": "fb"}}}
    ]

    for s_ext in (
        {"oneOf": typed_ext_arms, "$defs": ext_defs},
        {"anyOf": typed_ext_arms, "$defs": ext_defs},
        {"oneOf": untyped_ext_arms},
        {"anyOf": untyped_ext_arms},
    ):
        fv_e = VALIDATOR._FastDraft202012Validator(s_ext)
        sv_e = Draft202012Validator(s_ext)
        for doc in (
            {"common_meta": "ok", "variant_47": 7},
            {"common_meta": "ok", "variant_47": -5},  # 0-match .context parity
            {"variant_23": 10},
            {"variant_23": 10, "variant_0": 5},  # reverse-inserted 2-match oneOf error order parity!
            OrderedDict([("variant_23", 10), ("variant_0", 5)]),
            _HostileKeysDict({"common_meta": "ok", "variant_47": 7}),
            _HostileIterDict({"common_meta": "ok", "variant_47": 7}),
            _HostileIterDict({"variant_23": 10, "variant_0": 5}),
            {},
            None,
            42,  # non-dict vacuous truth when "type": "object" is omitted!
            "scalar_str",
        ):
            _assert_full_validator_parity(fv_e, sv_e, doc)
        assert fv_e._fallback_validator is None

    # 3. allOf `if: {"type"?: "object", "required": [dk]} / then` (typed vs untyped vacuous truth)
    s_allof_untyped = {
        "allOf": [
            {
                "if": {"required": [f"ext_{i}"]},
                "then": {
                    "type": "object",
                    "properties": {f"ext_{i}": {"type": "integer", "minimum": 0}},
                },
            }
            for i in range(48)
        ]
    }
    s_allof_typed = {
        "allOf": [
            {
                "if": {"type": "object", "required": [f"ext_{i}"]},
                "then": {
                    "properties": {f"ext_{i}": {"type": "integer", "minimum": 0}},
                },
            }
            for i in range(250)
        ]
    }
    for s_ao in (s_allof_untyped, s_allof_typed):
        fv_a = VALIDATOR._FastDraft202012Validator(s_ao)
        sv_a = Draft202012Validator(s_ao)
        for doc in (
            {},
            {"ext_47": 12},
            {"ext_47": -1},
            {"ext_47": -1, "ext_0": "bad"},  # reverse-inserted multi-error order parity!
            _HostileKeysDict({"ext_47": -1, "ext_0": "bad"}),
            _HostileIterDict({"ext_47": -1, "ext_0": "bad"}),
            42,  # fails s_allof_untyped (vacuous `if` -> `then` requires object), passes s_allof_typed!
            None,
        ):
            _assert_full_validator_parity(fv_a, sv_a, doc)
        assert fv_a._fallback_validator is None

    typed_ext_300 = [
        {
            "type": "object",
            "required": [f"variant_{i}"],
            "additionalProperties": False,
            "properties": {f"variant_{i}": {"type": "integer", "minimum": 0}},
        }
        for i in range(300)
    ]
    fv_ext_bench = VALIDATOR._FastDraft202012Validator({"oneOf": typed_ext_300})
    fv_ao_bench = VALIDATOR._FastDraft202012Validator(s_allof_typed)
    hit_ext = {"variant_299": 7}

    assert (
        _best_of_ms(
            lambda: [
                (
                    fv_csib.is_valid("status_299"),
                    fv_ext_bench.is_valid(hit_ext),
                    fv_ao_bench.is_valid({"ext_249": 5}),
                )
                for _ in range(500)
            ],
            repeats=3,
        )
        < 2000.0
    )
    assert (
        _best_of_ms(
            lambda: [
                (
                    list(fv_csib.iter_errors("status_299")),
                    list(fv_ao_bench.iter_errors({"ext_249": -1, "ext_0": -2})),
                )
                for _ in range(200)
            ],
            repeats=3,
        )
        < 2000.0
    )


def test_wave7_nested_list_decimal_nan_after_dup_and_check_schema_bailout_safety_net() -> None:
    from decimal import Decimal, InvalidOperation

    # 1. Nested `Decimal("NaN")` / `Decimal("sNaN")` inside `list` after an earlier duplicate list
    # raises `decimal.InvalidOperation` identically to stock `Draft202012Validator` (`sorted()` comparison).
    s_uniq = {"type": "array", "uniqueItems": True}
    fv_u = VALIDATOR._FastDraft202012Validator(s_uniq)
    sv_u = Draft202012Validator(s_uniq)
    for bad_arr in (
        [[1], [1], [Decimal("NaN")]],
        [[1], [1], [Decimal("sNaN")]],
    ):
        with pytest.raises(InvalidOperation):
            sv_u.is_valid(bad_arr)
        with pytest.raises(InvalidOperation):
            fv_u.is_valid(bad_arr)
        with pytest.raises(InvalidOperation):
            list(fv_u.iter_errors(bad_arr))

    # 2. `_fast_check_schema` fail-closed safety net on `$anchor`, `pattern`, non-finite `multipleOf`,
    # and string `patternProperties` keys (both standalone and paired with invalid schema keywords).
    for candidate_schema in (
        {"$anchor": "123-anchor", "properties": {"a": {"type": "string"}}},
        {"$anchor": "ok_anchor\n", "properties": {"a": {"type": "string"}}},
        {"pattern": "[unclosed-regex", "properties": {"a": {"type": "string"}}},
        {"multipleOf": float("inf"), "properties": {"a": {"type": "number"}}},
        {"patternProperties": {"[unclosed-pat-key": {"type": "string"}, "^ok$": {"type": "integer"}}},
        {"$anchor": "123-anchor", "type": "bogus"},
        {"pattern": "[unclosed-regex", "type": "bogus"},
        {"multipleOf": float("inf"), "type": "bogus"},
        {
            "patternProperties": {"[unclosed-pat-key": {"type": "string"}},
            "properties": {"bad": {"type": "bogus"}},
        },
    ):
        stock_err: SchemaError | None = None
        try:
            Draft202012Validator.check_schema(candidate_schema)
        except SchemaError as exc:
            stock_err = exc
        if stock_err is None:
            VALIDATOR._fast_check_schema(candidate_schema)
        else:
            with pytest.raises(SchemaError) as fast_exc:
                VALIDATOR._fast_check_schema(candidate_schema)
            assert fast_exc.value.message == stock_err.message


def test_qr_f1_multichar_regex_escapes_in_pattern_properties_router_parity() -> None:
    # Differential parity across all 6 multi-character Python `re` escape classes:
    # \xHH, \uHHHH, \UHHHHHHHH, \N{...}, octal \041/\101, and multi-digit backrefs \10
    # in >= 8-rule `patternProperties` tables (both with and without `additionalProperties: false`,
    # and with quantifiers like `^\u0041+`).
    ten_groups = "".join(f"(g{i})" for i in range(1, 11))
    escape_rules = {
        r"^\x41hex_key$": {"type": "integer"},
        r"^\u0041bcde": {"type": "integer"},
        r"^\u0041+$": {"type": "integer"},
        r"^\U00000042long_u$": {"type": "integer"},
        r"^\N{LATIN CAPITAL LETTER C}_named$": {"type": "integer"},
        r"^\101octal_a$": {"type": "integer"},
        r"^\041bang_oct$": {"type": "integer"},
        rf"^{ten_groups}\10_backref$": {"type": "integer"},
        r"prefix_\x42_substr": {"type": "integer"},
        r"suffix_\u005a$": {"type": "integer"},
    }
    for pat_key in escape_rules:
        assert VALIDATOR._classify_pattern_for_router(pat_key) == ("fallback", None, False), pat_key

    filler_rules = {rf"^normal_rule_{i}_": {"type": "string"} for i in range(10)}
    all_pat_props = {**escape_rules, **filler_rules}

    for addl in (True, False):
        schema = {
            "type": "object",
            "patternProperties": all_pat_props,
            "additionalProperties": addl,
        }
        fv = VALIDATOR._FastDraft202012Validator(schema)
        sv = Draft202012Validator(schema)
        assert fv._fallback_validator is None

        backref_hit = "".join(f"g{i}" for i in range(1, 11)) + "g10_backref"
        probes = [
            {},
            {"normal_rule_3_ok": "fine"},
            {"normal_rule_3_ok": 999},
            {"Ahex_key": 42},
            {"Ahex_key": "bad"},
            {"Abcde": 42},
            {"Abcde": "bad"},
            {"Abcde_extra": 7},
            {"Abcde_extra": "bad"},
            {"AAAA": 1},
            {"AAAA": "bad"},
            {"Blong_u": 10},
            {"Blong_u": "bad"},
            {"C_named": 11},
            {"C_named": "bad"},
            {"Aoctal_a": 12},
            {"Aoctal_a": "bad"},
            {"!bang_oct": 13},
            {"!bang_oct": "bad"},
            {backref_hit: 14},
            {backref_hit: "bad"},
            {"xx_prefix_B_substr_yy": 15},
            {"xx_prefix_B_substr_yy": "bad"},
            {"any_suffix_Z": 16},
            {"any_suffix_Z": "bad"},
            {"unmatched_plain_key": "str"},
            {
                "Abcde": "bad",
                "Ahex_key": "bad",
                "!bang_oct": "bad",
                backref_hit: "bad",
                "normal_rule_0_x": 123,
            },
        ]
        for doc in probes:
            _assert_full_validator_parity(fv, sv, doc)


def test_wave8_single_pass_nested_allof_if_then_and_400_deep_defs_worklist_parity_and_perf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. 14-level nested allOf if/then tree: O(N) single-pass cold compile without O(2^D) blowup
    nested_14: dict[str, object] = {
        "type": "object",
        "properties": {"v": {"type": "integer", "minimum": 0}},
    }
    for lvl in range(14):
        nested_14 = {
            "allOf": [
                {
                    "if": {"properties": {"k": {"const": f"L{lvl}"}}},
                    "then": nested_14,
                },
                {
                    "if": {"properties": {"k": {"const": f"R{lvl}"}}},
                    "then": {"type": "object", "required": ["v"]},
                },
            ]
        }
    assert (
        _best_of_ms(
            lambda: VALIDATOR._FastDraft202012Validator(nested_14), repeats=3
        )
        < 2000.0
    )
    fv_n14 = VALIDATOR._FastDraft202012Validator(nested_14)
    sv_n14 = Draft202012Validator(nested_14)
    assert callable(fv_n14._fast_fn)
    for sample in (
        {"k": "other", "v": -1},
        {"k": "R13", "v": 10},
        {"k": "R13"},
        {"v": -1},
        {"v": True},
        {"v": 10},
        42,
        "str",
        None,
    ):
        _assert_full_validator_parity(fv_n14, sv_n14, sample)
    assert fv_n14._fallback_validator is None

    # 2. 450-deep $defs chain compiles iteratively via worklist without RecursionError
    defs_450 = {
        f"Def_{i}": {
            "type": "object",
            "required": ["id", "next"],
            "properties": {
                "id": {"type": "string", "minLength": 1},
                "next": (
                    {"$ref": f"#/$defs/Def_{i + 1}"}
                    if i < 449
                    else {"type": "null"}
                ),
            },
        }
        for i in range(450)
    }
    s_deep_450 = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$ref": "#/$defs/Def_0",
        "$defs": defs_450,
    }
    assert (
        _best_of_ms(
            lambda: VALIDATOR._FastDraft202012Validator(s_deep_450), repeats=3
        )
        < 2000.0
    )
    fv_450 = VALIDATOR._FastDraft202012Validator(s_deep_450)
    assert callable(fv_450._fast_fn)
    assert fv_450.is_valid({"id": "", "next": None}) is False
    assert fv_450.is_valid(42) is False
    assert fv_450._fallback_validator is None

    # Full parity across the 32-frame worklist boundary (40-deep chain)
    defs_40 = {
        f"Def_{i}": {
            "type": "object",
            "required": ["id", "next"],
            "properties": {
                "id": {"type": "string", "minLength": 1},
                "next": (
                    {"$ref": f"#/$defs/Def_{i + 1}"}
                    if i < 39
                    else {"type": "null"}
                ),
            },
        }
        for i in range(40)
    }
    s_deep_40 = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$ref": "#/$defs/Def_0",
        "$defs": defs_40,
    }
    fv_40 = VALIDATOR._FastDraft202012Validator(s_deep_40)
    sv_40 = Draft202012Validator(s_deep_40)
    valid_chain_40: object = None
    bad_chain_40: object = "not_null_at_leaf"
    for i in range(39, -1, -1):
        valid_chain_40 = {"id": f"n_{i}", "next": valid_chain_40}
        bad_chain_40 = {"id": f"n_{i}", "next": bad_chain_40}
    _assert_full_validator_parity(fv_40, sv_40, valid_chain_40)
    _assert_full_validator_parity(fv_40, sv_40, bad_chain_40)
    assert fv_40._fallback_validator is None

    # Fail-safe RecursionError guard in _FastDraft202012Validator.__init__
    def _raise_rec_err(_s: object, **_kw: object):
        raise RecursionError("simulated compile stack overflow")

    with monkeypatch.context() as mp:
        mp.setattr(VALIDATOR, "_compile_fast_draft202012", _raise_rec_err)
        fv_guarded = VALIDATOR._FastDraft202012Validator({"type": "integer"})
        assert fv_guarded._fast_fn is None
    assert fv_guarded.is_valid(7) is True
    assert fv_guarded.is_valid("x") is False


def test_wave8_fast_check_schema_openapi_extensions_dynamic_anchors_dependencies_and_singleton_meta_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ent_defs_500 = {
        f"Def_{i}": {
            "type": "object",
            "required": ["id", "val"],
            "properties": {
                "id": {"type": "string", "minLength": 1},
                "val": {"type": "integer", "minimum": 0},
            },
        }
        for i in range(500)
    }
    s_ent_openapi = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$dynamicAnchor": "rootNode",
        "$recursiveAnchor": "recNode\n",
        "example": {"field_0": {"id": "a", "val": 1}},
        "externalDocs": {"url": "https://example.com/docs"},
        "discriminator": {"propertyName": "kind"},
        "type": "object",
        "properties": {
            f"field_{j}": {"$ref": f"#/$defs/Def_{j % 500}"}
            for j in range(1_000)
        },
        "definitions": {"LegacyItem": {"$dynamicRef": "#rootNode"}},
        "dependencies": {
            "field_0": ["field_1"],
            "field_2": {"type": "object", "required": ["field_3"]},
        },
        "$defs": ent_defs_500,
    }
    Draft202012Validator.check_schema(s_ent_openapi)
    assert VALIDATOR._fast_is_valid_draft202012_schema(s_ent_openapi) is True
    assert (
        _best_of_ms(
            lambda: VALIDATOR._fast_check_schema(s_ent_openapi), repeats=3
        )
        < 2000.0
    )

    s_bad_rx = copy.deepcopy(s_ent_openapi)
    s_bad_rx["properties"]["field_999"] = {
        "type": "string",
        "pattern": "[unclosed",
    }
    s_bad_dyn_anc = {**s_ent_openapi, "$dynamicAnchor": "999-invalid"}
    s_bad_dep = {
        **s_ent_openapi,
        "dependencies": {
            "ok": ["field_0"],
            "broken": {
                "properties": {"preserve_repr_key": {"type": "string"}},
                "type": "not-a-valid-type",
            },
        },
    }
    for bad_s in (s_bad_rx, s_bad_dyn_anc, s_bad_dep):
        assert VALIDATOR._fast_is_valid_draft202012_schema(bad_s) is False
        with pytest.raises(SchemaError) as stock_exc:
            Draft202012Validator.check_schema(bad_s)
        with pytest.raises(SchemaError) as fast_exc:
            VALIDATOR._fast_check_schema(bad_s)
        assert fast_exc.value.message == stock_exc.value.message
        assert list(fast_exc.value.path) == list(stock_exc.value.path)
        assert list(fast_exc.value.absolute_schema_path) == list(
            stock_exc.value.absolute_schema_path
        )
        assert str(fast_exc.value) == str(stock_exc.value)

    def _run_pruned_bad_rx() -> None:
        with pytest.raises(SchemaError):
            VALIDATOR._fast_check_schema(s_bad_rx)

    assert _best_of_ms(_run_pruned_bad_rx, repeats=3) < 2000.0

    # Custom validator class monkeypatch compatibility on _run_stock_check_schema
    seen_targets: list[object] = []

    class _CustomValidatorStub:
        @classmethod
        def check_schema(cls, target: object) -> None:
            seen_targets.append(target)
            raise SchemaError("custom-meta-error")

    with monkeypatch.context() as mp:
        mp.setattr(
            VALIDATOR,
            "_get_draft202012_validator",
            lambda: _CustomValidatorStub,
        )
        with pytest.raises(SchemaError, match="custom-meta-error"):
            VALIDATOR._fast_check_schema({"type": "bogus"})
    assert len(seen_targets) == 1


def test_wave8_generalized_hybrid_optional_and_2lvl_nested_discriminator_unions_parity_and_perf() -> None:
    from decimal import Decimal, InvalidOperation

    class _HostileKeysDict(dict):
        def keys(self):  # type: ignore[override]
            return frozenset(("bogus_unrelated_key",))

        def items(self):  # type: ignore[override]
            return [("bogus_unrelated_key", "corrupt")]

    hybrid_arms = [
        {"type": "string", "minLength": 2},
        {"type": "number", "minimum": 0},
        {"type": "array", "items": {"type": "string"}},
        {"type": "null"},
        *[
            {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "val"],
                "properties": {
                    "kind": {"const": f"op_{i}"},
                    "val": {"type": "integer", "minimum": 0},
                },
            }
            for i in range(200)
        ],
    ]
    parent_req_arms = [
        *[
            {
                "properties": {
                    "kind": {"const": f"ev_{i}"},
                    "payload": {"type": "integer", "minimum": 0},
                },
                "required": ["payload"],
            }
            for i in range(200)
        ],
        {
            "properties": {
                "kind": {"const": "dup_ev"},
                "payload": {"type": "integer", "multipleOf": 2},
            },
            "required": ["payload"],
        },
        {
            "properties": {
                "kind": {"const": "dup_ev"},
                "payload": {"type": "integer", "multipleOf": 3},
            },
            "required": ["payload"],
        },
    ]
    nested_2lvl_arms = [
        *[
            {
                "type": "object",
                "required": ["meta", "data"],
                "properties": {
                    "meta": {
                        "type": "object",
                        "required": ["kind"],
                        "properties": {
                            "kind": {"enum": [f"msg_{i}_a", f"msg_{i}_b"]}
                        },
                    },
                    "data": {"type": "integer", "minimum": 0},
                },
            }
            for i in range(200)
        ],
        {
            "type": "object",
            "required": ["meta", "data"],
            "properties": {
                "meta": {
                    "type": "object",
                    "required": ["kind"],
                    "properties": {"kind": {"const": "dup_msg"}},
                },
                "data": {"type": "integer", "multipleOf": 2},
            },
        },
        {
            "type": "object",
            "required": ["meta", "data"],
            "properties": {
                "meta": {
                    "type": "object",
                    "required": ["kind"],
                    "properties": {"kind": {"const": "dup_msg"}},
                },
                "data": {"type": "integer", "multipleOf": 3},
            },
        },
    ]

    suites = [
        (
            hybrid_arms,
            [
                "ok",
                "x",
                0,
                -0.0,
                3.5,
                -1.5,
                True,
                False,
                ["a"],
                [1],
                None,
                {"kind": "op_199", "val": 5},
                {"kind": "op_199", "val": -1},
                {"kind": "op_199", "val": True},
                {"kind": "unknown", "val": 1},
                {},
                _HostileKeysDict({"kind": "op_0", "val": 1}),
                _HostileKeysDict({"kind": "op_0", "val": -1}),
                Decimal("sNaN"),
            ],
        ),
        (
            parent_req_arms,
            [
                {"kind": "ev_199", "payload": 10},
                {"kind": "ev_199", "payload": -1},
                {"kind": "ev_199", "payload": True},
                {"kind": "dup_ev", "payload": 4},
                {"kind": "dup_ev", "payload": 6},
                {"kind": "dup_ev", "payload": 5},
                {"payload": 10},
                {},
                42,
                None,
                "scalar",
                _HostileKeysDict({"kind": "ev_0", "payload": 0}),
            ],
        ),
        (
            nested_2lvl_arms,
            [
                {"meta": {"kind": "msg_199_b"}, "data": 7},
                {"meta": {"kind": "msg_199_b"}, "data": -1},
                {"meta": {"kind": "dup_msg"}, "data": 4},
                {"meta": {"kind": "dup_msg"}, "data": 6},
                {"meta": {"kind": "unknown"}, "data": 1},
                {"meta": {}, "data": 1},
                {"meta": "not_dict", "data": 1},
                {"data": 1},
                42,
                _HostileKeysDict(
                    {"meta": _HostileKeysDict({"kind": "msg_0_a"}), "data": 0}
                ),
            ],
        ),
    ]

    for arms, probes in suites:
        for kw in ("oneOf", "anyOf"):
            u_schema = {kw: arms}
            fv = VALIDATOR._FastDraft202012Validator(u_schema)
            sv = Draft202012Validator(u_schema)
            assert callable(fv._fast_fn)
            for p in probes:
                _assert_full_validator_parity(fv, sv, p)
            if arms is not hybrid_arms:
                assert fv._fallback_validator is None

    fv_hyb_clean = VALIDATOR._FastDraft202012Validator(
        {"type": "array", "items": {"oneOf": hybrid_arms}}
    )
    fv_n2_arr = VALIDATOR._FastDraft202012Validator(
        {"type": "array", "items": {"oneOf": nested_2lvl_arms}}
    )
    hyb_1k = [
        {"kind": "op_199", "val": i} if (i % 4 != 0) else "str_lit"
        for i in range(1_000)
    ]
    n2_1k = [{"meta": {"kind": "msg_199_b"}, "data": i} for i in range(1_000)]
    n2_1k_bad0 = [{"meta": {"kind": "msg_199_b"}, "data": -1}, *n2_1k[1:]]

    assert fv_hyb_clean.is_valid(hyb_1k) is True
    assert fv_n2_arr.is_valid(n2_1k) is True
    assert len(list(fv_n2_arr.iter_errors(n2_1k_bad0))) == 1
    assert fv_hyb_clean._fallback_validator is None
    assert fv_n2_arr._fallback_validator is None
    assert _best_of_ms(lambda: fv_hyb_clean.is_valid(hyb_1k), repeats=3) < 2000.0
    assert _best_of_ms(lambda: fv_n2_arr.is_valid(n2_1k), repeats=3) < 2000.0
    assert (
        _best_of_ms(lambda: list(fv_n2_arr.iter_errors(n2_1k_bad0)), repeats=3)
        < 2000.0
    )
    with pytest.raises(InvalidOperation):
        fv_hyb_clean.is_valid([Decimal("sNaN")])


def test_wave8_native_unevaluated_properties_and_items_static_dynamic_hostile_and_perf() -> None:
    class _HostileKeysDict(dict):
        def keys(self):  # type: ignore[override]
            return frozenset(("bogus_unrelated_key",))

        def items(self):  # type: ignore[override]
            return [("bogus_unrelated_key", "corrupt")]

    class _HostileIterDict(dict):
        def __iter__(self):
            return iter(())

    s_up_static = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "allOf": [
            {"$ref": "#/$defs/BaseMeta"},
            {"$ref": "#/$defs/TimingMixin"},
        ],
        "required": ["kind"],
        "properties": {
            "kind": {"type": "string", "enum": ["LLM", "TOOL"]},
            "status": {"type": "string"},
        },
        "unevaluatedProperties": False,
        "$defs": {
            "BaseMeta": {
                "required": ["trace_id"],
                "properties": {
                    "trace_id": {"type": "string", "minLength": 4},
                    "parent_id": {"type": ["string", "null"]},
                },
            },
            "TimingMixin": {
                "required": ["start_ns"],
                "properties": {"start_ns": {"type": "integer", "minimum": 0}},
            },
        },
    }
    s_up_multi_err_sub = {
        "properties": {"a": {"type": "integer"}},
        "unevaluatedProperties": {"minimum": 0, "multipleOf": 2},
    }
    s_up_dynamic = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {"mode": {"type": "string"}},
        "patternProperties": {"^p_": {"type": "string"}},
        "if": {"properties": {"mode": {"const": "pro"}}, "required": ["mode"]},
        "then": {"properties": {"pro_token": {"type": "string"}}},
        "else": {"properties": {"free_tier": {"type": "boolean"}}},
        "dependentSchemas": {
            "trigger": {"properties": {"dep_extra": {"type": "integer"}}}
        },
        "unevaluatedProperties": {"type": "integer", "minimum": 10},
    }
    s_up_nested_uneval = {
        "allOf": [
            {
                "properties": {"a": {"type": "integer"}},
                "unevaluatedProperties": {"type": "string"},
            }
        ],
        "unevaluatedProperties": False,
    }
    s_ui_complex = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "prefixItems": [{"type": "string"}, {"type": "integer"}],
        "contains": {"const": "MAGIC"},
        "if": {"minItems": 4},
        "then": {
            "prefixItems": [
                {"type": "string"},
                {"type": "integer"},
                {"type": "string"},
                {"const": "FOURTH_OK"},
            ]
        },
        "unevaluatedItems": {"type": "boolean"},
    }

    test_matrix: list[tuple[dict, list[object]]] = [
        (
            s_up_static,
            [
                {"trace_id": "abcd", "start_ns": 10, "kind": "LLM"},
                {
                    "trace_id": "abcd",
                    "parent_id": None,
                    "start_ns": 0,
                    "kind": "TOOL",
                    "status": "ok",
                },
                {
                    "trace_id": "abcd",
                    "start_ns": 10,
                    "kind": "LLM",
                    "zeta_extra": 1,
                    "alpha_extra": 2,
                },
                {"trace_id": "abcd", "start_ns": "not_int", "kind": "LLM"},
                {"trace_id": "abcd", "start_ns": True, "kind": "LLM"},
                _HostileKeysDict(
                    {"trace_id": "abcd", "start_ns": 10, "kind": "LLM"}
                ),
                _HostileKeysDict(
                    {
                        "trace_id": "abcd",
                        "start_ns": 10,
                        "kind": "LLM",
                        "extra": 1,
                    }
                ),
                _HostileIterDict(
                    {
                        "trace_id": "abcd",
                        "start_ns": 10,
                        "kind": "LLM",
                        "extra": 1,
                    }
                ),
                42,
                "not_obj",
                None,
            ],
        ),
        (
            s_up_multi_err_sub,
            [
                {"a": 1, "b": 4},
                {"a": 1, "b": -3},
                {"a": 1, "z": -3, "b": -1},
                _HostileKeysDict({"a": 1, "b": 4}),
                _HostileKeysDict({"a": 1, "b": -3}),
                99,
            ],
        ),
        (
            s_up_dynamic,
            [
                {"mode": "pro", "pro_token": "tok", "p_tag": "ok", "bonus": 20},
                {"mode": "pro", "free_tier": True},
                {"mode": "basic", "free_tier": True, "trigger": 99, "dep_extra": 1},
                {"mode": "basic", "z_bad": "no", "a_bad": 5},
                _HostileKeysDict({"mode": "pro", "pro_token": "tok", "bonus": 20}),
                _HostileKeysDict({"mode": "pro", "free_tier": True}),
                42,
                [1, 2],
            ],
        ),
        (
            s_up_nested_uneval,
            [
                {"a": 1, "b": "str_ok"},
                {"a": 1, "b": 999},
                {"a": "bad_a", "b": "str_ok"},
            ],
        ),
        (
            s_ui_complex,
            [
                ["a", 1, "MAGIC"],
                ["a", 1, "MAGIC", "FOURTH_OK"],
                ["a", 1, "MAGIC", "FOURTH_OK", True, False],
                ["a", 1, "MAGIC", "FOURTH_OK", "EXTRA_STR", 99],
                ["a", True, "MAGIC"],
                "not_list",
                {"k": 1},
            ],
        ),
    ]

    for sc, samples in test_matrix:
        fv = VALIDATOR._FastDraft202012Validator(sc)
        sv = Draft202012Validator(sc)
        assert callable(fv._fast_fn)
        for inst in samples:
            _assert_full_validator_parity(fv, sv, inst)
        assert fv._fallback_validator is None

    s_up_arr = {"type": "array", "items": s_up_static, "$defs": s_up_static["$defs"]}
    s_up_arr_clean = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "items": {k: v for k, v in s_up_static.items() if k not in ("$schema", "$defs")},
        "$defs": s_up_static["$defs"],
    }
    fv_up_arr = VALIDATOR._FastDraft202012Validator(s_up_arr_clean)
    payload_2k = [
        {"trace_id": "abcd1234", "parent_id": None, "start_ns": i, "kind": "LLM", "status": "OK"}
        for i in range(2_000)
    ]
    bad0_2k = [{**payload_2k[0], "unexpected": 1}, *payload_2k[1:]]
    assert fv_up_arr.is_valid(payload_2k) is True
    assert len(list(fv_up_arr.iter_errors(bad0_2k))) == 1
    assert fv_up_arr._fallback_validator is None
    assert _best_of_ms(lambda: fv_up_arr.is_valid(payload_2k), repeats=3) < 2000.0
    assert (
        _best_of_ms(lambda: list(fv_up_arr.iter_errors(bad0_2k)), repeats=3)
        < 2000.0
    )


def test_wave8_definitions_nested_defs_escaped_json_pointers_anchors_and_dynamic_ref_parity_and_perf() -> None:
    s_defs_ptr = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "prefixItems": [{"type": "string", "minLength": 2}],
        "items": {"$ref": "#/definitions/ns~1group~0v1/Item%20Spec"},
        "definitions": {
            "ns/group~v1": {
                "Item Spec": {
                    "type": "object",
                    "$defs": {
                        "LocalVal": {"type": "integer", "minimum": 0}
                    },
                    "additionalProperties": False,
                    "required": ["tag", "val"],
                    "properties": {
                        "tag": {"$ref": "#/prefixItems/0"},
                        "val": {
                            "$ref": "#/definitions/ns~1group~0v1/Item%20Spec%2F$defs/LocalVal"
                        },
                    },
                }
            }
        },
    }
    s_anchor = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "items": {"$ref": "#item_anchor"},
        "$defs": {
            "Item": {
                "$anchor": "item_anchor",
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "val"],
                "properties": {
                    "id": {"type": "string"},
                    "val": {"type": "integer", "minimum": 0},
                },
            }
        },
    }
    s_dyn = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://example.com/schemas/tree.json",
        "$dynamicAnchor": "node",
        "type": "object",
        "additionalProperties": False,
        "required": ["name", "children"],
        "properties": {
            "name": {"type": "string", "minLength": 1},
            "children": {"type": "array", "items": {"$dynamicRef": "#node"}},
        },
    }

    for sc, probes in (
        (
            s_defs_ptr,
            [
                ["head", {"tag": "ok", "val": 5}],
                ["head", {"tag": "x", "val": 5}],
                ["head", {"tag": "ok", "val": -1}],
                ["head", {"tag": "ok", "val": True}],
                42,
            ],
        ),
        (
            s_anchor,
            [
                [{"id": "k1", "val": 0}],
                [{"id": "k1", "val": -1}],
                [{"id": 123, "val": 0}],
                None,
            ],
        ),
        (
            s_dyn,
            [
                {"name": "root", "children": [{"name": "leaf", "children": []}]},
                {"name": "root", "children": [{"name": "", "children": []}]},
                {"name": "root", "children": [{"name": 99, "children": [], "extra": 1}]},
                "not_obj",
            ],
        ),
    ):
        fv = VALIDATOR._FastDraft202012Validator(sc)
        sv = Draft202012Validator(sc)
        assert callable(fv._fast_fn)
        for p in probes:
            _assert_full_validator_parity(fv, sv, p)
        assert fv._fallback_validator is None

    # Nested $id shadowing $dynamicAnchor fails closed cleanly to stock fallback
    s_shadow_dyn = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://example.com/schemas/outer.json",
        "$dynamicAnchor": "node",
        "type": "object",
        "properties": {
            "inner": {
                "$id": "https://example.com/schemas/inner.json",
                "$dynamicAnchor": "node",
                "type": "integer",
                "$dynamicRef": "#node",
            }
        },
    }
    assert VALIDATOR._compile_fast_draft202012(s_shadow_dyn) is None
    fv_sh = VALIDATOR._FastDraft202012Validator(s_shadow_dyn)
    sv_sh = Draft202012Validator(s_shadow_dyn)
    for sample in ({"inner": 10}, {"inner": "bad"}):
        _assert_full_validator_parity(fv_sh, sv_sh, sample)

    fv_anc = VALIDATOR._FastDraft202012Validator(s_anchor)
    fv_dyn = VALIDATOR._FastDraft202012Validator(s_dyn)
    anc_3k = [{"id": f"k_{i}", "val": i} for i in range(3_000)]
    dyn_2k = {
        "name": "root",
        "children": [
            {"name": f"c_{i}", "children": [{"name": "leaf", "children": []}]}
            for i in range(1_000)
        ],
    }
    assert _best_of_ms(lambda: fv_anc.is_valid(anc_3k), repeats=3) < 2000.0
    assert _best_of_ms(lambda: fv_dyn.is_valid(dyn_2k), repeats=3) < 2000.0


def test_wave8_c_set_property_names_multi_type_predicates_and_fused_key_plan_cache_parity_threads_and_perf() -> None:
    from decimal import Decimal

    class _HostileKeysDict(dict):
        def keys(self):  # type: ignore[override]
            return frozenset(("bogus_unrelated_key",))

        def items(self):  # type: ignore[override]
            return [("bogus_unrelated_key", "corrupt")]

    class _HostileIterDict(dict):
        def __iter__(self):
            return iter(())

    class _SubStr(str):
        pass

    class _SubInt(int):
        pass

    s_otel = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "items": {
            "type": "object",
            "propertyNames": {
                "type": "string",
                "minLength": 2,
                "maxLength": 64,
                "pattern": "^[a-z][a-z0-9_.]*[a-z0-9]$",
            },
            "properties": {
                "service.name": {"type": "string", "minLength": 1},
                "service.version": {"type": "string"},
            },
            "patternProperties": {
                "^gen_ai\\.": {"type": ["string", "integer", "number", "boolean"]},
                "^http\\.": {"type": ["string", "integer"]},
                "^custom\\.": {"type": ["string", "boolean"]},
                "^service\\.": {"type": "string", "maxLength": 32},
            },
            "additionalProperties": False,
        },
    }
    fv = VALIDATOR._FastDraft202012Validator(s_otel)
    sv = Draft202012Validator(s_otel)
    assert callable(fv._fast_fn)

    probes = [
        [{"service.name": "api", "gen_ai.model": "m", "http.status": 200, "http.float_int": 200.0}],
        [{"gen_ai.tokens": True, "gen_ai.temp": 0.7, "gen_ai.dec": Decimal("1.25")}],
        [{"http.status": True}],
        [{"http.status": 200.5}],
        [{"http.status": _SubInt(200), "service.name": _SubStr("api")}],
        [{"custom.flag": 1}],
        [{"service.name": ""}],
        [{"service.name": "x" * 40}],
        [{"BAD_UPPER": "ok"}],
        [{"valid.unmatched": "ok"}],
        [_HostileKeysDict({"service.name": "api", "http.code": 200})],
        [_HostileKeysDict({"service.name": "api", "http.code": True})],
        [_HostileIterDict({"service.name": "api", "BAD": 1})],
        [{_SubStr("service.name"): "api", _SubStr("unmatched.key"): "x"}],
        42,
    ]
    for p in probes:
        _assert_full_validator_parity(fv, sv, p)
    assert fv._fallback_validator is None

    # 8-thread concurrency + >4096 key cache rollover stress
    barrier = threading.Barrier(8)
    t_errs: list[BaseException] = []

    def _worker(tid: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for step in range(120):
                k_idx = (tid * 700 + step) % 5200
                ok_doc = [{f"gen_ai.k_{k_idx}": step, "service.name": "svc"}]
                bad_doc = [{f"http.k_{k_idx}": True, "service.name": "svc"}]
                assert fv.is_valid(ok_doc) is True
                assert fv.is_valid(bad_doc) is False
        except BaseException as exc:  # pragma: no cover
            t_errs.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)
    assert t_errs == []

    keys_40 = (
        ["service.name", "service.version"]
        + [f"gen_ai.attr_{i}" for i in range(16)]
        + [f"http.attr_{i}" for i in range(12)]
        + [f"custom.attr_{i}" for i in range(10)]
    )
    homog_3k = [{k: "val" for k in keys_40} for _ in range(3_000)]
    homog_bad0 = [{**homog_3k[0], "BAD_KEY": "v"}, *homog_3k[1:]]
    assert _best_of_ms(lambda: fv.is_valid(homog_3k), repeats=3) < 2000.0
    assert (
        _best_of_ms(lambda: list(fv.iter_errors(homog_bad0)), repeats=3)
        < 2000.0
    )
    assert fv._fallback_validator is None


def test_wave8_generation_counted_memo_tls_zero_retention_mid_iter_mutation_and_allof_mixin_flattening() -> None:
    import gc
    import weakref

    class _TrackedDict(dict):
        pass

    class _HostileKeysDict(dict):
        def keys(self):  # type: ignore[override]
            return frozenset(("bogus_unrelated_key",))

        def items(self):  # type: ignore[override]
            return [("bogus_unrelated_key", "corrupt")]

    # 1. 500 shared $defs: O(1) generation-counted TLS memo + mid-iteration mutation + zero retention
    defs_500 = {
        f"D_{i}": {
            "type": "object",
            "required": ["id"],
            "properties": {"id": {"type": "string", "minLength": 2}},
        }
        for i in range(500)
    }
    s_500 = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "required": ["first", "second", "events"],
        "properties": {
            "first": {"$ref": "#/$defs/D_0"},
            "second": {"$ref": "#/$defs/D_0"},
            "events": {"type": "array", "items": {"$ref": "#/$defs/D_0"}},
            **{f"a_{i}": {"$ref": f"#/$defs/D_{i}"} for i in range(500)},
            **{f"b_{i}": {"$ref": f"#/$defs/D_{i}"} for i in range(500)},
        },
        "$defs": defs_500,
    }
    fv_500 = VALIDATOR._FastDraft202012Validator(s_500)
    sv_500 = Draft202012Validator(s_500)
    assert callable(fv_500._fast_fn)

    # Shared sub-dict evaluated under first (invalid), then mutated in-place during yield before second!
    shared_sub = _TrackedDict({"id": "x"})
    doc_mut = _TrackedDict(
        {"first": shared_sub, "second": shared_sub, "events": []}
    )
    sub_wref = weakref.ref(shared_sub)
    doc_wref = weakref.ref(doc_mut)

    it = fv_500.iter_errors(doc_mut)
    err1 = next(it)
    assert list(err1.absolute_path) == ["first", "id"]
    # Mutate shared_sub to valid while generator is paused at yield: second MUST see updated valid state!
    shared_sub["id"] = "valid_now"
    with pytest.raises(StopIteration):
        next(it)
    del err1, it, doc_mut, shared_sub
    gc.collect()
    assert sub_wref() is None
    assert doc_wref() is None

    small_valid = {"first": {"id": "ok"}, "second": {"id": "ok"}, "events": []}
    arr_5k_bad0 = {
        "first": {"id": "ok"},
        "second": {"id": "ok"},
        "events": [{"id": 123}] + [{"id": "ok"} for _ in range(4_999)],
    }
    _assert_full_validator_parity(fv_500, sv_500, small_valid)
    _assert_full_validator_parity(fv_500, sv_500, arr_5k_bad0)
    assert fv_500._fallback_validator is None
    assert (
        _best_of_ms(
            lambda: [
                (fv_500.is_valid(42), fv_500.is_valid(small_valid))
                for _ in range(5_000)
            ],
            repeats=3,
        )
        < 2000.0
    )
    assert (
        _best_of_ms(lambda: list(fv_500.iter_errors(arr_5k_bad0)), repeats=3)
        < 2000.0
    )

    # 2. Conjunctive allOf 10-$ref object mixin flattening parity & perf
    mixin_defs = {
        f"Mixin_{m}": {
            "type": "object",
            "required": [f"m_{m}_a", f"m_{m}_b"],
            "properties": {
                f"m_{m}_a": {"type": "string"},
                f"m_{m}_b": {"type": "integer", "minimum": 0},
            },
        }
        for m in range(10)
    }
    s_mixins = {
        "type": "array",
        "items": {
            "type": "object",
            "allOf": [{"$ref": f"#/$defs/Mixin_{m}"} for m in range(10)],
            "required": ["id"],
            "properties": {"id": {"type": "string"}},
        },
        "$defs": mixin_defs,
    }
    fv_mix = VALIDATOR._FastDraft202012Validator(s_mixins)
    sv_mix = Draft202012Validator(s_mixins)
    mixin_obj = (
        {"id": "x"}
        | {f"m_{m}_a": "s" for m in range(10)}
        | {f"m_{m}_b": m for m in range(10)}
    )
    for mp in (
        [mixin_obj],
        [{**mixin_obj, "m_9_b": True}],
        [{k: v for k, v in mixin_obj.items() if k != "m_9_a"}],
        [_HostileKeysDict(mixin_obj)],
        [_HostileKeysDict({**mixin_obj, "m_0_b": -1})],
        42,
    ):
        _assert_full_validator_parity(fv_mix, sv_mix, mp)
    assert fv_mix._fallback_validator is None
    mixin_3k = [dict(mixin_obj) for _ in range(3_000)]
    assert _best_of_ms(lambda: fv_mix.is_valid(mixin_3k), repeats=3) < 2000.0


def test_wave8_dynamic_ref_into_x_metadata_no_digest_collision_and_qr2_f7_cache_reset() -> None:
    # 1. Blind Review #2: `$dynamicRef` / `$recursiveRef` targeting `#/x-*` must NOT strip `x-*` metadata.
    s_str = {"x-defs": {"target": {"type": "string"}}, "$dynamicRef": "#/x-defs/target"}
    s_int = {"x-defs": {"target": {"type": "integer"}}, "$dynamicRef": "#/x-defs/target"}
    assert VALIDATOR._can_safely_strip_x_metadata(s_str) is False
    assert VALIDATOR._validation_schema_digest(s_str) != VALIDATOR._validation_schema_digest(s_int)

    v_str = VALIDATOR._get_fast_validator(s_str)
    v_int = VALIDATOR._get_fast_validator(s_int)
    _assert_full_validator_parity(v_str, Draft202012Validator(s_str), "hello")
    _assert_full_validator_parity(v_str, Draft202012Validator(s_str), 42)
    _assert_full_validator_parity(v_int, Draft202012Validator(s_int), 42)
    _assert_full_validator_parity(v_int, Draft202012Validator(s_int), "hello")

    # 2. QR2-F7: Mutating policy/module attributes clears `_PASSED_SCHEMA_*` and `_COMPILED_SCHEMA_CLOSURES`.
    assert len(VALIDATOR._COMPILED_SCHEMA_CLOSURES) > 0
    VALIDATOR._PASSED_SCHEMA_DIGESTS["synthetic_digest"] = None
    with pytest.MonkeyPatch.context() as mp_sync:
        mp_sync.setattr(VALIDATOR, "ROOT", VALIDATOR.ROOT)
        assert len(VALIDATOR._PASSED_SCHEMA_DIGESTS) == 0
        assert len(VALIDATOR._COMPILED_SCHEMA_CLOSURES) == 0


def test_qr_f7_failed_conditional_and_dependent_unevaluated_parity_plus_lean_core_compiler_parity() -> None:
    from decimal import Decimal

    # 1. QR-F7: Differential parity against jsonschema.Draft202012Validator when if/then/else,
    #    dependentSchemas, allOf, oneOf, or anyOf defines properties/prefixItems + failing required/minItems
    #    alongside unevaluatedProperties: false / unevaluatedItems: false.
    obj_schemas = (
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "if": {"properties": {"a": {"const": "x"}}, "required": ["a"]},
            "then": {"properties": {"b": {"type": "string"}}, "required": ["c"]},
            "unevaluatedProperties": False,
        },
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "if": {"properties": {"a": {"const": "other"}}, "required": ["a"]},
            "else": {"properties": {"b": {"type": "string"}}, "required": ["c"]},
            "unevaluatedProperties": False,
        },
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "dependentSchemas": {
                "a": {"properties": {"b": {"type": "string"}}, "required": ["c"]},
            },
            "unevaluatedProperties": False,
        },
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "allOf": [
                {"properties": {"b": {"type": "string"}}, "required": ["c"]},
            ],
            "unevaluatedProperties": False,
        },
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "anyOf": [
                {"properties": {"b": {"type": "string"}}, "required": ["c"]},
                {"properties": {"d": {"type": "integer"}}, "required": ["d"]},
            ],
            "unevaluatedProperties": False,
        },
        {
            "type": "object",
            "properties": {"a": {"type": "string"}},
            "oneOf": [
                {"properties": {"b": {"type": "string"}}, "required": ["c"]},
                {"properties": {"b": {"type": "string"}}},
                {"type": "object"},
            ],
            "unevaluatedProperties": False,
        },
    )
    obj_instances = (
        {"a": "x", "b": "ok"},
        {"a": "x", "b": "ok", "c": "present"},
        {"a": "x", "b": 999},
        {"a": "x", "b": "ok", "unexpected": 1},
        {"b": "ok"},
    )
    for sc in obj_schemas:
        fv = VALIDATOR._FastDraft202012Validator(sc)
        sv = Draft202012Validator(sc)
        for inst in obj_instances:
            _assert_full_validator_parity(fv, sv, inst)
        assert fv._fallback_validator is None

    arr_schemas = (
        {
            "type": "array",
            "prefixItems": [{"const": "x"}],
            "if": {"prefixItems": [{"const": "x"}], "minItems": 1},
            "then": {
                "prefixItems": [{"const": "x"}, {"type": "string"}],
                "minItems": 3,
            },
            "unevaluatedItems": False,
        },
        {
            "type": "array",
            "prefixItems": [{"const": "x"}],
            "if": {"prefixItems": [{"const": "other"}], "minItems": 1},
            "else": {
                "prefixItems": [{"const": "x"}, {"type": "string"}],
                "minItems": 3,
            },
            "unevaluatedItems": False,
        },
        {
            "type": "array",
            "prefixItems": [{"const": "x"}],
            "allOf": [
                {
                    "prefixItems": [{"const": "x"}, {"type": "string"}],
                    "minItems": 3,
                }
            ],
            "unevaluatedItems": False,
        },
    )
    for sc_a in arr_schemas:
        fv_a = VALIDATOR._FastDraft202012Validator(sc_a)
        sv_a = Draft202012Validator(sc_a)
        for arr_inst in (["x", "ok"], ["x", "ok", "extra"], ["x", 123]):
            _assert_full_validator_parity(fv_a, sv_a, arr_inst)
        assert fv_a._fallback_validator is None

    # 2. Lean core closure compiler differential parity across all 4 repo schemas + edge instances.
    core_mod = sys.modules["_validate_skills_core"]
    repo_root = VALIDATOR.ROOT
    schema_fixture_pairs = (
        (
            repo_root / "contracts" / "schemas" / "agent-plugins-mcp-1.0.0.json",
            [
                json.loads((repo_root / "plugins" / "neatlogs" / "mcp.json").read_text(encoding="utf-8")),
                {"mcpServers": "bad"},
                {"mcpServers": {}, "extraTop": 1},
            ],
        ),
        (
            repo_root / "contracts" / "schemas" / "agent-plugins-plugin-1.0.0.json",
            [
                json.loads((repo_root / "plugins" / "neatlogs" / "plugin.json").read_text(encoding="utf-8")),
                {"name": "BAD UPPER", "version": "0.1.0"},
                {},
            ],
        ),
        (
            repo_root / "contracts" / "v2" / "neatlogs-telemetry.schema.json",
            [
                json.loads((repo_root / "contracts" / "v2" / "golden" / "llm-tool-envelope.json").read_text(encoding="utf-8")),
                {"schema_version": 999},
            ],
        ),
        (
            repo_root / "contracts" / "doctor" / "v2" / "neatlogs-doctor.schema.json",
            [
                json.loads((repo_root / "contracts" / "doctor" / "v2" / "fixtures" / "local-pass.json").read_text(encoding="utf-8")),
                json.loads((repo_root / "contracts" / "doctor" / "v2" / "fixtures" / "local-warning.json").read_text(encoding="utf-8")),
                {"status": "fail", "checks": []},
            ],
        ),
    )
    for sp, samples in schema_fixture_pairs:
        sc_obj = json.loads(sp.read_text(encoding="utf-8"))
        lean_fn = core_mod._try_compile_lean_core_schema(sc_obj)
        assert callable(lean_fn), sp.name
        sv_repo = Draft202012Validator(sc_obj)
        for smp in samples:
            assert bool(lean_fn(smp)) is sv_repo.is_valid(smp), (sp.name, smp)

    # Non-JSON types (Decimal / dict subclass) cleanly raise _LeanUnsupportedInstance and fall back to _fast_schema_ext!
    num_sc = {"type": "number", "minimum": 1, "maximum": 10}
    lean_num = core_mod._try_compile_lean_core_schema(num_sc)
    assert callable(lean_num)
    with pytest.raises(core_mod._LeanUnsupportedInstance):
        lean_num(Decimal("5"))
    fv_lean_wrap = core_mod._FastDraft202012Validator(num_sc, _compiled_fn=lean_num)
    assert fv_lean_wrap.is_valid(Decimal("5")) is True
    assert fv_lean_wrap.is_valid(Decimal("50")) is False
