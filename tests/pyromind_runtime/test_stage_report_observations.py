import asyncio

import pytest

from harness_adapter.pi_adapter import stage_report_observations as telemetry


@pytest.mark.asyncio
async def test_stage_report_waits_for_active_attempts_and_exports_single_phase(
    monkeypatch,
):
    reports = telemetry.StageReportObservations()
    key = ("conversation", "project", 1, "data")
    started = asyncio.Event()
    exported = []

    async def export(group, report):
        assert group == key
        exported.append(report)
        started.set()

    monkeypatch.setattr(reports, "_export", export)
    monkeypatch.setattr(telemetry, "_DELIVERY_IDLE_SECONDS", 0)
    first = reports.begin(key, "Delivery", "dataset_analysis")
    reports.finish(key, "Delivery")
    assert reports.begin(key, "Delivery", "dataset_analysis") == first
    await reports.close(key[0])
    assert exported == []

    reports.finish(key, "Delivery")
    await asyncio.wait_for(started.wait(), timeout=1)
    (report,) = exported
    (phase,) = report.phases.values()
    assert report.trace_id == first["traceId"]
    assert phase.span_id == first["spanId"]
    assert phase.start_ms <= phase.end_ms
    await reports.close(key[0])
    assert len(exported) == 1
