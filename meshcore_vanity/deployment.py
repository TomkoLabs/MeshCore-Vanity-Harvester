"""Pinned, owner-run promotion and rollback of an already built installation.

No downloads, branch selection, driver changes or inference-service restarts.
Only native service management/file installation uses sudo. Private recovery
records stay on the owning host. A failed promotion prints its rollback command.
"""
import argparse
import ast
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import psutil

from . import SCORE_VERSION, STATE_FORMAT_VERSION, source_revision
from .activity import atomic_json
from .controller import ROOT, load_config, read_intent, write_intent
from .service import NativeService, prepare


def require(condition, message):
    if not condition:
        raise ValueError(message)


def privileged(*args):
    command = list(args)
    if os.getuid() != 0:
        command = ['sudo']+([] if sys.stdin.isatty() else ['-n'])+command
    subprocess.run(command, check=True)


def link_to(target, link):
    """Replace only a symlink; never hide or overwrite a populated directory."""
    link = Path(link)
    require(not link.exists() or link.is_symlink(), f'{link} is not a symlink; inspect it manually')
    link.parent.mkdir(parents=True, exist_ok=True)
    temporary = link.with_name(link.name+f'.promote-{os.getpid()}')
    temporary.symlink_to(target, target_is_directory=True)
    try:
        os.replace(temporary, link)
    finally:
        temporary.unlink(missing_ok=True)


def manifest(directory, control):
    """Content and mode of persistent files, excluding only live control telemetry."""
    directory, control = Path(directory), Path(control)
    volatile = {control/name for name in ('controller.json','worker.json','service.log')}
    result = {}
    for path in sorted(directory.rglob('*')):
        # Admission hook heartbeats are live even when the controller is stopped.
        if path == control or control in path.parents:
            if path.name != 'intent.json':
                continue
        if path.name == '.harvester.lock' or path in volatile:
            continue
        require(not path.is_symlink(), f'Unexpected symlink in private state: {path}')
        if path.is_file():
            result[str(path.relative_to(directory))] = dict(
                sha256=hashlib.sha256(path.read_bytes()).hexdigest(), mode=path.stat().st_mode & 0o777)
    return result


@contextmanager
def stopped_data_lock(directory, timeout=12):
    """Wait for inherited worker descriptors to close after a native stop.

    Acquiring the existing inode is the authority. Never unlink the lock, kill a
    holder, or modify state on timeout. The PID text is diagnostic, not proof.
    """
    path = Path(directory)/'.harvester.lock'
    with path.open('a+') as lock:
        deadline = time.monotonic()+timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    holders = 'unavailable'
                    try:
                        result = subprocess.run(['lsof', '-t', str(path)], capture_output=True,
                                                text=True, timeout=2)
                        pids = sorted({line for line in result.stdout.splitlines() if line.isdecimal()})
                        holders = ', '.join(pids) if pids else 'not reported'
                    except (OSError, subprocess.SubprocessError):
                        pass
                    raise ValueError(f'data lock still held after {timeout}s: {path}; holder PIDs: {holders}; '
                                     'state was not modified; inspect the holder before retrying') from None
                time.sleep(min(.1, max(0, deadline-time.monotonic())))
        yield lock


def wait_status(control, predicate, seconds=12):
    deadline = time.monotonic()+seconds
    while time.monotonic() < deadline:
        try:
            state = json.loads((Path(control)/'controller.json').read_text())
            if (time.monotonic()-state['monotonic'] < 3 and psutil.pid_exists(state['controller_pid'])
                    and predicate(state)):
                return state
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(.2)
    raise ValueError('controller did not reach the expected bounded verification state; inspect service logs')


def native_install(native, source, destination):
    group = 'wheel' if native.mac else 'root'
    privileged('install', '-o', 'root', '-g', group, '-m', '644', str(source), str(destination))
    if not native.mac:
        native.command('daemon-reload', change=True)


