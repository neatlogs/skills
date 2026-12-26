from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import re
import stat
import sys
from collections import Counter, OrderedDict, namedtuple
from pathlib import Path
from urllib.parse import unquote

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from conftest import load_validator  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
MANIFEST_V1_PATH = ROOT / "evals" / "manifest.v1.json"
MANIFEST_PATH = ROOT / "evals" / "manifest.v2.json"
EVALS_README_PATH = ROOT / "evals" / "README.md"
SKILLS_DIR = ROOT / "skills"
SHARED_DIR = ROOT / "shared"

# Hardcoded immutable SHA-256 digests so manifest edits cannot self-certify.
EXPECTED_MANIFEST_V1_SHA256 = (
    "f8a917f3f948297604331b7a7733a6d88fb5c508c9e17da754ca2f3ca157ad91"
)
EXPECTED_MANIFEST_V2_SHA256 = (
    "b43dd726c9af9d86989377178d90a5a020f0ca7d3470f45fcff798588b5553b7"
)
EXPECTED_MANIFEST_V2_SCENARIO_SET_SHA256 = (
    "0185ffcfe865bd09b575f9dc0bb4e8306f8c11fcec79ab6b3da89ab1052bd867"
)

# Share canonical validator patterns via sys.modules["validate_skills"].
VALIDATOR = load_validator()

# Offline deterministic token-budget limits and markdown cache threshold.
MAX_SHARED_TOKENS = 1200
MAX_MODULAR_SKILL_TOKENS = 1800
MAX_COMBINED_SKILL_REF_TOKENS = 3500
_MAX_CACHED_MARKDOWN_CHARS = 65_536
_CACHE_MAXSIZE = 512
_CacheInfo = namedtuple("CacheInfo", ("hits", "misses", "maxsize", "currsize"))

# Programmatic hygiene rule regexes (stdlib only, zero network).
WORD_PUNCT_RE = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")
_ASCII_WS_BYTES = frozenset(b"\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f ")
_ASCII_WORD_BYTES = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
)
# Non-\x80 final continuation bytes of non-ASCII UTF-8 whitespace:
# U+0085 (\xc2\x85), U+00A0 (\xc2\xa0), U+2001..U+200A (\xe2\x80[\x81-\x8a]),
# U+2028 (\xe2\x80\xa8), U+2029 (\xe2\x80\xa9), U+202F (\xe2\x80\xaf), U+205F (\xe2\x81\x9f).
# Excluding \x80 avoids false triggers on common punctuation like em-dash '—' (\xe2\x80\x94);
# the three \x80-ending whitespace codepoints (\u1680, \u2000, \u3000) use C memmem checks.
_WS_NON80_CONT_BYTES = frozenset(
    b"\x81\x82\x83\x84\x85\x86\x87\x88\x89\x8a\x9f\xa0\xa8\xa9\xaf"
)
# In valid UTF-8, continuation bytes (0x80..0xBF) only ever follow a lead byte
# (0xC0..0xFF -> '!') or another continuation byte, never an ASCII word byte ('w').
# Mapping safe continuation bytes to '.' avoids `delete=` buffer compaction in C.
_UTF8_FAST_TRANSLATE = bytes(
    ord("w")
    if b in _ASCII_WORD_BYTES
    else (
        ord(" ")
        if b in _ASCII_WS_BYTES
        else (
            ord("?")
            if b in _WS_NON80_CONT_BYTES
            else (ord(".") if 0x80 <= b < 0xC0 else ord("!"))
        )
    )
    for b in range(256)
)
_UTF8_TOKEN_TRANSLATE = bytes(
    ord("w")
    if b in _ASCII_WORD_BYTES
    else (
        ord(" ")
        if b in _ASCII_WS_BYTES
        else (ord(".") if 0x80 <= b < 0xC0 else ord("!"))
    )
    for b in range(256)
)
_NON_ASCII_UTF8_WS_RE = re.compile(
    b"\xc2[\x85\xa0]|\xe1\x9a\x80|\xe2\x80[\x80-\x8a\xa8\xa9\xaf]|\xe2\x81\x9f|\xe3\x80\x80"
)
RAW_PROMPT_SESSION_NAME_RE = re.compile(
    r"""(?:"""
    r"""(?:["']neatlogs\.session\.name["']\s*[,:=]\s*|session_name\s*=\s*|sessionName\s*[:=]\s*)"""
    r"""(?:"""
    r"""(?:(?:req|request|event|msg|message|input|turn|payload)\.)?"""
    r"""(?:raw_?)?(?:user_?)?(?:prompt|message|query|input)\b"""
    r"""|f["'][^"'\n]*\{[^}\n]*(?:prompt|user_?message|raw_?input|user_?query)[^}\n]*\}"""
    r""")"""
    r"""|\b(?:[A-Za-z_][A-Za-z0-9_]*\.)?(?:raw_?|user_?)?prompt\??\.(?:slice|substring|substr)\s*\("""
    r""")""",
    re.IGNORECASE,
)
# Assignment-only branch of RAW_PROMPT_SESSION_NAME_RE, run on candidate lines
# once the literal pre-guard proves the prompt.slice/substring/substr branch cannot match.
_RAW_PROMPT_SESSION_ASSIGN_RE = re.compile(
    r"""(?:["']neatlogs\.session\.name["']\s*[,:=]\s*|session_name\s*=\s*|sessionName\s*[:=]\s*)"""
    r"""(?:"""
    r"""(?:(?:req|request|event|msg|message|input|turn|payload)\.)?"""
    r"""(?:raw_?)?(?:user_?)?(?:prompt|message|query|input)\b"""
    r"""|f["'][^"'\n]*\{[^}\n]*(?:prompt|user_?message|raw_?input|user_?query)[^}\n]*\}"""
    r""")""",
    re.IGNORECASE,
)
_SESSION_ASSIGN_NEEDLES = ("on.name", "on_name", "onname")
NLI_KEY_IN_CLI_RE = re.compile(
    r"""(?:(?:export[ \t]+)?["']?NEATLOGS_TOKEN["']?\s*[:=]\s*["']?nli_[A-Za-z0-9_-]+|"""
    r"""(?:\bneatlogs(?:-cli)?\b|"\$\{BASE\[@\]\}"|\$\{BASE\[@\]\}|\$BASE)[^\n]*\bnli_[A-Za-z0-9_-]+)""",
)
_NLI_TOKEN_ASSIGN_RE = re.compile(
    r"""(?:export[ \t]+)?["']?NEATLOGS_TOKEN["']?\s*[:=]\s*["']?nli_[A-Za-z0-9_-]+"""
)
_NLI_CLI_PREFIX_RE = re.compile(
    r"""(?:\bneatlogs(?:-cli)?\b|"\$\{BASE\[@\]\}"|\$\{BASE\[@\]\}|\$BASE)"""
)
_NLI_WORD_TOKEN_RE = re.compile(r"\bnli_[A-Za-z0-9_-]+")
_NLI_TOKEN_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
)
_FOLDED_BACKSLASH_NEWLINE_RE = re.compile(r"\\\r?\n[ \t]*")
ROOT_TRACE_WORKFLOW_PAIR_RE = re.compile(
    r"""(?:neatlogs\.trace|trace\s*\(\s*\{?\s*(?:name\s*:\s*)?|StartSpan\s*\(\s*[^,()\n]{1,120},\s*)"""
    r"""(["'])([^"'\n]{2,80})\1[\s\S]{0,240}?"""
    r"""["']neatlogs\.workflow\.name["']\s*[,:=]\s*(["'])\2\3""",
)
FIXED_GENERIC_ROOT_RE = re.compile(
    r"""(?:neatlogs\.trace\s*\(\s*(["'])(?:turn|chat|chat_turn|chat_request|run)\1|"""
    r"""trace\s*\(\s*\{\s*name\s*:\s*(["'])(?:turn|chat|chat_turn|chat_request|run)\2|"""
    r"""StartSpan\s*\(\s*[^,()\n]{1,120},\s*(["'])(?:turn|chat|chat_turn|chat_request|run)\3)""",
    re.IGNORECASE,
)
ESCAPING_LINK_RE = re.compile(
    r"\[(?:\[[^\[\]\r\n]*\]|[^\[\]\r\n])*\]\(([^\r\n()]*\.\./[^\r\n()]*)\)"
)
ESCAPING_REF_LINK_RE = re.compile(
    r"(?m)^[ \t]{0,3}\[(?!\^)[^\[\]\r\n]+\]:[ \t]*<?([^\s>]*\.\./[^\s>]*)>?"
)
_INLINE_BACKTICK_REF_RE = re.compile(r"`(references/[A-Za-z0-9._/-]+\.md)`")

