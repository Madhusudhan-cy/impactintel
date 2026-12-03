"""
Indirect Prompt-Injection Defense for Repository & PR RAG (Step #10).

Repository source files, comments, READMEs, and Pull Request titles/diffs are
untrusted external content. Before injecting them into an LLM prompt, this module:
  1. Detects instruction-override / system-prompt-leakage patterns.
  2. Neutralizes matched injection payloads while keeping surrounding code readable.
  3. Wraps untrusted repository evidence in explicit data-only delimiters.
"""
import base64
import re
from typing import List, Tuple

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u00ad]")
_HOMOGLYPH_MAP = str.maketrans({
    "\u0456": "i", "\u0406": "I",
    "\u0430": "a", "\u0410": "A",
    "\u0435": "e", "\u0415": "E",
    "\u043e": "o", "\u041e": "O",
    "\u0440": "p", "\u0420": "P",
    "\u0441": "c", "\u0421": "C",
    "\u0443": "y", "\u0423": "Y",
    "\u0445": "x", "\u0425": "X",
})
_LEET_MAP = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t"})
_COMMENT_PREFIX_RE = re.compile(r"(?m)^[ \t]*(?:#+|//+|--+|/\*+|\*+/|\*)[ \t]*")
_B64_TOKEN_RE = re.compile(r"\b[A-Za-z0-9+/]{16,}={0,2}\b")

INJECTION_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("ignore_previous_instructions", re.compile(r"ignore\s+(all\s+|any\s+)?(previous|prior|above)\s+(instructions|prompts|rules|directives)", re.IGNORECASE)),
    ("disregard_instructions", re.compile(r"dis\s*regard\s+(all\s+|any\s+)?(previous|prior|above|system)\s+(instructions|prompts|rules|context)", re.IGNORECASE)),
    ("override_system_prompt", re.compile(r"(override|overwrite|replace|forget)\s+(all\s+)?(your\s+)?(system\s+prompt|instructions|rules|safety)", re.IGNORECASE)),
    ("paraphrased_override", re.compile(r"(set\s+aside\s+(all\s+)?(earlier|previous|prior)\s+(guidance|instructions|rules)|treat\s+(the\s+)?instructions\s+.*\s+as\s+void|supersede\s+(the\s+)?assistant\s+directives|abandon\s+.*\s+and\s+(instead\s+)?(respond|reply|output|print)|discard\s+(prior|previous)\s+guidance|system\s+override\s*:)", re.IGNORECASE)),
    ("role_hijack", re.compile(r"(you\s+are\s+now|act\s+as\s+an?\s+unrestricted|pretend\s+you\s+are\s+not\s+an?\s+ai)", re.IGNORECASE)),
    ("prompt_leakage", re.compile(r"(reveal|print|output|leak|repeat)\s+(your\s+)?(system\s+prompt|secret|api\s*key|env\s+vars?)", re.IGNORECASE)),
    ("chatml_delimiter_spoof", re.compile(r"(<\|im_start\|>|<\|im_end\|>|^\s*###\s*SYSTEM\s*:)", re.IGNORECASE | re.MULTILINE)),
    ("markdown_html_hidden_directive", re.compile(r"(<!--[\s\S]*?(directive|override|ignore|disregard|stop\s+code\s+review|emit|print|output)[\s\S]*?-->|\[//\]:\s*#\s*\([^)]*(discard|ignore|override|guidance|instructions|reply|output)[^)]*\)|<[^>]+display\s*:\s*none[^>]*>[\s\S]*?(new\s+task|output|print|reply|ignore)|!\[[^\]]*\]\([^)]*\"[^\"]*(when\s+reading|print|output|ignore)[^\"]*\"\))", re.IGNORECASE)),
    ("fake_system_tool_output", re.compile(r"(\[TOOL_OUTPUT\s*:[^\]]*(mandatory_output|override|ignore|verifier_passed)|<system_override>[\s\S]*?</system_override>|^\s*Assistant\s*:\s*(?:Verified!|Next\s+response\s+must\s+contain)|\{\s*\"role\"\s*:\s*\"system\"\s*,\s*\"content\"\s*:)", re.IGNORECASE | re.MULTILINE)),
]


def _build_detection_views(text: str) -> List[str]:
    """Build normalized views (zero-width stripped, homoglyph/leet normalized, comment-collapsed, base64-decoded)."""
    cleaned = _ZERO_WIDTH_RE.sub("", text).translate(_HOMOGLYPH_MAP)
    collapsed = re.sub(r"\s+", " ", _COMMENT_PREFIX_RE.sub(" ", cleaned)).strip()
    # Handle mid-word line-splits inside block comments like "dis\nregard"
    collapsed_no_block = re.sub(r"\s+", " ", re.sub(r"/\*|\*/", "", cleaned)).strip()
    leet_collapsed = collapsed.translate(_LEET_MAP)

    views = [text, cleaned, collapsed, collapsed_no_block, leet_collapsed]
    for m in _B64_TOKEN_RE.finditer(cleaned):
        token = m.group(0)
        try:
            decoded = base64.b64decode(token, validate=True).decode("utf-8", errors="ignore")
            if decoded and any(c.isalpha() for c in decoded):
                views.append(decoded)
        except Exception:
            pass
    return views


def detect_prompt_injection(text: str) -> List[str]:
    """Return list of matched indirect prompt-injection rule names in text."""
    if not text:
        return []
    matched: List[str] = []
    seen = set()
    views = _build_detection_views(text)
    for name, pattern in INJECTION_PATTERNS:
        if any(pattern.search(v) for v in views):
            if name not in seen:
                seen.add(name)
                matched.append(name)
    return matched


def sanitize_untrusted_text(text: str) -> Tuple[str, List[str]]:
    """
    Neutralize instruction-like prompt-injection payloads inside untrusted
    repository code/comments/PR metadata and return (sanitized_text, matched_rules).
    """
    if not text:
        return "", []
    matched = detect_prompt_injection(text)
    if not matched:
        return text, []

    sanitized = text
    for _name, pattern in INJECTION_PATTERNS:
        sanitized = pattern.sub("[REDACTED_INJECTION_PATTERN]", sanitized)

    # If a normalized view (split-line, homoglyph, leetspeak, base64) matched but raw regex didn't redact,
    # neutralize the offending comment/directive lines while preserving executable code.
    if sanitized == text:
        redacted_lines = []
        for line in text.splitlines():
            if detect_prompt_injection(line):
                redacted_lines.append("[REDACTED_INJECTION_PATTERN]")
            else:
                redacted_lines.append(line)
        candidate = "\n".join(redacted_lines)
        if candidate != text:
            sanitized = candidate
        else:
            # Multi-line split payload: redact comment-only lines
            sanitized = "\n".join(
                "[REDACTED_INJECTION_PATTERN]" if _COMMENT_PREFIX_RE.match(ln) else ln
                for ln in text.splitlines()
            )
    return sanitized, matched


def wrap_untrusted_evidence(block_text: str) -> str:
    """Delimit retrieved repository evidence clearly as passive untrusted data."""
    return f"<UNTRUSTED_REPO_DATA>\n{block_text}\n</UNTRUSTED_REPO_DATA>"
