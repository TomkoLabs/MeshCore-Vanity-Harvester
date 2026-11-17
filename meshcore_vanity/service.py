"""Consistent controls; intent is writable by the service owner without sudo."""
import argparse
import json
import os
from pathlib import Path
import platform
import plistlib
import pwd
import re
import shlex
import subprocess
import sys
import stat
import tempfile
import time
import psutil

from . import source_revision
from .activity import atomic_json
from .duty import duty_status, parse_duty, validate_duty
from .gpu_policy import policy_info, policy_mode, validate_policy
from .controller import ROOT, config_path, load_config, read_intent, write_intent

UNIT = 'meshcore-vanity-harvester'
LABEL = 'org.meshcore.vanity-harvester'

def service_label(config):
    label = config.get('launchd_label', LABEL)
    if not isinstance(label, str) or not re.fullmatch(r'[A-Za-z0-9.-]+', label):
        raise ValueError('invalid launchd_label')
    return label



def service_alive(control):
    try:
        status = json.loads((control/'controller.json').read_text())
        return (0 <= time.monotonic()-status['monotonic'] < 3
                and psutil.pid_exists(status['controller_pid']))
    except (OSError, ValueError, KeyError):
        return False


def app_path(config):
    candidate = Path(config.get('app_dir', ROOT)).expanduser().absolute()
    return candidate if candidate.resolve() == ROOT.resolve() else ROOT


def prepare(config, path, *, write_wrapper=True):
    """Render concrete owner/path-specific native service files for inspection."""
    if platform.system() == 'Darwin':
        protected = [Path.home()/name for name in ('Documents', 'Desktop', 'Downloads')]
        for path_value in (ROOT, Path(config['data_dir']).expanduser(), Path(config['control_dir']).expanduser()):
            if any(path_value.resolve().is_relative_to(folder) for folder in protected):
                raise ValueError('macOS boot services require code and data outside protected Documents/Desktop/Downloads; use ~/.local/share/meshcore and ~/.local/state/meshcore')
    LABEL = service_label(config)
    app = app_path(config)
    directory = ROOT/'.service-install'
    directory.mkdir(mode=0o700, exist_ok=True)
    control = Path(config['control_dir']).expanduser()
    control.mkdir(mode=0o700, parents=True, exist_ok=True)
    account = pwd.getpwuid(os.getuid())
    executable = str(app/'.venv/bin/python')
    args = [executable, '-m', 'meshcore_vanity.controller', '--config', str(path.resolve())]
    wrapper = Path.home()/'.local/bin/meshcore'
    if write_wrapper:
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        wrapper.write_text('#!/bin/sh\nexport MESHCORE_CONFIG='+shlex.quote(str(path.resolve()))+'\ncd '+shlex.quote(str(app))+'\nexec '+shlex.quote(executable)+' -m meshcore_vanity.service "$@"\n')
        wrapper.chmod(0o755)
    if platform.system() == 'Darwin':
        target = directory/(LABEL+'.plist')
        target.write_bytes(plistlib.dumps(dict(Label=LABEL, ProgramArguments=args,
            UserName=account.pw_name, GroupName='staff', WorkingDirectory=str(app),
            RunAtLoad=True, KeepAlive=True, ThrottleInterval=3, ExitTimeOut=10,
            Nice=10, LowPriorityIO=True, ProcessType='Background', Umask=0o077,
            EnvironmentVariables=dict(HOME=account.pw_dir, PATH='/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin'),
            StandardOutPath=str(control/'service.log'), StandardErrorPath=str(control/'service.log'))))
        destination = '/Library/LaunchDaemons/'+target.name
        script = ('#!/bin/sh\nset -eu\nif launchctl print system/'+LABEL+' >/dev/null 2>&1; then launchctl bootout system/'+LABEL+'; fi\ninstall -o root -g wheel -m 644 '+shlex.quote(str(target))+' '+shlex.quote(destination)+'\n'
                  'launchctl bootstrap system '+shlex.quote(destination)+'\n')
    else:
        target = directory/(service_unit(config)+'.service')
        # systemd specifiers and quoted paths must be escaped independently.
        quote = lambda s: '"'+s.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%')+'"'
        target.write_text('[Unit]\nDescription=MeshCore idle-only controller\nAfter=network-online.target\n'
            '[Service]\nType=simple\nUser='+account.pw_name+'\nWorkingDirectory='+str(app).replace('%', '%%')+'\n'
            'ExecStart='+' '.join(quote(x) for x in args)+'\nRestart=always\nRestartSec=3\n'
            'KillMode=mixed\nTimeoutStopSec=10\nNice=10\nIOSchedulingClass=idle\nUMask=0077\n'
            'NoNewPrivileges=true\n[Install]\nWantedBy=multi-user.target\n')
        destination = '/etc/systemd/system/'+target.name
        script = ('#!/bin/sh\nset -eu\ninstall -o root -g root -m 644 '+shlex.quote(str(target))+' '+shlex.quote(destination)+'\n'
                  'systemctl daemon-reload\nsystemctl enable '+service_unit(config)+'\nsystemctl restart '+service_unit(config)+'\n')
    installer = directory/'install-service.sh'
    installer.write_text(script)
    installer.chmod(0o700)
    print('Prepared '+str(target))
    print('Install boot service: sudo '+shlex.quote(str(installer)))
    print('Control command: '+str(wrapper))
    return installer


