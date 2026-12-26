import json
from datetime import datetime
from unittest.mock import patch

import pytest
from scripts.flight_gate import gate


@pytest.mark.parametrize("stamp", ["2026-07-01T11:51:00Z", "2026-12-01T04:59:59Z"])
def test_outside_window_skips_github(stamp):
    with patch("subprocess.check_output") as gh:
        assert gate(datetime.fromisoformat(stamp)) == "WAITING"
        gh.assert_not_called()


def test_waiting_until_matching_run_is_final():
    now = datetime.fromisoformat("2026-12-01T05:00:00Z")
    run = dict(RUN, created_at="2026-12-01T05:00:00Z")
    with patch("subprocess.check_output") as gh:
        for change in [
            {}, {"path": ".github/workflows/other.yml"}, {"head_branch": "test"},
            {"event": "push"}, {"created_at": "2026-11-30T06:00:00Z"},
            {"created_at": "2026-12-01T04:59:00Z"}, {"created_at": "2026-12-01T05:01:00Z"},
            {"status": "queued"}, {"status": "in_progress"}, {"conclusion": None},
        ]:
            rows = [dict(run, **change)] if change else []
            gh.return_value = json.dumps({"workflow_runs": rows})
            assert gate(now) == "WAITING"
        gh.return_value = json.dumps({"workflow_runs": [dict(run, conclusion="failure")]})
        assert gate(now).startswith("FINISHED 2026-12-01: run 123; conclusion=failure;")
        gh.return_value = json.dumps({"workflow_runs": [run], "total_count": 101})
        with pytest.raises(ValueError, match="Incomplete"):
            gate(now)
        gh.side_effect = TimeoutError
        with pytest.raises(TimeoutError):
            gate(now)


RUN = {
    "path": ".github/workflows/daily_flights.yml",
    "head_branch": "main",
    "event": "workflow_dispatch",
    "created_at": "2026-07-01T04:00:00Z",
    "status": "completed",
    "conclusion": "success",
    "id": 123,
}


def test_first_dispatch_is_stable():
    now = datetime.fromisoformat("2026-07-01T11:50:59Z")
    later = dict(RUN, id=124, created_at="2026-07-01T04:30:00Z")
    with patch("subprocess.check_output", return_value=json.dumps({"workflow_runs": [RUN]})) as gh:
        result = gate(now)
        assert result == (
            "FINISHED 2026-07-01: run 123; conclusion=success; "
            "url=https://github.com/alonzyl/WeekEndFlightScanner/actions/runs/123"
        )
        cmd = gh.call_args.args[0]
        assert cmd[:4] == ["gh", "api", "--method", "GET"]
        assert "repos/alonzyl/WeekEndFlightScanner/actions/workflows/daily_flights.yml/runs" in cmd
        gh.return_value = json.dumps({"workflow_runs": [later, RUN]})
        assert gate(now) == result
