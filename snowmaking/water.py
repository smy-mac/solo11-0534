from fractions import Fraction as F
from .values import SIDES, fields, identity, integer, qty, require


def configure(ctx, config):
    fields(config, 'initial_L', 'H0_m', 'b', 'branches')
    initial = qty(config['initial_L'])
    h0, b = qty(config['H0_m']), qty(config['b'])
    require(h0 > 0 and b > 0, 'NONPOSITIVE_PUMP_PARAMETER')
    ctx.put('reservoirs', 'pool', dict(initial_L=initial, remaining_L=initial, H0_m=h0, b=b))
    fields(config['branches'], *SIDES)
    for side, branch in config['branches'].items():
        fields(branch, 'rated_L_s', 'r', 'hmin_m')
        r = qty(branch['r'])
        require(r > 0, 'NONPOSITIVE_RESISTANCE')
        ctx.put('branches', side, dict(r=r, rated_L_s=integer(branch['rated_L_s'], 1, 50),
                                       hmin_m=qty(branch['hmin_m'])))


def solve_flows(pool_L, h0, b, branches, requests, gated):
    """Pure replica of the pump/head/inventory allocation math.

    ``branches`` maps side -> dict(r, hmin_m, rated_L_s).  Returns the chosen
    integer per-side flows (one unit == 1 L/s over a 10 s beat, i.e. 10 L),
    the pump head and the capacity vector.  No database or account is touched,
    so planners can trial a route change without writing real ledger entries.
    """
    inventory = F(pool_L)
    h0, b = F(h0), F(b)

    def solve(limit):
        for total in range(limit, 0, -1):
            head = h0 - b * total
            if head < 0:
                continue
            capacity = {s: min(gated[s], max(0, (head - F(branches[s]['hmin_m']))
                                            // F(branches[s]['r']))) for s in SIDES}
            if sum(capacity.values()) >= total:
                return total, head, capacity
        return 0, None, dict.fromkeys(SIDES, 0)

    demand = sum(gated.values())
    unlimited, unlimited_head, unlimited_capacity = solve(demand)
    total, head, capacity = solve(min(demand, inventory // 10))
    actual = dict.fromkeys(SIDES, 0)
    remaining = total
    while remaining:
        for side in SIDES:
            if remaining and actual[side] < capacity[side]:
                actual[side] += 1
                remaining -= 1
    return dict(total=total, head=head, capacity=capacity, actual=actual,
                unlimited=unlimited, unlimited_head=unlimited_head,
                unlimited_capacity=unlimited_capacity,
                before_L=inventory, after_L=inventory - 10 * total)


def allocate(ctx, requests, gated, outlet=None):
    pool = ctx.get('reservoirs', 'pool')
    inventory = F(pool['remaining_L'])
    h0, b = F(pool['H0_m']), F(pool['b'])
    branches = ctx.rows('branches')
    for side in SIDES:
        integer(requests[side], 0, branches[side]['rated_L_s'])

    solved = solve_flows(inventory, h0, b, branches, requests, gated)
    total, head, capacity, actual = (solved['total'], solved['head'],
                                     solved['capacity'], solved['actual'])
    unlimited = solved['unlimited']
    reasons = []
    if requests != gated:
        reasons.append('GUN_LIMIT')
    if unlimited < sum(gated.values()):
        reasons.append('HEAD_LIMIT')
    if total < unlimited:
        reasons.append('INVENTORY_LIMIT')
    flows = {}
    for side in SIDES:
        q = actual[side]
        loss = F(branches[side]['r']) * q
        flows[side] = dict(request_L_s=F(requests[side]), gated_L_s=F(gated[side]),
                           gun_reduction_L_s=F(requests[side]-gated[side]),
                           capacity_L_s=F(capacity[side]), flow_L_s=F(q), water_L=F(q*10),
                           loss_m=loss, nozzle_m=head-loss if q else None,
                           reason=None if q else 'NO_FLOW')
    pool['remaining_L'] = inventory - 10*total
    ctx.put('reservoirs', 'pool', pool)
    ctx.checkpoint('after_water_update')
    record = dict(pump='RUNNING' if total else 'STOPPED', head_m=head, reasons=reasons,
                  total_L_s=F(total), unlimited_L_s=F(unlimited), out_L=F(10*total),
                  before_L=inventory, after_L=pool['remaining_L'], branches=flows, outlet=outlet)
    ctx.fact('water_steps', record)
    return record


def step(ctx, data):
    fields(data, 'requests', 'outlet')
    requests = fields(data['requests'], *SIDES)
    return allocate(ctx, requests, requests, identity(data['outlet']))
