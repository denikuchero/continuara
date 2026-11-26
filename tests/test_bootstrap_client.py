from __future__ import annotations

import importlib.util
import json
import io
import stat
import pytest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from codex_memory_hub import __version__


def load_client():
    path = Path(__file__).parents[1] / "src/codex_memory_hub/static/continuara-client.py"
    spec = importlib.util.spec_from_file_location("continuara_bootstrap_client", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('answer,field', [('1', 'selected_project'), ('0', 'create_project'), ('', None)])
def test_exchange_selection_uses_real_controlling_terminal(tmp_path, monkeypatch, answer, field):
    """Regression: r+ fails on an actual PTY, unlike StringIO mocks."""
    import os
    import errno
    import pty
    import select
    import signal
    import time
    module = load_client()
    path = tmp_path / 'device.json'
    calls = []

    def request(url, route, body):
        calls.append(dict(body))
        if len(calls) == 1:
            return 200, {'selection_required': True, 'new_project_name': 'New',
                         'candidates': [{'id': 'target', 'name': 'Target', 'slug': 'target'}]}
        assert field and body[field] == ('target' if field == 'selected_project' else True)
        return 200, {'project_id': 'target'}

    monkeypatch.setattr(module, 'request', request)
    pid, master = pty.fork()
    if pid == 0:
        try:
            # Like curl | sh, stdin is not the user's terminal input.
            with open('/dev/null') as source:
                os.dup2(source.fileno(), 0)
            module.exchange(SimpleNamespace(credential_file=str(path), url='https://fixture.test',
                            code='fixture', repository_name='New', repository_remote=None))
            os._exit(0 if field else 2)
        except SystemExit:
            os._exit(0 if field is None else 3)
        except BaseException:
            os._exit(4)
    output, status = b'', None
    terminal_closed = False
    try:
        os.write(master, (answer + '\n').encode())
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if terminal_closed:
                # PTY EIO can precede the child becoming waitable. Keep the same
                # deadline, but wait for process exit instead of declaring a hang.
                time.sleep(.01)
            elif select.select([master], [], [], .1)[0]:
                try:
                    chunk = os.read(master, 4096)
                    output += chunk
                    terminal_closed = not chunk
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    terminal_closed = True
            waited, status = os.waitpid(pid, os.WNOHANG)
            if waited:
                pid = None
                break
        if pid:
            waited, status = os.waitpid(pid, os.WNOHANG)
            if waited:
                pid = None
        assert pid is None, 'terminal selection did not finish'
        assert os.waitstatus_to_exitcode(status) == 0, output.decode(errors='replace')
        assert path.exists() == bool(field)
    finally:
        os.close(master)
        if pid:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


def test_ambiguous_exchange_without_terminal_does_not_consume_or_save(tmp_path, monkeypatch):
    module = load_client()
    calls = []
    def request(*args):
        calls.append(args)
        return 200, {'selection_required': True}
    def no_terminal(*args, **kwargs):
        raise OSError('no controlling terminal')
    monkeypatch.setattr(module, 'request', request)
    monkeypatch.setattr(module, 'open', no_terminal, raising=False)
    path = tmp_path / 'device.json'
    with pytest.raises(SystemExit, match='Нужно выбрать проект'):
        module.exchange(SimpleNamespace(credential_file=str(path), url='https://fixture.test',
                        code='fixture', repository_name='New', repository_remote=None))
    assert len(calls) == 1 and not path.exists()


@pytest.mark.parametrize('locator,expected', [
    ('repo:docs/source.md', 'available'), ('repo:docs/source.md#section', 'available'),
    ('repo:missing.md', 'missing'), ('repo:docs', 'not_regular_file'),
    ('repo:../outside.md', 'denied'), ('repo:/etc/passwd', 'denied'),
    ('repo:.env', 'denied'), ('repo:.continuara/local/device.json', 'denied'),
    ('repo:secrets/token', 'denied'), ('repo:docs/key.pem', 'denied'),
    ('repo:docs/%2e%2e/key', 'denied'), ('repo:docs/source.md?token=hidden', 'denied'),
    ('https://127.0.0.1/private', 'requires_external_connector'),
    ('file:///etc/passwd', 'requires_external_connector'),
    ('repo:escape', 'denied'), ('repo:linked/source.md', 'denied'),
    ('repo:fifo', 'not_regular_file'),
])
def test_source_access_is_local_safe_and_content_free(tmp_path, monkeypatch, locator, expected):
    import os
    module = load_client()
    root = tmp_path / 'repo'
    (root / 'docs').mkdir(parents=True)
    (root / 'docs/source.md').write_text('DO_NOT_RETURN_SOURCE_CONTENT', encoding='utf-8')
    (root / 'escape').symlink_to('/etc/passwd')
    (root / 'linked').symlink_to(root / 'docs', target_is_directory=True)
    os.mkfifo(root / 'fifo')
    monkeypatch.setenv('CONTINUARA_REPOSITORY_ROOT', str(root))
    target = {'resource_id': 'source-id', 'resource_version': 1, 'locator': locator}
    result = module.local_source_access(target)
    assert result['status'] == expected
    assert result['scope'] == 'calling_harness_only'
    assert 'DO_NOT_RETURN_SOURCE_CONTENT' not in json.dumps(result)
    assert 'fingerprint' not in result


def test_source_access_requires_root_and_authorized_server_result(tmp_path, monkeypatch):
    module = load_client()
    monkeypatch.delenv('CONTINUARA_REPOSITORY_ROOT', raising=False)
    target = {'resource_id': 'source-id', 'resource_version': 1, 'locator': 'repo:README.md', 'status': 'requires_local_connector'}
    assert module.local_source_access(target)['status'] == 'requires_repository_root'
    message = {'method': 'tools/call', 'params': {'name': 'resource_access_check', 'arguments': {'resource_id': 'source-id'}}}
    response = {'result': {'structuredContent': target}}
    assert module.resolve_local_source(message, response)['result']['structuredContent']['status'] == 'requires_repository_root'
    monkeypatch.setattr(module, 'local_source_access', lambda _: pytest.fail('unauthorized source opened'))
    for denied in ({'error': {'message': 'Denied'}}, {'result': {'isError': True, 'structuredContent': target}}, {'result': {'structuredContent': {**target, 'resource_id': 'other'}}}):
        assert module.resolve_local_source(message, denied) is denied


def test_release_versions_stay_in_sync():
    module = load_client()
    launcher = (Path(__file__).parents[1] / "src/codex_memory_hub/static/continuara-launcher.sh").read_text(encoding="utf-8")
    assert module.CLIENT_VERSION == __version__
    assert f"LAUNCHER_VERSION={__version__}" in launcher


def test_dependency_free_client_exchanges_and_verifies_mcp(tmp_path, capsys, monkeypatch):
    module = load_client()
    seen = []

    def fake_request(url, path, body=None, token=None):
        seen.append((url, path, body, token))
        if path == "/version":
            return 200, {"minimum_supported_client_version": module.CLIENT_VERSION}
        if path.endswith("/device-pairings/exchange"):
            return 200, {"device_id": "dev-1", "harness": "codex", "project_slug": "archivarius-online", "access_token": "access", "refresh_token": "refresh", "access_expires_at": "2099-01-01T00:00:00Z"}
        return 200, {"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "continuara"}}}

    monkeypatch.setattr(module, "request", fake_request)
    credential = tmp_path / "nested/device.json"
    args = SimpleNamespace(url="https://continuara.example", code="cvp_once", repository_name="archivarius.online", repository_remote="git@example/archivarius.git", credential_file=str(credential))
    module.exchange(args)
    assert stat.S_IMODE(credential.stat().st_mode) == 0o600
    stored = json.loads(credential.read_text())
    assert stored["url"] == args.url
    assert stored["refresh_token"] == "refresh"
    module.doctor(SimpleNamespace(url=args.url, credential_file=str(credential)))
    assert "connection verified" in capsys.readouterr().out
    assert seen[0][1:] == ("/api/v1/auth/device-pairings/exchange", {"code": "cvp_once", "repository_name": "archivarius.online", "repository_remote": "git@example/archivarius.git"}, None)
    assert seen[1][1] == "/version"
    assert seen[2][1] == "/mcp"
    assert seen[2][2]["method"] == "initialize"
    assert seen[2][2]["params"]["clientInfo"]["version"] == module.CLIENT_VERSION
    assert seen[2][3] == "access"


def test_client_blocks_mandatory_upgrade(monkeypatch):
    module = load_client()
    monkeypatch.setattr(module, "request", lambda *_args, **_kwargs: (200, {"minimum_supported_client_version": "2.10.0"}))
    try:
        module.check_compatibility("https://continuara.example")
    except RuntimeError as exc:
        assert "no longer supported" in str(exc)
        assert "2.10.0" in str(exc)
    else:
        raise AssertionError("outdated client was accepted")


def test_client_offline_check_uses_last_verified_copy(monkeypatch, capsys):
    module = load_client()
    monkeypatch.setattr(module, "request", lambda *_args, **_kwargs: (_ for _ in ()).throw(urllib.error.URLError("offline")))
    assert module.check_compatibility("https://continuara.example") is None
    assert "last verified local client" in capsys.readouterr().err


def test_device_refresh_is_serialized_with_private_lock(tmp_path, monkeypatch):
    module = load_client()
    credential = tmp_path / "device.json"
    credential.write_text(
        json.dumps(
            {
                "url": "https://continuara.example",
                "access_token": "old-access",
                "refresh_token": "old-refresh",
                "access_expires_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    calls = []

    def fake_request(url, path, body=None, token=None):
        calls.append((url, path, body, token))
        return 200, {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "access_expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }

    monkeypatch.setattr(module, "request", fake_request)
    assert module.credential(credential, "https://unused.example") == ("https://continuara.example", "new-access")
    assert module.credential(credential, "https://unused.example") == ("https://continuara.example", "new-access")
    assert len(calls) == 1
    assert stat.S_IMODE((tmp_path / "device.json.lock").stat().st_mode) == 0o600


def test_proxy_degrades_handshake_when_device_must_be_reconnected(tmp_path, monkeypatch):
    module = load_client()
    credential = tmp_path / "device.json"
    credential.write_text(
        json.dumps({
            "url": "https://continuara.example",
            "access_token": "expired-access",
            "refresh_token": "invalid-refresh",
            "access_expires_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("CMH_TOKEN_FILE", str(credential))
    monkeypatch.setenv("CMH_URL", "https://continuara.example")
    monkeypatch.setenv("CONTINUARA_SKIP_COMPATIBILITY_CHECK", "1")
    monkeypatch.setattr(module, "request", lambda *_args, **_kwargs: (401, None))
    monkeypatch.setattr(module.sys, "stdin", io.StringIO(
        json.dumps({"jsonrpc":"2.0","id":7,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}) + "\n" +
        json.dumps({"jsonrpc":"2.0","id":8,"method":"tools/list","params":{}}) + "\n"
    ))
    output = io.StringIO()
    monkeypatch.setattr(module.sys, "stdout", output)

    module.proxy()

    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert rows[0]["id"] == 7
    assert rows[0]["result"]["serverInfo"]["name"] == "continuara"
    assert "unavailable" in rows[0]["result"]["instructions"]
    assert rows[1] == {"jsonrpc": "2.0", "id": 8, "result": {"tools": []}}


def test_status_reports_reconnect_required_without_exposing_credential(tmp_path, monkeypatch, capsys):
    module = load_client()
    credential = tmp_path / "device.json"
    credential.write_text(
        json.dumps({
            "url": "https://continuara.example",
            "access_token": "expired-access",
            "refresh_token": "do-not-print-this",
            "access_expires_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(module, "request", lambda *_args, **_kwargs: (401, None))
    try:
        module.status(SimpleNamespace(url="https://continuara.example", credential_file=str(credential)))
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("invalid credential was reported as connected")
    output = capsys.readouterr().out
    assert "reconnect required" in output
    assert "do-not-print-this" not in output
