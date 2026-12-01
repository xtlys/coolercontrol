#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 xtlys
# SPDX-License-Identifier: GPL-3.0-or-later
set -euo pipefail
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)
src="$repo/integrations/asus-bmc/src"
rootfs="$repo/deployments/blackwell0/rootfs"
case "${1:---dry-run}" in
  --dry-run) ;;
  --apply) ;;
  *) echo 'Usage: restore-blackwell0.sh [--dry-run|--apply]' >&2; exit 2 ;;
esac
python3 - "$repo" <<'PY'
import hashlib,json,sys
from pathlib import Path
root=Path(sys.argv[1])
m=json.loads((root/'deployments/blackwell0/manifest.json').read_text())
for entry in m['files']:
    p=root/entry['repo_path']
    if hashlib.sha256(p.read_bytes()).hexdigest()!=entry['sha256']:
        raise SystemExit('Checksum mismatch: '+entry['repo_path'])
print('Validated',len(m['files']),'source/configuration files')
PY
printf 'Source: %s\nDestination: /opt/cc-bmc-adapter and captured /etc, /var/lib paths\n' "$repo"
if [[ ${1:---dry-run} != --apply ]]; then
  echo 'Preview only. Re-run as root with --apply to restore.'
  exit 0
fi
[[ $EUID == 0 ]] || { echo '--apply requires root' >&2; exit 1; }
command -v coolercontrold >/dev/null
command -v ipmitool >/dev/null
command -v nvidia-smi >/dev/null
python3 -c 'import grpc, google.protobuf'
backup="/opt/coolercontrol-restore-backup-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$backup"
for p in /opt/cc-bmc-adapter /etc/coolercontrol /var/lib/coolercontrol/bmc-adapter /var/lib/coolercontrol/plugins/custom-device /etc/systemd/system/cc-bmc-adapter.service /etc/systemd/system/cc-bmc-adapter.service.d /etc/systemd/system/coolercontrold.service.d; do
  if [[ -e $p ]]; then cp -a --parents "$p" "$backup"; fi
done
chmod 700 "$backup"
systemctl stop coolercontrold.service 2>/dev/null || true
systemctl stop cc-bmc-adapter.service 2>/dev/null || true
install -d -m755 /opt/cc-bmc-adapter
cp -a "$src/." /opt/cc-bmc-adapter/
chmod 755 /opt/cc-bmc-adapter/run
python3 - "$rootfs" <<'PYRESTORE'
import os, shutil, sys
from pathlib import Path
root=Path(sys.argv[1])
for source in sorted(root.rglob('*')):
    if source.is_symlink():
        raise SystemExit('Unexpected symlink: '+str(source))
    if not source.is_file():
        continue
    target=Path('/') / source.relative_to(root)
    target.parent.mkdir(parents=True,exist_ok=True)
    shutil.copyfile(source,target)
    os.chmod(target,source.stat().st_mode & 0o777)
    os.chown(target,0,0)
PYRESTORE
chown -R root:root /opt/cc-bmc-adapter
chmod 700 /var/lib/coolercontrol/bmc-adapter
chmod 600 /var/lib/coolercontrol/bmc-adapter/*.json
systemctl daemon-reload
systemctl enable --now cc-bmc-adapter.service
systemctl enable --now coolercontrold.service
systemctl is-active cc-bmc-adapter.service coolercontrold.service
printf 'Restore complete. Previous files: %s\n' "$backup"
