import json
import os
import subprocess

from test_launcher_update import launcher_environment


def test_upgrade_promotes_newer_device_copy_to_shared_registry(tmp_path):
    env, launcher, client = launcher_environment(tmp_path)
    repo = tmp_path/'repo'; local = repo/'.continuara/local/codex.device.json'
    local.parent.mkdir(parents=True)
    canonical = tmp_path/'config/continuara/credentials/agent.json'
    canonical.parent.mkdir(parents=True)
    base = {'url':'https://continuara.example','project_slug':'demo','device_id':'same-fixture-device'}
    local.write_text(json.dumps({**base,'access_token':'fresh-fixture','access_expires_at':'2099-01-01T00:00:00Z'}))
    canonical.write_text(json.dumps({**base,'access_token':'stale-fixture','access_expires_at':'2098-01-01T00:00:00Z'}))
    (repo/'.continuara/config.json').write_text(json.dumps({'url':base['url'],'project':'demo','credential':'.continuara/local/codex.device.json'}))
    (canonical.parents[1]/'connections.json').write_text(json.dumps({'connections':[{'url':base['url'],'project':'demo','credential':str(canonical)}]}))
    fake_git = tmp_path/'bin/git'
    fake_git.write_text('#!/bin/sh\npwd\n'); fake_git.chmod(0o700)
    client.write_text("import os; print(os.environ['CMH_TOKEN_FILE'])\n")
    env.update({'XDG_CONFIG_HOME':str(tmp_path/'config'),'CONTINUARA_FAKE_CORRUPT':'1'})
    result = subprocess.run(['sh',str(launcher)],cwd=repo,env=env,capture_output=True,text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(canonical)
    assert json.loads(canonical.read_text())['access_token'] == 'fresh-fixture'
    # Subsequent cloned sessions all share this file and its lock, not two refresh copies.
    assert 'fresh-fixture' not in result.stdout + result.stderr
