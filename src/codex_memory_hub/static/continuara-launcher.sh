#!/bin/sh
set -eu

LAUNCHER_VERSION=2.9.0rc53
service_url=${CMH_URL:-https://continuara.ru}
data_dir=${XDG_DATA_HOME:-"$HOME/.local/share"}/continuara
config_dir=${XDG_CONFIG_HOME:-"$HOME/.config"}/continuara
connection_registry=$config_dir/connections.json
client_path=$data_dir/continuara-client.py
launcher_path=$data_dir/continuara-launcher.sh
manifest_cache=$data_dir/version.json
update_log=$data_dir/update.log
mkdir -p "$data_dir"
chmod 700 "$data_dir"

# Repository binding wins over legacy global environment. Only repositories with an
# explicit .continuara/config.json are auto-selected.
repository_root=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
binding_path=$repository_root/.continuara/config.json
if [ -s "$binding_path" ]; then
  binding_values=$(python3 - "$binding_path" "$repository_root" <<'PY'
import json, pathlib, sys
config = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
root = pathlib.Path(sys.argv[2])
credential = (root / config["credential"]).resolve()
if root.resolve() not in credential.parents:
    raise SystemExit("Continuara credential path escapes repository")
print(config["url"])
print(config["project"])
print(credential)
PY
  ) || { echo "Invalid repository .continuara/config.json" >&2; exit 1; }
  service_url=$(printf '%s\n' "$binding_values" | sed -n '1p')
  CMH_PROJECT=$(printf '%s\n' "$binding_values" | sed -n '2p')
  CMH_TOKEN_FILE=$(printf '%s\n' "$binding_values" | sed -n '3p')
  export CMH_PROJECT CMH_TOKEN_FILE CMH_URL="$service_url"
fi
if { [ -s "$binding_path" ] && [ ! -s "${CMH_TOKEN_FILE:-}" ]; } || { [ ! -s "$binding_path" ] && [ "${CONTINUARA_REPOSITORY_BOUND:-0}" = "1" ]; }; then
  repository_remote=$(git -C "$repository_root" config --get remote.origin.url 2>/dev/null || true)
  registry_values=$(python3 - "$connection_registry" "$repository_remote" "$repository_root" "$binding_path" <<'PY'
import json, pathlib, re, sys
from urllib.parse import urlsplit
path, remote, root = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
if not path.is_file():
    raise SystemExit(1)
def normalized(value):
    value = value.strip()
    if '://' not in value:
        value = re.sub(r'^(?:git@)?([^:]+):', r'ssh://\1/', value)
    parsed = urlsplit(value)
    if parsed.scheme not in ('ssh','https') or not parsed.hostname or parsed.password or parsed.query or parsed.fragment:
        raise SystemExit('Unsafe repository remote; choose a project in the cabinet.')
    if parsed.username and not (parsed.scheme == 'ssh' and parsed.username == 'git'):
        raise SystemExit('Repository remote contains credentials.')
    port = f':{parsed.port}' if parsed.port and parsed.port not in (22,443) else ''
    return parsed.hostname.lower() + port + parsed.path.rstrip('/').removesuffix('.git')
items = json.loads(path.read_text(encoding='utf-8')).get('connections', [])
remote_matches = [item for item in items if remote and item.get('remote_fingerprint') == normalized(remote)]
matches = remote_matches if remote else [item for item in items if item.get('root_path') == str(pathlib.Path(root).resolve())]
matches = [item for item in matches if pathlib.Path(item.get('credential','')).is_file()]
binding = pathlib.Path(sys.argv[4])
if binding.is_file():
    config = json.loads(binding.read_text())
    matches = [item for item in matches if item['url'].rstrip('/') == config['url'].rstrip('/') and item['project'] == config['project']]
if len(matches) != 1:
    raise SystemExit(1)
item = matches[0]
print(item['url']); print(item['project']); print(item['credential'])
PY
  ) || { echo "Continuara could not uniquely resolve this repository; reconnect it once from the cabinet." >&2; exit 1; }
  service_url=$(printf '%s\n' "$registry_values" | sed -n '1p')
  CMH_PROJECT=$(printf '%s\n' "$registry_values" | sed -n '2p')
  CMH_TOKEN_FILE=$(printf '%s\n' "$registry_values" | sed -n '3p')
  export CMH_PROJECT CMH_TOKEN_FILE CMH_URL="$service_url"
fi

# Repository files cannot redirect the updater or an authenticated connection.
# Prefer the protected registry's canonical rotating credential for the same device.
if [ -s "${CMH_TOKEN_FILE:-}" ]; then
  trusted_values=$(python3 - "$CMH_TOKEN_FILE" "$connection_registry" <<'PY'
import json, pathlib, sys
path = pathlib.Path(sys.argv[1])
data = json.loads(path.read_text())
registry = pathlib.Path(sys.argv[2])
if registry.is_file() and data.get('device_id'):
    for entry in json.loads(registry.read_text()).get('connections', []):
        candidate = pathlib.Path(entry.get('credential', ''))
        if not candidate.is_file():
            continue
        other = json.loads(candidate.read_text())
        if other.get('device_id') == data['device_id'] and other.get('url') == data.get('url'):
            # Upgrade legacy duplicate files without selecting an obsolete refresh
            # token. Use the client's lock convention and re-read both under lock.
            import contextlib, datetime, fcntl, os, tempfile
            def expiry(value):
                text = value.get('access_expires_at')
                return datetime.datetime.fromisoformat(text.replace('Z','+00:00')).timestamp() if text else 0
            with contextlib.ExitStack() as locks:
                for locked in sorted({path, candidate}, key=str):
                    handle = locks.enter_context(locked.with_name(locked.name + '.lock').open('a'))
                    os.chmod(handle.name, 0o600)
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                current, shared = json.loads(path.read_text()), json.loads(candidate.read_text())
                if current.get('device_id') != shared.get('device_id') or current.get('url') != shared.get('url'):
                    raise SystemExit('Credential identity changed; reconnect from the cabinet.')
                if expiry(current) > expiry(shared):
                    descriptor, temporary = tempfile.mkstemp(prefix='.credential-upgrade-', dir=candidate.parent)
                    try:
                        with os.fdopen(descriptor, 'w') as output:
                            json.dump(current, output); output.flush(); os.fsync(output.fileno())
                        os.replace(temporary, candidate)
                    finally:
                        if os.path.exists(temporary): os.unlink(temporary)
                    shared = current
                path, data = candidate, shared
            break
print(data.get('url', ''))
print(data.get('project_slug', ''))
print(path)
PY
  ) || { echo 'Invalid protected Continuara credential; reconnect from the cabinet.' >&2; exit 1; }
  trusted_url=$(printf '%s\n' "$trusted_values" | sed -n '1p')
  trusted_project=$(printf '%s\n' "$trusted_values" | sed -n '2p')
  [ -z "$trusted_project" ] || [ "${CMH_PROJECT:-$trusted_project}" = "$trusted_project" ] || { echo 'Repository binding disagrees with credential; reconnect from the cabinet.' >&2; exit 1; }
  [ -z "$trusted_url" ] || service_url=$trusted_url
  CMH_TOKEN_FILE=$(printf '%s\n' "$trusted_values" | sed -n '3p')
  export CMH_TOKEN_FILE CMH_URL="$service_url"
fi

version_supported() {
  [ -s "$1" ] && python3 - "$1" "$LAUNCHER_VERSION" <<'PY'
import json, re, sys
def key(value):
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:-?rc\.?(\d+))?", value)
    if not match:
        raise SystemExit(2)
    major, minor, patch = map(int, match.group(1, 2, 3))
    return major, minor, patch, 0 if match.group(4) else 1, int(match.group(4) or 0)
manifest = json.load(open(sys.argv[1], encoding="utf-8"))
raise SystemExit(0 if key(sys.argv[2]) >= key(manifest["minimum_supported_launcher_version"]) else 1)
PY
}

