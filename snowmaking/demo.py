import json
from fractions import Fraction

from .slope import assess
from .store import execute, scene_row, snapshot
from .values import SIDES, dumps


def joint_config(name):
    return dict(name=name, mode='joint', areas=dict(A=10, B=10), water=dict(
        initial_L=200, H0_m=12, b=1,
        branches={side: dict(rated_L_s=4, r=1, hmin_m=4) for side in SIDES}))


def controls(q=4, a=1, air=10, b=0, T=-4, w=0):
    return dict(weather=dict(T=T, RH=100, w=w), guns=dict(A=dict(q=q, a=a, air_kg=air),
                                                         B=dict(q=b, a=1, air_kg=10)))


class SimulatedInterruption(RuntimeError):
    pass


def interrupt(point):
    if point == 'after_water_update':
        raise SimulatedInterruption(point)


def demo(db):
    output = {}
    for group in ('alpha', 'beta', 'gamma'):
        for failure in (False, True):
            label = group + ('-recovery' if failure else '-normal')
            scene = 'demo-' + label
            version = 0
            results = {}

            def run(key, action, data, tick=None, code='OK', checkpoint=None):
                nonlocal version
                request = dict(scene_id=scene, request_id=key, expected_version=version, data=data)
                if tick is not None:
                    request['tick'] = tick
                result = execute(db, action, request, checkpoint)
                if result['code'] != code:
                    raise RuntimeError(f'{scene}/{key}: {result}')
                version = result['version']
                results[key] = result
                return result

            run('load', 'load', joint_config(scene))
            dual = group == 'alpha'
            run('start', 'job start', dict(job_id='first', target_kg=40 if dual else 32,
                                          guns=list(SIDES) if dual else ['A']))
            run('first', 'job tick', controls(b=4 if dual else 0,
                a='0.25' if dual and failure else 1, air=1 if group == 'beta' and failure else 10,
                w=1 if group == 'gamma' and failure else 0), 1)
            if failure and group in ('alpha', 'beta'):
                if dual:
                    run('stale-repair', 'gun repair', dict(gun='A', generation=0, dry=True, clear=True),
                        code='STALE_GENERATION')
                run('repair', 'gun repair', dict(gun='A', generation=1, dry=True, clear=True))
                if dual:
                    run('premature', 'job tick', controls(b=4), 2, code='REQUEST_NOT_AUTHORIZED')
                run('resume', 'job resume', dict(job_id='first'))
                if group == 'beta' and scene_row(db, scene)['tick'] == 1:
                    try:
                        run('second', 'job tick', controls(), 2, checkpoint=interrupt)
                    except SimulatedInterruption:
                        pass
                    assert scene_row(db, scene)['tick'] == 1
                    assert db.execute('SELECT 1 FROM events WHERE scene_id=? AND request_id=?',
                                      (scene, 'second')).fetchone() is None
                run('second', 'job tick', controls(b=4 if dual else 0), 2)
            if group == 'gamma':
                cells = list(SIDES) if failure else ['A']
                run('pack', 'slope pack', dict(cells=cells))
                packed = {cell: row['after'] for cell, row in results['pack']['result'].items()}
                results['initial_check'] = assess(packed, Fraction(1, 100))
                if failure:
                    run('warm', 'job tick', controls(q=0, T=2), 2)
                    run('restart', 'job start', dict(job_id='supplement', target_kg=32, guns=['A']))
                    run('supplement', 'job tick', controls(w=1), 3)
                    run('repack', 'slope pack', dict(cells=cells))
                results['current_check'] = snapshot(db, 'slope', scene, cells=cells, target='0.01')['result']
            output[label] = results
    return json.loads(dumps(dict(code='OK', scenes=output)))
