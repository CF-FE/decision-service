"""The latest ordinary opinion by one reviewer on each exact registration revision."""

from typing import Literal

from .storage import canonical

ReviewOpinion = Literal["approve", "disapprove"]


def latest_review_opinions(conn, project_id, actor, targets=None):
    if targets == []:
        return {}
    if targets is None:
        selected = "SELECT registration_id, latest_revision AS revision FROM v2_registrations WHERE project_id = ?"
        argument = project_id
    else:
        selected = """
            SELECT json_extract(value, '$.registration_id') AS registration_id,
                   json_extract(value, '$.revision') AS revision FROM json_each(?)
        """
        argument = canonical(targets)
    rows = conn.execute(f"""
        WITH target AS ({selected}), ranked AS (
            SELECT a.registration_id, a.id AS audit_id,
                   json_extract(o.value, '$.opinion_id') AS opinion_id,
                   json_extract(o.value, '$.opinion') AS opinion,
                   json_extract(o.value, '$.reason') AS reason,
                   max(json_extract(o.value, '$.opinion') = 'approve') OVER (
                       PARTITION BY a.registration_id
                   ) AS has_approval,
                   row_number() OVER (
                       PARTITION BY a.registration_id
                       ORDER BY json_extract(o.value, '$.created_at') DESC,
                                a.rowid DESC, CAST(o.key AS INTEGER) DESC
                   ) AS position
            FROM target JOIN v2_audits a ON a.project_id = ? AND a.registration_id = target.registration_id
            JOIN json_each(a.record, '$.opinions') o
            WHERE json_extract(o.value, '$.author') = ?
              AND json_extract(o.value, '$.seen_revision') = target.revision
        )
        SELECT registration_id, audit_id, opinion_id, opinion, reason, has_approval FROM ranked WHERE position = 1
    """, (argument, project_id, actor))
    return {row["registration_id"]: row for row in rows}
