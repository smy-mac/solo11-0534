from fractions import Fraction as F
from . import gun, slope, water
from .values import SIDES, fields, identity, integer, qty, require, selection, weather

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
    if any(q > 0 for q in requests.values()):
        open_tickets = [ticket for ticket in ctx.rows('water_tickets').values()
                        if ticket.get('status') == 'OPEN']
        if open_tickets:
            require(False, 'WATER_TEST_OPEN',
                    f"water test ticket {open_tickets[0]['ticket_id']} not closed")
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
                     'SELECT entity_id FROM deposition_entries WHERE scene_id=? AND event_id=? ORDER BY entity_id',
                     (ctx.scene, ctx.event))],
                 melt_entries=list(SIDES), runoff_entries=list(SIDES))
    ctx.fact('job_ticks', dict(job_id=row['job_id'] if row else None, evidence=links,
                              landed_solid_kg=snow['landed_solid_kg'], job=row))
    return dict(water=allocation, shots=shots, slope=snow, job=row)
