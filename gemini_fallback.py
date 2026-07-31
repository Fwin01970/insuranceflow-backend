"""
gemini_fallback.py
------------------------------------------------------------------
Fallback natural-language querying using the Gemini API (free tier -
no billing required), used when Genie is unavailable or fails. Gemini
generates SQL from the question; we validate it's read-only before
ever executing it, then run it through the same
databricks_client.run_query() as everything else, then ask Gemini to
explain the result in plain language.

REQUIRES:
    pip install google-genai --break-system-packages
    GEMINI_API_KEY in .env (get one free, no card needed, at
    aistudio.google.com -> Get API key)

SAFETY: Gemini-generated SQL is validated before execution:
  - Must be a single SELECT statement
  - No INSERT/UPDATE/DELETE/DROP/ALTER/CREATE/TRUNCATE/GRANT/REVOKE
  - No semicolon-separated multiple statements
If validation fails, the query is REJECTED, not executed.

NOTE: Gemini's free tier has real rate limits (requests per minute
and per day) - fine for occasional testing, not for a high-volume
production workload. Check aistudio.google.com's usage page for your
project's live limits if you hit a 429 error.
"""

import os
import re
import time

from databricks_client import run_query

try:
    from google import genai
    _GEMINI_AVAILABLE = True
except ImportError:
    _GEMINI_AVAILABLE = False

CATALOG = "databricks_7405610968279077"
SCHEMA = "insurance_flow"

# Gemini 3.5 Flash - the current free-tier model as of July 2026.
# (gemini-2.5-flash was retired for new accounts - if this stops
# working in the future, check ai.google.dev/gemini-api/docs/models
# for the current recommended free-tier model name.)
MODEL_NAME = "gemini-3.5-flash"

SCHEMA_CONTEXT = f"""
You are generating SQL for Databricks SQL. Every table reference MUST
use the FULL three-part name exactly as shown below - catalog AND
schema AND table name, all three parts, every time. Never drop the
schema part ({SCHEMA}) and never use just catalog.table.

Available tables (copy these exact fully-qualified names):

{CATALOG}.{SCHEMA}.gold_mgmt_combined_ratio(period, management_segment, total_premium,
  total_losses, allocated_expenses, loss_ratio_pct,
  expense_ratio_pct, combined_ratio_pct, profitability_status)

{CATALOG}.{SCHEMA}.gold_mgmt_enterprise_risk_scorecard(risk_domain, metric_name, metric_value, unit)

{CATALOG}.{SCHEMA}.gold_mgmt_growth_retention(management_segment, total_new_business,
  win_rate_pct, active_policies_count, auto_renewal_rate_pct, lapsed_cancelled_count)

{CATALOG}.{SCHEMA}.gold_mgmt_reserve_adequacy(management_segment, total_liability_reserve,
  total_written_premium, reserve_adequacy_ratio_pct, adequacy_status,
  unprofitable_products)

{CATALOG}.{SCHEMA}.gold_mgmt_capital_risk_transfer(domain, metric_name, metric_value, unit)

{CATALOG}.{SCHEMA}.gold_mgmt_customer_experience(management_segment, total_budget_spent,
  win_rate_pct, avg_satisfaction_score, fcr_rate_pct, dissatisfied_count)

{CATALOG}.{SCHEMA}.gold_mgmt_operational_health(domain, metric_name, metric_value, unit)

management_segment values are: 'All Lines', 'P&C', 'L&A', 'A&H', 'S&S'.

IMPORTANT: the `period` column in gold_mgmt_combined_ratio is a STRING,
not a number - it contains either a 4-digit year as text (e.g. '2020',
'2024') OR the literal text 'All Years' (the all-time total row).
Never CAST or numerically compare this column - always compare it as
a string (e.g. WHERE period = '2024', or WHERE period != 'All Years').

Respond with ONLY the SQL query, no explanation, no markdown code
fences, no semicolon at the end. A single SELECT statement only, and
remember: every table name has THREE parts, catalog.schema.table.

Question: {{question}}
"""


def is_gemini_enabled() -> bool:
    if not _GEMINI_AVAILABLE:
        return False
    return bool(os.environ.get("GEMINI_API_KEY"))


def _generate_with_retry(client, model, contents, max_retries=3):
    """
    Retries with exponential backoff (2s, 4s, 8s) on transient errors
    like the 503 'high demand' overload we've hit repeatedly on
    Gemini's free tier. Only retries on 503/UNAVAILABLE - a real error
    (bad API key, invalid request) fails immediately, not after 3
    pointless retries.
    """
    last_error = None
    for attempt in range(max_retries):
        try:
            return client.models.generate_content(model=model, contents=contents)
        except Exception as e:
            last_error = e
            is_transient = "503" in str(e) or "UNAVAILABLE" in str(e) or "overloaded" in str(e).lower()
            if not is_transient or attempt == max_retries - 1:
                raise
            wait_seconds = 2 ** (attempt + 1)  # 2, 4, 8
            print(f"Gemini overloaded (attempt {attempt + 1}/{max_retries}), retrying in {wait_seconds}s...")
            time.sleep(wait_seconds)
    raise last_error


def _validate_sql_is_safe(sql: str) -> str:
    """Raises ValueError if the SQL isn't a safe, single, read-only SELECT."""
    cleaned = sql.strip().rstrip(";").strip()

    if not cleaned.upper().startswith("SELECT"):
        raise ValueError("Generated query must be a SELECT statement.")

    if ";" in cleaned:
        raise ValueError("Multiple statements are not allowed.")

    forbidden = ["INSERT", "UPDATE", "DELETE", "DROP", "ALTER",
                 "CREATE", "TRUNCATE", "GRANT", "REVOKE", "MERGE"]
    upper = cleaned.upper()
    for word in forbidden:
        if re.search(rf"\b{word}\b", upper):
            raise ValueError(f"Query contains forbidden keyword: {word}")

    return cleaned


def ask(question: str):
    """
    Full pipeline: question -> Gemini generates SQL -> validate ->
    execute -> Gemini explains result in plain language.
    """
    if not is_gemini_enabled():
        raise RuntimeError(
            "Gemini fallback is not configured - install google-genai and "
            "set GEMINI_API_KEY in .env"
        )

    client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))

    # Step 1: generate SQL
    sql_response = _generate_with_retry(
        client, MODEL_NAME, SCHEMA_CONTEXT.format(question=question)
    )
    raw_sql = sql_response.text.strip()
    raw_sql = re.sub(r"^```sql\s*|\s*```$", "", raw_sql, flags=re.IGNORECASE).strip()

    safe_sql = _validate_sql_is_safe(raw_sql)

    # Step 2: execute the validated query
    result = run_query(safe_sql)

    # Step 3: ask Gemini to explain the result in plain language
    explain_response = _generate_with_retry(
        client, MODEL_NAME,
        (
            f"The question was: {question}\n"
            f"The query returned these columns: {result['columns']}\n"
            f"And these rows: {result['rows']}\n"
            f"Answer the original question in 2-3 plain-language sentences, "
            f"citing specific numbers from the data."
        ),
    )
    answer = explain_response.text.strip()

    return {
        "answer": answer,
        "sql_used": safe_sql,
        "columns": result["columns"],
        "rows": result["rows"],
    }