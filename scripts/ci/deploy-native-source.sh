#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 2 ]]; then
    echo "Usage: $0 <full-main-sha> <operator-ssh-target>" >&2
    exit 2
fi

source_revision=$1
deploy_target=$2
[[ "$source_revision" =~ ^[0-9a-f]{40}$ ]]
git show -s --format='%H' "$source_revision" | grep -Fx "$source_revision" >/dev/null
[[ "$(git ls-remote origin refs/heads/main | cut -f1)" == "$source_revision" ]]
git diff --quiet "$source_revision" -- backend/package.json backend/package-lock.json backend/tsconfig.json backend/src backend/prisma
[[ -z "$(git status --porcelain --untracked-files=all -- backend/package.json backend/package-lock.json backend/tsconfig.json backend/src backend/prisma)" ]]

bundle_parts=$(sha256sum scripts/ci/native-source-runtime.py scripts/ci/native-runtime.py scripts/ci/prepare-runtime-patch.py | awk '{printf "%s", $1}')
bundle_hash=$(printf '%s' "$bundle_parts" | sha256sum | cut -d' ' -f1)
receiver_hash=$(sha256sum scripts/ci/native-receiver.py | cut -d' ' -f1)
remote_upload="/tmp/backline-source-${source_revision}-${bundle_hash}-${receiver_hash}"
state_payload="/srv/apps/backline-native/deploy/state/source-payload-${source_revision}"
local_payload=$(mktemp -d)
trap 'rm -rf "$local_payload"' EXIT

npm --prefix backend ci
npm --prefix backend run prisma:generate
npm --prefix backend run build
python3 scripts/ci/prepare-native-source.py --revision "$source_revision" --output "$local_payload/payload"

# Revisions and bundle digests are strictly hex, so these remote path literals are safe.
# shellcheck disable=SC2029
ssh "$deploy_target" "test ! -e '$remote_upload' && install -d -m 700 '$remote_upload'"
scp scripts/ci/native-source-runtime.py scripts/ci/native-runtime.py scripts/ci/prepare-runtime-patch.py \
    scripts/ci/native-receiver.py \
    "$deploy_target:$remote_upload/"
scp -r "$local_payload/payload" "$deploy_target:$remote_upload/payload"
# The four arguments above are validated revisions or fixed paths derived from them.
# shellcheck disable=SC2029
ssh "$deploy_target" "bash -s -- '$source_revision' '$bundle_hash' '$remote_upload' '$state_payload'" <<'REMOTE'
set -euo pipefail
source_revision=$1
worker_hash=$2
remote_upload=$3
state_payload=$4
remote_base="/usr/local/lib/fleet-deploy/backline-native/source-${worker_hash}"
profile=/srv/apps/backline-native/deploy/profile.json

sudo -n install -d -o root -g root -m 755 "$remote_base"
sudo -n install -o root -g root -m 755 "$remote_upload/native-source-runtime.py" "$remote_base/native-source-runtime.py"
sudo -n install -o root -g root -m 755 "$remote_upload/native-runtime.py" "$remote_base/native-runtime.py"
sudo -n install -o root -g root -m 755 "$remote_upload/prepare-runtime-patch.py" "$remote_base/prepare-runtime-patch.py"
sudo -n python3 - "$profile" "$remote_upload/native-receiver.py" "$remote_base" <<'PYPROFILE'
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys
import tempfile

profile_path, candidate_path, helper_directory = map(Path, sys.argv[1:])
profile = json.loads(profile_path.read_text())
receiver_path = Path(profile['receiver_path'])
entrypoint = None
for line in Path('/home/patrick/.ssh/authorized_keys').read_text().splitlines():
    match = re.search(r'command="([^"]+)"', line)
    if not match:
        continue
    arguments = shlex.split(match.group(1))
    if '--profile' in arguments and arguments[arguments.index('--profile') + 1] == str(profile_path):
        entrypoint = Path(arguments[1])
        break
