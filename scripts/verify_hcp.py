#!/usr/bin/env python3
"""丰瑞定向验证：先探测环境，再以固定 Java/Gradle 运行显式指定的测试。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET


def preflight(project: Path, java_home: Path, gradle: Path, credential_env: str | None, probe: str | None) -> dict:
    checks = {"project": (project / "settings.gradle").is_file(),
              "java": False, "gradle": False}
    env = {**os.environ, "JAVA_HOME": str(java_home)}
    for name, command, version in [("java", [str(java_home / "bin/java"), "-version"], r'version "1\.8\.'),
                                   ("gradle", [str(gradle), "--version", "--offline"], r"Gradle 6\.9\.1\b")]:
        try:
            result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
            checks[name] = result.returncode == 0 and bool(re.search(version, result.stdout + result.stderr))
        except (OSError, subprocess.TimeoutExpired):
            pass
    if credential_env:
        checks["credential_configured"] = bool(os.environ.get(credential_env))
    if probe:
        host, port = probe.rsplit(":", 1)
        command = [sys.executable, "-c", "import socket,sys; socket.create_connection((sys.argv[1],int(sys.argv[2])),timeout=3).close()", host, port]
        try:
            checks["service_reachable"] = subprocess.run(command, capture_output=True, timeout=5).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            checks["service_reachable"] = False
    return {"status": "ready" if all(checks.values()) else "environment_unavailable", "checks": checks}


def run_tests(project: Path, java_home: Path, gradle: Path, module: str, tests: list[str], output: Path,
              timeout: int, retry_reason: str = "") -> dict:
    module_path = project / module
    if not re.fullmatch(r"ics-[\w-]+", module) or not module_path.is_dir():
        raise ValueError("测试模块不存在")
    for test in tests:
        if not re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+", test):
            raise ValueError("--test 必须是完整类名，不接受通配符")
        if not (module_path / "src/test/java" / (test.replace(".", "/") + ".java")).is_file():
            raise ValueError(f"指定测试不存在：{test}")
    output.mkdir(parents=True, exist_ok=True)
    previous_path = output / "verification-run.json"
    # 指纹仅落哈希；不将源码 diff、环境变量值或凭证写入摘要。
    diff = subprocess.run(["git", "diff", "--no-ext-diff", "HEAD"], cwd=project, capture_output=True, timeout=10)
    if diff.returncode:
        raise ValueError("无法读取 Git 基线，未执行测试")
    selected = b"".join((module_path / "src/test/java" / (t.replace(".", "/") + ".java")).read_bytes() for t in tests)
    fingerprint = hashlib.sha256(diff.stdout + selected + json.dumps([str(project), module, tests, str(java_home), str(gradle), timeout]).encode()).hexdigest()
    if previous_path.is_file():
        previous = json.loads(previous_path.read_text())
        if previous.get("fingerprint") == fingerprint and previous.get("status") in {"failed", "timeout"} and not retry_reason.strip():
            return {"status": "unchanged_failure", "reason": "相同验证已失败；修改相关代码/参数后重试，环境变化时提供 --retry-reason"}
    includes = [test.replace(".", "/") + ".java" for test in tests]
    with tempfile.TemporaryDirectory(prefix="hcp-tests-") as temp:
        init = Path(temp) / "focused.gradle"
        init.write_text("gradle.projectsEvaluated { gradle.rootProject.project(':" + module + "').sourceSets.test.java.setIncludes(" + json.dumps(includes) + ") }\n")
        command = [str(gradle), "-p", str(project), "-I", str(init), "--offline", "--no-daemon", "--console=plain",
                   f":{module}:cleanTest", f":{module}:test"]
        for test in tests:
            command.extend(["--tests", test])
        started = time.monotonic()
        wall_started = time.time()
        with (output / "verification.log").open("w") as log:
            process = subprocess.Popen(command, env={**os.environ, "JAVA_HOME": str(java_home)}, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code = process.wait(timeout=timeout)
                status = "passed" if code == 0 else "failed"
            except subprocess.TimeoutExpired:
                import signal
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                code, status = None, "timeout"
    counts = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for path in (module_path / "build/test-results/test").glob("TEST-*.xml"):
        if path.stat().st_mtime < wall_started:
            continue
        root = ET.parse(path).getroot()
        for field in counts:
            counts[field] += int(root.get(field, "0"))
    if status == "passed" and (counts["tests"] == 0 or counts["errors"] or counts["failures"] or counts["tests"] == counts["skipped"]):
        status = "failed"
    result = {"status": status, "exit_code": code, "counts": counts, "fingerprint": fingerprint,
              "duration_seconds": round(time.monotonic() - started, 3), "retry_reason": retry_reason,
              "scope": "离线定向测试；不代表平台业务验证通过"}
    previous_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, default=Path.home() / "JobProjects/hcp/project/backend/ics-cs-bck-hcp")
    parser.add_argument("--java-home", type=Path, default=Path.home() / ".sdkman/candidates/java/8.0.345-zulu")
    parser.add_argument("--gradle", type=Path, default=Path.home() / ".sdkman/candidates/gradle/6.9.1/bin/gradle")
    parser.add_argument("--module", default="ics-another-cs-services")
    parser.add_argument("--test", action="append", default=[])
    parser.add_argument("--output", type=Path)
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--credential-env")
    parser.add_argument("--probe", help="只探测 TCP 可达性，格式 host:port")
    parser.add_argument("--retry-reason", default="")
    args = parser.parse_args()
    if args.timeout <= 0 or (args.test and not args.output):
        parser.error("测试需要 --output，且 --timeout 必须大于 0")
    try:
        result = preflight(args.project, args.java_home, args.gradle, args.credential_env, args.probe)
        if result["status"] == "ready" and args.test:
            result = run_tests(args.project, args.java_home, args.gradle, args.module, args.test, args.output, args.timeout, args.retry_reason)
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["status"] in {"ready", "passed"} else 1
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"status": "failed", "error": str(exc) if isinstance(exc, ValueError) else type(exc).__name__}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
