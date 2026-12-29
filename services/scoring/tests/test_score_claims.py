import asyncio
import importlib
import json
import sys
from pathlib import Path

import pandas as pd

SCORING_DIR = Path(__file__).resolve().parents[1]
if str(SCORING_DIR) not in sys.path:
    sys.path.insert(0, str(SCORING_DIR))

score_claims = importlib.import_module("score_claims")


class _StubEvaluator:
    def __init__(self, fail_task_ids=None):
        self.fail_task_ids = set(fail_task_ids or ())
        self.calls = []

    async def evaluate(self, claims, response):
        self.calls.append((claims, response))
        if not claims:
            return await score_claims.CoverageEvaluator(None, None).evaluate(claims, response)
        if response == "RAISE_ERROR":
            raise RuntimeError("simulated judge failure")
        return {
            "per_claim": [{"claim": c, "score": 1.0, "covered": True, "reason": "ok"} for c in claims],
            "coverage_score": 1.0,
            "total_claims": len(claims),
            "fully_covered_claims": len(claims),
            "partially_covered_claims": 0,
            "explanation": "Evaluation complete",
            "confidence": 1.0,
        }


def test_merge_preserves_missing_ground_truth_tasks(tmp_path):
    gt_path = tmp_path / "gtfa.csv"
    model_path = tmp_path / "model.csv"
    out_path = tmp_path / "merged.csv"

    pd.DataFrame(
        {
            "TASK": [f"task_{i}" for i in range(10)],
            "PROMPT": [f"prompt {i}" for i in range(10)],
            "GTFA_CLAIMS": ['["Claim A is satisfied"]'] * 10,
            "SPLIT": ["public"] * 5 + ["private"] * 5,
        }
    ).to_csv(gt_path, index=False)

    pd.DataFrame(
        {
            "task_id": ["task_0", "task_5"],
            "response": ["good answer 0", "good answer 5"],
            "trajectory": ["[]", "[]"],
        }
    ).to_csv(model_path, index=False)

    score_claims.merge_gtfa_with_model_data(
        str(gt_path), str(model_path), "demo-model", str(out_path)
    )
    merged = pd.read_csv(out_path)
    assert len(merged) == 10
    assert list(merged["TASK"]) == [f"task_{i}" for i in range(10)]
    assert int(merged["response"].notna().sum()) == 2
    assert int(merged["response"].isna().sum()) == 8


def test_merge_handles_zero_matching_model_rows_without_str_crash(tmp_path):
    gt_path = tmp_path / "gtfa.csv"
    model_path = tmp_path / "model.csv"
    out_path = tmp_path / "merged.csv"

    pd.DataFrame(
        {
            "TASK": ["task_0", "task_1"],
            "PROMPT": ["p0", "p1"],
            "GTFA_CLAIMS": ['["Claim A is satisfied"]', None],
        }
    ).to_csv(gt_path, index=False)

    pd.DataFrame(
        {
            "task_id": ["other_task"],
            "response": ["some response"],
        }
    ).to_csv(model_path, index=False)

    score_claims.merge_gtfa_with_model_data(
        str(gt_path), str(model_path), "demo-model", str(out_path)
    )
    merged = pd.read_csv(out_path)
    assert len(merged) == 2
    assert int(merged["response"].isna().sum()) == 2


def test_compute_split_stats_does_not_drop_none_scores_from_denominator():
    df = pd.DataFrame(
        {
            "TASK": [f"task_{i}" for i in range(10)],
            "coverage_score": [1.0, 1.0] + [None] * 8,
            "errors": ["[]"] * 9 + ["['timeout']"],
        }
    )

    stats = score_claims._compute_split_stats(df, "demo-model", "judge-model")
    assert stats["total_tasks"] == 10
    assert stats["valid_responses"] == 2
    assert stats["empty_or_error"] == 8
    assert stats["mean_coverage"] == 0.2
    assert stats["pass_rate_0.50"] == 20.0
    assert stats["pass_rate_0.75"] == 20.0
    assert stats["clean_runs"] >= 0


def test_compute_split_stats_handles_empty_dataframe():
    df = pd.DataFrame({"TASK": [], "coverage_score": []})
    stats = score_claims._compute_split_stats(df, "demo-model")
    assert stats["total_tasks"] == 0
    assert stats["mean_coverage"] is None
    assert stats["pass_rate_0.50"] is None
    assert stats["pass_rate_0.75"] is None


