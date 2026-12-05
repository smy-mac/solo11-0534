import json
from fractions import Fraction as F
from . import gun, slope, water
from .values import SIDES, Rejected, fields, identity, integer, qty, require, selection, weather

OPEN = {'RUNNING', 'PAUSED'}


def active(ctx):
    return next((row for row in ctx.rows('snow_jobs').values() if row['state'] in OPEN), None)


def transition(ctx, job, target, reason, **basis):
    before = job.get('state')
    job['state'] = target
    job['remaining_kg'] = max(F(0), F(job['target_kg']) - F(job['landed_kg']))
    ctx.put('snow_jobs', job['job_id'], job)
    if before != target:
        ctx.fact('job_transitions', dict(job_id=job['job_id'], before=before, after=target,
                                         reason=reason, basis=basis, remaining_kg=job['remaining_kg']),
                 job['job_id'])
    return job


def start(ctx, data):
    fields(data, 'job_id', 'target_kg', 'guns')
    key = identity(data['job_id'])
    target = qty(data['target_kg'], 1, 10000)
    participants = selection(data['guns'], SIDES)
    require(key not in ctx.rows('snow_jobs'), 'DUPLICATE_JOB')
    require(active(ctx) is None, 'ACTIVE_JOB_EXISTS')
    return transition(ctx, dict(job_id=key, guns=participants, target_kg=target, landed_kg=F(0)),
                      'RUNNING', 'START')


def faults(ctx, job):
    return {side: row for side, row in ctx.rows('guns').items()
            if side in job['guns'] and row['state'] != 'READY'}


def resume(ctx, data):
    fields(data, 'job_id')
    row = ctx.get('snow_jobs', identity(data['job_id']))
    require(row['state'] == 'PAUSED', 'JOB_NOT_PAUSED')
    require(not faults(ctx, row), 'PARTICIPANT_FAULT')
    repairs = {key: value for key, value in ctx.rows('gun_incidents').items()
               if value['gun'] in row['guns'] and value['closed_event'] is not None}
    target = 'COMPLETE' if F(row['remaining_kg']) == 0 else 'RUNNING'
    return transition(ctx, row, target, 'RESUME', repairs=repairs)


def cancel(ctx, data):
    fields(data, 'job_id')
    row = ctx.get('snow_jobs', identity(data['job_id']))
    require(row['state'] in OPEN, 'JOB_NOT_OPEN')
    return transition(ctx, row, 'CANCELLED', 'CANCEL')


# ---------------------------------------------------------------------------
# Two-segment shared-cylinder supply orders (两段供气单)
#
# A supply order is an opt-in envelope bound to one RUNNING job in a joint
# scene.  Registration (``job order``) plans the opening beat and the locked
# closing guarantee from the current pool and the registered bottle mass.
# The opening and the closing are then settled through ordinary ``job tick``
# requests carrying ``order_id``; at most one extra supplement beat may be
# reported between them (optionally with ``min_landed_kg``).
#
# Rule selected for the workbench: *reserve the closing package first, credit
# every accepted supplement by its actual in-field landing*.  A supplement is
# admitted only when, after its own consumption, a closing plan for the
# pre-supplement deficit still exists (it may only spend slack outside the
# lock).  Once accepted, its real in-field solid offsets the deficit and the
# closing action is re-planned for the smaller remainder.  Snow routed
# off-site credits nothing.
# ---------------------------------------------------------------------------

def decimal_text(value):
    """Exact decimal string (at most six places) for a Fraction; the input
    grammar of ``values.qty`` only accepts JSON integers or decimal strings."""
    value = F(value)
    for digits in range(7):
        scaled = value * (10 ** digits)
        if scaled.denominator == 1:
            numerator = scaled.numerator
            if digits == 0:
                return str(numerator)
            sign = '-' if numerator < 0 else ''
            numerator = abs(numerator)
            text = f"{sign}{numerator // 10 ** digits}.{numerator % 10 ** digits:0{digits}d}"
            return text.rstrip('0').rstrip('.')
    return str(value)


