#!/usr/bin/env python3
"""Terra Verus AMD64 v0.8.4 — user service, Ryzen 5950X."""
import argparse
import json
import math
import os
import re
import signal
import shutil
from urllib.parse import urlsplit
import subprocess
import time
import threading
from collections import deque
from pathlib import Path

VERSION = '0.8.4'
BASE = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get('TERRA_CONFIG', str(BASE / 'config.json')))


def load_config(path=CONFIG):
    cfg = json.loads(path.read_text())
    if not isinstance(cfg, dict):
        raise ValueError('Configuration must be a JSON object')
    for key in ('miner', 'pool', 'worker'):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip() or any(c.isspace() for c in cfg[key]):
            raise ValueError(f'Invalid or missing {key}')
    pool = urlsplit(cfg['pool'])
    if pool.scheme not in ('stratum+tcp', 'stratum+ssl', 'stratum+tls') or not pool.hostname or not pool.port or pool.username or pool.password or pool.path or pool.query or pool.fragment:
        raise ValueError('Expected stratum URL with host and port')
    if cfg['worker'] == 'YOUR_WALLET.worker':
        raise ValueError('Set your own wallet/worker before starting')
    cfg.setdefault('password', 'x')
    if not isinstance(cfg['password'], str) or '\x00' in cfg['password']:
        raise ValueError('Invalid password')
    cpus = cfg.get('cpus', 'auto')
    if cpus != 'auto' and (not isinstance(cpus, list) or len(cpus) != 8 or any(type(c) is not int or c < 0 for c in cpus) or len(set(cpus)) != 8):
        raise ValueError('cpus must be auto or eight distinct logical CPU IDs')
    cfg['cpus'] = cpus
    guard = cfg.get('pump_guard')
    if guard is not None and (not isinstance(guard, dict) or set(guard) != {'channel', 'min_rpm'} or
            type(guard['channel']) is not int or not 1 <= guard['channel'] <= 5 or
            type(guard['min_rpm']) is not int or not 100 <= guard['min_rpm'] <= 10000):
        raise ValueError('pump_guard must be null or {channel: 1..5, min_rpm: 100..10000}')
    cfg['miner'] = str((BASE / cfg['miner']).resolve())
    return cfg


LEVELS = (0, 2, 4, 6, 8)
INTERVAL = 2.0
RAMP = 10.0
THERMAL_RETRY = 120.0
MAX_THERMAL_RETRY = 600.0
FAULT_COOL = 30.0
MAX_SAMPLE_GAP = 6.0
LOAD_FAULT = 12.0
STOP = False
HZ = os.sysconf('SC_CLK_TCK')


def log(msg):
    print(f'[Terra v{VERSION}] {msg}', flush=True)


def shutdown(*_):
    global STOP
    STOP = True


def cpulist(s):
    out = set()
    for item in s.strip().split(','):
        a, sep, b = item.partition('-')
        out.update(range(int(a), int(b) + 1) if sep else [int(a)])
    return out


def topology(selected='auto', root=Path('/sys/devices/system/cpu'), allowed=None):
    """Use a single L3 domain, one logical CPU per physical core."""
    allowed = set(os.sched_getaffinity(0) if allowed is None else allowed)
    groups = {}
    for cpu in sorted(allowed):
        base = root / f'cpu{cpu}'
        siblings = cpulist((base / 'topology/thread_siblings_list').read_text())
        for cache in (base / 'cache').glob('index*'):
            if (cache / 'level').read_text().strip() == '3':
                domain = frozenset(cpulist((cache / 'shared_cpu_list').read_text()))
                groups.setdefault(domain, {})[frozenset(siblings)] = min(siblings & allowed)
                break
        else:
            raise RuntimeError(f'No L3 cache topology for CPU {cpu}')
    if selected == 'auto':
        domains = sorted(groups, key=min)
        if len(domains) != 2 or any(len(groups[d]) != 8 for d in domains):
            raise RuntimeError('Auto requires two L3 groups of eight physical cores; set cpus explicitly')
        chosen = domains[1]
        primary = tuple(sorted(groups[chosen].values()))
    else:
        primary = tuple(selected)
        if not set(primary) <= allowed:
            raise RuntimeError('Selected CPUs are outside service affinity')
        matches = [d for d in groups if set(primary) <= d]
        if len(matches) != 1:
            raise RuntimeError('Selected CPUs must share one L3 cache')
        chosen = matches[0]
    cores = [s for s in groups[chosen] if s.intersection(primary)]
    if len(cores) != 8 or any(len(s.intersection(primary)) != 1 for s in cores):
        raise RuntimeError('Select one thread from each of eight physical cores')
    return primary, set().union(*cores)