def test_empty_claims_and_eval_exceptions_score_zero():
    df = pd.DataFrame(
        {
            "TASK": ["t_pass", "t_empty_claims", "t_exception", "t_missing_resp"],
            "GTFA_CLAIMS": ['["Claim is covered"]', "", '["Claim is covered"]', '["Claim is covered"]'],
            "response": ["good answer", "good answer", "RAISE_ERROR", None],
        }
    )
    evaluator = _StubEvaluator()
    scored = asyncio.run(score_claims.evaluate_dataframe_async(df, evaluator, "demo-model"))

    scores = dict(zip(scored["TASK"], scored["coverage_score"], strict=True))
    assert scores["t_pass"] == 1.0
    assert scores["t_empty_claims"] == 0.0
    assert scores["t_exception"] == 0.0
    assert scores["t_missing_resp"] == 0.0

    # Ensure exception details are still preserved in coverage_details_json.
    exc_details = json.loads(
        scored.loc[scored["TASK"] == "t_exception", "coverage_details_json"].iloc[0]
    )
    assert "simulated judge failure" in exc_details["explanation"]

    # Track evaluation_status distinctly so split stats don't count scorer errors
    # or empty-claims rows as valid/clean runs, while keeping all rows in denominator.
    statuses = dict(zip(scored["TASK"], scored["evaluation_status"], strict=True))
    assert statuses["t_pass"] == "completed"
    assert statuses["t_empty_claims"] == "no_claims"
    assert statuses["t_exception"] == "evaluation_error"
    assert statuses["t_missing_resp"] == "empty_response"

    stats = score_claims._compute_split_stats(scored, "demo-model", "judge-model")
    assert stats["total_tasks"] == 4
    assert stats["valid_responses"] == 2
    assert stats["empty_or_error"] == 2
    assert stats["clean_runs"] == 2
    assert stats["mean_coverage"] == 0.25
    assert stats["pass_rate_0.50"] == 25.0
    assert stats["pass_rate_0.75"] == 25.0


def test_diagnosis_pipeline_skips_scoring_errors_and_empty_claims(monkeypatch):
    diagnostics_dir = Path(__file__).resolve().parents[2] / "diagnostics"
    if str(diagnostics_dir) not in sys.path:
        sys.path.insert(0, str(diagnostics_dir))
    diag = importlib.import_module("single_model_diagnostic")

    df = pd.DataFrame(
        {
            "TASK": ["t_pass", "t_empty_claims", "t_exception"],
            "PROMPT": ["p0", "p1", "p2"],
            "GTFA_CLAIMS": ['["Claim is covered"]', "", '["Claim is covered"]'],
            "response": ["good answer", "good answer", "RAISE_ERROR"],
            "raw_conversation_history": [
                '[{"role": "assistant", "content": "ok"}]',
                '[{"role": "assistant", "content": "real conversation"}]',
                '[{"role": "assistant", "content": "real conversation"}]',
            ],
            "errors": ["[]", "[]", "[]"],
        }
    )
    scored = asyncio.run(score_claims.evaluate_dataframe_async(df, _StubEvaluator(), "demo-model"))

    def _fail_if_llm_called(*args, **kwargs):
        raise AssertionError("LLM diagnosis client must not be instantiated for scorer errors/no_claims")

    monkeypatch.setattr(diag, "AsyncLiteLLMClient", _fail_if_llm_called)
    diagnosed, client = asyncio.run(
        diag.run_diagnosis_pipeline(scored, diag.DiagnosisConfig(), failure_threshold=1.0)
    )
    assert client is None
    modes = dict(zip(diagnosed["TASK"], diagnosed["diagnosis_primary_mode"], strict=True))
    assert pd.isna(modes["t_pass"])
    assert modes["t_empty_claims"] == "analysis_error"
    assert modes["t_exception"] == "analysis_error"


def test_end_to_end_missing_tasks_and_split_stats(tmp_path):
    gt_path = tmp_path / "gtfa.csv"
    model_path = tmp_path / "model.csv"
    merged_path = tmp_path / "merged.csv"
    scored_path = tmp_path / "scored.csv"
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    pd.DataFrame(
        {
            "TASK": [f"task_{i}" for i in range(10)],
            "PROMPT": [f"prompt {i}" for i in range(10)],
            "GTFA_CLAIMS": ['["Claim A is satisfied"]'] * 10,
            "SPLIT": ["public"] * 5 + ["private"] * 5,
        }
    ).to_csv(gt_path, index=False)

    pd.DataFrame(
        {
            "task_id": ["task_0", "task_5"],
            "response": ["valid answer 0", "valid answer 5"],
        }
    ).to_csv(model_path, index=False)

    score_claims.merge_gtfa_with_model_data(
        str(gt_path), str(model_path), "demo-model", str(merged_path)
    )
    df_merged = pd.read_csv(merged_path)
    df_scored = asyncio.run(
        score_claims.evaluate_dataframe_async(df_merged, _StubEvaluator(), "demo-model")
    )
    df_scored.to_csv(scored_path, index=False)

    score_claims.generate_statistics_and_plots(
        str(scored_path), "demo-model", str(out_dir), "judge-model"
    )

    combined = json.loads((out_dir / "coverage_stats_demo-model_combined.json").read_text())
    assert combined["all"]["total_tasks"] == 10
    assert combined["all"]["mean_coverage"] == 0.2
    assert combined["all"]["pass_rate_0.75"] == 20.0
    assert combined["public"]["total_tasks"] == 5
    assert combined["public"]["mean_coverage"] == 0.2
    assert combined["public"]["pass_rate_0.75"] == 20.0
    assert combined["private"]["total_tasks"] == 5
    assert combined["private"]["mean_coverage"] == 0.2
    assert combined["private"]["pass_rate_0.75"] == 20.0
    assert (out_dir / "coverage_histogram_demo-model.png").exists()


