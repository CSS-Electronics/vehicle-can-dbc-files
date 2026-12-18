"""Torque-Pro style equations (ABRP ev-obd-pids, Torque CSV PID lists) -> DBC signal layout.

Byte variables: A..Z = payload bytes 0..25, AA..ZZ = 26.. (case-insensitive; payload = bytes after the
service + DID echo). Supported (linear) forms, e.g.:
    ((A*256)+B)/10           -> 16-bit big-endian, scale 0.1
    ((Signed(K)*256)+L)/10   -> 16-bit signed big-endian
    INT16(A:B) * 0.25 - 40   -> 16-bit, scale 0.25, offset -40
    {A:2}                    -> 1 bit (bit 2 of byte A, from the LSB)
Anything non-linear (comparisons, logic, products of bytes, ambiguous shifts) raises Unsupported.
"""
from __future__ import annotations

import ast
import re

from ..ir import Signal


class Unsupported(Exception):
    pass


def byte_index(var: str) -> int:
    v = var.upper()
    if len(v) == 1:
        return ord(v) - 65
    if len(v) == 2:
        return 26 * (ord(v[0]) - 64) + (ord(v[1]) - 65)
    raise Unsupported(f"variable {var}")


class Lin:
    """Linear form: sum(coef[b] * byte_b) + const; `signed` = bytes used as Signed(); `bit` = single-bit form."""

    def __init__(self, coef=None, const=0.0, signed=None, bit=None):
        self.coef = dict(coef or {})
        self.const = float(const)
        self.signed = set(signed or ())
        self.bit = bit  # (byte, bit) when the form is a single bit (times coef 1)

    @staticmethod
    def num(x):
        return Lin(const=x)

    def is_const(self):
        return not self.coef and self.bit is None

    def _bitcheck(self, other=None):
        if self.bit is not None or (other is not None and other.bit is not None):
            raise Unsupported("arithmetic on a single bit")

    def __add__(self, o):
        self._bitcheck(o)
        c = dict(self.coef)
        for k, v in o.coef.items():
            c[k] = c.get(k, 0) + v
        return Lin(c, self.const + o.const, self.signed | o.signed)

    def __neg__(self):
        self._bitcheck()
        return Lin({k: -v for k, v in self.coef.items()}, -self.const, self.signed)

    def __sub__(self, o):
        return self + (-o)

    def scale(self, f):
        self._bitcheck()
        return Lin({k: v * f for k, v in self.coef.items()}, self.const * f, self.signed)


FUNC_RE = re.compile(r"(?i)\b(signed|int16|int24|int32)\s*\(")


def preprocess(eq: str) -> str:
    s = eq.strip()
    s = re.sub(r"\{([A-Za-z]{1,2}):(\d+)\}", r"BIT(\1,\2)", s)  # {A:2}
    s = re.sub(r"(?i)\b(int16|int24|int32)\s*\(([^)]*)\)",
               lambda m: f"{m[1].upper()}({m[2].replace(':', ',')})", s)  # INT16(A:B)
    s = re.sub(r"(?i)\bsigned\s*\(", "SIGNED(", s)
    s = re.sub(r"\b([A-Za-z]{1,2})\b(?!\s*\()", r"V_\1", s)  # byte vars (e.g. 'as' is a Python keyword)
    if re.search(r"&&|\|\||==|!=|<=|>=|(?<![<>])[<>](?![<>])|!(?!=)|\?", s):
        raise Unsupported("logical/comparison operators")
    return s


