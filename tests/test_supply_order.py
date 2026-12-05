"""Acceptance tests for the shared-cylinder two-segment supply order.

The scenario is the tight-shift schedule from the task brief:

* A/B cells 10 m^2 each, both guns rated 4 L/s; pump H0=12 m with b=1,
  branch resistance r=1 and nozzle minimum head 4 m.
* Opening beat at -4 C / RH 100 / calm must land 24 kg in-field and leave a
  feasible B closing package for the remaining commitment (36 kg total).
* A temporary A supplement (max 1 L/s, 1.6 kg gas, floor 8 kg) is admitted
  only with the reserve-then-offset rule: it may spend only slack outside the
  locked closing package, and every accepted beat credits its ACTUAL in-field
  solid.  Wind -2 pushes A's solid fully off-site -> the whole beat returns.
* Re-sending an accepted supplement request id returns the original receipt
  and never deducts gas or offsets twice.

All checks run against the repository's synthetic engine and a local SQLite
database via ``snowmaking.store.execute``; one test drives the public CLI.
"""

import json
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction as F
from pathlib import Path

from snowmaking.audit import audit
from snowmaking.store import connect, execute, initialize

ROOT = Path(__file__).resolve().parents[1]
SIDES = ('A', 'B')

WEATHER_OPEN = dict(T=-4, RH=100, w=0)
WEATHER_CLOSE = dict(T=-3, RH=100, w=0)
WEATHER_WIND = dict(T=-4, RH=100, w=-2)

OPEN_CAPS = dict(A=dict(q=4, a=1, air_kg=10), B=dict(q=4, a=1, air_kg=10))
OPEN_CAPS_A3 = dict(A=dict(q=3, a=1, air_kg=10), B=dict(q=4, a=1, air_kg=10))
SUPP_CAPS = dict(A=dict(q=1, a=1, air_kg='1.6'), B=dict(q=0, a=1, air_kg=0))
CLOSE_CAPS = dict(A=dict(q=0, a=1, air_kg=0), B=dict(q=3, a=1, air_kg=10))


def load_data(initial_l, gas_enabled=True):
    data = dict(name='supply-shift', mode='joint', areas=dict(A=10, B=10),
                water=dict(initial_L=initial_l, H0_m=12, b=1,
                           branches={side: dict(rated_L_s=4, r=1, hmin_m=4) for side in SIDES}))
    if gas_enabled:
        data['gas'] = dict(enabled=True)
    return data


def order_data(initial_gas='7.2', open_a_max=4):
    return dict(job_id='shift', order_id='order-1', cylinder_initial_kg=str(initial_gas),
                opening_required_kg='24', total_min_kg='36',
                opening=dict(weather=dict(WEATHER_OPEN),
                             guns=dict(A=dict(q_max=open_a_max, air_kg_max=10),
                                       B=dict(q_max=4, air_kg_max=10))),
                closing=dict(gun='B', weather=dict(WEATHER_CLOSE), q_max=3, air_kg_max=10))


def tick_data(weather, guns, order_id='order-1', **extra):
    data = dict(weather=dict(weather), guns=json.loads(json.dumps(guns)), order_id=order_id)
    data.update(extra)
    return data


