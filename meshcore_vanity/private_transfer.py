"""Bounded, key-only leaderboard transfer. Never include input in diagnostics."""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import signal
import sys
import termios

from . import STATE_FORMAT_VERSION
from .config import Config, Paths
from .engine_gpu import find_binary, make_pair_verifier
from .importing import collect_private_candidates
from .import_handoff import HandoffError, ImportHandoff, INTERRUPTS, defer_interrupts
from .keys import normalize_hex
from .storage import (
    MAX_IMPORT_BYTES, _verify_import_candidates, acquire_single_instance_lock,
    archive_merge_destination, checkpoint, rank_private_records, retained_records,
    read_verified_json, verify_integrity_hash,
)

HEADER = "MESHCORE-PRIVATE 1"
MAX_LINE = 160


class TransferError(ValueError):
    """Only fixed, secret-free descriptions belong in this exception."""


def key_limit(boards):
    return boards.top_repeater_ids + boards.top_vanity_keys + len(boards.families) * boards.top_category_keys


@contextmanager
def interrupts():
    def interrupted(_signum, _frame):
        raise KeyboardInterrupt
    previous = {}
    try:
        for sig in INTERRUPTS:
            previous[sig] = signal.signal(sig, interrupted)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@contextmanager
def hidden_input(stream):
    """Keep canonical Ctrl+D handling, but never echo pasted secrets."""
    if not stream.isatty():
        yield
        return
    fd = stream.fileno()
    previous = termios.tcgetattr(fd)
    hidden = previous[:]
    hidden[3] &= ~(termios.ECHO | termios.ECHONL)
    try:
        termios.tcsetattr(fd, termios.TCSANOW, hidden)
        yield
    finally:
        # Flush unconsumed pasted input on errors before restoring echo.
        termios.tcsetattr(fd, termios.TCSAFLUSH, previous)


def read_keys(stream, limit):
    """Require a complete frame on pipes; bare lines are terminal-only."""
    def line():
        value = stream.readline(MAX_LINE + 1)
        if len(value) > MAX_LINE:
            raise TransferError("private-transfer line exceeds the supported length")
        return value

    def key(value):
        value = value.rstrip("\r\n")
        if not re.fullmatch(r"[0-9a-fA-F]{128}", value):
            raise TransferError("invalid private-key line; expected one 128-character hexadecimal key")
        return value.upper()

    first = line()
    header = re.fullmatch(r"MESHCORE-PRIVATE 1 ([0-9]{1,6})", first.rstrip("\r\n"))
    if header:
        count = int(header[1])
        if count > limit:
            raise TransferError("declared key count exceeds the supported board capacity")
        keys = [key(line()) for _ in range(count)]
        if line().rstrip("\r\n") != f"END {HEADER} {count}":
            raise TransferError("missing or incorrect end marker; no import performed")
        if line() != "":
            raise TransferError("unexpected data after end marker; no import performed")
        return keys
    if not stream.isatty():
        raise TransferError("pipes require a versioned exportprivate stream with count and end marker")
    keys = []
    while first:
        if len(keys) == limit:
            raise TransferError("key count exceeds the supported board capacity")
        keys.append(key(first))
        first = line()
    return keys


def verified_records(raw, verifier=None):
    records, discarded = _verify_import_candidates(collect_private_candidates(raw), verifier=verifier)
    if discarded:
        raise TransferError("private key verification failed; no import or export performed")
    result = {}
    for record in records:
        result.setdefault(record['public_key'], record)
    return result


def read_snapshot(config, verifier=None):
    """One atomic private checkpoint is authoritative; never join live files."""
    paths = config.paths
    payload = None
    recovered = False
    exists = False
    for path in (paths.private_state, Paths.backup(paths.private_state)):
        try:
            with path.open('rb') as source:
                content = source.read(MAX_IMPORT_BYTES + 1)
            exists = True
            if len(content) > MAX_IMPORT_BYTES:
                raise TransferError("leaderboard snapshot exceeds the supported size")
            value = json.loads(content)
            if isinstance(value, dict) and verify_integrity_hash(value):
                payload = value
                recovered = path != paths.private_state
                break
        except FileNotFoundError:
            continue
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            exists = True
    if payload is None:
        if exists or any(p.exists() for p in (paths.history, paths.private_key_map, paths.public_state)):
            raise TransferError("no valid private checkpoint; recover local state before retrying")
        return None, {}, False
    if payload.get('state_format_version') != STATE_FORMAT_VERSION or payload.get('includes_secret_material') is not True:
        raise TransferError("unsupported private checkpoint; current private leaderboards are required")
    categories = payload.get('categories')
    if not isinstance(categories, dict) or set(categories) != set(config.boards.families):
        raise TransferError("invalid private leaderboard layout")
    boards = [(payload.get('repeater_ids'), config.boards.top_repeater_ids),
              (payload.get('vanity_hall_of_fame'), config.boards.top_vanity_keys)]
    boards += [(categories[name], config.boards.top_category_keys) for name in config.boards.families]
    raw = []
    for rows, limit in boards:
        if not isinstance(rows, list) or len(rows) > limit:
            raise TransferError("invalid leaderboard or unsupported board size")
        for row in rows:
            if (not isinstance(row, dict) or normalize_hex(row.get('public_key'), 64) is None
                    or normalize_hex(row.get('private_key'), 128) is None):
                # Private boards cannot legitimately hold public-only entries.
                raise TransferError("corrupt private leaderboard: missing public or private key")
            raw.append(row)
    records = verified_records(raw, verifier)
    if len(records) != len({row['public_key'].strip().upper() for row in raw}):
        raise TransferError("private leaderboard verification was incomplete")
    return payload, records, recovered


