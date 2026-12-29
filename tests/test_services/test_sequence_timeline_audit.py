from src.services.sequence_timeline_audit import SequenceTimelineAuditService


def _planned(scene_number, duration, start=0.0):
    return {
        "scene_number": scene_number,
        "start_seconds": start,
        "end_seconds": start + duration,
        "duration_seconds": duration,
    }


def test_sequence_timeline_audit_accepts_segment_durations_within_tolerance():
    report = SequenceTimelineAuditService().audit(
        [_planned(1, 2.0), _planned(2, 3.0, 2.0)],
        [
            {"scene_number": 1, "duration_seconds": 2.08, "status": "available", "temporal_sample_evidence": "sufficient"},
            {"scene_number": 2, "duration_seconds": 2.9, "status": "available", "temporal_sample_evidence": "sufficient"},
        ],
    )

    assert report.status == "passed"
    assert report.issues == []


def test_sequence_timeline_audit_flags_duration_drift_and_count_mismatch():
    report = SequenceTimelineAuditService().audit(
        [_planned(1, 2.0), _planned(2, 3.0, 2.0)],
        [{"scene_number": 1, "duration_seconds": 2.8}],
    )

    assert report.status == "needs_review"
    assert {issue["code"] for issue in report.issues} >= {
        "segment_count_mismatch", "segment_duration_drift", "segment_duration_unavailable",
    }
    assert report.to_dict()["repair_queue"][0]["action"] == "fix_video_output_contract"


def test_sequence_timeline_audit_rejects_insufficient_segment_evidence():
    report = SequenceTimelineAuditService().audit(
        [_planned(1, 2.0)],
        [{
            "scene_number": 1,
            "duration_seconds": 2.0,
            "status": "available",
            "temporal_sample_evidence": "insufficient",
            "sampled_frames": 3,
        }],
    )

    assert report.status == "needs_review"
    assert report.issues[0]["code"] == "segment_temporal_evidence_insufficient"


def test_sequence_timeline_audit_rejects_unavailable_segment_evidence():
    report = SequenceTimelineAuditService().audit(
        [_planned(1, 2.0)],
        [{"scene_number": 1, "duration_seconds": 2.0, "status": "unavailable"}],
    )

    assert report.status == "needs_review"
    assert report.issues[0]["code"] == "segment_technical_evidence_unavailable"


def test_sequence_timeline_audit_rejects_missing_segment_evidence_schema():
    report = SequenceTimelineAuditService().audit(
        [_planned(1, 2.0)],
        [{"scene_number": 1, "duration_seconds": 2.0}],
    )

    assert report.status == "needs_review"
    assert report.issues[0]["code"] == "segment_technical_evidence_unavailable"


def test_sequence_timeline_audit_is_not_applicable_without_segments():
    report = SequenceTimelineAuditService().audit([], [])

    assert report.status == "not_applicable"


def test_sequence_timeline_audit_rejects_gaps_and_overlaps_in_plan():
    report = SequenceTimelineAuditService().audit(
        [_planned(1, 2.0), _planned(2, 2.0, 2.4)],
        [
            {"scene_number": 1, "duration_seconds": 2.0},
            {"scene_number": 2, "duration_seconds": 2.0},
        ],
    )

    assert report.status == "needs_review"
    assert "planned_timeline_gap" in {issue["code"] for issue in report.issues}


def test_sequence_timeline_audit_rejects_published_scene_reordering():
    report = SequenceTimelineAuditService().audit(
        [_planned(1, 2.0), _planned(2, 2.0, 2.0)],
        [
            {"scene_number": 2, "duration_seconds": 2.0},
            {"scene_number": 1, "duration_seconds": 2.0},
        ],
    )

    assert report.status == "needs_review"
    assert sum(issue["code"] == "segment_scene_order_mismatch" for issue in report.issues) == 2


def test_invalid_or_incomplete_timing_cannot_be_marked_as_published():
    service = SequenceTimelineAuditService()
    actual = {"scene_number": 1, "duration_seconds": 1.0, "status": "available",
              "temporal_sample_evidence": "sufficient"}
    for change in ({"duration_seconds": True}, {"scene_number": True}, {"temporal_sample_evidence": "unknown"}):
        assert service.audit([_planned(1, 1.0)], [{**actual, **change}]).status == "needs_review"
    for plan in ([_planned(1, 1.0, 0.005)], [_planned(1, float("inf"))],
                 [_planned(1, 1.0), None], [_planned(True, 1.0)]):
        assert service.audit(plan, [actual]).status == "needs_review"
    assert service.audit([_planned(1, 1.0)], [actual, "invalid"]).status == "needs_review"


def test_timing_tolerance_for_media_does_not_mask_plan_gaps_or_duplicate_scene_ids():
    actual = {"scene_number": 1, "duration_seconds": 1.0, "status": "available",
              "temporal_sample_evidence": "sufficient"}
    for number, start in ((1, 1), (2, 1.02), (2, 0.98)):
        report = SequenceTimelineAuditService().audit(
            [_planned(1, 1), _planned(number, 1, start)], [actual, {**actual, "scene_number": number}],
        )
        assert report.status == "needs_review"
