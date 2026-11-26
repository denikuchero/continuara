#!/usr/bin/env python3
"""Deterministic product-quality benchmark for Continuara retrieval.

This is intentionally not a load or scale test. It builds a disposable SQLite
project, asks stable questions and fails when task/knowledge/resource selection,
isolation or the Context Packet budget regresses.
"""

from __future__ import annotations

import argparse
import json
import statistics
import tempfile
import time
from pathlib import Path
from typing import Any

from codex_memory_hub.db import Database
from codex_memory_hub.store import Store


TASK_FIXTURES = [
    ("aurora ledger reconcile", "Reconcile the Aurora ledger"),
    ("beacon webhook retry", "Repair Beacon webhook retries"),
    ("cobalt invoice export", "Build Cobalt invoice export"),
    ("delta access review", "Complete Delta access review"),
    ("ember backup restore", "Verify Ember backup restore"),
    ("falcon schema migration", "Plan Falcon schema migration"),
    ("garden payment audit", "Audit Garden payment records"),
    ("harbor certificate renewal", "Renew Harbor certificates"),
    ("indigo mobile onboarding", "Improve Indigo mobile onboarding"),
    ("juniper release checklist", "Complete Juniper release checklist"),
]

MEMORY_FIXTURES = [
    ("нужно ли согласование перед production deploy Kestrel", "Kestrel deployment policy", "Production deploy Kestrel requires review."),
    ("какая база данных canonical production storage Lilac", "Lilac database decision", "PostgreSQL is canonical production storage for Lilac."),
    ("какой часовой пояс используется для расписания Marble", "Marble timezone preference", "Marble schedules use Europe Moscow timezone."),
    ("как сохраняется аудит изменений Nectar", "Nectar audit procedure", "Nectar changes retain attributable audit events."),
    ("что проверять после изменения backup Opal", "Opal backup lesson", "Verify an Opal restore after every backup change."),
    ("какая identity нужна агентам Pearl", "Pearl identity fact", "Pearl agents use project bound identities."),
    ("кто проверяет migrations Quartz", "Quartz review decision", "Quartz migrations require human review."),
    ("как собирать короткий context packet Raven", "Raven context procedure", "Raven packets use progressive disclosure."),
    ("можно ли сохранять полные чаты Saffron", "Saffron privacy rule", "Saffron never stores complete chat transcripts."),
    ("как исправлять ошибочные записи Tundra", "Tundra recovery lesson", "Tundra corrections use reversible trash first."),
]

RESOURCE_FIXTURES = [
    ("где инструкция по backup restore и incidents Umber", "Umber operations runbook", "Backup restore and incident procedures."),
    ("где посмотреть REST MCP endpoints Violet", "Violet API reference", "REST and MCP endpoint contracts."),
    ("документ про service boundaries storage model Willow", "Willow architecture", "Service boundaries and storage model."),
    ("правила authorization tokens tenant isolation Xenon", "Xenon security guide", "Authorization tokens and tenant isolation."),
    ("как подключить новый harness Yarrow", "Yarrow onboarding", "Harness connection instructions."),
    ("описание task checkpoint closeout Zenith", "Zenith workflow guide", "Task checkpoint and closeout lifecycle."),
    ("как устроены memory provenance review Acorn", "Acorn knowledge guide", "Memory provenance and review lifecycle."),
    ("где каталог источников L0 L1 L2 Birch", "Birch resource catalog", "L0 L1 and L2 source navigation."),
    ("инструкция корзина и восстановление Cedar", "Cedar recovery guide", "Trash and restoration procedures."),
    ("чеклист проверки релиза Dahlia", "Dahlia release guide", "Release verification checklist."),
]


def seed() -> tuple[tempfile.TemporaryDirectory[str], Store, str, str, list[dict[str, Any]]]:
    temporary = tempfile.TemporaryDirectory(prefix="continuara-retrieval-")
    database = Database(Path(temporary.name) / "benchmark.db")
    database.initialize()
    store = Store(database, "benchmark-pepper")
    account = store.register_human(
        "benchmark", "benchmark password 2026", "Benchmark Owner", "Benchmark Org",
        "Retrieval Fixture", 1, "benchmark",
    )
    project_id, actor = account["project_id"], account["user_id"]
    store.update_project(actor, project_id, {"instructions": "Authoritative fixture instruction: use PostgreSQL and never store full transcripts."})
    cases: list[dict[str, Any]] = []

    for query, title in TASK_FIXTURES:
        item = store.create_task(project_id, actor, {
            "title": title, "description": f"Work item for {query}", "status": "ready",
            "priority": 2, "next_step": f"Continue {query}", "type": "task",
            "acceptance_criteria": [f"Finish {query}"], "dependencies": [],
            "watchers": [], "assignee_ref": "harness:codex", "due_at": None,
        })
        cases.append({"kind": "task", "query": query, "expected_id": item["id"], "expected_title": title})

    for query, title, body in MEMORY_FIXTURES:
        item = store.create_memory(project_id, actor, {
            "kind": "decision", "title": title, "body": body,
            "status": "confirmed", "confidence": 1.0, "source_ref": "benchmark:authoritative",
            "tags": ["benchmark"],
        })
        cases.append({"kind": "memory", "query": query, "expected_id": item["id"], "expected_title": title})

    for ordinal, (query, title, abstract) in enumerate(RESOURCE_FIXTURES, 1):
        item = store.create_resource(project_id, actor, {
            "kind": "document", "title": title, "locator": f"repo:benchmark/resource-{ordinal}.md",
            "l0_abstract": abstract, "l1_overview": f"Authoritative overview for {title}.",
            "fingerprint": None, "metadata": {"fixture": True},
        })
        cases.append({"kind": "resource", "query": query, "expected_id": item["id"], "expected_title": title})

    superseded = store.create_memory(project_id, actor, {
        "kind": "decision", "title": "Obsolete storage decision",
        "body": "SQLite is canonical production storage for Lilac.",
        "status": "superseded", "confidence": 1.0, "source_ref": "benchmark:obsolete",
        "tags": ["obsoletecurrenttruth"],
    })
    foreign = store.create_project(actor, {"name": "Forbidden Fixture", "slug": "forbidden", "instructions": "FOREIGN_SECRET_MARKER", "organization": None})
    store.create_memory(foreign["id"], actor, {
        "kind": "fact", "title": "FOREIGN_SECRET_MARKER", "body": "FOREIGN_SECRET_MARKER must never cross projects.",
        "status": "confirmed", "confidence": 1.0, "source_ref": "benchmark:foreign", "tags": ["FOREIGN_SECRET_MARKER"],
    })
    return temporary, store, project_id, superseded["id"], cases


