import hashlib
import json
from collections import defaultdict
from contextlib import closing
from fractions import Fraction as F
from tempfile import TemporaryDirectory
from pathlib import Path

from .store import FACT_TABLES, PROJECTION_TABLES, connect, execute, initialize
from .values import dumps

# 缺账交班采用的默认签法：只签有连续雪格实绩支撑的逐格分段量。
# 不用“期初/期末存水存雪之差”去补造缺失的排水分录；重放只作模型对照。
DRAINAGE_POLICY = 'CONTINUOUS_CELL_EVIDENCE'
DRAINAGE_POLICY_NOTE = (
    'Only drainage quantities backed by retained per-cell entries whose state '
    'chain is continuous across ticks are signable. Replay results are model '
    'comparisons, not evidence. Ledger differences are never used to replace '
    'missing drainage entries.'
)
STATE_FIELDS = ('area_m2', 'solid_kg', 'liquid_kg', 'volume_m3')
DRAINS = ('deposition_runoff', 'melt_runoff')


def mass(row):
    return F(row['solid_kg']) + F(row['liquid_kg'])


def difference(entity, sequence, expected, actual, **identity):
    return dict(code='AUDIT_MISMATCH', entity=entity, sequence=sequence,
                difference=dict(expected=expected, actual=actual), **identity)


def _state(row):
    """The stored state needed to connect a cell from one settlement to the next.

    Derived metrics (thickness, moisture, packed) are not identities of the
    stored cell; they are recomputed from these four fields.
    """
    try:
        return {key: F(row[key]) for key in STATE_FIELDS}
    except (KeyError, TypeError, ValueError):
        return None


def _state_json(state):
    return None if state is None else {key: str(value) for key, value in state.items()}


def _state_difference(expected, actual):
    if expected is None or actual is None:
        return None
    fields = [key for key in STATE_FIELDS if expected[key] != actual[key]]
    if not fields:
        return None
    return dict(fields=fields, expected=_state_json(expected), actual=_state_json(actual))


def _continuity(before, after, reason=None):
    if before is None:
        return dict(status='UNKNOWN', reason=reason or 'NO_PRIOR_STATE',
                    expected=None, actual=_state_json(after))
    if after is None:
        return dict(status='BROKEN', reason=reason or 'MISSING_CELL_STATE',
                    expected=_state_json(before), actual=None, fields=list(STATE_FIELDS))
    change = _state_difference(before, after)
    if change:
        return dict(status='BROKEN', reason=reason or 'CELL_CHAIN_BREAK',
                    expected=change['expected'], actual=change['actual'],
                    fields=change['fields'])
    return dict(status='CONTINUOUS', reason=None, expected=_state_json(before),
                actual=_state_json(after), fields=[])


def _fact_index(db, table, scene):
    result = defaultdict(dict)
    for row in db.execute(f'SELECT event_id,entity_id,tick,data FROM {table} WHERE scene_id=?',
                          (scene,)):
        try:
            data = json.loads(row['data'])
        except (TypeError, ValueError):
            data = None
        result[row['event_id']][row['entity_id']] = dict(tick=row['tick'], data=data)
    return result


def _phase(recorded, model, status, reasons, evidence):
    return dict(recorded_kg=None if recorded is None else str(recorded),
                model_kg=None if model is None else str(model),
                status=status, reasons=list(reasons), evidence=evidence,
                signed=False, signature_basis=None)


