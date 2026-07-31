"""
genie_client.py
------------------------------------------------------------------
Optional wrapper around Databricks Genie, for open-ended natural-
language questions against Management's Gold tables. Uses the
official databricks-sdk package (confirmed working on Free Edition).

REQUIRES: pip install databricks-sdk --break-system-packages

BEFORE USING THIS:
1. Create a Genie Space in Databricks pointed at the gold_mgmt_*
   tables, put its Space ID in .env as GENIE_SPACE_ID.
2. In the Genie Space, click Share -> add YOUR OWN user with CAN RUN
   (even though you created it - the API checks this separately from
   ownership/UI access).
3. Your Personal Access Token MUST be created with the "genie" scope
   selected (Settings -> Developer -> Access tokens -> Generate new
   token -> scope type "Other APIs" -> add "genie" and "sql").
4. Free Edition has no account-level budget cap controls - use Genie
   deliberately, not in a loop, since there's no hard spend limit.
"""

import os

try:
    from databricks.sdk import WorkspaceClient
    _SDK_AVAILABLE = True
except ImportError:
    _SDK_AVAILABLE = False


def _get_config():
    """Reads env vars fresh every call - never cache at import time.

    NOTE: Genie needs its own separately-scoped token
    (DATABRICKS_GENIE_TOKEN, created with genie+sql scopes via "Other
    APIs"), distinct from DATABRICKS_TOKEN (a classic, unscoped PAT
    used by databricks_client.py for regular SQL queries). Mixing
    these up produces a "Credential was not sent or was of an
    unsupported type for this API" error - confirmed via Databricks'
    own community forum, this is a real, documented distinction
    between token types, not something we can paper over."""
    host = os.environ.get("DATABRICKS_HOST")
    if host and not host.startswith("http://") and not host.startswith("https://"):
        host = f"https://{host}"
    return {
        "host": host,
        "token": os.environ.get("DATABRICKS_GENIE_TOKEN"),
        "space_id": os.environ.get("GENIE_SPACE_ID"),
    }


def is_genie_enabled() -> bool:
    if not _SDK_AVAILABLE:
        return False
    cfg = _get_config()
    return bool(cfg["space_id"] and cfg["host"] and cfg["token"])


def _get_client():
    cfg = _get_config()
    return WorkspaceClient(host=cfg["host"], token=cfg["token"])


def start_conversation(question: str):
    """
    Starts a Genie conversation and waits for it to finish. Returns a
    simplified dict: {conversation_id, message_id, answer}.
    """
    if not _SDK_AVAILABLE:
        raise RuntimeError(
            "databricks-sdk isn't installed. Run: pip install databricks-sdk --break-system-packages"
        )
    if not is_genie_enabled():
        raise RuntimeError("Genie is not configured - check GENIE_SPACE_ID, DATABRICKS_HOST, DATABRICKS_TOKEN")

    cfg = _get_config()
    w = _get_client()

    message = w.genie.start_conversation_and_wait(
        space_id=cfg["space_id"],
        content=question,
    )

    text_parts = []
    sql_used = None
    for attachment in getattr(message, "attachments", []) or []:
        text = getattr(getattr(attachment, "text", None), "content", None)
        if text:
            text_parts.append(text)
        # Genie may also return a "query" attachment with the actual SQL
        # it ran - surface this for the explainability panel if present.
        # NOTE: exact attribute name unverified against a live response -
        # if this doesn't populate, check the real attachment structure
        # (print(attachment) temporarily) rather than assume this is wrong.
        query_attachment = getattr(attachment, "query", None)
        if query_attachment and not sql_used:
            sql_used = getattr(query_attachment, "query", None) or getattr(query_attachment, "sql", None)

    return {
        "conversation_id": message.conversation_id,
        "message_id": message.id,
        "answer": "\n".join(text_parts) if text_parts else "(No text answer returned - check the Databricks UI for this conversation.)",
        "sql_used": sql_used,
    }