def evaluate(eq: str) -> Lin:
    try:
        tree = ast.parse(preprocess(eq), mode="eval")
    except SyntaxError as e:
        raise Unsupported(f"syntax: {e.msg}") from None

    def ev(n) -> Lin:
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return Lin.num(n.value)
        if isinstance(n, ast.Name):
            return Lin({byte_index(_var(n.id)): 1.0})
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            return -ev(n.operand)
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.UAdd):
            return ev(n.operand)
        if isinstance(n, ast.BinOp):
            a, b = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Add):
                return a + b
            if isinstance(n.op, ast.Sub):
                return a - b
            if isinstance(n.op, ast.Mult):
                if a.is_const():
                    return b.scale(a.const) if b.bit is None or a.const == 1 else _bitscale(b, a.const)
                if b.is_const():
                    return a.scale(b.const) if a.bit is None or b.const == 1 else _bitscale(a, b.const)
                raise Unsupported("product of two bytes")
            if isinstance(n.op, ast.Div):
                if b.is_const() and b.const:
                    return a.scale(1 / b.const)
                raise Unsupported("division by a byte")
            if isinstance(n.op, ast.LShift):
                if b.is_const():
                    if b.const != int(b.const) or not (0 <= b.const <= 32):
                        raise Unsupported("shift amount")
                    return a.scale(2 ** int(b.const))
                raise Unsupported("variable shift (check operator precedence)")
            raise Unsupported(f"operator {type(n.op).__name__}")
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
            fn = n.func.id.upper()
            args = n.args
            if fn == "SIGNED" and len(args) == 1 and isinstance(args[0], ast.Name):
                b = byte_index(_var(args[0].id))
                return Lin({b: 1.0}, signed={b})
            if fn in ("INT16", "INT24", "INT32") and all(isinstance(a, ast.Name) for a in args):
                idx = [byte_index(_var(a.id)) for a in args]
                c = {b: 256.0 ** (len(idx) - 1 - i) for i, b in enumerate(idx)}
                return Lin(c)
            if fn == "BIT" and len(args) == 2 and isinstance(args[0], ast.Name):
                return Lin(bit=(byte_index(_var(args[0].id)), int(args[1].value)))
        raise Unsupported(f"element {ast.dump(n)[:40]}")

    return ev(tree)


def _var(name: str) -> str:
    return name[2:] if name.startswith("V_") else name


def _bitscale(lin: Lin, f: float):
    raise Unsupported("scaled single bit")


def to_layout(lin: Lin) -> dict:
    """Lin -> Signal layout kwargs (start/length/byte_order/signed/scale/offset), relative to payload."""
    if lin.bit is not None:
        b, bit = lin.bit
        return {"start": b * 8 + bit, "length": 1, "byte_order": "big_endian", "signed": False,
                "scale": 1.0, "offset": 0.0}
    if not lin.coef:
        raise Unsupported("constant")
    idx = sorted(k for k, v in lin.coef.items() if v != 0)
    if idx != list(range(idx[0], idx[-1] + 1)):
        raise Unsupported("bytes not contiguous")
    n = len(idx)
    big = [lin.coef[idx[-1]] * 256 ** (n - 1 - i) for i in range(n)]
    little = [lin.coef[idx[0]] * 256 ** i for i in range(n)]
    actual = [lin.coef[i] for i in idx]
    close = lambda xs, ys: all(abs(x - y) <= 1e-9 * max(1, abs(y)) for x, y in zip(xs, ys))  # noqa: E731
    if close(actual, big):
        order, scale, msb = "big_endian", lin.coef[idx[-1]], idx[0]
        start = idx[0] * 8 + 7
    elif close(actual, little):
        order, scale, msb = "little_endian", lin.coef[idx[0]], idx[-1]
        start = idx[0] * 8
    else:
        raise Unsupported("coefficients are not a multi-byte integer")
    if lin.signed and lin.signed != {msb}:
        raise Unsupported("Signed() on a byte other than the most significant one")
    return {"start": start, "length": 8 * n, "byte_order": order, "signed": bool(lin.signed),
            "scale": float(f"{scale:.12g}"), "offset": float(f"{lin.const:.12g}")}


def to_signal(name: str, equation: str, **kw) -> Signal:
    return Signal(name=name, **to_layout(evaluate(equation)), **kw)
