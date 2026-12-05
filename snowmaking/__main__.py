import argparse
from contextlib import closing
import sqlite3
from pathlib import Path

from .audit import audit
from .demo import demo
from . import water
from .store import connect, execute, initialize, snapshot
from .values import dumps, integer, read_json, Rejected


class JsonParser(argparse.ArgumentParser):
    def error(self, message):
        raise Rejected('INVALID_ARGUMENTS', message)


def parser():
    root = JsonParser(prog='python -B -m snowmaking', description='雪脊工簿 · 合成造雪演练')
    root.add_argument('--db', default='snowmaking.sqlite')
    commands = root.add_subparsers(dest='component', required=True)
    for name in ('init', 'demo', 'audit'):
        commands.add_parser(name)
    commands.add_parser('load').add_argument('--input', required=True, type=Path)
    for name, verbs in {'water': ('step', 'show'), 'gun': ('step', 'repair', 'show'),
                         'slope': ('step', 'pack', 'check', 'show'),
                         'job': ('start', 'tick', 'resume', 'cancel', 'show')}.items():
        group = commands.add_parser(name).add_subparsers(dest='verb', required=True)
        for verb in verbs:
            child = group.add_parser(verb)
            if verb in ('check', 'show'):
                child.add_argument('--scene', required=True)
                if verb == 'show':
                    child.add_argument('--tick', type=int)
                else:
                    child.add_argument('--cells', nargs='+', required=True)
                    child.add_argument('--target', required=True)
            else:
                child.add_argument('--input', required=True, type=Path)
    test_group = commands.add_parser('water-test', help='试水单：开单、报读数、查结案依据')\
        .add_subparsers(dest='verb', required=True)
    for verb in ('open', 'report'):
        child = test_group.add_parser(verb)
        child.add_argument('--input', required=True, type=Path)
    test_show = test_group.add_parser('show')
    test_show.add_argument('--scene', required=True)
    test_show.add_argument('--ticket')
    return root


def main(argv=None):
    try:
        args = parser().parse_args(argv)
        component = args.component
        verb = getattr(args, 'verb', None)
        if component == 'audit':
            result = audit(args.db)
        else:
            with closing(connect(args.db, readonly=verb in ('show', 'check'))) as db:
                if component in ('init', 'demo'):
                    initialize(db)
                    result = dict(code='OK', schema_version=1) if component == 'init' else demo(db)
                elif component == 'water-test' and verb == 'show':
                    result = water.test_show(db, args.scene, args.ticket)
                elif verb == 'show':
                    tick = integer(args.tick) if args.tick is not None else None
                    result = snapshot(db, component, args.scene, tick=tick)
                elif verb == 'check':
                    result = snapshot(db, component, args.scene, cells=args.cells, target=args.target)
                else:
                    if component == 'water-test':
                        action = f'water test {verb}'
                    else:
                        action = component if verb is None else f'{component} {verb}'
                    result = execute(db, action, read_json(args.input.read_text(encoding='utf-8')))
        status = 0 if result['code'] == 'OK' else 2
    except Rejected as error:
        result, status = dict(code=error.code, detail=str(error)), 2
    except (OSError, ValueError) as error:
        result, status = dict(code='INVALID_INPUT', detail=str(error)), 2
    except (sqlite3.Error, RuntimeError) as error:
        result, status = dict(code='RETRYABLE_FAILURE', detail=str(error)), 3
    print(dumps(result))
    return status


if __name__ == '__main__':
    raise SystemExit(main())
