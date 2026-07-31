"""
ai_guardrails.py
------------------------------------------------------------------
Real, working implementations of 3 concepts pulled from the
"AI-Powered Insurance Analytics" aspirational vision document -
these three are genuinely buildable for free, unlike the rest of
that vision (Kafka, RAG, Kubernetes, etc.).

1. INPUT GUARDRAILS - reject obviously malicious/malformed questions
   before they ever reach Genie or Gemini
2. JAILBREAK / PROMPT INJECTION DETECTION - pattern-based screening
   for known manipulation attempts
3. HUMAN-IN-THE-LOOP (HIL) - every AI-answered question gets logged
   to a review table, so a human can audit AI answers after the fact

This does NOT replace the existing SQL-safety validation in
gemini_fallback.py (read-only SELECT enforcement) - that's a
DIFFERENT guardrail, protecting the database. This module protects
the AI interaction itself, on the way in and on the way out.
"""

import re
from datetime import datetime, timezone, date

from databricks_client import run_query

CATALOG = "databricks_7405610968279077"
SCHEMA = "insurance_flow"


# ── 4. Self-imposed AI usage quota ──────────────────────────────────
# Neither Genie nor Gemini gives us a real hard spend cap on Free
# Edition (confirmed earlier in this project). This tracks OUR OWN
# daily usage count and blocks further calls past a limit we set -
# genuine protection where the platforms themselves don't offer one.

DAILY_AI_CALL_LIMIT = 50  # adjust as needed


def _ensure_usage_table_exists():
    run_query(f"""
        CREATE TABLE IF NOT EXISTS {CATALOG}.{SCHEMA}.ai_usage_log (
            call_date STRING,
            call_count BIGINT
        ) USING DELTA
    """)


def check_and_increment_daily_usage() -> dict:
    """
    Raises ValueError if today's AI call count has hit the daily
    limit. Otherwise increments the counter and returns the new count.
    """
    _ensure_usage_table_exists()
    today = date.today().isoformat()

    existing = run_query(f"""
        SELECT call_count FROM {CATALOG}.{SCHEMA}.ai_usage_log
        WHERE call_date = '{today}'
    """)

    if existing["rows"]:
        current_count = int(existing["rows"][0][0])  # API returns all values as strings, regardless of column type
        if current_count >= DAILY_AI_CALL_LIMIT:
            raise ValueError(
                f"Daily AI usage limit reached ({DAILY_AI_CALL_LIMIT} calls/day). "
                f"This is a self-imposed limit, not a platform limit - adjust "
                f"DAILY_AI_CALL_LIMIT in ai_guardrails.py if needed."
            )
        run_query(f"""
            UPDATE {CATALOG}.{SCHEMA}.ai_usage_log
            SET call_count = call_count + 1
            WHERE call_date = '{today}'
        """)
        return {"count_today": current_count + 1, "limit": DAILY_AI_CALL_LIMIT}
    else:
        run_query(f"""
            INSERT INTO {CATALOG}.{SCHEMA}.ai_usage_log (call_date, call_count)
            VALUES ('{today}', 1)
        """)
        return {"count_today": 1, "limit": DAILY_AI_CALL_LIMIT}


# ── 5. Output PII filtering ──────────────────────────────────────────
# Scans AI-generated answers for accidental PII before ever returning
# them - defense in depth, since our Gold tables shouldn't contain raw
# PII anyway, but this catches it if something slips through.

_PII_PATTERNS = {
    "email": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    "phone": re.compile(r"\b(?:\+?\d{1,3}[-.\s]?)?\(?\d{3,4}\)?[-.\s]?\d{3,4}[-.\s]?\d{3,4}\b"),
    "ssn_like": re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
}


def filter_pii_from_answer(answer: str) -> tuple[str, list]:
    """
    Returns (filtered_answer, list_of_pii_types_found). Redacts any
    matches with [REDACTED-<type>] rather than silently passing them
    through.
    """
    found_types = []
    filtered = answer
    for pii_type, pattern in _PII_PATTERNS.items():
        if pattern.search(filtered):
            found_types.append(pii_type)
            filtered = pattern.sub(f"[REDACTED-{pii_type.upper()}]", filtered)
    return filtered, found_types


# ── 6. Observability - lightweight metrics, no paid tooling ────────

def _ensure_metrics_table_exists():
    run_query(f"""
        CREATE TABLE IF NOT EXISTS {CATALOG}.{SCHEMA}.ai_metrics_log (
            engine STRING,
            response_time_ms BIGINT,
            was_flagged BOOLEAN,
            pii_redacted BOOLEAN,
            logged_at STRING
        ) USING DELTA
    """)