class SupplyOrderAcceptance(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / 'supply.sqlite')
        warm = connect(self.db)
        initialize(warm)
        warm.close()
        self.con = connect(self.db)
        self.version = 0
        self.tick = 0
        self.seq = 0
        self.last_request = None

    def tearDown(self):
        self.con.close()

    def call(self, action, data, event=None, tick=None):
        self.seq += 1
        event = event or f'ev-{self.seq}'
        request = dict(scene_id='s', request_id=event, expected_version=self.version, data=data)
        if tick is not None:
            request['tick'] = tick
        self.last_request = request
        receipt = execute(self.con, action, request)
        self.version = receipt['version']
        self.tick = receipt['tick']
        return receipt

    def sql(self, query, params=()):
        return self.con.execute(query, params).fetchall()

    def projection(self, table, entity):
        row = self.con.execute(f'SELECT data FROM {table} WHERE scene_id=? AND entity_id=?',
                               ('s', entity)).fetchone()
        return json.loads(row['data']) if row else None

    def load_shift(self, initial_l=50, gas_enabled=True):
        receipt = self.call('load', load_data(initial_l, gas_enabled), 'load')
        self.assertEqual(receipt['code'], 'OK', receipt)
        receipt = self.call('job start', dict(job_id='shift', target_kg=100, guns=list(SIDES)),
                            'start')
        self.assertEqual(receipt['code'], 'OK', receipt)

    def register(self, initial_gas='7.2', open_a_max=4, event='order'):
        receipt = self.call('job order', order_data(initial_gas, open_a_max), event)
        self.assertEqual(receipt['code'], 'OK', receipt)
        return receipt['result']

    def open_beat(self, caps=OPEN_CAPS, event='open', tick=1):
        return self.call('job tick', tick_data(WEATHER_OPEN, caps), event, tick)

    def assertGasLedger(self, expected_initial, expected_remaining):
        balance = audit(self.db)
        self.assertEqual(balance['code'], 'OK', balance)
        gases = balance['balances']['s']
        self.assertEqual(F(gases['gas_initial_kg']), F(expected_initial))
        self.assertEqual(F(gases['gas_remaining_kg']), F(expected_remaining))
        used = F(gases['gas_initial_kg']) - F(gases['gas_remaining_kg'])
        rows = self.sql('SELECT data FROM shot_steps WHERE scene_id=?', ('s',))
        shot_gas = sum((F(json.loads(row['data'])['air_kg']) for row in rows), F(0))
        self.assertEqual(used, shot_gas)
        return gases

    # -- registration / signing -------------------------------------------------

    def test_40_litre_shift_order_is_returned_before_first_beat(self):
        self.load_shift(initial_l=40)
        receipt = self.call('job order', order_data('7.2'), 'order')
        self.assertEqual(receipt['code'], 'SUPPLY_ORDER_INFEASIBLE')
        self.assertIn('closing_trial', receipt)
        self.assertEqual(receipt['closing_trial']['reason'], 'BEAT_TARGET_UNREACHABLE')

        # The order, bottle and every operating account stay untouched.
        self.assertEqual(self.sql('SELECT COUNT(*) c FROM supply_orders')[0]['c'], 0)
        self.assertEqual(self.sql('SELECT COUNT(*) c FROM cylinders')[0]['c'], 0)
        pool = self.projection('reservoirs', 'pool')
        self.assertEqual((pool['initial_L'], pool['remaining_L']), ('40', '40'))
        for side in SIDES:
            gun = self.projection('guns', side)
            self.assertEqual((gun['state'], gun['generation']), ('READY', 0))
        job = self.projection('snow_jobs', 'shift')
        self.assertEqual((job['state'], job['landed_kg']), ('RUNNING', '0'))
        scene = self.con.execute('SELECT version,tick FROM scenes WHERE scene_id=?', ('s',)).fetchone()
        self.assertEqual(scene[:], (2, 0))
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_tight_50_litre_opening_uses_water_minimal_split_and_keeps_lock(self):
        self.load_shift(initial_l=50)
        registered = self.register('7.2')
        opening = registered['opening_plan']
        self.assertEqual(opening['controls'], {
            'A': dict(q=2, a=1, air_kg='3.2'),
            'B': dict(q=1, a=1, air_kg='1.6')})
        self.assertEqual((opening['water_used_L'], opening['gas_used_kg'],
                          opening['landed_infield_kg']), ('30', '24/5', '24'))
        lock = registered['closing_lock']
        self.assertEqual(lock['controls']['B'], dict(q=2, a=1, air_kg='2.4'))
        self.assertEqual((lock['water_used_L'], lock['gas_used_kg'],
                          lock['landed_infield_kg']), ('20', '12/5', '12'))

        receipt = self.open_beat()
        self.assertEqual(receipt['code'], 'OK', receipt)
        result = receipt['result']
        self.assertEqual(result['water']['after_L'], '20')
        self.assertEqual(result['water']['out_L'], '30')
        self.assertEqual((result['water']['branches']['A']['flow_L_s'],
                          result['water']['branches']['A']['water_L'],
                          result['water']['branches']['B']['flow_L_s'],
                          result['water']['branches']['B']['water_L']),
                         ('2', '20', '1', '10'))
        self.assertEqual((result['shots']['A']['water_kg'], result['shots']['A']['air_kg'],
                          result['shots']['A']['solid_kg'], result['shots']['A']['liquid_kg'],
                          result['shots']['A']['state']),
                         ('20', '16/5', '16', '4', 'READY'))
        self.assertEqual((result['shots']['B']['water_kg'], result['shots']['B']['air_kg'],
                          result['shots']['B']['solid_kg'], result['shots']['B']['liquid_kg'],
                          result['shots']['B']['state']),
                         ('10', '8/5', '8', '2', 'READY'))
        self.assertEqual(result['slope']['landed_solid_kg'], '24')
        self.assertEqual(result['slope']['cells']['A']['after']['solid_kg'], '16')
        self.assertEqual(result['slope']['cells']['B']['after']['solid_kg'], '8')

        order = result['supply_order']
        self.assertEqual((order['phase'], order['landed_kg'], order['remaining_kg'],
                          order['pool_remaining_L'], order['cylinder_remaining_kg']),
                         ('OPENED', '24', '12', '20', '12/5'))
        self.assertEqual(self.projection('cylinders', 'order-1')['remaining_kg'], '12/5')
        self.assertEqual(result['job']['state'], 'RUNNING')
        self.assertEqual(result['job']['landed_kg'], '24')
        self.assertEqual(self.sql('SELECT COUNT(*) c FROM gun_incidents')[0]['c'], 0)

    # -- tight inventory: lock rule rejects the supplement ----------------------

    def test_tight_supplement_blocked_by_lock_then_b_closes_full_12(self):
        self.load_shift(initial_l=50)
        self.register('7.2')
        self.open_beat()

        blocked = self.call('job tick', tick_data(WEATHER_OPEN, SUPP_CAPS, min_landed_kg='8'),
                            'supplement', tick=2)
        self.assertEqual(blocked['code'], 'SUPPLEMENT_RESERVE_BLOCKED', blocked)
        self.assertEqual(blocked['projected_after'],
                         dict(pool_L='10', cylinder_kg='4/5'))
        self.assertFalse(blocked['closing_lock_trial']['feasible'])
        self.assertEqual(blocked['closing_lock_trial']['landed_infield_kg'], '6')

        # Whole beat returned: tick, pool, bottle, order and facts stay at opening.
        self.assertEqual((self.version, self.tick), (4, 1))
        self.assertEqual(self.projection('reservoirs', 'pool')['remaining_L'], '20')
        self.assertEqual(self.projection('cylinders', 'order-1')['remaining_kg'], '12/5')
        order = self.projection('supply_orders', 'order-1')
        self.assertEqual((order['phase'], order['landed_kg'], len(order['beats']),
                          order['supplements']), ('OPENED', '24', 1, 0))
        self.assertEqual(self.sql("SELECT COUNT(*) c FROM shot_steps WHERE event_id='supplement'")[0]['c'], 0)
        self.assertEqual(self.sql("SELECT accepted FROM events WHERE request_id='supplement'")[0][0], 0)

        closing = self.call('job tick', tick_data(WEATHER_CLOSE, CLOSE_CAPS), 'closing', tick=2)
        self.assertEqual(closing['code'], 'OK', closing)
        result = closing['result']
        self.assertEqual((result['shots']['B']['water_kg'], result['shots']['B']['air_kg'],
                          result['shots']['B']['solid_kg'], result['shots']['B']['liquid_kg'],
                          result['shots']['B']['state']),
                         ('20', '12/5', '12', '8', 'READY'))
        order = result['supply_order']
        self.assertEqual((order['phase'], order['landed_kg'], order['remaining_kg'],
                          order['pool_remaining_L'], order['cylinder_remaining_kg']),
                         ('CLOSED', '36', '0', '0', '0'))
        cells = result['slope']['cells']
        self.assertEqual(cells['A']['after']['solid_kg'], '16')
        self.assertEqual(cells['B']['after']['solid_kg'], '20')  # 8 opening + 12 closing
        gases = self.assertGasLedger('7.2', '0')
        self.assertEqual(F(gases['pool_kg']), F('0'))
        self.assertEqual(audit(self.db)['code'], 'OK')

    # -- 60 L / 8.8 kg: windy rejection, new calm report, remainder closing ------

    def test_windy_report_returned_then_calm_resubmit_and_remainder_close(self):
        self.load_shift(initial_l=60)
        self.register('8.8', open_a_max=3)
        opening = self.open_beat(caps=OPEN_CAPS_A3)
        self.assertEqual(opening['result']['supply_order']['cylinder_remaining_kg'], '4')
        self.assertEqual(opening['result']['supply_order']['pool_remaining_L'], '30')

        windy = self.call('job tick', tick_data(WEATHER_WIND, SUPP_CAPS, min_landed_kg='8'),
                          'windy', tick=2)
        self.assertEqual(windy['code'], 'SUPPLEMENT_MIN_NOT_MET', windy)
        self.assertEqual(windy['trial']['landed_infield_kg'], '0')
        self.assertEqual(windy['trial']['offsite_solid_kg'], '8')
        self.assertEqual((self.version, self.tick), (4, 1))
        self.assertEqual(self.projection('reservoirs', 'pool')['remaining_L'], '30')
        self.assertEqual(self.projection('cylinders', 'order-1')['remaining_kg'], '4')
        order = self.projection('supply_orders', 'order-1')
        self.assertEqual((order['phase'], order['landed_kg'], len(order['beats'])),
                         ('OPENED', '24', 1))
        self.assertEqual(self.sql("SELECT COUNT(*) c FROM deposition_entries WHERE event_id='windy'")[0]['c'], 0)

        calm_request = tick_data(WEATHER_OPEN, SUPP_CAPS, min_landed_kg='8')
        calm = self.call('job tick', calm_request, 'calm', tick=2)
        self.assertEqual(calm['code'], 'OK', calm)
        order = calm['result']['supply_order']
        self.assertEqual((order['phase'], order['landed_kg'], order['remaining_kg'],
                          order['pool_remaining_L'], order['cylinder_remaining_kg']),
                         ('SUPPLEMENTED', '32', '4', '20', '12/5'))
        beat = order['beats'][-1]
        self.assertEqual((beat['kind'], beat['landed_infield_kg'], beat['offsite_solid_kg'],
                          beat['min_landed_kg'], beat['min_met'], beat['water_L'],
                          beat['gas_kg']),
                         ('supplement', '8', '0', '8', True, '10', '8/5'))
        self.assertEqual(beat['per_gun']['A'], dict(
            water_L='10', gas_kg='8/5', solid_kg='8', liquid_kg='2',
            gun_state='READY', generation=0, reasons=['WET_BULB_CEILING']))
        self.assertEqual(order['closing']['lock']['controls']['B'],
                         dict(q=1, a=1, air_kg='0.8'))
        self.assertEqual(calm['result']['slope']['cells']['A']['after']['solid_kg'], '24')
        self.assertEqual(calm['result']['slope']['cells']['B']['after']['solid_kg'], '8')

        # Re-sending the accepted request returns the original receipt and
        # must not deduct gas or offset the deficit a second time.
        retry = execute(self.con, 'job tick', self.last_request)
        self.assertEqual(retry, calm)
        self.assertEqual(self.projection('cylinders', 'order-1')['remaining_kg'], '12/5')
        self.assertEqual(self.sql("SELECT COUNT(*) c FROM shot_steps WHERE event_id='calm'")[0]['c'], 2)
        self.assertEqual(len(self.projection('supply_orders', 'order-1')['beats']), 2)

        closing = self.call('job tick', tick_data(WEATHER_CLOSE, CLOSE_CAPS), 'closing', tick=3)
        self.assertEqual(closing['code'], 'OK', closing)
        result = closing['result']
        self.assertEqual((result['shots']['B']['water_kg'], result['shots']['B']['air_kg'],
                          result['shots']['B']['solid_kg'], result['shots']['B']['liquid_kg']),
                         ('10', '4/5', '4', '6'))
        order = result['supply_order']
        self.assertEqual((order['phase'], order['landed_kg'], order['remaining_kg'],
                          order['pool_remaining_L'], order['cylinder_remaining_kg']),
                         ('CLOSED', '36', '0', '10', '8/5'))
        self.assertEqual(result['slope']['cells']['A']['after']['solid_kg'], '24')
        self.assertEqual(result['slope']['cells']['B']['after']['solid_kg'], '12')
        self.assertEqual(result['job']['state'], 'RUNNING')
        self.assertEqual(result['job']['landed_kg'], '36')

        balance = audit(self.db)
        self.assertEqual(balance['code'], 'OK', balance)
        gases = balance['balances']['s']
        self.assertEqual((F(gases['gas_initial_kg']), F(gases['gas_remaining_kg']),
                          F(gases['gas_used_kg'])), (F('8.8'), F('1.6'), F('7.2')))
        self.assertEqual((F(gases['pool_kg']), F(gases['cells_kg']), F(gases['runoff_kg']),
                          F(gases['outlets_and_offsite_kg'])),
                         (F('10'), F('45'), F('5'), F('0')))
        # Every accepted beat's gas consumption ties to the bottle balance.
        shot_gas = sum((F(json.loads(row['data'])['air_kg'])
                        for row in self.sql('SELECT data FROM shot_steps WHERE scene_id=?', ('s',))),
                       F(0))
        self.assertEqual(shot_gas, F('7.2'))

    def test_accepted_offsite_supplement_spends_resources_but_credits_zero(self):
        self.load_shift(initial_l=60)
        self.register('8.8', open_a_max=3)
        self.open_beat(caps=OPEN_CAPS_A3)

        off = self.call('job tick', tick_data(WEATHER_WIND, SUPP_CAPS, kind='supplement'),
                        'offsite', tick=2)
        self.assertEqual(off['code'], 'OK', off)
        order = off['result']['supply_order']
        beat = order['beats'][-1]
        self.assertEqual((beat['landed_infield_kg'], beat['offsite_solid_kg'],
                          beat['water_L'], beat['gas_kg']), ('0', '8', '10', '8/5'))
        self.assertEqual((order['phase'], order['landed_kg'], order['remaining_kg'],
                          order['pool_remaining_L'], order['cylinder_remaining_kg']),
                         ('SUPPLEMENTED', '24', '12', '20', '12/5'))
        entry = self.sql("SELECT data FROM deposition_entries WHERE event_id='offsite' "
                         "AND entity_id='A:offsite'")[0]
        deposited = json.loads(entry['data'])
        self.assertEqual((deposited['destination'], deposited['solid_kg'],
                          deposited['liquid_kg']), ('offsite', '8', '2'))

        closing = self.call('job tick', tick_data(WEATHER_CLOSE, CLOSE_CAPS), 'closing', tick=3)
        self.assertEqual(closing['code'], 'OK', closing)
        result = closing['result']
        self.assertEqual((result['shots']['B']['water_kg'], result['shots']['B']['air_kg'],
                          result['shots']['B']['solid_kg']), ('20', '12/5', '12'))
        order = result['supply_order']
        self.assertEqual((order['phase'], order['landed_kg'], order['remaining_kg'],
                          order['pool_remaining_L'], order['cylinder_remaining_kg']),
                         ('CLOSED', '36', '0', '0', '0'))
        gases = self.assertGasLedger('8.8', '0')
        self.assertEqual(F(gases['outlets_and_offsite_kg']), F('10'))

    # -- backward compatibility -------------------------------------------------

    def test_plain_job_tick_without_order_keeps_original_receipt(self):
        self.call('load', load_data(200, gas_enabled=False), 'load')
        self.assertEqual(self.version, 1)
        self.call('job start', dict(job_id='j', target_kg=32, guns=['A']), 'start')
        controls = dict(weather=dict(T=-4, RH=100, w=0),
                        guns=dict(A=dict(q=4, a=1, air_kg=10),
                                  B=dict(q=0, a=1, air_kg=0)))
        receipt = self.call('job tick', controls, 'first', tick=1)
        self.assertEqual(receipt['code'], 'OK', receipt)
        self.assertEqual(set(receipt['result'].keys()), {'water', 'shots', 'slope', 'job'})
        self.assertEqual(receipt['result']['job']['state'], 'COMPLETE')
        self.assertEqual(self.sql('SELECT COUNT(*) c FROM supply_orders')[0]['c'], 0)
        self.assertEqual(self.sql('SELECT COUNT(*) c FROM cylinders')[0]['c'], 0)
        self.assertEqual(audit(self.db)['code'], 'OK')


