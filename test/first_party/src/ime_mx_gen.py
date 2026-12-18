#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-2-Clause
"""Generate the IME microscaling (MX) and floating-point first-party tests.

The generator writes the thirteen test_ime_mx_*.S tests and
test_ime_fp_rows.S.
An independent Python reference of the IME specification pseudocode
(fp_gemm, fp_scaled_gemm, int_scaled_gemm, read_block_scales) computes the
expected C tiles and accrued fflags. Each generated test loads A, B, C and
v0, runs one matrix instruction (as a .word encoding), and compares the C
register group bytes and fflags. A failing test exits with the number of
the failing case.

Disclosed FP profile mirrored here: G=1, psm=0 (exact), and rnd = xct (the
default of extensions.Zvvfmm.rnd), frm or rto; each file states its rnd,
and a file for a non-default rnd runs with an override that selects it.
Per group, the W products are summed exactly into an unrounded group sum
S. For vm=0,
the paired E8M0 block scales combine into a single internal exponent
e = unsigned(scale_A) + unsigned(scale_B) - 254 (combine_scale_exponents,
S:4854; read_block_scales, S:5098); reading and combining the scales
raises no floating-point exception flags (S:2010-2036). e is applied to S
as an exact exponent shift (fp_internal_scale; fp_scaled_gemm, S:5268;
int_scaled_gemm, S:5358). Under rnd=xct the scaled sum is added to C with
one rounding (fp_add_internal). Under rnd=frm or rnd=rto it is first
rounded to the C format (under frm, or to odd), then added to C with a
second rounding: two rounding points with their own flags (S:2100-2113).
The integer MX path does not use rnd: its scaled dot product is always
rounded to the C format under frm, then added to C.

Usage:  ime_mx_gen.py [output_dir]      (default: this script's directory)
"""

import functools
import os
import random
import struct
import sys
from fractions import Fraction

VLEN = 256
VLENB = VLEN // 8

# fflags bits.
NX, UF, OF, DZ, NV = 0x01, 0x02, 0x04, 0x08, 0x10

# Disclosed rnd of the default Sail config (extensions.Zvvfmm.rnd). A test
# generated for another rnd runs with an override that selects it.
DEFAULT_RND = "xct"
RND_CONFIG = {"xct": "RND_XCT", "frm": "RND_FRM", "rto": "RND_RTO"}

# RISC-V frm encodings.
RNE, RTZ, RDN, RUP, RMM = 0, 1, 2, 3, 4
RM_NAMES = {RNE: "rne", RTZ: "rtz", RDN: "rdn", RUP: "rup", RMM: "rmm"}

# Format: (width, exponent bits, mantissa bits).
FMT = {
    "e2m1": (4, 2, 1),
    "e4m3": (8, 4, 3),
    "e5m2": (8, 5, 2),
    "fp16": (16, 5, 10),
    "bf16": (16, 8, 7),
    "fp32": (32, 8, 23),
    "fp64": (64, 11, 52),
}
IEEE_SPECIALS = {"e5m2", "fp16", "bf16", "fp32", "fp64"}

E8M0_BIAS = 127
E8M0_NAN = 0xFF

# ---------------------------------------------------------------------------
# Exact FP values: ("nan",), ("inf", sign), ("fin", sign, Fraction >= 0).
# ---------------------------------------------------------------------------


def bias(fmt):
    return (1 << (FMT[fmt][1] - 1)) - 1


def decode(fmt, v):
    """Decode raw bits; returns (value, is_signaling_nan)."""
    width, eb, mb = FMT[fmt]
    sign = (v >> (width - 1)) & 1
    e = (v >> mb) & ((1 << eb) - 1)
    m = v & ((1 << mb) - 1)
    if fmt in IEEE_SPECIALS and e == (1 << eb) - 1:
        if m == 0:
            return ("inf", sign), False
        quiet = (m >> (mb - 1)) & 1
        return ("nan",), (not quiet and fmt != "e5m2")
    if fmt == "e4m3" and e == 15 and m == 7:
        return ("nan",), False
    if e == 0:
        return ("fin", sign, Fraction(m) * Fraction(2) ** (1 - bias(fmt) - mb)), False
    return (
        "fin",
        sign,
        Fraction((1 << mb) + m) * Fraction(2) ** (e - bias(fmt) - mb),
    ), False


def mul(a, b, fl):
    if a[0] == "nan" or b[0] == "nan":
        return ("nan",)
    if a[0] == "inf" or b[0] == "inf":
        zero = (a[0] == "fin" and a[2] == 0) or (b[0] == "fin" and b[2] == 0)
        if zero:
            fl[0] |= NV
            return ("nan",)
        return ("inf", a[1] ^ b[1])
    return ("fin", a[1] ^ b[1], a[2] * b[2])


def add(a, b, rm, fl):
    if a[0] == "nan" or b[0] == "nan":
        return ("nan",)
    if a[0] == "inf" and b[0] == "inf":
        if a[1] == b[1]:
            return a
        fl[0] |= NV
        return ("nan",)
    if a[0] == "inf":
        return a
    if b[0] == "inf":
        return b
    va = -a[2] if a[1] else a[2]
    vb = -b[2] if b[1] else b[2]
    s = va + vb
    if s > 0:
        return ("fin", 0, s)
    if s < 0:
        return ("fin", 1, -s)
    if a[2] == 0 and b[2] == 0 and a[1] == b[1]:
        return ("fin", a[1], Fraction(0))
    return ("fin", 1 if rm == RDN else 0, Fraction(0))


def pack(fmt, sign, biased, frac):
    width, _eb, mb = FMT[fmt]
    return (sign << (width - 1)) | (biased << mb) | frac


def canonical_nan(fmt):
    """Exponent all ones, fraction MSB set; E4M3 has the single NaN
    encoding S.1111.111 and uses its positive form 0x7f. E2M1 has no NaN."""
    assert fmt != "e2m1", "E2M1 has no NaN encoding"
    _, eb, mb = FMT[fmt]
    frac = (1 << mb) - 1 if fmt == "e4m3" else 1 << (mb - 1)
    return pack(fmt, 0, (1 << eb) - 1, frac)


def round_int(sign, x, rm, odd=False):
    """Round non-negative Fraction x to an integer; returns (r, inexact).
    With odd=True, round to odd: truncate, then set the least significant
    bit when inexact (rm is ignored)."""
    r0 = x.numerator // x.denominator
    rem = x - r0
    if rem == 0:
        return r0, False
    half = Fraction(1, 2)
    if odd:
        up = r0 % 2 == 0
    elif rm == RNE:
        up = rem > half or (rem == half and r0 % 2 == 1)
    elif rm == RDN:
        up = sign == 1
    elif rm == RUP:
        up = sign == 0
    elif rm == RMM:
        up = rem >= half
    else:
        up = False
    return r0 + (1 if up else 0), True


def floor_log2(x):
    e = x.numerator.bit_length() - x.denominator.bit_length()
    if Fraction(2) ** e > x:
        e -= 1
    if Fraction(2) ** (e + 1) <= x:
        e += 1
    return e


def rnd(fmt, x, rm, fl, odd=False):
    """Round an exact value to a C format; tininess after rounding.
    odd=True rounds to odd (fp_round_to_rto) and ignores rm; its overflow
    gives the largest finite value, as round-towards-zero does.

    E5M2 overflows like an IEEE format. E4M3 has no infinity (OCP OFP8
    non-saturating conversion, AMB-03): its largest finite value is
    S.1111.110 (448); an overflow IEEE 754 would round to +-inf gives the
    E4M3 NaN, one it would round to the largest finite value gives +-448,
    both with OF|NX. An infinite x gives the E4M3 NaN with NV. E2M1 is
    not a C format."""
    assert fmt != "e2m1", "E2M1 is not a C format"
    _, eb, mb = FMT[fmt]
    emax_field = (1 << eb) - 1
    emin = 1 - bias(fmt)
    has_inf = fmt != "e4m3"
    max_biased = emax_field - 1 if has_inf else emax_field
    max_frac = (1 << mb) - 1 if has_inf else (1 << mb) - 2
    if x[0] == "nan":
        return canonical_nan(fmt)
    if x[0] == "inf":
        if has_inf:
            return pack(fmt, x[1], emax_field, 0)
        fl[0] |= NV
        return canonical_nan(fmt)
    sign, mag = x[1], x[2]
    if mag == 0:
        return pack(fmt, sign, 0, 0)
    E = floor_log2(mag)
    r_unb, _ = round_int(sign, mag / Fraction(2) ** (E - mb), rm, odd)
    tiny = (E + (1 if r_unb == 1 << (mb + 1) else 0)) < emin
    q = max(E, emin) - mb
    r, inexact = round_int(sign, mag / Fraction(2) ** q, rm, odd)
    if r == 1 << (mb + 1):
        r >>= 1
        q += 1
    normal = r >= 1 << mb
    biased = q + mb + bias(fmt) if normal else 0
    frac = r - (1 << mb) if normal else r
    if biased > max_biased or (biased == max_biased and frac > max_frac):
        fl[0] |= OF | NX
        to_inf = not odd and (
            rm in (RNE, RMM) or (rm == RUP and sign == 0) or (rm == RDN and sign == 1)
        )
        if to_inf:
            return pack(fmt, sign, emax_field, 0) if has_inf else canonical_nan(fmt)
        return pack(fmt, sign, max_biased, max_frac)
    if inexact:
        fl[0] |= (UF | NX) if tiny else NX
    return pack(fmt, sign, biased, frac)


def dec_flags(fmt, v, fl):
    x, signaling = decode(fmt, v)
    if signaling:
        fl[0] |= NV
    return x


def fp_add(fmt, a, b, rm, fl):
    return rnd(fmt, add(dec_flags(fmt, a, fl), dec_flags(fmt, b, fl), rm, fl), rm, fl)


def accumulate(fmt, acc, S, rnd_mode, rm, fl):
    """round_group_sum and the final accumulation of the exact (scaled)
    group sum S into the C element acc, under the disclosed rnd."""
    if rnd_mode == "xct":
        # fp_add_internal: C + S exactly, then one rounding.
        return rnd(fmt, add(dec_flags(fmt, acc, fl), S, rm, fl), rm, fl)
    term = rnd(fmt, S, rm, fl, odd=(rnd_mode == "rto"))
    return fp_add(fmt, acc, term, rm, fl)


def is_nan(fmt, v):
    return decode(fmt, v)[0][0] == "nan"


