#!/usr/bin/env python3
"""Install or update the explicitly configured user's local controller."""
import argparse
import ast
import fcntl
import json
import os
import re
import select
import socket
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

SOURCE = Path(__file__).resolve().parent
BASE = Path.home() / '.local/share/terra-verus-amd64'
UNIT = 'terra-verus-amd64.service'
UNIT_PATH = Path(os.environ.get('XDG_CONFIG_HOME', str(Path.home() / '.config'))) / 'systemd/user' / UNIT
CONTROLLER = BASE / 'controller.py'
CONFIG = BASE / 'config.json'
BACKUP = BASE / '.github-v08-backup'
DEFAULT_WALLET = "RDhezf1xGKWWG8dxMKRcUhF6E5JZe2Erox"
DEFAULT_POOL = 'stratum+tcp://verus.farm:9999'


def system(*args, check=True, capture=False):
    return subprocess.run(['systemctl', '--user', *args], check=check,
                          text=True, capture_output=capture)


def atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        name = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
            os.fchmod(f.fileno(), 0o600)
        except BaseException:
            name.unlink(missing_ok=True)
            raise
    try:
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)



def command_config(argv, executable=None):
    """Recover a ccminer command; require complete unambiguous options."""
    if not isinstance(argv, (list, tuple)) or not all(isinstance(x, str) for x in argv):
        return None
    indexes = [i for i, x in enumerate(argv) if Path(x).name == 'ccminer']
    if len(indexes) != 1:
        return None
    i = indexes[0]
    options = {'-o': 'pool', '--url': 'pool', '-u': 'worker', '--user': 'worker',
               '-p': 'password', '--pass': 'password', '-a': 'algo', '--algo': 'algo'}
    found = {}
    j = i + 1
    while j < len(argv):
        arg = argv[j]
        key, sep, value = arg.partition('=')
        if key in options:
            if not sep:
                j += 1
                if j >= len(argv):
                    return None
                value = argv[j]
            name = options[key]
            if name in found and found[name] != value:
                return None
            found[name] = value
        j += 1
    if not all(found.get(k) for k in ('pool', 'worker')) or found.get('algo', 'verus') != 'verus':
        return None
    return {'miner': executable or argv[i], 'pool': found['pool'], 'worker': found['worker'],
            'password': found.get('password', 'x'), 'cpus': 'auto'}


