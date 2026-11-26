from __future__ import annotations

import json
import hmac
import hashlib
import difflib
import re
import secrets
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .db import Connection, Database, PostgresDatabase
from .continuity import selection
from .memory_maintenance import eligibility_sql, dependency_sql, effective_state, state as memory_state, source_root, bounded_context
from .security import hash_password, issue_session, issue_token, parse_session, parse_token, secret_digest, token_digest, token_matches, verify_password


ALL_SCOPES = {"admin", "memory:read", "memory:write", "tasks:read", "tasks:write", "feedback:write"}
HUMAN_SCOPES = ALL_SCOPES - {"admin"}
PROJECT_ROLES = {"project_admin", "editor", "reviewer", "viewer", "auditor"}
ROLE_SCOPES = {
    "project_admin": {"memory:read", "memory:write", "tasks:read", "tasks:write", "feedback:write", "project:manage", "audit:read"},
    "editor": {"memory:read", "memory:write", "tasks:read", "tasks:write", "feedback:write"},
    "reviewer": {"memory:read", "memory:write", "tasks:read", "feedback:write"},
    "viewer": {"memory:read", "tasks:read", "feedback:write"},
    "auditor": {"memory:read", "tasks:read", "feedback:write", "audit:read"},
}


class ConflictError(ValueError):
    pass


def _id() -> str:
    return str(uuid.uuid4())


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _instant(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _union_seconds(intervals: list[tuple[datetime, datetime]]) -> int:
    merged: list[list[datetime]] = []
    for start, end in sorted((start, max(start, end)) for start, end in intervals):
        if not merged or start > merged[-1][1]:
            merged.append([start, end])
        elif end > merged[-1][1]:
            merged[-1][1] = end
    return int(sum((end - start).total_seconds() for start, end in merged))


def _percentile(values: list[int], ratio: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, int((len(ordered) - 1) * ratio + 0.999999)))]