def _internal_errors(melt):
    """Check the two settlements and the state between them, within one tick."""
    before = _state(melt.get('before') or {})
    deposited = _state(melt.get('deposited') or {})
    after = _state(melt.get('after') or {})
    if before is None or deposited is None or after is None:
        return ['MALFORMED_CELL_STATE']
    try:
        incoming_solid = F(melt['incoming_solid_kg'])
        incoming_liquid = F(melt['incoming_liquid_kg'])
        deposition_runoff = F(melt['deposition_runoff_kg'])
        melt = dict(melt)
        melt_runoff = F(melt['melt_runoff_kg'])
        melted = F(melt['melt_kg'])
        temperature = F(melt['T'])
    except (KeyError, TypeError, ValueError):
        return ['MALFORMED_MELT_ENTRY']
    errors = []
    # 沉积结算：先加本拍固液，再按 M/4 保留液体结算沉积排液。deposited
    # 是这一步结算后的状态，也是随后融雪结算的起点。
    total_liquid = before['liquid_kg'] + incoming_liquid
    total_solid = before['solid_kg'] + incoming_solid
    expected_runoff = max(F(0), total_liquid - total_solid / 4)
    if (deposited['area_m2'] != before['area_m2']
            or deposited['solid_kg'] != total_solid
            or deposited['liquid_kg'] != total_liquid - expected_runoff
            or deposited['volume_m3'] != before['volume_m3'] + incoming_solid / 100):
        errors.append('DEPOSITION_ARITHMETIC')
    if deposition_runoff != expected_runoff:
        errors.append('DEPOSITION_RUNOFF_RULE')
    if mass(deposited) + deposition_runoff != mass(before) + incoming_solid + incoming_liquid:
        errors.append('DEPOSITION_BALANCE')
    expected_melt = min(deposited['solid_kg'], max(temperature, F(0)))
    if melted != expected_melt:
        errors.append('MELT_RULE')
    remaining_solid = deposited['solid_kg'] - melted
    remaining_liquid = deposited['liquid_kg'] + melted
    expected_melt_runoff = max(F(0), remaining_liquid - remaining_solid / 4)
    if (after['area_m2'] != before['area_m2']
            or after['solid_kg'] != remaining_solid
            or after['liquid_kg'] != remaining_liquid - expected_melt_runoff):
        errors.append('MELT_ARITHMETIC')
    if melt_runoff != expected_melt_runoff:
        errors.append('MELT_RUNOFF_RULE')
    if deposited['solid_kg']:
        expected_volume = deposited['volume_m3'] * remaining_solid / deposited['solid_kg']
    else:
        expected_volume = deposited['volume_m3']
    if after['volume_m3'] != expected_volume:
        errors.append('MELT_VOLUME')
    if mass(deposited) != mass(after) + melt_runoff:
        errors.append('MELT_BALANCE')
    return errors


def _pack_errors(receipt):
    before = _state(receipt.get('before') or {})
    after = _state(receipt.get('after') or {})
    if before is None or after is None:
        return ['MALFORMED_PACK_RECEIPT']
    errors = []
    if not (before['solid_kg'] > 0 and before['volume_m3'] > before['solid_kg'] / 200):
        errors.append('PACK_RULE')
    if (after['area_m2'] != before['area_m2']
            or after['solid_kg'] != before['solid_kg']
            or after['liquid_kg'] != before['liquid_kg']
            or after['volume_m3'] != after['solid_kg'] / 200):
        errors.append('PACK_ARITHMETIC')
    if mass(before) != mass(after):
        errors.append('PACK_BALANCE')
    return errors


def _drainage_phase(drain, runoff, melt, model_runoff, model_melt, continuity,
                    internal, replayed, evidence):
    """Classify one of the two settlements of a tick for one cell.

    EVIDENCED      retained original entries support the amount.
    MODEL_ONLY     no retained entry; only the replay/model supplies the amount.
    CONFLICT       retained entries disagree with each other, with the
                   continuous cell state, or the replay disagrees with the
                   retained record.
    """
    try:
        runoff_value = (F(runoff['deposition_kg' if drain == 'deposition_runoff' else 'melt_kg'])
                        if runoff is not None else None)
    except (KeyError, TypeError, ValueError):
        runoff_value = None
        internal = [*internal, 'MALFORMED_RUNOFF_ENTRY']
    try:
        melt_value = (F(melt['deposition_runoff_kg' if drain == 'deposition_runoff'
                        else 'melt_runoff_kg']) if melt is not None else None)
    except (KeyError, TypeError, ValueError):
        melt_value = None
        internal = [*internal, 'MALFORMED_MELT_ENTRY']
    try:
        if model_runoff is not None:
            model_value = F(model_runoff['deposition_kg' if drain == 'deposition_runoff'
                            else 'melt_kg'])
        elif model_melt is not None:
            model_value = F(model_melt['deposition_runoff_kg' if drain == 'deposition_runoff'
                            else 'melt_runoff_kg'])
        else:
            model_value = None
    except (KeyError, TypeError, ValueError):
        model_value = None

    reasons = []
    recorded = runoff_value if runoff_value is not None else melt_value
    if melt is not None:
        reasons.extend(internal)
        if continuity['status'] != 'CONTINUOUS':
            reasons.append('CELL_CHAIN_BREAK')
    if runoff_value is not None and melt_value is not None and runoff_value != melt_value:
        reasons.append('RUNOFF_ENTRY_DISAGREES')
    if replayed:
        reasons.append('REPLAY_DISAGREES')
    if recorded is not None and model_value is not None and recorded != model_value \
            and continuity['status'] == 'CONTINUOUS' and 'REPLAY_DISAGREES' not in reasons:
        reasons.append('RETAINED_DISAGREES_WITH_STATE')
    reasons = sorted(set(reasons))
    if reasons:
        status = 'CONFLICT'
    elif recorded is None:
        status = 'MODEL_ONLY'
    else:
        status = 'EVIDENCED'
    phase = _phase(recorded, model_value, status, reasons, evidence)
    phase['signed'] = (status == 'EVIDENCED' and continuity['status'] == 'CONTINUOUS'
                       and recorded is not None)
    if phase['signed']:
        phase['signature_basis'] = 'CONTINUOUS_CELL_EVIDENCE'
    return phase


