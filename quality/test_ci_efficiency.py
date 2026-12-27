"""Only ready changes need the paired measurements and archive recheck."""

from pathlib import Path
import re

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def workflow(name):
    return (WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8")


def condition(name, job):
    jobs = workflow(name).split("\njobs:\n", 1)[1]
    body = re.split(r"^  [\w-]+:$", jobs.split(f"  {job}:\n", 1)[1], flags=re.M)[0]
    guard = re.search(r"^    if: (.+)$", body, flags=re.M)
    return guard[1] if guard else ""


def test_quality_waits_for_ready_without_losing_dispatch_or_failure_reports():
    quality = workflow("quality")
    assert "types: [opened, synchronize, reopened, ready_for_review]" in quality
    assert "  workflow_dispatch:" in quality
    assert "side: [base, candidate]" in quality
    ready = "github.event_name != 'pull_request' || !github.event.pull_request.draft"
    assert condition("quality", "security") == ready
    assert condition("quality", "measure") == ready
    assert condition("quality", "report") == "${{ !cancelled() && (" + ready + ") }}"
    assert "needs: [measure, security]" in quality
    assert "  pull_request:" in workflow("ci")
    assert not condition("ci", "python")
    assert "run: pytest" in workflow("ci")


def test_skip_empty_archive_events_but_recheck_failed_owner_gates():
    # A failed archive may still need an owner decision. A skipped archive
    # cannot have produced a receipt. Scheduled and manual sweeps still run.
    recheck = workflow("recheck-quality")
    assert "  schedule:" in recheck and "  workflow_dispatch:" in recheck
    assert condition("recheck-quality", "recheck") == (
        "github.event_name != 'workflow_run' || "
        'contains(fromJSON(\'["success","failure"]\'), github.event.workflow_run.conclusion)'
    )
