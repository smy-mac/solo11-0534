from fractions import Fraction as F
from .values import SIDES, Rejected, dumps, fields, qty, require, selection, weather


def configure(ctx, areas):
    require(type(areas) is dict, 'INVALID_FIELDS')
    selection(list(areas), SIDES)
    for side, value in areas.items():
        area = qty(value)
        require(area > 0, 'NONPOSITIVE_AREA')
        ctx.put('slope_cells', side, dict(area_m2=area, solid_kg=F(0), liquid_kg=F(0), volume_m3=F(0)))


def metrics(cell):
    M, U, V = (F(cell[key]) for key in ('solid_kg', 'liquid_kg', 'volume_m3'))
    return dict(cell, thickness_m=V/F(cell['area_m2']),
                moisture=U/(M+U) if M+U else None, packed=bool(M and V == M/200))


def settle(ctx, sources, T):
    cells = ctx.rows('slope_cells')
    deposits = {side: [F(0), F(0)] for side in cells}
    for source, destinations in sources.items():
        for destination, (solid, liquid) in destinations.items():
            ctx.fact('deposition_entries', dict(source=source, destination=destination,
                                               solid_kg=solid, liquid_kg=liquid),
                     f'{source}:{destination}')
            if destination in deposits:
                deposits[destination][0] += solid
                deposits[destination][1] += liquid
    output = {}
    for side, cell in cells.items():
        M, U, V = (F(cell[key]) for key in ('solid_kg', 'liquid_kg', 'volume_m3'))
        solid, liquid = deposits[side]
        M += solid
        V += solid/100
        U += liquid
        runoff = max(F(0), U-M/4)
        U -= runoff
        after_deposition = dict(cell, solid_kg=M, liquid_kg=U, volume_m3=V)
        melt = min(M, max(T, F(0)))
        if M:
            V *= (M-melt)/M
        M -= melt
        U += melt
        melt_runoff = max(F(0), U-M/4)
        U -= melt_runoff
        updated = dict(cell, solid_kg=M, liquid_kg=U, volume_m3=V)
        if F(cell['solid_kg'])+F(cell['liquid_kg'])+solid+liquid != M+U+runoff+melt_runoff:
            raise RuntimeError(f'Cell mass balance failed: {side}')
        ctx.put('slope_cells', side, updated)
        ctx.fact('runoff_entries', dict(deposition_kg=runoff, melt_kg=melt_runoff), side)
        row = dict(before=metrics(cell), deposited=after_deposition, after=metrics(updated),
                   incoming_solid_kg=solid, incoming_liquid_kg=liquid,
                   melt_kg=melt, deposition_runoff_kg=runoff, melt_runoff_kg=melt_runoff, T=T)
        ctx.fact('melt_entries', row, side)
        output[side] = row
    return dict(cells=output, landed_solid_kg=sum((pair[0] for pair in deposits.values()), F(0)))


def drift(ctx, shots, T, wind):
    sources = {}
    fraction = F(abs(wind), 2)
    for index, side in enumerate(SIDES):
        shot = shots[side]
        solid, liquid = shot['solid_kg'], shot['liquid_kg']
        destinations = {side: (solid*(1-fraction), liquid*(1-fraction))}
        if wind:
            neighbor = index + (1 if wind > 0 else -1)
            target = SIDES[neighbor] if 0 <= neighbor < len(SIDES) else 'offsite'
            destinations[target] = (solid*fraction, liquid*fraction)
        sources[side] = destinations
    return settle(ctx, sources, T)


def step(ctx, data):
    fields(data, 'T', 'deposits')
    cells = ctx.rows('slope_cells')
    fields(data['deposits'], *cells)
    deposits = {}
    for side, incoming in data['deposits'].items():
        fields(incoming, 'solid_kg', 'liquid_kg')
        deposits[side] = (qty(incoming['solid_kg']), qty(incoming['liquid_kg']))
    T = qty(data['T'], -30, 15)
    ctx.fact('external_deposits', {side: dict(solid_kg=S, liquid_kg=L)
                                   for side, (S, L) in deposits.items()})
    return settle(ctx, {'external': deposits}, T)


def checks_for(cell, target):
    return dict(nonempty=F(cell['solid_kg']) > 0, packed=cell['packed'],
                thickness=F(cell['thickness_m']) >= target,
                moisture=cell['moisture'] is not None and F(cell['moisture']) <= F(1, 5))


def pack(ctx, data):
    fields(data, 'cells')
    cells = ctx.rows('slope_cells')
    selected = selection(data['cells'], cells)
    signed = gate_pack(ctx, selected)
    result = {}
    for side in selected:
        cell = cells[side]
        M, V = F(cell['solid_kg']), F(cell['volume_m3'])
        require(M > 0 and V > M/200, 'NOT_PACKABLE', side)
        updated = dict(cell, volume_m3=M/200)
        ctx.put('slope_cells', side, updated)
        result[side] = dict(before=metrics(cell), after=metrics(updated))
        ctx.fact('pack_receipts', result[side], side)
    if signed is not None:
        advance(ctx, signed)
    return result


