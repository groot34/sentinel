"""Mission 37.10 — evaluation-runner rate-limit fail-fast controls.

Verifies that ``--fail-fast-on-rate-limit`` gives the runner control over
Groq client retries and the post-429 wait without touching fingerprinted
pipeline source (agents/, core/llm/), and that defaults are unchanged.
"""

import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import eval.run_sentinel_eval as runner
from agents.orchestrator import _CACHE_SOURCE_DIRS, _pipeline_fingerprint
from core.llm.errors import LLMRateLimitError
from core.llm.groq import GroqLLMClient

REPO_ROOT = Path(__file__).resolve().parent.parent


def _record(error: str = "") -> dict:
    """Minimal live-run record shape accepted by the summary writers."""
    return {
        "incident_id": "inc_99_test",
        "baseline_verdict": "CORRECT",
        "sentinel_verdict": "CORRECT",
        "baseline_correct": True,
        "sentinel_correct": True,
        "sentinel_verified": True,
        "sentinel_status": "PARTIAL" if error else "COMPLETED",
        "sentinel_confirmed_hypotheses": 0,
        "sentinel_fix_proposals": 0,
        "sentinel_hypotheses_total": 0,
        "sentinel_hypotheses_rejected": 0,
        "sentinel_hypotheses_inconclusive": 0,
        "baseline_latency_seconds": 0,
        "sentinel_latency_seconds": 0,
        "baseline_tokens": 0,
        "sentinel_tokens": 0,
        "baseline_llm_calls": 0,
        "sentinel_llm_calls": 0,
        "notes": "",
        "_sentinel_root_cause": "",
        "_sentinel_verdict_explanation": "",
        "_sentinel_error": error,
        "_orchestrator_result": {
            "pipeline_status": "PARTIAL" if error else "COMPLETED",
            "stages": {
                "code": {"status": "FAILED", "error": error} if error else {"status": "SUCCEEDED"}
            },
        },
        "_provider": "groq",
        "_model": "openai/gpt-oss-120b",
        "_prompt_fingerprint": "test",
        "_run_id": "test-run",
    }


def _incident_dir() -> Path:
    return runner.INCIDENTS_DIR / "inc_01_n_plus_one_query"


def _run_main(tmp_path: Path, record: dict, **kwargs):
    """Invoke runner.main with the pipeline and Groq client mocked.

    Returns (kwargs captured by the mocked run_single_incident, GroqLLMClient
    class mock) so tests can assert client construction and pass-through.
    """
    captured = {}

    def fake_run_single(**kw):
        captured.update(kw)
        return record

    with patch.object(runner, "run_single_incident", side_effect=fake_run_single), \
         patch.object(runner, "load_baseline_csv", return_value={}), \
         patch("core.llm.groq.GroqLLMClient") as mock_groq_cls:
        # benchmark_model()/default_model() lazily read GroqLLMClient.
        # DEFAULT_MODEL so the patched class must still expose the real
        # constant or summary JSON serialization breaks.
        mock_groq_cls.DEFAULT_MODEL = GroqLLMClient.DEFAULT_MODEL
        runner.main(
            incident="inc_01_n_plus_one_query",
            results_dir=tmp_path / "results",
            report_dir=tmp_path / "report",
            **kwargs,
        )
    return captured, mock_groq_cls


# ---------------------------------------------------------------------------
# 1. Zero-retry Groq client behaviour
# ---------------------------------------------------------------------------

def test_zero_retry_client_makes_single_rate_limit_attempt():
    """max_retries=0 → exactly one API call, no backoff sleep, LLMRateLimitError."""
    mock_raw = MagicMock()
    mock_raw.chat.completions.create.side_effect = Exception(
        "Rate limit reached: 429 Too Many Requests"
    )
    client = GroqLLMClient(
        api_key="gsk_test_mock_key",
        client_instance=mock_raw,
        max_retries=0,
    )
    with patch("time.sleep") as mock_sleep:
        with pytest.raises(LLMRateLimitError):
            client.generate("probe")
    assert mock_raw.chat.completions.create.call_count == 1
    mock_sleep.assert_not_called()