assert entrypoint and entrypoint.name == 'native-receiver.py'
registration = Path(profile['state']) / 'source-path-registration'
registration.mkdir(parents=True, exist_ok=True, mode=0o700)
old_profile = profile_path.read_bytes()
new_hash = hashlib.sha256(candidate_path.read_bytes()).hexdigest()
expected_old_hash = profile['code_sha256']['native-receiver.py']
assert hashlib.sha256(entrypoint.read_bytes()).hexdigest() == expected_old_hash
backup = registration / ('entrypoint-' + expected_old_hash + '.previous')
if not backup.exists():
    shutil.copy2(entrypoint, backup)
    os.chmod(backup, 0o600)
profile_backup = registration / ('entrypoint-profile-' + expected_old_hash + '.previous.json')
if not profile_backup.exists():
    shutil.copy2(profile_path, profile_backup)
    os.chmod(profile_backup, 0o600)
entry_metadata = entrypoint.stat()
for directory in {entrypoint.parent, receiver_path.parent}:
    for name in ('native-runtime.py', 'prepare-runtime-patch.py'):
        helper = helper_directory / name
        helper_hash = hashlib.sha256(helper.read_bytes()).hexdigest()
        assert helper_hash == profile['code_sha256'][name]
        destination = directory / name
        if destination.exists() and hashlib.sha256(destination.read_bytes()).hexdigest() == helper_hash:
            continue
        if destination.exists():
            helper_backup = registration / (name + '-' + hashlib.sha256(destination.read_bytes()).hexdigest() + '.previous')
            if not helper_backup.exists():
                shutil.copy2(destination, helper_backup)
                os.chmod(helper_backup, 0o600)
        with tempfile.NamedTemporaryFile(dir=directory, prefix='.' + name + '-', delete=False) as helper_output:
            helper_temporary = Path(helper_output.name)
            helper_output.write(helper.read_bytes())
            helper_output.flush()
            os.fsync(helper_output.fileno())
        os.chmod(helper_temporary, 0o755)
        os.chown(helper_temporary, entry_metadata.st_uid, entry_metadata.st_gid)
        os.replace(helper_temporary, destination)
with tempfile.NamedTemporaryFile(dir=entrypoint.parent, prefix='.native-receiver-', delete=False) as output:
    temporary = Path(output.name)
    output.write(candidate_path.read_bytes())
    output.flush()
    os.fsync(output.fileno())
os.chmod(temporary, entry_metadata.st_mode & 0o777)
os.chown(temporary, entry_metadata.st_uid, entry_metadata.st_gid)
os.replace(temporary, entrypoint)
profile['code_sha256']['native-receiver.py'] = new_hash
with tempfile.NamedTemporaryFile(dir=profile_path.parent, prefix='.profile-', mode='w', delete=False) as output:
    temporary_profile = Path(output.name)
    json.dump(profile, output, indent=2)
    output.write('\n')
    output.flush()
    os.fsync(output.fileno())
os.chmod(temporary_profile, profile_path.stat().st_mode & 0o777)
os.chown(temporary_profile, profile_path.stat().st_uid, profile_path.stat().st_gid)
os.replace(temporary_profile, profile_path)
PYPROFILE
if sudo -n test -e "$state_payload"; then
  sudo -n test -d "$state_payload"
  sudo -n diff -qr "$remote_upload/payload" "$state_payload"
else
  sudo -n install -d -o patrick -g patrick -m 700 "$state_payload"
  sudo -n cp -a "$remote_upload/payload/." "$state_payload/"
  sudo -n chown -R patrick:patrick "$state_payload"
  sudo -n chmod -R go-rwx "$state_payload"
fi
sudo -n -u patrick env XDG_RUNTIME_DIR=/run/user/1500 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1500/bus \
  /usr/bin/python3 "$remote_base/native-source-runtime.py" install --profile "$profile"
sudo -n -u patrick env XDG_RUNTIME_DIR=/run/user/1500 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1500/bus \
  /usr/bin/python3 "$remote_base/native-source-runtime.py" preflight --profile "$profile" \
  --revision "$source_revision" --payload "$state_payload"
sudo -n -u patrick env XDG_RUNTIME_DIR=/run/user/1500 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1500/bus \
  /usr/bin/python3 "$remote_base/native-source-runtime.py" activate --profile "$profile" \
  --revision "$source_revision" --payload "$state_payload"
rm -rf -- "$remote_upload"
REMOTE
