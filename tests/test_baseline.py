import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from snowmaking import gun, slope, water
from snowmaking.demo import controls, interrupt, joint_config, SimulatedInterruption
from snowmaking.store import connect, execute

ROOT = Path(__file__).resolve().parents[1]


class Baseline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        self.db = str(self.temp / 'case.db')
        self.assertEqual(self.cli('init')['schema_version'], 1)

    def cli(self, *args, status=0):
        proc = subprocess.run([sys.executable or '/proc/self/exe', '-B', '-m', 'snowmaking', '--db', self.db, *args],
                              cwd=ROOT, text=True, capture_output=True, check=False)
        self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def request(self, event, v, data, tick=None, scene='s'):
        result = dict(scene_id=scene, request_id=event, expected_version=v, data=data)
        if tick is not None:
            result['tick'] = tick
        return result

    def send(self, action, event, v, data, tick=None, status=0, scene='s'):
        path = self.temp / 'request.json'
        path.write_text(json.dumps(self.request(event, v, data, tick, scene)), encoding='utf-8')
        return self.cli(*action.split(), '--input', str(path), status=status)

    def begin(self, guns=('A',), target=32):
        self.send('load', 'load', 0, joint_config('Fixture'))
        self.send('job start', 'start', 1, dict(job_id='j', guns=list(guns), target_kg=target))

    def fixture(self, name, action, status=0):
        path = ROOT / 'fixtures' / name / (action.replace(' ', '-') + '.json')
        return self.cli(*action.split(), '--input', str(path), status=status)

    def test_modules_are_local(self):
        for module in (water, gun, slope):
            path = Path(module.__file__).resolve()
            print(path)
            self.assertEqual(path.parent, ROOT / 'snowmaking')

    def test_bench_fixtures_public_entries(self):
        for name in ('water-normal', 'water-low', 'gun-normal', 'gun-clogged', 'slope-normal', 'slope-empty'):
            self.fixture(name, 'load')
        enough = self.fixture('water-normal', 'water step')['result']
        self.assertEqual((enough['out_L'], enough['after_L'], enough['branches']['A']['flow_L_s']), ('10', '0', '1'))
        self.assertCountEqual(enough['reasons'], ['HEAD_LIMIT', 'INVENTORY_LIMIT'])
        low = self.fixture('water-low', 'water step')['result']
        self.assertEqual((low['pump'], low['after_L'], low['head_m']), ('STOPPED', '9', None))
        normal = self.fixture('gun-normal', 'gun step')['result']
        self.assertEqual((normal['solid_kg'], normal['liquid_kg'], normal['unused_air_kg']), ('32', '8', '2'))
        fault = self.fixture('gun-clogged', 'gun step')['result']
        self.assertEqual((fault['state'], fault['generation'], fault['water_kg']), ('CLOGGED', 1, '0'))
        fixed = self.send('gun repair', 'fix', 2, dict(gun='A', generation=1, dry=True, clear=True), scene='gun-clogged')
        self.assertEqual(fixed['result']['state'], 'READY')
        self.fixture('slope-normal', 'slope step')
        packed = self.fixture('slope-normal', 'slope pack')['result']['A']
        self.assertEqual((packed['before']['volume_m3'], packed['after']['volume_m3']), ('8/25', '4/25'))
        empty = self.fixture('slope-empty', 'slope step')['result']['cells']['A']
        self.assertEqual(empty['deposition_runoff_kg'], '8')
        self.assertEqual(self.fixture('slope-empty', 'slope pack', 2)['code'], 'NOT_PACKABLE')
        self.assertEqual(self.cli('audit')['replayed_events'], 14)

    def test_wet_bulb_aperture_air_and_ice_boundaries(self):
        self.fixture('gun-normal', 'load')
        cases = [(-4, 100, 1, 10, '4/5', '32', 'READY'),
                 (-3, 100, '0.5', 10, '3/5', '12', 'READY'),
                 (-2, 100, 1, 10, '2/5', '16', 'READY'),
                 ('-1.999999', 100, 1, 10, '0', '0', 'READY'),
                 (1, 0, 1, 10, '0', '0', 'READY'),
                 (-4, 100, 1, 0, '4/5', '0', 'ICED')]
        for tick, (T, RH, a, air, rate, solid, state) in enumerate(cases, 1):
            data = dict(gun='A', control=dict(q=4, a=a, air_kg=air), supply_L=40,
                        weather=dict(T=T, RH=RH, w=0), outlet='bucket')
            result = self.send('gun step', str(tick), tick, data, tick, scene='gun-normal')['result']
            self.assertEqual((result['rate'], result['solid_kg'], result['state']), (rate, solid, state))
            if tick == 2:
                self.assertEqual(result['water_kg'], '20')
            if tick == 5:
                self.assertEqual(result['Tw'], '-4')
                self.assertIn('DRY_BULB_BLOCK', result['reasons'])
        for suffix, clear, status in [('missing', False, 2), ('fixed', True, 0)]:
            self.send('gun repair', suffix, 7, dict(gun='A', generation=1, dry=True, clear=clear),
                      status=status, scene='gun-normal')
        data = dict(gun='A', control=dict(q=4, a=1, air_kg=2), supply_L=20,
                    weather=dict(T=-4, RH=100, w=0), outlet='bucket')
        result = self.send('gun step', 'equal', 8, data, 7, scene='gun-normal')['result']
        self.assertEqual((result['liquid_kg'], result['state']), ('10', 'READY'))

    def test_alpha_demo_parallel_clog_repair(self):
        scenes = self.cli('demo')['scenes']
        first = scenes['alpha-normal']['first']['result']
        network = first['water']
        self.assertEqual((network['total_L_s'], network['head_m'], network['after_L']), ('5', '7', '150'))
        self.assertEqual([(r['flow_L_s'], r['capacity_L_s'], r['nozzle_m']) for r in network['branches'].values()],
                         [('3', '3', '4'), ('2', '3', '5')])
        alpha = scenes['alpha-recovery']
        failed = alpha['first']['result']
        self.assertEqual((failed['water']['after_L'], failed['job']['state'], failed['job']['remaining_kg']),
                         ('160', 'PAUSED', '8'))
        self.assertEqual(failed['water']['branches']['B']['nozzle_m'], '4')
        self.assertEqual(alpha['stale-repair']['code'], 'STALE_GENERATION')
        self.assertEqual(alpha['premature']['code'], 'REQUEST_NOT_AUTHORIZED')
        final = alpha['second']['result']
        self.assertEqual((final['water']['after_L'], final['job']['landed_kg'], final['job']['state']),
                         ('110', '72', 'COMPLETE'))
        show = self.cli('slope', 'show', '--scene', 'demo-alpha-recovery', '--tick', '2')
        self.assertEqual([cell['solid_kg'] for cell in show['state']['slope_cells'].values()], ['24', '48'])
        self.assertEqual(show['facts']['melt_entries'][0]['job_id'], 'first')
        self.assertEqual(self.cli('demo')['scenes'], scenes)
        self.assertEqual(self.cli('audit')['replayed_events'], 30)

    def test_beta_rollback_reopen_retry_and_conflicts(self):
        self.begin()
        result = self.send('job tick', 'first', 2, controls(air=1), 1)['result']
        self.assertEqual((result['job']['state'], result['job']['remaining_kg']), ('PAUSED', '27'))
        self.assertEqual((result['shots']['A']['solid_kg'], result['shots']['A']['liquid_kg']), ('5', '35'))
        self.assertEqual(result['slope']['cells']['A']['deposition_runoff_kg'], '135/4')
        self.send('gun repair', 'repair', 3, dict(gun='A', generation=1, dry=True, clear=True))
        self.send('job resume', 'resume', 4, dict(job_id='j'))
        request = self.request('second', 5, controls(), 2)
        with closing(connect(self.db)) as db, self.assertRaises(SimulatedInterruption):
            execute(db, 'job tick', request, interrupt)
        with closing(connect(self.db, readonly=True)) as db:
            self.assertEqual(db.execute('SELECT version,tick FROM scenes').fetchone()[:], (5, 1))
            self.assertFalse(db.execute("SELECT 1 FROM events WHERE request_id='second'").fetchone())
            self.assertFalse(db.execute('SELECT 1 FROM water_steps WHERE tick=2').fetchone())
        state = self.cli('slope', 'show', '--scene', 's')['state']['slope_cells']['A']
        self.assertEqual((state['solid_kg'], state['liquid_kg']), ('5', '5/4'))
        pool = self.cli('water', 'show', '--scene', 's')['state']['reservoirs']['pool']
        self.assertEqual(pool['remaining_L'], '160')
        row = self.cli('job', 'show', '--scene', 's')['state']['snow_jobs']['j']
        self.assertEqual(row['state'], 'RUNNING')
        result = self.send('job tick', 'second', 5, controls(), 2)
        self.assertEqual(result, self.send('job tick', 'second', 5, controls(), 2))
        self.assertEqual(self.send('job tick', 'second', 5, controls(w=1), 2, 2)['code'], 'REQUEST_CONFLICT')
        self.assertEqual(self.send('job tick', 'duplicate', 5, controls(), 2, 2)['code'], 'TICK_ALREADY_SETTLED')
        after = result['result']['slope']['cells']['A']['after']
        self.assertEqual((after['solid_kg'], after['liquid_kg']), ('37', '37/4'))
        self.assertEqual((result['result']['water']['after_L'], result['result']['job']['state']), ('120', 'COMPLETE'))
        self.assertEqual(self.cli('audit')['balances']['s']['runoff_kg'], '135/4')

    def test_gamma_drift_pack_melt_supplement(self):
        scenarios = self.cli('demo')['scenes']
        normal = scenarios['gamma-normal']
        self.assertTrue(normal['current_check']['passed'])
        self.assertEqual(normal['pack']['result']['A']['after']['thickness_m'], '2/125')
        beta = scenarios['beta-normal']['first']['result']
        self.assertEqual(beta['slope']['cells']['A']['after']['moisture'], '1/5')
        gamma = scenarios['gamma-recovery']
        self.assertFalse(gamma['initial_check']['passed'])
        for cell in gamma['initial_check']['cells'].values():
            self.assertEqual(cell['failed'], ['thickness'])
        for side in ('A', 'B'):
            first = gamma['pack']['result'][side]['after']
            self.assertEqual((first['volume_m3'], first['thickness_m']), ('2/25', '1/125'))
            warm = gamma['warm']['result']['slope']['cells'][side]
            cell = warm['after']
            self.assertEqual((warm['melt_kg'], cell['solid_kg'], cell['liquid_kg'],
                              warm['melt_runoff_kg'], cell['thickness_m']), ('2', '14', '7/2', '5/2', '7/1000'))
            repack = gamma['repack']['result'][side]
            after = repack['after']
            self.assertEqual((repack['before']['volume_m3'], after['volume_m3'], after['thickness_m'],
                              after['solid_kg'], after['liquid_kg']), ('23/100', '3/20', '3/200', '30', '15/2'))
        self.assertTrue(gamma['current_check']['passed'])
        self.assertEqual(gamma['warm']['result']['water']['after_L'], '160')
        self.assertEqual(gamma['supplement']['result']['water']['after_L'], '120')
        self.assertEqual(len(self.cli('job', 'show', '--scene', 'demo-gamma-recovery')['state']['snow_jobs']), 2)

    def test_offsite_merge_complete_melt_and_atomic_pack(self):
        self.begin(('A', 'B'), 30)
        result = self.send('job tick', 'wind', 2, controls(w=1, b=4), 1)['result']
        self.assertEqual(result['slope']['cells']['B']['incoming_solid_kg'], '20')
        self.assertEqual(result['slope']['landed_solid_kg'], '32')
        self.assertEqual(self.cli('audit')['balances']['s']['outlets_and_offsite_kg'], '10')
        self.send('slope pack', 'pack-b', 3, dict(cells=['B']))
        self.assertEqual(self.send('slope pack', 'pack-both', 4, dict(cells=['B', 'A']), status=2)['code'],
                         'NOT_PACKABLE')
        self.assertFalse(self.cli('slope', 'check', '--scene', 's', '--cells', 'A', '--target', '0.001')['result']['passed'])
        before = self.cli('slope', 'check', '--scene', 's', '--cells', 'B', '--target', '0.01')
        self.assertTrue(before['result']['passed'])
        self.send('job tick', 'thaw-1', 4, controls(q=0, T=15), 2)
        after = self.cli('slope', 'check', '--scene', 's', '--cells', 'B', '--target', '0.01')
        self.assertEqual(after['result']['cells']['B']['failed'], ['thickness'])
        empty = self.send('job tick', 'thaw-2', 5, controls(q=0, T=15), 3)['result']['slope']['cells']
        for cell in empty.values():
            self.assertEqual((cell['after']['volume_m3'], cell['after']['solid_kg'],
                              cell['after']['liquid_kg'], cell['after']['moisture']), ('0', '0', '0', None))
        self.assertEqual(self.cli('audit')['balances']['s']['runoff_kg'], '40')

    def test_pause_precedes_target_cancel_and_warm_clock(self):
        self.begin(('A', 'B'), 1)
        fault = self.send('job tick', 'fault', 2, controls(a='0.25', b=4), 1)['result']['job']
        self.assertEqual((fault['state'], fault['remaining_kg']), ('PAUSED', '0'))
        self.assertEqual(self.send('job resume', 'early', 3, dict(job_id='j'), status=2)['code'], 'PARTICIPANT_FAULT')
        self.send('job tick', 'warm', 3, controls(q=0, T=2), 2)
        self.send('gun repair', 'repair', 4, dict(gun='A', generation=1, dry=True, clear=True))
        self.assertEqual(self.send('job resume', 'resume', 5, dict(job_id='j'))['result']['state'], 'COMPLETE')
        self.send('job start', 'new', 6, dict(job_id='next', guns=['A'], target_kg=10))
        self.assertEqual(self.send('job cancel', 'cancel', 7, dict(job_id='next'))['result']['state'], 'CANCELLED')
        self.assertEqual(self.send('job tick', 'blocked', 8, controls(), 3, 2)['code'], 'REQUEST_NOT_AUTHORIZED')
        self.assertEqual(self.cli('audit')['balances']['s']['pool_kg'], '160')

    def test_concurrent_versions_bad_inputs_and_audit_tamper(self):
        self.begin()
        rejected = self.send('job tick', 'jump', 2, controls(), 3, 2)
        self.assertEqual(rejected['code'], 'NONSEQUENTIAL_TICK')
        self.assertEqual(self.send('job tick', 'jump', 2, controls(), 3, 2), rejected)
        self.assertEqual(self.send('job tick', 'stale', 1, controls(), 1, 2)['code'], 'VERSION_CONFLICT')
        self.assertEqual(self.send('water step', 'wrong-mode', 2, dict(requests=dict(A=0, B=0), outlet='x'),
                                   1, 2)['code'], 'MODE_MISMATCH')
        rendezvous = threading.Barrier(2)

        def contender(event):
            with closing(connect(self.db)) as db:
                rendezvous.wait(timeout=5)
                return execute(db, 'job tick', self.request(event, 2, controls(), 1))['code']

        with ThreadPoolExecutor(2) as workers:
            self.assertCountEqual(workers.map(contender, ('left', 'right')), ['OK', 'TICK_ALREADY_SETTLED'])
        path = self.temp / 'bad.json'
        for payload in ('{"q":1,"q":2}', '{"q":0.1}', '{"q":1e0}', '{"q":NaN}', '[]'):
            path.write_text(payload, encoding='utf-8')
            self.cli('load', '--input', str(path), status=2)
        bad = joint_config('wrong')
        bad['water']['b'] = True
        self.assertEqual(self.send('load', 'bad', 0, bad, status=2, scene='invalid')['code'], 'INVALID_QUANTITY')
        self.assertEqual(self.cli('audit')['replayed_events'], 3)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE slope_cells SET data='{}' WHERE entity_id='A'")
        corrupt = self.cli('audit', status=2)
        self.assertEqual((corrupt['code'], corrupt['entity']), ('AUDIT_MISMATCH', 'slope_cells'))
        self.assertIsInstance(corrupt['sequence'], int)
