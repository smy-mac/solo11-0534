import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from snowmaking.demo import joint_config

ROOT = Path(__file__).resolve().parents[1]


def tick_data(a=0, b=0):
    return dict(weather=dict(T=-4, RH=100, w=0),
                guns=dict(A=dict(q=a, a=1, air_kg=10), B=dict(q=b, a=1, air_kg=10)))


class MaintenancePlan(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        self.db = str(self.temp / 'case.db')
        self.assertEqual(self.cli('init')['schema_version'], 1)

    def cli(self, *args, status=0):
        proc = subprocess.run([sys.executable or '/proc/self/exe', '-B', '-m', 'snowmaking',
                               '--db', self.db, *args],
                              cwd=ROOT, text=True, capture_output=True, check=False)
        self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def send(self, action, event, version, data, tick=None, status=0, scene='s'):
        request = dict(scene_id=scene, request_id=event, expected_version=version, data=data)
        if tick is not None:
            request['tick'] = tick
        path = self.temp / 'request.json'
        path.write_text(json.dumps(request), encoding='utf-8')
        return self.cli(*action.split(), '--input', str(path), status=status)

    def show(self, component):
        return self.cli(component, 'show', '--scene', 's')['state']

    def field(self):
        self.send('load', 'load', 0, joint_config('Fixture'))
        self.send('job start', 'start', 1, dict(job_id='j', guns=['A', 'B'], target_kg=100))
        self.send('job tick', 't1', 2, tick_data(a=4), 1)
        self.send('job tick', 't2', 3, tick_data(b=1), 2)
        self.send('slope pack', 'pack0', 4, dict(cells=['A', 'B']))
        cells = self.show('slope')['slope_cells']
        self.assertEqual((cells['A']['solid_kg'], cells['A']['liquid_kg']), ('32', '8'))
        self.assertEqual((cells['B']['solid_kg'], cells['B']['liquid_kg']), ('8', '2'))
        return 5

    def sign(self, version, scheduled, status=0):
        return self.send('slope plan', 'plan', version,
                         dict(targets=dict(A='0.010', B='0.009'), tiers=[2, 10], ticks=scheduled),
                         status=status)

    def test_sign_execute_out_of_order_and_close(self):
        version = self.field()
        scheduled = [tick_data(b=1), tick_data(a=1)]
        receipt = self.sign(version, scheduled)
        result = receipt['result']
        self.assertEqual(result['state'], 'OPEN')
        self.assertEqual([item['tick'] for item in result['ticks']], [3, 4])
        self.assertEqual(result['initial_passable'], ['A'])
        kinds = [(item['kind'], item.get('cell'), item.get('solid_kg'))
                 for item in result['program']]
        self.assertEqual(kinds, [('haul', None, '10'), ('pack', 'B', None), ('tick', None, None),
                                 ('pack', 'B', None), ('tick', None, None), ('pack', 'A', None)])
        self.assertEqual([item['passable'] for item in result['program']],
                         [['A'], ['A', 'B'], ['A'], ['A', 'B'], ['B'], ['A', 'B']])
        self.assertEqual((result['closing']['cells']['A']['solid_kg'],
                          result['closing']['cells']['B']['solid_kg']), ('30', '26'))
        self.assertEqual(result['closing']['passable'], ['A', 'B'])
        self.assertEqual(self.sign(version, scheduled), receipt)
        due = 'PLAN_ACTION_DUE'
        self.assertEqual(self.send('slope pack', 'early-pack', 6, dict(cells=['B']), status=2)['code'], due)
        self.assertEqual(self.send('job tick', 'early-tick', 6, scheduled[0], 3, status=2)['code'], due)
        self.assertEqual(self.send('slope haul', 'wrong-tier', 6, dict(solid_kg=2), status=2)['code'], due)
        haul = self.send('slope haul', 'haul', 6, dict(solid_kg=10))
        self.assertEqual((haul['result']['cells']['A']['after']['solid_kg'],
                          haul['result']['cells']['B']['after']['solid_kg']), ('22', '18'))
        self.assertEqual(haul['result']['runoff_kg'], '0')
        self.assertEqual(self.send('slope haul', 'haul', 6, dict(solid_kg=10)), haul)
        self.assertEqual(self.show('slope')['slope_cells']['A']['solid_kg'], '22')
        self.send('slope pack', 'pack-b1', 7, dict(cells=['B']))
        tick3 = self.send('job tick', 't3', 8, scheduled[0], 3)
        self.assertEqual((tick3['result']['water']['after_L'], tick3['result']['job']['landed_kg']),
                         ('140', '48'))
        self.assertEqual(self.send('job tick', 't4-early', 9, scheduled[1], 4, status=2)['code'], due)
        self.assertEqual(self.show('water')['reservoirs']['pool']['remaining_L'], '140')
        self.assertEqual(self.show('job')['snow_jobs']['j']['landed_kg'], '48')
        self.send('slope pack', 'pack-b2', 9, dict(cells=['B']))
        tick4 = self.send('job tick', 't4', 10, scheduled[1], 4)
        self.assertEqual((tick4['result']['water']['after_L'], tick4['result']['job']['landed_kg']),
                         ('130', '56'))
        self.send('slope pack', 'pack-a', 11, dict(cells=['A']))
        slope = self.show('slope')
        self.assertEqual(slope['slope_plans']['plan']['state'], 'CLOSED')
        self.assertEqual((slope['slope_cells']['A']['solid_kg'],
                          slope['slope_cells']['B']['solid_kg']), ('30', '26'))
        for side, target in [('A', '0.01'), ('B', '0.009')]:
            checked = self.cli('slope', 'check', '--scene', 's', '--cells', side, '--target', target)
            self.assertTrue(checked['result']['passed'])
        self.assertEqual(self.show('water')['reservoirs']['pool']['remaining_L'], '130')
        self.assertEqual(self.show('job')['snow_jobs']['j']['landed_kg'], '56')
        audit = self.cli('audit')
        self.assertEqual(audit['code'], 'OK')
        balances = audit['balances']['s']
        self.assertEqual((balances['pool_kg'], balances['cells_kg'], balances['runoff_kg']),
                         ('130', '70', '0'))

    def test_reversed_ticks_haul_before_first_tick(self):
        version = self.field()
        scheduled = [tick_data(a=1), tick_data(b=1)]
        result = self.sign(version, scheduled)['result']
        kinds = [(item['kind'], item.get('cell'), item.get('solid_kg'))
                 for item in result['program']]
        self.assertEqual(kinds, [('haul', None, '10'), ('pack', 'B', None), ('tick', None, None),
                                 ('pack', 'A', None), ('tick', None, None), ('pack', 'B', None)])
        self.send('slope haul', 'haul', 6, dict(solid_kg=10))
        self.send('slope pack', 'pack-b', 7, dict(cells=['B']))
        self.send('job tick', 't3', 8, scheduled[0], 3)
        self.send('slope pack', 'pack-a', 9, dict(cells=['A']))
        self.send('job tick', 't4', 10, scheduled[1], 4)
        self.send('slope pack', 'pack-b2', 11, dict(cells=['B']))
        slope = self.show('slope')
        self.assertEqual(slope['slope_plans']['plan']['state'], 'CLOSED')
        self.assertEqual((slope['slope_cells']['A']['solid_kg'],
                          slope['slope_cells']['B']['solid_kg']), ('30', '26'))
        self.assertEqual(self.cli('audit')['code'], 'OK')

    def test_same_tick_both_cells_loose_rejected(self):
        version = self.field()
        scheduled = [tick_data(a=1, b=1), tick_data(a=1)]
        self.assertEqual(self.sign(version, scheduled, status=2)['code'], 'PLAN_INFEASIBLE')
        self.assertEqual(self.show('slope')['slope_plans'], {})
        tick3 = self.send('job tick', 't3', 5, tick_data(b=1), 3)
        self.assertEqual(tick3['result']['job']['landed_kg'], '48')
        self.assertEqual(self.cli('audit')['code'], 'OK')


if __name__ == '__main__':
    unittest.main()