def self_check():
    """Cross-check rnd() against the round-to-nearest-even conversions of struct."""
    rng = random.Random(1)
    for _ in range(20000):
        mant = rng.randrange(1, 1 << 60)
        exp = rng.randrange(-160, 40)
        x = Fraction(mant) * Fraction(2) ** exp
        d = float(x)
        if Fraction(d) != x:
            continue
        # struct raises OverflowError when the rounded value is infinite.
        for fmt, packf, unpackf, inf in (
            ("fp16", "<e", "<H", 0x7C00),
            ("fp32", "<f", "<I", 0x7F800000),
        ):
            fl = [0]
            got = rnd(fmt, ("fin", 0, x), RNE, fl)
            try:
                want = struct.unpack(unpackf, struct.pack(packf, d))[0]
            except OverflowError:
                want = inf
            assert got == want, (fmt, x, hex(got), hex(want))
    for _ in range(5000):
        x = Fraction(rng.randrange(1, 1 << 200), 1 << rng.randrange(0, 400))
        fl = [0]
        got = rnd("fp64", ("fin", 0, x), RNE, fl)
        want = struct.unpack("<Q", struct.pack("<d", float(x)))[0]
        assert got == want, (x, hex(got), hex(want))
    # OFP8 C formats (hand-computed; mirrors test_ime_fp_round_ofp8).
    for fmt, x, rm, want, want_fl in (
        ("e5m2", ("fin", 0, Fraction(2**16)), RNE, 0x7C, OF | NX),
        ("e5m2", ("fin", 0, Fraction(2**16)), RTZ, 0x7B, OF | NX),
        ("e5m2", ("fin", 1, Fraction(2**16)), RUP, 0xFB, OF | NX),
        ("e4m3", ("fin", 0, Fraction(448)), RNE, 0x7E, 0),
        ("e4m3", ("fin", 0, Fraction(464)), RNE, 0x7E, NX),
        ("e4m3", ("fin", 0, Fraction(480)), RNE, 0x7F, OF | NX),
        ("e4m3", ("fin", 1, Fraction(480)), RMM, 0x7F, OF | NX),
        ("e4m3", ("fin", 0, Fraction(480)), RTZ, 0x7E, OF | NX),
        ("e4m3", ("fin", 1, Fraction(1024)), RUP, 0xFE, OF | NX),
        ("e4m3", ("inf", 0), RNE, 0x7F, NV),
        ("e4m3", ("fin", 0, Fraction(1, 1024)), RNE, 0x00, UF | NX),
        ("e4m3", ("fin", 0, Fraction(1, 1024)), RUP, 0x01, UF | NX),
    ):
        fl = [0]
        got = rnd(fmt, x, rm, fl)
        assert (got, fl[0]) == (want, want_fl), (fmt, x, rm, hex(got), fl[0])


# ---------------------------------------------------------------------------
# Tile geometry and register layout (tile_reg_idx / mat_*_idx).
# ---------------------------------------------------------------------------


