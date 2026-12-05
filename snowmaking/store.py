import hashlib
import json
import sqlite3
from pathlib import Path

from . import gun, job, slope, water
from .values import SIDES, dumps, fields, identity, integer, require, Rejected

PROJECTIONS = {
    'water': ('reservoirs', 'branches', 'water_tickets'),
    'gun': ('guns', 'gun_incidents'),
    'slope': ('slope_cells',),
    'job': ('snow_jobs',),
}
FACTS = {
    'water': ('water_steps', 'water_test_tickets', 'water_test_shots'),
    'gun': ('weather_steps', 'shot_steps', 'repair_receipts'),
    'slope': ('deposition_entries', 'runoff_entries', 'melt_entries', 'pack_receipts', 'external_deposits'),
    'job': ('job_ticks', 'job_transitions'),
}
HANDLERS = {
    'water step': water.step, 'water test open': water.test_open,
    'water test report': water.test_report,
    'gun step': gun.step, 'gun repair': gun.repair,
    'slope step': slope.step, 'slope pack': slope.pack, 'job start': job.start,
    'job tick': job.tick, 'job resume': job.resume, 'job cancel': job.cancel,
}
STEPS = {'water step', 'gun step', 'slope step', 'job tick'}
PROJECTION_TABLES = tuple(table for tables in PROJECTIONS.values() for table in tables)
FACT_TABLES = tuple(table for tables in FACTS.values() for table in tables)