def restore_intent(backup, control):
    saved = Path(backup)/'intent.original.json'
    target = Path(control)/'intent.json'
    if saved.exists():
        # Preserve bytes/permissions as well as the enabled flag.
        shutil.copy2(saved, target)
    else:
        target.unlink(missing_ok=True)


def restore_policy(native, original):
    if original['boot_enabled']:
        native.operate('enable')
        if not original['running']:
            native.operate('stop')
    else:
        native.operate('disable')
        if original['running']:
            native.operate('start')


def check_existing(native, info, old, config_path):
    require(info['installed'], 'Existing native service is not installed')
    require(native.scope == 'system', 'This upgrade helper handles existing system services only')
    require(info['boot_enabled'] is not None, 'Cannot establish existing boot policy')
    constants = {}
    for node in ast.parse((old/'meshcore_vanity/__init__.py').read_text()).body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    constants[target.id] = node.value.value
    require([constants.get('SCORE_VERSION'), constants.get('STATE_FORMAT_VERSION')] == [SCORE_VERSION, STATE_FORMAT_VERSION],
            'Old state formats differ; use an explicitly reviewed migration/rollback procedure')
    if not native.mac:
        require(info['boot_policy'] in ('enabled','disabled'), 'Inspect nonstandard boot policy manually')
        dropins = native.command('show', native.name, '-p', 'DropInPaths', '--value').stdout.strip()
        require(not dropins, 'Existing systemd drop-ins need manual review before this promotion')
        environment = native.command('show', native.name, '-p', 'Environment', '-p', 'EnvironmentFiles', '--value').stdout.strip()
        require(not environment, 'Existing service environment needs review before replacing its definition')
        args = native.command('show', native.name, '-p', 'ExecStart', '--value').stdout
        require(str(old/'.venv/bin/python') in args and str(config_path) in args,
                'Existing service executable/config do not match the expected installation')
    else:
        plist = plistlib.loads(Path(info['path']).read_bytes())
        args = plist.get('ProgramArguments', [])
        require(args == [str(old/'.venv/bin/python'), '-m', 'meshcore_vanity.controller', '--config', str(config_path)],
                'Existing launchd executable/config do not match the expected installation')
        require(plist.get('UserName') == __import__('pwd').getpwuid(os.getuid()).pw_name,
                'Existing launchd owner does not match this account')
        require(plist.get('EnvironmentVariables', {}) == dict(HOME=str(Path.home()), PATH='/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'),
                'Existing launchd environment needs review before replacing its definition')
    if not native.mac:
        owner = native.command('show', native.name, '-p', 'User', '--value').stdout.strip()
        require(owner == __import__('pwd').getpwuid(os.getuid()).pw_name,
                'Existing systemd owner does not match this account')