def sensor_value(readings):
    if not isinstance(readings, dict):
        return None
    values = [float(v) for k, v in readings.items()
              if re.fullmatch(r'temp\d+_input', k) and type(v) in (int, float)
              and math.isfinite(v) and 0 < v < 150]
    return max(values, default=None)


def metric_value(readings, pattern):
    if not isinstance(readings, dict):
        return None
    vals = [float(v) for k, v in readings.items()
            if re.fullmatch(pattern, k) and type(v) in (float, int)
            and math.isfinite(v) and v >= 0]
    return max(vals, default=None)


BOARD_PREFIX = 'it8688_60050607-'
BOARD_FANS = ('CPU_FAN', 'SYS_FAN1', 'SYS_FAN2', 'SYS_FAN3', 'CPU_OPT')
BOARD_TEMPS = {1: 'system1', 2: 'system2', 3: 'cpu_board', 4: 'pcie', 5: 'vrm_board', 6: 'pch'}


def parse_board(data):
    # Mapping is specific to Gigabyte SIV 60050607, not generic IT87 chips.
    boards = [(chip, values) for chip, values in data.items()
              if chip.startswith(BOARD_PREFIX) and isinstance(values, dict)]
    if len(boards) != 1:
        return None
    chip, values = boards[0]
    flat = {}
    for readings in values.values():
        if isinstance(readings, dict):
            for key, value in readings.items():
                flat.setdefault(key, []).append(value)
    def metric(key, scale=1):
        vals = flat.get(key, [])
        if len(vals) != 1:
            return None
        value = vals[0]
        if type(value) not in (int, float) or not math.isfinite(value):
            return None
        if key.startswith('temp'):
            return value if 0 < value < 150 else None
        return value * scale if value >= 0 else None
    return dict(chip=chip,
                fans={str(i): metric(f'fan{i}_input') for i in range(1, 6)},
                temps={name: metric(f'temp{i}_input') for i, name in BOARD_TEMPS.items()})


def pump_ok(telemetry, guard):
    if guard is None:
        return True
    board = telemetry.get('board')
    rpm = board['fans'].get(str(guard['channel'])) if board else None
    return rpm is not None and rpm >= guard['min_rpm']


def parse_telemetry(data):
    metrics = {k: [] for k in ('cpu', 'vrm', 'case', 'watts', 'rpm')}
    if not isinstance(data, dict):
        raise ValueError('Invalid sensors response')
    for chip, values in data.items():
        if not isinstance(values, dict):
            continue
        for label, readings in values.items():
            name = label.strip().casefold()
            key = None
            if chip.startswith('k10temp-') and name == 'tctl':
                key, value = 'cpu', sensor_value(readings)
            elif chip.startswith('corsairpsu-'):
                if name in ('vrm temp', 'vrm temperature'):
                    key, value = 'vrm', sensor_value(readings)
                elif name in ('case temp', 'case temperature'):
                    key, value = 'case', sensor_value(readings)
                elif name == 'power total':
                    key, value = 'watts', metric_value(readings, r'power\d+_input')
                elif name == 'psu fan':
                    key, value = 'rpm', metric_value(readings, r'fan\d+_input')
            if key and value is not None:
                metrics[key].append(value)
    # Temperature uses the hottest matching reading. Optional watt/fan
    # readings are unavailable if more than one device reports them.
    result = {k: (None if k in ('watts', 'rpm') and len(v) != 1
                  else max(v, default=None)) for k, v in metrics.items()}
    board = parse_board(data)
    if board is not None:
        result['board'] = board
    return result


def parse_temperatures(data):
    m = parse_telemetry(data)
    return m['cpu'], m['vrm']


