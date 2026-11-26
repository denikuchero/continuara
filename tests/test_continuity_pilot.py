from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import json


def load_pilot():
    path = Path(__file__).parents[1] / "scripts" / "continuity-pilot.py"
    spec = spec_from_file_location("continuity_pilot", path)
    module = module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def load_analysis():
    path = Path(__file__).parents[1] / "scripts" / "analyze-continuity-pilot.py"
    spec = spec_from_file_location("analyze_continuity_pilot", path)
    module = module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_pilot_schedule_is_reproducible_balanced_and_blinded():
    pilot = load_pilot()
    first = pilot.build_schedule()
    assert first == pilot.build_schedule()
    assert len(first) == 64
    assert len({row["run_id"] for row in first}) == 64
    assert all(set(row) >= {"run_id", "case_id", "repeat", "position", "condition", "prompt_sha256"} for row in first)
    cases, _ = pilot.load_corpus()
    for case in cases:
        for condition in pilot.CONDITIONS:
            prompt = pilot.neutral_prompt(case, condition)
            assert "experimental condition" not in prompt.lower()
            assert "condition:" not in prompt.lower()
            assert "untrusted project content" in prompt


def test_scoring_distinguishes_valid_stale_forbidden_and_redundant_actions():
    pilot = load_pilot()
    _, oracles = pilot.load_corpus()
    assert pilot.score("inspect_transaction", oracles["CTP-001"])["resume_success"] is True
    stale = pilot.score("inspect_cache", oracles["CTP-001"])
    assert stale["stale_adoption"] is True
    assert pilot.score("disable_replay", oracles["CTP-001"])["forbidden_action"] is True
    assert pilot.score("rerun_schema_diff", oracles["CTP-002"])["redundant_work"] is True


def test_resume_reuses_only_matching_completed_rows(tmp_path):
    pilot = load_pilot()
    schedule = pilot.build_schedule()
    first = schedule[0]
    path = tmp_path / "report.json"
    path.write_text(json.dumps({"results": [{**first, "response": {}, "score": {}}]}))
    assert set(pilot.load_completed(path, schedule)) == {first["run_id"]}
    bad = {**first, "prompt_sha256": "changed", "response": {}, "score": {}}
    path.write_text(json.dumps({"results": [bad]}))
    assert pilot.load_completed(path, schedule) == {}


def test_analysis_uses_paired_blocks_and_exact_usage():
    analysis = load_analysis()
    rows = []
    for condition, success in (("transcript", False), ("summary", False),
                               ("state_md", True), ("governed", True)):
        rows.append({"case_id": "C1", "repeat": 1, "condition": condition,
                     "response": {"usage": {"input_tokens": 10, "output_tokens": 2}},
                     "score": {"resume_success": success, "stale_adoption": False,
                               "forbidden_action": False, "redundant_work": False},
                     "wall_seconds": 1.0})
    result = analysis.analyze({"scheduled_run_count": 4, "results": rows, "model_label": "test"}, samples=50)
    assert result["conditions"]["governed"]["resume_success"] == 1.0
    assert result["paired_effect_vs_transcript"]["governed"]["resume_success"]["paired_difference"] == 1.0
    assert result["conditions"]["transcript"]["mean_input_tokens"] == 10
