# Search, scoring and storage

## What you get

Results land in `data/`:

| File | Visibility | What it is |
|---|---|---|
| `repeater_ids_public.jsonl` | public | one line per repeater ID — **start here** |
| `leaderboards_public.json` | public | all six boards, no secrets |
| `leaderboards_public.txt` | public | hall-of-fame public keys in rank order, one per line |
| `private_keys_by_public_key.json` | **secret** | public key → private key |
| `leaderboards_private.json` | **secret** | all six boards, with key material |
| `leaderboard_history.private.jsonl` | **secret** | append-only recovery journal |
| `gpu_campaign_state.json` | public | resumable backend progress |
| `before_score_11_*.private.json` | **private** | preserved snapshots from the previous scorer |
| `before_merge_*.private.json` | **private** | complete destination input preserved before merging |

To use an identity: find it on a public board, take its `public_key`, and look
that up in `private_keys_by_public_key.json`. The lookup includes every identity
referenced by any of the six retained boards, not just the repeater-ID list.

The six boards are: one best key per six-character repeater ID; an overall
hall of fame; and one board each for word, single-run, periodic and sequence patterns, so
that one kind of pattern cannot crowd out the others.

## How ranking works

The first six characters must show a desirable ID, and every scored feature
must start at character zero. Eligible keys are scored as

```
score = rarity_bits x 1,000,000 + aesthetic tie-breakers
```

with all tie-breakers capped below 950,000. **One extra bit of rarity always
beats every aesthetic bonus combined.**

A rarity bit represents an estimated halving of the probability of a
qualifying pattern. These family estimates are approximate. The model asks one question of every pattern:

> How surprised should someone be by this key, if they did not know in advance
> what we were hunting for?

That framing forces a correction that is easy to miss. A pattern is only as
surprising as its *reference class* is small, so each one is charged for the
alternatives that would have pleased us just as much:

```
rarity_bits = 4 x constrained_nibbles
              - log2(equally acceptable alternative patterns)
              - family correction

Only one start position is eligible: character zero.
```

Concretely, `C0FFEE` at the front of a key is **not** 24 bits of surprise. The
catalog holds many six-character words, and any of them would have been just as
pleasing. Charging for that is what makes a word comparable with a run, a
period, a sequence and a palindrome on a single axis.

Curated preferences (Montreal `514`, all-`4` runs, iconic hexspeak) add capped
style bonuses. When a curated exact prefix is itself the primary pattern, its
rarity is charged for the number of equally acceptable curated prefixes.

### Checking the rarity estimates

```bash
python scripts/calibrate.py --samples 400000
```

The script compares family claims with observed frequencies. In a 400,000-key
check of scoring revision 11, the deepest claims with at least 40 observations
had gaps of +0.23 bits for runs, −1.74 for words, and −1.67 for palindromes.
Positive means optimistic; negative means conservative. Other families were
too rare in that sample to assess. The older family corrections remain
conservative starting estimates after narrowing the search to visible IDs.
Long word-chain tails have not been independently empirically calibrated.
Use measured throughput and explicit target probabilities for waiting-time
estimates; the leaderboard score is not an exact combined-event probability.

### Longer always wins

Each extra character in a run is worth 4 bits, and a bit is worth a million
points, so length dominates absolutely:

| leading `9`s | estimated rarity |
|---|---|
| 37 | 144 bits |
| 14 | 52 bits |
| 9 | 32 bits |

Thirty-seven nines beats fourteen by 92 bits; fourteen beats nine by 20. No
combination of aesthetic preferences can reorder those, by construction.

### Long *and* unique

Rarity grows with length, so long patterns win on their own. Uniqueness needs
its own rule, because rarity alone would happily fill five hundred slots with
five hundred variations of one shape.

Each record therefore carries a canonical **pattern signature** — the repeated
word, the run digit, the periodic unit — and the hall of fame keeps at most
three entries sharing one signature (`max_per_signature` in
`meshcore_vanity/config.py`; set it to `0` to switch the rule off). A better key
still displaces the worst of its own shape, so nothing good is lost — the board
just stops being a list of near-duplicates. The run summary reports the
resulting diversity as a percentage of distinct shapes.

## Patterns it looks for

