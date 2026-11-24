import json
from pathlib import Path

import pytest
from scripts.verify_fuyun import load_profile, build_fingerprint, run_javac


def test_profile_is_inherited_from_project_agents_and_cannot_escape(tmp_path):
    repo = tmp_path / 'backend'
    repo.mkdir()
    (repo / 'settings.gradle').write_text('')
    agents = tmp_path / 'AGENTS.md'
    agents.write_text('```fuyun-verify\n' + json.dumps({'backend': {'repo': 'backend'}}) + '\n```\n')
    assert load_profile(repo, 'backend')[0] == repo
    with pytest.raises(ValueError, match='未配置'):
        load_profile(repo, 'other')
    agents.write_text('```fuyun-verify\n' + json.dumps({'backend': {'repo': '..'}}) + '\n```\n')
    with pytest.raises(ValueError, match='位于项目内'):
        load_profile(repo, 'backend')


def test_direct_compile_requires_current_sources_and_invalidates_build_changes(tmp_path):
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'build.gradle').write_text('before')
    jdk = tmp_path / 'jdk/bin'
    jdk.mkdir(parents=True)
    javac = jdk / 'javac'
    javac.write_text('#!/bin/sh\nexit 0\n')
    javac.chmod(0o755)
    cp = repo / 'classpath.txt'
    cp.write_text(str(repo))
    profile = {'java_home': str(jdk.parent), 'classpath': 'classpath.txt', 'module': 'module', 'build_fingerprint': build_fingerprint(repo)}
    with pytest.raises(ValueError, match='本次改动源码'):
        run_javac(repo, profile, ['a.Test'], [], tmp_path / 'out')
    (repo / 'build.gradle').write_text('changed')
    assert run_javac(repo, profile, ['a.Test'], ['anything.java'], tmp_path / 'out')['status'] == 'environment_unavailable'


def test_verification_event_keeps_scope_without_copying_responses(tmp_path):
    from unittest.mock import Mock
    from models.workbench import Project
    from services.pi_workbench_service import PiRuntime
    from services.task_result_service import RESULT_FILE
    (tmp_path / RESULT_FILE).write_text(json.dumps({'behavior_revision': 2}))
    runtime = PiRuntime('item', 'run', Project(id=1, name='test', repo_path='/tmp'), 'session', 'verify', 'delivery', str(tmp_path))
    runtime._event = Mock()
    runtime._handle_event({'type': 'tool_execution_start', 'toolName': 'fuyun_verify', 'toolCallId': 'call', 'args': {}})
    runtime._handle_event({'type': 'tool_execution_end', 'toolCallId': 'call', 'result': {'details': {'fuyun_verification': {
        'kind': 'backend', 'status': 'passed', 'runtime': 'pending', 'summary_path': '/tmp/evidence/verification.json', 'raw': 'private-response',
        'checks': [{'check_id': 'case', 'name': '列表基础查询', 'status': 'failed', 'scope': 'runtime',
                    'phase': 'basic', 'view_code': 'orders', 'http_status': 500, 'raw': 'private-check-response'}],
    }}}})
    kind, _, data = runtime._event.call_args.args
    assert kind == 'fuyun_verification' and data['runtime'] == 'pending'
    assert data['behavior_revision'] == 2
    assert 'private-response' not in json.dumps(data)
    assert data['checks'][0]['view_code'] == 'orders' and data['checks'][0]['http_status'] == 500
    assert 'private-check-response' not in json.dumps(data)