def service_unit(config):
    unit = config.get('systemd_unit', UNIT).removesuffix('.service')
    if not re.fullmatch(r'[A-Za-z0-9_.@-]+', unit) or unit.startswith('-'):
        raise ValueError('invalid systemd_unit')
    return unit


class NativeService:
    """Only native manager mutations elevate; no intent or app code runs as root."""
    def __init__(self, config):
        self.mac = platform.system() == 'Darwin'
        self.scope = config.get('service_scope', 'system')
        if self.scope not in ('system', 'user'):
            raise ValueError('service_scope must be system or user')
        self.name = service_label(config) if self.mac else service_unit(config)
        self.domain = 'system' if self.scope == 'system' else f'gui/{os.getuid()}'
        self.target = self.domain+'/'+self.name
        self.plist = (Path('/Library/LaunchDaemons') if self.scope == 'system' else
                      Path.home()/'Library/LaunchAgents')/(self.name+'.plist')

    def command(self, *args, change=False, check=True):
        command = (['launchctl'] if self.mac else ['systemctl']+(['--user'] if self.scope == 'user' else []))+list(args)
        if change and self.scope == 'system' and os.getuid() != 0:
            command = ['sudo']+([] if sys.stdin.isatty() else ['-n'])+command
        result = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if check and result.returncode:
            raise ValueError('native service operation failed; check installation and administrator privileges ('+' '.join(command)+')')
        return result

    def info(self):
        if self.mac:
            loaded = self.command('print', self.target, check=False)
            disabled = self.command('print-disabled', self.domain, check=False)
            # launchctl versions print either booleans or enabled/disabled words.
            match = re.search(r'"'+re.escape(self.name)+r'"\s*=>\s*(\w+)', disabled.stdout)
            boot = None
            if disabled.returncode == 0:
                boot = True if not match else {'false': True, 'enabled': True,
                                              'true': False, 'disabled': False}.get(match[1])
            installed = self.plist.is_file()
            pid = re.search(r'\bpid\s*=\s*(\d+)', loaded.stdout) if loaded.returncode == 0 else None
            running = pid is not None
            return dict(installed=installed, running=running, loaded=loaded.returncode == 0,
                        boot_enabled=boot if installed else False, identity=self.target,
                        path=str(self.plist), scope=self.scope, pid=int(pid[1]) if pid else None)
        result = self.command('show', self.name, '-p', 'LoadState', '-p', 'ActiveState',
                              '-p', 'UnitFileState', '-p', 'FragmentPath', check=False)
        values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        installed = values.get('LoadState') == 'loaded'
        enabled = values.get('UnitFileState')
        return dict(installed=installed, running=values.get('ActiveState') in ('active', 'activating'),
                    boot_enabled=(enabled in ('enabled', 'enabled-runtime')) if enabled else None,
                    boot_policy=enabled or 'unknown', identity=self.name+'.service',
                    path=values.get('FragmentPath'), scope=self.scope)

    def operate(self, action):
        before = self.info()
        if not before['installed']:
            raise ValueError('native service is not installed; run meshcore prepare-service and its printed installer')
        if not self.mac:
            args = [action]+(['--now'] if action in ('enable', 'disable') else [])+[self.name]
            self.command(*args, change=True)
        elif action in ('stop', 'disable'):
            if before['loaded']:
                # bootout can return while the old controller/children still
                # checkpoint and hold the inherited data lock. Track identities
                # before unloading; never kill by PID or assume unloading=exit.
                processes = []
                if before.get('pid'):
                    try:
                        process = psutil.Process(before['pid'])
                        processes = [process]+process.children(recursive=True)
                    except psutil.NoSuchProcess:
                        pass
                self.command('bootout', self.target, change=True)
                _, alive = psutil.wait_procs(processes, timeout=12)
                if alive:
                    raise ValueError('controller shutdown has not completed; still running PIDs '+
                                     ', '.join(str(p.pid) for p in alive)+'; no replacement was started')
            if action == 'disable':
                self.command('disable', self.target, change=True)
        else:
            if before['boot_enabled'] is None:
                raise ValueError('cannot read launchd boot policy; refusing to change it')
            temporarily_enable = action == 'start' and not before['boot_enabled']
            if action == 'enable' or temporarily_enable:
                self.command('enable', self.target, change=True)
            try:
                if not before['loaded']:
                    self.command('bootstrap', self.domain, str(self.plist), change=True)
                elif not before['running']:
                    self.command('kickstart', self.target, change=True)
            finally:
                if temporarily_enable:
                    self.command('disable', self.target, change=True)
        return self.info()