def test_diagnostics_summary_handles_left_joined_scored_dataframe(tmp_path):
    diagnostics_dir = Path(__file__).resolve().parents[2] / "diagnostics"
    if str(diagnostics_dir) not in sys.path:
        sys.path.insert(0, str(diagnostics_dir))
    diag = importlib.import_module("single_model_diagnostic")

    gt_path = tmp_path / "gtfa.csv"
    model_path = tmp_path / "model.csv"
    merged_path = tmp_path / "merged.csv"

    pd.DataFrame(
        {
            "TASK": ["task_0", "task_1", "task_2", "task_3"],
            "PROMPT": ["p0", "p1", "p2", "p3"],
            "GTFA_CLAIMS": ['["Claim A is satisfied"]'] * 4,
            "SPLIT": ["public", "public", "private", "private"],
        }
    ).to_csv(gt_path, index=False)
    pd.DataFrame(
        {
            "task_id": ["task_0"],
            "response": ["valid answer 0"],
            "errors": ["[]"],
            "raw_conversation_history": ["[]"],
        }
    ).to_csv(model_path, index=False)

    score_claims.merge_gtfa_with_model_data(
        str(gt_path), str(model_path), "demo-model", str(merged_path)
    )
    df_scored = asyncio.run(
        score_claims.evaluate_dataframe_async(
            pd.read_csv(merged_path), _StubEvaluator(), "demo-model"
        )
    )
    # Simulate programmatic diagnosis columns populated by run_diagnosis_pipeline.
    df_scored["diagnosis_primary_mode"] = [pd.NA, "analysis_error", "analysis_error", "analysis_error"]
    df_scored["diagnosis_primary_category"] = [pd.NA, "programmatic", "programmatic", "programmatic"]

    err_stats = diag.analyze_error_distribution(df_scored, diag.setup_logging(verbose=False))
    summary = asyncio.run(
        diag.create_diagnosis_summary(
            df_scored,
            model_name="demo-model",
            output_path=str(tmp_path / "summary.json"),
            error_stats=err_stats,
            failure_threshold=1.0,
            client=None,
        )
    )
    assert summary["scoring"]["total_tasks"] == 4
    assert summary["scoring"]["mean_coverage"] == 0.25
    assert summary["scoring"]["pass_rate_0.75"] == 25.0
    assert summary["diagnosis"]["tasks_diagnosed"] == 0
    assert summary["diagnosis"]["avg_coverage_diagnosed"] is None

    # Verify avg_coverage_diagnosed averages only diagnosed rows (excluding analysis_error skips)
    # while overall scoring.mean_coverage keeps every row in the denominator.
    df_mixed = pd.DataFrame(
        {
            "TASK": ["t_diagnosed", "t_skipped"],
            "PROMPT": ["p0", "p1"],
            "SPLIT": ["public", "public"],
            "coverage_score": [0.5, 0.0],
            "evaluation_status": ["completed", "evaluation_error"],
            "errors": ["[]", "[]"],
            "diagnosis_primary_mode": ["faulty_synthesis", "analysis_error"],
            "diagnosis_primary_category": ["cognitive", "programmatic"],
        }
    )
    mixed_err = diag.analyze_error_distribution(df_mixed, diag.setup_logging(verbose=False))
    mixed_summary = asyncio.run(
        diag.create_diagnosis_summary(
            df_mixed,
            model_name="demo-model",
            output_path=str(tmp_path / "summary_mixed.json"),
            error_stats=mixed_err,
            failure_threshold=1.0,
            client=None,
        )
    )
    assert mixed_summary["scoring"]["mean_coverage"] == 0.25
    assert mixed_summary["diagnosis"]["tasks_diagnosed"] == 1
    assert mixed_summary["diagnosis"]["avg_coverage_diagnosed"] == 0.5