def upgrade(args):
    require(os.getuid() != 0, 'Run as the application owner, not root; only native operations elevate')
    root = ROOT.resolve()
    require(source_revision(root) == args.revision, 'Staged source revision does not match the pinned revision')
    require(Path(sys.prefix).resolve() == root/'.venv', 'Use the staged build virtual environment')
    backend = subprocess.check_output([str(root/'mc-keygen/target/release/mc-keygen'), 'backend-info'], text=True).strip()
    require(backend == args.backend, f'Expected {args.backend}, found {backend}')
    config_path = args.config.expanduser().resolve()
    require(config_path.is_file(), 'Existing configuration is required')
    config = load_config(config_path)
    old = args.expect_app.expanduser().absolute()
    old_data = Path(config['data_dir']).expanduser().absolute()
    control = Path(config['control_dir']).expanduser().absolute()
    require(old_data.resolve() == args.expect_data.expanduser().resolve(), 'Unexpected configured live data directory')
    require(old_data.is_dir() and old.is_dir(), 'Old application or live data is missing')
    require(old_data.stat().st_uid == os.getuid(), 'Live data belongs to another account')
    require(config['idle_seconds'] == 1800, 'Expected production 1,800-second idle policy')
    require(config['resources'].get('gpu') == args.backend, 'Configured native backend mismatch')
    require(not config.get('app_dir') or Path(config['app_dir']).expanduser().absolute() == old,
            'Expected application does not match existing configuration')
    new_data = args.data_dir.expanduser().absolute()
    current = Path.home()/'.local/share/meshcore/current'
    require(root != current, 'Build in an internal release directory; never move a built virtual environment')
    require(not current.exists() or current.is_symlink(), 'Stable current path exists as a real directory')
    if current.is_symlink():
        require(current.resolve() == old.resolve(), 'Stable link points to an unexpected installation')
    moving = old_data.resolve() != new_data.resolve()
    if moving:
        require(not new_data.exists() and not new_data.is_symlink(), 'Destination data already exists; never overwrite or merge it')
        require(not old_data.is_symlink(), 'Resolve an existing data alias manually before another migration')
        require(not new_data.is_relative_to(old_data) and not old_data.is_relative_to(new_data), 'Data paths overlap')
        new_data.parent.mkdir(parents=True, exist_ok=True)
        require(old_data.stat().st_dev == new_data.parent.stat().st_dev,
                'Cross-filesystem migration requires an explicit verified copy; this helper uses an atomic move')
    require(not new_data.resolve().is_relative_to(root), 'Persistent data cannot be inside the new release')
    native = NativeService(config)
    before = native.info()
    check_existing(native, before, old, config_path)
    service_path = Path(before['path'])
    require(service_path.is_file() and not service_path.is_symlink(), 'Service definition must be a regular file')
    # Validate sudo before stopping anything; do not run application code as root.
    if sys.stdin.isatty():
        subprocess.run(['sudo','-v'], check=True)
    else:
        subprocess.run(['sudo','-n','true'], check=True)
    backup = Path.home()/'.local/state/meshcore-upgrades'/time.strftime('%Y%m%dT%H%M%S')
    backup.mkdir(mode=0o700, parents=True, exist_ok=False)
    wrapper = Path.home()/'.local/bin/meshcore'
    shutil.copy2(config_path, backup/'config.original.json')
    shutil.copy2(service_path, backup/'service.original')
    if wrapper.exists() or wrapper.is_symlink():
        shutil.copy2(wrapper, backup/'wrapper.original', follow_symlinks=False)
    record = dict(revision=args.revision, backend=backend, old_app=str(old), new_app=str(root),
                  current=str(current), previous_link=os.readlink(current) if current.is_symlink() else None,
                  config=str(config_path), old_data=str(old_data), data=str(new_data), control=str(control),
                  service_path=str(service_path), before=before, formats=[SCORE_VERSION,STATE_FORMAT_VERSION], phase='prepared')
    atomic_json(backup/'upgrade.json', record)
    print('Recovery folder:', backup, flush=True)
    print('Rollback:', shlex.join([str(root/'.venv/bin/python'),'-m','meshcore_vanity.deployment','rollback','--backup',str(backup)]), flush=True)
    try:
        record['phase'] = 'stop-requested'
        atomic_json(backup/'upgrade.json', record)
        native.operate('stop')
        record['phase'] = 'stopped'
        atomic_json(backup/'upgrade.json', record)
        with stopped_data_lock(old_data):
            original_manifest = manifest(old_data, control)
            shutil.copytree(old_data, backup/'data', symlinks=True)
            if not control.is_relative_to(old_data) and control.is_dir():
                shutil.copytree(control, backup/'control', symlinks=True)
            if (control/'intent.json').exists():
                shutil.copy2(control/'intent.json', backup/'intent.original.json')
            require(manifest(backup/'data', backup/'data'/control.relative_to(old_data) if control.is_relative_to(old_data) else backup/'control') == original_manifest,
                    'Private-state backup verification failed')
            atomic_json(backup/'state-manifest.json', original_manifest)
            record['phase'] = 'backed-up'
            atomic_json(backup/'upgrade.json', record)
            if moving:
                old_data.rename(new_data)
                # Compatibility alias keeps existing admission hooks and rollback
                # configurations on the SAME live state; no inference restart.
                old_data.symlink_to(new_data, target_is_directory=True)
                if control.is_relative_to(old_data):
                    control = new_data/control.relative_to(old_data)
            require(manifest(new_data, control) == original_manifest, 'State changed during migration')
            config.update(data_dir=str(new_data), control_dir=str(control), app_dir=str(current))
            record.update(control=str(control), phase='migrated')
            atomic_json(backup/'upgrade.json', record)
            write_intent(control, 'stop')
            atomic_json(config_path, config)
            link_to(root, current)
            prepare(config, config_path)
            prepared = root/'.service-install'/service_path.name
            native_install(native, prepared, service_path)
            record['phase'] = 'installed'
            atomic_json(backup/'upgrade.json', record)
        # Lock is released before the new controller starts.
        native.operate('start')
        state = wait_status(control, lambda s:s['revision'] == args.revision[:12] and s['state'] == 'disabled' and not s['worker_pids'])
        if args.check_controls:
            record['acceptance'] = check_controls(native, config_path, control, root, args.revision)
        restore_intent(backup, control)
        restore_policy(native, before)
        if before['running']:
            enabled = read_intent(control)['enabled']
            state = wait_status(control, lambda s:s['revision'] == args.revision[:12] and s['enabled'] == enabled and not s['worker_pids'])
            require(state['idle_delay_seconds'] == 1800, 'Production idle delay changed')
        require(manifest(new_data, control) == original_manifest, 'Persistent state differs after bounded acceptance')
        record['phase'] = 'verified'
        record['after'] = native.info()
        atomic_json(backup/'upgrade.json', record)
        for command in (['locate'], ['status'], ['top','5']):
            subprocess.run([str(wrapper),*command], cwd='/', check=True)
        print('Upgrade verified; saved search and boot/running intent restored. Recovery:', backup)
    except BaseException:
        print('Upgrade stopped. Use the printed recovery command; do not start a second writer.', file=sys.stderr)
        raise


