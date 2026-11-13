#!/usr/bin/env python3
"""Prepare a minimal, checksum-guarded hook patch; never restart serving services.

Run on the owning inference host with its installed source path. Review the
patch, then run the printed apply command during an idle maintenance window.
"""
import argparse
import ast
import difflib
import hashlib
from pathlib import Path
import shlex
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]


def patch_source(text, kind, directory):
    if 'meshcore_activity' in text:
        raise ValueError('source already contains MeshCore integration; inspect before updating')
    if kind == 'gx10':
        anchor = '        gateway = Gateway(session)\n'
        if text.count(anchor) != 1:
            raise ValueError('unrecognized gateway source')
        text = text.replace(anchor, anchor + '        from meshcore_activity import Activity\n'
                            + f'        gateway.meshcore_activity = Activity({str(directory)!r})\n')
        # Start before validation/admission so short failed requests are visible.
        anchor = '    async def handle(self, request):\n'
        replacement = '''    async def handle(self, request):
        if request.method == 'POST' and request.path in INFERENCE:
            async with self.meshcore_activity.request():
                return await self._handle(request)
        return await self._handle(request)

    async def _handle(self, request):
'''
        if text.count(anchor) != 1:
            raise ValueError('unrecognized gateway handler')
        text = text.replace(anchor, replacement)
    else:
        # Put registration after construction, before any requests are served.
        tree = ast.parse(text)
        node = next(n for n in tree.body if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == 'app' for t in n.targets))
        lines = text.splitlines(keepends=True)
        lines.insert(node.end_lineno, '\nfrom .meshcore_activity import MeshCoreActivityMiddleware\n'
                     + f'app.add_middleware(MeshCoreActivityMiddleware, directory={str(directory)!r})\n')
        text = ''.join(lines)
    ast.parse(text)
    return text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('kind', choices=['gx10','omlx'])
    parser.add_argument('source',type=Path)
    parser.add_argument('control_dir',type=Path)
    args=parser.parse_args()
    original=args.source.read_bytes()
    updated=patch_source(original.decode(),args.kind,args.control_dir)
    destination=ROOT/'.service-install'/('inference-'+args.kind)
    destination.mkdir(parents=True,exist_ok=True,mode=0o700)
    backup=destination/(args.source.name+'.original')
    if backup.exists() and backup.read_bytes()!=original:
        raise ValueError('original backup already exists with different bytes')
    backup.write_bytes(original)
    candidate=destination/args.source.name
    candidate.write_text(updated)
    (destination/'source.diff').write_text(''.join(difflib.unified_diff(original.decode().splitlines(True),updated.splitlines(True),fromfile=str(args.source),tofile=str(candidate))))
    module=destination/'meshcore_activity.py'
    shutil.copyfile(ROOT/'meshcore_vanity/activity.py',module)
    apply=destination/'apply.py'
    apply.write_text('''from pathlib import Path
import hashlib, shutil
source=Path(%r)
expected=%r
if hashlib.sha256(source.read_bytes()).hexdigest()!=expected:
    raise SystemExit('Source changed since preparation; refusing replacement')
shutil.copyfile(%r,source.parent/'meshcore_activity.py')
shutil.copyfile(%r,source)
print('Hook installed. Activate only through an idle, authorized service restart.')
''' % (str(args.source),hashlib.sha256(original).hexdigest(),str(module),str(candidate)))
    print('Review:',destination/'source.diff')
    print('Apply:',sys.executable,apply)
    print('Rollback: restore',backup,'to',args.source,'and restart during an idle window')


if __name__=='__main__':main()
