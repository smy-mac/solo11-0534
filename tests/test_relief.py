import json
import tempfile
import unittest
from pathlib import Path

from snowmaking.demo import joint_config

ROOT = Path(__file__).resolve().parents[1]


def dual_config():
    config = joint_config('Relief')
    config['water'] = dict(initial_L=100, H0_m=12, b=1,
                           branches={side: dict(rated_L_s=4, r=1, hmin_m=4) for side in 'AB'})
    config['equipment'] = {'A': 'oldA', 'B': 'oldB'}
    return config


def first_tick():
    return dict(weather=dict(T=-4, RH=100, w=0),
                guns={side: dict(q=4, a='0.25', air_kg=10) for side in 'AB'})


def relief(b_max=16, offsite=0):
    return dict(job_id='j', allow_swap=True, weather=dict(T=-4, RH=100, w=-1),
                limits={side: dict(q=4, a='1', air_kg=10) for side in 'AB'},
                deposits=dict(A=dict(min_solid_kg=16), B=dict(max_solid_kg=b_max),
                              offsite=dict(max_solid_kg=offsite)))


class Relief(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        self.db = str(self.temp / 'case.db')
        self.version = 0
        self.scene = 'relief'
        self.assertEqual(self.cli('init')['schema_version'], 1)

    def cli(self, *args, status=0):
        import subprocess
        import sys
        proc = subprocess.run([sys.executable or '/proc/self/exe', '-B', '-m', 'snowmaking',
                               '--db', self.db, *args],
                              cwd=ROOT, text=True, capture_output=True, check=False)
        self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def send(self, action, event, data, version=None, tick=None, status=0):
        request = dict(scene_id=self.scene, request_id=event,
                       expected_version=self.version if version is None else version, data=data)
        if tick is not None:
            request['tick'] = tick
        path = self.temp / 'request.json'
        path.write_text(json.dumps(request), encoding='utf-8')
        result = self.cli(*action.split(), '--input', str(path), status=status)
        if result['code'] == 'OK':
            self.version = result['version']
        return result

    def repair(self, event, side, generation, status=0, **extra):
        data = dict(gun=side, generation=generation, dry=True, clear=True, **extra)
        return self.send('gun repair', event, data, status=status)

    def setup_paused(self):
        self.send('load', 'load', dual_config(), version=0)
        self.send('job start', 'start', dict(job_id='j', target_kg=100, guns=['A', 'B']))
        tick = self.send('job tick', 'first', first_tick(), tick=1)
        self.assertEqual(tick['result']['job']['state'], 'PAUSED')
        self.assertEqual(self.repair('repair-oldB', 'B', 1)['result']['state'], 'READY')

    def state(self):
        return self.cli('job', 'show', '--scene', self.scene)

    def test_keep_route_when_b_cell_can_take_snow(self):
        self.setup_paused()
        result = self.send('job supplement', 'relief', relief(b_max=16, offsite=0), tick=2)
        body = result['result']
        self.assertEqual((body['mode'], body['position'], body['equipment']), ('KEEP', 'B', 'oldB'))
        self.assertEqual(body['deposits'], dict(A_solid_kg='16', B_solid_kg='16', offsite_solid_kg='0'))
        self.assertEqual((body['job']['landed_kg'], body['job']['state']), ('32', 'PAUSED'))
        self.assertEqual(body['swapped'], {'A': 'oldA', 'B': 'oldB'})
        self.assertEqual((body['water']['out_L'], body['water']['after_L']), ('40', '60'))
        cells = body['slope']['cells']
        self.assertEqual((cells['A']['incoming_solid_kg'], cells['B']['incoming_solid_kg']), ('16', '16'))
        self.assertEqual(self.state()['state']['snow_jobs']['j']['landed_kg'], '32')

    def test_swap_route_when_b_cell_is_full(self):
        self.setup_paused()
        body = self.send('job supplement', 'relief', relief(b_max=0, offsite=16), tick=2)['result']
        self.assertEqual((body['mode'], body['position'], body['equipment']), ('SWAP', 'A', 'oldB'))
        self.assertEqual(body['deposits'], dict(A_solid_kg='16', B_solid_kg='0', offsite_solid_kg='16'))
        self.assertEqual((body['job']['landed_kg'], body['job']['state']), ('16', 'PAUSED'))
        self.assertEqual(body['swapped'], {'A': 'oldB', 'B': 'oldA'})
        cells = body['slope']['cells']
        self.assertEqual((cells['A']['incoming_solid_kg'], cells['B']['incoming_solid_kg']), ('16', '0'))
        guns = self.cli('gun', 'show', '--scene', self.scene)['state']['guns']
        self.assertEqual({side: row['equipment'] for side, row in guns.items()},
                         {'A': 'oldB', 'B': 'oldA'})

    def test_offsite_limit_rejects_without_any_change(self):
        self.setup_paused()
        before = self.state()
        snapshots = (before['version'], before['tick'], before['state'])
        rejected = self.send('job supplement', 'relief', relief(b_max=0, offsite=15), tick=2, status=2)
        self.assertEqual(rejected['code'], 'RELIEF_CRITERIA_UNMET')
        after = self.state()
        self.assertEqual((after['version'], after['tick'], after['state']), snapshots)

    def test_closed_ticket_stays_closed_and_permuted_repair_resumes(self):
        self.setup_paused()
        body = self.send('job supplement', 'relief', relief(b_max=0, offsite=16), tick=2)['result']
        stale = self.repair('late-B-ticket', 'B', 1, incident_event='first', status=2)
        self.assertEqual(stale['code'], 'STALE_GENERATION')
        still_open = self.cli('gun', 'show', '--scene', self.scene)['state']['gun_incidents']
        self.assertEqual(still_open['oldA:1']['closed_event'], None)
        closed = self.repair('original-A-ticket', 'A', 1, incident_event='first')
        self.assertEqual((closed['result']['gun'], closed['result']['equipment']), ('B', 'oldA'))
        incidents = self.cli('gun', 'show', '--scene', self.scene)['state']['gun_incidents']
        self.assertEqual(incidents['oldB:1']['closed_event'], 'repair-oldB')
        self.assertEqual(incidents['oldA:1']['closed_event'], closed['evidence_id'])
        resumed = self.send('job resume', 'resume', dict(job_id='j'))
        self.assertEqual((resumed['result']['state'], resumed['result']['landed_kg']), ('RUNNING', '16'))
        second = self.send('job tick', 'second', dict(
            weather=dict(T=-4, RH=100, w=0),
            guns={'A': dict(q=4, a='0.25', air_kg=10), 'B': dict(q=0, a='1', air_kg=0)}), tick=3)['result']
        self.assertEqual((second['job']['state'], second['job']['landed_kg']), ('PAUSED', '16'))
        shot = second['shots']['A']
        self.assertEqual((shot['equipment'], shot['state'], shot['generation']), ('oldB', 'CLOGGED', 2))
        replay = self.send('job supplement', 'relief', relief(b_max=0, offsite=16),
                           version=4, tick=2)
        self.assertEqual(replay['result'], body)
        pool = self.cli('water', 'show', '--scene', self.scene)['state']['reservoirs']['pool']
        self.assertEqual(pool['remaining_L'], '60')
        self.assertEqual(self.cli('audit')['code'], 'OK')


if __name__ == '__main__':
    unittest.main()