def check_controls(native, config_path, control, root, revision):
    """Bounded actual native-manager checks, with search paused throughout."""
    wrapper = str(Path.home()/'.local/bin/meshcore')
    def operate(action):
        subprocess.run([wrapper, 'service', action], cwd='/', check=True)
    original = (control/'intent.json').read_bytes()
    operate('disable')
    require(not native.info()['running'] and not native.info()['boot_enabled'], 'disable semantics failed')
    for command in (['top','5'], ['locate'], ['locate','data'], ['status']):
        subprocess.run([wrapper,*command], cwd='/', check=True)
    operate('start')
    wait_status(control, lambda s:s['revision'] == revision[:12] and s['state'] == 'disabled')
    require(not native.info()['boot_enabled'], 'start changed disabled boot policy')
    operate('stop')
    require(not native.info()['running'], 'stop did not stop controller')
    operate('enable')
    wait_status(control, lambda s:s['revision'] == revision[:12] and s['state'] == 'disabled')
    require(native.info()['boot_enabled'], 'enable did not enable boot startup')
    require((control/'intent.json').read_bytes() == original, 'service operations changed search intent')
    subprocess.run([wrapper,'start'], cwd='/', check=True)
    resumed = wait_status(control, lambda s:s['enabled'] and not s['monitoring_paused'])
    require(not resumed['worker_pids'] and resumed['idle_seconds'] < 5, 'resume bypassed idle window')
    subprocess.run([wrapper,'stop'], cwd='/', check=True)
    wait_status(control, lambda s:s['state'] == 'disabled' and s['monitoring_paused'] and not s['worker_pids'])
    # Exercise the real native worker with the same required monitors/admission
    # path, but disposable results and a disclosed two-second test idle delay.
    # Restore the exact production config before returning. No inference call.
    saved_config = Path(config_path).read_bytes()
    result = dict(service_controls='passed', pause_resume='passed')
    with tempfile.TemporaryDirectory(prefix='meshcore-native-check-') as temporary:
        try:
            operate('stop')
            test_config = json.loads(saved_config)
            test_config.update(data_dir=str(Path(temporary)/'data'), idle_seconds=2)
            atomic_json(config_path, test_config)
            operate('start')
            subprocess.run([wrapper,'start'], cwd='/', check=True)
            state = wait_status(control, lambda s:s['revision'] == revision[:12]
                                and s['state'] == 'searching'
                                and s.get('worker', {}).get('native_attempts_this_session', 0) > 0, seconds=45)
            require(state['worker']['backend'] == test_config['resources']['gpu'], 'Native worker backend mismatch')
            result['native_worker'] = {key:state['worker'].get(key) for key in
                                      ('backend','native_attempts_this_session','keys_per_second')}
            began = time.monotonic()
            subprocess.run([wrapper,'stop'], cwd='/', check=True)
            state = wait_status(control, lambda s:s['state']=='disabled' and s['monitoring_paused'] and not s['worker_pids'])
            result['pause_release_seconds'] = round(time.monotonic()-began, 3)
        finally:
            operate('stop')
            Path(config_path).write_bytes(saved_config)
            (control/'intent.json').write_bytes(original)
        operate('start')
        wait_status(control, lambda s:s['state']=='disabled' and s['idle_delay_seconds']==1800 and not s['worker_pids'])
    (control/'intent.json').write_bytes(original)
    return result