def static_value(node, env):
    """Small whitelist of static expressions; never eval/exec imported code."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, int)):
        return str(node.value)
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.BinOp):
        a, b = static_value(node.left, env), static_value(node.right, env)
        if isinstance(a, str) and isinstance(b, str):
            if isinstance(node.op, ast.Div):
                return str(Path(a) / b)
            if isinstance(node.op, ast.Add):
                return a + b
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'str' and len(node.args) == 1 and not node.keywords:
        return static_value(node.args[0], env)
    if isinstance(node, ast.JoinedStr):
        parts = []
        for part in node.values:
            if isinstance(part, ast.FormattedValue):
                if part.conversion not in (-1, 115) or part.format_spec is not None:
                    return None
                value = static_value(part.value, env)
            else:
                value = static_value(part, env)
            if not isinstance(value, str):
                return None
            parts.append(value)
        return ''.join(parts)
    if isinstance(node, (ast.List, ast.Tuple)):
        # Dynamic thread counts and affinity are irrelevant to pool/worker.
        values = [static_value(x, env) for x in node.elts]
        return [v if isinstance(v, str) else '<dynamic>' for v in values]
    return None


def migrate(text):
    """Recover old literal settings or inline ccminer command, without execution."""
    tree = ast.parse(text)
    env = {'BASE': str(BASE)}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            value = static_value(node.value, env)
            for target in node.targets:
                if isinstance(target, ast.Name) and value is not None:
                    env[target.id] = value
    found = {k.lower(): v for k, v in env.items() if isinstance(v, str)}
    candidates = []
    def scan(node, scope):
        for item in ast.walk(node):
            if isinstance(item, (ast.List, ast.Tuple)):
                cfg = command_config(static_value(item, scope))
                if cfg and '<dynamic>' not in (cfg['pool'], cfg['worker'], cfg['password']):
                    candidates.append(cfg)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = dict(env)
            for stmt in node.body:
                scan(stmt, scope)
                if isinstance(stmt, ast.Assign):
                    value = static_value(stmt.value, scope)
                    for target in stmt.targets:
                        if isinstance(target, ast.Name):
                            scope.pop(target.id, None)
                            if value is not None:
                                scope[target.id] = value
        else:
            scan(node, env)
    if not candidates and all(found.get(k) for k in ('pool', 'worker')):
        candidates.append({'miner': found.get('miner', 'ccminer'), 'pool': found['pool'],
                           'worker': found['worker'], 'password': found.get('password', 'x'), 'cpus': 'auto'})
    return unique_config(candidates)


def unique_config(candidates):
    unique = {tuple(c[k] for k in ('miner', 'pool', 'worker', 'password')): c for c in candidates}
    if len(unique) != 1:
        raise ValueError('Cannot recover unique pool/worker; provide --config with your settings')
    return next(iter(unique.values()))


def live_config(main_pid, proc=Path('/proc')):
    """Only inspect same-user descendants of the existing controller unit."""
    if main_pid <= 1:
        raise ValueError('Controller not running')
    root = proc / str(main_pid)
    if root.stat().st_uid != os.getuid():
        raise ValueError('Controller owner mismatch')
    parents = {}
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            stat = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
            parents.setdefault(int(stat[1]), []).append(int(entry.name))
        except (OSError, ValueError, IndexError):
            continue
    pending, visited, candidates = list(parents.get(main_pid, [])), {main_pid}, []
    while pending:
        pid = pending.pop()
        if pid in visited:
            continue
        visited.add(pid)
        pending.extend(parents.get(pid, []))
        entry = proc / str(pid)
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            exe = os.readlink(entry / 'exe')
            if Path(exe).name != 'ccminer':
                continue
            argv = (entry / 'cmdline').read_bytes().decode().rstrip('\0').split('\0')
            cfg = command_config(argv, executable=exe)
            if cfg:
                candidates.append(cfg)
        except (OSError, UnicodeError):
            continue
    return unique_config(candidates)


def recover(text, loaded):
    try:
        return migrate(text)
    except (ValueError, SyntaxError):
        if loaded:
            try:
                pid = int(system('show', UNIT, '-p', 'MainPID', '--value', capture=True).stdout.strip())
                return live_config(pid)
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        raise ValueError('Cannot recover pool/worker from old source or running service; use --config with your settings') from None

def host_worker():
    return re.sub(r'[^A-Za-z0-9_-]', '-', socket.gethostname().split('.')[0]) or 'desktop'


def select_config(current=None, use_default=False, timeout=30):
    """Choose public default or user's own wallet/pool; never silent on an upgrade."""
    cfg = dict(current or {'miner': 'ccminer', 'cpus': 'auto'})
    suffix = host_worker()
    if not use_default:
        if not sys.stdin.isatty():
            raise ValueError('Interactive terminal required; use --config or explicitly --use-default')
        print('\nChoose mining payout configuration:', flush=True)
        print(f'  0 - Project owner wallet: {DEFAULT_WALLET}', flush=True)
        print(f'      Pool: {DEFAULT_POOL}', flush=True)
        print('  1 - Enter your own wallet and pool', flush=True)
        print(f'Enter 0 or 1 then Enter (default 0 after {timeout} seconds). Ctrl+C cancels.', flush=True)
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        if ready:
            answer = sys.stdin.readline()
            if answer == '':
                raise ValueError('Input closed; no configuration selected')
            choice = answer.strip()
        else:
            choice = '0'
        if choice not in ('0', '1', ''):
            raise ValueError('Invalid selection; run installer again')
    else:
        choice = '0'
    if choice == '1':
        wallet = input('Your VRSC wallet address: ').strip()
        pool = input('Pool URL (e.g. stratum+tcp://verus.farm:9999): ').strip()
        suffix = input(f'Worker name [{suffix}]: ').strip() or suffix
        if not re.fullmatch(r'R[1-9A-HJ-NP-Za-km-z]{33}', wallet):
            raise ValueError('Expected a transparent VRSC address starting with R')
        if not re.fullmatch(r'[A-Za-z0-9_-]+', suffix):
            raise ValueError('Invalid worker name')
    else:
        wallet, pool = DEFAULT_WALLET, DEFAULT_POOL
    cfg.update(pool=pool, worker=f'{wallet}.{suffix}', password='x')
    print('Selected project owner wallet.' if choice != '1' else 'Selected custom wallet.', flush=True)
    return cfg


