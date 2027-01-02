from __future__ import annotations

import importlib.util
import io
import json
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "dispatch_hub_retry_test", ROOT / "oracle" / "dispatch_hub.py"
)
assert SPEC and SPEC.loader
dispatch_hub = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(dispatch_hub)
GH_RETRY_SPEC = importlib.util.spec_from_file_location(
    "gh_retry_test", ROOT / "scripts" / "gh_retry.py"
)
assert GH_RETRY_SPEC and GH_RETRY_SPEC.loader
gh_retry = importlib.util.module_from_spec(GH_RETRY_SPEC)
GH_RETRY_SPEC.loader.exec_module(gh_retry)


class _Response:
    status = 204

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_dispatch_retries_transient_http_error_and_uses_main_ref(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout):
        calls.append((request, timeout))
        if len(calls) == 1:
            raise urllib.error.HTTPError(
                request.full_url, 503, "service unavailable", {}, io.BytesIO()
            )
        return _Response()

    monkeypatch.delenv("GITHUB_DISPATCH_REF", raising=False)
    monkeypatch.setattr(dispatch_hub.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(dispatch_hub.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(dispatch_hub.random, "uniform", lambda _start, _end: 0.25)

    result = dispatch_hub._dispatch_one("pipeline-watchdog.yml", "test-token")

    assert result == {"status": 204}
    assert len(calls) == 2
    assert json.loads(calls[0][0].data) == {"ref": "main"}
    assert calls[0][0].get_method() == "POST"
    assert calls[0][0].get_header("Content-type") == "application/json"


def test_dispatch_does_not_retry_permanent_http_error(monkeypatch):
    calls = []

    def fake_urlopen(request, timeout):
        calls.append(request)
        raise urllib.error.HTTPError(
            request.full_url, 404, "workflow not found", {}, io.BytesIO()
        )

    monkeypatch.setattr(dispatch_hub.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(dispatch_hub.time, "sleep", lambda _seconds: None)

    try:
        dispatch_hub._dispatch_one("missing.yml", "test-token")
    except urllib.error.HTTPError as exc:
        assert exc.code == 404
    else:
        raise AssertionError("permanent HTTP error was swallowed")

    assert len(calls) == 1


def test_ingest_token_is_not_accepted_as_github_dispatch_token(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_DISPATCH_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("INGEST_API_TOKEN", "ingest-only")
    monkeypatch.setattr(dispatch_hub, "ENV_PATH", tmp_path / "empty.env")

    assert dispatch_hub._token() == ""


def test_gh_cli_retries_transient_server_errors_only():
    from subprocess import CompletedProcess

    calls = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        if len(calls) == 1:
            return CompletedProcess(command, 1, "", "gh: HTTP Error 500: Internal Server Error")
        return CompletedProcess(command, 0, "queued\n", "")

    delays = []
    result = gh_retry.run_with_retry(
        ["gh", "workflow", "run", "pipeline-watchdog.yml"],
        runner=fake_run,
        sleep=delays.append,
        jitter=lambda _low, _high: 0.1,
    )

    assert result.returncode == 0
    assert result.stdout == "queued\n"
    assert len(calls) == 2
    assert delays == [1.1]


def test_gh_cli_does_not_retry_permanent_errors():
    from subprocess import CompletedProcess

    calls = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        return CompletedProcess(command, 1, "", "gh: HTTP 404: Not Found")

    result = gh_retry.run_with_retry(
        ["gh", "workflow", "run", "missing.yml"],
        runner=fake_run,
        sleep=lambda _delay: None,
    )

    assert result.returncode == 1
    assert len(calls) == 1