update() {
  update_dir=$(mktemp -d "$data_dir/.continuara-update.XXXXXX")
  trap 'rm -rf "$update_dir"' EXIT HUP INT TERM
  manifest=$update_dir/version.json
  new_client=$update_dir/continuara-client.py
  new_launcher=$update_dir/continuara-launcher.sh
  new_workflow_skill=$update_dir/continuara-workflow.SKILL.md
  new_documentation_skill=$update_dir/continuara-documentation.SKILL.md
  new_connection_skill=$update_dir/continuara-connection.SKILL.md

  if curl -fsSL --connect-timeout 3 --max-time 10 "$service_url/version" -o "$manifest" \
    && curl -fsSL --connect-timeout 3 --max-time 15 "$service_url/static/continuara-client.py" -o "$new_client" \
    && curl -fsSL --connect-timeout 3 --max-time 15 "$service_url/static/continuara-launcher.sh" -o "$new_launcher" \
    && curl -fsSL --connect-timeout 3 --max-time 15 "$service_url/static/continuara-workflow.SKILL.md" -o "$new_workflow_skill" \
    && curl -fsSL --connect-timeout 3 --max-time 15 "$service_url/static/continuara-documentation.SKILL.md" -o "$new_documentation_skill" \
    && curl -fsSL --connect-timeout 3 --max-time 15 "$service_url/static/continuara-connection.SKILL.md" -o "$new_connection_skill" \
    && python3 - "$manifest" "$new_client" "$new_launcher" "$new_workflow_skill" "$new_documentation_skill" "$new_connection_skill" <<'PY'
import hashlib, json, pathlib, subprocess, sys

manifest = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
for name, path in (
    ("client", pathlib.Path(sys.argv[2])),
    ("launcher", pathlib.Path(sys.argv[3])),
    ("codex_workflow_skill", pathlib.Path(sys.argv[4])),
    ("codex_documentation_skill", pathlib.Path(sys.argv[5])),
    ("codex_connection_skill", pathlib.Path(sys.argv[6])),
):
    expected = manifest["artifacts"][name]["sha256"]
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != expected:
        raise SystemExit(f"Continuara {name} checksum mismatch")
compile(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"), sys.argv[2], "exec")
subprocess.run(["sh", "-n", sys.argv[3]], check=True)
PY
  then
    changed=""
    if [ ! -f "$client_path" ] || ! cmp -s "$new_client" "$client_path"; then
      chmod 700 "$new_client"
      mv "$new_client" "$client_path"
      changed="client"
    fi
    if [ ! -f "$launcher_path" ] || ! cmp -s "$new_launcher" "$launcher_path"; then
      chmod 700 "$new_launcher"
      mv "$new_launcher" "$launcher_path"
      changed="${changed:+$changed and }launcher"
    fi
    if [ -s "$binding_path" ]; then
      for skill_name in continuara-workflow continuara-documentation continuara-connection; do
        skill_source=$update_dir/$skill_name.SKILL.md
        for adapter in .agents .claude; do
        skill_target=$repository_root/$adapter/skills/$skill_name/SKILL.md
        mkdir -p "$(dirname "$skill_target")"
        if [ ! -f "$skill_target" ] || ! cmp -s "$skill_source" "$skill_target"; then
          cp "$skill_source" "$skill_target"
          changed="${changed:+$changed, }$skill_name skill"
        fi
        done
      done
    fi
    chmod 600 "$manifest"
    mv "$manifest" "$manifest_cache"
    [ -z "$changed" ] || echo "Continuara updated $changed; it will be used by the next harness session." >&2
    return 0
  fi
  if [ -s "$manifest" ] && ! version_supported "$manifest"; then
    echo "Continuara launcher $LAUNCHER_VERSION is no longer supported. Run the connection upgrade command from Continuara." >&2
    return 1
  fi
  echo "Continuara update check failed; keeping the last verified local client." >&2
  return 0
}

[ "${1:-}" != "--update-only" ] || { update; exit $?; }
[ "${1:-}" != "--status" ] || exec python3 "$client_path" status --url "$service_url" --credential-file "$CMH_TOKEN_FILE"

# A cached manifest is advisory during bootstrap. Never let stale local metadata
# prevent the updater and last verified client from starting; the server remains
# the authoritative compatibility boundary.
[ -f "$client_path" ] || { echo "Continuara client is unavailable" >&2; exit 1; }

# Keep network update latency outside the MCP initialize handshake. The updater has
# no access to stdin/stdout or credentials and atomically prepares the next session.
( sh "$launcher_path" --update-only </dev/null >>"$update_log" 2>&1 ) &
exec env CONTINUARA_SKIP_COMPATIBILITY_CHECK=1 CONTINUARA_REPOSITORY_ROOT="$repository_root" python3 "$client_path"