def _review_scene(source, replay, scene):
    row = source.execute('SELECT configuration FROM scenes WHERE scene_id=?', (scene,)).fetchone()
    if row is None:
        return dict(cells={}, ticks={}, signed=[], model_only=[], conflicts=[])
    configuration = json.loads(row['configuration'])
    areas = configuration.get('areas') or {}
    source_facts = {table: _fact_index(source, table, scene) for table in
                    ('melt_entries', 'runoff_entries', 'pack_receipts')}
    replay_facts = {table: _fact_index(replay, table, scene) for table in
                    ('melt_entries', 'runoff_entries')}
    events = list(source.execute('SELECT sequence,request_id,action FROM events '
                                 'WHERE scene_id=? AND accepted=1 ORDER BY sequence', (scene,)))
    step_ticks = {step['event_id']: step['tick'] for step in source.execute(
        'SELECT event_id,tick FROM steps WHERE scene_id=?', (scene,))}

    cells = {}
    for side, area in areas.items():
        initial = dict(area_m2=F(area), solid_kg=F(0), liquid_kg=F(0), volume_m3=F(0))
        cells[side] = dict(known=initial, chain=True, last=None, transitions=[], ticks=[])

    signed, model_only, conflicts = [], [], []
    ticks = {}
    for event in events:
        event_id, action = event['request_id'], event['action']
        if action == 'slope pack':
            for side, receipt in sorted(source_facts['pack_receipts'].get(event_id, {}).items()):
                if side not in cells:
                    continue
                before = _state(receipt['data'].get('before') or {})
                after = _state(receipt['data'].get('after') or {})
                continuity = _continuity(cells[side]['known'], before)
                errors = _pack_errors(receipt['data'])
                if continuity['status'] != 'CONTINUOUS' or errors:
                    cells[side]['chain'] = False
                    status = 'BROKEN'
                else:
                    status = 'CONTINUOUS'
                cells[side]['transitions'].append(dict(
                    event_id=event_id, tick=receipt['tick'],
                    kind='pack', status=status, continuity=continuity, errors=errors))
                cells[side]['known'] = after
                cells[side]['last'] = dict(event_id=event_id, tick=receipt['tick'])
        if event_id not in step_ticks:
            continue
        tick = step_ticks[event_id]
        tick_cells = {}
        for side, info in cells.items():
            before = None
            after = None
            melt = source_facts['melt_entries'].get(event_id, {}).get(side)
            runoff = source_facts['runoff_entries'].get(event_id, {}).get(side)
            model_melt = replay_facts['melt_entries'].get(event_id, {}).get(side)
            model_runoff = replay_facts['runoff_entries'].get(event_id, {}).get(side)
            # 仅当本格留存分录自身完整时才拿重放作对照；分录缺失/被改时，
            # 重放只供模型重算，既不算新增实绩，也不反过来指控其它格。
            replayed = (melt is not None and isinstance(melt['data'], dict)
                        and runoff is not None and isinstance(runoff['data'], dict)
                        and all(key in melt['data'] for key in ('deposition_runoff_kg',
                                                                 'melt_runoff_kg'))
                        and all(key in runoff['data'] for key in ('deposition_kg', 'melt_kg'))
                        and (melt['data'] != (model_melt or {}).get('data')
                             or runoff['data'] != (model_runoff or {}).get('data')))
            if melt is not None and isinstance(melt['data'], dict):
                data = melt['data']
                after = _state(data.get('after') or {})
                # 同一拍的融化前状态是内部事实；拍间衔接还要看上一次结算
                # 的拍末状态（含合法压实后的状态）。
                continuity = _continuity(info['known'], _state(data.get('before') or {}))
                if continuity['status'] != 'CONTINUOUS':
                    info['chain'] = False
                internal = _internal_errors(data)
            else:
                runtime = 'MALFORMED_MELT_ENTRY' if melt is not None else 'MISSING_CELL_STATE'
                continuity = _continuity(info['known'], None, runtime)
                info['chain'] = False
                internal = [runtime] if melt is not None else []
            if info['chain'] is False and continuity['status'] == 'CONTINUOUS':
                continuity = dict(continuity, status='BROKEN', reason='PRIOR_CHAIN_BREAK')
            evidence = {}
            for drain in DRAINS:
                key = 'deposition_kg' if drain == 'deposition_runoff' else 'melt_kg'
                key_melt = ('deposition_runoff_kg' if drain == 'deposition_runoff'
                            else 'melt_runoff_kg')
                items = []
                for table, row, field in (('runoff_entries', runoff, key),
                                          ('melt_entries', melt, key_melt)):
                    try:
                        value = str(F(row['data'][field]))
                    except (KeyError, TypeError, ValueError):
                        continue
                    items.append(dict(table=table, event_id=event_id, kg=value))
                evidence[drain] = items
            melt_data = melt['data'] if melt is not None else None
            model_runoff_data = model_runoff['data'] if model_runoff is not None else None
            model_melt_data = model_melt['data'] if model_melt is not None else None
            entry = dict(
                tick=tick, event_id=event_id, replayed=replayed,
                continuity=dict(continuity, chain='CONTINUOUS' if info['chain'] else 'BROKEN'),
                deposition_runoff=_drainage_phase(
                    'deposition_runoff', runoff and runoff['data'], melt_data,
                    model_runoff_data, model_melt_data,
                    continuity, internal, replayed, evidence['deposition_runoff']),
                melt_runoff=_drainage_phase(
                    'melt_runoff', runoff and runoff['data'], melt_data,
                    model_runoff_data, model_melt_data,
                    continuity, internal, replayed, evidence['melt_runoff']),
            )
            entry['signable'] = entry['deposition_runoff']['signed'] and entry['melt_runoff']['signed']
            info['ticks'].append(entry)
            info['known'] = after
            info['last'] = dict(event_id=event_id, tick=tick)
            tick_cells[side] = entry
            for drain in DRAINS:
                phase = entry[drain]
                citation = dict(scene_id=scene, cell=side, tick=tick, event_id=event_id,
                                drain=drain, kg=phase['recorded_kg'])
                if phase['signed']:
                    citation['basis'] = phase['signature_basis']
                    signed.append(citation)
                elif phase['status'] == 'MODEL_ONLY':
                    model_only.append(dict(scene_id=scene, cell=side, tick=tick,
                                           event_id=event_id, drain=drain,
                                           kg=phase['model_kg'], basis='REPLAY_RECOMPUTATION'))
                elif phase['status'] == 'CONFLICT':
                    conflicts.append(dict(scene_id=scene, cell=side, tick=tick,
                                          event_id=event_id, drain=drain,
                                          recorded_kg=phase['recorded_kg'],
                                          model_kg=phase['model_kg'],
                                          reasons=phase['reasons']))
        all_phases = [entry[drain] for entry in tick_cells.values() for drain in DRAINS]
        signed_kg = sum((F(entry[drain]['recorded_kg']) for entry in tick_cells.values()
                         for drain in DRAINS if entry[drain]['signed']), F(0))
        model_kg = sum((F(phase['model_kg']) for phase in all_phases if phase['model_kg'] is not None), F(0))
        recorded_kg = sum((F(phase['recorded_kg']) for phase in all_phases
                           if phase['recorded_kg'] is not None), F(0))
        unsigned_model_kg = sum((F(phase['model_kg']) for phase in all_phases
                                 if phase['model_kg'] is not None and not phase['signed']), F(0))
        verified = bool(tick_cells) and all(entry['signable'] for entry in tick_cells.values())
        conflicted = any(phase['status'] == 'CONFLICT' for phase in all_phases)
        if not tick_cells:
            status = 'NO_CELLS'
        else:
            status = 'VERIFIED' if verified else ('CONFLICT' if conflicted else 'UNVERIFIED')
        ticks[str(tick)] = dict(
            tick=tick, event_id=event_id, cells=tick_cells,
            signed_kg=str(signed_kg), model_kg=str(model_kg), recorded_kg=str(recorded_kg),
            unsigned_model_kg=str(unsigned_model_kg), verified=verified,
            whole_tick_certified=verified, status=status,
        )

    cell_output = {}
    for side, info in cells.items():
        cell_output[side] = dict(
            area_m2=str(F(areas[side])), ticks=info['ticks'],
            transitions=info['transitions'], chain='CONTINUOUS' if info['chain'] else 'BROKEN',
            signed=[row for row in signed if row['cell'] == side],
        )
    # 分段量进入签字清单时保留“哪一次排液”有据可查；整拍只有在两格两段
    # 都连续且有留存证据时才核定为 VERIFIED。
    return dict(cells=cell_output, ticks=ticks, signed=signed,
                model_only=model_only, conflicts=conflicts)


