import hashlib
import json
from collections import defaultdict
from contextlib import closing
from fractions import Fraction as F
from tempfile import TemporaryDirectory
from pathlib import Path

from .store import FACT_TABLES, PROJECTION_TABLES, connect, execute, initialize
from .values import dumps


def mass(row):
    return F(row['solid_kg']) + F(row['liquid_kg'])


def difference(entity, sequence, expected, actual, **identity):
    return dict(code='AUDIT_MISMATCH', entity=entity, sequence=sequence,
                difference=dict(expected=expected, actual=actual), **identity)


class LedgerMismatch(Exception):
    def __init__(self, result):
        self.result = result


def ledger(db, scene):
    opening = F(0)
    external = F(0)
    exported = F(0)
    runoff = F(0)
    pool = db.execute('SELECT data FROM reservoirs WHERE scene_id=?', (scene,)).fetchone()
    if pool:
        pool = json.loads(pool['data'])
        opening = F(pool['initial_L'])
    prior_pool = opening
    sequence = None

    def equal(entity, expected, actual):
        if expected != actual:
            raise LedgerMismatch(difference(entity, sequence, expected, actual, scene_id=scene))

    steps = db.execute('''SELECT s.event_id,e.sequence FROM steps s JOIN events e
        ON e.scene_id=s.scene_id AND e.request_id=s.event_id WHERE s.scene_id=? ORDER BY s.tick''', (scene,))
    for step in steps:
        sequence = step['sequence']
        def facts(table):
            return {row['entity_id']: json.loads(row['data']) for row in db.execute(
                f'SELECT entity_id,data FROM {table} WHERE scene_id=? AND event_id=?',
                (scene, step['event_id']))}

        water = facts('water_steps').get('-')
        shots = facts('shot_steps')
        if water:
            released = F(water['out_L'])
            equal('reservoir_start', prior_pool, F(water['before_L']))
            equal('reservoir_delta', released, prior_pool-F(water['after_L']))
            prior_pool = F(water['after_L'])
            equal('branch_release', released, sum(F(b['water_L']) for b in water['branches'].values()))
            if water['outlet'] is None:
                for side, branch in water['branches'].items():
                    equal('gun_receipt', F(branch['water_L']), F(shots[side]['water_kg']))
            else:
                exported += released
        deposits = facts('deposition_entries')
        by_cell = defaultdict(lambda: [F(0), F(0)])
        by_source = defaultdict(lambda: [F(0), F(0)])
        for entry in deposits.values():
            solid, liquid = F(entry['solid_kg']), F(entry['liquid_kg'])
            by_source[entry['source']][0] += solid
            by_source[entry['source']][1] += liquid
            if entry['destination'] == 'offsite':
                exported += solid+liquid
            else:
                by_cell[entry['destination']][0] += solid
                by_cell[entry['destination']][1] += liquid
        for side, shot in shots.items():
            given = F(shot['water_kg'])
            equal('shot_balance', given, mass(shot))
            if shot['outlet'] is not None:
                external += given
                exported += mass(shot)
            else:
                equal('shot_deposition', [F(shot['solid_kg']), F(shot['liquid_kg'])], by_source[side])
        inputs = facts('external_deposits').get('-')
        if inputs:
            external += sum(mass(row) for row in inputs.values())
            for side, row in inputs.items():
                equal('external_deposition', [F(row['solid_kg']), F(row['liquid_kg'])], by_cell[side])
        drains = facts('runoff_entries')
        for side, melt in facts('melt_entries').items():
            solid, liquid = by_cell[side]
            equal('cell_deposition', [solid, liquid],
                  [F(melt['incoming_solid_kg']), F(melt['incoming_liquid_kg'])])
            first, second = F(drains[side]['deposition_kg']), F(drains[side]['melt_kg'])
            equal('deposition_balance', mass(melt['before'])+solid+liquid, mass(melt['deposited'])+first)
            equal('melt_balance', mass(melt['deposited']), mass(melt['after'])+second)
            runoff += first+second
    remaining = F(pool['remaining_L']) if pool else F(0)
    equal('reservoir_closing', prior_pool, remaining)
    gas_initial = gas_remaining = gas_used = F(0)
    cylinder_rows = db.execute('SELECT entity_id,data FROM cylinders WHERE scene_id=?', (scene,)).fetchall()
    if cylinder_rows:
        for row in cylinder_rows:
            cylinder = json.loads(row['data'])
            gas_initial += F(cylinder['initial_kg'])
            gas_remaining += F(cylinder['remaining_kg'])
        for row in db.execute('SELECT data FROM shot_steps WHERE scene_id=?', (scene,)):
            shot = json.loads(row['data'])
            gas_used += F(shot['air_kg'])
        equal('cylinder_gas', gas_initial - gas_remaining, gas_used)
    stored = sum((mass(json.loads(row['data'])) for row in db.execute(
        'SELECT data FROM slope_cells WHERE scene_id=?', (scene,))), F(0))
    equal('full_mass_balance', opening+external, remaining+stored+exported+runoff)
    return dict(initial_kg=opening, external_kg=external, pool_kg=remaining, cells_kg=stored,
                outlets_and_offsite_kg=exported, runoff_kg=runoff,
                gas_initial_kg=gas_initial, gas_remaining_kg=gas_remaining, gas_used_kg=gas_used)