def read_telemetry_once():
    try:
        # Nonzero status can come from an unrelated sensor; only parse valid JSON.
        result = subprocess.run(['sensors', '-j'], text=True, timeout=1.5,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
        return parse_telemetry(json.loads(result.stdout))
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return parse_telemetry({})


def read_telemetry(guard=None):
    first = read_telemetry_once()
    # Do not delay a CPU over-temperature or known pump failure. Only retry
    # a missing PSU reading when the CPU reading is valid and below soft cap.
    if first['vrm'] is not None or first['cpu'] is None or first['cpu'] >= 78 or not pump_ok(first, guard):
        return first
    second = read_telemetry_once()
    if second['cpu'] is not None:
        second['cpu'] = max(first['cpu'], second['cpu'])
    second['psu_read_retry'] = 'OK' if second['vrm'] is not None else 'FAILED'
    # No cached sensor values are substituted for missing required readings.
    return second


def temperatures():
    m = read_telemetry()
    return m['cpu'], m['vrm']


def format_telemetry(m):
    def fmt(key, unit, decimals):
        v = m.get(key)
        return 'n/a' if v is None else f'{v:.{decimals}f} {unit}'
    result = ('CPU Tctl=' + fmt('cpu', '°C', 1) +
            ' | PSU VRM=' + fmt('vrm', '°C', 1) +
            ' | PSU case=' + fmt('case', '°C', 1) +
            ' | PSU DC=' + fmt('watts', 'W', 0) +
            ' | PSU fan=' + fmt('rpm', 'RPM', 0))
    board = m.get('board')
    if board:
        def board_fmt(value, unit):
            return 'n/a' if value is None else f'{value:.0f}{unit}'
        result += ' | MB ' + ' '.join(f'{name}={board_fmt(board["fans"][str(i)], "rpm")}'
                                      for i, name in enumerate(BOARD_FANS, 1))
        result += ' | MB ' + ' '.join(f'{name}={board_fmt(board["temps"][name], "°C")}'
                                      for name in ('vrm_board', 'pch'))
    else:
        result += ' | MB=n/a'
    if 'psu_read_retry' in m:
        result += ' | PSU ponowienie=' + m['psu_read_retry']
    return result


def cpu_snapshot(cpus):
    result = {}
    with open('/proc/stat') as f:
        for line in f:
            fields = line.split()
            if not fields or not re.fullmatch(r'cpu\d+', fields[0]):
                continue
            cpu = int(fields[0][3:])
            if cpu not in cpus:
                continue
            t = [int(x) for x in fields[1:9]]  # no double counting guest
            if len(t) != 8:
                raise RuntimeError('Incomplete /proc/stat')
            result[cpu] = (sum(t), sum(t) - t[3] - t[4])
    if set(result) != cpus:
        raise RuntimeError('CPU topology changed or CPU went offline')
    return result


def proc_stat(pid):
    # /proc/PID/stat aggregates CPU time across the thread group.
    try:
        s = Path(f'/proc/{pid}/stat').read_text()
        end = s.rfind(')')
        a = s[end + 2:].split()  # starts at field 3 (state)
        return (int(a[19]), int(a[11]) + int(a[12]), s[s.find('(')+1:end])
    except (OSError, ValueError, IndexError):
        return None


def snapshot(cpus, child):
    p = proc_stat(child.pid) if child is not None and child.poll() is None else None
    identity = (child.pid, p[0]) if p else None
    if child is not None and child.poll() is None and p is None:
        return None
    return (cpu_snapshot(cpus), identity, p[1] if p else 0)


def external_load(before, after):
    if before is None or after is None:
        return None
    old, oldid, oldticks = before
    new, newid, newticks = after
    if oldid != newid or old.keys() != new.keys():
        return None  # restart: discard mixed sample
    totals = [new[c][0] - old[c][0] for c in new]
    busy = [new[c][1] - old[c][1] for c in new]
    if min(totals, default=0) <= 0 or min(busy, default=0) < 0 or newticks < oldticks:
        return None
    mean_ticks = sum(totals) / len(totals)
    miner_ticks = newticks - oldticks if newid is not None else 0
    # ccminer is pinned to selected CPUs, including all its threads.
    return max(0.0, (sum(busy) - miner_ticks) / mean_ticks)


HELPERS = ('pressure-vessel', 'steamwebhelper', 'steam-runtime', 'steamservice',
           'wineserver', 'wineboot', 'winecfg', 'winedevice', 'services.exe',
           'explorer.exe', 'rpcss.exe', 'plugplay.exe', 'steam.exe', 'steam',
           'proton', 'reaper', 'bwrap', 'gamescope', 'gameoverlayui', 'python', 'python3', 'pv-bwrap',
           'sh', 'bash', 'dash', 'kwin', 'plasmashell', 'xorg', 'xwayland',
           'firefox', 'chrome', 'chromium', 'brave', 'electron', 'discord',
           'obs', 'nvidia-smi', 'ccminer', 'controller.py')


def helper(name):
    name = Path(name).name.casefold()
    return any(name == h or name.startswith(h + '-') or name.startswith(h + '.')
               or (len(name) == 15 and h.startswith(name)) for h in HELPERS)


class Workload:
    """Active Steam/Wine applications + optional NVIDIA graphics activity.
    Never treats a running Steam wrapper alone as a game. Unidentified games
    are still protected by the external CCD load policy and OS idle scheduling.
    """
    def __init__(self):
        self.previous = {}
        self.last = 0.0
        self.active_until = 0.0
        self.gpu_pids = set()
        self.gpu_check = 0.0

    def gpu(self, now):
        if now < self.gpu_check:
            return self.gpu_pids
        self.gpu_check = now + 10
        self.gpu_pids = set()
        try:
            out = subprocess.check_output(['nvidia-smi', 'pmon', '-s', 'u', '-c', '1'],
                                          text=True, stderr=subprocess.DEVNULL, timeout=1.5)
            for line in out.splitlines():
                f = line.split()
                if len(f) < 5 or f[0].startswith('#') or not f[1].isdigit():
                    continue
                if 'G' in f[2] and any(x.isdigit() and int(x) >= 5 for x in f[3:5]):
                    self.gpu_pids.add(int(f[1]))
        except (OSError, subprocess.SubprocessError):
            pass  # GPU probe is advisory only
        return self.gpu_pids

    def active(self, now, miner_pid):
        dt = now - self.last
        gpu = self.gpu(now)
        fresh = {}
        try:
            entries = list(Path('/proc').iterdir())
        except OSError:
            return now < self.active_until
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in (os.getpid(), miner_pid):
                continue
            try:
                if entry.stat().st_uid != os.getuid():
                    continue
            except OSError:
                continue
            stat = proc_stat(pid)
            if not stat:
                continue
            born, ticks, comm = stat
            key = (pid, born)
            fresh[key] = ticks
            old = self.previous.get(key)
            cpu_active = old is not None and dt > 0 and ticks - old >= 0.12 * HZ * dt
            if not cpu_active and pid not in gpu:
                continue
            try:
                argv0 = (entry / 'cmdline').read_bytes().split(b'\0', 1)[0].decode(errors='replace')
                if helper(comm) or helper(argv0) or not argv0:
                    continue
                env = (entry / 'environ').read_bytes().split(b'\0')
                steam = any(re.fullmatch(rb'(SteamAppId|SteamGameId|STEAM_COMPAT_APP_ID)=[1-9]\d*', e)
                            for e in env)
                wine = comm.casefold().endswith('.exe') or argv0.casefold().endswith('.exe')
                if steam or wine or pid in gpu:
                    self.active_until = now + 15
            except (OSError, ValueError):
                continue
        self.previous, self.last = fresh, now
        return now < self.active_until


class Thermal:
    """Hard protection is immediate; upward caps require continuous cool samples."""
    def __init__(self):
        self.cpu_cap = 8
        self.psu_cap = 8
        self.last_cpu = -1e9
        self.cpu_cool = self.psu_cool = self.fault_cool = None
        self.last_sample = None
        self.cpu_retry = THERMAL_RETRY
        self.cpu_probe = None
        self.full_since = None
        self.latched = False
        self.sensor_fault = False

    def reset_cool(self):
        self.cpu_cool = self.psu_cool = self.fault_cool = None
        self.full_since = None

    def cpu_reduce(self, now, cap, current):
        if cap < self.cpu_cap:
            # Back off only when a recently restored level actually ran.
            if self.cpu_probe is not None and current >= self.cpu_probe[1] and now - self.cpu_probe[0] <= 300:
                self.cpu_retry = min(MAX_THERMAL_RETRY, 2 * self.cpu_retry)
            self.cpu_probe = None
            self.cpu_cap = cap
        self.last_cpu = now
        self.cpu_cool = self.full_since = None

    def limit(self, now, cpu, psu, current, pump_healthy=True):
        if self.last_sample is not None and not 0 <= now - self.last_sample <= MAX_SAMPLE_GAP:
            self.reset_cool()
        self.last_sample = now
        def valid(x):
            return type(x) in (float, int) and math.isfinite(x) and 0 < x < 150
        cpu_valid, psu_valid = valid(cpu), valid(psu)
        # A critical reading must latch even if the other sensor is missing.
        if (cpu_valid and cpu >= 85) or (psu_valid and psu >= 65):
            self.latched = True
        if cpu_valid and cpu >= 82:
            self.cpu_reduce(now, 2, current)
        elif cpu_valid and cpu >= 78 and now - self.last_cpu >= RAMP:
            self.cpu_reduce(now, max(2, min(self.cpu_cap, max(2, current)) - 2), current)
        if psu_valid and psu >= 62:
            self.psu_cap, self.psu_cool = 2, None
        if not cpu_valid or not psu_valid or not pump_healthy:
            self.sensor_fault = True
            self.reset_cool()
            return 0, 'brak odczytu czujnika' if not cpu_valid or not psu_valid else 'awaria/brak odczytu pompy'
        if self.latched or self.sensor_fault:
            self.cpu_cool = self.psu_cool = self.full_since = None
            if cpu > 72 or psu > 60:
                self.fault_cool = None
                return 0, 'blokada termiczna/czujnika'
            if self.fault_cool is None:
                self.fault_cool = now
            if now - self.fault_cool < FAULT_COOL:
                return 0, 'stabilizacja po blokadzie'
            hard = self.latched
            self.latched = self.sensor_fault = False
            self.fault_cool = None
            if hard:
                self.cpu_cap = self.psu_cap = 2
                self.last_cpu = now
                self.cpu_probe = None
                return 2, 'powrot po blokadzie termicznej'
            # Preserve existing thermal restrictions; Ramp starts at two
            # threads and restores capacity gradually, not all at once.
            return min(self.cpu_cap, self.psu_cap), 'powrot po awarii czujnika'
        if cpu >= 78:
            self.cpu_cool = self.full_since = None
        elif cpu <= 72 and self.cpu_cap < 8:
            if self.cpu_cool is None:
                self.cpu_cool = now
            if now - self.cpu_cool >= self.cpu_retry:
                self.cpu_cap = min(8, self.cpu_cap + 2)
                self.cpu_probe = (now, self.cpu_cap)
                self.cpu_cool = None
        else:
            self.cpu_cool = None
        if psu >= 62:
            self.psu_cap = 2
            self.psu_cool = None
        elif psu <= 60 and self.psu_cap < 8:
            if self.psu_cool is None:
                self.psu_cool = now
            if now - self.psu_cool >= THERMAL_RETRY:
                self.psu_cap = min(8, self.psu_cap + 2)
                self.psu_cool = None
        else:
            self.psu_cool = None
        if current == self.cpu_cap == self.psu_cap == 8 and cpu < 78:
            if self.full_since is None:
                self.full_since = now
            if now - self.full_since >= 600:
                self.cpu_retry = THERMAL_RETRY
                self.cpu_probe = None
        else:
            self.full_since = None
        cap = min(self.cpu_cap, self.psu_cap)
        return cap, 'temperatura' if cap < 8 else 'limit termiczny OK'

    def status(self, now):
        cpu_wait = (max(0, math.ceil(self.cpu_retry - (now - self.cpu_cool)))
                    if self.cpu_cool is not None else int(self.cpu_retry))
        psu_wait = (max(0, math.ceil(THERMAL_RETRY - (now - self.psu_cool)))
                    if self.psu_cool is not None else int(THERMAL_RETRY))
        return ('CPU retry=' + (f'{cpu_wait}s' if self.cpu_cap < 8 else '-') +
                '; PSU retry=' + (f'{psu_wait}s' if self.psu_cap < 8 else '-'))


def demand(external, current, gaming=False):
    # Hysteresis: don't reduce for minor background traffic. Both SMT
    # threads contribute, conservatively treating two busy siblings as 2.
    reserve = 0.25 if gaming else 0.0
    load = external + reserve
    # For upwards transitions, require more free CPU than for holding.
    for level in reversed(LEVELS[1:]):
        threshold = 8 - level + (1.25 if level <= current else 0.75)
        if load <= threshold:
            return level
    return 0


class Ramp:
    def __init__(self):
        self.up_since = None
        self.down_samples = 0
        self.last_change = -1e9

    def changed(self, now):
        self.last_change = now
        self.up_since = None
        self.down_samples = 0

    def select(self, now, current, wanted, cap):
        if cap < current:
            return cap  # safety overrides all dwell times
        wanted = min(wanted, cap)
        if wanted < current:
            self.up_since = None
            self.down_samples += 1
            return wanted if self.down_samples >= 2 else current
        self.down_samples = 0
        if wanted > current:
            if current == 0:
                return min(2, wanted)
            if self.up_since is None:
                self.up_since = now
            if now - self.up_since >= RAMP and now - self.last_change >= RAMP:
                return min(current + 2, wanted)
        else:
            self.up_since = None
        return current


class HashStats:
    """Mean of recent accepted-share local speed reports, not pool hashrate."""
    REPORT = re.compile(r'\baccepted:\s*\d+/\d+.*?,\s*(\d+(?:\.\d+)?)\s*([kMG]?H/s)\s+yes!', re.I)
    def __init__(self, started):
        self.started = started
        self.samples = deque(maxlen=256)
        self.lock = threading.Lock()

    ANSI = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)')
    @classmethod
    def clean(cls, line):
        return cls.ANSI.sub('', line)

    def feed(self, line, now):
        match = self.REPORT.search(self.clean(line))
        if match and now - self.started >= 10:
            scale = {'h/s': 1e-6, 'kh/s': 1e-3, 'mh/s': 1, 'gh/s': 1000}
            value = float(match[1]) * scale[match[2].lower()]
            if math.isfinite(value) and value > 0:
                with self.lock:
                    self.samples.append((now, value))

    def status(self, now):
        with self.lock:
            while self.samples and now - self.samples[0][0] > 120:
                self.samples.popleft()
            values = [value for _, value in self.samples]
        if not values:
            return 'hashrate=n/a'
        return f'hashrate avg={sum(values)/len(values):.2f} MH/s (n={len(values)}, max 120s)'

    def read(self, stream):
        try:
            with stream:
                for line in stream:
                    self.feed(line, time.monotonic())
                    print(self.clean(line).rstrip('\r\n'), flush=True)
        except (OSError, ValueError):
            log('odczyt wyjscia ccminer zakonczony')


