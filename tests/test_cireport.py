"""v0.6.0: PR comment / job summary for the GitHub Action."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from typer.testing import CliRunner

from drift_check import cireport
from drift_check.cli import app


@pytest.fixture
def run_dir(tmp_path):
    (tmp_path / "drift-check-results.tsv").write_text(
        "openai\t2.0.0\t1\npydantic\t2.9.2\t0\nrich\t15.0.0\t0\nbroken-setup\t9.9\t2\n")
    (tmp_path / "drift-check-openai.json").write_text(json.dumps({
        "upgrade": {"package": "openai", "from": "0.28.0", "to": "2.0.0"},
        "findings": [
            {"severity": "WARNING", "file_path": str(tmp_path / "b.py"), "line_number": 3, "message": "Deprecated | old"},
            {"severity": "ERROR", "file_path": str(tmp_path / "app" / "llm.py"), "line_number": 42,
             "message": "Method 'ChatCompletion.create' no longer exists in the target version."},
        ]}))
    (tmp_path / "drift-check-pydantic.json").write_text(json.dumps({
        "upgrade": {"from": "1.10.13", "to": "2.9.2"},
        "findings": [{"severity": "WARNING", "file_path": "tests/test_x.py::test_a", "line_number": 0,
                      "message": "Test fails"}]}))
    (tmp_path / "drift-check-rich.json").write_text(json.dumps({"upgrade": {"from": "13.7.0"}, "findings": []}))
    return tmp_path


def test_render_markdown(run_dir):
    results = cireport.load_results(run_dir / "drift-check-results.tsv", run_dir)
    body = cireport.render_markdown(results, root=str(run_dir))
    assert body.startswith(cireport.MARKER)
    assert "**1 of 4 upgrade(s) break calls in your code.**" in body
    assert "| `openai` | 0.28.0 → 2.0.0 | ❌ 1 breaking, 1 warning(s) |" in body
    assert "| `pydantic` | 1.10.13 → 2.9.2 | ⚠️ No API breaks, 1 warning(s) to review |" in body
    assert "| `rich` | 13.7.0 → 15.0.0 | ✅ No API breaks in your calls |" in body
    assert "| `broken-setup` | → 9.9 | ⚙️ Not checked" in body
    # errors first, paths relative, pipes escaped, test ids kept
    openai_details = body.split("<b>openai</b>")[1]
    assert openai_details.index("app/llm.py:42") < openai_details.index("b.py:3")
    assert "Deprecated \\| old" in body
    assert "`tests/test_x.py::test_a`" in body


def test_all_safe_headline(tmp_path):
    (tmp_path / "r.tsv").write_text("rich\t15.0.0\t0\n")
    body = cireport.render_markdown(cireport.load_results(tmp_path / "r.tsv", tmp_path))
    assert "No API breaks found in the calls your code makes (1 upgrade(s) checked)." in body


class FakeGitHub(BaseHTTPRequestHandler):
    comments = []
    calls = []
    fail_with = None

    def _send(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else None

    def do_GET(self):
        FakeGitHub.calls.append(("GET", self.path, self.headers.get("Authorization")))
        if FakeGitHub.fail_with:
            return self._send(FakeGitHub.fail_with, {"message": "Resource not accessible by integration"})
        self._send(200, FakeGitHub.comments)

    def do_POST(self):
        body = self._body()
        FakeGitHub.calls.append(("POST", self.path, body["body"][:30]))
        FakeGitHub.comments.append({"id": len(FakeGitHub.comments) + 100, "body": body["body"]})
        self._send(201, {})

    def do_PATCH(self):
        body = self._body()
        FakeGitHub.calls.append(("PATCH", self.path, body["body"][:30]))
        self._send(200, {})

    def log_message(self, *a):
        pass


@pytest.fixture
def github(tmp_path, monkeypatch):
    FakeGitHub.comments, FakeGitHub.calls, FakeGitHub.fail_with = [{"id": 7, "body": "unrelated comment"}], [], None
    server = HTTPServer(("127.0.0.1", 0), FakeGitHub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 12}}))
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_API_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("GITHUB_REPOSITORY", "me/proj")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    yield summary
    server.shutdown()


def test_comment_created_then_updated(run_dir, github, monkeypatch):
    monkeypatch.chdir(run_dir)
    runner = CliRunner()
    first = runner.invoke(app, ["ci-report", "drift-check-results.tsv", "--comment"])
    assert first.exit_code == 0, first.output
    assert "PR comment created on #12" in first.output
    second = runner.invoke(app, ["ci-report", "drift-check-results.tsv", "--comment"])
    assert "PR comment updated on #12" in second.output
    methods = [(m, p) for m, p, _ in FakeGitHub.calls]
    assert ("POST", "/repos/me/proj/issues/12/comments") in methods
    assert ("PATCH", "/repos/me/proj/issues/comments/101") in methods
    assert FakeGitHub.calls[0][2] == "Bearer ghs_secret"
    assert "ghs_secret" not in first.output + second.output
    # job summary written both times, without the hidden marker
    text = github.read_text(encoding="utf-8")
    assert text.count("drift-check: upgrade impact") == 2 and cireport.MARKER not in text


def test_no_permission_is_a_warning_not_a_failure(run_dir, github, monkeypatch):
    FakeGitHub.fail_with = 403
    monkeypatch.chdir(run_dir)
    result = CliRunner().invoke(app, ["ci-report", "drift-check-results.tsv", "--comment"])
    assert result.exit_code == 0
    assert "::warning" in result.output and "pull-requests: write" in result.output


def test_not_a_pull_request(run_dir, github, monkeypatch, tmp_path):
    (tmp_path / "event.json").write_text(json.dumps({"ref": "refs/heads/main"}))
    monkeypatch.chdir(run_dir)
    result = CliRunner().invoke(app, ["ci-report", "drift-check-results.tsv", "--comment"])
    assert "Not a pull request" in result.output and FakeGitHub.calls == []
