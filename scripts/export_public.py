#!/usr/bin/env python3
"""Export only reviewed source from a committed revision, without private history."""
import argparse
import io
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]
PATHS = ['README.md','CHANGELOG.md','data/README.md','LICENSE','THIRD_PARTY.md','requirements.txt','pyproject.toml',
         'install.sh','run.sh','.gitignore','.editorconfig','.gitattributes','.github',
         'CONTRIBUTING.md','SECURITY.md','meshcore_vanity_harvester.py','cuda_probe.cu',
         'meshcore_vanity','mc-keygen/src','mc-keygen/cuda','mc-keygen/metal','mc-keygen/docs',
         'mc-keygen/README.md','mc-keygen/ATTRIBUTION.md','mc-keygen/LICENSE-MIT',
         'mc-keygen/LICENSE-APACHE','mc-keygen/Cargo.toml','mc-keygen/Cargo.lock','mc-keygen/build.rs','tests',
         'scripts/benchmark_harvest.py','scripts/calibrate.py','scripts/check_calibration.py',
         'scripts/prepare_inference_hook.py','scripts/verify_metal.py','scripts/export_public.py',
         'docs/idle-services.md','docs/apple-silicon.md','docs/search-and-storage.md',
         'docs/search-strategy.md','docs/public-source.md']

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('destination',type=Path);p.add_argument('--revision',default='HEAD');a=p.parse_args()
    if a.destination.exists():p.error('destination must not exist')
    revision=subprocess.check_output(['git','rev-parse','--verify',a.revision+'^{commit}'],cwd=ROOT,text=True).strip()
    data=subprocess.check_output(['git','archive','--format=tar',revision,*PATHS],cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for m in archive.getmembers():
            if not (m.isfile() or m.isdir()) or Path(m.name).is_absolute() or '..' in Path(m.name).parts:
                raise ValueError('unsupported export member: '+m.name)
        a.destination.mkdir(parents=True)
        archive.extractall(a.destination)
    (a.destination/'SOURCE_REVISION').write_text(revision+'\n')
    print('Exported',revision,'to',a.destination)

if __name__=='__main__':main()
