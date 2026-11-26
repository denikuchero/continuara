"""Exercise the actual downloaded curl | sh path; stub only harness registration."""
import json
import os
from pathlib import Path
import shlex
import socket
import subprocess
import threading
import time

import uvicorn


def test_copied_command_connects_new_repository_and_renamed_clone(client, tmp_path):
    registered = client.post('/api/v1/auth/register', json={
        'username': 'pipeline-owner', 'password': 'long fixture password', 'display_name': 'Owner',
        'organization_name': 'Pipeline', 'project_name': 'My project',
    }).json()
    headers = {'X-CSRF-Token': registered['csrf_token']}
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    harness = binaries / 'codex'
    harness.write_text('#!/bin/sh\ncase "$*" in\n"mcp get continuara") exit 1;;\n"mcp add continuara "*) printf "%s\\n" "$*" >> "$CONTINUARA_TEST_REGISTRATIONS";;\n*) exit 2;;\nesac\n')
    harness.chmod(0o700)
    registrations = tmp_path / 'registrations'
    env = {**os.environ, 'PATH': str(binaries) + ':' + os.environ['PATH'],
           'XDG_DATA_HOME': str(tmp_path / 'data'), 'XDG_CONFIG_HOME': str(tmp_path / 'config'),
           'CONTINUARA_TEST_REGISTRATIONS': str(registrations), 'NO_PROXY': '127.0.0.1'}
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    url = f'http://127.0.0.1:{sock.getsockname()[1]}'
    server = uvicorn.Server(uvicorn.Config(client.app, lifespan='off', log_level='error'))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(.02)
        assert server.started
        project_ids = []
        for name in ('new-repository', 'renamed-clone'):
            root = tmp_path / name
            root.mkdir()
            subprocess.run(['git', 'init', '-q', str(root)], check=True)
            subprocess.run(['git', '-C', str(root), 'remote', 'add', 'origin',
                            'https://example.test/pipeline/repo.git'], check=True)
            issued = client.post('/api/v1/auth/device-pairings', headers=headers, json={
                'project': 'default', 'name': 'Pipeline agent', 'harness': 'codex',
                'subject_ref': 'agent:pipeline', 'auto_discover': True,
            })
            assert issued.status_code == 201
            code = issued.json()['code']
            command = f'curl -fsSL {shlex.quote(url + "/install.sh")} | sh -s -- --url {shlex.quote(url)} --code {shlex.quote(code)} --harness codex'
            result = subprocess.run(['sh', '-c', command], cwd=root, env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=30, start_new_session=True)
            assert result.returncode == 0, (result.stdout + result.stderr).replace(code, '[redacted]')
            assert 'MCP connection verified' in result.stdout
            credential = json.loads((root / '.continuara/local/codex.device.json').read_text())
            project_ids.append(credential['project_id'])
            assert credential['project_slug'] == 'new-repository'
            assert (root / '.continuara/config.json').is_file()
            assert (root / '.agents/skills/continuara-workflow/SKILL.md').is_file()
            assert 'continuara:workflow:start' in (root / 'AGENTS.md').read_text()
        assert project_ids[0] == project_ids[1] != registered['project_id']
        assert len(registrations.read_text().splitlines()) == 2
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
