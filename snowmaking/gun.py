from fractions import Fraction as F
from .values import SIDES, fields, identity, integer, qty, require, weather


def configure(ctx, ratings, equipment=None):
    """Mount one device per position. With registered equipment ids, device state
    follows the device while ``guns`` records where it currently sits."""
    identifiers = None
    if equipment is not None:
        require(type(equipment) is dict and set(equipment) == set(SIDES), 'INVALID_EQUIPMENT')
        identifiers = {side: identity(equipment[side]) for side in SIDES}
        require(len(set(identifiers.values())) == len(SIDES), 'DUPLICATE_EQUIPMENT')
    for side, rating in ratings.items():
        device = dict(state='READY', generation=0, rated_L_s=integer(rating, 1, 50))
        if identifiers is None:
            ctx.put('guns', side, device)
        else:
            key = identifiers[side]
            ctx.put('equipment', key, device)
            ctx.put('guns', side, dict(device, equipment=key))


def installed(ctx, side):
    """Return the device mounted at *side* together with its placement row."""
    placement = ctx.get('guns', side)
    key = placement.get('equipment')
    if key is None:
        return placement, placement
    return dict(ctx.get('equipment', key), equipment=key), placement


def equipment_id(ctx, side):
    return ctx.get('guns', side).get('equipment', side)


def placement_has_equipment(ctx, side):
    return ctx.get('guns', side).get('equipment') is not None


def position_of(ctx, incident):
    key = incident.get('equipment')
    if key is not None:
        for side, placement in ctx.rows('guns').items():
            if placement.get('equipment') == key:
                return side
    return incident.get('gun')


def save_device(ctx, side, device):
    placement = ctx.get('guns', side)
    key = placement.get('equipment')
    if key is None:
        ctx.put('guns', side, device)
        return
    ctx.put('equipment', key, {name: value for name, value in device.items() if name != 'equipment'})
    placement.update({name: device[name] for name in ('state', 'generation', 'rated_L_s')})
    ctx.put('guns', side, placement)


def swap(ctx):
    placements = {side: ctx.get('guns', side) for side in SIDES}
    mounted = {side: placements[side].get('equipment') for side in SIDES}
    require(all(mounted.values()), 'SWAP_NOT_CONFIGURED')
    placements['A']['equipment'], placements['B']['equipment'] = mounted['B'], mounted['A']
    for side in SIDES:
        device = ctx.get('equipment', placements[side]['equipment'])
        placements[side].update({name: device[name] for name in ('state', 'generation', 'rated_L_s')})
        ctx.put('guns', side, placements[side])
    return {side: placements[side]['equipment'] for side in SIDES}


def wet_bulb(T, RH):
    return T - (100-RH)/20


def production_rate(T, tw):
    if T > 0:
        return F(0)
    for boundary, rate in [(-4, F(4, 5)), (-3, F(3, 5)), (-2, F(2, 5))]:
        if tw <= boundary:
            return rate
    return F(0)


def incident(ctx, side, device, state):
    device = dict(device, state=state, generation=device['generation']+1)
    key_id = equipment_id(ctx, side)
    registered = placement_has_equipment(ctx, side)
    save_device(ctx, side, device)
    key = f'{key_id}:{device["generation"]}'
    case = dict(gun=side, generation=device['generation'], state=state,
                opened_event=ctx.event, tick=ctx.tick, closed_event=None)
    if registered:
        case.update(equipment=key_id, position=side)
    ctx.put('gun_incidents', key, case)
    return case


def survey(device, q, aperture, available, atmosphere):
    """Gating decision for one device without writing any ledger rows."""
    T, RH, _ = atmosphere
    tw = wet_bulb(T, RH)
    rate = production_rate(T, tw)
    reasons = []
    gated = 0
    before = device['state']
    if before != 'READY':
        reasons.append(before)
    else:
        gated = min(q, int(aperture * device['rated_L_s']))
        if gated < q:
            reasons.append('APERTURE_LIMIT')
    if not rate:
        gated = 0
        reasons.append('DRY_BULB_BLOCK' if T > 0 else 'WET_BULB_BLOCK')
    return dict(q=q, gated=gated, a=aperture, available_air_kg=available, Tw=tw,
                rate=rate, T=T, reasons=reasons, before=before)


