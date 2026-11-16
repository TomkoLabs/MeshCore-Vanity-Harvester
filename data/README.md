# Runtime data

The idle controller defaults to `~/.local/state/meshcore`; `meshcore locate data`
prints the active installation's configured location. Legacy direct-worker runs
may use this checkout-local directory. Only this README belongs in Git.

Generated data includes public leaderboards, private MeshCore keys, backups,
progress, a process lock and a recovery journal. Never commit or publish those
files. Private directories use mode `0700` and private files use `0600`.
