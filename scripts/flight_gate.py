"""Read-only Hermes monitor. The plan uses JSON syntax (a YAML subset)."""

import json
import subprocess
from datetime import UTC, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

PLAN = json.loads((Path(__file__).resolve().parents[1] / "config/execution_plan.yaml").read_text())


def gate(now: datetime) -> str:
    local = now.astimezone(ZoneInfo(PLAN["timezone"]))
    day = local.date()
    start = datetime.combine(day, time.fromisoformat(PLAN["dispatch_at"]), local.tzinfo)
    if local < start or local.strftime("%H:%M") > PLAN["monitor_until"]:
        return "WAITING"
    repo, workflow = PLAN["repository"], PLAN["workflow"]
    output = subprocess.check_output(
        [
            "gh", "api", "--method", "GET",
            f"repos/{repo}/actions/workflows/{workflow}/runs",
            "-f", f"branch={PLAN['branch']}", "-f", f"event={PLAN['event']}",
            "-f", f"created={start.astimezone(UTC).date()}", "-f", "per_page=100",
        ],
        timeout=35,
    )
    # Stick to the original dispatch even if someone starts a later manual test.
    data = json.loads(output)
    if data.get("total_count", 0) > len(data["workflow_runs"]):
        raise ValueError("Incomplete daily run list")
    runs = (
        r for r in data["workflow_runs"]
        if r["path"] == f".github/workflows/{workflow}"
        and r["head_branch"] == PLAN["branch"]
        and r["event"] == PLAN["event"]
        and start <= datetime.fromisoformat(r["created_at"]) <= local
    )
    run = min(runs, key=lambda r: (r["created_at"], r["id"]), default=None)
    if not run or run["status"] != "completed" or not run["conclusion"]:
        return "WAITING"
    return (
        f"FINISHED {day}: run {run['id']}; conclusion={run['conclusion']}; "
        f"url=https://github.com/{repo}/actions/runs/{run['id']}"
    )


if __name__ == "__main__":
    print(gate(datetime.now(UTC)))