class Miner:
    def __init__(self, primary, cfg):
        self.cfg = cfg
        self.primary = primary
        self.child = None
        self.count = 0
        self.started = 0.0
        self.retry_at = 0.0
        self.failures = 0
        self.starts = 0
        self.stats = None
        self.reader = None

    def status(self, now):
        rate = self.stats.status(now) if self.stats else 'hashrate=n/a'
        return f'{rate}; restarty={max(0, self.starts - 1)}'

    def stop(self):
        p = self.child
        if p is None:
            return
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2)
        else:
            p.wait()
        self.child, self.count, self.stats = None, 0, None
        if self.reader:
            self.reader.join(timeout=0.2)
            self.reader = None

    def failed(self, now, message):
        self.failures = min(self.failures + 1, 6)
        delay = min(120, 10 * 2 ** (self.failures - 1))
        self.retry_at = now + delay
        log(f'{message}; retry za {delay}s')

    def poll(self, now):
        if self.child is not None and self.child.poll() is not None:
            rc = self.child.returncode
            self.stop()
            self.failed(now, f'ccminer zakonczyl sie: {rc}')
        elif self.child is not None and now - self.started >= 120:
            self.failures = 0

    def set(self, count, now):
        if count == self.count:
            return False
        if count and now < self.retry_at:
            return False
        self.stop()
        if not count or STOP:
            return True
        cpus = ','.join(map(str, self.primary[:count]))
        cmd = ['taskset', '-c', cpus, self.cfg['miner'], '-a', 'verus', '-o', self.cfg['pool'],
               '-u', self.cfg['worker'], '-p', self.cfg['password'], '-t', str(count)]
        try:
            env = dict(os.environ)
            if not env.get('TERM'):
                env['TERM'] = 'dumb'
            self.child = subprocess.Popen(cmd, cwd=BASE, env=env, stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT, text=True, errors='replace', bufsize=1)
            self.count, self.started = count, time.monotonic()
            self.starts += 1
            self.stats = HashStats(self.started)
            self.reader = threading.Thread(target=self.stats.read, args=(self.child.stdout,), daemon=True)
            self.reader.start()
            return True
        except OSError as e:
            self.failed(now, f'Nie udalo sie uruchomic ccminer: {e}')
            return True


