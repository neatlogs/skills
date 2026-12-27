from __future__ import annotations

from bisect import bisect_right
import functools
import hashlib
import json
import math
import os
import re
import stat
import sys
import time
from collections import Counter, OrderedDict, namedtuple
from pathlib import Path
from urllib.parse import unquote

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))
from conftest import get_repo_markdown_corpus, load_validator  # noqa: E402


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
_UTF8_HYGIENE_SCAN_THRESHOLD = 4096
_BIT_CHUNK_BYTES = 65_536
_CACHE_MAXSIZE = 512
_CacheInfo = namedtuple("CacheInfo", ("hits", "misses", "maxsize", "currsize"))
_sha256 = hashlib.sha256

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
# Bitwise-SIMD word+punct byte encoding (eliminates `fastsearch` 0x20 collisions):
# - ASCII word byte [A-Za-z0-9_] -> 0x81 (2 bits at intra-byte {0, 7}; bit 7<<1 crosses into next byte's bit 0)
# - ASCII whitespace & UTF-8 continuation bytes (0x80..0xBF) -> 0x00 (0 bits)
# - ASCII punctuation & UTF-8 lead bytes (0xC0..0xFF) -> 0x14 (2 non-adjacent bits at {2, 4}; <<1 lands on {3, 5})
# Then `(x.bit_count() >> 1) - (x & (x << 1)).bit_count()` equals `W_runs + P` in O(N) C limb popcount.
_UTF8_BIT_FAST_TRANSLATE = bytes(
    0x81
    if b in _ASCII_WORD_BYTES
    else (
        0x00
        if b in _ASCII_WS_BYTES
        else (
            0x3F
            if b in _WS_NON80_CONT_BYTES
            else (0x00 if 0x80 <= b < 0xC0 else 0x14)
        )
    )
    for b in range(256)
)
_UTF8_BIT_TOKEN_TRANSLATE = bytes(
    0x81
    if b in _ASCII_WORD_BYTES
    else (0x00 if (b in _ASCII_WS_BYTES or 0x80 <= b < 0xC0) else 0x14)
    for b in range(256)
)
_SPACE_RUN_128 = b" " * 128
_ASCII_STRIP_BYTES = frozenset(b" \t\n\r\x0b\x0c")
_NON_ASCII_STRIP_BYTE_RE = re.compile(rb"[^ \t\n\r\x0b\x0c]")
_BYTES_SPACE_32K = b" " * 32_768
_BYTES_SPACE_8K = b" " * 8_192
_NON_ASCII_UTF8_WS_RE = re.compile(
    b"\xc2[\x85\xa0]|\xe1\x9a\x80|\xe2\x80[\x80-\x8a\xa8\xa9\xaf]|\xe2\x81\x9f|\xe3\x80\x80"
)
_ASCII_WS_STAR = rb"[\t\n\x0b\x0c\r\x1c-\x1f ]*"
_UTF8_WS_BYTES_PAT = (
    rb"(?:[\t\n\x0b\x0c\r\x1c-\x1f ]|\xc2[\x85\xa0]|\xe1\x9a\x80|"
    rb"\xe2\x80[\x80-\x8a\xa8\xa9\xaf]|\xe2\x81\x9f|\xe3\x80\x80)"
)
_UTF8_WS_STAR = _UTF8_WS_BYTES_PAT + rb"*"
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
_RAW_PROMPT_RHS_A_BYTES_PAT = (
    rb"(?:(?:req|request|event|msg|message|input|turn|payload)\.)?"
    rb"(?:raw_?)?(?:user_?)?(?:prompt|message|query|input)(?![a-z0-9_])"
)
_RAW_PROMPT_RHS_COMBINED_BYTES_PAT = (
    rb"(?:"
    + _RAW_PROMPT_RHS_A_BYTES_PAT
    + rb"""|f["'][^"'\n]*\{[^}\n]*(?:prompt|user_?message|raw_?input|user_?query)[^}\n]*\}"""
    + rb")"
)
_RAW_PROMPT_CAND1_FAST_RE = re.compile(
    rb"""neatlogs\.session\.name["']"""
    + _ASCII_WS_STAR
    + rb"[,:=]"
    + _ASCII_WS_STAR
    + _RAW_PROMPT_RHS_COMBINED_BYTES_PAT
)
_RAW_PROMPT_CAND2_FAST_RE = re.compile(
    rb"session_name"
    + _ASCII_WS_STAR
    + rb"="
    + _ASCII_WS_STAR
    + _RAW_PROMPT_RHS_COMBINED_BYTES_PAT
)
_RAW_PROMPT_CAND3_FAST_RE = re.compile(
    rb"sessionname"
    + _ASCII_WS_STAR
    + rb"[:=]"
    + _ASCII_WS_STAR
    + _RAW_PROMPT_RHS_COMBINED_BYTES_PAT
)
_RAW_PROMPT_CAND1_UTF8_WS_RE = re.compile(
    rb"""neatlogs\.session\.name["']"""
    + _UTF8_WS_STAR
    + rb"[,:=]"
    + _UTF8_WS_STAR
    + _RAW_PROMPT_RHS_COMBINED_BYTES_PAT
)
_RAW_PROMPT_CAND2_UTF8_WS_RE = re.compile(
    rb"session_name"
    + _UTF8_WS_STAR
    + rb"="
    + _UTF8_WS_STAR
    + _RAW_PROMPT_RHS_COMBINED_BYTES_PAT
)
_RAW_PROMPT_CAND3_UTF8_WS_RE = re.compile(
    rb"sessionname"
    + _UTF8_WS_STAR
    + rb"[:=]"
    + _UTF8_WS_STAR
    + _RAW_PROMPT_RHS_COMBINED_BYTES_PAT
)
_SPECIAL_ICASE_UTF8_RE = re.compile(rb"\xc4[\xb0\xb1]|\xc5\xbf")
_ICASE_I_BYTES = rb"(?:i|\xc4[\xb0\xb1])"
_ICASE_S_BYTES = rb"(?:s|\xc5\xbf)"
_RAW_PROMPT_RHS_SPECIAL_BYTES_PAT = (
    rb"(?:"
    rb"(?:(?:req|reque"
    + _ICASE_S_BYTES
    + rb"t|event|m"
    + _ICASE_S_BYTES
    + rb"g|me"
    + _ICASE_S_BYTES
    + _ICASE_S_BYTES
    + rb"age|"
    + _ICASE_I_BYTES
    + rb"nput|turn|payload)\.)?"
    rb"(?:raw_?)?(?:u"
    + _ICASE_S_BYTES
    + rb"er_?)?(?:prompt|me"
    + _ICASE_S_BYTES
    + _ICASE_S_BYTES
    + rb"age|query|"
    + _ICASE_I_BYTES
    + rb"nput)(?![a-z0-9_])"
    rb"""|f["'][^"'\n]*\{[^}\n]*(?:prompt|u"""
    + _ICASE_S_BYTES
    + rb"er_?me"
    + _ICASE_S_BYTES
    + _ICASE_S_BYTES
    + rb"age|raw_?"
    + _ICASE_I_BYTES
    + rb"nput|u"
    + _ICASE_S_BYTES
    + rb"""er_?query)[^}\n]*\}"""
    rb")"
)
_RAW_PROMPT_SPEC_CAND1_FAST_RE = re.compile(
    rb"""on\.name["']"""
    + _ASCII_WS_STAR
    + rb"[,:=]"
    + _ASCII_WS_STAR
    + _RAW_PROMPT_RHS_SPECIAL_BYTES_PAT
)
_RAW_PROMPT_SPEC_CAND2_FAST_RE = re.compile(
    rb"on_name"
    + _ASCII_WS_STAR
    + rb"="
    + _ASCII_WS_STAR
    + _RAW_PROMPT_RHS_SPECIAL_BYTES_PAT
)
_RAW_PROMPT_SPEC_CAND3_FAST_RE = re.compile(
    rb"onname"
    + _ASCII_WS_STAR
    + rb"[:=]"
    + _ASCII_WS_STAR
    + _RAW_PROMPT_RHS_SPECIAL_BYTES_PAT
)
_RAW_PROMPT_SPEC_CAND1_UTF8_WS_RE = re.compile(
    rb"""on\.name["']"""
    + _UTF8_WS_STAR
    + rb"[,:=]"
    + _UTF8_WS_STAR
    + _RAW_PROMPT_RHS_SPECIAL_BYTES_PAT
)
_RAW_PROMPT_SPEC_CAND2_UTF8_WS_RE = re.compile(
    rb"on_name"
    + _UTF8_WS_STAR
    + rb"="
    + _UTF8_WS_STAR
    + _RAW_PROMPT_RHS_SPECIAL_BYTES_PAT
)
_RAW_PROMPT_SPEC_CAND3_UTF8_WS_RE = re.compile(
    rb"onname"
    + _UTF8_WS_STAR
    + rb"[:=]"
    + _UTF8_WS_STAR
    + _RAW_PROMPT_RHS_SPECIAL_BYTES_PAT
)
_PROMPT_SLICE_LOW_NEEDLES = (
    b"prompt.sl",
    b"prompt.substr",
    b"prompt?.sl",
    b"prompt?.substr",
)
_PROMPT_SLICE_SUFFIX_FAST_RE = re.compile(
    rb"prompt\??\.(?:slice|substring|substr)" + _ASCII_WS_STAR + rb"\("
)
_PROMPT_SLICE_SUFFIX_UTF8_WS_RE = re.compile(
    rb"prompt\??\.(?:slice|substring|substr)" + _UTF8_WS_STAR + rb"\("
)
_PROMPT_SLICE_SPEC_FAST_RE = re.compile(
    rb"prompt\??\.(?:"
    + _ICASE_S_BYTES
    + rb"l"
    + _ICASE_I_BYTES
    + rb"ce|"
    + _ICASE_S_BYTES
    + rb"ub"
    + _ICASE_S_BYTES
    + rb"tr(?:"
    + _ICASE_I_BYTES
    + rb"ng)?)"
    + _ASCII_WS_STAR
    + rb"\("
)
_PROMPT_SLICE_SPEC_UTF8_WS_RE = re.compile(
    rb"prompt\??\.(?:"
    + _ICASE_S_BYTES
    + rb"l"
    + _ICASE_I_BYTES
    + rb"ce|"
    + _ICASE_S_BYTES
    + rb"ub"
    + _ICASE_S_BYTES
    + rb"tr(?:"
    + _ICASE_I_BYTES
    + rb"ng)?)"
    + _UTF8_WS_STAR
    + rb"\("
)
_NLI_TOKEN_BYTES = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
)
_YAML_LINEBREAK_CHARS = frozenset("\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
_YAML_LINEBREAK_RE = re.compile(r"\r\n|[\n\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")
_YAML_DESC_LINE_RE = re.compile(r"^description:\s*(.*)$")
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
_NLI_ASCII_WORD_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
)
_FOLDED_BACKSLASH_NEWLINE_RE = re.compile(r"\\\r?\n[ \t]*")
ROOT_TRACE_WORKFLOW_PAIR_RE = re.compile(
    r"""(?:neatlogs\.trace|trace\s*\(\s*\{?\s*(?:name\s*:\s*)?|StartSpan\s*\(\s*[^,()\n]{1,120},\s*)"""
    r"""(["'])([^"'\n]{2,80})\1[\s\S]{0,240}?"""
    r"""["']neatlogs\.workflow\.name["']\s*[,:=]\s*(["'])\2\3""",
)
_CALL_OPEN_B1_RE = re.compile(r"""neatlogs\.trace(["'])([^"'\n]{2,80})\1""")
_CALL_OPEN_B2_RE = re.compile(
    r"""trace\s*\(\s*\{?\s*(?:name\s*:\s*)?(["'])([^"'\n]{2,80})\1"""
)
_CALL_OPEN_B3_RE = re.compile(
    r"""StartSpan\s*\(\s*[^,()\n]{1,120},\s*(["'])([^"'\n]{2,80})\1"""
)
FIXED_GENERIC_ROOT_RE = re.compile(
    r"""(?:neatlogs\.trace\s*\(\s*(["'])(?:turn|chat|chat_turn|chat_request|run)\1|"""
    r"""trace\s*\(\s*\{\s*name\s*:\s*(["'])(?:turn|chat|chat_turn|chat_request|run)\2|"""
    r"""StartSpan\s*\(\s*[^,()\n]{1,120},\s*(["'])(?:turn|chat|chat_turn|chat_request|run)\3)""",
    re.IGNORECASE,
)
_GENERIC_ROOT_DQ_LOW_BYTES = (b'"turn"', b'"run"', b'"chat')
_GENERIC_ROOT_SQ_LOW_BYTES = (b"'turn'", b"'run'", b"'chat")
_GENERIC_ROOT_TITLE_LOW_BYTES = (
    b'"turn"',
    b"'turn'",
    b'"run"',
    b"'run'",
    b'"chat',
    b"'chat",
)
_GENERIC_ROOT_B1_FAST_RE = re.compile(
    rb"neatlogs\.trace"
    + _ASCII_WS_STAR
    + rb"\("
    + _ASCII_WS_STAR
    + rb"""(["'])(?:turn|chat|chat_turn|chat_request|run)\1"""
)
_GENERIC_ROOT_B2_FAST_RE = re.compile(
    rb"trace"
    + _ASCII_WS_STAR
    + rb"\("
    + _ASCII_WS_STAR
    + rb"\{"
    + _ASCII_WS_STAR
    + rb"name"
    + _ASCII_WS_STAR
    + rb":"
    + _ASCII_WS_STAR
    + rb"""(["'])(?:turn|chat|chat_turn|chat_request|run)\1"""
)
_GENERIC_ROOT_B3_FAST_RE = re.compile(
    rb"startspan"
    + _ASCII_WS_STAR
    + rb"\("
    + _ASCII_WS_STAR
    + rb"[^,()\n]{1,480},"
    + _ASCII_WS_STAR
    + rb"""(["'])(?:turn|chat|chat_turn|chat_request|run)\1"""
)
_GENERIC_ROOT_B1_UTF8_WS_RE = re.compile(
    rb"neatlogs\.trace"
    + _UTF8_WS_STAR
    + rb"\("
    + _UTF8_WS_STAR
    + rb"""(["'])(?:turn|chat|chat_turn|chat_request|run)\1"""
)
_GENERIC_ROOT_B2_UTF8_WS_RE = re.compile(
    rb"trace"
    + _UTF8_WS_STAR
    + rb"\("
    + _UTF8_WS_STAR
    + rb"\{"
    + _UTF8_WS_STAR
    + rb"name"
    + _UTF8_WS_STAR
    + rb":"
    + _UTF8_WS_STAR
    + rb"""(["'])(?:turn|chat|chat_turn|chat_request|run)\1"""
)
_GENERIC_ROOT_B3_UTF8_WS_RE = re.compile(
    rb"startspan"
    + _UTF8_WS_STAR
    + rb"\("
    + _UTF8_WS_STAR
    + rb"[^,()\n]{1,480},"
    + _UTF8_WS_STAR
    + rb"""(["'])(?:turn|chat|chat_turn|chat_request|run)\1"""
)


def _may_have_escaping_inline_link(text: str) -> bool:
    first_open = text.find("](")
    if first_open == -1:
        return False
    last_close = text.rfind(")")
    if last_close < first_open + 5:
        return False
    has_fences: bool | None = None
    n = len(text)
    pos = first_open + 2
    while True:
        idx = text.find("../", pos)
        if idx == -1 or idx + 3 > last_close:
            return False
        pos = idx + 3
        nl_b = text.rfind("\n", 0, idx)
        cr_b = text.rfind("\r", 0 if nl_b == -1 else nl_b + 1, idx)
        line_start = (nl_b if nl_b > cr_b else cr_b) + 1

        # Angle-bracket destination `<...>` (CommonMark forbids `\r`/`\n` inside `<...>`).
        if text.find("<", line_start, idx) != -1:
            nl_a = text.find("\n", pos)
            cr_a = text.find("\r", pos, n if nl_a == -1 else nl_a)
            if nl_a == -1:
                line_end = n if cr_a == -1 else cr_a
            else:
                line_end = nl_a if (cr_a == -1 or nl_a < cr_a) else cr_a
            if text.find(">", pos, line_end) != -1:
                return True

        # Bare destination (contains zero chars <= ' ' or '\x7f').
        k = idx - 1
        while k >= line_start and text[k] > " " and text[k] != "\x7f":
            k -= 1
        if text.find("](", k + 1, idx) != -1:
            return True
        while k >= line_start and (text[k] == " " or text[k] == "\t"):
            k -= 1
        if k >= line_start:
            if k >= line_start + 1 and text[k - 1] == "]" and text[k] == "(":
                return True
        elif line_start > 0:
            if has_fences is None:
                has_fences = "```" in text or "~~~" in text
            if has_fences:
                return True
            p = line_start - 1
            if text[p] == "\n" and p > 0 and text[p - 1] == "\r":
                p -= 1
            p -= 1
            while p >= 0 and (text[p] == " " or text[p] == "\t"):
                p -= 1
            if p >= 1 and text[p - 1] == "]" and text[p] == "(":
                return True


def _may_have_escaping_ref_link(text: str) -> bool:
    first_colon = text.find("]:")
    if first_colon < 1:
        return False
    pos = first_colon + 2
    while True:
        idx = text.find("../", pos)
        if idx == -1:
            return False
        pos = idx + 3
        k = idx - 1
        while k >= 0 and not text[k].isspace():
            if k >= 1 and text[k - 1] == "]" and text[k] == ":":
                nl_b = text.rfind("\n", 0, k - 1)
                b = nl_b + 1
                lim = min(k - 1, b + 3)
                while b < lim and (text[b] == " " or text[b] == "\t"):
                    b += 1
                if b < k - 1 and text[b] == "[" and text[b + 1] != "^":
                    return True
            k -= 1
        while k >= 0 and (text[k] == " " or text[k] == "\t"):
            k -= 1
        if k >= 0 and text[k] == "\n":
            k -= 1
            if k >= 0 and text[k] == "\r":
                k -= 1
            while k >= 0 and (text[k] == " " or text[k] == "\t"):
                k -= 1
        if k >= 1 and text[k - 1] == "]" and text[k] == ":":
            nl_b = text.rfind("\n", 0, k - 1)
            b = nl_b + 1
            lim = min(k - 1, b + 3)
            while b < lim and (text[b] == " " or text[b] == "\t"):
                b += 1
            if b < k - 1 and text[b] == "[" and text[b + 1] != "^":
                return True


