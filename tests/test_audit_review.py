"""Acceptance tests for the drainage review carried by a strict audit.

The healthy ledger is produced through the normal report/audit entry points;
the damaged copies are made only by editing the stored ledger directly.
"""

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from snowmaking import audit as audit_module
from snowmaking.store import connect, execute, initialize

ROOT = Path(__file__).resolve().parents[1]
SIDES = ('A', 'B')


def scene_config():
    return dict(name='acc', mode='joint', areas=dict(A=10, B=10), water=dict(
        initial_L=200, H0_m=12, b=1,
        branches={side: dict(rated_L_s=4, r=1, hmin_m=4) for side in SIDES}))


def controls(T, w=0, aq=0, bq=0, air=10):
    return dict(weather=dict(T=T, RH=100, w=w),
                guns=dict(A=dict(q=aq, a=1, air_kg=air if aq else 0),
                          B=dict(q=bq, a=1, air_kg=air if bq else 0)))


class AuditReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        self.db = str(self.temp / 'healthy.db')
        with closing(connect(self.db)) as db:
            initialize(db)
            self.run_event(db, 'load', 'load', 0, scene_config())
            self.run_event(db, 'job start', 'start', 1,
                           dict(job_id='j', target_kg=32, guns=['A']))
            self.run_event(db, 'job tick', 't1', 2, controls(-4, w=1, aq=4), 1)
            self.run_event(db, 'slope pack', 'pack', 3, dict(cells=['A', 'B']))
            self.run_event(db, 'job tick', 't2', 4, controls(4), 2)

    def run_event(self, db, action, key, version, data, tick=None, scene='s'):
        request = dict(scene_id=scene, request_id=key, expected_version=version, data=data)
        if tick is not None:
            request['tick'] = tick
        result = execute(db, action, request)
        self.assertEqual(result['code'], 'OK', result)
        return result

    def cli(self, db, status=0):
        proc = subprocess.run([sys.executable or '/proc/self/exe', '-B', '-m', 'snowmaking',
                               '--db', db, 'audit'], cwd=ROOT, text=True, capture_output=True,
                              check=False)
        self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def copy(self, name):
        path = str(self.temp / f'{name}.db')
        shutil.copy(self.db, path)
        return path

    def edit(self, path, statements):
        with closing(sqlite3.connect(path)) as db, db:
            for statement in statements:
                db.execute(statement)

    @staticmethod
    def rewrite(row, change):
        data = json.loads(row)
        change(data)
        return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

    @staticmethod
    def phases(review, tick):
        return {side: review['scenes']['s']['ticks'][str(tick)]['cells'][side]
                for side in SIDES}

    def handover(self, review):
        return [(row['scene_id'], row['cell'], row['tick'], row['drain'], row['kg'],
                 row['basis']) for row in review['handover']['signed']]

    def test_healthy_ledger_passes_and_every_segment_is_evidenced(self):
        result = self.cli(self.db)
        self.assertEqual(result['code'], 'OK')
        self.assertEqual(result['replayed_events'], 5)
        self.assertEqual(result['balances']['s']['cells_kg'], '30')
        self.assertEqual(result['balances']['s']['pool_kg'], '160')
        self.assertEqual(result['balances']['s']['runoff_kg'], '10')
        review = result['drainage_review']
        self.assertEqual(review['policy'], audit_module.DRAINAGE_POLICY)
        for tick in (1, 2):
            row = review['scenes']['s']['ticks'][str(tick)]
            self.assertTrue(row['verified'])
            self.assertEqual(row['whole_tick_certified'], True)
            for side in SIDES:
                cell = row['cells'][side]
                self.assertEqual(cell['continuity']['status'], 'CONTINUOUS')
                for drain in ('deposition_runoff', 'melt_runoff'):
                    phase = cell[drain]
                    self.assertEqual(phase['status'], 'EVIDENCED')
                    self.assertTrue(phase['signed'])
                    self.assertEqual(phase['signature_basis'], 'CONTINUOUS_CELL_EVIDENCE')
        second = self.phases(review, 2)
        for side in SIDES:
            self.assertEqual(second[side]['deposition_runoff']['recorded_kg'], '0')
            self.assertEqual(second[side]['melt_runoff']['recorded_kg'], '5')
            self.assertEqual(second[side]['melt_runoff']['model_kg'], '5')
        self.assertEqual(len(review['handover']['signed']), 8)
        self.assertEqual(review['handover']['model_only'], [])
        self.assertEqual(review['handover']['conflicts'], [])

    def test_missing_entries_keep_b_citable_and_a_model_only(self):
        path = self.copy('missing')
        self.edit(path, [
            "DELETE FROM melt_entries WHERE scene_id='s' AND event_id='t2' AND entity_id='A'",
            "DELETE FROM runoff_entries WHERE scene_id='s' AND event_id='t2' AND entity_id='A'",
        ])
        result = self.cli(path, status=2)
        self.assertEqual((result['code'], result['entity'], result['sequence']),
                         ('AUDIT_MISMATCH', 'runoff_entries', 5))
        review = result['drainage_review']
        second = self.phases(review, 2)
        self.assertEqual(second['B']['deposition_runoff']['status'], 'EVIDENCED')
        self.assertEqual(second['B']['melt_runoff']['status'], 'EVIDENCED')
        self.assertEqual(second['B']['melt_runoff']['recorded_kg'], '5')
        self.assertTrue(second['B']['melt_runoff']['signed'])
        self.assertEqual(second['A']['deposition_runoff']['status'], 'MODEL_ONLY')
        self.assertEqual(second['A']['melt_runoff']['status'], 'MODEL_ONLY')
        self.assertEqual(second['A']['melt_runoff']['model_kg'], '5')
        self.assertFalse(second['A']['melt_runoff']['signed'])
        self.assertIsNone(second['A']['melt_runoff']['recorded_kg'])
        signed = self.handover(review)
        self.assertIn(('s', 'B', 2, 'melt_runoff', '5', 'CONTINUOUS_CELL_EVIDENCE'), signed)
        self.assertNotIn(('s', 'A', 2, 'melt_runoff', '5', 'CONTINUOUS_CELL_EVIDENCE'), signed)
        self.assertEqual(review['scenes']['s']['ticks']['2']['status'], 'UNVERIFIED')
        self.assertEqual(review['scenes']['s']['ticks']['2']['signed_kg'], '5')
        self.assertEqual(review['scenes']['s']['ticks']['2']['model_kg'], '10')
        self.assertEqual(review['scenes']['s']['ticks']['2']['whole_tick_certified'], False)
        model_rows = [(row['cell'], row['drain'], row['kg'], row['basis'])
                      for row in review['handover']['model_only']]
        self.assertIn(('A', 'melt_runoff', '5', 'REPLAY_RECOMPUTATION'), model_rows)
        self.assertNotIn(('A', 'melt_runoff', '5', 'CONTINUOUS_CELL_EVIDENCE'), model_rows)

    def test_split_amount_is_conflict_even_when_tick_total_matches(self):
        path = self.copy('split')
        row = "SELECT data FROM runoff_entries WHERE scene_id='s' AND event_id='t2' AND entity_id='A'"
        with closing(sqlite3.connect(path)) as db:
            stored = db.execute(row).fetchone()[0]
        self.assertEqual(json.loads(stored), dict(deposition_kg='0', melt_kg='5'))
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE runoff_entries SET data=? WHERE scene_id='s' AND event_id='t2' "
                       "AND entity_id='A'",
                       (self.rewrite(stored, lambda d: d.update(deposition_kg='1', melt_kg='4')),))
        result = self.cli(path, status=2)
        self.assertEqual((result['code'], result['entity'], result['sequence']),
                         ('AUDIT_MISMATCH', 'runoff_entries', 5))
        review = result['drainage_review']
        second = self.phases(review, 2)
        a = second['A']
        self.assertEqual(a['deposition_runoff']['status'], 'CONFLICT')
        self.assertEqual(a['deposition_runoff']['recorded_kg'], '1')
        self.assertEqual(a['melt_runoff']['status'], 'CONFLICT')
        self.assertEqual(a['melt_runoff']['recorded_kg'], '4')
        self.assertIn('RUNOFF_ENTRY_DISAGREES', a['melt_runoff']['reasons'])
        self.assertFalse(a['deposition_runoff']['signed'])
        self.assertFalse(a['melt_runoff']['signed'])
        self.assertFalse(a['signable'])
        b = second['B']
        self.assertTrue(b['melt_runoff']['signed'])
        self.assertEqual(b['melt_runoff']['recorded_kg'], '5')
        signed = self.handover(review)
        self.assertIn(('s', 'B', 2, 'melt_runoff', '5', 'CONTINUOUS_CELL_EVIDENCE'), signed)
        self.assertNotIn(('s', 'A', 2, 'melt_runoff', '4', 'CONTINUOUS_CELL_EVIDENCE'), signed)
        self.assertEqual(review['scenes']['s']['ticks']['2']['status'], 'CONFLICT')
        self.assertEqual(review['scenes']['s']['ticks']['2']['signed_kg'], '5')
        self.assertEqual(review['scenes']['s']['ticks']['2']['model_kg'], '10')
        self.assertEqual(review['scenes']['s']['ticks']['2']['whole_tick_certified'], False)
        self.assertEqual(len(review['handover']['conflicts']), 2)
        self.assertEqual([row['drain'] for row in review['handover']['conflicts']],
                         ['deposition_runoff', 'melt_runoff'])

    def test_cross_tick_break_blames_only_the_changed_cell(self):
        path = self.copy('cross')
        with closing(connect(path)) as db:
            self.run_event(db, 'job tick', 't3', 5, controls(4), 3)
        row = "SELECT data FROM melt_entries WHERE scene_id='s' AND event_id='t3' AND entity_id='A'"
        with closing(sqlite3.connect(path)) as db:
            stored = db.execute(row).fetchone()[0]
        before = json.loads(stored)['before']
        self.assertEqual(before['volume_m3'], '3/50')
        self.assertEqual(before['solid_kg'], '12')
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE melt_entries SET data=? WHERE scene_id='s' AND event_id='t3' "
                       "AND entity_id='A'",
                       (self.rewrite(stored, lambda d: d['before'].update(volume_m3='3/25')),))
        result = self.cli(path, status=2)
        self.assertEqual((result['code'], result['entity'], result['sequence']),
                         ('AUDIT_MISMATCH', 'melt_entries', 6))
        review = result['drainage_review']
        third = self.phases(review, 3)
        self.assertEqual(third['A']['continuity']['status'], 'BROKEN')
        self.assertEqual(third['A']['continuity']['reason'], 'CELL_CHAIN_BREAK')
        self.assertEqual(third['A']['continuity']['fields'], ['volume_m3'])
        self.assertEqual(review['scenes']['s']['cells']['A']['chain'], 'BROKEN')
        self.assertFalse(third['A']['signable'])
        for drain in ('deposition_runoff', 'melt_runoff'):
            self.assertEqual(third['A'][drain]['status'], 'CONFLICT')
            self.assertIn('CELL_CHAIN_BREAK', third['A'][drain]['reasons'])
            self.assertFalse(third['A'][drain]['signed'])
        self.assertEqual(third['B']['continuity']['status'], 'CONTINUOUS')
        self.assertTrue(third['B']['melt_runoff']['signed'])
        self.assertEqual(third['B']['melt_runoff']['recorded_kg'], '5')
        second = self.phases(review, 2)
        self.assertTrue(second['A']['melt_runoff']['signed'])
        self.assertTrue(second['B']['melt_runoff']['signed'])
        signed = self.handover(review)
        self.assertIn(('s', 'A', 2, 'melt_runoff', '5', 'CONTINUOUS_CELL_EVIDENCE'), signed)
        self.assertIn(('s', 'B', 3, 'melt_runoff', '5', 'CONTINUOUS_CELL_EVIDENCE'), signed)
        self.assertNotIn(('s', 'A', 3, 'melt_runoff', '5', 'CONTINUOUS_CELL_EVIDENCE'), signed)
        self.assertEqual(review['scenes']['s']['ticks']['3']['status'], 'CONFLICT')
        self.assertEqual(review['scenes']['s']['ticks']['3']['signed_kg'], '5')

    def test_legal_pack_bridges_ticks_without_faking_a_break(self):
        path = self.copy('packed')
        with closing(connect(path)) as db:
            self.run_event(db, 'job tick', 't3', 5, controls(4), 3)
            # New snow raises V above M/200, so a fresh pack is legal again.
            self.run_event(db, 'job start', 'start2', 6,
                           dict(job_id='j2', target_kg=40, guns=['B']))
            self.run_event(db, 'job tick', 't4', 7, controls(-4, aq=0, bq=4), 4)
            self.run_event(db, 'slope pack', 'pack2', 8, dict(cells=['B']))
            self.run_event(db, 'job tick', 't5', 9, controls(4), 5)
        result = self.cli(path)
        self.assertEqual(result['code'], 'OK')
        review = result['drainage_review']
        for tick in (1, 2, 3, 4, 5):
            self.assertEqual(review['scenes']['s']['ticks'][str(tick)]['status'], 'VERIFIED',
                             tick)
        for side in SIDES:
            cell = review['scenes']['s']['cells'][side]
            self.assertEqual(cell['chain'], 'CONTINUOUS')
        for side, count in (('A', 1), ('B', 2)):
            pack = [row for row in review['scenes']['s']['cells'][side]['transitions']
                    if row['kind'] == 'pack']
            self.assertEqual(len(pack), count, side)
            for row in pack:
                self.assertEqual(row['status'], 'CONTINUOUS', row)
                self.assertEqual(row['errors'], [])
        # A legal pack changes volume but preserves mass; the audit must not
        # turn that transition into a broken chain.
        third = self.phases(review, 3)['B']
        self.assertEqual(third['continuity']['status'], 'CONTINUOUS')
        self.assertTrue(third['melt_runoff']['signed'])
        self.assertEqual(third['melt_runoff']['recorded_kg'], '5')

    def test_restoring_the_entry_returns_the_full_healthy_result(self):
        path = self.copy('restored')
        with closing(connect(path)) as db:
            self.run_event(db, 'job tick', 't3', 5, controls(4), 3)
        row = "SELECT data FROM melt_entries WHERE scene_id='s' AND event_id='t3' AND entity_id='A'"
        with closing(sqlite3.connect(path)) as db:
            stored = db.execute(row).fetchone()[0]
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE melt_entries SET data=? WHERE scene_id='s' AND event_id='t3' "
                       "AND entity_id='A'",
                       (self.rewrite(stored, lambda d: d['before'].update(volume_m3='3/25')),))
        self.assertEqual(self.cli(path, status=2)['code'], 'AUDIT_MISMATCH')
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE melt_entries SET data=? WHERE scene_id='s' AND event_id='t3' "
                       "AND entity_id='A'", (stored,))
        result = self.cli(path)
        self.assertEqual(result['code'], 'OK')
        self.assertEqual(result['replayed_events'], 6)
        review = result['drainage_review']
        self.assertEqual(review['handover']['conflicts'], [])
        self.assertEqual(review['handover']['model_only'], [])
        self.assertEqual([side for side in SIDES
                          if review['scenes']['s']['cells'][side]['chain'] == 'CONTINUOUS'],
                         list(SIDES))
        for tick in (1, 2, 3):
            self.assertEqual(review['scenes']['s']['ticks'][str(tick)]['status'], 'VERIFIED')

    def test_malformed_entry_is_reported_without_crashing(self):
        path = self.copy('malformed')
        self.edit(path, [
            "UPDATE runoff_entries SET data='{}' WHERE scene_id='s' AND event_id='t2' "
            "AND entity_id='A'",
        ])
        result = self.cli(path, status=2)
        self.assertEqual(result['code'], 'AUDIT_MISMATCH')
        review = result['drainage_review']
        second = self.phases(review, 2)
        self.assertEqual(second['A']['melt_runoff']['status'], 'CONFLICT')
        self.assertIn('MALFORMED_RUNOFF_ENTRY', second['A']['melt_runoff']['reasons'])
        self.assertTrue(second['B']['melt_runoff']['signed'])

    def test_audit_never_writes_back_to_the_copy(self):
        path = self.copy('immutable')
        before = self.digest(path)
        result = self.cli(path)
        self.assertEqual(result['code'], 'OK')
        self.assertEqual(self.digest(path), before)
        # The damaged copy must be left exactly as the auditor found it: the
        # read-only snapshot means the audit never fills in the missing entries.
        damaged = self.copy('immutable-damaged')
        self.edit(damaged, [
            "DELETE FROM melt_entries WHERE scene_id='s' AND event_id='t2' AND entity_id='A'",
            "DELETE FROM runoff_entries WHERE scene_id='s' AND event_id='t2' AND entity_id='A'",
        ])
        damaged_before = self.digest(damaged)
        self.assertEqual(self.cli(damaged, status=2)['code'], 'AUDIT_MISMATCH')
        self.assertEqual(self.digest(damaged), damaged_before)
        with closing(sqlite3.connect(damaged)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM melt_entries WHERE scene_id='s' "
                                        "AND event_id='t2'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM runoff_entries WHERE scene_id='s' "
                                        "AND event_id='t2'").fetchone()[0], 1)

    @staticmethod
    def digest(path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()


if __name__ == '__main__':
    unittest.main()
