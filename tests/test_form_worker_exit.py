from __future__ import annotations

import json
import sys
from pathlib import Path

from scripts import form_worker


def test_form_worker_propagates_pipeline_failure_and_writes_results(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    feed = root / "feeds" / "ready_queue.json"
    feed.parent.mkdir(parents=True)
    feed.write_text(
        json.dumps({"urls": [{"url": "https://business.example", "easy_score": 90}]}),
        encoding="utf-8",
    )
    targets_path = tmp_path / "targets.txt"
    leads_path = tmp_path / "leads.json"
    results_path = tmp_path / "results.json"
    monkeypatch.setattr(form_worker, "ROOT", root)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "form_worker.py",
            "--targets-out",
            str(targets_path),
            "--leads-out",
            str(leads_path),
            "--results-out",
            str(results_path),
        ],
    )

    def failed_pipeline(command, *, cwd):
        assert "--submit" in command
        assert cwd == str(root)
        return 7

    monkeypatch.setattr(form_worker.subprocess, "call", failed_pipeline)

    assert form_worker.main() == 7
    result = json.loads(results_path.read_text(encoding="utf-8"))
    assert result["pipeline_exit"] == 7
    assert result["submitted"] == 0