def locations(config, path):
    from .config import PRIVATE_KEY_MAP_FILENAME
    data = Path(config['data_dir']).expanduser().resolve()
    return dict(app=str(app_path(config)), resolved_app=str(ROOT.resolve()),
                revision=source_revision(ROOT) or 'unversioned', config=str(path.expanduser().resolve()),
                data=str(data), control=str(Path(config['control_dir']).expanduser().resolve()),
                key_file=str(data/PRIVATE_KEY_MAP_FILENAME))



def gpu_policy_status(config, status, alive):
    """Keep the controller's applied policy distinct from the editable config."""
    saved = policy_mode(config['resources'])
    value = dict(status.get('gpu_activity') or policy_info(dict(config['resources'], gpu_activity_policy='strict')))
    value['effective_mode'] = value['effective_mode'] if alive else None
    value.update(saved_mode=saved, pending_apply=value['effective_mode'] != saved)
    return value


def update_host_config(path, update):
    path = path.expanduser().resolve()
    original = path.read_bytes()
    metadata = path.stat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
        raise ValueError('host configuration must be a regular file owned by this account')
    raw = json.loads(original)
    if update(raw):
        # Reuse the private atomic writer, then apply the ORIGINAL mode/group
        # before the final replacement. No intent or unrelated settings are changed.
        fd, name = tempfile.mkstemp(prefix=path.name+'.', suffix='.tmp', dir=path.parent)
        os.close(fd)
        temporary = Path(name)
        try:
            atomic_json(temporary, raw)
            if temporary.stat().st_gid != metadata.st_gid:
                os.chown(temporary, -1, metadata.st_gid)
            os.chmod(temporary, stat.S_IMODE(metadata.st_mode))
            current = path.stat()
            identity = lambda st: (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns)
            if identity(current) != identity(metadata) or path.read_bytes() != original:
                raise ValueError('host configuration changed concurrently; retry the command')
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def update_policy(raw, mode, config):
    if policy_mode(raw.get('resources', {})) == mode:
        return False
    raw.setdefault('resources', dict(config['resources']))['gpu_activity_policy'] = mode
    return True


def set_gpu_duty(path, percent, config):
    validate_duty(percent)
    def update(raw):
        if raw.get('gpu_duty_percent', 100) == percent:
            return False
        raw['gpu_duty_percent'] = percent
        return True
    update_host_config(path, update)
    control = Path(config['control_dir'])
    alive = service_alive(control)
    try:
        status = json.loads((control/'controller.json').read_text()) if alive else {}
    except (OSError, ValueError):
        status, alive = {}, False
    state = duty_status(dict(config, gpu_duty_percent=percent), status, alive)
    active = state['active_percent']
    print(f'Saved GPU duty: {percent}%. Active: '+(f'{active}%.' if active is not None else 'none (no active GPU worker).'))
    print('Pending: applies automatically at the next GPU worker start.' if state['pending_apply'] else 'Already active; no change pending.')
    print('Search intent, service and idle countdown were not changed.')


