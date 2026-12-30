#!/usr/bin/env python3
"""Prepare a fresh macOS Data seed and signed root windows for liuqin packaging.

Run from the UniXNU core checkout (the repository root) after `./unixnu fetch`:

    python3 ../device/scripts/prepare-macos-install.py [--reuse-policies]

Without --reuse-policies the three root policy headers of the macOS 27.3 profile are regenerated
from the IPSW disk images (OS / Cryptex1,SystemOS / Cryptex1,AppOS) and their APFS volume UUIDs;
with it the signed headers shipped in scripts/policies/macos-27.3-26C5035r are reused.
The Data seed is made as root by scripts/make-macos-data-seed.py (the template keeps owners);
UNIXNU_LAB_PASSWORD supplies the password of the local administrator `unixnu` (default: unixnu).
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib

DEVICE = Path(__file__).resolve().parents[1]
ROOT = Path(os.environ.get('UNIXNU_ROOT') or
            (DEVICE / tomllib.loads((DEVICE / 'board.toml').read_text())['package']['unixnu'])).resolve()
sys.path.insert(0, str(ROOT / 'scripts'))
from unixnu.cli import parser as cli_parser, prepare
from unixnu.config import Context
from unixnu.ipsw import Ipsw
from unixnu.userdata import disk_blocks, image_size


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--reuse-policies', action='store_true', help='use the selected profile\'s signed root headers and public key')
    parser.add_argument('--skip-seed', action='store_true', help='only prepare the root policies (an existing Data seed is kept)')
    args = parser.parse_args()
    ctx = Context(cli_parser().parse_args(['build', 'kernel', '-D', str(DEVICE), '--os', 'macos-27']))
    prepare(ctx, ['kernel'])
    source = None
    runtime = ctx.work / 'runtime'
    runtime.mkdir(parents=True, exist_ok=True)
    seed = Path(ctx.args.data_ramdisk).expanduser().resolve() if ctx.args.data_ramdisk else runtime / 'data.dbr'
    if ctx.args.data_ramdisk and not seed.is_file():
        raise SystemExit(f'Preserved Data seed not found: {seed}')
    if not seed.exists() and not args.skip_seed:
        # Opening the remote IPSW is only needed when a seed is actually made here: the
        # signed policy headers shipped with this board are reused without touching it.
        source = source or Ipsw(ctx)
        password = os.environ.get('UNIXNU_LAB_PASSWORD') or 'unixnu'
        if '\0' in password:
            raise SystemExit('UNIXNU_LAB_PASSWORD contains a NUL byte')
        subprocess.run(['sudo', sys.executable, str(ROOT / 'scripts/make-macos-data-seed.py'),
                        str(source.disk_image('OS')), str(seed), '--gib',
                        str(ctx.board['payload']['runtime']['data_gib']), '--skip-setup',
                        '--user', f'unixnu:{password}', '--auto-login'], check=True)
        subprocess.run(['sudo', 'chown', str(os.getuid()), str(seed)], check=True)
    policies = ctx.work / 'policies'
    shipped_policies = ctx.device / 'scripts/policies' / ctx.work.parent.name
    if args.reuse_policies:
        def has_policy_files(base):
            return all((base / window['name'] / name).is_file()
                       for window in ctx.board['userdata']['windows']
                       for name in ('manifest.header.bin', 'trusted-key.bin', 'verification.json'))
        if not has_policy_files(policies) and not has_policy_files(shipped_policies):
            raise SystemExit(f'No signed root policy headers for {ctx.work.parent.name}: '
                             f'expected OS/SystemOS/App headers in {shipped_policies} or {policies}')
        print('Reusing the selected profile signed root policy inputs.')
        return
    policies.mkdir(parents=True, exist_ok=True)
    source = source or Ipsw(ctx)
    for window in ctx.board['userdata']['windows']:
        name = window['name']
        image = source.disk_image(window['component'])
        raw = runtime / f'{name}.raw'
        size = image_size(image)
        try:
            with raw.open('wb') as output:
                for block in disk_blocks(image, size):
                    output.write(block)
            volume = ctx.board['root'][name.lower() + '_volume_uuid']
            subprocess.run([sys.executable, str(ROOT / 'scripts/make-root-policies.py'),
                            '--tree', str(ctx.tree), '--output', str(policies),
                            '--window', f'{name}={raw}:{volume}'], check=True)
        finally:
            raw.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
