from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).parents[1]
STATIC = ROOT / "src/codex_memory_hub/static"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fake_curl(tmp_path: Path) -> Path:
    binary = tmp_path / "bin/curl"
    binary.parent.mkdir()
    binary.write_text(
        """#!/bin/sh
set -eu
url=''
output=''
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) output=$2; shift 2 ;;
    -*) shift ;;
    *) url=$1; shift ;;
  esac
done
case "$url" in
  */version) source=$CONTINUARA_FAKE_MANIFEST ;;
  */continuara-client.py)
    if [ "${CONTINUARA_FAKE_CORRUPT:-}" = 1 ]; then printf 'not valid python' > "$output"; exit 0; fi
    source=$CONTINUARA_FAKE_CLIENT ;;
  */continuara-launcher.sh) source=$CONTINUARA_FAKE_LAUNCHER ;;
  */continuara-workflow.SKILL.md) source=$CONTINUARA_FAKE_SKILL ;;
  */continuara-documentation.SKILL.md) source=$CONTINUARA_FAKE_DOCUMENTATION_SKILL ;;
  */continuara-connection.SKILL.md) source=$CONTINUARA_FAKE_CONNECTION_SKILL ;;
  *) exit 22 ;;
esac
cp "$source" "$output"
""",
        encoding="utf-8",
    )
    binary.chmod(0o700)
    return binary.parent


def launcher_environment(tmp_path: Path) -> tuple[dict[str, str], Path, Path]:
    data_home = tmp_path / "data"
    install_dir = data_home / "continuara"
    install_dir.mkdir(parents=True)
    launcher = install_dir / "continuara-launcher.sh"
    client = install_dir / "continuara-client.py"
    launcher.write_bytes((STATIC / "continuara-launcher.sh").read_bytes() + b"\n# old local copy\n")
    launcher.chmod(0o700)
    client.write_text("print('old client')\n", encoding="utf-8")
    client.chmod(0o700)
    manifest = tmp_path / "version.json"
    manifest.write_text(
        json.dumps(
            {
                "client_version": "2.9.0rc1",
                "minimum_supported_client_version": "2.9.0rc1",
                "launcher_version": "2.9.0rc1",
                "minimum_supported_launcher_version": "2.9.0rc1",
                "artifacts": {
                    "client": {"sha256": digest(STATIC / "continuara-client.py")},
                    "launcher": {"sha256": digest(STATIC / "continuara-launcher.sh")},
                    "codex_workflow_skill": {"sha256": digest(STATIC / "continuara-workflow.SKILL.md")},
                    "codex_documentation_skill": {"sha256": digest(STATIC / "continuara-documentation.SKILL.md")},
                    "codex_connection_skill": {"sha256": digest(STATIC / "continuara-connection.SKILL.md")},
                },
            }
        ),
        encoding="utf-8",
    )
    bin_dir = fake_curl(tmp_path)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "XDG_DATA_HOME": str(data_home),
        "CMH_URL": "https://continuara.example",
        "CMH_TOKEN_FILE": str(tmp_path / "missing-token-is-fine-after-update"),
        "CONTINUARA_FAKE_MANIFEST": str(manifest),
        "CONTINUARA_FAKE_CLIENT": str(STATIC / "continuara-client.py"),
        "CONTINUARA_FAKE_LAUNCHER": str(STATIC / "continuara-launcher.sh"),
        "CONTINUARA_FAKE_SKILL": str(STATIC / "continuara-workflow.SKILL.md"),
        "CONTINUARA_FAKE_DOCUMENTATION_SKILL": str(STATIC / "continuara-documentation.SKILL.md"),
        "CONTINUARA_FAKE_CONNECTION_SKILL": str(STATIC / "continuara-connection.SKILL.md"),
    }
    return env, launcher, client


