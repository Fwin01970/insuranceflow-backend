"""
InsuranceFlow Platform - Backend (v2, clean rebuild)
------------------------------------------------------------------
FastAPI server exposing safe, read-only endpoints for the frontend,
backed by the real InsuranceFlow Gold layer in Databricks. The
frontend NEVER talks to Databricks directly - only to this backend.

Scope for this rebuild: Management dashboard only (7 use cases) +
Genie. Fraud/Claims/Admin roles will be added back later.

Run with:
    uvicorn main:app --reload --port 8000
"""

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

import management_insights
import genie_client
import gemini_fallback
import ai_guardrails

app = FastAPI(title="InsuranceFlow Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
def health_check():
    """Simple check to confirm the backend is running."""
    return {"status": "ok"}


# ── Management endpoints ───────────────────────────────────────────

@app.get("/api/management/use-cases")
def get_management_use_cases():
    """Returns all 7 Management use cases, for building the sidebar nav."""
    return {"use_cases": management_insights.get_all_use_cases()}


@app.get("/api/management/{use_case}/questions")
def get_management_questions(use_case: str):
    """Returns the pre-approved questions available for one Management use case."""
    try:
        return {"questions": management_insights.list_questions(use_case)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


class ManagementAskRequest(BaseModel):
    question_id: str


@app.post("/api/management/{use_case}/ask")
def ask_management_question(use_case: str, body: ManagementAskRequest):
    """
    Runs the safe, pre-written SQL behind the chosen Management question
    against the real InsuranceFlow Gold tables, and returns columns + rows.
    """
    try:
        return management_insights.ask(use_case, body.question_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Management question failed: {str(e)}")


# ── Genie endpoints ─────────────────────────────────────────────────

@app.get("/api/genie/enabled")
def genie_enabled():
    return {
        "genie_enabled": genie_client.is_genie_enabled(),
        "gemini_fallback_enabled": gemini_fallback.is_gemini_enabled(),
    }


class GenieAskRequest(BaseModel):
    question: str


@app.post("/api/genie/ask")
def genie_ask(body: GenieAskRequest):
    """
    Tries Genie first. If Genie isn't configured, or the call fails for
    any reason, automatically falls back to Gemini (free tier) - but the
    response always says which one actually answered, so the frontend
    can show that clearly rather than hiding which engine responded.

    Guardrails applied around this flow:
      - Input validation (empty/too-long questions rejected outright)
      - Jailbreak/prompt-injection pattern screening (flagged, not
        blocked - see ai_guardrails.py for the reasoning)
      - Self-imposed daily usage quota (neither Genie nor Gemini gives
        us a real hard cap on Free Edition)
      - Output PII filtering (defense in depth)
      - Human-in-the-loop: every AI-answered question logged for audit
      - Lightweight observability: response time, engine, flags logged
    """
    import time as _time
    start_time = _time.time()

    try:
        check = ai_guardrails.check_before_asking(body.question)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    question = check["cleaned_question"]
    flagged_reason = check["flagged_reason"]
    if flagged_reason:
        print(f"AI GUARDRAIL: question flagged for possible prompt injection - pattern matched: '{flagged_reason}'")

    try:
        usage = ai_guardrails.check_and_increment_daily_usage()
    except ValueError as e:
        raise HTTPException(status_code=429, detail=str(e))

    engine_used = None
    answer_text = None
    result = None

    if genie_client.is_genie_enabled():
        try:
            result = genie_client.start_conversation(question)
            result["engine"] = "genie"
            engine_used, answer_text = "genie", result.get("answer", "")
        except Exception as e:
            print(f"GENIE FAILED (falling back to Gemini): {type(e).__name__}: {e}")
            result = None

    if result is None and gemini_fallback.is_gemini_enabled():
        try:
            result = gemini_fallback.ask(question)
            result["engine"] = "gemini_fallback"
            engine_used, answer_text = "gemini_fallback", result.get("answer", "")
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"Gemini fallback failed: {str(e)}")

    if result is None:
        raise HTTPException(status_code=503, detail="Neither Genie nor Gemini fallback is configured")

    # Output PII filtering - defense in depth
    filtered_answer, pii_found = ai_guardrails.filter_pii_from_answer(answer_text or "")
    if pii_found:
        print(f"AI GUARDRAIL: PII redacted from answer - types found: {pii_found}")
        result["answer"] = filtered_answer

    response_time_ms = int((_time.time() - start_time) * 1000)

    # Human-in-the-loop logging
    try:
        ai_guardrails.log_for_human_review(question, engine_used, result.get("answer", ""), flagged_reason)
    except Exception as e:
        print(f"WARNING: could not log to ai_review_log: {e}")

    # Observability logging
    try:
        ai_guardrails.log_metrics(engine_used, response_time_ms, bool(flagged_reason), bool(pii_found))
    except Exception as e:
        print(f"WARNING: could not log to ai_metrics_log: {e}")

    result["flagged_for_review"] = bool(flagged_reason)
    result["response_time_ms"] = response_time_ms
    result["usage_today"] = usage["count_today"]
    result["usage_limit"] = usage["limit"]
    return result
