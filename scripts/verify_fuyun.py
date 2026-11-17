#!/usr/bin/env python3
"""浮云后端固定验证入口；项目差异只读取 AGENTS.md 的 fuyun-verify JSON 块。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import socket
import tempfile
from contextlib import contextmanager

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_hcp import preflight, run_tests


def load_profile(root: Path, name: str) -> tuple[Path, dict]:
    for directory in [root.resolve(), *root.resolve().parents]:
        path = directory / "AGENTS.md"
        if not path.is_file():
            continue
        match = re.search(r"(?m)^```fuyun-verify\s*\n(.*?)^```\s*$", path.read_text(), re.S)
        if match:
            profiles = json.loads(match[1])
            if name not in profiles:
                raise ValueError(f"AGENTS.md 未配置验证目标 {name}，可用：{', '.join(profiles)}")
            profile = profiles[name]
            repo = (directory / profile["repo"]).resolve()
            if not repo.is_relative_to(directory) or not (repo / "settings.gradle").is_file():
                raise ValueError("验证仓库必须位于项目内且包含 settings.gradle")
            return repo, profile
    raise ValueError("项目 AGENTS.md 缺少 fuyun-verify 配置；先配置已跑通入口")


def build_fingerprint(repo: Path) -> str:
    files = sorted(p for p in repo.rglob("*.gradle") if not any(x in p.parts for x in ["build", ".gradle", ".git"]))
    return hashlib.sha256(b"".join(str(p.relative_to(repo)).encode() + p.read_bytes() for p in files)).hexdigest()


def run_javac(repo: Path, profile: dict, tests: list[str], sources: list[str], output: Path, retry_reason: str = "") -> dict:
    java = Path(profile["java_home"]).expanduser()
    if not (java / "bin/javac").is_file():
        java = java / "zulu-8.jdk/Contents/Home"
    classpath_file = (repo / profile["classpath"]).resolve()
    if not (java / "bin/javac").is_file() or not classpath_file.is_file():
        return {"status": "environment_unavailable", "reason": "固定 JDK 或依赖清单缺失"}
    if build_fingerprint(repo) != profile["build_fingerprint"]:
        return {"status": "environment_unavailable", "reason": "Gradle 定义已变化，须更新固定依赖清单及指纹"}
    entries = [Path(p) for p in classpath_file.read_text().strip().split(os.pathsep) if p]
    if not entries or any(not p.exists() or "work" in p.parts for p in entries):
        return {"status": "environment_unavailable", "reason": "固定依赖缺失或混入历史任务编译产物"}
    module = repo / profile["module"]
    selected = []
    for source in sources:
        path = (repo / source).resolve()
        if not path.is_relative_to(repo) or not path.is_file() or path.suffix != ".java":
            raise ValueError("source 必须是当前仓库内的 Java 源码")
        selected.append(path)
    if not selected:
        raise ValueError("javac 入口需要 source，明确编译本次改动源码")
    for test in tests:
        if not re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+", test):
            raise ValueError("test 必须是完整类名")
        path = module / "src/test/java" / (test.replace(".", "/") + ".java")
        if not path.is_file():
            raise ValueError(f"测试类不存在：{test}")
        selected.append(path)
    output.mkdir(parents=True, exist_ok=True)
    result_path = output / "verification-run.json"
    # 所选源码、当前 XML/资源和依赖状态均参与指纹，避免复用失效证据。
    resources = [p for base in [module / "src/main/java", module / "src/main/resources"] if base.exists()
                 for p in base.rglob("*") if p.is_file() and p.suffix != ".java"]
    fingerprint = hashlib.sha256(b"".join(str(p).encode() + p.read_bytes() for p in selected + resources)
                                + json.dumps(profile, sort_keys=True).encode() + classpath_file.read_bytes()
                                + repr([(str(p), p.stat().st_mtime_ns) for p in entries]).encode()).hexdigest()
    if result_path.exists():
        previous = json.loads(result_path.read_text())
        if previous.get("fingerprint") == fingerprint and previous.get("status") in {"failed", "timeout"} and not retry_reason:
            return {"status": "unchanged_failure", "reason": "相同验证已失败；修正代码/环境后再运行"}
    classes = output / "classes"
    if classes.exists():
        shutil.rmtree(classes)
    classes.mkdir()
    for resource in resources:
        base = module / ("src/main/resources" if resource.is_relative_to(module / "src/main/resources") else "src/main/java")
        target = classes / resource.relative_to(base)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(resource, target)
    cp = os.pathsep.join([str(classes), *map(str, entries)])
    command = [str(java / "bin/javac"), "-encoding", "UTF-8", "-source", "8", "-target", "8", "-cp", cp, "-d", str(classes)]
    lombok = next((p for p in entries if "/lombok/" in str(p) and p.suffix == ".jar"), None)
    if lombok:
        command.extend(["-processorpath", str(lombok), "-processor", "lombok.launch.AnnotationProcessorHider$AnnotationProcessor"])
    started = time.monotonic()
    status, code = "failed", None
    timeout = profile.get("timeout", 180)
    with (output / "verification.log").open("w") as log:
        try:
            code = subprocess.run(command + list(map(str, selected)), cwd=repo, stdout=log, stderr=subprocess.STDOUT, timeout=timeout).returncode
            if code == 0:
                remaining = max(1, timeout - (time.monotonic() - started))
                code = subprocess.run([str(java / "bin/java"), "-cp", cp, "org.junit.runner.JUnitCore", *tests], cwd=repo,
                                      stdout=log, stderr=subprocess.STDOUT, timeout=remaining).returncode
                log.flush()
                text = (output / "verification.log").read_text()
                status = "passed" if code == 0 and re.search(r"OK \([1-9]\d* tests?\)", text) else "failed"
        except subprocess.TimeoutExpired:
            status, code = "timeout", None
    result = {"status": status, "exit_code": code, "fingerprint": fingerprint,
              "duration_seconds": round(time.monotonic() - started, 3),
              "compiled_sources": [str(p.relative_to(repo)) for p in selected], "tests": tests,
              "scope": "仅当前指定源码、当前模块资源及指定测试；其他依赖复用固定编译产物，非全仓构建或业务验证"}
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return result


@contextmanager
def isolated_postgres(config: dict | None, output: Path):
    if not config:
        yield
        return
    tools = Path(config["bin"]).expanduser()
    variable, user = config["env"], config["user"]
    with tempfile.TemporaryDirectory(prefix="fuyun-test-pg-") as temp:
        root = Path(temp)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        output.mkdir(parents=True, exist_ok=True)
        with (output / "postgres.log").open("w") as log:
            subprocess.run([str(tools / "initdb"), "-D", str(root / "data"), "-U", user, "-A", "trust", "--no-locale", "-E", "UTF8"], stdout=log, stderr=log, timeout=30, check=True)
            subprocess.run([str(tools / "pg_ctl"), "-D", str(root / "data"), "-l", str(root / "server.log"), "-o", f"-F -p {port} -h 127.0.0.1 -k {root}", "-w", "start"], stdout=log, stderr=log, timeout=30, check=True)
            previous = os.environ.get(variable)
            os.environ[variable] = f"jdbc:postgresql://127.0.0.1:{port}/postgres"
            try:
                yield
            finally:
                if previous is None:
                    os.environ.pop(variable, None)
                else:
                    os.environ[variable] = previous
                subprocess.run([str(tools / "pg_ctl"), "-D", str(root / "data"), "-m", "immediate", "-w", "stop"], stdout=log, stderr=log, timeout=15, check=True)


def verify(root: Path, target: str, tests: list[str], sources: list[str], output: Path, retry_reason: str = "") -> dict:
    if not tests:
        raise ValueError("必须显式指定测试类，不运行全仓测试")
    repo, profile = load_profile(root, target)
    if profile["runner"] == "javac":
        result = run_javac(repo, profile, tests, sources, output, retry_reason)
    elif profile["runner"] == "gradle":
        java, gradle = Path(profile["java_home"]).expanduser(), Path(profile["gradle"]).expanduser()
        result = preflight(repo, java, gradle, None, None)
        if result["status"] == "ready":
            with isolated_postgres(profile.get("test_postgres"), output):
                result = run_tests(repo, java, gradle, profile["module"], tests, output, profile.get("timeout", 180), retry_reason)
            counts = result.get("counts", {})
            if counts.get("tests") and counts.get("tests") == counts.get("skipped"):
                result = {**result, "status": "environment_unavailable", "reason": "测试全部跳过，前置条件未满足"}
    else:
        raise ValueError("AGENTS.md runner 仅支持 gradle 或 javac")
    return {**result, "target": target, "repo": str(repo), "runtime": "pending"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-root", type=Path, default=Path.cwd())
    parser.add_argument("--target", required=True)
    parser.add_argument("--test", action="append", required=True)
    parser.add_argument("--source", action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--retry-reason", default="")
    args = parser.parse_args()
    try:
        result = verify(args.project_root, args.target, args.test, args.source, args.output, args.retry_reason)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        result = {"status": "environment_unavailable", "reason": str(exc) if isinstance(exc, (ValueError, KeyError)) else type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
