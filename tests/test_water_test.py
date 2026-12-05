import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction as F
from pathlib import Path

from snowmaking import water
from snowmaking.audit import audit
from snowmaking.demo import controls, joint_config

ROOT = Path(__file__).resolve().parents[1]

# 三份检修记录给出的两路阻力候选，以及班组被允许的成对请求。
CANDIDATES = [[1, 1], [1, 2], [4, 2]]
ALLOWED = [[2, 0], [0, 3], [2, 3]]
PHYSICS = dict(H0_m=F(12), b=F(1), branches={
    side: dict(r=F(1), rated_L_s=4, hmin_m=F(4)) for side in ('A', 'B')})


def scene_config(initial_L=100, r=1, name='试水联合场景'):
    return dict(name=name, mode='joint', areas=dict(A=10, B=10), water=dict(
        initial_L=initial_L, H0_m=12, b=1,
        branches={side: dict(rated_L_s=4, r=r, hmin_m=4) for side in ('A', 'B')}))


class PlanMath(unittest.TestCase):
    """用 water.py 的同一套水头/库存/分水规则核对三份阻力与两种安排。"""

    def reading(self, combo, request, bucket):
        return water.simulate_reading(PHYSICS, combo, request, F(bucket))[0]

    def test_parallel_request_at_50_distinguises_all_three(self):
        self.assertEqual([self.reading(c, [2, 3], 50) for c in CANDIDATES],
                         [[2, 3], [2, 2], [1, 2]])
        # 最费水的 (1,1) 路径恰好用掉整桶 50 L。
        self.assertEqual([10 * sum(self.reading(c, [2, 3], 50)) for c in CANDIDATES],
                         [50, 40, 30])

    def test_parallel_request_at_40_is_inventory_clamped(self):
        readings = [self.reading(c, [2, 3], 40) for c in CANDIDATES]
        self.assertEqual(readings, [[2, 2], [2, 2], [1, 2]])
        self.assertEqual([10 * sum(y) for y in readings], [40, 40, 30])

    def test_b_first_adaptive_tree_readings(self):
        # 第一拍 B=(0,3)：(1,1) 直接读 (0,3) 签认；其余两份读 (0,2)。
        for bucket in (50, 40):
            self.assertEqual(self.reading([1, 1], [0, 3], bucket), [0, 3])
            self.assertEqual(self.reading([1, 2], [0, 3], bucket), [0, 2])
            self.assertEqual(self.reading([4, 2], [0, 3], bucket), [0, 2])
        # 第二拍 A=(2,0)，第一拍已扣 20 L，余 30（50 桶）或 20（40 桶）。
        for remaining in (30, 20):
            self.assertEqual(self.reading([1, 2], [2, 0], remaining), [2, 0])
            self.assertEqual(self.reading([4, 2], [2, 0], remaining), [1, 0])

    def test_greedy_a_first_cannot_split_first_two_at_40(self):
        for combo in ([1, 1], [1, 2]):
            first = self.reading(combo, [2, 0], 40)
            self.assertEqual(first, [2, 0])
            remaining = 40 - 10 * sum(first)
            self.assertEqual(self.reading(combo, [0, 3], remaining), [0, 2])

    def test_default_plan_is_water_frugal_b_first(self):
        plan = water.build_arrangement(PHYSICS, CANDIDATES, ALLOWED, 2, 50)
        self.assertEqual(plan['kind'], 'decision')
        self.assertEqual(plan['request'], [0, 3])  # 默认把省水自适应安排交给班组
        self.assertEqual(plan['worst_water_L'], F(40))
        self.assertEqual(plan['worst_shots'], 2)
        signoffs = {tuple(s['combo']): (s['signoff_shot'],
                                        [(step['request'], step['reading']) for step in s['chain']])
                    for s in plan['signoffs']}
        self.assertEqual(signoffs[(1, 1)][0], 1)
        self.assertEqual(signoffs[(1, 1)][1], [([0, 3], [0, 3])])
        self.assertEqual(signoffs[(1, 2)][0], 2)
        self.assertEqual(signoffs[(1, 2)][1], [([0, 3], [0, 2]), ([2, 0], [2, 0])])
        self.assertEqual(signoffs[(4, 2)][0], 2)
        self.assertEqual(signoffs[(4, 2)][1], [([0, 3], [0, 2]), ([2, 0], [1, 0])])

    def test_bucket_40_keeps_plan_but_one_shot_is_refused(self):
        plan40 = water.build_arrangement(PHYSICS, CANDIDATES, ALLOWED, 2, 40)
        self.assertEqual(plan40['request'], [0, 3])
        self.assertEqual(plan40['worst_water_L'], F(40))
        self.assertIsNone(water.build_arrangement(PHYSICS, CANDIDATES, ALLOWED, 1, 40))
        one_shot_50 = water.build_arrangement(PHYSICS, CANDIDATES, ALLOWED, 1, 50)
        self.assertEqual(one_shot_50['request'], [2, 3])
        self.assertEqual(one_shot_50['worst_water_L'], F(50))
        self.assertTrue(all(s['signoff_shot'] == 1 for s in one_shot_50['signoffs']))


class WaterTestCliFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.temp = Path(tmp.name)
        self.db = str(self.temp / 'case.db')
        self.assertEqual(self.cli('init')['schema_version'], 1)

    def cli(self, *args, status=0):
        proc = subprocess.run([sys.executable, '-B', '-m', 'snowmaking', '--db', self.db, *args],
                              cwd=ROOT, text=True, capture_output=True, check=False)
        self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def cli_raw(self, *args):
        return subprocess.run([sys.executable, '-B', '-m', 'snowmaking', '--db', self.db, *args],
                             cwd=ROOT, text=True, capture_output=True, check=False)

    def write(self, name, payload):
        path = self.temp / f'{name}.json'
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    @staticmethod
    def envelope(event, version, data, scene='s', tick=None):
        payload = dict(scene_id=scene, request_id=event, expected_version=version, data=data)
        if tick is not None:
            payload['tick'] = tick
        return payload

    def send(self, command, name, payload, status=0):
        path = self.write(name, payload)
        receipt = self.cli(*command, '--input', str(path), status=status)
        return receipt, path

    def load_joint(self, scene='s', config=None):
        receipt, path = self.send(['load'], f'{scene}-load',
                                  self.envelope('load', 0, config or scene_config(), scene=scene))
        self.assertEqual(receipt['code'], 'OK', receipt)
        self.assertEqual(receipt['version'], 1)
        return receipt, path

    def ticket_spec(self, bucket=40, shots=2):
        return dict(ticket_id='t1', candidates=CANDIDATES, bucket_L=bucket,
                    requests=ALLOWED, max_shots=shots)

    def ticket_row(self, scene='s', ticket='t1'):
        with sqlite3.connect(self.db) as db:
            row = db.execute('SELECT data FROM water_tickets WHERE scene_id=? AND entity_id=?',
                             (scene, ticket)).fetchone()
        self.assertIsNotNone(row, 'water_tickets projection missing')
        return json.loads(row[0])

    def test_narrative_40l_sequence_reopen_resend_and_formal_shot(self):
        self.load_joint(scene='s', config=scene_config(initial_L=100, r=1))

        # 开单：默认交班组 B 先试的自适应安排，40 L 内最坏支出 40 L。
        opened, open_path = self.send(['water-test', 'open'], 'open',
                                      self.envelope('open', 1, self.ticket_spec(40, 2)))
        self.assertEqual(opened['code'], 'OK', opened)
        plan = opened['result']['arrangement']
        self.assertEqual(opened['result']['next_request'], [0, 3])
        self.assertEqual(opened['result']['worst_water_L'], '40')
        self.assertEqual(opened['result']['worst_shots'], 2)
        self.assertEqual([(s['combo'], s['signoff_shot']) for s in opened['result']['signoffs']],
                         [([1, 1], 1), ([1, 2], 2), ([4, 2], 2)])
        self.assertEqual(plan['request'], [0, 3])
        self.assertEqual(plan['worst_water_L'], '40')
        self.assertEqual(plan['worst_shots'], 2)
        self.assertEqual([(s['combo'], s['signoff_shot']) for s in plan['signoffs']],
                         [([1, 1], 1), ([1, 2], 2), ([4, 2], 2)])

        # 第一拍报 (0,2)：只剩 (1,2)/(4,2)，扣 20 L，下一拍 A=(2,0)。
        r1, r1_path = self.send(['water-test', 'report'], 'read-1', self.envelope(
            'read-1', 2, dict(ticket_id='t1', request=[0, 3], reading=[0, 2])))
        self.assertEqual(r1['code'], 'OK', r1)
        d1 = r1['result']
        self.assertEqual((d1['shot'], d1['status'], d1['used_L'], d1['bucket_L']),
                         (1, 'OPEN', '20', '20'))
        self.assertEqual(d1['candidates'], [[1, 2], [4, 2]])
        self.assertEqual(d1['next_request'], [2, 0])

        # 第二拍报 (1,0)：辨出整组 (4,2)，桶里剩 10 L，立即结案。
        r2_payload = self.envelope('read-2', 3,
                                   dict(ticket_id='t1', request=[2, 0], reading=[1, 0]))
        r2_path = self.write('read-2', r2_payload)
        proc = self.cli_raw('water-test', 'report', '--input', str(r2_path))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        r2_stdout = proc.stdout
        r2 = json.loads(r2_stdout)
        d2 = r2['result']
        self.assertEqual((d2['status'], d2['identified'], d2['bucket_L']),
                         ('CLOSED', [4, 2], '10'))
        self.assertIsNone(d2['next_request'])
        self.assertEqual([item['reading'] for item in d2['close_basis']['chain']],
                         [[0, 2], [1, 0]])

        # 关闭再打开数据库（新进程只读查询），结案依据可查。
        shown = self.cli('water-test', 'show', '--scene', 's', '--ticket', 't1')
        self.assertEqual(shown['code'], 'OK')
        self.assertEqual((shown['ticket']['status'], shown['ticket']['identified'],
                         shown['ticket']['bucket_remaining_L'], len(shown['shots'])),
                         ('CLOSED', [4, 2], '10', 2))
        self.assertEqual([shot['reading'] for shot in shown['shots']], [[0, 2], [1, 0]])

        # 重送最后一张读数单（同 request_id、同规范化内容）取回原回执，不重复扣水。
        again = self.cli_raw('water-test', 'report', '--input', str(r2_path))
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertEqual(again.stdout, r2_stdout)
        ticket = self.ticket_row()
        self.assertEqual(ticket['bucket_remaining_L'], '10')
        self.assertEqual(ticket['shots_used'], 2)

        # 结案已把辨出的整组阻力写回支路；正式池仍是未被动过的 100 L。
        water_state = self.cli('water', 'show', '--scene', 's')['state']
        self.assertEqual(water_state['reservoirs']['pool']['remaining_L'], '100')
        self.assertEqual((water_state['branches']['A']['r'], water_state['branches']['B']['r']),
                         ('4', '2'))

        # 正式造雪：仅 A 枪、8 kg 任务、−4°C/100%/无风、A 全开请求 4、供气 3。
        start, _ = self.send(['job', 'start'], 'start',
                             self.envelope('start', 4, dict(job_id='j8', target_kg=8, guns=['A'])))
        self.assertEqual(start['code'], 'OK', start)
        tick_data = dict(weather=dict(T=-4, RH=100, w=0),
                         guns=dict(A=dict(q=4, a=1, air_kg=3),
                                   B=dict(q=0, a=1, air_kg=0)))
        tick, _ = self.send(['job', 'tick'], 'tick1',
                            self.envelope('tick1', 5, tick_data, tick=1))
        self.assertEqual(tick['code'], 'OK', tick)
        result = tick['result']
        water = result['water']
        shot_a = result['shots']['A']
        self.assertEqual((water['after_L'], water['out_L']), ('90', '10'))
        self.assertEqual((water['branches']['A']['flow_L_s'],
                          water['branches']['A']['water_L']), ('1', '10'))
        self.assertEqual(water['branches']['B']['flow_L_s'], '0')
        self.assertEqual((shot_a['solid_kg'], shot_a['liquid_kg'], shot_a['state']),
                         ('8', '2', 'READY'))
        self.assertEqual(result['slope']['landed_solid_kg'], '8')
        self.assertEqual((result['job']['state'], result['job']['landed_kg'],
                          result['job']['remaining_kg']), ('COMPLETE', '8', '0'))
        self.assertEqual(self.cli('water', 'show', '--scene', 's')['state']
                         ['reservoirs']['pool']['remaining_L'], '90')
        guns = self.cli('gun', 'show', '--scene', 's')['state']['guns']
        self.assertEqual(guns['A']['state'], 'READY')

        # 原有审计入口重放含试水单的账：事件/投影/事实逐实体比对 + 质量守恒。
        audited = self.cli('audit')
        self.assertEqual(audited['code'], 'OK', audited)
        self.assertEqual(audited['replayed_events'], 6)
        self.assertEqual(audited['balances']['s'], dict(
            initial_kg='100', external_kg='0', pool_kg='90', cells_kg='10',
            outlets_and_offsite_kg='0', runoff_kg='0'))
        self.assertEqual(audit(self.db)['code'], 'OK')

    def test_rejected_open_errors_duplicates_and_blocked_tick(self):
        # 40 L + 一拍：不存在可辨安排，拒绝开单；库中不留试水单。
        self.load_joint(scene='noplan', config=scene_config())
        bad_open, _ = self.send(['water-test', 'open'], 'open-noplan',
                                self.envelope('open-bad', 1, self.ticket_spec(40, 1),
                                              scene='noplan'), status=2)
        self.assertEqual(bad_open['code'], 'TEST_PLAN_IMPOSSIBLE')
        with sqlite3.connect(self.db) as db:
            self.assertFalse(db.execute(
                'SELECT 1 FROM water_tickets WHERE scene_id=?', ('noplan',)).fetchone())
            self.assertEqual(db.execute(
                "SELECT accepted FROM events WHERE scene_id='noplan' AND request_id='open-bad'")
                .fetchone()[0], 0)

        # 50 L + 一拍时并试 (2,3) 是唯一的一拍安排，开单成功。
        self.load_joint(scene='one', config=scene_config())
        one_shot, _ = self.send(['water-test', 'open'], 'open-one',
                                self.envelope('open', 1, self.ticket_spec(50, 1), scene='one'))
        self.assertEqual(one_shot['code'], 'OK', one_shot)
        self.assertEqual(one_shot['result']['arrangement']['request'], [2, 3])
        self.assertEqual(one_shot['result']['arrangement']['worst_water_L'], '50')

        # 错误动作、矛盾读数、重复报送、结案后报送都不得扣水或跳过判定。
        self.load_joint(scene='err', config=scene_config(initial_L=50))
        opened, _ = self.send(['water-test', 'open'], 'open-err',
                              self.envelope('open', 1, self.ticket_spec(50, 2), scene='err'))
        self.assertEqual(opened['code'], 'OK', opened)

        wrong_action, _ = self.send(['water-test', 'report'], 'bad-action', self.envelope(
            'bad-action', 2, dict(ticket_id='t1', request=[2, 3], reading=[2, 3]), scene='err'),
            status=2)
        self.assertEqual(wrong_action['code'], 'TEST_ACTION_MISMATCH')
        contradiction, _ = self.send(['water-test', 'report'], 'bad-read', self.envelope(
            'bad-read', 2, dict(ticket_id='t1', request=[0, 3], reading=[1, 3]), scene='err'),
            status=2)
        self.assertEqual(contradiction['code'], 'TEST_READING_CONTRADICTION')

        r1, r1_path = self.send(['water-test', 'report'], 'r1-err', self.envelope(
            'r1', 2, dict(ticket_id='t1', request=[0, 3], reading=[0, 2]), scene='err'))
        self.assertEqual(r1['code'], 'OK', r1)
        self.assertEqual(r1['result']['bucket_L'], '30')
        # 同一请求 ID 重送取回原回执。
        self.assertEqual(self.cli('water-test', 'report', '--input', str(r1_path)), r1)
        # 同一张读数单换一个请求 ID 再报：动作已推进，按报错动作拒绝。
        dup, _ = self.send(['water-test', 'report'], 'dup', self.envelope(
            'dup', 3, dict(ticket_id='t1', request=[0, 3], reading=[0, 2]), scene='err'),
            status=2)
        self.assertEqual(dup['code'], 'TEST_ACTION_MISMATCH')
        bad_node, _ = self.send(['water-test', 'report'], 'bad2', self.envelope(
            'bad2', 3, dict(ticket_id='t1', request=[2, 0], reading=[2, 2]), scene='err'),
            status=2)
        self.assertEqual(bad_node['code'], 'TEST_READING_CONTRADICTION')

        r2, _ = self.send(['water-test', 'report'], 'r2-err', self.envelope(
            'r2', 3, dict(ticket_id='t1', request=[2, 0], reading=[1, 0]), scene='err'))
        self.assertEqual(r2['result']['status'], 'CLOSED')
        self.assertEqual(r2['result']['bucket_L'], '20')
        after_close, _ = self.send(['water-test', 'report'], 'after', self.envelope(
            'after', 4, dict(ticket_id='t1', request=[2, 0], reading=[1, 0]), scene='err'),
            status=2)
        self.assertEqual(after_close['code'], 'TEST_TICKET_CLOSED')

        with sqlite3.connect(self.db) as db:
            # 只有两次有效报送留下拍分录与扣账。
            self.assertEqual(db.execute(
                'SELECT COUNT(*) FROM water_test_shots WHERE scene_id=?', ('err',)).fetchone()[0], 2)
            ticket = json.loads(db.execute(
                'SELECT data FROM water_tickets WHERE scene_id=?', ('err',)).fetchone()[0])
            self.assertEqual((ticket['status'], ticket['bucket_remaining_L'],
                              ticket['shots_used'], ticket['identified']),
                             ('CLOSED', '20', 2, [4, 2]))

        # 未结案的单拦住带正喷量的 job tick；零请求拍仍可推进。
        self.load_joint(scene='block', config=scene_config(initial_L=100))
        self.send(['water-test', 'open'], 'open-block',
                  self.envelope('open', 1, self.ticket_spec(40, 2), scene='block'))
        start, _ = self.send(['job', 'start'], 'start-block',
                              self.envelope('start', 2, dict(job_id='j', target_kg=8, guns=['A']),
                                            scene='block'))
        self.assertEqual(start['code'], 'OK', start)
        tick_data = dict(weather=dict(T=-4, RH=100, w=0),
                         guns=dict(A=dict(q=4, a=1, air_kg=3),
                                   B=dict(q=0, a=1, air_kg=0)))
        blocked, _ = self.send(['job', 'tick'], 'tick-block',
                                self.envelope('tick-block', 3, tick_data, scene='block', tick=1),
                                status=2)
        self.assertEqual(blocked['code'], 'WATER_TEST_OPEN')
        with sqlite3.connect(self.db) as db:
            scene_row = db.execute('SELECT version,tick FROM scenes WHERE scene_id=?',
                                   ('block',)).fetchone()
            self.assertEqual(scene_row, (3, 0))  # 被拦拍不推进版本与正式拍号
            self.assertEqual(db.execute(
                'SELECT COUNT(*) FROM job_ticks WHERE scene_id=?', ('block',)).fetchone()[0], 0)
            self.assertEqual(db.execute(
                'SELECT COUNT(*) FROM water_steps WHERE scene_id=?', ('block',)).fetchone()[0], 0)
            pool = json.loads(db.execute(
                'SELECT data FROM reservoirs WHERE scene_id=? AND entity_id=?',
                ('block', 'pool')).fetchone()[0])
            self.assertEqual(pool['remaining_L'], '100')
            ticket = json.loads(db.execute(
                'SELECT data FROM water_tickets WHERE scene_id=?', ('block',)).fetchone()[0])
            self.assertEqual((ticket['status'], ticket['bucket_remaining_L']), ('OPEN', '40'))

        zero_data = dict(weather=dict(T=-4, RH=100, w=0),
                         guns=dict(A=dict(q=0, a=1, air_kg=3), B=dict(q=0, a=1, air_kg=0)))
        zero_tick, _ = self.send(['job', 'tick'], 'tick-zero',
                                  self.envelope('tick-zero', 3, zero_data, scene='block', tick=1))
        self.assertEqual(zero_tick['code'], 'OK', zero_tick)
        self.assertEqual(zero_tick['result']['water']['out_L'], '0')

        # 走完试水单后拦截解除，正式拍按 (4,2) 只送 10 L 并完成 8 kg 任务。
        br1, _ = self.send(['water-test', 'report'], 'br1', self.envelope(
            'br1', 4, dict(ticket_id='t1', request=[0, 3], reading=[0, 2]), scene='block'))
        self.assertEqual(br1['code'], 'OK', br1)
        br2, _ = self.send(['water-test', 'report'], 'br2', self.envelope(
            'br2', 5, dict(ticket_id='t1', request=[2, 0], reading=[1, 0]), scene='block'))
        self.assertEqual(br2['result']['identified'], [4, 2])
        go, _ = self.send(['job', 'tick'], 'tick-go',
                           self.envelope('tick-go', 6, tick_data, scene='block', tick=2))
        self.assertEqual(go['code'], 'OK', go)
        self.assertEqual((go['result']['water']['after_L'],
                          go['result']['shots']['A']['water_kg'],
                          go['result']['job']['state']), ('90', '10', 'COMPLETE'))

        audited = self.cli('audit')
        self.assertEqual(audited['code'], 'OK', audited)
        self.assertEqual(audited['balances']['block']['pool_kg'], '90')
        self.assertEqual(audited['balances']['block']['cells_kg'], '10')

    def test_legacy_scene_without_ticket_replays_original_requests_and_receipts(self):
        # 未登记试水单的旧联合场景：原有请求与回执数值保持基线行为。
        self.load_joint(scene='legacy', config=joint_config('旧联合场景'))
        start, _ = self.send(['job', 'start'], 'start',
                             self.envelope('start', 1, dict(job_id='morning', target_kg=32,
                                                            guns=['A']), scene='legacy'))
        self.assertEqual(start['code'], 'OK', start)
        first, _ = self.send(['job', 'tick'], 'first',
                              self.envelope('first', 2, controls(air=1), scene='legacy', tick=1))
        self.assertEqual(first['code'], 'OK', first)
        result = first['result']
        self.assertEqual((result['water']['after_L'],
                          result['water']['branches']['A']['flow_L_s'],
                          result['water']['branches']['A']['water_L']), ('160', '4', '40'))
        self.assertEqual((result['shots']['A']['solid_kg'], result['shots']['A']['liquid_kg'],
                          result['shots']['A']['state']), ('5', '35', 'ICED'))
        self.assertEqual((result['job']['state'], result['job']['remaining_kg']),
                         ('PAUSED', '27'))
        # 旧场景没有试水单，查询应明确报无单。
        missing = self.cli('water-test', 'show', '--scene', 'legacy', '--ticket', 't1', status=2)
        self.assertEqual(missing['code'], 'TEST_TICKET_NOT_FOUND')
        # 原审计入口重放三条旧事件并逐字节比对回执、核对全期守恒。
        audited = self.cli('audit')
        self.assertEqual(audited['code'], 'OK', audited)
        self.assertEqual(audited['replayed_events'], 3)
        self.assertEqual(audited['balances']['legacy']['runoff_kg'], '135/4')
        self.assertEqual(audit(self.db)['replayed_events'], 3)

    def test_counterfactual_loaded_r1_would_freeze_a(self):
        # 题目给出的反例：试水虽结案，正式拍若仍按加载时 A 路阻力 1 供水，
        # 同样的 8 kg / A 全开 / 供气 3 第一拍会实送 40 L、打出 25 kg 液体，
        # A 结冰、任务暂停。本测试锁定该后果，反衬结案写回 (4,2) 的必要。
        self.load_joint(scene='cf', config=scene_config(initial_L=100, r=1))
        start, _ = self.send(['job', 'start'], 'start-cf', self.envelope(
            'start', 1, dict(job_id='j8', target_kg=8, guns=['A']), scene='cf'))
        self.assertEqual(start['code'], 'OK', start)
        tick_data = dict(weather=dict(T=-4, RH=100, w=0),
                         guns=dict(A=dict(q=4, a=1, air_kg=3),
                                   B=dict(q=0, a=1, air_kg=0)))
        tick, _ = self.send(['job', 'tick'], 'tick-cf',
                            self.envelope('tick', 2, tick_data, scene='cf', tick=1))
        self.assertEqual(tick['code'], 'OK', tick)
        result = tick['result']
        self.assertEqual(result['water']['branches']['A']['water_L'], '40')
        self.assertEqual((result['shots']['A']['solid_kg'], result['shots']['A']['liquid_kg'],
                          result['shots']['A']['state']), ('15', '25', 'ICED'))
        self.assertEqual(result['job']['state'], 'PAUSED')
        self.assertEqual(self.cli('audit')['code'], 'OK')

    def test_ticket_can_be_registered_inside_joint_load(self):
        # 题面“在加载时登记一张试水单”：load 的 data 附带 water_test 段，
        # 加载成功即完成开单与安排合成，后续读数版本号从 1 起。
        config = scene_config(initial_L=100)
        config['water_test'] = self.ticket_spec(40, 2)
        loaded, _ = self.send(['load'], 'load-embed',
                              self.envelope('load', 0, config, scene='embed'))
        self.assertEqual(loaded['code'], 'OK', loaded)
        ticket = self.ticket_row(scene='embed')
        self.assertEqual((ticket['status'], ticket['next_request'],
                          ticket['bucket_remaining_L']), ('OPEN', [0, 3], '40'))
        r1, _ = self.send(['water-test', 'report'], 'er1', self.envelope(
            'r1', 1, dict(ticket_id='t1', request=[0, 3], reading=[0, 2]), scene='embed'))
        self.assertEqual(r1['result']['candidates'], [[1, 2], [4, 2]])
        r2, _ = self.send(['water-test', 'report'], 'er2', self.envelope(
            'r2', 2, dict(ticket_id='t1', request=[2, 0], reading=[1, 0]), scene='embed'))
        self.assertEqual((r2['result']['status'], r2['result']['identified'],
                          r2['result']['bucket_L']), ('CLOSED', [4, 2], '10'))
        audited = self.cli('audit')
        self.assertEqual(audited['code'], 'OK', audited)
        self.assertEqual(audited['replayed_events'], 3)

        # 加载时登记的安排无解（40 L、一拍）：整次 load 被拒，场景与单都不落库。
        bad_config = scene_config()
        bad_config['water_test'] = self.ticket_spec(40, 1)
        rejected, _ = self.send(['load'], 'load-embed-bad',
                                self.envelope('load', 0, bad_config, scene='embedbad'), status=2)
        self.assertEqual(rejected['code'], 'TEST_PLAN_IMPOSSIBLE')
        with sqlite3.connect(self.db) as db:
            self.assertFalse(db.execute('SELECT 1 FROM scenes WHERE scene_id=?',
                                        ('embedbad',)).fetchone())
            self.assertFalse(db.execute('SELECT 1 FROM water_tickets WHERE scene_id=?',
                                        ('embedbad',)).fetchone())


if __name__ == '__main__':
    unittest.main(verbosity=2)