class CliSupplyFlow(unittest.TestCase):
    """The same headline flow through the documented ``python -m snowmaking`` entry."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.db = str(self.dir / 'cli.sqlite')
        self.files = {}

    def write(self, name, payload):
        path = self.dir / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        self.files[name] = path
        return path

    def cli(self, *args, expect=0):
        proc = subprocess.run([sys.executable, '-B', '-m', 'snowmaking', '--db', self.db, *args],
                              cwd=ROOT, text=True, capture_output=True, check=False)
        self.assertEqual(proc.returncode, expect, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def request(self, event, version, data, tick=None):
        payload = dict(scene_id='s', request_id=event, expected_version=version, data=data)
        if tick is not None:
            payload['tick'] = tick
        return self.write(f'{event}.json', payload)

    def test_cli_windy_return_retype_and_close(self):
        self.cli('init')
        self.request('load', 0, load_data(60))
        self.cli('load', '--input', self.files['load.json'])
        self.request('start', 1, dict(job_id='shift', target_kg=100, guns=list(SIDES)))
        self.cli('job', 'start', '--input', self.files['start.json'])
        self.request('order', 2, order_data('8.8', open_a_max=3))
        order_receipt = self.cli('job', 'order', '--input', self.files['order.json'])
        self.assertEqual(order_receipt['code'], 'OK', order_receipt)
        self.request('open', 3, tick_data(WEATHER_OPEN, OPEN_CAPS_A3), tick=1)
        self.assertEqual(self.cli('job', 'tick', '--input', self.files['open.json'])['code'], 'OK')
        self.request('windy', 4, tick_data(WEATHER_WIND, SUPP_CAPS, min_landed_kg='8'), tick=2)
        rejected = self.cli('job', 'tick', '--input', self.files['windy.json'], expect=2)
        self.assertEqual(rejected['code'], 'SUPPLEMENT_MIN_NOT_MET')
        self.assertEqual(rejected['trial']['offsite_solid_kg'], '8')
        self.request('calm', 4, tick_data(WEATHER_OPEN, SUPP_CAPS, min_landed_kg='8'), tick=2)
        calm = self.cli('job', 'tick', '--input', self.files['calm.json'])
        self.assertEqual(calm['code'], 'OK', calm)
        # Resending the same accepted request file returns the stored receipt.
        retry = self.cli('job', 'tick', '--input', self.files['calm.json'])
        self.assertEqual(retry, calm)
        self.request('close', 5, tick_data(WEATHER_CLOSE, CLOSE_CAPS), tick=3)
        closed = self.cli('job', 'tick', '--input', self.files['close.json'])
        self.assertEqual(closed['code'], 'OK', closed)
        self.assertEqual(closed['result']['supply_order']['phase'], 'CLOSED')
        self.assertEqual(closed['result']['supply_order']['landed_kg'], '36')
        show = self.cli('job', 'show', '--scene', 's')
        order = show['state']['supply_orders']['order-1']
        self.assertEqual((order['phase'], order['remaining_kg'], order['pool_remaining_L'],
                           order['cylinder_remaining_kg']), ('CLOSED', '0', '10', '8/5'))
        audit_receipt = self.cli('audit')
        self.assertEqual(audit_receipt['code'], 'OK', audit_receipt)
        self.assertEqual(audit_receipt['replayed_events'], 6)


if __name__ == '__main__':
    unittest.main()
