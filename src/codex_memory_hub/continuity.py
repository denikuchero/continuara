"""Bounded, non-authoritative continuity diagnostics over authorized project state."""
from datetime import datetime, timedelta, timezone


def review(store, project_id, principal_ref, limit=10):
    limit = max(1, min(int(limit), 20))
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=7)).isoformat().replace('+00:00', 'Z')
    warnings = []
    tasks = store.list_tasks(project_id, limit=500, exclude_closed=True)
    for task in tasks:
        if len(warnings) >= limit:
            break
        reason = None
        if task['status'] == 'in_progress' and not task.get('progress_summary'):
            reason = 'missing_progress'
        elif task['updated_at'] < cutoff:
            reason = 'not_updated_7_days'
        if reason:
            warnings.append({'kind': 'task', 'id': task['id'], 'key': task['key'],
                             'title': store._context_text(task['title'], 160), 'reason': reason,
                             'next_action': 'Read task_workflow_get; verify evidence before changing status.'})
    with store.db.connect() as connection:
        guides = connection.execute(
            """SELECT d.id,d.title,d.updated_at FROM document_nodes d WHERE d.project_id=?
               AND d.kind='page' AND d.status='active' AND (d.updated_at<? OR EXISTS (
                 SELECT 1 FROM tasks t WHERE t.id=d.work_item_id AND t.project_id=d.project_id
                 AND t.deleted_at IS NULL AND t.updated_at>d.updated_at AND t.status='done'))
               ORDER BY d.updated_at,d.id LIMIT ?""", (project_id, cutoff, limit),
        ).fetchall()
        runs = connection.execute(
            """SELECT r.id,r.task_id,r.heartbeat_at,r.lease_expires_at,t.task_number,t.title
               FROM runs r JOIN tasks t ON t.id=r.task_id AND t.project_id=r.project_id
               WHERE r.project_id=? AND r.status='running' AND t.deleted_at IS NULL
               ORDER BY r.lease_expires_at,r.id LIMIT ?""", (project_id, limit),
        ).fetchall()
    for row in guides:
        warnings.append({'kind': 'guide', 'id': row['id'], 'title': store._context_text(row['title'], 160),
                         'reason': 'age_or_newer_linked_outcome',
                         'next_action': 'Read document_get and linked current work; propose a reviewed update, never overwrite automatically.'})
    leases = []
    stamp = now.isoformat().replace('+00:00', 'Z')
    for row in runs:
        expired = not row['lease_expires_at'] or row['lease_expires_at'] <= stamp
        leases.append({'id': row['id'], 'task': f"TASK-{row['task_number']}",
                       'title': store._context_text(row['title'], 160), 'heartbeat_at': row['heartbeat_at'],
                       'state': 'expired' if expired else 'leased',
                       'next_action': 'Start a new Run on the selected task; expiry is recorded automatically.' if expired else
                                      'Do not take over silently. Owner may release the exact run after confirming the old worker has stopped.'})
    return {'method': 'continuity-review-v1', 'generated_at': stamp,
            'advisory_only': True, 'age_is_not_proof_of_obsolescence': True,
            'warnings': warnings, 'runs': leases,
            'selection': selection(store, project_id, principal_ref),
            'bounded_scan': {'open_tasks': len(tasks), 'task_limit': 500, 'possibly_truncated': len(tasks) == 500},
            'source_check': 'Use resource_access_check from the installed local bridge; the server cannot verify files on your machine.'}


def selection(store, project_id, principal_ref, query='', explicit=None):
    if explicit:
        return {'mode': 'explicit', 'requires_choice': False, 'candidates': []}
    ranked = store._rank_context_tasks(project_id, query, principal_ref, 3)
    scores = [int(reason.rsplit('score ', 1)[1]) for _, reason in ranked]
    ambiguous = len(scores) > 1 and scores[0] - scores[1] <= 6
    return {'mode': 'choose' if ambiguous else 'suggestion' if ranked else 'empty',
            'requires_choice': ambiguous,
            'ambiguity_threshold': 6,
            'candidates': [{'id': task['id'], 'key': task['key'], 'score': scores[index],
                            'title': store._context_text(task['title'], 100)} for index, (task, _) in enumerate(ranked[:2])],
            'next_action': 'Ask which task to continue, unless the user already assigned one; request focus_task explicitly.' if ambiguous else
                           'Suggestion only; the user assignment takes precedence.'}


def resource_access_target(store, project_id, resource_id):
    with store.db.connect() as connection:
        row = connection.execute(
            'SELECT id,locator,version FROM resources WHERE id=? AND project_id=? AND deleted_at IS NULL AND status=\'active\'',
            (resource_id, project_id),
        ).fetchone()
    if not row:
        raise ValueError('active resource not found')
    return {'resource_id': row['id'], 'resource_version': row['version'], 'locator': row['locator'],
            'status': 'requires_local_connector', 'scope': 'calling_harness_only',
            'next_action': 'Use the updated Continuara local bridge; the server never opens this source.'}