def _caps_from_block(block, branches):
    caps = {}
    for side in SIDES:
        item = block['guns'][side] if 'guns' in block else block
        q_max = integer(item['q_max'], 0, 50)
        q_max = min(q_max, integer(branches[side]['rated_L_s'], 1, 50))
        caps[side] = dict(q_max=q_max, air_max=qty(item['air_kg_max'], 0, 100))
    return caps


def _solid_allocation(target, lower, upper, gas_ceiling, coefficient):
    """Minimum-total-solid allocation x_s with
    ``sum coefficient_s * x_s >= target`` and per-gun ice/gas bounds.

    Every kg of gun solid costs 1/5 kg of bottle gas, so greedy fill by
    descending in-field coefficient is the exact optimum for two guns.
    """
    x = {side: F(lower[side]) for side in SIDES}
    base = sum(coefficient[side] * x[side] for side in SIDES)
    need = F(target) - base
    if need <= 0:
        if all(x[side] <= gas_ceiling[side] for side in SIDES):
            return x
        return None
    order = sorted(SIDES, key=lambda side: (-coefficient[side], SIDES.index(side)))
    for side in order:
        if coefficient[side] <= 0:
            continue
        room = min(upper[side] - x[side], gas_ceiling[side] - x[side])
        if room <= 0:
            continue
        take = min(room, need / coefficient[side])
        x[side] += take
        need -= coefficient[side] * take
        if need <= 0:
            break
    if need > 0:
        return None
    for side in SIDES:
        if x[side] < lower[side] or x[side] > upper[side] + F(0) or x[side] > gas_ceiling[side]:
            return None
    return x


