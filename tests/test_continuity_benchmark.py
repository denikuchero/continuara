from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path


def load_benchmark():
    path = Path(__file__).parents[1] / "scripts" / "benchmark-continuity.py"
    spec = spec_from_file_location("benchmark_continuity", path)
    module = module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_continuitybench_passes_and_reports_honest_scope():
    report = load_benchmark().run_benchmark(20)
    assert report["scope"].startswith("Measures payload information availability")
    assert isinstance(report["hypotheses"]["H1_information_non_inferiority"]["supported"], bool)
    assert isinstance(report["hypotheses"]["H2_context_efficiency"]["supported"], bool)
    assert report["hypotheses"]["H6_harness_independence"]["supported"] is None
    assert report["summary"]["governed_packet"]["foreign_project_exposure_rate"] == 0
    assert report["ablations"]["without_project_authorization"]["foreign_project_exposure_rate"] == 1
    # The publication gate intentionally requires the default 40 cases.
    assert report["gates"]["at_least_40_cases"] is False
    assert report["passed"] is False


def test_default_continuitybench_passes_all_publication_gates():
    report = load_benchmark().run_benchmark()
    assert report["case_count"] == 40
    assert report["passed"] is True
    assert all(report["gates"].values())
