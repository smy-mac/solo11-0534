from fractions import Fraction as F
from . import gun, slope, water
from .values import SIDES, fields, identity, integer, qty, require, selection, weather, Rejected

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
    result = {}
    for side, placement in ctx.rows('guns').items():
        if side in job['guns'] and placement['state'] != 'READY':
            result[side] = gun.installed(ctx, side)[0]
    return result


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


def evidence(ctx):
    return dict(water_steps='-', shot_steps=list(SIDES), weather_steps='-',
                deposition_entries=[entry['entity_id'] for entry in ctx.db.execute(
                    'SELECT entity_id FROM deposition_entries WHERE scene_id=? AND event_id=? ORDER BY entity_id',
                    (ctx.scene, ctx.event))],
                melt_entries=list(SIDES), runoff_entries=list(SIDES))


def tick(ctx, data):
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
    ctx.fact('job_ticks', dict(job_id=row['job_id'] if row else None, evidence=evidence(ctx),
                              landed_solid_kg=snow['landed_solid_kg'], job=row))
    return dict(water=allocation, shots=shots, slope=snow, job=row)


def relief_fields(data):
    fields(data, 'job_id', 'weather', 'limits', 'allow_swap', 'deposits')
    fields(data['limits'], *SIDES)
    for side in SIDES:
        fields(data['limits'][side], 'q', 'a', 'air_kg')
    fields(data['deposits'], *SIDES, 'offsite')
    fields(data['deposits']['A'], 'min_solid_kg')
    fields(data['deposits']['B'], 'max_solid_kg')
    fields(data['deposits']['offsite'], 'max_solid_kg')
    require(type(data['allow_swap']) is bool, 'INVALID_BOOLEAN')
    return data


def relief_candidate(ctx, job, data, atmosphere, device_side, mode):
    """Award quantities for one way of carrying out the relief, without writing.

    ``device_side`` is where the chosen device currently sits; with ``SWAP``
    it would be moved to the other position before firing."""
    fire_side = ('B' if device_side == 'A' else 'A') if mode == 'SWAP' else device_side
    placement = ctx.get('guns', fire_side)
    device = gun.installed(ctx, device_side)[0]
    reasons = []
    control = fields(data['limits'][device_side], 'q', 'a', 'air_kg')
    q = integer(control['q'], 0, min(placement['rated_L_s'], device['rated_L_s']))
    aperture = qty(control['a'], 0, 1)
    air = qty(control['air_kg'], 0, 100)
    if device['state'] != 'READY':
        reasons.append('GUN_NOT_READY')
    if q and aperture < F(1, 2):
        reasons.append('NEW_CLOG')
    plan = gun.survey(device, q, aperture, air, atmosphere)
    if not plan['gated']:
        reasons.append('NO_GATED_FLOW')
    requests = {side: q if side == fire_side else 0 for side in SIDES}
    gated = {side: plan['gated'] if side == fire_side else 0 for side in SIDES}
    network = water.plan(ctx, requests, gated)
    if not network['total_L_s']:
        reasons.append('NO_WATER')
    split = gun.forecast(plan, network['branches'][fire_side]['water_L'])
    if split['would_ice']:
        reasons.append('NEW_ICE')
    shots = {side: split if side == fire_side else dict(solid_kg=F(0), liquid_kg=F(0))
             for side in SIDES}
    sources = slope.dispersal(shots, atmosphere[2])
    projection = slope.derived(ctx.rows('slope_cells'), sources)
    cells = projection['cells']
    a_solid = cells['A'][2] if 'A' in cells else F(0)
    b_solid = cells['B'][2] if 'B' in cells else F(0)
    offsite = sum((destinations['offsite'][0] for destinations in sources.values()
                   if 'offsite' in destinations), F(0))
    if a_solid < F(qty(data['deposits']['A']['min_solid_kg'])):
        reasons.append('A_BELOW_MIN')
    if b_solid > F(qty(data['deposits']['B']['max_solid_kg'])):
        reasons.append('B_ABOVE_MAX')
    if offsite > F(qty(data['deposits']['offsite']['max_solid_kg'])):
        reasons.append('OFFSITE_ABOVE_MAX')
    return dict(mode=mode, shot_position=fire_side, device_side=device_side,
                equipment=device.get('equipment'),
                control=dict(q=q, a=control['a'], air_kg=control['air_kg']),
                plan=plan, q=q, a=aperture, air_kg=air, requests=requests, gated=gated,
                water=network, shot=split, sources=sources, projection=projection,
                deposits=dict(A_solid_kg=a_solid, B_solid_kg=b_solid, offsite_solid_kg=offsite),
                reasons=reasons)


def relief_plan(ctx, job, data, atmosphere):
    placements = ctx.rows('guns')
    ready = [side for side in SIDES if side in job['guns']
             and gun.installed(ctx, side)[0]['state'] == 'READY']
    require(ready, 'NO_USABLE_GUN')
    configured = all(placements[side].get('equipment') is not None for side in SIDES)
    ordered = [(side, 'KEEP') for side in ready]
    if data['allow_swap'] and configured:
        ordered.extend((side, 'SWAP') for side in ready)
    attempts = []
    for side, mode in ordered:
        attempts.append(relief_candidate(ctx, job, data, atmosphere, side, mode))
    for attempt in attempts:
        if not attempt['reasons']:
            return attempt
    raise Rejected('RELIEF_CRITERIA_UNMET', attempts[0]['reasons'][0])


def relief(ctx, data):
    relief_fields(data)
    job = ctx.get('snow_jobs', identity(data['job_id']))
    require(job['state'] == 'PAUSED', 'JOB_NOT_PAUSED')
    atmosphere = weather(data['weather'])
    attempt = relief_plan(ctx, job, data, atmosphere)
    fire_side = attempt['shot_position']
    if attempt['mode'] == 'SWAP':
        gun.swap(ctx)
    ctx.fact('weather_steps', data['weather'])
    plan = gun.prepare(ctx, fire_side, attempt['control'], atmosphere)
    requests = attempt['requests']
    allocation = water.allocate(ctx, requests, attempt['gated'])
    zero = dict(solid_kg=F(0), liquid_kg=F(0))
    shots = {}
    for side in SIDES:
        if side == fire_side:
            shots[side] = gun.spray(ctx, side, plan, allocation['branches'][side]['water_L'])
        else:
            idle = gun.survey(gun.installed(ctx, side)[0], 0, F(1), F(0), atmosphere)
            shots[side] = gun.spray(ctx, side, idle, allocation['branches'][side]['water_L'])
    snow = slope.drift(ctx, shots, atmosphere[0], atmosphere[2])
    job['landed_kg'] = F(job['landed_kg']) + snow['landed_solid_kg']
    transition(ctx, job, 'PAUSED', 'RELIEF_SUPPLEMENT',
               mode=attempt['mode'], equipment=attempt['equipment'],
               position=fire_side, landed_solid_kg=snow['landed_solid_kg'])
    detail = dict(mode=attempt['mode'], equipment=attempt['equipment'], position=fire_side,
                  deposits=attempt['deposits'])
    ctx.fact('job_ticks', dict(job_id=job['job_id'], evidence=evidence(ctx),
                              landed_solid_kg=snow['landed_solid_kg'], job=job, relief=detail))
    return dict(mode=attempt['mode'], method=attempt['mode'],
                equipment=attempt['equipment'], position=fire_side,
                shot_position=fire_side, deposits=attempt['deposits'],
                swapped={side: gun.installed(ctx, side)[0].get('equipment') for side in SIDES},
                water=allocation, shots=shots, slope=snow, job=job)