def plan_beat(ctx, pool_L, bottle_kg, atmosphere, caps, target):
    """Pure planning for one order beat.

    Enumerates integer request flows inside the caps, runs the shared
    water/head solver and the gun settlement formulas on copies only, and
    returns the cheapest feasible concrete controls (lower integer q and
    lower gas feed are allowed).  Nothing here writes accounts.

    When ``target`` is None the reported cap settings themselves are
    simulated (used by a floor-less supplement).
    """
    pool_cfg = ctx.get('reservoirs', 'pool')
    branches = ctx.rows('branches')
    T, RH, wind = atmosphere
    tw = gun.wet_bulb(T, RH)
    rate = gun.production_rate(T, tw)
    pool_L, bottle_kg = F(pool_L), F(bottle_kg)
    caps = {side: dict(q_max=int(caps[side]['q_max']), air_max=F(caps[side]['air_max']))
            for side in SIDES}
    fraction = F(abs(wind), 2)
    coefficient = {}
    for index, side in enumerate(SIDES):
        factor = 1 - fraction
        if wind:
            neighbour = index + (1 if wind > 0 else -1)
            if 0 <= neighbour < len(SIDES):
                factor += fraction  # drifted into the neighbouring in-field cell
        coefficient[side] = factor

    def evaluate(q_request, gas_override=None):
        solved = water.solve_flows(pool_L, pool_cfg['H0_m'], pool_cfg['b'],
                                   branches, q_request, q_request)
        actual = solved['actual']
        water_L = {side: F(10 * actual[side]) for side in SIDES}
        result = dict(solved=solved, actual=actual, water_L=water_L, settled={},
                      solid={s: F(0) for s in SIDES}, liquid={s: F(0) for s in SIDES},
                      gas={s: F(0) for s in SIDES}, controls={})
        shots_like = {}
        for side in SIDES:
            W = water_L[side]
            if gas_override is None:
                gas_feed = caps[side]['air_max']
                q_emit = int(q_request[side])
            else:
                gas_feed = gas_override[side]
                q_emit = int(actual[side])
            plan = dict(available_air_kg=gas_feed, rate=rate, T=T, reasons=[])
            settled = gun.settle_shot(plan, W)
            result['settled'][side] = settled
            result['solid'][side] = settled['solid_kg']
            result['liquid'][side] = settled['liquid_kg']
            result['gas'][side] = settled['air_kg']
            result['controls'][side] = dict(q=q_emit, a=1, air_kg=decimal_text(gas_feed))
            shots_like[side] = settled
        _, landed, offsite = slope.drift_sources(shots_like, wind)
        result['landed_infield'] = landed
        result['offsite_solid'] = offsite
        result['water_used'] = sum(water_L.values(), F(0))
        result['gas_used'] = sum(result['gas'].values(), F(0))
        return result

    if target is None:
        q_request = {side: int(caps[side]['q_max']) for side in SIDES}
        candidate = evaluate(q_request)
        candidate['feasible'] = (candidate['gas_used'] <= bottle_kg
                                 and all(gun_state_ready(ctx, side) for side in SIDES
                                         if q_request[side] > 0))
        candidate['reason'] = None if candidate['feasible'] else 'RESOURCE_OR_GUN_BLOCK'
        return candidate

    target = F(target)
    best = None
    best_effort = None
    ranges = {side: range(0, caps[side]['q_max'] + 1) for side in SIDES}
    for qa in ranges['A']:
        for qb in ranges['B']:
            q_request = {'A': qa, 'B': qb}
            trial = evaluate(q_request)
            # Keep the most productive candidate for rejection diagnostics.
            effort_key = (trial['landed_infield'] + trial['offsite_solid'],
                          trial['landed_infield'])
            if best_effort is None or effort_key > best_effort['effort_key']:
                trial['effort_key'] = effort_key
                best_effort = trial
            if not all(gun_state_ready(ctx, side) for side in SIDES if trial['actual'][side] > 0):
                continue
            upper = {side: rate * trial['water_L'][side] for side in SIDES}
            lower = {side: (max(F(0), trial['water_L'][side] - 10) if T <= -3 else F(0))
                     for side in SIDES}
            gas_ceiling = {side: 5 * caps[side]['air_max'] for side in SIDES}
            x = _solid_allocation(target, lower, upper, gas_ceiling, coefficient)
            if x is None:
                continue
            gas_feed = {side: x[side] / 5 for side in SIDES}
            if sum(gas_feed.values(), F(0)) > bottle_kg:
                continue
            candidate = evaluate(q_request, gas_override=gas_feed)
            if candidate['landed_infield'] < target:
                continue
            if candidate['gas_used'] > bottle_kg:
                continue
            key = (candidate['water_used'], candidate['gas_used'],
                   -min(candidate['actual'].values()), -candidate['actual']['A'],
                   candidate['actual']['B'])
            if best is None or key < best['key']:
                candidate['key'] = key
                candidate['target'] = target
                best = candidate
    if best is not None:
        best['feasible'] = True
        best['reason'] = None
        return best
    if best_effort is not None:
        best_effort['feasible'] = False
        best_effort['reason'] = 'BEAT_TARGET_UNREACHABLE'
        best_effort['target'] = target
        return best_effort
    return dict(feasible=False, reason='NO_FLOW', controls={}, landed_infield=F(0),
                offsite_solid=F(0), water_used=F(0), gas_used=F(0))


def gun_state_ready(ctx, side):
    return ctx.get('guns', side)['state'] == 'READY'


def plan_view(plan):
    """JSON-friendly summary of a planned beat for receipts and the order doc."""
    if not plan.get('feasible'):
        return dict(feasible=False, reason=plan.get('reason'),
                    landed_infield_kg=str(plan.get('landed_infield', F(0))),
                    offsite_solid_kg=str(plan.get('offsite_solid', F(0))))
    return dict(feasible=True, reason=plan.get('reason'),
                controls=plan['controls'],
                actual_q=plan['actual'],
                water_L={s: str(plan['water_L'][s]) for s in SIDES},
                gas_kg={s: str(plan['gas'][s]) for s in SIDES},
                solid_kg={s: str(plan['solid'][s]) for s in SIDES},
                liquid_kg={s: str(plan['liquid'][s]) for s in SIDES},
                water_used_L=str(plan['water_used']), gas_used_kg=str(plan['gas_used']),
                landed_infield_kg=str(plan['landed_infield']),
                offsite_solid_kg=str(plan['offsite_solid']))


def _order_doc(ctx, order_id):
    return ctx.get('supply_orders', identity(order_id))


