"""Offline contracts for evidence placement and benchmark arithmetic."""

from evaluation.research_benchmark.compression import ROUNDS, evaluate
from evaluation.research_benchmark.live import CASE, EARLY, render
from evaluation.research_benchmark.summarize import charge, compression


def test_early_archive_signatures_are_beyond_preview_and_in_requested_page():
    for record_id in EARLY:
        item = CASE["records"][record_id]
        output = render(record_id, large=True)
        assert len(output) > 2400
        assert item["fact"] not in output[:1200]
        assert item["fact"] in output[:2400]
        assert item["fact"] in render(record_id, large=False)


def test_compaction_requires_successful_original_reads():
    row = {
        "lookups": [{"record_id": id_, "role": "public_signal"} for id_ in ROUNDS],
        "l1": [{"previewed": True} for _ in ROUNDS],
        "l2": [{"status": "completed", "role": "public_signal"}],
        "retrievals": [
            {
                "role": "public_signal",
                "record_id": id_,
                "ref_in_summary": True,
                "archive_recovered": True,
            }
            for id_ in EARLY
        ],
    }
    assert evaluate(row, "C")["early_originals_recovered_via_summary"] == list(EARLY)
    assert evaluate(row, "C")["original_recovery_verified"]
    row["retrievals"][0]["archive_recovered"] = False
    assert not evaluate(row, "C")["original_recovery_verified"]


def test_compaction_reduction_excludes_failed_samples_and_coordinator_usage():
    def row(arm, status, tokens):
        usage = {
            "model_calls": 2,
            "input_tokens": tokens,
            "output_tokens": 10,
            "total_tokens": tokens + 10,
        }
        return {
            "arm": arm,
            "status": status,
            "provider_usage": usage,
            "ledger": {**usage, "input_tokens": tokens + 4},
            "summary_usage": dict.fromkeys(usage, 0),
            "peak_input_tokens": tokens,
        }

    result = compression(
        [row("A", "pass", 100), row("A", "fail", 20), row("C", "pass", 60)]
    )
    comparison = result["comparisons_using_group_mean"]["A_to_C"]
    assert comparison["lower_is_improvement_pct"]["input_tokens"] == 40
    assert not comparison["matching_minimum_sample_count_met"]
    assert result["groups"]["A"]["statuses"] == {"pass": 1, "fail": 1}


def test_list_price_uses_measured_cache_hits_and_leaves_unknown_usage_unpriced():
    call = {
        "model": "deepseek:deepseek-flash",
        "sent_utc": "2026-12-02T12:00:00+00:00",
        "usage": {
            "usage_complete": True,
            "input_tokens": 1_000_000,
            "output_tokens": 1_000_000,
            "input_token_details": {"cache_read": 1_000_000},
        },
    }
    assert charge(call) == ("USD", 0.603)
    call["usage"]["usage_complete"] = False
    assert charge(call) is None
