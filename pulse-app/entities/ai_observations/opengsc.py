"""Read normalized AI observations from the existing OpenGSC service database."""

import json
from typing import Any


def _table_exists(connection, name: str) -> bool:
    return bool(
        connection.execute(
            'SELECT 1 FROM sqlite_master WHERE name=? LIMIT 1', (name,)
        ).fetchone()
    )


def source_state(connection, site_id: str | None) -> dict[str, dict[str, Any]]:
    """Describe stored AI-provider observations without interpreting them."""
    if not site_id or not _table_exists(connection, "AeoCheck") or not _table_exists(connection, "TrackedQuestion"):
        return {}
    rows = connection.execute(
        'SELECT DISTINCT c.engine FROM "AeoCheck" c '
        'JOIN "TrackedQuestion" q ON q.id=c.questionId WHERE q.siteId=?',
        (site_id,),
    ).fetchall()
    found = {str(row["engine"]).lower() for row in rows if row["engine"]}
    return {
        provider: {"connected": True, "detail": f"Stored {provider.title()} observations available"}
        for provider in ("chatgpt", "claude", "gemini")
        if provider in found
    }


def report_observations(connection, site_id: str | None) -> tuple[list[dict], list[dict]]:
    """Return saved questions and raw answer/citation observations for a site."""
    if not site_id or not _table_exists(connection, "TrackedQuestion") or not _table_exists(connection, "AeoCheck"):
        return [], []
    questions = [
        dict(row) for row in connection.execute(
            'SELECT id,question,createdAt,lastCheckedAt,lastResults '
            'FROM "TrackedQuestion" WHERE siteId=? ORDER BY question', (site_id,)
        ).fetchall()
    ]
    checks = [
        dict(row) for row in connection.execute(
            '''SELECT q.question,c.engine,c.checkedAt,c.cited,c.url,c.snippet,c.error,
                      c.status,c.rank,c.model,c.searched,c.answerText,c.citations
               FROM "AeoCheck" c JOIN "TrackedQuestion" q ON q.id=c.questionId
               WHERE q.siteId=? ORDER BY c.checkedAt DESC,q.question,c.engine''',
            (site_id,),
        ).fetchall()
    ]
    for row in checks:
        try:
            citations = json.loads(row.get("citations") or "[]")
            row["citations_list"] = citations if isinstance(citations, list) else []
        except (TypeError, ValueError):
            row["citations_list"] = []
    return questions, checks