def _deposition_totals(ctx):
    rows = ctx.db.execute(
        'SELECT data FROM deposition_entries WHERE scene_id=? AND event_id=?',
        (ctx.scene, ctx.event)).fetchall()
    landed = offsite = F(0)
    for row in rows:
        entry = json.loads(row['data'])
        solid = F(entry['solid_kg'])
        if entry['destination'] == 'offsite':
            offsite += solid
        elif entry['destination'] in SIDES:
            landed += solid
    return landed, offsite


def order(ctx, data):
    """Register a two-segment supply order for the active RUNNING job."""
    fields(data, 'job_id', 'order_id', 'cylinder_initial_kg', 'opening_required_kg',
           'total_min_kg', 'opening', 'closing')
    job_id = identity(data['job_id'])
    order_id = identity(data['order_id'])
    job = ctx.get('snow_jobs', job_id)
    require(job['state'] == 'RUNNING', 'JOB_NOT_RUNNING', 'Supply order needs a running task')
    require(not faults(ctx, job), 'PARTICIPANT_FAULT', 'Participant gun is not ready')
    existing = ctx.rows('supply_orders')
    require(order_id not in existing, 'DUPLICATE_ORDER')
    require(not any(doc.get('job_id') == job_id for doc in existing.values()),
            'ORDER_EXISTS_FOR_JOB')
    initial_gas = qty(data['cylinder_initial_kg'], 0, 10000)
    opening_required = qty(data['opening_required_kg'], 1, 10000)
    total_min = qty(data['total_min_kg'], 1, 10000)
    require(total_min >= opening_required, 'ORDER_TOTAL_BELOW_OPENING')

    opening_block = data['opening']
    fields(opening_block, 'weather', 'guns')
    opening_atm = weather(opening_block['weather'])
    branches = ctx.rows('branches')
    for side in SIDES:
        fields(opening_block['guns'][side], 'q_max', 'air_kg_max')
    opening_caps = _caps_from_block(
        {'guns': {side: opening_block['guns'][side] for side in SIDES}}, branches)

    closing_block = data['closing']
    fields(closing_block, 'gun', 'weather', 'q_max', 'air_kg_max')
    closing_side = identity(closing_block['gun'])
    require(closing_side in SIDES, 'INVALID_REFERENCE', closing_side)
    closing_atm = weather(closing_block['weather'])
    closing_caps = {side: dict(q_max=0, air_max=F(0)) for side in SIDES}
    closing_caps[closing_side] = dict(
        q_max=min(integer(closing_block['q_max'], 0, 50),
                  integer(branches[closing_side]['rated_L_s'], 1, 50)),
        air_max=qty(closing_block['air_kg_max'], 0, 100))

    pool = ctx.get('reservoirs', 'pool')
    pool_L = F(pool['remaining_L'])

    opening_plan = plan_beat(ctx, pool_L, initial_gas, opening_atm,
                             opening_caps, opening_required)
    if not opening_plan.get('feasible'):
        raise Rejected('SUPPLY_ORDER_INFEASIBLE',
                       'Opening beat cannot deliver the required landing from current resources',
                       extra={'trial': plan_view(opening_plan)})
    post_pool = pool_L - opening_plan['water_used']
    post_gas = initial_gas - opening_plan['gas_used']
    opening_landed = opening_plan['landed_infield']
    closing_need = max(F(0), total_min - opening_landed)
    closing_lock = plan_beat(ctx, post_pool, post_gas, closing_atm,
                             closing_caps, closing_need)
    if not closing_lock.get('feasible'):
        raise Rejected('SUPPLY_ORDER_INFEASIBLE',
                       'Closing beat cannot be guaranteed after the opening plan',
                       extra={'opening': plan_view(opening_plan),
                              'closing_trial': plan_view(closing_lock),
                              'projected_after_opening': dict(
                                  pool_L=str(post_pool), cylinder_kg=str(post_gas),
                                  closing_need_kg=str(closing_need))})

    scene_row = ctx.db.execute('SELECT configuration FROM scenes WHERE scene_id=?',
                               (ctx.scene,)).fetchone()
    scene_config = json.loads(scene_row['configuration'])
    gas_enabled = bool(scene_config.get('gas', {}).get('enabled'))

    doc = dict(order_id=order_id, job_id=job_id, gas_enabled=gas_enabled,
               cylinder_initial_kg=str(initial_gas),
               opening_required_kg=str(opening_required), total_min_kg=str(total_min),
               opening=dict(weather=opening_block['weather'],
                            caps={s: dict(q_max=opening_caps[s]['q_max'],
                                          air_kg_max=str(opening_caps[s]['air_max']))
                                  for s in SIDES},
                            plan=plan_view(opening_plan)),
               closing=dict(gun=closing_side, weather=closing_block['weather'],
                           q_max=closing_caps[closing_side]['q_max'],
                           air_kg_max=str(closing_caps[closing_side]['air_max']),
                           lock=plan_view(closing_lock)),
               phase='REGISTERED', landed_kg=F(0), water_used_L=F(0), gas_used_kg=F(0),
               supplements=0, beats=[])
    ctx.put('cylinders', order_id, dict(order_id=order_id, initial_kg=str(initial_gas),
                                        remaining_kg=str(initial_gas)))
    ctx.put('supply_orders', order_id, doc)
    ctx.fact('supply_order_log', dict(type='REGISTERED', order_id=order_id, job_id=job_id,
                                     cylinder_initial_kg=str(initial_gas),
                                     opening=plan_view(opening_plan),
                                     closing_lock=plan_view(closing_lock)), order_id)
    return dict(order_id=order_id, state='REGISTERED', supply_order=doc,
                opening_plan=plan_view(opening_plan), closing_lock=plan_view(closing_lock))


