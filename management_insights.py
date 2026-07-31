"""
management_insights.py
------------------------------------------------------------------
Backend logic for the Management dashboard - guided, pre-approved
questions against all 7 Management Gold tables.
"""

from databricks_client import run_query

CATALOG = "databricks_7405610968279077"
SCHEMA = "insurance_flow"


def _table(name: str) -> str:
    return f"{CATALOG}.{SCHEMA}.{name}"


# ── Handlers, one per guided question ─────────────────────────────

def _combined_ratio_by_segment():
    sql = f"""
        SELECT management_segment, total_premium, total_losses,
               allocated_expenses, loss_ratio_pct, expense_ratio_pct,
               combined_ratio_pct, profitability_status
        FROM {_table('gold_mgmt_combined_ratio')}
        WHERE period = 'All Years'
        ORDER BY CASE WHEN management_segment = 'All Lines' THEN 0 ELSE 1 END,
                 management_segment
    """
    return run_query(sql)


def _combined_ratio_trend():
    sql = f"""
        SELECT period, combined_ratio_pct, loss_ratio_pct, expense_ratio_pct, profitability_status
        FROM {_table('gold_mgmt_combined_ratio')}
        WHERE management_segment = 'All Lines' AND period != 'All Years'
        ORDER BY period
    """
    return run_query(sql)


def _risk_scorecard():
    sql = f"""
        SELECT risk_domain, metric_name, metric_value, unit
        FROM {_table('gold_mgmt_enterprise_risk_scorecard')}
        ORDER BY risk_domain, metric_name
    """
    return run_query(sql)


def _growth_retention_by_segment():
    sql = f"""
        SELECT management_segment, total_new_business, win_rate_pct,
               active_policies_count, auto_renewal_rate_pct, lapsed_cancelled_count
        FROM {_table('gold_mgmt_growth_retention')}
        ORDER BY CASE WHEN management_segment = 'All Lines' THEN 0 ELSE 1 END,
                 management_segment
    """
    return run_query(sql)


def _reserve_adequacy_by_segment():
    sql = f"""
        SELECT management_segment, total_liability_reserve, total_written_premium,
               reserve_adequacy_ratio_pct, adequacy_status, unprofitable_products
        FROM {_table('gold_mgmt_reserve_adequacy')}
        ORDER BY management_segment
    """
    return run_query(sql)


def _capital_risk_transfer():
    sql = f"""
        SELECT domain, metric_name, metric_value, unit
        FROM {_table('gold_mgmt_capital_risk_transfer')}
        ORDER BY domain, metric_name
    """
    return run_query(sql)


def _customer_experience_by_segment():
    sql = f"""
        SELECT management_segment, total_budget_spent, win_rate_pct,
               avg_satisfaction_score, fcr_rate_pct, dissatisfied_count
        FROM {_table('gold_mgmt_customer_experience')}
        ORDER BY CASE WHEN management_segment = 'All Lines' THEN 0 ELSE 1 END,
                 management_segment
    """
    return run_query(sql)


def _operational_health():
    sql = f"""
        SELECT domain, metric_name, metric_value, unit
        FROM {_table('gold_mgmt_operational_health')}
        ORDER BY domain, metric_name
    """
    return run_query(sql)


# ── Question catalog, grouped by use case ─────────────────────────

USE_CASES = {
    "combined_ratio": {
        "label": "Combined Ratio",
        "questions": {
            "cr_all_time_by_segment": {
                "label": "What's our all-time Combined Ratio by segment?",
                "handler": _combined_ratio_by_segment,
                "table": "gold_mgmt_combined_ratio",
            },
            "cr_trend_all_lines": {
                "label": "How has our company-wide Combined Ratio trended by year?",
                "handler": _combined_ratio_trend,
                "table": "gold_mgmt_combined_ratio",
            },
        },
    },
    "enterprise_risk_scorecard": {
        "label": "Enterprise Risk Scorecard",
        "questions": {
            "risk_full_scorecard": {
                "label": "Show the full Enterprise Risk Scorecard",
                "handler": _risk_scorecard,
                "table": "gold_mgmt_enterprise_risk_scorecard",
            },
        },
    },
    "growth_retention": {
        "label": "Growth & Retention",
        "questions": {
            "growth_by_segment": {
                "label": "How's growth and retention looking by segment?",
                "handler": _growth_retention_by_segment,
                "table": "gold_mgmt_growth_retention",
            },
        },
    },
    "reserve_adequacy": {
        "label": "Reserve Adequacy",
        "questions": {
            "reserve_adequacy_by_segment": {
                "label": "Are our reserves adequate across every segment?",
                "handler": _reserve_adequacy_by_segment,
                "table": "gold_mgmt_reserve_adequacy",
            },
        },
    },
    "capital_risk_transfer": {
        "label": "Capital & Risk Transfer",
        "questions": {
            "capital_risk_overview": {
                "label": "Show the Capital & Risk Transfer overview",
                "handler": _capital_risk_transfer,
                "table": "gold_mgmt_capital_risk_transfer",
            },
        },
    },
    "customer_experience": {
        "label": "Customer Experience",
        "questions": {
            "customer_experience_by_segment": {
                "label": "How's the customer experience funnel by segment?",
                "handler": _customer_experience_by_segment,
                "table": "gold_mgmt_customer_experience",
            },
        },
    },
    "operational_health": {
        "label": "Operational Health",
        "questions": {
            "operational_health_full": {
                "label": "Show the full Operational Health Scorecard",
                "handler": _operational_health,
                "table": "gold_mgmt_operational_health",
            },
        },
    },
}


def get_all_use_cases():
    return [{"use_case": k, "label": v["label"]} for k, v in USE_CASES.items()]


def list_questions(use_case: str):
    if use_case not in USE_CASES:
        raise ValueError(f"Unknown Management use case: {use_case}")
    return [
        {"id": qid, "label": q["label"]}
        for qid, q in USE_CASES[use_case]["questions"].items()
    ]


def ask(use_case: str, question_id: str):
    if use_case not in USE_CASES:
        raise ValueError(f"Unknown Management use case: {use_case}")

    questions = USE_CASES[use_case]["questions"]
    if question_id not in questions:
        raise ValueError(f"Unknown question_id '{question_id}' for use case '{use_case}'")

    q = questions[question_id]
    result = q["handler"]()

    return {
        "question": q["label"],
        "table": q["table"],
        "columns": result["columns"],
        "rows": result["rows"],
        "row_count": len(result["rows"]),
        "summary": f"Retrieved {len(result['rows'])} row(s) from {q['table']}.",
    }