Hexspeak encodes English and French words using the hex letters plus
`G→6  I/L→1  O→0  S→5  T→7  Z→2`, giving `C0FFEE`, `DEADBEEF`, `FEEDFACE`,
`CAFEBABE`, `FACADE`, `EFFACEE`, `ACCE5` and friends.

Beyond the dictionary it recognises identical-character runs of any length,
repeated words (`ACEACEACEACE`), word extensions (`C0FFEEEEEE`), concatenated
words and compound-word tails (`C0FFEEBEEFFFFF`), generic periodic units
(`ABABABAB`), ascending and descending hex
sequences, anchored palindromes, and the `AAABBB` / `AABBCC` repeater-ID shapes.
The visible-ID gate accepts a catalog/curated prefix (including the visible
part of a longer word), four leading identical digits, five ordered digits,
`ABABAB`, `ABCABC`, `AAABBB`, `AABBCC`, or a six-digit palindrome. A random-looking
ID followed by a long tail earns nothing: `A73C91…222222222222` is rejected.
`DEADBEEFFFFF…`, `123456789ABC…`, and `222222222222…` remain targets.
A tail disconnected from a good ID also adds no score.

Keys beginning `00` or `FF` are rejected — MeshCore reserves them.

With `--prefix-campaigns`, the legacy GPU catalog covers lengths 9–16 by default, including every valid starting
digit for ascending and descending sequences. Campaigns rotate using persisted
attempt counts per prefix, with the longest affordable campaigns getting first
choice. The six-hour expected-time budget uses the backend's estimated rate;
the 15-minute slice rotates unfinished work. Finding one target no longer
resets the apparent history of its remaining batchmates.

Prefix harvesting is the default for new native builds and needs no campaign
catalog. Each thread starts from an independent OS-random scalar, retires after
its first hit, and is reseeded on the next launch. Bounded result-buffer
overflow replays the same work in smaller groups. A mandatory GPU/CPU startup
check validates multiple results, sign bits, attempt counts and overflow replay.

After updating this checkout, rebuild with `./install.sh` on the GPU machine,
then start with `./run.sh`. Saved state remains compatible. The harvester
reports whether prefix harvesting or legacy campaigns are actually active.

Each additional fixed hex character costs about **16×** as many attempts.
See [search odds and hardware considerations](search-strategy.md) for
waiting-time examples, what the improvements change, and how to compare
the desktop host, the second host and other machines.

## Command line

```text
./run.sh [OPTIONS]

--top [N]              show the saved leaderboards and exit (default 20)
--board WHICH          which board --top shows: hall, ids, word,
                       single_run, periodic, sequence, all (default: hall)
--self-test            validate configuration and scoring, then exit
--no-gpu               do not use mc-keygen even if it is available
--prefix-campaigns     use the legacy exact-prefix scheduler
--harvest-min-bits N   native harvesting score floor (default 28)
--cpu-workers N        number of generic CPU workers
--search-now           explicit foreground development bypass of idle policy
--max-runtime SECONDS  bound each worker run (use --search-now for manual trials)
--data-dir PATH        store state elsewhere (or set MESHCORE_VANITY_DATA_DIR)
--node-id NAME         stable compute-source name (default: hostname)
--merge SOURCE [...]   import current/legacy private files into --data-dir and exit
--no-colour            plain output (also honours NO_COLOR)
--version              print the Git revision of this checkout
```

### Reading the boards

```text
    #  repeater   rarity    rank  public key                reason
    1  666666     28.00b   28.71  66666666BD05F74C205181…   '6' run of 8 characters
    2  ACCE55     19.98b   20.60  ACCE558893DE2FFA572FF7…   word 'ACCE5' extends with 1 more '5'
```

`rarity` is the bits of surprise — each additional 4 bits means 16x rarer.
`rank` is what actually orders the board: rarity plus up to 0.95 of a bit of
pattern-quality preference. That cap is why rarity always wins a whole-bit
argument, and why two keys less than a bit apart can swap places.

## Versioning

There is no version number in these files. Releases are identified by their Git
commit, which `./run.sh --version` prints. A hand-maintained version constant
goes stale the moment sources are copied into another repository, so the commit
is the single source of truth.

