from fractions import Fraction as F
from .values import SIDES, fields, qty, require, selection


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


def drift_sources(shots, wind):
    """Pure wind routing for a beat: returns the ``sources`` map consumed by
    :func:`settle` plus in-field/offsite solid totals (pre-melt)."""
    sources = {}
    fraction = F(abs(wind), 2)
    landed = F(0)
    offsite = F(0)
    for index, side in enumerate(SIDES):
        shot = shots[side]
        solid, liquid = F(shot['solid_kg']), F(shot['liquid_kg'])
        destinations = {side: (solid*(1-fraction), liquid*(1-fraction))}
        if wind:
            neighbor = index + (1 if wind > 0 else -1)
            target = SIDES[neighbor] if 0 <= neighbor < len(SIDES) else 'offsite'
            destinations[target] = (solid*fraction, liquid*fraction)
        sources[side] = destinations
        for destination, (part_solid, _) in destinations.items():
            if destination in SIDES:
                landed += part_solid
            else:
                offsite += part_solid
    return sources, landed, offsite


def drift(ctx, shots, T, wind):
    sources, _, _ = drift_sources(shots, wind)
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


def pack(ctx, data):
    fields(data, 'cells')
    cells = ctx.rows('slope_cells')
    selected = selection(data['cells'], cells)
    result = {}
    for side in selected:
        cell = cells[side]
        M, V = F(cell['solid_kg']), F(cell['volume_m3'])
        require(M > 0 and V > M/200, 'NOT_PACKABLE', side)
        updated = dict(cell, volume_m3=M/200)
        ctx.put('slope_cells', side, updated)
        result[side] = dict(before=metrics(cell), after=metrics(updated))
        ctx.fact('pack_receipts', result[side], side)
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
        checks = dict(nonempty=F(cell['solid_kg']) > 0, packed=cell['packed'],
                      thickness=cell['thickness_m'] >= target,
                      moisture=cell['moisture'] is not None and cell['moisture'] <= F(1, 5))
        result[side] = dict(cell=cell, checks=checks, passed=all(checks.values()),
                            failed=[key for key in checks if not checks[key]])
    return dict(target_m=target, passed=all(row['passed'] for row in result.values()), cells=result)