def prepare(ctx, side, data, atmosphere):
    fields(data, 'q', 'a', 'air_kg')
    device, placement = installed(ctx, side)
    q = integer(data['q'], 0, placement['rated_L_s'])
    aperture, available = qty(data['a'], 0, 1), qty(data['air_kg'], 0, 100)
    plan = survey(device, q, aperture, available, atmosphere)
    if device['state'] == 'READY' and q and aperture < F(1, 2):
        incident(ctx, side, device, 'CLOGGED')
        device, _ = installed(ctx, side)
        plan = survey(device, q, aperture, available, atmosphere)
    if device.get('equipment') is not None:
        plan.update(equipment=device['equipment'], position=side)
    return plan


def forecast(plan, water):
    """Solid/liquid split and fault prediction for a prospective shot."""
    air = min(plan['available_air_kg'], water/5)
    ceiling = plan['rate'] * water
    solid = min(ceiling, 5*air)
    liquid = water-solid
    return dict(water_kg=water, air_kg=air, solid_kg=solid, liquid_kg=liquid,
                would_ice=bool(water) and plan['T'] <= -3 and liquid > 10)


def spray(ctx, side, plan, water, outlet=None, offered=None):
    device, _ = installed(ctx, side)
    split = forecast(plan, water)
    reasons = list(plan['reasons'])
    if water and split['solid_kg'] == plan['rate'] * water:
        reasons.append('WET_BULB_CEILING')
    if split['solid_kg'] < plan['rate'] * water:
        reasons.append('AIR_LIMIT')
    if split['would_ice']:
        incident(ctx, side, device, 'ICED')
        reasons.append('ICED')
    device, _ = installed(ctx, side)
    row = dict(plan, q=F(plan['q']), gated=F(plan['gated']), gun=side,
               water_kg=split['water_kg'], air_kg=split['air_kg'],
               unused_air_kg=plan['available_air_kg']-split['air_kg'],
               solid_kg=split['solid_kg'], liquid_kg=split['liquid_kg'],
               state=device['state'], generation=device['generation'],
               reasons=reasons, outlet=outlet)
    if device.get('equipment') is not None:
        row.update(equipment=device['equipment'])
    if offered is not None:
        row.update(offered_L=offered, unused_supply_L=offered-water)
    ctx.fact('shot_steps', row, side)
    return row


def step(ctx, data):
    fields(data, 'gun', 'control', 'supply_L', 'weather', 'outlet')
    side = identity(data['gun'])
    ctx.get('guns', side)
    supply = qty(data['supply_L'], 0, 500)
    outlet = identity(data['outlet'])
    atmosphere = weather(data['weather'])
    ctx.fact('weather_steps', data['weather'])
    plan = prepare(ctx, side, data['control'], atmosphere)
    accepted = min(supply, F(10*plan['gated']))
    return spray(ctx, side, plan, accepted, outlet, offered=supply)


REPAIR_KEYS = ({'gun', 'generation', 'dry', 'clear'},
               {'gun', 'generation', 'dry', 'clear', 'incident_event'})


def repair(ctx, data):
    require(type(data) is dict and set(data) in REPAIR_KEYS, 'INVALID_FIELDS',
            'Expected fields: gun, generation, dry, clear[, incident_event]')
    reference = identity(data['gun'])
    generation = integer(data['generation'])
    opened_event = identity(data['incident_event']) if 'incident_event' in data else None
    require(data['dry'] is True and data['clear'] is True, 'REPAIR_WITNESS_REQUIRED')
    matches = []
    for key, case in ctx.rows('gun_incidents').items():
        if case['generation'] != generation or case.get('closed_event') is not None:
            continue
        if opened_event is not None and case['opened_event'] != opened_event:
            continue
        if case.get('gun') != reference and case.get('equipment') != reference:
            continue
        matches.append((key, case))
    require(matches, 'STALE_GENERATION')
    require(len(matches) == 1, 'AMBIGUOUS_INCIDENT')
    key, case = matches[0]
    side = position_of(ctx, case)
    device, _ = installed(ctx, side)
    require(device['generation'] == generation and device['state'] != 'READY', 'GUN_NOT_FAULTED')
    ctx.put('gun_incidents', key, dict(case, closed_event=ctx.event))
    save_device(ctx, side, dict(device, state='READY'))
    result = dict(gun=side, generation=generation, dry=True, clear=True, state='READY',
                  incident_event=case['opened_event'])
    if case.get('equipment') is not None:
        result.update(equipment=case['equipment'], incident_position=case.get('gun'))
    ctx.fact('repair_receipts', result, side)
    return result