def connect(path, readonly=False):
    location = Path(path).resolve().as_uri() + '?mode=ro' if readonly else path
    connection = sqlite3.connect(location, uri=readonly, timeout=5, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA foreign_keys=ON')
    return connection


def initialize(db):
    with db:
        db.executescript('''
        BEGIN IMMEDIATE;
        CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY CHECK(version=1));
        INSERT OR IGNORE INTO schema_version VALUES (1);
        CREATE TABLE IF NOT EXISTS scenes (
            scene_id TEXT PRIMARY KEY, mode TEXT NOT NULL, name TEXT NOT NULL,
            configuration TEXT NOT NULL, version INTEGER NOT NULL, tick INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS events (
            sequence INTEGER PRIMARY KEY, scene_id TEXT NOT NULL, request_id TEXT NOT NULL,
            action TEXT NOT NULL, fingerprint TEXT NOT NULL, input TEXT NOT NULL,
            accepted INTEGER NOT NULL CHECK(accepted IN (0,1)), receipt TEXT NOT NULL,
            UNIQUE(scene_id,request_id)
        );
        CREATE TABLE IF NOT EXISTS steps (
            scene_id TEXT NOT NULL REFERENCES scenes, tick INTEGER NOT NULL, event_id TEXT NOT NULL,
            PRIMARY KEY(scene_id,tick), FOREIGN KEY(scene_id,event_id) REFERENCES events(scene_id,request_id)
                DEFERRABLE INITIALLY DEFERRED
        );
        ''')
        for table in PROJECTION_TABLES + FACT_TABLES:
            key = 'PRIMARY KEY(scene_id,event_id,entity_id)' if table in FACT_TABLES else 'PRIMARY KEY(scene_id,entity_id)'
            db.execute(f'''CREATE TABLE IF NOT EXISTS {table} (
                scene_id TEXT NOT NULL REFERENCES scenes, entity_id TEXT NOT NULL,
                event_id TEXT NOT NULL, tick INTEGER NOT NULL, data TEXT NOT NULL, {key},
                FOREIGN KEY(scene_id,event_id) REFERENCES events(scene_id,request_id)
                    DEFERRABLE INITIALLY DEFERRED
            )''')
        db.commit()


class Context:
    def __init__(self, db, scene, event=None, tick=0, checkpoint=None):
        self.db, self.scene, self.event, self.tick = db, scene, event, tick
        self.checkpoint = checkpoint or (lambda point: None)

    def put(self, table, key, data):
        assert table in PROJECTION_TABLES
        self.db.execute(f'''INSERT INTO {table} VALUES (?,?,?,?,?)
            ON CONFLICT(scene_id,entity_id) DO UPDATE SET
            event_id=excluded.event_id,tick=excluded.tick,data=excluded.data''',
                        (self.scene, key, self.event, self.tick, dumps(data)))

    def fact(self, table, data, key='-'):
        assert table in FACT_TABLES
        self.db.execute(f'INSERT INTO {table} VALUES (?,?,?,?,?)',
                        (self.scene, key, self.event, self.tick, dumps(data)))

    def rows(self, table):
        assert table in PROJECTION_TABLES
        rows = self.db.execute(f'SELECT entity_id,data FROM {table} WHERE scene_id=? ORDER BY entity_id',
                               (self.scene,))
        return {row['entity_id']: json.loads(row['data']) for row in rows}

    def get(self, table, key):
        assert table in PROJECTION_TABLES
        row = self.db.execute(f'SELECT data FROM {table} WHERE scene_id=? AND entity_id=?',
                              (self.scene, key)).fetchone()
        require(row is not None, 'INVALID_REFERENCE', f'{table}/{key}')
        return json.loads(row['data'])


def scene_row(db, scene):
    return db.execute('SELECT * FROM scenes WHERE scene_id=?', (scene,)).fetchone()


def load(ctx, data):
    require('mode' in data, 'INVALID_FIELDS')
    mode = data['mode']
    require(mode in ('joint', 'water', 'gun', 'slope'), 'INVALID_MODE')
    sections = ('water', 'areas') if mode == 'joint' else {
        'water': ('water',), 'gun': ('guns',), 'slope': ('areas',),
    }[mode]
    required = ('mode', 'name', *sections)
    # 联合场景可在加载时附带 water_test 段，加载即登记一张试水单并合成安排。
    optional = ('water_test',) if mode == 'joint' else ()
    require(type(data) is dict and all(key in data for key in required)
            and set(data) <= set(required + optional), 'INVALID_FIELDS',
            f'Expected fields: {", ".join(required + optional)}')
    name = identity(data['name'])
    ctx.db.execute('INSERT INTO scenes VALUES(?,?,?,?,0,0)', (ctx.scene, mode, name, dumps(data)))
    if mode in ('joint', 'water'):
        water.configure(ctx, data['water'])
    if mode == 'joint':
        gun.configure(ctx, {side: branch['rated_L_s'] for side, branch in ctx.rows('branches').items()})
        fields(data['areas'], *SIDES)
    if mode == 'gun':
        require(type(data['guns']) is dict and len(data['guns']) == 1
                and set(data['guns']) <= set(SIDES), 'INVALID_GUN_BENCH')
        gun.configure(ctx, data['guns'])
    if mode in ('joint', 'slope'):
        slope.configure(ctx, data['areas'])
    if mode == 'joint' and 'water_test' in data:
        water.test_open(ctx, data['water_test'])
    return dict(mode=mode, name=name)


def execute(db, action, request, checkpoint=None):
    require(action in HANDLERS or action == 'load', 'UNKNOWN_ACTION')
    require(type(request) is dict, 'EXPECTED_OBJECT')
    fields(request, 'scene_id', 'request_id', 'expected_version', 'data',
           *(['tick'] if action in STEPS else []))
    scene, event = identity(request['scene_id']), identity(request['request_id'])
    expected = integer(request['expected_version'])
    step = integer(request['tick'], 1) if action in STEPS else None
    require(type(request['data']) is dict, 'EXPECTED_OBJECT')
    encoded = dumps(request)
    fingerprint = hashlib.sha256(dumps([action, request]).encode()).hexdigest()
    db.execute('BEGIN IMMEDIATE')
    try:
        previous = db.execute('SELECT fingerprint,receipt FROM events WHERE scene_id=? AND request_id=?',
                              (scene, event)).fetchone()
        if previous is not None:
            require(previous['fingerprint'] == fingerprint, 'REQUEST_CONFLICT')
            result = json.loads(previous['receipt'])
            db.commit()
            return result
        current = scene_row(db, scene)
        version, tick = (current['version'], current['tick']) if current else (0, 0)
        db.execute('SAVEPOINT domain')
        try:
            ctx = Context(db, scene, event, tick if step is None else step, checkpoint)
            if action == 'load':
                require(current is None, 'SCENE_EXISTS')
                require(expected == 0, 'VERSION_CONFLICT')
                data = load(ctx, request['data'])
            else:
                require(current is not None, 'UNKNOWN_SCENE')
                component = action.split()[0]
                mode_ok = current['mode'] == ('joint' if component == 'job' else component)
                if not mode_ok and action.startswith('water test '):
                    # 试水单在联合场景（或清水台架）内办理，沿用该场景泵与支路参数。
                    mode_ok = current['mode'] in ('joint', 'water')
                if not mode_ok and current['mode'] == 'joint' and action in ('gun repair', 'slope pack'):
                    mode_ok = True
                require(mode_ok, 'MODE_MISMATCH')
                if step is not None:
                    require(step > tick, 'TICK_ALREADY_SETTLED')
                require(expected == version, 'VERSION_CONFLICT')
                require(version < 10**9, 'VERSION_EXHAUSTED')
                if step is not None:
                    require(step == tick+1, 'NONSEQUENTIAL_TICK')
                    db.execute('INSERT INTO steps VALUES (?,?,?)', (scene, step, event))
                data = HANDLERS[action](ctx, request['data'])
            db.execute('UPDATE scenes SET version=?,tick=? WHERE scene_id=?', (version+1, ctx.tick, scene))
            result = dict(code='OK', scene_id=scene, evidence_id=event, version=version+1,
                          tick=ctx.tick, result=data)
        except Rejected as error:
            db.execute('ROLLBACK TO domain')
            result = dict(code=error.code, detail=str(error), scene_id=scene, evidence_id=event,
                          version=version, tick=tick)
        db.execute('RELEASE domain')
        receipt = dumps(result)
        db.execute('INSERT INTO events(scene_id,request_id,action,fingerprint,input,accepted,receipt) '
                   'VALUES (?,?,?,?,?,?,?)', (scene, event, action, fingerprint, encoded,
                                              int(result['code'] == 'OK'), receipt))
        db.commit()
        return json.loads(receipt)
    except BaseException:
        db.rollback()
        raise


def snapshot(db, component, scene, tick=None, cells=None, target=None):
    db.execute('BEGIN')
    try:
        current = scene_row(db, scene)
        require(current is not None, 'UNKNOWN_SCENE')
        require(current['mode'] in ('joint', component), 'MODE_MISMATCH')
        ctx = Context(db, scene)
        result = dict(code='OK', scene_id=scene, version=current['version'], tick=current['tick'])
        if cells is not None:
            result['result'] = slope.check(ctx, cells, target)
            return result
        result['configuration'] = json.loads(current['configuration'])
        result['state'] = {table: ctx.rows(table) for table in PROJECTIONS[component]}
        result['facts'] = {}
        for table in FACTS[component]:
            rows = db.execute(f'''SELECT f.*, e.input, e.action, e.sequence, s.event_id AS step_event
                FROM {table} f JOIN events e ON e.scene_id=f.scene_id AND e.request_id=f.event_id
                LEFT JOIN steps s ON s.scene_id=f.scene_id AND s.tick=f.tick
                WHERE f.scene_id=? AND (? IS NULL OR f.tick=?) ORDER BY e.sequence,f.entity_id''',
                              (scene, tick, tick))
            facts = []
            for row in rows:
                item = dict(row)
                item['input'] = json.loads(item['input'])
                item['data'] = json.loads(item['data'])
                if item['step_event']:
                    link = db.execute('SELECT data FROM job_ticks WHERE scene_id=? AND event_id=?',
                                      (scene, item['step_event'])).fetchone()
                    if link:
                        item['job_id'] = json.loads(link['data'])['job_id']
                facts.append(item)
            result['facts'][table] = facts
        return result
    finally:
        db.rollback()
