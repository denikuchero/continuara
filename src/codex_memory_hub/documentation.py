"""Living documentation metadata over versioned, project-owned Markdown pages.

No content generation, source fetches or new authorization boundary lives here.
"""
from datetime import datetime, timezone
import re
import json

from .models import ArtifactReference


SECTIONS = {
    "overview": "Назначение и возможности",
    "architecture": "Устройство и зависимости",
    "deployment": "Где работает и развёрнуто",
    "operations": "Запуск и обслуживание",
    "usage": "Как пользоваться",
    "constraints": "Требования и ограничения",
}


def validated_properties(properties, *, changed=False, previous=None, stamp=False):
    """Reserved doc_* fields are typed; legacy arbitrary properties remain intact."""
    result = dict(properties)
    if not result.get("doc_section"):
        return result
    if result["doc_section"] not in SECTIONS:
        raise ValueError("unknown documentation section")
    state = result.get("doc_state", "review")
    if state not in {"verified", "review", "unknown"}:
        raise ValueError("invalid documentation verification state")
    key = result.get("doc_topic")
    if not isinstance(key, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._/-]{2,159}", key):
        raise ValueError("documentation requires a stable lowercase doc_topic")
    source = result.get("doc_source")
    if source:
        ArtifactReference(ref=source)
    if state == "verified" and not source:
        raise ValueError("verified documentation requires a safe doc_source")
    if result["doc_section"] == "deployment" and not result.get("doc_environment"):
        raise ValueError("deployment documentation requires doc_environment")
    # A text edit must carry a new explicit attestation, not inherit old freshness.
    if changed and previous and result == previous:
        state = "review"
    result["doc_state"] = state
    if state != "verified":
        result.pop("doc_verified_at", None)
    elif stamp:
        result["doc_verified_at"] = datetime.now(timezone.utc).isoformat()
    else:
        result.pop("doc_verified_at", None)
    return result


def overview(store, project_id, limit=30, offset=0):
    """Bounded metadata only. Missing sections are gaps, not fabricated pages."""
    limit = max(1, min(int(limit), 50))
    offset = max(0, int(offset))
    extract = (lambda key: f"properties::json->>'{key}'") if store.db.backend == "postgres" else (lambda key: f"json_extract(properties, '$.{key}')")
    with store.db.connect() as connection:
        total = connection.execute("SELECT COUNT(*) AS count FROM document_nodes WHERE project_id=? AND kind='page' AND status='active'", (project_id,)).fetchone()["count"]
        counts = connection.execute(f"SELECT {extract('doc_section')} AS section, {extract('doc_state')} AS state, COUNT(*) AS count FROM document_nodes WHERE project_id=? AND kind='page' AND status='active' GROUP BY {extract('doc_section')}, {extract('doc_state')}", (project_id,)).fetchall()
        rows = connection.execute("SELECT id,title,summary,version,updated_at,work_item_id,properties FROM document_nodes WHERE project_id=? AND kind='page' AND status='active' ORDER BY position,title,id LIMIT ? OFFSET ?", (project_id, limit, offset)).fetchall()
    pages = [dict(row) for row in rows]
    for page in pages:
        page["properties"] = json.loads(page["properties"] or "{}")
    sections = []
    for key, title in SECTIONS.items():
        matches = [n for n in counts if n["section"] == key]
        sections.append({"key": key, "title": title, "page_count": sum(n["count"] for n in matches),
                         "verified_count": sum(n["count"] for n in matches if n["state"] == "verified")})
    items = []
    for node in pages:
        props = node.get("properties", {})
        items.append({"id": node["id"], "title": node["title"], "summary": node["summary"][:400],
                      "version": node["version"], "updated_at": node["updated_at"],
                      "section": props.get("doc_section"), "topic": props.get("doc_topic"),
                      "state": props.get("doc_state", "review"),
                      "environment": str(props.get("doc_environment") or "")[:160] or None,
                      "verified_at": props.get("doc_verified_at"), "work_item_id": node.get("work_item_id")})
    return {"sections": sections, "items": items, "total": total,
            "next_offset": offset + limit if offset + limit < total else None,
            "maintenance": "After every task assess the user's project documentation, including accepted corrections and requirements. Update affected existing pages or record none/deferred in every supported closeout, without a separate request. Unknowns stay explicit; plans and code are not deployed facts. Respect read-only/local-only instructions.",
            "verification_is_author_attestation": True}
