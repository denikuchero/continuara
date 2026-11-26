from __future__ import annotations

import runpy
from pathlib import Path


def test_retrieval_correctness_benchmark_passes_all_product_gates():
    benchmark = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "benchmark-retrieval.py"))
    report = benchmark["run_benchmark"]()
    assert report["passed"] is True, report["failures"]
    assert report["summary"]["questions"] == 30
    assert report["summary"]["task_top1_accuracy"] >= 0.9
    assert report["summary"]["authoritative_top5_accuracy"] >= 0.9
    assert report["summary"]["forbidden_leakage_count"] == 0
    assert report["summary"]["superseded_truth_count"] == 0
    assert report["summary"]["max_packet_chars"] <= 12_000