def _parse_order_tick(data):
    require(type(data) is dict, 'EXPECTED_OBJECT')
    allowed = {'weather', 'guns', 'order_id', 'min_landed_kg', 'kind'}
    require(set(data) <= allowed and {'weather', 'guns', 'order_id'} <= set(data),
            'INVALID_FIELDS')
    atmosphere = weather(data['weather'])
    controls_block = fields(data['guns'], *SIDES)
    controls = {}
    for side in SIDES:
        control = fields(controls_block[side], 'q', 'a', 'air_kg')
        controls[side] = dict(q=integer(control['q'], 0, 50),
                              a=qty(control['a'], 0, 1),
                              air_kg=qty(control['air_kg'], 0, 100))
    order_id = identity(data['order_id'])
    min_landed = qty(data['min_landed_kg'], 0, 10000) if 'min_landed_kg' in data else None
    kind = identity(data['kind']) if 'kind' in data else None
    require(kind in (None, 'supplement', 'closing'), 'INVALID_ORDER_BEAT', kind)
    return atmosphere, controls, order_id, min_landed, kind


def order_tick(ctx, data):
    atmosphere, submitted, order_id, min_landed, kind = _parse_order_tick(data)
    doc = _order_doc(ctx, order_id)
    job = ctx.get('snow_jobs', doc['job_id'])
    require(job['state'] == 'RUNNING', 'JOB_NOT_RUNNING', job['state'])
    require(not faults(ctx, job), 'PARTICIPANT_FAULT')
    phase = doc['phase']
    if phase == 'REGISTERED':
        beat_kind = 'opening'
    elif phase == 'CLOSED':
        raise Rejected('ORDER_CLOSED', order_id)
    elif kind == 'closing' or (kind != 'supplement' and min_landed is None):
        beat_kind = 'closing'
    else:
        beat_kind = 'supplement'
    if beat_kind == 'supplement':
        require(doc['supplements'] < 1, 'SUPPLEMENT_LIMIT', 'At most one supplement beat')

    pool = ctx.get('reservoirs', 'pool')
    bottle = ctx.get('cylinders', order_id)
    pool_L = F(pool['remaining_L'])
    bottle_left = F(bottle['remaining_kg'])
    branches = ctx.rows('branches')
    # Re-validate the submitted integer requests against the real ratings.
    for side in SIDES:
        integer(submitted[side]['q'], 0, integer(branches[side]['rated_L_s'], 1, 50))

    if beat_kind == 'opening':
        registered_atm = weather(doc['opening']['weather'])
        require(atmosphere == registered_atm, 'OPENING_WEATHER_MISMATCH')
        caps = {}
        for side in SIDES:
            reg = doc['opening']['caps'][side]
            caps[side] = dict(q_max=min(submitted[side]['q'], int(reg['q_max']),
                                        int(branches[side]['rated_L_s'])),
                              air_max=min(submitted[side]['air_kg'], F(reg['air_kg_max'])))
        target = F(doc['opening_required_kg'])
        plan = plan_beat(ctx, pool_L, bottle_left, atmosphere, caps, target)
        if not plan.get('feasible'):
            raise Rejected('SUPPLY_OPENING_INFEASIBLE',
                           'Opening beat cannot meet its landing and closing guarantee',
                           extra={'trial': plan_view(plan)})
        controls = plan['controls']

    elif beat_kind == 'supplement':
        caps = {side: dict(q_max=submitted[side]['q'], air_max=submitted[side]['air_kg'])
                for side in SIDES}
        if min_landed is not None:
            plan = plan_beat(ctx, pool_L, bottle_left, atmosphere, caps, min_landed)
            if not plan.get('feasible'):
                raise Rejected('SUPPLEMENT_MIN_NOT_MET',
                               f'Beat in-field landing cannot reach {min_landed} kg',
                               extra={'min_landed_kg': str(min_landed),
                                      'trial': plan_view(plan)})
        else:
            plan = plan_beat(ctx, pool_L, bottle_left, atmosphere, caps, None)
            if not plan.get('feasible'):
                raise Rejected('SUPPLEMENT_ACTION_BLOCKED', 'Reported supplement cannot run',
                               extra={'trial': plan_view(plan)})
        deficit = max(F(0), F(doc['total_min_kg']) - F(doc['landed_kg']))
        post_pool = pool_L - plan['water_used']
        post_gas = bottle_left - plan['gas_used']
        closing_block = doc['closing']
        closing_atm = weather(closing_block['weather'])
        closing_caps = {s: dict(q_max=0, air_max=F(0)) for s in SIDES}
        cs = closing_block['gun']
        closing_caps[cs] = dict(q_max=int(closing_block['q_max']),
                               air_max=F(closing_block['air_kg_max']))
        lock_after = plan_beat(ctx, post_pool, post_gas, closing_atm, closing_caps, deficit)
        if not lock_after.get('feasible'):
            raise Rejected('SUPPLEMENT_RESERVE_BLOCKED',
                           'Supplement would consume the water/gas locked for the closing beat',
                           extra={'deficit_kg': str(deficit),
                                  'supplement': plan_view(plan),
                                  'projected_after': dict(pool_L=str(post_pool),
                                                           cylinder_kg=str(post_gas)),
                                  'closing_lock_trial': plan_view(lock_after)})
        controls = plan['controls']

    else:  # closing
        closing_block = doc['closing']
        registered_atm = weather(closing_block['weather'])
        require(atmosphere == registered_atm, 'CLOSING_WEATHER_MISMATCH')
        cs = closing_block['gun']
        caps = {side: dict(q_max=0, air_max=F(0)) for side in SIDES}
        caps[cs] = dict(q_max=min(submitted[cs]['q'], int(closing_block['q_max']),
                                   int(branches[cs]['rated_L_s'])),
                         air_max=min(submitted[cs]['air_kg'], F(closing_block['air_kg_max'])))
        deficit = max(F(0), F(doc['total_min_kg']) - F(doc['landed_kg']))
        if deficit == 0:
            plan = dict(feasible=True, controls={s: dict(q=0, a=1, air_kg='0') for s in SIDES},
                        water_used=F(0), gas_used=F(0), landed_infield=F(0),
                        offsite_solid=F(0), water_L={s: F(0) for s in SIDES},
                        gas={s: F(0) for s in SIDES}, solid={s: F(0) for s in SIDES},
                        liquid={s: F(0) for s in SIDES}, actual={s: 0 for s in SIDES})
        else:
            plan = plan_beat(ctx, pool_L, bottle_left, atmosphere, caps, deficit)
            if not plan.get('feasible'):
                raise Rejected('SUPPLY_CLOSING_INFEASIBLE',
                               'Remaining deficit cannot be closed from current resources',
                               extra={'deficit_kg': str(deficit), 'trial': plan_view(plan)})
        controls = plan['controls']

    # ---- Real settlement through the standard engine (single transaction) ----
    ctx.fact('weather_steps', data['weather'])
    plans = {side: gun.prepare(ctx, side, controls[side], atmosphere) for side in SIDES}
    allocation = water.allocate(
        ctx, {side: controls[side]['q'] for side in SIDES},
        {side: plans[side]['gated'] for side in SIDES})
    shots = {side: gun.spray(ctx, side, plans[side],
                             allocation['branches'][side]['water_L'],
                             meta={'order_id': order_id, 'order_beat': beat_kind})
             for side in SIDES}
    snow = slope.drift(ctx, shots, atmosphere[0], atmosphere[2])

    gas_used = sum((F(shots[side]['air_kg']) for side in SIDES), F(0))
    water_out = F(allocation['out_L'])
    landed = F(snow['landed_solid_kg'])
    landed_entries, offsite = _deposition_totals(ctx)
    require(landed_entries == landed, 'DEPOSITION_TOTAL_MISMATCH',
            f'{landed_entries} != {landed}')
    new_bottle = bottle_left - gas_used
    require(new_bottle >= 0, 'CYLINDER_OVERDRAFT', str(new_bottle))

    # Job projection / state machine stays identical to a normal job tick.
    job['landed_kg'] = F(job['landed_kg']) + landed
    faulted = faults(ctx, job)
    if faulted:
        job = transition(ctx, job, 'PAUSED', 'PARTICIPANT_FAULT', faults=faulted)
    elif F(job['landed_kg']) >= F(job['target_kg']):
        job = transition(ctx, job, 'COMPLETE', 'TARGET_MET')
    else:
        job = transition(ctx, job, 'RUNNING', 'PROGRESS')
    links = dict(water_steps='-', shot_steps=list(SIDES), weather_steps='-',
                 deposition_entries=[entry['entity_id'] for entry in ctx.db.execute(
                     'SELECT entity_id FROM deposition_entries WHERE scene_id=? AND event_id=? '
                     'ORDER BY entity_id', (ctx.scene, ctx.event))],
                 melt_entries=list(SIDES), runoff_entries=list(SIDES),
                 order_id=order_id, order_beat=beat_kind)
    ctx.fact('job_ticks', dict(job_id=job['job_id'], evidence=links,
                               landed_solid_kg=snow['landed_solid_kg'], job=job,
                               order_id=order_id, order_beat=beat_kind), job['job_id'])

    # ---- Order + cylinder ledger updates ----
    cyl = ctx.get('cylinders', order_id)
    cyl['remaining_kg'] = str(new_bottle)
    ctx.put('cylinders', order_id, cyl)

    pool_after = F(ctx.get('reservoirs', 'pool')['remaining_L'])
    beat_record = dict(kind=beat_kind, event_id=ctx.event, tick=ctx.tick,
                       weather=data['weather'], controls=controls,
                       water_L=str(water_out), gas_kg=str(gas_used),
                       landed_infield_kg=str(landed), offsite_solid_kg=str(offsite),
                       min_landed_kg=(str(min_landed) if min_landed is not None else None),
                       min_met=(None if min_landed is None else landed >= min_landed),
                       per_gun={side: dict(
                           water_L=str(F(shots[side]['water_kg'])),
                           gas_kg=str(F(shots[side]['air_kg'])),
                           solid_kg=str(F(shots[side]['solid_kg'])),
                           liquid_kg=str(F(shots[side]['liquid_kg'])),
                           gun_state=shots[side]['state'], generation=shots[side]['generation'],
                           reasons=shots[side]['reasons']) for side in SIDES})
    doc['beats'].append(beat_record)
    doc['landed_kg'] = F(doc['landed_kg']) + landed
    doc['water_used_L'] = F(doc['water_used_L']) + water_out
    doc['gas_used_kg'] = F(doc['gas_used_kg']) + gas_used
    doc['pool_remaining_L'] = str(pool_after)
    doc['cylinder_remaining_kg'] = str(new_bottle)
    if beat_kind == 'opening':
        doc['phase'] = 'OPENED'
    elif beat_kind == 'supplement':
        doc['phase'] = 'SUPPLEMENTED'
        doc['supplements'] += 1
    else:
        doc['phase'] = 'CLOSED'
    remaining_deficit = max(F(0), F(doc['total_min_kg']) - doc['landed_kg'])
    doc['remaining_kg'] = str(remaining_deficit)
    if doc['phase'] != 'CLOSED':
        closing_block = doc['closing']
        cs = closing_block['gun']
        lock = plan_beat(ctx, pool_after, new_bottle, weather(closing_block['weather']),
                         {s: dict(q_max=(int(closing_block['q_max']) if s == cs else 0),
                                  air_max=(F(closing_block['air_kg_max']) if s == cs else F(0)))
                          for s in SIDES},
                         remaining_deficit) if remaining_deficit > 0 else None
        doc['closing']['lock'] = plan_view(lock) if lock is not None else dict(
            feasible=True, controls={s: dict(q=0, a=1, air_kg='0') for s in SIDES},
            landed_infield_kg='0', offsite_solid_kg='0')
    ctx.put('supply_orders', order_id, doc)
    ctx.fact('supply_order_log', dict(type='BEAT', order_id=order_id, beat=beat_kind,
                                       event_id=ctx.event, tick=ctx.tick,
                                       landed_infield_kg=str(landed),
                                       offsite_solid_kg=str(offsite),
                                       gas_kg=str(gas_used), water_L=str(water_out),
                                       order_landed_kg=str(doc['landed_kg']),
                                       remaining_kg=str(remaining_deficit),
                                       cylinder_remaining_kg=str(new_bottle)), order_id)
    return dict(water=allocation, shots=shots, slope=snow, job=job,
                supply_order=doc, order_beat=beat_kind)


