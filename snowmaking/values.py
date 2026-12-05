import json
import re
from fractions import Fraction

SIDES = ('A', 'B')


class Rejected(ValueError):
    def __init__(self, code, detail=None, extra=None):
        super().__init__(detail or code)
        self.code = code
        self.extra = extra


def require(condition, code, detail=None):
    if not condition:
        raise Rejected(code, detail)


def fields(value, *keys):
    require(type(value) is dict and set(value) == set(keys), 'INVALID_FIELDS',
            f'Expected fields: {", ".join(keys)}')
    return value


def qty(value, low=0, high=10000):
    require(type(value) is int or (type(value) is str and len(value) <= 32
            and re.fullmatch(r'-?[0-9]+(?:\.[0-9]{1,6})?', value)), 'INVALID_QUANTITY')
    result = Fraction(value)
    require(low <= result <= high, 'OUT_OF_RANGE')
    return result


def integer(value, low=0, high=10**9):
    require(type(value) is int and low <= value <= high, 'INVALID_INTEGER')
    return value


def identity(value):
    require(type(value) is str and bool(value.strip()), 'INVALID_ID')
    return value


def selection(value, allowed):
    require(type(value) is list and bool(value), 'INVALID_SELECTION')
    require(all(type(item) is str and item in allowed for item in value), 'INVALID_REFERENCE')
    require(len(set(value)) == len(value), 'DUPLICATE_ID')
    return [item for item in allowed if item in value]


def weather(value):
    fields(value, 'T', 'RH', 'w')
    return qty(value['T'], -30, 15), qty(value['RH'], 0, 100), integer(value['w'], -2, 2)


def dumps(value):
    def fraction(item):
        if isinstance(item, Fraction):
            return str(item)
        raise TypeError(type(item))
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), default=fraction)


def read_json(text):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, 'DUPLICATE_KEY', key)
            result[key] = value
        return result

    def invalid(_):
        raise Rejected('INVALID_JSON_NUMBER')

    result = json.loads(text, object_pairs_hook=pairs, parse_float=invalid, parse_constant=invalid)
    require(type(result) is dict, 'EXPECTED_OBJECT')
    return result
