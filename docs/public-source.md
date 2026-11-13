# Public source copy

Do not copy the development checkout or push its private Git history. Export a
reviewed commit into a new directory:

```bash
python3 scripts/export_public.py /tmp/meshcore-public --revision <reviewed-commit>
```

The allowlist includes source, tests, locked native dependencies and license
notices. It excludes host acceptance records, host-specific test harnesses,
private Git history, runtime data, virtual environments, logs and backups.
`SOURCE_REVISION` records the exact source commit. Inspect that exported directory
before copying its contents into your new GitHub repository. This command does
not publish anything. A later commit needs another review/export.

From the clean exported directory:

```bash
./install.sh --yes
.venv/bin/python -m unittest discover -s tests -v
```

On macOS choose native Python with `PYTHON=/path/to/python3`. `install.sh` builds
CUDA or Metal from tracked source with Cargo's locked dependency graph. For a
CPU-only build use `./install.sh --cpu-only --yes`; to test the native CPU backend
also run `cargo test --locked --manifest-path mc-keygen/Cargo.toml`.

Keep LICENSE, THIRD_PARTY.md and all native license/attribution notices intact.
The project is MIT licensed; the vendored backend retains its upstream MIT/Apache
options and kernel third-party notices. Local harvesting/Metal changes are
identified in mc-keygen/ATTRIBUTION.md. Installed dependencies retain their own
licenses. No private host configuration is included: configure monitoring for
the destination host before enabling unattended search.
