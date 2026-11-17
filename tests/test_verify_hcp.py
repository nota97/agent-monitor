import json
from scripts.verify_hcp import preflight, run_tests


def fixture_project(tmp_path):
    project = tmp_path / "project"
    source = project / "ics-test/src/test/java/com/example/ExampleTest.java"
    source.parent.mkdir(parents=True)
    source.write_text("class ExampleTest {}")
    (project / "settings.gradle").write_text("include 'ics-test'")
    import subprocess
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    subprocess.run(["git", "-C", str(project), "-c", "user.name=Test", "-c", "user.email=test@local", "-c", "core.hooksPath=/dev/null", "commit", "--allow-empty", "-qm", "fixture"], check=True)
    gradle = tmp_path / "gradle"
    gradle.write_text("#!/bin/sh\nif [ \"$1\" = --version ]; then echo 'Gradle 6.9.1'; exit 0; fi\nexit 1\n")
    gradle.chmod(0o755)
    java = tmp_path / "java/bin/java"
    java.parent.mkdir(parents=True)
    java.write_text('#!/bin/sh\necho \'java version "1.8.0_345"\' >&2\n')
    java.chmod(0o755)
    return project, java.parents[1], gradle


def test_preflight_checks_presence_without_exposing_credentials(tmp_path, monkeypatch):
    project, java, gradle = fixture_project(tmp_path)
    monkeypatch.setenv("TEST_HCP_SECRET", "secret-never-print")
    result = preflight(project, java, gradle, "TEST_HCP_SECRET", None)
    assert result["status"] == "ready"
    assert "secret-never-print" not in json.dumps(result)
    monkeypatch.delenv("TEST_HCP_SECRET")
    assert preflight(project, java, gradle, "TEST_HCP_SECRET", None)["status"] == "environment_unavailable"


def test_unchanged_failure_is_not_repeated_and_parameter_change_allows_retry(tmp_path):
    project, java, gradle = fixture_project(tmp_path)
    output = tmp_path / "output"
    args = (project, java, gradle, "ics-test", ["com.example.ExampleTest"], output, 10)
    assert run_tests(*args)["status"] == "failed"
    assert run_tests(*args)["status"] == "unchanged_failure"
    assert run_tests(*args, retry_reason="修正本地依赖缓存")["status"] == "failed"


def test_timeout_kills_build_and_does_not_claim_success(tmp_path):
    project, java, gradle = fixture_project(tmp_path)
    gradle.write_text("#!/bin/sh\nsleep 30\n")
    result = run_tests(project, java, gradle, "ics-test", ["com.example.ExampleTest"], tmp_path / "output", 1)
    assert result["status"] == "timeout" and result["exit_code"] is None
    assert result["duration_seconds"] < 5