def audit(path):
    with TemporaryDirectory() as temp, closing(connect(path, readonly=True)) as source, \
            closing(connect(str(Path(temp) / 'replay.sqlite'))) as replay:
        source.execute('BEGIN')
        initialize(replay)
        order = {}
        for event in source.execute('SELECT * FROM events WHERE accepted=1 ORDER BY sequence'):
            seq = event['sequence']
            request = json.loads(event['input'])
            key = (event['scene_id'], event['request_id'])
            order[key] = seq
            request_key = (request.get('scene_id'), request.get('request_id'))
            if key != request_key:
                return difference('events.identity', seq, list(request_key), list(key))
            fingerprint = hashlib.sha256(dumps([event['action'], request]).encode()).hexdigest()
            if fingerprint != event['fingerprint']:
                return difference('events.fingerprint', seq, fingerprint, event['fingerprint'])
            result = execute(replay, event['action'], request)
            if result != json.loads(event['receipt']) or result['code'] != 'OK':
                return difference('events.receipt', seq, result, json.loads(event['receipt']))
        mismatches = []
        for table in ('scenes', 'steps', *PROJECTION_TABLES, *FACT_TABLES):
            def indexed(db):
                columns = ('scene_id',) if table == 'scenes' else (
                    ('scene_id', 'tick') if table == 'steps' else
                    ('scene_id', 'event_id', 'entity_id') if table in FACT_TABLES else ('scene_id', 'entity_id'))
                return {tuple(row[c] for c in columns): dict(row) for row in db.execute(f'SELECT * FROM {table}')}
            actual, expected = indexed(source), indexed(replay)
            for key in sorted(actual.keys() | expected.keys()):
                a, e = actual.get(key), expected.get(key)
                if a != e:
                    provenance = e or a
                    sequence = order.get((key[0], provenance.get('event_id')))
                    if table == 'scenes':
                        sequence = max((num for (scene, _), num in order.items() if scene == key[0]), default=None)
                    mismatches.append(difference(table, sequence, e, a, key=list(key)))
        if mismatches:
            return min(mismatches, key=lambda row: row['sequence'] or 0)
        try:
            balances = {row['scene_id']: ledger(source, row['scene_id'])
                        for row in source.execute('SELECT scene_id FROM scenes ORDER BY scene_id')}
        except LedgerMismatch as error:
            return error.result
        return dict(code='OK', replayed_events=len(order), balances=balances)
