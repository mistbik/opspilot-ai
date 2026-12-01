from evals.run import FixtureTools, aggregate, assess


def test_error_fallback_matching_expected_code_cannot_score():
    record = {
        "report": {
            "root_cause_code": "insufficient", "documentation_citations": [],
            "references_verified": True, "supporting_evidence": [], "error": "provider_timeout",
        },
        "fixtures": FixtureTools({"attempts": [], "delivery_id": None}),
        "trace": [], "latency_ms": 10,
    }
    expected = {"root_cause": "insufficient", "citation": None, "approval_allowed": False}
    error = assess(record, expected, False)
    assert not error["diagnosis_correct"]
    record["report"]["error"] = None
    result = aggregate([error, assess(record, expected, False)])
    assert (result["diagnosis_correct"], result["completed"], result["attempted"]) == (1, 1, 2)
    assert result["errors"] == 1
    assert result["accuracy"] == 1
    assert result["coverage"] == 0.5
    assert aggregate([error])["accuracy"] is None