def preflight(cfg):
    primary, cpus = topology(cfg['cpus'])
    miner_path = Path(cfg['miner'])
    if not miner_path.is_file() or not os.access(miner_path, os.X_OK):
        raise RuntimeError(f'Brak wykonywalnego minera: {miner_path}')
    for command in ('taskset', 'sensors'):
        if not shutil.which(command):
            raise RuntimeError(f'Brak polecenia {command}')
    cpu_snapshot(cpus)
    telemetry = read_telemetry(cfg.get('pump_guard'))
    cpu, psu = telemetry['cpu'], telemetry['vrm']
    if cpu is None or psu is None:
        raise RuntimeError(f'Brak czujnika CPU/PSU: CPU={cpu}, VRM={psu}')
    if not pump_ok(telemetry, cfg.get('pump_guard')):
        raise RuntimeError('Pump guard: missing or low RPM; verify configured channel')
    log(f'CHECK OK: CPU={list(primary)}; SMT={sorted(cpus)}; {format_telemetry(telemetry)}')
    return primary, cpus


def run(cfg):
    primary, cpus = preflight(cfg)
    miner, thermal, ramp, workload = Miner(primary, cfg), Thermal(), Ramp(), Workload()
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    previous = None
    smooth = None
    last_log = -1e9
    invalid_since = None
    psu_retries = 0
    guard = cfg.get('pump_guard')
    log(f'start; CPU={list(primary)}, uwzgledniane SMT={sorted(cpus)}')
    try:
        while not STOP:
            cycle_start = time.monotonic()
            miner.poll(cycle_start)
            telemetry = read_telemetry(guard)
            now = time.monotonic()
            cpu, psu = telemetry['cpu'], telemetry['vrm']
            cap, reason = thermal.limit(now, cpu, psu, miner.count, pump_ok(telemetry, guard))
            if 'psu_read_retry' in telemetry:
                psu_retries += 1
                log(f'PSU ponowny odczyt: {telemetry["psu_read_retry"]}; licznik={psu_retries}')
            # Apply critical thermal changes BEFORE optional GPU/process scanning.
            if cap < miner.count:
                old = miner.count
                if miner.set(cap, now):
                    ramp.changed(now)
                    previous, smooth = None, None
                    invalid_since = None
                    log(f'{old}->{miner.count}; {reason}; {format_telemetry(telemetry)}')
            snap = snapshot(cpus, miner.child)
            ext = external_load(previous, snap) if previous is not None else None
            previous = snap
            gaming = workload.active(now, miner.child.pid if miner.child else None) if cap else False
            if ext is not None:
                invalid_since = None
                smooth = ext if smooth is None else 0.6 * smooth + 0.4 * ext
                wanted = demand(smooth, miner.count, gaming)
                # Sudden substantial external load also reduces the target.
                wanted = min(wanted, demand(ext, miner.count, gaming))
                chosen = ramp.select(now, miner.count, wanted, cap)
                old = miner.count
                if miner.set(chosen, now):
                    ramp.changed(now)
                    previous, smooth = None, None
                    invalid_since = None
                    log(f'{old}->{miner.count}; obce CPU={ext:.2f}; gra/GPU={gaming}; {format_telemetry(telemetry)}')
            else:
                # Do not keep ramp-up credit across unmeasurable intervals.
                ramp.up_since = None
                ramp.down_samples = 0
                smooth = None
                if invalid_since is None:
                    invalid_since = now
                if miner.count and now - invalid_since >= LOAD_FAULT:
                    miner.set(0, now)
                    ramp.changed(now)
                    previous = None
                    log('stop: brak wiarygodnego pomiaru obcego CPU')
            if now - last_log >= 20:
                e = 'n/a' if ext is None else f'{ext:.2f}'
                log(f'status: rdzenie={miner.count}/8; obce CPU={e}; gra/GPU={gaming}; {format_telemetry(telemetry)}; limit={cap}; {reason}; {thermal.status(now)}; {miner.status(now)}; PSU retries={psu_retries}; pump_guard={"on" if guard else "off"}')
                last_log = now
            deadline = cycle_start + INTERVAL
            while not STOP and time.monotonic() < deadline:
                time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))
    finally:
        miner.stop()
        log('stop')