_ESCAPING_LINK_FAST_LF_THRESHOLD = 8192
ESCAPING_REF_LINK_RE = re.compile(
    r"(?m)^[ \t]{0,3}\[(?!\^)[^\[\]\r\n]+\]:(?:[ \t]*\r?\n)?[ \t]*<?([^\s>]*\.\./[^\s>]*)>?"
)


def _collect_lf_fence_intervals_up_to(
    text: str, limit: int
) -> tuple[list[int], list[int]] | None:
    """Collect CommonMark 0..3-space fence `[start, end)` intervals up to `limit` on pure-LF text."""
    next_bt = text.find("```", 0, limit)
    next_tl = text.find("~~~", 0, limit)
    if next_bt == -1 and next_tl == -1:
        return ([], [])

    n = len(text)
    find = text.find
    fence_line_start = VALIDATOR._fence_line_start_if_indented_0_to_3
    starts: list[int] = []
    ends: list[int] = []
    pos = 0

    while pos < limit:
        if 0 <= next_bt < pos:
            next_bt = find("```", pos, limit)
        if 0 <= next_tl < pos:
            next_tl = find("~~~", pos, limit)
        if next_bt == -1:
            cand = next_tl
        elif next_tl == -1:
            cand = next_bt
        else:
            cand = next_bt if next_bt < next_tl else next_tl
        if cand == -1:
            break

        line_start = fence_line_start(text, cand)
        if line_start == -1:
            prev4 = text[0 if cand < 4 else cand - 4 : cand]
            if any(ch in VALIDATOR._EXOTIC_FENCE_CHARS for ch in prev4):
                return None
            nl_b = text.rfind("\n", pos, cand)
            ls = pos if nl_b == -1 else nl_b + 1
            if not text[ls:cand].strip(" \t"):
                # >=4-col space/tab indented fence line: defer to full CommonMark linewise parser.
                return None
            nl = find("\n", cand + 3)
            if nl == -1:
                break
            pos = nl + 1
            continue

        fch = text[cand]
        mend = cand + 3
        while mend < n and text[mend] == fch:
            mend += 1
        flen = mend - cand
        nl = find("\n", mend)
        info_end = n if nl == -1 else nl
        if mend < info_end:
            info = text[mend:info_end]
            if not info.isalnum():
                if any(ch in VALIDATOR._EXOTIC_FENCE_CHARS for ch in info):
                    return None
                if fch == "`" and "`" in info:
                    if nl == -1:
                        break
                    pos = nl + 1
                    continue

        if nl == -1:
            starts.append(line_start)
            ends.append(n)
            break

        needle = ("```" if fch == "`" else "~~~") if flen == 3 else (fch * flen)
        close_search = nl + 1
        closed_end = n
        while close_search < n:
            cc = find(needle, close_search)
            if cc == -1:
                break
            c_ls = fence_line_start(text, cc)
            nl2 = find("\n", cc + flen)
            if c_ls != -1:
                cend = cc + flen
                while cend < n and text[cend] == fch:
                    cend += 1
                line_end2 = n if nl2 == -1 else nl2
                tail = text[cend:line_end2]
                if not tail or not tail.strip(" \t"):
                    closed_end = n if nl2 == -1 else nl2 + 1
                    break
                if any(ch in VALIDATOR._EXOTIC_FENCE_CHARS for ch in tail):
                    return None
            else:
                prev4_c = text[0 if cc < 4 else cc - 4 : cc]
                if any(ch in VALIDATOR._EXOTIC_FENCE_CHARS for ch in prev4_c):
                    return None
                if line_start < cand:
                    nl_b2 = text.rfind("\n", close_search, cc)
                    ls2 = close_search if nl_b2 == -1 else nl_b2 + 1
                    if not text[ls2:cc].strip(" \t"):
                        return None
            if nl2 == -1:
                break
            close_search = nl2 + 1

        starts.append(line_start)
        ends.append(closed_end)
        pos = closed_end

    return (starts, ends)


def _find_escaping_markdown_links(
    text: str, *, want_inline: bool, want_ref: bool
) -> tuple[str, ...]:
    """Extract escaping (`../`) inline and reference-style link targets with fence bisection on >8 KiB LF docs."""
    has_inline_marker = want_inline and "](" in text
    has_ref_marker = want_ref and "]:" in text
    if not has_inline_marker and not has_ref_marker:
        return ()

    check_inline = has_inline_marker and _may_have_escaping_inline_link(text)
    check_ref = has_ref_marker and _may_have_escaping_ref_link(text)
    if not check_inline and not check_ref:
        return ()

    if len(text) > _ESCAPING_LINK_FAST_LF_THRESHOLD and "\r" not in text:
        first_dotdot = text.find("../")
        if first_dotdot == -1:
            return ()
        last_dotdot = text.rfind("../")
        fence_pair = _collect_lf_fence_intervals_up_to(text, last_dotdot + 3)
        if fence_pair is not None:
            fence_starts, fence_ends = fence_pair
            n_fences = len(fence_starts)
            n = len(text)
            inline_hits: list[str] = []
            ref_hits: list[str] = []
            pos = 0
            next_inl = 0 if check_inline else -1
            next_ref = 0 if check_ref else -1
            stripped_budget = 0
            fallback_needed = False

            while pos <= last_dotdot:
                # Leapfrog from block/paragraph boundary `pos` across paragraphs lacking `](` and `]:`.
                while True:
                    if check_inline and 0 <= next_inl < pos:
                        next_inl = text.find("](", pos)
                    if check_ref and 0 <= next_ref < pos:
                        next_ref = text.find("]:", pos)
                    if next_inl == -1:
                        min_m = next_ref
                    elif next_ref == -1:
                        min_m = next_inl
                    else:
                        min_m = next_inl if next_inl < next_ref else next_ref
                    if min_m == -1:
                        pos = last_dotdot + 1
                        break
                    fi_m = bisect_right(fence_starts, min_m) - 1
                    if fi_m >= 0 and min_m < fence_ends[fi_m]:
                        pos = fence_ends[fi_m]
                        continue
                    if min_m > pos:
                        search_m = min_m
                        jump_start = pos
                        while True:
                            pb_m = text.rfind("\n\n", pos, search_m)
                            if pb_m == -1:
                                break
                            fi_pb = bisect_right(fence_starts, pb_m) - 1
                            if fi_pb >= 0 and pb_m < fence_ends[fi_pb]:
                                jump_start = fence_ends[fi_pb]
                                break
                            bs_m = 0
                            km = pb_m - 1
                            while km >= pos and text[km] == "\\":
                                bs_m += 1
                                km -= 1
                            if (bs_m & 1) == 0:
                                jump_start = pb_m + 2
                                break
                            search_m = pb_m
                        if jump_start > pos:
                            pos = jump_start
                    break
                if pos > last_dotdot:
                    break

                idx = text.find("../", pos)
                if idx == -1:
                    break
                fi = bisect_right(fence_starts, idx) - 1
                if fi >= 0 and idx < fence_ends[fi]:
                    pos = fence_ends[fi]
                    continue

                region_start = fence_ends[fi] if fi >= 0 else 0
                region_end = fence_starts[fi + 1] if (fi + 1) < n_fences else n

                search_b = idx
                para_start = region_start
                while True:
                    pb = text.rfind("\n\n", region_start, search_b)
                    if pb == -1:
                        break
                    bs = 0
                    k = pb - 1
                    while k >= region_start and text[k] == "\\":
                        bs += 1
                        k -= 1
                    if (bs & 1) == 0:
                        para_start = pb + 2
                        break
                    search_b = pb

                search_f = idx + 3
                para_end = region_end
                while True:
                    pf = text.find("\n\n", search_f, region_end)
                    if pf == -1:
                        break
                    bs = 0
                    k = pf - 1
                    while k >= region_start and text[k] == "\\":
                        bs += 1
                        k -= 1
                    if (bs & 1) == 0:
                        para_end = pf + 1
                        break
                    search_f = pf + 1

                para = text[para_start:para_end]
                if (
                    "```" in para
                    or "~~~" in para
                    or VALIDATOR._has_non_lf_linebreaks(para)
                ):
                    fallback_needed = True
                    break

                para_may_inl = (
                    check_inline
                    and "](" in para
                    and _may_have_escaping_inline_link(para)
                )
                para_may_ref = (
                    check_ref
                    and "]:" in para
                    and _may_have_escaping_ref_link(para)
                )
                if not para_may_inl and not para_may_ref:
                    pos = para_end
                    continue

                if "    " in para or "\t" in para:
                    if fi >= 0 and text[fence_starts[fi]] == " ":
                        fallback_needed = True
                        break
                    ctx_start = region_start
                    probe = para_start
                    while probe > region_start:
                        nl_prev = text.rfind("\n", region_start, probe - 1)
                        ls = region_start if nl_prev == -1 else nl_prev + 1
                        if ls < para_start and text[ls] not in " \t\n-+*0123456789":
                            ctx_start = ls
                            break
                        if ls <= region_start:
                            break
                        probe = ls
                    stripped_budget += (para_end - ctx_start) + (
                        (para_start - ctx_start) if para_start > ctx_start else 0
                    )
                    if stripped_budget > n:
                        fallback_needed = True
                        break
                    prefix_stripped = (
                        VALIDATOR._strip_fenced_code_blocks(
                            text[ctx_start:para_start]
                        )
                        if para_start > ctx_start
                        else ""
                    )
                    clean_para = VALIDATOR._strip_fenced_code_blocks(
                        text[ctx_start:para_end]
                    )[len(prefix_stripped) :]
                    inline_para = clean_para if (has_inline_marker and "](" in clean_para) else ""
                else:
                    clean_para = para
                    inline_para = para

                if (
                    para_may_inl
                    and "](" in inline_para
                    and (
                        inline_para is para
                        or _may_have_escaping_inline_link(inline_para)
                    )
                ):
                    inline_hits.extend(
                        t
                        for t in VALIDATOR._scan_inline_markdown_links(
                            inline_para, _fences_stripped=True
                        )
                        if "../" in t
                    )
                if (
                    para_may_ref
                    and "]:" in clean_para
                    and (
                        clean_para is para
                        or _may_have_escaping_ref_link(clean_para)
                    )
                ):
                    ref_hits.extend(ESCAPING_REF_LINK_RE.findall(clean_para))
                pos = para_end

            if not fallback_needed:
                return (*inline_hits, *ref_hits)

    inline_out = (
        tuple(t for t in VALIDATOR._scan_inline_markdown_links(text) if "../" in t)
        if check_inline
        else ()
    )
    ref_out = (
        tuple(ESCAPING_REF_LINK_RE.findall(VALIDATOR._strip_fenced_code_blocks(text)))
        if check_ref
        else ()
    )
    return (*inline_out, *ref_out)


class _EscapingInlineLinkScanner:
    """CommonMark-accurate O(N) inline escaping-link (`../`) extractor."""

    @staticmethod
    def findall(text: str) -> list[str]:
        if "../" not in text or "](" not in text:
            return []
        return list(
            _find_escaping_markdown_links(text, want_inline=True, want_ref=False)
        )


ESCAPING_LINK_RE = _EscapingInlineLinkScanner()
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


@functools.lru_cache(maxsize=4)
def _load_manifest_cached(path_str: str, mtime_ns: int, size: int) -> dict:
    with open(path_str, "rb") as fh:
        return json.loads(fh.read())


def load_manifest() -> dict:
    path_str = os.fspath(MANIFEST_PATH)
    st = os.stat(path_str)
    return _load_manifest_cached(path_str, st.st_mtime_ns, st.st_size)


