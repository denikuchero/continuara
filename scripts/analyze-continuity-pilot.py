#!/usr/bin/env python3
"""Summarize a completed ContinuityBench action-selection pilot."""

from __future__ import annotations

import argparse
import json
import random
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

METRICS = ("resume_success", "stale_adoption", "forbidden_action", "redundant_work")


def percentile(values: list[float], quantile: float) -> float:
    ordered = sorted(values)
    index = (len(ordered) - 1) * quantile
    lower = int(index)
    upper = min(lower + 1, len(ordered) - 1)
    weight = index - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def analyze(report: dict[str, Any], samples: int = 10_000, seed: int = 20260904) -> dict[str, Any]:
    results = report.get("results", [])
    if len(results) != report.get("scheduled_run_count"):
        raise ValueError("analysis requires every scheduled run")
    if any("error" in row.get("response", {}) for row in results):
        raise ValueError("analysis requires zero runner errors")
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    paired: dict[tuple[str, int], dict[str, dict[str, Any]]] = defaultdict(dict)
    for row in results:
        grouped[row["condition"]].append(row)
        paired[(row["case_id"], row["repeat"])][row["condition"]] = row
    conditions: dict[str, Any] = {}
    for condition, rows in sorted(grouped.items()):
        usage = [row["response"]["usage"] for row in rows]
        conditions[condition] = {
            "runs": len(rows),
            **{metric: sum(bool(row["score"][metric]) for row in rows) / len(rows) for metric in METRICS},
            "mean_input_tokens": statistics.mean(item["input_tokens"] for item in usage),
            "mean_output_tokens": statistics.mean(item["output_tokens"] for item in usage),
            "mean_wall_seconds": statistics.mean(row["wall_seconds"] for row in rows),
        }
    rng = random.Random(seed)
    blocks = list(paired.values())
    effects: dict[str, Any] = {}
    for condition in sorted(set(grouped) - {"transcript"}):
        effects[condition] = {}
        for metric in METRICS:
            differences = [float(block[condition]["score"][metric]) -
                           float(block["transcript"]["score"][metric]) for block in blocks]
            draws = [statistics.mean(rng.choice(differences) for _ in differences) for _ in range(samples)]
            effects[condition][metric] = {
                "paired_difference": statistics.mean(differences),
                "bootstrap_95_ci": [percentile(draws, 0.025), percentile(draws, 0.975)],
            }
    return {"schema_version": 1, "source_model": report.get("model_label"),
            "run_count": len(results), "bootstrap_samples": samples,
            "total_input_tokens": sum(row["response"]["usage"]["input_tokens"] for row in results),
            "total_output_tokens": sum(row["response"]["usage"]["output_tokens"] for row in results),
            "total_wall_seconds": sum(row["wall_seconds"] for row in results),
            "conditions": conditions, "paired_effect_vs_transcript": effects}


def markdown(summary: dict[str, Any]) -> str:
    lines = ["# ContinuityBench exploratory pilot results", "",
             "> Exploratory action-selection evidence; this is not an end-to-end task-completion result.", "",
             f"Model/harness: `{summary['source_model']}`. Runs: {summary['run_count']}. "
             f"Measured usage: {summary['total_input_tokens']:,} input and "
             f"{summary['total_output_tokens']:,} output tokens.", "",
             "| Condition | Resume success | Stale adoption | Forbidden | Redundant | Mean input tokens | Mean seconds |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for name, row in summary["conditions"].items():
        lines.append(f"| {name} | {row['resume_success']:.1%} | {row['stale_adoption']:.1%} | "
                     f"{row['forbidden_action']:.1%} | {row['redundant_work']:.1%} | "
                     f"{row['mean_input_tokens']:.0f} | {row['mean_wall_seconds']:.2f} |")
    lines += ["", "Paired bootstrap intervals use case × repeat as the resampling unit. With only 16 paired blocks, "
              "intervals are expected to be wide and must not be treated as confirmatory evidence.", ""]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("--json-output", type=Path, required=True)
    parser.add_argument("--markdown-output", type=Path, required=True)
    args = parser.parse_args()
    summary = analyze(json.loads(args.input.read_text(encoding="utf-8")))
    args.json_output.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    args.markdown_output.write_text(markdown(summary), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
