from fractions import Fraction as F
from .values import fields, identity, integer, qty, require, weather


def configure(ctx, ratings):
    for side, rating in ratings.items():
        ctx.put('guns', side, dict(state='READY', generation=0, rated_L_s=integer(rating, 1, 50)))


def wet_bulb(T, RH):
    return T - (100-RH)/20


def production_rate(T, tw):
    if T > 0:
        return F(0)
    for boundary, rate in [(-4, F(4, 5)), (-3, F(3, 5)), (-2, F(2, 5))]:
        if tw <= boundary:
            return rate
    return F(0)


def incident(ctx, side, gun, state):
    gun.update(state=state, generation=gun['generation']+1)
    ctx.put('guns', side, gun)
    key = f'{side}:{gun["generation"]}'
    ctx.put('gun_incidents', key, dict(gun=side, generation=gun['generation'], state=state,
                                       opened_event=ctx.event, tick=ctx.tick, closed_event=None))


def prepare(ctx, side, data, atmosphere):
    fields(data, 'q', 'a', 'air_kg')
    gun = ctx.get('guns', side)
    q = integer(data['q'], 0, gun['rated_L_s'])
    aperture, available = qty(data['a'], 0, 1), qty(data['air_kg'], 0, 100)
    T, RH, _ = atmosphere
    tw = wet_bulb(T, RH)
    f = production_rate(T, tw)
    reasons = []
    gated = 0
    before = gun['state']
    if before == 'READY' and q and aperture < F(1, 2):
        incident(ctx, side, gun, 'CLOGGED')
    if gun['state'] != 'READY':
        reasons.append(gun['state'])
    else:
        gated = min(q, int(aperture * gun['rated_L_s']))
        if gated < q:
            reasons.append('APERTURE_LIMIT')
    if not f:
        gated = 0
        reasons.append('DRY_BULB_BLOCK' if T > 0 else 'WET_BULB_BLOCK')
    return dict(q=q, gated=gated, a=aperture, available_air_kg=available, Tw=tw,
                rate=f, T=T, reasons=reasons, before=before)


def settle_shot(plan, water):
    """Pure solid/liquid settlement for one delivered water amount.

    Mirrors :func:`spray` without touching gun state or facts, so the supply
    order planner can re-check gas use and icing for every candidate split.
    """
    water = F(water)
    air = min(F(plan['available_air_kg']), water/5)
    ceiling = plan['rate'] * water
    solid = min(ceiling, 5*air)
    liquid = water-solid
    reasons = list(plan['reasons'])
    if water and solid == ceiling:
        reasons.append('WET_BULB_CEILING')
    if solid < ceiling:
        reasons.append('AIR_LIMIT')
    iced = bool(water and plan['T'] <= -3 and liquid > 10)
    if iced:
        reasons.append('ICED')
    return dict(air_kg=air, solid_kg=solid, liquid_kg=liquid, reasons=reasons, iced=iced)


def spray(ctx, side, plan, water, outlet=None, offered=None, meta=None):
    gun = ctx.get('guns', side)
    settled = settle_shot(plan, water)
    air, solid, liquid = settled['air_kg'], settled['solid_kg'], settled['liquid_kg']
    reasons = settled['reasons']
    if settled['iced']:
        incident(ctx, side, gun, 'ICED')
    row = dict(plan, q=F(plan['q']), gated=F(plan['gated']), gun=side, water_kg=water,
               air_kg=air, unused_air_kg=plan['available_air_kg']-air,
               solid_kg=solid, liquid_kg=liquid, state=gun['state'], generation=gun['generation'],
               reasons=reasons, outlet=outlet)
    if meta:
        row.update(meta)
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


def repair(ctx, data):
    fields(data, 'gun', 'generation', 'dry', 'clear')
    side = identity(data['gun'])
    generation = integer(data['generation'])
    gun = ctx.get('guns', side)
    require(gun['generation'] == generation, 'STALE_GENERATION')
    require(gun['state'] != 'READY', 'GUN_NOT_FAULTED')
    require(data['dry'] is True and data['clear'] is True, 'REPAIR_WITNESS_REQUIRED')
    key = f'{side}:{generation}'
    case = ctx.get('gun_incidents', key)
    case['closed_event'] = ctx.event
    ctx.put('gun_incidents', key, case)
    gun['state'] = 'READY'
    ctx.put('guns', side, gun)
    result = dict(gun=side, generation=generation, dry=True, clear=True, state='READY',
                  incident_event=case['opened_event'])
    ctx.fact('repair_receipts', result, side)
    return result