def compute_scenario_set_sha256(manifest: dict) -> str:
    canonical = json.dumps(
        {"dev": manifest["dev"], "test": manifest["test"]},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _trim_trailing_space_bytes(utf8: bytes) -> bytes:
    """Bijective in-place NEON memcmp trim of >=8 KiB trailing 0x20 runs."""
    n = len(utf8)
    if n >= 8_192 and utf8.endswith(_BYTES_SPACE_8K):
        while n >= 32_768 and utf8.endswith(_BYTES_SPACE_32K, 0, n):
            n -= 32_768
        while n >= 8_192 and utf8.endswith(_BYTES_SPACE_8K, 0, n):
            n -= 8_192
        return utf8[:n].rstrip(b" ")
    return utf8


def _count_word_punct_from_utf8(utf8: bytes, is_ascii: bool) -> int:
    """Count WORD_PUNCT_RE matches in C without fastsearch 0x20 collisions or per-token strings."""
    stripped = _trim_trailing_space_bytes(utf8).strip()
    if not stripped:
        return 0
    if len(stripped) >= _UTF8_HYGIENE_SCAN_THRESHOLD and _SPACE_RUN_128 in stripped:
        stripped = b" ".join(stripped.split())
    if is_ascii:
        mapped = stripped.translate(_UTF8_BIT_TOKEN_TRANSLATE)
    else:
        mapped = stripped.translate(_UTF8_BIT_FAST_TRANSLATE)
        if (
            0x3F in mapped
            or b"\xe2\x80\x80" in stripped
            or b"\xe3\x80\x80" in stripped
            or b"\xe1\x9a\x80" in stripped
        ):
            mapped = _NON_ASCII_UTF8_WS_RE.sub(b" ", stripped).translate(
                _UTF8_BIT_TOKEN_TRANSLATE
            )
    n = len(mapped)
    if n <= _BIT_CHUNK_BYTES:
        x = int.from_bytes(mapped, "little")
        return (x.bit_count() >> 1) - (x & (x << 1)).bit_count()
    total = 0
    for offset in range(0, n, _BIT_CHUNK_BYTES):
        if offset and mapped[offset - 1] == 0x81 and mapped[offset] == 0x81:
            total -= 1
        x = int.from_bytes(mapped[offset : offset + _BIT_CHUNK_BYTES], "little")
        total += (x.bit_count() >> 1) - (x & (x << 1)).bit_count()
    return total


def _encode_utf8_trim_spaces(text: str) -> tuple[bytes, int, bool]:
    """Return (rstripped_utf8, full_utf8_byte_len, is_ascii) via bijective NEON memcmp space trim."""
    char_len = len(text)
    utf8 = text.encode("utf-8")
    utf8_len = len(utf8)
    return _trim_trailing_space_bytes(utf8), utf8_len, utf8_len == char_len


def estimate_tokens(text: str) -> int:
    """Deterministic offline BPE-aligned upper-bound token estimator.

    Combines UTF-8 byte density (ceil(utf8_bytes / 3.8)) with word+punctuation
    token count so dense Markdown tables and CLI flags cannot hide under a
    bytes-only heuristic.
    """
    r_utf8, utf8_len, is_ascii = _encode_utf8_trim_spaces(text)
    by_bytes = math.ceil(utf8_len / 3.8)
    by_word_punct = _count_word_punct_from_utf8(r_utf8, is_ascii)
    return max(by_bytes, by_word_punct)


class _TokenStatsDigestCache:
    """Bounded SHA-256 digest-keyed LRU cache for _token_stats_for_text with >64 KiB bypass."""

    def __init__(self, maxsize: int = _CACHE_MAXSIZE) -> None:
        self._maxsize = maxsize
        self._data: OrderedDict[tuple[int, int, bytes], tuple[int, int]] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def __call__(self, text: str) -> tuple[int, int]:
        char_len = len(text)
        r_utf8, utf8_len, is_ascii = _encode_utf8_trim_spaces(text)
        if char_len > _MAX_CACHED_MARKDOWN_CHARS:
            self._misses += 1
            return utf8_len, _count_word_punct_from_utf8(r_utf8, is_ascii)
        key = (char_len, len(r_utf8), _sha256(r_utf8).digest()[:16])
        cached = self._data.get(key)
        if cached is not None:
            self._hits += 1
            self._data.move_to_end(key)
            return cached
        self._misses += 1
        val = (utf8_len, _count_word_punct_from_utf8(r_utf8, is_ascii))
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


def _has_standalone_yaml_fence(text: str, start: int, end: int) -> bool:
    f_pos = start
    while True:
        f_idx = text.find("---", f_pos, end)
        if f_idx == -1:
            return False
        b = f_idx
        while (
            b > start
            and text[b - 1] not in _YAML_LINEBREAK_CHARS
            and text[b - 1].isspace()
        ):
            b -= 1
        if b == start or text[b - 1] in _YAML_LINEBREAK_CHARS:
            a = f_idx + 3
            while (
                a < end
                and text[a] not in _YAML_LINEBREAK_CHARS
                and text[a].isspace()
            ):
                a += 1
            if a == end or text[a] in _YAML_LINEBREAK_CHARS:
                return True
        f_pos = f_idx + 3


def _has_multiline_yaml_description(text: str) -> bool:
    if not text or (not text.startswith(("---", " ", "\t")) and not text[0].isspace()):
        return False
    if "description:" not in text:
        return False
    m0 = _YAML_LINEBREAK_RE.search(text)
    if m0 is None or text[: m0.start()].strip() != "---":
        return False

    n = len(text)
    pos = m0.end()
    in_description = False
    while pos < n:
        if not in_description:
            d_idx = text.find("description:", pos)
            while (
                d_idx != -1
                and d_idx > pos
                and text[d_idx - 1] not in _YAML_LINEBREAK_CHARS
            ):
                d_idx = text.find("description:", d_idx + 12)
            if d_idx == -1:
                return False
            if _has_standalone_yaml_fence(text, pos, d_idx):
                return False
            pos = d_idx

        mb = _YAML_LINEBREAK_RE.search(text, pos)
        line_end = n if mb is None else mb.start()
        next_pos = n if mb is None else mb.end()
        line = text[pos:line_end]

        if in_description:
            stripped = line.strip()
            if stripped == "---":
                return False
            if not stripped:
                pos = next_pos
                continue
            if line[0].isspace():
                return True
            in_description = False
            continue

        match = _YAML_DESC_LINE_RE.match(line)
        if match:
            raw_value = match.group(1).strip()
            if not raw_value or VALIDATOR.YAML_BLOCK_SCALAR_HEADER.fullmatch(raw_value):
                return True
            in_description = True
        pos = next_pos
    return False


def _snap_utf8_start(utf8: bytes, b_pos: int) -> int:
    if b_pos <= 0:
        return 0
    n = len(utf8)
    if b_pos >= n:
        return n
    while b_pos > 0 and 0x80 <= utf8[b_pos] < 0xC0:
        b_pos -= 1
    return b_pos


def _snap_utf8_end(utf8: bytes, b_pos: int) -> int:
    if b_pos <= 0:
        return 0
    n = len(utf8)
    if b_pos >= n:
        return n
    while b_pos < n and 0x80 <= utf8[b_pos] < 0xC0:
        b_pos += 1
    return b_pos


def _byte_to_char_pos(
    utf8: bytes, b_pos: int, is_ascii: bool, cursor: list[int]
) -> int:
    if is_ascii or b_pos <= 0:
        return 0 if b_pos <= 0 else b_pos
    last_b, last_c = cursor
    if b_pos == last_b:
        return last_c
    if b_pos > last_b:
        c_pos = last_c + len(utf8[last_b:b_pos].decode("utf-8"))
        cursor[0] = b_pos
        cursor[1] = c_pos
        return c_pos
    if last_b - b_pos < b_pos:
        c_pos = last_c - len(utf8[b_pos:last_b].decode("utf-8"))
    else:
        c_pos = len(utf8[:b_pos].decode("utf-8"))
    cursor[0] = b_pos
    cursor[1] = c_pos
    return c_pos


def _skip_utf8_ws_forward(low: bytes, idx: int, n_bytes: int) -> int:
    while idx < n_bytes:
        b = low[idx]
        if b in _ASCII_WS_BYTES:
            idx += 1
            continue
        if b >= 0xC2:
            m = _NON_ASCII_UTF8_WS_RE.match(low, idx)
            if m is not None:
                idx = m.end()
                continue
        break
    return idx


def _has_non_ascii_utf8_ws(low: bytes, is_ascii: bool) -> bool:
    if is_ascii:
        return False
    return _NON_ASCII_UTF8_WS_RE.search(low) is not None


def _search_raw_prompt_session_name(
    text: str,
    *,
    _utf8: bytes | None = None,
    _low: bytes | None = None,
    _has_underscore: bool | None = None,
) -> re.Match[str] | None:
    """Linear-time O(N) bytes-prefiltered matcher for RAW_PROMPT_SESSION_NAME_RE.

    Across all 1,114,112 Unicode codepoints, only U+0130 ('İ'), U+0131 ('ı'),
    U+017F ('ſ'), and U+212A ('K') match ASCII letters ('i', 's', 'k') under
    Python `re.IGNORECASE`. The pre-filter needles `on.name`, `on_name`,
    `onname`, `prompt.`, and `prompt?.` contain none of ('i', 's', 'k'), so
    C `memmem` on `utf8.lower()` is 100% sound for every Unicode string.
    """
    if _utf8 is None:
        if "m" not in text and "M" not in text:
            return None
        utf8 = text.encode("utf-8")
    else:
        utf8 = _utf8
        if _low is None and b"m" not in utf8 and b"M" not in utf8:
            return None

    low = utf8.lower() if _low is None else _low
    n_chars = len(text)
    is_ascii = len(utf8) == n_chars
    has_special_icase = not is_ascii and (
        (b"\xc4" in utf8 and (b"\xc4\xb0" in utf8 or b"\xc4\xb1" in utf8))
        or b"\xc5\xbf" in utf8
    )
    has_dot = b"." in low
    has_us = (b"_" in low) if _has_underscore is None else _has_underscore
    if not has_special_icase:
        has_on_dot = has_dot and b"neatlogs.session.name" in low
        has_on_us = has_us and b"session_name" in low
        has_on_cam = b"sessionname" in low
    else:
        has_on_dot = has_dot and b"on.name" in low
        has_on_us = has_us and b"on_name" in low
        has_on_cam = b"onname" in low
    has_prompt_dot = (
        has_dot
        and b"prompt" in low
        and (b"prompt." in low or b"prompt?." in low)
    )
    if not (has_on_dot or has_on_us or has_on_cam or has_prompt_dot):
        return None

    n_bytes = len(low)
    best_match: re.Match[str] | None = None

    def _record_window(b_start: int, b_end: int, cursor: list[int]) -> bool:
        nonlocal best_match
        bs = _snap_utf8_start(utf8, b_start)
        be = _snap_utf8_end(utf8, b_end)
        cs = _byte_to_char_pos(utf8, bs, is_ascii, cursor)
        if best_match is not None and cs > best_match.start():
            return True
        ce = _byte_to_char_pos(utf8, be, is_ascii, cursor)
        m = RAW_PROMPT_SESSION_NAME_RE.search(
            text, max(0, cs - 4), min(n_chars, ce + 64)
        )
        if m is not None and (
            best_match is None or m.start() < best_match.start()
        ):
            best_match = m
            return True
        return False

    has_u_ws = _has_non_ascii_utf8_ws(low, is_ascii)
    if has_u_ws:
        cand1_re = _RAW_PROMPT_CAND1_UTF8_WS_RE
        cand2_re = _RAW_PROMPT_CAND2_UTF8_WS_RE
        cand3_re = _RAW_PROMPT_CAND3_UTF8_WS_RE
        slice_re = _PROMPT_SLICE_SUFFIX_UTF8_WS_RE
    else:
        cand1_re = _RAW_PROMPT_CAND1_FAST_RE
        cand2_re = _RAW_PROMPT_CAND2_FAST_RE
        cand3_re = _RAW_PROMPT_CAND3_FAST_RE
        slice_re = _PROMPT_SLICE_SUFFIX_FAST_RE

    def _scan_fast_range(range_start: int, range_end: int) -> None:
        if range_start >= range_end:
            return
        if has_on_dot and b"neatlogs.session.name" in low[range_start:range_end]:
            cursor = [0, 0]
            for cm in cand1_re.finditer(low, range_start, range_end):
                bs = cm.start()
                if bs == 0 or low[bs - 1] not in (0x22, 0x27):
                    continue
                if _record_window(bs - 1, cm.end(), cursor):
                    break
        if has_on_us and b"session_name" in low[range_start:range_end]:
            cursor = [0, 0]
            for cm in cand2_re.finditer(low, range_start, range_end):
                if _record_window(cm.start(), cm.end(), cursor):
                    break
        if has_on_cam and b"sessionname" in low[range_start:range_end]:
            cursor = [0, 0]
            for cm in cand3_re.finditer(low, range_start, range_end):
                if _record_window(cm.start(), cm.end(), cursor):
                    break
        if has_prompt_dot:
            for needle in _PROMPT_SLICE_LOW_NEEDLES:
                p = low.find(needle, range_start, range_end)
                if p == -1:
                    continue
                cursor = [0, 0]
                nlen = len(needle)
                while p != -1:
                    scan_pos = p + nlen
                    q = p
                    if p > 0 and low[p - 1] in _ASCII_WORD_BYTES:
                        if low.endswith(b"user_", 0, p):
                            q = p - 5
                        elif low.endswith((b"raw_", b"user"), 0, p):
                            q = p - 4
                        elif low.endswith(b"raw", 0, p):
                            q = p - 3
                        else:
                            p = low.find(needle, scan_pos, range_end)
                            continue
                        if q > 0 and low[q - 1] in _ASCII_WORD_BYTES:
                            p = low.find(needle, scan_pos, range_end)
                            continue
                    sm = slice_re.match(low, p, range_end)
                    if sm is None:
                        p = low.find(needle, scan_pos, range_end)
                        continue
                    r = q
                    if q >= 2 and low[q - 1] == 0x2E:
                        r = q - 1
                        while r > 0 and (
                            low[r - 1] in _ASCII_WORD_BYTES or low[r - 1] >= 0x80
                        ):
                            r -= 1
                    if _record_window(max(0, r - 4), sm.end(), cursor):
                        break
                    p = low.find(needle, scan_pos, range_end)

    if not has_special_icase:
        _scan_fast_range(0, n_bytes)
        return best_match

    # Localized `{İ, ı, ſ}` window scanning (`\xc4[\xb0\xb1]|\xc5\xbf`):
    # coalesce ±96-byte logical-line windows around `{İ, ı, ſ}` hits, while still
    # covering any `{İ, ı, ſ}`-free prefix/suffix via `_scan_fast_range`.
    first_sm = _SPECIAL_ICASE_UTF8_RE.search(utf8)
    if first_sm is None:
        _scan_fast_range(0, n_bytes)
        return best_match

    last_c4 = utf8.rfind(b"\xc4")
    last_c5 = utf8.rfind(b"\xc5\xbf")
    last_spec = max(last_c4, last_c5)
    first_spec = first_sm.start()

    # Expand localized `{İ, ı, ſ}` envelope across ±96 bytes + logical line / whitespace.
    spec_s = max(0, first_spec - 96)
    nl_b = utf8.rfind(b"\n", max(0, first_spec - 4096), first_spec)
    if nl_b != -1 and nl_b + 1 < spec_s:
        spec_s = nl_b + 1
    for _ in range(2):
        while spec_s > 0 and low[spec_s - 1] in _ASCII_WS_BYTES:
            spec_s -= 1
        spec_s = max(0, spec_s - 64)

    spec_e = min(n_bytes, last_spec + 98)
    nl_a = utf8.find(b"\n", last_spec, min(n_bytes, last_spec + 4096))
    if nl_a != -1 and nl_a > spec_e:
        spec_e = nl_a
    for _ in range(2):
        spec_e = _skip_utf8_ws_forward(low, spec_e, n_bytes)
        spec_e = min(n_bytes, spec_e + 64)

    if spec_s > 0:
        _scan_fast_range(0, min(n_bytes, spec_s + 96))
    if best_match is not None and best_match.start() == 0:
        return best_match

    if has_u_ws:
        sc1_re = _RAW_PROMPT_SPEC_CAND1_UTF8_WS_RE
        sc2_re = _RAW_PROMPT_SPEC_CAND2_UTF8_WS_RE
        sc3_re = _RAW_PROMPT_SPEC_CAND3_UTF8_WS_RE
        ssl_re = _PROMPT_SLICE_SPEC_UTF8_WS_RE
    else:
        sc1_re = _RAW_PROMPT_SPEC_CAND1_FAST_RE
        sc2_re = _RAW_PROMPT_SPEC_CAND2_FAST_RE
        sc3_re = _RAW_PROMPT_SPEC_CAND3_FAST_RE
        ssl_re = _PROMPT_SLICE_SPEC_FAST_RE

    # When `[spec_s, spec_e]` is large, coalesce ±96-byte logical-line windows around `{İ, ı, ſ}`
    # via leaping `.search(...)`; if `{İ, ı, ſ}` is dense (>16 steps), hand `[ws_cur, spec_e]`
    # directly to the C `fastsearch` `{İ, ı, ſ}` bytes regexes in one pass without per-hit Python objects.
    can_fstring = b"{" in low and b"}" in low and (b'f"' in low or b"f'" in low)
    windows: list[tuple[int, int]] = []
    if spec_e - spec_s <= 4096:
        windows.append((spec_s, spec_e))
    else:
        ws_cur = -1
        we_cur = -1
        steps = 0
        probe_pos = spec_s
        while probe_pos < spec_e:
            sm_hit = _SPECIAL_ICASE_UTF8_RE.search(utf8, probe_pos, spec_e)
            if sm_hit is None:
                break
            steps += 1
            if steps > 16:
                if we_cur == -1:
                    ws_cur = spec_s
                we_cur = spec_e
                break
            hs = sm_hit.start()
            he = sm_hit.end()
            w0 = max(spec_s, hs - 96)
            nl_p = utf8.rfind(b"\n", max(spec_s, hs - 512), hs)
            if nl_p != -1 and nl_p + 1 < w0:
                w0 = nl_p + 1
            elif can_fstring:
                nl_line = utf8.rfind(b"\n", spec_s, hs)
                ls_line = spec_s if nl_line == -1 else nl_line + 1
                if b'f"' in low[ls_line:hs] or b"f'" in low[ls_line:hs]:
                    w0 = ls_line
            for _ in range(2):
                while w0 > spec_s and (
                    low[w0 - 1] in _ASCII_WS_BYTES
                    or low[w0 - 1] in _ASCII_WORD_BYTES
                    or low[w0 - 1] >= 0x80
                    or low[w0 - 1] == 0x2E
                ):
                    w0 -= 1
                w0 = max(spec_s, w0 - 48)
            w1 = min(spec_e, he + 96)
            nl_f = utf8.find(b"\n", he, min(spec_e, he + 512))
            if nl_f != -1 and nl_f > w1:
                w1 = nl_f
            for _ in range(2):
                w1 = min(spec_e, _skip_utf8_ws_forward(low, w1, spec_e) + 48)
            if can_fstring and (b'f"' in low[w0:w1] or b"f'" in low[w0:w1]):
                nl_full = utf8.find(b"\n", he, spec_e)
                w1 = spec_e if nl_full == -1 else max(w1, nl_full)
            if we_cur != -1 and w0 <= we_cur + 64:
                if w1 > we_cur:
                    we_cur = w1
            else:
                if we_cur != -1:
                    windows.append((ws_cur, we_cur))
                ws_cur = w0
                we_cur = w1
            probe_pos = we_cur
        if we_cur != -1:
            windows.append((ws_cur, we_cur))

    # Also cover any pure-ASCII matches in gaps between localized `{İ, ı, ſ}` windows and trailing suffix.
    gap_prev = spec_s
    for iv_s, iv_e in windows:
        if iv_s > gap_prev:
            _scan_fast_range(max(0, gap_prev - 64), min(n_bytes, iv_s + 64))
        gap_prev = iv_e
        for sc_re, active, back_pad in (
            (sc1_re, has_on_dot, 28),
            (sc2_re, has_on_us, 18),
            (sc3_re, has_on_cam, 18),
        ):
            if not active:
                continue
            cursor = [0, 0]
            for cm in sc_re.finditer(low, iv_s, iv_e):
                if _record_window(max(0, cm.start() - back_pad), cm.end(), cursor):
                    break
        if has_prompt_dot:
            cursor = [0, 0]
            for sm in ssl_re.finditer(low, iv_s, iv_e):
                r = sm.start()
                while r > 0 and (
                    low[r - 1] in _ASCII_WORD_BYTES or low[r - 1] >= 0x80
                ):
                    r -= 1
                if r >= 2 and low[r - 1] == 0x2E:
                    r -= 1
                    while r > 0 and (
                        low[r - 1] in _ASCII_WORD_BYTES or low[r - 1] >= 0x80
                    ):
                        r -= 1
                if _record_window(max(0, r - 4), sm.end(), cursor):
                    break
    if spec_e < n_bytes or gap_prev < spec_e:
        _scan_fast_range(max(0, gap_prev - 64), n_bytes)

    return best_match


def _wf_window_start(text: str, wf_pos: int, floor_pos: int) -> int:
    ws = wf_pos - 330
    if ws <= floor_pos:
        return floor_pos
    for _ in range(5):
        while ws > floor_pos and text[ws - 1].isspace():
            ws -= 1
        ws -= 140
        if ws <= floor_pos:
            return floor_pos
    while ws > floor_pos and text[ws - 1].isspace():
        ws -= 1
    return ws


def _search_root_trace_workflow_pair(text: str) -> re.Match[str] | None:
    """Scan coalesced `[win_start(cur), cur]` intervals around `neatlogs.workflow.name` hits."""
    first_wf = text.find("neatlogs.workflow.name")
    if first_wf == -1:
        return None
    last_wf = text.rfind("neatlogs.workflow.name")
    if last_wf <= 0:
        return None

    scan_start = _wf_window_start(text, first_wf, 0)
    n = len(text)
    first_b1 = text.find("neatlogs.trace", scan_start, last_wf)
    has_b1 = first_b1 != -1
    first_p = text.find("(", scan_start, last_wf)
    has_b2 = False
    has_b3 = False
    paren_start = scan_start
    paren_end = last_wf
    if first_p != -1:
        last_p = text.rfind("(", first_p, last_wf)
        paren_start = max(scan_start, first_p - 16)
        while paren_start > scan_start and text[paren_start - 1].isspace():
            paren_start -= 1
        paren_start = max(scan_start, paren_start - 16)
        p_after = last_p + 1
        for _ in range(5):
            while p_after < last_wf and text[p_after].isspace():
                p_after += 1
            p_after = min(last_wf, p_after + 220)
        paren_end = p_after
        has_b2 = text.find("trace", paren_start, paren_end) != -1
        has_b3 = (
            text.find("S", paren_start, paren_end) != -1
            and text.find("StartSpan", paren_start, paren_end) != -1
        )
    if not (has_b1 or has_b2 or has_b3):
        return None

    active_start = last_wf
    active_opener_end = scan_start
    if has_b1:
        if first_b1 < active_start:
            active_start = first_b1
        last_b1 = text.rfind("neatlogs.trace", first_b1, last_wf)
        if last_b1 + 14 > active_opener_end:
            active_opener_end = last_b1 + 14
    if has_b2 or has_b3:
        if paren_start < active_start:
            active_start = paren_start
        if paren_end > active_opener_end:
            active_opener_end = paren_end

    wf_scan_end = min(last_wf + 22, active_opener_end + 380)
    intervals: list[tuple[int, int]] = []
    wf_pos = text.find("neatlogs.workflow.name", active_start, wf_scan_end)
    prev_start = -1
    prev_end = -1
    while wf_pos != -1:
        floor_p = active_start if prev_end == -1 else prev_end
        ws = _wf_window_start(text, wf_pos, floor_p)
        if prev_end != -1 and ws <= prev_end + 512:
            prev_end = wf_pos
        else:
            if prev_end != -1:
                intervals.append((prev_start, prev_end))
            prev_start = ws
            prev_end = wf_pos
        wf_pos = text.find("neatlogs.workflow.name", wf_pos + 22, wf_scan_end)
    if prev_end != -1:
        intervals.append((prev_start, prev_end))

    for iv_start, iv_end in intervals:
        best_match: re.Match[str] | None = None
        iv_b1 = has_b1 and text.find("neatlogs.trace", iv_start, iv_end) != -1
        iv_p = (has_b2 or has_b3) and text.find("(", iv_start, iv_end) != -1
        iv_b2 = iv_p and has_b2 and text.find("trace", iv_start, iv_end) != -1
        iv_b3 = (
            iv_p
            and has_b3
            and text.find("S", iv_start, iv_end) != -1
            and text.find("StartSpan", iv_start, iv_end) != -1
        )
        for active, call_re in (
            (iv_b1, _CALL_OPEN_B1_RE),
            (iv_b2, _CALL_OPEN_B2_RE),
            (iv_b3, _CALL_OPEN_B3_RE),
        ):
            if not active:
                continue
            for cm in call_re.finditer(text, iv_start, iv_end):
                cm_start = cm.start()
                if best_match is not None and cm_start >= best_match.start():
                    break
                cm_end = cm.end()
                title = cm.group(2)
                win = 348 if ("trace" in title or "StartSpan" in title) else 265
                wf_hit = text.rfind(
                    "neatlogs.workflow.name", cm_end, min(n, cm_end + win)
                )
                if wf_hit == -1:
                    continue
                i = wf_hit + 22
                if i < n and text[i] in ('"', "'"):
                    i += 1
                while i < n and text[i].isspace():
                    i += 1
                if i < n and text[i] in (",", ":", "="):
                    i += 1
                while i < n and text[i].isspace():
                    i += 1
                search_end = min(n, i + 84)
                m = ROOT_TRACE_WORKFLOW_PAIR_RE.search(text, cm_start, search_end)
                if m is not None and (
                    best_match is None or m.start() < best_match.start()
                ):
                    best_match = m
        if best_match is not None:
            return best_match
    return None


def _search_fixed_generic_root(
    text: str,
    *,
    _utf8: bytes | None = None,
    _low: bytes | None = None,
) -> re.Match[str] | None:
    """Pre-filter FIXED_GENERIC_ROOT_RE on exact generic root title literals + literal-prefixed bytes."""
    if _utf8 is None:
        if "(" not in text:
            return None
        has_dq = '"' in text
        has_sq = "'" in text
        if not (has_dq or has_sq):
            return None
        utf8 = text.encode("utf-8")
    else:
        utf8 = _utf8
        if b"(" not in utf8:
            return None
        has_dq = b'"' in utf8
        has_sq = b"'" in utf8
        if not (has_dq or has_sq):
            return None

    low = utf8.lower() if _low is None else _low
    has_generic_title = (
        has_dq and any(needle in low for needle in _GENERIC_ROOT_DQ_LOW_BYTES)
    ) or (
        has_sq and any(needle in low for needle in _GENERIC_ROOT_SQ_LOW_BYTES)
    )
    if not has_generic_title:
        return None

    n_chars = len(text)
    is_ascii = len(utf8) == n_chars
    best_match: re.Match[str] | None = None

    if b"\xc5\xbf" not in utf8:
        has_b1 = b"neatlogs.trace" in low
        has_b2 = b"{" in low and b"name" in low and b"trace" in low
        has_b3 = b"startspan" in low
        if not (has_b1 or has_b2 or has_b3):
            return None
        if _has_non_ascii_utf8_ws(low, is_ascii):
            b1_re = _GENERIC_ROOT_B1_UTF8_WS_RE
            b2_re = _GENERIC_ROOT_B2_UTF8_WS_RE
            b3_re = _GENERIC_ROOT_B3_UTF8_WS_RE
        else:
            b1_re = _GENERIC_ROOT_B1_FAST_RE
            b2_re = _GENERIC_ROOT_B2_FAST_RE
            b3_re = _GENERIC_ROOT_B3_FAST_RE
        for active, b_re in (
            (has_b1, b1_re),
            (has_b2, b2_re),
            (has_b3, b3_re),
        ):
            if not active:
                continue
            cursor = [0, 0]
            for bm in b_re.finditer(low):
                bs = _snap_utf8_start(utf8, bm.start())
                be = _snap_utf8_end(utf8, bm.end())
                cs = _byte_to_char_pos(utf8, bs, is_ascii, cursor)
                if best_match is not None and cs > best_match.start():
                    break
                ce = _byte_to_char_pos(utf8, be, is_ascii, cursor)
                m = FIXED_GENERIC_ROOT_RE.search(
                    text, max(0, cs - 16), min(n_chars, ce + 4)
                )
                if m is not None:
                    if best_match is None or m.start() < best_match.start():
                        best_match = m
                    break
        return best_match

    if b"trace" not in low and not (b"tart" in low and b"pan" in low):
        return None
    n_bytes = len(low)
    for needle in _GENERIC_ROOT_TITLE_LOW_BYTES:
        if needle not in low:
            continue
        cursor = [0, 0]
        scan_pos = 0
        nlen = len(needle)
        while True:
            hit = low.find(needle, scan_pos)
            if hit == -1:
                break
            scan_pos = hit + nlen
            win_b = hit
            for _ in range(4):
                while win_b > 0 and low[win_b - 1] in _ASCII_WS_BYTES:
                    win_b -= 1
                win_b = max(0, win_b - 160)
            bs = _snap_utf8_start(utf8, win_b)
            be = _snap_utf8_end(utf8, min(n_bytes, hit + 24))
            cs = _byte_to_char_pos(utf8, bs, is_ascii, cursor)
            if best_match is not None and cs >= best_match.start():
                break
            ce = _byte_to_char_pos(utf8, be, is_ascii, cursor)
            m = FIXED_GENERIC_ROOT_RE.search(text, cs, ce)
            if m is not None and (best_match is None or m.start() < best_match.start()):
                best_match = m
    return best_match


def _expand_logical_line_start(text: str, pos: int) -> tuple[int, bool]:
    sb = pos
    has_fold = False
    while True:
        nl_b = text.rfind("\n", 0, sb)
        if nl_b == -1:
            return 0, has_fold
        if nl_b > 0 and text[nl_b - 1] == "\\":
            sb = nl_b - 1
            has_fold = True
        elif nl_b > 1 and text[nl_b - 1] == "\r" and text[nl_b - 2] == "\\":
            sb = nl_b - 2
            has_fold = True
        else:
            return nl_b + 1, has_fold


def _expand_logical_line_end(text: str, pos: int, n: int) -> tuple[int, bool]:
    sf = pos
    has_fold = False
    while True:
        nl_a = text.find("\n", sf)
        if nl_a == -1:
            return n, has_fold
        if (nl_a > 0 and text[nl_a - 1] == "\\") or (
            nl_a > 1 and text[nl_a - 1] == "\r" and text[nl_a - 2] == "\\"
        ):
            sf = nl_a + 1
            has_fold = True
        else:
            return nl_a, has_fold


def _step_back_nli_token_bridge(text: str, log_start: int, n: int) -> int:
    if log_start <= 0:
        return 0
    p = log_start - 1
    while p >= 0:
        ch = text[p]
        if (
            ch.isspace()
            or ch in ('"', "'", ":", "=")
            or (ch == "\\" and p + 1 < n and text[p + 1] in ("\n", "\r"))
        ):
            p -= 1
        else:
            break
    if p >= 13 and text[p - 13 : p + 1] == "NEATLOGS_TOKEN":
        return _expand_logical_line_start(text, p - 13)[0]
    return log_start


def _has_word_bounded_nli_utf8(buf: bytes) -> bool:
    """Return True if `buf` contains `nli_[A-Za-z0-9_-]` not preceded by ASCII `[A-Za-z0-9_]`."""
    n = len(buf)
    pos = 0
    while True:
        idx = buf.find(b"nli_", pos)
        if idx == -1 or idx + 4 >= n:
            return False
        if buf[idx + 4] in _NLI_TOKEN_BYTES and (
            idx == 0 or buf[idx - 1] not in _ASCII_WORD_BYTES
        ):
            return True
        pos = idx + 4


def _find_word_bounded_nli(text: str, start: int, end: int, n: int) -> int:
    """Find next `nli_[A-Za-z0-9_-]` in `text[start:end]` conservative on non-ASCII `>= 0x80`."""
    pos = start
    while pos < end:
        idx = text.find("nli_", pos, end)
        if idx == -1:
            return -1
        if idx + 4 < n and text[idx + 4] in _NLI_TOKEN_CHARS and (
            idx == 0 or text[idx - 1] not in _NLI_ASCII_WORD_CHARS
        ):
            return idx
        pos = idx + 4
    return -1


def _rfind_word_bounded_nli(text: str, start: int, end: int, n: int) -> int:
    """Reverse-find last `nli_[A-Za-z0-9_-]` in `text[start:end]` conservative on non-ASCII `>= 0x80`."""
    hi = end
    while hi > start:
        idx = text.rfind("nli_", start, hi)
        if idx == -1:
            return -1
        if idx + 4 < n and text[idx + 4] in _NLI_TOKEN_CHARS and (
            idx == 0 or text[idx - 1] not in _NLI_ASCII_WORD_CHARS
        ):
            return idx
        hi = idx + 3
    return -1


def _search_nli_key_in_cli(text: str) -> re.Match[str] | None:
    """LHS-anchored, `[first_nli, last_nli]`-clamped logical-line matcher for NLI_KEY_IN_CLI_RE."""
    n = len(text)
    if n < 5:
        return None
    us = 0
    first_nli = -1
    for _ in range(6):
        us = text.find("_", us)
        if us == -1:
            return None
        if (
            us >= 3
            and us + 1 < n
            and text[us - 3 : us] == "nli"
            and text[us + 1] in _NLI_TOKEN_CHARS
            and (us == 3 or text[us - 4] not in _NLI_ASCII_WORD_CHARS)
        ):
            first_nli = us - 3
            break
        us += 1
    else:
        first_nli = _find_word_bounded_nli(text, max(0, us - 4), n, n)
    if first_nli == -1:
        return None

    last_nli = _rfind_word_bounded_nli(text, first_nli, n, n)
    if last_nli == -1:
        return None
    first_log_start, _ = _expand_logical_line_start(text, first_nli)
    clamp_start = _step_back_nli_token_bridge(text, first_log_start, n)
    clamp_end, _ = _expand_logical_line_end(text, min(n, last_nli + 5), n)

    has_nt = (
        text.find("T", clamp_start, clamp_end) != -1
        and text.find("NEATLOGS_TOKEN", clamp_start, clamp_end) != -1
    )
    has_nl = text.find("neatlogs", clamp_start, clamp_end) != -1
    has_dollar = text.find("$", clamp_start, clamp_end) != -1
    has_b1 = has_dollar and text.find("$BASE", clamp_start, clamp_end) != -1
    has_b2 = has_dollar and text.find("${BASE", clamp_start, clamp_end) != -1
    if not (has_nt or has_nl or has_b1 or has_b2):
        return None

    next_nt = text.find("NEATLOGS_TOKEN", clamp_start, clamp_end) if has_nt else -1
    next_nl = text.find("neatlogs", clamp_start, clamp_end) if has_nl else -1
    next_b1 = text.find("$BASE", clamp_start, clamp_end) if has_b1 else -1
    next_b2 = text.find("${BASE", clamp_start, clamp_end) if has_b2 else -1
    next_nli = first_nli
    cur = clamp_start

    while cur < clamp_end:
        if 0 <= next_nt < cur:
            next_nt = text.find("NEATLOGS_TOKEN", cur, clamp_end)
        if 0 <= next_nl < cur:
            next_nl = text.find("neatlogs", cur, clamp_end)
        if 0 <= next_b1 < cur:
            next_b1 = text.find("$BASE", cur, clamp_end)
        if 0 <= next_b2 < cur:
            next_b2 = text.find("${BASE", cur, clamp_end)

        lhs_pos = -1
        for cand in (next_nt, next_nl, next_b1, next_b2):
            if cand != -1 and (lhs_pos == -1 or cand < lhs_pos):
                lhs_pos = cand
        if lhs_pos == -1:
            return None

        log_start, fold_b = _expand_logical_line_start(text, lhs_pos)
        log_end, fold_f = _expand_logical_line_end(text, lhs_pos + 4, n)
        if log_end > clamp_end:
            log_end = clamp_end
        cur = log_end + 1

        if 0 <= next_nli < log_start:
            next_nli = _find_word_bounded_nli(text, log_start, clamp_end, n)
        if next_nli == -1:
            return None

        if next_nli < log_end:
            raw_logical = text[log_start:log_end]
            folded_line = (
                _FOLDED_BACKSLASH_NEWLINE_RE.sub(" ", raw_logical)
                if (fold_b or fold_f or "\\" in raw_logical)
                else raw_logical
            )
            am = (
                _NLI_TOKEN_ASSIGN_RE.search(folded_line)
                if "NEATLOGS_TOKEN" in folded_line
                else None
            )
            pm = (
                _NLI_CLI_PREFIX_RE.search(folded_line)
                if ("neatlogs" in folded_line or "BASE" in folded_line)
                else None
            )
            if pm is not None:
                last_tok: re.Match[str] | None = None
                for tok_m in _NLI_WORD_TOKEN_RE.finditer(folded_line, pm.end()):
                    last_tok = tok_m
                if last_tok is not None:
                    if am is not None and am.start() <= pm.start():
                        return am
                    bm = NLI_KEY_IN_CLI_RE.match(
                        folded_line, pm.start(), last_tok.end()
                    )
                    if bm is not None:
                        return bm
            if am is not None:
                return am

        # Check forward cross-line NEATLOGS_TOKEN assignment bridge at end of `[log_start, log_end)`.
        if has_nt:
            last_nt = text.rfind("NEATLOGS_TOKEN", log_start, log_end)
            if last_nt != -1:
                p = last_nt + 14
                while p < clamp_end:
                    ch = text[p]
                    if (
                        ch.isspace()
                        or ch in ('"', "'", ":", "=")
                        or (ch == "\\" and p + 1 < n and text[p + 1] in ("\n", "\r"))
                    ):
                        p += 1
                    else:
                        break
                if (
                    p + 4 < n
                    and text.startswith("nli_", p)
                    and text[p + 4] in _NLI_TOKEN_CHARS
                ):
                    ext_end, _ = _expand_logical_line_end(text, p + 4, n)
                    raw_cross = text[log_start:ext_end]
                    folded_cross = (
                        _FOLDED_BACKSLASH_NEWLINE_RE.sub(" ", raw_cross)
                        if "\\" in raw_cross
                        else raw_cross
                    )
                    cross_am = _NLI_TOKEN_ASSIGN_RE.search(folded_cross)
                    if cross_am is not None:
                        return cross_am

        # Dual-anchor leapfrog across `nli_`-free gaps to the next word-bounded `nli_` logical block.
        if 0 <= next_nli < cur:
            next_nli = _find_word_bounded_nli(text, cur, clamp_end, n)
            if next_nli == -1:
                return None
        if next_nli > cur:
            nli_log_start, _ = _expand_logical_line_start(text, next_nli)
            nli_entry = (
                _step_back_nli_token_bridge(text, nli_log_start, n)
                if has_nt
                else nli_log_start
            )
            if nli_entry > cur:
                cur = nli_entry

    return None


_DISALLOWED_CLI_DIGEST_CACHE: OrderedDict[tuple[int, int, bytes], tuple[str, ...]] = OrderedDict()
_DEFAULT_FIND_DISALLOWED_CLI_UNCACHED = getattr(
    VALIDATOR, "_find_disallowed_cli_040_commands_uncached", None
)


_NEATLOGS_CLI_UTF8_PRE_RE = re.compile(rb"neatlogs(?:[ \t\\]|-cli)")


def _may_have_disallowed_cli_utf8(
    stripped_utf8: bytes, *, has_neatlogs: bool, has_slash: bool
) -> bool:
    return (
        (
            has_neatlogs
            and _NEATLOGS_CLI_UTF8_PRE_RE.search(stripped_utf8) is not None
        )
        or (b"$" in stripped_utf8 and b"BASE" in stripped_utf8)
        or (has_slash and b"`" in stripped_utf8)
    )


def _find_disallowed_cli_040_for_grader(
    text: str,
    *,
    _skip_subcache: bool = False,
    _utf8: bytes | None = None,
    _stripped_utf8: bytes | None = None,
    _digest: bytes | None = None,
    _has_neatlogs: bool | None = None,
    _has_slash: bool | None = None,
) -> tuple[str, ...]:
    """Run disallowed CLI 0.4.0 check without retaining raw strings in global LRU memory."""
    uncached_fn = getattr(VALIDATOR, "_find_disallowed_cli_040_commands_uncached", None)
    if uncached_fn is None:
        return tuple(VALIDATOR.find_disallowed_cli_040_commands(text))
    if (
        uncached_fn is _DEFAULT_FIND_DISALLOWED_CLI_UNCACHED
        and _stripped_utf8 is not None
    ):
        hn = (b"neatlogs" in _stripped_utf8) if _has_neatlogs is None else _has_neatlogs
        hs = (b"/" in _stripped_utf8) if _has_slash is None else _has_slash
        if not _may_have_disallowed_cli_utf8(
            _stripped_utf8, has_neatlogs=hn, has_slash=hs
        ):
            return ()
    char_len = len(text)
    if _skip_subcache or char_len > _MAX_CACHED_MARKDOWN_CHARS:
        return tuple(uncached_fn(text))
    utf8 = _encode_utf8_trim_spaces(text)[0] if _utf8 is None else _utf8
    if _digest is None:
        if (
            uncached_fn is _DEFAULT_FIND_DISALLOWED_CLI_UNCACHED
            and _stripped_utf8 is None
            and not _may_have_disallowed_cli_utf8(
                utf8,
                has_neatlogs=(b"neatlogs" in utf8),
                has_slash=(b"/" in utf8),
            )
        ):
            return ()
        _digest = _sha256(utf8).digest()[:16]
    key = (char_len, len(utf8), _digest)
    cached = _DISALLOWED_CLI_DIGEST_CACHE.get(key)
    if cached is not None:
        _DISALLOWED_CLI_DIGEST_CACHE.move_to_end(key)
        return cached
    res = tuple(uncached_fn(text))
    _DISALLOWED_CLI_DIGEST_CACHE[key] = res
    if len(_DISALLOWED_CLI_DIGEST_CACHE) > _CACHE_MAXSIZE:
        _DISALLOWED_CLI_DIGEST_CACHE.popitem(last=False)
    return res


def _grade_output_hygiene_with_utf8(
    text: str,
    utf8: bytes,
    stripped_utf8: bytes,
    *,
    is_skill_manifest: bool,
    disabled_rules: set[str] | frozenset[str],
    _skip_cli_subcache: bool,
    _digest: bytes | None,
) -> list[tuple[str, str]]:
    violations: list[tuple[str, str]] = []
    stripped_lower: bytes | None = None
    has_underscore = b"_" in stripped_utf8
    has_neatlogs = b"neatlogs" in stripped_utf8
    has_slash = b"/" in stripped_utf8

    if "raw_prompt_session_title" not in disabled_rules:
        if b"m" in stripped_utf8 or b"M" in stripped_utf8:
            stripped_lower = stripped_utf8.lower()
            m = _search_raw_prompt_session_name(
                text,
                _utf8=utf8,
                _low=stripped_lower if stripped_utf8 is utf8 else None,
                _has_underscore=has_underscore if stripped_utf8 is utf8 else None,
            )
            if m:
                violations.append(("raw_prompt_session_title", m.group(0)))

    if "forbidden_sdk_identifier" not in disabled_rules:
        if (
            VALIDATOR.FORBIDDEN_SDK_IDENTIFIERS
            is VALIDATOR._DEFAULT_FORBIDDEN_SDK_IDENTIFIERS
        ):
            may_have_forbidden_sdk = (
                (b"session" in stripped_lower and b"fields" in stripped_lower)
                if stripped_lower is not None
                else (
                    (has_underscore and b"session_custom_fields" in stripped_utf8)
                    or (
                        b"CustomFields" in stripped_utf8
                        and (
                            b"sessionCustomFields" in stripped_utf8
                            or b"SessionCustomFields" in stripped_utf8
                        )
                    )
                )
            )
            if may_have_forbidden_sdk and (
                (has_underscore and b"session_custom_fields" in stripped_utf8)
                or (
                    b"CustomFields" in stripped_utf8
                    and (
                        b"sessionCustomFields" in stripped_utf8
                        or b"SessionCustomFields" in stripped_utf8
                    )
                )
            ):
                m = VALIDATOR.FORBIDDEN_SDK_IDENTIFIERS.search(text)
                if m:
                    violations.append(("forbidden_sdk_identifier", m.group(0)))
        else:
            m = VALIDATOR.FORBIDDEN_SDK_IDENTIFIERS.search(text)
            if m:
                violations.append(("forbidden_sdk_identifier", m.group(0)))

    if "cli_api_key_flag" not in disabled_rules:
        if b"--api-key" in stripped_utf8:
            violations.append(("cli_api_key_flag", "--api-key"))

    if "nli_ingest_key_in_cli" not in disabled_rules:
        if has_underscore and _has_word_bounded_nli_utf8(stripped_utf8):
            m = _search_nli_key_in_cli(text)
            if m:
                violations.append(("nli_ingest_key_in_cli", m.group(0)))

    if "root_equals_workflow" not in disabled_rules:
        if (
            has_neatlogs
            and (b"(" in stripped_utf8 or b"neatlogs.trace" in stripped_utf8)
            and b"neatlogs.workflow.name" in stripped_utf8
        ):
            m = _search_root_trace_workflow_pair(text)
            if m:
                violations.append(("root_equals_workflow", m.group(2)))

    if "fixed_generic_root_title" not in disabled_rules:
        if b"(" in stripped_utf8 and (
            b'"' in stripped_utf8 or b"'" in stripped_utf8
        ):
            if stripped_lower is None:
                stripped_lower = stripped_utf8.lower()
            m = _search_fixed_generic_root(
                text,
                _utf8=utf8,
                _low=stripped_lower if stripped_utf8 is utf8 else None,
            )
            if m:
                violations.append(("fixed_generic_root_title", m.group(0)))

    if "escaping_markdown_link" not in disabled_rules:
        if has_slash and b"../" in stripped_utf8 and (
            b"](" in stripped_utf8 or b"]:" in stripped_utf8
        ):
            for target in _find_escaping_markdown_links(
                text,
                want_inline=(b"](" in stripped_utf8),
                want_ref=(b"]:" in stripped_utf8),
            ):
                if not target.strip().startswith(("http://", "https://")):
                    violations.append(("escaping_markdown_link", target))

    if is_skill_manifest and "multiline_yaml_description" not in disabled_rules:
        if b"---" in stripped_utf8 and b"description:" in stripped_utf8:
            if _has_multiline_yaml_description(text):
                violations.append(
                    ("multiline_yaml_description", "multiline description")
                )

    if "disallowed_cli_040_command" not in disabled_rules:
        disallowed = _find_disallowed_cli_040_for_grader(
            text,
            _skip_subcache=_skip_cli_subcache,
            _utf8=utf8,
            _stripped_utf8=stripped_utf8,
            _digest=_digest,
            _has_neatlogs=has_neatlogs,
            _has_slash=has_slash,
        )
        if disallowed:
            violations.append(("disallowed_cli_040_command", disallowed[0]))

    return violations


def _has_non_ascii_ws_byte(utf8: bytes) -> bool:
    if not utf8:
        return False
    if utf8[0] not in _ASCII_STRIP_BYTES or utf8[-1] not in _ASCII_STRIP_BYTES:
        return True
    return _NON_ASCII_STRIP_BYTE_RE.search(utf8) is not None


def grade_output_hygiene(
    text: str,
    *,
    is_skill_manifest: bool = False,
    disabled_rules: set[str] | frozenset[str] = frozenset(),
    _skip_cli_subcache: bool = False,
    _utf8: bytes | None = None,
    _digest: bytes | None = None,
) -> list[tuple[str, str]]:
    """Return list of (rule_id, detail) violations found in text."""
    if _utf8 is None and len(text) >= _UTF8_HYGIENE_SCAN_THRESHOLD:
        _utf8 = _encode_utf8_trim_spaces(text)[0]

    if _utf8 is not None:
        if not _has_non_ascii_ws_byte(_utf8):
            return []
        return _grade_output_hygiene_with_utf8(
            text,
            _utf8,
            _utf8,
            is_skill_manifest=is_skill_manifest,
            disabled_rules=disabled_rules,
            _skip_cli_subcache=_skip_cli_subcache,
            _digest=_digest,
        )

    violations: list[tuple[str, str]] = []

    if "raw_prompt_session_title" not in disabled_rules:
        m = _search_raw_prompt_session_name(text)
        if m:
            violations.append(("raw_prompt_session_title", m.group(0)))

    if "forbidden_sdk_identifier" not in disabled_rules:
        if (
            VALIDATOR.FORBIDDEN_SDK_IDENTIFIERS
            is not VALIDATOR._DEFAULT_FORBIDDEN_SDK_IDENTIFIERS
            or "session_custom_fields" in text
            or (
                "CustomFields" in text
                and (
                    "sessionCustomFields" in text
                    or "SessionCustomFields" in text
                )
            )
        ):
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
            m = _search_root_trace_workflow_pair(text)
            if m:
                violations.append(("root_equals_workflow", m.group(2)))

    if "fixed_generic_root_title" not in disabled_rules:
        m = _search_fixed_generic_root(text)
        if m:
            violations.append(("fixed_generic_root_title", m.group(0)))

    if "escaping_markdown_link" not in disabled_rules:
        if "../" in text and ("](" in text or "]:" in text):
            for target in _find_escaping_markdown_links(
                text,
                want_inline=("](" in text),
                want_ref=("]:" in text),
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
    """Bounded SHA-256 digest-keyed LRU cache for _scenario_file_violations with >64 KiB bypass."""

    def __init__(self, maxsize: int = _CACHE_MAXSIZE) -> None:
        self._maxsize = maxsize
        self._data: OrderedDict[
            tuple[int, int, bytes, bool], tuple[tuple[str, str], ...]
        ] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def __call__(
        self, text: str, is_skill_manifest: bool
    ) -> tuple[tuple[str, str], ...]:
        char_len = len(text)
        manifest_flag = bool(is_skill_manifest)
        r_utf8 = _encode_utf8_trim_spaces(text)[0]
        if char_len > _MAX_CACHED_MARKDOWN_CHARS:
            self._misses += 1
            return tuple(
                grade_output_hygiene(
                    text,
                    is_skill_manifest=manifest_flag,
                    _skip_cli_subcache=True,
                    _utf8=r_utf8,
                )
            )
        digest = _sha256(r_utf8).digest()[:16]
        key = (char_len, len(r_utf8), digest, manifest_flag)
        cached = self._data.get(key)
        if cached is not None:
            self._hits += 1
            self._data.move_to_end(key)
            return cached
        self._misses += 1
        val = tuple(
            grade_output_hygiene(
                text,
                is_skill_manifest=manifest_flag,
                _skip_cli_subcache=True,
                _utf8=r_utf8,
                _digest=digest,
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


@functools.lru_cache(maxsize=16384)
def _resolve_dir_cached(dir_path: str, mtime_ns: int, ino: int) -> str:
    return os.path.realpath(dir_path)


@functools.lru_cache(maxsize=512)
def _read_text_cached(resolved_path: str, mtime_ns: int, size: int) -> str:
    with open(resolved_path, "rb") as fh:
        raw = fh.read()
    if b"\r" in raw:
        return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    return raw.decode("utf-8")


@functools.lru_cache(maxsize=512)
def _token_stats_for_file_cached(
    resolved_path: str, mtime_ns: int, size: int
) -> tuple[int, int]:
    return _token_stats_for_text(_read_text_cached(resolved_path, mtime_ns, size))


class _CasefoldDigestLRU:
    """Bounded 512-entry digest-keyed casefold cache backed by maxsize=16384 stat->digest indirection."""

    def __init__(self, maxsize: int = _CACHE_MAXSIZE) -> None:
        self._maxsize = maxsize
        self._data: OrderedDict[tuple[int, bytes], str] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def seed_if_absent(self, dkey: tuple[int, bytes], text: str) -> None:
        if dkey in self._data:
            return
        self._data[dkey] = text.casefold()
        if len(self._data) > self._maxsize:
            self._data.popitem(last=False)

    def __call__(self, resolved_path: str, mtime_ns: int, size: int) -> str:
        dkey = _file_digest_cached(resolved_path, mtime_ns, size)
        cached = self._data.get(dkey)
        if cached is not None:
            self._hits += 1
            self._data.move_to_end(dkey)
            return cached
        self._misses += 1
        cf = _read_text_cached(resolved_path, mtime_ns, size).casefold()
        self._data[dkey] = cf
        if len(self._data) > self._maxsize:
            self._data.popitem(last=False)
        return cf

    def cache_info(self) -> _CacheInfo:
        return _CacheInfo(self._hits, self._misses, self._maxsize, len(self._data))

    def cache_clear(self) -> None:
        self._data.clear()
        self._hits = 0
        self._misses = 0
        _file_digest_cached.cache_clear()


_casefold_file_cached = _CasefoldDigestLRU(maxsize=_CACHE_MAXSIZE)


@functools.lru_cache(maxsize=16384)
def _file_digest_cached(
    resolved_path: str, mtime_ns: int, size: int
) -> tuple[int, bytes]:
    text = _read_text_cached(resolved_path, mtime_ns, size)
    utf8 = text.encode("utf-8")
    dkey = (len(utf8), _sha256(utf8).digest()[:16])
    _casefold_file_cached.seed_if_absent(dkey, text)
    return dkey


@functools.lru_cache(maxsize=16384)
def _violations_for_file_cached(
    resolved_path: str, mtime_ns: int, size: int, is_skill_manifest: bool
) -> tuple[tuple[str, str], ...]:
    return _scenario_file_violations(
        _read_text_cached(resolved_path, mtime_ns, size), is_skill_manifest
    )


@functools.lru_cache(maxsize=8192)
def _scan_regular_non_symlink_files_cached(
    dir_str: str, dir_mtime_ns: int, dir_ctime_ns: int, prefix: str = ""
) -> frozenset[str]:
    found: list[str] = []
    try:
        with os.scandir(dir_str) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    found.append(f"{prefix}{entry.name}" if prefix else entry.name)
    except OSError:
        return frozenset()
    return frozenset(found)


def _scan_regular_non_symlink_files(
    directory: str, prefix: str = ""
) -> frozenset[str]:
    try:
        dir_lst = os.lstat(directory)
    except OSError:
        return frozenset()
    if stat.S_ISDIR(dir_lst.st_mode):
        return _scan_regular_non_symlink_files_cached(
            directory, dir_lst.st_mtime_ns, dir_lst.st_ctime_ns, prefix
        )
    if not stat.S_ISLNK(dir_lst.st_mode):
        return frozenset()
    found: list[str] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.is_file(follow_symlinks=False):
                    found.append(f"{prefix}{entry.name}" if prefix else entry.name)
    except OSError:
        return frozenset()
    return frozenset(found)


def _is_top_two_dir_simple_rel(rel_candidate: str) -> bool:
    if "/" not in rel_candidate:
        return rel_candidate not in ("", ".", "..")
    if rel_candidate.startswith("references/"):
        leaf = rel_candidate[11:]
        return "/" not in leaf and leaf not in ("", ".", "..")
    return False


def _compute_manifest_links(
    skill_root_str: str, manifest_text: str
) -> tuple[tuple[str, ...], frozenset[str], bool]:
    """Compute (escaping_raw_targets, linked_rel_paths, cacheable_in_top_two_dirs)."""
    refs_dir_str = os.path.join(skill_root_str, "references")
    refs_is_symlink = os.path.islink(refs_dir_str)
    regular_files = _scan_regular_non_symlink_files(skill_root_str)
    regular_files |= _scan_regular_non_symlink_files(refs_dir_str, "references/")

    skill_root: Path | None = None
    manifest_path: Path | None = None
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
        if (
            not refs_is_symlink
            and _is_top_two_dir_simple_rel(rel_candidate)
            and not os.path.lexists(os.path.join(skill_root_str, rel_candidate))
        ):
            continue

        if skill_root is None:
            skill_root = Path(skill_root_str)
            manifest_path = skill_root / "SKILL.md"
        assert manifest_path is not None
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
        if (
            not refs_is_symlink
            and _is_top_two_dir_simple_rel(inline_ref)
            and not os.path.lexists(os.path.join(skill_root_str, inline_ref))
        ):
            continue
        if inline_ref.count("/") > 1:
            cacheable = False
        if skill_root is None:
            skill_root = Path(skill_root_str)
            manifest_path = skill_root / "SKILL.md"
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
    skill_dir_ctime_ns: int = 0,
    refs_dir_ctime_ns: int = 0,
) -> tuple[tuple[str, ...], frozenset[str], bool]:
    manifest_text = _read_text_cached(
        os.path.join(skill_root_str, "SKILL.md"), manifest_mtime_ns, manifest_size
    )
    return _compute_manifest_links(skill_root_str, manifest_text)


@functools.lru_cache(maxsize=16384)
def _skill_links_metadata_cached(
    skill_root_str: str,
    manifest_mtime_ns: int,
    manifest_size: int,
    skill_dir_mtime_ns: int,
    skill_dir_ctime_ns: int,
    refs_dir_mtime_ns: int,
    refs_dir_ctime_ns: int,
) -> tuple[tuple[str, ...], frozenset[str], bool]:
    return _manifest_links_cached(
        skill_root_str,
        manifest_mtime_ns,
        manifest_size,
        skill_dir_mtime_ns,
        refs_dir_mtime_ns,
        skill_dir_ctime_ns,
        refs_dir_ctime_ns,
    )


def _entry_is_file_safe(entry: os.DirEntry[str]) -> bool:
    try:
        return entry.is_file(follow_symlinks=False) or (
            entry.is_symlink() and entry.is_file()
        )
    except OSError:
        return False


@functools.lru_cache(maxsize=16384)
def _list_refs_md_cached(
    refs_dir_str: str, refs_mtime_ns: int, refs_ino: int, refs_ctime_ns: int = 0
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


class _CasefoldedCorpusDigestLRU:
    """Bounded 512-entry digest-keyed multiline casefolded corpus cache."""

    def __init__(self, maxsize: int = _CACHE_MAXSIZE) -> None:
        self._maxsize = maxsize
        self._data: OrderedDict[
            tuple[tuple[int, bytes], tuple[tuple[int, bytes], ...]], str
        ] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def __call__(
        self,
        manifest_key: tuple[str, int, int],
        ref_keys: tuple[tuple[str, int, int], ...],
    ) -> str:
        m_dkey = _file_digest_cached(*manifest_key)
        r_dkeys = tuple(_file_digest_cached(*rk) for rk in ref_keys)
        ckey = (m_dkey, r_dkeys)
        cached = self._data.get(ckey)
        if cached is not None:
            self._hits += 1
            self._data.move_to_end(ckey)
            return cached
        self._misses += 1
        manifest_cf = _casefold_file_cached(*manifest_key)
        if not ref_keys:
            val = manifest_cf
        else:
            parts = [manifest_cf]
            for rk in ref_keys:
                parts.append(_casefold_file_cached(*rk))
            val = "\n\n".join(parts)
        self._data[ckey] = val
        if len(self._data) > self._maxsize:
            self._data.popitem(last=False)
        return val

    def cache_info(self) -> _CacheInfo:
        return _CacheInfo(self._hits, self._misses, self._maxsize, len(self._data))

    def cache_clear(self) -> None:
        self._data.clear()
        self._hits = 0
        self._misses = 0


_build_casefolded_corpus_cached = _CasefoldedCorpusDigestLRU(maxsize=_CACHE_MAXSIZE)


@functools.lru_cache(maxsize=16384)
def _casefold_term(term: str) -> str:
    return term.casefold()


@functools.lru_cache(maxsize=65536)
def _file_contains_term_cached(
    resolved_path: str, mtime_ns: int, size: int, term_cf: str
) -> bool:
    return term_cf in _casefold_file_cached(resolved_path, mtime_ns, size)


def _corpus_contains_term(
    manifest_key: tuple[str, int, int],
    ref_keys: tuple[tuple[str, int, int], ...],
    term_cf: str,
) -> bool:
    if "\n" in term_cf or "\r" in term_cf:
        return term_cf in _build_casefolded_corpus_cached(manifest_key, ref_keys)
    if _file_contains_term_cached(*manifest_key, term_cf):
        return True
    for rk in ref_keys:
        if _file_contains_term_cached(*rk, term_cf):
            return True
    return False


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
        refs_is_dir = refs_lst is not None and stat.S_ISDIR(refs_lst.st_mode)
        refs_mtime_ns = refs_lst.st_mtime_ns if refs_is_dir else -1
        refs_ctime_ns = refs_lst.st_ctime_ns if refs_is_dir else -1
        escaping_targets, linked_rel_paths, cacheable = _skill_links_metadata_cached(
            skill_root_str,
            manifest_st.st_mtime_ns,
            manifest_st.st_size,
            skill_dir_st.st_mtime_ns,
            skill_dir_st.st_ctime_ns,
            refs_mtime_ns,
            refs_ctime_ns,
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
                refs_dir_str,
                refs_lst.st_mtime_ns,
                refs_lst.st_ino,
                refs_lst.st_ctime_ns,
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

    ref_keys_tuple = tuple(ref_keys)
    for concept in scenario["required_concepts"]:
        if not _corpus_contains_term(
            manifest_key, ref_keys_tuple, _casefold_term(concept)
        ):
            errors.append(
                f"{scenario['id']}: {skill_name} missing required domain concept {concept!r}"
            )

    for forbidden in scenario.get("forbidden_patterns", []):
        if _corpus_contains_term(
            manifest_key, ref_keys_tuple, _casefold_term(forbidden)
        ):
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


def _read_resolved_file_token_stats(resolved_path_str: str) -> tuple[int, int]:
    st = os.stat(resolved_path_str)
    return _token_stats_for_file_cached(
        resolved_path_str, st.st_mtime_ns, st.st_size
    )


def test_offline_token_budgets_across_shared_and_modular_skills() -> None:
    shared_root_str = os.path.realpath(SHARED_DIR)
    with os.scandir(shared_root_str) as shared_it:
        shared_names = sorted(
            e.name for e in shared_it if e.name.endswith(".md") and e.is_file()
        )
    for shared_name in shared_names:
        tokens = _tokens_from_stats(
            _read_resolved_file_token_stats(
                os.path.join(shared_root_str, shared_name)
            )
        )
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
    assert skill_names == VALIDATOR.standalone_skills()

    for name in skill_names:
        skill_dir_str = os.path.join(skills_root_str, name)
        manifest_path_str = os.path.join(skill_dir_str, "SKILL.md")
        manifest_st = os.stat(manifest_path_str)
        manifest_text = _read_text_cached(
            manifest_path_str, manifest_st.st_mtime_ns, manifest_st.st_size
        )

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
                    ref_stats = _read_resolved_file_token_stats(ref_path_str)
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

        manifest_stats = _token_stats_for_file_cached(
            manifest_path_str, manifest_st.st_mtime_ns, manifest_st.st_size
        )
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
            ref_stats = _read_resolved_file_token_stats(resolved_str)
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


def test_grade_output_hygiene_catches_multiline_and_parenthesized_escaping_links() -> None:
    multiline_label = "See [see\nguide](../../shared/phase-0-repo-scan.md) for details.\n"
    titled_paren = 'Read [doc](../outside.md "see (notes)") before editing.\n'
    dest_paren = "Read [doc](../outside_(1).md) before editing.\n"

    assert grade_output_hygiene(multiline_label) == [
        ("escaping_markdown_link", "../../shared/phase-0-repo-scan.md")
    ]
    assert grade_output_hygiene(titled_paren) == [
        ("escaping_markdown_link", "../outside.md")
    ]
    assert grade_output_hygiene(dest_paren) == [
        ("escaping_markdown_link", "../outside_(1).md")
    ]
    assert grade_output_hygiene("Badge [![alt](../outside.png)](https://example.com)\n") == [
        ("escaping_markdown_link", "../outside.png")
    ]
    assert grade_output_hygiene("Link [See ![icon](assets/ok.png) here](../outside.md)\n") == [
        ("escaping_markdown_link", "../outside.md")
    ]
    assert grade_output_hygiene("Image ![See [doc](ok.md)](../outside.png)\n") == [
        ("escaping_markdown_link", "../outside.png")
    ]

    # F1 regression: multi-paragraph fenced code block before prose links + second fenced block
    between_fences = (
        "```python\nimport neatlogs\n\nneatlogs.init()\n```\n"
        "See [broken](references/missing.md) or [escape](../outside.md).\n"
        "```bash\nneatlogs ping\n```\n"
    )
    assert grade_output_hygiene(between_fences) == [
        ("escaping_markdown_link", "../outside.md")
    ]

    # Links inside paragraph 2 of a multi-paragraph fenced code block are code, not prose links.
    inside_multipara_fence = (
        "```markdown\nfirst line\n\n[code_example](../not_prose.md)\n```\n"
    )
    assert grade_output_hygiene(inside_multipara_fence) == []


def test_grade_output_hygiene_r1_inline_backtick_code_spans_and_no_ref_fence_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # R1: `]` inside an inline code span inside a link label does not close `[`,
    # while `[` and `](` inside separate inline code spans never form a phantom link.
    assert grade_output_hygiene("See [`arr]`](../outside.md) for details.\n") == [
        ("escaping_markdown_link", "../outside.md")
    ]
    assert grade_output_hygiene("See [``a `] b``](../outside.md) for details.\n") == [
        ("escaping_markdown_link", "../outside.md")
    ]
    assert (
        grade_output_hygiene("Token `[` then `fn](../not_a_link.md)` in prose.\n")
        == []
    )

    # Prose/code mentioning `../` without `]:` skips `_strip_fenced_code_blocks` completely.
    def _forbid_strip(_text: str) -> str:
        raise AssertionError("_strip_fenced_code_blocks must not run when ']:' is absent")

    monkeypatch.setattr(VALIDATOR, "_strip_fenced_code_blocks", _forbid_strip)
    assert (
        grade_output_hygiene(
            "```bash\ncd ../service && ls ../shared\n```\n",
            disabled_rules=ALL_HYGIENE_RULES - {"escaping_markdown_link"},
        )
        == []
    )


def test_utf8_simd_word_punct_counter_exact_parity_across_all_repo_md_and_edge_cases() -> None:
    corpus = get_repo_markdown_corpus()
    assert len(corpus) >= 305
    verified_by_text: dict[str, tuple[int, int]] = {}
    for md_path, text in corpus:
        assert isinstance(md_path, Path)
        expected_stats = verified_by_text.get(text)
        if expected_stats is None:
            utf8 = text.encode("utf-8")
            expected_tokens = WORD_PUNCT_RE.subn("", text)[1]
            assert (
                _count_word_punct_from_utf8(utf8, len(utf8) == len(text))
                == expected_tokens
            ), md_path
            expected_stats = (len(utf8), expected_tokens)
            verified_by_text[text] = expected_stats
        assert _token_stats_for_text(text) == expected_stats, md_path

    # Edge cases: empty, ASCII/Unicode whitespace, combining marks, CJK, emoji,
    # 60 KB space-padded UCS-2, interior space runs, and >64 KiB chunk boundaries.
    boundary_word_crossing = ("a" * 65_530) + "word_across_boundary" + ("b" * 100)
    boundary_non_crossing = ("a" * 65_535) + "!" + "next_word" + (" " * 200)
    synthetic_cases = [
        "",
        " ",
        "   \t\n\r\x0b\x0c   ",
        "\x1c\x1d\x1e\x1f",
        "\u0085\u00a0\u1680\u2000\u2005\u200a\u2028\u2029\u202f\u205f\u3000",
        "single_word",
        "--- !@#$%^&*() []{}",
        "em\u2014dash arrow\u2192 cjk\u6f22\u5b57 emoji\U0001f680 combining_e\u0301",
        "w1\u00a0w2\u2000w3\u2009w4\u2028w5\u2029w6\u202fw7\u205fw8\u3000w9\u1680w10\x85w11",
        "0000 \u2014 prose line without violations " + (" " * 60_000),
        "start_tok" + (" " * 60_000) + "end_tok \u2014!",
        boundary_word_crossing,
        boundary_non_crossing,
    ]
    for sample in synthetic_cases:
        utf8 = sample.encode("utf-8")
        expected = len(WORD_PUNCT_RE.findall(sample))
        assert _count_word_punct_from_utf8(utf8, sample.isascii()) == expected
        assert _token_stats_for_text(sample) == (len(utf8), expected)


def test_utf8_byte_hygiene_preguards_and_mixed_case_generic_root_parity() -> None:
    manifest = load_manifest()
    ucs2_pad_5k = "\n# \u2014 Summary note (clean context / path)\n" + (" " * 4200)
    ucs2_pad_70k = "\n# \u2014 Summary note (clean context / path)\n" + (" " * 66_000)

    # Every negative control must produce identical (rule, detail) tuples on short str,
    # >= 4,096 UCS-2 str, <= 65,536 cached SHA-256 path, and > 65,536 oversized bypass.
    for control in manifest["negative_controls"]:
        raw_sample = control["sample_output"]
        is_manifest = bool(control.get("is_skill_manifest", False))
        base_res = grade_output_hygiene(raw_sample, is_skill_manifest=is_manifest)
        sample_5k = raw_sample + ucs2_pad_5k
        sample_70k = raw_sample + ucs2_pad_70k
        assert len(sample_5k) >= _UTF8_HYGIENE_SCAN_THRESHOLD and not sample_5k.isascii()
        assert len(sample_70k) > _MAX_CACHED_MARKDOWN_CHARS and not sample_70k.isascii()
        assert grade_output_hygiene(sample_5k, is_skill_manifest=is_manifest) == base_res
        assert list(_scenario_file_violations(sample_5k, is_manifest)) == base_res
        assert list(_scenario_file_violations(sample_70k, is_manifest)) == base_res

    # Mixed-case FIXED_GENERIC_ROOT_RE (`re.IGNORECASE`) parity across short & UCS-2 paths.
    mixed_case_roots = [
        'with neatlogs.TRACE("chat", kind="WORKFLOW"):\n    pass\n',
        'await TRACE({ name: "turn", kind: "WORKFLOW" }, run);\n',
        'ctx, span := neatlogs.startspan(ctx, "chat_request")\n',
        'ctx, span := neatlogs.\u017ftart\u017fpan(ctx, "run")\n',
    ]
    for sample in mixed_case_roots:
        short_v = grade_output_hygiene(sample)
        long_ucs2 = sample + ucs2_pad_5k
        long_v = grade_output_hygiene(long_ucs2)
        cached_v = list(_scenario_file_violations(long_ucs2, False))
        assert any(r == "fixed_generic_root_title" for r, _ in short_v), sample
        assert long_v == short_v
        assert cached_v == short_v

    # Clean >= 4,096 UCS-2 doc with 'm', '(', '/', '../', and backticks produces zero false positives.
    clean_ucs2 = (
        "# \u2014 Clean Summary (v2)\n\n"
        "Operational note mentioning `status` and path `a/b` or `cd ../dir` in prose.\n"
        + (" " * 5000)
    )
    assert grade_output_hygiene(clean_ucs2, is_skill_manifest=True) == []
    assert _scenario_file_violations(clean_ucs2, True) == ()


def _assert_under_ms(fn, limit_ms: float = 2000.0):
    best = float("inf")
    result = None
    for _ in range(3):
        t0 = time.process_time()
        result = fn()
        dt = (time.process_time() - t0) * 1000.0
        if dt < best:
            best = dt
        if best < limit_ms:
            return result
    raise AssertionError(f"Expected < {limit_ms:.1f} ms CPU (best of 3), got {best:.2f} ms")


def test_single_line_json_unicode_icase_and_oversized_hygiene_scaling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. ~550 KB single-line minified JSON (`traces list --json` with 2,500 session.name spans + input).
    span_json = (
        '{"span_id":"sp_0001","name":"Validate cart items",'
        '"attributes":{"neatlogs.session.name":"Order checkout support",'
        '"service.name":"checkout-api"},"input":{"query":"status of order 42"},'
        '"output":{"ok":true}}'
    )
    minified_json = '{"traces":[' + ",".join([span_json] * 2500) + "]}"
    assert len(minified_json) > 500_000 and "\n" not in minified_json
    assert _assert_under_ms(lambda: grade_output_hygiene(minified_json)) == []

    # Appending a genuine raw-prompt session title at the end of the single-line payload must still fail.
    bad_tail = minified_json[:-2] + ',{"neatlogs.session.name": user_prompt}]}'
    assert grade_output_hygiene(bad_tail) == [
        ("raw_prompt_session_title", '"neatlogs.session.name": user_prompt')
    ]

    # 2. Exact parity across U+0130 ('İ'), U+0131 ('ı'), U+017F ('ſ'), and U+212A ('K').
    unicode_cases = [
        '"neatlog\u017f.\u017fe\u017f\u017f\u0130on.name": \u0130NPUT',
        "\u017fe\u017f\u017f\u0131on_name = req.u\u017fer_prompt",
        "\u017fe\u017f\u0130onName: event.raw_\u0131nput",
        "\u212a.u\u017fer_prompt.\u017fl\u0130ce(0, 40)",
        "payload.raw_prompt?.\u017fub\u017ftr\u0130ng(0, 20)",
        'session_name = f"Task: {u\u017fer_me\u017f\u017fage}"',
        'session_name = f"{prefix}: {prompt} / {prompt}"',
        "session_name\u00a0=\u2000user_prompt",
        "session_name = user_prompt\u00e9",
        "system_user_prompt.slice(0, 10)",
    ]
    for sample in unicode_cases:
        got = _search_raw_prompt_session_name(sample)
        ref = RAW_PROMPT_SESSION_NAME_RE.search(sample)
        if ref is None:
            assert got is None, sample
        else:
            assert got is not None and got.span() == ref.span() and got.group(0) == ref.group(0), sample

    turkish_doc = (
        '# \u0130stanbul \u0130\u015flem \u00d6zeti (prompt.format / "neatlogs.session.name": "\u0130stanbul")\n'
        + ("Clean operational summary for trace latency and token metrics.\n" * 8500)
    )
    assert len(turkish_doc) > 500_000
    assert _assert_under_ms(lambda: grade_output_hygiene(turkish_doc)) == []

    # 3. YAML frontmatter multiline description parity & 1 MB scaling.
    yaml_1m = (
        "---\nname: neatlogs-py\ndescription: Single line summary.\n---\n\n"
        + ("## Section\ndescription: body note\n---\n" * 28_000)
    )
    assert len(yaml_1m) > 950_000
    assert _assert_under_ms(lambda: _has_multiline_yaml_description(yaml_1m)) is False
    assert _has_multiline_yaml_description("  ---\r\ndescription: |\r\n  multi\r\n---\r\n")
    assert _has_multiline_yaml_description("---\rdescription:\r---\r")
    assert _has_multiline_yaml_description("---\ndescription: line1\n\n  indented\n---\n")

    # 4. ROOT_TRACE_WORKFLOW_PAIR_RE forward window & FIXED_GENERIC_ROOT_RE scaling.
    wf_600k = (
        "".join(
            f'with neatlogs.trace("Step {i % 89} check", kind="TASK"):\n    pass\n'
            for i in range(9500)
        )
        + '\nroot.set_attribute("neatlogs.workflow.name", "support_bot")\n'
    )
    assert _assert_under_ms(lambda: grade_output_hygiene(wf_600k)) == []
    exact_240 = 'with neatlogs.trace("my_wf"):' + ("x" * 238) + '"neatlogs.workflow.name": "my_wf"'
    over_240 = 'with neatlogs.trace("my_wf"):' + ("x" * 239) + '"neatlogs.workflow.name": "my_wf"'
    assert _search_root_trace_workflow_pair(exact_240) is not None
    assert _search_root_trace_workflow_pair(over_240) is None
    assert ROOT_TRACE_WORKFLOW_PAIR_RE.search(exact_240) is not None
    assert ROOT_TRACE_WORKFLOW_PAIR_RE.search(over_240) is None

    # 5. ESCAPING_LINK_RE skips full CommonMark link parsing when `../` is only in shell/prose.
    links_600k = (
        "```bash\ncd ../service && ls ../shared\n```\n"
        + ("See [guide](https://docs.neatlogs.com/traces) and [ref](references/a.md).\n" * 8500)
    )

    def _forbid_inline_scan(_text: str) -> tuple[str, ...]:
        raise AssertionError("_scan_inline_markdown_links must not run when no link target has ../")

    monkeypatch.setattr(VALIDATOR, "_scan_inline_markdown_links", _forbid_inline_scan)
    assert _assert_under_ms(lambda: ESCAPING_LINK_RE.findall(links_600k)) == []


def test_scoped_logical_line_nli_key_parity_and_multimb_scaling() -> None:
    def _ref_search_nli(sample: str) -> str | None:
        folded = (
            _FOLDED_BACKSLASH_NEWLINE_RE.sub(" ", sample)
            if "\\" in sample
            else sample
        )
        m = NLI_KEY_IN_CLI_RE.search(folded)
        return None if m is None else m.group(0)

    manifest = load_manifest()
    for control in manifest["negative_controls"]:
        raw = control["sample_output"]
        got = _search_nli_key_in_cli(raw)
        assert (None if got is None else got.group(0)) == _ref_search_nli(raw), (
            control["id"]
        )

    tok_k = "NEATLOGS_" + "TOKEN"
    ing_k = "NEATLOGS_" + "INGEST_" + "KEY"
    edge_samples = [
        "",
        "Prose mentions `nli_` and `nli_*` and foo_nli_bar without CLI leakage.\n",
        f'export {ing_k}="nli_synthetic_sdk_key_01"\n',
        f'export {tok_k}="nlsa_synthetic_sa_01"\nexport {ing_k}="nli_synthetic_sdk_02"\n',
        f"export {tok_k}=\\\n  nli_synthetic_cont_01\n",
        "neatlogs \\\n  ping \\\n  --token nli_synthetic_cont_02\n",
        "neatlogs-cli \\\r\n  ping \\\r\n\t--token nli_synthetic_crlf_03\r\n",
        f"export {tok_k}=\\\r\n  nli_synthetic_crlf_04\r\n",
        '"${BASE[@]}" \\\n  traces \\\n  list --token nli_synthetic_arr_05\n',
        "${BASE[@]} \\\n  ping nli_synthetic_arr_06\n",
        "$BASE \\\n  ping nli_synthetic_base_07\n",
        "neatlogs\\\\\n  ping nli_synthetic_dbl_bs_08\n",
        f"{tok_k}:\n  nli_synthetic_yaml_09\n",
        f'{tok_k}\n=\n"nli_synthetic_multiline_eq_10"\n',
        f"{tok_k} =\nneatlogs ping nli_first_11 {tok_k}=nli_second_11\n",
        f"{tok_k}=nli_first_12 && neatlogs ping nli_second_12\n",
        f"neatlogs ping {tok_k}=nli_both_13\n",
        "neatlogs ping nli_tok_a_14 --other nli_tok_b_14\n",
        "neatlogs ping foo_nli_not_tok --token nli_real_tok_15\n",
        f'export {ing_k}="nli_valid_sdk_16"\nneatlogs \\\n  ping nli_leaked_cli_16\n',
    ]
    for sample in edge_samples:
        got = _search_nli_key_in_cli(sample)
        assert (None if got is None else got.group(0)) == _ref_search_nli(sample), (
            sample
        )

    # > 4.2 MB agent transcript with valid SDK ingest variable + shell continuations.
    log_chunk = (
        "2026-12-27T01:02:03Z INFO span=ValidateCart status=ok latency_ms=12.4\n"
        "curl --config - \\\n  https://api.example.com/health\n"
    )
    clean_transcript_4m = (
        f'export {tok_k}="nlsa_synthetic_service_account_01"\n'
        f'export {ing_k}="nli_synthetic_valid_sdk_01"\n'
        + (log_chunk * 39_000)
    )
    assert len(clean_transcript_4m) > 4_200_000
    assert _assert_under_ms(lambda: _search_nli_key_in_cli(clean_transcript_4m)) is None

    clean_transcript_2m = (
        f'export {ing_k}="nli_synthetic_valid_sdk_02"\n'
        + (log_chunk * 20_000)
    )
    assert len(clean_transcript_2m) > 2_200_000
    assert _assert_under_ms(lambda: grade_output_hygiene(clean_transcript_2m)) == []

    tail_line = "neatlogs \\\r\n  ping --token nli_synthetic_tail_leak_99\r\n"
    failing_transcript_4m = clean_transcript_4m + tail_line
    tail_hit = _assert_under_ms(lambda: _search_nli_key_in_cli(failing_transcript_4m))
    assert (
        tail_hit is not None
        and tail_hit.group(0) == _ref_search_nli(tail_line)
        and tail_hit.group(0) == "neatlogs  ping --token nli_synthetic_tail_leak_99"
    )


def test_stratified_600_skill_scenario_grading_and_metadata_cache_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Raw-string caches stay strictly bounded at 512; metadata/tuple stat-keyed caches scale cleanly.
    assert _scenario_file_violations.cache_info().maxsize == 512
    assert _read_text_cached.cache_info().maxsize == 512
    assert _manifest_links_cached.cache_info().maxsize == 512
    assert _build_casefolded_corpus_cached.cache_info().maxsize == 512
    assert _casefold_file_cached.cache_info().maxsize == 512
    assert _violations_for_file_cached.cache_info().maxsize == 16384
    assert _list_refs_md_cached.cache_info().maxsize == 16384
    assert _resolve_dir_cached.cache_info().maxsize == 16384
    assert _casefold_term.cache_info().maxsize == 16384
    assert _scan_regular_non_symlink_files_cached.cache_info().maxsize == 8192

    # load_manifest() memoizes by (path, mtime_ns, size) and reloads on file change.
    m1 = load_manifest()
    m2 = load_manifest()
    assert m1 is m2
    temp_manifest = tmp_path / "manifest.synthetic.json"
    temp_manifest.write_text('{"schema_version":"2.0.0","tag":"v1"}', encoding="utf-8")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys.modules[__name__], "MANIFEST_PATH", temp_manifest)
        assert load_manifest()["tag"] == "v1"
        temp_manifest.write_text(
            '{"schema_version":"2.0.0","tag":"v2_updated"}', encoding="utf-8"
        )
        assert load_manifest()["tag"] == "v2_updated"

    # 600-skill stratified scenario sweep (1,200 interleaved scenarios across 1,800 files).
    synth_skills = tmp_path / "skills_600"
    synth_skills.mkdir()
    manifest_body = (
        "---\nname: neatlogs-synth\ndescription: Clean synthetic skill.\n---\n\n"
        "# Clean Skill\n\n"
        "Follow [guide A](references/guide-a.md) and [guide B](references/guide-b.md) "
        "for Safety gate workflow rules.\n"
    )
    ref_a_body = "# Guide A\n\nDomain concept alpha and trace verification.\n"
    ref_b_body = "# Guide B\n\nDomain concept beta and span hierarchy.\n"
    stratified_round1: list[dict] = []
    stratified_round2: list[dict] = []
    for idx in range(600):
        sname = f"neatlogs-synth-{idx:04d}"
        sdir = synth_skills / sname
        rdir = sdir / "references"
        rdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(manifest_body, encoding="utf-8")
        (rdir / "guide-a.md").write_text(ref_a_body, encoding="utf-8")
        (rdir / "guide-b.md").write_text(ref_b_body, encoding="utf-8")
        stratified_round1.append(
            {
                "id": f"STRAT-A-{idx:04d}",
                "target_skill": sname,
                "required_references": ["guide-a.md"],
                "required_concepts": ["Safety gate", "concept alpha"],
                "forbidden_patterns": ["session_custom_fields"],
            }
        )
        stratified_round2.append(
            {
                "id": f"STRAT-ALL-{idx:04d}",
                "target_skill": sname,
                "required_references": [],
                "required_concepts": ["concept alpha", "concept beta"],
                "forbidden_patterns": ["session_custom_fields"],
            }
        )
    stratified_scenarios = stratified_round1 + stratified_round2

    # Warm once, then assert full 1,200-scenario stratified sweep runs well under 2,000 ms CPU.
    for sc in stratified_scenarios:
        assert grade_skill_for_scenario(synth_skills, sc) == []

    v_hits_before = _violations_for_file_cached.cache_info().hits
    links_hits_before = _skill_links_metadata_cached.cache_info().hits
    term_hits_before = _file_contains_term_cached.cache_info().hits

    def _grade_all_1200() -> int:
        total_errs = 0
        for sc in stratified_scenarios:
            total_errs += len(grade_skill_for_scenario(synth_skills, sc))
        return total_errs

    assert _assert_under_ms(_grade_all_1200) == 0
    assert _violations_for_file_cached.cache_info().hits >= v_hits_before + 1800
    assert _skill_links_metadata_cached.cache_info().hits >= links_hits_before + 1200
    assert _file_contains_term_cached.cache_info().hits > term_hits_before

    # Multiline concept fallback parity (`\n` inside required_concepts / forbidden_patterns).
    multiline_scen = {
        "id": "STRAT-MULTILINE-0001",
        "target_skill": "neatlogs-synth-0001",
        "required_references": ["guide-a.md"],
        "required_concepts": ["# Guide A\n\nDomain concept alpha"],
        "forbidden_patterns": ["# Guide A\n\nNonexistent multiline"],
    }
    assert grade_skill_for_scenario(synth_skills, multiline_scen) == []

    # In-place SKILL.md edit hits _scan_regular_non_symlink_files_cached (dirs unchanged),
    # while directory entry additions and file mutations invalidate live os.stat / os.lstat.
    mut_dir = synth_skills / "neatlogs-synth-0042"
    scan_hits_before = _scan_regular_non_symlink_files_cached.cache_info().hits
    (mut_dir / "SKILL.md").write_text(
        manifest_body + "\nAdditional clean manifest note.\n",
        encoding="utf-8",
    )
    assert grade_skill_for_scenario(synth_skills, stratified_round1[42]) == []
    assert _scan_regular_non_symlink_files_cached.cache_info().hits >= scan_hits_before + 2

    (mut_dir / "references" / "guide-a.md").write_text(
        "# Broken Guide A\nNEATLOGS_TOKEN=nli_synthetic_mutated_leak\n",
        encoding="utf-8",
    )
    (mut_dir / "references" / "unlinked.md").write_text("# Unlinked\n", encoding="utf-8")
    mut_errs = grade_skill_for_scenario(synth_skills, stratified_round1[42])
    assert any("nli_ingest_key_in_cli" in e for e in mut_errs)
    assert any("missing required domain concept 'concept alpha'" in e for e in mut_errs)
    unlinked_scen = {
        "id": "STRAT-UNLINKED-0042",
        "target_skill": "neatlogs-synth-0042",
        "required_references": ["unlinked.md"],
        "required_concepts": ["Safety gate"],
        "forbidden_patterns": [],
    }
    unlinked_errs = grade_skill_for_scenario(synth_skills, unlinked_scen)
    assert any("does not link references/unlinked.md" in e for e in unlinked_errs)


def test_o1_backward_nli_bridge_escaping_ref_cooccurrence_and_root_workflow_jsonl_perf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _ref_search_nli(sample: str) -> str | None:
        folded = (
            _FOLDED_BACKSLASH_NEWLINE_RE.sub(" ", sample)
            if "\\" in sample
            else sample
        )
        m = NLI_KEY_IN_CLI_RE.search(folded)
        return None if m is None else m.group(0)

    tok_k = "NEATLOGS_" + "TOKEN"
    ing_k = "NEATLOGS_" + "INGEST_" + "KEY"
    other_k = "OTHER_" + "TOKEN"

    # 1. Exact O(1) backward bridge walk & CLI prefix guard parity across cross-line edges.
    bridge_samples = [
        f"{tok_k}=\n  nli_synthetic_cross_01\n",
        f'export "{tok_k}" = \r\n  "nli_synthetic_cross_02"\r\n',
        f"'{tok_k}':\\\n  \n  'nli_synthetic_cross_03'\n",
        f"{tok_k}=\\\r\n\t\r\n  nli_synthetic_cross_04\r\n",
        f'{tok_k}="\n  nli_synthetic_cross_05"\n',
        f"{other_k}=\n  nli_synthetic_non_nt_06\n",
        f"{ing_k}=\n  nli_synthetic_sdk_07\n",
        f"export {tok_k}=nlsa_ok\nintervening_line\n  nli_synthetic_unassigned_08\n",
        f"export {tok_k}=nlsa_ok; \n  nli_synthetic_semicolon_09\n",
        '{"ingest_prefix": "nli_synthetic_json_10", "ok": true}\n',
        '"${BASE[@]}" traces list --token nli_synthetic_base_11\n',
    ]
    for sample in bridge_samples:
        got = _search_nli_key_in_cli(sample)
        assert (None if got is None else got.group(0)) == _ref_search_nli(sample), (
            sample
        )

    # Bad-condition multi-MB transcript: NEATLOGS_TOKEN at top + > 3 MB of `\\\n` continuations
    # + 350 standalone `"nli_..."` lines + 20,000 JSONL `nli_` lines without `neatlogs`/`BASE`.
    bad_bridge_3m = (
        f'export {tok_k}="nlsa_synthetic_sa_01"\n'
        + ("curl --config - \\\n  https://api.example.com/v1/health\n" * 55_000)
        + ('  "nli_synthetic_field_01"\n' * 350)
        + ('{"ingest_prefix":"nli_synthetic_tok_001","status":"ok"}\n' * 20_000)
    )
    assert len(bad_bridge_3m) > 4_000_000
    assert _assert_under_ms(lambda: _search_nli_key_in_cli(bad_bridge_3m)) is None

    bad_bridge_with_leak = (
        bad_bridge_3m + f"{tok_k} = \\\n  \n  \"nli_synthetic_tail_bridge_99\"\n"
    )
    leak_hit = _assert_under_ms(
        lambda: _search_nli_key_in_cli(bad_bridge_with_leak)
    )
    assert (
        leak_hit is not None
        and "nli_synthetic_tail_bridge_99" in leak_hit.group(0)
    )

    # 2. Rule 7 `escaping_markdown_link` co-occurrence prefilter + multiline `[ref]:\n  ../outside.md` parity.
    assert grade_output_hygiene("See [label\n](../outside.md) here.\n") == [
        ("escaping_markdown_link", "../outside.md")
    ]
    assert grade_output_hygiene("See [x].\n\n[x]:\n  ../outside.md\n") == [
        ("escaping_markdown_link", "../outside.md")
    ]
    assert grade_output_hygiene("See [y].\r\n\r\n  [y]:   \r\n\t<../outside_ref.md>\r\n") == [
        ("escaping_markdown_link", "../outside_ref.md")
    ]
    assert (
        grade_output_hygiene(
            "```markdown\n[fenced_ref]:\n  ../not_prose.md\n```\n"
            "[^1]:\n  ../footnote_not_ref.md\n"
        )
        == []
    )

    # Multi-MB `[timestamp]:` log with `../` in shell/prose must NOT run `_strip_fenced_code_blocks`.
    ts_log_25m = (
        "```sh\ncd ../service\n```\n"
        + (
            "[2026-12-27T01:02:03Z]: INFO worker=alpha dir=../cache status=healthy latency_ms=4.2\n"
            * 30_000
        )
    )
    assert len(ts_log_25m) > 2_500_000

    def _forbid_strip_on_ts_log(_text: str) -> str:
        raise AssertionError(
            "_strip_fenced_code_blocks must not run on [timestamp]: logs without escaping link co-occurrence"
        )

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(VALIDATOR, "_strip_fenced_code_blocks", _forbid_strip_on_ts_log)
        assert (
            _assert_under_ms(
                lambda: grade_output_hygiene(
                    ts_log_25m,
                    disabled_rules=ALL_HYGIENE_RULES - {"escaping_markdown_link"},
                )
            )
            == []
        )

    # Appending a genuine multiline escaping reference link to the 2.5 MB `[timestamp]:` log must still fail.
    assert grade_output_hygiene(
        ts_log_25m + "\n[escape_ref]:\n  ../outside_after_logs.md\n",
        disabled_rules=ALL_HYGIENE_RULES - {"escaping_markdown_link"},
    ) == [("escaping_markdown_link", "../outside_after_logs.md")]
    # Zero-whitespace CommonMark reference link definitions (`[ref]:../outside.md`, `[ref]:<../outside.md>`) must also fail.
    for zero_ws_ref, expected_target in (
        ("[ref]:../outside.md\n", "../outside.md"),
        ("See [x].\n\n[x]:<../outside.md>\n", "../outside.md"),
        ("[ref]:foo/../outside.md\n", "foo/../outside.md"),
    ):
        assert grade_output_hygiene(
            zero_ws_ref,
            disabled_rules=ALL_HYGIENE_RULES - {"escaping_markdown_link"},
        ) == [("escaping_markdown_link", expected_target)]

    # 3. `_search_root_trace_workflow_pair` call-syntax precheck parity across Python/TS/Go & 25,000-span JSONL.
    sdk_wf_cases = [
        '@trace("support_bot")\ndef handle():\n    span.set_attribute("neatlogs.workflow.name", "support_bot")\n',
        '@neatlogs.trace("support_bot")\ndef handle():\n    span.set_attribute("neatlogs.workflow.name", "support_bot")\n',
        'with neatlogs.trace("support_bot", kind="WORKFLOW") as root:\n    root.set_attribute("neatlogs.workflow.name", "support_bot")\n',
        'await trace("support_bot", async (root) => {\n  root.setAttribute("neatlogs.workflow.name", "support_bot");\n});\n',
        'await trace({ name: "support_bot" }, async (root) => {\n  root.setAttribute("neatlogs.workflow.name", "support_bot");\n});\n',
        'ctx, root := neatlogs.StartSpan(ctx, "support_bot")\nroot.SetAttribute("neatlogs.workflow.name", "support_bot")\n',
        'ctx, root := neatlogs.StartTrace(ctx, "support_bot")\nroot.SetAttribute("neatlogs.workflow.name", "support_bot")\n',
        'ctx, root := Trace(ctx, "support_bot")\nroot.SetAttribute("neatlogs.workflow.name", "support_bot")\n',
        'with neatlogs.trace("Refund order #42", kind="WORKFLOW") as root:\n    root.set_attribute("neatlogs.workflow.name", "support_bot")\n',
    ]
    for sample in sdk_wf_cases:
        got_wf = _search_root_trace_workflow_pair(sample)
        ref_wf = ROOT_TRACE_WORKFLOW_PAIR_RE.search(sample)
        assert (None if got_wf is None else got_wf.span()) == (
            None if ref_wf is None else ref_wf.span()
        ), sample

    jsonl_25k = (
        '{"trace_id":"tr_001","span_id":"sp_001","name":"support_bot",'
        '"attributes":{"neatlogs.workflow.name":"support_bot","kind":"WORKFLOW"}}\n'
    ) * 25_000
    assert len(jsonl_25k) > 3_300_000
    assert _assert_under_ms(lambda: _search_root_trace_workflow_pair(jsonl_25k)) is None
    assert (
        _assert_under_ms(
            lambda: _search_root_trace_workflow_pair(
                "# Export summary (25k spans)\n" + jsonl_25k
            )
        )
        is None
    )
    jsonl_with_violation = (
        jsonl_25k
        + 'with neatlogs.trace("support_bot"):\n    root.set_attribute("neatlogs.workflow.name", "support_bot")\n'
    )
    hit_wf = _assert_under_ms(
        lambda: _search_root_trace_workflow_pair(jsonl_with_violation)
    )
    assert hit_wf is not None and hit_wf.group(2) == "support_bot"


def test_w9e_zero_copy_ws_sparse_call_openers_fence_bisect_nli_leapfrog_and_digest_casefold(
    tmp_path: Path,
) -> None:
    import tracemalloc

    # 1. Win 9E-1: Zero-copy `_has_non_ascii_ws_byte` on multi-MB `\n`-framed indented JSON
    # plus `_CALL_OPEN_B1_RE` / `_CALL_OPEN_B2_RE` / `_CALL_OPEN_B3_RE` differential parity.
    assert _has_non_ascii_ws_byte(b"") is False
    assert _has_non_ascii_ws_byte(b" \t\n\r\x0b\x0c" * 5000) is False
    assert _has_non_ascii_ws_byte((b"\n" * 40_000) + b"x" + (b"\n" * 40_000)) is True

    framed_indented_12m = b"\n" + (b'  {"span_id": "sp_0001", "ok": true},\n' * 320_000)
    assert len(framed_indented_12m) > 12_000_000
    tracemalloc.start()
    try:
        before_cur, _ = tracemalloc.get_traced_memory()
        assert _has_non_ascii_ws_byte(framed_indented_12m) is True
        _, peak_after = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # Previously `utf8.lstrip(...)` allocated a 12 MB copy; zero-copy regex search allocates < 16 KiB.
    assert (peak_after - before_cur) < 16_384

    b1_b2_b3_edge_cases = [
        'neatlogs.trace"direct_b1"\n"neatlogs.workflow.name": "direct_b1"\n',
        'trace  (  {  name  :  "spaced_b2"  }  )\n"neatlogs.workflow.name" =\n  "spaced_b2"\n',
        'trace("outer trace("inner_wf")' + ("x" * 235) + ' "neatlogs.workflow.name": "inner_wf"',
        'trace("multi_wf") "neatlogs.workflow.name": "other_wf" "neatlogs.workflow.name": "multi_wf"',
        'StartSpan(ctx, "outer StartSpan(ctx2, "go_inner")'
        + ("x" * 230)
        + ' "neatlogs.workflow.name": "go_inner"',
        'StartSpan(ctx, "go_wf"):' + ("x" * 238) + '"neatlogs.workflow.name": "go_wf"',
        'StartSpan(ctx, "go_wf"):' + ("x" * 239) + '"neatlogs.workflow.name": "go_wf"',
    ]
    for sample in b1_b2_b3_edge_cases:
        got = _search_root_trace_workflow_pair(sample)
        ref = ROOT_TRACE_WORKFLOW_PAIR_RE.search(sample)
        assert (None if got is None else (got.span(), got.group(2))) == (
            None if ref is None else (ref.span(), ref.group(2))
        ), sample

    # 2. Win 9E-3: Fence-bisected `> 8,192`-char pure-LF escaping-link parity across CommonMark
    # §4.4 indented/tab code blocks, list continuations, list-nested fences, badges, and >1.5 MB scaling.
    pad_9k = "# Section\n\nSee [clean](references/ok.md) and [site](https://docs.neatlogs.com).\n\n" * 120
    assert len(pad_9k) > 9000

    def _ref_escaping_violations(doc: str) -> list[tuple[str, str]]:
        inl = [t for t in VALIDATOR._scan_inline_markdown_links(doc) if "../" in t]
        refs = ESCAPING_REF_LINK_RE.findall(VALIDATOR._strip_fenced_code_blocks(doc))
        return [
            ("escaping_markdown_link", t)
            for t in (*inl, *refs)
            if not t.strip().startswith(("http://", "https://"))
        ]

    only_esc = ALL_HYGIENE_RULES - {"escaping_markdown_link"}
    cm_9k_cases = [
        pad_9k + "    [indented_without_any_doc_fence](../outside.md)\n\n\t[tab_ref]: ../outside_tab.md\n",
        "```sh\necho ok\n```\n\n"
        + pad_9k
        + "    [indented_code_with_doc_fence](../outside.md)\n\n\t[tab_ref]: ../outside_tab.md\n",
        "```sh\necho ok\n```\n\n"
        + pad_9k
        + "- List item\n\n    [list_continuation_is_link](../outside_list.md)\n",
        pad_9k + "[ref_4sp]:\n    ../outside_4sp_continuation.md\n",
        pad_9k + "- List item\n  ```markdown\n  [fenced_in_list](../no.md)\n    ```\n",
        pad_9k + "- List item\n    ```markdown\n    [fenced_4sp_in_list](../no.md)\n    ```\n",
        pad_9k + "    ```markdown\n[top_level_4sp_is_not_fence](../outside_real.md)\n    ```\n",
        pad_9k
        + "~~~markdown\n[tilde_fenced](../no.md)\n\n[tilde_ref]: ../no_ref.md\n~~~\n\n"
        + "Badge [![b](../badge.png)](https://example.com/../safe_http) and [r]:../zero_ws.md\n",
        pad_9k + "Escaped newline [a\\\n\nb](../../outside_escaped_nl.md) end.\n",
    ]
    for doc in cm_9k_cases:
        assert (
            grade_output_hygiene(doc, disabled_rules=only_esc)
            == _ref_escaping_violations(doc)
        ), doc

    fenced_example_15m = (
        "```markdown\n"
        "Do not write [escape](../outside.md) or:\n\n"
        "[escape_ref]: ../outside_ref.md\n"
        "```\n\n"
        + (
            "See [trace guide](references/traces.md) and [docs](https://docs.neatlogs.com/v2).\n\n"
            * 18_000
        )
    )
    assert len(fenced_example_15m) > 1_400_000
    assert (
        _assert_under_ms(
            lambda: grade_output_hygiene(fenced_example_15m, disabled_rules=only_esc)
        )
        == []
    )
    bad_tail_15m = (
        fenced_example_15m
        + "Tail [leak](../outside_tail.md)\n\n[tail_ref]:<../ref_tail.md>\n"
    )
    assert _assert_under_ms(
        lambda: grade_output_hygiene(bad_tail_15m, disabled_rules=only_esc)
    ) == [
        ("escaping_markdown_link", "../outside_tail.md"),
        ("escaping_markdown_link", "../ref_tail.md"),
    ]

    # 3. Win 9E-4a: Dual-anchor leapfrog parity when `neatlogs` CLI lines and JSONL `nli_` lines interleave.
    def _ref_search_nli(sample: str) -> str | None:
        folded = (
            _FOLDED_BACKSLASH_NEWLINE_RE.sub(" ", sample)
            if "\\" in sample
            else sample
        )
        m = NLI_KEY_IN_CLI_RE.search(folded)
        return None if m is None else m.group(0)

    tok_k = "NEATLOGS_" + "TOKEN"
    nli_pfx = "nli_" + "synthetic_"
    nlsa_pfx = "nlsa_" + "synthetic_"
    leapfrog_cases = [
        f"echo {tok_k} ok; export {tok_k}=\n  {nli_pfx}second_nt_bridge\n",
        f"Prose `nli_` marker\nneatlogs --help\nexport {tok_k} =\n  \"{nli_pfx}after_help\"\n",
        f'export {tok_k}="{nlsa_pfx}ok"\n'
        + ("neatlogs traces list --json\n" * 50)
        + (f'{{"ingest_prefix":"{nli_pfx}json_only"}}\n' * 50),
        f'export {tok_k}="{nlsa_pfx}ok"\n'
        + ("neatlogs traces list --json\n" * 20)
        + (f'{{"ingest_prefix":"{nli_pfx}json_only"}}\n' * 20)
        + f'"${{BASE[@]}}" traces get tr_1 --token {nli_pfx}base_leak\n',
    ]
    for sample in leapfrog_cases:
        got_nli = _search_nli_key_in_cli(sample)
        assert (None if got_nli is None else got_nli.group(0)) == _ref_search_nli(
            sample
        ), sample

    # 4. Win 9E-4b: `maxsize=16384` `_file_digest_cached` -> `512`-entry digest-keyed casefold cache
    # across 700 skills (2,100 files) + >512 distinct-content eviction & disk mutation invalidation.
    assert _file_digest_cached.cache_info().maxsize == 16384
    assert _casefold_file_cached.cache_info().maxsize == 512
    assert _build_casefolded_corpus_cached.cache_info().maxsize == 512

    skills_700 = tmp_path / "skills_700"
    skills_700.mkdir()
    shared_m = "---\nname: neatlogs-s\ndescription: Clean.\n---\n\n# Clean\n\nSee [a](references/a.md).\n"
    shared_r = "# Ref A\n\nShared concept omega.\n"
    fkeys_700: list[tuple[str, int, int]] = []
    corpus_pairs_700: list[tuple[tuple[str, int, int], tuple[tuple[str, int, int], ...]]] = []
    for idx in range(700):
        sd = skills_700 / f"s-{idx:04d}"
        rd = sd / "references"
        rd.mkdir(parents=True)
        pm = sd / "SKILL.md"
        pr = rd / "a.md"
        pm.write_text(shared_m, encoding="utf-8")
        pr.write_text(shared_r, encoding="utf-8")
        pm_s = os.path.realpath(pm)
        pr_s = os.path.realpath(pr)
        st_m = os.stat(pm_s)
        st_r = os.stat(pr_s)
        mk = (pm_s, st_m.st_mtime_ns, st_m.st_size)
        rk = (pr_s, st_r.st_mtime_ns, st_r.st_size)
        fkeys_700.extend((mk, rk))
        corpus_pairs_700.append((mk, (rk,)))

    _casefold_file_cached.cache_clear()
    _build_casefolded_corpus_cached.cache_clear()
    for fk in fkeys_700:
        assert "clean" in _casefold_file_cached(*fk) or "omega" in _casefold_file_cached(*fk)
    assert _casefold_file_cached.cache_info().currsize == 2

    hits_before = _casefold_file_cached.cache_info().hits
    assert _assert_under_ms(
        lambda: [
            _build_casefolded_corpus_cached(mk, rks) for mk, rks in corpus_pairs_700
        ]
    )
    assert _build_casefolded_corpus_cached.cache_info().currsize == 1
    for fk in fkeys_700:
        _casefold_file_cached(*fk)
    assert _casefold_file_cached.cache_info().hits >= hits_before + len(fkeys_700)

    # Eviction safety when > 512 truly distinct files are casefolded: currsize stays <= 512
    # and evicted entries recompute seamlessly from disk.
    distinct_dir = tmp_path / "distinct_550"
    distinct_dir.mkdir()
    distinct_keys: list[tuple[str, int, int]] = []
    for idx in range(550):
        dp = distinct_dir / f"doc_{idx:04d}.md"
        dp.write_text(f"# Distinct Heading {idx:04d}\n", encoding="utf-8")
        dp_s = os.path.realpath(dp)
        st_d = os.stat(dp_s)
        distinct_keys.append((dp_s, st_d.st_mtime_ns, st_d.st_size))
        assert _casefold_file_cached(*distinct_keys[-1]) == f"# distinct heading {idx:04d}\n"
    assert _casefold_file_cached.cache_info().currsize <= 512
    assert _casefold_file_cached(*distinct_keys[0]) == "# distinct heading 0000\n"


def test_w10e_linear_escaping_links_coalesced_workflow_folded_raw_prompt_and_exact_sdk_nli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Win 10E-2: Linearize Rule 7 `_find_escaping_markdown_links` across dense multi-item
    # indented lists (both clean `../` items + 1 tail leak AND dense escaping items hitting
    # `stripped_budget > len(text)` O(N) whole-document fallback).
    only_esc = ALL_HYGIENE_RULES - {"escaping_markdown_link"}
    indented_list_1800 = (
        "# Deployment runbook\n\nSee [guide](references/deploy.md).\n\n"
        + "".join(
            f"- Step {i}:\n\n    cd ../service_{i:04d} && pytest -q\n\n"
            for i in range(1800)
        )
        + "Tail [leak](../outside.md)\n"
    )
    assert _assert_under_ms(
        lambda: grade_output_hygiene(indented_list_1800, disabled_rules=only_esc)
    ) == [("escaping_markdown_link", "../outside.md")]

    # Dense indented list where EVERY list continuation is an escaping link -> triggers
    # `stripped_budget > len(text)` O(N) fallback with 100% target parity.
    dense_list_leaks = "# List leaks\n\n" + "".join(
        f"- Item {i}\n\n    [escape_{i}](../outside_{i:04d}.md)\n\n"
        for i in range(400)
    )
    expected_dense = tuple(f"../outside_{i:04d}.md" for i in range(400))
    assert (
        _assert_under_ms(
            lambda: _find_escaping_markdown_links(
                dense_list_leaks, want_inline=True, want_ref=True
            )
        )
        == expected_dense
    )

    # CommonMark §4.4 indented code block (NOT under a list item) inside >8 KiB LF doc must still be ignored.
    cm44_pad = "# Clean\n\nSee [ok](references/a.md).\n\n" * 300
    cm44_doc = (
        cm44_pad
        + "    [indented_code_not_link](../ignored_code.md)\n\n"
        + "- Real list\n\n    [list_cont_link](../real_escape.md)\n"
    )
    assert _find_escaping_markdown_links(
        cm44_doc, want_inline=True, want_ref=True
    ) == ("../real_escape.md",)

    # Top-level conservative prefilter skips `_collect_lf_fence_intervals_up_to` when no escaping link can exist.
    clean_lf_dotdot = (
        "# Runbook\n\nSee [a](references/a.md) and [b].\n\n[b]: references/b.md\n\n"
        + ("Run `cd ../repo && ls ../shared` first.\n\n" * 3000)
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            sys.modules[__name__],
            "_collect_lf_fence_intervals_up_to",
            lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("must short-circuit before fence collection")
            ),
        )
        assert (
            _assert_under_ms(
                lambda: _find_escaping_markdown_links(
                    clean_lf_dotdot, want_inline=True, want_ref=True
                )
            )
            == ()
        )

    # 2. Win 10E-3: Coalesced window scanning in Rule 5 `_search_root_trace_workflow_pair`.
    wf_sandwich = (
        'root.set_attribute("neatlogs.workflow.name", "checkout_flow")\n'
        + (
            'with neatlogs.trace("Validate item", kind="TASK"):\n'
            '    ctx, sp = StartSpan(ctx, "db_query")\n'
            * 22_000
        )
        + 'root.set_attribute("neatlogs.workflow.name", "checkout_flow")\n'
    )
    assert _assert_under_ms(lambda: _search_root_trace_workflow_pair(wf_sandwich)) is None

    wf_sandwich_tail_hit = (
        wf_sandwich
        + '\nwith neatlogs.trace("checkout_flow"):\n'
        + '    root.set_attribute("neatlogs.workflow.name", "checkout_flow")\n'
    )
    hit_wf = _assert_under_ms(
        lambda: _search_root_trace_workflow_pair(wf_sandwich_tail_hit)
    )
    ref_wf = ROOT_TRACE_WORKFLOW_PAIR_RE.search(wf_sandwich_tail_hit)
    assert hit_wf is not None and ref_wf is not None and hit_wf.span() == ref_wf.span()

    # Adversarial multi-KB `\s*` runs across `StartSpan` and `trace({name: ...})`.
    ws_2k = " " * 2000
    wf_ws_cases = [
        f'StartSpan{ws_2k}({ws_2k}{"c" * 115},{ws_2k}"go_wf"){("x" * 230)}"neatlogs.workflow.name":{ws_2k}"go_wf"',
        f'trace{ws_2k}({ws_2k}{{{ws_2k}name{ws_2k}:{ws_2k}"ts_wf"}})\n"neatlogs.workflow.name" = "ts_wf"',
    ]
    for sample in wf_ws_cases:
        got_m = _search_root_trace_workflow_pair(sample)
        ref_m = ROOT_TRACE_WORKFLOW_PAIR_RE.search(sample)
        assert got_m is not None and ref_m is not None and got_m.span() == ref_m.span()

    # 3. Win 10E-4: Folded C bytes RHS/f-string + Kelvin U+212A exclusion + localized `{İ, ı, ſ}` windows.
    rhs_fstring_kelvin_doc = (
        "# Kelvin 298\u212a benchmark\n"
        + (
            '"neatlogs.session.name": title_str\n'
            'session_name = f"Checkout order #{order_id} ({item_count} items)"\n'
            "sessionName: turn_summary\n"
            * 6000
        )
    )
    assert (
        _assert_under_ms(lambda: _search_raw_prompt_session_name(rhs_fstring_kelvin_doc))
        is None
    )

    dense_turkish_500k = (
        '# \u0130stanbul \u0130\u015flem \u00d6zeti (prompt.format / "neatlogs.session.name": "\u0130stanbul")\n'
        + (
            "Clean operational summary for trace latency, session_name = title, and \u0131/\u0130 metrics.\n"
            * 7500
        )
    )
    assert (
        _assert_under_ms(lambda: _search_raw_prompt_session_name(dense_turkish_500k))
        is None
    )

    pad_3k = "clean line without violation\n" * 120
    icase_parity_cases = [
        "# \u0130stanbul\n" + pad_3k + '"neatlogs.session.name": user_prompt\n',
        'session_name = req.prompt\n' + pad_3k + "# \u0130stanbul tail\n",
        "# \u0130stanbul top\n"
        + pad_3k
        + "sessionName: raw_query\n"
        + pad_3k
        + "# \u017flong-s bottom\n",
        "# \u0130stanbul top\n"
        + pad_3k
        + f'"neatlog\u017f.\u017fe\u017f\u017f\u0130on.name": f"{("a" * 650)}{{u\u017fer_me\u017f\u017fage}}"\n',
        "# \u0130stanbul top\n"
        + pad_3k
        + f'\u017fe\u017f\u017f\u0131on_name{(" " * 600)}={(" " * 600)}raw_\u0131nput\n',
        "\u212a_client.user_prompt.slice(0, 32)",
        "\u212auser_prompt.slice(0, 32)",
        "session_name = user_input\u0130",
        "session_name = user_prompt\u2014",
        'other_on_name = f"a {prompt"; session_name = f"b {prompt}" # \u0130',
    ]
    for sample in icase_parity_cases:
        got_rp = _search_raw_prompt_session_name(sample)
        ref_rp = RAW_PROMPT_SESSION_NAME_RE.search(sample)
        if ref_rp is None:
            assert got_rp is None, sample
        else:
            assert (
                got_rp is not None
                and got_rp.span() == ref_rp.span()
                and got_rp.group(0) == ref_rp.group(0)
            ), sample

    # 4. Win 10E-5: Rule 2 exact 3-literal C `memmem` prefilter + monkeypatch safety & Rule 4 word-bounded `\bnli_`.
    only_rule2 = ALL_HYGIENE_RULES - {"forbidden_sdk_identifier"}
    custom_fields_15m = "# SDK Reference\n" + (
        "payload = {'custom_fields': meta, 'userCustomFields': extra}\n" * 25_000
    )
    assert (
        _assert_under_ms(
            lambda: grade_output_hygiene(custom_fields_15m, disabled_rules=only_rule2)
        )
        == []
    )
    for ident in (
        "session_custom_fields",
        "sessionCustomFields",
        "SessionCustomFields",
    ):
        assert grade_output_hygiene(
            f"x = {ident}\n", disabled_rules=only_rule2
        ) == [("forbidden_sdk_identifier", ident)]
        assert grade_output_hygiene(
            custom_fields_15m + f"\nx = {ident}\n", disabled_rules=only_rule2
        ) == [("forbidden_sdk_identifier", ident)]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            VALIDATOR,
            "FORBIDDEN_SDK_IDENTIFIERS",
            re.compile(r"legacy_custom_ident_w10e"),
        )
        assert grade_output_hygiene(
            "use legacy_custom_ident_w10e\n", disabled_rules=only_rule2
        ) == [("forbidden_sdk_identifier", "legacy_custom_ident_w10e")]
        assert grade_output_hygiene(
            ("pad " * 1500) + "use legacy_custom_ident_w10e\n",
            disabled_rules=only_rule2,
        ) == [("forbidden_sdk_identifier", "legacy_custom_ident_w10e")]

    only_rule4 = ALL_HYGIENE_RULES - {"nli_ingest_key_in_cli"}
    interleaved_non_word_nli = (
        "neatlogs traces list --tag foo_nli_bar --note `nli_` --glob nli_* --json\n"
        * 15_000
    )
    assert (
        _assert_under_ms(
            lambda: grade_output_hygiene(
                interleaved_non_word_nli, disabled_rules=only_rule4
            )
        )
        == []
    )
    assert (
        _assert_under_ms(lambda: _search_nli_key_in_cli(interleaved_non_word_nli))
        is None
    )

    def _ref_nli(s: str) -> str | None:
        folded = _FOLDED_BACKSLASH_NEWLINE_RE.sub(" ", s) if "\\" in s else s
        m = NLI_KEY_IN_CLI_RE.search(folded)
        return None if m is None else m.group(0)

    nli_boundary_cases = [
        "neatlogs ping \u2014nli_synthetic_emdash_01\n",
        "neatlogs ping \u00e9nli_synthetic_accented_word_02\n",
        "neatlogs ping foo\\\nnli_synthetic_folded_boundary_03\n",
        "neatlogs ping nli_\\\nabc_not_token_04\n",
        interleaved_non_word_nli + "neatlogs ping --token nli_synthetic_tail_05\n",
    ]
    for sample in nli_boundary_cases:
        got_n = _search_nli_key_in_cli(sample)
        assert (None if got_n is None else got_n.group(0)) == _ref_nli(sample), sample
        got_hyg = grade_output_hygiene(sample, disabled_rules=only_rule4)
        exp_n = _ref_nli(sample)
        assert got_hyg == ([] if exp_n is None else [("nli_ingest_key_in_cli", exp_n)])
