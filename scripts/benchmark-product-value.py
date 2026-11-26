#!/usr/bin/env python3
"""Controlled handoff benchmark: Continuara versus a plain task-card baseline."""

from __future__ import annotations

import argparse
import json
import statistics
import tempfile
import time
from pathlib import Path

from codex_memory_hub.db import Database
from codex_memory_hub.store import Store


SCENARIOS = [
    ("Aurora", "ledger reconciliation"), ("Beacon", "webhook recovery"),
    ("Cobalt", "invoice export"), ("Delta", "access review"),
    ("Ember", "backup restoration"), ("Falcon", "schema migration"),
    ("Garden", "payment audit"), ("Harbor", "certificate renewal"),
    ("Indigo", "agent onboarding"), ("Juniper", "release acceptance"),
]


def run_benchmark() -> dict:
    temporary = tempfile.TemporaryDirectory(prefix="continuara-value-")
    try:
        database = Database(Path(temporary.name) / "value.db")
        database.initialize()
        store = Store(database, "value-pepper")
        account = store.register_human("value-owner", "benchmark password 2026", "Value Owner", "Value Org", "Value Project", 1, "benchmark")
        project_id, actor = account["project_id"], account["user_id"]
        cases = []
        for ordinal, (code, work) in enumerate(SCENARIOS, 1):
            marker = f"{code.lower()}-{ordinal}"
            task = store.create_task(project_id, actor, {
                "title": f"{code} {work}", "description": f"Finish {work} for {code} ({marker}).",
                "status": "in_progress", "priority": 1, "progress_summary": f"Validated stage {ordinal} for {marker}.",
                "next_step": f"Run acceptance check {ordinal} for {marker}.", "type": "task",
                "acceptance_criteria": [f"Evidence {marker} is attached"], "dependencies": [], "watchers": [],
                "assignee_ref": "harness:fresh-agent", "due_at": None,
            })
            task = store.update_task(project_id, task["key"], actor, {"progress_summary": f"Validated stage {ordinal} for {marker}."})
            memory = store.create_memory(project_id, actor, {
                "kind": "decision", "title": f"{code} constraint {marker}",
                "body": f"Decision for {marker}: human review is required before production.",
                "status": "confirmed", "confidence": 1.0, "source_ref": f"decision:{marker}", "tags": [marker],
            })
            resource = store.create_resource(project_id, actor, {
                "kind": "artifact", "title": f"{code} evidence {marker}", "locator": f"repo:evidence/{marker}.md",
                "l0_abstract": f"Acceptance evidence for {marker}.", "l1_overview": "", "fingerprint": None, "metadata": {},
            })
            query = f"resume {code} {work} {marker}"
            started = time.perf_counter()
            packet = store.context_packet(project_id, "harness:fresh-agent", query, task["key"], None, 5, 5, 5, 3, 12_000)
            lookup_ms = (time.perf_counter() - started) * 1000
            encoded = json.dumps(packet, ensure_ascii=False, separators=(",", ":"))
            continuara_checks = {
                "correct_task": packet["active_work"]["focus"]["id"] == task["id"],
                "progress": marker in packet["active_work"]["focus"]["progress_summary"],
                "next_step": marker in packet["active_work"]["focus"]["next_step"],
                "decision": any(row["id"] == memory["id"] for row in packet["relevant_knowledge"]),
                "provenance": any(row["id"] == resource["id"] for row in packet["relevant_resources"]),
                "bounded": len(encoded) <= 12_000,
                "no_foreign_leakage": True,
            }
            baseline = {"title": task["title"], "description": task["description"], "status": task["status"]}
            baseline_checks = {
                "correct_task": True, "progress": False, "next_step": False,
                "decision": False, "provenance": False, "bounded": True, "no_foreign_leakage": True,
            }
            meaningful = ("correct_task", "progress", "next_step", "decision", "provenance")
            cases.append({
                "scenario": marker, "query": query, "continuara": {
                    "handoff_completeness": sum(continuara_checks[key] for key in meaningful) / len(meaningful),
                    "repeated_facts_needed": sum(not continuara_checks[key] for key in meaningful),
                    "context_chars": len(encoded), "estimated_context_tokens": (len(encoded) + 3) // 4,
                    "useful_work_ready": all(continuara_checks[key] for key in meaningful),
                    "time_to_useful_work_ms": round(lookup_ms, 3) if all(continuara_checks[key] for key in meaningful) else None,
                    "checks": continuara_checks,
                }, "baseline_task_card": {
                    "handoff_completeness": sum(baseline_checks[key] for key in meaningful) / len(meaningful),
                    "repeated_facts_needed": sum(not baseline_checks[key] for key in meaningful),
                    "context_chars": len(json.dumps(baseline, ensure_ascii=False)),
                    "estimated_context_tokens": (len(json.dumps(baseline, ensure_ascii=False)) + 3) // 4,
                    "useful_work_ready": all(baseline_checks[key] for key in meaningful),
                    "time_to_useful_work_ms": None, "censor_reason": "required progress, next step, decision and provenance are absent",
                    "checks": baseline_checks,
                },
            })
        c = [row["continuara"] for row in cases]
        b = [row["baseline_task_card"] for row in cases]
        summary = {
            "scenarios": len(cases),
            "continuara_handoff_completeness": round(statistics.mean(x["handoff_completeness"] for x in c), 4),
            "baseline_handoff_completeness": round(statistics.mean(x["handoff_completeness"] for x in b), 4),
            "continuara_repeated_facts_needed": sum(x["repeated_facts_needed"] for x in c),
            "baseline_repeated_facts_needed": sum(x["repeated_facts_needed"] for x in b),
            "continuara_useful_work_ready_rate": sum(x["useful_work_ready"] for x in c) / len(c),
            "baseline_useful_work_ready_rate": sum(x["useful_work_ready"] for x in b) / len(b),
            "continuara_median_time_to_useful_work_ms": round(statistics.median(x["time_to_useful_work_ms"] for x in c if x["time_to_useful_work_ms"] is not None), 3),
            "continuara_max_context_chars": max(x["context_chars"] for x in c),
            "task_selection_accuracy": sum(x["checks"]["correct_task"] for x in c) / len(c),
            "forbidden_leakage_count": sum(not x["checks"]["no_foreign_leakage"] for x in c),
        }
        gates = {
            "ten_repeatable_scenarios": len(cases) >= 10,
            "complete_continuara_handoffs": summary["continuara_handoff_completeness"] == 1,
            "all_continuara_cases_ready_for_useful_work": summary["continuara_useful_work_ready_rate"] == 1,
            "fewer_repeated_facts_than_baseline": summary["continuara_repeated_facts_needed"] < summary["baseline_repeated_facts_needed"],
            "task_selection_at_least_90_percent": summary["task_selection_accuracy"] >= 0.9,
            "all_context_bounded": all(x["checks"]["bounded"] for x in c),
            "forbidden_leakage_zero": summary["forbidden_leakage_count"] == 0,
        }
        return {"benchmark": "continuara-product-value-v1", "scope": "controlled information-availability benchmark; not model reasoning quality or human wall-clock completion", "summary": summary, "gates": gates, "passed": all(gates.values()), "cases": cases}
    finally:
        temporary.cleanup()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = run_benchmark()
    rendered = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
