import json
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


def resolve_flows(h0, b, branches, requests, gated, inventory):
    """整拍水头、库存与 A/B 分水的纯核算核心。

    正式 ``water.allocate`` 与试水单的候选读数模拟共用这一套规则：枚举满足
    泵头 ``H0-bQ`` 与各支路最低水头的最大整数总流量，容量按
    ``min(请求/闸门, floor((头-hmin)/r))`` 计，再按 A、B 轮流分到容量。
    ``branches[side]`` 需含 ``r``、``hmin_m``、``rated_L_s``；数量可为
    Fraction 或分数字符串。返回实际整数流量与判定原因，不写任何账。
    """
    h0, b, inventory = F(h0), F(b), F(inventory)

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
    unlimited, _, _ = solve(demand)
    total, head, capacity = solve(min(demand, inventory // 10))
    actual = dict.fromkeys(SIDES, 0)
    remaining = total
    while remaining:
        for side in SIDES:
            if remaining and actual[side] < capacity[side]:
                actual[side] += 1
                remaining -= 1
    reasons = []
    if requests != gated:
        reasons.append('GUN_LIMIT')
    if unlimited < demand:
        reasons.append('HEAD_LIMIT')
    if total < unlimited:
        reasons.append('INVENTORY_LIMIT')
    return dict(total=total, head=head, capacity=capacity, actual=actual,
                unlimited=unlimited, reasons=reasons)


def allocate(ctx, requests, gated, outlet=None):
    pool = ctx.get('reservoirs', 'pool')
    inventory = F(pool['remaining_L'])
    h0, b = F(pool['H0_m']), F(pool['b'])
    branches = ctx.rows('branches')
    for side in SIDES:
        integer(requests[side], 0, branches[side]['rated_L_s'])

    decision = resolve_flows(h0, b, branches, requests, gated, inventory)
    total, head, capacity = decision['total'], decision['head'], decision['capacity']
    actual = decision['actual']
    reasons = decision['reasons']
    pool['remaining_L'] = inventory - 10 * total
    ctx.put('reservoirs', 'pool', pool)
    ctx.checkpoint('after_water_update')
    flows = {}
    for side in SIDES:
        q = actual[side]
        loss = F(branches[side]['r']) * q
        flows[side] = dict(request_L_s=F(requests[side]), gated_L_s=F(gated[side]),
                           gun_reduction_L_s=F(requests[side]-gated[side]),
                           capacity_L_s=F(capacity[side]), flow_L_s=F(q), water_L=F(q*10),
                           loss_m=loss, nozzle_m=head-loss if q else None,
                           reason=None if q else 'NO_FLOW')
    record = dict(pump='RUNNING' if total else 'STOPPED', head_m=head, reasons=reasons,
                  total_L_s=F(total), unlimited_L_s=F(decision['unlimited']),
                  out_L=F(10*total), before_L=inventory, after_L=pool['remaining_L'],
                  branches=flows, outlet=outlet)
    ctx.fact('water_steps', record)
    return record


def step(ctx, data):
    fields(data, 'requests', 'outlet')
    requests = fields(data['requests'], *SIDES)
    return allocate(ctx, requests, requests, identity(data['outlet']))


# ---------------------------------------------------------------------------
# 试水单：候选阻力辨识的自适应试法
#
# 试水出口直接接量桶，不经过喷枪，也不写正式 water_steps / 造雪池。每张单
# 自带量桶余量与候选集合；两路读数永远由同一组候选阻力、同一拍的同一桶余
# 量经 resolve_flows 算出。每拍扣账 = 10 * (A 实流量 + B 实流量) 升。
# ---------------------------------------------------------------------------

def pair_value(value, label, rated=None, minimum=0, maximum=10**9):
    """校验并返回有序整数对 [A, B]；可按各支路额定流量封顶。"""
    require(type(value) is list and len(value) == 2, 'INVALID_PAIR', label)
    pair = []
    for index, item in enumerate(value):
        amount = integer(item, minimum, maximum)
        if rated is not None:
            require(amount <= rated[index], 'REQUEST_OVER_RATED',
                    f'{label}[{SIDES[index]}]={amount} > rated {rated[index]}')
        pair.append(amount)
    return pair


def physics_of(ctx):
    """取联合/水台架场景的泵参数与支路额定、最低水头（阻力由候选组临时覆盖）。"""
    pool = ctx.get('reservoirs', 'pool')
    branches = ctx.rows('branches')
    return dict(H0_m=F(pool['H0_m']), b=F(pool['b']), branches=branches)


def simulate_reading(physics, combo, request_pair, water):
    """按候选阻力 combo=(rA,rB) 与拍前桶水量模拟一拍的两只流量表读数。"""
    specs = {side: dict(r=F(combo[i]),
                        hmin_m=F(physics['branches'][side]['hmin_m']),
                        rated_L_s=physics['branches'][side]['rated_L_s'])
             for i, side in enumerate(SIDES)}
    requests = {side: int(request_pair[i]) for i, side in enumerate(SIDES)}
    decision = resolve_flows(physics['H0_m'], physics['b'], specs, requests,
                             dict(requests), F(water))
    return [decision['actual'][side] for side in SIDES], decision


def _signoffs(node, ancestors):
    """把安排树摊平成每条候选路径的签认时机与完整读数链。"""
    result = []
    for entry in node['entries']:
        step = dict(shot=len(ancestors) + 1, request=list(node['request']),
                    reading=list(entry['reading']), used_L=entry['used_L'],
                    remaining_L=entry['remaining_L'])
        if 'close' in entry:
            result.append(dict(combo=list(entry['close']), signoff_shot=step['shot'],
                               chain=ancestors + [step]))
        else:
            result.extend(_signoffs(entry['next'], ancestors + [step]))
    return result


def build_arrangement(physics, candidates, allowed, max_shots, bucket):
    """合成一张保证能在拍数与水量内辨清唯一阻力的自适应安排。

    节点状态为 ``(仍可能的候选下标, 剩余拍数, 桶内余量)``。对每个允许动作，
    把候选按该拍读数分组：每组要么已是唯一候选（签认），要么必须存在走得通
    的子安排。每个节点按 ``(最坏耗水量, 最坏拍数, 动作登记顺序)`` 选最优
    动作，因此默认安排偏向省水、稳健，且在多个可行安排时结果确定。

    找不到任何完整安排时返回 ``None``，调用方必须拒绝开单。
    """
    combos = [tuple(c) for c in candidates]
    actions = [tuple(a) for a in allowed]
    shot_limit = integer(max_shots, 1, 6)
    initial = F(bucket)
    memo = {}

    def search(indices, shots_left, water):
        key = (tuple(indices), shots_left, water)
        cached = memo.get(key)
        if cached is not None or key in memo:
            return memo[key]
        if len(indices) == 1:
            node = dict(kind='close', combo=list(combos[indices[0]]),
                        worst_water_L=F(0), worst_shots=0)
            memo[key] = node
            return node
        if shots_left <= 0:
            memo[key] = None
            return None
        best = None
        for action_index, action in enumerate(actions):
            groups = {}
            for ci in indices:
                reading, _ = simulate_reading(physics, combos[ci], action, water)
                groups.setdefault(tuple(reading), []).append(ci)
            entries = []
            worst_water = F(0)
            worst_shots = 0
            feasible = True
            for reading, group_indices in groups.items():
                used = F(10 * (reading[0] + reading[1]))
                remaining = water - used
                if len(group_indices) == 1:
                    entry = dict(reading=list(reading), used_L=used,
                                 remaining_L=remaining,
                                 close=list(combos[group_indices[0]]))
                    child_water, child_shots = F(0), 0
                else:
                    child = search(tuple(group_indices), shots_left - 1, remaining)
                    if child is None:
                        feasible = False
                        break
                    entry = dict(reading=list(reading), used_L=used,
                                 remaining_L=remaining, next=child)
                    child_water, child_shots = child['worst_water_L'], child['worst_shots']
                worst_water = max(worst_water, used + child_water)
                worst_shots = max(worst_shots, 1 + child_shots)
                entries.append(entry)
            if not feasible:
                continue
            node = dict(kind='decision', request=list(action), entries=entries,
                        worst_water_L=worst_water, worst_shots=worst_shots)
            score = (worst_water, worst_shots, action_index)
            if best is None or score < best[0]:
                best = (score, node)
        node = best[1] if best is not None else None
        memo[key] = node
        return node

    root = search(tuple(range(len(combos))), shot_limit, initial)
    if root is not None and root['kind'] == 'decision':
        root['bucket_initial_L'] = initial
        root['shot_limit'] = shot_limit
        root['signoffs'] = _signoffs(root, [])
    return root


def navigate_plan(plan, readings):
    """按已报送读数沿安排树走到当前应执行的下一决策节点。"""
    node = plan
    for reading in readings:
        match = next((entry for entry in node['entries']
                      if list(entry['reading']) == list(reading)), None)
        require(match is not None and 'next' in match, 'TEST_PLAN_NAVIGATION')
        node = match['next']
    return node


def test_open(ctx, data):
    """办理试水申请：校验登记要素，合成安排；无保证安排则拒绝开单。"""
    fields(data, 'ticket_id', 'candidates', 'bucket_L', 'requests', 'max_shots')
    ticket_id = identity(data['ticket_id'])
    require(ticket_id not in ctx.rows('water_tickets'), 'DUPLICATE_TICKET')

    candidates = [pair_value(item, 'candidates', minimum=1, maximum=10000)
                  for item in data['candidates']]
    require(1 <= len(candidates) <= 24, 'INVALID_CANDIDATES')
    require(len({tuple(c) for c in candidates}) == len(candidates), 'DUPLICATE_CANDIDATE')

    bucket = qty(data['bucket_L'], 0, 100000)
    max_shots = integer(data['max_shots'], 1, 6)
    raw_requests = data['requests']
    require(type(raw_requests) is list and 1 <= len(raw_requests) <= 24, 'INVALID_REQUESTS')

    physics = physics_of(ctx)
    rated = [physics['branches'][side]['rated_L_s'] for side in SIDES]
    allowed = [pair_value(item, 'requests', rated=rated) for item in raw_requests]
    require(len({tuple(a) for a in allowed}) == len(allowed), 'DUPLICATE_REQUEST')

    plan = build_arrangement(physics, candidates, allowed, max_shots, bucket)
    require(plan is not None, 'TEST_PLAN_IMPOSSIBLE',
            'no adaptive arrangement distinguishes every candidate within shots and bucket')

    ticket = dict(ticket_id=ticket_id, status='OPEN',
                  candidates=[list(c) for c in candidates],
                  all_candidates=[list(c) for c in candidates],
                  allowed_requests=allowed, max_shots=max_shots,
                  bucket_initial_L=bucket, bucket_remaining_L=bucket,
                  shots_used=0,
                  next_request=plan['request'] if plan['kind'] == 'decision' else None,
                  plan=plan, history=[], identified=None, close_basis=None)

    if plan['kind'] == 'close':
        # 只有一份候选时无需试拍，登记即结案，并直接落定整组阻力。
        combo = plan['combo']
        ticket['status'] = 'CLOSED'
        ticket['identified'] = combo
        ticket['close_basis'] = dict(identified=combo, chain=[], reason='SINGLE_CANDIDATE')
        _apply_identified_resistance(ctx, combo)

    ctx.put('water_tickets', ticket_id, ticket)
    ctx.fact('water_test_tickets', dict(ticket_id=ticket_id, ticket=ticket))
    return dict(ticket_id=ticket_id, status=ticket['status'],
                next_request=ticket['next_request'], bucket_L=bucket,
                candidates=ticket['candidates'], max_shots=max_shots,
                arrangement=plan,
                worst_water_L=plan['worst_water_L'], worst_shots=plan['worst_shots'],
                signoffs=plan.get('signoffs'), identified=ticket['identified'],
                close_basis=ticket['close_basis'])


def _apply_identified_resistance(ctx, combo):
    """结案后把辨出的整组阻力写回支路投影，正式 job tick 据此供水。"""
    for i, side in enumerate(SIDES):
        branch = ctx.get('branches', side)
        branch['r'] = F(combo[i])
        ctx.put('branches', side, branch)


def test_report(ctx, data):
    """按拍报送成对读数；只受理当前安排动作下、至少一份剩余候选能产生的读数。

    接纳后按实流量扣量桶水、缩小候选范围，并返回下一拍动作或结案依据。
    任何校验失败都在 savepoint 内回滚，不扣水、不推进判定。
    """
    require(type(data) is dict, 'EXPECTED_OBJECT')
    require('ticket_id' in data and 'reading' in data, 'INVALID_FIELDS')
    require(set(data) <= {'ticket_id', 'request', 'reading'}, 'INVALID_FIELDS')
    ticket_id = identity(data['ticket_id'])
    ticket = ctx.get('water_tickets', ticket_id)
    require(ticket['status'] == 'OPEN', 'TEST_TICKET_CLOSED', ticket_id)

    physics = physics_of(ctx)
    rated = [physics['branches'][side]['rated_L_s'] for side in SIDES]
    reading = pair_value(data['reading'], 'reading', rated=rated)
    if 'request' in data:
        action = pair_value(data['request'], 'request', rated=rated)
        require(action == ticket['next_request'], 'TEST_ACTION_MISMATCH',
                f"arrangement expects {ticket['next_request']}, got {action}")
    else:
        action = list(ticket['next_request'])

    before = F(ticket['bucket_remaining_L'])
    current = [tuple(c) for c in ticket['candidates']]
    evidence = []
    groups = {}
    for combo in current:
        observed, decision = simulate_reading(physics, combo, action, before)
        key = tuple(observed)
        groups.setdefault(key, []).append(combo)
        evidence.append(dict(combo=list(combo), reading=list(key),
                             total_L_s=decision['total'], head_m=decision['head'],
                             capacity_L_s=[decision['capacity'][s] for s in SIDES],
                             unlimited_L_s=decision['unlimited'],
                             reasons=decision['reasons']))

    reported = tuple(reading)
    require(reported in groups, 'TEST_READING_CONTRADICTION',
            f'reading {list(reported)} is produced by no remaining candidate '
            f'under action {action} with bucket {before} L')

    used = F(10 * (reported[0] + reported[1]))
    after = before - used
    require(after >= 0, 'TEST_BUCKET_EXHAUSTED')
    new_combos = [list(c) for c in groups[reported]]
    shot = ticket['shots_used'] + 1
    history_entry = dict(shot=shot, request=action, reading=list(reported),
                         used_L=used, bucket_before_L=before, bucket_after_L=after)

    ctx.fact('water_test_shots', dict(ticket_id=ticket_id, **history_entry,
                                      candidates_before=[list(c) for c in current],
                                      candidates_after=new_combos, evidence=evidence))

    ticket['shots_used'] = shot
    ticket['bucket_remaining_L'] = after
    ticket['candidates'] = new_combos
    ticket['history'].append(history_entry)

    next_request = None
    identified = None
    close_basis = None
    if len(new_combos) == 1:
        identified = new_combos[0]
        ticket['status'] = 'CLOSED'
        ticket['identified'] = identified
        _apply_identified_resistance(ctx, identified)
        close_basis = dict(identified=identified,
                           deduction_rule='used_L = 10 * (flow_A + flow_B)',
                           chain=[dict(item) for item in ticket['history']])
        ticket['close_basis'] = close_basis
    else:
        node = navigate_plan(ticket['plan'], [item['reading'] for item in ticket['history']])
        next_request = list(node['request'])
        ticket['next_request'] = next_request
    ctx.put('water_tickets', ticket_id, ticket)

    return dict(ticket_id=ticket_id, shot=shot, status=ticket['status'],
                request=action, reading=list(reported), used_L=used,
                bucket_L=after, candidates=new_combos, next_request=next_request,
                identified=identified, close_basis=close_basis)


def test_show(db, scene, ticket_id=None):
    """查询试水单当前安排、逐拍读数证据与结案依据（只读）。"""
    require(db.execute('SELECT 1 FROM scenes WHERE scene_id=?', (scene,)).fetchone() is not None,
            'UNKNOWN_SCENE', scene)
    rows = db.execute('SELECT data FROM water_tickets WHERE scene_id=? ORDER BY entity_id',
                      (scene,)).fetchall()
    tickets = [json.loads(row['data']) for row in rows]
    if ticket_id is not None:
        matches = [ticket for ticket in tickets if ticket['ticket_id'] == ticket_id]
        require(matches, 'TEST_TICKET_NOT_FOUND', ticket_id)
        ticket = matches[0]
    elif len(tickets) == 1:
        ticket = tickets[0]
    else:
        return dict(code='OK', scene_id=scene, ticket_count=len(tickets),
                    tickets=[dict(ticket_id=t['ticket_id'], status=t['status'],
                                  shots_used=t['shots_used'], identified=t['identified'],
                                  bucket_remaining_L=t['bucket_remaining_L'])
                             for t in tickets])

    shot_rows = db.execute('''
        SELECT f.data AS data FROM water_test_shots f
        JOIN events e ON e.scene_id = f.scene_id AND e.request_id = f.event_id
        WHERE f.scene_id = ? ORDER BY e.sequence
    ''', (scene,)).fetchall()
    shots = [json.loads(row['data']) for row in shot_rows
             if json.loads(row['data'])['ticket_id'] == ticket['ticket_id']]
    return dict(code='OK', scene_id=scene, ticket=ticket, shots=shots)