def check(ctx, selected, target):
    cells = ctx.rows('slope_cells')
    selected = selection(selected, cells)
    target = qty(target)
    require(target > 0, 'NONPOSITIVE_TARGET')
    return assess({side: cells[side] for side in selected}, target)


def assess(cells, target):
    result = {}
    for side, snapshot in cells.items():
        cell = metrics(snapshot)
        checks = checks_for(cell, target)
        result[side] = dict(cell=cell, checks=checks, passed=all(checks.values()),
                            failed=[key for key in checks if not checks[key]])
    return dict(target_m=target, passed=all(row['passed'] for row in result.values()), cells=result)


def active_plan(ctx):
    for row in ctx.rows('slope_plans').values():
        if row['state'] == 'OPEN':
            return row
    return None


def describe(item):
    if item['kind'] == 'haul':
        return f"haul {item['solid_kg']} kg from A to B"
    if item['kind'] == 'pack':
        return f"pack {item['cell']}"
    return f"tick {item['tick']}"


def passable(ctx, targets):
    cells = ctx.rows('slope_cells')
    return [side for side in SIDES
            if all(checks_for(metrics(cells[side]), targets[side]).values())]


def advance(ctx, signed):
    targets = {side: F(signed['targets_m'][side]) for side in SIDES}
    current = passable(ctx, targets)
    require(current, 'PLAN_BREACH', 'no passable cell after action')
    signed['cursor'] += 1
    if signed['cursor'] == len(signed['program']):
        require(len(current) == len(SIDES), 'PLAN_INCOMPLETE', 'both cells must pass at close')
        signed['state'] = 'CLOSED'
        signed['closed_event'] = ctx.event
    ctx.put('slope_plans', signed['plan_id'], signed)


def gate_pack(ctx, selected):
    signed = active_plan(ctx)
    if signed is None:
        return None
    item = signed['program'][signed['cursor']]
    require(item['kind'] == 'pack' and selected == [item['cell']], 'PLAN_ACTION_DUE', describe(item))
    return signed


def gate_tick(ctx, data):
    signed = active_plan(ctx)
    if signed is None:
        return None
    item = signed['program'][signed['cursor']]
    require(item['kind'] == 'tick', 'PLAN_ACTION_DUE', describe(item))
    require(dumps(data) == dumps(signed['ticks'][item['index']]), 'PLAN_TICK_MISMATCH', describe(item))
    return signed


def apply_haul(ctx, kg):
    cells = ctx.rows('slope_cells')
    source, target = cells['A'], cells['B']
    M = F(source['solid_kg'])
    require(M >= kg, 'HAUL_EXCEEDS_SNOW', 'A')
    fraction = kg/M
    liquid = F(source['liquid_kg'])*fraction
    volume = F(source['volume_m3'])*fraction
    moved_a = dict(source, solid_kg=M-kg, liquid_kg=F(source['liquid_kg'])-liquid,
                   volume_m3=F(source['volume_m3'])-volume)
    solid_b = F(target['solid_kg'])+kg
    liquid_b = F(target['liquid_kg'])+liquid
    runoff = max(F(0), liquid_b-solid_b/4)
    moved_b = dict(target, solid_kg=solid_b, liquid_kg=liquid_b-runoff,
                   volume_m3=F(target['volume_m3'])+kg/100)
    ctx.put('slope_cells', 'A', moved_a)
    ctx.put('slope_cells', 'B', moved_b)
    receipt = dict(solid_kg=kg, liquid_kg=liquid, volume_m3=volume, runoff_kg=runoff,
                   cells=dict(A=dict(before=metrics(source), after=metrics(moved_a)),
                              B=dict(before=metrics(target), after=metrics(moved_b))))
    ctx.fact('haul_receipts', receipt, 'A:B')
    return receipt


def haul(ctx, data):
    fields(data, 'solid_kg')
    kg = qty(data['solid_kg'])
    require(kg > 0, 'NONPOSITIVE_HAUL')
    signed = active_plan(ctx)
    require(signed is not None, 'NO_ACTIVE_PLAN')
    item = signed['program'][signed['cursor']]
    require(item['kind'] == 'haul' and F(item['solid_kg']) == kg, 'PLAN_ACTION_DUE', describe(item))
    receipt = apply_haul(ctx, kg)
    advance(ctx, signed)
    return receipt