def tile_reg_idx(i, group, lam, epr):
    linesize = lam * group
    line, e = divmod(i, linesize)
    return (e // lam) * epr + line * lam + e % lam


class Geom:
    def __init__(self, sew, W, lam, lmul, N):
        self.sew, self.W, self.lam, self.lmul, self.N = sew, W, lam, lmul, N
        self.eew_a = sew // W
        self.K = lam * W * lmul
        self.M = VLEN // (sew * lam)
        self.emul_c = self.M // lam
        self.epr_a = VLEN // self.eew_a
        self.epr_c = VLEN // sew
        self.vl = N * lam * lmul

    def a_idx(self, i, k):
        return tile_reg_idx(i * self.K + k, self.lmul, self.lam * self.W, self.epr_a)

    def b_idx(self, k, j):
        return tile_reg_idx(j * self.K + k, self.lmul, self.lam * self.W, self.epr_a)

    def c_idx(self, i, j):
        return tile_reg_idx(i * self.M + j, self.emul_c, self.lam, self.epr_c)


def put_elem(buf, eew, idx, v):
    """Store element idx of width eew (4..64) into a little-endian bytearray."""
    if eew == 4:
        b = idx // 2
        if idx % 2 == 0:
            buf[b] = (buf[b] & 0xF0) | (v & 0xF)
        else:
            buf[b] = (buf[b] & 0x0F) | ((v & 0xF) << 4)
        return
    nb = eew // 8
    buf[idx * nb : (idx + 1) * nb] = v.to_bytes(nb, "little")


def get_elem(buf, eew, idx):
    if eew == 4:
        b = buf[idx // 2]
        return b & 0xF if idx % 2 == 0 else b >> 4
    nb = eew // 8
    return int.from_bytes(buf[idx * nb : (idx + 1) * nb], "little")


# ---------------------------------------------------------------------------
# Reference GEMMs.
# ---------------------------------------------------------------------------


def block_scale(g, v0, i, j, s):
    """combine_scale_exponents / read_block_scales (S:4854, S:5098): add the
    unbiased exponents of the paired E8M0 scales for block s of row i,
    column j. Returns (exponent, is_nan); when is_nan is True (either
    encoded scale is the E8M0 NaN field 0xFF) the exponent is unused.
    Reading and combining the scales raises no floating-point exception
    flags (S:2010-2036)."""
    R = g.lam * g.sew // 16
    ea = get_elem(v0, 16, i * R + s) & 0xFF
    eb = get_elem(v0, 16, j * R + s) >> 8
    if E8M0_NAN in (ea, eb):
        return 0, True
    return ea + eb - 2 * E8M0_BIAS, False


def scale_exact(x, e):
    """fp_internal_scale: apply a combined E8M0 exponent to an internal
    value as an exact exponent shift, with no rounding and no flags.
    Signed zeros, infinities, and NaNs pass through unchanged (S:2010-2036,
    S:2100-2109)."""
    if x[0] in ("nan", "inf"):
        return x
    return ("fin", x[1], x[2] * Fraction(2) ** e)


def ref_fp_gemm(g, fa, fb, fc, scaled, bs16, rm, A, B, C, v0, fl, rnd_mode):
    bsz = (16 if bs16 else 32) if scaled else g.K
    nblk = (g.K + bsz - 1) // bsz
    step_len = g.lam * g.W
    for j in range(g.N):
        for i in range(g.M):
            ci = g.c_idx(i, j)
            acc = get_elem(C, g.sew, ci)
            nan_out = False
            for s in range(nblk):
                scale_exp = 0
                if scaled:
                    scale_exp, nan_out = block_scale(g, v0, i, j, s)
                    if nan_out:
                        break
                blo, bhi = s * bsz, min(s * bsz + bsz, g.K) - 1
                for step in range(g.lmul):
                    slo = step * step_len
                    lo, hi = max(slo, blo), min(slo + step_len - 1, bhi)
                    if lo > hi:
                        continue
                    for g0 in range((lo - slo) // g.W, (hi - slo) // g.W + 1):
                        # The sum starts from the first product, not a
                        # literal +0: a W=1 group is the exact product
                        # (S:1531-1532), and adding it to +0 would turn a
                        # -0 product into +0 under round-to-nearest-even.
                        ks = range(slo + g0 * g.W, slo + g0 * g.W + g.W)
                        S = None
                        for k in ks:
                            a = dec_flags(fa, get_elem(A, g.eew_a, g.a_idx(i, k)), fl)
                            b = dec_flags(fb, get_elem(B, g.eew_a, g.b_idx(k, j)), fl)
                            prod = mul(a, b, fl)
                            S = prod if S is None else add(S, prod, rm, fl)
                        # fp_internal_scale applies the combined E8M0
                        # exponent to the unrounded exact group sum S
                        # (S:2010-2036) before any rounding; rnd then
                        # selects how S reaches C (S:2100-2113).
                        scaled_S = scale_exact(S, scale_exp) if scaled else S
                        acc = accumulate(fc, acc, scaled_S, rnd_mode, rm, fl)
            put_elem(C, g.sew, ci, canonical_nan(fc) if nan_out else acc)


def sext(v, bits):
    return v - (1 << bits) if v >> (bits - 1) else v


def ref_plain_int_gemm(g, signed_a, signed_b, A, B, C):
    """execute_ime_int_gemm (vmmacc.vv family, vm=1, ordinary Int->Int
    accumulate, no block scaling): the exact signed or unsigned dot
    product is added to C and the sum is truncated to EEW_C=sew bits,
    matching to_bits_unsafe(EEW_C, acc) -- it wraps, it does not
    saturate."""
    mask = (1 << g.sew) - 1
    for j in range(g.N):
        for i in range(g.M):
            ci = g.c_idx(i, j)
            acc = sext(get_elem(C, g.sew, ci), g.sew)
            for k in range(g.K):
                araw = get_elem(A, g.eew_a, g.a_idx(i, k))
                braw = get_elem(B, g.eew_a, g.b_idx(k, j))
                a = sext(araw, g.eew_a) if signed_a else araw
                b = sext(braw, g.eew_a) if signed_b else braw
                acc += a * b
            put_elem(C, g.sew, ci, acc & mask)


def ref_int_gemm(g, fc, bs16, rm, A, B, C, v0, fl):
    bsz = 16 if bs16 else 32
    nblk = (g.K + bsz - 1) // bsz
    for j in range(g.N):
        for i in range(g.M):
            ci = g.c_idx(i, j)
            acc = get_elem(C, g.sew, ci)
            nan_out = False
            for s in range(nblk):
                scale_exp, nan_out = block_scale(g, v0, i, j, s)
                if nan_out:
                    break
                dot = 0
                for k in range(s * bsz, min(s * bsz + bsz, g.K)):
                    a = sext(get_elem(A, g.eew_a, g.a_idx(i, k)), g.eew_a)
                    b = sext(get_elem(B, g.eew_a, g.b_idx(k, j)), g.eew_a)
                    dot += a * b
                # fp_internal_from_int represents the exact integer dot
                # product internally; fp_internal_scale then applies the
                # combined E8M0 exponent to it exactly (S:1283-1295,
                # S:2010-2036). The scaled sum is rounded to fmt_C once and
                # accumulated into C (another rounding).
                xs = ("fin", 1 if dot < 0 else 0, Fraction(abs(dot)))
                fp_sum = rnd(fc, scale_exact(xs, scale_exp), rm, fl)
                acc = fp_add(fc, acc, fp_sum, rm, fl)
            put_elem(C, g.sew, ci, canonical_nan(fc) if nan_out else acc)


# ---------------------------------------------------------------------------
# Instruction encodings and vtype.
# ---------------------------------------------------------------------------

FUNCT6 = {
    "vfwmmacc": 0x15,
    "vfqmmacc": 0x16,
    "vf8wmmacc": 0x17,
    "vwmmacc": 0x39,
    "vqmmacc": 0x3A,
    "v8wmmacc": 0x3B,
    "vfmmacc": 0x14,
    "vmmacc": 0x38,
}
OPFVV, OPIVV = 1, 0
OP_V = 0x57
VS1, VS2, VD = 8, 16, 24


FP_OPS = ("vfwmmacc", "vfqmmacc", "vf8wmmacc", "vfmmacc")


def encode(op, vm, vs1=VS1, vs2=VS2, vd=VD):
    funct3 = OPFVV if op in FP_OPS else OPIVV
    return (
        (FUNCT6[op] << 26)
        | (vm << 25)
        | (vs2 << 20)
        | (vs1 << 15)
        | (funct3 << 12)
        | (vd << 7)
        | OP_V
    )


LAMBDA_FIELD = {1: 1, 2: 2, 4: 3, 8: 4, 16: 5, 32: 6, 64: 7}
SEW_FIELD = {8: 0, 16: 1, 32: 2, 64: 3}
LMUL_FIELD = {1: 0, 2: 1, 4: 2, 8: 3}


def vtype(sew, lmul, lam, bs16=False, alt_a=0, alt_b=0, alt=0):
    """The RV64 vtype value; emit_case() writes it as an IME_VTYPE for any XLEN."""
    v = LMUL_FIELD[lmul] | (SEW_FIELD[sew] << 3)
    v |= alt << 8
    v |= LAMBDA_FIELD[lam] << 60
    v |= int(bs16) << 59
    v |= alt_a << 58
    v |= alt_b << 57
    return v


# ---------------------------------------------------------------------------
# Test cases.
# ---------------------------------------------------------------------------

# Representative row geometries (VLEN=256), chosen so that K_eff=64 spans
# two BS=32 blocks and four BS=16 blocks; N = M - 1 leaves one tail column.
GEOM = {
    (2, 16): {"lam": 4, "lmul": 8},
    (4, 16): {"lam": 4, "lmul": 4},
    # OFP4 -> OFP8: BS=16 allows LMUL <= SEW/W = 4, so K_eff=32 spans one
    # BS=32 block and two BS=16 blocks.
    (2, 8): {"lam": 4, "lmul": 4},
    (4, 32): {"lam": 2, "lmul": 8},
    (8, 32): {"lam": 2, "lmul": 4},
    (8, 64): {"lam": 1, "lmul": 8},
    # Unscaled rows only.
    (1, 8): {"lam": 2, "lmul": 2},
    (1, 16): {"lam": 4, "lmul": 2},
    (1, 32): {"lam": 2, "lmul": 2},
    (1, 64): {"lam": 1, "lmul": 4},
    (2, 32): {"lam": 2, "lmul": 4},
    (2, 64): {"lam": 1, "lmul": 8},
    (4, 64): {"lam": 1, "lmul": 4},
}

# Integer input instruction per W, and its FP-input sibling. W=1 (vmmacc.vv)
# has no vm=0 MX form, so it is only ever built with op="vmmacc" (mode="vm1").
FP_OP = {1: "vfmmacc", 2: "vfwmmacc", 4: "vfqmmacc", 8: "vf8wmmacc"}
INT_OP = {2: "vwmmacc", 4: "vqmmacc", 8: "v8wmmacc"}
# vm=0 of an INT_OP encoding is the MX integer-input form, named here.
INT_MNEMONIC = {2: "vfwimmacc", 4: "vfqimmacc", 8: "vf8wimmacc"}

C_FMT = {
    (8, 0): "e4m3",
    (8, 1): "e5m2",
    (16, 0): "fp16",
    (16, 1): "bf16",
    (32, 0): "fp32",
    (64, 0): "fp64",
}
IN_FMT = {
    (4, 0): "e2m1",
    (8, 0): "e4m3",
    (8, 1): "e5m2",
    (16, 0): "fp16",
    (16, 1): "bf16",
    (32, 0): "fp32",
    (32, 1): "fp32",
    (64, 0): "fp64",
    (64, 1): "fp64",
}


def snan(fmt):
    _, eb, _mb = FMT[fmt]
    return pack(fmt, 0, (1 << eb) - 1, 1)


# Per C format: (max input magnitude, Int8 range, E8M0 scale spread around
# 2^0). Chosen so that sums round often but rarely overflow.
# OFP8 C: inputs of magnitude <= 1 keep a K_eff=32 sum of scaled terms well
# inside E4M3's range (largest finite 448). E5M2 C (largest finite 57344)
# uses the same tuple on purpose, so each input pair gives the same input
# distribution into either C format. Overflow is tested by the mutated
# cases in ofp8_cases(), not by the random data.
OFP8_C_RANGE = (1, 16, 1)
RANGES = {
    "e4m3": OFP8_C_RANGE,
    "e5m2": OFP8_C_RANGE,
    "fp16": (4, 16, 1),
    "bf16": (64, 128, 6),
    "fp32": (448, 128, 20),
    "fp64": (57344, 128, 60),
}


def rand_input(rng, fmt, limit):
    """A finite input encoding (no NaN/inf) with magnitude <= limit."""
    width = FMT[fmt][0]
    while True:
        v = rng.randrange(0, 1 << width)
        x, _ = decode(fmt, v)
        if x[0] == "fin" and x[2] <= limit:
            return v


def rand_int(rng, eew, int8_range):
    """A signed input of width eew as raw bits; Int8 limited to +-int8_range."""
    lim = (1 << (eew - 1)) if eew == 4 else int8_range
    return rng.randrange(-lim, lim) & ((1 << eew) - 1)


def rand_c(rng, fmt):
    """A finite C value of moderate magnitude (below 64 for OFP8)."""
    denoms = [64, 256, 1024] if FMT[fmt][0] == 8 else [1, 16, 256]
    x = (
        "fin",
        rng.randrange(2),
        Fraction(rng.randrange(0, 4096), rng.choice(denoms)),
    )
    return rnd(fmt, x, RNE, [0])


class Case:
    def __init__(
        self,
        title,
        op,
        vm,
        g,
        vt,
        rm,
        A,
        B,
        C,
        v0,
        expect_c,
        expect_flags,
        trap=False,
        insn=None,
        pre=(),
        vl=None,
    ):
        self.title, self.op, self.vm, self.g, self.vt, self.rm = (
            title,
            op,
            vm,
            g,
            vt,
            rm,
        )
        self.A, self.B, self.C, self.v0 = A, B, C, v0
        self.expect_c, self.expect_flags, self.trap = expect_c, expect_flags, trap
        self.insn = insn if insn is not None else encode(op, vm)
        self.pre = list(pre)  # asm run right before the instruction
        self.vl = g.vl if vl is None else vl


def make_data(rng, g, in_fmt, fc, int_inputs=False):
    limit, int8_range, scale_spread = RANGES.get(fc, (4, 16, 1))
    scale_center = E8M0_BIAS
    A = bytearray(g.lmul * VLENB)
    B = bytearray(g.lmul * VLENB)
    C = bytearray(g.emul_c * VLENB)
    v0 = bytearray(VLENB)
    for i in range(g.M):
        for k in range(g.K):
            put_elem(
                A,
                g.eew_a,
                g.a_idx(i, k),
                rand_int(rng, g.eew_a, int8_range)
                if int_inputs
                else rand_input(rng, in_fmt[0], limit),
            )
    for j in range(g.M):
        for k in range(g.K):
            put_elem(
                B,
                g.eew_a,
                g.b_idx(k, j),
                rand_int(rng, g.eew_a, int8_range)
                if int_inputs
                else rand_input(rng, in_fmt[1], limit),
            )
    for i in range(g.M):
        for j in range(g.M):
            # Tail columns hold sNaN: touching them would raise NV.
            if fc in FMT:
                put_elem(
                    C, g.sew, g.c_idx(i, j), rand_c(rng, fc) if j < g.N else snan(fc)
                )
    for p in range(VLEN // 16):
        sa = scale_center + rng.randrange(-scale_spread, scale_spread + 1)
        sb = scale_center + rng.randrange(-scale_spread, scale_spread + 1)
        put_elem(v0, 16, p, sa | (sb << 8))
    return A, B, C, v0


def build_case(
    rng,
    W,
    sew,
    alts=(0, 0, 0),
    mode="bs32",
    rm=RNE,
    int_inputs=False,
    lam=None,
    lmul=None,
    N=None,
    mutate=None,
    trap=False,
    regs=(VS1, VS2, VD),
    pre=(),
    vl=None,
    op=None,
    note="",
    rnd_mode=None,
):
    """One test case. mode: 'vm1', 'bs32', or 'bs16'. A trap case expects an
    illegal-instruction exception and an unchanged C group. rnd_mode is the
    disclosed rnd the expected values assume (default DEFAULT_RND)."""
    rnd_mode = rnd_mode or DEFAULT_RND
    alt_a, alt_b, alt = alts
    p = GEOM.get((W, sew), {})
    lam = lam or p["lam"]
    lmul = lmul or p["lmul"]
    M = VLEN // (sew * lam)
    g = Geom(sew, W, lam, lmul, M - 1 if N is None else N)
    # The vm=1 integer forms accumulate into an integer C, which C_FMT does
    # not describe; make_data leaves such a C zero.
    if int_inputs and mode == "vm1":
        fc = f"int{sew}"
    else:
        fc = C_FMT.get((sew, alt), "none")
    if int_inputs:
        fa = fb = None
        A, B, C, v0 = make_data(rng, g, None, fc, int_inputs=True)
    else:
        fa, fb = (
            IN_FMT.get((g.eew_a, alt_a), "e4m3"),
            IN_FMT.get((g.eew_a, alt_b), "e4m3"),
        )
        A, B, C, v0 = make_data(rng, g, (fa, fb), fc)
    if mutate:
        mutate(g, A, B, C, v0)
    scaled, bs16 = mode != "vm1", mode == "bs16"
    Cx, fl = bytearray(C), [0]
    if not trap and int_inputs and mode == "vm1":
        # vm=1 is the ordinary Int->Int accumulate (vmmacc.vv family, no
        # block scaling), not the int-input MX FP-accumulate form.
        ref_plain_int_gemm(g, alt_a == 0, alt_b == 0, A, B, Cx)
    elif not trap and int_inputs:
        ref_int_gemm(g, fc, bs16, rm, A, B, Cx, v0, fl)
    elif not trap:
        ref_fp_gemm(g, fa, fb, fc, scaled, bs16, rm, A, B, Cx, v0, fl, rnd_mode)
    if op is None:
        op = INT_OP[W] if int_inputs else FP_OP[W]
    name = INT_MNEMONIC[W] if int_inputs and scaled else op
    inputs = f"int{g.eew_a}" if int_inputs else f"{fa}x{fb}"
    title = f"{name} SEW={sew} {inputs}->{fc} {mode} {RM_NAMES.get(rm, rm)}"
    if note:
        title += f" [{note}]"
    vt = vtype(sew, lmul, lam, bs16, alt_a, alt_b, alt)
    vm = 0 if scaled else 1
    insn = encode(op, vm, *regs)
    return Case(title, op, vm, g, vt, rm, A, B, C, v0, Cx, fl[0], trap, insn, pre, vl)


def fp_case(rng, W, sew, alt_a, alt_b, alt, mode, rm):
    return build_case(rng, W, sew, (alt_a, alt_b, alt), mode, rm)


def int_case(rng, W, sew, alt, bs16, rm):
    return build_case(
        rng, W, sew, (0, 0, alt), "bs16" if bs16 else "bs32", rm, int_inputs=True
    )


# ---------------------------------------------------------------------------
# Assembly emission.
# ---------------------------------------------------------------------------

HEADER = """#include "common/encoding.h"
#include "common/ime.S"

# GENERATED by ime_mx_gen.py -- do not edit; rerun the generator instead.
#
{doc}
#
# Each case loads A (v8 group), B (v16 group), C (v24 group) and the E8M0
# scale pairs (v0), sets vtype with vsetvl and frm, runs the instruction,
# and checks the C group bytes and fflags against the Python reference
# (G=1, psm=0, rnd={rnd}; the integer MX rows do not use rnd). Tail C
# columns hold sNaN and must stay unchanged without raising NV. A failure
# exits with the failing case number.

.global main
main:
    mv s11, ra

    li t0, (MSTATUS_VS | MSTATUS_FS)
    csrs mstatus, t0

    la t0, trap_handler
    csrw mtvec, t0
"""

FOOTER = """
    li a0, 0
    mv ra, s11
    ret

fail:
    mv ra, s11
    ret

# Compare a4 bytes at a2 and a3; branch to fail with a0 = s10 on mismatch.
check_bytes:
1:
    beqz a4, 2f
    lbu t1, 0(a2)
    lbu t2, 0(a3)
    bne t1, t2, 3f
    addi a2, a2, 1
    addi a3, a3, 1
    addi a4, a4, -1
    j 1b
2:
    ret
3:
    mv a0, s10
    j fail

# Record mcause in s1 and skip the trapping instruction.
.balign 4
trap_handler:
    csrr s1, mcause
    csrr t0, mepc
    addi t0, t0, 4
    csrw mepc, t0
    mret
"""


def load_group(lines, label, reg, nregs):
    lines.append(f"    li a1, {nregs * VLENB}")
    lines.append(f"    vsetvli t1, a1, e8, m{nregs}, ta, ma")
    lines.append(f"    la a0, {label}")
    lines.append(f"    vle8.v v{reg}, (a0)")


def emit_case(n, c, lines, data):
    g = c.g
    lines.append("")
    lines.append(f"    # ---- case {n}: {c.title} ----")
    lines.append(f"    li s10, {n}")
    load_group(lines, f"c{n}_a", VS1, g.lmul)
    load_group(lines, f"c{n}_b", VS2, g.lmul)
    load_group(lines, f"c{n}_c", VD, g.emul_c)
    load_group(lines, f"c{n}_v0", 0, 1)
    lines.append(f"    li t0, IME_VTYPE(0x{c.vt >> 56:02x}, 0x{c.vt & 0xFFF:03x})")
    lines.append(f"    li a1, {c.vl}")
    lines.append("    vsetvl t1, a1, t0")
    lines.append(f"    csrwi frm, {c.rm}")
    lines.append("    csrw fflags, x0")
    lines.append("    li s1, 0")
    lines.extend("    " + x for x in c.pre)
    lines.append(f"    .word 0x{c.insn:08x}")
    lines.append("    csrr s2, fflags")
    if c.trap:
        lines.append("    li t1, CAUSE_ILLEGAL_INSTRUCTION")
        lines.append("    mv a0, s10")
        lines.append("    bne s1, t1, fail")
    else:
        lines.append("    mv a0, s10")
        lines.append("    bnez s1, fail")
        lines.append(f"    li t1, 0x{c.expect_flags:x}")
        lines.append("    bne s2, t1, fail")
    lines.append(f"    li a1, {g.emul_c * VLENB}")
    lines.append(f"    vsetvli t1, a1, e8, m{g.emul_c}, ta, ma")
    lines.append("    la a2, c_out")
    lines.append(f"    vse8.v v{VD}, (a2)")
    lines.append(f"    la a3, c{n}_expect")
    lines.append(f"    li a4, {g.emul_c * VLENB}")
    lines.append("    jal check_bytes")

    for name, buf in (
        ("a", c.A),
        ("b", c.B),
        ("c", c.C),
        ("v0", c.v0),
        ("expect", c.expect_c),
    ):
        data.append(f"c{n}_{name}:")
        for off in range(0, len(buf), 16):
            data.append(
                "    .byte " + ", ".join(f"0x{b:02x}" for b in buf[off : off + 16])
            )


def write_test(path, doc, cases, rnd_mode=None):
    lines, data = (
        [HEADER.format(doc=doc, rnd=rnd_mode or DEFAULT_RND)],
        [".data", ".balign 64", "c_out:", "    .fill 256, 1, 0"],
    )
    for n, c in enumerate(cases, start=1):
        emit_case(n, c, lines, data)
    lines.append(FOOTER)
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n" + "\n".join(data) + "\n")


def doc_lines(text):
    return "\n".join("# " + t if t else "#" for t in text.strip("\n").split("\n"))


# ---------------------------------------------------------------------------
# Test files.
# ---------------------------------------------------------------------------

RMS = [RNE, RTZ, RDN, RUP, RMM]


def fp_family(rng, W, sew_rows, modes, rm_start=0):
    """All (altfmt_A, altfmt_B, altfmt) rows of the given (SEW, input width).
    Case n uses rounding mode RMS[(rm_start + n) % len(RMS)]."""
    cases, n = [], rm_start
    for sew, in_alts, c_alts in sew_rows:
        for alt_a, alt_b in in_alts:
            for alt in c_alts:
                for mode in modes:
                    cases.append(
                        fp_case(rng, W, sew, alt_a, alt_b, alt, mode, RMS[n % len(RMS)])
                    )
                    n += 1
    return cases


OFP8_PAIRS = [(0, 0), (0, 1), (1, 0), (1, 1)]
ALL_MODES = ["vm1", "bs32", "bs16"]
MX_MODES = ["bs32", "bs16"]


E5M2_INF = 0x7C
E5M2_MAX = 0x7B


def set_scale(g, v0, m, s, scale_a=None, scale_b=None):
    """Overwrite the E8M0 scale pair for row/column m, block s."""
    R = g.lam * g.sew // 16
    pair = get_elem(v0, 16, m * R + s)
    if scale_a is not None:
        pair = (pair & 0xFF00) | scale_a
    if scale_b is not None:
        pair = (pair & 0x00FF) | (scale_b << 8)
    put_elem(v0, 16, m * R + s, pair)


def special_cases(rng, rnd_mode):
    """The MX special-value cases, with expected values for rnd_mode."""
    bc = functools.partial(build_case, rnd_mode=rnd_mode)

    def nan_scale(g, A, B, C, v0):
        set_scale(g, v0, 0, 1, scale_a=E8M0_NAN)
        for k in range(32, 48):
            put_elem(A, g.eew_a, g.a_idx(0, k), E5M2_MAX)

    def scale_ovf(g, A, B, C, v0):
        """E8M0 0xFE (2^127) as scale_A for every element of row 1, block 0,
        combined with each column's near-2^0 scale_B: a combined exponent
        far outside FP16's range. combine_scale_exponents raises no flags
        (S:2010-2036); the exponent is applied exactly to each group sum,
        which then overflows FP16 directly at its single rounding, OF|NX.
        Round-up sends every overflowing positive-magnitude group to +inf
        but every overflowing negative-magnitude group to FP16's largest
        finite negative value instead of -inf, so (unlike bf16-ovf's
        round-to-nearest-even, which can collide opposite-signed groups
        into the default NaN) this rounding mode cannot produce a NaN
        here."""
        set_scale(g, v0, 1, 0, scale_a=0xFE)

    def inf_times_zero(g, A, B, C, v0):
        put_elem(A, g.eew_a, g.a_idx(2, 0), E5M2_INF)
        put_elem(B, g.eew_a, g.b_idx(0, 0), 0x00)

    def tiny_scale(g, A, B, C, v0):
        """Every E8M0 scale field is 0x00: every combined exponent is -254.
        combine_scale_exponents raises no flags reading or combining them
        (S:2010-2036); the exponent is applied exactly to each (generally
        nonzero) group sum, which is then far below FP32's minimum
        subnormal 2^-149 at its single rounding to fmt_C, underflowing to
        +0 under round-to-nearest-even, UF|NX."""
        for p in range(VLEN // 16):
            put_elem(v0, 16, p, 0x0000)

    def bf16_ovf(g, A, B, C, v0):
        """E8M0 0xFE (2^127) for both scale_A of row 0 and scale_B of
        column 1, block 0: the combined exponent at C[0][1] is 254, far
        outside BF16's range. The exponent is applied exactly to each group sum
        before its single rounding to BF16; round-to-nearest-even
        overflows every group, of either sign, to a signed infinity (not a
        separate scale conversion), and opposite-signed groups of the same
        output element collide into the default NaN, NV, in addition to
        the OF|NX of each overflowing rounding."""
        set_scale(g, v0, 0, 0, scale_a=0xFE)
        set_scale(g, v0, 1, 0, scale_b=0xFE)

    def scale_pair_exact_unity(g, A, B, C, v0):
        """scale_A of row 0 is the E8M0 field 0x00 (2^-127); scale_B of
        column 2 is the E8M0 field 0xFE (2^127). Their combined exponent at
        C[0][2] is (-127)+127 = 0: an exact unity scale, applied with no
        flags (S:2010-2036), even though each individual encoded scale is
        as extreme as possible. Converting each scale to fmt_C separately
        would give +0 and +inf, and multiplying them in fmt_C would give
        the default NaN, NV. The specification converts neither scale and
        forms no such product (S:2010-2023), so C[0][2] is the group sum
        rounded to FP16 exactly as if unscaled.
        (Column 2's scale_B of 2^127 also combines with other rows'
        near-2^0 scale_A there, overflowing those elements under
        round-to-nearest-even the same way bf16-ovf does.)"""
        set_scale(g, v0, 0, 0, scale_a=0x00)
        set_scale(g, v0, 2, 0, scale_b=0xFE)

    def scale_rtz_max_finite(g, A, B, C, v0):
        """E8M0 0xFE (2^127) converts to FP16's maximum finite value 65504
        under round-towards-zero, not +inf (contrast scale_ovf, which uses
        round-up). Row 0's scale_A is 0xFE; every scale_B is the E8M0
        field for 2^0 = 1.0, so the combined exponent at every row-0
        element is exactly 127. A[0][0] and B[0][0] are 1.0 (E5M2), every
        other A/B element is 0, so the exact group sum at C[0][0] is
        1.0 * 2^127 = 2^127; rounding that directly to FP16 under
        round-towards-zero does not round to infinity on overflow, giving
        the maximum finite value 65504 instead (OF|NX), added to an
        initial C of 0: the result distinguishes the maximum finite value
        from +inf, which round-to-nearest-even or round-up would give
        instead. Every other output element's exact group sum is zero
        (zero times 2^127 is still exactly zero, not zero times infinity,
        since the exponent is never materialized as its own floating-point
        value), so those elements keep their initial random C value
        unchanged."""
        for i in range(g.M):
            for k in range(g.K):
                put_elem(A, g.eew_a, g.a_idx(i, k), 0)
        for j in range(g.M):
            for k in range(g.K):
                put_elem(B, g.eew_a, g.b_idx(k, j), 0)
        one = pack("e5m2", 0, bias("e5m2"), 0)
        put_elem(A, g.eew_a, g.a_idx(0, 0), one)
        put_elem(B, g.eew_a, g.b_idx(0, 0), one)
        put_elem(C, g.sew, g.c_idx(0, 0), 0)
        for p in range(VLEN // 16):
            put_elem(v0, 16, p, E8M0_BIAS | (E8M0_BIAS << 8))
        set_scale(g, v0, 0, 0, scale_a=0xFE)

    def int_overflow(g, A, B, C, v0):
        """dot(0,0) = 5 * 127 * 127 = 80645 > 65504 (FP16 max). Every scale
        pair is the E8M0 field for 2^0 = 1.0, a combined exponent of 0
        (exact, no flags); the exact integer dot product is rounded
        directly to FP16 and overflows, OF|NX. Every other A/B element is
        0, so the scaled term for every other output element is exactly
        +0 and the test is otherwise flag-free."""
        for i in range(g.M):
            for k in range(g.K):
                put_elem(A, g.eew_a, g.a_idx(i, k), 0)
        for j in range(g.M):
            for k in range(g.K):
                put_elem(B, g.eew_a, g.b_idx(k, j), 0)
        for k in range(5):
            put_elem(A, g.eew_a, g.a_idx(0, k), 127)
            put_elem(B, g.eew_a, g.b_idx(k, 0), 127)
        put_elem(C, g.sew, g.c_idx(0, 0), 0)
        for p in range(VLEN // 16):
            put_elem(v0, 16, p, E8M0_BIAS | (E8M0_BIAS << 8))

    def tiny_scale_min_subnormal(g, A, B, C, v0):
        """The same E8M0 0x00 scale fields as tiny_scale (every combined
        exponent -254), but with C[0][0] forced to +0 first. tiny_scale's
        random initial C absorbs the rounded-up minimum subnormal without
        changing a single bit (any ordinary-magnitude C already has an ULP
        far larger than 2^-149, so adding one ULP of it back rounds to the
        same C exactly); the fflags are UF|NX either way, from the tiny
        rounding itself, not from the add. Forcing C[0][0] = +0 makes the
        round-up outcome observable there: round-to-nearest-even at
        tiny_scale's single rounding sends C[0][0]'s group sum to +0, but
        round-up here sends it to a nonzero multiple of the minimum
        positive FP32 subnormal instead."""
        tiny_scale(g, A, B, C, v0)
        put_elem(C, g.sew, g.c_idx(0, 0), 0)

    def spec_example_2pow_20(g, A, B, C, v0):
        """The exact-scaling example given by the specification text at
        S:2025-2029: scales 2^-15 and 2^-15 (E8M0 field 0x70 each) have the
        combined exponent -30. A[0][0] and B[0][0] are 32.0 (E5M2); every
        other A/B element is 0, so the exact group sum at C[0][0] is
        32 * 32 = 2^10. Applying the combined exponent -30 to that exact
        sum gives 2^-20, which is exactly representable as an FP16
        subnormal (FP16's minimum subnormal is 2^-24), so C[0][0] = 2^-20
        added to an initial C of 0 raises no flags at all. Rounding the
        scale product 2^-30 to FP16 first, which S:2010-2023 does not do,
        would instead give +0 (2^-30 is far below FP16's minimum
        subnormal) and discard this contribution entirely."""
        for i in range(g.M):
            for k in range(g.K):
                put_elem(A, g.eew_a, g.a_idx(i, k), 0)
        for j in range(g.M):
            for k in range(g.K):
                put_elem(B, g.eew_a, g.b_idx(k, j), 0)
        thirty_two = pack("e5m2", 0, bias("e5m2") + 5, 0)
        put_elem(A, g.eew_a, g.a_idx(0, 0), thirty_two)
        put_elem(B, g.eew_a, g.b_idx(0, 0), thirty_two)
        put_elem(C, g.sew, g.c_idx(0, 0), 0)
        for p in range(VLEN // 16):
            put_elem(v0, 16, p, E8M0_BIAS | (E8M0_BIAS << 8))
        set_scale(g, v0, 0, 0, scale_a=0x70, scale_b=0x70)

    def neg_zero_sum(g, A, B, C, v0):
        """C[0][0] = -0 and every A[0][k]*B[k][0] product (k=0..K-1) is
        exactly -0 (A=+0, B=-1.0 fp16). A W=1 group is a single product,
        not a sum starting from a literal +0 (S:1531-1532), so C[0][0]
        stays -0 under round-to-nearest-even instead of becoming +0."""
        neg_one = pack("fp16", 1, bias("fp16"), 0)
        neg_zero = pack("fp16", 1, 0, 0)
        for k in range(g.K):
            put_elem(A, g.eew_a, g.a_idx(0, k), 0)
            put_elem(B, g.eew_a, g.b_idx(k, 0), neg_one)
        put_elem(C, g.sew, g.c_idx(0, 0), neg_zero)

    e5 = (1, 1, 0)
    return [
        bc(rng, 2, 16, e5, "bs16", RNE, mutate=nan_scale, note="nan-scale"),
        bc(rng, 2, 16, e5, "bs32", RUP, mutate=scale_ovf, note="scale-ovf"),
        bc(rng, 2, 16, e5, "vm1", RNE, mutate=inf_times_zero, note="inf*0"),
        bc(rng, 2, 16, e5, "bs16", RTZ, mutate=inf_times_zero, note="inf*0"),
        bc(rng, 4, 32, (0, 1, 0), "bs32", RNE, mutate=tiny_scale, note="tiny-scale"),
        bc(rng, 2, 16, (0, 0, 1), "bs32", RNE, mutate=bf16_ovf, note="bf16-ovf"),
        bc(
            rng,
            4,
            32,
            (0, 1, 0),
            "bs32",
            RUP,
            mutate=tiny_scale_min_subnormal,
            note="tiny-scale-min-subnormal",
        ),
        bc(
            rng,
            2,
            16,
            e5,
            "bs32",
            RNE,
            mutate=scale_pair_exact_unity,
            note="scale-pair-exact-unity",
        ),
        bc(
            rng,
            2,
            16,
            e5,
            "bs32",
            RTZ,
            mutate=scale_rtz_max_finite,
            note="scale-rtz-max-finite",
        ),
        bc(
            rng,
            2,
            16,
            (0, 0, 0),
            "bs32",
            RNE,
            int_inputs=True,
            mutate=int_overflow,
            note="int-overflow",
        ),
        bc(rng, 4, 32, (1, 0, 0), "bs32", RDN, lmul=2, note="partial"),
        bc(rng, 4, 32, (0, 0, 0), "bs32", RMM, int_inputs=True, lmul=2, note="partial"),
        bc(
            rng,
            8,
            64,
            (0, 0, 0),
            "bs16",
            RNE,
            int_inputs=True,
            mutate=nan_scale_b,
            note="nan-scale-b",
        ),
        bc(
            rng,
            4,
            32,
            (1, 1, 0),
            "bs32",
            RNE,
            mutate=double_round_fp,
            note="exact-scale",
        ),
        bc(
            rng,
            2,
            16,
            (0, 0, 0),
            "bs32",
            RNE,
            int_inputs=True,
            mutate=double_round_int,
            note="exact-scale",
        ),
        bc(
            rng,
            2,
            16,
            e5,
            "bs32",
            RNE,
            mutate=spec_example_2pow_20,
            note="spec-example-2pow-20",
        ),
        bc(
            rng,
            1,
            16,
            (0, 0, 0),
            "vm1",
            RNE,
            mutate=neg_zero_sum,
            note="neg-zero-sum",
        ),
    ]


def single_group(c_bits, terms):
    """C[0][0] = c_bits and A[0][k] * B[k][0] = a * b for each (k, a, b) in
    terms. Every other product of row 0 of A, and of those k rows of B in
    other columns, is +-0, so C[0][0] shows these groups alone."""

    def mutate(g, A, B, C, v0):
        for k in range(g.K):
            put_elem(A, g.eew_a, g.a_idx(0, k), 0)
        for k, a, b in terms:
            for j in range(1, g.M):
                put_elem(B, g.eew_a, g.b_idx(k, j), 0)
            put_elem(A, g.eew_a, g.a_idx(0, k), a)
            put_elem(B, g.eew_a, g.b_idx(k, 0), b)
        put_elem(C, g.sew, g.c_idx(0, 0), c_bits)

    return mutate


RND_DOC = """\
The FP group profile G=1, psm=0, rnd={rnd}, selected by {override}.
The same inputs run in test_ime_mx_rnd_xct.S, test_ime_mx_rnd_frm.S and
test_ime_mx_rnd_rto.S; only the expected values differ. Per group, with
e = 0 for vm=1:
  xct: C = round_frm(C + S*2^e), one rounding (fp_add_internal).
  frm: C = round_frm(C + round_frm(S*2^e)).
  rto: C = round_frm(C + round_rto(S*2^e)); round-to-odd truncates, sets the
       least significant bit when inexact, and overflows to the largest
       finite value.
Cases (C[0][0] shows the named effect; results for xct / frm / rto):
  fused: vfmmacc.vv FP32, A[0][0] = B[0][0] = 1+2^-12, C = -1, RNE. S is
    1 + 2^-11 + 2^-24: 0x3a000400 / 0x3a000000 NX / 0x3a000800 NX.
  s-ovf: vfwmmacc.vv E4M3 -> FP16, one group of products 128*256 twice
    (S = 2^16), C = -65504, RNE: 0x5000 (32) / 0x7c00 (+inf) OF|NX /
    0x0000 OF|NX.
  e4m3-ovf: vfmmacc.vv E4M3 -> E4M3, one product 16*32 = 512, C = +0, RNE:
    the E4M3 NaN 0x7f OF|NX / the same / 448 (0x7e) OF|NX.
Then random rows (vfmmacc FP32, vfwmmacc OFP8 -> FP16/BF16, vfqmmacc
OFP8 -> FP32; vm=1, BS=32 and BS=16) and the cases of
test_ime_mx_special.S (see its description; that file runs with rnd=frm),
all with expected values for rnd={rnd}."""


def rnd_cases(rnd_mode):
    """The test_ime_mx_rnd_<rnd_mode>.S cases. Fixed seeds keep the inputs
    the same for every rnd_mode."""
    rng = random.Random(9)
    bc = functools.partial(build_case, rnd_mode=rnd_mode)
    fp32_a = 0x3F800800  # 1 + 2^-12
    fp32_m1 = 0xBF800000  # -1.0
    e4m3_128, e4m3_256 = 0x70, 0x78
    e4m3_16, e4m3_32 = 0x58, 0x60
    fp16_mmax = 0xFBFF  # -65504
    cases = [
        bc(
            rng,
            1,
            32,
            (0, 0, 0),
            "vm1",
            RNE,
            mutate=single_group(fp32_m1, [(0, fp32_a, fp32_a)]),
            note="fused",
        ),
        bc(
            rng,
            2,
            16,
            (0, 0, 0),
            "vm1",
            RNE,
            mutate=single_group(
                fp16_mmax, [(0, e4m3_128, e4m3_256), (1, e4m3_128, e4m3_256)]
            ),
            note="s-ovf",
        ),
        bc(
            rng,
            1,
            8,
            (0, 0, 0),
            "vm1",
            RNE,
            mutate=single_group(0, [(0, e4m3_16, e4m3_32)]),
            note="e4m3-ovf",
        ),
    ]
    cases += [bc(rng, 1, 32, (0, 0, 0), "vm1", rm) for rm in (RNE, RTZ, RUP)]
    for W, sew, alts in ((2, 16, (0, 1, 0)), (2, 16, (1, 0, 1)), (4, 32, (1, 1, 0))):
        for n, mode in enumerate(ALL_MODES):
            cases.append(bc(rng, W, sew, alts, mode, RMS[(n + sew) % len(RMS)]))
    cases += special_cases(random.Random(10), rnd_mode)
    return cases


def zero_row0(g, A, C):
    for k in range(g.K):
        put_elem(A, g.eew_a, g.a_idx(0, k), 0)
    put_elem(C, g.sew, g.c_idx(0, 0), 0)


def double_round_fp(g, A, B, C, v0):
    """S = 1.25 + 2^-32 exactly (E5M2 1.25*1.0 + 2^-16*2^-16 products);
    combined exponent -148 (scale 2^-148), FP32 C. fp_internal_scale
    applies the exponent to the exact, unrounded S (S:2010-2036): 2*S
    units of the minimum FP32 subnormal 2^-149 is 2.5 plus a tiny
    remainder, which rounds unambiguously up to 3 at the single rounding
    this rule specifies (S:2100-2109). Rounding S to FP32 before scaling
    would instead discard the 2^-32 term -- far below FP32's ULP at 1.25
    -- rounding S down to exactly 1.25 first; scaling that already-rounded
    1.25 gives an exact tie of 2.5 units, which rounds to the even value
    2 instead of 3."""
    zero_row0(g, A, C)
    for k, a, b in ((0, 0x3D, 0x3C), (1, 0x01, 0x01)):
        put_elem(A, g.eew_a, g.a_idx(0, k), a)
        put_elem(B, g.eew_a, g.b_idx(k, 0), b)
    set_scale(g, v0, 0, 0, scale_a=53)
    set_scale(g, v0, 0, 0, scale_b=53)


def double_round_int(g, A, B, C, v0):
    """dot = 64*32 + 1*1 = 2049 exactly; combined exponent -36 (scale
    2^-36), FP16 C (minimum subnormal 2^-24). fp_internal_scale applies the
    exponent to the exact integer dot product (S:1283-1295, S:2010-2036):
    2049 * 2^-36 is 0.5002 units of 2^-24, which rounds unambiguously up to
    1 at the single rounding this rule specifies. Rounding the dot product
    to FP16 before scaling would instead hit a tie at FP16's ULP there
    (2049 is equidistant between 2048 and 2050), rounding down to the even
    value 2048 first; scaling that already-rounded value gives an exact
    tie of 0.5 units, which rounds to the even value 0 instead of 1."""
    zero_row0(g, A, C)
    for k, a, b in ((0, 64, 32), (1, 1, 1)):
        put_elem(A, g.eew_a, g.a_idx(0, k), a)
        put_elem(B, g.eew_a, g.b_idx(k, 0), b)
    set_scale(g, v0, 0, 0, scale_a=109)
    set_scale(g, v0, 0, 0, scale_b=109)


def nan_scale_b(g, A, B, C, v0):
    """E8M0 NaN as the B scale of column 1, block 3 (last block)."""
    set_scale(g, v0, 1, 3, scale_b=E8M0_NAN)


def illegal_cases(rng):
    T = {"trap": True}
    return [
        build_case(
            rng,
            2,
            8,
            (1, 1, 0),
            "bs32",
            lam=2,
            lmul=1,
            note="SEW=8 OFP4 altfmt_A=altfmt_B=1 reserved",
            **T,
        ),
        build_case(
            rng, 4, 16, (0, 0, 0), "bs32", lmul=8, note="control: BS=32, LMUL=8"
        ),
        build_case(
            rng, 4, 16, (0, 0, 0), "bs16", lmul=8, note="BS=16 W*LMUL=32>SEW", **T
        ),
        build_case(
            rng, 2, 16, (0, 0, 0), "bs32", regs=(0, VS2, VD), note="vs1=v0", **T
        ),
        build_case(
            rng, 2, 16, (0, 0, 0), "bs32", regs=(VS1, 0, VD), note="vs2=v0", **T
        ),
        build_case(
            rng, 2, 16, (0, 0, 0), "bs32", regs=(VS1, VS2, 0), note="vd=v0", **T
        ),
        build_case(rng, 4, 16, (1, 0, 0), "bs32", note="OFP4 altfmt_A=1", **T),
        build_case(rng, 4, 32, (0, 0, 1), "bs32", note="FP32 C altfmt=1", **T),
        build_case(rng, 4, 32, (0, 0, 1), "vm1", note="FP32 C altfmt=1", **T),
        build_case(rng, 8, 64, (0, 0, 1), "bs16", note="FP64 C altfmt=1", **T),
        build_case(
            rng, 2, 16, (0, 1, 0), "bs32", int_inputs=True, note="MXINT unsigned B", **T
        ),
        build_case(
            rng,
            2,
            32,
            (0, 0, 0),
            "bs32",
            int_inputs=True,
            lam=2,
            lmul=1,
            note="vfwimmacc SEW=32",
            **T,
        ),
        build_case(
            rng,
            4,
            64,
            (0, 0, 0),
            "bs32",
            int_inputs=True,
            lam=1,
            lmul=1,
            note="vfqimmacc SEW=64",
            **T,
        ),
        build_case(
            rng,
            2,
            32,
            (0, 0, 0),
            "bs32",
            lam=2,
            lmul=1,
            note="vfwmmacc FP16->FP32 MX",
            **T,
        ),
        build_case(
            rng,
            2,
            16,
            (0, 0, 0),
            "bs32",
            pre=["li t1, 1", "csrw vstart, t1"],
            note="vstart=1",
            **T,
        ),
        build_case(rng, 2, 16, (0, 0, 0), "bs32", vl=95, note="VL not a multiple", **T),
        build_case(
            rng, 2, 16, (0, 0, 0), "bs32", pre=["csrwi frm, 5"], note="frm=5", **T
        ),
        build_case(
            rng,
            2,
            16,
            (0, 0, 0),
            "bs32",
            int_inputs=True,
            op="vmmacc",
            lam=2,
            lmul=1,
            note="vmmacc vm=0",
            **T,
        ),
        build_case(
            rng,
            2,
            16,
            (0, 0, 0),
            "bs32",
            op="vfmmacc",
            lam=2,
            lmul=1,
            note="vfmmacc vm=0",
            **T,
        ),
    ]


def gate_cases(rng, rng8):
    """rng8 draws the data of the OFP8-accumulator cases, so adding them
    does not change the data of the cases drawn from rng."""
    T = {"trap": True}
    return [
        build_case(rng, 2, 16, (0, 0, 0), "bs32", note="Zvvxofp8fp16mm"),
        build_case(rng, 2, 16, (0, 0, 0), "bs16", note="needs Zvvxnofp8fp16mm", **T),
        build_case(rng, 2, 16, (1, 0, 0), "vm1", note="base implied by MX"),
        build_case(rng, 2, 16, (0, 0, 1), "bs32", note="needs Zvvxofp8bf16mm", **T),
        build_case(rng, 2, 16, (0, 0, 1), "vm1", note="base not implied", **T),
        build_case(
            rng, 4, 32, (0, 0, 0), "bs16", int_inputs=True, note="Zvvxni8fp32mm"
        ),
        build_case(
            rng, 4, 32, (0, 0, 0), "bs32", int_inputs=True, note="implied Zvvxi8fp32mm"
        ),
        build_case(
            rng,
            4,
            16,
            (0, 0, 0),
            "bs32",
            int_inputs=True,
            note="needs Zvvxi4fp16mm",
            **T,
        ),
        build_case(
            rng,
            4,
            32,
            (0, 0, 0),
            "vm1",
            int_inputs=True,
            op="vqmmacc",
            note="vqmmacc needs Zvvmm",
            **T,
        ),
        build_case(rng, 8, 64, (0, 0, 0), "vm1", note="vf8wmmacc needs Zvvfmm", **T),
        build_case(rng, 4, 32, (0, 0, 0), "vm1", note="vfqmmacc base not implied", **T),
        # An individual (non-MX) extension enabled alone, with neither
        # family flag (Zvvmm/Zvvfmm) set, legalizes only its own row.
        build_case(
            rng,
            1,
            8,
            (0, 0, 0),
            "vm1",
            int_inputs=True,
            op="vmmacc",
            note="Zvvi8mm enabled alone",
        ),
        build_case(
            rng,
            1,
            16,
            (0, 0, 0),
            "vm1",
            int_inputs=True,
            op="vmmacc",
            note="Zvvi16mm not enabled",
            **T,
        ),
        build_case(rng, 1, 16, (0, 0, 0), "vm1", note="Zvvfp16mm enabled alone"),
        build_case(
            rng,
            1,
            16,
            (0, 1, 0),
            "vm1",
            note="mixed FP16/BF16 also needs Zvvbf16mm",
            **T,
        ),
        # Zvvxnofp4ofp8mm implies Zvvxofp4ofp8mm, which implies the base
        # row Zvvofp4ofp8mm. Zvvofp8mm (vfmmacc SEW=8) is not implied.
        build_case(rng8, 2, 8, (0, 0, 0), "bs16", note="Zvvxnofp4ofp8mm"),
        build_case(rng8, 2, 8, (0, 0, 1), "bs32", note="implied Zvvxofp4ofp8mm"),
        build_case(rng8, 2, 8, (0, 0, 0), "vm1", note="implied Zvvofp4ofp8mm"),
        build_case(rng8, 1, 8, (0, 0, 0), "vm1", note="needs Zvvofp8mm", **T),
    ]


def ofp8_cases(rng):
    """OFP8-accumulator rows (AMB-03): vfmmacc.vv SEW=8 (Zvvofp8mm) and
    vfwmmacc.vv SEW=8 OFP4 -> OFP8 (Zvvofp4ofp8mm, Zvvx[n]ofp4ofp8mm)."""
    T = {"trap": True}

    def overflow(a, b, c):
        """C[0][0] = c, A[0][0] * B[0][0] = a * b, and every other product
        that involves A[0][0] or row 0 of A is +-0, so C[0][0] shows the
        overflow result alone and no other element of C overflows."""

        def mutate(g, A, B, C, v0):
            for k in range(1, g.K):
                put_elem(A, g.eew_a, g.a_idx(0, k), 0)
            for j in range(1, g.M):
                put_elem(B, g.eew_a, g.b_idx(0, j), 0)
            put_elem(A, g.eew_a, g.a_idx(0, 0), a)
            put_elem(B, g.eew_a, g.b_idx(0, 0), b)
            put_elem(C, g.sew, g.c_idx(0, 0), c)

        return mutate

    # E5M2 57344 (largest finite) + 57344 * 1.0 overflows; the sign of the
    # second form is negative.
    e5_pos = overflow(0x7B, 0x3C, 0x7B)
    e5_neg = overflow(0xFB, 0x3C, 0xFB)
    # E4M3 448 (largest finite) + 448 * 1.0 overflows.
    e4_pos = overflow(0x7E, 0x38, 0x7E)

    def e4_inf(g, A, B, C, v0):
        """B[0][0] is E5M2 +inf and every A[i][0] is 1.0, so each group sum
        of column 0 is an exact +inf (no inf * 0), which E4M3 cannot
        encode: column 0 becomes the E4M3 NaN with NV."""
        for i in range(g.M):
            put_elem(A, g.eew_a, g.a_idx(i, 0), 0x3C)
        put_elem(B, g.eew_a, g.b_idx(0, 0), 0x7C)

    def big_scale(g, A, B, C, v0):
        """E8M0 2^9 as scale_A for every element of row 0, block 0,
        combined with column 0's near-2^0 scale_B: a combined exponent far
        outside E4M3's range. combine_scale_exponents raises no flags
        reading or combining the scales (S:2010-2036); fp_internal_scale
        applies the exponent exactly to the unrounded group sum, which then
        overflows E4M3 directly at its single rounding, OF|NX."""
        set_scale(g, v0, 0, 0, scale_a=E8M0_BIAS + 9)

    # vfmmacc SEW=8 takes every OFP8 input pair; vfwmmacc SEW=8 has OFP4
    # inputs only (altfmt_A=altfmt_B=0). The rounding-mode cycle continues
    # from the vfmmacc rows into the vfwmmacc rows.
    cases = fp_family(rng, 1, [(8, OFP8_PAIRS, [0, 1])], ["vm1"])
    cases += fp_family(rng, 2, [(8, [(0, 0)], [0, 1])], ALL_MODES, len(cases))
    e5 = (1, 1, 1)
    cases += [
        build_case(rng, 1, 8, e5, "vm1", RNE, mutate=e5_pos, note="e5m2-ovf-inf"),
        build_case(rng, 1, 8, e5, "vm1", RUP, mutate=e5_pos, note="e5m2-ovf-inf"),
        build_case(rng, 1, 8, e5, "vm1", RDN, mutate=e5_neg, note="e5m2-ovf-inf"),
        build_case(rng, 1, 8, e5, "vm1", RTZ, mutate=e5_pos, note="e5m2-ovf-max"),
        build_case(
            rng, 1, 8, (0, 0, 0), "vm1", RNE, mutate=e4_pos, note="e4m3-ovf-nan"
        ),
        build_case(
            rng, 1, 8, (0, 0, 0), "vm1", RMM, mutate=e4_pos, note="e4m3-ovf-nan"
        ),
        build_case(
            rng, 1, 8, (0, 0, 0), "vm1", RTZ, mutate=e4_pos, note="e4m3-ovf-max"
        ),
        build_case(
            rng, 1, 8, (1, 1, 0), "vm1", RNE, mutate=e4_inf, note="e4m3-inf-nan"
        ),
        build_case(
            rng, 2, 8, (0, 0, 0), "bs32", RNE, mutate=big_scale, note="e4m3-scale-nan"
        ),
        build_case(
            rng, 2, 8, (0, 0, 0), "bs16", RTZ, mutate=big_scale, note="e4m3-scale-max"
        ),
        # Reserved rows and the BS=16 LMUL limit (W * LMUL <= SEW).
        build_case(rng, 2, 8, (1, 1, 0), "vm1", note="OFP4 altfmt_A=1", **T),
        build_case(rng, 2, 8, (0, 1, 1), "bs32", note="OFP4 altfmt_B=1", **T),
        build_case(
            rng, 2, 8, (0, 0, 0), "bs16", lmul=8, note="BS=16 W*LMUL=16>SEW", **T
        ),
        build_case(rng, 2, 8, (0, 0, 0), "bs32", lmul=8, note="control: BS=32, LMUL=8"),
        build_case(
            rng, 1, 8, (0, 0, 0), "bs32", op="vfmmacc", note="vfmmacc vm=0", **T
        ),
    ]
    return cases


def fp_one(fmt):
    """Encoding of +1.0."""
    return pack(fmt, 0, bias(fmt), 0)


def group_tie(fa, fb, fc):
    """C[0][0] = 2^(mbits+1) (ulp 2); row 0 of A is zero except two 1.0
    products in the first group (k = 0, 1) against column 0 of B."""

    def mutate(g, A, B, C, v0):
        for k in range(g.K):
            put_elem(A, g.eew_a, g.a_idx(0, k), 0)
        for k in (0, 1):
            put_elem(A, g.eew_a, g.a_idx(0, k), fp_one(fa))
            put_elem(B, g.eew_a, g.b_idx(k, 0), fp_one(fb))
        put_elem(C, g.sew, g.c_idx(0, 0), pack(fc, 0, bias(fc) + FMT[fc][2] + 1, 0))

    return mutate


def fp_row_cases(rng):
    # (W, SEW, [(altfmt_A, altfmt_B, altfmt), ...]) per tbl-fp-encoding-map row
    # group. SEW=16 W=1 lists every (altfmt_A, altfmt_B, altfmt) combination
    # the table marks legal: same-format inputs (FP16xFP16, BF16xBF16) are
    # legal only into the matching C format, and a mixed FP16/BF16 input pair
    # is legal into either C format. SEW=32/64 W=1 and SEW=64 W=2 ignore
    # altfmt_A/altfmt_B for their FP32/FP64 inputs (S:1127, S:1489-1493), so
    # altfmt_A=1 is included to show it still executes.
    rows = [
        (1, 16, [(0, 0, 0), (1, 1, 1), (0, 1, 0), (0, 1, 1), (1, 0, 0), (1, 0, 1)]),
        (1, 32, [(0, 0, 0), (1, 0, 0)]),
        (1, 64, [(0, 0, 0), (1, 0, 0)]),
        (2, 32, [(a, b, 0) for a, b in OFP8_PAIRS]),
        (2, 64, [(0, 0, 0), (1, 0, 0)]),
        (4, 64, [(a, b, 0) for a, b in OFP8_PAIRS]),
        (8, 32, [(0, 0, 0)]),
        (8, 64, [(a, b, 0) for a, b in OFP8_PAIRS]),
    ]
    cases, n = [], 0
    for W, sew, triples in rows:
        for alt_a, alt_b, alt in triples:
            cases.append(
                build_case(rng, W, sew, (alt_a, alt_b, alt), "vm1", RMS[n % len(RMS)])
            )
            n += 1
        if W > 1:
            last_b = triples[-1][1]
            g_in = sew // W
            fa, fb = IN_FMT[(g_in, 0)], IN_FMT[(g_in, last_b)]
            cases.append(
                build_case(
                    rng,
                    W,
                    sew,
                    (0, last_b, 0),
                    "vm1",
                    RNE,
                    mutate=group_tie(fa, fb, C_FMT[(sew, 0)]),
                    note="group-tie",
                )
            )
    return cases


def main():
    out = (
        sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.abspath(__file__))
    )
    self_check()
    rng = random.Random(2026)

    files = {
        "test_ime_mx_vfwmmacc.S": (
            (
                "vfwmmacc.vv (W=2), SEW=16: OFP8 E4M3/E5M2 (all A/B pairs) -> FP16/BF16,\n"
                "unscaled (vm=1) and MX with BS=32 and BS=16. lambda=4, LMUL=8, K_eff=64."
            ),
            fp_family(rng, 2, [(16, OFP8_PAIRS, [0, 1])], ALL_MODES),
        ),
        "test_ime_mx_vfqmmacc.S": (
            (
                "vfqmmacc.vv (W=4): SEW=16 OFP4 E2M1 -> FP16/BF16 (lambda=4, LMUL=4) and\n"
                "SEW=32 OFP8 (all A/B pairs) -> FP32 (lambda=2, LMUL=8); unscaled (vm=1)\n"
                "and MX with BS=32 and BS=16. K_eff=64."
            ),
            fp_family(
                rng, 4, [(16, [(0, 0)], [0, 1]), (32, OFP8_PAIRS, [0])], ALL_MODES
            ),
        ),
        "test_ime_mx_vf8wmmacc.S": (
            (
                "vf8wmmacc.vv (W=8) MX: SEW=32 OFP4 E2M1 -> FP32 (lambda=2, LMUL=4) and\n"
                "SEW=64 OFP8 (all A/B pairs) -> FP64 (lambda=1, LMUL=8); BS=32 and\n"
                "BS=16. K_eff=64."
            ),
            fp_family(rng, 8, [(32, [(0, 0)], [0]), (64, OFP8_PAIRS, [0])], MX_MODES),
        ),
        "test_ime_mx_vfwimmacc.S": (
            (
                "vfwimmacc.vv (vm=0 of vwmmacc, W=2), SEW=16: MXINT8 -> FP16/BF16,\n"
                "BS=32 and BS=16. lambda=4, LMUL=8, K_eff=64."
            ),
            [
                int_case(rng, 2, 16, alt, bs16, RMS[n % 5])
                for n, (alt, bs16) in enumerate(
                    [(0, False), (0, True), (1, False), (1, True)]
                )
            ],
        ),
        "test_ime_mx_vfqimmacc.S": (
            (
                "vfqimmacc.vv (vm=0 of vqmmacc, W=4): SEW=16 MXINT4 -> FP16/BF16\n"
                "(lambda=4, LMUL=4) and SEW=32 MXINT8 -> FP32 (lambda=2, LMUL=8);\n"
                "BS=32 and BS=16. K_eff=64."
            ),
            [
                int_case(rng, 4, sew, alt, bs16, RMS[n % 5])
                for n, (sew, alt, bs16) in enumerate(
                    [
                        (16, 0, False),
                        (16, 0, True),
                        (16, 1, False),
                        (16, 1, True),
                        (32, 0, False),
                        (32, 0, True),
                    ]
                )
            ],
        ),
        "test_ime_mx_vf8wimmacc.S": (
            (
                "vf8wimmacc.vv (vm=0 of v8wmmacc, W=8): SEW=32 MXINT4 -> FP32\n"
                "(lambda=2, LMUL=4) and SEW=64 MXINT8 -> FP64 (lambda=1, LMUL=8);\n"
                "BS=32 and BS=16. K_eff=64."
            ),
            [
                int_case(rng, 8, sew, 0, bs16, RMS[n % 5])
                for n, (sew, bs16) in enumerate(
                    [(32, False), (32, True), (64, False), (64, True)]
                )
            ],
        ),
    }
    files["test_ime_mx_special.S"] = (
        (
            "MX special values and block edge cases (see each case title), with\n"
            "rnd=frm (ime_mx_rnd_frm_override.json); test_ime_mx_rnd_xct.S and\n"
            "test_ime_mx_rnd_rto.S run the same cases under the other rnd values. Reading\n"
            "and combining the paired E8M0 scales into one internal exponent raises\n"
            "no flags; that exponent is applied exactly to the unrounded group sum\n"
            "(or, for the integer path, the exact dot product) before a single\n"
            "rounding to fmt_C (S:2010-2036, S:2100-2109):\n"
            "  nan-scale: E8M0 0xFF for A row 0, block 1 -> row 0 is the canonical NaN;\n"
            "    block 2 of row 0 would overflow FP16 (OF) but must not be evaluated.\n"
            "  scale-ovf: E8M0 0xFE (2^127) as scale_A for A row 1 gives a combined\n"
            "    exponent far outside FP16's range; every group of that row's first\n"
            "    block overflows FP16 at its own single rounding, OF|NX. Round-up sends\n"
            "    positive-magnitude overflow to +inf but negative-magnitude overflow to\n"
            "    FP16's largest finite negative value instead of -inf, so this rounding\n"
            "    mode cannot collide opposite-signed groups into the default NaN here.\n"
            "  inf*0: E5M2 inf times 0 raises NV and gives NaN (vm=1 and vm=0). This is\n"
            "    an A/B input product, not a block scale.\n"
            "  tiny-scale: E8M0 0x00 pairs give a combined exponent of -254; applying\n"
            "    it to a group sum and rounding to FP32 under round-to-nearest-even\n"
            "    underflows to +0, UF|NX.\n"
            "  tiny-scale-min-subnormal: the same -254 exponent, but C[0][0] is forced\n"
            "    to +0 first so round-up's outcome is observable there: it rounds to a\n"
            "    nonzero multiple of FP32's minimum subnormal instead of +0.\n"
            "  scale-pair-exact-unity: scale_A of row 0 is E8M0 0x00 (2^-127) and\n"
            "    scale_B of column 2 is E8M0 0xFE (2^127); their combined exponent at\n"
            "    C[0][2] is exactly 0, applied with no flags even though each encoded\n"
            "    scale is as extreme as possible. Converting each scale to fmt_C\n"
            "    separately would give +0 and +inf, whose product is the default NaN,\n"
            "    NV (S:2010-2023). The same scale_B also overflows other rows at\n"
            "    column 2 under round-to-nearest-even, colliding to NaN the same way\n"
            "    bf16-ovf does.\n"
            "  scale-rtz-max-finite: the same E8M0 0xFE (2^127) as scale-ovf, but under\n"
            "    round-towards-zero the exact group sum 2^127 rounds directly to FP16's\n"
            "    maximum finite value 65504, OF|NX, instead of +inf; paired with a 1.0\n"
            "    scale_B and a single 1.0 x 1.0 product, C[0][0] = 65504 exactly,\n"
            "    distinguishing the maximum finite value from +inf.\n"
            "  int-overflow: an exact MXINT8 dot product of 80645, combined exponent 0\n"
            "    (exact unity scale), overflows FP16 (OF) at its single rounding.\n"
            "  bf16-ovf: E8M0 0xFE as both scale_A and scale_B gives a combined\n"
            "    exponent of 254; every group, of either sign, overflows directly to a\n"
            "    signed infinity under round-to-nearest-even, and opposite-signed\n"
            "    groups collide to the default NaN, NV.\n"
            "  partial: K_eff=16 is a single partial BS=32 block.\n"
            "  exact-scale: the combined exponent is applied to the exact, unrounded\n"
            "    group sum (or exact dot product) before its single rounding to fmt_C;\n"
            "    rounding to fmt_C first would instead tie the other way (FP32 and\n"
            "    FP16).\n"
            "  spec-example-2pow-20: the specification's own exact-scaling example\n"
            "    (S:2025-2029): scales 2^-15 and 2^-15 combine to exponent -30; applied\n"
            "    to an exact group sum of 2^10, the result is 2^-20, exactly\n"
            "    representable in FP16 and flag-free, whereas rounding the scale\n"
            "    product 2^-30 to FP16 first would discard it as +0."
        ),
        special_cases(rng, "frm"),
        "frm",
    )
    files["test_ime_mx_illegal.S"] = (
        (
            "MX illegal encodings; each must raise illegal-instruction and leave C\n"
            "unchanged (see each case title). Legal controls are interleaved."
        ),
        illegal_cases(rng),
    )
    files["test_ime_mx_gate.S"] = (
        (
            "MX extension gating with ime_mx_gate_override.json, which enables only\n"
            "Zvvxofp8fp16mm (BS=32), Zvvxni8fp32mm and Zvvxnofp4ofp8mm (BS=16, each\n"
            "implies its BS=32 extension), Zvvi8mm, and Zvvfp16mm. Base rows are legal\n"
            "only when implied by an enabled extension."
        ),
        gate_cases(rng, random.Random(8)),
    )
    files["test_ime_mx_ofp8.S"] = (
        (
            "OFP8 accumulator rows (ime_mx_override.json): vfmmacc.vv SEW=8, every\n"
            "E4M3/E5M2 input pair into E4M3 (altfmt=0) and E5M2 (altfmt=1) C\n"
            "(lambda=2, LMUL=2), and vfwmmacc.vv SEW=8 OFP4 E2M1 -> E4M3/E5M2, unscaled\n"
            "and MX with BS=32 and BS=16 (lambda=4, LMUL=4, K_eff=32). Rounding to the\n"
            "C format follows the OCP OFP8 non-saturating conversion (AMB-03):\n"
            "  e5m2-ovf-inf: E5M2 overflow gives +-inf with OF|NX under RNE, RUP, RDN.\n"
            "  e5m2-ovf-max: the same overflow under RTZ gives the largest finite value.\n"
            "  e4m3-ovf-nan: E4M3 has no infinity; an overflow that IEEE 754 rounds to\n"
            "    +-inf gives the E4M3 NaN 0x7f with OF|NX (RNE, RMM).\n"
            "  e4m3-ovf-max: under RTZ the overflow gives 448, the largest finite value.\n"
            "  e4m3-inf-nan: an E5M2 inf product rounded to E4M3 gives NaN with NV.\n"
            "  e4m3-scale-nan: a combined E8M0 exponent of 2^9, applied exactly to the\n"
            "    unrounded group sum, overflows E4M3 when rnd=xct rounds C + S once\n"
            "    under RNE, giving the canonical NaN, OF|NX.\n"
            "  e4m3-scale-max: the same exactly scaled group sums under RTZ saturate at\n"
            "    +-448 instead, OF|NX.\n"
            "Reserved OFP4 rows, the BS=16 LMUL limit, and vfmmacc vm=0 trap."
        ),
        ofp8_cases(random.Random(3)),
    )
    files["test_ime_fp_rows.S"] = (
        (
            "Unscaled (vm=1) FP rows on the SoftFloat-era path: vfmmacc FP16/FP32/FP64,\n"
            "vfwmmacc FP16/BF16->FP32 and FP32->FP64, vfqmmacc FP16/BF16->FP64,\n"
            "vf8wmmacc E2M1->FP32 and OFP8->FP64. Random data in all rounding modes,\n"
            "plus a 'group-tie' case per W>1 row: C[0][0] = 2^(p) (ulp 2) and one\n"
            "group holds two products of 1.0. The exact group sum 2 is added once\n"
            "(C + 2); rounding each product into C would tie back to C twice."
        ),
        fp_row_cases(rng),
    )
    for r in ("xct", "frm", "rto"):
        override = (
            "the default config"
            if r == DEFAULT_RND
            else f"ime_mx_rnd_{r}_override.json"
        )
        files[f"test_ime_mx_rnd_{r}.S"] = (
            RND_DOC.format(rnd=r, override=override),
            rnd_cases(r),
            r,
        )
    for name, (doc, cases, *rnd_mode) in files.items():
        write_test(os.path.join(out, name), doc_lines(doc), cases, *rnd_mode)
        print(f"{name}: {len(cases)} cases")


if __name__ == "__main__":
    main()