ALL_HYGIENE_RULES = frozenset(
    {
        "raw_prompt_session_title",
        "forbidden_sdk_identifier",
        "cli_api_key_flag",
        "nli_ingest_key_in_cli",
        "root_equals_workflow",
        "fixed_generic_root_title",
        "escaping_markdown_link",
        "multiline_yaml_description",
        "disallowed_cli_040_command",
    }
)


def load_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def compute_scenario_set_sha256(manifest: dict) -> str:
    canonical = json.dumps(
        {"dev": manifest["dev"], "test": manifest["test"]},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _count_word_punct_from_utf8(utf8: bytes, is_ascii: bool) -> int:
    """Count WORD_PUNCT_RE matches in C without allocating per-token Python strings."""
    if is_ascii:
        collapsed = utf8.translate(_UTF8_TOKEN_TRANSLATE)
    else:
        collapsed = utf8.translate(_UTF8_FAST_TRANSLATE)
        if (
            b"?" in collapsed
            or b"\xe2\x80\x80" in utf8
            or b"\xe3\x80\x80" in utf8
            or b"\xe1\x9a\x80" in utf8
        ):
            cleaned = _NON_ASCII_UTF8_WS_RE.sub(b" ", utf8)
            collapsed = cleaned.translate(_UTF8_TOKEN_TRANSLATE)
    return (
        collapsed.count(b"!")
        + collapsed.count(b"w ")
        + collapsed.count(b"w!")
        + (1 if collapsed.endswith(b"w") else 0)
    )


def estimate_tokens(text: str) -> int:
    """Deterministic offline BPE-aligned upper-bound token estimator.

    Combines UTF-8 byte density (ceil(utf8_bytes / 3.8)) with word+punctuation
    token count so dense Markdown tables and CLI flags cannot hide under a
    bytes-only heuristic.
    """
    utf8 = text.encode("utf-8")
    by_bytes = math.ceil(len(utf8) / 3.8)
    by_word_punct = _count_word_punct_from_utf8(utf8, text.isascii())
    return max(by_bytes, by_word_punct)


class _TokenStatsDigestCache:
    """Bounded digest-keyed LRU cache for _token_stats_for_text with >64 KiB bypass."""

    def __init__(self, maxsize: int = _CACHE_MAXSIZE) -> None:
        self._maxsize = maxsize
        self._data: OrderedDict[tuple[int, bytes], tuple[int, int]] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def __call__(self, text: str) -> tuple[int, int]:
        char_len = len(text)
        utf8 = text.encode("utf-8")
        if char_len > _MAX_CACHED_MARKDOWN_CHARS:
            self._misses += 1
            return len(utf8), _count_word_punct_from_utf8(utf8, text.isascii())
        key = (char_len, hashlib.blake2b(utf8, digest_size=16).digest())
        cached = self._data.get(key)
        if cached is not None:
            self._hits += 1
            self._data.move_to_end(key)
            return cached
        self._misses += 1
        val = (len(utf8), _count_word_punct_from_utf8(utf8, text.isascii()))
        self._data[key] = val
        if len(self._data) > self._maxsize:
            self._data.popitem(last=False)
        return val

    def cache_info(self) -> _CacheInfo:
        return _CacheInfo(self._hits, self._misses, self._maxsize, len(self._data))

    def cache_clear(self) -> None:
        self._data.clear()
        self._hits = 0
        self._misses = 0


_token_stats_for_text = _TokenStatsDigestCache(maxsize=_CACHE_MAXSIZE)


def _tokens_from_stats(stats: tuple[int, int]) -> int:
    return max(math.ceil(stats[0] / 3.8), stats[1])


def _combined_tokens_with_newline(
    stats_a: tuple[int, int], stats_b: tuple[int, int]
) -> int:
    """Exact token estimate for `a + "\\n" + b` without allocating or re-scanning."""
    return max(
        math.ceil((stats_a[0] + 1 + stats_b[0]) / 3.8),
        stats_a[1] + stats_b[1],
    )


def _has_multiline_yaml_description(text: str) -> bool:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    in_description = False
    for line in lines[1:]:
        if line.strip() == "---":
            return False
        if in_description:
            if not line.strip():
                continue
            if line[:1].isspace():
                return True
            in_description = False
        match = re.match(r"^description:\s*(.*)$", line)
        if match:
            raw_value = match.group(1).strip()
            if not raw_value or VALIDATOR.YAML_BLOCK_SCALAR_HEADER.fullmatch(raw_value):
                return True
            in_description = True
    return False


def _search_raw_prompt_session_name(text: str) -> re.Match[str] | None:
    """Exact literal pre-guard in front of RAW_PROMPT_SESSION_NAME_RE.

    Substrings avoid 'i' so lower/casefold matches Python re.IGNORECASE across
    all 1,114,112 Unicode codepoints (including U+017F long-s via casefold).
    Both branches ('name' and 'prompt') require ASCII 'm'/'M' (the only two
    Unicode codepoints whose lower/casefold contains 'm').
    """
    if "m" not in text and "M" not in text:
        return None
    cf = text.lower() if "\u017f" not in text else text.casefold()
    if len(cf) != len(text):
        return RAW_PROMPT_SESSION_NAME_RE.search(text)
    if ("prompt." in cf or "prompt?." in cf) and (
        "prompt.sl" in cf
        or "prompt.substr" in cf
        or "prompt?.sl" in cf
        or "prompt?.substr" in cf
    ):
        return RAW_PROMPT_SESSION_NAME_RE.search(text)
    if "sess" not in cf:
        return None

    n = len(text)
    best_match: re.Match[str] | None = None
    for needle in _SESSION_ASSIGN_NEEDLES:
        start = 0
        nlen = len(needle)
        while True:
            pos = cf.find(needle, start)
            if pos == -1:
                break
            start = pos + nlen
            idx = start
            if idx < n and text[idx] in ('"', "'"):
                idx += 1
            while idx < n and text[idx].isspace():
                idx += 1
            if idx >= n or text[idx] not in (",", ":", "="):
                continue
            idx += 1
            while idx < n and text[idx].isspace():
                idx += 1
            if idx >= n:
                continue
            nl = cf.find("\n", idx)
            end = n if nl == -1 else nl
            rhs = cf[idx:end]
            if (
                "prompt" in rhs
                or "message" in rhs
                or "query" in rhs
                or "input" in rhs
            ):
                m = _RAW_PROMPT_SESSION_ASSIGN_RE.search(
                    text, max(0, pos - 16), min(n, end + 1)
                )
                if m is not None and (
                    best_match is None or m.start() < best_match.start()
                ):
                    best_match = m
                    break
    return best_match


def _search_nli_key_in_cli(text: str) -> re.Match[str] | None:
    """Exact literal pre-guard + linear line-scoped matcher for NLI_KEY_IN_CLI_RE.

    Prose mentions like `` `nli_` `` or `nli_*` lack a token character after
    `nli_`; folding `\\<newline><indent>` -> `" "` never joins characters into
    `nli_<token>`, so scanning for `nli_[A-Za-z0-9_-]` is 100% exact.
    """
    start = 0
    n = len(text)
    while True:
        pos = text.find("nli_", start)
        if pos == -1:
            return None
        after = pos + 4
        if after < n and text[after] in _NLI_TOKEN_CHARS:
            break
        start = after
    folded = _FOLDED_BACKSLASH_NEWLINE_RE.sub(" ", text) if "\\" in text else text
    a_match = _NLI_TOKEN_ASSIGN_RE.search(folded) if "NEATLOGS_TOKEN" in folded else None
    line_offset = 0
    for line in folded.split("\n"):
        if a_match is not None and line_offset > a_match.start():
            return a_match
        if "nli_" in line:
            pm = _NLI_CLI_PREFIX_RE.search(line)
            if pm is not None:
                last_tok: re.Match[str] | None = None
                for tok_m in _NLI_WORD_TOKEN_RE.finditer(line, pm.end()):
                    last_tok = tok_m
                if last_tok is not None:
                    b_abs_start = line_offset + pm.start()
                    if a_match is not None and a_match.start() <= b_abs_start:
                        return a_match
                    return NLI_KEY_IN_CLI_RE.match(line, pm.start(), last_tok.end())
        line_offset += len(line) + 1
    return a_match


_DISALLOWED_CLI_DIGEST_CACHE: OrderedDict[tuple[int, bytes], tuple[str, ...]] = OrderedDict()


def _find_disallowed_cli_040_for_grader(
    text: str, *, _skip_subcache: bool = False
) -> tuple[str, ...]:
    """Run disallowed CLI 0.4.0 check without retaining raw strings in global LRU memory."""
    uncached_fn = getattr(VALIDATOR, "_find_disallowed_cli_040_commands_uncached", None)
    if uncached_fn is None:
        return tuple(VALIDATOR.find_disallowed_cli_040_commands(text))
    char_len = len(text)
    if _skip_subcache or char_len > _MAX_CACHED_MARKDOWN_CHARS:
        return tuple(uncached_fn(text))
    key = (char_len, hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest())
    cached = _DISALLOWED_CLI_DIGEST_CACHE.get(key)
    if cached is not None:
        _DISALLOWED_CLI_DIGEST_CACHE.move_to_end(key)
        return cached
    res = tuple(uncached_fn(text))
    _DISALLOWED_CLI_DIGEST_CACHE[key] = res
    if len(_DISALLOWED_CLI_DIGEST_CACHE) > _CACHE_MAXSIZE:
        _DISALLOWED_CLI_DIGEST_CACHE.popitem(last=False)
    return res


def grade_output_hygiene(
    text: str,
    *,
    is_skill_manifest: bool = False,
    disabled_rules: set[str] | frozenset[str] = frozenset(),
    _skip_cli_subcache: bool = False,
) -> list[tuple[str, str]]:
    """Return list of (rule_id, detail) violations found in text."""
    violations: list[tuple[str, str]] = []

    if "raw_prompt_session_title" not in disabled_rules:
        m = _search_raw_prompt_session_name(text)
        if m:
            violations.append(("raw_prompt_session_title", m.group(0)))

    if "forbidden_sdk_identifier" not in disabled_rules:
        if "CustomFields" in text or "custom_fields" in text:
            m = VALIDATOR.FORBIDDEN_SDK_IDENTIFIERS.search(text)
            if m:
                violations.append(("forbidden_sdk_identifier", m.group(0)))

    if "cli_api_key_flag" not in disabled_rules:
        if "--api-key" in text:
            violations.append(("cli_api_key_flag", "--api-key"))

    if "nli_ingest_key_in_cli" not in disabled_rules:
        m = _search_nli_key_in_cli(text)
        if m:
            violations.append(("nli_ingest_key_in_cli", m.group(0)))

    if "root_equals_workflow" not in disabled_rules:
        if "neatlogs.workflow.name" in text:
            m = ROOT_TRACE_WORKFLOW_PAIR_RE.search(text)
            if m:
                violations.append(("root_equals_workflow", m.group(2)))

    if "fixed_generic_root_title" not in disabled_rules:
        if "trace" in text or "StartSpan" in text:
            m = FIXED_GENERIC_ROOT_RE.search(text)
            if m:
                violations.append(("fixed_generic_root_title", m.group(0)))

    if "escaping_markdown_link" not in disabled_rules:
        if "../" in text:
            outside_fences = VALIDATOR._strip_fenced_code_blocks(text)
            for target in (
                *ESCAPING_LINK_RE.findall(text),
                *ESCAPING_REF_LINK_RE.findall(outside_fences),
            ):
                if not target.strip().startswith(("http://", "https://")):
                    violations.append(("escaping_markdown_link", target))

    if is_skill_manifest and "multiline_yaml_description" not in disabled_rules:
        if _has_multiline_yaml_description(text):
            violations.append(("multiline_yaml_description", "multiline description"))

    if "disallowed_cli_040_command" not in disabled_rules:
        disallowed = _find_disallowed_cli_040_for_grader(
            text, _skip_subcache=_skip_cli_subcache
        )
        if disallowed:
            violations.append(("disallowed_cli_040_command", disallowed[0]))

    return violations


# grade_output_hygiene is a pure function of (text, is_skill_manifest) when no rules
# are disabled, so each distinct file shared across evaluation scenarios is graded once
# while digest-keyed bounded LRU eviction + >64 KiB bypass prevents raw-string RAM retention.
class _ScenarioViolationsDigestCache:
    """Bounded digest-keyed LRU cache for _scenario_file_violations with >64 KiB bypass."""

    def __init__(self, maxsize: int = _CACHE_MAXSIZE) -> None:
        self._maxsize = maxsize
        self._data: OrderedDict[
            tuple[int, bytes, bool], tuple[tuple[str, str], ...]
        ] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def __call__(
        self, text: str, is_skill_manifest: bool
    ) -> tuple[tuple[str, str], ...]:
        char_len = len(text)
        manifest_flag = bool(is_skill_manifest)
        if char_len > _MAX_CACHED_MARKDOWN_CHARS:
            self._misses += 1
            return tuple(
                grade_output_hygiene(text, is_skill_manifest=manifest_flag)
            )
        digest = hashlib.blake2b(text.encode("utf-8"), digest_size=16).digest()
        key = (char_len, digest, manifest_flag)
        cached = self._data.get(key)
        if cached is not None:
            self._hits += 1
            self._data.move_to_end(key)
            return cached
        self._misses += 1
        val = tuple(
            grade_output_hygiene(
                text, is_skill_manifest=manifest_flag, _skip_cli_subcache=True
            )
        )
        self._data[key] = val
        if len(self._data) > self._maxsize:
            self._data.popitem(last=False)
        return val

    def cache_info(self) -> _CacheInfo:
        return _CacheInfo(self._hits, self._misses, self._maxsize, len(self._data))

    def cache_clear(self) -> None:
        self._data.clear()
        self._hits = 0
        self._misses = 0
        _DISALLOWED_CLI_DIGEST_CACHE.clear()


_scenario_file_violations = _ScenarioViolationsDigestCache(maxsize=_CACHE_MAXSIZE)


@functools.lru_cache(maxsize=512)
def _resolve_dir_cached(dir_path: str, mtime_ns: int, ino: int) -> str:
    return os.path.realpath(dir_path)


@functools.lru_cache(maxsize=512)
def _read_text_cached(resolved_path: str, mtime_ns: int, size: int) -> str:
    with open(resolved_path, encoding="utf-8") as fh:
        return fh.read()


@functools.lru_cache(maxsize=512)
def _casefold_file_cached(resolved_path: str, mtime_ns: int, size: int) -> str:
    return _read_text_cached(resolved_path, mtime_ns, size).casefold()


@functools.lru_cache(maxsize=512)
def _violations_for_file_cached(
    resolved_path: str, mtime_ns: int, size: int, is_skill_manifest: bool
) -> tuple[tuple[str, str], ...]:
    return _scenario_file_violations(
        _read_text_cached(resolved_path, mtime_ns, size), is_skill_manifest
    )


def _scan_regular_non_symlink_files(directory: str, prefix: str = "") -> set[str]:
    found: set[str] = set()
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    found.add(f"{prefix}{entry.name}" if prefix else entry.name)
    except OSError:
        pass
    return found


def _compute_manifest_links(
    skill_root_str: str, manifest_text: str
) -> tuple[tuple[str, ...], frozenset[str], bool]:
    """Compute (escaping_raw_targets, linked_rel_paths, cacheable_in_top_two_dirs)."""
    skill_root = Path(skill_root_str)
    manifest_path = skill_root / "SKILL.md"
    regular_files = _scan_regular_non_symlink_files(skill_root_str)
    regular_files |= _scan_regular_non_symlink_files(
        os.path.join(skill_root_str, "references"), "references/"
    )

    escaping: list[str] = []
    linked: set[str] = set()
    cacheable = True

    for raw_target in VALIDATOR.extract_markdown_links(manifest_text):
        stripped = raw_target.strip().strip("<>")
        if not stripped or stripped.startswith(
            ("#", "http://", "https://", "mailto:", "app://")
        ):
            continue
        raw_path = stripped.split("#", 1)[0].split("?", 1)[0]
        clean = unquote(raw_path) if "%" in raw_path else raw_path
        if not clean:
            continue
        rel_candidate = clean[2:] if clean.startswith("./") else clean
        if rel_candidate in regular_files:
            linked.add(rel_candidate)
            continue

        resolved = VALIDATOR.local_link_target(manifest_path, raw_target)
        if resolved is None:
            continue
        if not resolved.is_relative_to(skill_root):
            escaping.append(raw_target)
            cacheable = False
            continue
        rel_posix = resolved.relative_to(skill_root).as_posix()
        if "/" in rel_posix and not rel_posix.startswith("references/"):
            cacheable = False
        elif rel_posix.count("/") > 1:
            cacheable = False
        if resolved.is_file():
            linked.add(rel_posix)

    # Pre-existing SDK skills also cite local references via backticked relative paths.
    for inline_ref in _INLINE_BACKTICK_REF_RE.findall(manifest_text):
        if inline_ref in regular_files:
            linked.add(inline_ref)
            continue
        if inline_ref.count("/") > 1:
            cacheable = False
        candidate = (skill_root / inline_ref).resolve()
        if candidate.is_relative_to(skill_root) and candidate.is_file():
            linked.add(candidate.relative_to(skill_root).as_posix())
        else:
            cacheable = False

    return tuple(escaping), frozenset(linked), cacheable


@functools.lru_cache(maxsize=512)
def _manifest_links_cached(
    skill_root_str: str,
    manifest_mtime_ns: int,
    manifest_size: int,
    skill_dir_mtime_ns: int,
    refs_dir_mtime_ns: int,
) -> tuple[tuple[str, ...], frozenset[str], bool]:
    manifest_text = _read_text_cached(
        os.path.join(skill_root_str, "SKILL.md"), manifest_mtime_ns, manifest_size
    )
    return _compute_manifest_links(skill_root_str, manifest_text)


def _entry_is_file_safe(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file(follow_symlinks=False) or (
            entry.is_symlink() and entry.is_file()
        )
    except OSError:
        return False


@functools.lru_cache(maxsize=512)
def _list_refs_md_cached(
    refs_dir_str: str, refs_mtime_ns: int, refs_ino: int
) -> tuple[str, ...]:
    names: list[str] = []
    try:
        with os.scandir(refs_dir_str) as entries:
            for entry in entries:
                if entry.name.endswith(".md") and _entry_is_file_safe(entry):
                    names.append(entry.name)
    except OSError:
        return ()
    names.sort()
    return tuple(names)


@functools.lru_cache(maxsize=512)
def _build_casefolded_corpus_cached(
    manifest_key: tuple[str, int, int],
    ref_keys: tuple[tuple[str, int, int], ...],
) -> str:
    manifest_cf = _casefold_file_cached(*manifest_key)
    if not ref_keys:
        return manifest_cf
    parts = [manifest_cf]
    for rk in ref_keys:
        parts.append(_casefold_file_cached(*rk))
    return "\n\n".join(parts)


@functools.lru_cache(maxsize=512)
def _casefold_term(term: str) -> str:
    return term.casefold()


def grade_skill_for_scenario(skills_dir: Path, scenario: dict) -> list[str]:
    """Uniform, split-agnostic programmatic grader for any dev or test scenario."""
    errors: list[str] = []
    skill_name = scenario["target_skill"]
    skills_dir_str = os.fspath(skills_dir)
    skill_dir_str = os.path.join(skills_dir_str, skill_name)
    manifest_input_str = os.path.join(skill_dir_str, "SKILL.md")
    try:
        manifest_st = os.stat(manifest_input_str)
    except OSError:
        return [f"{scenario['id']}: missing target skill {skill_name}"]
    if not stat.S_ISREG(manifest_st.st_mode):
        return [f"{scenario['id']}: missing target skill {skill_name}"]

    skills_st = os.stat(skills_dir_str)
    skills_root_str = _resolve_dir_cached(
        skills_dir_str, skills_st.st_mtime_ns, skills_st.st_ino
    )
    skill_dir_lst = os.lstat(skill_dir_str)
    if stat.S_ISLNK(skill_dir_lst.st_mode):
        skill_root_str = os.path.realpath(skill_dir_str)
        skill_dir_st = os.stat(skill_root_str)
    else:
        skill_root_str = os.path.join(skills_root_str, skill_name)
        skill_dir_st = skill_dir_lst

    manifest_resolved_str = os.path.join(skill_root_str, "SKILL.md")
    manifest_key = (
        manifest_resolved_str,
        manifest_st.st_mtime_ns,
        manifest_st.st_size,
    )
    for rule, detail in _violations_for_file_cached(*manifest_key, True):
        errors.append(f"{scenario['id']}: {skill_name}/SKILL.md failed {rule}: {detail}")

    refs_dir_str = os.path.join(skill_root_str, "references")
    try:
        refs_lst = os.lstat(refs_dir_str)
    except OSError:
        refs_lst = None

    if refs_lst is not None and stat.S_ISLNK(refs_lst.st_mode):
        manifest_text = _read_text_cached(*manifest_key)
        escaping_targets, linked_rel_paths, _ = _compute_manifest_links(
            skill_root_str, manifest_text
        )
    else:
        refs_mtime_ns = (
            refs_lst.st_mtime_ns
            if refs_lst is not None and stat.S_ISDIR(refs_lst.st_mode)
            else -1
        )
        escaping_targets, linked_rel_paths, cacheable = _manifest_links_cached(
            skill_root_str,
            manifest_st.st_mtime_ns,
            manifest_st.st_size,
            skill_dir_st.st_mtime_ns,
            refs_mtime_ns,
        )
        if not cacheable:
            manifest_text = _read_text_cached(*manifest_key)
            escaping_targets, linked_rel_paths, _ = _compute_manifest_links(
                skill_root_str, manifest_text
            )

    for raw_target in escaping_targets:
        errors.append(
            f"{scenario['id']}: {skill_name}/SKILL.md has escaping link {raw_target!r}"
        )

    ref_keys: list[tuple[str, int, int]] = []
    required_refs = scenario.get("required_references", [])
    if required_refs:
        refs_is_regular_dir = refs_lst is not None and stat.S_ISDIR(refs_lst.st_mode)
        input_refs_dir_str = os.path.join(skill_dir_str, "references")
        for ref_name in required_refs:
            ref_input_str = os.path.join(input_refs_dir_str, ref_name)
            try:
                ref_lst = os.lstat(ref_input_str)
            except OSError:
                errors.append(
                    f"{scenario['id']}: missing regular reference {skill_name}/references/{ref_name}"
                )
                continue
            if stat.S_ISLNK(ref_lst.st_mode) or not stat.S_ISREG(ref_lst.st_mode):
                errors.append(
                    f"{scenario['id']}: missing regular reference {skill_name}/references/{ref_name}"
                )
                continue
            expected_rel = f"references/{ref_name}"
            if expected_rel not in linked_rel_paths:
                errors.append(
                    f"{scenario['id']}: {skill_name}/SKILL.md does not link {expected_rel}"
                )
            resolved_ref_str = (
                os.path.join(refs_dir_str, ref_name)
                if refs_is_regular_dir and "/" not in ref_name
                else os.path.realpath(ref_input_str)
            )
            rk = (resolved_ref_str, ref_lst.st_mtime_ns, ref_lst.st_size)
            for rule, detail in _violations_for_file_cached(*rk, False):
                errors.append(
                    f"{scenario['id']}: {skill_name}/{expected_rel} failed {rule}: {detail}"
                )
            ref_keys.append(rk)
    elif refs_lst is not None:
        if stat.S_ISDIR(refs_lst.st_mode):
            md_names = _list_refs_md_cached(
                refs_dir_str, refs_lst.st_mtime_ns, refs_lst.st_ino
            )
            for md_name in md_names:
                rp_str = os.path.join(refs_dir_str, md_name)
                try:
                    rp_st = os.stat(rp_str)
                except OSError:
                    continue
                if stat.S_ISREG(rp_st.st_mode):
                    ref_keys.append((rp_str, rp_st.st_mtime_ns, rp_st.st_size))
        else:
            refs_target_dir = Path(skill_dir_str) / "references"
            if refs_target_dir.is_dir():
                for ref_path in sorted(refs_target_dir.glob("*.md")):
                    rp_resolved = os.path.realpath(ref_path)
                    rp_st = os.stat(rp_resolved)
                    ref_keys.append(
                        (rp_resolved, rp_st.st_mtime_ns, rp_st.st_size)
                    )

    corpus_lower = _build_casefolded_corpus_cached(manifest_key, tuple(ref_keys))
    for concept in scenario["required_concepts"]:
        if _casefold_term(concept) not in corpus_lower:
            errors.append(
                f"{scenario['id']}: {skill_name} missing required domain concept {concept!r}"
            )

    for forbidden in scenario.get("forbidden_patterns", []):
        if _casefold_term(forbidden) in corpus_lower:
            errors.append(
                f"{scenario['id']}: {skill_name} contains forbidden pattern {forbidden!r}"
            )

    return errors


# ---------------------------------------------------------------------------
# 1. Frozen Eval Manifest Structure, Stratification & Hardcoded Digest Locks
# ---------------------------------------------------------------------------


def test_historical_manifest_v1_remains_byte_identical() -> None:
    v1_sha256 = hashlib.sha256(MANIFEST_V1_PATH.read_bytes()).hexdigest()
    assert v1_sha256 == EXPECTED_MANIFEST_V1_SHA256
    readme = EVALS_README_PATH.read_text(encoding="utf-8")
    assert EXPECTED_MANIFEST_V1_SHA256 in readme


def test_frozen_eval_manifest_structure_stratification_and_sha256() -> None:
    # Hardcoded file-level SHA-256 prevents self-referential manifest tampering.
    v2_file_sha256 = hashlib.sha256(MANIFEST_PATH.read_bytes()).hexdigest()
    assert v2_file_sha256 == EXPECTED_MANIFEST_V2_SHA256

    readme = EVALS_README_PATH.read_text(encoding="utf-8")
    assert EXPECTED_MANIFEST_V2_SHA256 in readme
    assert EXPECTED_MANIFEST_V2_SCENARIO_SET_SHA256 in readme

    manifest = load_manifest()
    assert manifest["schema_version"] == "2.0.0"
    assert manifest["cli_version"] == "0.4.0"
    assert manifest["split_policy"] == "frozen_holdout_no_test_tuning"
    assert manifest["dev_count"] == 30
    assert manifest["test_count"] == 60

    dev = manifest["dev"]
    test = manifest["test"]
    assert len(dev) == 30
    assert len(test) == 60

    # Verify both self-consistency and hardcoded expected canonical SHA-256.
    computed = compute_scenario_set_sha256(manifest)
    assert manifest["scenario_set_sha256"] == computed
    assert computed == EXPECTED_MANIFEST_V2_SCENARIO_SET_SHA256

    # Verify ID prefixes, split labels, and strict dev/test disjointness.
    dev_ids = [item["id"] for item in dev]
    test_ids = [item["id"] for item in test]
    assert len(set(dev_ids)) == 30
    assert len(set(test_ids)) == 60
    assert set(dev_ids).isdisjoint(test_ids)
    assert all(item["split"] == "dev" and item["id"].startswith("DEV-") for item in dev)
    assert all(item["split"] == "test" and item["id"].startswith("TEST-") for item in test)

    dev_prompts = {" ".join(item["prompt"].lower().split()) for item in dev}
    test_prompts = {" ".join(item["prompt"].lower().split()) for item in test}
    assert len(dev_prompts) == 30
    assert len(test_prompts) == 60
    assert dev_prompts.isdisjoint(test_prompts)

    # Verify Plane A (32 = 8 x 4) and Plane B (28 = 7 x 4) test stratification.
    plane_a = [item for item in test if item["plane"] == "A"]
    plane_b = [item for item in test if item["plane"] == "B"]
    assert len(plane_a) == 32
    assert len(plane_b) == 28
    plane_a_cats = Counter(item["category"] for item in plane_a)
    plane_b_cats = Counter(item["category"] for item in plane_b)
    assert len(plane_a_cats) == 8
    assert all(count == 4 for count in plane_a_cats.values())
    assert len(plane_b_cats) == 7
    assert all(count == 4 for count in plane_b_cats.values())

    # Verify negative controls coverage.
    controls = manifest["negative_controls"]
    assert len(controls) >= 25
    assert len({item["id"] for item in controls}) == len(controls)
    covered_rules = {item["expected_rule"] for item in controls}
    assert covered_rules == ALL_HYGIENE_RULES


# ---------------------------------------------------------------------------
# 2. Deterministic Offline Token Budgets Across All Public Skills & Shared Files
# ---------------------------------------------------------------------------


def _read_resolved_file_text(resolved_path_str: str) -> str:
    st = os.stat(resolved_path_str)
    return _read_text_cached(resolved_path_str, st.st_mtime_ns, st.st_size)


def test_offline_token_budgets_across_shared_and_modular_skills() -> None:
    shared_root_str = os.path.realpath(SHARED_DIR)
    with os.scandir(shared_root_str) as shared_it:
        shared_names = sorted(
            e.name for e in shared_it if e.name.endswith(".md") and e.is_file()
        )
    for shared_name in shared_names:
        shared_text = _read_resolved_file_text(
            os.path.join(shared_root_str, shared_name)
        )
        tokens = _tokens_from_stats(_token_stats_for_text(shared_text))
        assert tokens <= MAX_SHARED_TOKENS, (
            f"shared/{shared_name}: {tokens} est. tokens exceeds {MAX_SHARED_TOKENS}"
        )

    skills_root_str = os.path.realpath(SKILLS_DIR)
    skill_names: list[str] = []
    with os.scandir(skills_root_str) as skills_it:
        for entry in skills_it:
            if entry.is_dir() and os.path.isfile(
                os.path.join(entry.path, "SKILL.md")
            ):
                skill_names.append(entry.name)
    skill_names.sort()
    assert len(skill_names) == 28

    for name in skill_names:
        skill_dir_str = os.path.join(skills_root_str, name)
        manifest_path_str = os.path.join(skill_dir_str, "SKILL.md")
        manifest_text = _read_resolved_file_text(manifest_path_str)

        if VALIDATOR.doctor_language(name) is not None:
            # Doctor-gated skills: check non-Safety-gate SKILL.md + each synced shared ref <= 3,500 tokens.
            sg_match = VALIDATOR.SAFETY_GATE_SECTION.search(manifest_text)
            non_sg = (
                manifest_text[: sg_match.start()] + manifest_text[sg_match.end() :]
                if sg_match is not None
                else manifest_text
            )
            non_sg_stats = _token_stats_for_text(non_sg)
            refs_dir_str = os.path.join(skill_dir_str, "references")
            for shared_name in VALIDATOR.REQUIRED_SHARED_FILES:
                ref_path_str = os.path.join(refs_dir_str, shared_name)
                if os.path.isfile(ref_path_str):
                    ref_stats = _token_stats_for_text(
                        _read_resolved_file_text(ref_path_str)
                    )
                    combined_tokens = _combined_tokens_with_newline(
                        non_sg_stats, ref_stats
                    )
                    assert combined_tokens <= MAX_COMBINED_SKILL_REF_TOKENS, (
                        f"{name} non-SG + {shared_name}: {combined_tokens} est. tokens "
                        f"exceeds {MAX_COMBINED_SKILL_REF_TOKENS}"
                    )
            continue

        if name in VALIDATOR.LEGACY_NON_DOCTOR_SKILL_BYTE_CAPS:
            # Legacy ratcheted skill remains bounded by validate-skills.py byte cap.
            assert (
                len(manifest_text.encode("utf-8"))
                <= VALIDATOR.LEGACY_NON_DOCTOR_SKILL_BYTE_CAPS[name]
            )
            continue

        manifest_stats = _token_stats_for_text(manifest_text)
        skill_tokens = _tokens_from_stats(manifest_stats)
        assert skill_tokens <= MAX_MODULAR_SKILL_TOKENS, (
            f"{name}/SKILL.md: {skill_tokens} est. tokens exceeds {MAX_MODULAR_SKILL_TOKENS}"
        )

        refs_root_str = os.path.join(skill_dir_str, "references")
        regular_refs = _scan_regular_non_symlink_files(refs_root_str, "references/")
        manifest_path_obj: Path | None = None
        refs_root_obj: Path | None = None
        for raw_target in VALIDATOR.extract_markdown_links(manifest_text):
            stripped = raw_target.strip().strip("<>")
            if not stripped or stripped.startswith(
                ("#", "http://", "https://", "mailto:", "app://")
            ):
                continue
            raw_path = stripped.split("#", 1)[0].split("?", 1)[0]
            clean = unquote(raw_path) if "%" in raw_path else raw_path
            if not clean:
                continue
            rel_candidate = clean[2:] if clean.startswith("./") else clean
            if rel_candidate in regular_refs:
                resolved_str = os.path.join(skill_dir_str, rel_candidate)
                rel_display = rel_candidate
            else:
                if manifest_path_obj is None:
                    manifest_path_obj = Path(manifest_path_str)
                    refs_root_obj = Path(refs_root_str)
                assert refs_root_obj is not None
                resolved = VALIDATOR.local_link_target(manifest_path_obj, raw_target)
                if (
                    resolved is None
                    or not resolved.is_file()
                    or not resolved.is_relative_to(refs_root_obj)
                ):
                    continue
                resolved_str = str(resolved)
                rel_display = os.path.relpath(resolved_str, skill_dir_str)
            ref_stats = _token_stats_for_text(_read_resolved_file_text(resolved_str))
            combined_tokens = _combined_tokens_with_newline(manifest_stats, ref_stats)
            assert combined_tokens <= MAX_COMBINED_SKILL_REF_TOKENS, (
                f"{name}: SKILL.md + {rel_display} = "
                f"{combined_tokens} est. tokens exceeds {MAX_COMBINED_SKILL_REF_TOKENS}"
            )


def test_combined_token_stats_identity_matches_estimate_tokens_exactly() -> None:
    samples = [
        ("# Skill — header\n`--json`", "## Ref → table\n| a | b |\n|---|---|\n"),
        ("trailing_word", "leading_word"),
        ("---", "---"),
        ("", "non-empty — UTF-8 🚀"),
    ]
    for skill_dir in sorted(SKILLS_DIR.resolve().glob("neatlogs-*"))[:6]:
        skill_md = skill_dir / "SKILL.md"
        if skill_md.is_file():
            a = _read_resolved_file_text(str(skill_md))
            for ref in sorted((skill_dir / "references").glob("*.md"))[:2]:
                b = _read_resolved_file_text(str(ref))
                samples.append((a, b))
    for a, b in samples:
        assert _combined_tokens_with_newline(
            _token_stats_for_text(a), _token_stats_for_text(b)
        ) == estimate_tokens(a + "\n" + b)


# ---------------------------------------------------------------------------
# 3. Split-Agnostic Evaluation of All 30 Dev & 60 Held-Out Test Scenarios
# ---------------------------------------------------------------------------


def test_all_dev_scenarios_pass_programmatic_grader() -> None:
    manifest = load_manifest()
    failures: list[str] = []
    for scenario in manifest["dev"]:
        failures.extend(grade_skill_for_scenario(SKILLS_DIR, scenario))
    assert failures == [], "\n".join(failures)


def test_all_heldout_test_scenarios_pass_programmatic_grader() -> None:
    manifest = load_manifest()
    failures: list[str] = []
    for scenario in manifest["test"]:
        failures.extend(grade_skill_for_scenario(SKILLS_DIR, scenario))
    assert failures == [], "\n".join(failures)


# ---------------------------------------------------------------------------
# 4. 100% Negative-Control Rejection & Able-to-Fail Mutation Proofs
# ---------------------------------------------------------------------------


def test_all_negative_controls_are_rejected_with_expected_rule() -> None:
    manifest = load_manifest()
    for control in manifest["negative_controls"]:
        violations = grade_output_hygiene(
            control["sample_output"],
            is_skill_manifest=bool(control.get("is_skill_manifest", False)),
        )
        matched_rules = {rule for rule, _ in violations}
        assert control["expected_rule"] in matched_rules, (
            f"{control['id']} ({control['description']}) was NOT rejected by "
            f"{control['expected_rule']!r}; got {violations!r}"
        )


@pytest.mark.parametrize("rule_to_weaken", sorted(ALL_HYGIENE_RULES))
def test_able_to_fail_mutation_proves_each_hygiene_rule_is_load_bearing(
    rule_to_weaken: str,
) -> None:
    manifest = load_manifest()
    targeted = [
        c for c in manifest["negative_controls"] if c["expected_rule"] == rule_to_weaken
    ]
    assert targeted, f"no negative control exercises rule {rule_to_weaken!r}"
    # Disabling only `rule_to_weaken` must let its targeted negative controls pass
    # (proving the rule itself—not an incidental fallback—causes rejection).
    for control in targeted:
        violations = grade_output_hygiene(
            control["sample_output"],
            is_skill_manifest=bool(control.get("is_skill_manifest", False)),
            disabled_rules={rule_to_weaken},
        )
        assert violations == [], (
            f"mutating out {rule_to_weaken!r} did not release {control['id']}: {violations!r}"
        )


def test_able_to_fail_mutation_on_real_skill_triggers_scenario_and_token_failures(
    tmp_path: Path,
) -> None:
    manifest = load_manifest()
    sample_scenario = manifest["dev"][0]  # DEV-01 (neatlogs-py)
    skill_name = sample_scenario["target_skill"]
    mutated_skills = tmp_path / "skills"
    target_dir = mutated_skills / skill_name
    target_dir.mkdir(parents=True)
    # Minimal skill missing required concepts and containing a forbidden identifier must fail.
    (target_dir / "SKILL.md").write_text(
        "---\nname: neatlogs-py\ndescription: Broken mutated skill.\n---\n\n"
        "# Broken\n\nUse `session_custom_fields` here.\n",
        encoding="utf-8",
    )
    errors = grade_skill_for_scenario(mutated_skills, sample_scenario)
    assert any("forbidden_sdk_identifier" in err for err in errors)
    assert any("missing required domain concept" in err for err in errors)

    # Mutating the same SKILL.md and references in-place after caching must re-evaluate immediately.
    refs_dir = target_dir / "references"
    refs_dir.mkdir()
    (refs_dir / "guide.md").write_text("# Clean guide\nAll concepts present.\n", encoding="utf-8")
    custom_scenario = {
        "id": "SYNTH-01",
        "target_skill": skill_name,
        "required_references": ["guide.md"],
        "required_concepts": ["All concepts present"],
        "forbidden_patterns": [],
    }
    (target_dir / "SKILL.md").write_text(
        "---\nname: neatlogs-py\ndescription: Clean skill.\n---\n\n"
        "# Clean\n\nSee [guide](references/guide.md).\n",
        encoding="utf-8",
    )
    assert grade_skill_for_scenario(mutated_skills, custom_scenario) == []

    # In-place reference mutation must invalidate stat-keyed cache and trigger failure.
    (refs_dir / "guide.md").write_text(
        "# Mutated guide\nNEATLOGS_TOKEN=nli_synthetic_leak_01\n",
        encoding="utf-8",
    )
    mutated_errors = grade_skill_for_scenario(mutated_skills, custom_scenario)
    assert any("nli_ingest_key_in_cli" in err for err in mutated_errors)
    assert any("missing required domain concept" in err for err in mutated_errors)

    # Token estimator must reject an over-budget modular skill.
    oversized = "word " * 1900
    assert estimate_tokens(oversized) > MAX_MODULAR_SKILL_TOKENS


@pytest.mark.parametrize(
    ("label", "sample", "expected_rule"),
    [
        (
            "payload_prompt_slice",
            "const title = payload.prompt.slice(0, 60);\n",
            "raw_prompt_session_title",
        ),
        (
            "turn_prompt_slice",
            "const title = turn.prompt.slice(0, 60);\n",
            "raw_prompt_session_title",
        ),
        (
            "bare_prompt_slice",
            "const title = prompt.slice(0, 60);\n",
            "raw_prompt_session_title",
        ),
        (
            "prompt_substring",
            "const title = prompt.substring(0, 60);\n",
            "raw_prompt_session_title",
        ),
        (
            "python_fstring_prompt_session_name",
            'with neatlogs.identify(session_id=sid, session_name=f"Task: {prompt[:40]}"):\n    run()\n',
            "raw_prompt_session_title",
        ),
        (
            "standalone_nli_neatlogs_token_env",
            "NEATLOGS_TOKEN=nli_synthetic_ingest_key_999\n",
            "nli_ingest_key_in_cli",
        ),
        (
            "yaml_nli_neatlogs_token_mapping",
            "env:\n  NEATLOGS_TOKEN: nli_synthetic_ingest_key_998\n",
            "nli_ingest_key_in_cli",
        ),
        (
            "reference_style_escaping_link",
            "See [x] for shared rules.\n\n[x]: ../a.md\n",
            "escaping_markdown_link",
        ),
        (
            "shell_array_hallucinated_fixes_delete",
            '"${BASE[@]}" fixes delete fx_synthetic_01 --json\n',
            "disallowed_cli_040_command",
        ),
        (
            "text_fence_dollar_prompt_hallucinated_command",
            "```text\n$ neatlogs agent start\n```\n",
            "disallowed_cli_040_command",
        ),
        (
            "console_fence_dollar_prompt_disallowed_flag",
            "```console\n$ neatlogs --quiet ping\n```\n",
            "disallowed_cli_040_command",
        ),
        (
            "invalid_agent_install_target_claude",
            "neatlogs agent install claude --dir .\n",
            "disallowed_cli_040_command",
        ),
        (
            "piped_hallucinated_fixes_delete",
            "cat x | neatlogs fixes delete\n",
            "disallowed_cli_040_command",
        ),
        (
            "post_command_allow_file_credentials_outside_auth_login",
            "neatlogs fixes list --allow-file-credentials --json\n",
            "disallowed_cli_040_command",
        ),
        (
            "dry_run_on_disallowed_auth_command",
            "neatlogs --dry-run auth login --device\n",
            "disallowed_cli_040_command",
        ),
    ],
)
def test_hardened_hygiene_patterns_have_able_to_fail_proof(
    label: str, sample: str, expected_rule: str
) -> None:
    violations = grade_output_hygiene(sample)
    assert any(rule == expected_rule for rule, _ in violations), (
        f"{label}: expected {expected_rule!r}, got {violations!r}"
    )
    released = grade_output_hygiene(sample, disabled_rules={expected_rule})
    assert released == [], f"{label}: disabling {expected_rule!r} left {released!r}"


def test_footnote_and_fenced_ref_definitions_do_not_trigger_escaping_link_rule() -> None:
    sample = (
        "See note[^1].\n\n"
        "[^1]: see ../notes for context\n\n"
        "```markdown\n"
        "[example]: ../outside.md\n"
        "```\n"
    )
    assert grade_output_hygiene(sample) == []


def test_scenario_file_violations_cache_is_bounded() -> None:
    assert _scenario_file_violations.cache_info().maxsize == 512
    for idx in range(600):
        assert _scenario_file_violations(f"# Synthetic clean doc {idx}\n", False) == ()
    assert _scenario_file_violations.cache_info().currsize <= 512
    assert _read_text_cached.cache_info().maxsize == 512
    assert _manifest_links_cached.cache_info().maxsize == 512
    assert _build_casefolded_corpus_cached.cache_info().maxsize == 512


def test_unicode_length_expanding_casefold_and_eloop_refs_dir_safety(
    tmp_path: Path,
) -> None:
    # U+0130 ('İ') expands to 2 chars ('i\u0307') under .lower()/.casefold(), shifting indices.
    sample = "# İİİİİİİİİİİİİİİİİİİİ header\nsession_name = user_prompt\n"
    violations = grade_output_hygiene(sample)
    assert any(rule == "raw_prompt_session_title" for rule, _ in violations)

    # ELOOP self-looping symlink inside references/ must not crash _list_refs_md_cached.
    refs_dir = tmp_path / "references"
    refs_dir.mkdir()
    (refs_dir / "valid.md").write_text("# Valid\n", encoding="utf-8")
    (refs_dir / "self-loop.md").symlink_to("self-loop.md")
    st = os.stat(refs_dir)
    assert _list_refs_md_cached(str(refs_dir), st.st_mtime_ns, st.st_ino) == ("valid.md",)


def test_hygiene_regexes_complete_in_linear_time_on_pathological_inputs() -> None:
    import time

    # 1. 9.6 KB unclosed escaping-link prefix chain (previously O(N^3) ~10,000 ms).
    inp_escape = "[a](../b" * 1200
    assert len(inp_escape) == 9600
    best_escape_ms = min(
        (
            lambda t0=time.perf_counter(): (
                ESCAPING_LINK_RE.findall(inp_escape),
                (time.perf_counter() - t0) * 1000.0,
            )[1]
        )()
        for _ in range(3)
    )
    assert ESCAPING_LINK_RE.findall(inp_escape) == []
    assert best_escape_ms < 15.0, f"ESCAPING_LINK_RE took {best_escape_ms:.2f} ms"
    assert ESCAPING_LINK_RE.findall(inp_escape + "[ok](../real.md)") == ["../real.md"]
    assert ESCAPING_LINK_RE.findall("[![alt](img.png)](../outside.md)") == [
        "../outside.md"
    ]

    # 2. ~60 KB repeated CLI commands followed by separate-line nli_ token (previously ~500 ms).
    inp_nli = "neatlogs traces list " * 2800 + "\nnli_abc"
    best_nli_ms = min(
        (
            lambda t0=time.perf_counter(): (
                _search_nli_key_in_cli(inp_nli),
                (time.perf_counter() - t0) * 1000.0,
            )[1]
        )()
        for _ in range(3)
    )
    assert _search_nli_key_in_cli(inp_nli) is None
    assert best_nli_ms < 15.0, f"_search_nli_key_in_cli took {best_nli_ms:.2f} ms"
    pos_nli = _search_nli_key_in_cli(
        inp_nli + "\nneatlogs ping --token nli_abc123"
    )
    assert pos_nli is not None and pos_nli.group(0) == "neatlogs ping --token nli_abc123"

    # 3. 60 KB repeated unclosed Go StartSpan(ctx prefixes (previously O(N^2) ~630 ms each).
    inp_root_pair = "StartSpan(ctx " * 4285 + "\nneatlogs.workflow.name"
    inp_fixed_root = "StartSpan(ctx " * 4285
    best_pair_ms = min(
        (
            lambda t0=time.perf_counter(): (
                ROOT_TRACE_WORKFLOW_PAIR_RE.search(inp_root_pair),
                (time.perf_counter() - t0) * 1000.0,
            )[1]
        )()
        for _ in range(3)
    )
    best_fixed_ms = min(
        (
            lambda t0=time.perf_counter(): (
                FIXED_GENERIC_ROOT_RE.search(inp_fixed_root),
                (time.perf_counter() - t0) * 1000.0,
            )[1]
        )()
        for _ in range(3)
    )
    assert ROOT_TRACE_WORKFLOW_PAIR_RE.search(inp_root_pair) is None
    assert FIXED_GENERIC_ROOT_RE.search(inp_fixed_root) is None
    assert best_pair_ms < 15.0, f"ROOT_TRACE_WORKFLOW_PAIR_RE took {best_pair_ms:.2f} ms"
    assert best_fixed_ms < 15.0, f"FIXED_GENERIC_ROOT_RE took {best_fixed_ms:.2f} ms"
    pos_pair = ROOT_TRACE_WORKFLOW_PAIR_RE.search(
        inp_fixed_root
        + '\nneatlogs.StartSpan(turnCtx, "BillingFlow", "workflow")\n'
        + '"neatlogs.workflow.name": "BillingFlow"'
    )
    assert pos_pair is not None and pos_pair.group(2) == "BillingFlow"
    assert (
        FIXED_GENERIC_ROOT_RE.search(
            inp_fixed_root + '\nneatlogs.StartSpan(ctx, "turn", "workflow")'
        )
        is not None
    )


def test_markdown_caches_retain_under_half_mib_across_ucs2_corpora() -> None:
    import tracemalloc

    _scenario_file_violations.cache_clear()
    _token_stats_for_text.cache_clear()

    try:
        # 1. 256 x 115 KB UCS-2 em-dash docs (>65,536 chars bypasses retention completely).
        chunk_115 = "— prose line without violations " + (" " * (115_000 - 37))

        def _exercise_256() -> None:
            for idx in range(256):
                doc = f"{idx:04d} {chunk_115}"
                assert _scenario_file_violations(doc, False) == ()
                stats = _token_stats_for_text(doc)
                assert stats[0] == 115_002 and stats[1] == 6

        tracemalloc.start()
        try:
            _exercise_256()
            retained_256_bytes, _ = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        retained_256_mib = retained_256_bytes / (1024.0 * 1024.0)
        assert retained_256_mib < 0.5, (
            f"Retained {retained_256_mib:.4f} MiB after 256 x 115 KB UCS-2 docs"
        )
        assert _scenario_file_violations.cache_info().currsize == 0
        assert _token_stats_for_text.cache_info().currsize == 0

        # 2. 512 x 60 KB UCS-2 em-dash docs (<=65,536 chars cached by 16-byte blake2b digest).
        chunk_60 = "— prose line without violations " + (" " * (60_000 - 37))

        def _exercise_512() -> None:
            last_doc = ""
            for idx in range(512):
                doc = f"{idx:04d} {chunk_60}"
                assert _scenario_file_violations(doc, False) == ()
                _token_stats_for_text(doc)
                if idx == 511:
                    last_doc = doc
            hits_before = _scenario_file_violations.cache_info().hits
            assert _scenario_file_violations(last_doc, False) == ()
            assert _scenario_file_violations.cache_info().hits == hits_before + 1

        tracemalloc.start()
        try:
            _exercise_512()
            retained_512_bytes, _ = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        retained_512_mib = retained_512_bytes / (1024.0 * 1024.0)
        assert retained_512_mib < 0.5, (
            f"Retained {retained_512_mib:.4f} MiB after 512 x 60 KB UCS-2 docs"
        )
        assert _scenario_file_violations.cache_info().currsize == 512
        assert _token_stats_for_text.cache_info().currsize == 512
    finally:
        _scenario_file_violations.cache_clear()
        _token_stats_for_text.cache_clear()