def drainage_review(source, replay, scenes):
    reviews = {scene: _review_scene(source, replay, scene) for scene in scenes}
    handover = dict(policy=DRAINAGE_POLICY, policy_note=DRAINAGE_POLICY_NOTE,
                    signed=[], model_only=[], conflicts=[])
    for review in reviews.values():
        for key in ('signed', 'model_only', 'conflicts'):
            handover[key].extend(review[key])
    return dict(policy=DRAINAGE_POLICY, policy_note=DRAINAGE_POLICY_NOTE,
                handover=handover, scenes=reviews)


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
    mismatches = []

    def equal(entity, expected, actual):
        if expected != actual:
            mismatches.append(difference(entity, sequence, expected, actual, scene_id=scene))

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
            try:
                first, second = F(drains[side]['deposition_kg']), F(drains[side]['melt_kg'])
            except (KeyError, TypeError, ValueError):
                equal('runoff_entry_readable', side, None)
                continue
            equal('deposition_balance', mass(melt['before'])+solid+liquid, mass(melt['deposited'])+first)
            equal('melt_balance', mass(melt['deposited']), mass(melt['after'])+second)
            runoff += first+second
    remaining = F(pool['remaining_L']) if pool else F(0)
    equal('reservoir_closing', prior_pool, remaining)
    stored = 0
    for row in db.execute('SELECT data FROM slope_cells WHERE scene_id=?', (scene,)):
        try:
            stored += mass(json.loads(row['data']))
        except (KeyError, TypeError, ValueError):
            equal('cell_state_readable', True, False)
    equal('full_mass_balance', opening+external, remaining+stored+exported+runoff)
    return dict(initial_kg=opening, external_kg=external, pool_kg=remaining, cells_kg=stored,
                outlets_and_offsite_kg=exported, runoff_kg=runoff), mismatches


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
        # 排水分录的核对只读原库留存证据，replay 仅作模型对照。
        scenes = [row['scene_id'] for row in source.execute('SELECT scene_id FROM scenes ORDER BY scene_id')]
        review = drainage_review(source, replay, scenes)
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
        balances = {}
        for row in source.execute('SELECT scene_id FROM scenes ORDER BY scene_id'):
            balances[row['scene_id']], ledger_mismatches = ledger(source, row['scene_id'])
            mismatches.extend(ledger_mismatches)
        if mismatches:
            first = min(mismatches, key=lambda row: row['sequence'] or 0)
            first['drainage_review'] = review
            return first
        return dict(code='OK', replayed_events=len(order), balances=balances,
                    drainage_review=review)
