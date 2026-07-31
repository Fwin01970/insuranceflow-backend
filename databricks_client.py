"""
databricks_client.py
------------------------------------------------------------------
Thin wrapper around the Databricks SQL Statement Execution API.
Every Gold-layer query in this backend goes through run_query(sql).

Requires in .env:
    DATABRICKS_HOST       e.g. adb-xxxxxxxxxxxx.xx.azuredatabricks.net
                          (with or without https:// - normalized below)
    DATABRICKS_TOKEN      Personal access token
    DATABRICKS_HTTP_PATH  e.g. /sql/1.0/warehouses/xxxxxxxxxxxxxxxx
"""

import os
import time
import requests


def _get_config():
    """Read env vars fresh every call - never cache at import time."""
    host = os.environ.get("DATABRICKS_HOST", "")
    if host and not host.startswith("http://") and not host.startswith("https://"):
        host = f"https://{host}"
    return {
        "host": host,
        "token": os.environ.get("DATABRICKS_TOKEN"),
        "http_path": os.environ.get("DATABRICKS_HTTP_PATH"),
    }


def _warehouse_id(http_path: str) -> str:
    """DATABRICKS_HTTP_PATH looks like /sql/1.0/warehouses/<id> - extract the id."""
    return http_path.rstrip("/").split("/")[-1]


def run_query(sql: str, timeout_seconds: int = 60):
    """
    Executes a SQL statement against the configured warehouse via the
    Statement Execution API, polls until it finishes, and returns
    {"columns": [...], "rows": [[...], ...]}.
    """
    cfg = _get_config()
    if not (cfg["host"] and cfg["token"] and cfg["http_path"]):
        raise RuntimeError(
            "Databricks connection is not configured - check DATABRICKS_HOST, "
            "DATABRICKS_TOKEN, and DATABRICKS_HTTP_PATH in .env"
        )

    headers = {"Authorization": f"Bearer {cfg['token']}"}
    warehouse_id = _warehouse_id(cfg["http_path"])

    submit_url = f"{cfg['host']}/api/2.0/sql/statements"
    resp = requests.post(
        submit_url,
        headers=headers,
        json={
            "warehouse_id": warehouse_id,
            "statement": sql,
            "wait_timeout": "10s",
        },
        timeout=30,
    )
    if not resp.ok:
        # Surface Databricks' actual detailed error message, not just "400 Bad Request"
        try:
            detail = resp.json()
        except Exception:
            detail = resp.text
        raise RuntimeError(f"Databricks rejected the query submission ({resp.status_code}): {detail}")
    data = resp.json()
    statement_id = data["statement_id"]

    # Poll until the statement finishes, or we hit our own timeout
    start = time.time()
    while data.get("status", {}).get("state") in ("PENDING", "RUNNING"):
        if time.time() - start > timeout_seconds:
            raise TimeoutError(f"Query did not complete within {timeout_seconds}s")
        time.sleep(0.5)
        poll_url = f"{cfg['host']}/api/2.0/sql/statements/{statement_id}"
        resp = requests.get(poll_url, headers=headers, timeout=30)
        resp.raise_for_status()
        data = resp.json()

    state = data.get("status", {}).get("state")
    if state != "SUCCEEDED":
        error = data.get("status", {}).get("error", {})
        raise RuntimeError(f"Query failed ({state}): {error.get('message', 'unknown error')}")

    # DDL/DML statements (CREATE TABLE, INSERT, UPDATE) succeed but have
    # no result set at all - manifest/schema/columns won't exist. Only
    # SELECT-style queries that return rows have this structure. Handle
    # both cases instead of assuming every successful query has columns.
    schema = data.get("manifest", {}).get("schema")
    if schema and "columns" in schema:
        columns = [c["name"] for c in schema["columns"]]
        rows = data.get("result", {}).get("data_array", []) or []
    else:
        columns = []
        rows = []

    return {"columns": columns, "rows": rows}
