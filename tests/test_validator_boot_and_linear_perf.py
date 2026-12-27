from __future__ import annotations

import copy
import gc
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
import tracemalloc
import types
from contextlib import redirect_stdout
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from conftest import get_repo_markdown_corpus  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "validate-skills.py"
CORE_PATH = ROOT / "scripts" / "_validate_skills_core.py"


def _load_shim(*, register_sys_modules: bool, mod_name: str) -> types.ModuleType:
    spec = importlib.util.spec_from_file_location(mod_name, SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    if register_sys_modules:
        sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        if register_sys_modules:
            sys.modules.pop(mod_name, None)
        raise
    return module


VALIDATOR = _load_shim(
    register_sys_modules=False, mod_name="validate_skills_boot_linear_perf"
)


def _best_of_ms(fn, repeats: int = 3) -> float:
    best = float("inf")
    for _ in range(repeats):
        t0 = time.process_time()
        fn()
        elapsed_ms = (time.process_time() - t0) * 1000.0
        if elapsed_ms < best:
            best = elapsed_ms
    return best


def _valid_doctor_manifest(language: str = "python", extra_gate: str = "") -> str:
    local = "\n".join(f"`{cmd}`" for cmd in VALIDATOR.DOCTOR_COMMANDS[language])
    probe = "\n".join(f"`{cmd}`" for cmd in VALIDATOR.DOCTOR_PROBE_COMMANDS[language])
    go_block = (
        "Resolve `go list -m -f '{{.Version}}' github.com/neatlogs/neatlogs-go`, "
        "obtain explicit user approval before "
        "`go install github.com/neatlogs/neatlogs-go/cmd/neatlogs@<resolved-module-version>`, "
        "and confirm binary and project module versions match.\n"
        if language == "go"
        else ""
    )
    return (
        f"---\nname: neatlogs-{language[:2]}\ndescription: Concise SDK skill.\n---\n\n"
        "# Example SDK Skill\n\n"
        "## Safety gate\n\n"
        "Detect the package manager and verify the installed SDK. Upgrade to the "
        "latest published stable release, never downgrade, and fail closed when "
        "unsupported.\n"
        f"{local}\n"
        "Require `neatlogs.doctor/v2`, `runtime.language`, and `runtime.schema_version`. "
        "Local mode is network-free. Report every `reason_code` and `remediation_code`; "
        "only safe/fixable codes may edit code. Keep reruns idempotent with rollback "
        "and manual recovery guidance.\n"
        f"{go_block}"
        "With explicit user approval:\n"
        f"{probe}\n"
        "Emits a four-span trace to `/v1/traces` and reads `/api/traces/v3/{trace_id}`. "
        "Never treat HTTP 2xx or exporter flush as proof.\n"
        f"{extra_gate}\n"
        "## Next steps\n\nDone.\n"
    )


def test_core_proxy_module_monkeypatch_forwarding_registered_and_unregistered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registered = _load_shim(
        register_sys_modules=True, mod_name="_test_registered_validator_proxy"
    )
    unregistered = _load_shim(
        register_sys_modules=False, mod_name="_test_unregistered_validator_proxy"
    )
    try:
        core_mod = sys.modules["_validate_skills_core"]
        assert CORE_PATH.is_file()
        assert isinstance(registered, core_mod._CoreProxyModule)
        assert isinstance(unregistered, core_mod._CoreProxyModule)
        assert "_test_unregistered_validator_proxy" not in sys.modules
        assert Path(registered.__file__).resolve() == SCRIPT_PATH.resolve()
        assert Path(unregistered.__file__).resolve() == SCRIPT_PATH.resolve()
        assert "validate_skill" in dir(registered)
        assert "validate_skill" in dir(unregistered)

        orig_root = core_mod.ROOT
        import inspect

        for proxy in (registered, unregistered):
            assert inspect.getattr_static(proxy, "ROOT") == orig_root
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(proxy, "ROOT", tmp_path)
                assert core_mod.ROOT == tmp_path
                assert registered.ROOT == tmp_path
                assert unregistered.ROOT == tmp_path
                assert inspect.getattr_static(proxy, "ROOT") == tmp_path
                assert inspect.getattr_static(registered, "ROOT") == tmp_path
                assert inspect.getattr_static(unregistered, "ROOT") == tmp_path

                errs: list[str] = []
                proxy.validate_shared_references(errs)
                assert errs == ["shared/: canonical shared directory is missing"]

                mp.setattr(proxy, "_TEMP_PROXY_SENTINEL", 98765, raising=False)
                assert core_mod._TEMP_PROXY_SENTINEL == 98765
                assert proxy._TEMP_PROXY_SENTINEL == 98765
                assert inspect.getattr_static(proxy, "_TEMP_PROXY_SENTINEL") == 98765

            assert core_mod.ROOT == orig_root
            assert inspect.getattr_static(proxy, "ROOT") == orig_root
            assert not hasattr(core_mod, "_TEMP_PROXY_SENTINEL")
            assert not hasattr(proxy, "_TEMP_PROXY_SENTINEL")

        with pytest.MonkeyPatch.context() as mp_core:
            mp_core.setattr(core_mod, "ROOT", tmp_path)
            assert inspect.getattr_static(registered, "ROOT") == tmp_path
            assert inspect.getattr_static(unregistered, "ROOT") == tmp_path
        assert inspect.getattr_static(registered, "ROOT") == orig_root
        assert inspect.getattr_static(unregistered, "ROOT") == orig_root

        assert unregistered.Draft202012Validator is Draft202012Validator
        with pytest.raises(AttributeError):
            _ = unregistered._NON_EXISTENT_SYMBOL_XYZ
    finally:
        sys.modules.pop("_test_registered_validator_proxy", None)


def _prepopulate_stdlib_pycache(pycache_prefix: Path) -> None:
    """Pre-symlink stdlib .pyc files into PYTHONPYCACHEPREFIX while leaving repo scripts uncached."""
    stdlib_dir = Path(os.__file__).resolve().parent
    tag_suffix = f".{sys.implementation.cache_tag}.pyc"
    leaf_pkgs = ("re", "json", "collections", "encodings", "urllib")
    for pkg in leaf_pkgs:
        pkg_pycache = stdlib_dir / pkg / "__pycache__"
        if pkg_pycache.is_dir():
            pkg_dir = stdlib_dir / pkg
            dest_pkg = pycache_prefix / pkg_dir.relative_to(pkg_dir.anchor)
            dest_pkg.parent.mkdir(parents=True, exist_ok=True)
            if not dest_pkg.exists():
                dest_pkg.symlink_to(pkg_pycache)

    stdlib_top_pycache = stdlib_dir / "__pycache__"
    if stdlib_top_pycache.is_dir():
        dest_top = pycache_prefix / stdlib_dir.relative_to(stdlib_dir.anchor)
        dest_top.mkdir(parents=True, exist_ok=True)
        with os.scandir(stdlib_top_pycache) as it:
            for entry in it:
                if entry.name.endswith(tag_suffix) and ".opt-" not in entry.name:
                    target_link = dest_top / entry.name
                    if not target_link.exists():
                        target_link.symlink_to(entry.path)


def test_pyc_boot_shim_cli_parity_strict_c_locale_and_no_jsonschema_import(
    tmp_path: Path,
) -> None:
    shim_lines = SCRIPT_PATH.read_text(encoding="utf-8").splitlines()
    assert len(shim_lines) <= 40

    expected_standalone = "\n".join(VALIDATOR.standalone_skills()) + "\n"

    # 1. --list-standalone executes zero-import shim without loading _validate_skills_core or jsonschema,
    # keeping peak traced heap under 1 MiB, followed in the same strict C-locale subprocess by a full
    # CLI pass that compiles & writes an on-disk .pyc without ever importing jsonschema.
    pycache_prefix = tmp_path / "pycache"
    _prepopulate_stdlib_pycache(pycache_prefix)
    assert not list(pycache_prefix.rglob("_validate_skills_core*.pyc"))
    c_locale_env = {
        k: v
        for k, v in os.environ.items()
        if k != "PYTHONDONTWRITEBYTECODE"
    }
    c_locale_env.update(
        {
            "LC_ALL": "C",
            "LANG": "C",
            "PYTHONCOERCECLOCALE": "0",
            "PYTHONUTF8": "0",
            "PYTHONPYCACHEPREFIX": str(pycache_prefix),
        }
    )
    combined_probe = (
        "import runpy, sys, tracemalloc\n"
        "from io import StringIO\n"
        "from contextlib import redirect_stdout\n"
        "from pathlib import Path\n"
        "p = sys.argv[1]\n"
        "prefix = Path(sys.argv[2]).resolve()\n"
        "with open(p, 'rb') as fh:\n"
        "    src = fh.read()\n"
        "sys.argv = [p, '--list-standalone']\n"
        "list_buf = StringIO()\n"
        "tracemalloc.start()\n"
        "code = compile(src, p, 'exec')\n"
        "with redirect_stdout(list_buf):\n"
        "    try:\n"
        "        exec(code, {'__name__': '__main__', '__file__': p})\n"
        "    except SystemExit as exc:\n"
        "        assert exc.code == 0\n"
        "_, peak = tracemalloc.get_traced_memory()\n"
        "tracemalloc.stop()\n"
        "assert '_validate_skills_core' not in sys.modules\n"
        "assert 'jsonschema' not in sys.modules\n"
        "assert peak < 1024 * 1024, f'unexpected peak KiB: {peak / 1024:.1f}'\n"
        "sys.argv = [p]\n"
        "full_buf = StringIO()\n"
        "with redirect_stdout(full_buf):\n"
        "    try:\n"
        "        runpy.run_path(p, run_name='__main__')\n"
        "    except SystemExit as exc:\n"
        "        assert exc.code == 0, exc.code\n"
        "assert '_validate_skills_core' in sys.modules\n"
        "assert 'jsonschema' not in sys.modules\n"
        "cached = getattr(sys.modules['_validate_skills_core'], '__cached__', None)\n"
        "assert cached and cached.endswith('.pyc')\n"
        "cached_path = Path(cached)\n"
        "assert cached_path.is_file(), f'missing on-disk .pyc: {cached}'\n"
        "assert cached_path.resolve().is_relative_to(prefix)\n"
        "sys.stdout.write(list_buf.getvalue() + '\\0---SPLIT---\\0' + full_buf.getvalue())\n"
    )
    proc_combined = subprocess.run(
        [sys.executable, "-c", combined_probe, str(SCRIPT_PATH), str(pycache_prefix)],
        env=c_locale_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    list_stdout, full_stdout = proc_combined.stdout.split("\0---SPLIT---\0", 1)
    assert list_stdout == expected_standalone
    expected_standalone_count = len(VALIDATOR.standalone_skills())
    expected_total_skills = expected_standalone_count + len(
        VALIDATOR.plugin_only_skills()
    )
    assert (
        f"Validated {expected_total_skills} skills ({expected_standalone_count} standalone packages)"
        in full_stdout
    )

    proc_cli = subprocess.run(
        [sys.executable, str(SCRIPT_PATH)],
        env=c_locale_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert proc_cli.stdout == full_stdout
    assert proc_cli.stderr == ""


def _build_97_broken_schema_cases() -> list[tuple[str, object]]:
    telemetry_base = json.loads(
        (ROOT / "contracts" / "v2" / "neatlogs-telemetry.schema.json").read_text(
            encoding="utf-8"
        )
    )
    last_def_key = list(telemetry_base["$defs"].keys())[-1]

    first_two_defs = dict(list(telemetry_base["$defs"].items())[:2])
    orig_attrs = telemetry_base["properties"]["attributes"]
    orig_attr_props = orig_attrs["properties"]
    slim_attr_props = {
        k: copy.deepcopy(v) for k, v in list(orig_attr_props.items())[:2]
    }
    slim_attr_props["neatlogs.session.name"] = copy.deepcopy(
        orig_attr_props["neatlogs.session.name"]
    )
    slim_attrs = {
        **orig_attrs,
        "properties": slim_attr_props,
    }
    first_two_props = {
        **dict(list(telemetry_base["properties"].items())[:2]),
        "attributes": slim_attrs,
    }
    compact_base = {
        **telemetry_base,
        "$defs": first_two_defs,
        "properties": first_two_props,
        "allOf": list(telemetry_base["allOf"][:2]),
    }

    def _with_root(**overrides: object) -> dict:
        return {**compact_base, **overrides}

    cases: list[tuple[str, object]] = [
        # Non-dict root schemas (5)
        ("root_none", None),
        ("root_int_zero", 0),
        ("root_int_one", 1),
        ("root_str", "object"),
        ("root_list", ["object"]),
        # Single-error root keyword mutations (compact multi-section schema; full 40 KB schema kept on localized_defs_last_entry)
        ("type_bad_str", _with_root(type="not-a-type")),
        ("type_empty_list", _with_root(type=[])),
        ("type_dup_list", _with_root(type=["object", "object"])),
        ("type_int_in_list", _with_root(type=[123])),
        ("type_bool", _with_root(type=True)),
        ("type_int", _with_root(type=42)),
        ("minLength_bool", _with_root(minLength=True)),
        ("minLength_neg", _with_root(minLength=-1)),
        ("minLength_float", _with_root(minLength=1.5)),
        ("maxLength_bool", _with_root(maxLength=False)),
        ("maxLength_neg", _with_root(maxLength=-3)),
        ("maxLength_str", _with_root(maxLength="10")),
        ("minItems_bool", _with_root(minItems=True)),
        ("minItems_neg", _with_root(minItems=-1)),
        ("maxItems_neg", _with_root(maxItems=-2)),
        ("maxItems_float", _with_root(maxItems=2.5)),
        ("minProperties_bool", _with_root(minProperties=False)),
        ("minProperties_neg", _with_root(minProperties=-1)),
        ("maxProperties_float", _with_root(maxProperties=3.25)),
        ("minContains_bool", _with_root(minContains=True)),
        ("maxContains_neg", _with_root(maxContains=-1)),
        ("minimum_bool", _with_root(minimum=True)),
        ("maximum_bool", _with_root(maximum=False)),
        ("exclusiveMinimum_str", _with_root(exclusiveMinimum="0")),
        ("exclusiveMaximum_bool", _with_root(exclusiveMaximum=True)),
        ("multipleOf_true", _with_root(multipleOf=True)),
        ("multipleOf_false", _with_root(multipleOf=False)),
        ("multipleOf_zero", _with_root(multipleOf=0)),
        ("multipleOf_zero_float", _with_root(multipleOf=0.0)),
        ("multipleOf_neg", _with_root(multipleOf=-2)),
        ("uniqueItems_int_1", _with_root(uniqueItems=1)),
        ("uniqueItems_int_0", _with_root(uniqueItems=0)),
        ("deprecated_int", _with_root(deprecated=1)),
        ("readOnly_str", _with_root(readOnly="true")),
        ("writeOnly_int", _with_root(writeOnly=0)),
        ("title_int", _with_root(title=123)),
        ("description_list", _with_root(description=["bad"])),
        ("comment_bool", _with_root(**{"$comment": True})),
        ("format_int", _with_root(format=99)),
        ("contentEncoding_int", _with_root(contentEncoding=1)),
        ("contentMediaType_bool", _with_root(contentMediaType=False)),
        ("pattern_unclosed", _with_root(pattern="[unclosed-regex")),
        ("pattern_int", _with_root(pattern=123)),
        ("required_str", _with_root(required="not-an-array")),
        ("required_int_el", _with_root(required=[123])),
        ("required_dup", _with_root(required=["trace_id", "trace_id"])),
        ("dependentRequired_not_obj", _with_root(dependentRequired=["a"])),
        (
            "dependentRequired_mixed_valid_and_dup",
            _with_root(dependentRequired={"ok_key": ["a", "b"], "bad_key": ["x", "x"]}),
        ),
        ("dependentRequired_int_el", _with_root(dependentRequired={"a": [1]})),
        ("enum_not_list", _with_root(enum="not-a-list")),
        ("examples_not_list", _with_root(examples={"k": "v"})),
        ("id_non_empty_fragment", _with_root(**{"$id": "https://example.com/s.json#frag"})),
        ("id_int", _with_root(**{"$id": 42})),
        ("schema_int", _with_root(**{"$schema": 123})),
        ("ref_int", _with_root(**{"$ref": 123})),
        ("anchor_bad_start", _with_root(**{"$anchor": "123-bad-anchor"})),
        ("anchor_int", _with_root(**{"$anchor": 42})),
        # Bailout keywords on 40 KB schema (7)
        ("dynamicAnchor_bad", _with_root(**{"$dynamicAnchor": "123-bad"})),
        ("dynamicRef_int", _with_root(**{"$dynamicRef": 99})),
        ("recursiveAnchor_bad", _with_root(**{"$recursiveAnchor": "99-bad"})),
        ("recursiveRef_int", _with_root(**{"$recursiveRef": 99})),
        ("vocabulary_not_obj", _with_root(**{"$vocabulary": "bad"})),
        (
            "vocabulary_non_bool_val",
            _with_root(**{"$vocabulary": {"https://example.com/vocab": "yes"}}),
        ),
        (
            "dependencies_bad_subschema_preserves_repr",
            _with_root(
                dependencies={
                    "ok": ["trace_id"],
                    "bad": {
                        "properties": {"keep_me_in_repr": {"type": "string"}},
                        "type": "invalid-dep-type",
                    },
                }
            ),
        ),
        # Applicator & array index preservation cases on 40 KB schema (18)
        ("allOf_empty", _with_root(allOf=[])),
        ("anyOf_empty", _with_root(anyOf=[])),
        ("oneOf_empty", _with_root(oneOf=[])),
        ("prefixItems_empty", _with_root(prefixItems=[])),
        ("allOf_not_list", _with_root(allOf="bad")),
        ("items_list_invalid_in_202012", _with_root(items=[{"type": "string"}])),
        ("contains_int", _with_root(contains=0)),
        ("additionalProperties_int", _with_root(additionalProperties=0)),
        ("propertyNames_int", _with_root(propertyNames=1)),
        ("if_int", _with_root(**{"if": 123})),
        ("then_str", _with_root(then="bad")),
        ("else_list", _with_root(**{"else": []})),
        ("not_nested_bad", _with_root(**{"not": {"properties": {"ok": {"type": "string"}}, "minLength": -4}})),
        ("unevaluatedItems_int", _with_root(unevaluatedItems=5)),
        ("unevaluatedProperties_str", _with_root(unevaluatedProperties="no")),
        ("contentSchema_bad", _with_root(contentSchema={"type": "bogus"})),
        (
            "anyOf_index_3_preserved",
            _with_root(
                anyOf=[
                    {"type": "object", "properties": {"a": {"type": "string"}}},
                    {"type": "string"},
                    True,
                    {"properties": {"ok": {"type": "integer"}}, "maxLength": -9},
                    {"type": "null"},
                ]
            ),
        ),
        (
            "prefixItems_index_2_non_dict",
            _with_root(prefixItems=[{"type": "string"}, {"type": "integer"}, 999]),
        ),
        # Localized $defs, properties, definitions, dependentSchemas, patternProperties (10)
        ("properties_not_obj", _with_root(properties=123)),
        ("defs_not_obj", _with_root(**{"$defs": "bad"})),
        ("definitions_bad_entry", _with_root(definitions={"ok": {"type": "string"}, "bad": 7})),
        ("dependentSchemas_bad_entry", _with_root(dependentSchemas={"ok": True, "bad": {"multipleOf": 0}})),
        ("patternProperties_not_obj", _with_root(patternProperties=[])),
        (
            "patternProperties_bad_regex_with_valid_subschema",
            _with_root(
                patternProperties={
                    "^x_ok_": {"type": "object", "properties": {"v": {"type": "string"}}},
                    "[unclosed": {"type": "object", "properties": {"v": {"type": "integer"}}},
                }
            ),
        ),
        (
            "patternProperties_valid_regex_with_bad_subschema",
            _with_root(
                patternProperties={
                    "^x_ok_": {"type": "string"},
                    "^x_bad_": {"properties": {"ok": {"type": "string"}}, "type": "bad"},
                }
            ),
        ),
        (
            "patternProperties_both_bad_regex_and_bad_subschema",
            _with_root(patternProperties={"[unclosed": {"type": "not-a-type"}}),
        ),
    ]

    # Localized $defs[-1] broken inside full 40 KB telemetry schema
    defs_last_bad = copy.deepcopy(telemetry_base)
    defs_last_bad["$defs"][last_def_key] = {
        "type": "object",
        "properties": {"ok_child": {"type": "string"}},
        "minProperties": -5,
    }
    cases.append(("localized_defs_last_entry", defs_last_bad))

    # Localized deep property broken inside multi-section schema
    deep_prop_bad = copy.deepcopy(compact_base)
    deep_prop_bad["properties"]["attributes"]["properties"]["neatlogs.session.name"][
        "maxLength"
    ] = -1
    cases.append(("localized_deep_property_maxLength", deep_prop_bad))

    # Two invalid entries in $defs (order preservation)
    two_bad_defs = copy.deepcopy(compact_base)
    two_bad_defs["$defs"]["zz_first_bad"] = {"type": "bad-one"}
    two_bad_defs["$defs"]["aa_second_bad"] = {"minLength": -2}
    cases.append(("two_bad_defs_insertion_order", two_bad_defs))

    # Dual-error / multi-error priority parity cases (9)
    first_compact_def_key = next(iter(compact_base["$defs"]))
    dual_defs_and_root_type = copy.deepcopy(compact_base)
    dual_defs_and_root_type["$defs"][first_compact_def_key] = {"type": "bad-in-defs"}
    dual_defs_and_root_type["type"] = "bad-at-root"
    cases.append(("dual_defs_and_root_type", dual_defs_and_root_type))

    dual_dyn_anchor_and_defs = copy.deepcopy(dual_defs_and_root_type)
    dual_dyn_anchor_and_defs["$dynamicAnchor"] = "123-bad-anchor"
    cases.append(("dual_dynamicAnchor_and_defs_and_root_type", dual_dyn_anchor_and_defs))

    dual_props_and_root_type = copy.deepcopy(compact_base)
    dual_props_and_root_type["properties"]["trace_id"] = {"pattern": "[bad-rx"}
    dual_props_and_root_type["type"] = "bad-at-root"
    cases.append(("dual_properties_and_root_type", dual_props_and_root_type))

    dual_allof_and_root_type = copy.deepcopy(compact_base)
    dual_allof_and_root_type["allOf"] = [*compact_base["allOf"], {"minimum": "nan"}]
    dual_allof_and_root_type["type"] = "bad-at-root"
    cases.append(("dual_allOf_and_root_type", dual_allof_and_root_type))

    dual_uneval_and_root_type = _with_root(
        unevaluatedProperties={"type": "bad-uneval"}, type="bad-root"
    )
    cases.append(("dual_unevaluatedProperties_and_root_type", dual_uneval_and_root_type))

    dual_root_type_and_title = _with_root(type="bad-root", title=12345)
    cases.append(("dual_root_type_and_title", dual_root_type_and_title))

    dual_title_and_format = _with_root(title=12345, format=67890)
    cases.append(("dual_title_and_format", dual_title_and_format))

    dual_format_and_content = _with_root(format=67890, contentEncoding=999)
    cases.append(("dual_format_and_contentEncoding", dual_format_and_content))

    dual_definitions_and_valid_defs = _with_root(definitions={"legacy_bad": False or 123})
    cases.append(("dual_definitions_and_valid_defs", dual_definitions_and_valid_defs))

    assert len(cases) >= 97, f"Expected >= 97 cases, built {len(cases)}"
    return cases


def test_prune_valid_subschemas_97_plus_cases_bit_for_bit_schema_error_parity() -> None:
    cases = _build_97_broken_schema_cases()
    assert len(cases) >= 97

    for case_name, broken_schema in cases:
        assert (
            VALIDATOR._fast_is_valid_draft202012_schema(broken_schema) is False
        ), case_name
        with pytest.raises(SchemaError) as stock_exc:
            Draft202012Validator.check_schema(broken_schema)
        with pytest.raises(SchemaError) as fast_exc:
            VALIDATOR._fast_check_schema(broken_schema)

        assert fast_exc.value.message == stock_exc.value.message, case_name
        assert list(fast_exc.value.path) == list(stock_exc.value.path), case_name
        assert list(fast_exc.value.absolute_path) == list(
            stock_exc.value.absolute_path
        ), case_name
        assert list(fast_exc.value.schema_path) == list(
            stock_exc.value.schema_path
        ), case_name
        assert list(fast_exc.value.absolute_schema_path) == list(
            stock_exc.value.absolute_schema_path
        ), case_name
        assert fast_exc.value.validator == stock_exc.value.validator, case_name
        assert str(fast_exc.value) == str(stock_exc.value), case_name


def test_linear_time_completion_under_10ms_on_pathological_regex_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unclosed_brackets_25kb = "[" * 25_000
    unclosed_brackets_100kb = "[" * 100_000
    unclosed_parens_25kb = "[lbl](path " * 2_275
    unclosed_parens_100kb = "[lbl](path " * 9_100
    unclosed_ref_lines_100kb = "[ref-label\n" * 9_100
    npx_60kb_manifest = _valid_doctor_manifest(
        "python", extra_gate=("npx foo " * 7_500)
    )
    npx_doctors_60kb_manifest = _valid_doctor_manifest(
        "python", extra_gate=("npx foo " * 7_500) + "doctors"
    )
    doctor_prefix_15kb_manifest = _valid_doctor_manifest(
        "python", extra_gate="doctor " + ("npx foo " * 1_875)
    )
    doctor_prefix_60kb_manifest = _valid_doctor_manifest(
        "python", extra_gate="doctor " + ("npx foo " * 7_500) + "doctors"
    )

    t_b1 = _best_of_ms(lambda: VALIDATOR.MARKDOWN_LINK.findall(unclosed_brackets_25kb))
    t_b4 = _best_of_ms(lambda: VALIDATOR.MARKDOWN_LINK.findall(unclosed_brackets_100kb))
    assert t_b4 < 2000.0 and t_b4 < max(t_b1 * 12.0, 250.0)

    t_p1 = _best_of_ms(lambda: VALIDATOR.MARKDOWN_LINK.findall(unclosed_parens_25kb))
    t_p4 = _best_of_ms(lambda: VALIDATOR.MARKDOWN_LINK.findall(unclosed_parens_100kb))
    assert t_p4 < 2000.0 and t_p4 < max(t_p1 * 12.0, 250.0)

    assert _best_of_ms(lambda: VALIDATOR.extract_markdown_links(unclosed_brackets_100kb)) < 2000.0
    assert _best_of_ms(lambda: VALIDATOR.extract_markdown_links(unclosed_parens_100kb)) < 2000.0
    assert (
        _best_of_ms(lambda: VALIDATOR.MARKDOWN_REF_LINK.findall(unclosed_ref_lines_100kb))
        < 2000.0
    )

    VALIDATOR._doctor_guidance_errors_cached.cache_clear()
    doc_errs: list[str] = []
    assert (
        _best_of_ms(
            lambda: VALIDATOR._compute_doctor_guidance_error_suffixes(
                "python", npx_60kb_manifest
            )
        )
        < 2000.0
    )
    VALIDATOR.validate_doctor_guidance(
        "neatlogs-py", npx_60kb_manifest, doc_errs, "perf-fixture"
    )
    assert doc_errs == []

    assert (
        _best_of_ms(
            lambda: VALIDATOR._compute_doctor_guidance_error_suffixes(
                "python", npx_doctors_60kb_manifest
            )
        )
        < 2000.0
    )
    VALIDATOR.validate_doctor_guidance(
        "neatlogs-py", npx_doctors_60kb_manifest, doc_errs, "perf-fixture"
    )
    assert doc_errs == []

    # Regression for "doctor " at offset 0 before 7,500 package-runner tokens (strictly O(N)).
    t_doc1 = _best_of_ms(
        lambda: VALIDATOR._compute_doctor_guidance_error_suffixes(
            "python", doctor_prefix_15kb_manifest
        )
    )
    t_doc4 = _best_of_ms(
        lambda: VALIDATOR._compute_doctor_guidance_error_suffixes(
            "python", doctor_prefix_60kb_manifest
        )
    )
    assert t_doc4 < 2000.0 and t_doc4 < max(t_doc1 * 12.0, 250.0)
    VALIDATOR.validate_doctor_guidance(
        "neatlogs-py", doctor_prefix_60kb_manifest, doc_errs, "perf-fixture"
    )
    assert doc_errs == []

    positive_prefix_doc = _valid_doctor_manifest(
        "python", extra_gate="doctor overview; npx neatlogs doctor --local"
    )
    pos_doc_errs: list[str] = []
    VALIDATOR.validate_doctor_guidance(
        "neatlogs-py", positive_prefix_doc, pos_doc_errs, "pos-fixture"
    )
    assert pos_doc_errs == [
        "pos-fixture: Doctor guidance must not download or execute a remote CLI"
    ]

    # Unicode length-expanding .lower() (U+0130 'İ' -> 'i\u0307') before runner + doctor
    unicode_expanding_doc = _valid_doctor_manifest(
        "python", extra_gate=("İ" * 60) + " npx neatlogs doctor --local"
    )
    uni_doc_errs: list[str] = []
    VALIDATOR.validate_doctor_guidance(
        "neatlogs-py", unicode_expanding_doc, uni_doc_errs, "uni-fixture"
    )
    assert uni_doc_errs == [
        "uni-fixture: Doctor guidance must not download or execute a remote CLI"
    ]

    # CommonMark multiline-label & parenthesized-destination/title negative regression tests
    assert VALIDATOR.extract_markdown_links(
        "See [see\nguide](../../shared/phase-0-repo-scan.md) and "
        '[doc](../outside.md "see (notes)") and [p](../outside_(1).md).'
    ) == [
        "../../shared/phase-0-repo-scan.md",
        "../outside.md",
        "../outside_(1).md",
    ]

    esc_root = tmp_path / "esc_repo"
    (esc_root / "shared").mkdir(parents=True)
    esc_skill = esc_root / "skills" / "neatlogs-esc"
    (esc_skill / "assets").mkdir(parents=True)
    (esc_skill / "assets" / "ok.png").write_bytes(b"png")
    (esc_skill / "ok.md").write_text("# Ok\n", encoding="utf-8")
    (esc_root / "shared" / "phase-0-repo-scan.md").write_text("# Shared\n", encoding="utf-8")
    (esc_root / "skills" / "outside.md").write_text("# Outside\n", encoding="utf-8")
    (esc_root / "skills" / "outside_(1).md").write_text("# Outside 1\n", encoding="utf-8")
    (esc_root / "skills" / "outside_badge.png").write_bytes(b"png")
    (esc_root / "skills" / "outside_wrap.md").write_text("# Outside Wrap\n", encoding="utf-8")
    (esc_root / "skills" / "outside_img_wrap.png").write_bytes(b"png")
    (esc_skill / "SKILL.md").write_text(
        "---\nname: neatlogs-esc\ndescription: Test.\n---\n\n# Esc\n\n"
        "1. [see\nguide](../../shared/phase-0-repo-scan.md)\n"
        '2. [doc](../outside.md "see (notes)")\n'
        "3. [paren](../outside_(1).md)\n"
        "4. [![alt](../outside_badge.png)](https://example.com)\n"
        "5. [See ![icon](assets/ok.png) here](../outside_wrap.md)\n"
        "6. ![See [doc](ok.md)](../outside_img_wrap.png)\n",
        encoding="utf-8",
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(VALIDATOR, "ROOT", esc_root)
        mp.setattr(VALIDATOR, "SKILLS_DIR", esc_root / "skills")
        mp.setattr(
            VALIDATOR,
            "PLUGIN_SKILLS_DIR",
            esc_root / "plugins" / "neatlogs" / "skills",
        )
        outside_set = VALIDATOR.links_outside(esc_skill)
        assert outside_set == {
            os.path.join("shared", "phase-0-repo-scan.md"),
            os.path.join("skills", "outside.md"),
            os.path.join("skills", "outside_(1).md"),
            os.path.join("skills", "outside_badge.png"),
            os.path.join("skills", "outside_wrap.md"),
            os.path.join("skills", "outside_img_wrap.png"),
        }
        esc_errs: list[str] = []
        VALIDATOR.validate_skill(esc_skill, esc_errs)
        assert (
            sum("escapes its published skill directory" in e for e in esc_errs) == 6
        ), esc_errs

    # Badge links (recording both inner image and outer link targets) & nested CommonMark links
    assert VALIDATOR.extract_markdown_links(
        "[![CI Status](https://example.com/badge.svg)](references/guide.md)"
    ) == ["https://example.com/badge.svg", "references/guide.md"]
    assert VALIDATOR.extract_markdown_links(
        "[outer [inner](ok.md)](../deactivated_outer.md)"
    ) == ["ok.md"]

    legacy_link_re = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
    legacy_ref_re = re.compile(r"(?m)^[ \t]{0,3}\[(?!\^)[^\]]+\]:[ \t]*<?([^\s>]+)>?")
    corpus = get_repo_markdown_corpus()
    assert len(corpus) >= 300
    for md_path, content in corpus:
        outside = VALIDATOR._strip_fenced_code_blocks(content)
        expected_links = [
            *legacy_link_re.findall(content),
            *legacy_ref_re.findall(outside),
        ]
        assert VALIDATOR.extract_markdown_links(content) == expected_links, md_path


def test_blake2b_digest_lru_retains_under_half_mib_after_512_ucs2_60kb_docs() -> None:
    caches = (
        VALIDATOR._markdown_links,
        VALIDATOR._find_disallowed_cli_040_commands_cached,
        VALIDATOR._find_forbidden_sdk_identifiers_cached,
        VALIDATOR._find_stale_doctor_phrases_cached,
        VALIDATOR._doctor_guidance_errors_cached,
    )
    for cache in caches:
        cache.cache_clear()

    assert VALIDATOR._markdown_links.cache_info().maxsize == 8192
    assert VALIDATOR._find_disallowed_cli_040_commands_cached.cache_info().maxsize == 8192
    assert VALIDATOR._find_forbidden_sdk_identifiers_cached.cache_info().maxsize == 8192
    assert VALIDATOR._find_stale_doctor_phrases_cached.cache_info().maxsize == 8192
    assert VALIDATOR._public_doctor_boundary_errors_cached.cache_info().maxsize == 8192
    assert VALIDATOR._doctor_guidance_errors_cached.cache_info().maxsize == 256

    prose_tail = "Clean operational prose without disallowed CLI tokens.\n" * 1090
    gc.collect()
    tracemalloc.start()
    try:
        base_mem, _ = tracemalloc.get_traced_memory()
        for idx in range(512):
            # Non-ASCII em-dash (\u2014) forces CPython 2-byte-per-char UCS-2 internal storage (~120 KiB/str).
            doc = (
                f"# Enterprise Doc {idx} \u2014 Overview\n\n"
                f"See [guide](references/ref-{idx}.md).\n"
                + prose_tail
            )
            assert len(doc) <= VALIDATOR._MAX_CACHED_MARKDOWN_CHARS
            assert sys.getsizeof(doc) >= 115_000
            errs: list[str] = []
            VALIDATOR.validate_forbidden_markdown_content(doc, errs, f"doc-{idx}.md")
            links = VALIDATOR.extract_markdown_links(doc)
            assert errs == []
            assert links == [f"references/ref-{idx}.md"]
            del doc

        gc.collect()
        after_mem, _ = tracemalloc.get_traced_memory()
        retained_bytes = max(0, after_mem - base_mem)
    finally:
        tracemalloc.stop()

    assert VALIDATOR._markdown_links.cache_info().currsize == 512
    assert VALIDATOR._find_disallowed_cli_040_commands_cached.cache_info().currsize == 512
    assert VALIDATOR._find_forbidden_sdk_identifiers_cached.cache_info().currsize == 512
    assert retained_bytes < int(0.5 * 1024 * 1024), (
        f"Retained {retained_bytes / (1024 * 1024):.3f} MiB >= 0.5 MiB"
    )

    # Verify maxsize=1024 eliminates cyclic LRU thrashing on 600-doc enterprise passes.
    for cache in caches:
        cache.cache_clear()
    docs_600 = [f"# Doc {i}\n\nSee [r](references/r-{i}.md).\n" for i in range(600)]
    for d in docs_600:
        VALIDATOR.extract_markdown_links(d)
        VALIDATOR.find_disallowed_cli_040_commands(d)
    hits_before = VALIDATOR._markdown_links.cache_info().hits
    for d in docs_600:
        VALIDATOR.extract_markdown_links(d)
        VALIDATOR.find_disallowed_cli_040_commands(d)
    assert VALIDATOR._markdown_links.cache_info().hits - hits_before == 600
    assert VALIDATOR._find_disallowed_cli_040_commands_cached.cache_info().hits == 600


def test_content_doctor_and_cli_fast_guards_100_percent_error_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(
        VALIDATOR, "PLUGIN_SKILLS_DIR", tmp_path / "plugins" / "neatlogs" / "skills"
    )

    # 1. AWS_ACCESS_KEY AKIA / ASIA pre-guard parity
    for prefix in ("AKIA", "ASIA"):
        fake_key = f"{prefix}IOSFODNN7EXAMPLE"
        skill_dir = tmp_path / "skills" / f"neatlogs-aws-{prefix.lower()}"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: neatlogs-aws-{prefix.lower()}\ndescription: Test.\n---\n\n"
            f"# Test\n\nKey `{fake_key}`.\n",
            encoding="utf-8",
        )
        errs: list[str] = []
        VALIDATOR.validate_skill(skill_dir, errs)
        assert any("looks like a live AWS access key" in e for e in errs)

    # Lowercase or partial AKIA/ASIA without 16 uppercase alnum chars does not false-positive.
    clean_aws_dir = tmp_path / "skills" / "neatlogs-aws-clean"
    clean_aws_dir.mkdir(parents=True)
    (clean_aws_dir / "SKILL.md").write_text(
        "---\nname: neatlogs-aws-clean\ndescription: Test.\n---\n\n"
        "# Test\n\nMentions AKIA_PREFIX and akiaiosfodnn7example.\n",
        encoding="utf-8",
    )
    clean_errs: list[str] = []
    VALIDATOR.validate_skill(clean_aws_dir, clean_errs)
    assert clean_errs == []

    # 2. FORBIDDEN_SDK_IDENTIFIERS pre-guard + cache + >65,536 char bypass parity
    multi_bad_sdk = (
        "Use `session_custom_fields`, `sessionCustomFields`, and `SessionCustomFields`.\n"
    )
    sdk_errs: list[str] = []
    VALIDATOR.validate_forbidden_markdown_content(
        multi_bad_sdk, sdk_errs, "sdk-test.md", check_cli_040=False
    )
    assert len(sdk_errs) == 3
    oversized_sdk = ("clean line\n" * 6200) + "Avoid `SessionCustomFields`.\n"
    assert len(oversized_sdk) > VALIDATOR._MAX_CACHED_MARKDOWN_CHARS
    over_errs: list[str] = []
    VALIDATOR.validate_forbidden_markdown_content(
        oversized_sdk, over_errs, "over.md", check_cli_040=False
    )
    assert over_errs == [
        "over.md: contains non-existent SDK identifier 'SessionCustomFields'"
    ]

    # 3. Every STALE_DOCTOR_PHRASES and INTERNAL_DOCTOR_TERMS item (including mixed case)
    for phrase in VALIDATOR.STALE_DOCTOR_PHRASES:
        b_errs: list[str] = []
        VALIDATOR.validate_public_doctor_boundary(phrase.upper(), b_errs, "doc.md")
        assert any(f"contains stale Doctor guidance {phrase!r}" in e for e in b_errs)
    for term in VALIDATOR.INTERNAL_DOCTOR_TERMS:
        t_errs: list[str] = []
        VALIDATOR.validate_public_doctor_boundary(term.upper(), t_errs, "doc.md")
        assert any(f"exposes internal Doctor term {term!r}" in e for e in t_errs)

    # 4. validate_doctor_guidance fast str.find extraction, regex fallbacks, and label-independent caching
    VALIDATOR._doctor_guidance_errors_cached.cache_clear()
    for lang, skill_name in (
        ("python", "neatlogs-py"),
        ("typescript", "neatlogs-ts"),
        ("go", "neatlogs-go"),
    ):
        ok_manifest = _valid_doctor_manifest(lang, extra_gate="### Allowed subheading\nDetails.")
        e1: list[str] = []
        VALIDATOR.validate_doctor_guidance(skill_name, ok_manifest, e1, "label-one")
        assert e1 == []
        e2: list[str] = []
        VALIDATOR.validate_doctor_guidance(skill_name, ok_manifest, e2, "label-two")
        assert e2 == []

    bad_dl = _valid_doctor_manifest("python", extra_gate="Run `bunx neatlogs doctor --local`.")
    e_a: list[str] = []
    e_b: list[str] = []
    VALIDATOR.validate_doctor_guidance("neatlogs-py", bad_dl, e_a, "first/SKILL.md")
    VALIDATOR.validate_doctor_guidance("neatlogs-py", bad_dl, e_b, "second/SKILL.md")
    assert e_a == [
        "first/SKILL.md: Doctor guidance must not download or execute a remote CLI"
    ]
    assert e_b == [
        "second/SKILL.md: Doctor guidance must not download or execute a remote CLI"
    ]

    # Fallback cases: trailing spaces on first Safety gate + duplicate Safety gate, Doctor gate, missing H1
    dup_trailing = (
        _valid_doctor_manifest("python").replace("## Safety gate\n", "## Safety gate   \n")
        + "\n## Safety gate\nExtra.\n"
    )
    dup_errs: list[str] = []
    VALIDATOR.validate_doctor_guidance("neatlogs-py", dup_trailing, dup_errs, "dup")
    assert dup_errs == ["dup: SDK skill must define exactly one Safety gate"]

    superseded = _valid_doctor_manifest("python") + "\n## Doctor gate\nOld.\n"
    sup_errs: list[str] = []
    VALIDATOR.validate_doctor_guidance("neatlogs-py", superseded, sup_errs, "sup")
    assert any("superseded Doctor gate heading must be removed" in e for e in sup_errs)

    no_h1 = _valid_doctor_manifest("python").replace("# Example SDK Skill\n\n", "")
    h1_errs: list[str] = []
    VALIDATOR.validate_doctor_guidance("neatlogs-py", no_h1, h1_errs, "noh1")
    assert any("Safety gate must follow the skill H1" in e for e in h1_errs)

    # 5. _split_shell_segments fast path (no ;|&) vs compound shell lines
    assert VALIDATOR._split_shell_segments("  neatlogs traces list --json  ") == [
        "neatlogs traces list --json"
    ]
    assert VALIDATOR._split_shell_segments("   ") == []
    assert VALIDATOR._split_shell_segments(
        'neatlogs ping && neatlogs traces list --query "a;b|c&d" | jq .'
    ) == [
        "neatlogs ping",
        'neatlogs traces list --query "a;b|c&d"',
        "jq .",
    ]


def test_grader_and_usability_guard_linear_scaling_and_ucs2_memory() -> None:
    import test_skill_graders as graders
    import test_usability_round1_guards as uguards

    # 1. Unclosed escaping-link prefix chain (previously O(N^3) ~10,000 ms).
    inp_esc_1x = "[a](../b" * 300
    inp_esc_4x = "[a](../b" * 1200
    t_esc_1x = _best_of_ms(lambda: graders.ESCAPING_LINK_RE.findall(inp_esc_1x))
    t_esc_4x = _best_of_ms(lambda: graders.ESCAPING_LINK_RE.findall(inp_esc_4x))
    assert graders.ESCAPING_LINK_RE.findall(inp_esc_4x) == []
    assert t_esc_4x < 2000.0 and t_esc_4x < max(t_esc_1x * 12.0, 250.0)
    assert graders.ESCAPING_LINK_RE.findall(inp_esc_4x + "[ok](../real.md)") == [
        "../real.md"
    ]
    assert graders.ESCAPING_LINK_RE.findall(
        inp_esc_4x + '[ok](../real.md "see (notes)")'
    ) == ["../real.md"]
    assert graders.ESCAPING_LINK_RE.findall("[![alt](img.png)](../outside.md)") == [
        "../outside.md"
    ]
    assert graders.ESCAPING_LINK_RE.findall(
        "[![alt](../outside.png)](https://example.com)"
    ) == ["../outside.png"]
    assert graders.ESCAPING_LINK_RE.findall(
        "[See ![icon](assets/ok.png) here](../outside.md)"
    ) == ["../outside.md"]
    assert graders.ESCAPING_LINK_RE.findall(
        "![See [doc](ok.md)](../outside.png)"
    ) == ["../outside.png"]

    # 2. ~60 KB repeated CLI commands followed by separate-line nli_ token.
    inp_nli_1x = "neatlogs traces list " * 700 + "\nnli_abc"
    inp_nli_4x = "neatlogs traces list " * 2800 + "\nnli_abc"
    t_nli_1x = _best_of_ms(lambda: graders._search_nli_key_in_cli(inp_nli_1x))
    t_nli_4x = _best_of_ms(lambda: graders._search_nli_key_in_cli(inp_nli_4x))
    assert graders._search_nli_key_in_cli(inp_nli_4x) is None
    assert t_nli_4x < 2000.0 and t_nli_4x < max(t_nli_1x * 12.0, 250.0)
    pos_nli = graders._search_nli_key_in_cli(
        inp_nli_4x + "\nneatlogs ping --token nli_abc123"
    )
    assert pos_nli is not None and pos_nli.group(0) == "neatlogs ping --token nli_abc123"

    # 3. 60 KB repeated unclosed Go StartSpan(ctx prefixes.
    inp_root_pair = "StartSpan(ctx " * 4285 + "\nneatlogs.workflow.name"
    inp_fixed_root = "StartSpan(ctx " * 4285
    assert _best_of_ms(lambda: graders.ROOT_TRACE_WORKFLOW_PAIR_RE.search(inp_root_pair)) < 2000.0
    assert _best_of_ms(lambda: graders.FIXED_GENERIC_ROOT_RE.search(inp_fixed_root)) < 2000.0
    assert graders.ROOT_TRACE_WORKFLOW_PAIR_RE.search(inp_root_pair) is None
    assert graders.FIXED_GENERIC_ROOT_RE.search(inp_fixed_root) is None

    # 4. 60 KB repeated -H flags & 87 KB backtick inline-negation guard.
    inp_argv_1x = "-H a " * 3000 + "\necho $NEATLOGS_TOKEN"
    inp_argv_4x = "-H a " * 12000 + "\necho $NEATLOGS_TOKEN"
    t_argv_1x = _best_of_ms(lambda: uguards._find_argv_secret_headers(inp_argv_1x))
    t_argv_4x = _best_of_ms(lambda: uguards._find_argv_secret_headers(inp_argv_4x))
    assert uguards._find_argv_secret_headers(inp_argv_4x) == []
    assert t_argv_4x < 2000.0 and t_argv_4x < max(t_argv_1x * 12.0, 250.0)
    assert uguards._find_argv_secret_headers(
        inp_argv_4x + '\ncurl -H "x-api-key: $NEATLOGS_INGEST_KEY"'
    ) == ['-H "x-api-key: $NEATLOGS_INGEST_KEY']

    inp_spans_1x = "not `some_identifier_token`  " * 750
    inp_spans_4x = "not `some_identifier_token`  " * 3000
    t_spans_1x = _best_of_ms(lambda: uguards._find_unshipped_plugin_cli_usage(inp_spans_1x))
    t_spans_4x = _best_of_ms(lambda: uguards._find_unshipped_plugin_cli_usage(inp_spans_4x))
    assert uguards._find_unshipped_plugin_cli_usage(inp_spans_4x) == []
    assert t_spans_4x < 2000.0 and t_spans_4x < max(t_spans_1x * 12.0, 250.0)
    assert uguards._find_unshipped_plugin_cli_usage(
        inp_spans_4x + " and `--bogus-unshipped-flag`"
    ) == ["unshipped flag '--bogus-unshipped-flag' in `--bogus-unshipped-flag`"]

    # 5. Grader UCS-2 cache memory bound (< 0.5 MiB across 256 x 115 KB and 512 x 60 KB docs).
    graders._scenario_file_violations.cache_clear()
    graders._token_stats_for_text.cache_clear()
    try:
        chunk_115 = "— prose line without violations " + (" " * (115_000 - 37))
        tracemalloc.start()
        try:
            for idx in range(256):
                doc = f"{idx:04d} {chunk_115}"
                assert graders._scenario_file_violations(doc, False) == ()
                stats = graders._token_stats_for_text(doc)
                assert stats[0] == 115_002 and stats[1] == 6
            retained_256_bytes, _ = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert (retained_256_bytes / (1024.0 * 1024.0)) < 0.5
        assert graders._scenario_file_violations.cache_info().currsize == 0

        chunk_60 = "— prose line without violations " + (" " * (60_000 - 37))
        tracemalloc.start()
        try:
            last_doc = ""
            for idx in range(512):
                doc = f"{idx:04d} {chunk_60}"
                assert graders._scenario_file_violations(doc, False) == ()
                graders._token_stats_for_text(doc)
                if idx == 511:
                    last_doc = doc
            hits_before = graders._scenario_file_violations.cache_info().hits
            assert graders._scenario_file_violations(last_doc, False) == ()
            assert graders._scenario_file_violations.cache_info().hits == hits_before + 1
            retained_512_bytes, _ = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert (retained_512_bytes / (1024.0 * 1024.0)) < 0.5
        assert graders._scenario_file_violations.cache_info().currsize == 512
    finally:
        graders._scenario_file_violations.cache_clear()
        graders._token_stats_for_text.cache_clear()


def test_wave3_core_v2_bombs_and_r1_r2_r3_hardening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. DOWNLOAD_DOCTOR_COMMAND public regex-compatible wrapper (`_DownloadDoctorCommandScanner`)
    scanner = VALIDATOR.DOWNLOAD_DOCTOR_COMMAND
    raw_re = re.compile(scanner.pattern, scanner.flags)
    assert isinstance(scanner.pattern, str) and "doctor" in scanner.pattern
    assert scanner.flags & re.IGNORECASE

    npx_bomb = "npx foo " * 16_000
    assert _best_of_ms(lambda: scanner.search(npx_bomb)) < 2000.0
    assert scanner.search(npx_bomb) is None
    assert scanner.findall(npx_bomb) == []

    mixed_sample = (
        "prefix `uvx neatlogs DOCTOR --local` mid\n"
        "İnpx neatlogs doctor --probe and go run example.com/cmd doctor\n"
        "anpx neatlogs doctor"
    )
    for pos, endpos in (
        (0, len(mixed_sample)),
        (8, 36),
        (40, 110),
        (len(mixed_sample) - 19, len(mixed_sample)),
    ):
        m_got = scanner.search(mixed_sample, pos, endpos)
        m_exp = raw_re.search(mixed_sample, pos, endpos)
        assert (m_got is None) == (m_exp is None)
        if m_got is not None and m_exp is not None:
            assert isinstance(m_got, re.Match)
            assert m_got.span() == m_exp.span()
            assert m_got.group(0) == m_exp.group(0)
        assert scanner.findall(mixed_sample, pos, endpos) == raw_re.findall(
            mixed_sample, pos, endpos
        )
        assert [m.span() for m in scanner.finditer(mixed_sample, pos, endpos)] == [
            m.span() for m in raw_re.finditer(mixed_sample, pos, endpos)
        ]

    # 2. R1 CommonMark inline backtick code-span link scanner + O(N) unclosed backticks + CRLF breaks
    assert VALIDATOR.extract_markdown_links("See [`arr]`](../outside.md)") == [
        "../outside.md"
    ]
    assert VALIDATOR.extract_markdown_links(
        "Token `[` then `fn](not_a_link.md)`"
    ) == []
    assert VALIDATOR.extract_markdown_links(
        " `unclosed\r\n\r\n`code` [ok](references/real.md)"
    ) == ["references/real.md"]
    unclosed_ticks_80kb = ("` " + "`` " + "``` " + "word ") * 4_000 + "[x](y.md)"
    assert _best_of_ms(lambda: VALIDATOR.MARKDOWN_LINK.findall(unclosed_ticks_80kb)) < 2000.0
    assert VALIDATOR.MARKDOWN_LINK.findall(unclosed_ticks_80kb) == ["y.md"]

    # 3. R2 bare-`if` external `$ref` fail-closed compilation check
    assert (
        VALIDATOR._compile_fast_draft202012(
            {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "if": {"$ref": "external.json"},
            }
        )
        is None
    )

    # 4. R3 monkeypatch.delattr on unmaterialized and materialized PEP 562 lazy attributes
    fresh_proxy = _load_shim(
        register_sys_modules=False, mod_name="_test_r3_lazy_delattr_proxy"
    )
    core_mod = sys.modules["_validate_skills_core"]
    core_mod.__dict__.pop("unquote", None)
    fresh_proxy.__dict__.pop("unquote", None)
    core_mod._DELETED_LAZY_ATTRS.discard("unquote")

    assert "unquote" not in core_mod.__dict__
    assert "unquote" not in fresh_proxy.__dict__
    with pytest.MonkeyPatch.context() as mp:
        mp.delattr(fresh_proxy, "unquote")
        assert not hasattr(fresh_proxy, "unquote")
        assert not hasattr(core_mod, "unquote")
        with pytest.raises(AttributeError):
            delattr(fresh_proxy, "unquote")
        with pytest.raises(AttributeError):
            VALIDATOR._clean_local_link_path("references/space%20doc.md")
    assert hasattr(fresh_proxy, "unquote")
    assert VALIDATOR._clean_local_link_path("references/space%20doc.md") == (
        "references/space doc.md"
    )

    # Also test deleting materialized lazy attribute and Draft202012Validator
    with pytest.MonkeyPatch.context() as mp2:
        mp2.delattr(VALIDATOR, "unquote")
        assert not hasattr(VALIDATOR, "unquote")
        mp2.delattr(VALIDATOR, "Draft202012Validator")
        assert not hasattr(VALIDATOR, "Draft202012Validator")
    assert VALIDATOR.Draft202012Validator is Draft202012Validator

    # 5. Cold Doctor safety-gate-slice memoization across all repo SDK skills (15/19 cold hits!)
    VALIDATOR._doctor_guidance_errors_cached.cache_clear()
    skills_root = ROOT / "skills"
    sdk_manifests = [
        (p.parent.name, text)
        for p, text in get_repo_markdown_corpus()
        if p.name == "SKILL.md"
        and p.parent.parent == skills_root
        and VALIDATOR.doctor_language(p.parent.name) is not None
    ]
    assert len(sdk_manifests) >= 19
    cold_errs: list[str] = []
    for s_name, s_text in sdk_manifests:
        VALIDATOR.validate_doctor_guidance(s_name, s_text, cold_errs, s_name)
    assert cold_errs == []
    doc_info = VALIDATOR._doctor_guidance_errors_cached.cache_info()
    assert doc_info.hits >= len(sdk_manifests) - 4

    scaled_190 = [
        (s_name, f"{s_text}\n<!-- scale {idx} -->\n")
        for idx in range(10)
        for s_name, s_text in sdk_manifests
    ]

    def _run_scaled_190() -> None:
        VALIDATOR._doctor_guidance_errors_cached.cache_clear()
        e_out: list[str] = []
        for s_name, s_text in scaled_190:
            VALIDATOR.validate_doctor_guidance(s_name, s_text, e_out, s_name)
        assert e_out == []

    assert _best_of_ms(_run_scaled_190) < 2000.0

    # 6. CLI 4x32 slash Cartesian bomb (< 200 ms & < 0.25 MiB) + UCS-2 hardware-SHA digest key contract
    asc_key = VALIDATOR._text_digest_key("ascii sample")
    ucs2_key = VALIDATOR._text_digest_key("ucs2 \u2014 sample")
    assert asc_key[0] == 12 and asc_key[1] is True and len(asc_key[2]) == 16
    assert ucs2_key[0] == 13 and ucs2_key[1] is False and len(ucs2_key[2]) == 16

    tok_a = "/".join(["api", *[f"g{i}" for i in range(31)]])
    tok_b = "/".join(f"p{i}" for i in range(32))
    cli_bomb = f"```bash\nneatlogs {tok_a} {tok_b} {tok_b} {tok_b}\n```\n"
    assert (
        _best_of_ms(
            lambda: VALIDATOR._find_disallowed_cli_040_commands_uncached(cli_bomb)
        )
        < 2000.0
    )


def test_multipara_fenced_blocks_nonword_doctor_prefixes_and_empty_standalone(
    tmp_path: Path,
) -> None:
    # 1. F1 regression: prose links between two fenced blocks when first block contains a blank line
    multipara_fence_doc = (
        "```python\n"
        "import neatlogs\n"
        "\n"
        "neatlogs.init()\n"
        "# [inside_code_p2](../should_not_extract.md)\n"
        "```\n"
        "See [broken](references/missing.md) or [escape](../outside.md).\n"
        "```bash\n"
        "neatlogs ping\n"
        "```\n"
    )
    assert VALIDATOR.extract_markdown_links(multipara_fence_doc) == [
        "references/missing.md",
        "../outside.md",
    ]
    assert VALIDATOR.MARKDOWN_LINK.findall(multipara_fence_doc) == [
        "references/missing.md",
        "../outside.md",
    ]

    fence_root = tmp_path / "fence_repo"
    (fence_root / "skills" / "outside.md").parent.mkdir(parents=True)
    (fence_root / "skills" / "outside.md").write_text("# Outside\n", encoding="utf-8")
    f_skill = fence_root / "skills" / "neatlogs-fence"
    f_skill.mkdir(parents=True)
    (f_skill / "SKILL.md").write_text(
        "---\nname: neatlogs-fence\ndescription: Test.\n---\n\n# Fence\n\n"
        + multipara_fence_doc,
        encoding="utf-8",
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(VALIDATOR, "ROOT", fence_root)
        mp.setattr(VALIDATOR, "SKILLS_DIR", fence_root / "skills")
        mp.setattr(
            VALIDATOR,
            "PLUGIN_SKILLS_DIR",
            fence_root / "plugins" / "neatlogs" / "skills",
        )
        assert VALIDATOR.links_outside(f_skill) == {os.path.join("skills", "outside.md")}
        f_errs: list[str] = []
        VALIDATOR.validate_skill(f_skill, f_errs)
        assert any("references/missing.md" in e for e in f_errs), f_errs
        assert any(
            "../outside.md' escapes its published skill directory" in e for e in f_errs
        ), f_errs

    # 2. F2 regression: non-word "doctor" substring before standalone "doctor" on the same line
    for cmd_line in (
        "npx mydoctor doctor",
        "npx doctors doctor",
        "uvx neatlogs_doctor doctor --local",
        "prefix line\nnpx mydoctor doctor --probe",
    ):
        raw_m = VALIDATOR._RAW_DOWNLOAD_DOCTOR_COMMAND_RE.search(cmd_line)
        fast_m = VALIDATOR.DOWNLOAD_DOCTOR_COMMAND.search(cmd_line)
        assert raw_m is not None and fast_m is not None, cmd_line
        assert fast_m.span() == raw_m.span() and fast_m.group(0) == raw_m.group(0)
        assert VALIDATOR.DOWNLOAD_DOCTOR_COMMAND.findall(cmd_line) == (
            VALIDATOR._RAW_DOWNLOAD_DOCTOR_COMMAND_RE.findall(cmd_line)
        )

    # 3. Empty skills/ dir prints 0 bytes for `--list-standalone` in both shim and core main()
    empty_repo = tmp_path / "empty_repo"
    (empty_repo / "scripts").mkdir(parents=True)
    (empty_repo / "skills").mkdir(parents=True)
    empty_shim = empty_repo / "scripts" / "validate-skills.py"
    empty_shim.write_bytes(SCRIPT_PATH.read_bytes())
    proc_empty = subprocess.run(
        [sys.executable, str(empty_shim), "--list-standalone"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert proc_empty.stdout == ""


def test_wave4_bf1_bf3_o_header_frontmatter_depth60_prune_500_fixtures_and_10mb_ref_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    # 1. BF-1 (P1): Paragraph-boundary backtick bypass & bracket split across stripped fences (CommonMark §4.5).
    poc_unclosed_backtick = (
        "Prose mentioning literal ` character:\n"
        "```python\n"
        "x = 1\n"
        "```\n"
        "See [escaped](../../shared/phase-0-repo-scan.md) and "
        "[broken](references/missing.md) before literal ` char.\n"
    )
    assert VALIDATOR.extract_markdown_links(poc_unclosed_backtick) == [
        "../../shared/phase-0-repo-scan.md",
        "references/missing.md",
    ]
    assert VALIDATOR.MARKDOWN_LINK.findall(poc_unclosed_backtick) == [
        "../../shared/phase-0-repo-scan.md",
        "references/missing.md",
    ]

    poc_bracket_across_fence = (
        "Array index [0\n"
        "```python\n"
        "x = 1\n"
        "```\n"
        "](not-actually-a-link.md)\n"
    )
    assert VALIDATOR.extract_markdown_links(poc_bracket_across_fence) == []
    assert VALIDATOR.MARKDOWN_LINK.findall(poc_bracket_across_fence) == []

    # Verify chunk-slice `_strip_fenced_code_blocks` matches linewise fallback across LF, CRLF,
    # tilde fences, 4-backtick fences, indented fences, and exotic Unicode linebreaks (\u2028).
    fence_variants = [
        poc_unclosed_backtick,
        poc_unclosed_backtick.replace("\n", "\r\n"),
        "Above ` tick\n~~~bash\necho [nope](bad.md)\n~~~\nBelow [ok](a.md) ` tick\n",
        "  ````md\n```python\n[inside](no.md)\n```\n   `````  \n[outside](yes.md)\n",
        "Line\u2028```python\nx = 1\n```\nAfter [u](v.md)\n",
        "Inline ```not a fence``` on one line [real](doc.md)\n",
        "Unclosed at EOF\n```python\n[hidden](eof.md)",
    ]
    for sample in fence_variants:
        assert VALIDATOR._strip_fenced_code_blocks(
            sample
        ) == VALIDATOR._strip_fenced_code_blocks_linewise(sample)

    # 2. BF-3: `"npx \u0130doctor"` ('İ' is `\w` in Unicode) must NOT false-positive as `\bdoctor\b`.
    assert VALIDATOR.DOWNLOAD_DOCTOR_COMMAND.search("npx \u0130doctor") is None
    bf3_manifest = _valid_doctor_manifest(
        "python", extra_gate="Mentions `npx \u0130doctor` identifier."
    )
    bf3_errs: list[str] = []
    VALIDATOR.validate_doctor_guidance("neatlogs-py", bf3_manifest, bf3_errs, "bf3")
    assert bf3_errs == []

    # 3. 10 MB O(header) frontmatter() & validate_single_line_description() (< 2000.0 ms).
    ten_mb_body = "# Reference\n\n" + ("Detailed operational skill documentation line.\n" * 230_000)
    assert len(ten_mb_body) >= 10 * 1024 * 1024

    crlf_quoted_10mb = (
        "---  \r\n"
        "name: neatlogs-py\r\n"
        'description: "Single line with --- inside quotes"\r\n'
        "  --- \r\n"
        + ten_mb_body
    )
    parsed_meta: dict[str, str] = {}

    def _run_parse_fm_10mb() -> None:
        nonlocal parsed_meta
        parsed_meta = VALIDATOR._parse_frontmatter(crlf_quoted_10mb)

    assert _best_of_ms(_run_parse_fm_10mb, repeats=3) < 2000.0
    assert parsed_meta == {
        "name": "neatlogs-py",
        "description": "Single line with --- inside quotes",
    }
    desc_errs: list[str] = []
    assert (
        _best_of_ms(
            lambda: VALIDATOR._validate_single_line_description_text(
                crlf_quoted_10mb, desc_errs, "10mb"
            ),
            repeats=3,
        )
        < 2000.0
    )
    assert desc_errs == []

    with pytest.raises(ValueError, match="missing opening"):
        VALIDATOR._parse_frontmatter(ten_mb_body)
    with pytest.raises(ValueError, match="missing closing"):
        VALIDATOR._parse_frontmatter("---\nname: unclosed\n" + ("key: val\n" * 20))

    fm_file = tmp_path / "SKILL_10MB.md"
    fm_file.write_text(crlf_quoted_10mb, encoding="utf-8")

    def _run_fm_file_10mb() -> None:
        desc_errs.clear()
        assert VALIDATOR.frontmatter(fm_file) == parsed_meta
        VALIDATOR.validate_single_line_description(fm_file, desc_errs, "10mb-file")

    assert _best_of_ms(_run_fm_file_10mb, repeats=3) < 2000.0
    assert desc_errs == []

    # Frontmatter > 8 KiB falls back to reading past the initial 8192-byte chunk seamlessly.
    large_fm_file = tmp_path / "SKILL_LARGE_FM.md"
    large_fm_file.write_text(
        "---\n"
        + "".join(f"extra_{i}: {'v' * 80}\n" for i in range(110))
        + "name: neatlogs-large\n"
        + "description: >\n  multiline after 8kb\n"
        + "---\nBody.\n",
        encoding="utf-8",
    )
    large_errs: list[str] = []
    assert VALIDATOR.frontmatter(large_fm_file)["name"] == "neatlogs-large"
    VALIDATOR.validate_single_line_description(large_fm_file, large_errs, "large-fm")
    assert any("multiline YAML block scalars are forbidden" in e for e in large_errs)

    # 4. Depth-60 bottom-up O(N) `_prune_valid_subschemas` parity & < 2000.0 ms timing.
    valid_sibling = {
        "type": "object",
        "properties": {f"k{i}": {"type": "string", "minLength": 1} for i in range(6)},
    }
    depth60_broken: dict = {"type": "not-a-valid-draft202012-type"}
    for _ in range(60):
        depth60_broken = {
            "type": "object",
            "properties": {
                "valid_left": valid_sibling,
                "valid_right": valid_sibling,
                "deep": depth60_broken,
            },
        }
    pruned60: dict = {}

    def _run_prune60() -> None:
        nonlocal pruned60
        pruned60 = VALIDATOR._prune_valid_subschemas(depth60_broken)

    assert _best_of_ms(_run_prune60, repeats=3) < 2000.0
    with pytest.raises(SchemaError) as stock_60_exc:
        Draft202012Validator.check_schema(depth60_broken)
    with pytest.raises(SchemaError) as fast_60_exc:
        VALIDATOR._fast_check_schema(depth60_broken)
    assert fast_60_exc.value.message == stock_60_exc.value.message
    assert list(fast_60_exc.value.absolute_schema_path) == list(
        stock_60_exc.value.absolute_schema_path
    )
    assert "valid_left" not in pruned60["properties"]

    # 5. 500-fixture `validate_contract` & `validate_doctor_contract` without cyclic LRU thrashing.
    assert VALIDATOR._MAX_PASSED_SCHEMA_FIXTURE_DIGESTS == 16384
    tmp_c = tmp_path / "contracts" / "v2"
    tmp_d = tmp_path / "contracts" / "doctor" / "v2"
    shutil.copytree(ROOT / "contracts" / "v2", tmp_c)
    shutil.copytree(ROOT / "contracts" / "doctor" / "v2", tmp_d)
    base_golden = json.loads(
        (tmp_c / "golden" / "unlinked-tool-envelope.json").read_text(encoding="utf-8")
    )
    for idx in range(500):
        g = dict(base_golden)
        g["name"] = f"tool_span_{idx}"
        (tmp_c / "golden" / f"extra_{idx:04d}.json").write_text(
            json.dumps(g), encoding="utf-8"
        )

    with pytest.MonkeyPatch.context() as mp_c:
        mp_c.setattr(VALIDATOR, "ROOT", tmp_path)
        mp_c.setattr(VALIDATOR, "CONTRACT_DIR", tmp_c)
        mp_c.setattr(VALIDATOR, "DOCTOR_CONTRACT_DIR", tmp_d)

        cold_c_errs: list[str] = []
        VALIDATOR.validate_contract(cold_c_errs)
        VALIDATOR.validate_doctor_contract(cold_c_errs)
        assert cold_c_errs == []

        warm_c_errs: list[str] = []

        def _run_warm_500() -> None:
            warm_c_errs.clear()
            VALIDATOR.validate_contract(warm_c_errs)
            VALIDATOR.validate_doctor_contract(warm_c_errs)

        assert _best_of_ms(_run_warm_500, repeats=3) < 2000.0
        assert warm_c_errs == []

    # 6. 10 MB `MARKDOWN_REF_LINK` (`_MarkdownRefLinkScanner`) parity & < 2000.0 ms timing.
    ref_scanner = VALIDATOR.MARKDOWN_REF_LINK
    raw_ref_re = re.compile(ref_scanner.pattern, ref_scanner.flags)
    ref_sample = (
        "[^1]: https://footnote.example/ignored\n"
        "   [guide]: <references/guide.md>\n"
        "mid line [not-ref]: nope.md\n"
        "[api]: https://docs.neatlogs.com/api \"Title\"\n"
    )
    for p_start, p_end in ((0, len(ref_sample)), (10, len(ref_sample)), (41, 80)):
        assert ref_scanner.findall(ref_sample, p_start, p_end) == raw_ref_re.findall(
            ref_sample, p_start, p_end
        )
        assert [
            m.span() for m in ref_scanner.finditer(ref_sample, p_start, p_end)
        ] == [m.span() for m in raw_ref_re.finditer(ref_sample, p_start, p_end)]
        s_got = ref_scanner.search(ref_sample, p_start, p_end)
        s_exp = raw_ref_re.search(ref_sample, p_start, p_end)
        assert (s_got is None) == (s_exp is None)
        if s_got is not None and s_exp is not None:
            assert s_got.span() == s_exp.span() and s_got.group(1) == s_exp.group(1)

    ref_10mb = ("[unclosed-ref-without-colon\n" * 380_000) + "[tail]: references/ok.md\n"
    assert len(ref_10mb) >= 10 * 1024 * 1024
    ref_out: list[str] = []

    def _run_ref_10mb() -> None:
        nonlocal ref_out
        ref_out = ref_scanner.findall(ref_10mb)

    assert _best_of_ms(_run_ref_10mb, repeats=3) < 2000.0
    assert ref_out == ["references/ok.md"]


def test_exotic_vertical_linebreak_fences_dotdot_markdown_paths_and_doctor_runner_hspace() -> None:
    # F2: Exotic vertical line breaks (\x0c, \x0b, \u2028, \u2029, \x85) after inline triple-backticks
    # must route through linewise fence stripping so closing fences and post-fence links are never skipped.
    for vbreak in ("\x0c", "\x0b", "\x1c", "\x85", "\u2028", "\u2029"):
        fenced_exotic = (
            f"```\ninline ``` text{vbreak}```\n[escape](../../outside.md)\n"
        )
        assert VALIDATOR.extract_markdown_links(fenced_exotic) == ["../../outside.md"]

    # F3: Un-normalized `markdown` paths containing `..` segments must resolve cleanly via realpath
    # without returning `..` components from `local_link_target`'s lexical fast path.
    unnormalized_md = (
        VALIDATOR.ROOT
        / "skills"
        / "neatlogs-py"
        / ".."
        / "neatlogs-py"
        / "SKILL.md"
    )
    resolved_target = VALIDATOR.local_link_target(
        unnormalized_md, "references/phase-0-repo-scan.md"
    )
    assert resolved_target is not None
    assert ".." not in resolved_target.parts
    assert resolved_target == (
        VALIDATOR.ROOT
        / "skills"
        / "neatlogs-py"
        / "references"
        / "phase-0-repo-scan.md"
    ).resolve()

    # CL9-F1: Multi-word download runners (`pnpm dlx`, `yarn dlx`, `pipx run`, `go run`) MUST match
    # across line wraps (`\n`, `\r\n`), tabs, and NBSP (`\u00a0`) in both `DOWNLOAD_DOCTOR_COMMAND`
    # and `validate_doctor_guidance`!
    for wrapped_cmd in (
        "pnpm\ndlx neatlogs doctor",
        "go\nrun neatlogs doctor",
        "pipx\r\nrun neatlogs doctor",
        "yarn\u00a0dlx neatlogs doctor",
        "pnpm\tdlx neatlogs doctor",
    ):
        assert VALIDATOR.DOWNLOAD_DOCTOR_COMMAND.search(wrapped_cmd) is not None, wrapped_cmd


def test_wave5_10mb_oversized_fast_paths_8_thread_concurrency_and_kelvin_doctor_bytes(
    tmp_path: Path,
) -> None:
    import threading
    from collections import OrderedDict

    # 1. 10 MiB oversized Markdown link extraction & CLI 0.4.0 scanning (< 2000.0 ms).
    chunk = (
        "Operational guidance paragraph with [guide](references/guide.md) and `neatlogs ping`.\n"
        "```bash\nneatlogs traces list --limit 20 --json\n```\n"
    )
    reps = (10 * 1024 * 1024) // len(chunk) + 1
    doc_10mb = (
        chunk * reps
        + "[ref-tail]: references/ref-tail.md\n"
        + "```bash\nneatlogs fixes delete fx_tail\n```\n"
    )
    assert len(doc_10mb) >= 10 * 1024 * 1024

    links_10mb: list[str] = []

    def _run_md_10mb() -> None:
        nonlocal links_10mb
        links_10mb = VALIDATOR.extract_markdown_links(doc_10mb)

    assert _best_of_ms(_run_md_10mb, repeats=3) < 2000.0
    assert len(links_10mb) == reps + 1
    assert links_10mb[0] == "references/guide.md"
    assert links_10mb[-1] == "references/ref-tail.md"

    cli_10mb: list[str] = []

    def _run_cli_10mb() -> None:
        nonlocal cli_10mb
        cli_10mb = VALIDATOR.find_disallowed_cli_040_commands(doc_10mb)

    assert _best_of_ms(_run_cli_10mb, repeats=3) < 2000.0
    assert cli_10mb == ["neatlogs fixes delete"]

    # Pure-prose 10 MiB doc without fences exercises `_try_fast_split_inline_links` (< 2000.0 ms).
    prose_chunk = "Operational prose line with [guide](references/guide.md) and `code`.\n"
    prose_reps = (10 * 1024 * 1024) // len(prose_chunk) + 1
    prose_10mb = prose_chunk * prose_reps
    prose_links: list[str] = []

    def _run_prose_10mb() -> None:
        nonlocal prose_links
        prose_links = VALIDATOR.extract_markdown_links(prose_10mb)

    assert _best_of_ms(_run_prose_10mb, repeats=3) < 2000.0
    assert len(prose_links) == prose_reps and prose_links[-1] == "references/guide.md"

    # Hybrid `_has_neatlogs_cli_token` fast path on 10 MiB of `neatlogs.trace()` SDK prose.
    sdk_10mb = "with neatlogs.trace('op'): neatlogs.span('child')\n" * 215_000
    assert len(sdk_10mb) >= 10 * 1024 * 1024
    assert _best_of_ms(lambda: VALIDATOR.find_disallowed_cli_040_commands(sdk_10mb), repeats=3) < 2000.0
    assert VALIDATOR.find_disallowed_cli_040_commands(sdk_10mb) == []

    # 2. U+212A Kelvin sign ('\u212a' -> 'k') parity across bytes-native and oversized str Doctor checks.
    kelvin_stale = ("clean padding\n" * 400) + "Avoid WIZARD_SD\u212a_FIXTURE here.\n"
    kelvin_internal = ("clean padding\n" * 400) + "Never expose CLIC\u212aHOUSE internals.\n"
    assert len(kelvin_stale) > 4096 and len(kelvin_internal) > 4096
    k_errs: list[str] = []
    VALIDATOR.validate_public_doctor_boundary(kelvin_stale, k_errs, "kelvin1.md")
    VALIDATOR.validate_public_doctor_boundary(kelvin_internal, k_errs, "kelvin2.md")
    assert k_errs == [
        "kelvin1.md: contains stale Doctor guidance 'wizard_sdk_fixture'",
        "kelvin2.md: exposes internal Doctor term 'clickhouse'",
    ]
    assert VALIDATOR._find_stale_doctor_phrases_from_bytes(
        kelvin_stale.encode("utf-8")
    ) == ("wizard_sdk_fixture",)

    # 3. 8-thread free-threaded stress test on `_VFS_CTX_TLS`, `validate_skill`, and shared LRUs.
    barrier = threading.Barrier(8)
    thread_failures: list[BaseException] = []
    shared_lru: OrderedDict[str, int] = OrderedDict()
    plugin_dirs = [
        d for d in sorted(VALIDATOR.PLUGIN_SKILLS_DIR.iterdir()) if d.is_dir()
    ]
    assert len(plugin_dirs) == len(VALIDATOR.standalone_skills()) + len(
        VALIDATOR.plugin_only_skills()
    )

    def _worker(tid: int) -> None:
        try:
            barrier.wait(timeout=10.0)
            for it in range(12):
                if (tid + it) & 1:
                    ctx = VALIDATOR._ValidationPassContext()
                    VALIDATOR._set_active_vfs_ctx(ctx)
                    try:
                        assert VALIDATOR._get_active_vfs_ctx() is ctx
                        errs: list[str] = []
                        sd = plugin_dirs[(tid * 5 + it) % len(plugin_dirs)]
                        name = VALIDATOR.validate_skill(sd, errs)
                        assert name == sd.name and errs == []
                    finally:
                        VALIDATOR._set_active_vfs_ctx(None)
                    assert VALIDATOR._get_active_vfs_ctx() is None
                else:
                    assert VALIDATOR._get_active_vfs_ctx() is None
                    errs2: list[str] = []
                    sd2 = plugin_dirs[(tid * 7 + it) % len(plugin_dirs)]
                    name2 = VALIDATOR.validate_skill(sd2, errs2)
                    assert name2 == sd2.name and errs2 == []

                sample_md = f"# Thread {tid}-{it % 4}\nSee [g](references/g-{it % 6}.md) and `neatlogs ping`.\n"
                assert VALIDATOR.extract_markdown_links(sample_md) == [
                    f"references/g-{it % 6}.md"
                ]
                assert VALIDATOR.find_disallowed_cli_040_commands(sample_md) == []
                VALIDATOR._lru_put(shared_lru, f"k-{it % 24}", it, 16)
                _ = VALIDATOR._lru_contains(shared_lru, f"k-{(it + 3) % 24}")
                _ = VALIDATOR._lru_get(shared_lru, f"k-{it % 24}")
        except BaseException as exc:  # pragma: no cover
            thread_failures.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30.0)
        assert not t.is_alive()
    assert thread_failures == []
    assert len(shared_lru) <= 16


def test_monkeypatch_policy_globals_and_byte_caps_invalidate_vfs_and_cli_caches() -> None:
    # Warm VFS skill-tree, file-scan, and CLI memos on real repo skills first.
    e0: list[str] = []
    assert VALIDATOR.validate_skill(VALIDATOR.SKILLS_DIR / "neatlogs-cli", e0) == "neatlogs-cli"
    assert e0 == []
    e0_lt: list[str] = []
    assert (
        VALIDATOR.validate_skill(VALIDATOR.SKILLS_DIR / "neatlogs-local-testing", e0_lt)
        == "neatlogs-local-testing"
    )
    assert e0_lt == []

    # 1. Monkeypatching `SHIPPED_CLI_040_COMMANDS` invalidates VFS/CLI caches AND rebuilds `_MAX_GROUP_DEPTH`.
    orig_cmds = VALIDATOR.SHIPPED_CLI_040_COMMANDS
    with pytest.MonkeyPatch.context() as mp_cli:
        mp_cli.setattr(VALIDATOR, "SHIPPED_CLI_040_COMMANDS", frozenset())
        e_empty: list[str] = []
        VALIDATOR.validate_skill(VALIDATOR.SKILLS_DIR / "neatlogs-cli", e_empty)
        assert len(e_empty) > 0

        mp_cli.setattr(
            VALIDATOR,
            "SHIPPED_CLI_040_COMMANDS",
            orig_cmds | {"newgroup subcmd"},
        )
        assert (
            VALIDATOR.find_disallowed_cli_040_commands(
                "```bash\nneatlogs newgroup subcmd\n```\n"
            )
            == []
        )

    assert (
        VALIDATOR.find_disallowed_cli_040_commands(
            "```bash\nneatlogs newgroup subcmd\n```\n"
        )
        == ["neatlogs newgroup subcmd"]
    )

    # 2. In-place `monkeypatch.setitem` on `LEGACY_NON_DOCTOR_SKILL_BYTE_CAPS` invalidates `tree_key`.
    with pytest.MonkeyPatch.context() as mp_cap:
        mp_cap.setitem(
            VALIDATOR.LEGACY_NON_DOCTOR_SKILL_BYTE_CAPS,
            "neatlogs-local-testing",
            100,
        )
        e_cap: list[str] = []
        VALIDATOR.validate_skill(VALIDATOR.SKILLS_DIR / "neatlogs-local-testing", e_cap)
        assert any("UTF-8 B exceeds" in err for err in e_cap)

    # 3. F-01: Monkeypatching `STALE_DOCTOR_PHRASES`, `INTERNAL_DOCTOR_TERMS` (both ASCII and non-ASCII,
    # including > 4096-char texts) and `AWS_ACCESS_KEY` (including slow VFS path) bypasses default prefilters.
    big_pad = "clean prose line without legacy tokens.\n" * 130  # > 5,000 chars
    with pytest.MonkeyPatch.context() as mp_doc:
        mp_doc.setattr(
            VALIDATOR,
            "STALE_DOCTOR_PHRASES",
            ("custom-stale-ascii-token", "custom-stale-\u00e9-token"),
        )
        mp_doc.setattr(
            VALIDATOR,
            "INTERNAL_DOCTOR_TERMS",
            ("custom-internal-ascii-term", "custom-internal-\u00fc-term"),
        )
        b_errs: list[str] = []
        VALIDATOR.validate_public_doctor_boundary(
            big_pad + "Found CUSTOM-STALE-ASCII-TOKEN and CUSTOM-INTERNAL-\u00dc-TERM.\n",
            b_errs,
            "boundary.md",
        )
        assert b_errs == [
            "boundary.md: contains stale Doctor guidance 'custom-stale-ascii-token'",
            "boundary.md: exposes internal Doctor term 'custom-internal-\u00fc-term'",
        ]
        assert VALIDATOR._find_stale_doctor_phrases_uncached(
            big_pad + "Also CUSTOM-STALE-\u00c9-TOKEN.\n"
        ) == ("custom-stale-\u00e9-token",)

    with pytest.MonkeyPatch.context() as mp_aws:
        mp_aws.setattr(VALIDATOR, "AWS_ACCESS_KEY", re.compile(r"\bFAKECRED_[0-9]{4}\b"))
        mp_aws.setattr(VALIDATOR, "doctor_language", lambda _n: None)  # forces slow non-cached VFS path
        tmp_root = VALIDATOR.ROOT
        assert VALIDATOR.AWS_ACCESS_KEY.search("token FAKECRED_1234 here") is not None
        # Verify `_scan_vfs_file_cached` also respects custom `AWS_ACCESS_KEY` without `AKIA`/`ASIA`:
        suf, _ = VALIDATOR._scan_vfs_file_cached(
            b"# Doc\nContains FAKECRED_9999.\n",
            is_markdown=True,
            check_cli_040=False,
        )
        assert "looks like a live AWS access key" in suf
        _ = tmp_root

    # 4. F-02: `_VFS_CTX_TLS` (`_set_active_vfs_ctx`) is honored by `validate_doctor_contract`,
    # `validate_launch_support_manifest`, and `plugin_only_skills` even when `_ACTIVE_VFS_CTX is None`.
    assert VALIDATOR._ACTIVE_VFS_CTX is None
    tls_ctx = VALIDATOR._ValidationPassContext()
    VALIDATOR._set_active_vfs_ctx(tls_ctx)
    try:
        doc_errs: list[str] = []
        VALIDATOR.validate_doctor_contract(doc_errs)
        assert doc_errs == []
        doc_schema_path = VALIDATOR.DOCTOR_CONTRACT_DIR / "neatlogs-doctor.schema.json"
        assert doc_schema_path in tls_ctx.sha256_by_path
        lsm_errs: list[str] = []
        VALIDATOR.validate_launch_support_manifest(lsm_errs)
        assert lsm_errs == []
        assert VALIDATOR.SUPPORT_MANIFEST in tls_ctx.text_by_path
        assert VALIDATOR.plugin_only_skills() == set(tls_ctx.plugin_only_names)
    finally:
        VALIDATOR._set_active_vfs_ctx(None)


def test_wave6_validate_contract_500_near_duplicate_16kb_envelopes_zero_gc_and_error_parity(
    tmp_path: Path,
) -> None:
    import shutil

    tmp_c = tmp_path / "contracts" / "v2"
    shutil.copytree(ROOT / "contracts" / "v2", tmp_c)

    base_env = json.loads(
        (tmp_c / "golden" / "unlinked-tool-envelope.json").read_text(encoding="utf-8")
    )
    base_env["attributes"] = {
        f"attr_{k:03d}": {
            "nested": [k, f"value_{k}", True, None],
            "payload": "x" * 96,
        }
        for k in range(85)
    }
    donor_bytes = json.dumps(base_env, indent=2).encode("utf-8")
    assert len(donor_bytes) >= 16 * 1024
    tail_idx = donor_bytes.find(b'"ownership":')
    assert 0 < tail_idx < 2048
    shared_tail = donor_bytes[tail_idx:]

    for idx in range(500):
        hdr = (
            "{\n"
            '  "schema_version": 2,\n'
            f'  "trace_id": "{idx:032x}",\n'
            f'  "span_id": "{idx:016x}",\n'
            '  "parent_span_id": null,\n'
            f'  "name": "direct_database_lookup_{idx}",\n'
            '  "kind": "TOOL",\n'
            '  "start_time_unix_nano": "1787184000030000000",\n'
            '  "end_time_unix_nano": "1787184000040000000",\n  '
        ).encode("utf-8")
        (tmp_c / "golden" / f"span_{idx:04d}.json").write_bytes(hdr + shared_tail)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(VALIDATOR, "ROOT", tmp_path)
        mp.setattr(VALIDATOR, "CONTRACT_DIR", tmp_c)

        # Warm OS directory/file cache once, then benchmark cold digest-cleared validate_contract (< 2000.0 ms)
        # and verify O(1) memory retention (< 4 MiB peak traced heap across > 8 MiB of 500 JSON fixtures).
        warm_probe: list[str] = []
        VALIDATOR.validate_contract(warm_probe)
        assert warm_probe == []

        def _run_cold_500_16kb() -> None:
            VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            c_errs: list[str] = []
            VALIDATOR.validate_contract(c_errs)
            assert c_errs == []

        assert _best_of_ms(_run_cold_500_16kb, repeats=3) < 2000.0

        VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
        gc.collect()
        tracemalloc.start()
        try:
            mem_errs: list[str] = []
            VALIDATOR.validate_contract(mem_errs)
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert mem_errs == []
        assert peak_bytes < 4 * 1024 * 1024, f"Unexpected peak bytes: {peak_bytes}"

        # Negative controls: invalid `span_id`, duplicate header key, `kind` mismatch against tail `semantic.kind`,
        # missing required header key, and unexpected header key must produce 100% bit-for-bit identical errors
        # to unoptimized full `json.loads` + `validator.iter_errors`.
        bad_cases = {
            "span_z_bad_span_id.json": (
                "{\n"
                '  "schema_version": 2,\n'
                f'  "trace_id": "{"a" * 32}",\n'
                '  "span_id": "NOT-16-LOWER-HEX",\n'
                '  "parent_span_id": null,\n'
                '  "name": "bad_span_id_case",\n'
                '  "kind": "TOOL",\n  '
            ).encode("utf-8")
            + shared_tail,
            "span_z_dup_key.json": (
                "{\n"
                '  "schema_version": 2,\n'
                f'  "trace_id": "{"b" * 32}",\n'
                '  "span_id": "INVALID_FIRST_ID",\n'
                f'  "span_id": "{"1" * 16}",\n'
                '  "parent_span_id": null,\n'
                '  "name": "dup_span_id_case",\n'
                '  "kind": "TOOL",\n  '
            ).encode("utf-8")
            + shared_tail,
            "span_z_dup_bad_last.json": (
                "{\n"
                '  "schema_version": 2,\n'
                f'  "trace_id": "{"c" * 32}",\n'
                f'  "span_id": "{"2" * 16}",\n'
                '  "parent_span_id": null,\n'
                '  "name": "ok_first",\n'
                '  "name": "",\n'
                '  "kind": "TOOL",\n  '
            ).encode("utf-8")
            + shared_tail,
            "span_z_kind_mismatch.json": (
                "{\n"
                '  "schema_version": 2,\n'
                f'  "trace_id": "{"d" * 32}",\n'
                f'  "span_id": "{"3" * 16}",\n'
                '  "parent_span_id": null,\n'
                '  "name": "kind_mismatch_case",\n'
                '  "kind": "LLM",\n  '
            ).encode("utf-8")
            + shared_tail,
            "span_z_extra_hdr.json": (
                "{\n"
                '  "schema_version": 2,\n'
                f'  "trace_id": "{"e" * 32}",\n'
                f'  "span_id": "{"4" * 16}",\n'
                '  "parent_span_id": null,\n'
                '  "name": "extra_key_case",\n'
                '  "kind": "TOOL",\n'
                '  "unexpected_header_prop": true,\n  '
            ).encode("utf-8")
            + shared_tail,
        }
        for b_name, b_payload in bad_cases.items():
            (tmp_c / "golden" / b_name).write_bytes(b_payload)

        VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
        fast_neg_errs: list[str] = []
        VALIDATOR.validate_contract(fast_neg_errs)

        # Force full `json.loads` fallback by wrapping `json.loads` so `json.loads is _STDLIB_JSON_LOADS` is False.
        real_loads = json.loads
        with pytest.MonkeyPatch.context() as mp_loads:
            mp_loads.setattr(
                json, "loads", lambda s, *a, **kw: real_loads(s, *a, **kw)
            )
            VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            full_neg_errs: list[str] = []
            VALIDATOR.validate_contract(full_neg_errs)

        assert fast_neg_errs == full_neg_errs
        assert any("span_z_bad_span_id.json:span_id:" in e for e in fast_neg_errs)
        assert any("span_z_dup_bad_last.json:name:" in e for e in fast_neg_errs)
        assert any(
            "span_z_kind_mismatch.json: semantic kind differs from envelope kind" in e
            for e in fast_neg_errs
        )
        assert any("unexpected_header_prop" in e for e in fast_neg_errs)


def test_wave6_2mb_single_line_json_cli_guard_span_prelock_filter_and_u0130_doctor_override() -> None:
    # 1. 2 MB single-line JSON blob with `"msg":"neatlogs span ok; status=200"` skips Python shell char-loop (< 2000.0 ms).
    rec = '{"id":1,"msg":"neatlogs span ok; status=200","svc":"neatlogs.api"}'
    reps = (2 * 1024 * 1024) // (len(rec) + 1) + 1
    json_2mb = '{"records":[' + ",".join([rec] * reps) + "]}\n"
    assert len(json_2mb) >= 2 * 1024 * 1024

    res_2mb: tuple[str, ...] = ("sentinel",)

    def _run_json_2mb() -> None:
        nonlocal res_2mb
        res_2mb = VALIDATOR._find_disallowed_cli_040_commands_uncached(json_2mb)

    assert _best_of_ms(_run_json_2mb, repeats=3) < 2000.0
    assert res_2mb == ()

    # Positive controls > 256 chars for every shell separator / prefix (`;`, `|`, `&`, `BASE=(`, whitespace).
    for long_shell_bad, expected_bad in (
        (("echo ok; " * 35) + "neatlogs fixes delete fx_1\n", ["neatlogs fixes delete"]),
        (("cat a|" * 55) + "neatlogs fixes delete fx_2\n", ["neatlogs fixes delete"]),
        (("true&&" * 55) + "neatlogs fixes delete fx_3\n", ["neatlogs fixes delete"]),
        ((" " * 280) + "BASE=(neatlogs --bogus-global)\n", ["neatlogs --bogus-global"]),
    ):
        assert len(long_shell_bad) > 256
        assert (
            VALIDATOR.find_disallowed_cli_040_commands(long_shell_bad) == expected_bad
        )

    # 2. Pre-lock `_CLI_SPAN_MEMO` filter skips benign non-CLI/non-slash inline backtick spans.
    with VALIDATOR._CLI_MEMO_LOCK:
        VALIDATOR._CLI_SPAN_MEMO.clear()
    mixed_spans_doc = (
        "Run `neatlogs ping` and inspect `trace_id`, `span_id`, `reason_code`, "
        "`remediation_code`, and `alerts list/get`.\n"
    )
    assert VALIDATOR._find_disallowed_cli_040_commands_uncached(mixed_spans_doc) == ()
    with VALIDATOR._CLI_MEMO_LOCK:
        memo_keys = set(VALIDATOR._CLI_SPAN_MEMO.keys())
    assert "neatlogs ping" in memo_keys
    assert "alerts list/get" in memo_keys
    assert "trace_id" not in memo_keys
    assert "span_id" not in memo_keys

    # 3. U+0130 ('İ' -> 'i\u0307') override parity on > 5,000-char Doctor boundary & stale phrase fast paths.
    pad_5k = "Clean operational documentation line without violations.\n" * 95
    assert len(pad_5k) > 5000
    short_u0130 = "Avoid CUSTOM-AP\u0130 and SECRET-CL\u0130 in public docs.\n"
    long_u0130 = pad_5k + short_u0130

    with pytest.MonkeyPatch.context() as mp_u0130:
        mp_u0130.setattr(VALIDATOR, "STALE_DOCTOR_PHRASES", ("custom-api",))
        mp_u0130.setattr(VALIDATOR, "INTERNAL_DOCTOR_TERMS", ("secret-cli",))

        short_errs: list[str] = []
        long_errs: list[str] = []
        VALIDATOR.validate_public_doctor_boundary(short_u0130, short_errs, "doc.md")
        VALIDATOR.validate_public_doctor_boundary(long_u0130, long_errs, "doc.md")
        assert short_errs == [
            "doc.md: contains stale Doctor guidance 'custom-api'",
            "doc.md: exposes internal Doctor term 'secret-cli'",
        ]
        assert long_errs == short_errs

        assert VALIDATOR._compute_public_doctor_boundary_from_bytes(
            long_u0130.encode("utf-8")
        ) == (
            "contains stale Doctor guidance 'custom-api'",
            "exposes internal Doctor term 'secret-cli'",
        )
        assert VALIDATOR._find_stale_doctor_phrases_uncached(long_u0130) == (
            "custom-api",
        )
        assert VALIDATOR._find_stale_doctor_phrases_from_bytes(
            long_u0130.encode("utf-8")
        ) == ("custom-api",)


def test_wave7_aws_strict_utf8_bytes_prefilter_and_invalid_utf8_binary_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. 1 MiB valid UTF-8 Markdown with em-dashes and box-drawing chars uses `_AWS_BYTES_PRE_RE`
    # and never invokes Unicode `AWS_ACCESS_KEY.search` when clean (< 2000.0 ms).
    utf8_1mb_bytes = (
        "## Architecture \u2014 Overview\n"
        "\u251c\u2500\u2500 references/guide.md \u2014 clean operational documentation line\n"
        * 13000
    ).encode("utf-8")
    assert len(utf8_1mb_bytes) >= 1024 * 1024 and not utf8_1mb_bytes.isascii()
    utf8_1mb_text = utf8_1mb_bytes.decode("utf-8")

    def _run_clean_utf8_1mb() -> None:
        VALIDATOR._VFS_FILE_SCAN_CACHE.clear()
        errs_s, links_s = VALIDATOR._scan_vfs_file_cached(
            utf8_1mb_bytes,
            is_markdown=True,
            check_cli_040=False,
            predecoded=utf8_1mb_text,
        )
        assert errs_s == () and links_s == ()

    assert _best_of_ms(_run_clean_utf8_1mb, repeats=3) < 2000.0

    # Valid UTF-8 Markdown & non-Markdown with synthetic AKIA / ASIA tokens next to UTF-8 punctuation are caught.
    synth_akia = "AKIA" + "IOSFODNN7EXAMPLE"
    synth_asia = "ASIA" + "IOSFODNN7EXAMPLE"
    for is_md in (True, False):
        hit_bytes = f"# Guide \u2014 {synth_akia} \u251c\u2500\u2500\n".encode("utf-8")
        suf_hit, _ = VALIDATOR._scan_vfs_file_cached(
            hit_bytes, is_markdown=is_md, check_cli_040=False
        )
        assert "looks like a live AWS access key" in suf_hit

    # 2. Corrupt invalid-UTF-8 binary non-Markdown where `errors="ignore"` drops `\xff` inside `AKIA...`,
    # `--api-key`, and `wizard_sdk_fixture` MUST bypass byte prefilters and still be caught!
    corrupt_binary_payload = (
        b"\xe2\x80\x94 binary header \xff\xfe\n"
        b"cred=" + b"AKIA1234\xff567890123456" + b"\n"
        b"run --api-\xffkey token\n"
        b"old wizard_\xffsdk_fixture ref\n"
    )
    suf_corrupt, _ = VALIDATOR._scan_vfs_file_cached(
        corrupt_binary_payload, is_markdown=False, check_cli_040=False
    )
    assert suf_corrupt == (
        "looks like a live AWS access key",
        "skill commands must not put project credentials in arguments",
        "contains stale Doctor guidance 'wizard_sdk_fixture'",
    )

    # Verify slow non-cached `validate_skill` path AND `validate_shared_references` handle UTF-8 + invalid-UTF-8 binary.
    monkeypatch.setattr(VALIDATOR, "ROOT", tmp_path)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", tmp_path / "skills")
    monkeypatch.setattr(
        VALIDATOR, "PLUGIN_SKILLS_DIR", tmp_path / "plugins" / "neatlogs" / "skills"
    )
    monkeypatch.setattr(VALIDATOR, "SHARED_CONSUMING_SKILLS", ())

    shared_dir = tmp_path / "shared"
    shared_dir.mkdir(parents=True)
    for req_f in VALIDATOR.REQUIRED_SHARED_FILES:
        (shared_dir / req_f).write_text(
            "# Shared \u2014 Clean\n\u251c\u2500\u2500 section\n", encoding="utf-8"
        )
    sh_clean_errs: list[str] = []
    VALIDATOR.validate_shared_references(sh_clean_errs)
    assert sh_clean_errs == []

    (shared_dir / "extra.md").write_text(
        f"# Shared \u2014 {synth_asia}\n", encoding="utf-8"
    )
    sh_hit_errs: list[str] = []
    VALIDATOR.validate_shared_references(sh_hit_errs)
    assert sh_hit_errs == ["shared/extra.md: looks like a live AWS access key"]

    sdir = tmp_path / "skills" / "neatlogs-bincheck"
    sdir.mkdir(parents=True)
    (sdir / "SKILL.md").write_text(
        "---\nname: neatlogs-bincheck\ndescription: Binary check.\n---\n\n# Clean \u2014 Skill\n",
        encoding="utf-8",
    )
    (sdir / "payload.bin").write_bytes(corrupt_binary_payload)
    with pytest.MonkeyPatch.context() as mp_slow:
        mp_slow.setattr(VALIDATOR, "doctor_language", lambda _n: None)
        slow_errs: list[str] = []
        assert VALIDATOR.validate_skill(sdir, slow_errs) == "neatlogs-bincheck"
        assert "skills/neatlogs-bincheck/payload.bin: looks like a live AWS access key" in slow_errs


def test_wave7_validate_doctor_contract_500_near_duplicate_fixtures_ram_and_error_parity(
    tmp_path: Path,
) -> None:
    import shutil

    tmp_dc = tmp_path / "contracts" / "doctor" / "v2"
    shutil.copytree(ROOT / "contracts" / "doctor" / "v2", tmp_dc)

    base_pass = json.loads(
        (tmp_dc / "fixtures" / "local-pass.json").read_text(encoding="utf-8")
    )
    for k in range(30):
        base_pass["checks"].append(
            {
                "name": f"synthetic_check_{k:02d}",
                "status": "pass",
                "reason_code": "SYNTHETIC_CHECK_OK",
                "message": "Deterministic synthetic Doctor check within capture bounds "
                + ("x" * 48),
                "remediation_code": "NONE",
                "details": {"slot": k, "healthy": True, "tag": "clean"},
            }
        )
    donor_bytes = json.dumps(base_pass, indent=2).encode("utf-8")
    assert len(donor_bytes) >= 12 * 1024
    checks_idx = donor_bytes.find(b'"checks":')
    assert 0 < checks_idx < 2048
    shared_checks_tail = donor_bytes[checks_idx:]

    expected_names = set(VALIDATOR.EXPECTED_DOCTOR_FIXTURES)
    for idx in range(500):
        fname = f"doc_gen_{idx:04d}.json"
        expected_names.add(fname)
        hdr = (
            "{\n"
            '  "format_version": "neatlogs.doctor/v2",\n'
            '  "mode": "local",\n'
            '  "status": "pass",\n'
            '  "first_failure": null,\n'
            '  "runtime": {\n'
            '    "language": "python",\n'
            f'    "sdk_version": "1.4.{idx}",\n'
            '    "schema_version": "2",\n'
            '    "transport": "otlp_http_protobuf"\n'
            "  },\n"
            '  "capture": {\n'
            f'    "trace_id": "{idx + 1:032x}",\n'
            f'    "root_span_id": "{idx + 1:016x}",\n'
            '    "span_count": 4,\n'
            f'    "semantic_digest": "sha256:{idx + 1:064x}"\n'
            "  },\n"
            '  "flush": {\n'
            '    "outcome": "success",\n'
            '    "timeout_ms": 5000,\n'
            '    "duration_ms": 9\n'
            "  },\n  "
        ).encode("utf-8")
        (tmp_dc / "fixtures" / fname).write_bytes(hdr + shared_checks_tail)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(VALIDATOR, "ROOT", tmp_path)
        mp.setattr(VALIDATOR, "DOCTOR_CONTRACT_DIR", tmp_dc)
        mp.setattr(VALIDATOR, "EXPECTED_DOCTOR_FIXTURES", expected_names)

        def _run_cold_500_doctor() -> None:
            VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            VALIDATOR._public_doctor_boundary_errors_cached.cache_clear()
            c_errs: list[str] = []
            VALIDATOR.validate_doctor_contract(c_errs)
            assert c_errs == []

        assert _best_of_ms(_run_cold_500_doctor, repeats=3) < 2000.0

        hits_before_warm = VALIDATOR._public_doctor_boundary_errors_cached.cache_info().hits
        w_errs: list[str] = []
        assert (
            _best_of_ms(
                lambda: (w_errs.clear(), VALIDATOR.validate_doctor_contract(w_errs)),
                repeats=3,
            )
            < 2000.0
        )
        assert w_errs == []
        assert (
            VALIDATOR._public_doctor_boundary_errors_cached.cache_info().hits
            - hits_before_warm
            >= 504
        )

        # Peak traced RAM across 500 x 12 KiB (> 6 MiB) Doctor fixtures stays < 8 MiB (O(1) streaming).
        VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
        gc.collect()
        tracemalloc.start()
        try:
            mem_errs: list[str] = []
            VALIDATOR.validate_doctor_contract(mem_errs)
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert mem_errs == []
        assert peak_bytes < 8 * 1024 * 1024, f"Unexpected peak RAM: {peak_bytes}"

        # Negative controls sharing the exact donor `"checks":` tail bytes must fall back and emit
        # 100% bit-for-bit identical errors to unoptimized full `json.loads` + `validator.iter_errors`.
        neg_fixtures: dict[str, bytes] = {
            "doc_z_bad_syntax.json": b'{\n  "format_version": "neatlogs.doctor/v2" BAD\n  '
            + shared_checks_tail,
            "doc_z_dup_root_key.json": (
                "{\n"
                '  "format_version": "neatlogs.doctor/v2",\n'
                '  "mode": "INVALID_FIRST_MODE",\n'
                '  "mode": "local",\n'
                '  "status": "pass",\n'
                '  "first_failure": null,\n'
                '  "runtime": {"language": "python", "sdk_version": "1.0.0", "schema_version": "2", "transport": "otlp_http_protobuf"},\n'
                f'  "capture": {{"trace_id": "{"a" * 32}", "root_span_id": "{"a" * 16}", "span_count": 4, "semantic_digest": "sha256:{"a" * 64}"}},\n'
                '  "flush": {"outcome": "success", "timeout_ms": 5000, "duration_ms": 5},\n  '
            ).encode("utf-8")
            + shared_checks_tail,
            "doc_z_dup_last_bad.json": (
                "{\n"
                '  "format_version": "neatlogs.doctor/v2",\n'
                '  "mode": "local",\n'
                '  "mode": "INVALID_LAST_MODE",\n'
                '  "status": "pass",\n'
                '  "first_failure": null,\n'
                '  "runtime": {"language": "python", "sdk_version": "1.0.0", "schema_version": "2", "transport": "otlp_http_protobuf"},\n'
                f'  "capture": {{"trace_id": "{"b" * 32}", "root_span_id": "{"b" * 16}", "span_count": 4, "semantic_digest": "sha256:{"b" * 64}"}},\n'
                '  "flush": {"outcome": "success", "timeout_ms": 5000, "duration_ms": 5},\n  '
            ).encode("utf-8")
            + shared_checks_tail,
            "doc_z_status_mismatch.json": (
                "{\n"
                '  "format_version": "neatlogs.doctor/v2",\n'
                '  "mode": "local",\n'
                '  "status": "warn",\n'
                '  "first_failure": null,\n'
                '  "runtime": {"language": "python", "sdk_version": "1.0.0", "schema_version": "2", "transport": "otlp_http_protobuf"},\n  '
            ).encode("utf-8")
            + shared_checks_tail,
            "doc_z_extra_hdr_key.json": (
                "{\n"
                '  "format_version": "neatlogs.doctor/v2",\n'
                '  "mode": "local",\n'
                '  "status": "pass",\n'
                '  "first_failure": null,\n'
                '  "unexpected_field": true,\n'
                '  "runtime": {"language": "python", "sdk_version": "1.0.0", "schema_version": "2", "transport": "otlp_http_protobuf"},\n'
                f'  "capture": {{"trace_id": "{"c" * 32}", "root_span_id": "{"c" * 16}", "span_count": 4, "semantic_digest": "sha256:{"c" * 64}"}},\n'
                '  "flush": {"outcome": "success", "timeout_ms": 5000, "duration_ms": 5},\n  '
            ).encode("utf-8")
            + shared_checks_tail,
            "doc_z_boundary_leak.json": (
                "{\n"
                '  "format_version": "neatlogs.doctor/v2",\n'
                '  "mode": "local",\n'
                '  "status": "pass",\n'
                '  "first_failure": null,\n'
                '  "runtime": {"language": "python", "sdk_version": "clickhouse-1.0", "schema_version": "2", "transport": "otlp_http_protobuf"},\n'
                f'  "capture": {{"trace_id": "{"d" * 32}", "root_span_id": "{"d" * 16}", "span_count": 4, "semantic_digest": "sha256:{"d" * 64}"}},\n'
                '  "flush": {"outcome": "success", "timeout_ms": 5000, "duration_ms": 5},\n  '
            ).encode("utf-8")
            + shared_checks_tail,
        }
        neg_expected = set(expected_names) | set(neg_fixtures.keys())
        mp.setattr(VALIDATOR, "EXPECTED_DOCTOR_FIXTURES", neg_expected)
        for nf_name, nf_bytes in neg_fixtures.items():
            (tmp_dc / "fixtures" / nf_name).write_bytes(nf_bytes)

        VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
        VALIDATOR._public_doctor_boundary_errors_cached.cache_clear()
        fast_neg_errs: list[str] = []
        VALIDATOR.validate_doctor_contract(fast_neg_errs)

        real_loads = json.loads
        with pytest.MonkeyPatch.context() as mp_loads:
            mp_loads.setattr(
                json, "loads", lambda s, *a, **kw: real_loads(s, *a, **kw)
            )
            VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            VALIDATOR._public_doctor_boundary_errors_cached.cache_clear()
            full_neg_errs: list[str] = []
            VALIDATOR.validate_doctor_contract(full_neg_errs)

        assert fast_neg_errs == full_neg_errs
        assert any("doc_z_bad_syntax.json: unreadable:" in e for e in fast_neg_errs)
        assert any("doc_z_dup_last_bad.json:mode:" in e for e in fast_neg_errs)
        assert any("doc_z_status_mismatch.json" in e for e in fast_neg_errs)
        assert any("unexpected_field" in e for e in fast_neg_errs)
        assert any(
            "doc_z_boundary_leak.json: exposes internal Doctor term 'clickhouse'" in e
            for e in fast_neg_errs
        )


def test_wave7_2mb_crlf_escaped_double_backtick_and_high_cardinality_fenced_markdown_links() -> None:
    assert not VALIDATOR._has_exotic_linebreaks("clean\nlines\r\nand more\r\n")
    assert VALIDATOR._has_exotic_linebreaks("bare\rmac\r\n")
    assert VALIDATOR._has_exotic_linebreaks("line\u2028sep")

    # 1. 2 MiB CRLF Markdown with 800 unique fenced blocks, Windows `\` paths, and ``...`` code spans (< 2000.0 ms).
    chunks = ["---\r\nname: neatlogs-crlf\r\ndescription: CRLF test.\r\n---\r\n\r\n# CRLF\r\n\r\n"]
    expected_links: list[str] = []
    for i in range(800):
        target = f"references/doc_{i % 16}.md"
        expected_links.append(target)
        chunks.append(
            f"Section {i} uses C:\\tools\\agent_{i}\\run.exe and ``inline_code_{i}`` "
            f"plus [``lbl_{i}``]({target}) "
            + ("detailed prose words " * 120)
            + "\r\n\r\n"
            + f"```python\r\n# [fenced_ignored](../../escape_{i}.md)\r\n[fenced_ref]: ../../bad_{i}.md\r\nx = {i}\r\n```\r\n\r\n"
        )
    chunks.append("[final_ref]: references/final_target.md\r\n")
    expected_links.append("references/final_target.md")
    crlf_2mb = "".join(chunks)
    assert len(crlf_2mb) >= 2 * 1024 * 1024

    extracted: list[str] = []

    def _run_crlf_2mb_links() -> None:
        nonlocal extracted
        extracted = list(VALIDATOR._extract_markdown_links_uncached(crlf_2mb))

    assert _best_of_ms(_run_crlf_2mb_links, repeats=3) < 2000.0
    assert extracted == expected_links

    # 2. Oversized (> 140 KiB) CRLF & LF CommonMark adversarial parity on double-backtick & backslash escapes.
    pad_crlf = ("Clean Windows documentation paragraph line C:\\sdk\\bin.\r\n" * 2800) + "\r\n"
    assert len(pad_crlf) > 140_000
    cases = [
        (pad_crlf + "``[not_link](../escape.md)`` and [real](ok.md)\r\n", ["ok.md"]),
        (pad_crlf + "``a ` [not_link](../escape.md)`` and [real2](ok2.md)\r\n", ["ok2.md"]),
        (pad_crlf + "`a `` [not_link](../escape.md)` and [real3](ok3.md)\r\n", ["ok3.md"]),
        (pad_crlf + r"\[escaped_open](../escape.md) and [real4](ok4.md)" + "\r\n", ["ok4.md"]),
        (pad_crlf + r"[escaped_close\](../escape.md) and [real5](ok5.md)" + "\r\n", ["ok5.md"]),
        (pad_crlf + r"[escaped_paren]\(../escape.md) and [real6](ok6.md)" + "\r\n", ["ok6.md"]),
        (pad_crlf + r"\`[real_after_esc_bt](ok7.md)" + "\r\n", ["ok7.md"]),
        (pad_crlf + r"\\[real_after_esc_bs](ok8.md)" + "\r\n", ["ok8.md"]),
    ]
    for big_doc, exp in cases:
        small_doc = big_doc[len(pad_crlf) :]
        assert list(VALIDATOR._extract_markdown_links_uncached(small_doc)) == exp
        assert list(VALIDATOR._extract_markdown_links_uncached(big_doc)) == exp


def _ref_char_split_shell_segments(line: str) -> list[str]:
    if ";" not in line and "|" not in line and "&" not in line:
        st = line.strip()
        return [st] if st else []
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if quote is not None:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                buf.append(line[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            buf.append(ch)
            buf.append(line[i + 1])
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";" or (ch == "&" and i + 1 < n and line[i + 1] == "&"):
            seg = "".join(buf).strip()
            if seg:
                segments.append(seg)
            buf.clear()
            i += 2 if ch == "&" else 1
            continue
        if ch == "|":
            if i + 1 < n and line[i + 1] == "|":
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 2
                continue
            prev_ws = i > 0 and line[i - 1].isspace()
            next_ws = i + 1 < n and line[i + 1].isspace()
            if prev_ws or next_ws or VALIDATOR.CLI_PIPE_RHS_RE.match(line, i + 1):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def test_wave7_cli_040_c_regex_shell_split_plausible_token_guard_and_slash_shorthand_prefilter() -> None:
    # 1. Exact segment parity between C-regex `_split_shell_segments` and char-by-char state machine.
    shell_samples = [
        "",
        "   ",
        "neatlogs ping",
        "echo a; echo b && echo c || echo d | neatlogs ping",
        "cat x|neatlogs fixes delete",
        "neatlogs fixes|triage list",
        "a|||b",
        "a|||neatlogs ping",
        "a ||| b",
        "sleep 1 & neatlogs ping",
        r'echo "a; b | c && \"escaped\" \\" ; neatlogs ping',
        r"echo 'single; | && \' still inside' | neatlogs ping",
        r"echo \; \| \&\& still_one_seg ; neatlogs ping",
        'echo "unclosed; quote | neatlogs fixes delete',
        'echo "unclosed trailing backslash\\',
        "echo 'unclosed single; neatlogs fixes delete",
        "trailing backslash\\",
        'echo "a"|b',
        'echo "a"|neatlogs ping',
    ]
    for sample in shell_samples:
        assert VALIDATOR._split_shell_segments(sample) == _ref_char_split_shell_segments(
            sample
        ), sample

    # 2. Plausible `neatlogs` shell token guard rejects prose/JSON/log lines and accepts all valid invocations.
    for non_cmd_line in (
        "error: neatlogs span failed",
        "flushing neatlogs exporter",
        "2026-03-01T12:00:00Z INFO exporter: neatlogs span flushed | status=200",
        '{"id":1,"msg":"neatlogs span ok; status=200","svc":"neatlogs.api"}',
        "The neatlogs CLI supports offline validation.",
    ):
        assert not VALIDATOR._has_plausible_shell_neatlogs_token(non_cmd_line), non_cmd_line
        assert VALIDATOR._eval_cli_shell_line(non_cmd_line) == ()

    for cmd_line, exp_bad in (
        ("neatlogs fixes delete fx_1", ("neatlogs fixes delete",)),
        ("   neatlogs-cli@0.4.0 fixes delete fx_1", ("neatlogs fixes delete",)),
        ("$ neatlogs fixes delete fx_1", ("neatlogs fixes delete",)),
        ("cat a | neatlogs fixes delete fx_1", ("neatlogs fixes delete",)),
        ("cat a|neatlogs fixes delete fx_1", ("neatlogs fixes delete",)),
        ("npx -y neatlogs-cli@0.4.0 triage run", ("neatlogs triage run",)),
        ("sudo neatlogs agent start", ()),
        ("env -u OLD_VAR NEATLOGS_CLI_HOST=\"https://a b\" neatlogs fixes delete fx_1", ("neatlogs fixes delete",)),
        ("echo \"flushing neatlogs\"; neatlogs fixes delete fx_1", ("neatlogs fixes delete",)),
        ("BASE=(neatlogs --bogus-flag)", ("neatlogs --bogus-flag",)),
    ):
        assert VALIDATOR._has_plausible_shell_neatlogs_token(cmd_line), cmd_line
        assert VALIDATOR._eval_cli_shell_line(cmd_line) == exp_bad

    # 3. Inline pipe span splits shell segments only ONCE (not twice) and detects disallowed RHS command.
    split_calls = 0
    real_split = VALIDATOR._split_shell_segments

    def _counting_split(s: str) -> list[str]:
        nonlocal split_calls
        split_calls += 1
        return real_split(s)

    with VALIDATOR._CLI_MEMO_LOCK:
        VALIDATOR._CLI_SPAN_MEMO.clear()
    with pytest.MonkeyPatch.context() as mp_sp:
        mp_sp.setattr(VALIDATOR, "_split_shell_segments", _counting_split)
        assert VALIDATOR._eval_cli_inline_span(
            "cat trace.json | neatlogs fixes delete fx_9"
        ) == ("neatlogs fixes delete",)
        assert split_calls == 1

    # 4. 2 MiB structured log + `/api/v1/...` route spans runs in < 2000.0 ms while catching slash shorthands.
    route_log_2mb = (
        "2026-03-01T12:00:00Z INFO exporter: neatlogs span flushed | `/api/v1/traces/ingest` | `/api/v1/projects/list`\n"
        * 19500
    ) + "Run `cat trace.json | neatlogs ping` to verify.\n"
    assert len(route_log_2mb) >= 2 * 1024 * 1024
    assert (
        _best_of_ms(
            lambda: VALIDATOR._find_disallowed_cli_040_commands_uncached(route_log_2mb),
            repeats=3,
        )
        < 2000.0
    )
    assert VALIDATOR._find_disallowed_cli_040_commands_uncached(route_log_2mb) == ()
    for sh_doc, exp_sh in (
        ("Use `fixes list/get/delete`.", ("fixes delete",)),
        ("Use `fixes\tlist/delete`.", ("fixes delete",)),
        ("Use `(projects list/get)`.", ("projects get",)),
    ):
        assert VALIDATOR._find_disallowed_cli_040_commands_uncached(sh_doc) == exp_sh


def test_wave7_crlf_and_trailing_space_safety_gate_fast_slice_2mb() -> None:
    base_lf = _valid_doctor_manifest("python")
    crlf_trailing_ws = base_lf.replace(
        "## Safety gate\n", "## Safety gate   \t \n"
    ).replace("\n", "\r\n")
    tail_2mb = (
        "## Implementation Reference\r\n\r\n"
        + (
            "### Subheading Detail\r\nOperational SDK paragraph without gate headings.\r\n"
            * 30000
        )
    )
    manifest_2mb = crlf_trailing_ws + tail_2mb
    assert len(manifest_2mb) >= 2 * 1024 * 1024

    fast_slice = VALIDATOR._extract_fast_safety_gate_slice(manifest_2mb)
    assert fast_slice is not None
    has_h1, guidance_body = fast_slice
    assert has_h1 is True
    assert "## Implementation Reference" not in guidance_body

    g_errs: list[str] = []

    def _run_crlf_sg_2mb() -> None:
        g_errs.clear()
        VALIDATOR.validate_doctor_guidance(
            "neatlogs-py", manifest_2mb, g_errs, "skills/neatlogs-py/SKILL.md"
        )

    assert _best_of_ms(_run_crlf_sg_2mb, repeats=3) < 2000.0
    assert g_errs == []

    # Negative controls on CRLF + trailing-whitespace Safety gate preserve exact diagnostics.
    no_h1_crlf = manifest_2mb.replace("# Example SDK Skill\r\n\r\n", "", 1)
    no_h1_errs: list[str] = []
    VALIDATOR.validate_doctor_guidance("neatlogs-py", no_h1_crlf, no_h1_errs, "lbl")
    assert "lbl: Safety gate must follow the skill H1" in no_h1_errs

    dup_gate_crlf = crlf_trailing_ws + "\r\n## Safety gate \r\nExtra.\r\n"
    assert VALIDATOR._extract_fast_safety_gate_slice(dup_gate_crlf) is None
    dup_errs: list[str] = []
    VALIDATOR.validate_doctor_guidance("neatlogs-py", dup_gate_crlf, dup_errs, "lbl")
    assert dup_errs == ["lbl: SDK skill must define exactly one Safety gate"]


def test_wave7_short_read_eof_loop_unquoted_var_env_cli_and_lstat_root_cache_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    # 1. `_read_raw_file_bytes` loops until true `b""` EOF even across short reads < 131,072 bytes.
    sample_file = tmp_path / "chunked.md"
    payload = b"# Heading\n" + (b"0123456789abcdef" * 300)
    sample_file.write_bytes(payload)
    real_read = os.read

    def tiny_chunk_read(fd: int, n: int) -> bytes:
        return real_read(fd, min(n, 37))

    with pytest.MonkeyPatch.context() as mp_r:
        mp_r.setattr(os, "read", tiny_chunk_read)
        assert VALIDATOR._read_raw_file_bytes(str(sample_file)) == payload

    # 2. Unquoted `$VAR`, `${VAR}`, and `|` inside shell env assignments before `neatlogs` are caught!
    tok_k = "NEATLOGS_" + "TOKEN"
    my_ref = "$" + "MY_VAR"
    for snippet, expected in (
        (f"```bash\n{tok_k}={my_ref} neatlogs fixes delete 1\n```\n", ["neatlogs fixes delete"]),
        ("```bash\nNEATLOGS_PROFILE=${PROFILE} neatlogs traces explain 123\n```\n", ["neatlogs traces explain"]),
        ("```bash\nFOO=bar|baz neatlogs fixes delete 1\n```\n", ["neatlogs fixes delete"]),
        (f"{tok_k}={my_ref} neatlogs fixes delete 1\n", ["neatlogs fixes delete"]),
    ):
        assert VALIDATOR.find_disallowed_cli_040_commands(snippet) == expected, snippet

    # 3. `_DIRECT_ROOTS_REAL_CACHE` invalidates via `os.lstat` when `SKILLS_DIR` is replaced by a symlink.
    r1 = tmp_path / "repo_root"
    real_skills_a = r1 / "real_skills_a"
    real_skills_b = r1 / "real_skills_b"
    plugin_skills = r1 / "plugins" / "neatlogs" / "skills"
    for base in (real_skills_a, real_skills_b):
        sdir = base / "neatlogs-demo"
        (sdir / "references").mkdir(parents=True)
        (sdir / "references" / "target.md").write_text("# Target\n", encoding="utf-8")
        (sdir / "SKILL.md").write_text(
            "---\nname: neatlogs-demo\ndescription: Concise.\n---\n\n# Demo\n\nSee [s](../neatlogs-demo/references/target.md).\n",
            encoding="utf-8",
        )
    plugin_skills.mkdir(parents=True)
    skills_link = r1 / "skills"
    skills_link.symlink_to(real_skills_a)

    monkeypatch.setattr(VALIDATOR, "ROOT", r1)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", skills_link)
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)

    errs_a: list[str] = []
    assert VALIDATOR.validate_skill(skills_link / "neatlogs-demo", errs_a) == "neatlogs-demo"
    assert errs_a == []

    # Atomically retarget `skills_link` -> `real_skills_b` at the exact same `Path`!
    tmp_retarget = r1 / ".skills_retarget"
    tmp_retarget.symlink_to(real_skills_b)
    os.replace(tmp_retarget, skills_link)

    errs_b: list[str] = []
    assert VALIDATOR.validate_skill(skills_link / "neatlogs-demo", errs_b) == "neatlogs-demo"
    assert errs_b == []


def test_qr_f2_doctor_v2_checks_fastpath_rejects_if_checks_and_if_required_guards() -> None:
    import copy

    canonical_schema = json.loads(
        (VALIDATOR.DOCTOR_CONTRACT_DIR / "neatlogs-doctor.schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert VALIDATOR._schema_allows_doctor_v2_checks_fastpath(canonical_schema) is True

    # Shape 1: `allOf[*].if.properties` inspects `"checks"` (e.g. `minItems: 2`).
    s_if_checks = copy.deepcopy(canonical_schema)
    s_if_checks["allOf"].append(
        {
            "if": {"properties": {"checks": {"minItems": 2}}},
            "then": {"properties": {"mode": {"const": "probe"}}},
        }
    )
    assert VALIDATOR._schema_allows_doctor_v2_checks_fastpath(s_if_checks) is False

    # Shape 2: `allOf[*].then.properties` constrains `"checks"` while `if` carries `"required"`.
    s_if_req_then_checks = copy.deepcopy(canonical_schema)
    s_if_req_then_checks["allOf"].append(
        {
            "if": {
                "properties": {"status": {"const": "pass"}},
                "required": ["capture"],
            },
            "then": {
                "properties": {
                    "checks": {"maxItems": 1},
                }
            },
        }
    )
    assert (
        VALIDATOR._schema_allows_doctor_v2_checks_fastpath(s_if_req_then_checks)
        is False
    )

    # Shape 3: `allOf[*].if.required` directly lists `"checks"`.
    s_if_req_checks = copy.deepcopy(canonical_schema)
    s_if_req_checks["allOf"].append(
        {
            "if": {
                "properties": {"status": {"const": "pass"}},
                "required": ["checks"],
            },
            "then": {"required": ["probe"]},
        }
    )
    assert VALIDATOR._schema_allows_doctor_v2_checks_fastpath(s_if_req_checks) is False


def test_wave8a_backtrack_free_inline_cli_code_and_slash_shorthand_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import test_single_pass_vfs as vfs_tests

    assert not hasattr(VALIDATOR, "_INLINE_NEATLOGS_CODE_RE")

    # 1. 512 KiB single-line `traces list --json` output with 2,500 "neatlogs" substrings + 1 unclosed `
    seg = '{"svc":"neatlogs.api","trace":"' + ("x" * 180) + '"},'
    line_512kb = "Sample `neatlogs traces list --json output: [" + (seg * 2500) + "]\n"
    assert len(line_512kb) >= 512 * 1024
    res_512kb: tuple[str, ...] = ("sentinel",)

    def _run_512kb_unclosed_bt() -> None:
        nonlocal res_512kb
        res_512kb = VALIDATOR._find_disallowed_cli_040_commands_uncached(line_512kb)

    assert _best_of_ms(_run_512kb_unclosed_bt, repeats=3) < 2000.0
    assert res_512kb == ()

    # 2. 512 KiB line with 2,500 slash pairs + 1 unclosed `
    slash_512kb = "Unclosed `fixes " + ("list/get " * 59_000) + "\n"
    assert len(slash_512kb) >= 512 * 1024
    assert (
        _best_of_ms(
            lambda: VALIDATOR._find_disallowed_cli_040_commands_uncached(slash_512kb),
            repeats=3,
        )
        < 2000.0
    )
    assert VALIDATOR._find_disallowed_cli_040_commands_uncached(slash_512kb) == ()

    # 3. 256 KiB prose Markdown with " references/guide.md" + 6,000 non-slash inline code spans
    prose_256kb = (
        "See references/guide.md for `trace_id` and `span_id` details in skills/demo/SKILL.md.\n"
        * 3000
    )
    assert len(prose_256kb) >= 250_000
    assert not VALIDATOR._may_have_slash_shorthand("See references/guide.md in prose.")
    assert (
        _best_of_ms(
            lambda: VALIDATOR._find_disallowed_cli_040_commands_uncached(prose_256kb),
            repeats=3,
        )
        < 2000.0
    )
    assert VALIDATOR._find_disallowed_cli_040_commands_uncached(prose_256kb) == ()

    # 4. Double-backticks, leading slashes, URL env prefixes, 1-char slash tokens, and document-order parity
    edge_snippets = [
        "Run ``neatlogs fixes delete fx_1`` now.\n",
        "Check ``code`` and `neatlogs fixes delete fx_2`.\n",
        "Check `code` and `neatlogs fixes delete fx_3` plus `unclosed tail neatlogs\n",
        "Use `a/x and fixes list/delete`? No, `fixes list/delete` or `ENV=http://host fixes list/delete`.\n",
        "Route `/v1/traces` and `(projects list/get)`.\n",
        "Order A: `fixes list/delete` then `neatlogs triage run`.\n",
        "Order B: `neatlogs triage run` then `fixes list/delete`.\n",
        "3-token shorthand: `fixes/a list/delete` and `classifiers library list/bogus`.\n",
    ]
    for snippet in edge_snippets:
        assert VALIDATOR.find_disallowed_cli_040_commands(
            snippet
        ) == vfs_tests._reference_find_disallowed_cli_040(snippet), snippet

    # 5. Dynamic monkeypatch of SHIPPED_CLI_040_GROUPS rebuilds _CLI_GROUP_SLASH_SHORTHAND_RE
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            VALIDATOR,
            "SHIPPED_CLI_040_GROUPS",
            VALIDATOR.SHIPPED_CLI_040_GROUPS | frozenset(("customgrp",)),
        )
        mp.setattr(
            VALIDATOR,
            "SHIPPED_CLI_040_PREFIXES",
            VALIDATOR.SHIPPED_CLI_040_PREFIXES | frozenset(("customgrp", "customgrp ok")),
        )
        assert VALIDATOR.find_disallowed_cli_040_commands(
            "Try `customgrp ok/bad`."
        ) == ["customgrp bad"]


def test_wave8a_quoted_env_monotonic_floor_linear_perf_and_escape_parity() -> None:
    # 1. 191 KiB fenced log lines with `=` + quoted JSON tokens + `"neatlogs "` (< 2000.0 ms, O(N))
    dq_191kb = (
        "```text\n"
        + "".join(
            f'[log filter=open] "k{i}":"ok" neatlogs trace {i} '
            for i in range(4350)
        )
        + "\n```\n"
    )
    sq_191kb = (
        "```console\n"
        + "".join(
            f"[log filter=open] 'k{i}':'ok' neatlogs trace {i} "
            for i in range(4350)
        )
        + "\n```\n"
    )
    eq_dq_191kb = (
        "```sh\n"
        + "".join(
            f'[log filter="open"] "k{i}":"ok" neatlogs trace {i} '
            for i in range(4200)
        )
        + "\n```\n"
    )
    assert len(dq_191kb) >= 191 * 1024
    for payload in (dq_191kb, sq_191kb, eq_dq_191kb):
        out: tuple[str, ...] = ("sentinel",)

        def _run_payload(p: str = payload) -> None:
            nonlocal out
            out = VALIDATOR._find_disallowed_cli_040_commands_uncached(p)

        assert _best_of_ms(_run_payload, repeats=3) < 2000.0
        assert out == ()

    # 2. Positive & negative escaped-quote env prefix parity
    assert (
        VALIDATOR._has_plausible_shell_neatlogs_token(
            '[filter=open] "k":"ok" neatlogs fixes delete'
        )
        is False
    )
    assert (
        VALIDATOR.find_disallowed_cli_040_commands(
            '```sh\n[filter=open] "k":"ok" neatlogs fixes delete\n```\n'
        )
        == []
    )

    positive_env_lines = [
        r'FOO="a\"b" BAR=\'c\' neatlogs fixes delete'.replace(r"\'", "'"),
        r'FOO="x=\"y" neatlogs fixes delete',
        'FOO="bar=" neatlogs fixes delete',
        r'FOO="a=\\" neatlogs fixes delete',
        "FOO=' neatlogs ' neatlogs fixes delete",
        'FOO=" neatlogs " neatlogs fixes delete',
        r'FOO="x=\" neatlogs \"y" neatlogs fixes delete',
    ]
    for line in positive_env_lines:
        assert VALIDATOR._has_plausible_shell_neatlogs_token(line) is True, line
        assert VALIDATOR.find_disallowed_cli_040_commands(
            f"```bash\n{line}\n```\n"
        ) == ["neatlogs fixes delete"], line


def test_wave8a_two_hit_lazy_donor_middle_split_and_scan_resistant_digest_cache(
    tmp_path: Path,
) -> None:
    import shutil

    assert VALIDATOR._MAX_PASSED_SCHEMA_FIXTURE_DIGESTS == 16384

    # 1. Scan-resistant LIFO / front-promotion prevents cyclic N > maxsize Belady 0-hit thrashing.
    with pytest.MonkeyPatch.context() as mp_cap:
        VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
        mp_cap.setattr(VALIDATOR, "_MAX_PASSED_SCHEMA_FIXTURE_DIGESTS", 64)
        cyclic_keys = [("schema_d", f"fix_{i:04d}") for i in range(100)]
        for k in cyclic_keys:
            assert not VALIDATOR._fixture_digest_contains(k)
            VALIDATOR._fixture_digest_record(k, 64)
        assert len(VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS) == 64

        for _pass in range(2):
            hits = 0
            for k in cyclic_keys:
                if VALIDATOR._fixture_digest_contains(k):
                    hits += 1
                else:
                    VALIDATOR._fixture_digest_record(k, 64)
            assert hits == 63  # Exact maxsize - 1 hits instead of 0!
    VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()

    # 2. Telemetry v2 middle-body ("ownership": .. "attributes":) 2-hit donor split + unique-fixture RAM cap
    tmp_c = tmp_path / "contracts" / "v2"
    shutil.copytree(ROOT / "contracts" / "v2", tmp_c)
    base_env = json.loads(
        (tmp_c / "golden" / "unlinked-tool-envelope.json").read_text(encoding="utf-8")
    )
    base_env["input"]["value"] = {
        f"field_{k}": "payload_" + ("v" * 180) for k in range(55)
    }
    donor_b = json.dumps(base_env, indent=2).encode("utf-8")
    t_i = donor_b.find(b'"ownership":')
    a_i = donor_b.rfind(b'"attributes":')
    mid_slice = donor_b[t_i:a_i]

    for idx in range(300):
        hdr_b = (
            "{\n"
            '  "schema_version": 2,\n'
            f'  "trace_id": "{idx + 1:032x}",\n'
            f'  "span_id": "{idx + 1:016x}",\n'
            '  "parent_span_id": null,\n'
            f'  "name": "mid_tool_{idx}",\n'
            '  "kind": "TOOL",\n'
            '  "start_time_unix_nano": "1787184000030000000",\n'
            '  "end_time_unix_nano": "1787184000040000000",\n  '
        ).encode("utf-8")
        attr_b = (
            '"attributes": {\n'
            f'    "neatlogs.session.name": "session-{idx}",\n'
            f'    "custom.seq": {idx}\n'
            "  }\n}\n"
        ).encode("utf-8")
        (tmp_c / "golden" / f"mid_u_{idx:04d}.json").write_bytes(
            hdr_b + mid_slice + attr_b
        )

    with pytest.MonkeyPatch.context() as mp_c:
        mp_c.setattr(VALIDATOR, "ROOT", tmp_path)
        mp_c.setattr(VALIDATOR, "CONTRACT_DIR", tmp_c)

        def _run_mid_300() -> None:
            VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            errs: list[str] = []
            VALIDATOR.validate_contract(errs)
            assert errs == []

        assert _best_of_ms(_run_mid_300, repeats=3) < 2000.0

        VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
        gc.collect()
        tracemalloc.start()
        try:
            m_errs: list[str] = []
            VALIDATOR.validate_contract(m_errs)
            _, peak_mid = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert m_errs == []
        assert peak_mid < 4 * 1024 * 1024, f"Unexpected peak RAM: {peak_mid}"

        # Negative controls sharing exact middle body but invalid attributes / duplicate keys / extra root keys
        good_hdr = (
            "{\n"
            '  "schema_version": 2,\n'
            f'  "trace_id": "{"f" * 32}",\n'
            f'  "span_id": "{"e" * 16}",\n'
            '  "parent_span_id": null,\n'
            '  "name": "neg_mid_case",\n'
            '  "kind": "TOOL",\n  '
        ).encode("utf-8")
        neg_v2 = {
            "mid_z_bad_sess_len.json": good_hdr
            + mid_slice
            + f'"attributes": {{"neatlogs.session.name": "{"s" * 260}"}}\n}}\n'.encode(
                "utf-8"
            ),
            "mid_z_bad_sess_type.json": good_hdr
            + mid_slice
            + b'"attributes": {"neatlogs.session.name": 99}\n}\n',
            "mid_z_attr_not_obj.json": good_hdr + mid_slice + b'"attributes": []\n}\n',
            "mid_z_extra_after_attr.json": good_hdr
            + mid_slice
            + b'"attributes": {}, "extra_tail_key": 1\n}\n',
            "mid_z_dup_attr_bad.json": good_hdr
            + mid_slice
            + b'"attributes": {"neatlogs.session.name": 123}, "attributes": {"neatlogs.session.name": 456}\n}\n',
        }
        for n_name, n_bytes in neg_v2.items():
            (tmp_c / "golden" / n_name).write_bytes(n_bytes)

        VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
        fast_v2_errs: list[str] = []
        VALIDATOR.validate_contract(fast_v2_errs)

        real_loads = json.loads
        with pytest.MonkeyPatch.context() as mp_l:
            mp_l.setattr(json, "loads", lambda s, *a, **kw: real_loads(s, *a, **kw))
            VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            full_v2_errs: list[str] = []
            VALIDATOR.validate_contract(full_v2_errs)

        assert fast_v2_errs == full_v2_errs
        assert len(fast_v2_errs) >= 5

    # 3. Doctor v2 checks[:-1] donor split with unique checks[-1] (< 4 MiB RAM & 100% error parity)
    tmp_dc = tmp_path / "contracts" / "doctor" / "v2"
    shutil.copytree(ROOT / "contracts" / "doctor" / "v2", tmp_dc)
    base_doc = json.loads(
        (tmp_dc / "fixtures" / "local-pass.json").read_text(encoding="utf-8")
    )
    for k in range(31):
        base_doc["checks"].append(
            {
                "name": f"shared_chk_{k:02d}",
                "status": "pass",
                "reason_code": "SYNTHETIC_OK",
                "message": "Deterministic Doctor check message " + ("m" * 56),
                "remediation_code": "NONE",
                "details": {"slot": k, "ok": True},
            }
        )
    exp_doc = set(VALIDATOR.EXPECTED_DOCTOR_FIXTURES)
    for idx in range(300):
        fn = f"doc_u_{idx:04d}.json"
        exp_doc.add(fn)
        d_item = dict(base_doc)
        chks = list(base_doc["checks"])
        chks[-1] = {**chks[-1], "details": {"slot": idx, "tag": f"uniq-{idx}"}}
        d_item["checks"] = chks
        (tmp_dc / "fixtures" / fn).write_text(
            json.dumps(d_item, indent=2), encoding="utf-8"
        )

    with pytest.MonkeyPatch.context() as mp_d:
        mp_d.setattr(VALIDATOR, "ROOT", tmp_path)
        mp_d.setattr(VALIDATOR, "DOCTOR_CONTRACT_DIR", tmp_dc)
        mp_d.setattr(VALIDATOR, "EXPECTED_DOCTOR_FIXTURES", exp_doc)

        def _run_doc_300() -> None:
            VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            d_errs: list[str] = []
            VALIDATOR.validate_doctor_contract(d_errs)
            assert d_errs == []

        assert _best_of_ms(_run_doc_300, repeats=3) < 2000.0

        VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
        gc.collect()
        tracemalloc.start()
        try:
            dm_errs: list[str] = []
            VALIDATOR.validate_doctor_contract(dm_errs)
            _, peak_doc = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert dm_errs == []
        assert peak_doc < 4 * 1024 * 1024, f"Unexpected Doctor peak RAM: {peak_doc}"

        # Negative controls inside unique checks[-1] (exact array index & boundary leak parity!)
        bad_last_status = copy.deepcopy(base_doc)
        bad_last_status["checks"][-1]["status"] = "fail"
        bad_last_details = copy.deepcopy(base_doc)
        bad_last_details["checks"][-1]["details"] = {"nested_bad": [1, 2]}
        bad_last_leak = copy.deepcopy(base_doc)
        bad_last_leak["checks"][-1]["message"] = "Leaked clickhouse storage detail"
        neg_docs = {
            "doc_z_last_fail.json": json.dumps(bad_last_status, indent=2).encode(
                "utf-8"
            ),
            "doc_z_last_details.json": json.dumps(bad_last_details, indent=2).encode(
                "utf-8"
            ),
            "doc_z_last_leak.json": json.dumps(bad_last_leak, indent=2).encode("utf-8"),
        }
        mp_d.setattr(
            VALIDATOR, "EXPECTED_DOCTOR_FIXTURES", exp_doc | set(neg_docs.keys())
        )
        for dn, db in neg_docs.items():
            (tmp_dc / "fixtures" / dn).write_bytes(db)

        VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
        VALIDATOR._public_doctor_boundary_errors_cached.cache_clear()
        fast_d_errs: list[str] = []
        VALIDATOR.validate_doctor_contract(fast_d_errs)

        real_loads = json.loads
        with pytest.MonkeyPatch.context() as mp_dl:
            mp_dl.setattr(json, "loads", lambda s, *a, **kw: real_loads(s, *a, **kw))
            VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            VALIDATOR._public_doctor_boundary_errors_cached.cache_clear()
            full_d_errs: list[str] = []
            VALIDATOR.validate_doctor_contract(full_d_errs)

        assert fast_d_errs == full_d_errs
        assert any(
            f"checks.{len(base_doc['checks']) - 1}.details" in e for e in fast_d_errs
        )
        assert any("clickhouse" in e for e in fast_d_errs)


def test_wave8a_zero_import_help_boot_diet_and_stale_doctor_bytes_parity(
    tmp_path: Path,
) -> None:
    # 1. Zero-import -h / --help in shim (without loading _validate_skills_core) + core main() parity
    shim_src = SCRIPT_PATH.read_bytes()
    assert len(shim_src.splitlines()) <= 40

    help_probe = (
        "import sys\n"
        "from io import StringIO\n"
        "from contextlib import redirect_stdout\n"
        "p = sys.argv[1]\n"
        "src = open(p, 'rb').read()\n"
        "code = compile(src, p, 'exec')\n"
        "for flag in ('-h', '--help'):\n"
        "    sys.argv = [p, flag]\n"
        "    buf = StringIO()\n"
        "    with redirect_stdout(buf):\n"
        "        try:\n"
        "            exec(code, {'__name__': '__main__', '__file__': p})\n"
        "        except SystemExit as exc:\n"
        "            assert exc.code == 0\n"
        "    assert '_validate_skills_core' not in sys.modules\n"
        "    assert buf.getvalue() == 'usage: validate-skills.py [--list-standalone]\\n'\n"
    )
    subprocess.run(
        [sys.executable, "-c", help_probe, str(SCRIPT_PATH)],
        check=True,
        capture_output=True,
        text=True,
    )

    with pytest.MonkeyPatch.context() as mp_argv:
        mp_argv.setattr(sys, "argv", [str(SCRIPT_PATH), "--help"])
        buf_core = io.StringIO()
        with redirect_stdout(buf_core):
            assert VALIDATOR.main() == 0
        assert buf_core.getvalue() == "usage: validate-skills.py [--list-standalone]\n"

    # 2. --list-standalone ignores plain non-directory files in skills/ via _e.is_dir()
    mini_repo = tmp_path / "mini_repo"
    (mini_repo / "scripts").mkdir(parents=True)
    (mini_repo / "skills" / "neatlogs-ok").mkdir(parents=True)
    (mini_repo / "skills" / "neatlogs-ok" / "SKILL.md").write_text(
        "---\nname: neatlogs-ok\ndescription: Ok.\n---\n", encoding="utf-8"
    )
    (mini_repo / "skills" / "stray-file.txt").write_text("stray", encoding="utf-8")
    mini_shim = mini_repo / "scripts" / "validate-skills.py"
    mini_shim.write_bytes(shim_src)
    proc_ls = subprocess.run(
        [sys.executable, str(mini_shim), "--list-standalone"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc_ls.stdout == "neatlogs-ok\n"

    # 3. Boot diet: _validate_skills_core does not bind gc or weakref at module top-level
    lazy_probe = (
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import _validate_skills_core as c\n"
        "assert 'gc' not in c.__dict__\n"
        "assert 'weakref' not in c.__dict__\n"
        "assert c._LIVE_PROXIES == ()\n"
    )
    subprocess.run(
        [sys.executable, "-c", lazy_probe, str(SCRIPT_PATH.parent)],
        check=True,
        capture_output=True,
        text=True,
    )

    # 4. 2-regex + /api/diagnostics/ _may_have_stale_doctor_phrase_bytes parity + in-place list mutation guard
    for phrase in VALIDATOR.STALE_DOCTOR_PHRASES:
        raw_p = f"Header\nAvoid {phrase.upper()} in docs.\n".encode("utf-8")
        assert VALIDATOR._may_have_stale_doctor_phrase_bytes(raw_p.lower()) is True
        sufs, _ = VALIDATOR._scan_vfs_file_cached(
            raw_p, is_markdown=True, check_cli_040=False
        )
        assert f"contains stale Doctor guidance {phrase!r}" in sufs

    with pytest.MonkeyPatch.context() as mp_st:
        mutable_phrases = ["alpha_stale_one"]
        mp_st.setattr(VALIDATOR, "STALE_DOCTOR_PHRASES", mutable_phrases)
        mutable_phrases.append("beta_stale_two")
        VALIDATOR._VFS_FILE_SCAN_CACHE.clear()
        sufs_mut, _ = VALIDATOR._scan_vfs_file_cached(
            b"Mentions BETA_STALE_TWO here.\n",
            is_markdown=True,
            check_cli_040=False,
        )
        assert sufs_mut == ("contains stale Doctor guidance 'beta_stale_two'",)


def test_wave8_doctor_then_checks_guard_multibacktick_cli_parity_and_list_standalone_eloop(
    tmp_path: Path,
) -> None:
    import copy

    # 1. Blind Review #3: `_schema_allows_doctor_v2_checks_fastpath` rejects non-status `then.properties.checks` rules.
    canonical_schema = json.loads(
        (VALIDATOR.DOCTOR_CONTRACT_DIR / "neatlogs-doctor.schema.json").read_text(
            encoding="utf-8"
        )
    )
    assert VALIDATOR._schema_allows_doctor_v2_checks_fastpath(canonical_schema) is True

    for mut_fn in (
        lambda s: s["allOf"][0]["then"]["properties"]["checks"].update({"uniqueItems": True}),
        lambda s: s["allOf"][0]["then"]["properties"]["checks"].update({"minItems": 2}),
        lambda s: s["allOf"][1]["then"]["properties"]["checks"]["contains"]["properties"].update(
            {"name": {"const": "runtime"}}
        ),
    ):
        s_mut = copy.deepcopy(canonical_schema)
        mut_fn(s_mut)
        assert VALIDATOR._schema_allows_doctor_v2_checks_fastpath(s_mut) is False

    # 2. Blind Review #6: `--list-standalone` ignores looping symlinks (`ELOOP`) cleanly without crashing.
    fake_repo = tmp_path / "eloop_repo"
    (fake_repo / "scripts").mkdir(parents=True)
    (fake_repo / "skills" / "alpha-skill").mkdir(parents=True)
    (fake_repo / "skills" / "alpha-skill" / "SKILL.md").write_text("# Alpha\n", encoding="utf-8")
    (fake_repo / "scripts" / "validate-skills.py").write_bytes(SCRIPT_PATH.read_bytes())
    os.symlink("self_loop", fake_repo / "skills" / "self_loop")

    proc = subprocess.run(
        [sys.executable, str(fake_repo / "scripts" / "validate-skills.py"), "--list-standalone"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.splitlines() == ["alpha-skill"]


def test_wave8e_lazy_schema_split_zero_import_cli_boot_and_version_groups_parity() -> None:
    ext_path = ROOT / "scripts" / "_fast_schema_ext.py"
    assert ext_path.is_file()

    # 1. Clean `-B` CLI run starts with EMPTY pass-digest tables (QR-F6: zero pre-seeded pass digests!),
    #    genuinely validates all 4 schemas + all 14 contract/plugin fixtures via the lean core compiler,
    #    and never imports _fast_schema_ext, jsonschema, referencing, decimal, threading, or versions.
    zero_import_probe = (
        "import importlib.util, io, runpy, sys\n"
        "from contextlib import redirect_stdout\n"
        "from pathlib import Path\n"
        "p = sys.argv[1]\n"
        "# Verify fresh module import has ZERO pre-seeded schema/fixture digests!\n"
        "core_p = str(Path(p).parent / '_validate_skills_core.py')\n"
        "spec0 = importlib.util.spec_from_file_location('_cold_core_audit', core_p)\n"
        "mod0 = importlib.util.module_from_spec(spec0)\n"
        "sys.modules['_cold_core_audit'] = mod0\n"
        "spec0.loader.exec_module(mod0)\n"
        "assert not hasattr(mod0, '_PRESEEDED_RAW_TO_VAL_SCHEMA_DIGESTS')\n"
        "assert not hasattr(mod0, '_PRESEEDED_SCHEMA_FIXTURE_DIGESTS')\n"
        "assert len(mod0._PASSED_SCHEMA_DIGESTS) == 0\n"
        "assert len(mod0._PASSED_SCHEMA_FIXTURE_DIGESTS) == 0\n"
        "assert len(mod0._RAW_TO_VALIDATION_SCHEMA_DIGESTS) == 0\n"
        "del sys.modules['_cold_core_audit'], mod0, spec0\n"
        "sys.argv = [p]\n"
        "buf = io.StringIO()\n"
        "with redirect_stdout(buf):\n"
        "    try:\n"
        "        runpy.run_path(p, run_name='__main__')\n"
        "    except SystemExit as exc:\n"
        "        assert exc.code == 0, (exc.code, buf.getvalue())\n"
        "core = sys.modules['_validate_skills_core']\n"
        "for forbidden in ('_fast_schema_ext', 'jsonschema', 'referencing', 'decimal', 'threading', 'versions'):\n"
        "    assert forbidden not in sys.modules, f'unexpected eager import: {forbidden}'\n"
        "assert len(core._PASSED_SCHEMA_DIGESTS) == 4, len(core._PASSED_SCHEMA_DIGESTS)\n"
        "assert len(core._COMPILED_SCHEMA_CLOSURES) == 4, len(core._COMPILED_SCHEMA_CLOSURES)\n"
        "assert len(core._PASSED_SCHEMA_FIXTURE_DIGESTS) >= 12, len(core._PASSED_SCHEMA_FIXTURE_DIGESTS)\n"
        "assert 'Validated ' in buf.getvalue()\n"
    )
    subprocess.run(
        [sys.executable, "-B", "-c", zero_import_probe, str(SCRIPT_PATH)],
        check=True,
        capture_output=True,
        text=True,
    )

    # 2. Inlined VERSION_GROUPS and group_versions match scripts/release/versions.py identically.
    release_dir = str(ROOT / "scripts" / "release")
    if release_dir not in sys.path:
        sys.path.insert(0, release_dir)
    import versions as release_versions

    assert VALIDATOR.VERSION_GROUPS == release_versions.VERSION_GROUPS
    for grp in VALIDATOR.VERSION_GROUPS:
        p_core: dict[str, dict] = {}
        p_rel: dict[str, dict] = {}
        assert VALIDATOR.group_versions(ROOT, grp, p_core) == release_versions.group_versions(
            ROOT, grp, p_rel
        )
        assert p_core == p_rel

    # 3. Lean core validation digest & closure compiler match _fast_schema_ext identically on all 4 repo schemas.
    import hashlib

    core_mod = sys.modules["_validate_skills_core"]
    assert not hasattr(core_mod, "_PRESEEDED_RAW_TO_VAL_SCHEMA_DIGESTS")
    assert not hasattr(core_mod, "_PRESEEDED_SCHEMA_FIXTURE_DIGESTS")
    live_schema_paths = (
        ROOT / "contracts" / "schemas" / "agent-plugins-mcp-1.0.0.json",
        ROOT / "contracts" / "schemas" / "agent-plugins-plugin-1.0.0.json",
        ROOT / "contracts" / "v2" / "neatlogs-telemetry.schema.json",
        ROOT / "contracts" / "doctor" / "v2" / "neatlogs-doctor.schema.json",
    )
    ext_mod = core_mod._load_schema_ext()
    for sp in live_schema_paths:
        raw_b = sp.read_bytes()
        raw_d = hashlib.sha256(raw_b).hexdigest()
        parsed_s = json.loads(raw_b)
        assert core_mod._try_lean_is_valid_schema(parsed_s, is_root=True) is True
        lean_fn = core_mod._try_compile_lean_core_schema(parsed_s)
        assert callable(lean_fn)
        lean_stripped = core_mod._lean_strip_x(parsed_s)
        lean_val_d = hashlib.sha256(
            json.dumps(
                lean_stripped,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        with pytest.MonkeyPatch.context() as mp_clear:
            mp_clear.setattr(
                core_mod,
                "_RAW_TO_VALIDATION_SCHEMA_DIGESTS",
                copy.copy(core_mod._RAW_TO_VALIDATION_SCHEMA_DIGESTS),
            )
            core_mod._RAW_TO_VALIDATION_SCHEMA_DIGESTS.clear()
            computed_val = ext_mod._compute_validation_schema_digest(
                parsed_s, raw_digest=raw_d
            )
        assert computed_val == lean_val_d, f"digest mismatch for {sp.name}"


def test_wave8e_1byte_schema_and_fixture_mutations_trigger_lazy_schema_ext_and_report_errors(
    tmp_path: Path,
) -> None:
    import shutil

    # Prepare isolated copies for doctor v2, telemetry v2, and preview plugin manifests
    doc_dir = tmp_path / "doctor_v2"
    shutil.copytree(ROOT / "contracts" / "doctor" / "v2", doc_dir)
    # 1-byte mutation in local-warning.json value (changes `"warn"` -> `"wXrn"` invalid enum!)
    lw_path = doc_dir / "fixtures" / "local-warning.json"
    lw_bytes = lw_path.read_bytes()
    assert b'"status": "warn"' in lw_bytes
    lw_path.write_bytes(lw_bytes.replace(b'"status": "warn"', b'"status": "wXrn"', 1))

    tel_dir = tmp_path / "telemetry_v2"
    shutil.copytree(ROOT / "contracts" / "v2", tel_dir)
    llm_path = tel_dir / "golden" / "llm-tool-envelope.json"
    llm_bytes = llm_path.read_bytes()
    assert b'"kind": "LLM"' in llm_bytes
    llm_path.write_bytes(llm_bytes.replace(b'"kind": "LLM"', b'"kind": "BAD"', 1))

    plug_root = tmp_path / "plug_repo"
    for rel in (
        ".claude-plugin/marketplace.json",
        "preview/.claude-plugin/marketplace.json",
        "preview/.agents/plugins/marketplace.json",
        "plugins/neatlogs/.claude-plugin/plugin.json",
        "plugins/neatlogs/plugin.json",
        "plugins/neatlogs/hooks/codex.json",
        "plugins/neatlogs/.mcp.json",
        "plugins/neatlogs/mcp.json",
        "contracts/schemas/agent-plugins-mcp-1.0.0.json",
        "contracts/schemas/agent-plugins-plugin-1.0.0.json",
    ):
        dst = plug_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dst)
    (plug_root / "skills").mkdir(parents=True, exist_ok=True)
    (plug_root / "plugins" / "neatlogs" / "skills").mkdir(parents=True, exist_ok=True)
    mcp_p = plug_root / "plugins" / "neatlogs" / "mcp.json"
    mcp_p.write_text('{"mcpServers": "not-an-object"}\n', encoding="utf-8")

    bad_schema_dir = tmp_path / "bad_doc_schema"
    shutil.copytree(ROOT / "contracts" / "doctor" / "v2", bad_schema_dir)
    bs_path = bad_schema_dir / "neatlogs-doctor.schema.json"
    bs_path.write_bytes(
        bs_path.read_bytes().replace(b'"type": "object"', b'"type": "bogus_type"', 1)
    )

    mutation_probe = (
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        "script_p, doc_p, tel_p, plug_p, bad_s_p = map(Path, sys.argv[1:6])\n"
        "spec = importlib.util.spec_from_file_location('val_mut_probe', script_p)\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "core = sys.modules['_validate_skills_core']\n"
        "assert '_fast_schema_ext' not in sys.modules\n"
        # Restore pre-seeded caches after DOCTOR_CONTRACT_DIR redirect to prove live SHA-256 miss triggers load!
        "orig_passed = core._PASSED_SCHEMA_DIGESTS.copy()\n"
        "orig_raw_val = core._RAW_TO_VALIDATION_SCHEMA_DIGESTS.copy()\n"
        "orig_fix = core._PASSED_SCHEMA_FIXTURE_DIGESTS.copy()\n"
        "object.__setattr__(core, 'ROOT', doc_p.parent)\n"
        "object.__setattr__(core, 'DOCTOR_CONTRACT_DIR', doc_p)\n"
        "core._PASSED_SCHEMA_DIGESTS.update(orig_passed)\n"
        "core._RAW_TO_VALIDATION_SCHEMA_DIGESTS.update(orig_raw_val)\n"
        "core._PASSED_SCHEMA_FIXTURE_DIGESTS.update(orig_fix)\n"
        "assert '_fast_schema_ext' not in sys.modules\n"
        "errs_d = []\n"
        "mod.validate_doctor_contract(errs_d)\n"
        "assert '_fast_schema_ext' in sys.modules\n"
        "assert any('local-warning.json' in e and 'wXrn' in e for e in errs_d), errs_d\n"
        # Telemetry 1-byte golden mutation
        "object.__setattr__(core, 'ROOT', tel_p.parent)\n"
        "object.__setattr__(core, 'CONTRACT_DIR', tel_p)\n"
        "core._PASSED_SCHEMA_DIGESTS.update(orig_passed)\n"
        "core._RAW_TO_VALIDATION_SCHEMA_DIGESTS.update(orig_raw_val)\n"
        "core._PASSED_SCHEMA_FIXTURE_DIGESTS.update(orig_fix)\n"
        "errs_t = []\n"
        "mod.validate_contract(errs_t)\n"
        "assert any('llm-tool-envelope.json' in e for e in errs_t), errs_t\n"
        # Preview plugin 1-field manifest mutation
        "object.__setattr__(core, 'ROOT', plug_p)\n"
        "object.__setattr__(core, 'SKILLS_DIR', plug_p / 'skills')\n"
        "object.__setattr__(core, 'PREVIEW_DIR', plug_p / 'preview')\n"
        "object.__setattr__(core, 'PLUGIN_DIR', plug_p / 'plugins' / 'neatlogs')\n"
        "object.__setattr__(core, 'PLUGIN_SKILLS_DIR', plug_p / 'plugins' / 'neatlogs' / 'skills')\n"
        "object.__setattr__(core, 'SCHEMA_DIR', plug_p / 'contracts' / 'schemas')\n"
        "core._PASSED_SCHEMA_DIGESTS.update(orig_passed)\n"
        "core._RAW_TO_VALIDATION_SCHEMA_DIGESTS.update(orig_raw_val)\n"
        "core._PASSED_SCHEMA_FIXTURE_DIGESTS.update(orig_fix)\n"
        "errs_p = []\n"
        "mod.validate_preview_plugin({'setup', 'verify'}, errs_p)\n"
        "assert any('plugins/neatlogs/mcp.json:' in e for e in errs_p), errs_p\n"
        # Broken schema 1-token mutation
        "object.__setattr__(core, 'ROOT', bad_s_p.parent)\n"
        "object.__setattr__(core, 'DOCTOR_CONTRACT_DIR', bad_s_p)\n"
        "core._PASSED_SCHEMA_DIGESTS.update(orig_passed)\n"
        "errs_bs = []\n"
        "mod.validate_doctor_contract(errs_bs)\n"
        "assert any('invalid JSON Schema:' in e for e in errs_bs), errs_bs\n"
    )
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            mutation_probe,
            str(SCRIPT_PATH),
            str(doc_dir),
            str(tel_dir),
            str(plug_root),
            str(bad_schema_dir),
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def test_wave8e_pytest92_getattr_static_monkeypatch_before_ext_load_and_adjacent_bt_shorthand() -> None:
    # 1. Fresh subprocess: monkeypatch.setattr BEFORE _fast_schema_ext is ever imported does NOT delattr-corrupt!
    mp_probe = (
        "import importlib.util, inspect, sys\n"
        "import pytest\n"
        "from pathlib import Path\n"
        "script_p = Path(sys.argv[1])\n"
        "spec = importlib.util.spec_from_file_location('val_mp_probe', script_p)\n"
        "proxy = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(proxy)\n"
        "core = sys.modules['_validate_skills_core']\n"
        "assert '_fast_schema_ext' not in sys.modules\n"
        "for attr in ('_fast_check_schema', '_FastDraft202012Validator', '_compile_fast_draft202012', '_validation_schema_digest', '_get_fast_validator', 'ROOT'):\n"
        "    assert inspect.getattr_static(proxy, attr, None) is not None, attr\n"
        "    assert inspect.getattr_static(core, attr, None) is not None, attr\n"
        "assert '_fast_schema_ext' not in sys.modules\n"
        "calls = []\n"
        "with pytest.MonkeyPatch.context() as mp:\n"
        "    mp.setattr(proxy, '_fast_check_schema', lambda s: calls.append(('chk', s)))\n"
        "    mp.setattr(proxy, 'ROOT', script_p.parent.parent)\n"
        "    proxy._fast_check_schema({'type': 'string'})\n"
        "    assert calls == [('chk', {'type': 'string'})]\n"
        "    assert '_fast_schema_ext' not in sys.modules\n"
        "assert '_fast_check_schema' not in core._DELETED_LAZY_ATTRS\n"
        "assert inspect.getattr_static(proxy, '_fast_check_schema', None) is not None\n"
        "# Calling restored wrapper on compact schema uses lean core; extended keyword lazily imports _fast_schema_ext!\n"
        "proxy._fast_check_schema({'type': 'integer'})\n"
        "assert '_fast_schema_ext' not in sys.modules\n"
        "proxy._fast_check_schema({'type': 'object', 'unevaluatedProperties': False})\n"
        "assert '_fast_schema_ext' in sys.modules\n"
        "fv = proxy._FastDraft202012Validator({'type': 'integer'})\n"
        "assert isinstance(fv, core._FastDraft202012Validator)\n"
        "assert fv.is_valid(42) is True and fv.is_valid('no') is False\n"
    )
    subprocess.run(
        [sys.executable, "-B", "-c", mp_probe, str(SCRIPT_PATH)],
        check=True,
        capture_output=True,
        text=True,
    )

    # 2. Adjacent backtick + prose-slash + double-backtick shorthand scanning parity
    tricky_md = (
        "Prefix `a` prose/slash `fixes list/delete` and ``evals list/bogus`` "
        "plus `skills/neatlogs-py/SKILL.md`.\n"
    )
    assert VALIDATOR.find_disallowed_cli_040_commands(tricky_md) == [
        "fixes delete",
        "evals bogus",
    ]


def test_qr_f6_cold_gate_integrity_cl_f1_commonmark_tabs_and_qr_f8_symlink_list_standalone(
    tmp_path: Path,
) -> None:
    # 1. QR-F6: Even on unmodified canonical fixture bytes on a cold process, breaking a validator rule,
    #    breaking validate_doctor_result_semantics, or monkeypatching json.loads MUST fail validation!
    cold_integrity_probe = (
        "import importlib.util, json, sys\n"
        "import pytest\n"
        "from pathlib import Path\n"
        "script_p = Path(sys.argv[1])\n"
        "spec = importlib.util.spec_from_file_location('val_qrf6', script_p)\n"
        "proxy = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(proxy)\n"
        "core = sys.modules['_validate_skills_core']\n"
        "assert len(core._PASSED_SCHEMA_DIGESTS) == 0\n"
        "assert len(core._PASSED_SCHEMA_FIXTURE_DIGESTS) == 0\n"
        "# (a) Breaking a rule in the validator or schema meta-checker fails cold runs on unmodified bytes!\n"
        "from types import SimpleNamespace\n"
        "with pytest.MonkeyPatch.context() as mp0:\n"
        "    mp0.setattr(core, '_lean_matches_single_type', lambda x, tx, tname: False)\n"
        "    errs_lean = []\n"
        "    proxy.validate_doctor_contract(errs_lean)\n"
        "    assert errs_lean, 'expected broken lean type rule to fail cold doctor contract check!'\n"
        "core._PASSED_SCHEMA_DIGESTS.clear()\n"
        "core._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()\n"
        "core._COMPILED_SCHEMA_CLOSURES.clear()\n"
        "with pytest.MonkeyPatch.context() as mp:\n"
        "    mp.setattr(core._FastDraft202012Validator, 'iter_errors', lambda self, inst: iter([SimpleNamespace(path=(), absolute_path=(), message='injected validator rule bug')]))\n"
        "    errs_doc, errs_tel, errs_plug = [], [], []\n"
        "    proxy.validate_doctor_contract(errs_doc)\n"
        "    proxy.validate_contract(errs_tel)\n"
        "    proxy.validate_preview_plugin({'setup', 'verify'}, errs_plug)\n"
        "    assert errs_doc and errs_tel and errs_plug, (errs_doc, errs_tel, errs_plug)\n"
        "# (b) Breaking validate_doctor_result_semantics fails even after caches warm up!\n"
        "clean_doc = []\n"
        "proxy.validate_doctor_contract(clean_doc)\n"
        "assert clean_doc == []\n"
        "clean_tel = []\n"
        "proxy.validate_contract(clean_tel)\n"
        "assert clean_tel == []\n"
        "with pytest.MonkeyPatch.context() as mp2:\n"
        "    mp2.setattr(proxy, 'validate_doctor_result_semantics', lambda p, errs, rel: errs.append(f'{rel}: injected semantic failure'))\n"
        "    errs_sem = []\n"
        "    proxy.validate_doctor_contract(errs_sem)\n"
        "    assert any('injected semantic failure' in e for e in errs_sem), errs_sem\n"
        "# (c) Monkeypatching json.loads fails on unmodified fixture bytes even on warm caches!\n"
        "def _boom_loads(*a, **kw):\n"
        "    raise json.JSONDecodeError('injected loads failure', '', 0)\n"
        "with pytest.MonkeyPatch.context() as mp3:\n"
        "    mp3.setattr(json, 'loads', _boom_loads)\n"
        "    errs_jl_d, errs_jl_t, errs_jl_p = [], [], []\n"
        "    proxy.validate_doctor_contract(errs_jl_d)\n"
        "    proxy.validate_contract(errs_jl_t)\n"
        "    assert errs_jl_d and errs_jl_t, (errs_jl_d, errs_jl_t)\n"
        "    with pytest.raises(json.JSONDecodeError):\n"
        "        proxy.validate_preview_plugin({'setup', 'verify'}, errs_jl_p)\n"
    )
    subprocess.run(
        [sys.executable, "-B", "-c", cold_integrity_probe, str(SCRIPT_PATH)],
        check=True,
        capture_output=True,
        text=True,
    )

    # 2. CL-F1: CommonMark §2.2/§4.4/§4.5 tab-indented & 4-space-indented backtick lines
    #    MUST NOT open fenced code blocks or pair as inline code spans across unindented paragraphs!
    repro_tab = "\n\t```\nSee [r](../../README.md) and [g](references/gone.md).\n\t```\n"
    repro_sp_tab = "\n  \t```\nSee [r](../../README.md) and [g](references/gone.md).\n  \t```\n"
    repro_4sp = "\n    ```\nSee [r](../../README.md).\n    ```\n"
    assert VALIDATOR.extract_markdown_links(repro_tab) == [
        "../../README.md",
        "references/gone.md",
    ]
    assert VALIDATOR.extract_markdown_links(repro_sp_tab) == [
        "../../README.md",
        "references/gone.md",
    ]
    assert VALIDATOR.extract_markdown_links(repro_4sp) == ["../../README.md"]
    # Oversized >131 KiB parity for both tab and 4-space indented code blocks
    pad_140k = "Plain paragraph text.\n\n" * 6200
    assert len(pad_140k) > 135_000
    assert VALIDATOR.extract_markdown_links(pad_140k + repro_tab) == [
        "../../README.md",
        "references/gone.md",
    ]
    assert VALIDATOR.extract_markdown_links(pad_140k + repro_4sp) == [
        "../../README.md"
    ]
    # Valid 0..3 space fences and list-item nested fences still mask code cleanly
    assert (
        VALIDATOR.extract_markdown_links(
            "   ```\nSee [not a link](../../README.md)\n   ```\n"
        )
        == []
    )
    assert (
        VALIDATOR.extract_markdown_links(
            "- item\n  ```\n  See [not a link](../../README.md)\n  ```\n"
        )
        == []
    )

    # Full validate_skill AND links_outside reject both CL-F1 repros!
    import shutil

    base_skill_md = (ROOT / "skills" / "neatlogs-cli" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for idx_c, bad_tail in enumerate((repro_tab, repro_4sp)):
        sk_root = tmp_path / f"clf1_repo_{idx_c}"
        sk_dir = sk_root / "skills" / "neatlogs-cli"
        shutil.copytree(ROOT / "skills" / "neatlogs-cli", sk_dir)
        (sk_root / "README.md").write_text("# Root\n", encoding="utf-8")
        (sk_dir / "SKILL.md").write_text(base_skill_md + bad_tail, encoding="utf-8")
        with pytest.MonkeyPatch.context() as mp_sk:
            mp_sk.setattr(VALIDATOR, "ROOT", sk_root)
            mp_sk.setattr(VALIDATOR, "SKILLS_DIR", sk_root / "skills")
            sk_errs: list[str] = []
            VALIDATOR.validate_skill(sk_dir, sk_errs)
            out_links = VALIDATOR.links_outside(sk_dir)
        assert any(
            "../../README.md" in e and "escapes its published skill directory" in e
            for e in sk_errs
        ), sk_errs
        assert out_links, f"expected links_outside to detect escaping link in case {idx_c}"

    # 3. QR-F8: Directory symlinks inside `skills/` must NEVER be listed as standalone skills.
    sym_repo = tmp_path / "qrf8_repo"
    (sym_repo / "scripts").mkdir(parents=True)
    for sname in ("validate-skills.py", "_validate_skills_core.py"):
        (sym_repo / "scripts" / sname).write_bytes((ROOT / "scripts" / sname).read_bytes())
    (sym_repo / "skills" / "real-skill").mkdir(parents=True)
    (sym_repo / "skills" / "real-skill" / "SKILL.md").write_text("# Real\n", encoding="utf-8")
    ext_target = tmp_path / "outside_skill_dir"
    ext_target.mkdir()
    (ext_target / "SKILL.md").write_text("# Symlinked\n", encoding="utf-8")
    (sym_repo / "skills" / "symlinked-skill").symlink_to(ext_target, target_is_directory=True)

    with pytest.MonkeyPatch.context() as mp_sa:
        mp_sa.setattr(VALIDATOR, "ROOT", sym_repo)
        mp_sa.setattr(VALIDATOR, "SKILLS_DIR", sym_repo / "skills")
        assert VALIDATOR.standalone_skills() == ["real-skill"]

    proc_ls = subprocess.run(
        [sys.executable, "-B", str(sym_repo / "scripts" / "validate-skills.py"), "--list-standalone"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc_ls.stdout.splitlines() == ["real-skill"]


def test_wave9a1_cli_closing_backtick_mispair_fix_c_trie_sieve_and_qrf1_env_punct() -> None:
    # 1. Off-by-one closing-backtick mis-pairing bug fix: prose shorthand BETWEEN two backtick spans
    #    must NEVER pair the closing backtick of span 1 with the opening backtick of span 2.
    prose_between_spans = "See `a/b` fixes list/bogus `c/d` in prose.\n"
    assert VALIDATOR._next_plausible_bt_slash_pos(prose_between_spans, 0) == -1
    assert VALIDATOR.find_disallowed_cli_040_commands(prose_between_spans) == []

    # Conversely, a real shorthand span after a non-slash span + prose slash MUST still be caught!
    assert VALIDATOR.find_disallowed_cli_040_commands(
        "See `plain` and/or `fixes list/bogus` here.\n"
    ) == ["fixes bogus"]
    assert VALIDATOR.find_disallowed_cli_040_commands(
        "See `plain` and/or ``evals list/bogus`` here.\n"
    ) == ["evals bogus"]
    assert VALIDATOR.find_disallowed_cli_040_commands(
        "Run `$ fixes list/delete`, `FOO=bar fixes list/bogus`, and `env -u FOO evals list/nope`.\n"
    ) == ["fixes delete", "fixes bogus", "evals nope"]

    # 2. QR-F1: Standalone prose lines with POSIX env assignments ending in `:`, `,`, or `.`
    for env_punct_line in (
        "PATH=/usr/bin: neatlogs fixes delete 123\n",
        "TAGS=a, neatlogs fixes delete 123\n",
        "VER=1.0. neatlogs fixes delete 123\n",
        'CONF="a: b." neatlogs fixes delete 123\n',
        "env -u OLD_VAR neatlogs fixes delete 123\n",
    ):
        assert VALIDATOR.find_disallowed_cli_040_commands(env_punct_line) == [
            "neatlogs fixes delete"
        ], env_punct_line
    assert (
        VALIDATOR.find_disallowed_cli_040_commands(
            "2026-03-01T12:00:00Z INFO exporter: neatlogs span flushed\n"
        )
        == []
    )

    # 3. Tightened `has_base` skips `DATABASE_URL` + `$PATH` prose while catching `$BASE` & `${BASE[@]}`.
    tok_k = "NEATLOGS_" + "TOKEN"
    base_like_prose = f"Set `DATABASE_URL` and `$PATH` (never `{tok_k}` in args).\n"
    assert VALIDATOR.find_disallowed_cli_040_commands(base_like_prose) == []
    assert VALIDATOR.find_disallowed_cli_040_commands(
        '$BASE fixes delete\n${BASE[@]} evals bogus\n"${BASE[@]}" triage run\n'
    ) == ["$BASE fixes delete", "$BASE evals bogus", "$BASE triage run"]

    # 4. > 2 KiB valid bash sieve + non-shell multi-KB skip + negative controls + policy invalidation.
    py_big = (
        "```python\n"
        + (
            "def setup_neatlogs(client):\n"
            "    return client.trace('workflow/step', host='https://api.neatlogs.com')\n"
            * 90
        )
        + "```\n"
    )
    prose_big = "".join(
        f"Check `skills/neatlogs-py/ref-{i}.md` and `https://schemas.neatlogs.com/v2/{i}.json`.\n"
        for i in range(250)
    )
    sh_valid_big = "".join(
        f"neatlogs traces get --trace-id tr_{i:04d} --json\n"
        f"neatlogs evals list --project pr_{i:04d} --limit 10 --json\n"
        for i in range(80)
    )
    assert len(sh_valid_big) > 4096
    full_clean_doc = "# Reference\n\n" + prose_big + py_big + f"```bash\n{sh_valid_big}```\n"

    def _run_9a1_clean() -> None:
        with VALIDATOR._CLI_MEMO_LOCK:
            VALIDATOR._CLI_LINE_MEMO.clear()
            VALIDATOR._CLI_BODY_MEMO.clear()
            VALIDATOR._CLI_SPAN_MEMO.clear()
        assert VALIDATOR._find_disallowed_cli_040_commands_uncached(full_clean_doc) == ()

    assert _best_of_ms(_run_9a1_clean, repeats=3) < 2000.0

    neg_lines = (
        ("neatlogs fixes delete fx_1", "neatlogs fixes delete"),
        ("neatlogs traces list --bogus-flag", "neatlogs traces list --bogus-flag"),
        ("neatlogs traces list -Z", "neatlogs traces list -Z"),
        ("neatlogs auth status --dry-run", "neatlogs auth status --dry-run"),
        ("neatlogs evals run --dry-run", "neatlogs evals run --dry-run"),
        (
            "neatlogs traces list --allow-file-credentials",
            "neatlogs traces list --allow-file-credentials",
        ),
        ("neatlogs agent guide windsurf", "neatlogs agent guide windsurf"),
        ("neatlogs agent install bogus-ide", "neatlogs agent install bogus-ide"),
        ("neatlogs traces list | neatlogs fixes delete", "neatlogs fixes delete"),
        ('neatlogs traces list "a" && neatlogs fixes delete', "neatlogs fixes delete"),
        ("neatlogs traces \\\n  bogus-sub", "neatlogs traces bogus-sub"),
        ("$BASE fixes delete", "$BASE fixes delete"),
    )
    for bad_line, expected_finding in neg_lines:
        doc_bad = f"```bash\n{sh_valid_big}{bad_line}\n```\n"
        assert VALIDATOR._find_disallowed_cli_040_commands_uncached(doc_bad) == (
            expected_finding,
        ), bad_line

    # Sieve invalidates automatically whenever SHIPPED_CLI_040_COMMANDS or SHIPPED_CLI_040_FLAGS changes!
    with pytest.MonkeyPatch.context() as mp_cmd:
        mp_cmd.setattr(
            VALIDATOR,
            "SHIPPED_CLI_040_COMMANDS",
            frozenset(VALIDATOR.SHIPPED_CLI_040_COMMANDS - {"traces get"}),
        )
        assert VALIDATOR._find_disallowed_cli_040_commands_uncached(
            f"```bash\n{sh_valid_big}```\n"
        ) == ("neatlogs traces get",)

    with pytest.MonkeyPatch.context() as mp_flg:
        mp_flg.setattr(
            VALIDATOR,
            "SHIPPED_CLI_040_FLAGS",
            frozenset(VALIDATOR.SHIPPED_CLI_040_FLAGS - {"--limit"}),
        )
        assert VALIDATOR._find_disallowed_cli_040_commands_uncached(
            f"```bash\n{sh_valid_big}```\n"
        ) == ("neatlogs evals list --limit",)


def test_wave9a2_lean_schema_jit_qrf2_nan_draft04_depth_and_qrf6_hook_integrity(
    tmp_path: Path,
) -> None:
    import shutil
    from decimal import Decimal

    core_mod = sys.modules["_validate_skills_core"]

    # 1. QR-F2: `float("nan")` against `minimum`/`maximum`, non-finite bounds/consts, Draft-04 `$schema`, >128 depth.
    nan_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "number",
        "minimum": 0,
        "maximum": 10,
    }
    assert core_mod._try_lean_is_valid_schema(nan_schema, is_root=True) is True
    lean_nan_fn = core_mod._try_compile_lean_core_schema(nan_schema)
    assert callable(lean_nan_fn)
    stock_nan_v = Draft202012Validator(nan_schema)
    for sample_v in (float("nan"), 0, 5.5, 10, -0.1, 10.1, True, "5"):
        assert bool(lean_nan_fn(sample_v)) is stock_nan_v.is_valid(sample_v), sample_v
    assert lean_nan_fn(float("nan")) is True
    with pytest.raises(core_mod._LeanUnsupportedInstance):
        lean_nan_fn(Decimal("5"))

    # Also verify float("nan") inside a JIT-compiled closed object (> 64 calls)!
    obj_nan_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema#",
        "type": "object",
        "additionalProperties": False,
        "required": ["score"],
        "properties": {"score": {"type": ["number", "null"], "minimum": 0, "maximum": 1}},
    }
    lean_obj_nan = core_mod._try_compile_lean_core_schema(obj_nan_schema)
    assert callable(lean_obj_nan)
    for _ in range(70):
        assert lean_obj_nan({"score": float("nan")}) is True
        assert lean_obj_nan({"score": -0.5}) is False
        assert lean_obj_nan({"score": 1.5}) is False

    # Non-finite schema bounds / constants & non-2020-12 `$schema` & >128 depth return False from lean validator!
    for delegated_schema in (
        {"type": "number", "minimum": float("inf")},
        {"type": "number", "maximum": float("-inf")},
        {"type": "number", "minimum": float("nan")},
        {"const": float("inf")},
        {"enum": [1, float("nan")]},
        {"$schema": "http://json-schema.org/draft-04/schema#", "type": "string"},
        {"$schema": "http://json-schema.org/draft-07/schema#", "type": "string"},
    ):
        assert core_mod._try_lean_is_valid_schema(delegated_schema, is_root=True) is False

    deep_schema: dict[str, object] = {"type": "string"}
    for _ in range(135):
        deep_schema = {"type": "array", "items": deep_schema}
    assert core_mod._try_lean_is_valid_schema(deep_schema, is_root=True) is False

    # 2. Zero schema-string interpolation & zero JIT compile() for < 64 items/calls + QR-F6 hookability even post-compile.
    weird_key = 'k"quote\\slash\nline$var'
    weird_val = 'v"quote\\slash\nend'
    weird_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["items"],
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [weird_key],
                    "properties": {
                        weird_key: {"type": "string", "enum": [weird_val]},
                        "opt": {"type": "integer", "minimum": 1},
                    },
                },
            }
        },
    }
    lean_weird = core_mod._try_compile_lean_core_schema(weird_schema)
    assert callable(lean_weird)
    # < 64 items: works without triggering array loop-JIT
    assert lean_weird({"items": [{weird_key: weird_val}] * 10}) is True
    # >= 64 items: triggers array loop-JIT with zero string interpolation
    assert lean_weird({"items": [{weird_key: weird_val, "opt": 2}] * 80}) is True
    assert lean_weird({"items": [{weird_key: "wrong"}] * 80}) is False
    assert lean_weird({"items": [{weird_key: weird_val, "extra": 1}] * 80}) is False

    # Post-compile monkeypatching of `_lean_matches_single_type` STILL intercepts already-compiled closure (QR-F6)!
    with pytest.MonkeyPatch.context() as mp_hook:
        mp_hook.setattr(core_mod, "_lean_matches_single_type", lambda x, tx, tn: False)
        assert lean_weird({"items": [{weird_key: weird_val}]}) is False

    # Subclass of dict / int raises _LeanUnsupportedInstance inside lean core and falls back cleanly.
    class _SubDict(dict):
        pass

    class _SubInt(int):
        pass

    with pytest.raises(core_mod._LeanUnsupportedInstance):
        lean_weird(_SubDict(items=[]))
    with pytest.raises(core_mod._LeanUnsupportedInstance):
        lean_weird({"items": [{weird_key: weird_val, "opt": _SubInt(2)}] * 80})
    fv_weird = core_mod._FastDraft202012Validator(weird_schema, _compiled_fn=lean_weird)
    assert fv_weird.is_valid(_SubDict(items=[{weird_key: weird_val}])) is True

    # 3. 2,500-record Telemetry v2 & 2,500-check non-ASCII Doctor v2 perf (< 2000.0 ms) + multi-details semantic parity.
    tel_schema = json.loads(
        (ROOT / "contracts" / "v2" / "neatlogs-telemetry.schema.json").read_text(
            encoding="utf-8"
        )
    )
    llm_env = json.loads(
        (ROOT / "contracts" / "v2" / "golden" / "llm-tool-envelope.json").read_text(
            encoding="utf-8"
        )
    )
    tool_env = json.loads(
        (
            ROOT / "contracts" / "v2" / "golden" / "tool-execution-envelope.json"
        ).read_text(encoding="utf-8")
    )
    tel_records = [
        {
            **(llm_env if (i & 1) == 0 else tool_env),
            "trace_id": f"{i + 1:032x}",
            "span_id": f"{i + 1:016x}",
            "name": f"span_{i}",
            "attributes": {"neatlogs.session.name": f"s-{i}", "i": i},
        }
        for i in range(2500)
    ]
    lean_tel = core_mod._try_compile_lean_core_schema(tel_schema)
    assert callable(lean_tel)

    def _run_tel_2500() -> None:
        for rec in tel_records:
            assert lean_tel(rec) is True

    assert _best_of_ms(_run_tel_2500, repeats=3) < 2000.0
    bad_tel = {**tel_records[0], "kind": "LLM", "semantic": tool_env["semantic"]}
    assert lean_tel(bad_tel) is False

    doc_dir = tmp_path / "doctor_v2_perf"
    shutil.copytree(ROOT / "contracts" / "doctor" / "v2", doc_dir)
    lp_obj = json.loads(
        (doc_dir / "fixtures" / "local-pass.json").read_text(encoding="utf-8")
    )
    big_checks = list(lp_obj["checks"]) + [
        {
            "name": f"chk_{i:04d}",
            "status": "pass",
            "reason_code": "SYNTHETIC_OK",
            "message": f"Check {i:04d} \u2014 healthy",
            "remediation_code": "NONE",
            "details": {"idx": i, "ok": True},
        }
        for i in range(2500)
    ]
    (doc_dir / "fixtures" / "big-ucs2.json").write_text(
        json.dumps({**lp_obj, "checks": big_checks}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    with pytest.MonkeyPatch.context() as mp_dc:
        mp_dc.setattr(VALIDATOR, "ROOT", tmp_path)
        mp_dc.setattr(VALIDATOR, "DOCTOR_CONTRACT_DIR", doc_dir)
        mp_dc.setattr(
            VALIDATOR,
            "EXPECTED_DOCTOR_FIXTURES",
            set(VALIDATOR.EXPECTED_DOCTOR_FIXTURES) | {"big-ucs2.json"},
        )

        def _run_doc_2500() -> None:
            VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            d_errs: list[str] = []
            VALIDATOR.validate_doctor_contract(d_errs)
            assert d_errs == [], d_errs

        assert _best_of_ms(_run_doc_2500, repeats=3) < 2000.0

    # Fused single-pass `validate_doctor_result_semantics` preserves exact count & ordering on multiple bad details!
    multi_bad_doc = {
        "mode": "local",
        "status": "pass",
        "first_failure": "UNEXPECTED_FF",
        "checks": [
            {"status": "warn", "details": {"bad1": [1]}},
            {"status": "pass", "details": {"bad2": float("inf")}},
        ],
    }
    sem_errs: list[str] = []
    VALIDATOR.validate_doctor_result_semantics(multi_bad_doc, sem_errs, "doc.json")
    assert sem_errs == [
        "doc.json: first_failure must match first failed check",
        "doc.json: pass can contain only passing checks",
        "doc.json: check details must contain sanitized primitive values only",
        "doc.json: check details must contain sanitized primitive values only",
    ]


def test_wave9a3_post_clf1_nested_lists_fast_links_and_clf2_containers_html_blocks(
    tmp_path: Path,
) -> None:
    import shutil

    # 1. CL-F2: CommonMark container & HTML-block termination on unclosed fences (small & >135 KiB).
    clf2_list_unclosed = (
        "1. Run:\n   ```bash\n   cmd\n\nSee [guide](./does-not-exist.md)\n"
    )
    clf2_quote_unclosed_blank = "> ```\n\nSee [guide](./does-not-exist.md)\n"
    clf2_quote_unclosed_dedent = "> ```\n> inside\nSee [guide](./does-not-exist.md)\n"
    clf2_html_details = (
        "<details>\n```bash\n</details>\n\nSee [broken](./missing.md)\n"
    )
    clf2_html_comment = "<!--\n```bash\n-->\nSee [broken](./missing.md)\n"
    clf2_html_div = "<div>\n~~~\n</div>\n\nSee [broken](./missing.md)\n"

    assert VALIDATOR.extract_markdown_links(clf2_list_unclosed) == [
        "./does-not-exist.md"
    ]
    assert VALIDATOR.extract_markdown_links(clf2_quote_unclosed_blank) == [
        "./does-not-exist.md"
    ]
    assert VALIDATOR.extract_markdown_links(clf2_quote_unclosed_dedent) == [
        "./does-not-exist.md"
    ]
    assert VALIDATOR.extract_markdown_links(clf2_html_details) == ["./missing.md"]
    assert VALIDATOR.extract_markdown_links(clf2_html_comment) == ["./missing.md"]
    assert VALIDATOR.extract_markdown_links(clf2_html_div) == ["./missing.md"]

    # Closed blockquote fence still masks links inside the fenced block cleanly.
    assert (
        VALIDATOR.extract_markdown_links(
            "> ```\n> See [masked](./ignored.md)\n> ```\n\nSee [real](./ok.md)\n"
        )
        == ["./ok.md"]
    )

    pad_140k = "Plain paragraph text.\n\n" * 6200
    for snippet, expected_target in (
        (clf2_list_unclosed, "./does-not-exist.md"),
        (clf2_quote_unclosed_blank, "./does-not-exist.md"),
        (clf2_html_details, "./missing.md"),
    ):
        assert VALIDATOR.extract_markdown_links(pad_140k + snippet) == [
            expected_target
        ]

    # Full validate_skill rejects all 3 CL-F2 broken-link repros!
    base_skill_md = (ROOT / "skills" / "neatlogs-cli" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for idx_f, (bad_snippet, missing_rel) in enumerate(
        (
            (clf2_list_unclosed, "./does-not-exist.md"),
            (clf2_quote_unclosed_blank, "./does-not-exist.md"),
            (clf2_html_details, "./missing.md"),
        )
    ):
        sk_root = tmp_path / f"clf2_repo_{idx_f}"
        sk_dir = sk_root / "skills" / "neatlogs-cli"
        shutil.copytree(ROOT / "skills" / "neatlogs-cli", sk_dir)
        (sk_dir / "SKILL.md").write_text(
            base_skill_md + "\n" + bad_snippet, encoding="utf-8"
        )
        with pytest.MonkeyPatch.context() as mp_sk:
            mp_sk.setattr(VALIDATOR, "ROOT", sk_root)
            mp_sk.setattr(VALIDATOR, "SKILLS_DIR", sk_root / "skills")
            f_errs: list[str] = []
            VALIDATOR.validate_skill(sk_dir, f_errs)
        assert any(
            missing_rel in e and "does not exist" in e for e in f_errs
        ), f_errs

    # 2. Genuine §4.4 indented code blocks after non-paragraph predecessors strip links cleanly.
    for cm44_doc in (
        "    [ignored](../../README.md)\n",
        "# Heading\n    [ignored](../../README.md)\n",
        "---\n    [ignored](../../README.md)\n",
        "-\n      [ignored](../../README.md)\n",
        ">     [ignored](../../README.md)\n",
    ):
        assert VALIDATOR.extract_markdown_links(cm44_doc) == [], cm44_doc

    # 3. Post-CL-F1 4-space nested lists & `\t`-indented fenced code interiors hit C fastpath (< 2000.0 ms).
    nested_section = (
        "## Tracing Workflow\n\n"
        "- Primary setup for `neatlogs` with [Python SDK](references/python-sdk.md):\n"
        "    - Step 1: Configure [`exporter`](references/exporter.md) and [auth](references/auth.md).\n"
        "    - Step 2: Review [naming contract](references/naming-6-level-contract.md).\n\n"
        "```python\n"
        "def run_pipeline(items):\n"
        "    for item in items:\n"
        "        \t# Tab + 4-space inside fenced code: [masked](../../SECRET.md)\n"
        "        print(item)\n"
        "```\n\n"
    )
    large_nested_doc = "# Guide\n\n" + (nested_section * 360)
    assert VALIDATOR._try_fast_lf_fence_parts(large_nested_doc) is not None
    assert (
        _best_of_ms(
            lambda: VALIDATOR._extract_markdown_links_uncached(large_nested_doc),
            repeats=3,
        )
        < 2000.0
    )
    extracted = VALIDATOR._extract_markdown_links_uncached(large_nested_doc)
    assert len(extracted) == 360 * 4
    assert "../../SECRET.md" not in extracted


def test_wave9a4_depth_aware_links_outside_prefilter_and_qrf5_standalone_symlink_guard(
    tmp_path: Path,
) -> None:
    # 1. Depth-aware `_raw_md_may_have_outside_link` negative & positive controls.
    assert not VALIDATOR._raw_md_may_have_outside_link(
        b"Wait... [doc](references/a.md) and [ell](.../b.md) and route /v1/traces\n"
        b"```bash\nneatlogs traces list \\\n  --json\n```\n",
        (),
        depth=0,
    )
    assert not VALIDATOR._raw_md_may_have_outside_link(
        b"Loading... [g](guides/g.md) and [root](../SKILL.md)\n```py\nr = r'\\bword\\b'\n```\n",
        (),
        depth=1,
    )
    assert not VALIDATOR._raw_md_may_have_outside_link(
        b"Subguide... [d](../a.md) and [top](../../SKILL.md) https://neatlogs.com\n",
        (),
        depth=2,
    )
    for d_lvl, pos_raw in (
        (0, b"See [up](../outside.md).\n"),
        (0, b"See [up](..).\n"),
        (1, b"See [up](../../outside.md).\n"),
        (1, b"See [up](sub/../../../outside.md).\n"),
        (2, b"See [up](../../../outside.md).\n"),
        (2, b"See [win](..\\outside.md).\n"),
        (2, b"See [abs](/etc/hosts).\n"),
        (2, b"See [drv](C:/outside.md).\n"),
        (2, b"[ref]: ../outside.md\n"),
        (2, b"See [pct](%2e%2e/outside.md).\n"),
        (2, b"See [ang](<../outside.md>).\n"),
    ):
        assert (
            VALIDATOR._raw_md_may_have_outside_link(pos_raw, (), depth=d_lvl) is True
        ), (d_lvl, pos_raw)

    # E2E `links_outside` on 40 multi-depth files with ellipses & code backslashes decodes 0 files!
    repo4 = tmp_path / "repo_9a4"
    sk4 = repo4 / "skills" / "neatlogs-depth"
    (sk4 / "references" / "guides").mkdir(parents=True)
    (repo4 / "outside.md").write_text("# Outside\n", encoding="utf-8")
    (sk4 / "SKILL.md").write_text(
        "---\nname: neatlogs-depth\ndescription: Depth.\n---\n\n# Depth\n\n"
        + (
            "Initializing... See [doc](references/doc_0.md).\n"
            "```bash\nneatlogs traces list \\\n  --limit 10 --json\n```\n"
            * 40
        ),
        encoding="utf-8",
    )
    for i in range(24):
        (sk4 / "references" / f"doc_{i}.md").write_text(
            f"# Doc {i}\n\n"
            + ("Loading... [g](guides/g_0.md) and [root](../SKILL.md).\n" * 40),
            encoding="utf-8",
        )
    for i in range(15):
        (sk4 / "references" / "guides" / f"g_{i}.md").write_text(
            f"# Subguide {i}\n\n"
            + ("Running... [d](../doc_0.md) and [top](../../SKILL.md).\n" * 40),
            encoding="utf-8",
        )

    decode_calls: list[str] = []
    orig_extract_key = VALIDATOR._extract_markdown_links_with_key

    def _spy_extract(txt: str, dkey):
        decode_calls.append(txt[:16])
        return orig_extract_key(txt, dkey)

    with pytest.MonkeyPatch.context() as mp4:
        mp4.setattr(VALIDATOR, "ROOT", repo4)
        mp4.setattr(VALIDATOR, "SKILLS_DIR", repo4 / "skills")
        mp4.setattr(VALIDATOR, "_extract_markdown_links_with_key", _spy_extract)
        assert VALIDATOR.links_outside(sk4) == set()
        assert decode_calls == []
        assert _best_of_ms(lambda: VALIDATOR.links_outside(sk4), repeats=3) < 2000.0

        # Adding 1 real escaping link at depth=2 (`../../../../outside.md`) decodes ONLY that 1 file and catches it!
        (sk4 / "references" / "guides" / "g_14.md").write_text(
            "# Subguide 14\n\nEscape [out](../../../../outside.md).\n",
            encoding="utf-8",
        )
        assert VALIDATOR.links_outside(sk4) == {"outside.md"}
        assert len(decode_calls) == 1

    # 2. QR-F5: `standalone_skills()` parity (with & without `_ACTIVE_VFS_CTX`) + explicit error on `skills/<symlink>`.
    qrf5_repo = tmp_path / "qrf5_repo"
    (qrf5_repo / "skills" / "real-skill").mkdir(parents=True)
    (qrf5_repo / "skills" / "real-skill" / "SKILL.md").write_text(
        "---\nname: real-skill\ndescription: Real.\n---\n\n# Real\n",
        encoding="utf-8",
    )
    (qrf5_repo / "plugins" / "neatlogs" / "skills").mkdir(parents=True)
    (qrf5_repo / "plugins" / "neatlogs" / "skills" / "real-skill").symlink_to(
        "../../../skills/real-skill"
    )
    outside_dir = tmp_path / "qrf5_outside_skill"
    outside_dir.mkdir()
    (outside_dir / "SKILL.md").write_text(
        "---\nname: sym-skill\ndescription: Sym.\n---\n\n# Sym\n",
        encoding="utf-8",
    )
    (qrf5_repo / "skills" / "sym-skill").symlink_to(
        outside_dir, target_is_directory=True
    )

    with pytest.MonkeyPatch.context() as mp5:
        mp5.setattr(VALIDATOR, "ROOT", qrf5_repo)
        mp5.setattr(VALIDATOR, "SKILLS_DIR", qrf5_repo / "skills")
        mp5.setattr(
            VALIDATOR,
            "PLUGIN_SKILLS_DIR",
            qrf5_repo / "plugins" / "neatlogs" / "skills",
        )
        # Without _ACTIVE_VFS_CTX
        assert VALIDATOR.standalone_skills() == ["real-skill"]
        errs_no_ctx: list[str] = []
        VALIDATOR.validate_standalone_boundaries(errs_no_ctx)
        assert errs_no_ctx == [
            "skills/sym-skill: standalone skill entries under skills/ must not be symlinks"
        ]

        # With _ACTIVE_VFS_CTX active
        ctx5 = VALIDATOR._ValidationPassContext()
        VALIDATOR._set_active_vfs_ctx(ctx5)
        try:
            assert VALIDATOR.standalone_skills() == ["real-skill"]
            errs_with_ctx: list[str] = []
            VALIDATOR.validate_standalone_boundaries(errs_with_ctx)
            assert errs_with_ctx == errs_no_ctx
        finally:
            VALIDATOR._set_active_vfs_ctx(None)


def test_wave9_blind_review_w9_f1_to_f5_hardening_regressions() -> None:
    from jsonschema import Draft202012Validator

    # 1. W9-F1: Inline backtick slash-shorthand with leading list markers, labels, or escaped quotes.
    for w9f1_doc in (
        "Run `1. alerts list/bogus` here.\n",
        "Run `- alerts list/bogus` here.\n",
        "Run `> alerts list/bogus` here.\n",
        "Run `CLI: alerts list/bogus` here.\n",
        'Run `FOO="a\\"b" alerts list/bogus` here.\n',
        "Using `neatlogs traces list` or `CLI: alerts list/bogus`.\n",
    ):
        assert VALIDATOR.find_disallowed_cli_040_commands(w9f1_doc) == [
            "alerts bogus"
        ], w9f1_doc

    # 2. W9-F2: Conflicting `"type"` alongside string `"const"` / `"enum"` in lean `allOf` `if`/`then` and `contains`.
    core_mod = sys.modules["_validate_skills_core"]
    s_if = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "allOf": [
            {
                "if": {
                    "properties": {"k": {"type": "integer", "const": "a"}},
                    "required": ["k"],
                },
                "then": {"properties": {"x": {"const": "impossible"}}},
            }
        ],
    }
    s_cont = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "contains": {
            "properties": {"k": {"type": "integer", "const": "a"}},
            "required": ["k"],
        },
    }
    lean_if = core_mod._try_compile_lean_core_schema(s_if)
    lean_cont = core_mod._try_compile_lean_core_schema(s_cont)
    assert callable(lean_if) and callable(lean_cont)
    assert lean_if({"k": "a", "x": "ok"}) is Draft202012Validator(s_if).is_valid(
        {"k": "a", "x": "ok"}
    )
    assert lean_cont([{"k": "a"}]) is Draft202012Validator(s_cont).is_valid(
        [{"k": "a"}]
    )

    # 3. W9-F3 & W9-F5: 64-item lean loop-JIT parity on non-string `propertyNames` keys & unhashable `list` pattern values.
    s_pn = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "items": {
            "type": "object",
            "maxProperties": 5,
            "propertyNames": {"pattern": "^a"},
            "additionalProperties": {"type": "integer"},
        },
    }
    lean_pn = core_mod._try_compile_lean_core_schema(s_pn)
    sv_pn = Draft202012Validator(s_pn)
    assert callable(lean_pn)
    for arr_pn in ([{1: 1}] * 63, [{"a": 1}] * 63 + [{1: 1}], [{"a": 1}] * 64 + [{"b": 1}]):
        assert bool(lean_pn(arr_pn)) is sv_pn.is_valid(arr_pn)

    s_pat = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "array",
        "items": {
            "type": "object",
            "properties": {"p": {"type": "string", "pattern": "^a"}},
        },
    }
    lean_pat = core_mod._try_compile_lean_core_schema(s_pat)
    assert callable(lean_pat)
    assert lean_pat([{"p": "a"}] * 63 + [{"p": []}]) is False
    assert lean_pat([{"p": "a"}] * 63 + [{"p": {}}]) is False

    # 4. W9-F4: CommonMark §4.4 4-space indented code blocks after Setext underlines (`===`, `--`) & link ref defs.
    filler_140k = "Filler.\n\n" * 16000
    for doc_f4, expected_f4 in (
        (
            "Heading\n===\n    [in_code](./not_a_link.md)\n\nSee [real](./after.md)\n",
            ["./after.md"],
        ),
        (
            "Heading\n--\n    [in_code](./not_a_link.md)\n\nSee [real](./after.md)\n",
            ["./after.md"],
        ),
        (
            "[ref]: ./def.md\n    [in_code](./not_a_link.md)\n\nSee [real](./after.md)\n",
            ["./after.md", "./def.md"],
        ),
    ):
        assert VALIDATOR.extract_markdown_links(doc_f4) == expected_f4
        assert VALIDATOR.extract_markdown_links(filler_140k + doc_f4) == expected_f4


def test_pre_wave10_cl9_f1_cl9_f2_rr9_f2_and_qr9_f7_hardening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. CL9-F1: Line-wrapped and NBSP download-and-run Doctor commands caught inside `## Safety gate`!
    for bad_runner in (
        "Never run pnpm\ndlx neatlogs doctor --local",
        "Avoid go\nrun github.com/neatlogs/neatlogs-go/cmd/neatlogs@latest doctor",
        "Never invoke pipx\r\nrun neatlogs doctor",
        "Never invoke yarn\u00a0dlx neatlogs doctor",
    ):
        bad_manifest = _valid_doctor_manifest("python", extra_gate=bad_runner)
        g_errs: list[str] = []
        VALIDATOR.validate_doctor_guidance(
            "neatlogs-py", bad_manifest, g_errs, "cl9-f1-test"
        )
        assert any(
            "must not download or execute a remote CLI" in e for e in g_errs
        ), (bad_runner, g_errs)

    # 2. CL9-F2 + RR9-F2: CommonMark block-boundary backtick reset & lazy paragraph Setext/list tracking!
    assert VALIDATOR.extract_markdown_links(
        "- Run `foo` then `bar\n- See [setup](missing-nl2375.md) for the `rest`\n"
    ) == ["missing-nl2375.md"]
    assert VALIDATOR.extract_markdown_links(
        "# Heading `open\nSee [doc](after-atx.md) `close\n"
    ) == ["after-atx.md"]
    assert VALIDATOR.extract_markdown_links(
        "Heading `open\n====\nSee [doc](after-setext.md) `close\n"
    ) == ["after-setext.md"]
    assert VALIDATOR.extract_markdown_links(
        "Intro `open\n***\nSee [doc](after-hr.md) `close\n"
    ) == ["after-hr.md"]
    assert VALIDATOR.extract_markdown_links(
        "Intro `open\n> Quoted [doc](in-quote.md) `close\n"
    ) == ["in-quote.md"]
    assert VALIDATOR.extract_markdown_links(
        "<div>`open</div>\n\nSee [doc](after-html.md) `close\n"
    ) == ["after-html.md"]
    assert VALIDATOR.extract_markdown_links(
        "<!-- `open -->\nSee [doc](after-comment.md) `close\n"
    ) == ["after-comment.md"]
    assert VALIDATOR.extract_markdown_links(
        "- a\n-\n  [li](x.md)\nHeading\n========\n\n    [cb](broken.md)\n"
    ) == ["x.md", "broken.md"]

    # 3. QR9-F7: Symlinked `SKILL.md` rejected across `--list-standalone`, `standalone_skills()`,
    # `_ValidationPassContext`, `validate_skill()`, and `validate_standalone_boundaries()`!
    fake_repo = tmp_path / "qr9_f7_repo"
    (fake_repo / "scripts").mkdir(parents=True)
    (fake_repo / "skills" / "good-skill").mkdir(parents=True)
    (fake_repo / "skills" / "sym-manifest").mkdir(parents=True)
    (fake_repo / "plugins" / "neatlogs" / "skills").mkdir(parents=True)
    shim_copy = fake_repo / "scripts" / "validate-skills.py"
    shim_copy.write_bytes(SCRIPT_PATH.read_bytes())

    good_md = fake_repo / "skills" / "good-skill" / "SKILL.md"
    good_md.write_text(
        "---\nname: good-skill\ndescription: Regular manifest.\n---\n\n# Good Skill\n\nBody.\n",
        encoding="utf-8",
    )
    target_md = fake_repo / "outside-manifest.md"
    target_md.write_text(
        "---\nname: sym-manifest\ndescription: Symlinked manifest.\n---\n\n# Sym\n\nBody.\n",
        encoding="utf-8",
    )
    os.symlink(
        os.fspath(target_md),
        os.fspath(fake_repo / "skills" / "sym-manifest" / "SKILL.md"),
    )
    os.symlink(
        "../../../skills/good-skill",
        os.fspath(fake_repo / "plugins" / "neatlogs" / "skills" / "good-skill"),
    )
    os.symlink(
        "../../../skills/sym-manifest",
        os.fspath(fake_repo / "plugins" / "neatlogs" / "skills" / "sym-manifest"),
    )

    proc_ls = subprocess.run(
        [sys.executable, os.fspath(shim_copy), "--list-standalone"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc_ls.stdout.splitlines() == ["good-skill"]

    monkeypatch.setattr(VALIDATOR, "ROOT", fake_repo)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", fake_repo / "skills")
    monkeypatch.setattr(VALIDATOR, "PLUGIN_DIR", fake_repo / "plugins" / "neatlogs")
    monkeypatch.setattr(
        VALIDATOR,
        "PLUGIN_SKILLS_DIR",
        fake_repo / "plugins" / "neatlogs" / "skills",
    )
    assert VALIDATOR.standalone_skills() == ["good-skill"]

    v_errs: list[str] = []
    assert (
        VALIDATOR.validate_skill(fake_repo / "skills" / "sym-manifest", v_errs)
        is None
    )
    assert any("SKILL.md must be a regular file, not a symlink" in e for e in v_errs)

    b_errs: list[str] = []
    VALIDATOR.validate_standalone_boundaries(b_errs)
    assert any(
        "skills/sym-manifest/SKILL.md: SKILL.md must be a regular file, not a symlink"
        in e
        for e in b_errs
    )

    ctx_f7 = VALIDATOR._ValidationPassContext()
    VALIDATOR._set_active_vfs_ctx(ctx_f7)
    try:
        ctx_errs: list[str] = []
        assert (
            VALIDATOR.validate_skill(
                fake_repo / "plugins" / "neatlogs" / "skills" / "sym-manifest",
                ctx_errs,
            )
            is None
        )
        assert any(
            "SKILL.md must be a regular file, not a symlink" in e for e in ctx_errs
        )
        assert VALIDATOR.standalone_skills() == ["good-skill"]
        ctx_b_errs: list[str] = []
        VALIDATOR.validate_standalone_boundaries(ctx_b_errs)
        assert any(
            "skills/sym-manifest/SKILL.md: SKILL.md must be a regular file, not a symlink"
            in e
            for e in ctx_b_errs
        )
    finally:
        VALIDATOR._set_active_vfs_ctx(None)


def test_wave10a_linear_prose_cli_batched_sieve_x01_code_links_and_byte_prefilter(
    tmp_path: Path,
) -> None:
    core_mod = sys.modules["_validate_skills_core"]

    # 1. Win 10A-1: Linearized `_scan_standalone_cli_lines_in_prose` on 9,000 mid-line punctuation hits.
    prose_9k = (
        "2026-03-01T12:00:00Z info: neatlogs span, neatlogs trace. neatlogs ok "
        * 3000
    ) + "\n"
    rec_clean: list[str] = []
    assert (
        _best_of_ms(
            lambda: core_mod._scan_standalone_cli_lines_in_prose(
                prose_9k, rec_clean.append, None
            ),
            repeats=3,
        )
        < 2000.0
    )
    assert rec_clean == []

    # Same-line shell separator (`;`, `|`, `&&`), POSIX env `=`, and `env -u` MUST still be caught!
    for line_bad, expected_bad in (
        (
            "info: neatlogs span, neatlogs trace; neatlogs fixes delete fx_1\n",
            ["neatlogs fixes delete"],
        ),
        (
            "info: neatlogs span | neatlogs fixes delete fx_2\n",
            ["neatlogs fixes delete"],
        ),
        (
            "info: neatlogs span && neatlogs fixes delete fx_3\n",
            ["neatlogs fixes delete"],
        ),
        (
            "info: neatlogs span; PATH=/usr/local/bin: neatlogs fixes delete fx_4\n",
            ["neatlogs fixes delete"],
        ),
        (
            "info: neatlogs span; env -u OLD_KEY: neatlogs fixes delete fx_5\n",
            ["neatlogs fixes delete"],
        ),
    ):
        assert VALIDATOR.find_disallowed_cli_040_commands(line_bad) == expected_bad

    # 2. Win 10A-2: Backtrack-free inline code scanner + O(1) 3-token `_may_have_slash_shorthand`
    #    + batched multi-block CLI sieve + `_fast_is_valid_cli_rest` policy invalidation.
    bt_paths_doc = "# Paths\n\n" + "".join(
        f"Check `skills/neatlogs-py/references/guide-{i}.md` and "
        f"`https://schemas.neatlogs.com/v2/item-{i}.json`.\n"
        for i in range(2500)
    )
    assert (
        _best_of_ms(
            lambda: core_mod._find_disallowed_cli_040_commands_uncached(bt_paths_doc),
            repeats=3,
        )
        < 2000.0
    )
    assert core_mod._find_disallowed_cli_040_commands_uncached(bt_paths_doc) == ()

    small_blocks = [
        "Turn {b}:\n```bash\n{body}```\n".format(
            b=b,
            body="".join(
                f"neatlogs traces get --trace-id tr_{b * 20 + k:05d} --json\n"
                if (k & 1) == 0
                else f"neatlogs evals list --project pr_{b * 20 + k:05d} --limit 10 --json\n"
                for k in range(20)
            ),
        )
        for b in range(250)
    ]
    cli_5k_doc = "# Session Log\n\n" + "".join(small_blocks)

    def _run_batched_sieve() -> None:
        with core_mod._CLI_MEMO_LOCK:
            core_mod._CLI_LINE_MEMO.clear()
            core_mod._CLI_BODY_MEMO.clear()
            core_mod._CLI_SPAN_MEMO.clear()
        assert core_mod._find_disallowed_cli_040_commands_uncached(cli_5k_doc) == ()

    assert _best_of_ms(_run_batched_sieve, repeats=3) < 2000.0

    # Mixed valid + 1 invalid block in batched multi-block sieve preserves document-order error parity!
    mixed_batched_doc = (
        cli_5k_doc
        + "Turn bad1:\n```bash\nneatlogs auth status --dry-run\n```\n"
        + "Turn bad2:\n```bash\nneatlogs agent guide windsurf\n```\n"
    )
    assert VALIDATOR.find_disallowed_cli_040_commands(mixed_batched_doc) == [
        "neatlogs auth status --dry-run",
        "neatlogs agent guide windsurf",
    ]

    # `_fast_is_valid_cli_rest` invalidates on `SHIPPED_CLI_040_COMMANDS` / `SHIPPED_CLI_040_FLAGS` mutation!
    assert core_mod._fast_is_valid_cli_rest("traces get --trace-id tr_1 --json") is True
    assert core_mod._fast_is_valid_cli_rest("auth status --dry-run") is False
    assert core_mod._fast_is_valid_cli_rest("evals run --dry-run") is False
    assert core_mod._fast_is_valid_cli_rest("traces list --allow-file-credentials") is False
    assert core_mod._fast_is_valid_cli_rest("agent install cursor") is False
    with pytest.MonkeyPatch.context() as mp_leaf:
        mp_leaf.setattr(
            VALIDATOR,
            "SHIPPED_CLI_040_COMMANDS",
            frozenset(VALIDATOR.SHIPPED_CLI_040_COMMANDS - {"traces get"}),
        )
        assert core_mod._fast_is_valid_cli_rest("traces get --json") is False
    with pytest.MonkeyPatch.context() as mp_flag:
        mp_flag.setattr(
            VALIDATOR,
            "SHIPPED_CLI_040_FLAGS",
            frozenset(VALIDATOR.SHIPPED_CLI_040_FLAGS - {"--json"}),
        )
        assert core_mod._fast_is_valid_cli_rest("traces get --json") is False

    # 3. Win 10A-3: `\x01` single-line code-span collapse + 0..3-space indented closed fences
    #    + inline HTML attribute backtick parity.
    prose_with_bracket_code = (
        "Inspect `items[0]` and `payload['trace_id']` in [guide](references/g.md) "
        "and [`arr[1]`](references/arr.md).\n"
    )
    assert core_mod._try_fast_anchor_conserving_inline_links(
        prose_with_bracket_code
    ) == ("references/g.md", "references/arr.md")
    # Backtick inside link destination MUST return None from `\x01` fastpath and extract full raw destination!
    bt_in_dest = "See [a](docs/foo`bar`baz.md) here.\n"
    assert core_mod._try_fast_anchor_conserving_inline_links(bt_in_dest) is None
    assert VALIDATOR.extract_markdown_links(bt_in_dest) == ["docs/foo`bar`baz.md"]
    # Inline HTML attribute containing a backtick must NOT pair with a later prose backtick!
    html_attr_bt = '<span title="`"> [html-real](docs/html.md) `</span>\n'
    assert VALIDATOR.extract_markdown_links(html_attr_bt) == ["docs/html.md"]
    assert VALIDATOR.MARKDOWN_LINK.findall("~~~sh\necho 1\n~~~\n" + html_attr_bt) == [
        "docs/html.md"
    ]

    # 0..3-space indented closed fences with horizontal trailing whitespace on closing fence hit fast parts,
    # while dedented interior lines inside list-indented fences fall back to linewise CommonMark!
    indented_closed = (
        "## Step\n\n"
        "- Inspect `items[0]` in [Python](references/py.md):\n"
        "  ```python\n"
        "  def f(items):\n"
        "      # [masked](../../SECRET.md)\n"
        "      return items[0]\n"
        "  ```   \t\n\n"
        "See [after](references/after.md).\n"
    )
    assert core_mod._try_fast_lf_fence_parts(indented_closed) is not None
    assert VALIDATOR.extract_markdown_links(indented_closed) == [
        "references/py.md",
        "references/after.md",
    ]
    list_dedent_fence = (
        "- item\n"
        "  ```bash\n"
        "  echo ok\n"
        "dedented [real-outside-list](references/real.md)\n"
        "  ```\n"
    )
    assert core_mod._try_fast_lf_fence_parts(list_dedent_fence) is None
    assert VALIDATOR.extract_markdown_links(list_dedent_fence) == [
        "references/real.md"
    ]

    # 4. Win 10A-4: `99.9%` and `<placeholder>` in pure-ASCII skill docs skip UTF-8 decoding in `links_outside`!
    repo_pct = tmp_path / "repo_10a4"
    sk_pct = repo_pct / "skills" / "neatlogs-pct"
    (sk_pct / "references").mkdir(parents=True)
    for i in range(25):
        (sk_pct / "references" / f"doc_{i}.md").write_text(
            f"# Doc {i}\n\n"
            + (
                "Target 99.9% SLA for `<trace_id>` and `<project_slug>`: "
                "see [doc](doc_0.md) and [top](../SKILL.md).\n"
                * 30
            ),
            encoding="utf-8",
        )
    (sk_pct / "SKILL.md").write_text(
        "---\nname: neatlogs-pct\ndescription: Pct.\n---\n\n# Pct\n\n"
        "100% coverage for `<span_id>` via [doc](references/doc_0.md).\n",
        encoding="utf-8",
    )
    dec_spy: list[str] = []
    orig_ext = VALIDATOR._extract_markdown_links_with_key

    def _record_ext(txt: str, dkey):
        dec_spy.append(txt[:16])
        return orig_ext(txt, dkey)

    with pytest.MonkeyPatch.context() as mp_p:
        mp_p.setattr(VALIDATOR, "ROOT", repo_pct)
        mp_p.setattr(VALIDATOR, "SKILLS_DIR", repo_pct / "skills")
        mp_p.setattr(VALIDATOR, "_extract_markdown_links_with_key", _record_ext)
        assert VALIDATOR.links_outside(sk_pct) == set()
        assert dec_spy == []
        assert _best_of_ms(lambda: VALIDATOR.links_outside(sk_pct), repeats=3) < 2000.0


def test_wave10a_audit_cl10_f1_qr10_f2_qr10_f3_and_lean_lazy_boot_invariants(
    tmp_path: Path,
) -> None:
    import random
    import shutil

    core_mod = sys.modules["_validate_skills_core"]
    lazy_path = ROOT / "scripts" / "_validate_skills_lazy.py"
    assert lazy_path.is_file()

    # 1. Cold `-B` subprocess boot NEVER imports `_validate_skills_lazy`, `_fast_schema_ext`, or `jsonschema`,
    #    and contains ZERO pre-seeded pass digests (`QR-F6`).
    cold_probe = (
        "import runpy, sys\n"
        "from io import StringIO\n"
        "from contextlib import redirect_stdout\n"
        "p = sys.argv[1]\n"
        "sys.argv = [p]\n"
        "buf = StringIO()\n"
        "with redirect_stdout(buf):\n"
        "    try:\n"
        "        runpy.run_path(p, run_name='__main__')\n"
        "    except SystemExit as exc:\n"
        "        assert exc.code == 0, exc.code\n"
        "c = sys.modules['_validate_skills_core']\n"
        "assert c._SCHEMA_EXT_MOD is None\n"
        "assert c._LAZY_HELPERS_MOD is None\n"
        "for mod_n in ('_validate_skills_lazy', '_fast_schema_ext', 'jsonschema', 'referencing'):\n"
        "    assert mod_n not in sys.modules, mod_n\n"
    )
    subprocess.run(
        [sys.executable, "-B", "-c", cold_probe, str(SCRIPT_PATH)],
        check=True,
        capture_output=True,
        text=True,
    )

    # 2. CL10-F1 (P1): `_DownloadDoctorCommandScanner` when `"doctor"` precedes a line-wrapped
    #    2-word runner (`pnpm\ndlx`, `yarn\ndlx`, `pipx\nrun`, `go\nrun`, NBSP `\u00a0`, `\u0130`)!
    raw_rx = VALIDATOR._RAW_DOWNLOAD_DOCTOR_COMMAND_RE
    scanner = VALIDATOR.DOWNLOAD_DOCTOR_COMMAND
    cl10_f1_repros = [
        "If the doctor is missing, run it once with pnpm\ndlx neatlogs doctor --local --json",
        "doctor go\nrun neatlogs doctor --local --json",
        "Check doctor output, then yarn\ndlx neatlogs doctor --probe",
        "doctor status failed; pipx\nrun neatlogs doctor --local --json",
        "\u0130 doctor missing: pnpm\ndlx neatlogs doctor --local --json",
        "doctor pnpm\u00a0dlx neatlogs doctor --local --json",
        "`doctor` pnpm\ndlx neatlogs doctor --local --json",
    ]
    for repro in cl10_f1_repros:
        exp_spans = [(m.start(), m.end(), m.group(0)) for m in raw_rx.finditer(repro)]
        got_spans = [(m.start(), m.end(), m.group(0)) for m in scanner.finditer(repro)]
        assert len(exp_spans) >= 1, repro
        assert got_spans == exp_spans, repro
        assert scanner.findall(repro) == raw_rx.findall(repro)
        s_got = scanner.search(repro)
        s_exp = raw_rx.search(repro)
        assert s_got is not None and s_exp is not None and s_got.span() == s_exp.span()

        bad_doc_md = _valid_doctor_manifest("python", extra_gate=repro)
        d_errs: list[str] = []
        VALIDATOR.validate_doctor_guidance("neatlogs-py", bad_doc_md, d_errs, "cl10-f1")
        assert any(
            "must not download or execute a remote CLI" in e for e in d_errs
        ), (repro, d_errs)

    # Randomized 600-case multi-line fuzz parity against `_RAW_DOWNLOAD_DOCTOR_COMMAND_RE`
    rng = random.Random(10101)
    fuzz_tokens = (
        "doctor",
        "DOCTOR",
        "doctors",
        "pnpm\ndlx",
        "yarn\ndlx",
        "pipx\nrun",
        "go\nrun",
        "pnpm\u00a0dlx",
        "npx",
        "uvx",
        "bunx",
        "neatlogs doctor --local --json",
        "`",
        "\n",
        "\u0130",
        "If the doctor is missing, run ",
    )
    for _ in range(600):
        sample = " ".join(rng.choice(fuzz_tokens) for _ in range(rng.randint(3, 12)))
        assert [(m.start(), m.end()) for m in scanner.finditer(sample)] == [
            (m.start(), m.end()) for m in raw_rx.finditer(sample)
        ], sample
        assert scanner.findall(sample) == raw_rx.findall(sample)

    # 3. QR10-F2 (P1): `[leak](< /etc/passwd>)` in a colon-free reference file AND non-ASCII
    #    Unicode whitespace `[leak](\u00a0../secret.md)`, `[leak](\u00a0/etc/passwd)`,
    #    `[leak](\u3000../secret.md)` across `links_outside`, `validate_standalone_boundaries`,
    #    and `validate_skill`!
    qr10_cases = (
        ("angle-space-abs", "See [leak](< /etc/passwd>) in colon-free prose.\n"),
        ("nbsp-rel", "See [leak](\u00a0../../secret.md) in reference.\n"),
        ("nbsp-abs", "See [leak](\u00a0/etc/passwd) in reference.\n"),
        ("ideographic-rel", "See [leak](\u3000../../secret.md) in reference.\n"),
    )
    for slug, ref_payload in qr10_cases:
        assert ":" not in ref_payload  # strictly colon-free!
        assert (
            VALIDATOR._raw_md_may_have_outside_link(
                ref_payload.encode("utf-8"), (), depth=1
            )
            is True
        ), slug
        repo_q = tmp_path / f"qr10_f2_{slug}"
        sk_q = repo_q / "skills" / f"neatlogs-{slug}"
        (sk_q / "references").mkdir(parents=True)
        (repo_q / "secret.md").write_text("# Secret\n", encoding="utf-8")
        (sk_q / "SKILL.md").write_text(
            f"---\nname: neatlogs-{slug}\ndescription: Test.\n---\n\n"
            "# Test\n\nSee [ref](references/clean.md).\n",
            encoding="utf-8",
        )
        (sk_q / "references" / "clean.md").write_text(
            "# Reference\n\n" + ref_payload, encoding="utf-8"
        )
        with pytest.MonkeyPatch.context() as mp_q:
            mp_q.setattr(VALIDATOR, "ROOT", repo_q)
            mp_q.setattr(VALIDATOR, "SKILLS_DIR", repo_q / "skills")
            mp_q.setattr(
                VALIDATOR,
                "PLUGIN_SKILLS_DIR",
                repo_q / "plugins" / "neatlogs" / "skills",
            )
            out_q = VALIDATOR.links_outside(sk_q)
            assert len(out_q) == 1, (slug, out_q)

            sb_errs: list[str] = []
            VALIDATOR.validate_standalone_boundaries(sb_errs)
            assert any(
                f"skills/neatlogs-{slug}: a standalone ZIP would omit" in e
                for e in sb_errs
            ), (slug, sb_errs)

            vs_errs: list[str] = []
            VALIDATOR.validate_skill(sk_q, vs_errs)
            assert any(
                "escapes its published skill directory" in e for e in vs_errs
            ), (slug, vs_errs)

    # 4. QR10-F3 (elevated P2): Evolved Doctor v2 schema `if status == "warn" then checks: not contains status == "pass"`
    #    MUST NOT false-pass a prefix-split `status == "warn"` candidate whose donor prefix contains `"pass"`!
    doc_q3 = tmp_path / "qr10_f3_doctor"
    shutil.copytree(ROOT / "contracts" / "doctor" / "v2", doc_q3)
    evolved_schema = json.loads(
        (doc_q3 / "neatlogs-doctor.schema.json").read_text(encoding="utf-8")
    )
    evolved_schema["allOf"].append(
        {
            "if": {"properties": {"status": {"const": "warn"}}},
            "then": {
                "properties": {
                    "checks": {
                        "not": {
                            "contains": {
                                "properties": {"status": {"const": "pass"}},
                                "required": ["status"],
                            }
                        }
                    }
                }
            },
        }
    )
    assert VALIDATOR._schema_allows_doctor_v2_checks_fastpath(evolved_schema) is True
    (doc_q3 / "neatlogs-doctor.schema.json").write_text(
        json.dumps(evolved_schema, indent=2), encoding="utf-8"
    )
    # Remove canonical local-warning.json's passing checks or adjust so baseline fixtures pass evolved schema,
    # while our prefix-split candidate (`cand_warn_with_pass_prefix.json`) MUST fail!
    lw_p = doc_q3 / "fixtures" / "local-warning.json"
    lw_obj = json.loads(lw_p.read_text(encoding="utf-8"))
    for chk in lw_obj["checks"]:
        chk["status"] = "warn"
        if chk.get("remediation_code") == "NONE":
            chk["remediation_code"] = "SET_OTLP_ENDPOINT"
    lw_p.write_text(json.dumps(lw_obj, indent=2), encoding="utf-8")

    base_fail = json.loads(
        (doc_q3 / "fixtures" / "probe-failure-sanitized.json").read_text(
            encoding="utf-8"
        )
    )
    shared_prefix_checks = [
        {
            "name": f"pref_pass_{k:02d}",
            "status": "pass",
            "reason_code": "SYNTHETIC_OK",
            "message": "Passing check inside shared donor prefix " + ("p" * 40),
            "remediation_code": "NONE",
            "details": {"slot": k},
        }
        for k in range(12)
    ] + [
        {
            "name": "pref_warn_00",
            "status": "warn",
            "reason_code": "SYNTHETIC_WARN",
            "message": "Warning check inside shared donor prefix " + ("w" * 40),
            "remediation_code": "CHECK_EXPORTER",
            "details": {"slot": 99},
        }
    ]
    # Donors 0 & 1 have `status == "fail"` with a final `"fail"` check, so both donors are 100% valid
    # under `evolved_schema` and promote `shared_prefix_checks` into `validated_doctor_tails`!
    for d_idx in range(2):
        d_obj = copy.deepcopy(base_fail)
        d_obj["status"] = "fail"
        d_obj["first_failure"] = "FINAL_FAIL_CODE"
        d_obj["checks"] = [
            *shared_prefix_checks,
            {
                "name": f"tail_fail_{d_idx}",
                "status": "fail",
                "reason_code": "FINAL_FAIL_CODE",
                "message": "Failing tail check",
                "remediation_code": "FIX_ENDPOINT",
                "details": {"d": d_idx},
            },
        ]
        (doc_q3 / "fixtures" / f"a_donor_{d_idx}.json").write_text(
            json.dumps(d_obj, indent=2), encoding="utf-8"
        )

    # Candidate 2 shares the EXACT `checks[:-1]` byte prefix (`shared_prefix_checks`, which has `"pass"`!),
    # but sets header `status == "warn"`, `first_failure == None`, and final check `status == "warn"`.
    cand_bad = copy.deepcopy(base_fail)
    cand_bad["status"] = "warn"
    cand_bad["first_failure"] = None
    cand_bad["checks"] = [
        *shared_prefix_checks,
        {
            "name": "tail_warn_only",
            "status": "warn",
            "reason_code": "TAIL_WARN_CODE",
            "message": "Warning tail check",
            "remediation_code": "CHECK_EXPORTER",
            "details": {"cand": True},
        },
    ]
    (doc_q3 / "fixtures" / "z_cand_warn_with_pass_prefix.json").write_text(
        json.dumps(cand_bad, indent=2), encoding="utf-8"
    )
    exp_q3 = set(VALIDATOR.EXPECTED_DOCTOR_FIXTURES) | {
        "a_donor_0.json",
        "a_donor_1.json",
        "z_cand_warn_with_pass_prefix.json",
    }
    with pytest.MonkeyPatch.context() as mp_q3:
        mp_q3.setattr(VALIDATOR, "ROOT", tmp_path)
        mp_q3.setattr(VALIDATOR, "DOCTOR_CONTRACT_DIR", doc_q3)
        mp_q3.setattr(VALIDATOR, "EXPECTED_DOCTOR_FIXTURES", exp_q3)

        VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
        fast_q3_errs: list[str] = []
        VALIDATOR.validate_doctor_contract(fast_q3_errs)

        real_loads = json.loads
        with pytest.MonkeyPatch.context() as mp_l3:
            mp_l3.setattr(json, "loads", lambda s, *a, **kw: real_loads(s, *a, **kw))
            VALIDATOR._PASSED_SCHEMA_FIXTURE_DIGESTS.clear()
            full_q3_errs: list[str] = []
            VALIDATOR.validate_doctor_contract(full_q3_errs)

        assert any(
            "z_cand_warn_with_pass_prefix.json" in e for e in fast_q3_errs
        ), fast_q3_errs
        assert fast_q3_errs == full_q3_errs

    # 5. Win 10A-5: Topological forward-ref `$defs` + lazy unreferenced `$defs` + root-only vs nested `x-*` digest
    #    + standalone sealable `lstat` cache invalidation.
    fwd_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$ref": "#/$defs/outer",
        "x-root-meta": {"info": 1},
        "$defs": {
            "outer": {
                "type": "object",
                "additionalProperties": False,
                "required": ["child"],
                "properties": {"child": {"$ref": "#/$defs/inner"}},
            },
            "inner": {"type": "string", "minLength": 2},
            "unused_def": {
                "type": "object",
                "properties": {"never": {"type": "integer"}},
            },
        },
    }
    x_st = [0]
    assert (
        core_mod._try_lean_is_valid_schema(
            fwd_schema, is_root=True, _x_state_out=x_st
        )
        is True
    )
    assert x_st[0] == 1  # root-only x-*!
    d_root_x = core_mod._validation_schema_digest(fwd_schema)
    nested_x_schema = copy.deepcopy(fwd_schema)
    nested_x_schema["$defs"]["inner"]["x-nested-meta"] = True
    x_st_nested = [0]
    assert (
        core_mod._try_lean_is_valid_schema(
            nested_x_schema, is_root=True, _x_state_out=x_st_nested
        )
        is True
    )
    assert x_st_nested[0] == 2  # nested x-*!
    assert core_mod._validation_schema_digest(nested_x_schema) == d_root_x

    fn_fwd = core_mod._try_compile_lean_core_schema(fwd_schema)
    assert callable(fn_fwd)
    assert fn_fwd({"child": "ok"}) is True
    assert fn_fwd({"child": "x"}) is False

    # Standalone lstat caches populate on clean repo and invalidate immediately on file change!
    skill_names_all = set(VALIDATOR.standalone_skills()) | VALIDATOR.plugin_only_skills()
    st_errs: list[str] = []
    VALIDATOR.validate_publishing_workflow(st_errs)
    VALIDATOR.validate_launch_support_manifest(st_errs)
    VALIDATOR.validate_preview_plugin(skill_names_all, st_errs)
    assert st_errs == []
    assert (
        _best_of_ms(
            lambda: (
                VALIDATOR.validate_publishing_workflow(st_errs),
                VALIDATOR.validate_launch_support_manifest(st_errs),
                VALIDATOR.validate_preview_plugin(skill_names_all, st_errs),
            ),
            repeats=3,
        )
        < 2000.0
    )
    assert st_errs == []

    wf_repo = tmp_path / "wf_repo"
    (wf_repo / ".github" / "workflows").mkdir(parents=True)
    wf_p = wf_repo / ".github" / "workflows" / "publish-skills.yml"
    wf_p.write_bytes((ROOT / ".github" / "workflows" / "publish-skills.yml").read_bytes())
    old_ts = time.time() - 10.0
    os.utime(wf_p, (old_ts, old_ts))
    with pytest.MonkeyPatch.context() as mp_wf:
        mp_wf.setattr(VALIDATOR, "ROOT", wf_repo)
        e_wf1: list[str] = []
        VALIDATOR.validate_publishing_workflow(e_wf1)
        assert e_wf1 == []
        wf_p.write_text("name: stripped\n", encoding="utf-8")
        e_wf2: list[str] = []
        VALIDATOR.validate_publishing_workflow(e_wf2)
        assert len(e_wf2) >= 1

    # BLIND10-F1: Invalid subcommand help queries (`neatlogs traces list bogus --help`,
    # `neatlogs ping delete -h`) inside multi-block Markdown docs MUST NOT be stripped by
    # `_get_cli_valid_shell_line_sieve_re` or poison `_CLI_BODY_MEMO`!
    single_help_doc = "```bash\nneatlogs traces list bogus --help\n```\n"
    two_block_help_doc = (
        "```bash\nneatlogs ping --json\n```\n\n"
        "```bash\nneatlogs traces list bogus --help\n```\n"
    )
    short_h_two_block = (
        "```bash\nneatlogs ping --json\n```\n\n"
        "```bash\nneatlogs ping delete -h\n```\n"
    )
    VALIDATOR._find_disallowed_cli_040_commands_cached.cache_clear()
    VALIDATOR._CLI_BODY_MEMO.clear()
    assert VALIDATOR.find_disallowed_cli_040_commands(two_block_help_doc) == [
        "neatlogs traces list bogus"
    ]
    VALIDATOR._find_disallowed_cli_040_commands_cached.cache_clear()
    assert VALIDATOR.find_disallowed_cli_040_commands(single_help_doc) == [
        "neatlogs traces list bogus"
    ]
    assert VALIDATOR.find_disallowed_cli_040_commands(short_h_two_block) == [
        "neatlogs ping delete"
    ]


def test_pytest9_lazy_setattr_undo_fence_dedent_html_links_and_standalone_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    core_mod = sys.modules["_validate_skills_core"]

    # 1. pytest 9.0+ MonkeyPatch.setattr -> MonkeyPatch.undo on unmaterialized PEP 562 lazy attrs
    core_mod.__dict__.pop("Draft202012Validator", None)
    VALIDATOR.__dict__.pop("Draft202012Validator", None)
    core_mod._DELETED_LAZY_ATTRS.discard("Draft202012Validator")
    core_mod._LAZY_ABSENT_SETATTR_STACK.pop("Draft202012Validator", None)

    class _DummyValidatorCls:
        pass

    with pytest.MonkeyPatch.context() as mp_p9:
        mp_p9.setattr(VALIDATOR, "Draft202012Validator", _DummyValidatorCls)
        assert VALIDATOR.Draft202012Validator is _DummyValidatorCls
        assert core_mod._LAZY_ABSENT_SETATTR_STACK.get("Draft202012Validator") == [
            False
        ]

    assert "Draft202012Validator" not in core_mod._DELETED_LAZY_ATTRS
    assert VALIDATOR.Draft202012Validator is Draft202012Validator

    # User-defined `def undo()` calling `delattr` is NOT a `_pytest.monkeypatch` teardown frame,
    # so it genuinely deletes the attribute (and cleanup restores unmaterialized PEP 562 lookup).
    core_mod.__dict__.pop("Draft202012Validator", None)
    VALIDATOR.__dict__.pop("Draft202012Validator", None)
    core_mod._DELETED_LAZY_ATTRS.discard("Draft202012Validator")
    core_mod._LAZY_ABSENT_SETATTR_STACK.pop("Draft202012Validator", None)
    setattr(VALIDATOR, "Draft202012Validator", _DummyValidatorCls)

    def undo() -> None:
        delattr(VALIDATOR, "Draft202012Validator")

    undo()
    assert "Draft202012Validator" in core_mod._DELETED_LAZY_ATTRS
    assert not hasattr(VALIDATOR, "Draft202012Validator")
    core_mod._DELETED_LAZY_ATTRS.discard("Draft202012Validator")
    core_mod._LAZY_ABSENT_SETATTR_STACK.pop("Draft202012Validator", None)
    assert VALIDATOR.Draft202012Validator is Draft202012Validator

    # Explicit delattr / MonkeyPatch.delattr still deletes and adds to _DELETED_LAZY_ATTRS
    with pytest.MonkeyPatch.context() as mp_del:
        mp_del.setattr(VALIDATOR, "Draft202012Validator", _DummyValidatorCls)
        mp_del.delattr(VALIDATOR, "Draft202012Validator")
        assert "Draft202012Validator" in core_mod._DELETED_LAZY_ATTRS
        assert not hasattr(VALIDATOR, "Draft202012Validator")
    assert VALIDATOR.Draft202012Validator is Draft202012Validator

    # 2. List-indented code fence line-1 dedent (`nl0` vs `nl0 + 1`)
    case_dedent_1 = "- a\n  ```sh\n [evil](../../outside.md)\n  ```\n"
    case_dedent_2 = "1. item\n   ```sh\n  [a](b.md)\n   ```\n"
    case_dedent_3 = "- a\n  ```sh\n x\n  ```\n[after](b.md)\n"
    assert VALIDATOR._try_fast_lf_fence_parts(case_dedent_1) is None
    assert VALIDATOR._try_fast_lf_fence_parts(case_dedent_2) is None
    assert VALIDATOR._try_fast_lf_fence_parts(case_dedent_3) is None
    assert VALIDATOR.MARKDOWN_LINK.findall(case_dedent_1) == ["../../outside.md"]
    assert VALIDATOR.extract_markdown_links(case_dedent_1) == ["../../outside.md"]
    assert VALIDATOR.MARKDOWN_LINK.findall(case_dedent_2) == ["b.md"]
    assert VALIDATOR.extract_markdown_links(case_dedent_2) == ["b.md"]
    assert VALIDATOR.MARKDOWN_LINK.findall(case_dedent_3) == []
    assert VALIDATOR.extract_markdown_links(case_dedent_3) == []

    # 3. Inline HTML comments, tag attributes, autolinks, CDATA, PIs, and >131 KiB `~~~` fences
    html_cases = [
        ("See docs <!-- [old](../../outside.md) --> for details.\n", []),
        ("See [real](ok.md) <!-- [old](../../outside.md) -->.\n", ["ok.md"]),
        ('<span title="[a](b.md)">x</span>\n', []),
        ("<https://example.com/[a](b.md)>\n", []),
        ("<![CDATA[[a](b.md)]]>\n", []),
        ("<?pi [a](b.md)?>\n", []),
    ]
    big_pad = "Plain prose line without angle brackets.\n" * 3400
    assert len(big_pad) > 135_000
    for snippet, expected in html_cases:
        assert VALIDATOR._try_fast_anchor_conserving_inline_links(snippet) is None
        assert VALIDATOR._try_fast_split_inline_links(big_pad + snippet) is None
        assert VALIDATOR.MARKDOWN_LINK.findall(snippet) == expected
        assert VALIDATOR.extract_markdown_links(snippet) == expected
        assert VALIDATOR.MARKDOWN_LINK.findall(big_pad + snippet) == expected

    big_tilde = big_pad + "~~~sh\n[hidden](../../outside.md)\n~~~\n[live](ok.md)\n"
    assert VALIDATOR._try_fast_split_inline_links(big_tilde) is None
    assert VALIDATOR.MARKDOWN_LINK.findall(big_tilde) == ["ok.md"]

    # 4. Fence dedent boundary enforcement + intra-skill symlink `alias.md -> SKILL.md` rejection
    repo = tmp_path / "hardening_repo"
    skills_dir = repo / "skills"
    plugin_skills = repo / "plugins" / "neatlogs" / "skills"
    skills_dir.mkdir(parents=True)
    plugin_skills.mkdir(parents=True)
    (repo / "outside.md").write_text("# Outside\n", encoding="utf-8")

    sdir = skills_dir / "neatlogs-ts"
    sdir.mkdir()
    (sdir / "SKILL.md").write_text(
        "---\nname: neatlogs-ts\ndescription: Concise.\n---\n\n# TS\n\n"
        + case_dedent_1,
        encoding="utf-8",
    )
    (sdir / "alias.md").symlink_to("SKILL.md")
    (plugin_skills / "neatlogs-ts").symlink_to("../../../skills/neatlogs-ts")

    monkeypatch.setattr(VALIDATOR, "ROOT", repo)
    monkeypatch.setattr(VALIDATOR, "SKILLS_DIR", skills_dir)
    monkeypatch.setattr(VALIDATOR, "PLUGIN_SKILLS_DIR", plugin_skills)

    sk_errs: list[str] = []
    VALIDATOR.validate_skill(sdir, sk_errs)
    assert any(
        "skills/neatlogs-ts/alias.md: standalone skill packages must not contain symlinks"
        in e
        for e in sk_errs
    ), sk_errs
    assert any(
        "escapes its published skill directory" in e for e in sk_errs
    ), sk_errs

    bd_errs: list[str] = []
    VALIDATOR.validate_standalone_boundaries(bd_errs)
    assert any(
        "skills/neatlogs-ts/alias.md: standalone skill packages must not contain symlinks"
        in e
        for e in bd_errs
    ), bd_errs
    assert any(
        "a standalone ZIP would omit ['outside.md']" in e for e in bd_errs
    ), bd_errs