The two numbers in `meshcore_vanity/__init__.py` are *data format* versions, not
project versions: `SCORE_VERSION` lets the program notice keys it scored under
an older model and rescore them, and `STATE_FORMAT_VERSION` marks the on-disk
layout. Both must keep being bumped when the thing they describe changes.

## How it is put together

```text
meshcore_vanity/
├── config.py        runtime configuration and paths (no mutable globals)
├── catalog.py       hexspeak word catalog and reference-class counts
├── keys.py          Ed25519 / MeshCore derivation and verification
├── scoring.py       the prefix rarity model and fast pre-filter
├── leaderboards.py  records, ranking, board insertion, diversity
├── storage.py       atomic integrity-hashed persistence and recovery
├── importing.py     generic legacy/current private-material discovery
├── engine_cpu.py    generic CPU discovery workers
├── engine_gpu.py    native harvesting and legacy campaign driver
├── harvest.py       native screening policy compiled from the scorer
├── report.py        console presentation
└── cli.py           argument parsing and the supervisor loop
```

Two engines run side by side. Python workers derive random-seed identities;
mc-keygen uses native CPU, CUDA or Metal chains with prefix-pattern screening.
Each accepted key mc-keygen returns is re-derived here with an independent Ed25519 implementation before it
is allowed near the leaderboards, so a buggy or hostile backend cannot poison
the results.

Notable finds from every engine are tagged with the engine and their actual
hall or category rank:

```text
  FOUND GPU hall #1 EEEEEEEEEE6A09CDBC72A4113F0E5D8C7B1A2E93D4C60F8B5A7E2C91D3B4068F  36.00 bits  ·  'E' run of 10 characters
  FOUND CPU word #4 5AFEEE0EEFEF724C3DA491B7E85C0D2F6A3B98E14C7D50F2A6B8E3C91D7405A6B  18.69 bits  ·  word '5AFE' extends with 2 more 'E'
```

A line is printed only for a key that actually earned a place in the top ten of
the overall hall of fame or its own pattern category, with at most one live find
announcement every five seconds across all engines. Every accepted key is still
saved, including finds whose announcements are suppressed. The regular 30-second
status updates report throughput and board counts. Ranking
against the category boards as well as the hall is what keeps the CPU visible:
once the GPU has filled the overall top ten with thirty-bit prefixes, a strong
CPU find in a different family can still be announced under its own board.

`--top` verifies saved identities using the installed native backend when
available, without starting a search or building anything. If verification
needs the slower Python fallback, it shows progress; Ctrl+C exits cleanly.
Viewing the boards does not rewrite or archive saved files.

A cheap pre-filter stands in front of the full scorer and rejects about 99.95%
of keys. Its one hard contract is that it must never reject a key the full
scorer would have accepted; `tests/test_scoring.py` fuzzes that property across
the whole cutoff range.

## Running it as a service

Use the [idle policy and native service guide](idle-services.md) for the
installed `meshcore start|stop|restart|status|logs -f` controls and host setup.
Plain `./run.sh` now waits for 30 minutes of uninterrupted idle by default.

The system service runs the lightweight controller under the existing user
account. Workers start only after a fresh uninterrupted idle period, and stop
on activity. Manual `meshcore stop` remains disabled across reboot; `restart`
preserves that intent. See the guide for monitor failures and rollback.

## Stopping and resuming

Everything is designed around being interrupted. State is checkpointed every
30 seconds and immediately on any high-scoring find, written atomically with a
backup and a SHA-256 integrity field, so a kill at the wrong moment cannot
leave a half-written board.

On restart the saved boards are re-verified — each key is re-derived from its
seed rather than taken on trust — and then rescored under the current model
before the search resumes. A restore that will take a while says so as it goes.

```text
Resuming from the saved leaderboards.
  500 repeater IDs, 500 hall entries, 26B keys tried over 2d 17h
```

## Private-key pipes

The installed CLI can merge current boards without copying snapshot files:

```bash
ssh source-host 'meshcore exportprivate' | ssh destination-host 'meshcore importprivate'
```