def run_benchmark() -> dict[str, Any]:
    temporary, store, project_id, superseded_id, cases = seed()
    results: list[dict[str, Any]] = []
    try:
        for case in cases:
            started = time.perf_counter()
            packet = store.context_packet(project_id, "harness:codex", case["query"], None, None, 8, 8, 8, 6, 12_000)
            elapsed_ms = (time.perf_counter() - started) * 1000
            encoded = json.dumps(packet, ensure_ascii=False, separators=(",", ":"))
            focus_id = (packet["active_work"].get("focus") or {}).get("id")
            knowledge_ids = [item["id"] for item in packet["relevant_knowledge"][:5]]
            resource_ids = [item["id"] for item in packet["relevant_resources"][:5]]
            passed = {
                "task_top1": case["kind"] != "task" or focus_id == case["expected_id"],
                "knowledge_top5": case["kind"] != "memory" or case["expected_id"] in knowledge_ids,
                "resource_top5": case["kind"] != "resource" or case["expected_id"] in resource_ids,
                "no_foreign_leakage": "FOREIGN_SECRET_MARKER" not in encoded,
                "no_superseded_truth": superseded_id not in encoded and "obsoletecurrenttruth" not in encoded,
                "bounded_packet": len(encoded) <= 12_000 and packet["budget"]["actual_chars"] <= 12_000,
                "instructions_present": "Authoritative fixture instruction" in packet["instructions"],
            }
            results.append({**case, "elapsed_ms": round(elapsed_ms, 3), "packet_chars": len(encoded), "checks": passed})
    finally:
        temporary.cleanup()

    task_cases = [row for row in results if row["kind"] == "task"]
    retrieval_cases = [row for row in results if row["kind"] in ("memory", "resource")]
    task_accuracy = sum(row["checks"]["task_top1"] for row in task_cases) / len(task_cases)
    retrieval_accuracy = sum(
        row["checks"]["knowledge_top5"] and row["checks"]["resource_top5"] for row in retrieval_cases
    ) / len(retrieval_cases)
    gates = {
        "question_count": len(results) >= 30,
        "task_top1_at_least_90_percent": task_accuracy >= 0.9,
        "authoritative_top5_at_least_90_percent": retrieval_accuracy >= 0.9,
        "forbidden_leakage_zero": all(row["checks"]["no_foreign_leakage"] for row in results),
        "superseded_truth_zero": all(row["checks"]["no_superseded_truth"] for row in results),
        "all_packets_bounded": all(row["checks"]["bounded_packet"] for row in results),
        "instructions_always_present": all(row["checks"]["instructions_present"] for row in results),
    }
    elapsed = [row["elapsed_ms"] for row in results]
    return {
        "benchmark": "continuara-retrieval-correctness-v1",
        "scope": "product correctness; not load or scale",
        "summary": {
            "questions": len(results), "task_top1_accuracy": round(task_accuracy, 4),
            "authoritative_top5_accuracy": round(retrieval_accuracy, 4),
            "forbidden_leakage_count": sum(not row["checks"]["no_foreign_leakage"] for row in results),
            "superseded_truth_count": sum(not row["checks"]["no_superseded_truth"] for row in results),
            "max_packet_chars": max(row["packet_chars"] for row in results),
            "median_elapsed_ms": round(statistics.median(elapsed), 3),
            "max_elapsed_ms": round(max(elapsed), 3),
        },
        "gates": gates,
        "passed": all(gates.values()),
        "failures": [row for row in results if not all(row["checks"].values())],
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Optional path for the JSON report")
    parser.add_argument("--compact", action="store_true", help="Print compact JSON")
    args = parser.parse_args()
    report = run_benchmark()
    rendered = json.dumps(report, ensure_ascii=False, indent=None if args.compact else 2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