def snapshot(paths):
    return {p: p.read_bytes() if p.exists() else None for p in paths}


def restore(snap):
    for path, data in snap.items():
        if data is None:
            path.unlink(missing_ok=True)
        else:
            atomic(path, data)


def active():
    return system('is-active', '--quiet', UNIT, check=False).returncode == 0


def running_check():
    # Exceeds the unit's normal initial check + RestartSec; not a pool test.
    for _ in range(6):
        time.sleep(2)
        if not active():
            raise RuntimeError('Controller service is not active')
    if system('show', UNIT, '-p', 'SubState', '--value', capture=True).stdout.strip() != 'running':
        raise RuntimeError('Controller service is not running')


def verify_unit():
    path = system('show', UNIT, '-p', 'ExecStart', '--value', capture=True).stdout
    if str(CONTROLLER) not in path:
        raise RuntimeError('Existing unit uses another controller; refusing to overwrite')


def backup_save(snap):
    # Backup contains private local config and is never part of the repository.
    import base64
    payload = {str(p): None if d is None else base64.b64encode(d).decode('ascii') for p, d in snap.items()}
    atomic(BACKUP, json.dumps(payload).encode())


def backup_read():
    import base64
    payload = json.loads(BACKUP.read_text())
    permitted = {str(p) for p in (CONTROLLER, CONFIG, UNIT_PATH)}
    if set(payload) != permitted:
        raise RuntimeError('Backup does not match expected files')
    return {Path(p): None if v is None else base64.b64decode(v, validate=True) for p, v in payload.items()}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, help='Private JSON configuration')
    p.add_argument('--configure', action='store_true', help='Explicitly change wallet and pool')
    p.add_argument('--use-default', action='store_true', help='Explicitly select the project owner wallet without a prompt')
    p.add_argument('--check', action='store_true', help='Validate without installing or starting')
    p.add_argument('--rollback', action='store_true', help='Restore previous controller and config')
    p.add_argument('--start', action='store_true', help='Enable autostart and start on a fresh install')
    args = p.parse_args()
    if os.getuid() == 0:
        p.error('Run as your own desktop user, not root')
    if args.config and (args.configure or args.use_default):
        p.error('--config cannot be combined with --configure or --use-default')
    if args.rollback and (args.config or args.check or args.start or args.configure or args.use_default):
        p.error('--rollback must be used alone')
    os.umask(0o077)
    BASE.mkdir(parents=True, exist_ok=True)
    with (BASE / '.github-v08.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        loaded = system('show', UNIT, '-p', 'LoadState', '--value', capture=True).stdout.strip() == 'loaded'
        if loaded:
            verify_unit()
        for path in (CONTROLLER, CONFIG, UNIT_PATH, BACKUP):
            if path.is_symlink():
                raise RuntimeError(f'Refusing symlink: {path}')
        old = snapshot((CONTROLLER, CONFIG, UNIT_PATH))
        was_active = active() if loaded else False
        was_enabled = system('is-enabled', '--quiet', UNIT, check=False).returncode == 0 if loaded else False
        if args.rollback:
            target = backup_read()
            # Existing upgrades preserve unit/enable state. For a fresh install rollback remove unit links.
            if not was_active and not loaded and not CONTROLLER.exists():
                raise RuntimeError('Nothing installed')
            try:
                if was_active:
                    system('stop', UNIT)
                if target[UNIT_PATH] is None and not target[CONTROLLER]:
                    system('disable', UNIT, check=False)
                restore(target)
                system('daemon-reload')
                if was_active and target[CONTROLLER] is not None:
                    system('start', UNIT)
                    running_check()
            except BaseException:
                restore(old)
                system('daemon-reload', check=False)
                if was_enabled:
                    system('enable', UNIT, check=False)
                if was_active:
                    system('start', UNIT, check=False)
                raise
            print('Rollback completed.')
            return
        if old[CONTROLLER] and any(x in old[CONTROLLER].lower() for x in (b'liquidctl', b'set_fan_speed')):
            raise RuntimeError('Existing controller appears to control PSU fans; will not replace')
        if args.use_default and not args.configure and (old[CONTROLLER] or old[CONFIG]):
            raise ValueError('Existing installation: use --configure --use-default to explicitly change payout')
        if args.configure:
            if old[CONFIG] is not None:
                current = json.loads(old[CONFIG])
            elif old[CONTROLLER] is not None:
                try:
                    current = recover(old[CONTROLLER].decode(), loaded)
                except ValueError:
                    current = None
            else:
                current = None
            raw = json.dumps(select_config(current, args.use_default), indent=2).encode()
        elif args.config:
            raw = args.config.read_bytes()
        elif old[CONFIG] is not None:
            raw = old[CONFIG]
        elif old[CONTROLLER] is not None:
            raw = json.dumps(recover(old[CONTROLLER].decode(), loaded), indent=2).encode()
        else:
            raw = json.dumps(select_config(use_default=args.use_default), indent=2).encode()
        code = (SOURCE / 'controller.py').read_bytes()
        with tempfile.TemporaryDirectory(prefix='.check-', dir=BASE) as td:
            # The staged controller must resolve relative miner paths against BASE.
            cfg = json.loads(raw)
            if not isinstance(cfg, dict) or not isinstance(cfg.get('miner'), str):
                raise ValueError('miner must be a path')
            cfg['miner'] = str((BASE / cfg['miner']).resolve())
            raw = (json.dumps(cfg, indent=2) + '\n').encode()
            stage, config = Path(td) / 'controller.py', Path(td) / 'config.json'
            atomic(stage, code)
            atomic(config, raw)
            env = dict(os.environ, TERRA_CONFIG=str(config))
            subprocess.run([sys.executable, str(stage), '--self-test'], check=True, env=env)
            subprocess.run([sys.executable, str(stage), '--check'], check=True, env=env)
        if args.check:
            print('Preflight passed; no service or controller changed.')
            return
        if old[CONTROLLER] == code and old[CONFIG] == raw and loaded and not args.start:
            print('Already installed. No changes.')
            return
        if loaded and args.start:
            raise RuntimeError('--start is only for a fresh installation; manage existing service with systemctl')
        prior_backup = BACKUP.read_bytes() if BACKUP.exists() else None
        try:
            backup_save(old)
            if was_active:
                system('stop', UNIT)
            atomic(CONTROLLER, code)
            atomic(CONFIG, raw)
            if not loaded:
                if old[UNIT_PATH] is not None:
                    raise RuntimeError('Unexpected pre-existing unit file')
                atomic(UNIT_PATH, (SOURCE / 'systemd' / UNIT).read_bytes())
                system('daemon-reload')
                verify_unit()
            if args.start:
                system('enable', UNIT)
            if args.start or was_active:
                system('start', UNIT)
                running_check()
        except BaseException:
            system('stop', UNIT, check=False)
            if not loaded:
                system('disable', UNIT, check=False)
            restore(old)
            restore({BACKUP: prior_backup})
            system('daemon-reload', check=False)
            if was_active:
                system('start', UNIT, check=False)
            raise
        print('Installed v0.8.2. Existing service enable state preserved; use --rollback to restore.')
        if not loaded and not args.start:
            print(f'To opt in: systemctl --user enable --now {UNIT}')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f'Installation failed: {exc}', file=sys.stderr)
        sys.exit(1)