def export_keys(config, output, errors, show=False, verifier=None):
    if output.isatty() and not show:
        raise TransferError("terminal export requires --show to display private keys explicitly")
    print("Validating the saved private leaderboard checkpoint.", file=errors, flush=True)
    _payload, records, recovered = read_snapshot(config, verifier)
    # Finish validation before writing even the header. A concurrent checkpoint
    # replaces a different inode and cannot alter this in-memory snapshot.
    keys = [records[public]['private_key'] for public in sorted(records)]
    print(f"Exporting {len(keys)} leaderboard identities; public-only skipped: 0."
          + (" Using the verified backup checkpoint." if recovered else ""), file=errors)
    if not show:
        print(f"{HEADER} {len(keys)}", file=output)
    for private in keys:
        print(private, file=output)
    if not show:
        print(f"END {HEADER} {len(keys)}", file=output)
    output.flush()


def import_keys(config, stream, errors, verifier=None, control=None):
    with hidden_input(stream):
        if stream.isatty():
            print("Paste private keys, one per line; finish with Ctrl+D. Echo is disabled.", file=errors, flush=True)
        keys = read_keys(stream, key_limit(config.boards))
    print(f"Validating {len(keys)} received keys before taking the writer lock.", file=errors, flush=True)
    incoming = verified_records(keys)
    # An empty complete stream is a harmless no-op, including on a busy host.
    if not incoming:
        return dict(received=len(keys), distinct=0, already_present=0, newly_retained=0, changed=False)
    # Complete validation precedes even the temporary hold/serialization lock.
    # This command always acquires its own data flock, never a borrowed worker FD.
    handoff = ImportHandoff(config.paths, control or config.paths.data_directory/'control',
                            acquire_single_instance_lock, errors)
    with handoff:
        payload, local, recovered = read_snapshot(config, verifier)
        if recovered:
            print("Merging against the verified local backup checkpoint.", file=errors)
        # Local provenance wins for identities already present. Incoming ranks,
        # counters and progress cannot exist in the wire format.
        combined = dict(incoming)
        combined.update(local)
        unique, hall, categories = rank_private_records(combined.values(), config.boards)
        retained = retained_records(unique, hall, categories)
        already = len(set(incoming) & set(local))
        newly_retained = len((set(retained) - set(local)) & set(incoming))
        # Compare ranked identities/metadata, not generated snapshot timestamps.
        old_boards = rank_private_records(local.values(), config.boards)
        changed = (unique, hall, categories) != old_boards or recovered
        if payload:
            saved_boards = [payload['repeater_ids'], payload['vanity_hall_of_fame']]
            saved_boards += [payload['categories'][name] for name in config.boards.families]
            current_boards = [unique, hall] + [categories[name] for name in config.boards.families]
            for saved, current in zip(saved_boards, current_boards):
                saved_scores = {row['public_key']: (row.get('score'), row.get('score_version')) for row in saved}
                current_scores = {row['public_key']: (row['score'], row['score_version']) for row in current.values()}
                changed |= saved_scores != current_scores
            lookup = read_verified_json(config.paths.private_key_map)
            mapping = lookup.get('keys', {}) if lookup else {}
            if not isinstance(mapping, dict):
                mapping = {}
            changed |= (set(mapping) != set(retained) or any(
                not isinstance(mapping.get(public), dict)
                or mapping[public].get('private_key') != record['private_key']
                for public, record in retained.items()))
        if changed:
            metadata = payload or {}
            # Once commit starts, defer catchable terminal interruptions until
            # the existing atomic checkpoint has written every derived output.
            with defer_interrupts():
                archive_merge_destination(config.paths.private_state)
                checkpoint(unique, hall, categories,
                           metadata.get('cpu_attempts_total', 0), metadata.get('elapsed_seconds_total', 0.0),
                           metadata.get('leaderboard_events', 0), 'imported_private_keys',
                           metadata.get('statistics_approximate', False), config,
                           keep_backup=True, compute_sources=metadata.get('compute_sources'))
                handoff.committed = True
        handoff.completed = True
        return dict(received=len(keys), distinct=len(incoming), already_present=already,
                    newly_retained=newly_retained, retained=len(retained), changed=changed)


def run(action, host_config, show=False):
    config = Config.create(data_directory=Path(host_config['data_dir']), gpu_enabled=False)
    try:
        with interrupts():
            binary = find_binary(config.gpu, allow_build=False)
            verifier = make_pair_verifier(binary)
            if action == 'exportprivate':
                export_keys(config, sys.stdout, sys.stderr, show, verifier)
            else:
                result = import_keys(config, sys.stdin, sys.stderr, verifier, host_config['control_dir'])
                print('Import complete: '+json.dumps(result, sort_keys=True), file=sys.stderr)
        return 0
    except (TransferError, HandoffError) as error:
        print('meshcore: '+str(error), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print('meshcore: transfer interrupted; input is committed only after complete validation. Reimport is harmless.', file=sys.stderr)
        return 130
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        print('meshcore: private transfer failed; check the stream and local storage. No key material is shown.', file=sys.stderr)
        return 1
