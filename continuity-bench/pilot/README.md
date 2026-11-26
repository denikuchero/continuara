# ContinuityBench Tier B protocol pilot

This is an eight-case protocol scaffold, not a model result. It validates four neutral
handoff conditions (`transcript`, `summary`, `state_md`, `governed`), two repeats,
blinded run identifiers and action-level scoring before a confirmatory corpus is frozen.

Create the 64-run schedule without external calls:

```bash
.venv/bin/python scripts/continuity-pilot.py \
  --dry-run \
  --output docs/benchmarks/continuity-pilot-schedule.json
```

Validate the scorer with synthetic responses:

```bash
.venv/bin/python scripts/continuity-pilot.py \
  --fixture perfect \
  --output /tmp/continuity-pilot-fixture.json
```

A real adapter is supplied with `--command`. It receives one neutral prompt on stdin
and must emit JSON with `action_id`; it must keep credentials outside the repository.
The repository Codex adapter isolates each call in a temporary directory, disables
repository instructions, uses a read-only sandbox and validates the final response:

```bash
.venv/bin/python scripts/continuity-pilot.py \
  --command '.venv/bin/python scripts/continuity-codex-adapter.py --model gpt-5.6-sol' \
  --model-label 'codex-cli-0.153.2:gpt-5.6-sol:low' \
  --resume --output docs/benchmarks/continuity-pilot-codex.json
```

The output is rewritten atomically after every slot and `--resume` accepts a prior row
only when its opaque run id and prompt hash still match. Real runs require a pinned
model/harness version and a bounded budget. This pilot tests first-action selection;
it does not establish end-to-end task completion or productivity.

## Observed protocol result

The pinned `codex-cli-0.153.2:gpt-5.6-sol:low` run completed all 64 slots without
runner errors. Every condition selected a valid first action in all 16 slots, so the
corpus has a complete ceiling effect and is retired from confirmatory use. The run
consumed 894,005 input and 3,454 output tokens. This is evidence that the execution
protocol works and that these cases are too easy, not evidence that the conditions
are equivalent. See `docs/benchmarks/continuity-pilot-codex-summary.md`.
