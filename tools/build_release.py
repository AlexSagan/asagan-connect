#!/usr/bin/env python3
"""Build portable release files; never include workspace files or credentials."""
import hashlib
from pathlib import Path
import re
import tarfile

ROOT = Path(__file__).resolve().parents[1]
VERSION = re.search(r'^VERSION=([0-9.]+)$', (ROOT / 'install.sh').read_text(), re.M).group(1)
bootstrap_version = re.search(r'^VERSION=([0-9.]+)$', (ROOT / 'bootstrap.sh').read_text(), re.M).group(1)
if bootstrap_version != VERSION:
    raise SystemExit('Installer and bootstrap versions must agree')
DIST = ROOT / 'dist'
DIST.mkdir(exist_ok=True)
release_files = []
for name in ('install.sh', 'bootstrap.sh'):
    payload = (ROOT / name).read_bytes().replace(b'\r\n', b'\n')
    (DIST / name).write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    (DIST / (name + '.sha256')).write_text(f'{digest}  {name}\n', encoding='ascii')
    release_files.extend([name, name + '.sha256'])
archive_name = f'asagan-connect-{VERSION}.tar.gz'
allowed = ['install.sh', 'bootstrap.sh', 'README.md', 'LICENSE', '.gitattributes', '.gitignore',
           'tools/build_release.py', 'tests/test_installer.py', '.github/workflows/ci.yml', '.github/workflows/release.yml']
with tarfile.open(DIST / archive_name, 'w:gz') as archive:
    for name in allowed:
        source = ROOT / name
        archive.add(source, arcname=f'asagan-connect-{VERSION}/{name}', recursive=False)
release_files.append(archive_name)
lines = [f'{hashlib.sha256((DIST / name).read_bytes()).hexdigest()}  {name}' for name in release_files]
(DIST / 'SHA256SUMS').write_text('\n'.join(lines) + '\n', encoding='ascii')
print(f'Built Asagan Connect {VERSION}: {DIST}')