Use SSH encryption and trusted endpoints. The command on the right imports;
the source is read-only and can keep searching. Export reads one atomic,
integrity-checked private checkpoint into memory and verifies it before emitting
anything. It exports only the union of the repeater-ID board, hall of fame and
the word, single-run, periodic and sequence boards. It excludes history, archives,
unretained material and unrelated lookup entries. Each board currently holds up
to 500 identities, giving a deduplicated upper bound of 3,000 rather than 500.
The bound is calculated from the supported board definitions.

The current private store does not support public-only retained entries. A
missing/mismatched private key is corruption and aborts the export; it is not a
silently skipped identity. The diagnostic reports zero public-only skips. If a
checkpoint is unreadable or fails its integrity hash, its verified backup may be
used with a stderr diagnostic. If neither is valid, recover the existing state
before retrying; the commands do not reset corrupt data to an empty leaderboard.

Pipe protocol version 1 is ASCII text: `MESHCORE-PRIVATE 1 N`, exactly N lines of
128 hexadecimal characters (64-byte private keys), then `END MESHCORE-PRIVATE 1 N`
and EOF. The marker and count carry no ranking information. Extra data, missing
keys/marker, unsupported versions, invalid keys or excessive size abort the
whole import before any destination write. Stdout is reserved for exports;
diagnostics and import counts go to stderr. Do not use `--show` in a pipe.

The importer derives public identities with the existing verification code,
deduplicates by public identity and scores with the destination's current rules.
Verification without supplied public keys can take longer than loading a local
snapshot. No source rank, score, counter, runtime configuration or campaign
progress is accepted. Once the writer lock is acquired, the current destination
boards are included and existing eligibility, size and diversity limits decide
what survives. The normal private archive, backup and atomic checkpoint paths
preserve recovery and regenerate matching public/private outputs; the key map
contains all retained identities. Local compute counters and GPU campaign files
are unchanged. Reimporting an unchanged set is a no-op.

The receiving command manages a temporary controller hold automatically, without
sudo. Only after validating all input does it serialize with other imports and
try the existing data lock. If the controller owns it, the command uses the
owner-local control directory to request checkpoint/drain and a confirmed lock
release. The controller service stays running. The importer then acquires the
actual lock and rereads the latest committed destination state before merging.

The hold is separate from saved search intent. Paused search stays paused, a
stopped service stays stopped, and your latest manual start/stop wins. After the
import, the controller reacquires the data lock and starts with fresh monitoring
and the full cooldown. It holds no in-memory boards; each new worker loads the
updated checkpoint/key map. Boot settings and duty do not change.

