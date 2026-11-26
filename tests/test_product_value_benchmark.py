from pathlib import Path
import runpy


def test_product_value_benchmark_beats_plain_task_card_baseline():
    module = runpy.run_path(str(Path(__file__).parents[1] / "scripts" / "benchmark-product-value.py"))
    report = module["run_benchmark"]()
    assert report["passed"], report
    assert report["summary"]["scenarios"] == 10
    assert report["summary"]["continuara_handoff_completeness"] > report["summary"]["baseline_handoff_completeness"]
    assert report["summary"]["continuara_repeated_facts_needed"] < report["summary"]["baseline_repeated_facts_needed"]
