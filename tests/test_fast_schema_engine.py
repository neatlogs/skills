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
from jsonschema.exceptions import SchemaError

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from conftest import load_validator  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "validate-skills.py"
VALIDATOR = load_validator()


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
        t0 = time.perf_counter()
        with pytest.raises(Exception) as exc_info:
            list(fast_validator.iter_errors({"child": {"k": "v"}}))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert "Unresolvable" in repr(exc_info.value) or "external.json" in str(
            exc_info.value
        )
        assert urlopen_calls == []
        assert elapsed_ms < 200.0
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

    t0 = time.perf_counter()
    assert fast_v.is_valid(llm_8mb) is True
    llm_elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert llm_elapsed_ms < 200.0

    llm_8mb["semantic"]["stream"]["events"][-1]["sequence"] = True
    t0_inv = time.perf_counter()
    assert fast_v.is_valid(llm_8mb) is False
    assert (time.perf_counter() - t0_inv) * 1000.0 < 200.0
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
    t1 = time.perf_counter()
    assert fast_v.is_valid(emb_env) is True
    emb_elapsed_ms = (time.perf_counter() - t1) * 1000.0
    assert emb_elapsed_ms < 200.0

    emb_env["semantic"]["vectors"][-1][-1] = False
    t1_inv = time.perf_counter()
    assert fast_v.is_valid(emb_env) is False
    assert (time.perf_counter() - t1_inv) * 1000.0 < 200.0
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
    # while unsupported keywords (e.g. `unevaluatedProperties`) cleanly bail out to stock fallback.
    uneval_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "unevaluatedProperties": False,
    }
    assert VALIDATOR._compile_fast_draft202012(uneval_schema) is None
    uneval_fast = VALIDATOR._get_fast_validator(uneval_schema)
    uneval_stock = Draft202012Validator(uneval_schema)
    for obj in ({"a": "ok"}, {"a": "ok", "extra": 1}, {"a": 123}):
        assert uneval_fast.is_valid(obj) is uneval_stock.is_valid(obj)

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