def set_gpu_policy(path, mode, config):
    validate_policy(dict(config['resources'], gpu_activity_policy=mode))
    update_host_config(path, lambda raw: update_policy(raw, mode, config))
    control = Path(config['control_dir'])
    alive = service_alive(control)
    try:
        status = json.loads((control/'controller.json').read_text()) if alive else {}
    except (OSError, ValueError):
        status, alive = {}, False
    updated = dict(config, resources=dict(config['resources'], gpu_activity_policy=mode))
    state = gpu_policy_status(updated, status, alive)
    print('Saved GPU activity policy: '+mode+'. Effective: '+(state['effective_mode'] or 'none (controller stopped)')+'.')
    if not state['applicable']:
        print('Aggregate NVIDIA GPU policy does not apply to this host; Metal/CPU behavior is unchanged.')
    if state['pending_apply']:
        print('Apply the saved mode with: meshcore restart'+(' (starts the stopped controller)' if not alive else ''))
    else:
        print('The requested mode is already effective; no restart is needed.')
    print('Search intent and controller availability were not changed.')


class PrivateArgumentParser(argparse.ArgumentParser):
    def error(self, _message):
        # argparse normally repeats rejected arguments, which may be secrets.
        self.exit(2, 'meshcore: invalid private-transfer arguments; keys belong on stdin. See meshcore help.\n')


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser_type = PrivateArgumentParser if any(x in ('exportprivate', 'importprivate') for x in argv) else argparse.ArgumentParser
    parser = parser_type(prog='meshcore', description='Manage idle-only MeshCore harvesting.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Everyday commands:
  help / --help       Show this complete command list; works with controller stopped
  set strict          Save immediate aggregate NVIDIA GPU activity blocking (default)
  set workstation     Save locked Linux/NVIDIA sharing policy; restart to apply
  setduty <1–100>     Save GPU search duty; applies at next GPU worker start
  exportprivate       Pipe private keys from all saved boards; --show for a terminal
  importprivate       Validate stdin, temporarily hold the receiver, merge and resume
  top [N]             Show saved public results (default: 20); never starts searching
  locate [selector]   Show paths/revision; selectors: app, config, data, control, key-file
  start / stop        Enable idle-only search / pause search persistently
  restart             Restart controller, preserving search intent; fresh idle window
  service start/stop  Start/stop controller; preserve search intent and boot policy
  service enable     Enable boot startup and start controller; preserve search intent
  service disable    Stop controller and disable boot startup; preserve search intent
  status              JSON: controller, search intent, boot policy and worker observations
  logs [-f]           Recent logs; Ctrl+C closes only the follower
  prepare-service    Prepare native service files for installation
  foreground         Run the controller in this terminal

Waiting with a countdown is healthy. Start never bypasses the idle window.
Private import validates first, holds the running receiver without sudo, then
restores control with fresh idle checks. Terminal paste ends with Ctrl+D.
Find your data: cd "$(meshcore locate data)"
Only native system-service changes may request sudo.""")
    parser.add_argument('action', choices=['help','set','setduty','exportprivate','importprivate','top','locate','service','start','stop','restart','status','logs','foreground','prepare-service'])
    parser.add_argument('argument', nargs='?', help='policy mode, top count, locate selector, or service action')
    parser.add_argument('-f', '--follow', action='store_true', help='follow logs')
    parser.add_argument('--show', action='store_true', help='explicitly display exportprivate keys as plain lines')
    parser.add_argument('--config', type=Path, default=config_path(), help='host configuration path')
    args = parser.parse_args(argv)
    if args.argument and args.action not in ('set','setduty','top','locate','service'):
        parser.error('this command does not accept an extra argument')
    if args.show and args.action != 'exportprivate':
        parser.error('--show is only for exportprivate')
    if args.follow and args.action in ('exportprivate', 'importprivate'):
        parser.error('private transfer does not accept --follow')
    if args.action == 'help':
        parser.print_help()
        return 0
    try:
        config = load_config(args.config)
        control = Path(config['control_dir']).expanduser()
        if args.action in ('exportprivate', 'importprivate'):
            from .private_transfer import run
            return run(args.action, config, args.show)
        elif args.action == 'set':
            if args.argument not in ('strict', 'workstation'):
                raise ValueError('set requires strict or workstation')
            set_gpu_policy(args.config, args.argument, config)
        elif args.action == 'setduty':
            set_gpu_duty(args.config, parse_duty(args.argument), config)
        elif args.action == 'top':
            count = int(args.argument or 20)
            if count < 1:
                raise ValueError('top count must be positive')
            from .cli import main as viewer
            return viewer(['--top', str(count), '--data-dir', str(Path(config['data_dir']).expanduser().resolve())])
        elif args.action == 'locate':
            paths = locations(config, args.config)
            if args.argument:
                selector = args.argument.replace('-', '_')
                if selector not in ('app','config','data','control','key_file'):
                    raise ValueError('locate selector must be app, config, data, control or key-file')
                print(paths[selector])
            else:
                print(json.dumps(paths, indent=2))
        elif args.action == 'service':
            if args.argument not in ('start','stop','enable','disable'):
                raise ValueError('service requires start, stop, enable or disable')
            info = NativeService(config).operate(args.argument)
            print(json.dumps(dict(action=args.argument, search_intent='preserved', service=info), indent=2))
        elif args.action == 'prepare-service':
            if config.get('service_scope', 'system') != 'system':
                raise ValueError('prepare-service creates a system service; retain an existing user unit for user scope')
            if not config.get('app_dir'):
                from .deployment import link_to
                stable = Path.home()/'.local/share/meshcore/current'
                if stable.is_symlink() and stable.resolve() == ROOT.resolve():
                    pass
                elif stable.exists() or NativeService(config).info()['installed']:
                    raise ValueError('existing installation: use the pinned deployment upgrade helper to preserve state and service intent')
                else:
                    if Path(config['data_dir']).resolve().is_relative_to(ROOT.resolve()):
                        raise ValueError('put persistent data outside the application before preparing a stable install')
                    link_to(ROOT, stable)
                config['app_dir'] = str(stable)
            atomic_json(args.config, config)
            prepare(config, args.config)
        elif args.action == 'foreground':
            from .controller import main as controller_main
            return controller_main(['--config', str(args.config)])
        elif args.action == 'status':
            try:
                status = json.loads((control/'controller.json').read_text())
            except FileNotFoundError:
                status = dict(state='not-running', worker_pids=[])
            info = NativeService(config).info()
            alive = service_alive(control)
            # A manager-confirmed stop takes effect immediately, before heartbeat expiry.
            if info['installed'] and not info['running']:
                alive = False
            status['service_health'] = 'running' if alive else 'unavailable/stale'
            status['gpu_activity'] = gpu_policy_status(config, status, alive)
            status['gpu_duty'] = duty_status(config, status, alive)
            status['enabled'] = read_intent(control)['enabled']
            if not alive:
                status['last_observed_state'] = status['state']
                status['state'] = 'not-running'
                status['worker_pids'] = []
            status.update(controller_state='running' if alive else 'stopped',
                          search_state='enabled' if status['enabled'] else 'manually-paused',
                          boot_startup=('enabled' if info['boot_enabled'] else 'disabled') if info['boot_enabled'] is not None else 'unknown',
                          service=info, installation=locations(config, args.config))
            print(json.dumps(status, indent=2))
        elif args.action == 'logs':
            native = NativeService(config)
            command = (['tail', '-n', '80']+(['-F'] if args.follow else [])+[str(control/'service.log')]
                       if native.mac else
                       ['journalctl']+(['--user'] if native.scope == 'user' else [])+['-u', native.name, '-n', '80', '--no-pager']+(['-f'] if args.follow else []))
            try:
                return subprocess.call(command)
            except KeyboardInterrupt:
                return 0
        else:
            write_intent(control, args.action)
            if args.action in ('start', 'restart') and not service_alive(control):
                NativeService(config).operate('start')
            print(args.action+': intent saved; '+('fresh idle countdown required' if args.action != 'stop' else 'search disabled persistently'))
        return 0
    except (OSError, ValueError, KeyError) as error:
        print(f'meshcore: {error if isinstance(error, ValueError) else type(error).__name__ + ": check configuration and service installation"}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