def _row(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    value = dict(row)
    for key in ("scopes", "capabilities", "tags", "aliases", "payload", "summary", "metadata", "manifest", "snapshot", "context_usage", "constraints", "task_tree", "touched_resources", "discovered_relations", "errors_and_fixes", "runtime_state", "architecture_decisions", "budget", "acceptance_criteria", "labels", "checklist", "properties", "related_tasks", "resource_ids", "dependencies", "watchers", "domains", "defect", "assumptions", "changes", "selected_change_ids", "result", "reproduction_steps"):
        if key in value and isinstance(value[key], str):
            try:
                value[key] = json.loads(value[key])
            except json.JSONDecodeError:
                # Some bounded domain rows (for example product feedback) use a
                # human-readable `summary` alongside tables where it is JSON.
                pass
    if "task_number" in value:
        value["key"] = f"TASK-{value['task_number']}"
        value["display_label"] = f"TASK-{value['task_number']} — {value['title']}"
    return value


def _fts_query(query: str) -> str:
    words = re.findall(r"[\w-]+", query, flags=re.UNICODE)
    return " OR ".join(f'"{word}"*' for word in words[:20])


class Store:
    def __init__(self, database: Database | PostgresDatabase, pepper: str = ""):
        self.db = database
        self.pepper = pepper

    _TASK_SNAPSHOT_FIELDS = (
        "title", "description", "status", "priority", "position", "progress_summary", "next_step",
        "result_summary", "type", "parent_id", "acceptance_criteria", "dependencies", "assignee_ref",
        "watchers", "due_at", "started_at", "completed_at", "deleted_at", "deletion_reason",
        "work_kind", "domains", "defect", "labels", "checklist", "properties",
        "related_tasks", "duplicate_of_id", "resource_ids",
    )

    def _snapshot_task(self, connection: Connection, task_id: str, actor: str, change_type: str, reason: str = "") -> None:
        source = _row(connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())
        if not source:
            return
        snapshot = {key: source.get(key) for key in self._TASK_SNAPSHOT_FIELDS}
        connection.execute(
            """INSERT INTO work_item_revisions(id,project_id,work_item_id,revision,snapshot,changed_by,change_type,change_reason,created_at)
               VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(work_item_id,revision) DO NOTHING""",
            (_id(), source["project_id"], task_id, source["version"], json.dumps(snapshot, ensure_ascii=False), actor, change_type, reason.strip(), source["updated_at"]),
        )

    def _snapshot_project(self, connection: Connection, project_id: str, actor: str, change_type: str, reason: str = "") -> None:
        source = _row(connection.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone())
        if not source:
            return
        snapshot = {key: source.get(key) for key in ("name", "slug", "instructions", "status")}
        connection.execute(
            """INSERT INTO project_revisions(id,project_id,revision,snapshot,changed_by,change_type,change_reason,created_at)
               VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(project_id,revision) DO NOTHING""",
            (_id(), project_id, source["version"], json.dumps(snapshot, ensure_ascii=False), actor, change_type, reason.strip(), source["updated_at"]),
        )

    @staticmethod
    def _revision_diff(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
        labels = {
            "title": "Название", "description": "Описание", "status": "Статус", "priority": "Приоритет",
            "progress_summary": "Прогресс", "next_step": "Следующий шаг", "result_summary": "Результат",
            "acceptance_criteria": "Критерии приёмки", "dependencies": "Зависимости", "assignee_ref": "Исполнитель",
            "watchers": "Наблюдатели", "due_at": "Срок", "instructions": "Инструкции проекта", "name": "Название проекта",
        }
        changes = []
        for key in sorted(set(before) | set(after)):
            old, new = before.get(key), after.get(key)
            if old == new:
                continue
            change = {"field": key, "label": labels.get(key, key.replace("_", " ").capitalize()), "before": old, "after": new}
            if isinstance(old, str) and isinstance(new, str) and ("\n" in old or "\n" in new or max(len(old), len(new)) > 80):
                change["text_diff"] = list(difflib.unified_diff(old.splitlines(), new.splitlines(), fromfile="before", tofile="after", lineterm=""))[:200]
            changes.append(change)
        return changes

    def list_task_revisions(self, project_id: str, task: str, limit: int = 100) -> list[dict[str, Any]] | None:
        item = self.get_task(project_id, task)
        if not item:
            return None
        with self.db.connect() as connection:
            rows = connection.execute("SELECT * FROM work_item_revisions WHERE project_id=? AND work_item_id=? ORDER BY revision DESC LIMIT ?", (project_id, item["id"], max(1, min(limit, 200)))).fetchall()
        values = [_row(row) for row in rows]
        result: list[dict[str, Any]] = []
        for index, value in enumerate(values):
            assert value
            older = values[index + 1]["snapshot"] if index + 1 < len(values) and values[index + 1] else {}
            value["diff_from_previous"] = self._revision_diff(older, value["snapshot"])
            result.append(value)
        return result

    def page_task_revisions(self, project_id: str, task: str, limit: int, before_revision: int | None = None) -> dict[str, Any] | None:
        item = self.get_task(project_id, task)
        if not item:
            return None
        clauses, params = ["project_id=?", "work_item_id=?"], [project_id, item["id"]]
        if before_revision is not None:
            clauses.append("revision<?"); params.append(before_revision)
        size = max(1, min(limit, 100)); params.append(size + 1)
        with self.db.connect() as connection:
            rows = connection.execute(f"SELECT * FROM work_item_revisions WHERE {' AND '.join(clauses)} ORDER BY revision DESC LIMIT ?", tuple(params)).fetchall()
        all_values = [_row(row) for row in rows]
        values = all_values[:size]
        for index, value in enumerate(values):
            assert value
            older = all_values[index + 1]["snapshot"] if index + 1 < len(all_values) and all_values[index + 1] else {}
            value["diff_from_previous"] = self._revision_diff(older, value["snapshot"])
        return {"items": values, "next_position": {"revision": values[-1]["revision"]} if len(rows) > size and values else None}

    def diff_task_revisions(self, project_id: str, task: str, from_revision: int, to_revision: int) -> dict[str, Any] | None:
        item = self.get_task(project_id, task)
        if not item:
            return None
        with self.db.connect() as connection:
            rows = connection.execute("SELECT revision,snapshot FROM work_item_revisions WHERE project_id=? AND work_item_id=? AND revision IN (?,?)", (project_id, item["id"], from_revision, to_revision)).fetchall()
        by_revision = {row["revision"]: _row(row)["snapshot"] for row in rows}
        if from_revision not in by_revision or to_revision not in by_revision:
            raise ValueError("work item revision not found")
        return {"work_item_id": item["id"], "from_revision": from_revision, "to_revision": to_revision, "changes": self._revision_diff(by_revision[from_revision], by_revision[to_revision])}

    def restore_task_revision(self, project_id: str, task: str, revision: int, actor: str, reason: str, expected_version: int | None = None) -> dict[str, Any] | None:
        item = self.get_task(project_id, task)
        if not item:
            return None
        with self.db.connect() as connection:
            source = _row(connection.execute("SELECT * FROM work_item_revisions WHERE project_id=? AND work_item_id=? AND revision=?", (project_id, item["id"], revision)).fetchone())
            if not source:
                raise ValueError("work item revision not found")
            snapshot = source["snapshot"]
            fields = ("title", "description", "priority", "position", "progress_summary", "next_step", "type", "parent_id", "acceptance_criteria", "dependencies", "assignee_ref", "watchers", "due_at", "labels", "checklist", "properties", "related_tasks", "duplicate_of_id", "resource_ids")
            values = {key: snapshot.get(key) for key in fields}
            for key in ("acceptance_criteria", "dependencies", "watchers", "labels", "checklist", "properties", "related_tasks", "resource_ids"):
                values[key] = json.dumps(values[key] or [], ensure_ascii=False)
            values["updated_at"] = _now()
            assignments = ",".join(f"{key}=?" for key in values) + ",version=version+1"
            params: tuple[Any, ...] = (*values.values(), item["id"], project_id)
            clause = ""
            if expected_version is not None:
                clause, params = " AND version=?", (*params, expected_version)
            cursor = connection.execute(f"UPDATE tasks SET {assignments} WHERE id=? AND project_id=?{clause}", params)
            if cursor.rowcount != 1:
                raise ConflictError("stale task version")
            self._snapshot_task(connection, item["id"], actor, f"restored_from_{revision}", reason)
            self._activity(connection, project_id, "work_item", item["id"], "work_item.revision_restored", {"source_revision": revision, "reason": reason}, actor)
        return self.get_task(project_id, item["id"])

    def list_project_revisions(self, project_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            rows = connection.execute("SELECT * FROM project_revisions WHERE project_id=? ORDER BY revision DESC LIMIT ?", (project_id, max(1, min(limit, 200)))).fetchall()
        values = [_row(row) for row in rows]
        for index, value in enumerate(values):
            assert value
            older = values[index + 1]["snapshot"] if index + 1 < len(values) and values[index + 1] else {}
            value["diff_from_previous"] = self._revision_diff(older, value["snapshot"])
        return values  # type: ignore[return-value]

    def restore_project_revision(self, project_id: str, revision: int, actor: str, reason: str, expected_version: int | None = None) -> dict[str, Any]:
        with self.db.connect() as connection:
            current = _row(connection.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone())
            source = _row(connection.execute("SELECT * FROM project_revisions WHERE project_id=? AND revision=?", (project_id, revision)).fetchone())
            if not current or not source:
                raise ValueError("project revision not found")
            snapshot = source["snapshot"]
            params: tuple[Any, ...] = (snapshot.get("name", current["name"]), snapshot.get("instructions", ""), _now(), project_id)
            clause = ""
            if expected_version is not None:
                clause, params = " AND version=?", (*params, expected_version)
            cursor = connection.execute(f"UPDATE projects SET name=?,instructions=?,updated_at=?,version=version+1 WHERE id=?{clause}", params)
            if cursor.rowcount != 1:
                raise ConflictError("stale project version")
            self._snapshot_project(connection, project_id, actor, f"restored_from_{revision}", reason)
            row = connection.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        result = _row(row); assert result
        return result

    def page_project_revisions(self, project_id: str, limit: int, before_revision: int | None = None) -> dict[str, Any]:
        clauses, params = ["project_id=?"], [project_id]
        if before_revision is not None:
            clauses.append("revision<?"); params.append(before_revision)
        size = max(1, min(limit, 100)); params.append(size + 1)
        with self.db.connect() as connection:
            rows = connection.execute(f"SELECT * FROM project_revisions WHERE {' AND '.join(clauses)} ORDER BY revision DESC LIMIT ?", tuple(params)).fetchall()
        all_values = [_row(row) for row in rows]
        values = all_values[:size]
        for index, value in enumerate(values):
            assert value
            older = all_values[index + 1]["snapshot"] if index + 1 < len(all_values) and all_values[index + 1] else {}
            value["diff_from_previous"] = self._revision_diff(older, value["snapshot"])
        return {"items": values, "next_position": {"revision": values[-1]["revision"]} if len(rows) > size and values else None}

    def create_project_milestone(self, project_id: str, actor: str, title: str, description: str = "") -> dict[str, Any]:
        milestone_id = _id()
        with self.db.connect() as connection:
            project = connection.execute("SELECT id,revision FROM project_revisions WHERE project_id=? ORDER BY revision DESC LIMIT 1", (project_id,)).fetchone()
            tasks = connection.execute("""SELECT t.id,t.version,r.id AS revision_id FROM tasks t
                JOIN work_item_revisions r ON r.work_item_id=t.id AND r.revision=t.version
                WHERE t.project_id=? AND t.deleted_at IS NULL ORDER BY t.task_number""", (project_id,)).fetchall()
            if not project:
                raise ValueError("project has no revision snapshot")
            manifest = {"project_revision_id": project["id"], "project_revision": project["revision"], "work_items": [{"id": row["id"], "revision_id": row["revision_id"], "revision": row["version"]} for row in tasks]}
            connection.execute("INSERT INTO project_milestones(id,project_id,title,description,manifest,created_by) VALUES(?,?,?,?,?,?)", (milestone_id, project_id, title, description, json.dumps(manifest, ensure_ascii=False), actor))
            row = connection.execute("SELECT * FROM project_milestones WHERE id=?", (milestone_id,)).fetchone()
        result = _row(row); assert result
        return result

    def list_project_milestones(self, project_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            rows = connection.execute("SELECT * FROM project_milestones WHERE project_id=? ORDER BY created_at DESC,id DESC LIMIT ?", (project_id, max(1, min(limit, 200)))).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def idempotent_mutation(
        self,
        project_id: str,
        principal_id: str,
        operation: str,
        idempotency_key: str | None,
        payload: dict[str, Any],
        execute: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        if not idempotency_key:
            return execute()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{7,127}", idempotency_key):
            raise ValueError("idempotency key must be 8-128 safe characters")
        request_hash = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        record_id, now = _id(), _now()
        with self.db.connect() as connection:
            cursor = connection.execute(
                """INSERT INTO idempotency_records(id,project_id,principal_id,operation,idempotency_key,request_hash,created_at)
                   VALUES(?,?,?,?,?,?,?) ON CONFLICT(project_id,principal_id,operation,idempotency_key) DO NOTHING""",
                (record_id, project_id, principal_id, operation, idempotency_key, request_hash, now),
            )
            owner = cursor.rowcount == 1
            if not owner:
                existing = connection.execute(
                    """SELECT request_hash,response_json FROM idempotency_records
                       WHERE project_id=? AND principal_id=? AND operation=? AND idempotency_key=?""",
                    (project_id, principal_id, operation, idempotency_key),
                ).fetchone()
                if not existing or existing["request_hash"] != request_hash:
                    raise ConflictError("idempotency key was already used with a different payload")
                if existing["response_json"] is None:
                    raise ConflictError("idempotent mutation is already in progress; retry shortly")
                return json.loads(existing["response_json"])
        try:
            result = execute()
        except Exception:
            with self.db.connect() as connection:
                connection.execute("DELETE FROM idempotency_records WHERE id=? AND response_json IS NULL", (record_id,))
            raise
        encoded = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self.db.connect() as connection:
            connection.execute(
                "UPDATE idempotency_records SET response_json=?,completed_at=? WHERE id=? AND response_json IS NULL",
                (encoded, _now(), record_id),
            )
        return result

    def has_users(self) -> bool:
        with self.db.connect() as connection:
            return connection.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None

    def register_human(
        self,
        username: str,
        password: str,
        display_name: str,
        organization_name: str,
        project_name: str,
        session_hours: int,
        user_agent: str | None,
        email: str | None = None,
    ) -> dict[str, Any]:
        username = username.lower()
        password_hash = hash_password(password)
        user_id, organization_id, project_id = _id(), _id(), _id()
        suffix = uuid.uuid4().hex[:6]
        organization_slug = f"{username[:50]}-{suffix}"
        session_id, raw_session, session_secret, csrf = issue_session()
        expires_at = (datetime.now(timezone.utc) + timedelta(hours=session_hours)).isoformat().replace("+00:00", "Z")
        now = _now()
        with self.db.connect() as connection:
            if isinstance(self.db, PostgresDatabase):
                created = connection.execute(
                    "SELECT continuara_register_human(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) AS created",
                    (user_id, display_name, username, password_hash, now, organization_id, organization_slug, organization_name,
                     project_id, project_name, _id(), _id(), session_id, secret_digest("session", session_secret, self.pepper),
                     secret_digest("csrf", csrf, self.pepper), user_agent, expires_at, _id()),
                ).fetchone()
                if not created or not created["created"]:
                    raise ValueError("username is already registered")
                if email:
                    connection.execute("UPDATE users SET email=? WHERE id=?", (email, user_id))
                return {"user_id": user_id, "username": username, "display_name": display_name, "organization_id": organization_id, "project_id": project_id, "project_slug": "default", "csrf_token": csrf, "session": raw_session, "expires_at": expires_at}
            if connection.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                raise ValueError("username is already registered")
            connection.execute(
                "INSERT INTO users(id,name,username,password_hash,password_updated_at,email,email_verified_at) VALUES(?,?,?,?,?,?,?)",
                (user_id, display_name, username, password_hash, now, email, None),
            )
            connection.execute("INSERT INTO organizations(id,slug,name,owner_id) VALUES(?,?,?,?)", (organization_id, organization_slug, organization_name, user_id))
            connection.execute("INSERT INTO organization_memberships(organization_id,user_id,role) VALUES(?,?,?)", (organization_id, user_id, "owner"))
            connection.execute(
                "INSERT INTO projects(id,owner_id,organization_id,slug,name) VALUES(?,?,?,?,?)",
                (project_id, user_id, organization_id, "default", project_name),
            )
            connection.execute(
                "INSERT INTO project_grants(id,project_id,user_id,role,created_by) VALUES(?,?,?,?,?)",
                (_id(), project_id, user_id, "project_admin", user_id),
            )
            self._snapshot_project(connection, project_id, user_id, "created")
            connection.execute(
                """INSERT INTO web_sessions(id,user_id,secret_hash,csrf_hash,user_agent,expires_at)
                   VALUES(?,?,?,?,?,?)""",
                (session_id, user_id, secret_digest("session", session_secret, self.pepper), secret_digest("csrf", csrf, self.pepper), user_agent, expires_at),
            )
            self._audit(connection, organization_id, project_id, user_id, "account.registered", "user", user_id, {"username": username})
        return {"user_id": user_id, "username": username, "display_name": display_name, "organization_id": organization_id, "project_id": project_id, "project_slug": "default", "csrf_token": csrf, "session": raw_session, "expires_at": expires_at}

    def create_email_login_challenge(self, email: str, code: str, ttl_minutes: int) -> dict[str, Any]:
        challenge_id, now = _id(), _now()
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)).isoformat().replace("+00:00", "Z")
        with self.db.authentication_context(challenge_id, "session"), self.db.connect() as connection:
            user = connection.execute("SELECT id FROM users WHERE lower(email)=?", (email,)).fetchone()
            connection.execute(
                "UPDATE email_login_challenges SET consumed_at=? WHERE email=? AND consumed_at IS NULL",
                (now, email),
            )
            connection.execute(
                "INSERT INTO email_login_challenges(id,email,user_id,code_hash,expires_at) VALUES(?,?,?,?,?)",
                (challenge_id, email, user["id"] if user else None, secret_digest("email-login", f"{challenge_id}:{code}", self.pepper), expires_at),
            )
        return {"challenge_id": challenge_id, "expires_at": expires_at, "deliver": bool(user)}

    def consume_email_login_challenge(self, challenge_id: str, email: str, code: str, session_hours: int, user_agent: str | None) -> dict[str, Any] | None:
        now = _now()
        supplied = secret_digest("email-login", f"{challenge_id}:{code}", self.pepper)
        with self.db.authentication_context(challenge_id, "session"), self.db.connect() as connection:
            row = connection.execute(
                "SELECT user_id,code_hash,attempts FROM email_login_challenges WHERE id=? AND email=? AND consumed_at IS NULL AND expires_at>?",
                (challenge_id, email, now),
            ).fetchone()
            expected = row["code_hash"] if row else secret_digest("email-login", f"{challenge_id}:000000", self.pepper)
            valid = bool(row and row["user_id"] and int(row["attempts"]) < 5 and hmac.compare_digest(supplied, expected))
            if row:
                if valid:
                    changed = connection.execute("UPDATE email_login_challenges SET consumed_at=? WHERE id=? AND consumed_at IS NULL", (now, challenge_id))
                    valid = changed.rowcount == 1
                else:
                    connection.execute("UPDATE email_login_challenges SET attempts=attempts+1 WHERE id=? AND consumed_at IS NULL", (challenge_id,))
            if not valid:
                return None
            user = connection.execute("SELECT id,username,name FROM users WHERE id=?", (row["user_id"],)).fetchone()
            connection.execute("UPDATE users SET email_verified_at=COALESCE(email_verified_at,?) WHERE id=?", (now, row["user_id"]))
        return self._create_web_session(str(user["id"]), str(user["username"]), str(user["name"]), session_hours, user_agent) if user else None

    def login_human(self, username: str, password: str, session_hours: int, user_agent: str | None) -> dict[str, Any] | None:
        username = username.lower()
        with self.db.connect() as connection:
            row = connection.execute("SELECT id,name,username,password_hash FROM users WHERE username=?", (username,)).fetchone()
        expected = row["password_hash"] if row else None
        if not verify_password(password, expected):
            return None
        assert row is not None
        return self._create_web_session(str(row["id"]), str(row["username"]), str(row["name"]), session_hours, user_agent)

    def issue_password_reset(self, username: str, ttl_minutes: int = 30, created_by: str = "operator") -> dict[str, Any]:
        now = _now()
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=ttl_minutes)).isoformat().replace("+00:00", "Z")
        reset_id, secret = secrets.token_hex(12), secrets.token_urlsafe(32)
        with self.db.connect() as connection:
            user = connection.execute("SELECT id FROM users WHERE username=?", (username.strip().lower(),)).fetchone()
            if not user:
                raise ValueError("local account not found")
            connection.execute("UPDATE password_reset_tokens SET used_at=? WHERE user_id=? AND used_at IS NULL", (now, user["id"]))
            connection.execute(
                "INSERT INTO password_reset_tokens(id,user_id,secret_hash,expires_at,created_by) VALUES(?,?,?,?,?)",
                (reset_id, user["id"], secret_digest("password-reset", secret, self.pepper), expires_at, created_by),
            )
        return {"token": f"cvr_{reset_id}_{secret}", "expires_at": expires_at}

    def complete_password_reset(self, raw_token: str, new_password: str) -> bool:
        parts = raw_token.split("_", 2)
        reset_id = parts[1] if len(parts) == 3 and parts[0] == "cvr" else "invalid"
        secret = parts[2] if len(parts) == 3 and parts[0] == "cvr" else "invalid"
        now = _now()
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT id,user_id,secret_hash FROM password_reset_tokens WHERE id=? AND used_at IS NULL AND expires_at>?",
                (reset_id, now),
            ).fetchone()
            expected = row["secret_hash"] if row else secret_digest("password-reset", "invalid", self.pepper)
            if not hmac.compare_digest(secret_digest("password-reset", secret, self.pepper), expected):
                return False
            assert row is not None
            changed = connection.execute(
                "UPDATE password_reset_tokens SET used_at=? WHERE id=? AND used_at IS NULL",
                (now, row["id"]),
            )
            if changed.rowcount != 1:
                return False
            connection.execute("UPDATE users SET password_hash=?,password_updated_at=? WHERE id=?", (hash_password(new_password), now, row["user_id"]))
            connection.execute("UPDATE web_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL", (now, row["user_id"]))
            connection.execute("UPDATE password_reset_tokens SET used_at=? WHERE user_id=? AND used_at IS NULL", (now, row["user_id"]))
        return True

    def login_external_human(self, provider: str, subject: str, provider_username: str, display_name: str, session_hours: int, user_agent: str | None, email: str | None = None) -> dict[str, Any]:
        if not re.fullmatch(r"[a-z0-9][a-z0-9:._-]{1,127}", provider):
            raise ValueError("external identity provider is invalid")
        provider_username = re.sub(r"[^a-z0-9_-]", "-", provider_username.lower()).strip("-_") or "external-user"
        with self.db.connect() as connection:
            row = connection.execute(
                """SELECT u.id,u.name,u.username FROM external_identities e
                   JOIN users u ON u.id=e.user_id WHERE e.provider=? AND e.subject=?""",
                (provider, subject),
            ).fetchone()
            if row:
                connection.execute(
                    "UPDATE external_identities SET provider_username=?,updated_at=? WHERE provider=? AND subject=?",
                    (provider_username, _now(), provider, subject),
                )
                if email:
                    connection.execute(
                        """UPDATE users SET email=?,email_verified_at=? WHERE id=? AND email IS NULL
                           AND NOT EXISTS(SELECT 1 FROM users existing WHERE lower(existing.email)=? AND existing.id<>?)""",
                        (email, _now(), row["id"], email, row["id"]),
                    )
        if row:
            return self._create_web_session(str(row["id"]), str(row["username"]), str(row["name"]), session_hours, user_agent)

        if email:
            with self.db.connect() as connection:
                matching = connection.execute("SELECT id,name,username FROM users WHERE lower(email)=?", (email,)).fetchone()
                if matching:
                    connection.execute(
                        "INSERT INTO external_identities(provider,subject,user_id,provider_username) VALUES(?,?,?,?)",
                        (provider, subject, matching["id"], provider_username),
                    )
            if matching:
                return self._create_web_session(str(matching["id"]), str(matching["username"]), str(matching["name"]), session_hours, user_agent)
        user_id, organization_id, project_id = _id(), _id(), _id()
        suffix = uuid.uuid4().hex[:6]
        prefix = "gh" if provider == "github" else "idp"
        base_username = f"{prefix}-{provider_username}"[:25]
        username = f"{base_username}-{suffix}"
        organization_slug = f"{base_username[:50]}-{suffix}"
        with self.db.connect() as connection:
            connection.execute("INSERT INTO users(id,name,username,email,email_verified_at) VALUES(?,?,?,?,?)", (user_id, display_name, username, email, _now() if email else None))
            connection.execute(
                "INSERT INTO external_identities(provider,subject,user_id,provider_username) VALUES(?,?,?,?)",
                (provider, subject, user_id, provider_username),
            )
            connection.execute("INSERT INTO organizations(id,slug,name,owner_id) VALUES(?,?,?,?)", (organization_id, organization_slug, "Моё пространство", user_id))
            connection.execute("INSERT INTO organization_memberships(organization_id,user_id,role) VALUES(?,?,?)", (organization_id, user_id, "owner"))
            connection.execute("INSERT INTO projects(id,owner_id,organization_id,slug,name) VALUES(?,?,?,?,?)", (project_id, user_id, organization_id, "default", "My project"))
            connection.execute("INSERT INTO project_grants(id,project_id,user_id,role,created_by) VALUES(?,?,?,?,?)", (_id(), project_id, user_id, "project_admin", user_id))
            self._snapshot_project(connection, project_id, user_id, "created")
            self._audit(connection, organization_id, project_id, user_id, "account.registered.external", "user", user_id, {"provider": provider})
        return self._create_web_session(user_id, username, display_name, session_hours, user_agent)

    def login_github_human(self, subject: str, provider_username: str, display_name: str, session_hours: int, user_agent: str | None, email: str | None = None) -> dict[str, Any]:
        return self.login_external_human("github", subject, provider_username, display_name, session_hours, user_agent, email)

    def _create_web_session(self, user_id: str, username: str, display_name: str, session_hours: int, user_agent: str | None) -> dict[str, Any]:
        session_id, raw_session, session_secret, csrf = issue_session()
        expires_at = (datetime.now(timezone.utc) + timedelta(hours=session_hours)).isoformat().replace("+00:00", "Z")
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO web_sessions(id,user_id,secret_hash,csrf_hash,user_agent,expires_at) VALUES(?,?,?,?,?,?)",
                (session_id, user_id, secret_digest("session", session_secret, self.pepper), secret_digest("csrf", csrf, self.pepper), user_agent, expires_at),
            )
        return {"user_id": user_id, "username": username, "display_name": display_name, "csrf_token": csrf, "session": raw_session, "expires_at": expires_at}

    def authenticate_session(self, raw_session: str) -> dict[str, Any] | None:
        parsed = parse_session(raw_session)
        if not parsed:
            return None
        session_id, secret = parsed
        with self.db.authentication_context(session_id, "session"), self.db.connect() as connection:
            row = connection.execute(
                """SELECT s.*,u.name AS user_name,u.username FROM web_sessions s JOIN users u ON u.id=s.user_id
                   WHERE s.id=? AND s.revoked_at IS NULL AND s.expires_at>?""",
                (session_id, _now()),
            ).fetchone()
            if not row or not hmac.compare_digest(secret_digest("session", secret, self.pepper), row["secret_hash"]):
                return None
            connection.execute("UPDATE web_sessions SET last_used_at=? WHERE id=?", (_now(), session_id))
        return {"id": session_id, "user_id": row["user_id"], "user_name": row["user_name"], "username": row["username"], "name": "browser-session", "scopes": sorted(HUMAN_SCOPES), "auth_type": "session", "expires_at": row["expires_at"], "project_id": None, "project_slug": None, "subject_ref": None}

    def session_csrf_matches(self, session_id: str, csrf: str) -> bool:
        with self.db.authentication_context(session_id, "session"), self.db.connect() as connection:
            row = connection.execute("SELECT csrf_hash FROM web_sessions WHERE id=? AND revoked_at IS NULL AND expires_at>?", (session_id, _now())).fetchone()
        return bool(row and hmac.compare_digest(secret_digest("csrf", csrf, self.pepper), row["csrf_hash"]))

    def rotate_session_csrf(self, session_id: str) -> str:
        csrf = secrets.token_urlsafe(32)
        with self.db.authentication_context(session_id, "session"), self.db.connect() as connection:
            updated = connection.execute(
                "UPDATE web_sessions SET csrf_hash=? WHERE id=? AND revoked_at IS NULL AND expires_at>?",
                (secret_digest("csrf", csrf, self.pepper), session_id, _now()),
            )
            if updated.rowcount != 1:
                raise ValueError("browser session is not active")
        return csrf

    def revoke_session(self, user_id: str, session_id: str) -> bool:
        with self.db.connect() as connection:
            cursor = connection.execute("UPDATE web_sessions SET revoked_at=? WHERE id=? AND user_id=? AND revoked_at IS NULL", (_now(), session_id, user_id))
            return cursor.rowcount == 1

    def list_sessions(self, user_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            rows = connection.execute("SELECT id,user_agent,last_used_at,expires_at,revoked_at,created_at FROM web_sessions WHERE user_id=? ORDER BY created_at DESC", (user_id,)).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def account(self, user_id: str) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            row = connection.execute("SELECT id,name,username,email,email_verified_at,created_at FROM users WHERE id=?", (user_id,)).fetchone()
        value = _row(row)
        if not value:
            return None
        value["organizations"] = self.list_organizations(user_id)
        value["projects"] = self.list_projects(user_id)
        value["sessions"] = self.list_sessions(user_id)
        return value

    def change_password(self, user_id: str, current_password: str, new_password: str, current_session_id: str | None) -> bool:
        with self.db.connect() as connection:
            row = connection.execute("SELECT password_hash FROM users WHERE id=?", (user_id,)).fetchone()
        if not row or not verify_password(current_password, row["password_hash"]):
            return False
        replacement = hash_password(new_password)
        with self.db.connect() as connection:
            connection.execute("UPDATE users SET password_hash=?,password_updated_at=? WHERE id=?", (replacement, _now(), user_id))
            if current_session_id:
                connection.execute("UPDATE web_sessions SET revoked_at=? WHERE user_id=? AND id<>? AND revoked_at IS NULL", (_now(), user_id, current_session_id))
            else:
                connection.execute("UPDATE web_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL", (_now(), user_id))
        return True

    def create_organization_invite(self, actor: str, organization: str, role: str, ttl_days: int, max_uses: int) -> dict[str, Any]:
        org = self.organization_for(actor, organization, manage=True)
        if not org or role not in {"admin", "member", "auditor"}:
            raise ValueError("organization not found")
        invite_id = secrets.token_hex(12)
        secret = secrets.token_urlsafe(32)
        code = f"cvi_{invite_id}_{secret}"
        expires_at = (datetime.now(timezone.utc) + timedelta(days=ttl_days)).isoformat().replace("+00:00", "Z")
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO organization_invites(id,organization_id,role,secret_hash,max_uses,expires_at,created_by)
                   VALUES(?,?,?,?,?,?,?)""",
                (invite_id, org["id"], role, secret_digest("invite", secret, self.pepper), max_uses, expires_at, actor),
            )
            self._audit(connection, org["id"], None, actor, "organization.invite_created", "invite", invite_id, {"role": role, "max_uses": max_uses, "expires_at": expires_at})
        return {"id": invite_id, "organization_id": org["id"], "role": role, "max_uses": max_uses, "expires_at": expires_at, "code": code}

    def accept_organization_invite(self, user_id: str, code: str) -> dict[str, Any]:
        parts = code.split("_", 2)
        if len(parts) != 3 or parts[0] != "cvi":
            raise ValueError("invalid or expired invite")
        invite_id, secret = parts[1], parts[2]
        with self.db.connect() as connection:
            row = connection.execute(
                """SELECT i.*,o.slug,o.name FROM organization_invites i JOIN organizations o ON o.id=i.organization_id
                   WHERE i.id=? AND i.revoked_at IS NULL AND i.expires_at>? AND i.uses<i.max_uses""",
                (invite_id, _now()),
            ).fetchone()
            if not row or not hmac.compare_digest(secret_digest("invite", secret, self.pepper), row["secret_hash"]):
                raise ValueError("invalid or expired invite")
            existing = connection.execute("SELECT 1 FROM organization_memberships WHERE organization_id=? AND user_id=?", (row["organization_id"], user_id)).fetchone()
            if not existing:
                cursor = connection.execute("UPDATE organization_invites SET uses=uses+1 WHERE id=? AND uses<max_uses", (invite_id,))
                if cursor.rowcount != 1:
                    raise ConflictError("invite has already been used")
                connection.execute("INSERT INTO organization_memberships(organization_id,user_id,role) VALUES(?,?,?)", (row["organization_id"], user_id, row["role"]))
                self._audit(connection, row["organization_id"], None, user_id, "organization.invite_accepted", "invite", invite_id, {"role": row["role"]})
        return {"organization_id": row["organization_id"], "organization_slug": row["slug"], "organization_name": row["name"], "role": row["role"]}

    def bootstrap(self, name: str, project_name: str, project_slug: str) -> dict[str, Any]:
        with self.db.connect() as connection:
            if connection.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                raise ValueError("service is already bootstrapped")
            user_id, organization_id, project_id = _id(), _id(), _id()
            token_id, raw_token, secret = issue_token()
            connection.execute("INSERT INTO users(id,name) VALUES(?,?)", (user_id, name))
            connection.execute("INSERT INTO organizations(id,slug,name,owner_id) VALUES(?,?,?,?)", (organization_id, project_slug, project_name, user_id))
            connection.execute(
                "INSERT INTO organization_memberships(organization_id,user_id,role) VALUES(?,?,?)",
                (organization_id, user_id, "owner"),
            )
            connection.execute(
                "INSERT INTO projects(id,owner_id,organization_id,slug,name) VALUES(?,?,?,?,?)",
                (project_id, user_id, organization_id, project_slug, project_name),
            )
            connection.execute(
                "INSERT INTO project_grants(id,project_id,user_id,role,created_by) VALUES(?,?,?,?,?)",
                (_id(), project_id, user_id, "project_admin", user_id),
            )
            connection.execute(
                "INSERT INTO api_tokens(id,user_id,name,secret_hash,scopes) VALUES(?,?,?,?,?)",
                (token_id, user_id, "bootstrap-admin", token_digest(secret, self.pepper), json.dumps(sorted(ALL_SCOPES))),
            )
            self._snapshot_project(connection, project_id, user_id, "created")
        return {"token": raw_token, "user_id": user_id, "organization_id": organization_id, "project_id": project_id, "project_slug": project_slug}

    def authenticate(self, raw_token: str) -> dict[str, Any] | None:
        parsed = parse_token(raw_token)
        if not parsed:
            return None
        token_id, secret = parsed
        with self.db.authentication_context(token_id, "token"), self.db.connect() as connection:
            row = connection.execute(
                """SELECT t.*, u.name AS user_name, p.slug AS project_slug
                   FROM api_tokens t JOIN users u ON u.id=t.user_id
                   LEFT JOIN projects p ON p.id=t.project_id
                   WHERE t.id=? AND t.revoked_at IS NULL
                     AND (t.expires_at IS NULL OR t.expires_at > ?)""",
                (token_id, _now()),
            ).fetchone()
            if row is None or not token_matches(secret, row["secret_hash"], self.pepper):
                return None
            used_at = _now()
            connection.execute("UPDATE api_tokens SET last_used_at=? WHERE id=?", (used_at, token_id))
            connection.execute("UPDATE agent_devices SET last_seen_at=? WHERE access_token_id=? AND revoked_at IS NULL", (used_at, token_id))
            principal = _row(row)
            assert principal is not None
            principal.pop("secret_hash", None)
            return principal

    def create_token(
        self,
        user_id: str,
        name: str,
        scopes: list[str],
        expires_at: str | None,
        project_id: str | None = None,
        subject_ref: str | None = None,
    ) -> dict[str, Any]:
        if not scopes:
            raise ValueError("at least one scope is required")
        unknown = set(scopes) - ALL_SCOPES
        if unknown:
            raise ValueError(f"unknown scopes: {', '.join(sorted(unknown))}")
        if "admin" in scopes and project_id:
            raise ValueError("admin tokens cannot be project-bound")
        if "admin" not in scopes and not project_id:
            raise ValueError("non-admin tokens require a project binding")
        if project_id and not self.get_project(user_id, project_id):
            raise ValueError("project not found")
        if expires_at:
            try:
                parsed_expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("expires_at must be an ISO 8601 timestamp") from exc
            if parsed_expiry.tzinfo is None:
                raise ValueError("expires_at must include a timezone")
            parsed_expiry = parsed_expiry.astimezone(timezone.utc)
            if parsed_expiry <= datetime.now(timezone.utc):
                raise ValueError("expires_at must be in the future")
            expires_at = parsed_expiry.isoformat().replace("+00:00", "Z")
        token_id, raw_token, secret = issue_token()
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO api_tokens(id,user_id,project_id,subject_ref,name,secret_hash,scopes,expires_at) VALUES(?,?,?,?,?,?,?,?)",
                (token_id, user_id, project_id, subject_ref, name, token_digest(secret, self.pepper), json.dumps(sorted(set(scopes))), expires_at),
            )
            if project_id and subject_ref:
                project = connection.execute("SELECT id,organization_id,slug,name FROM projects WHERE id=?", (project_id,)).fetchone()
                profile = connection.execute("SELECT * FROM agent_profiles WHERE organization_id=? AND agent_ref=?", (project["organization_id"], subject_ref)).fetchone() if project else None
                if profile and profile["owner_id"] != user_id:
                    raise ValueError("agent_ref is already owned by another workspace member")
                profile_id, now = (profile["id"], _now()) if profile else (_id(), _now())
                if project and not profile:
                    connection.execute(
                        """INSERT INTO agent_profiles(id,organization_id,owner_id,agent_ref,name,role,capabilities,working_contract,created_by,updated_by,created_at,updated_at)
                           VALUES(?,?,?,?,?,'','[]','',?,?,?,?)""",
                        (profile_id, project["organization_id"], user_id, subject_ref, name, user_id, user_id, now, now),
                    )
                if project:
                    connection.execute(
                        """INSERT INTO agent_project_bindings(id,organization_id,agent_profile_id,project_id,scopes,status,created_by,created_at,project_slug,project_name)
                           VALUES(?,?,?,?,?,'active',?,?,?,?) ON CONFLICT(agent_profile_id,project_id)
                           DO UPDATE SET scopes=excluded.scopes,status='active',revoked_at=NULL,project_slug=excluded.project_slug,project_name=excluded.project_name""",
                        (_id(), project["organization_id"], profile_id, project_id, json.dumps(sorted(set(scopes))), user_id, now, project["slug"], project["name"]),
                    )
        return {"id": token_id, "name": name, "scopes": sorted(set(scopes)), "expires_at": expires_at, "project_id": project_id, "subject_ref": subject_ref, "token": raw_token}

    def list_tokens(self, user_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT t.id,t.user_id,u.name AS user_name,t.project_id,p.slug AS project_slug,t.subject_ref,t.name,t.scopes,
                          t.last_used_at,t.expires_at,t.revoked_at,t.created_at
                   FROM api_tokens t JOIN users u ON u.id=t.user_id LEFT JOIN projects p ON p.id=t.project_id
                   WHERE t.user_id=? OR EXISTS(
                     SELECT 1 FROM organization_memberships om
                     WHERE om.organization_id=p.organization_id AND om.user_id=? AND om.role IN ('owner','admin')
                   ) ORDER BY t.created_at DESC""",
                (user_id, user_id),
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def revoke_token(self, user_id: str, token_id: str) -> bool:
        with self.db.connect() as connection:
            allowed = connection.execute(
                """SELECT t.id FROM api_tokens t LEFT JOIN projects p ON p.id=t.project_id
                   WHERE t.id=? AND t.revoked_at IS NULL AND (t.user_id=? OR EXISTS(
                     SELECT 1 FROM organization_memberships om
                     WHERE om.organization_id=p.organization_id AND om.user_id=? AND om.role IN ('owner','admin')))""",
                (token_id, user_id, user_id),
            ).fetchone()
            if not allowed:
                return False
            cursor = connection.execute("UPDATE api_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (_now(), token_id))
            connection.execute("UPDATE agent_devices SET revoked_at=? WHERE access_token_id=? AND revoked_at IS NULL", (_now(), token_id))
            return cursor.rowcount == 1

    def create_device_pairing(self, actor: str, user_id: str, project_id: str, data: dict[str, Any]) -> dict[str, Any]:
        scopes = sorted(set(data["scopes"]))
        unknown = set(scopes) - HUMAN_SCOPES
        if unknown:
            raise ValueError(f"unknown or forbidden scopes: {', '.join(sorted(unknown))}")
        if not self.get_project(user_id, project_id):
            raise ValueError("target user does not have project access")
        denied = [scope for scope in scopes if not self.user_can(user_id, project_id, scope)]
        if denied:
            raise ValueError(f"target user lacks project capabilities: {', '.join(sorted(denied))}")
        if data.get("auto_discover"):
            if actor != user_id:
                raise ValueError("automatic project discovery is available only for your own device")
            with self.db.connect() as connection:
                organization_id = self._project_organization(connection, project_id)
                membership = connection.execute(
                    "SELECT role FROM organization_memberships WHERE organization_id=? AND user_id=?",
                    (organization_id, user_id),
                ).fetchone()
            if not membership or membership["role"] not in {"owner", "admin"}:
                raise ValueError("organization owner access is required for automatic project discovery")
        pairing_id, secret = secrets.token_hex(12), secrets.token_urlsafe(24)
        code = f"cvp_{pairing_id}_{secret}"
        expires_at = (datetime.now(timezone.utc) + timedelta(minutes=data["ttl_minutes"])).isoformat().replace("+00:00", "Z")
        with self.db.connect() as connection:
            organization_id = self._project_organization(connection, project_id)
            profile = connection.execute(
                "SELECT * FROM agent_profiles WHERE organization_id=? AND agent_ref=?",
                (organization_id, data["subject_ref"]),
            ).fetchone()
            if profile and profile["owner_id"] != user_id:
                raise ValueError("agent_ref is already owned by another workspace member")
            if not profile:
                profile_id, now = _id(), _now()
                connection.execute(
                    """INSERT INTO agent_profiles(id,organization_id,owner_id,agent_ref,name,role,capabilities,working_contract,created_by,updated_by,created_at,updated_at)
                       VALUES(?,?,?,?,?,'', '[]','',?,?,?,?)""",
                    (profile_id, organization_id, user_id, data["subject_ref"], data["name"], actor, actor, now, now),
                )
            else:
                profile_id = profile["id"]
            connection.execute(
                """INSERT INTO agent_project_bindings(id,organization_id,agent_profile_id,project_id,scopes,status,created_by,created_at,project_slug,project_name)
                   SELECT ?,?,?,?,?, 'active',?,?,p.slug,p.name FROM projects p WHERE p.id=? ON CONFLICT(agent_profile_id,project_id)
                   DO UPDATE SET scopes=excluded.scopes,status='active',revoked_at=NULL,project_slug=excluded.project_slug,project_name=excluded.project_name""",
                (_id(), organization_id, profile_id, project_id, json.dumps(scopes), actor, _now(), project_id),
            )
            connection.execute(
                """INSERT INTO device_pairings(id,user_id,project_id,organization_id,code_hash,name,harness,subject_ref,scopes,expires_at,created_by,auto_discover,session_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pairing_id, user_id, project_id, organization_id, secret_digest("device-pairing", secret, self.pepper), data["name"],
                 data["harness"], data["subject_ref"], json.dumps(scopes), expires_at, actor, bool(data.get("auto_discover")), data.get("session_id")),
            )
            self._audit(connection, organization_id, project_id, actor,
                        "device.pairing_created", "device_pairing", pairing_id,
                        {"harness": data["harness"], "name": data["name"], "expires_at": expires_at})
        return {"id": pairing_id, "code": code, "expires_at": expires_at, "harness": data["harness"], "name": data["name"]}

    def exchange_device_pairing(self, code: str, repository_name: str | None = None, repository_remote: str | None = None, selected_project: str | None = None, create_project: bool = False) -> dict[str, Any]:
        parts = code.split("_", 2)
        if len(parts) != 3 or parts[0] != "cvp":
            raise ValueError("pairing code is invalid, expired, or already used")
        pairing_id, secret = parts[1], parts[2]
        now = _now()
        with self.db.connect() as connection:
            pairing = connection.execute(
                "SELECT * FROM device_pairings WHERE id=? AND used_at IS NULL AND expires_at>?", (pairing_id, now)
            ).fetchone()
            if not pairing or not hmac.compare_digest(secret_digest("device-pairing", secret, self.pepper), pairing["code_hash"]):
                raise ValueError("pairing code is invalid, expired, or already used")
            if pairing["auto_discover"]:
                session = connection.execute("SELECT id FROM web_sessions WHERE id=? AND user_id=? AND revoked_at IS NULL AND expires_at>?", (pairing["session_id"], pairing["user_id"], now)).fetchone()
                if not session:
                    raise ValueError("issuing session expired; reconnect from the cabinet")
                if self.db.backend == "postgres":
                    session_id = pairing["session_id"]
                    if not session_id:
                        active_session = connection.execute(
                            "SELECT id FROM web_sessions WHERE user_id=? AND revoked_at IS NULL AND expires_at>? ORDER BY created_at DESC LIMIT 1",
                            (pairing["user_id"], now),
                        ).fetchone()
                        session_id = active_session["id"] if active_session else ""
                    for key, value in {"user_id": pairing["user_id"], "principal_kind": "human", "bound_project_id": "", "is_operator": "false", "token_id": "", "session_id": session_id}.items():
                        connection.execute("SELECT set_config(?, ?, true)", (f"continuara.{key}", value))
                # Serialize provisioning per owner, including concurrent codes/clones.
                # SQLite's no-op write acquires its transaction writer lock.
                if self.db.backend == "postgres":
                    connection.execute("SELECT id FROM users WHERE id=? FOR UPDATE", (pairing["user_id"],)).fetchone()
                else:
                    connection.execute("UPDATE users SET id=id WHERE id=?", (pairing["user_id"],))
                membership = connection.execute(
                    "SELECT role FROM organization_memberships WHERE organization_id=? AND user_id=?",
                    (pairing["organization_id"], pairing["user_id"]),
                ).fetchone()
                if not membership or membership["role"] not in {"owner", "admin"}:
                    raise ValueError("workspace provisioning access was revoked; reconnect from the cabinet")
                if not repository_name:
                    raise ValueError("repository name is required for automatic project discovery")
                project_name = repository_name.strip().removesuffix(".git")[:120]
                slug = re.sub(r"[^a-z0-9]+", "-", project_name.lower()).strip("-")[:63] or "project"
                from .repository_identity import normalize_remote
                normalized = normalize_remote(repository_remote)
                with self.db.principal_context({"auth_type": "session", "id": pairing["session_id"], "user_id": pairing["user_id"]}):
                    eligible = [p for p in self.list_projects(pairing["user_id"]) if p["organization_id"] == pairing["organization_id"]
                                and p.get("status", "active") == "active"
                                and all(self.user_can(pairing["user_id"], p["id"], s) for s in json.loads(pairing["scopes"]))]
                if not any(p["id"] == pairing["project_id"] for p in eligible):
                    raise ValueError("issuing project access was revoked; reconnect from the cabinet")
                bindings = connection.execute("SELECT project_id,remote_locator FROM repository_bindings WHERE organization_id=? AND status='active'", (pairing["organization_id"],)).fetchall()
                matched_ids = set()
                for binding in bindings:
                    try:
                        if normalized and normalize_remote(binding["remote_locator"]) == normalized:
                            matched_ids.add(binding["project_id"])
                    except ValueError:
                        continue  # Legacy invalid hints are never authorization.
                matches = [p for p in eligible if p["id"] in matched_ids]
                existing = next((p for p in eligible if p["id"] == selected_project), None) if selected_project else (matches[0] if len(matches) == 1 else None)
                if selected_project and not existing:
                    raise ValueError("selected project is unavailable")
                if not existing and len(matches) > 1 and not create_project:
                    return {"selection_required": True, "reason": "ambiguous",
                            "candidates": [{"id": p["id"], "name": p["name"], "slug": p["slug"]} for p in matches[:30]],
                            "new_project_name": project_name, "can_create": True}
                if existing:
                    resolved_project_id = existing["id"]
                else:
                    # A folder name is a label, never an identity or permission hint.
                    # Do not reuse the cabinet anchor: it may already have shared grants.
                    candidate, suffix = slug, 2
                    while connection.execute("SELECT 1 FROM projects WHERE owner_id=? AND slug=?", (pairing["user_id"], candidate)).fetchone():
                        candidate = f"{slug[:58]}-{suffix}"
                        suffix += 1
                    resolved_project_id = _id()
                    connection.execute(
                        "INSERT INTO projects(id,owner_id,organization_id,slug,name) VALUES(?,?,?,?,?)",
                        (resolved_project_id, pairing["user_id"], pairing["organization_id"], candidate, project_name),
                    )
                    connection.execute(
                        "INSERT INTO project_grants(id,project_id,user_id,role,created_by) VALUES(?,?,?,?,?)",
                        (_id(), resolved_project_id, pairing["user_id"], "project_admin", pairing["created_by"]),
                    )
                    self._snapshot_project(connection, resolved_project_id, pairing["user_id"], "repository_discovered")
                    if repository_remote:
                        self._audit(connection, pairing["organization_id"], resolved_project_id, pairing["user_id"], "project.repository_discovered", "project", resolved_project_id, {"repository_name": project_name})
                connection.execute("UPDATE device_pairings SET project_id=? WHERE id=?", (resolved_project_id, pairing_id))
                profile = connection.execute(
                    "SELECT id FROM agent_profiles WHERE organization_id=? AND agent_ref=? AND owner_id=?",
                    (pairing["organization_id"], pairing["subject_ref"], pairing["user_id"]),
                ).fetchone()
                if profile:
                    connection.execute(
                        """INSERT INTO agent_project_bindings(id,organization_id,agent_profile_id,project_id,scopes,status,created_by,created_at,project_slug,project_name)
                           SELECT ?,?,?,?,?, 'active',?,?,p.slug,p.name FROM projects p WHERE p.id=? ON CONFLICT(agent_profile_id,project_id)
                           DO UPDATE SET scopes=excluded.scopes,status='active',revoked_at=NULL,project_slug=excluded.project_slug,project_name=excluded.project_name""",
                        (_id(), pairing["organization_id"], profile["id"], resolved_project_id, pairing["scopes"], pairing["created_by"], now, resolved_project_id),
                    )
                if repository_remote:
                    fingerprint = self._repository_fingerprint(repository_remote)
                    connection.execute(
                        """INSERT INTO repository_bindings(id,organization_id,project_id,remote_fingerprint,remote_locator,root_alias,status,created_by,created_at)
                           VALUES(?,?,?,?,?,?,'active',?,?) ON CONFLICT DO NOTHING""",
                        (_id(), pairing["organization_id"], resolved_project_id, fingerprint, repository_remote, repository_name, pairing["created_by"], now),
                    )
                pairing = connection.execute("SELECT * FROM device_pairings WHERE id=?", (pairing_id,)).fetchone()
            used = connection.execute("UPDATE device_pairings SET used_at=? WHERE id=? AND used_at IS NULL", (now, pairing_id))
            if used.rowcount != 1:
                raise ConflictError("pairing code was already used")
            scopes = json.loads(pairing["scopes"])
            access_id, raw_access, access_secret = issue_token()
            access_expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            device_id, refresh_secret = secrets.token_hex(12), secrets.token_urlsafe(32)
            raw_refresh = f"cvr_{device_id}_{refresh_secret}"
            refresh_expires = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat().replace("+00:00", "Z")
            connection.execute(
                "INSERT INTO api_tokens(id,user_id,project_id,subject_ref,name,secret_hash,scopes,expires_at) VALUES(?,?,?,?,?,?,?,?)",
                (access_id, pairing["user_id"], pairing["project_id"], pairing["subject_ref"], pairing["name"],
                 token_digest(access_secret, self.pepper), json.dumps(scopes), access_expires),
            )
            connection.execute(
                """INSERT INTO agent_devices(id,user_id,project_id,access_token_id,name,harness,subject_ref,scopes,
                   refresh_hash,refresh_expires_at,last_seen_at,created_by,pairing_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (device_id, pairing["user_id"], pairing["project_id"], access_id, pairing["name"], pairing["harness"],
                 pairing["subject_ref"], pairing["scopes"], secret_digest("device-refresh", refresh_secret, self.pepper),
                 refresh_expires, now, pairing["created_by"], pairing_id),
            )
            if self.db.backend == "postgres":
                for key, value in {
                    "user_id": pairing["user_id"], "principal_kind": "agent",
                    "bound_project_id": pairing["project_id"], "is_operator": "false",
                    "token_id": access_id, "session_id": "",
                }.items():
                    connection.execute("SELECT set_config(?, ?, true)", (f"continuara.{key}", value))
            self._audit(connection, pairing["organization_id"], pairing["project_id"],
                        pairing["user_id"], "device.paired", "agent_device", device_id,
                        {"harness": pairing["harness"], "name": pairing["name"]})
            project_row = connection.execute("SELECT slug,name FROM projects WHERE id=?", (pairing["project_id"],)).fetchone()
        return {"device_id": device_id, "access_token": raw_access, "access_expires_at": access_expires,
                "refresh_token": raw_refresh, "refresh_expires_at": refresh_expires, "project_id": pairing["project_id"],
                "project_slug": project_row["slug"] if project_row else None, "project_name": project_row["name"] if project_row else None,
                "harness": pairing["harness"], "subject_ref": pairing["subject_ref"]}

    def refresh_device(self, raw_refresh: str) -> dict[str, Any]:
        parts = raw_refresh.split("_", 2)
        if len(parts) != 3 or parts[0] != "cvr":
            raise ValueError("device refresh credential is invalid or expired")
        device_id, refresh_secret = parts[1], parts[2]
        old_hash, now = secret_digest("device-refresh", refresh_secret, self.pepper), _now()
        with self.db.connect() as connection:
            device = connection.execute(
                "SELECT * FROM agent_devices WHERE id=? AND revoked_at IS NULL AND refresh_expires_at>?", (device_id, now)
            ).fetchone()
            if not device or not hmac.compare_digest(old_hash, device["refresh_hash"]):
                raise ValueError("device refresh credential is invalid or expired")
            access_id, raw_access, access_secret = issue_token()
            access_expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            next_secret = secrets.token_urlsafe(32)
            raw_next = f"cvr_{device_id}_{next_secret}"
            connection.execute(
                "INSERT INTO api_tokens(id,user_id,project_id,subject_ref,name,secret_hash,scopes,expires_at) VALUES(?,?,?,?,?,?,?,?)",
                (access_id, device["user_id"], device["project_id"], device["subject_ref"], device["name"],
                 token_digest(access_secret, self.pepper), device["scopes"], access_expires),
            )
            rotated = connection.execute(
                """UPDATE agent_devices SET access_token_id=?,refresh_hash=?,last_seen_at=?,rotated_at=?
                   WHERE id=? AND refresh_hash=? AND revoked_at IS NULL""",
                (access_id, secret_digest("device-refresh", next_secret, self.pepper), now, now, device_id, old_hash),
            )
            if rotated.rowcount != 1:
                raise ConflictError("device refresh credential was already rotated")
            if device["access_token_id"]:
                connection.execute("UPDATE api_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (now, device["access_token_id"]))
        return {"device_id": device_id, "access_token": raw_access, "access_expires_at": access_expires,
                "refresh_token": raw_next, "refresh_expires_at": device["refresh_expires_at"]}

    def list_devices(self, project_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT d.id,d.user_id,u.name AS user_name,d.project_id,d.name,d.harness,d.subject_ref,d.scopes,
                          d.last_seen_at,d.rotated_at,d.refresh_expires_at,d.revoked_at,d.created_at,d.pairing_id
                   FROM agent_devices d JOIN users u ON u.id=d.user_id WHERE d.project_id=? ORDER BY d.created_at DESC""",
                (project_id,),
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def revoke_device(self, actor: str, project_id: str, device_id: str) -> bool:
        now = _now()
        with self.db.connect() as connection:
            device = connection.execute("SELECT * FROM agent_devices WHERE id=? AND project_id=? AND revoked_at IS NULL", (device_id, project_id)).fetchone()
            if not device:
                return False
            connection.execute("UPDATE agent_devices SET revoked_at=? WHERE id=?", (now, device_id))
            if device["access_token_id"]:
                connection.execute("UPDATE api_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL", (now, device["access_token_id"]))
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor,
                        "device.revoked", "agent_device", device_id, {"harness": device["harness"], "name": device["name"]})
            return True

    def list_projects(self, user_id: str, project_id: str | None = None) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            if project_id:
                rows = connection.execute(
                    """SELECT DISTINCT p.* FROM projects p WHERE p.id=? AND (
                       p.owner_id=? OR EXISTS(SELECT 1 FROM project_grants g WHERE g.project_id=p.id AND g.user_id=?) OR
                       EXISTS(SELECT 1 FROM project_grants g JOIN team_memberships tm ON tm.team_id=g.team_id
                              WHERE g.project_id=p.id AND tm.user_id=?)) ORDER BY p.created_at""",
                    (project_id, user_id, user_id, user_id),
                ).fetchall()
            else:
                rows = connection.execute(
                    """SELECT DISTINCT p.* FROM projects p WHERE
                       p.owner_id=? OR EXISTS(SELECT 1 FROM project_grants g WHERE g.project_id=p.id AND g.user_id=?) OR
                       EXISTS(SELECT 1 FROM project_grants g JOIN team_memberships tm ON tm.team_id=g.team_id
                              WHERE g.project_id=p.id AND tm.user_id=?) ORDER BY p.created_at""",
                    (user_id, user_id, user_id),
                ).fetchall()
        result = [_row(row) for row in rows]  # type: ignore[misc]
        for item in result:
            item["can_manage"] = self.user_can(user_id, item["id"], "project:manage")
        return result

    def first_user(self) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            return _row(connection.execute("SELECT * FROM users ORDER BY created_at LIMIT 1").fetchone())

    def get_project(self, user_id: str, project: str) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT p.* FROM projects p WHERE (p.id=? OR p.slug=?) AND (
                   p.owner_id=? OR EXISTS(SELECT 1 FROM project_grants g WHERE g.project_id=p.id AND g.user_id=?) OR
                   EXISTS(SELECT 1 FROM project_grants g JOIN team_memberships tm ON tm.team_id=g.team_id
                          WHERE g.project_id=p.id AND tm.user_id=?))
                   ORDER BY CASE WHEN p.id=? THEN 0 ELSE 1 END, p.id LIMIT 2""",
                (project, project, user_id, user_id, user_id, project),
            ).fetchall()
            # Exact IDs win even if another project's slug happens to equal one.
            exact = next((row for row in rows if row["id"] == project), None)
        if exact:
            return _row(exact)
        if len(rows) > 1:
            raise ConflictError("Project slug is ambiguous; use the project ID")
        return _row(rows[0]) if rows else None

    def project_roles(self, user_id: str, project_id: str) -> set[str]:
        project = self.get_project(user_id, project_id)
        if not project:
            return set()
        if project["owner_id"] == user_id:
            return {"project_admin"}
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT role FROM project_grants WHERE project_id=? AND user_id=?
                   UNION ALL
                   SELECT g.role FROM project_grants g JOIN team_memberships tm ON tm.team_id=g.team_id
                   WHERE g.project_id=? AND tm.user_id=?""",
                (project_id, user_id, project_id, user_id),
            ).fetchall()
        return {str(row["role"]) for row in rows}

    def user_can(self, user_id: str, project_id: str, capability: str) -> bool:
        return any(capability in ROLE_SCOPES[role] for role in self.project_roles(user_id, project_id))

    def create_project(self, user_id: str, data: dict[str, Any]) -> dict[str, Any]:
        project_id = _id()
        organization_ref = data.pop("organization", None)
        organization = self.organization_for(user_id, organization_ref, manage=True) if organization_ref else self.default_organization(user_id)
        if not organization:
            raise ValueError("organization not found")
        if self.get_project(user_id, data["slug"]):
            raise ValueError("project slug is already visible to this user")
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO projects(id,owner_id,organization_id,slug,name,instructions) VALUES(?,?,?,?,?,?)",
                (project_id, user_id, organization["id"], data["slug"], data["name"], data.get("instructions", "")),
            )
            connection.execute(
                "INSERT INTO project_grants(id,project_id,user_id,role,created_by) VALUES(?,?,?,?,?)",
                (_id(), project_id, user_id, "project_admin", user_id),
            )
            self._snapshot_project(connection, project_id, user_id, "created")
            self._audit(connection, organization["id"], project_id, user_id, "project.created", "project", project_id, {"slug": data["slug"]})
        result = self.get_project(user_id, project_id)
        assert result
        return result

    def update_project(self, user_id: str, project: str, data: dict[str, Any]) -> dict[str, Any] | None:
        current = self.get_project(user_id, project)
        if not current:
            return None
        reason = data.pop("change_reason", "")
        fields = {key: value for key, value in data.items() if value is not None}
        if fields:
            fields["updated_at"] = _now()
            assignments = ",".join(f"{key}=?" for key in fields) + ",version=version+1"
            with self.db.connect() as connection:
                connection.execute(f"UPDATE projects SET {assignments} WHERE id=?", (*fields.values(), current["id"]))
                self._snapshot_project(connection, current["id"], user_id, "updated", reason)
        return self.get_project(user_id, current["id"])

    def create_memory(self, project_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        memory_id = _id()
        with self.db.connect() as connection:
            subject_key = data.get("subject_key")
            if subject_key and data["status"] in ("active", "confirmed"):
                existing = connection.execute(
                    "SELECT id FROM memories WHERE project_id=? AND subject_key=? AND status IN ('active','confirmed') AND deleted_at IS NULL",
                    (project_id, subject_key),
                ).fetchone()
                if existing:
                    raise ConflictError("current knowledge already exists for subject_key; use memory_supersede")
            connection.execute(
                """INSERT INTO memories(id,project_id,kind,title,body,status,confidence,source_ref,tags,subject_key,created_by)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (memory_id, project_id, data["kind"], data["title"], data["body"], data["status"],
                 data["confidence"], data.get("source_ref"), json.dumps(data.get("tags", []), ensure_ascii=False), subject_key, actor),
            )
            self._set_memory_policy(connection, memory_id, data)
            self._snapshot_memory(connection, memory_id, actor, "created")
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "memory.created", "memory", memory_id, {"kind": data["kind"], "status": data["status"]})
        result = self.get_memory(project_id, memory_id)
        assert result
        return result

    @staticmethod
    def _set_memory_policy(connection, memory_id, data):
        fields = {key:data[key] for key in ('context_tier','protected','cool_after_days','valid_until','review_after') if key in data}
        if 'protected' in fields:
            fields['protected'] = int(fields['protected'])
        if fields:
            connection.execute('UPDATE memories SET '+','.join(f'{key}=?' for key in fields)+' WHERE id=?', (*fields.values(),memory_id))

    def _snapshot_memory(self, connection: Connection, memory_id: str, actor: str, change_type: str, source_resource_id: str | None = None) -> None:
        connection.execute(
            """INSERT INTO memory_revisions(id,project_id,memory_id,revision,kind,title,body,status,confidence,source_ref,tags,subject_key,changed_by,change_type,source_resource_id,created_at)
               SELECT ?,project_id,id,version,kind,title,body,status,confidence,source_ref,tags,subject_key,?,?,?,updated_at
               FROM memories WHERE id=?""",
            (_id(), actor, change_type, source_resource_id, memory_id),
        )
        row = connection.execute('SELECT * FROM memories WHERE id=?',(memory_id,)).fetchone()
        metadata = {key:row[key] for key in ('context_tier','protected','cool_after_days','valid_until','review_after','last_verified_at','last_applied_at','applied_count')}
        connection.execute('UPDATE memory_revisions SET maintenance_metadata=? WHERE memory_id=? AND revision=?', (json.dumps(metadata),memory_id,row['version']))

    def _invalidate_memory_dependents(self, connection, project_id, memory_id, actor):
        rows = connection.execute("""WITH RECURSIVE affected(id) AS (
            SELECT ? UNION
            SELECT CASE WHEN e.relation='depends_on' THEN e.from_memory_id ELSE e.to_memory_id END
            FROM memory_edges e JOIN affected a ON
              (e.relation='depends_on' AND e.to_memory_id=a.id) OR
              (e.relation IN ('supports','resulted_in') AND e.from_memory_id=a.id)
            WHERE e.project_id=?
        ) SELECT m.id FROM memories m JOIN affected a ON m.id=a.id
          WHERE m.project_id=? AND m.id<>? AND m.deleted_at IS NULL AND m.status IN ('active','confirmed')""",
          (memory_id,project_id,project_id,memory_id)).fetchall()
        for row in rows:
            connection.execute("UPDATE memories SET status='unverified',version=version+1,updated_at=? WHERE id=?",(_now(),row['id']))
            self._snapshot_memory(connection,row['id'],actor,'dependency_invalidated')
            self._activity(connection,project_id,'decision',row['id'],'memory.dependency_invalidated',{'source_memory_id':memory_id},actor)

    def list_memory_revisions(self, project_id: str, memory_id: str, limit: int = 100) -> list[dict[str, Any]] | None:
        with self.db.connect() as connection:
            exists = connection.execute("SELECT 1 FROM memories WHERE id=? AND project_id=?", (memory_id, project_id)).fetchone()
            if not exists:
                return None
            rows = connection.execute(
                "SELECT * FROM memory_revisions WHERE memory_id=? AND project_id=? ORDER BY revision DESC LIMIT ?",
                (memory_id, project_id, max(1, min(limit, 200))),
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def get_memory(self, project_id: str, memory_id: str) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            row = _row(connection.execute("SELECT * FROM memories WHERE id=? AND project_id=? AND deleted_at IS NULL", (memory_id, project_id)).fetchone())
            if row:
                row['eligibility'] = effective_state(connection,row)
        return row

    def list_memories(self, project_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM memories WHERE project_id=? AND deleted_at IS NULL ORDER BY updated_at DESC LIMIT ?", (project_id, limit)
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def search_memories(self, project_id: str, query: str, limit: int = 10, for_context: bool = False) -> list[dict[str, Any]]:
        fts = _fts_query(query)
        if not fts:
            with self.db.connect() as connection:
                status_clause = ' AND '+eligibility_sql()+' AND '+dependency_sql() if for_context else ''
                parameters = (project_id,_now(),_now(),_now(),_now()) if for_context else (project_id,)
                if for_context:
                    age = "COALESCE(last_applied_at,created_at)::timestamptz + cool_after_days * interval '1 day' > ?::timestamptz" if self.db.backend=='postgres' else 'julianday(COALESCE(last_applied_at,created_at))+cool_after_days>julianday(?)'
                    status_clause += " AND (protected=1 OR kind IN ('decision','procedure') OR (context_tier='auto' AND (cool_after_days=0 OR "+age+')))'
                    parameters = (*parameters,_now())
                rows = connection.execute(
                    f"SELECT * FROM memories WHERE project_id=? AND deleted_at IS NULL{status_clause} ORDER BY updated_at DESC LIMIT ?",
                    (*parameters, limit),
                ).fetchall()
            result = [_row(row) for row in rows]
            return [row for row in result if not for_context or memory_state(row)['context_tier']!='cold'][:limit]
        with self.db.connect() as connection:
            status_clause = eligibility_sql('m')+' AND '+dependency_sql('m') if for_context else "m.status NOT IN ('archived','superseded')"
            deadlines = (_now(),_now(),_now(),_now()) if for_context else ()
            exact = connection.execute(f'SELECT m.* FROM memories m WHERE m.project_id=? AND m.deleted_at IS NULL AND {status_clause} AND m.subject_key=? LIMIT ?', (project_id,*deadlines,query,limit)).fetchall()
            if exact:
                return [_row(row) for row in exact]
            if self.db.backend == "postgres":
                postgres_query = " | ".join(f"'{word}':*" for word in re.findall(r"[\w-]+", query, flags=re.UNICODE)[:20])
                rows = connection.execute(
                    f"""SELECT m.*, ts_rank_cd(to_tsvector('simple',coalesce(title,'') || ' ' || coalesce(body,'') || ' ' || coalesce(tags,'')),to_tsquery('simple',?)) AS rank
                       FROM memories m WHERE m.project_id=? AND m.deleted_at IS NULL AND {status_clause}
                       AND to_tsvector('simple',coalesce(title,'') || ' ' || coalesce(body,'') || ' ' || coalesce(tags,'')) @@ to_tsquery('simple',?)
                       ORDER BY rank DESC,m.updated_at DESC LIMIT ?""",
                    (postgres_query, project_id, *deadlines, postgres_query, limit),
                ).fetchall()
            else:
                rows = connection.execute(
                    f"""SELECT m.*, bm25(memories_fts) AS rank FROM memories_fts
                       JOIN memories m ON m.rowid=memories_fts.rowid
                       WHERE memories_fts MATCH ? AND m.project_id=? AND m.deleted_at IS NULL
                         AND {status_clause}
                       ORDER BY rank, m.updated_at DESC LIMIT ?""",
                    (fts, project_id, *deadlines, limit),
                ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def suggest_memory_subjects(self, project_id: str, data: dict[str, Any], limit: int = 5) -> dict[str, Any]:
        text = " ".join([data["title"], data.get("body", ""), *data.get("tags", [])]).lower()
        terms = set(re.findall(r"[\w-]{3,}", text, flags=re.UNICODE))
        candidates = []
        for item in self.list_memories(project_id, 200):
            if not item.get("subject_key") or item["status"] not in ("active", "confirmed"):
                continue
            candidate_text = " ".join([item["subject_key"], item["title"], item["body"], *item.get("tags", [])]).lower()
            candidate_terms = set(re.findall(r"[\w-]{3,}", candidate_text, flags=re.UNICODE))
            overlap = sorted(terms & candidate_terms)
            score = len(overlap) / max(1, len(terms | candidate_terms))
            title_similarity = difflib.SequenceMatcher(None, data["title"].lower(), item["title"].lower()).ratio()
            score = max(score, title_similarity * 0.8)
            if score >= 0.15:
                candidates.append({"subject_key": item["subject_key"], "memory_id": item["id"], "memory_version": item["version"], "title": item["title"], "status": item["status"], "score": round(score, 4), "reason": f"shared terms: {', '.join(overlap[:5])}" if overlap else "similar title"})
        candidates.sort(key=lambda row: (-row["score"], row["subject_key"]))
        slug = re.sub(r"[^a-z0-9]+", ".", data["title"].lower()).strip(".")[:140] or "untitled"
        return {"candidates": candidates[:max(1, min(limit, 10))], "proposed_subject_key": f"knowledge.{slug}", "authoritative": False}

    def supersede_memory(self, project_id: str, memory_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any] | None:
        """Publish a replacement and retire the previous claim in one transaction."""
        expected_version = data.pop("expected_version")
        reason = data.pop("reason")
        replacement_id, now = _id(), _now()
        with self.db.connect() as connection:
            current = _row(connection.execute(
                "SELECT * FROM memories WHERE id=? AND project_id=? AND deleted_at IS NULL",
                (memory_id, project_id),
            ).fetchone())
            if not current:
                return None
            if current["status"] in ("superseded", "archived"):
                raise ConflictError("memory is not current")
            requested_subject = data.get("subject_key")
            if current.get("subject_key") and requested_subject and requested_subject != current["subject_key"]:
                raise ConflictError("replacement subject_key must match the prior claim")
            subject_key = current.get("subject_key") or requested_subject
            cursor = connection.execute(
                "UPDATE memories SET status='superseded',version=version+1,updated_at=? WHERE id=? AND project_id=? AND version=?",
                (now, memory_id, project_id, expected_version),
            )
            if cursor.rowcount != 1:
                raise ConflictError("stale memory version")
            self._snapshot_memory(connection, memory_id, actor, "superseded")
            self._invalidate_memory_dependents(connection,project_id,memory_id,actor)
            connection.execute(
                """INSERT INTO memories(id,project_id,kind,title,body,status,confidence,source_ref,tags,subject_key,created_by,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (replacement_id, project_id, data["kind"], data["title"], data["body"], data["status"],
                 data["confidence"], data.get("source_ref"), json.dumps(data.get("tags", []), ensure_ascii=False),
                 subject_key, actor, now, now),
            )
            self._set_memory_policy(connection, replacement_id, data)
            self._snapshot_memory(connection, replacement_id, actor, "created_as_replacement")
            edge_id = _id()
            connection.execute(
                "INSERT INTO memory_edges(id,project_id,from_memory_id,to_memory_id,relation) VALUES(?,?,?,?,?)",
                (edge_id, project_id, replacement_id, memory_id, "supersedes"),
            )
            self._activity(connection, project_id, "decision", memory_id, "memory.superseded",
                           {"replacement_id": replacement_id, "reason": reason}, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor,
                        "memory.superseded", "memory", memory_id,
                        {"replacement_id": replacement_id, "reason": reason})
        return self.get_memory(project_id, replacement_id)

    def update_memory(self, project_id: str, memory_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any] | None:
        expected_version = data.pop("expected_version", None)
        fields = {key: value for key, value in data.items() if value is not None}
        if "tags" in fields:
            fields["tags"] = json.dumps(fields["tags"], ensure_ascii=False)
        if 'protected' in fields:
            fields['protected'] = int(fields['protected'])
        with self.db.connect() as connection:
            lock = ' FOR UPDATE' if self.db.backend=='postgres' else ''
            if not lock:
                connection.execute('BEGIN IMMEDIATE')
            current = _row(connection.execute('SELECT * FROM memories WHERE project_id=? AND id=? AND deleted_at IS NULL'+lock,(project_id,memory_id)).fetchone())
            if not current:
                return None
            if expected_version is not None and current['version'] != expected_version:
                raise ConflictError('stale memory version')
            if current['status'] in ('superseded','archived') and any(fields[key]!=current[key] for key in ('status','title','body','subject_key','source_ref') if key in fields):
                raise ConflictError('historical knowledge is terminal')
            governed = current.get('subject_key') and (current['status'] in ('active','confirmed') or connection.execute(
                "SELECT 1 FROM memory_revisions WHERE project_id=? AND memory_id=? AND subject_key IS NOT NULL AND status IN ('active','confirmed') LIMIT 1",(project_id,memory_id)).fetchone())
            if governed and any(fields[key]!=current[key] for key in ('title','body','subject_key','source_ref') if key in fields):
                raise ConflictError('changing a governed claim requires memory_supersede')
            if current['status']=='unverified' and fields.get('status') in ('active','confirmed'):
                raise ConflictError('use evidence-backed memory_maintenance_apply to verify knowledge')
            if fields:
                fields['updated_at'] = _now()
                assignments = ','.join(f'{key}=?' for key in fields)+',version=version+1'
                cursor = connection.execute(f'UPDATE memories SET {assignments} WHERE id=? AND project_id=? AND version=?',(*fields.values(),memory_id,project_id,current['version']))
                if cursor.rowcount != 1:
                    raise ConflictError("stale memory version")
                self._snapshot_memory(connection, memory_id, actor, "updated")
                if fields.get('status') in ('unverified','archived','superseded') or any(key in fields for key in ('title','body','source_ref')):
                    self._invalidate_memory_dependents(connection,project_id,memory_id,actor)
                self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "memory.updated", "memory", memory_id, {"fields": sorted(fields)})
        return self.get_memory(project_id, memory_id)

    def create_edge(self, project_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        if data["from_memory_id"] == data["to_memory_id"]:
            raise ValueError("a memory cannot relate to itself")
        edge_id = _id()
        with self.db.connect() as connection:
            source = _row(connection.execute("SELECT * FROM memories WHERE id=? AND project_id=? AND deleted_at IS NULL", (data["from_memory_id"], project_id)).fetchone())
            target = _row(connection.execute("SELECT * FROM memories WHERE id=? AND project_id=? AND deleted_at IS NULL", (data["to_memory_id"], project_id)).fetchone())
            if not source or not target:
                raise ValueError("both memories must belong to the project")
            if data["relation"] == "supersedes":
                if source["status"] not in ("active", "confirmed"):
                    raise ValueError("a replacement memory must be active or confirmed")
                if target["status"] == "archived":
                    raise ValueError("an archived memory cannot be superseded")
                if target.get("subject_key"):
                    raise ValueError("keyed knowledge must be replaced with memory_supersede")
            connection.execute(
                "INSERT INTO memory_edges(id,project_id,from_memory_id,to_memory_id,relation) VALUES(?,?,?,?,?)",
                (edge_id, project_id, data["from_memory_id"], data["to_memory_id"], data["relation"]),
            )
            if data['relation'] in ('depends_on','supports','resulted_in'):
                dependent = source if data['relation']=='depends_on' else target
                state = effective_state(connection,dependent)
                updated_status = dependent['status'] if state['eligible'] or dependent['status'] in ('archived','superseded') else 'unverified'
                connection.execute('UPDATE memories SET status=?,version=version+1,updated_at=? WHERE id=?',(updated_status,_now(),dependent['id']))
                self._snapshot_memory(connection,dependent['id'],actor,'dependency_added')
            if data["relation"] == "supersedes" and target["status"] != "superseded":
                connection.execute("UPDATE memories SET status='superseded',version=version+1,updated_at=? WHERE id=? AND project_id=?", (_now(), target["id"], project_id))
                self._snapshot_memory(connection, target["id"], actor, "superseded_by_edge")
                self._invalidate_memory_dependents(connection,project_id,target['id'],actor)
                self._activity(connection, project_id, "decision", target["id"], "memory.superseded", {"replacement_id": source["id"], "edge_id": edge_id}, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "memory.edge_created", "memory_edge", edge_id, {"relation": data["relation"]})
            row = connection.execute("SELECT * FROM memory_edges WHERE id=?", (edge_id,)).fetchone()
        result = _row(row)
        assert result
        return result

    def create_resource(self, project_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        resource_id = _id()
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO resources(id,project_id,kind,title,locator,l0_abstract,l1_overview,fingerprint,metadata,created_by)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (resource_id, project_id, data["kind"], data["title"], data["locator"], data["l0_abstract"],
                 data.get("l1_overview", ""), data.get("fingerprint"), json.dumps(data.get("metadata", {}), ensure_ascii=False), actor),
            )
            self._snapshot_resource(connection, resource_id, actor, "created")
            self._activity(connection, project_id, "resource", resource_id, "resource.created", {"title": data["title"], "locator": data["locator"]}, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "resource.created", "resource", resource_id, {"kind": data["kind"], "locator": data["locator"]})
            row = connection.execute("SELECT * FROM resources WHERE id=?", (resource_id,)).fetchone()
        result = _row(row)
        assert result
        return result

    _DOCUMENT_SNAPSHOT_FIELDS = ("kind", "title", "parent_id", "content", "summary", "position", "work_item_id", "status", "aliases", "properties", "source_path", "source_fingerprint")

    DOCUMENT_TEMPLATES = (
        {"key": "overview", "title": "О проекте", "content": "# Назначение\n\n# Границы\n\n# Основные компоненты\n", "properties": {"type": "guide"}},
        {"key": "rules", "title": "Ограничения и правила", "content": "# Обязательные ограничения\n\n# Рабочий порядок\n\n# Проверка\n", "properties": {"type": "guide"}},
        {"key": "decision", "title": "Принятые решения", "content": "# Решение\n\n# Почему принято\n\n# Что обязаны учитывать агенты\n", "properties": {"type": "guide"}},
    )

    @staticmethod
    def _document_path(value: str, root: str = "docs") -> str:
        path = value.replace("\\", "/").strip("/")
        root = root.replace("\\", "/").strip("/")
        if not path or not root or path.startswith(".") or root.startswith(".") or any(part in {"", ".", ".."} for part in path.split("/") + root.split("/")) or not path.lower().endswith(".md"):
            raise ValueError("Markdown path must be a safe repository-relative .md path")
        return path if path == root or path.startswith(root + "/") else f"{root}/{path}"

    @staticmethod
    def _document_fingerprint(content: str) -> str:
        return hashlib.sha256(content.replace("\r\n", "\n").encode("utf-8")).hexdigest()

    @classmethod
    def document_templates(cls) -> list[dict[str, Any]]:
        return [dict(item) for item in cls.DOCUMENT_TEMPLATES]

    def _document_parent(self, connection: Connection, project_id: str, parent_id: str | None, node_id: str | None = None) -> None:
        if not parent_id:
            return
        parent = connection.execute("SELECT id,parent_id,kind FROM document_nodes WHERE id=? AND project_id=? AND status='active'", (parent_id, project_id)).fetchone()
        if not parent or parent["kind"] != "folder":
            raise ValueError("document parent must be an active folder in this project")
        seen = {node_id} if node_id else set()
        cursor = dict(parent)
        while cursor:
            if cursor["id"] in seen:
                raise ValueError("document tree cannot contain a cycle")
            seen.add(cursor["id"])
            if not cursor.get("parent_id"):
                break
            row = connection.execute("SELECT id,parent_id,kind FROM document_nodes WHERE id=? AND project_id=?", (cursor["parent_id"], project_id)).fetchone()
            cursor = dict(row) if row else {}

    def _document_task_id(self, connection: Connection, project_id: str, reference: str | None) -> str | None:
        if not reference:
            return None
        number = reference[5:] if reference.upper().startswith("TASK-") else None
        task = connection.execute(
            "SELECT id FROM tasks WHERE project_id=? AND deleted_at IS NULL AND (id=? OR task_number=?)",
            (project_id, reference, int(number) if number and number.isdigit() else -1),
        ).fetchone()
        if not task:
            raise ValueError("work item not found in this project")
        return task["id"]

    def _snapshot_document(self, connection: Connection, node_id: str, actor: str, reason: str = "") -> None:
        source = _row(connection.execute("SELECT * FROM document_nodes WHERE id=?", (node_id,)).fetchone())
        if not source:
            return
        snapshot = {key: source.get(key) for key in self._DOCUMENT_SNAPSHOT_FIELDS}
        connection.execute(
            """INSERT INTO document_node_revisions(id,project_id,node_id,revision,snapshot,changed_by,change_reason,created_at)
               VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(node_id,revision) DO NOTHING""",
            (_id(), source["project_id"], node_id, source["version"], json.dumps(snapshot, ensure_ascii=False), actor, reason.strip(), source["updated_at"]),
        )

    def create_document_node(self, project_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        from .documentation import validated_properties
        data = dict(data)
        data["properties"] = validated_properties(data.get("properties", {}), stamp=True)
        node_id, now = _id(), _now()
        with self.db.connect() as connection:
            self._check_document_topic(connection, project_id, data["properties"])
            self._document_parent(connection, project_id, data.get("parent_id"))
            task_id = self._document_task_id(connection, project_id, data.get("work_item"))
            connection.execute(
                """INSERT INTO document_nodes(id,project_id,kind,title,parent_id,content,summary,position,work_item_id,aliases,properties,source_path,source_fingerprint,created_by,updated_by,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (node_id, project_id, data["kind"], data["title"].strip(), data.get("parent_id"), data.get("content", ""), data.get("summary", ""), data.get("position", 1000), task_id, json.dumps(data.get("aliases", []), ensure_ascii=False), json.dumps(data.get("properties", {}), ensure_ascii=False), data.get("source_path"), data.get("source_fingerprint"), actor, actor, now, now),
            )
            self._snapshot_document(connection, node_id, actor, "created")
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "document.created", "document", node_id, {"kind": data["kind"], "title": data["title"]})
            row = connection.execute("SELECT * FROM document_nodes WHERE id=?", (node_id,)).fetchone()
        result = _row(row); assert result
        return result

    def _check_document_topic(self, connection, project_id, properties, node_id=None):
        topic = properties.get("doc_topic")
        if not topic:
            return
        # Serialize keyed page creation without a new table or migration.
        if self.db.backend == "postgres":
            connection.execute("SELECT id FROM projects WHERE id=? FOR UPDATE", (project_id,)).fetchone()
        elif not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        rows = connection.execute("SELECT id,properties FROM document_nodes WHERE project_id=? AND status='active'", (project_id,)).fetchall()
        for row in rows:
            if row["id"] != node_id and json.loads(row["properties"] or "{}").get("doc_topic") == topic:
                raise ConflictError("documentation topic already exists; read and update its current page")

    def list_document_nodes(self, project_id: str, include_archived: bool = False) -> list[dict[str, Any]]:
        clause = "" if include_archived else "AND status='active'"
        with self.db.connect() as connection:
            rows = connection.execute(f"SELECT * FROM document_nodes WHERE project_id=? {clause} ORDER BY position,title", (project_id,)).fetchall()
        result = []
        for row in rows:
            item = _row(row); assert item
            item["content_chars"] = len(item.pop("content", ""))
            result.append(item)
        return result

    def get_document_node(self, project_id: str, node_id: str) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            return _row(connection.execute("SELECT * FROM document_nodes WHERE id=? AND project_id=?", (node_id, project_id)).fetchone())

    def document_links(self, project_id: str, node_id: str) -> dict[str, Any] | None:
        pages = [item for item in self.list_document_nodes(project_id) if item["kind"] == "page"]
        current = self.get_document_node(project_id, node_id)
        if not current:
            return None
        full = {page["id"]: self.get_document_node(project_id, page["id"]) for page in pages}
        names: dict[str, str] = {}
        for page in full.values():
            if not page:
                continue
            for name in [page["title"], *page.get("aliases", [])]:
                names[str(name).strip().casefold()] = page["id"]
        def targets(page: dict[str, Any]) -> list[tuple[str, str | None]]:
            result = []
            for raw in re.findall(r"\[\[([^\]]{1,240})\]\]", page.get("content", ""))[:200]:
                label = raw.split("|", 1)[0].split("#", 1)[0].strip()
                result.append((label, names.get(label.casefold())))
            return result
        outgoing = [{"label": label, "node_id": target, "resolved": bool(target)} for label, target in targets(current)]
        backlinks = []
        edges = []
        local_ids = {node_id}
        for page in full.values():
            if not page:
                continue
            for label, target in targets(page):
                if target:
                    edges.append({"from": page["id"], "to": target})
                    if page["id"] == node_id or target == node_id:
                        local_ids.update((page["id"], target))
                if target == node_id and page["id"] != node_id:
                    backlinks.append({"node_id": page["id"], "title": page["title"], "label": label})
        nodes = [{"id": page["id"], "title": page["title"]} for page in full.values() if page and page["id"] in local_ids]
        return {"outgoing": outgoing, "backlinks": backlinks, "unresolved": [x for x in outgoing if not x["resolved"]], "graph": {"nodes": nodes, "edges": [e for e in edges if e["from"] in local_ids and e["to"] in local_ids]}}

    def preview_markdown_import(self, project_id: str, root: str, files: list[dict[str, Any]]) -> dict[str, Any]:
        result = []
        with self.db.connect() as connection:
            for item in files:
                path = self._document_path(item["path"], root)
                fingerprint = item.get("fingerprint") or self._document_fingerprint(item["content"])
                row = _row(connection.execute("SELECT * FROM document_nodes WHERE project_id=? AND source_path=?", (project_id, path)).fetchone())
                if not row:
                    action = "create"
                elif row.get("source_fingerprint") == fingerprint:
                    action = "unchanged"
                elif row.get("source_fingerprint") and row.get("source_fingerprint") != self._document_fingerprint(row.get("content", "")):
                    action = "conflict"
                else:
                    action = "update"
                result.append({"path": path, "action": action, "node_id": row.get("id") if row else None, "expected_version": row.get("version") if row else None, "fingerprint": fingerprint})
        return {"root": root, "items": result, "safe_to_apply": all(x["action"] != "conflict" for x in result)}

    def import_markdown(self, project_id: str, actor: str, root: str, files: list[dict[str, Any]], apply_paths: list[str]) -> dict[str, Any]:
        preview = self.preview_markdown_import(project_id, root, files)
        selected = {self._document_path(path, root) for path in apply_paths} if apply_paths else {x["path"] for x in preview["items"] if x["action"] in {"create", "update"}}
        by_path = {self._document_path(item["path"], root): item for item in files}
        applied = []
        for change in preview["items"]:
            if change["path"] not in selected or change["action"] in {"unchanged", "conflict"}:
                continue
            item = by_path[change["path"]]
            data = {"content": item["content"], "source_path": change["path"], "source_fingerprint": change["fingerprint"]}
            if change["action"] == "create":
                title = change["path"].rsplit("/", 1)[-1][:-3].replace("-", " ").replace("_", " ").strip()
                applied.append(self.create_document_node(project_id, actor, {"kind": "page", "title": title or "Untitled", **data}))
            else:
                applied.append(self.update_document_node(project_id, change["node_id"], actor, {**data, "expected_version": change["expected_version"], "change_reason": "repository Markdown import"}))
        return {"preview": preview, "applied": [item for item in applied if item]}

    def export_markdown(self, project_id: str, root: str = "docs") -> dict[str, Any]:
        files = []
        for item in self.list_document_nodes(project_id):
            if item["kind"] != "page":
                continue
            page = self.get_document_node(project_id, item["id"])
            if not page:
                continue
            fallback = re.sub(r"[^\w.-]+", "-", page["title"].strip().lower(), flags=re.UNICODE).strip("-") or page["id"]
            path = page.get("source_path") or self._document_path(f"{fallback}.md", root)
            files.append({"path": path, "content": page["content"], "fingerprint": self._document_fingerprint(page["content"]), "version": page["version"]})
        return {"root": root, "files": files}

    def search_document_nodes(self, project_id: str, query: str, limit: int = 20) -> list[dict[str, Any]]:
        terms = [word.lower() for word in re.findall(r"\w+", query, flags=re.UNICODE)[:20]]
        if not terms:
            return [node for node in self.list_document_nodes(project_id) if node["kind"] == "page"][:limit]
        haystack = "lower(title || ' ' || summary || ' ' || content)"
        matches = " OR ".join(f"{haystack} LIKE ?" for _ in terms)
        with self.db.connect() as connection:
            rows = connection.execute(
                f"""SELECT * FROM document_nodes WHERE project_id=? AND kind='page' AND status='active'
                   AND ({matches}) ORDER BY updated_at DESC LIMIT ?""",
                (project_id, *(f"%{term}%" for term in terms), max(1, min(limit, 50))),
            ).fetchall()
        result = [_row(row) for row in rows]  # type: ignore[misc]
        for item in result:
            item["content"] = self._context_text(item.get("content"), 1_200)
        return result

    def update_document_node(self, project_id: str, node_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any] | None:
        from .documentation import validated_properties
        current = self.get_document_node(project_id, node_id)
        if not current:
            return None
        expected, reason = data.pop("expected_version"), data.pop("change_reason", "")
        fields = {key: value for key, value in data.items() if value is not None or key in {"parent_id", "work_item", "source_path"}}
        if "properties" in fields or ("content" in fields and fields["content"] != current["content"]):
            previous = current.get("properties", {})
            fields["properties"] = validated_properties(
                fields.get("properties", previous),
                changed="properties" not in fields and fields.get("content", current["content"]) != current["content"],
                previous=previous, stamp=True,
            )
        with self.db.connect() as connection:
            self._check_document_topic(connection, project_id, fields.get("properties", current.get("properties", {})), node_id)
            if "parent_id" in fields:
                self._document_parent(connection, project_id, fields["parent_id"], node_id)
            if "work_item" in fields:
                fields["work_item_id"] = self._document_task_id(connection, project_id, fields.pop("work_item"))
            for field in ("aliases", "properties"):
                if field in fields:
                    fields[field] = json.dumps(fields[field], ensure_ascii=False)
            if current["kind"] == "folder" and fields.get("content", "").strip():
                raise ValueError("folders cannot contain Markdown content")
            if fields.get("status") == "archived":
                child = connection.execute("SELECT 1 FROM document_nodes WHERE project_id=? AND parent_id=? AND status='active'", (project_id, node_id)).fetchone()
                if child:
                    raise ValueError("archive or move active child nodes first")
            fields.update({"updated_by": actor, "updated_at": _now()})
            assignments = ",".join(f"{key}=?" for key in fields) + ",version=version+1"
            cursor = connection.execute(f"UPDATE document_nodes SET {assignments} WHERE id=? AND project_id=? AND version=?", (*fields.values(), node_id, project_id, expected))
            if cursor.rowcount != 1:
                raise ConflictError("stale document version")
            self._snapshot_document(connection, node_id, actor, reason or "updated")
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "document.updated", "document", node_id, {"fields": sorted(fields), "reason": reason})
        return self.get_document_node(project_id, node_id)

    def list_document_revisions(self, project_id: str, node_id: str, limit: int = 100) -> list[dict[str, Any]] | None:
        if not self.get_document_node(project_id, node_id):
            return None
        with self.db.connect() as connection:
            rows = connection.execute("SELECT * FROM document_node_revisions WHERE project_id=? AND node_id=? ORDER BY revision DESC LIMIT ?", (project_id, node_id, max(1, min(limit, 200)))).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def _snapshot_resource(self, connection: Connection, resource_id: str, actor: str, change_type: str) -> None:
        connection.execute(
            """INSERT INTO resource_revisions(id,project_id,resource_id,revision,kind,title,locator,l0_abstract,l1_overview,status,fingerprint,metadata,changed_by,change_type,created_at)
               SELECT ?,project_id,id,version,kind,title,locator,l0_abstract,l1_overview,status,fingerprint,metadata,?,?,updated_at
               FROM resources WHERE id=?""",
            (_id(), actor, change_type, resource_id),
        )

    def list_resource_revisions(self, project_id: str, resource_id: str, limit: int = 100) -> list[dict[str, Any]] | None:
        with self.db.connect() as connection:
            exists = connection.execute("SELECT 1 FROM resources WHERE id=? AND project_id=?", (resource_id, project_id)).fetchone()
            if not exists:
                return None
            rows = connection.execute(
                "SELECT * FROM resource_revisions WHERE resource_id=? AND project_id=? ORDER BY revision DESC LIMIT ?",
                (resource_id, project_id, max(1, min(limit, 200))),
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def list_resources(self, project_id: str, query: str | None = None, limit: int = 100, include_archived: bool = False) -> list[dict[str, Any]]:
        clauses, params = ["project_id=?", "deleted_at IS NULL"], [project_id]
        relevance_sql = ""
        if not include_archived:
            clauses.append("status<>'archived'")
        if query:
            terms = [word.lower() for word in re.findall(r"[\w-]+", query, flags=re.UNICODE)[:20]]
            if terms:
                searchable = "lower(title || ' ' || l0_abstract || ' ' || l1_overview)"
                clauses.append("(" + " OR ".join(f"{searchable} LIKE ?" for _ in terms) + ")")
                params.extend(f"%{term}%" for term in terms)
                relevance_sql = "(" + " + ".join(f"CASE WHEN {searchable} LIKE ? THEN 1 ELSE 0 END" for _ in terms) + ") DESC,"
                params.extend(f"%{term}%" for term in terms)
        params.append(max(1, min(limit, 200)))
        with self.db.connect() as connection:
            rows = connection.execute(f"SELECT * FROM resources WHERE {' AND '.join(clauses)} ORDER BY {relevance_sql} updated_at DESC,id DESC LIMIT ?", tuple(params)).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def update_resource(self, project_id: str, resource_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any] | None:
        expected_version = data.pop("expected_version", None)
        fields = {key: value for key, value in data.items() if value is not None}
        if "metadata" in fields:
            fields["metadata"] = json.dumps(fields["metadata"], ensure_ascii=False)
        if not fields:
            with self.db.connect() as connection:
                return _row(connection.execute("SELECT * FROM resources WHERE id=? AND project_id=?", (resource_id, project_id)).fetchone())
        with self.db.connect() as connection:
            lock = ' FOR UPDATE' if self.db.backend=='postgres' else ''
            if not lock:
                connection.execute('BEGIN IMMEDIATE')
            current_row = connection.execute("SELECT * FROM resources WHERE id=? AND project_id=?"+lock, (resource_id, project_id)).fetchone()
            current = _row(current_row)
            if not current:
                return None
            fingerprint_changed = bool("fingerprint" in fields and fields["fingerprint"] != current.get("fingerprint"))
            if fingerprint_changed:
                fields["status"] = "stale"
            fields["updated_at"] = _now()
            assignments = ",".join(f"{key}=?" for key in fields) + ",version=version+1"
            params = (*fields.values(), resource_id, project_id)
            clause = ""
            if expected_version is not None:
                clause, params = " AND version=?", (*params, expected_version)
            cursor = connection.execute(f"UPDATE resources SET {assignments} WHERE id=? AND project_id=?{clause}", params)
            if cursor.rowcount != 1:
                exists = connection.execute("SELECT 1 FROM resources WHERE id=? AND project_id=?", (resource_id, project_id)).fetchone()
                if exists:
                    raise ConflictError("stale resource version")
                return None
            self._snapshot_resource(connection, resource_id, actor, "fingerprint_changed" if fingerprint_changed else "updated")
            stale_memories: list[str] = []
            if fingerprint_changed or fields.get('status') in ('archived','stale'):
                source_expr = "properties::json->>'doc_source'" if self.db.backend == "postgres" else "json_extract(properties, '$.doc_source')"
                lock = " FOR UPDATE" if self.db.backend == "postgres" else ""
                root = source_root(current['locator'])
                pages = connection.execute(f"SELECT id,properties FROM document_nodes WHERE project_id=? AND status='active' AND ({source_expr}=? OR substr({source_expr},1,length(?)+1)=?)" + lock, (project_id, root,root,root+'#')).fetchall()
                for page in pages:
                    props = json.loads(page["properties"] or "{}")
                    if props.get("doc_state") != "verified":
                        continue
                    props["doc_state"] = "review"
                    props.pop("doc_verified_at", None)
                    connection.execute("UPDATE document_nodes SET properties=?,version=version+1,updated_at=?,updated_by=? WHERE id=? AND project_id=?", (json.dumps(props, ensure_ascii=False), fields["updated_at"], actor, page["id"], project_id))
                    self._snapshot_document(connection, page["id"], actor, "source fingerprint changed; re-verification required")
                linked = connection.execute(
                    "SELECT id FROM memories WHERE project_id=? AND (source_ref=? OR substr(source_ref,1,length(?)+1)=?) AND deleted_at IS NULL AND status NOT IN ('archived','superseded','unverified')",
                    (project_id, root,root,root+'#'),
                ).fetchall()
                for linked_row in linked:
                    linked_id = linked_row["id"]
                    connection.execute("UPDATE memories SET status='unverified',version=version+1,updated_at=? WHERE id=? AND project_id=?", (_now(), linked_id, project_id))
                    self._snapshot_memory(connection, linked_id, actor, "source_fingerprint_changed", resource_id)
                    self._invalidate_memory_dependents(connection,project_id,linked_id,actor)
                    stale_memories.append(linked_id)
                self._activity(connection, project_id, "resource", resource_id, "resource.fingerprint_changed", {"linked_memories_marked_unverified": len(stale_memories)}, actor)
            self._activity(connection, project_id, "resource", resource_id, "resource.updated", {"fields": sorted(fields)}, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "resource.updated", "resource", resource_id, {"fields": sorted(fields), "fingerprint_changed": fingerprint_changed, "linked_memories_marked_unverified": len(stale_memories)})
            row = connection.execute("SELECT * FROM resources WHERE id=?", (resource_id,)).fetchone()
        return _row(row)

    def list_due_resource_freshness(self, project_id: str, limit: int = 50) -> list[dict[str, Any]]:
        now = datetime.now(timezone.utc)
        due = []
        for resource in self.list_resources(project_id, limit=200):
            metadata = resource.get("metadata") or {}
            next_check = _instant(str(metadata.get("freshness_next_check_at") or ""))
            if metadata.get("freshness_interval_hours") and (next_check is None or next_check <= now):
                due.append({"id": resource["id"], "title": resource["title"], "kind": resource["kind"], "locator": resource["locator"], "fingerprint": resource.get("fingerprint"), "status": resource["status"], "version": resource["version"], "next_check_at": metadata.get("freshness_next_check_at"), "check_interval_hours": metadata["freshness_interval_hours"]})
        return due[:max(1, min(limit, 100))]

    def observe_resource_freshness(self, project_id: str, resource_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any] | None:
        current = next((item for item in self.list_resources(project_id, limit=200, include_archived=True) if item["id"] == resource_id), None)
        if not current:
            return None
        metadata = dict(current.get("metadata") or {})
        interval = data.get("check_interval_hours") or int(metadata.get("freshness_interval_hours") or 168)
        now = datetime.now(timezone.utc)
        metadata.update({"freshness_interval_hours": interval, "freshness_last_checked_at": now.isoformat().replace("+00:00", "Z"), "freshness_next_check_at": (now + timedelta(hours=interval)).isoformat().replace("+00:00", "Z")})
        return self.update_resource(project_id, resource_id, actor, {"fingerprint": data["fingerprint"], "metadata": metadata, "status": "active", "expected_version": data["expected_version"]})

    def attention_inbox(self, project_id: str, principal_refs: list[str], limit: int = 50) -> dict[str, Any]:
        """Return a bounded attention projection over existing governed state."""
        now = datetime.now(timezone.utc)
        refs = {str(value) for value in principal_refs if value}
        tasks = self.list_tasks(project_id, limit=500)
        requests = self.list_coordination_requests(project_id, list(refs), limit=200)
        memories = self.list_memories(project_id, limit=200)
        open_statuses = {"backlog", "ready", "in_progress", "blocked"}
        is_note = lambda item: "quick-note" in (item.get("labels") or [])
        quick_notes = [item for item in tasks if item["status"] in open_statuses and is_note(item)]
        assigned = [item for item in tasks if item["status"] in open_statuses and item.get("assignee_ref") in refs and not is_note(item)]
        overdue = [item for item in tasks if item["status"] in open_statuses and item.get("due_at") and (_instant(item["due_at"]) or now) < now and item.get("assignee_ref") not in refs and not is_note(item)]
        incoming = [item for item in requests if item.get("to_principal") in refs and item["status"] in ("pending", "acknowledged")]
        responses = [item for item in requests if (item.get("from_principal") in refs or item.get("on_behalf_of") in refs) and item["status"] == "answered"]
        review = [item for item in memories if item["status"] == "unverified"]
        bounded = max(1, min(limit, 100))
        due_key = lambda item: (str(item.get("due_at") or item.get("updated_at") or "9999"), str(item.get("id") or ""))
        doing = [item for item in tasks if item["status"] in ("in_progress", "blocked") and not is_note(item)]
        done = [item for item in tasks if item["status"] == "done"]
        doing.sort(key=lambda item: (item["status"] != "in_progress", item.get("priority", 2), str(item.get("updated_at") or "")))
        done.sort(key=lambda item: str(item.get("completed_at") or item.get("updated_at") or ""), reverse=True)
        sections = {
            "incoming_requests": sorted(incoming, key=due_key)[:bounded],
            "responses_received": sorted(responses, key=due_key)[:bounded],
            "quick_notes": sorted(quick_notes, key=due_key)[:bounded],
            "assigned_tasks": sorted(assigned, key=due_key)[:bounded],
            "overdue_tasks": sorted(overdue, key=due_key)[:bounded],
            "knowledge_review": sorted(review, key=lambda item: str(item.get("updated_at") or ""), reverse=True)[:bounded],
            "freshness_due": self.list_due_resource_freshness(project_id, limit=bounded),
        }
        return {
            "generated_at": _now(),
            "count": sum(len(items) for items in sections.values()),
            "sections": sections,
            "work_log": {"doing": doing[:10], "done": done[:10]},
            "limits": {"per_section": bounded, "work_log": 10},
        }

    def list_trash(self, project_id: str, limit: int = 100) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        with self.db.connect() as connection:
            for object_type, table in (("work_item", "tasks"), ("memory", "memories"), ("resource", "resources")):
                selected = connection.execute(
                    f"SELECT id,title,deleted_at,deleted_by,deletion_reason,version FROM {table} WHERE project_id=? AND deleted_at IS NOT NULL ORDER BY deleted_at DESC LIMIT ?",
                    (project_id, max(1, min(limit, 200))),
                ).fetchall()
                for source in selected:
                    item = _row(source)
                    assert item
                    item["object_type"] = object_type
                    rows.append(item)
        rows.sort(key=lambda item: (item["deleted_at"], item["id"]), reverse=True)
        return rows[: max(1, min(limit, 200))]

    def trash_item(self, project_id: str, object_type: str, reference: str, actor: str, reason: str, expected_version: int | None = None) -> dict[str, Any] | None:
        table = {"work_item": "tasks", "memory": "memories", "resource": "resources"}.get(object_type)
        if not table:
            raise ValueError("unsupported trash object type")
        lookup = "(id=? OR task_number=?)" if table == "tasks" else "id=?"
        number = int(reference[5:]) if table == "tasks" and reference.upper().startswith("TASK-") and reference[5:].isdigit() else -1
        params: tuple[Any, ...] = (project_id, reference, number) if table == "tasks" else (project_id, reference)
        with self.db.connect() as connection:
            row = connection.execute(f"SELECT * FROM {table} WHERE project_id=? AND {lookup} AND deleted_at IS NULL", params).fetchone()
        item = _row(row)
        if not item:
            return None
        if object_type == "work_item":
            related = self.list_tasks(project_id)
            if any(candidate.get("parent_id") == item["id"] for candidate in related):
                raise ValueError("move or remove child work items first")
            if any(item["id"] in (candidate.get("dependencies") or []) for candidate in related):
                raise ValueError("remove active dependency references first")
        clause, values = "", (reason.strip(), actor, _now(), _now(), item["id"], project_id)
        if expected_version is not None:
            clause, values = " AND version=?", (*values, expected_version)
        with self.db.connect() as connection:
            cursor = connection.execute(
                f"UPDATE {table} SET deletion_reason=?,deleted_by=?,deleted_at=?,updated_at=?,version=version+1 WHERE id=? AND project_id=? AND deleted_at IS NULL{clause}",
                values,
            )
            if cursor.rowcount != 1:
                raise ConflictError("stale or already removed item")
            if object_type == "work_item":
                self._snapshot_task(connection, item["id"], actor, "trashed", reason)
            elif object_type=='memory':
                self._snapshot_memory(connection,item['id'],actor,'trashed')
                self._invalidate_memory_dependents(connection,project_id,item['id'],actor)
            elif object_type=='resource':
                root=source_root(item['locator'])
                linked=connection.execute("SELECT id FROM memories WHERE project_id=? AND (source_ref=? OR substr(source_ref,1,length(?)+1)=?) AND deleted_at IS NULL AND status IN ('active','confirmed')",(project_id,root,root,root+'#')).fetchall()
                for memory in linked:
                    connection.execute("UPDATE memories SET status='unverified',version=version+1,updated_at=? WHERE id=?",(_now(),memory['id']))
                    self._snapshot_memory(connection,memory['id'],actor,'source_trashed',item['id'])
                    self._invalidate_memory_dependents(connection,project_id,memory['id'],actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, f"{object_type}.trashed", object_type, item["id"], {"reason": reason.strip()})
            result = _row(connection.execute(f"SELECT * FROM {table} WHERE id=? AND project_id=?", (item["id"], project_id)).fetchone())
        return result

    def restore_item(self, project_id: str, object_type: str, item_id: str, actor: str, expected_version: int | None = None) -> dict[str, Any] | None:
        table = {"work_item": "tasks", "memory": "memories", "resource": "resources"}.get(object_type)
        if not table:
            raise ValueError("unsupported trash object type")
        params: tuple[Any, ...] = (item_id, project_id)
        clause = ""
        if expected_version is not None:
            clause, params = " AND version=?", (*params, expected_version)
        with self.db.connect() as connection:
            cursor = connection.execute(
                f"UPDATE {table} SET deleted_at=NULL,deleted_by=NULL,deletion_reason='',updated_at=?,version=version+1 WHERE id=? AND project_id=? AND deleted_at IS NOT NULL{clause}",
                (_now(), *params),
            )
            if cursor.rowcount != 1:
                exists = connection.execute(f"SELECT 1 FROM {table} WHERE id=? AND project_id=?", (item_id, project_id)).fetchone()
                if exists:
                    raise ConflictError("stale or already restored item")
                return None
            if object_type == "work_item":
                self._snapshot_task(connection, item_id, actor, "restored", "restored from trash")
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, f"{object_type}.restored", object_type, item_id, {})
            result = _row(connection.execute(f"SELECT * FROM {table} WHERE id=? AND project_id=?", (item_id, project_id)).fetchone())
        return result

    def create_task(self, project_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        if data["status"] == "done":
            raise ValueError("create active work first; use work item closeout to complete it")
        task_id = _id()
        parent_ref = data.get("parent")
        parent = self.get_task(project_id, parent_ref) if parent_ref else None
        if parent_ref and not parent:
            raise ValueError("parent work item not found")
        dependencies = []
        for reference in data.get("dependencies", []):
            dependency = self.get_task(project_id, reference)
            if not dependency:
                raise ValueError(f"dependency work item not found: {reference}")
            dependencies.append(dependency["id"])
        related_ids = []
        for reference in data.get("related_tasks", []):
            related = self.get_task(project_id, reference)
            if not related or related["id"] == task_id:
                raise ValueError(f"related work item not found: {reference}")
            related_ids.append(related["id"])
        duplicate = self.get_task(project_id, data["duplicate_of"]) if data.get("duplicate_of") else None
        if data.get("duplicate_of") and not duplicate:
            raise ValueError("duplicate work item not found")
        resource_ids = list(dict.fromkeys(data.get("resource_ids", [])))
        if resource_ids:
            with self.db.connect() as connection:
                placeholders = ",".join("?" for _ in resource_ids)
                found = connection.execute(f"SELECT id FROM resources WHERE project_id=? AND deleted_at IS NULL AND id IN ({placeholders})", (project_id, *resource_ids)).fetchall()
            if {row["id"] for row in found} != set(resource_ids):
                raise ValueError("attached Resource was not found in this project")
        with self.db.connect() as connection:
            if self.db.backend == "postgres":
                connection.execute("SELECT id FROM projects WHERE id=? FOR UPDATE", (project_id,))
            number = connection.execute("SELECT COALESCE(MAX(task_number),0)+1 AS value FROM tasks WHERE project_id=?", (project_id,)).fetchone()["value"]
            position = connection.execute("SELECT COALESCE(MAX(position),0)+1000 AS value FROM tasks WHERE project_id=? AND status=?", (project_id, data["status"])).fetchone()["value"]
            connection.execute(
                """INSERT INTO tasks(id,project_id,task_number,title,description,status,priority,position,next_step,created_by,type,parent_id,acceptance_criteria,dependencies,assignee_ref,watchers,due_at,started_at,completed_at,work_kind,domains,defect,labels,checklist,properties,related_tasks,duplicate_of_id,resource_ids)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (task_id, project_id, number, data["title"], data.get("description", ""), data["status"],
                 data["priority"], position, data.get("next_step", ""), actor, data.get("type", "task"),
                 parent["id"] if parent else None, json.dumps(data.get("acceptance_criteria", []), ensure_ascii=False),
                 json.dumps(dependencies, ensure_ascii=False), data.get("assignee_ref"),
                 json.dumps(data.get("watchers", []), ensure_ascii=False), data.get("due_at"),
                 _now() if data["status"] in ("in_progress", "done") else None,
                 _now() if data["status"] == "done" else None, data.get("work_kind"),
                 json.dumps(data.get("domains", []), ensure_ascii=False), json.dumps(data["defect"], ensure_ascii=False) if data.get("defect") else None,
                 json.dumps(data.get("labels", []), ensure_ascii=False), json.dumps(data.get("checklist", []), ensure_ascii=False),
                 json.dumps(data.get("properties", []), ensure_ascii=False), json.dumps(list(dict.fromkeys(related_ids)), ensure_ascii=False), duplicate["id"] if duplicate else None, json.dumps(resource_ids, ensure_ascii=False)),
            )
            self._event(connection, project_id, task_id, "created", data, actor)
            self._snapshot_task(connection, task_id, actor, "created")
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "task.created", "task", task_id, {"status": data["status"], "priority": data["priority"]})
        result = self.get_task(project_id, task_id)
        assert result
        return result

    def get_task(self, project_id: str, task: str) -> dict[str, Any] | None:
        number = task[5:] if task.upper().startswith("TASK-") else None
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM tasks WHERE project_id=? AND deleted_at IS NULL AND (id=? OR task_number=?)",
                (project_id, task, int(number) if number and number.isdigit() else -1),
            ).fetchone()
        return self._enrich_task(project_id, _row(row))

    def list_tasks(self, project_id: str, status: str | None = None, limit: int = 200, item_type: str | None = None, assignee_ref: str | None = None, parent: str | None = None, exclude_closed: bool = False) -> list[dict[str, Any]]:
        clauses, params = ["project_id=?", "deleted_at IS NULL"], [project_id]
        if exclude_closed:
            clauses.append("status NOT IN ('done','cancelled')")
        if status:
            clauses.append("status=?"); params.append(status)
        if item_type:
            clauses.append("type=?"); params.append(item_type)
        if assignee_ref:
            clauses.append("assignee_ref=?"); params.append(assignee_ref)
        if parent:
            parent_item = self.get_task(project_id, parent)
            if not parent_item:
                raise ValueError("parent work item not found")
            clauses.append("parent_id=?"); params.append(parent_item["id"])
        params.append(max(1, min(limit, 500)))
        ordering = "CASE status WHEN 'in_progress' THEN 0 WHEN 'ready' THEN 1 WHEN 'blocked' THEN 2 ELSE 3 END,priority,updated_at DESC" if exclude_closed else 'status,position,updated_at DESC'
        with self.db.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM tasks WHERE {' AND '.join(clauses)} ORDER BY {ordering} LIMIT ?", tuple(params)
            ).fetchall()
            references = connection.execute(
                "SELECT id,task_number,title,type,status FROM tasks WHERE project_id=? AND deleted_at IS NULL",
                (project_id,),
            ).fetchall()
            resource_rows = connection.execute(
                "SELECT id,kind,title,locator,status,version FROM resources WHERE project_id=? AND deleted_at IS NULL",
                (project_id,),
            ).fetchall()
        reference_by_id = {row["id"]: _row(row) for row in references}
        resource_by_id = {row["id"]: _row(row) for row in resource_rows}
        result: list[dict[str, Any]] = []
        for source in rows:
            task = _row(source)
            assert task
            task["parent"] = reference_by_id.get(task.get("parent_id"))
            task["dependency_items"] = [reference_by_id[item_id] for item_id in (task.get("dependencies") or []) if item_id in reference_by_id]
            task["blocked_by_dependencies"] = any(item["status"] not in ("done", "cancelled") for item in task["dependency_items"])
            task["related_items"] = [reference_by_id[item_id] for item_id in (task.get("related_tasks") or []) if item_id in reference_by_id]
            task["duplicate_of"] = reference_by_id.get(task.get("duplicate_of_id"))
            task["attachments"] = [resource_by_id[item_id] for item_id in (task.get("resource_ids") or []) if item_id in resource_by_id]
            result.append(task)
        return result

    def _enrich_task(self, project_id: str, task: dict[str, Any] | None) -> dict[str, Any] | None:
        if not task:
            return None
        dependency_ids = task.get("dependencies") or []
        with self.db.connect() as connection:
            parent = None
            if task.get("parent_id"):
                parent = connection.execute("SELECT id,task_number,title,type,status FROM tasks WHERE id=? AND project_id=?", (task["parent_id"], project_id)).fetchone()
            dependencies = []
            if dependency_ids:
                placeholders = ",".join("?" for _ in dependency_ids)
                dependencies = connection.execute(
                    f"SELECT id,task_number,title,type,status FROM tasks WHERE project_id=? AND id IN ({placeholders}) ORDER BY task_number",
                    (project_id, *dependency_ids),
                ).fetchall()
            related_ids = task.get("related_tasks") or []
            related = []
            if related_ids:
                placeholders = ",".join("?" for _ in related_ids)
                related = connection.execute(f"SELECT id,task_number,title,type,status FROM tasks WHERE project_id=? AND deleted_at IS NULL AND id IN ({placeholders}) ORDER BY task_number", (project_id, *related_ids)).fetchall()
            duplicate = connection.execute("SELECT id,task_number,title,type,status FROM tasks WHERE project_id=? AND deleted_at IS NULL AND id=?", (project_id, task.get("duplicate_of_id"))).fetchone() if task.get("duplicate_of_id") else None
            resource_ids = task.get("resource_ids") or []
            attachments = []
            if resource_ids:
                placeholders = ",".join("?" for _ in resource_ids)
                attachments = connection.execute(f"SELECT id,kind,title,locator,status,version FROM resources WHERE project_id=? AND deleted_at IS NULL AND id IN ({placeholders}) ORDER BY title", (project_id, *resource_ids)).fetchall()
        task["parent"] = _row(parent)
        task["dependency_items"] = [_row(row) for row in dependencies]
        task["blocked_by_dependencies"] = any(row["status"] not in ("done", "cancelled") for row in task["dependency_items"])
        task["related_items"] = [_row(row) for row in related]
        task["duplicate_of"] = _row(duplicate)
        task["attachments"] = [_row(row) for row in attachments]
        return task

    def flow_projection(self, project_id: str, limit: int = 200) -> dict[str, Any]:
        """Build a bounded, truthful flow projection without treating run time as effort."""
        self.expire_coordination_requests(project_id)
        now = datetime.now(timezone.utc)
        tasks = self.list_tasks(project_id, limit=max(1, min(limit, 500)))
        task_ids = [item["id"] for item in tasks]
        runs_by_task: dict[str, list[dict[str, Any]]] = {item_id: [] for item_id in task_ids}
        requests_by_task: dict[str, list[dict[str, Any]]] = {item_id: [] for item_id in task_ids}
        with self.db.connect() as connection:
            if task_ids:
                placeholders = ",".join("?" for _ in task_ids)
                for row in connection.execute(
                    f"SELECT * FROM runs WHERE project_id=? AND task_id IN ({placeholders}) ORDER BY started_at",
                    (project_id, *task_ids),
                ).fetchall():
                    value = _row(row); assert value
                    runs_by_task[value["task_id"]].append(value)
                for row in connection.execute(
                    f"SELECT * FROM coordination_requests WHERE project_id=? AND work_item_id IN ({placeholders}) ORDER BY created_at",
                    (project_id, *task_ids),
                ).fetchall():
                    value = _row(row); assert value
                    requests_by_task[value["work_item_id"]].append(value)
        items, completed_cycles = [], []
        for task in tasks:
            run_intervals: list[tuple[datetime, datetime]] = []
            run_segments = []
            for run in runs_by_task[task["id"]]:
                start = _instant(run.get("started_at")); end = _instant(run.get("finished_at")) or now
                if not start:
                    continue
                run_intervals.append((start, end))
                lease_expires = _instant(run.get("lease_expires_at"))
                lease_state = "stale" if run["status"] == "running" and (not lease_expires or lease_expires <= now) else ("active" if run["status"] == "running" else "released")
                run_segments.append({"id": run["id"], "harness": run["harness"], "status": run["status"], "lease_state": lease_state, "heartbeat_at": run.get("heartbeat_at"), "lease_expires_at": run.get("lease_expires_at"), "release_reason": run.get("release_reason", ""), "started_at": run["started_at"], "finished_at": run.get("finished_at"), "elapsed_seconds": max(0, int((end - start).total_seconds()))})
            wait_intervals: list[tuple[datetime, datetime]] = []
            waits = []
            for request in requests_by_task[task["id"]]:
                if not request.get("blocking"):
                    continue
                start = _instant(request.get("created_at")); end = _instant(request.get("answered_at") or request.get("cancelled_at") or request.get("decided_at")) or (now if request["status"] in ("pending", "acknowledged") else _instant(request.get("updated_at")))
                if not start or not end:
                    continue
                wait_intervals.append((start, end))
                waits.append({"id": request["id"], "type": request["request_type"], "domain": request.get("domain", "general"), "status": request["status"], "subject": request["subject"], "started_at": request["created_at"], "finished_at": None if request["status"] in ("pending", "acknowledged") else request.get("updated_at"), "elapsed_seconds": max(0, int((end - start).total_seconds()))})
            started, completed = _instant(task.get("started_at")), _instant(task.get("completed_at"))
            calendar = max(0, int(((completed or now) - started).total_seconds())) if started else None
            if completed and calendar is not None:
                completed_cycles.append(calendar)
            items.append({
                "work_item": {key: task.get(key) for key in ("id", "key", "title", "type", "status", "priority", "parent_id", "assignee_ref", "due_at", "started_at", "completed_at", "work_kind", "domains", "defect")},
                "state": "never_started" if not started else ("completed" if completed else "active"),
                "calendar_seconds": calendar,
                "work_item_age_seconds": calendar if started and not completed else None,
                "run_elapsed_seconds": sum(segment["elapsed_seconds"] for segment in run_segments),
                "active_coverage_seconds": _union_seconds(run_intervals),
                "waiting_seconds": _union_seconds(wait_intervals),
                "runs": run_segments,
                "waits": waits,
            })
        seven_days_ago, thirty_days_ago = now - timedelta(days=7), now - timedelta(days=30)
        completed_times = [_instant(item.get("completed_at")) for item in tasks]
        return {
            "generated_at": now.isoformat().replace("+00:00", "Z"),
            "summary": {
                "wip": sum(item["status"] in ("in_progress", "blocked") for item in tasks),
                "never_started": sum(item["state"] == "never_started" for item in items),
                "blocked": sum(item["status"] == "blocked" for item in tasks),
                "throughput_7d": sum(bool(value and value >= seven_days_ago) for value in completed_times),
                "throughput_30d": sum(bool(value and value >= thirty_days_ago) for value in completed_times),
                "median_cycle_seconds": _percentile(completed_cycles, 0.5),
                "p85_cycle_seconds": _percentile(completed_cycles, 0.85),
            },
            "items": items,
        }

    def update_task(self, project_id: str, task: str, actor: str, data: dict[str, Any]) -> dict[str, Any] | None:
        current = self.get_task(project_id, task)
        if not current:
            return None
        expected_version = data.pop("expected_version", None)
        change_reason = data.pop("change_reason", "")
        if data.get("status") == "done":
            raise ValueError("use work item closeout to complete work and preserve its structured artifact")
        parent_supplied = "parent" in data
        parent_ref = data.pop("parent", None)
        fields = {key: value for key, value in data.items() if value is not None}
        for key in ("labels", "checklist", "properties"):
            if key in fields:
                fields[key] = json.dumps(fields[key], ensure_ascii=False)
        if "related_tasks" in fields:
            resolved = []
            for reference in fields["related_tasks"]:
                related = self.get_task(project_id, reference)
                if not related or related["id"] == current["id"]:
                    raise ValueError(f"invalid related work item: {reference}")
                resolved.append(related["id"])
            fields["related_tasks"] = json.dumps(list(dict.fromkeys(resolved)), ensure_ascii=False)
        if "duplicate_of" in data:
            reference = data.pop("duplicate_of")
            fields.pop("duplicate_of", None)
            duplicate = self.get_task(project_id, reference) if reference else None
            if reference and (not duplicate or duplicate["id"] == current["id"]):
                raise ValueError("invalid duplicate work item")
            fields["duplicate_of_id"] = duplicate["id"] if duplicate else None
        if "resource_ids" in fields:
            resource_ids = list(dict.fromkeys(fields["resource_ids"]))
            if resource_ids:
                with self.db.connect() as connection:
                    placeholders = ",".join("?" for _ in resource_ids)
                    found = connection.execute(f"SELECT id FROM resources WHERE project_id=? AND deleted_at IS NULL AND id IN ({placeholders})", (project_id, *resource_ids)).fetchall()
                if {row["id"] for row in found} != set(resource_ids):
                    raise ValueError("attached Resource was not found in this project")
            fields["resource_ids"] = json.dumps(resource_ids, ensure_ascii=False)
        if parent_supplied:
            parent = self.get_task(project_id, parent_ref) if parent_ref else None
            if parent_ref and not parent:
                raise ValueError("parent work item not found")
            ancestor = parent
            seen: set[str] = set()
            while ancestor:
                if ancestor["id"] == current["id"]:
                    raise ValueError("work item hierarchy cannot contain a cycle")
                if ancestor["id"] in seen or not ancestor.get("parent_id"):
                    break
                seen.add(ancestor["id"])
                ancestor = self.get_task(project_id, ancestor["parent_id"])
            fields["parent_id"] = parent["id"] if parent else None
        if "dependencies" in fields:
            resolved = []
            for reference in fields["dependencies"]:
                dependency = self.get_task(project_id, reference)
                if not dependency or dependency["id"] == current["id"]:
                    raise ValueError(f"invalid dependency work item: {reference}")
                resolved.append(dependency["id"])
            fields["dependencies"] = json.dumps(resolved, ensure_ascii=False)
        if "acceptance_criteria" in fields:
            fields["acceptance_criteria"] = json.dumps(fields["acceptance_criteria"], ensure_ascii=False)
        if "watchers" in fields:
            fields["watchers"] = json.dumps(fields["watchers"], ensure_ascii=False)
        if "domains" in fields:
            fields["domains"] = json.dumps(fields["domains"], ensure_ascii=False)
        if "defect" in fields:
            fields["defect"] = json.dumps(fields["defect"], ensure_ascii=False)
        if fields.get("status") in ("in_progress", "done") and not current.get("started_at"):
            fields["started_at"] = _now()
        if fields.get("status") == "done":
            fields["completed_at"] = _now()
        elif "status" in fields and fields["status"] not in ("done", "cancelled"):
            fields["completed_at"] = None
        if fields:
            fields["updated_at"] = _now()
            assignments = ",".join(f"{key}=?" for key in fields) + ",version=version+1"
            with self.db.connect() as connection:
                if expected_version is None:
                    cursor = connection.execute(f"UPDATE tasks SET {assignments} WHERE id=?", (*fields.values(), current["id"]))
                else:
                    cursor = connection.execute(
                        f"UPDATE tasks SET {assignments} WHERE id=? AND version=?",
                        (*fields.values(), current["id"], expected_version),
                    )
                if cursor.rowcount != 1:
                    raise ConflictError("stale task version")
                self._event(connection, project_id, current["id"], "updated", fields, actor)
                self._snapshot_task(connection, current["id"], actor, "updated", change_reason)
                self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "task.updated", "task", current["id"], {"fields": sorted(fields)})
        return self.get_task(project_id, current["id"])

    def closeout_work_item(self, project_id: str, task: str, actor: str, data: dict[str, Any]) -> dict[str, Any] | None:
        current = self.get_task(project_id, task)
        if not current:
            return None
        if current["status"] == "cancelled":
            raise ValueError("cancelled work item cannot be closed out")
        expected_version = data.pop("expected_version", None)
        change_reason = data.pop("change_reason", "")
        now = _now()
        payload = {key: data.get(key, []) for key in ("went_well", "problems", "rejected_options", "decisions", "proposed_lessons", "next_actions")}
        payload.update({"intent": data["intent"], "result": data["result"]})
        with self.db.connect() as connection:
            artifacts = []
            review = data.get("documentation_review")
            if review is not None:
                if self.db.backend != "postgres" and not connection.in_transaction:
                    connection.execute("BEGIN IMMEDIATE")
                reviewed_pages = []
                for ref in review.get("pages", []):
                    lock = " FOR SHARE" if self.db.backend == "postgres" else ""
                    page = connection.execute("SELECT id,version,kind,status,work_item_id FROM document_nodes WHERE id=? AND project_id=?" + lock, (ref["node_id"], project_id)).fetchone()
                    if not page or page["kind"] != "page" or page["status"] != "active":
                        raise ValueError("reviewed documentation page not found in this project")
                    if page["version"] != ref["expected_version"]:
                        raise ConflictError("documentation changed before closeout; review the current revision")
                    if page["work_item_id"] != current["id"]:
                        raise ValueError("reviewed documentation must be linked to this work item")
                    reviewed_pages.append({"node_id": page["id"], "version": page["version"]})
                payload["documentation_review"] = {"status": review["status"], "reason": review["reason"], "pages": reviewed_pages}
            else:
                payload["documentation_review"] = {"status": "not_assessed", "reason": "Legacy client did not assess documentation impact", "pages": []}
            for artifact in data.get("artifacts", []):
                if artifact.get("resource_id"):
                    resource = connection.execute(
                        "SELECT id,kind,title,locator,version FROM resources WHERE id=? AND project_id=? AND deleted_at IS NULL",
                        (artifact["resource_id"], project_id),
                    ).fetchone()
                    if not resource:
                        raise ValueError("artifact Resource was not found in this project")
                    artifacts.append({
                        "resource_id": resource["id"], "resource_version": resource["version"],
                        "kind": resource["kind"], "title": artifact.get("title") or resource["title"],
                        "role": artifact.get("role", "deliverable"), "locator": resource["locator"],
                    })
                else:
                    artifacts.append({"ref": artifact["ref"], "role": artifact.get("role", "deliverable"), "title": artifact.get("title")})
            payload["artifacts"] = artifacts
            encoded = json.dumps(payload, ensure_ascii=False, default=str)
            params: tuple[Any, ...] = (data["result"], now, now, now, current["id"], project_id)
            version_clause = ""
            if expected_version is not None:
                version_clause = " AND version=?"
                params += (expected_version,)
            cursor = connection.execute(
                f"""UPDATE tasks SET status='done',result_summary=?,next_step='',started_at=COALESCE(started_at,?),completed_at=?,updated_at=?,version=version+1
                    WHERE id=? AND project_id=?{version_clause}""",
                params,
            )
            if cursor.rowcount != 1:
                raise ConflictError("stale work item version")
            connection.execute(
                "INSERT INTO task_events(id,task_id,event_type,payload,created_by) VALUES(?,?,?,?,?)",
                (_id(), current["id"], "closed", encoded, actor),
            )
            closeout_activity_id = self._activity(connection, project_id, "work_item", current["id"], "work_item.closeout", payload, actor)
            self._snapshot_task(connection, current["id"], actor, "closed", change_reason)
            proposals = []
            for ordinal, lesson in enumerate(payload["proposed_lessons"], 1):
                proposal_id = _id()
                connection.execute(
                    """INSERT INTO lesson_proposals(id,project_id,work_item_id,source_activity_id,ordinal,body,proposed_by)
                       VALUES(?,?,?,?,?,?,?)""",
                    (proposal_id, project_id, current["id"], closeout_activity_id, ordinal, lesson, actor),
                )
                proposals.append({"id": proposal_id, "body": lesson, "status": "proposed", "source_activity_id": closeout_activity_id})
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "work_item.closed", "work_item", current["id"], {"proposed_lessons": len(payload["proposed_lessons"])})
        result = self.get_task(project_id, current["id"])
        assert result
        return {"work_item": result, "closeout": json.loads(encoded), "lesson_proposals": proposals, "lessons_published": False}

    def list_lesson_proposals(self, project_id: str, status: str | None = "proposed", limit: int = 100) -> list[dict[str, Any]]:
        clauses, params = ["p.project_id=?"], [project_id]
        if status:
            clauses.append("p.status=?"); params.append(status)
        params.append(max(1, min(limit, 200)))
        with self.db.connect() as connection:
            rows = connection.execute(
                f"""SELECT p.*,t.task_number,t.title FROM lesson_proposals p
                      JOIN tasks t ON t.id=p.work_item_id WHERE {' AND '.join(clauses)}
                      ORDER BY p.created_at DESC,p.id DESC LIMIT ?""", tuple(params)
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def review_lesson_proposal(self, project_id: str, proposal_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            proposal = _row(connection.execute("SELECT * FROM lesson_proposals WHERE id=? AND project_id=?", (proposal_id, project_id)).fetchone())
            if not proposal:
                return None
            if proposal["status"] != "proposed":
                raise ConflictError("lesson proposal was already reviewed")
            now, memory_id = _now(), None
            status = "accepted" if data["decision"] == "accept" else "rejected"
            if status == "accepted":
                memory_id = _id()
                title = data.get("title") or "Lesson from work item closeout"
                body = data.get("body") or proposal["body"]
                source_ref = f"activity:{proposal['source_activity_id']}#proposed_lessons/{proposal['ordinal']}"
                connection.execute(
                    """INSERT INTO memories(id,project_id,kind,title,body,status,confidence,source_ref,tags,created_by)
                       VALUES(?,?,?,?,?,'confirmed',1.0,?,?,?)""",
                    (memory_id, project_id, "lesson", title, body, source_ref, json.dumps(["closeout", "reviewed"], ensure_ascii=False), actor),
                )
            cursor = connection.execute(
                """UPDATE lesson_proposals SET status=?,reviewed_by=?,review_note=?,published_memory_id=?,reviewed_at=?
                   WHERE id=? AND project_id=? AND status='proposed'""",
                (status, actor, data.get("review_note", ""), memory_id, now, proposal_id, project_id),
            )
            if cursor.rowcount != 1:
                raise ConflictError("lesson proposal was already reviewed")
            event_type = "lesson.accepted" if status == "accepted" else "lesson.rejected"
            self._activity(connection, project_id, "work_item", proposal["work_item_id"], event_type, {"proposal_id": proposal_id, "published_memory_id": memory_id, "review_note": data.get("review_note", "")}, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, event_type, "lesson_proposal", proposal_id, {"published_memory_id": memory_id})
            row = connection.execute("SELECT * FROM lesson_proposals WHERE id=?", (proposal_id,)).fetchone()
        result = _row(row)
        assert result
        result["published_memory"] = self.get_memory(project_id, memory_id) if memory_id else None
        return result

    def task_events(self, project_id: str, task: str) -> list[dict[str, Any]] | None:
        current = self.get_task(project_id, task)
        if not current:
            return None
        with self.db.connect() as connection:
            rows = connection.execute("SELECT * FROM task_events WHERE task_id=? ORDER BY created_at", (current["id"],)).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def append_activity(self, project_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        object_type, reference = data["object_type"], data["object_ref"]
        if object_type == "project":
            object_id = project_id
        elif object_type == "work_item":
            value = self.get_task(project_id, reference)
            if not value:
                raise ValueError("work item not found")
            object_id = value["id"]
        else:
            table = {"run": "runs", "checkpoint": "checkpoints", "decision": "memories"}.get(object_type)
            if not table:
                raise ValueError("resource activity requires a registered resource")
            with self.db.connect() as connection:
                value = connection.execute(f"SELECT id FROM {table} WHERE id=? AND project_id=?", (reference, project_id)).fetchone()
            if not value:
                raise ValueError(f"{object_type} not found")
            object_id = value["id"]
        activity_id = _id()
        payload = {"body": data["body"], "metadata": data.get("metadata", {})}
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO activities(id,project_id,object_type,object_id,event_type,payload,created_by) VALUES(?,?,?,?,?,?,?)",
                (activity_id, project_id, object_type, object_id, data["event_type"], json.dumps(payload, ensure_ascii=False), actor),
            )
            # A task's operational state and its append-only explanation must not
            # drift apart. Typed blocker events are therefore state transitions,
            # while ordinary comments/progress remain history only.
            if object_type == "work_item" and data["event_type"] in ("blocked", "unblocked"):
                target_status = "blocked" if data["event_type"] == "blocked" else "in_progress"
                current = connection.execute("SELECT status FROM tasks WHERE id=? AND project_id=?", (object_id, project_id)).fetchone()
                if current and current["status"] not in ("done", "cancelled"):
                    connection.execute(
                        "UPDATE tasks SET status=?,started_at=COALESCE(started_at,?),updated_at=?,version=version+1 WHERE id=? AND project_id=?",
                        (target_status, _now(), _now(), object_id, project_id),
                    )
                    self._snapshot_task(connection, object_id, actor, f"activity_{data['event_type']}", data["body"])
            row = connection.execute("SELECT * FROM activities WHERE id=?", (activity_id,)).fetchone()
        result = _row(row)
        assert result
        return result

    def list_activities(self, project_id: str, object_type: str | None = None, object_ref: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        object_id = None
        if object_ref:
            if object_type == "work_item":
                item = self.get_task(project_id, object_ref)
                if not item:
                    raise ValueError("work item not found")
                object_id = item["id"]
            else:
                object_id = project_id if object_type == "project" else object_ref
        clauses, params = ["project_id=?"], [project_id]
        if object_type:
            clauses.append("object_type=?"); params.append(object_type)
        if object_id:
            clauses.append("object_id=?"); params.append(object_id)
        params.append(max(1, min(limit, 200)))
        with self.db.connect() as connection:
            rows = connection.execute(f"SELECT * FROM activities WHERE {' AND '.join(clauses)} ORDER BY created_at DESC,id DESC LIMIT ?", tuple(params)).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def page_activities(self, project_id: str, object_type: str | None, object_ref: str | None, limit: int, before: dict[str, Any] | None = None) -> dict[str, Any]:
        object_id = None
        if object_ref:
            if object_type == "work_item":
                item = self.get_task(project_id, object_ref)
                if not item:
                    raise ValueError("work item not found")
                object_id = item["id"]
            else:
                object_id = project_id if object_type == "project" else object_ref
        clauses, params = ["project_id=?"], [project_id]
        if object_type:
            clauses.append("object_type=?"); params.append(object_type)
        if object_id:
            clauses.append("object_id=?"); params.append(object_id)
        if before:
            clauses.append("(created_at<? OR (created_at=? AND id<?))")
            params.extend([before["created_at"], before["created_at"], before["id"]])
        size = max(1, min(limit, 100)); params.append(size + 1)
        with self.db.connect() as connection:
            rows = connection.execute(f"SELECT * FROM activities WHERE {' AND '.join(clauses)} ORDER BY created_at DESC,id DESC LIMIT ?", tuple(params)).fetchall()
        items = [_row(row) for row in rows[:size]]
        last = items[-1] if items else None
        return {"items": items, "next_position": {"created_at": last["created_at"], "id": last["id"]} if len(rows) > size and last else None}

    def create_coordination_request(self, project_id: str, from_principal: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        on_behalf_of = data.get("on_behalf_of")
        if on_behalf_of and on_behalf_of not in (actor, from_principal):
            raise PermissionError("on_behalf_of must identify the authenticated agent owner")
        recipient = data["to_principal"]
        recipient_is_user = bool(self.get_project(recipient, project_id))
        with self.db.connect() as connection:
            recipient_is_agent = connection.execute(
                """SELECT 1 FROM api_tokens WHERE project_id=? AND revoked_at IS NULL
                   AND (expires_at IS NULL OR expires_at>?) AND (id=? OR subject_ref=?) LIMIT 1""",
                (project_id, _now(), recipient, recipient),
            ).fetchone()
        if not recipient_is_user and not recipient_is_agent:
            raise ValueError("request recipient is not an active principal in this project")
        task_ref = data.pop("task", None)
        task = self.get_task(project_id, task_ref) if task_ref else None
        if task_ref and not task:
            raise ValueError("work item not found")
        request_id, now = _id(), _now()
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO coordination_requests(
                     id,project_id,work_item_id,request_type,from_principal,on_behalf_of,to_principal,
                     subject,context,expected_response,due_at,expires_at,domain,blocking,created_by,updated_by,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (request_id, project_id, task["id"] if task else None, data["request_type"], from_principal,
                 data.get("on_behalf_of"), data["to_principal"], data["subject"], data.get("context", ""),
                 data.get("expected_response", ""), data.get("due_at"), data.get("expires_at"), data.get("domain", "general"),
                 bool(data.get("blocking", True)), actor, actor, now, now),
            )
            self._activity(connection, project_id, "project", project_id, "request.created", {
                "request_id": request_id,
                "request_type": data["request_type"], "subject": data["subject"], "to_principal": data["to_principal"],
                "work_item_id": task["id"] if task else None, "domain": data.get("domain", "general"),
                "blocking": bool(data.get("blocking", True)),
            }, actor)
            if task and data.get("blocking", True) and task["status"] not in ("done", "cancelled"):
                connection.execute(
                    "UPDATE tasks SET status='blocked',next_step=?,updated_at=?,version=version+1 WHERE id=? AND project_id=?",
                    (f"Waiting for request {request_id}", now, task["id"], project_id),
                )
                self._snapshot_task(connection, task["id"], actor, "request_waiting", data["subject"])
                self._activity(connection, project_id, "work_item", task["id"], "request.waiting", {
                    "request_id": request_id, "subject": data["subject"], "to_principal": data["to_principal"],
                }, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "request.created", "request", request_id, {"request_type": data["request_type"], "linked_task": bool(task)})
            row = connection.execute("SELECT * FROM coordination_requests WHERE id=?", (request_id,)).fetchone()
        result = _row(row)
        assert result
        if task:
            result["task_key"] = task["key"]
        return result

    def list_coordination_requests(self, project_id: str, principal_refs: list[str] | None = None, status: str | None = None, task: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        self.expire_coordination_requests(project_id)
        clauses, params = ["r.project_id=?"], [project_id]
        if principal_refs:
            placeholders = ",".join("?" for _ in principal_refs)
            clauses.append(f"(r.to_principal IN ({placeholders}) OR r.from_principal IN ({placeholders}) OR r.on_behalf_of IN ({placeholders}))")
            params.extend(principal_refs * 3)
        if status:
            clauses.append("r.status=?"); params.append(status)
        if task:
            item = self.get_task(project_id, task)
            if not item:
                raise ValueError("work item not found")
            clauses.append("r.work_item_id=?"); params.append(item["id"])
        params.append(max(1, min(limit, 200)))
        with self.db.connect() as connection:
            rows = connection.execute(
                f"""SELECT r.*,CASE WHEN t.task_number IS NULL THEN NULL ELSE 'TASK-' || t.task_number END AS task_key FROM coordination_requests r
                     LEFT JOIN tasks t ON t.id=r.work_item_id
                     WHERE {' AND '.join(clauses)} ORDER BY r.updated_at DESC,r.id DESC LIMIT ?""", tuple(params),
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def expire_coordination_requests(self, project_id: str) -> int:
        now, changed = _now(), 0
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM coordination_requests WHERE project_id=? AND status IN ('pending','acknowledged') AND expires_at IS NOT NULL AND expires_at<=?",
                (project_id, now),
            ).fetchall()
            for row in rows:
                actor = row["created_by"]
                cursor = connection.execute(
                    "UPDATE coordination_requests SET status='expired',updated_by='system:expiry',updated_at=?,version=version+1 WHERE id=? AND project_id=? AND status IN ('pending','acknowledged')",
                    (now, row["id"], project_id),
                )
                if cursor.rowcount != 1:
                    continue
                changed += 1
                self._activity(connection, project_id, "project", project_id, "request.expired", {"request_id": row["id"], "system_transition": True}, actor)
                if row["work_item_id"]:
                    open_other = connection.execute(
                        "SELECT 1 FROM coordination_requests WHERE project_id=? AND work_item_id=? AND id<>? AND blocking AND status IN ('pending','acknowledged') LIMIT 1",
                        (project_id, row["work_item_id"], row["id"]),
                    ).fetchone()
                    if not open_other:
                        connection.execute(
                            "UPDATE tasks SET status='in_progress',next_step='Review expired request and choose another path',updated_at=?,version=version+1 WHERE id=? AND project_id=? AND status='blocked'",
                            (now, row["work_item_id"], project_id),
                        )
                        self._snapshot_task(connection, row["work_item_id"], "system:expiry", "request_expired", str(row["id"]))
                        self._activity(connection, project_id, "work_item", row["work_item_id"], "request.resumed", {"request_id": row["id"], "outcome": "expired", "system_transition": True}, actor)
                self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "request.expired", "request", row["id"], {"system_transition": True})
        return changed

    def transition_coordination_request(self, project_id: str, request_id: str, principal_refs: list[str], actor: str, data: dict[str, Any]) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            row = connection.execute("SELECT * FROM coordination_requests WHERE id=? AND project_id=?", (request_id, project_id)).fetchone()
            current = _row(row)
            if not current:
                return None
            action, expected_version = data["action"], data.get("expected_version")
            recipient = current["to_principal"] in principal_refs
            sender = current["from_principal"] in principal_refs or current.get("on_behalf_of") in principal_refs
            if action in ("acknowledge", "answer") and not recipient:
                raise PermissionError("only the request recipient can perform this action")
            if action in ("resolve", "cancel") and not sender:
                raise PermissionError("only the request sender can perform this action")
            allowed = {
                "acknowledge": ("pending",), "answer": ("pending", "acknowledged"),
                "resolve": ("answered",), "cancel": ("pending", "acknowledged"),
            }
            if current["status"] not in allowed[action]:
                raise ConflictError(f"cannot {action} request in {current['status']} status")
            next_status = {"acknowledge":"acknowledged", "answer":"answered", "resolve":"resolved", "cancel":"cancelled"}[action]
            timestamp_field = {"acknowledge":"acknowledged_at", "answer":"answered_at", "resolve":"resolved_at", "cancel":"cancelled_at"}[action]
            now, response, decision = _now(), data.get("response", ""), data.get("decision")
            if action == "answer" and current["request_type"] not in ("approval", "review") and decision not in (None, "answered"):
                raise ValueError("question and action requests only support the answered decision")
            decided_by = actor if action == "answer" and decision else current.get("decided_by")
            decided_at = now if action == "answer" and decision else current.get("decided_at")
            params: list[Any] = [next_status, response if action == "answer" else current["response"], decision or current.get("decision"), decided_by, decided_at, now, actor, now, request_id, project_id]
            version_clause = ""
            if expected_version is not None:
                version_clause = " AND version=?"; params.append(expected_version)
            cursor = connection.execute(
                f"UPDATE coordination_requests SET status=?,response=?,decision=?,decided_by=?,decided_at=?,{timestamp_field}=?,updated_by=?,updated_at=?,version=version+1 WHERE id=? AND project_id=?{version_clause}", tuple(params),
            )
            if cursor.rowcount != 1:
                raise ConflictError("stale request version")
            self._activity(connection, project_id, "project", project_id, f"request.{next_status}", {"request_id": request_id, "response": response if action == "answer" else "", "decision": decision}, actor)
            if current.get("work_item_id") and current.get("blocking") and action in ("answer", "cancel"):
                open_other = connection.execute(
                    "SELECT 1 FROM coordination_requests WHERE project_id=? AND work_item_id=? AND id<>? AND blocking AND status IN ('pending','acknowledged') LIMIT 1",
                    (project_id, current["work_item_id"], request_id),
                ).fetchone()
                if not open_other:
                    connection.execute(
                        "UPDATE tasks SET status='in_progress',next_step=?,updated_at=?,version=version+1 WHERE id=? AND project_id=? AND status='blocked'",
                        (("Use response from request " + request_id) if action == "answer" else "Resume after cancelled request", now, current["work_item_id"], project_id),
                    )
                    self._snapshot_task(connection, current["work_item_id"], actor, f"request_{action}", request_id)
                    self._activity(connection, project_id, "work_item", current["work_item_id"], "request.resumed", {"request_id": request_id, "outcome": action}, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, f"request.{next_status}", "request", request_id, {})
            updated = connection.execute("SELECT * FROM coordination_requests WHERE id=?", (request_id,)).fetchone()
        result = _row(updated)
        assert result
        return result

    def coordination_request_thread(self, project_id: str, request_id: str, principal_refs: list[str], limit: int = 100) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            row = connection.execute("SELECT * FROM coordination_requests WHERE id=? AND project_id=?", (request_id, project_id)).fetchone()
            request = _row(row)
            if not request:
                return None
            if not any(ref in principal_refs for ref in (request["from_principal"], request.get("on_behalf_of"), request["to_principal"]) if ref):
                raise PermissionError("request is not visible to this principal")
            rows = connection.execute(
                "SELECT * FROM activities WHERE project_id=? AND event_type LIKE ? ORDER BY created_at DESC,id DESC LIMIT 500",
                (project_id, "request.%"),
            ).fetchall()
        events = [value for value in (_row(item) for item in rows) if value and value.get("payload", {}).get("request_id") == request_id]
        lifecycle_order = {"request.resolved": 7, "request.cancelled": 7, "request.expired": 7, "request.resumed": 6, "request.answered": 5, "request.acknowledged": 4, "request.waiting": 3, "request.created": 2}
        events.sort(key=lambda item: (str(item.get("created_at") or ""), lifecycle_order.get(str(item.get("event_type")), 0)), reverse=True)
        return {"request": request, "events": events[:max(1, min(limit, 200))]}

    def create_plan_proposal(self, project_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        changes = data["changes"]
        if len({change["change_id"] for change in changes}) != len(changes):
            raise ValueError("plan change_id values must be unique")
        for change in changes:
            if change["operation"] != "update":
                continue
            task = self.get_task(project_id, change["task"])
            if not task:
                raise ValueError(f"plan target not found: {change['task']}")
            change["task_id"] = task["id"]
            change["task_key"] = task["key"]
        proposal_id, now = _id(), _now()
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO plan_proposals(id,project_id,title,goal,horizon_start,horizon_end,assumptions,changes,created_by,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (proposal_id, project_id, data["title"], data["goal"], data.get("horizon_start"), data.get("horizon_end"),
                 json.dumps(data.get("assumptions", []), ensure_ascii=False), json.dumps(changes, ensure_ascii=False), actor, now, now),
            )
            self._activity(connection, project_id, "project", project_id, "plan.proposed", {"proposal_id": proposal_id, "title": data["title"], "change_count": len(changes)}, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "plan.proposed", "plan_proposal", proposal_id, {"change_count": len(changes)})
            row = connection.execute("SELECT * FROM plan_proposals WHERE id=?", (proposal_id,)).fetchone()
        result = _row(row); assert result
        return result

    def list_plan_proposals(self, project_id: str, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses, params = ["project_id=?"], [project_id]
        if status:
            clauses.append("status=?"); params.append(status)
        params.append(max(1, min(limit, 200)))
        with self.db.connect() as connection:
            rows = connection.execute(f"SELECT * FROM plan_proposals WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC,id DESC LIMIT ?", tuple(params)).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def decide_plan_proposal(self, project_id: str, proposal_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any] | None:
        now = _now()
        with self.db.connect() as connection:
            lock = " FOR UPDATE" if self.db.backend == "postgres" else ""
            raw = connection.execute(f"SELECT * FROM plan_proposals WHERE id=? AND project_id=?{lock}", (proposal_id, project_id)).fetchone()
            proposal = _row(raw)
            if not proposal:
                return None
            if proposal["status"] != "proposed":
                raise ConflictError("plan proposal is already decided")
            if data.get("expected_version") is not None and proposal["version"] != data["expected_version"]:
                raise ConflictError("stale plan proposal version")
            if data["action"] == "reject":
                result = {"note": data.get("note", ""), "applied": [], "conflicts": []}
                connection.execute("UPDATE plan_proposals SET status='rejected',result=?,decided_by=?,decided_at=?,updated_at=?,version=version+1 WHERE id=? AND project_id=?", (json.dumps(result, ensure_ascii=False), actor, now, now, proposal_id, project_id))
                self._activity(connection, project_id, "project", project_id, "plan.rejected", {"proposal_id": proposal_id, "note": data.get("note", "")}, actor)
                self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "plan.rejected", "plan_proposal", proposal_id, {})
                updated = connection.execute("SELECT * FROM plan_proposals WHERE id=?", (proposal_id,)).fetchone()
                value = _row(updated); assert value
                return value

            selected = data.get("selected_change_ids")
            selected_set = set(selected if selected is not None else [change["change_id"] for change in proposal["changes"]])
            known = {change["change_id"] for change in proposal["changes"]}
            if not selected_set or selected_set - known:
                raise ValueError("selected_change_ids must select known proposal changes")
            chosen = [change for change in proposal["changes"] if change["change_id"] in selected_set]
            conflicts = []
            for change in chosen:
                if change["operation"] != "update":
                    continue
                task = connection.execute("SELECT id,task_number,title,version,status FROM tasks WHERE id=? AND project_id=? AND deleted_at IS NULL", (change["task_id"], project_id)).fetchone()
                if not task or task["version"] != change["base_version"]:
                    conflicts.append({"change_id": change["change_id"], "task": change.get("task_key") or change.get("task"), "expected_version": change["base_version"], "actual_version": task["version"] if task else None})
            if conflicts:
                result = {"note": data.get("note", ""), "applied": [], "conflicts": conflicts}
                connection.execute("UPDATE plan_proposals SET status='conflicted',selected_change_ids=?,result=?,decided_by=?,decided_at=?,updated_at=?,version=version+1 WHERE id=? AND project_id=?", (json.dumps(sorted(selected_set)), json.dumps(result, ensure_ascii=False), actor, now, now, proposal_id, project_id))
                self._activity(connection, project_id, "project", project_id, "plan.conflicted", {"proposal_id": proposal_id, "conflicts": conflicts}, actor)
                updated = connection.execute("SELECT * FROM plan_proposals WHERE id=?", (proposal_id,)).fetchone()
                value = _row(updated); assert value
                return value

            applied = []
            for change in chosen:
                fields = dict(change["fields"])
                if fields.get("status") == "done":
                    raise ValueError("plan proposals cannot bypass structured closeout")
                if change["operation"] == "create":
                    title = str(fields.pop("title", "")).strip()
                    if not title:
                        raise ValueError("create plan change requires title")
                    status_value = fields.pop("status", "backlog")
                    parent_ref = fields.pop("parent", None)
                    parent = self.get_task(project_id, parent_ref) if parent_ref else None
                    if parent_ref and not parent:
                        raise ValueError("plan parent work item not found")
                    dependency_ids = []
                    for ref in fields.pop("dependencies", []):
                        dependency = self.get_task(project_id, ref)
                        if not dependency:
                            raise ValueError(f"plan dependency not found: {ref}")
                        dependency_ids.append(dependency["id"])
                    number = connection.execute("SELECT COALESCE(MAX(task_number),0)+1 AS value FROM tasks WHERE project_id=?", (project_id,)).fetchone()["value"]
                    position = fields.pop("position", None) or connection.execute("SELECT COALESCE(MAX(position),0)+1000 AS value FROM tasks WHERE project_id=? AND status=?", (project_id, status_value)).fetchone()["value"]
                    task_id = _id()
                    connection.execute(
                        """INSERT INTO tasks(id,project_id,task_number,title,description,status,priority,position,next_step,created_by,type,parent_id,acceptance_criteria,dependencies,assignee_ref,watchers,due_at,started_at,work_kind,domains,defect)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (task_id, project_id, number, title, fields.pop("description", ""), status_value, fields.pop("priority", 2), position,
                         fields.pop("next_step", ""), actor, fields.pop("type", "task"), parent["id"] if parent else None,
                         json.dumps(fields.pop("acceptance_criteria", []), ensure_ascii=False), json.dumps(dependency_ids, ensure_ascii=False),
                         fields.pop("assignee_ref", None), json.dumps(fields.pop("watchers", []), ensure_ascii=False), fields.pop("due_at", None),
                         now if status_value == "in_progress" else None, fields.pop("work_kind", None), json.dumps(fields.pop("domains", []), ensure_ascii=False),
                         json.dumps(fields.pop("defect"), ensure_ascii=False) if fields.get("defect") else None),
                    )
                    self._snapshot_task(connection, task_id, actor, "plan_applied", proposal_id)
                    self._event(connection, project_id, task_id, "plan_applied", {"proposal_id": proposal_id, "change_id": change["change_id"], "operation": "create"}, actor)
                    self._activity(connection, project_id, "work_item", task_id, "plan.applied_change", {"proposal_id": proposal_id, "change_id": change["change_id"], "operation": "create", "rationale": change["rationale"]}, actor)
                    applied.append({"change_id": change["change_id"], "task": f"TASK-{number}", "operation": "create"})
                else:
                    task_id = change["task_id"]
                    if "parent" in fields:
                        parent_ref = fields.pop("parent")
                        parent = self.get_task(project_id, parent_ref) if parent_ref else None
                        if parent_ref and not parent:
                            raise ValueError("plan parent work item not found")
                        fields["parent_id"] = parent["id"] if parent else None
                    if "dependencies" in fields:
                        resolved = []
                        for ref in fields["dependencies"]:
                            dependency = self.get_task(project_id, ref)
                            if not dependency or dependency["id"] == task_id:
                                raise ValueError(f"invalid plan dependency: {ref}")
                            resolved.append(dependency["id"])
                        fields["dependencies"] = json.dumps(resolved, ensure_ascii=False)
                    for key in ("acceptance_criteria", "watchers", "domains", "defect"):
                        if key in fields:
                            fields[key] = json.dumps(fields[key], ensure_ascii=False)
                    if fields.get("status") == "in_progress":
                        current_started = connection.execute("SELECT started_at FROM tasks WHERE id=?", (task_id,)).fetchone()["started_at"]
                        if not current_started:
                            fields["started_at"] = now
                    fields["updated_at"] = now
                    assignments = ",".join(f"{key}=?" for key in fields) + ",version=version+1"
                    cursor = connection.execute(f"UPDATE tasks SET {assignments} WHERE id=? AND project_id=? AND version=?", (*fields.values(), task_id, project_id, change["base_version"]))
                    if cursor.rowcount != 1:
                        raise ConflictError("plan target changed during apply")
                    self._snapshot_task(connection, task_id, actor, "plan_applied", proposal_id)
                    self._event(connection, project_id, task_id, "plan_applied", {"proposal_id": proposal_id, "change_id": change["change_id"], "operation": "update"}, actor)
                    self._activity(connection, project_id, "work_item", task_id, "plan.applied_change", {"proposal_id": proposal_id, "change_id": change["change_id"], "operation": "update", "rationale": change["rationale"]}, actor)
                    applied.append({"change_id": change["change_id"], "task": change.get("task_key") or change.get("task"), "operation": "update"})
            result = {"note": data.get("note", ""), "applied": applied, "conflicts": []}
            final_status = "applied" if selected_set == known else "partially_applied"
            connection.execute("UPDATE plan_proposals SET status=?,selected_change_ids=?,result=?,decided_by=?,decided_at=?,updated_at=?,version=version+1 WHERE id=? AND project_id=?", (final_status, json.dumps(sorted(selected_set)), json.dumps(result, ensure_ascii=False), actor, now, now, proposal_id, project_id))
            self._activity(connection, project_id, "project", project_id, f"plan.{final_status}", {"proposal_id": proposal_id, "applied": applied, "note": data.get("note", "")}, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, f"plan.{final_status}", "plan_proposal", proposal_id, {"applied_count": len(applied)})
            updated = connection.execute("SELECT * FROM plan_proposals WHERE id=?", (proposal_id,)).fetchone()
        value = _row(updated); assert value
        return value

    def context(self, project_id: str, query: str, memory_limit: int, task_limit: int) -> dict[str, Any]:
        memory_limit = max(1, min(memory_limit, 30))
        task_limit = max(1, min(task_limit, 30))
        memories = self.search_memories(project_id, query, memory_limit, for_context=True)
        terms = [word.lower() for word in re.findall(r"[\w-]+", query, flags=re.UNICODE)]
        tasks = self.list_tasks(project_id)
        ranked = sorted(
            tasks,
            key=lambda task: sum(term in f"{task['title']} {task['description']} {task['progress_summary']} {task['next_step']}".lower() for term in terms),
            reverse=True,
        )
        active = [task for task in ranked if task["status"] not in ("done", "cancelled")][:task_limit]
        return bounded_context({"query": query[:500], "memories": memories, "tasks": active})

    def _run_writer(self, connection: Connection, project_id: str, principal_id: str, actor: str) -> str:
        """Resolve a currently authenticated token to its exact enrolled device.

        Subject labels and shared human ownership never confer Run ownership.
        Existing token-owned Runs retain their exact identity; only new Runs use
        the stable device reference, without rewriting historical provenance.
        """
        device = connection.execute(
            """SELECT d.id FROM agent_devices d JOIN api_tokens t ON t.id=d.access_token_id
               WHERE t.id=? AND t.user_id=? AND t.project_id=? AND t.revoked_at IS NULL
                 AND (t.expires_at IS NULL OR t.expires_at>?) AND d.revoked_at IS NULL
                 AND d.user_id=t.user_id AND d.project_id=t.project_id""",
            (principal_id, actor, project_id, _now()),
        ).fetchone()
        return f"device:{device['id']}" if device else principal_id

    def start_run(self, project_id: str, principal_id: str, actor: str, harness: str, task: str | None, metadata: dict[str, Any], lease_seconds: int = 7200) -> dict[str, Any]:
        task_row = self.get_task(project_id, task) if task else None
        if task and not task_row:
            raise ValueError("task not found")
        if task_row and task_row["status"] in ("done", "cancelled"):
            raise ValueError("a run cannot start on a closed work item")
        if task_row and task_row.get("blocked_by_dependencies"):
            raise ValueError("work item has unfinished dependencies")
        run_id = _id()
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat().replace("+00:00", "Z")
        lease_expires = (now_dt + timedelta(seconds=lease_seconds)).isoformat().replace("+00:00", "Z")
        with self.db.connect() as connection:
            principal_id = self._run_writer(connection, project_id, principal_id, actor)
            if task_row:
                if self.db.backend == "postgres":
                    connection.execute("SELECT id FROM tasks WHERE id=? AND project_id=? FOR UPDATE", (task_row["id"], project_id)).fetchone()
                else:
                    connection.execute("UPDATE tasks SET updated_at=updated_at WHERE id=? AND project_id=?", (task_row["id"], project_id))
                stale = connection.execute(
                    "SELECT id FROM runs WHERE project_id=? AND task_id=? AND status='running' AND (lease_expires_at IS NULL OR lease_expires_at<=?)",
                    (project_id, task_row["id"], now),
                ).fetchall()
                for previous in stale:
                    connection.execute("UPDATE runs SET status='failed',finished_at=?,release_reason='lease_expired' WHERE id=? AND project_id=? AND status='running'", (now, previous["id"], project_id))
                    self._activity(connection, project_id, "run", previous["id"], "run.lease_expired", {"task_id": task_row["id"]}, actor)
                    self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "run.lease_expired", "run", previous["id"], {"task_id": task_row["id"]})
                active = connection.execute(
                    "SELECT id,principal_id,harness,heartbeat_at,lease_expires_at FROM runs WHERE project_id=? AND task_id=? AND status='running' AND lease_expires_at>? LIMIT 1",
                    (project_id, task_row["id"], now),
                ).fetchone()
                if active:
                    raise ConflictError(f"work item already leased by run {active['id']} until {active['lease_expires_at']}")
            connection.execute(
                "INSERT INTO runs(id,project_id,task_id,principal_id,harness,metadata,heartbeat_at,lease_expires_at) VALUES(?,?,?,?,?,?,?,?)",
                (run_id, project_id, task_row["id"] if task_row else None, principal_id, harness, json.dumps(metadata, ensure_ascii=False), now, lease_expires),
            )
            if task_row and task_row["status"] in ("backlog", "ready", "blocked"):
                connection.execute(
                    "UPDATE tasks SET status='in_progress',started_at=COALESCE(started_at,?),updated_at=?,version=version+1 WHERE id=? AND project_id=?",
                    (_now(), _now(), task_row["id"], project_id),
                )
                self._snapshot_task(connection, task_row["id"], actor, "run_started", run_id)
                self._event(connection, project_id, task_row["id"], "run_started", {"run_id": run_id, "harness": harness}, actor)
            self._activity(connection, project_id, "run", run_id, "run.started", {"harness": harness, "task_id": task_row["id"] if task_row else None}, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "run.started", "run", run_id, {"harness": harness, "task_id": task_row["id"] if task_row else None})
            row = connection.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        result = _row(row)
        assert result
        return result

    def heartbeat_run(self, project_id: str, run_id: str, principal_id: str, actor: str, lease_seconds: int = 7200) -> dict[str, Any] | None:
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat().replace("+00:00", "Z")
        lease_expires = (now_dt + timedelta(seconds=lease_seconds)).isoformat().replace("+00:00", "Z")
        with self.db.connect() as connection:
            if self.db.backend != 'postgres':
                connection.execute('UPDATE runs SET heartbeat_at=heartbeat_at WHERE id=? AND project_id=?', (run_id, project_id))
            suffix = ' FOR UPDATE' if self.db.backend == 'postgres' else ''
            current = connection.execute("SELECT * FROM runs WHERE id=? AND project_id=?" + suffix, (run_id, project_id)).fetchone()
            if not current:
                return None
            if current["principal_id"] not in {principal_id, self._run_writer(connection, project_id, principal_id, actor)}:
                raise PermissionError("only the run owner may renew its lease")
            if current["status"] != "running" or not current["lease_expires_at"] or current["lease_expires_at"] <= now:
                if current["status"] == "running":
                    connection.execute("UPDATE runs SET status='failed',finished_at=?,release_reason='lease_expired' WHERE id=?", (now, run_id))
                    self._activity(connection, project_id, "run", run_id, "run.lease_expired", {}, actor)
                raise ConflictError("run lease has expired; start a new run")
            connection.execute("UPDATE runs SET heartbeat_at=?,lease_expires_at=? WHERE id=? AND project_id=? AND status='running'", (now, lease_expires, run_id, project_id))
            self._activity(connection, project_id, "run", run_id, "run.heartbeat", {"lease_expires_at": lease_expires}, actor)
            row = connection.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return _row(row)

    def finish_run(self, project_id: str, run_id: str, principal_id: str, actor: str, status: str) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            current = connection.execute("SELECT principal_id FROM runs WHERE id=? AND project_id=?", (run_id, project_id)).fetchone()
            if current and current["principal_id"] not in {principal_id, self._run_writer(connection, project_id, principal_id, actor)}:
                raise PermissionError("only the run owner may finish it")
            cursor = connection.execute(
                "UPDATE runs SET status=?,finished_at=?,release_reason=? WHERE id=? AND project_id=? AND status='running'",
                (status, _now(), "normal_finish", run_id, project_id),
            )
            if cursor.rowcount != 1:
                return None
            self._activity(connection, project_id, "run", run_id, "run.finished", {"status": status}, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "run.finished", "run", run_id, {"status": status})
            row = connection.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return _row(row)

    def release_run(self, project_id: str, run_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        """Control-plane cancellation, never impersonating the original writer."""
        task = self.get_task(project_id, data['task'])
        if not task:
            raise ValueError('task not found')
        if data.get('confirm_stopped') is not True:
            raise ValueError('confirm the old worker has stopped')
        with self.db.connect() as connection:
            if self.db.backend == 'postgres':
                connection.execute('SELECT id FROM tasks WHERE id=? AND project_id=? FOR UPDATE', (task['id'], project_id)).fetchone()
            else:
                connection.execute('UPDATE tasks SET updated_at=updated_at WHERE id=? AND project_id=?', (task['id'], project_id))
            suffix = ' FOR UPDATE' if self.db.backend == 'postgres' else ''
            current = connection.execute('SELECT * FROM runs WHERE id=? AND project_id=? AND task_id=?' + suffix, (run_id, project_id, task['id'])).fetchone()
            if not current:
                raise ValueError('run not found for this task')
            if current['status'] != 'running' or current['heartbeat_at'] != data['expected_heartbeat_at']:
                raise ConflictError('run changed; reload and confirm again')
            connection.execute("UPDATE runs SET status='cancelled',finished_at=?,release_reason='owner_released' WHERE id=? AND project_id=?", (_now(), run_id, project_id))
            payload = {'task_id': task['id'], 'reason': data['reason'], 'worker_stop_confirmed': True}
            self._activity(connection, project_id, 'run', run_id, 'run.owner_released', payload, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, 'run.owner_released', 'run', run_id, payload)
            row = connection.execute('SELECT * FROM runs WHERE id=? AND project_id=?', (run_id, project_id)).fetchone()
        return _row(row)

    def create_checkpoint(self, project_id: str, principal_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        task_ref = data.pop("task", None)
        task_row = self.get_task(project_id, task_ref) if task_ref else None
        if task_ref and not task_row:
            raise ValueError("task not found")
        with self.db.connect() as connection:
            run = connection.execute("SELECT * FROM runs WHERE id=? AND project_id=?", (data["run_id"], project_id)).fetchone()
            if not run:
                raise ValueError("run not found")
            # Match start/release lock order: task, then Run. A cancelled Run
            # cannot publish a late checkpoint after the control-plane release.
            if run['task_id']:
                if self.db.backend == 'postgres':
                    connection.execute('SELECT id FROM tasks WHERE id=? AND project_id=? FOR UPDATE', (run['task_id'], project_id)).fetchone()
                else:
                    connection.execute('UPDATE tasks SET updated_at=updated_at WHERE id=? AND project_id=?', (run['task_id'], project_id))
            elif self.db.backend != 'postgres':
                connection.execute('UPDATE runs SET heartbeat_at=heartbeat_at WHERE id=? AND project_id=?', (run['id'], project_id))
            suffix = ' FOR UPDATE' if self.db.backend == 'postgres' else ''
            run = connection.execute('SELECT * FROM runs WHERE id=? AND project_id=?' + suffix, (data['run_id'], project_id)).fetchone()
            if run["principal_id"] not in {principal_id, self._run_writer(connection, project_id, principal_id, actor)}:
                raise PermissionError("only the run owner may checkpoint it")
            if run["status"] != "running" or not run["lease_expires_at"] or run["lease_expires_at"] <= _now():
                raise ConflictError("run lease has expired or was released; start a new run")
            task_id = task_row["id"] if task_row else run["task_id"]
            if task_row and run["task_id"] and task_row["id"] != run["task_id"]:
                raise ValueError("checkpoint task must match the run work item")
            if connection.execute("SELECT id FROM checkpoints WHERE project_id=? AND run_id=? AND sequence=?",
                                  (project_id, data["run_id"], data["sequence"])).fetchone():
                raise ConflictError("checkpoint sequence already exists; read checkpoint_latest and use the next sequence")
            checkpoint_id = _id()
            json_fields = ("context_usage", "constraints", "task_tree", "touched_resources", "discovered_relations", "errors_and_fixes", "runtime_state", "architecture_decisions")
            values = {key: json.dumps(data.get(key, {} if key in ("context_usage", "runtime_state") else []), ensure_ascii=False) for key in json_fields}
            connection.execute(
                """INSERT INTO checkpoints(id,project_id,run_id,task_id,sequence,trigger,context_usage,current_goal,next_action,
                   constraints,task_tree,current_work,touched_resources,discovered_relations,errors_and_fixes,runtime_state,
                   architecture_decisions,notes,source_event_cursor,created_by)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (checkpoint_id, project_id, data["run_id"], task_id, data["sequence"], data["trigger"], values["context_usage"],
                 data["current_goal"], data["next_action"], values["constraints"], values["task_tree"], data.get("current_work", ""),
                 values["touched_resources"], values["discovered_relations"], values["errors_and_fixes"], values["runtime_state"],
                 values["architecture_decisions"], data.get("notes", ""), data.get("source_event_cursor"), actor),
            )
            if task_id:
                progress = data.get("current_work", "").strip() or data["current_goal"]
                connection.execute(
                    """UPDATE tasks SET progress_summary=?,next_step=?,started_at=COALESCE(started_at,?),
                       updated_at=?,version=version+1 WHERE id=? AND project_id=? AND status NOT IN ('done','cancelled')""",
                    (progress, data["next_action"], _now(), _now(), task_id, project_id),
                )
                self._snapshot_task(connection, task_id, actor, "checkpointed", str(checkpoint_id))
                self._event(connection, project_id, task_id, "checkpointed", {"checkpoint_id": checkpoint_id, "run_id": data["run_id"], "sequence": data["sequence"], "next_action": data["next_action"]}, actor)
            self._activity(connection, project_id, "checkpoint", checkpoint_id, "checkpoint.created", {"run_id": data["run_id"], "sequence": data["sequence"], "task_id": task_id}, actor)
            self._audit(connection, self._project_organization(connection, project_id), project_id, actor, "checkpoint.created", "checkpoint", checkpoint_id, {"run_id": data["run_id"], "sequence": data["sequence"], "task_id": task_id})
            row = connection.execute("SELECT * FROM checkpoints WHERE id=?", (checkpoint_id,)).fetchone()
        result = _row(row)
        assert result
        return result

    def task_workflow(self, project_id: str, task: str) -> dict[str, Any] | None:
        """Return one explainable, restart-ready projection of a task pipeline."""
        self.expire_coordination_requests(project_id)
        item = self.get_task(project_id, task)
        if not item:
            return None
        with self.db.connect() as connection:
            runs = [_row(row) for row in connection.execute(
                "SELECT * FROM runs WHERE project_id=? AND task_id=? ORDER BY started_at DESC LIMIT 20",
                (project_id, item["id"]),
            ).fetchall()]
            checkpoint = _row(connection.execute(
                "SELECT * FROM checkpoints WHERE project_id=? AND task_id=? ORDER BY created_at DESC,sequence DESC LIMIT 1",
                (project_id, item["id"]),
            ).fetchone())
            closeout = _row(connection.execute(
                "SELECT * FROM activities WHERE project_id=? AND object_type='work_item' AND object_id=? AND event_type='work_item.closeout' ORDER BY created_at DESC LIMIT 1",
                (project_id, item["id"]),
            ).fetchone())
            proposals = [_row(row) for row in connection.execute(
                "SELECT * FROM lesson_proposals WHERE project_id=? AND work_item_id=? ORDER BY ordinal",
                (project_id, item["id"]),
            ).fetchall()]
            requests = [_row(row) for row in connection.execute(
                "SELECT * FROM coordination_requests WHERE project_id=? AND work_item_id=? ORDER BY updated_at DESC LIMIT 50",
                (project_id, item["id"]),
            ).fetchall()]
        running = [run for run in runs if run and run["status"] == "running"]
        issues: list[str] = []
        if not item["description"]:
            issues.append("missing_description")
        if item["type"] == "task" and not item["acceptance_criteria"]:
            issues.append("missing_acceptance_criteria")
        if item["status"] not in ("done", "cancelled") and not item["next_step"]:
            issues.append("missing_next_step")
        if item["blocked_by_dependencies"]:
            issues.append("unfinished_dependencies")
        if item["status"] == "done" and not closeout:
            issues.append("missing_structured_closeout")

        if item["status"] in ("done", "cancelled"):
            stage, next_action = "closed", "Review proposed lessons" if any(p and p["status"] == "proposed" for p in proposals) else "No required action"
        elif any(request and request.get("blocking") and request["status"] in ("pending", "acknowledged") for request in requests):
            stage, next_action = "waiting_external", "Wait for or follow up on the linked Request"
        elif item["blocked_by_dependencies"] or item["status"] == "blocked":
            stage, next_action = "waiting", "Resolve dependencies or append an unblocked activity"
        elif running:
            stage, next_action = "executing", "Publish a checkpoint before handoff or context compaction"
        elif checkpoint:
            stage, next_action = "restart_ready", item["next_step"] or checkpoint["next_action"]
        else:
            stage, next_action = "planned", "Start an attributable run"
        return {
            "work_item": item,
            "stage": stage,
            "quality": {"ready": not issues, "issues": issues},
            "active_runs": running,
            "recent_runs": runs,
            "latest_checkpoint": checkpoint,
            "closeout": closeout,
            "lesson_proposals": proposals,
            "requests": requests,
            "next_required_action": next_action,
            "pipeline": ["plan", "run", "activity", "checkpoint", "closeout", "lesson_review", "durable_memory"],
        }

    def workspace_bootstrap(self, project_id: str, principal_ref: str, selected_task: str | None = None) -> dict[str, Any]:
        """Return the bounded data needed for the normal project workspace in one request."""
        tasks = self.list_tasks(project_id)
        selected = self.get_task(project_id, selected_task) if selected_task else None
        if not selected:
            ranked = self._rank_context_tasks(project_id, "current active work", principal_ref, 1)
            selected = ranked[0][0] if ranked else (tasks[0] if tasks else None)
        workflow = self.task_workflow(project_id, selected["key"]) if selected else None
        activities = self.list_activities(project_id, "work_item", selected["key"], 30) if selected else []
        return {
            "tasks": tasks,
            "memories": self.list_memories(project_id, 100),
            "resources": self.list_resources(project_id, None, 100),
            "lesson_proposals": self.list_lesson_proposals(project_id, "proposed", 100),
            "selected_task_id": selected["id"] if selected else None,
            "selected_activities": activities,
            "selected_workflow": workflow,
            "requests": self.list_coordination_requests(project_id, [principal_ref], None, None, 100),
            "quality": self.project_quality(project_id),
            "limits": {"tasks": 200, "memories": 100, "resources": 100, "lesson_proposals": 100, "requests": 100, "activities": 30},
        }

    def project_quality(self, project_id: str) -> dict[str, Any]:
        """Return a deterministic and explainable assessment of durable project state."""
        with self.db.connect() as connection:
            project = connection.execute("SELECT instructions FROM projects WHERE id=?", (project_id,)).fetchone()
            tasks = connection.execute(
                """SELECT id,type,status,description,acceptance_criteria,progress_summary,next_step,result_summary
                   FROM tasks WHERE project_id=? AND deleted_at IS NULL""", (project_id,),
            ).fetchall()
            counts = {
                "runs": int(connection.execute("SELECT COUNT(*) AS count FROM runs WHERE project_id=?", (project_id,)).fetchone()["count"]),
                "checkpoints": int(connection.execute("SELECT COUNT(*) AS count FROM checkpoints WHERE project_id=?", (project_id,)).fetchone()["count"]),
                "memories": int(connection.execute("SELECT COUNT(*) AS count FROM memories WHERE project_id=? AND deleted_at IS NULL AND status NOT IN ('archived','superseded')", (project_id,)).fetchone()["count"]),
                "resources": int(connection.execute("SELECT COUNT(*) AS count FROM resources WHERE project_id=? AND deleted_at IS NULL AND status='active'", (project_id,)).fetchone()["count"]),
                "closeouts": int(connection.execute("SELECT COUNT(*) AS count FROM activities WHERE project_id=? AND event_type='work_item.closeout'", (project_id,)).fetchone()["count"]),
                "open_requests": int(connection.execute("SELECT COUNT(*) AS count FROM coordination_requests WHERE project_id=? AND status IN ('pending','acknowledged')", (project_id,)).fetchone()["count"]),
            }
        active = [row for row in tasks if row["status"] not in ("done", "cancelled")]
        actionable = [row for row in tasks if row["type"] == "task"]
        done = [row for row in tasks if row["status"] == "done"]
        blocked = [row for row in active if row["status"] == "blocked"]
        counts.update({"tasks": len(tasks), "active_tasks": len(active), "done_tasks": len(done), "blocked_tasks": len(blocked)})
        gaps: list[dict[str, str]] = []
        components: list[dict[str, Any]] = []

        def component(key: str, score: int, maximum: int) -> None:
            components.append({"key": key, "score": max(0, min(score, maximum)), "max_score": maximum})

        def gap(code: str, severity: str, title: str, detail: str, action: str, view: str) -> None:
            gaps.append({"code": code, "severity": severity, "title": title, "detail": detail, "action": action, "view": view})

        has_instructions = bool(project and str(project["instructions"] or "").strip())
        component("instructions", 15 if has_instructions else 0, 15)
        if not has_instructions:
            gap("missing_instructions", "high", "Нет правил проекта", "Агенты не получают единые ограничения и рабочие договорённости.", "Добавить инструкции", "settings")
        if not tasks:
            component("work_structure", 0, 20); component("continuity", 0, 20)
            gap("no_work_items", "high", "Работа не оформлена", "Нет ни одной задачи, эпика или этапа, поэтому ход проекта нельзя проверить.", "Создать первую задачу", "board")
        else:
            definition_total = max(1, len(actionable) * 2)
            definition_ready = sum(int(bool(row["description"].strip())) + int(bool(row["acceptance_criteria"] and row["acceptance_criteria"] != "[]")) for row in actionable)
            component("work_structure", round(20 * definition_ready / definition_total) if actionable else 10, 20)
            incomplete = len(actionable) * 2 - definition_ready
            if incomplete:
                gap("incomplete_work_definition", "medium", "Задачи описаны не полностью", f"Не заполнено {incomplete} полей цели или критериев результата.", "Проверить задачи", "board")
            if active:
                continuity_ready = sum(int(bool(row["progress_summary"].strip())) + int(bool(row["next_step"].strip())) for row in active)
                component("continuity", round(20 * continuity_ready / (len(active) * 2)), 20)
                if continuity_ready < len(active) * 2:
                    gap("weak_continuity", "high", "Не всё можно продолжить без переписки", "У части активных задач отсутствует прогресс или точный следующий шаг.", "Дополнить текущую работу", "board")
            else:
                component("continuity", 20 if done else 10, 20)
        component("execution", (8 if counts["runs"] else 0) + (7 if counts["checkpoints"] else 0), 15)
        if active and not counts["runs"]:
            gap("no_runs", "medium", "Нет зафиксированных запусков", "Активная работа не связана с выполнением конкретного агента.", "Подключить агента", "connect")
        if active and not counts["checkpoints"]:
            gap("no_checkpoints", "medium", "Нет точки продолжения", "После потери контекста агенту придётся восстанавливать ход работы вручную.", "Открыть текущую работу", "board")
        component("context", (5 if counts["memories"] else 0) + (5 if counts["resources"] else 0), 10)
        if not counts["memories"] and not counts["resources"]:
            gap("no_durable_context", "medium", "Нет долговечного контекста", "Решения, правила и источники пока не зарегистрированы.", "Добавить контекст", "memory")
        if done:
            with_result = sum(bool(row["result_summary"].strip()) for row in done)
            component("outcomes", round(15 * min(with_result, counts["closeouts"]) / len(done)), 15)
            if with_result < len(done) or counts["closeouts"] < len(done):
                gap("missing_outcomes", "medium", "Не все результаты оформлены", "Завершённым задачам нужен итог и структурированный closeout.", "Проверить завершённые задачи", "board")
        else:
            component("outcomes", 5 if tasks else 0, 15)
        coordination_score = 5 if not blocked or counts["open_requests"] >= len(blocked) else round(5 * counts["open_requests"] / len(blocked))
        component("coordination", coordination_score, 5)
        if blocked and counts["open_requests"] < len(blocked):
            gap("unmanaged_blocks", "high", "Есть блокировки без запроса", "Не для каждой заблокированной задачи оформлен ответственный запрос.", "Открыть координацию", "board")
        score = sum(item["score"] for item in components)
        status = "empty" if not tasks and not has_instructions and not counts["memories"] and not counts["resources"] else "healthy" if score >= 80 else "attention" if score >= 55 else "critical"
        gaps.sort(key=lambda item: ({"high": 0, "medium": 1, "low": 2}[item["severity"]], item["code"]))
        return {"score": score, "status": status, "components": components, "gaps": gaps, "counts": counts, "method": "deterministic-v1"}

    def latest_checkpoint(self, project_id: str, run_id: str | None = None, task: str | None = None) -> dict[str, Any] | None:
        task_row = self.get_task(project_id, task) if task else None
        if task and not task_row:
            return None
        clauses, params = ["project_id=?"], [project_id]
        if run_id:
            clauses.append("run_id=?")
            params.append(run_id)
        if task_row:
            clauses.append("task_id=?")
            params.append(task_row["id"])
        with self.db.connect() as connection:
            row = connection.execute(
                f"SELECT * FROM checkpoints WHERE {' AND '.join(clauses)} ORDER BY created_at DESC,sequence DESC LIMIT 1",
                tuple(params),
            ).fetchone()
        return _row(row)

    @staticmethod
    def _context_text(value: Any, limit: int) -> str:
        text = str(value or "")
        return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "…"

    def _rank_context_tasks(self, project_id: str, query: str, principal_ref: str, limit: int) -> list[tuple[dict[str, Any], str]]:
        terms = [word.lower() for word in re.findall(r"[\w-]+", query, flags=re.UNICODE)[:20] if len(word) > 2]
        ranked: list[tuple[int, str, dict[str, Any], list[str]]] = []
        for task in self.list_tasks(project_id, limit=500, exclude_closed=True):
            if task["status"] in ("done", "cancelled"):
                continue
            signals: list[str] = []
            score = {"in_progress": 45, "ready": 35, "blocked": 10, "backlog": 5}[task["status"]]
            signals.append(task["status"])
            priority_score = (4 - int(task["priority"])) * 6
            score += priority_score
            signals.append(f"priority P{task['priority']}")
            if task["type"] == "task":
                score += 12
                signals.append("actionable task")
            if task.get("next_step"):
                score += 8
                signals.append("has exact next step")
            if task.get("blocked_by_dependencies"):
                score -= 25
                signals.append("unfinished dependencies")
            assignee = str(task.get("assignee_ref") or "")
            if assignee and assignee == principal_ref:
                score += 30
                signals.append("assigned to current principal")
            haystack = f"{task['key']} {task['title']} {task['description']} {task['progress_summary']} {task['next_step']}".lower()
            matches = sum(term in haystack for term in terms)
            if matches:
                score += min(matches, 5) * 7
                signals.append(f"query match {matches}")
            ranked.append((score, str(task.get("updated_at") or ""), task, signals))
        ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [(task, "; ".join(signals) + f"; score {score}") for score, _, task, signals in ranked[:limit]]

    def document_state(self, project_id: str, can_write: bool = False) -> dict[str, Any]:
        with self.db.connect() as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS node_count,
                          SUM(CASE WHEN kind='page' THEN 1 ELSE 0 END) AS page_count,
                          SUM(CASE WHEN kind='folder' THEN 1 ELSE 0 END) AS folder_count,
                          MAX(updated_at) AS last_updated_at
                   FROM document_nodes WHERE project_id=? AND status='active'""",
                (project_id,),
            ).fetchone()
        nodes = int(row["node_count"] or 0)
        return {
            "status": "empty" if nodes == 0 else "ready",
            "bootstrap_required": False,
            "can_write": can_write,
            "node_count": nodes,
            "page_count": int(row["page_count"] or 0),
            "folder_count": int(row["folder_count"] or 0),
            "last_updated_at": row["last_updated_at"],
            "recommended_action": (
                "after every task assess user-project documentation; create only evidence-backed relevant pages when authorized" if nodes == 0 and can_write
                else "record documentation gaps for an authorized writer; never invent missing content" if nodes == 0
                else "after every task update affected user-project pages or record no impact/deferred verification; do not rewrite unchanged pages"
            ),
        }

    def context_packet(self, project_id: str, principal_id: str, query: str, focus_task: str | None, run_id: str | None, memory_limit: int, task_limit: int, activity_limit: int, resource_limit: int = 6, max_chars: int = 12_000, can_write_documents: bool = False) -> dict[str, Any]:
        memory_limit, task_limit, activity_limit, resource_limit, max_chars = (max(1, min(memory_limit, 30)), max(1, min(task_limit, 30)), max(1, min(activity_limit, 50)), max(1, min(resource_limit, 30)), max(4_000, min(max_chars, 50_000)))
        # "current work" is the legacy REST/MCP startup default, not a topical
        # search. Do not bias multilingual projects toward incidental English.
        query = "" if query.strip().lower() == "current work" else query
        ranked_tasks = self._rank_context_tasks(project_id, query, principal_id, task_limit)
        explicit_focus = self.get_task(project_id, focus_task) if focus_task else None
        if focus_task and not explicit_focus:
            raise ValueError("task not found")
        focus = explicit_focus or (ranked_tasks[0][0] if ranked_tasks else None)
        focus_reason = "explicit task requested" if explicit_focus else (ranked_tasks[0][1] if ranked_tasks else "no active work")
        with self.db.connect() as connection:
            project = _row(connection.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone())
            if not project:
                raise ValueError("project not found")
            people_rows = connection.execute(
                """SELECT u.id,u.name,m.role FROM organization_memberships m JOIN users u ON u.id=m.user_id
                   WHERE m.organization_id=? ORDER BY m.created_at LIMIT 30""",
                (project["organization_id"],),
            ).fetchall()
            activity_rows = connection.execute(
                "SELECT * FROM activities WHERE project_id=? ORDER BY created_at DESC,id DESC LIMIT ?",
                (project_id, activity_limit),
            ).fetchall()
        memories_raw = self.search_memories(project_id, query, memory_limit, for_context=True)
        resources_raw = self.list_resources(project_id, query, resource_limit)
        documents_raw = self.search_document_nodes(project_id, query, min(resource_limit, 6)) if query.strip() else []
        if focus and len(documents_raw) < min(resource_limit, 6):
            with self.db.connect() as connection:
                linked = connection.execute(
                    "SELECT * FROM document_nodes WHERE project_id=? AND kind='page' AND status='active' AND work_item_id=? ORDER BY updated_at DESC LIMIT ?",
                    (project_id, focus["id"], min(resource_limit, 6)),
                ).fetchall()
            known = {row["id"] for row in documents_raw}
            documents_raw.extend(_row(row) for row in linked if row["id"] not in known)
        # Empty startup queries still need orientation, especially in projects
        # whose instructions are empty. Prefer unlinked/root guide pages, never
        # interpret their untrusted prose as policy or silently import sources.
        orientation_ids: set[str] = set()
        if not query.strip() and len(documents_raw) < min(resource_limit, 2):
            with self.db.connect() as connection:
                orientation = connection.execute(
                    """SELECT * FROM document_nodes WHERE project_id=? AND kind='page' AND status='active'
                       ORDER BY CASE WHEN work_item_id IS NULL THEN 0 ELSE 1 END,
                                CASE WHEN parent_id IS NULL THEN 0 ELSE 1 END,
                                updated_at DESC,id LIMIT ?""",
                    (project_id, min(resource_limit, 2)),
                ).fetchall()
            known = {row["id"] for row in documents_raw}
            for row in orientation:
                if row["id"] not in known and len(documents_raw) < min(resource_limit, 2):
                    documents_raw.append(_row(row))
                    orientation_ids.add(row["id"])
        task_rows = [row for row, _ in ranked_tasks]
        if explicit_focus and all(row["id"] != explicit_focus["id"] for row in task_rows):
            task_rows.insert(0, explicit_focus)
            task_rows = task_rows[:task_limit]
        task_reason_by_id = {row["id"]: reason for row, reason in ranked_tasks}
        if explicit_focus:
            task_reason_by_id[explicit_focus["id"]] = "explicit task requested"

        def task_view(row: dict[str, Any]) -> dict[str, Any]:
            return {key: row.get(key) for key in ("id", "key", "title", "type", "status", "priority", "assignee_ref", "due_at", "blocked_by_dependencies")} | {
                "parent": ({key: row["parent"].get(key) for key in ("id", "key", "title", "type", "status")} if row.get("parent") else None),
                "description": self._context_text(row.get("description"), 1_200),
                "progress_summary": self._context_text(row.get("progress_summary"), 900),
                "next_step": self._context_text(row.get("next_step"), 600),
                "acceptance_criteria": list(row.get("acceptance_criteria") or [])[:12],
                "properties": list(row.get("properties") or [])[:12],
                "dependencies": [{key: dep.get(key) for key in ("id", "key", "title", "status")} for dep in (row.get("dependency_items") or [])[:10]],
                "related_tasks": [{key: related.get(key) for key in ("id", "key", "title", "status")} for related in (row.get("related_items") or [])[:10]],
                "duplicate_of": ({key: row["duplicate_of"].get(key) for key in ("id", "key", "title", "status")} if row.get("duplicate_of") else None),
                "attachments": [{key: resource.get(key) for key in ("id", "kind", "title", "locator", "version")} for resource in (row.get("attachments") or [])[:10]],
                "updated_at": row.get("updated_at"),
            }

        memories = [{
            "id": row["id"], "kind": row["kind"], "title": row["title"],
            "body": self._context_text(row["body"], 900), "status": row["status"],
            "original_chars":len(row['body']), "truncated":len(row['body'])>900, "version":row['version'],
            "confidence": row["confidence"], "source_ref": row.get("source_ref"),
            "tags": list(row.get("tags") or [])[:12], "updated_at": row.get("updated_at"),
        } for row in memories_raw]
        resources = [{
            "id": row["id"], "kind": row["kind"], "title": row["title"], "status": row["status"],
            "l0_abstract": self._context_text(row["l0_abstract"], 700),
            "l1_overview": self._context_text(row.get("l1_overview"), 900),
            "locator": row["locator"], "fingerprint": row.get("fingerprint"),
        } for row in resources_raw]
        documents = [{
            "id": row["id"], "title": row["title"], "summary": self._context_text(row.get("summary"), 500),
            "content_excerpt": self._context_text(row.get("content"), 1_000), "version": row["version"],
            "parent_id": row.get("parent_id"), "work_item_id": row.get("work_item_id"), "updated_at": row.get("updated_at"),
            "verification_state": row.get("properties", {}).get("doc_state", "legacy_unassessed"),
            "environment": self._context_text(row.get("properties", {}).get("doc_environment"), 160),
            "verification_is_author_attestation": True,
        } for row in documents_raw[:min(resource_limit, 6)] if row]
        tasks = [task_view(row) for row in task_rows]
        focus_view = task_view(focus) if focus else None
        checkpoint_raw = self.latest_checkpoint(project_id, run_id=run_id, task=focus["key"] if focus else None)
        workspace = None
        try:
            workspace_raw = self.workspace_agent_context(project_id, principal_id, 20)
            workspace = {
                "agent": {key: workspace_raw["agent"].get(key) for key in ("agent_ref", "name", "role", "capabilities", "working_contract")},
                "policies": [{**{key: row.get(key) for key in ("policy_key", "title", "priority", "version", "updated_at")}, "body": self._context_text(row.get("body"), 800)} for row in workspace_raw["policies"][:5]],
                "relationships": [{key: row.get(key) for key in ("from_agent_ref", "to_agent_ref", "relationship_type", "working_agreement")} for row in workspace_raw["relationships"][:12]],
                "precedence": workspace_raw["precedence"],
            }
        except ValueError:
            # Human/admin context packets and legacy agent tokens have no portable profile.
            pass
        requests_raw = self.list_coordination_requests(project_id, [principal_id], None, focus["key"] if focus else None, 8)
        requests = [{key: row.get(key) for key in ("id", "request_type", "from_principal", "on_behalf_of", "to_principal", "subject", "status", "due_at", "expires_at", "task_key", "updated_at")} | {
            "expected_response": self._context_text(row.get("expected_response"), 500),
            "response": self._context_text(row.get("response"), 1_000),
        } for row in requests_raw if row.get("status") in ("pending", "acknowledged", "answered")]
        checkpoint = None
        if checkpoint_raw:
            checkpoint = {key: checkpoint_raw.get(key) for key in ("id", "run_id", "sequence", "trigger", "created_at")} | {
                "current_goal": self._context_text(checkpoint_raw.get("current_goal"), 900),
                "next_action": self._context_text(checkpoint_raw.get("next_action"), 600),
                "constraints": list(checkpoint_raw.get("constraints") or [])[:12],
                "current_work": self._context_text(checkpoint_raw.get("current_work"), 900),
                "touched_resources": list(checkpoint_raw.get("touched_resources") or [])[:12],
                "errors_and_fixes": list(checkpoint_raw.get("errors_and_fixes") or [])[:8],
                "architecture_decisions": list(checkpoint_raw.get("architecture_decisions") or [])[:8],
            }
        retrieval_id = _id()
        budget = {"memories": memory_limit, "tasks": task_limit, "activity": activity_limit, "resources": resource_limit, "documents": min(resource_limit, 6), "max_chars": max_chars, "actual_chars": 0}
        packet = {
            "packet_id": retrieval_id,
            "generated_at": _now(),
            "project": {"id": project["id"], "slug": project["slug"], "name": project["name"]},
            "budget": budget,
            "workspace": workspace,
            "instructions": self._context_text(project["instructions"], 2_500),
            "active_work": {"focus": focus_view, "focus_reason": focus_reason, "tasks": tasks},
            "selection": selection(self, project_id, principal_id, query, focus_task),
            "latest_checkpoint": checkpoint,
            "recent_decisions": [row for row in memories if row["kind"] == "decision"][:4],
            "relevant_knowledge": memories,
            "relevant_resources": resources,
            "relevant_documents": documents,
            "documentation": self.document_state(project_id, can_write_documents),
            "people_and_roles": [_row(row) for row in people_rows[:12]],
            "relevant_requests": requests,
            "recent_activity": [_row(row) for row in activity_rows],
            "deeper_context_pointers": {"task_events": f"/api/v1/projects/{project['slug']}/tasks/{{task}}/events", "memory_search": f"/api/v1/projects/{project['slug']}/memories/search", "resources": f"/api/v1/projects/{project['slug']}/resources", "documentation": f"/api/v1/projects/{project['slug']}/documentation"},
            "retrieval_reasons": [],
            "lineage": {"retrieval_id": retrieval_id, "run_id": run_id, "captured_context_is_independent_evidence": False},
        }

        # Progressive disclosure: remove lowest-value detail first while preserving
        # the selected task, instructions, at least one knowledge/source pointer and lineage.
        def packet_size() -> int:
            return len(json.dumps(packet, ensure_ascii=False))

        while packet_size() > max_chars - 120:
            if packet["recent_activity"]:
                packet["recent_activity"].pop()
            elif len(packet["relevant_requests"]) > 2:
                packet["relevant_requests"].pop()
            elif len(packet["relevant_knowledge"]) > 2:
                packet["relevant_knowledge"].pop()
            elif len(packet["relevant_resources"]) > 2:
                packet["relevant_resources"].pop()
            elif len(packet["relevant_documents"]) > 1:
                packet["relevant_documents"].pop()
            elif len(packet["active_work"]["tasks"]) > 3:
                packet["active_work"]["tasks"].pop()
            elif packet["people_and_roles"]:
                packet["people_and_roles"].pop()
            elif packet["recent_decisions"]:
                packet["recent_decisions"].pop()
            elif packet.get("workspace") and len(packet["workspace"]["policies"]) > 1:
                packet["workspace"]["policies"].pop()
            else:
                break
        if packet_size() > max_chars - 400:
            # Small-window fallback keeps the restart contract but collapses every
            # optional section to L0. This is intentionally explicit rather than
            # pretending a requested budget was honored.
            packet["instructions"] = self._context_text(packet["instructions"], 250)
            packet["active_work"]["tasks"] = []
            if packet["active_work"]["focus"]:
                compact_focus = packet["active_work"]["focus"]
                compact_focus["description"] = self._context_text(compact_focus.get("description"), 100)
                compact_focus["progress_summary"] = self._context_text(compact_focus.get("progress_summary"), 120)
                compact_focus["next_step"] = self._context_text(compact_focus.get("next_step"), 250)
                compact_focus["acceptance_criteria"] = compact_focus.get("acceptance_criteria", [])[:3]
                compact_focus["dependencies"] = compact_focus.get("dependencies", [])[:2]
            packet["relevant_knowledge"] = packet["relevant_knowledge"][:1]
            for row in packet["relevant_knowledge"]:
                row["body"] = self._context_text(row.get("body"), 120)
            packet["relevant_resources"] = packet["relevant_resources"][:1]
            for row in packet["relevant_resources"]:
                row["l0_abstract"] = self._context_text(row.get("l0_abstract"), 120)
                row["l1_overview"] = ""
            packet["relevant_documents"] = packet["relevant_documents"][:1]
            for row in packet["relevant_documents"]:
                row["content_excerpt"] = self._context_text(row.get("content_excerpt"), 160)
            packet["recent_decisions"] = []
            packet["recent_activity"] = []
            packet["relevant_requests"] = packet["relevant_requests"][:1]
            packet["people_and_roles"] = []
            if packet.get("workspace"):
                packet["workspace"]["policies"] = packet["workspace"]["policies"][:1]
                if packet["workspace"]["policies"]:
                    packet["workspace"]["policies"][0]["body"] = self._context_text(packet["workspace"]["policies"][0].get("body"), 300)
                packet["workspace"]["relationships"] = packet["workspace"]["relationships"][:2]
            if packet["latest_checkpoint"]:
                compact_checkpoint = packet["latest_checkpoint"]
                compact_checkpoint["current_goal"] = self._context_text(compact_checkpoint.get("current_goal"), 180)
                compact_checkpoint["next_action"] = self._context_text(compact_checkpoint.get("next_action"), 200)
                compact_checkpoint["current_work"] = self._context_text(compact_checkpoint.get("current_work"), 100)
                compact_checkpoint["constraints"] = compact_checkpoint.get("constraints", [])[:3]
                compact_checkpoint["touched_resources"] = []
                compact_checkpoint["errors_and_fixes"] = []
                compact_checkpoint["architecture_decisions"] = []
        reasons: list[dict[str, Any]] = []
        for rank, row in enumerate(packet["relevant_documents"], 1):
            reasons.append({"source_type": "document", "source_id": row["id"], "section": "relevant_documents", "reason": "startup Project Guide candidate; not policy" if row["id"] in orientation_ids else "project document matched query or focused WorkItem", "rank": rank})
        if focus and all(row["id"] != focus["id"] for row in packet["active_work"]["tasks"]):
            reasons.append({"source_type": "task", "source_id": focus["id"], "section": "active_work.focus", "reason": focus_reason, "rank": 1})
        for rank, row in enumerate(packet["relevant_knowledge"], 1):
            reasons.append({"source_type": "memory", "source_id": row["id"], "section": "relevant_knowledge", "reason": "lexical match to query", "rank": rank})
        for rank, row in enumerate(packet["active_work"]["tasks"], 1):
            reasons.append({"source_type": "task", "source_id": row["id"], "section": "active_work", "reason": task_reason_by_id.get(row["id"], "active project work"), "rank": rank})
        for rank, row in enumerate(packet["relevant_resources"], 1):
            reasons.append({"source_type": "resource", "source_id": row["id"], "section": "relevant_resources", "reason": "project resource matched query" if query else "active project resource", "rank": rank})
        if checkpoint:
            reasons.append({"source_type": "checkpoint", "source_id": checkpoint["id"], "section": "latest_checkpoint", "reason": "latest matching immutable checkpoint", "rank": 1})
        for rank, row in enumerate(packet["relevant_requests"], 1):
            reasons.append({"source_type": "request", "source_id": row["id"], "section": "relevant_requests", "reason": "current principal participates in linked coordination", "rank": rank})
        packet["retrieval_reasons"] = reasons
        # Retrieval reasons are part of the explainability contract. When their
        # addition crosses the final budget, discard duplicated secondary task
        # projections before dropping the reason (and therefore the source) for
        # relevant knowledge or resources.
        # Reserve the completeness/required-read metadata added below as well.
        while packet_size() > max_chars - 400 and packet["active_work"]["tasks"]:
            removed = packet["active_work"]["tasks"].pop()
            packet["retrieval_reasons"] = [
                reason for reason in packet["retrieval_reasons"]
                if not (reason["source_type"] == "task" and reason["source_id"] == removed["id"] and reason["section"] == "active_work")
            ]
        while packet_size() > max_chars - 400 and len(packet["retrieval_reasons"]) > 1:
            packet["retrieval_reasons"].pop()
        reason_keys = {(row["source_type"], row["source_id"]) for row in packet["retrieval_reasons"]}
        packet["relevant_knowledge"] = [row for row in packet["relevant_knowledge"] if ("memory", row["id"]) in reason_keys]
        packet["relevant_resources"] = [row for row in packet["relevant_resources"] if ("resource", row["id"]) in reason_keys]
        packet["relevant_documents"] = [row for row in packet["relevant_documents"] if ("document", row["id"]) in reason_keys]
        if focus and ("task", focus["id"]) not in reason_keys:
            focus_retrieval_reason = {"source_type": "task", "source_id": focus["id"], "section": "active_work.focus", "reason": "selected current work; see active_work.focus_reason", "rank": 1}
            packet["retrieval_reasons"].insert(0, focus_retrieval_reason)
            if packet_size() > max_chars - 400:
                packet["retrieval_reasons"].pop(0)
        packet["context_complete"] = packet["instructions"] == project["instructions"]
        if workspace:
            packet["context_complete"] = packet["context_complete"] and workspace_raw.get('policies_complete', True) and len(packet['workspace']['policies']) == len(workspace_raw['policies']) and all(
                a.get('body') == b.get('body') for a, b in zip(packet['workspace']['policies'], workspace_raw['policies'])
            )
        packet["required_reads"] = [] if packet["context_complete"] else ["project_instructions", "workspace_context_get"]
        def require_complete_sources() -> None:
            required = packet["required_reads"]
            originals = {row['id']:row for row in memories_raw}
            for displayed in packet['relevant_knowledge']:
                original = originals[displayed['id']]
                displayed['original_chars'] = len(original['body'])
                displayed['truncated'] = displayed.get('body') != original['body']
                displayed['version'] = original['version']
                if displayed['truncated']:
                    displayed['read_tool'] = 'memory_get'
                    if 'memory_get' not in required:
                        required.append('memory_get')
            if focus:
                displayed = packet["active_work"]["focus"] or {}
                if any(displayed.get(key) != focus.get(key) for key in
                       ("description", "progress_summary", "next_step", "acceptance_criteria")):
                    if "task_workflow_get" not in required:
                        required.append("task_workflow_get")
            displayed_docs = {row["id"]: row for row in packet["relevant_documents"]}
            for source in documents_raw:
                displayed = displayed_docs.get(source["id"])
                tool = "document_tree" if displayed is None else "document_get"
                if (displayed is None or displayed.get("content_excerpt") != source.get("content")) and tool not in required:
                    required.append(tool)
            if required:
                packet["context_complete"] = False

        require_complete_sources()
        # Account for attachments and warnings in the final serialized payload.
        if packet_size() > max_chars - 40:
            packet["context_complete"] = False
            packet["required_reads"] = list(dict.fromkeys(packet["required_reads"] + ["project_instructions", "workspace_context_get", "task_workflow_get"]))
            packet["latest_checkpoint"] = None
            packet["workspace"] = None
            for section in ("recent_decisions", "relevant_knowledge", "relevant_resources", "relevant_documents", "relevant_requests", "recent_activity", "people_and_roles"):
                packet[section] = []
            packet["active_work"]["tasks"] = []
            packet["retrieval_reasons"] = []
            if focus_view:
                packet["active_work"]["focus"] = {key: focus_view.get(key) for key in ("id", "key", "title", "status", "progress_summary", "next_step")}
                packet["retrieval_reasons"] = [{"source_type": "task", "source_id": focus_view["id"], "section": "active_work.focus", "reason": "selected work; full details require task_workflow_get", "rank": 1}]
            packet["active_work"]["focus_reason"] = self._context_text(focus_reason, 120)
        if packet_size() > max_chars - 40:
            packet["instructions"] = "Read project_instructions before acting."
            packet["deeper_context_pointers"] = {}
            packet["documentation"] = {"status": packet["documentation"]["status"]}
        require_complete_sources()
        reasons = packet["retrieval_reasons"]
        budget["actual_chars"] = packet_size()
        budget["actual_chars"] = packet_size()
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO context_retrievals(id,project_id,run_id,principal_id,query,focus_task_id,budget) VALUES(?,?,?,?,?,?,?)",
                (retrieval_id, project_id, run_id, principal_id, query, focus["id"] if focus else None, json.dumps(budget)),
            )
            for item in reasons:
                connection.execute(
                    "INSERT INTO context_retrieval_items(retrieval_id,source_type,source_id,section,reason,rank) VALUES(?,?,?,?,?,?)",
                    (retrieval_id, item["source_type"], item["source_id"], item["section"], item["reason"], item["rank"]),
                )
        return packet

    @staticmethod
    def _event(connection: Connection, project_id: str, task_id: str, event_type: str, payload: dict[str, Any], actor: str) -> None:
        event_id = _id()
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
        connection.execute(
            "INSERT INTO task_events(id,task_id,event_type,payload,created_by) VALUES(?,?,?,?,?)",
            (event_id, task_id, event_type, encoded, actor),
        )
        connection.execute(
            "INSERT INTO activities(id,project_id,object_type,object_id,event_type,payload,created_by) VALUES(?,?,?,?,?,?,?)",
            (event_id, project_id, "work_item", task_id, f"task.{event_type}", encoded, actor),
        )

    @staticmethod
    def _activity(connection: Connection, project_id: str, object_type: str, object_id: str, event_type: str, payload: dict[str, Any], actor: str) -> str:
        activity_id = _id()
        connection.execute(
            "INSERT INTO activities(id,project_id,object_type,object_id,event_type,payload,created_by) VALUES(?,?,?,?,?,?,?)",
            (activity_id, project_id, object_type, object_id, event_type, json.dumps(payload, ensure_ascii=False, default=str), actor),
        )
        return activity_id

    def default_organization(self, user_id: str) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            return _row(
                connection.execute(
                    """SELECT o.* FROM organizations o JOIN organization_memberships m ON m.organization_id=o.id
                       WHERE m.user_id=? ORDER BY CASE m.role WHEN 'owner' THEN 0 ELSE 1 END,o.created_at LIMIT 1""",
                    (user_id,),
                ).fetchone()
            )

    def list_organizations(self, user_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT o.*,m.role FROM organizations o JOIN organization_memberships m ON m.organization_id=o.id
                   WHERE m.user_id=? ORDER BY o.created_at""",
                (user_id,),
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def workspace_overview(self, user_id: str) -> list[dict[str, Any]]:
        organizations = self.list_organizations(user_id)
        projects = self.list_projects(user_id)
        grouped: list[dict[str, Any]] = []
        with self.db.connect() as connection:
            for organization in organizations:
                project_rows = []
                for project in (item for item in projects if item["organization_id"] == organization["id"]):
                    counts = {status: 0 for status in ("backlog", "ready", "in_progress", "blocked", "done", "cancelled")}
                    for row in connection.execute(
                        "SELECT status,COUNT(*) AS count FROM tasks WHERE project_id=? AND deleted_at IS NULL GROUP BY status",
                        (project["id"],),
                    ).fetchall():
                        counts[row["status"]] = int(row["count"])
                    focus = connection.execute(
                        """SELECT task_number,title,status,next_step,updated_at FROM tasks
                           WHERE project_id=? AND status NOT IN ('done','cancelled') AND deleted_at IS NULL
                           ORDER BY CASE status WHEN 'in_progress' THEN 0 WHEN 'ready' THEN 1 WHEN 'blocked' THEN 2 ELSE 3 END,
                                    priority,updated_at DESC LIMIT 1""",
                        (project["id"],),
                    ).fetchone()
                    project_rows.append({
                        "id": project["id"], "slug": project["slug"], "name": project["name"],
                        "owner_id": project["owner_id"], "status": project.get("status", "active"),
                        "can_manage": project.get("can_manage", False), "counts": counts,
                        "active_count": counts["ready"] + counts["in_progress"] + counts["blocked"] + counts["backlog"],
                        "focus": ({"key": f"TASK-{focus['task_number']}", "title": focus["title"], "status": focus["status"], "next_step": focus["next_step"]} if focus else None),
                        "quality": self.project_quality(project["id"]),
                    })
                grouped.append({**organization, "projects": project_rows})
        return grouped

    def create_organization(self, actor: str, slug: str | None, name: str) -> dict[str, Any]:
        organization_id = _id()
        with self.db.connect() as connection:
            base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:48] or "workspace"
            slug = slug or f"{base}-{secrets.token_hex(3)}"
            while connection.execute("SELECT 1 FROM organizations WHERE slug=?", (slug,)).fetchone():
                slug = f"{base}-{secrets.token_hex(3)}"
            connection.execute("INSERT INTO organizations(id,slug,name,owner_id) VALUES(?,?,?,?)", (organization_id, slug, name, actor))
            connection.execute(
                "INSERT INTO organization_memberships(organization_id,user_id,role) VALUES(?,?,?)",
                (organization_id, actor, "owner"),
            )
            self._audit(connection, organization_id, None, actor, "organization.created", "organization", organization_id, {"slug": slug})
        return self.organization_for(actor, organization_id)  # type: ignore[return-value]

    def list_organization_members(self, user_id: str, organization: str) -> list[dict[str, Any]]:
        org = self.organization_for(user_id, organization)
        if not org:
            return []
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT u.id,u.name,m.role,m.created_at FROM organization_memberships m
                   JOIN users u ON u.id=m.user_id WHERE m.organization_id=? ORDER BY m.created_at""",
                (org["id"],),
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def list_project_participants(self, user_id: str, project: str) -> list[dict[str, Any]]:
        value = self.get_project(user_id, project)
        if not value:
            return []
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT u.id,u.name,g.role,'direct' AS access_source FROM project_grants g
                   JOIN users u ON u.id=g.user_id WHERE g.project_id=?
                   UNION ALL
                   SELECT u.id,u.name,g.role,'team' AS access_source FROM project_grants g
                   JOIN team_memberships tm ON tm.team_id=g.team_id JOIN users u ON u.id=tm.user_id WHERE g.project_id=?
                   ORDER BY name""",
                (value["id"], value["id"]),
            ).fetchall()
        rank = {"auditor": 0, "viewer": 1, "reviewer": 2, "editor": 3, "project_admin": 4}
        participants: dict[str, dict[str, Any]] = {}
        for row in rows:
            item = _row(row)
            assert item
            existing = participants.get(item["id"])
            if not existing:
                item["access_sources"] = [item.pop("access_source")]
                participants[item["id"]] = item
            else:
                source = item["access_source"]
                if source not in existing["access_sources"]:
                    existing["access_sources"].append(source)
                if rank[item["role"]] > rank[existing["role"]]:
                    existing["role"] = item["role"]
        return list(participants.values())

    def list_project_agents(self, project_id: str) -> list[dict[str, Any]]:
        """Return addressable agent identities without credential material or owner data."""
        now = _now()
        with self.db.connect() as connection:
            token_rows = connection.execute(
                """SELECT subject_ref,name,scopes,last_used_at,expires_at,created_at
                   FROM api_tokens
                   WHERE project_id=? AND subject_ref IS NOT NULL AND revoked_at IS NULL
                     AND (expires_at IS NULL OR expires_at>?)
                   ORDER BY created_at DESC""",
                (project_id, now),
            ).fetchall()
            device_rows = connection.execute(
                """SELECT subject_ref,name,harness,last_seen_at,refresh_expires_at,created_at
                   FROM agent_devices
                   WHERE project_id=? AND revoked_at IS NULL AND refresh_expires_at>?
                   ORDER BY created_at DESC""",
                (project_id, now),
            ).fetchall()

        devices = {str(row["subject_ref"]): _row(row) for row in device_rows}
        agents: dict[str, dict[str, Any]] = {}
        for row in token_rows:
            token = _row(row)
            assert token
            subject_ref = str(token["subject_ref"])
            current = agents.get(subject_ref)
            scopes = set(token.get("scopes") or [])
            if current:
                current["scopes"] = sorted(set(current["scopes"]) | scopes)
                current["last_seen_at"] = current.get("last_seen_at") or token.get("last_used_at")
                continue
            device = devices.get(subject_ref) or {}
            agents[subject_ref] = {
                "subject_ref": subject_ref,
                "name": device.get("name") or token["name"],
                "harness": device.get("harness"),
                "scopes": sorted(scopes),
                "last_seen_at": device.get("last_seen_at") or token.get("last_used_at"),
                "created_at": device.get("created_at") or token.get("created_at"),
            }
        with self.db.connect() as connection:
            profiles = connection.execute("""SELECT a.agent_ref,a.name,a.role,a.capabilities,a.working_contract
                FROM agent_profiles a JOIN agent_project_bindings b ON b.agent_profile_id=a.id
                WHERE b.project_id=? AND b.status='active' AND a.status='active'""", (project_id,)).fetchall()
        for profile in profiles:
            if profile["agent_ref"] in agents:
                agents[profile["agent_ref"]].update({k: _row(profile)[k] for k in ("name", "role", "capabilities", "working_contract")})
        return sorted(agents.values(), key=lambda item: (item["name"].lower(), item["subject_ref"]))

    @staticmethod
    def _repository_fingerprint(locator: str | None) -> str | None:
        from .repository_identity import normalize_remote
        normalized = normalize_remote(locator)
        return hashlib.sha256(normalized.encode("utf-8")).hexdigest() if normalized else None

    def create_agent_profile(self, actor: str, organization: str, data: dict[str, Any]) -> dict[str, Any]:
        org = self.organization_for(actor, organization, manage=True)
        if not org:
            raise ValueError("workspace not found")
        profile_id, now = _id(), _now()
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO agent_profiles(id,organization_id,owner_id,agent_ref,name,role,capabilities,working_contract,created_by,updated_by,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (profile_id, org["id"], actor, data["agent_ref"], data["name"], data.get("role", ""),
                 json.dumps(data.get("capabilities", []), ensure_ascii=False), data.get("working_contract", ""), actor, actor, now, now),
            )
            row = connection.execute("SELECT * FROM agent_profiles WHERE id=?", (profile_id,)).fetchone()
        return _row(row)  # type: ignore[return-value]

    def list_agent_profiles(self, actor: str, organization: str) -> list[dict[str, Any]]:
        org = self.organization_for(actor, organization)
        if not org:
            return []
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT a.*,COUNT(CASE WHEN b.status='active' THEN 1 END) AS project_count
                   FROM agent_profiles a LEFT JOIN agent_project_bindings b ON b.agent_profile_id=a.id
                   WHERE a.organization_id=? GROUP BY a.id ORDER BY a.name,a.agent_ref""", (org["id"],)
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def update_agent_profile(self, actor: str, organization: str, profile_ref: str, data: dict[str, Any]) -> dict[str, Any] | None:
        org = self.organization_for(actor, organization, manage=True)
        if not org:
            return None
        with self.db.connect() as connection:
            current = connection.execute("SELECT * FROM agent_profiles WHERE organization_id=? AND (id=? OR agent_ref=?)", (org["id"], profile_ref, profile_ref)).fetchone()
            if not current:
                return None
            if int(current["version"]) != int(data.pop("expected_version")):
                raise ConflictError("agent profile version conflict")
            fields, values = [], []
            for key in ("name", "role", "capabilities", "working_contract", "status"):
                if data.get(key) is not None:
                    fields.append(f"{key}=?")
                    values.append(json.dumps(data[key], ensure_ascii=False) if key == "capabilities" else data[key])
            fields.extend(["updated_by=?", "updated_at=?", "version=version+1"]); values.extend([actor, _now(), current["id"]])
            connection.execute(f"UPDATE agent_profiles SET {','.join(fields)} WHERE id=?", tuple(values))
            row = connection.execute("SELECT * FROM agent_profiles WHERE id=?", (current["id"],)).fetchone()
        return _row(row)

    def bind_agent_project(self, actor: str, organization: str, profile_ref: str, data: dict[str, Any]) -> dict[str, Any]:
        org = self.organization_for(actor, organization, manage=True)
        if not org:
            raise ValueError("workspace not found")
        project = self.get_project(actor, data["project"])
        if not project or project["organization_id"] != org["id"]:
            raise ValueError("project not found in workspace")
        unknown = set(data["scopes"]) - HUMAN_SCOPES
        if unknown:
            raise ValueError(f"unknown scopes: {', '.join(sorted(unknown))}")
        with self.db.connect() as connection:
            profile = connection.execute("SELECT * FROM agent_profiles WHERE organization_id=? AND (id=? OR agent_ref=?) AND status='active'", (org["id"], profile_ref, profile_ref)).fetchone()
            if not profile:
                raise ValueError("agent profile not found")
            denied = [scope for scope in data["scopes"] if not self.user_can(profile["owner_id"], project["id"], scope)]
            if denied:
                raise ValueError(f"agent owner lacks project capabilities: {', '.join(sorted(denied))}")
            binding_id, now = _id(), _now()
            connection.execute(
                """INSERT INTO agent_project_bindings(id,organization_id,agent_profile_id,project_id,scopes,status,created_by,created_at,project_slug,project_name)
                   VALUES(?,?,?,?,?,'active',?,?,?,?) ON CONFLICT(agent_profile_id,project_id)
                   DO UPDATE SET scopes=excluded.scopes,status='active',revoked_at=NULL,project_slug=excluded.project_slug,project_name=excluded.project_name""",
                (binding_id, org["id"], profile["id"], project["id"], json.dumps(sorted(set(data["scopes"]))), actor, now, project["slug"], project["name"]),
            )
            row = connection.execute("SELECT b.*,p.slug AS project_slug,p.name AS project_name FROM agent_project_bindings b JOIN projects p ON p.id=b.project_id WHERE b.agent_profile_id=? AND b.project_id=?", (profile["id"], project["id"])).fetchone()
        return _row(row)  # type: ignore[return-value]

    def list_agent_bindings(self, actor: str, organization: str, profile_ref: str) -> list[dict[str, Any]]:
        org = self.organization_for(actor, organization)
        if not org:
            return []
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT b.*,p.slug AS project_slug,p.name AS project_name FROM agent_project_bindings b
                   JOIN agent_profiles a ON a.id=b.agent_profile_id JOIN projects p ON p.id=b.project_id
                   WHERE a.organization_id=? AND (a.id=? OR a.agent_ref=?) ORDER BY p.name""", (org["id"], profile_ref, profile_ref)
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def register_repository_binding(self, actor: str, project_id: str, data: dict[str, Any]) -> dict[str, Any]:
        fingerprint = self._repository_fingerprint(data.get("remote_locator"))
        with self.db.connect() as connection:
            organization_id = self._project_organization(connection, project_id)
            binding_id = _id()
            connection.execute(
                """INSERT INTO repository_bindings(id,organization_id,project_id,remote_fingerprint,remote_locator,root_alias,created_by)
                   VALUES(?,?,?,?,?,?,?)""",
                (binding_id, organization_id, project_id, fingerprint, data.get("remote_locator"), data.get("root_alias"), actor),
            )
            row = connection.execute("SELECT * FROM repository_bindings WHERE id=?", (binding_id,)).fetchone()
        return _row(row)  # type: ignore[return-value]

    def resolve_repository(self, actor: str, organization: str, remote_locator: str | None, root_alias: str | None) -> dict[str, Any]:
        org = self.organization_for(actor, organization)
        if not org:
            raise ValueError("workspace not found")
        fingerprint = self._repository_fingerprint(remote_locator)
        clauses, params = ["r.organization_id=?", "r.status='active'"], [org["id"]]
        matches = []
        if fingerprint:
            matches.append("r.remote_fingerprint=?"); params.append(fingerprint)
        if root_alias and not fingerprint:
            matches.append("lower(r.root_alias)=lower(?)"); params.append(root_alias.strip())
        if not matches:
            raise ValueError("remote_locator or root_alias is required")
        clauses.append(f"({' OR '.join(matches)})")
        with self.db.connect() as connection:
            rows = connection.execute(f"SELECT DISTINCT p.id,p.slug,p.name,r.remote_fingerprint,r.root_alias FROM repository_bindings r JOIN projects p ON p.id=r.project_id WHERE {' AND '.join(clauses)} ORDER BY p.name", tuple(params)).fetchall()
        candidates = [_row(row) for row in rows if self.user_can(actor, row["id"], "memory:read")]
        return {"status": "resolved" if len(candidates) == 1 else "ambiguous" if candidates else "not_found", "project": candidates[0] if len(candidates) == 1 else None, "candidates": candidates[:20]}

    def _workspace_agent(self, connection: Connection, project_id: str, agent_ref: str) -> dict[str, Any]:
        row = connection.execute(
            """SELECT a.*,b.scopes,b.project_slug,b.project_name FROM agent_profiles a
               JOIN agent_project_bindings b ON b.agent_profile_id=a.id
               WHERE b.project_id=? AND b.status='active' AND a.agent_ref=? AND a.status='active'""",
            (project_id, agent_ref),
        ).fetchone()
        if not row:
            raise ValueError("authenticated agent has no active workspace binding")
        return _row(row)  # type: ignore[return-value]

    def workspace_agent_context(self, project_id: str, agent_ref: str, limit: int = 50, policies_offset: int = 0) -> dict[str, Any]:
        bounded = max(1, min(limit, 100))
        with self.db.connect() as connection:
            me = self._workspace_agent(connection, project_id, agent_ref)
            profiles = connection.execute(
                """SELECT id,agent_ref,name,role,capabilities,working_contract,status,updated_at
                   FROM agent_profiles WHERE organization_id=? AND status='active' ORDER BY name LIMIT ?""",
                (me["organization_id"], bounded),
            ).fetchall()
            bindings = connection.execute(
                """SELECT project_id,project_slug,project_name,scopes,status FROM agent_project_bindings
                   WHERE agent_profile_id=? AND status='active' ORDER BY project_name LIMIT ?""",
                (me["id"], bounded),
            ).fetchall()
            policies = connection.execute(
                """SELECT id,policy_key,title,body,priority,version,updated_at FROM workspace_policies
                   WHERE organization_id=? AND status='active' ORDER BY priority DESC,policy_key LIMIT ? OFFSET ?""",
                (me["organization_id"], bounded + 1, max(0, policies_offset)),
            ).fetchall()
            relationships = connection.execute(
                """SELECT * FROM agent_relationships WHERE organization_id=? AND status='active'
                   AND (from_agent_ref=? OR to_agent_ref=?) ORDER BY created_at DESC LIMIT ?""",
                (me["organization_id"], agent_ref, agent_ref, bounded),
            ).fetchall()
        return {"agent": me, "project_bindings": [_row(row) for row in bindings],
                "directory": [_row(row) for row in profiles], "policies": [_row(row) for row in policies[:bounded]],
                "policies_complete": len(policies) <= bounded and policies_offset == 0,
                "policies_next_offset": policies_offset + bounded if len(policies) > bounded else None,
                "relationships": [_row(row) for row in relationships],
                "precedence": ["platform_policy", "workspace_policy", "agent_profile", "project_instructions", "current_work_item", "checkpoint", "governed_knowledge", "addressed_requests"]}

    def workspace_todo(self, project_id: str, agent_ref: str, limit: int = 100) -> list[dict[str, Any]]:
        bounded = max(1, min(limit, 200))
        with self.db.connect() as connection:
            me = self._workspace_agent(connection, project_id, agent_ref)
            if self.db.backend == "postgres":
                rows = connection.execute("SELECT * FROM continuara_workspace_todos(?)", (bounded,)).fetchall()
            else:
                rows = connection.execute(
                    """SELECT t.id,t.project_id,b.project_slug,b.project_name,t.task_number,t.title,t.status,t.priority,
                              t.progress_summary,t.next_step,t.due_at,t.updated_at
                       FROM agent_project_bindings b JOIN tasks t ON t.project_id=b.project_id
                       WHERE b.agent_profile_id=? AND b.status='active' AND b.scopes LIKE '%tasks:read%'
                         AND t.deleted_at IS NULL AND t.status NOT IN ('done','cancelled')
                         AND (t.assignee_ref=? OR t.watchers LIKE ?) ORDER BY t.priority DESC,t.updated_at DESC LIMIT ?""",
                    (me["id"], agent_ref, f'%"{agent_ref}"%', bounded),
                ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def create_workspace_policy(self, actor: str, organization: str, data: dict[str, Any]) -> dict[str, Any]:
        org = self.organization_for(actor, organization, manage=True)
        if not org:
            raise ValueError("workspace not found")
        now, policy_id = _now(), _id()
        with self.db.connect() as connection:
            current = connection.execute(
                "SELECT * FROM workspace_policies WHERE organization_id=? AND policy_key=? AND status='active' ORDER BY version DESC LIMIT 1",
                (org["id"], data["policy_key"]),
            ).fetchone()
            version = int(current["version"]) + 1 if current else 1
            if current:
                connection.execute("UPDATE workspace_policies SET status='superseded',updated_by=?,updated_at=? WHERE id=?", (actor, now, current["id"]))
            connection.execute(
                """INSERT INTO workspace_policies(id,organization_id,policy_key,title,body,priority,status,supersedes_id,version,created_by,updated_by,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,'active',?,?,?,?,?,?)""",
                (policy_id, org["id"], data["policy_key"], data["title"], data["body"], data["priority"], current["id"] if current else None, version, actor, actor, now, now),
            )
            row = connection.execute("SELECT * FROM workspace_policies WHERE id=?", (policy_id,)).fetchone()
        return _row(row)  # type: ignore[return-value]

    def create_agent_relationship(self, actor: str, organization: str, data: dict[str, Any]) -> dict[str, Any]:
        org = self.organization_for(actor, organization, manage=True)
        if not org:
            raise ValueError("workspace not found")
        if data["from_agent_ref"] == data["to_agent_ref"]:
            raise ValueError("an agent relationship requires two agents")
        with self.db.connect() as connection:
            count = connection.execute(
                "SELECT COUNT(*) AS count FROM agent_profiles WHERE organization_id=? AND agent_ref IN (?,?) AND status='active'",
                (org["id"], data["from_agent_ref"], data["to_agent_ref"]),
            ).fetchone()
            if not count or int(count["count"]) != 2:
                raise ValueError("both agents must be active in the workspace")
            relationship_id = _id()
            connection.execute(
                """INSERT INTO agent_relationships(id,organization_id,from_agent_ref,to_agent_ref,relationship_type,working_agreement,status,created_by,created_at)
                   VALUES(?,?,?,?,?,?,'active',?,?) ON CONFLICT(organization_id,from_agent_ref,to_agent_ref,relationship_type)
                   DO UPDATE SET working_agreement=excluded.working_agreement,status='active'""",
                (relationship_id, org["id"], data["from_agent_ref"], data["to_agent_ref"], data["relationship_type"], data.get("working_agreement", ""), actor, _now()),
            )
            row = connection.execute(
                "SELECT * FROM agent_relationships WHERE organization_id=? AND from_agent_ref=? AND to_agent_ref=? AND relationship_type=?",
                (org["id"], data["from_agent_ref"], data["to_agent_ref"], data["relationship_type"]),
            ).fetchone()
        return _row(row)  # type: ignore[return-value]

    def create_cross_project_handoff(self, project_id: str, from_agent_ref: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        if data.get("idempotency_key"):
            payload = {key: value for key, value in data.items() if key != "idempotency_key"}
            return self.idempotent_mutation(project_id, from_agent_ref, "workspace.handoff.create", data["idempotency_key"], payload,
                lambda: self.create_cross_project_handoff(project_id, from_agent_ref, actor, payload))
        now = _now()
        for key in ("due_at", "expires_at"):
            if data.get(key) and not _instant(data[key]):
                raise ValueError(f"{key} must be an ISO 8601 timestamp")
        with self.db.connect() as connection:
            me = self._workspace_agent(connection, project_id, from_agent_ref)
            target = connection.execute(
                """SELECT b.project_id,b.project_slug,b.project_name FROM agent_project_bindings b
                   JOIN agent_profiles a ON a.id=b.agent_profile_id WHERE a.organization_id=? AND a.agent_ref=?
                   AND a.status='active' AND b.status='active' AND (b.project_id=? OR b.project_slug=?) LIMIT 1""",
                (me["organization_id"], data["to_agent_ref"], data["target_project"], data["target_project"]),
            ).fetchone()
            if not target:
                raise ValueError("target agent is not bound to the target project")
            handoff_id = _id()
            connection.execute(
                """INSERT INTO cross_project_handoffs(id,organization_id,source_project_id,target_project_id,from_agent_ref,to_agent_ref,
                   subject,context,expected_output,status,due_at,expires_at,created_by,updated_by,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,'pending',?,?,?,?,?,?)""",
                (handoff_id, me["organization_id"], project_id, target["project_id"], from_agent_ref, data["to_agent_ref"],
                 data["subject"], data.get("context", ""), data.get("expected_output", ""), data.get("due_at"), data.get("expires_at"), actor, actor, now, now),
            )
            row = connection.execute("SELECT * FROM cross_project_handoffs WHERE id=?", (handoff_id,)).fetchone()
        return _row(row)  # type: ignore[return-value]

    def transition_cross_project_handoff(self, project_id: str, agent_ref: str, actor: str, handoff_id: str, data: dict[str, Any]) -> dict[str, Any] | None:
        transitions = {"acknowledge": "acknowledged", "complete": "completed", "decline": "declined", "cancel": "cancelled"}
        with self.db.connect() as connection:
            self._workspace_agent(connection, project_id, agent_ref)
            row = connection.execute("SELECT * FROM cross_project_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if not row:
                return None
            current = _row(row); assert current
            if agent_ref not in (current["from_agent_ref"], current["to_agent_ref"]):
                return None
            if int(current["version"]) != data["expected_version"]:
                raise ConflictError("handoff version conflict")
            action = data["action"]
            if current["status"] not in ("pending", "acknowledged"):
                raise ConflictError("handoff is terminal")
            if current.get("expires_at") and _instant(current["expires_at"]) <= datetime.now(timezone.utc):
                raise ConflictError("handoff expired")
            if action == "acknowledge" and current["status"] != "pending":
                raise ConflictError("handoff already acknowledged")
            if action == "cancel" and current["from_agent_ref"] != agent_ref:
                raise ValueError("only the sender may cancel a handoff")
            if action != "cancel" and current["to_agent_ref"] != agent_ref:
                raise ValueError("only the recipient may transition a handoff")
            if action != "cancel" and project_id != current["target_project_id"]:
                raise ValueError("use the target project's credential")
            target_task_id = current.get("target_task_id")
            if data.get("target_task"):
                ref = data["target_task"]
                task = connection.execute("SELECT id FROM tasks WHERE project_id=? AND (id=? OR task_number=?) AND deleted_at IS NULL",
                    (project_id, ref, int(ref.removeprefix("TASK-")) if ref.removeprefix("TASK-").isdigit() else -1)).fetchone()
                if not task:
                    raise ValueError("target task not found")
                target_task_id = task["id"]
            if action == "complete" and not data.get("response", "").strip():
                raise ValueError("completion requires a result")
            changed = connection.execute(
                "UPDATE cross_project_handoffs SET status=?,response=?,updated_by=?,updated_at=?,target_task_id=?,version=version+1 WHERE id=? AND version=?",
                (transitions[action], data.get("response", ""), actor, _now(), target_task_id, handoff_id, data["expected_version"]),
            )
            if changed.rowcount != 1:
                raise ConflictError("handoff version conflict")
            updated = connection.execute("SELECT * FROM cross_project_handoffs WHERE id=?", (handoff_id,)).fetchone()
        return _row(updated)

    def create_agent_message(self, project_id: str, from_agent_ref: str, actor: str, data: dict[str, Any]) -> dict[str, Any]:
        if data.get("expires_at") and not _instant(data["expires_at"]):
            raise ValueError("expires_at must be an ISO 8601 timestamp")
        expires_at = data.get("expires_at") or (datetime.now(timezone.utc) + timedelta(days=7)).isoformat().replace("+00:00", "Z")
        with self.db.connect() as connection:
            me = self._workspace_agent(connection, project_id, from_agent_ref)
            target = connection.execute("SELECT 1 FROM agent_profiles WHERE organization_id=? AND agent_ref=? AND status='active'", (me["organization_id"], data["to_agent_ref"])).fetchone()
            if not target:
                raise ValueError("target agent is not active in the workspace")
            if data.get("reply_to"):
                parent = connection.execute("SELECT * FROM agent_messages WHERE id=? AND organization_id=?", (data["reply_to"], me["organization_id"])).fetchone()
                if not parent or parent["from_agent_ref"] != data["to_agent_ref"] or parent["to_agent_ref"] != from_agent_ref:
                    raise ValueError("reply must address the original sender")
            message_id, now = _id(), _now()
            connection.execute(
                """INSERT INTO agent_messages(id,organization_id,from_agent_ref,to_agent_ref,kind,subject,body,status,expires_at,created_by,created_at,reply_to)
                   VALUES(?,?,?,?,?,?,?,'unread',?,?,?,?)""",
                (message_id, me["organization_id"], from_agent_ref, data["to_agent_ref"], data["kind"], data.get("subject", ""), data["body"], expires_at, actor, now, data.get("reply_to")),
            )
            row = connection.execute("SELECT * FROM agent_messages WHERE id=?", (message_id,)).fetchone()
        return _row(row)  # type: ignore[return-value]

    def workspace_inbox(self, project_id: str, agent_ref: str, limit: int = 50) -> dict[str, Any]:
        bounded, now = max(1, min(limit, 100)), _now()
        with self.db.connect() as connection:
            me = self._workspace_agent(connection, project_id, agent_ref)
            handoffs = connection.execute(
                """SELECT * FROM cross_project_handoffs WHERE organization_id=? AND (to_agent_ref=? OR from_agent_ref=?)
                   AND status IN ('pending','acknowledged','completed') AND (expires_at IS NULL OR expires_at>?) ORDER BY updated_at DESC LIMIT ?""",
                (me["organization_id"], agent_ref, agent_ref, now, bounded),
            ).fetchall()
            messages = connection.execute(
                """SELECT * FROM agent_messages WHERE organization_id=? AND (to_agent_ref=? OR from_agent_ref=?)
                   AND status<>'archived' AND (expires_at IS NULL OR expires_at>?) ORDER BY created_at DESC LIMIT ?""",
                (me["organization_id"], agent_ref, agent_ref, now, bounded),
            ).fetchall()
        return {"handoffs": [_row(row) for row in handoffs], "messages": [_row(row) for row in messages]}

    def transition_agent_message(self, project_id: str, agent_ref: str, message_id: str, next_status: str) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            self._workspace_agent(connection, project_id, agent_ref)
            row = connection.execute("SELECT * FROM agent_messages WHERE id=? AND to_agent_ref=?", (message_id, agent_ref)).fetchone()
            if not row:
                return None
            connection.execute("UPDATE agent_messages SET status=? WHERE id=?", (next_status, message_id))
            updated = connection.execute("SELECT * FROM agent_messages WHERE id=?", (message_id,)).fetchone()
        return _row(updated)

    def list_audit_events(self, user_id: str, project_id: str, limit: int = 100) -> list[dict[str, Any]]:
        if not self.user_can(user_id, project_id, "audit:read"):
            return []
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM audit_events WHERE project_id=? ORDER BY created_at DESC LIMIT ?",
                (project_id, limit),
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def organization_for(self, user_id: str, organization: str, manage: bool = False) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            row = connection.execute(
                """SELECT o.*,m.role AS membership_role FROM organizations o
                   JOIN organization_memberships m ON m.organization_id=o.id
                   WHERE m.user_id=? AND (o.id=? OR o.slug=?)""",
                (user_id, organization, organization),
            ).fetchone()
        value = _row(row)
        if manage and value and value["membership_role"] not in ("owner", "admin"):
            return None
        return value

    def create_organization_user(self, actor: str, organization: str, name: str, role: str) -> dict[str, Any]:
        if role not in {"admin", "member", "auditor"}:
            raise ValueError("invalid organization role")
        org = self.organization_for(actor, organization, manage=True)
        if not org:
            raise ValueError("organization not found")
        user_id = _id()
        with self.db.connect() as connection:
            connection.execute("INSERT INTO users(id,name) VALUES(?,?)", (user_id, name))
            connection.execute(
                "INSERT INTO organization_memberships(organization_id,user_id,role) VALUES(?,?,?)",
                (org["id"], user_id, role),
            )
            self._audit(connection, org["id"], None, actor, "organization.user_created", "user", user_id, {"role": role})
        return {"id": user_id, "name": name, "organization_id": org["id"], "role": role}

    def create_team(self, actor: str, organization: str, slug: str, name: str) -> dict[str, Any]:
        org = self.organization_for(actor, organization, manage=True)
        if not org:
            raise ValueError("organization not found")
        team_id = _id()
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO teams(id,organization_id,slug,name,created_by) VALUES(?,?,?,?,?)",
                (team_id, org["id"], slug, name, actor),
            )
            connection.execute("INSERT INTO team_memberships(team_id,user_id,role) VALUES(?,?,?)", (team_id, actor, "manager"))
            self._audit(connection, org["id"], None, actor, "team.created", "team", team_id, {"slug": slug})
        return self.get_team(actor, team_id)  # type: ignore[return-value]

    def get_team(self, user_id: str, team: str) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            row = connection.execute(
                """SELECT DISTINCT t.* FROM teams t JOIN organization_memberships om ON om.organization_id=t.organization_id
                   WHERE om.user_id=? AND (t.id=? OR t.slug=?)""",
                (user_id, team, team),
            ).fetchone()
        return _row(row)

    def list_teams(self, user_id: str, organization: str) -> list[dict[str, Any]]:
        org = self.organization_for(user_id, organization)
        if not org:
            return []
        with self.db.connect() as connection:
            rows = connection.execute("SELECT * FROM teams WHERE organization_id=? ORDER BY created_at", (org["id"],)).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def list_team_members(self, user_id: str, team: str) -> list[dict[str, Any]]:
        value = self.get_team(user_id, team)
        if not value:
            return []
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT u.id,u.name,m.role,m.created_at FROM team_memberships m
                   JOIN users u ON u.id=m.user_id WHERE m.team_id=? ORDER BY m.created_at""",
                (value["id"],),
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def add_team_member(self, actor: str, team: str, user_id: str, role: str) -> dict[str, Any]:
        if role not in {"manager", "member"}:
            raise ValueError("invalid team role")
        value = self.get_team(actor, team)
        if not value or not self.organization_for(actor, value["organization_id"], manage=True):
            raise ValueError("team not found")
        if not self.organization_for(user_id, value["organization_id"]):
            raise ValueError("user is not an organization member")
        with self.db.connect() as connection:
            connection.execute(
                "INSERT INTO team_memberships(team_id,user_id,role) VALUES(?,?,?) ON CONFLICT(team_id,user_id) DO UPDATE SET role=excluded.role",
                (value["id"], user_id, role),
            )
            self._audit(connection, value["organization_id"], None, actor, "team.member_added", "team", value["id"], {"user_id": user_id, "role": role})
        return {"team_id": value["id"], "user_id": user_id, "role": role}

    def remove_team_member(self, actor: str, team: str, user_id: str) -> bool:
        value = self.get_team(actor, team)
        if not value or not self.organization_for(actor, value["organization_id"], manage=True):
            return False
        with self.db.connect() as connection:
            cursor = connection.execute("DELETE FROM team_memberships WHERE team_id=? AND user_id=?", (value["id"], user_id))
            if cursor.rowcount:
                self._audit(connection, value["organization_id"], None, actor, "team.member_removed", "team", value["id"], {"user_id": user_id})
            return cursor.rowcount == 1

    def grant_project(self, actor: str, project: str, role: str, user_id: str | None = None, team_id: str | None = None) -> dict[str, Any]:
        if role not in PROJECT_ROLES or (user_id is None) == (team_id is None):
            raise ValueError("invalid project grant")
        value = self.get_project(actor, project)
        if not value or not self.user_can(actor, value["id"], "project:manage"):
            raise ValueError("project not found")
        if user_id and not self.organization_for(user_id, value["organization_id"]):
            raise ValueError("user is not an organization member")
        if team_id:
            team = self.get_team(actor, team_id)
            if not team or team["organization_id"] != value["organization_id"]:
                raise ValueError("team not found")
        grant_id = _id()
        with self.db.connect() as connection:
            if user_id:
                connection.execute(
                    """INSERT INTO project_grants(id,project_id,user_id,role,created_by) VALUES(?,?,?,?,?)
                       ON CONFLICT(project_id,user_id) DO UPDATE SET role=excluded.role,created_by=excluded.created_by""",
                    (grant_id, value["id"], user_id, role, actor),
                )
            else:
                connection.execute(
                    """INSERT INTO project_grants(id,project_id,team_id,role,created_by) VALUES(?,?,?,?,?)
                       ON CONFLICT(project_id,team_id) DO UPDATE SET role=excluded.role,created_by=excluded.created_by""",
                    (grant_id, value["id"], team_id, role, actor),
                )
            self._audit(connection, value["organization_id"], value["id"], actor, "project.grant_updated", "project", value["id"], {"user_id": user_id, "team_id": team_id, "role": role})
        return {"project_id": value["id"], "user_id": user_id, "team_id": team_id, "role": role}

    def create_project_invite(self, actor: str, project: str, project_role: str, ttl_days: int, recipient_email: str | None = None) -> dict[str, Any]:
        if project_role not in PROJECT_ROLES:
            raise ValueError("invalid project role")
        value = self.get_project(actor, project)
        if not value or not self.user_can(actor, value["id"], "project:manage"):
            raise ValueError("project not found")
        invite_id, secret = secrets.token_hex(12), secrets.token_urlsafe(32)
        expires_at = (datetime.now(timezone.utc) + timedelta(days=ttl_days)).isoformat().replace("+00:00", "Z")
        with self.db.connect() as connection:
            connection.execute(
                """INSERT INTO project_invites(id,project_id,organization_id,project_role,organization_role,secret_hash,max_uses,expires_at,created_by,recipient_email,delivery_status)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (invite_id, value["id"], value["organization_id"], project_role, "member", secret_digest("project-invite", secret, self.pepper), 1, expires_at, actor, recipient_email, "pending" if recipient_email else "not_requested"),
            )
            self._audit(connection, value["organization_id"], value["id"], actor, "project.invite_created", "project_invite", invite_id, {"project_role": project_role, "expires_at": expires_at})
        return {"id": invite_id, "project_id": value["id"], "project_name": value["name"], "project_role": project_role, "expires_at": expires_at, "recipient_email": recipient_email, "secret": secret}

    def list_project_invites(self, actor: str, project: str) -> list[dict[str, Any]]:
        value = self.get_project(actor, project)
        if not value or not self.user_can(actor, value["id"], "project:manage"):
            return []
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT i.id,i.project_id,i.project_role,i.recipient_email,i.expires_at,i.revoked_at,i.uses,i.max_uses,
                          i.last_accepted_at,i.created_by,i.created_at,i.delivery_status,i.delivery_attempts,i.last_delivery_at,i.last_delivery_error,u.name AS created_by_name
                   FROM project_invites i JOIN users u ON u.id=i.created_by
                   WHERE i.project_id=? ORDER BY i.created_at DESC""", (value["id"],),
            ).fetchall()
        now = _now()
        result = []
        for row in rows:
            item = _row(row)
            assert item
            item["status"] = "revoked" if item["revoked_at"] else "accepted" if item["uses"] >= item["max_uses"] else "expired" if item["expires_at"] <= now else "pending"
            result.append(item)
        return result

    def record_project_invite_delivery(self, actor: str, project: str, invite_id: str, delivered: bool, error: str | None = None) -> bool:
        value = self.get_project(actor, project)
        if not value or not self.user_can(actor, value["id"], "project:manage"):
            return False
        now = _now()
        with self.db.connect() as connection:
            cursor = connection.execute(
                """UPDATE project_invites SET delivery_status=?,delivery_attempts=delivery_attempts+1,
                          last_delivery_at=?,last_delivery_error=? WHERE id=? AND project_id=? AND revoked_at IS NULL""",
                ("sent" if delivered else "failed", now, None if delivered else (error or "temporary delivery failure")[:1000], invite_id, value["id"]),
            )
            if cursor.rowcount:
                self._audit(connection, value["organization_id"], value["id"], actor, "project.invite_delivery_succeeded" if delivered else "project.invite_delivery_failed", "project_invite", invite_id, {})
            return cursor.rowcount == 1

    def project_invite_recipient_matches(self, user_id: str, invite_id: str, secret: str) -> bool:
        digest = secret_digest("project-invite", secret, self.pepper)
        with self.db.connect() as connection:
            if isinstance(self.db, PostgresDatabase):
                row = connection.execute("SELECT continuara_project_invite_recipient_matches(?,?,?) AS matches", (invite_id, digest, user_id)).fetchone()
                return bool(row and row["matches"])
            row = connection.execute(
                """SELECT i.recipient_email,u.email,u.email_verified_at FROM project_invites i JOIN users u ON u.id=?
                   WHERE i.id=? AND i.secret_hash=? AND i.revoked_at IS NULL AND i.uses<i.max_uses AND i.expires_at>?""",
                (user_id, invite_id, digest, _now()),
            ).fetchone()
            return bool(row and (not row["recipient_email"] or (row["email_verified_at"] and (row["email"] or "").lower() == row["recipient_email"].lower())))

    def revoke_project_invite(self, actor: str, project: str, invite_id: str) -> bool:
        value = self.get_project(actor, project)
        if not value or not self.user_can(actor, value["id"], "project:manage"):
            return False
        now = _now()
        with self.db.connect() as connection:
            cursor = connection.execute(
                "UPDATE project_invites SET revoked_at=?,revoked_by=? WHERE id=? AND project_id=? AND revoked_at IS NULL AND uses<max_uses",
                (now, actor, invite_id, value["id"]),
            )
            if cursor.rowcount:
                self._audit(connection, value["organization_id"], value["id"], actor, "project.invite_revoked", "project_invite", invite_id, {})
            return cursor.rowcount == 1

    def preview_project_invite(self, invite_id: str, secret: str) -> dict[str, Any] | None:
        digest = secret_digest("project-invite", secret, self.pepper)
        with self.db.connect() as connection:
            if isinstance(self.db, PostgresDatabase):
                row = connection.execute("SELECT * FROM continuara_project_invite_preview(?,?)", (invite_id, digest)).fetchone()
            else:
                row = connection.execute(
                    """SELECT i.id AS invite_id,o.name AS workspace_name,p.name AS project_name,i.project_role,i.expires_at,u.name AS inviter_name
                       FROM project_invites i JOIN projects p ON p.id=i.project_id JOIN organizations o ON o.id=i.organization_id
                       JOIN users u ON u.id=i.created_by WHERE i.id=? AND i.secret_hash=? AND i.revoked_at IS NULL
                       AND i.uses<i.max_uses AND i.expires_at>?""", (invite_id, digest, _now()),
                ).fetchone()
        return _row(row)

    def accept_project_invite(self, user_id: str, invite_id: str, secret: str) -> dict[str, Any] | None:
        digest, now = secret_digest("project-invite", secret, self.pepper), _now()
        with self.db.connect() as connection:
            if isinstance(self.db, PostgresDatabase):
                return _row(connection.execute("SELECT * FROM continuara_project_invite_accept(?,?,?)", (invite_id, digest, user_id)).fetchone())
            invite = connection.execute(
                """SELECT * FROM project_invites WHERE id=? AND secret_hash=? AND revoked_at IS NULL
                   AND uses<max_uses AND expires_at>?""", (invite_id, digest, now),
            ).fetchone()
            if not invite:
                return None
            connection.execute("INSERT OR IGNORE INTO organization_memberships(organization_id,user_id,role) VALUES(?,?,?)", (invite["organization_id"], user_id, "member"))
            connection.execute(
                "INSERT OR IGNORE INTO project_grants(id,project_id,user_id,role,created_by) VALUES(?,?,?,?,?)",
                (_id(), invite["project_id"], user_id, invite["project_role"], invite["created_by"]),
            )
            cursor = connection.execute("UPDATE project_invites SET uses=uses+1,last_accepted_at=? WHERE id=? AND uses<max_uses", (now, invite_id))
            if cursor.rowcount != 1:
                raise ConflictError("invitation has already been used")
            project = connection.execute(
                """SELECT p.id AS project_id,p.slug AS project_slug,p.name AS project_name,o.name AS workspace_name,g.role AS project_role
                   FROM projects p JOIN organizations o ON o.id=p.organization_id JOIN project_grants g ON g.project_id=p.id AND g.user_id=?
                   WHERE p.id=?""", (user_id, invite["project_id"]),
            ).fetchone()
            self._audit(connection, invite["organization_id"], invite["project_id"], user_id, "project.invite_accepted", "project_invite", invite_id, {"project_role": project["project_role"]})
        return _row(project)

    def list_project_grants(self, actor: str, project: str) -> list[dict[str, Any]]:
        value = self.get_project(actor, project)
        if not value or not self.user_can(actor, value["id"], "project:manage"):
            return []
        with self.db.connect() as connection:
            rows = connection.execute(
                """SELECT g.id,g.project_id,g.user_id,u.name AS user_name,g.team_id,t.name AS team_name,
                          g.role,g.created_by,g.created_at FROM project_grants g
                   LEFT JOIN users u ON u.id=g.user_id LEFT JOIN teams t ON t.id=g.team_id
                   WHERE g.project_id=? ORDER BY g.created_at""",
                (value["id"],),
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def revoke_project_grant(self, actor: str, project: str, subject_type: str, subject_id: str) -> bool:
        value = self.get_project(actor, project)
        if not value or not self.user_can(actor, value["id"], "project:manage") or subject_type not in {"user", "team"}:
            return False
        column = "user_id" if subject_type == "user" else "team_id"
        if subject_type == "user" and subject_id == value["owner_id"]:
            raise ValueError("owner project grant cannot be revoked")
        with self.db.connect() as connection:
            cursor = connection.execute(f"DELETE FROM project_grants WHERE project_id=? AND {column}=?", (value["id"], subject_id))
            if cursor.rowcount:
                self._audit(connection, value["organization_id"], value["id"], actor, "project.grant_revoked", "project", value["id"], {"subject_type": subject_type, "subject_id": subject_id})
            return cursor.rowcount == 1

    def create_product_feedback(self, sender_user_id: str, sender_principal_id: str, data: dict[str, Any], idempotency_key: str | None = None) -> dict[str, Any]:
        if idempotency_key and not re.fullmatch(r"[A-Za-z0-9._:-]{8,128}", idempotency_key):
            raise ValueError("Idempotency-Key must be 8-128 safe characters")
        request_hash = hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        feedback_id, now = _id(), _now()
        with self.db.connect() as connection:
            if idempotency_key:
                existing = connection.execute(
                    "SELECT * FROM product_feedback WHERE sender_principal_id=? AND idempotency_key=?",
                    (sender_principal_id, idempotency_key),
                ).fetchone()
                if existing:
                    if existing["request_hash"] != request_hash:
                        raise ConflictError("Idempotency-Key was already used with a different request")
                    return _row(existing)  # type: ignore[return-value]
            if isinstance(self.db, PostgresDatabase):
                connection.execute("SELECT pg_advisory_xact_lock(hashtext('continuara-product-feedback-number'))")
            number = int(connection.execute("SELECT COALESCE(MAX(feedback_number),0)+1 AS value FROM product_feedback").fetchone()["value"])
            connection.execute(
                """INSERT INTO product_feedback(
                       id,feedback_number,sender_user_id,sender_principal_id,category,component,severity,summary,details,
                       reproduction_steps,expected_behavior,client_version,source_ref,idempotency_key,request_hash,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (feedback_id, number, sender_user_id, sender_principal_id, data["category"], data["component"], data["severity"],
                 data["summary"], data["details"], json.dumps(data["reproduction_steps"], ensure_ascii=False), data["expected_behavior"],
                 data["client_version"], data.get("source_ref"), idempotency_key, request_hash, now, now),
            )
            connection.execute(
                "INSERT INTO product_feedback_events(id,feedback_id,event_type,payload,actor_id,created_at) VALUES(?,?,?,?,?,?)",
                (_id(), feedback_id, "submitted", json.dumps({"category": data["category"], "component": data["component"], "severity": data["severity"]}), sender_user_id, now),
            )
            row = connection.execute("SELECT * FROM product_feedback WHERE id=?", (feedback_id,)).fetchone()
        return _row(row)  # type: ignore[return-value]

    def list_product_feedback(self, sender_principal_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM product_feedback WHERE sender_principal_id=? ORDER BY created_at DESC LIMIT ?",
                (sender_principal_id, max(1, min(limit, 200))),
            ).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def feedback_cycle(self, project_id: str, sender_user_id: str, sender_principal_id: str, limit: int = 100) -> dict[str, Any]:
        """Return one bounded projection while preserving project/platform lifecycles."""
        project_defects = [item for item in self.list_tasks(project_id, limit=min(limit, 500)) if item.get("work_kind") == "defect" and item.get("created_by") == sender_user_id]
        platform_reports = self.list_product_feedback(sender_principal_id, limit)
        items = [{
            "scope": "project", "ref": item["key"], "title": item["title"], "status": item["status"],
            "severity": (item.get("defect") or {}).get("severity", "medium"), "duplicate_of": item.get("duplicate_of"),
            "updated_at": item["updated_at"],
        } for item in project_defects] + [{
            "scope": "platform", "ref": f"FB-{item['feedback_number']}", "title": item["summary"], "status": item["status"],
            "severity": item["severity"], "operator_note": item.get("operator_note", ""), "updated_at": item["updated_at"],
        } for item in platform_reports]
        items.sort(key=lambda item: (item.get("updated_at") or "", item["ref"]), reverse=True)
        return {"items": items[: max(1, min(limit, 200))], "counts": {"project_defects": len(project_defects), "platform_feedback": len(platform_reports)}, "bounded": True}

    def list_all_product_feedback(self, feedback_status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        clauses, params = [], []
        if feedback_status:
            clauses.append("status=?"); params.append(feedback_status)
        params.append(max(1, min(limit, 500)))
        sql = "SELECT * FROM product_feedback" + (" WHERE " + " AND ".join(clauses) if clauses else "") + " ORDER BY created_at DESC LIMIT ?"
        with self.db.connect() as connection:
            rows = connection.execute(sql, tuple(params)).fetchall()
        return [_row(row) for row in rows]  # type: ignore[misc]

    def triage_product_feedback(self, feedback_id: str, actor: str, data: dict[str, Any]) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            current = connection.execute("SELECT * FROM product_feedback WHERE id=?", (feedback_id,)).fetchone()
            if not current:
                return None
            if int(current["version"]) != int(data["expected_version"]):
                raise ConflictError("Feedback changed; reload before triage")
            now = _now()
            cursor = connection.execute(
                "UPDATE product_feedback SET status=?,operator_note=?,version=version+1,updated_at=? WHERE id=? AND version=?",
                (data["status"], data["operator_note"], now, feedback_id, data["expected_version"]),
            )
            if cursor.rowcount != 1:
                raise ConflictError("Feedback changed; reload before triage")
            connection.execute(
                "INSERT INTO product_feedback_events(id,feedback_id,event_type,payload,actor_id,created_at) VALUES(?,?,?,?,?,?)",
                (_id(), feedback_id, "triaged", json.dumps({"status": data["status"]}, ensure_ascii=False), actor, now),
            )
            row = connection.execute("SELECT * FROM product_feedback WHERE id=?", (feedback_id,)).fetchone()
        return _row(row)

    @staticmethod
    def _audit(connection: Connection, organization_id: str, project_id: str | None, actor: str, action: str, target_type: str, target_id: str, summary: dict[str, Any]) -> None:
        connection.execute(
            "INSERT INTO audit_events(id,organization_id,project_id,actor_id,action,target_type,target_id,summary) VALUES(?,?,?,?,?,?,?,?)",
            (_id(), organization_id, project_id, actor, action, target_type, target_id, json.dumps(summary, ensure_ascii=False)),
        )

    @staticmethod
    def _project_organization(connection: Connection, project_id: str) -> str:
        row = connection.execute("SELECT organization_id FROM projects WHERE id=?", (project_id,)).fetchone()
        if not row or not row["organization_id"]:
            raise ValueError("project organization not found")
        return str(row["organization_id"])
