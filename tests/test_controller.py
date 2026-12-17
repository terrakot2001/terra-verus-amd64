import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import controller as c
import installer as i


class Tests(unittest.TestCase):
    def test_self(self):
        c.self_test()

    def test_telemetry(self):
        data = {
            'k10temp-pci-00c3': {'Tctl': {'temp1_input': 70.5}},
            'corsairpsu-hid-0-1': {
                'VRM temp': {'temp7_input': 55},
                'case temp': {'temp2_input': 40},
                'power total': {'power4_input': 210},
                'psu fan': {'fan3_input': 0}}}
        m = c.parse_telemetry(data)
        self.assertEqual(m, dict(cpu=70.5, vrm=55, case=40, watts=210, rpm=0))
        self.assertIn('0 RPM', c.format_telemetry(m))
        self.assertEqual(c.parse_temperatures(data), (70.5, 55))
        data['corsairpsu-hid-0-1']['VRM temp']['temp7_input'] = float('nan')
        self.assertIsNone(c.parse_telemetry(data)['vrm'])
        self.assertEqual(c.parse_temperatures({}), (None, None))
        self.assertIn('n/a', c.format_telemetry(c.parse_telemetry({})))

    def test_optional_missing(self):
        data = {'k10temp-pci-1': {'Tctl': {'temp1_input': 65}},
                'corsairpsu-hid-1': {'VRM temperature': {'temp2_input': 55}}}
        m = c.parse_telemetry(data)
        self.assertIsNone(m['watts'])
        self.assertEqual(c.Thermal().limit(0, m['cpu'], m['vrm'], 8)[0], 8)

    def test_multiple_psu(self):
        data = {'corsairpsu-a': {'VRM temp': {'temp1_input': 55}, 'power total': {'power1_input': 100}},
                'corsairpsu-b': {'VRM temp': {'temp1_input': 65}, 'power total': {'power1_input': 50}}}
        m = c.parse_telemetry(data)
        self.assertEqual(m['vrm'], 65)
        self.assertIsNone(m['watts'])

    def test_missing_sensor_recovery(self):
        t = c.Thermal()
        self.assertEqual(t.limit(0, None, 50, 8)[0], 0)
        self.assertEqual(t.limit(1, 73, 50, 0)[0], 0)
        self.assertEqual(t.limit(2, 72, 60, 0)[0], 2)

    def test_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'config.json'
            cfg = {'miner': '/tmp/ccminer', 'pool': 'stratum+tcp://example.org:9999', 'worker': 'test.worker'}
            p.write_text(json.dumps(cfg))
            self.assertEqual(c.load_config(p)['cpus'], 'auto')
            for bad in ['YOUR_WALLET.worker', '', 'invalid worker']:
                p.write_text(json.dumps(dict(cfg, worker=bad)))
                with self.assertRaises(ValueError):
                    c.load_config(p)

    def test_topology(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for n in range(32):
                base = root / f'cpu{n}'
                top = base / 'topology'
                cache = base / 'cache/index3'
                top.mkdir(parents=True)
                cache.mkdir(parents=True)
                phys = n % 16
                (top / 'thread_siblings_list').write_text(f'{phys},{phys+16}')
                (cache / 'level').write_text('3')
                group = [v for v in range(32) if v % 2 == n % 2]
                (cache / 'shared_cpu_list').write_text(','.join(map(str, group)))
            primary, siblings = c.topology('auto', root, set(range(32)))
            self.assertEqual(primary, tuple(range(1, 16, 2)))
            self.assertEqual(siblings, set(range(1, 32, 2)))
            with self.assertRaises(RuntimeError):
                c.topology(list(range(8)), root, set(range(32)))

    def test_migration(self):
        cfg = i.migrate("POOL='stratum+tcp://example.org:9999'\nWORKER='test.worker'\nraise Exception()")
        self.assertEqual(cfg['worker'], 'test.worker')
        src = """BASE=Path(__file__).parent
def launch(n):
    cmd=['taskset','-c',str(n),str(BASE/'ccminer'),'-a','verus','-o','stratum+tcp://example.org:9999','-u','test.worker','-p','private','-t',str(n)]
    raise RuntimeError()
"""
        cfg = i.migrate(src)
        self.assertEqual(cfg['password'], 'private')
        self.assertEqual(cfg['miner'], str(i.BASE / 'ccminer'))
        with self.assertRaises(ValueError):
            i.migrate("POOL=input()\nWORKER=input()")

    def test_live_migration(self):
        with tempfile.TemporaryDirectory() as d:
            proc = Path(d)
            for pid, parent in ((100, 1), (101, 100), (102, 101), (103, 1)):
                entry = proc / str(pid)
                entry.mkdir()
                (entry / 'stat').write_text(f'{pid} (test process) S {parent} 0')
                if pid in (102, 103):
                    (entry / 'exe').symlink_to('/opt/miner/ccminer')
                    argv = ['ccminer','-a','verus','-o','stratum+tcp://example.org:9999','-u',f'test.{pid}','-p','x']
                    (entry / 'cmdline').write_bytes(('\0'.join(argv)+'\0').encode())
            self.assertEqual(i.live_config(100, proc)['worker'], 'test.102')

    def test_default_timeout(self):
        with patch('installer.sys.stdin') as stdin, patch('installer.select.select', return_value=([], [], [])), patch('installer.host_worker', return_value='desktop'):
            stdin.isatty.return_value = True
            cfg = i.select_config()
            self.assertEqual(cfg['worker'], i.DEFAULT_WALLET + '.desktop')
            self.assertEqual(cfg['pool'], i.DEFAULT_POOL)

    def test_custom_choice(self):
        with patch('installer.sys.stdin') as stdin, patch('installer.select.select', return_value=([1], [], [])), patch('builtins.input', side_effect=['R'+'A'*33, 'stratum+tcp://example.org:1234', 'custom']):
            stdin.isatty.return_value = True
            stdin.readline.return_value = '1\n'
            cfg = i.select_config({'miner': '/opt/ccminer', 'cpus': 'auto'})
            self.assertEqual(cfg['miner'], '/opt/ccminer')
            self.assertEqual(cfg['worker'], 'R'+'A'*33+'.custom')
            self.assertEqual(cfg['pool'], 'stratum+tcp://example.org:1234')

    def test_noninteractive(self):
        with patch('installer.sys.stdin') as stdin:
            stdin.isatty.return_value = False
            with self.assertRaises(ValueError):
                i.select_config()
            self.assertEqual(i.select_config(use_default=True)['pool'], i.DEFAULT_POOL)

    def test_closed_input(self):
        with patch('installer.sys.stdin') as stdin, patch('installer.select.select', return_value=([1], [], [])):
            stdin.isatty.return_value = True
            stdin.readline.return_value = ''
            with self.assertRaises(ValueError):
                i.select_config()

    def test_file_restore(self):
        with tempfile.TemporaryDirectory() as d:
            p, q = Path(d) / 'old', Path(d) / 'new'
            i.atomic(p, b'original')
            snap = i.snapshot((p, q))
            i.atomic(p, b'changed')
            i.atomic(q, b'created')
            i.restore(snap)
            self.assertEqual(p.read_bytes(), b'original')
            self.assertFalse(q.exists())


if __name__ == '__main__':
    unittest.main()