def test_default_groq_client_still_retries_rate_limit():
    """Ordinary default (max_retries=2) keeps retrying — unchanged behaviour."""
    mock_raw = MagicMock()
    mock_raw.chat.completions.create.side_effect = Exception(
        "Rate limit reached: 429 Too Many Requests"
    )
    client = GroqLLMClient(
        api_key="gsk_test_mock_key",
        client_instance=mock_raw,
    )
    assert client.max_retries == GroqLLMClient.DEFAULT_MAX_RETRIES == 2
    with patch("time.sleep"):
        with pytest.raises(LLMRateLimitError):
            client.generate("probe")
    assert mock_raw.chat.completions.create.call_count == 3


# ---------------------------------------------------------------------------
# 2/3/4. Runner-level fail-fast wiring
# ---------------------------------------------------------------------------

def test_fail_fast_constructs_zero_retry_client_and_passes_it(tmp_path):
    captured, mock_groq_cls = _run_main(
        tmp_path, _record(), fail_fast_on_rate_limit=True,
    )
    mock_groq_cls.assert_called_once_with(max_retries=0)
    assert captured.get("llm_client") is mock_groq_cls.return_value


def test_fail_fast_does_not_sleep_after_429(tmp_path):
    rec = _record(error="Groq API rate limit exceeded: 429")
    with patch("time.sleep") as mock_sleep:
        _run_main(tmp_path, rec, fail_fast_on_rate_limit=True)
    mock_sleep.assert_not_called()


def test_default_mode_leaves_client_none_and_sleeps_60_on_429(tmp_path):
    rec = _record(error="Groq API rate limit exceeded: 429")
    with patch("time.sleep") as mock_sleep:
        captured, mock_groq_cls = _run_main(tmp_path, rec)
    mock_groq_cls.assert_not_called()
    assert captured.get("llm_client") is None
    mock_sleep.assert_called_once_with(60.0)


def test_non_rate_limit_error_never_sleeps(tmp_path):
    rec = _record(error="LLMAPIError: connection reset by peer")
    with patch("time.sleep") as mock_sleep:
        _run_main(tmp_path, rec, fail_fast_on_rate_limit=False)
        _run_main(tmp_path / "b", rec, fail_fast_on_rate_limit=True)
    mock_sleep.assert_not_called()


def test_fail_fast_marks_benchmark_provenance(tmp_path):
    """Effective policy is recorded in the benchmark block written to summary."""
    import json

    report = tmp_path / "report"
    _run_main(tmp_path, _record(), fail_fast_on_rate_limit=True)
    summary = json.loads((report / "final_summary.json").read_text(encoding="utf-8"))
    assert summary["benchmark"].get("rate_limit_fail_fast") is True


# ---------------------------------------------------------------------------
# 5. Pipeline fingerprint scope — eval-only changes cannot invalidate caches
# ---------------------------------------------------------------------------

def test_pipeline_fingerprint_source_dirs_exclude_eval():
    """run_sentinel_eval.py lives outside the hashed trees, so edits to the
    runner's retry/wait policy cannot change stage-cache provenance."""
    runner_src = Path(runner.__file__).resolve()
    rel = runner_src.relative_to(REPO_ROOT)
    first = rel.parts[0]
    assert first == "eval"
    assert first not in {d.split("/")[0] for d in _CACHE_SOURCE_DIRS}
    # And the fingerprint itself is stable/deterministic.
    assert _pipeline_fingerprint() == _pipeline_fingerprint()


# ---------------------------------------------------------------------------
# 6. CLI documentation
# ---------------------------------------------------------------------------

def test_cli_help_documents_fail_fast_flag():
    proc = subprocess.run(
        [sys.executable, "-m", "eval.run_sentinel_eval", "--help"],
        capture_output=True, text=True, cwd=str(REPO_ROOT), timeout=60,
    )
    assert proc.returncode == 0
    assert "--fail-fast-on-rate-limit" in proc.stdout