def programs(n_ticks, tiers):
    found = []

    def gap_options(moved):
        options = [[], *[[('pack', side)] for side in SIDES]]
        if not moved:
            for kg in tiers:
                options.append([('haul', kg)])
                for side in SIDES:
                    options.append([('haul', kg), ('pack', side)])
                    options.append([('pack', side), ('haul', kg)])
        return options

    def walk(gap, moved, chosen):
        if gap == n_ticks+1:
            program = []
            for index, actions in enumerate(chosen):
                program.extend(actions)
                if index < n_ticks:
                    program.append(('tick', index))
            found.append(program)
            return
        for option in gap_options(moved):
            walk(gap+1, moved or any(action[0] == 'haul' for action in option), chosen+[option])

    walk(0, False, [])
    return found


def simulate(ctx, targets, ticks, program):
    from . import job
    ctx.db.execute('SAVEPOINT slope_plan_sim')
    event, tick = ctx.event, ctx.tick
    try:
        timeline = [passable(ctx, targets)]
        for kind, value in program:
            if kind == 'haul':
                apply_haul(ctx, value)
            elif kind == 'pack':
                pack(ctx, dict(cells=[value]))
            else:
                ctx.tick = tick+value+1
                ctx.event = f'{event}#sim{value}'
                job.tick(ctx, ticks[value])
            timeline.append(passable(ctx, targets))
            if not timeline[-1]:
                return None
        if len(timeline[-1]) != len(SIDES):
            return None
        closing = {side: metrics(row) for side, row in ctx.rows('slope_cells').items()}
        return dict(timeline=timeline, closing=closing)
    except Rejected:
        return None
    finally:
        ctx.event, ctx.tick = event, tick
        ctx.db.execute('ROLLBACK TO slope_plan_sim')
        ctx.db.execute('RELEASE slope_plan_sim')


def rank(program, outcome):
    dual = next(index for index, ok in enumerate(outcome['timeline']) if len(ok) == len(SIDES))
    hauled = sum((value for kind, value in program if kind == 'haul'), F(0))
    signature = dumps([[kind, str(value)] for kind, value in program])
    return dual, -F(outcome['closing']['A']['solid_kg']), hauled, len(program), signature


def plan(ctx, data):
    fields(data, 'targets', 'tiers', 'ticks')
    scene = ctx.db.execute('SELECT mode FROM scenes WHERE scene_id=?', (ctx.scene,)).fetchone()
    require(scene is not None and scene['mode'] == 'joint', 'MODE_MISMATCH')
    require(active_plan(ctx) is None, 'ACTIVE_PLAN_EXISTS')
    targets = {side: qty(value) for side, value in fields(data['targets'], *SIDES).items()}
    require(all(target > 0 for target in targets.values()), 'NONPOSITIVE_TARGET')
    require(type(data['tiers']) is list and data['tiers'], 'INVALID_SELECTION')
    tiers = sorted({qty(tier) for tier in data['tiers']})
    require(all(tier > 0 for tier in tiers), 'NONPOSITIVE_TIER')
    require(type(data['ticks']) is list and 1 <= len(data['ticks']) <= 2, 'INVALID_TICKS')
    for scheduled in data['ticks']:
        fields(scheduled, 'weather', 'guns')
        weather(scheduled['weather'])
        controls = fields(scheduled['guns'], *SIDES)
        for side in SIDES:
            fields(controls[side], 'q', 'a', 'air_kg')
    best = None
    for program in programs(len(data['ticks']), tiers):
        outcome = simulate(ctx, targets, data['ticks'], program)
        if outcome is None:
            continue
        key = rank(program, outcome)
        if best is None or key < best[0]:
            best = key, program, outcome
    require(best is not None, 'PLAN_INFEASIBLE')
    _, program, outcome = best
    items = []
    for kind, value in program:
        if kind == 'haul':
            items.append(dict(kind='haul', solid_kg=value))
        elif kind == 'pack':
            items.append(dict(kind='pack', cell=value))
        else:
            items.append(dict(kind='tick', index=value, tick=ctx.tick+value+1))
    signed = dict(plan_id=ctx.event, state='OPEN', created_tick=ctx.tick, closed_event=None,
                  targets_m=targets, tiers_kg=tiers, ticks=data['ticks'], program=items, cursor=0)
    ctx.put('slope_plans', ctx.event, signed)
    walkthrough = [dict(item, passable=outcome['timeline'][index+1])
                   for index, item in enumerate(items)]
    return dict(plan_id=ctx.event, state='OPEN', targets_m=targets, haul_tiers_kg=tiers,
                ticks=[dict(tick=ctx.tick+index+1, data=scheduled)
                       for index, scheduled in enumerate(data['ticks'])],
                initial_passable=outcome['timeline'][0], program=walkthrough,
                closing=dict(cells=outcome['closing'], passable=outcome['timeline'][-1]))