def rollback(args):
    require(os.getuid() != 0, 'Run rollback as the application owner')
    backup = args.backup.expanduser().resolve()
    record = json.loads((backup/'upgrade.json').read_text())
    require(record['formats'] == [SCORE_VERSION,STATE_FORMAT_VERSION], 'State format changed; preserve new results and restore manually')
    config_path = Path(record['config'])
    original_config = json.loads((backup/'config.original.json').read_text())
    native = NativeService(original_config)
    native.operate('stop')
    data = Path(record['data']) if Path(record['data']).is_dir() else Path(record['old_data'])
    control = Path(record['control'])
    with stopped_data_lock(data):
        # Snapshot post-upgrade results before restoring any control metadata.
        retained = backup/('results-at-rollback-'+time.strftime('%Y%m%dT%H%M%S'))
        shutil.copytree(data, retained, symlinks=True)
        if (backup/'intent.original.json').exists() or record['phase'] not in ('prepared', 'stop-requested', 'stopped'):
            restore_intent(backup, control)
        shutil.copy2(backup/'config.original.json', config_path)
        current = Path(record['current'])
        if record['previous_link'] is not None:
            link_to(record['previous_link'], current)
        elif current.is_symlink() and current.resolve() == Path(record['new_app']):
            current.unlink()
        wrapper = Path.home()/'.local/bin/meshcore'
        if (backup/'wrapper.original').exists() or (backup/'wrapper.original').is_symlink():
            wrapper.unlink(missing_ok=True)
            shutil.copy2(backup/'wrapper.original', wrapper, follow_symlinks=False)
        native_install(native, backup/'service.original', Path(record['service_path']))
    restore_policy(native, record['before'])
    print('Previous code/config/launcher/service restored. Live results retained at', data)
    print('Additional rollback snapshot:', retained)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    p = sub.add_parser('upgrade')
    for name in ('config','expect-app','expect-data','data-dir'):
        p.add_argument('--'+name, type=Path, required=True)
    p.add_argument('--revision', required=True)
    p.add_argument('--backend', choices=['cuda','metal'], required=True)
    p.add_argument('--check-controls', action='store_true')
    p = sub.add_parser('rollback')
    p.add_argument('--backup', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        return upgrade(args) if args.action == 'upgrade' else rollback(args)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print('meshcore deployment:', error, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
