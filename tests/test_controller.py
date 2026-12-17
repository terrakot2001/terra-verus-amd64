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
        for now in range(2, 32, 2):
            self.assertEqual(t.limit(now, 72, 60, 0)[0], 0)
        self.assertEqual(t.limit(32, 72, 60, 0)[0], 8)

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


    def test_replay(self):
        t = c.Thermal()
        for now, cpu in [(0, 75), (4, 72.4), (32, 71.8), (36, 75.1),
                         (52, 72.1), (64, 72.5), (72, 74.6), (76, 75.5)]:
            self.assertEqual(t.limit(now, cpu, 32, 8)[0], 8)

    def test_thermal_backoff(self):
        t = c.Thermal()
        self.assertEqual(t.limit(0, 78, 32, 8)[0], 6)
        for now in range(2, 122, 2):
            self.assertEqual(t.limit(now, 71, 32, 6)[0], 6)
        self.assertEqual(t.limit(122, 71, 32, 6)[0], 8)
        self.assertEqual(t.limit(124, 78, 32, 8)[0], 6)
        self.assertEqual(t.cpu_retry, 240)
        for now in range(126, 366, 2):
            self.assertEqual(t.limit(now, 71, 32, 6)[0], 6)
        self.assertEqual(t.limit(366, 71, 32, 6)[0], 8)
        self.assertEqual(t.limit(368, 82, 32, 8)[0], 2)
        self.assertEqual(t.cpu_retry, 480)

    def test_cool_interruption(self):
        t = c.Thermal()
        self.assertEqual(t.limit(0, 78, 32, 8)[0], 6)
        for now in range(2, 120, 2):
            self.assertEqual(t.limit(now, 71, 32, 6)[0], 6)
        self.assertEqual(t.limit(120, 72.1, 32, 6)[0], 6)
        self.assertEqual(t.limit(122, 71, 32, 6)[0], 6)
        self.assertEqual(t.limit(242, 71, 32, 6)[0], 6)  # missing samples
        for now in range(244, 362, 2):
            self.assertEqual(t.limit(now, 71, 32, 6)[0], 6)
        self.assertEqual(t.limit(362, 71, 32, 6)[0], 8)

    def test_psu_hard_and_recovery(self):
        t = c.Thermal()
        self.assertEqual(t.limit(0, 65, 62, 8)[0], 2)
        for now in range(2, 122, 2):
            self.assertEqual(t.limit(now, 65, 59, 2)[0], 2)
        self.assertEqual(t.limit(122, 65, 59, 2)[0], 4)
        self.assertEqual(t.limit(124, 65, 65, 4)[0], 0)
        self.assertEqual(t.limit(126, 65, 60, 0)[0], 0)

    def test_bad_telemetry(self):
        for bad in (None, float('nan'), float('inf'), -1, 0, True):
            self.assertEqual(c.Thermal().limit(0, bad, 32, 8)[0], 0)

    def test_hashstats(self):
        h = c.HashStats(0)
        h.feed('accepted: 1/1 (diff 1), 4.82 MH/s yes!', 2)
        self.assertEqual(h.status(2), 'hashrate=n/a')
        h.feed('accepted: 2/2 (diff 1), 19440 kH/s yes!', 10)
        h.feed('accepted: 3/3 (diff 1), 19.40 MH/s yes!', 20)
        h.feed('rejected: 3/4 (diff 1), 99 MH/s no!', 22)
        self.assertIn('19.42 MH/s', h.status(22))
        self.assertEqual(h.status(141), 'hashrate=n/a')


    def test_colored_hash_reports(self):
        h = c.HashStats(0)
        h.feed('[2026-12-17 21:36:17] \x1b[32maccepted:\x1b[0m 2/2 (diff 665580035.493), \x1b[1;36m9657.68 kH/s\x1b[0m \x1b[32myes!\x1b[0m', 39)
        h.feed('accepted: 4/4 (diff 4612463.059), 14.19 MH/s \x1b[32myes!\x1b[0m', 68)
        h.feed('accepted: 4/5 (diff 1), 99 MH/s \x1b[31mboo!\x1b[0m', 69)
        self.assertIn('11.92 MH/s (n=2', h.status(70))

    def test_psu_retry(self):
        first = dict(cpu=67.2, vrm=None, case=None, watts=None, rpm=None)
        second = dict(cpu=65.0, vrm=31.2, case=22.2, watts=114, rpm=1504)
        with patch('controller.read_telemetry_once', side_effect=[first, dict(second)]) as read:
            m = c.read_telemetry()
            self.assertEqual(read.call_count, 2)
            self.assertEqual(m['cpu'], 67.2)
            self.assertEqual(m['vrm'], 31.2)
            self.assertEqual(m['psu_read_retry'], 'OK')
            self.assertEqual(c.Thermal().limit(0, m['cpu'], m['vrm'], 8)[0], 8)
        with patch('controller.read_telemetry_once', side_effect=[first, dict(first)]) as read:
            m = c.read_telemetry()
            self.assertEqual(read.call_count, 2)
            self.assertEqual(m['psu_read_retry'], 'FAILED')
            self.assertEqual(c.Thermal().limit(0, m['cpu'], m['vrm'], 8)[0], 0)
        with patch('controller.read_telemetry_once', return_value=dict(first, cpu=85)) as read:
            self.assertEqual(c.read_telemetry()['cpu'], 85)
            self.assertEqual(read.call_count, 1)
        with patch('controller.read_telemetry_once', side_effect=[first, dict(second, cpu=None)]):
            self.assertIsNone(c.read_telemetry()['cpu'])

    def test_partial_json_nonzero(self):
        from subprocess import CompletedProcess
        data = {'k10temp-pci-00c3': {'Tctl': {'temp1_input': 67.2}}}
        with patch('controller.subprocess.run', return_value=CompletedProcess([], 1, json.dumps(data))):
            self.assertEqual(c.read_telemetry_once()['cpu'], 67.2)

    def test_sensor_fault_retains_thermal_caps(self):
        t = c.Thermal()
        self.assertEqual(t.limit(0, 78, 32, 8)[0], 6)
        self.assertEqual(t.limit(2, 67, None, 6)[0], 0)
        for now in range(4, 34, 2):
            self.assertEqual(t.limit(now, 65, 32, 0)[0], 0)
        self.assertEqual(t.limit(34, 65, 32, 0)[0], 6)
        r = c.Ramp()
        self.assertEqual(r.select(34, 0, 8, 6), 2)

    def test_critical_reading_with_missing_other_sensor(self):
        for cpu, psu in [(85, None), (None, 65)]:
            t = c.Thermal()
            self.assertEqual(t.limit(0, cpu, psu, 8)[0], 0)
            self.assertTrue(t.latched)
            for now in range(2, 32, 2):
                self.assertEqual(t.limit(now, 65, 32, 0)[0], 0)
            self.assertEqual(t.limit(32, 65, 32, 0)[0], 2)

    def test_board_and_pump(self):
        chip = 'it8688_60050607-isa-0a40'
        data = {chip: {'CPU_FAN': {'fan1_input': 4720},
                       'fan2': {'fan2_input': 685}, 'fan4': {'fan4_input': 0},
                       'CPU_OPT': {'fan5_input': 1245},
                       'VRM MOS': {'temp5_input': 42}, 'temp6': {'temp6_input': 40}}}
        m = c.parse_telemetry(data)
        self.assertEqual(m['board']['fans']['1'], 4720)
        self.assertEqual(m['board']['fans']['4'], 0)
        self.assertIsNone(m['board']['fans']['3'])
        self.assertEqual(m['board']['temps']['vrm_board'], 42)
        self.assertIn('CPU_FAN=4720rpm', c.format_telemetry(m))
        self.assertTrue(c.pump_ok(m, None))
        self.assertTrue(c.pump_ok(m, {'channel': 1, 'min_rpm': 1000}))
        self.assertFalse(c.pump_ok(m, {'channel': 4, 'min_rpm': 1000}))
        self.assertFalse(c.pump_ok({}, {'channel': 1, 'min_rpm': 1000}))
        self.assertNotIn('board', c.parse_telemetry({'it8688-other': data[chip]}))
        self.assertNotIn('board', c.parse_telemetry(dict(data, **{'it8688_60050607-isa-0a50': data[chip]})))
        t = c.Thermal()
        self.assertEqual(t.limit(0, 65, 32, 8, False)[0], 0)
        for now in range(2, 32, 2):
            self.assertEqual(t.limit(now, 65, 32, 0, True)[0], 0)
        self.assertEqual(t.limit(32, 65, 32, 0, True)[0], 8)

    def test_pump_guard_config(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'config.json'
            cfg = {'miner': '/tmp/ccminer', 'pool': 'stratum+tcp://example.org:9999', 'worker': 'test.worker'}
            for guard in (None, {'channel': 1, 'min_rpm': 1000}):
                p.write_text(json.dumps(dict(cfg, pump_guard=guard)))
                self.assertEqual(c.load_config(p)['pump_guard'], guard)
            for guard in (True, {}, {'channel': 0, 'min_rpm': 1000}, {'channel': True, 'min_rpm': 1000}, {'channel': 1, 'min_rpm': 0}):
                p.write_text(json.dumps(dict(cfg, pump_guard=guard)))
                with self.assertRaises(ValueError):
                    c.load_config(p)


if __name__ == '__main__':
    unittest.main()