def test_launcher_atomically_updates_client_and_itself(tmp_path: Path):
    env, launcher, client = launcher_environment(tmp_path)
    result = subprocess.run(["sh", str(launcher)], env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 0
    deadline = time.monotonic() + 2
    while (
        client.read_bytes() != (STATIC / "continuara-client.py").read_bytes()
        or launcher.read_bytes() != (STATIC / "continuara-launcher.sh").read_bytes()
    ) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert client.read_bytes() == (STATIC / "continuara-client.py").read_bytes()
    assert launcher.read_bytes() == (STATIC / "continuara-launcher.sh").read_bytes()
    assert result.stdout == "old client\n"


def test_stale_cached_minimum_never_blocks_bootstrap_or_background_repair(tmp_path: Path):
    env, launcher, client = launcher_environment(tmp_path)
    (launcher.parent / "version.json").write_text(
        json.dumps({"minimum_supported_launcher_version": "99.0.0"}), encoding="utf-8"
    )
    result = subprocess.run(["sh", str(launcher)], env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 0
    assert result.stdout == "old client\n"
    deadline = time.monotonic() + 2
    while client.read_bytes() != (STATIC / "continuara-client.py").read_bytes() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert client.read_bytes() == (STATIC / "continuara-client.py").read_bytes()


def test_launcher_update_only_does_not_start_mcp_client(tmp_path: Path):
    env, launcher, _client = launcher_environment(tmp_path)
    result = subprocess.run(["sh", str(launcher), "--update-only"], env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 0
    assert "updated client and launcher" in result.stderr
    assert "CMH_TOKEN_FILE" not in result.stderr


def test_launcher_resolves_moved_clone_from_safe_global_registry(tmp_path: Path):
    env, launcher, client = launcher_environment(tmp_path)
    repository = tmp_path / "moved/shared-runtime"
    repository.mkdir(parents=True)
    bin_dir = Path(env["PATH"].split(":", 1)[0])
    fake_git = bin_dir / "git"
    fake_git.write_text("#!/bin/sh\ncase \"$*\" in *rev-parse*) pwd ;; *remote.origin.url*) echo 'git@example.com:company/shared-runtime.git' ;; esac\n", encoding="utf-8")
    fake_git.chmod(0o700)
    credential = tmp_path / "config/continuara/credentials/shared.codex.device.json"
    credential.parent.mkdir(parents=True)
    credential.write_text('{"refresh_token":"private"}\n', encoding="utf-8")
    credential.chmod(0o600)
    registry = credential.parents[1] / "connections.json"
    registry.write_text(json.dumps({"schema_version": 1, "connections": [{
        "url": "https://continuara.example", "project": "shared-runtime", "harness": "codex",
        "remote_fingerprint": "example.com/company/shared-runtime", "root_alias": "old-location",
        "credential": str(credential),
    }]}), encoding="utf-8")
    client.write_text("import os; print(os.environ['CMH_PROJECT']); print(os.environ['CMH_TOKEN_FILE'])\n", encoding="utf-8")
    env.update({"XDG_CONFIG_HOME": str(tmp_path / "config"), "CONTINUARA_REPOSITORY_BOUND": "1", "CONTINUARA_FAKE_CORRUPT":"1"})
    result = subprocess.run(["sh", str(launcher)], cwd=repository, env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["shared-runtime", str(credential)]
    assert "private" not in result.stdout + result.stderr
    # A fresh clone has the tracked binding but not the ignored device file.
    binding = repository / '.continuara/config.json'
    binding.parent.mkdir()
    binding.write_text(json.dumps({'url':'https://continuara.example','project':'shared-runtime',
                                  'credential':'.continuara/local/codex.device.json'}))
    result = subprocess.run(['sh',str(launcher)],cwd=repository,env=env,text=True,capture_output=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['shared-runtime',str(credential)]
    # Folder/config hints must not select an unrelated credential.
    binding.write_text(json.dumps({'url':'https://evil.example','project':'shared-runtime',
                                  'credential':'.continuara/local/codex.device.json'}))
    result = subprocess.run(['sh',str(launcher)],cwd=repository,env=env,text=True,capture_output=True)
    assert result.returncode != 0 and 'private' not in result.stdout + result.stderr


def test_launcher_rejects_corrupt_download_and_keeps_last_verified_client(tmp_path: Path):
    env, launcher, client = launcher_environment(tmp_path)
    verified = b"print('last verified')\n"
    client.write_bytes(verified)
    env["CONTINUARA_FAKE_CORRUPT"] = "1"
    result = subprocess.run(["sh", str(launcher), "--update-only"], env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 0
    assert "update check failed" in result.stderr
    assert client.read_bytes() == verified


def test_launcher_fails_closed_when_mandatory_update_is_invalid(tmp_path: Path):
    env, launcher, client = launcher_environment(tmp_path)
    manifest_path = Path(env["CONTINUARA_FAKE_MANIFEST"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["minimum_supported_launcher_version"] = "2.10.0"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    env["CONTINUARA_FAKE_CORRUPT"] = "1"
    result = subprocess.run(["sh", str(launcher), "--update-only"], env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 1
    assert "launcher 2.9.0rc54 is no longer supported" in result.stderr
    assert client.read_text(encoding="utf-8") == "print('old client')\n"


def test_legacy_upgrade_reuses_credential_and_registers_launcher(tmp_path: Path):
    env, _launcher, _client = launcher_environment(tmp_path)
    config_dir = tmp_path / "config/continuara"
    config_dir.mkdir(parents=True)
    credential = config_dir / "demo.codex.device.json"
    credential.write_text('{"project_slug":"demo"}\n', encoding="utf-8")
    command_log = tmp_path / "codex.log"
    bin_dir = Path(env["PATH"].split(":", 1)[0])
    codex = bin_dir / "codex"
    codex.write_text(
        """#!/bin/sh
printf '%s\n' "$*" >> "$CONTINUARA_COMMAND_LOG"
if [ "$1 $2" = 'mcp get' ]; then exit 1; fi
exit 0
""",
        encoding="utf-8",
    )
    codex.chmod(0o700)
    python = bin_dir / "python3"
    python.write_text(
        """#!/bin/sh
case "${2:-}" in
  doctor) echo 'Continuara MCP connection verified'; exit 0 ;;
esac
exec "$CONTINUARA_REAL_PYTHON" "$@"
""",
        encoding="utf-8",
    )
    python.chmod(0o700)
    env.update(
        {
            "HOME": str(tmp_path / "home"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "CONTINUARA_COMMAND_LOG": str(command_log),
            "CONTINUARA_REAL_PYTHON": sys.executable,
        }
    )
    result = subprocess.run(
        ["sh", str(STATIC / "install.sh"), "--url", "https://continuara.example", "--upgrade-only", "--project", "demo", "--harness", "codex"],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Updated codex connection" in result.stdout
    logged = command_log.read_text(encoding="utf-8")
    assert "mcp add continuara" in logged
    assert "continuara-launcher.sh" in logged
    assert "CONTINUARA_REPOSITORY_BOUND=1" in logged
    binding = json.loads((tmp_path / ".continuara/config.json").read_text(encoding="utf-8"))
    assert binding["project"] == "demo"
    assert binding["credential"] == ".continuara/local/codex.device.json"
    assert (tmp_path / binding["credential"]).is_file()
    skill = tmp_path / ".agents/skills/continuara-workflow/SKILL.md"
    assert skill.read_bytes() == (STATIC / "continuara-workflow.SKILL.md").read_bytes()
    for adapter in ('.agents', '.claude'):
        for name in ('continuara-workflow', 'continuara-documentation', 'continuara-connection'):
            assert (tmp_path / adapter / 'skills' / name / 'SKILL.md').read_bytes() == (STATIC / f'{name}.SKILL.md').read_bytes()
    connection_skill = tmp_path / ".agents/skills/continuara-connection/SKILL.md"
    assert connection_skill.read_bytes() == (STATIC / "continuara-connection.SKILL.md").read_bytes()
    agents = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "continuara-workflow" in agents
    assert "project_instructions` and `continuara.context_packet_get" not in agents


def test_hermes_upgrade_registers_shared_updating_launcher(tmp_path: Path):
    env, _launcher, _client = launcher_environment(tmp_path)
    config_dir = tmp_path / "config/continuara"
    config_dir.mkdir(parents=True)
    credential = config_dir / "demo.hermes.device.json"
    credential.write_text('{"project_slug":"demo"}\n', encoding="utf-8")
    command_log = tmp_path / "hermes.log"
    bin_dir = Path(env["PATH"].split(":", 1)[0])
    hermes = bin_dir / "hermes"
    hermes.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$CONTINUARA_COMMAND_LOG\"\nexit 0\n", encoding="utf-8")
    hermes.chmod(0o700)
    python = bin_dir / "python3"
    python.write_text("#!/bin/sh\ncase \"${2:-}\" in doctor) exit 0 ;; esac\nexec \"$CONTINUARA_REAL_PYTHON\" \"$@\"\n", encoding="utf-8")
    python.chmod(0o700)
    env.update({"HOME": str(tmp_path / "home"), "XDG_CONFIG_HOME": str(tmp_path / "config"), "CONTINUARA_COMMAND_LOG": str(command_log), "CONTINUARA_REAL_PYTHON": sys.executable})
    result = subprocess.run(["sh", str(STATIC / "install.sh"), "--url", "https://continuara.example", "--upgrade-only", "--project", "demo", "--harness", "hermes"], cwd=tmp_path, env=env, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    assert "Updated hermes connection" in result.stdout
    logged = command_log.read_text(encoding="utf-8")
    assert "mcp add continuara --command sh" in logged
    assert "CONTINUARA_REPOSITORY_BOUND=1" in logged
    assert "continuara-launcher.sh" in logged
    binding = json.loads((tmp_path / ".continuara/config.json").read_text(encoding="utf-8"))
    assert binding["credential"] == ".continuara/local/hermes.device.json"