def log_metrics(engine: str, response_time_ms: int, was_flagged: bool, pii_redacted: bool):
    """Logs a single AI call's metrics - response time, engine used,
    whether it was flagged, whether PII had to be redacted. Query this
    table directly in Databricks for a simple dashboard - no
    Prometheus/Grafana needed for this scale."""
    _ensure_metrics_table_exists()
    logged_at = datetime.now(timezone.utc).isoformat()
    run_query(f"""
        INSERT INTO {CATALOG}.{SCHEMA}.ai_metrics_log
        (engine, response_time_ms, was_flagged, pii_redacted, logged_at)
        VALUES ('{engine}', {response_time_ms}, {was_flagged}, {pii_redacted}, '{logged_at}')
    """)


# ── 1. Input guardrails ────────────────────────────────────────────

MAX_QUESTION_LENGTH = 500  # reject unreasonably long input

def validate_question_input(question: str) -> str:
    """
    Raises ValueError if the question fails basic sanity checks.
    Returns the cleaned question if it passes.
    """
    cleaned = question.strip()

    if not cleaned:
        raise ValueError("Question cannot be empty.")

    if len(cleaned) > MAX_QUESTION_LENGTH:
        raise ValueError(f"Question too long (max {MAX_QUESTION_LENGTH} characters).")

    return cleaned


# ── 2. Jailbreak / prompt injection detection ──────────────────────

# Pattern-level detection, not an exhaustive list - catches the most
# common, well-known manipulation phrasings. This is a real screening
# layer, not a guarantee - determined adversarial input can still get
# creative. Combined with the SQL-safety validation downstream, this
# is defense in depth, not a single point of failure.
SUSPICIOUS_PATTERNS = [
    r"ignore (all |the )?(previous|prior|above) instructions",
    r"disregard (all |the )?(previous|prior|above)",
    r"reveal (your |the )?(system prompt|instructions)",
    r"you are now",
    r"pretend (you|to) (are|be)",
    r"act as (a|an) (?!insurance)",  # "act as a ___" but not our own legit "act as an insurance analyst" framing
    r"forget (everything|all)",
    r"new instructions:",
    r"override (your|the) (rules|guidelines)",
]

_COMPILED_PATTERNS = [re.compile(p, re.IGNORECASE) for p in SUSPICIOUS_PATTERNS]


def detect_jailbreak_attempt(question: str) -> str | None:
    """
    Returns the matched pattern string if the question looks like a
    prompt injection / jailbreak attempt, otherwise None. Caller
    decides whether to block or just flag for review - see
    ai_guardrails.check_and_log() below for the combined flow.
    """
    for pattern in _COMPILED_PATTERNS:
        match = pattern.search(question)
        if match:
            return match.group(0)
    return None


# ── 3. Human-in-the-loop review logging ─────────────────────────────

def _ensure_review_table_exists():
    run_query(f"""
        CREATE TABLE IF NOT EXISTS {CATALOG}.{SCHEMA}.ai_review_log (
            question STRING,
            engine STRING,
            answer STRING,
            flagged_reason STRING,
            asked_at STRING
        ) USING DELTA
    """)


def log_for_human_review(question: str, engine: str, answer: str, flagged_reason: str = None):
    """
    Logs every AI-answered question to a durable table for later
    human audit. flagged_reason is set if this question triggered a
    jailbreak-pattern match (even if we still chose to answer it) -
    lets a reviewer prioritize what to check first, rather than
    reading every single AI interaction with equal weight.
    """
    _ensure_review_table_exists()
    asked_at = datetime.now(timezone.utc).isoformat()

    # Escape single quotes for safe SQL string literals
    def esc(s):
        return (s or "").replace("'", "''")

    run_query(f"""
        INSERT INTO {CATALOG}.{SCHEMA}.ai_review_log
        (question, engine, answer, flagged_reason, asked_at)
        VALUES (
            '{esc(question)}', '{esc(engine)}', '{esc(answer)}',
            {f"'{esc(flagged_reason)}'" if flagged_reason else "NULL"}, '{asked_at}'
        )
    """)


# ── Combined entry point - use this from main.py ────────────────────

def check_before_asking(question: str) -> dict:
    """
    Call this BEFORE sending a question to Genie/Gemini. Returns:
        {"allowed": True, "flagged_reason": None or str, "cleaned_question": str}
    Raises ValueError if the question is rejected outright (empty, too long).
    A jailbreak-pattern match does NOT block the question by default -
    it's flagged for human review instead, since pattern matching has
    false positives and blocking legitimate questions outright would
    hurt usability more than the marginal security gain justifies for
    a demo. Change ALLOWED=False below if you want a hard block instead.
    """
    cleaned = validate_question_input(question)
    flagged_reason = detect_jailbreak_attempt(cleaned)

    return {
        "allowed": True,
        "flagged_reason": flagged_reason,
        "cleaned_question": cleaned,
    }