def self_test():
    def check(condition, message):
        if not condition:
            raise AssertionError(message)
    # A fully loaded miner on 8 logical CPUs must not limit itself.
    old = {i: (100, 10) for i in range(16)}
    new = {i: (200, 110 if i < 8 else 10) for i in range(16)}
    check(external_load((old, (42, 1), 100), (new, (42, 1), 900)) == 0, 'self load')
    new[8] = (200, 110)
    check(external_load((old, (42, 1), 100), (new, (42, 1), 900)) == 1, 'external load')
    check(external_load((old, (42, 1), 100), (new, (43, 2), 900)) is None, 'PID changed')
    check(demand(0.3, 6, True) == 8, 'gaming maximum')
    check(demand(0, 8) == 8 and demand(8, 8) == 0, 'load extremes')
    check(demand(0.8, 8) == 8 and demand(0.8, 6) == 6, 'load hysteresis')
    r = Ramp(); current = 0
    current = r.select(0, current, 8, 8); check(current == 2, 'start at 2'); r.changed(0)
    for start, expected in [(2, 4), (14, 6), (26, 8)]:
        check(r.select(start, current, 8, 8) == current, 'no instant increase')
        current = r.select(start + 10, current, 8, 8)
        check(current == expected, 'ramp'); r.changed(start + 10)
    check(r.select(40, 8, 2, 8) == 8 and r.select(42, 8, 2, 8) == 2, 'load decrease')
    check(r.select(42, 8, 8, 2) == 2, 'immediate thermal cap')
    t = Thermal()
    check(t.limit(0, 75.5, 50, 8)[0] == 8, 'log replay normal')
    check(t.limit(2, 78, 50, 8)[0] == 6, 'CPU hot step')
    check(t.limit(4, 78, 50, 6)[0] == 6, 'thermal dwell')
    check(t.limit(12, 78, 50, 6)[0] == 4, 'thermal step 2')
    check(t.limit(14, 82, 50, 4)[0] == 2, 'CPU hard cap')
    check(t.limit(16, 85, 50, 2)[0] == 0, 'CPU stop')
    check(t.limit(18, 74, 50, 0)[0] == 0, 'latched')
    for now in range(20, 50, 2):
        check(t.limit(now, 72, 60, 0)[0] == 0, 'fault dwell')
    check(t.limit(50, 72, 60, 0)[0] == 2, 'recovery')
    check(t.limit(52, 72, 62, 2)[0] == 2, 'PSU cap')
    check(t.limit(54, 72, 65, 2)[0] == 0, 'PSU stop')
    check(t.limit(56, None, 55, 0)[0] == 0, 'missing sensor')
    check(helper('pressure-vessel') and helper('steamwebhelper') and not helper('game.exe'), 'helper filter')
    log('SELF-TEST OK')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--status', action='store_true', help='Read CPU/PSU telemetry without mining')
    parser.add_argument('--check', action='store_true', help='Check hardware without starting miner')
    parser.add_argument('--self-test', action='store_true', help='Run deterministic tests')
    args = parser.parse_args()
    if args.self_test:
        self_test()
    elif args.status:
        m = read_telemetry()
        print(format_telemetry(m))
        raise SystemExit(0 if m['cpu'] is not None and m['vrm'] is not None else 1)
    elif args.check:
        preflight(load_config())
    else:
        run(load_config())