A process-lifetime import lock and a 120-second request expiry make abandoned
holds recoverable. Even after expiry, the controller must acquire the actual data
lock before launching anything. Concurrent imports serialize or time out safely.
An unrelated writer is never killed or bypassed. Ordinary interruption removes
the hold; commit uses the existing atomic recovery path and defers catchable
signals until its outputs are complete. A committed merge with unconfirmed
controller restoration is reported separately. Inspect `meshcore status`; if a
restart is needed, `meshcore restart` preserves saved search intent. Upgrade older
controllers before using this handoff. Never remove an active writer's lock file.
[Service behavior and troubleshooting](idle-services.md#private-leaderboard-transfer).

If noninteractive SSH does not find the installed wrapper, use its full path:

```bash
ssh source-host '$HOME/.local/bin/meshcore exportprivate' | \
  ssh destination-host '$HOME/.local/bin/meshcore importprivate'
```

For manual copy/paste, run `meshcore exportprivate --show` on the source. This is
the explicit permission to display plain private-key lines in a terminal. Run
`meshcore importprivate` interactively on the destination, paste the lines and
finish with Ctrl+D. Echo is disabled for the paste and restored on completion or
catchable interruption. Never supply keys as arguments or paste them into logs.
Without `--show`, an interactive export refuses to display secrets. Bare key lines
are accepted only from an interactive terminal, so a truncated pipe cannot be
mistaken for a complete manual paste.

This is a one-way merge, not a sync service. To combine three computers, import
B's and C's boards into A, then export A's combined boards to B and C. Apply the
same destination stop/retry/start sequence each time. Each destination retains
its own counters, campaign progress and results that still qualify.

## Offline snapshot merging

The older file-based workflow below remains available when transferring legacy
formats or deliberately combining per-node work counters as well as identities.
For current leaderboards without files, prefer the key-only pipe above.

Run one independent harvester per computer and periodically merge their private
snapshots. This is deliberately offline: there is no shared-file locking, no
SMB dependency, and no requirement that the two hosts can reach each other while
they search. Each machine keeps running at full speed if the other one is
off, busy, or isolated on another VLAN.

The hostname is used as the compute-source identity by default. Naming it
explicitly makes the setup self-documenting:

```bash
# On the desktop host
./run.sh --node-id node-a

# On the second host
./run.sh --node-id node-b
```

When it is time to combine them, securely transfer the second host's
`data/leaderboards_private.json` to the desktop host. Stop the desktop host's harvester, then run:

```bash
./run.sh --node-id node-a --merge imports/node-b-leaderboards_private.json
```

The destination defaults to the desktop host's normal `data/` directory. Its existing
private snapshot is included automatically, so the command above merges both
the desktop host and the second host in place. Sources may be private JSON files or complete data
directories, and any number can be supplied:

```bash
./run.sh --node-id node-a --merge imports/node-b.json imports/node3.json

# Or build a separate merged directory without touching the normal one:
./run.sh --node-id merge-hub --data-dir /secure/merged-data \
  --merge /secure/node-a-data /secure/node-b-data
```

The command accepts both current and old private files. It walks nested
objects and lists without depending on board names or fixed nesting levels,
then verifies and rescores every recovered identity before rebuilding the boards.
Supported inputs include:

- Current integrity-hashed snapshots and older hashed or unhashed JSON layouts.
- Public-key-to-private-key maps, including `private_keys_by_public_key.json`.
- JSON Lines history journals, plain expanded-key lists, and `set prv.key …` lines.
- Expanded MeshCore private keys, `seed || public` encodings, and labelled
  32-byte seeds (`seed`, `ed25519_seed`, `private_seed`, or private-key fields).
- Hex strings, optional `0x`/whitespace, and JSON byte arrays.

Unlabelled 64-byte values can be private-key candidates. **Unlabelled 32-byte
values are never assumed to be seeds**, because public keys and checksums have
that same length. A supplied public key must agree with the private material;
if it is missing, the importer derives it. Seedless imports without public keys
use the independent Python implementation and can take longer; progress is shown.

```bash
./run.sh --merge /secure/old-v7-private.json /secure/private_keys_by_public_key.json
./run.sh --merge /secure/leaderboard_history.private.jsonl /secure/expanded-keys.txt
```

Any integrity hash present must verify, including hashes inside JSON Lines
records. A corrupt hashed file is never silently treated as unhashed; a valid
backup may be used. Malformed JSON/lines abort the import without replacing the
destination snapshot. Explicit public snapshots and inputs without verifiable
private material are refused. Inputs are limited to 64 MiB each; supply larger
collections as multiple files.

Duplicate identities are combined before board limits are applied. Invalid
candidates and verified identities that no longer meet the visible-prefix rules
are reported separately. Source files remain untouched, and in-place
inputs are preserved as `before_merge_*.private.json` before replacement,
including unhashed files and identities retired by the current scorer.
The destination’s backup is included if its main snapshot is missing. All normal public and private
outputs are regenerated atomically. Stop any harvester using the destination
before merging.

Current per-node work counters are retained. Legacy files with aggregate
counters use stable source fingerprints to avoid counting identical copies
twice. Files without recognizable work metadata contribute keys without
inventing attempt totals; their combined statistics are marked approximate.

To give the second host the combined baseline, securely copy the desktop host's newly merged
`leaderboards_private.json` to a temporary path on the second host, stop the second host's harvester,
and merge it there:

```bash
./run.sh --node-id node-b --merge /secure/incoming/merged-private.json
./run.sh --node-id node-b
```

the second host's current local snapshot is again included automatically, so finds made
after the transfer are not discarded. Per-node work counters travel with the
snapshot; future merges take the newest counter for each node instead of
double-counting the shared baseline. Use a unique `--node-id` for every
simultaneously running instance, especially if two instances share a hostname.

`leaderboards_private.json` contains every private identity key. Transfer it
only over a trusted encrypted channel or encrypted removable storage, keep
temporary copies mode `0600`, and remove them when the merge has been verified.