# ---------------------------------------------------------------------------
# Original normal job tick (unchanged contract for scenes without an order)
# ---------------------------------------------------------------------------

def legacy_tick(ctx, data):
    fields(data, 'weather', 'guns')
    atmosphere = weather(data['weather'])
    controls = fields(data['guns'], *SIDES)
    row = active(ctx)
    running = row is not None and row['state'] == 'RUNNING'
    requests = {}
    for side in SIDES:
        control = fields(controls[side], 'q', 'a', 'air_kg')
        q = integer(control['q'], 0, ctx.get('guns', side)['rated_L_s'])
        require(not q or (running and side in row['guns']), 'REQUEST_NOT_AUTHORIZED', side)
        requests[side] = q
    ctx.fact('weather_steps', data['weather'])
    plans = {side: gun.prepare(ctx, side, controls[side], atmosphere) for side in SIDES}
    allocation = water.allocate(ctx, requests, {s: p['gated'] for s, p in plans.items()})
    shots = {side: gun.spray(ctx, side, plans[side], allocation['branches'][side]['water_L'])
             for side in SIDES}
    snow = slope.drift(ctx, shots, atmosphere[0], atmosphere[2])
    if running:
        row['landed_kg'] = F(row['landed_kg']) + snow['landed_solid_kg']
        faulted = faults(ctx, row)
        if faulted:
            row = transition(ctx, row, 'PAUSED', 'PARTICIPANT_FAULT', faults=faulted)
        elif F(row['landed_kg']) >= F(row['target_kg']):
            row = transition(ctx, row, 'COMPLETE', 'TARGET_MET')
        else:
            row = transition(ctx, row, 'RUNNING', 'PROGRESS')
    links = dict(water_steps='-', shot_steps=list(SIDES), weather_steps='-',
                 deposition_entries=[entry['entity_id'] for entry in ctx.db.execute(
                     'SELECT entity_id FROM deposition_entries WHERE scene_id=? AND event_id=? '
                     'ORDER BY entity_id', (ctx.scene, ctx.event))],
                 melt_entries=list(SIDES), runoff_entries=list(SIDES))
    ctx.fact('job_ticks', dict(job_id=row['job_id'] if row else None, evidence=links,
                              landed_solid_kg=snow['landed_solid_kg'], job=row))
    return dict(water=allocation, shots=shots, slope=snow, job=row)


def tick(ctx, data):
    if isinstance(data, dict) and 'order_id' in data:
        return order_tick(ctx, data)
    return legacy_tick(ctx, data)
