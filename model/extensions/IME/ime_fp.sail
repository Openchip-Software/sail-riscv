// =======================================================================================
// This Sail RISC-V architecture model, comprising all files and
// directories except where otherwise noted is subject the BSD
// two-clause license in the LICENSE file.
//
// SPDX-License-Identifier: BSD-2-Clause
// =======================================================================================

// Integrated Matrix Extension (IME / Zvvm) exact floating-point engine.

// The specification's FP matrix pseudocode works on an abstract exact value
// (fp_internal) and rounds it to the C accumulator format only at explicit
// points. This file models that value exactly with unbounded integers:
//
//   decode (E2M1/E4M3/E5M2/FP16/BF16/FP32/FP64)
//        |
//        v
//   ime_fpx = NaN | +-inf | (-1)^sign * mant * 2^exp      (exact)
//        |  ime_fpx_mul / ime_fpx_add (exact, NV flags only)
//        v
//   ime_fp_round     (E4M3/E5M2/FP16/BF16/FP32/FP64, frm, RISC-V flags) -> C bits
//   ime_fp_round_odd (the same formats, round-to-odd, RISC-V flags)    -> C bits
//
// E2M1 is an input format only. Rounding to E2M1 or asking for an E2M1 NaN
// is an internal error.
//
// Results are IEEE 754 correctly rounded. Underflow uses tininess after
// rounding, as RISC-V does. Every materialized NaN is the canonical NaN.
// The OFP8 C formats follow the OCP OFP8 non-saturating conversion: E5M2
// overflows to +-inf like an IEEE format; E4M3 has no infinity, so a result
// IEEE 754 would round to +-inf is the E4M3 NaN instead (AMB-03).

// FP formats that IME matrix instructions read or write.
enum ime_fp_fmt = {
  IME_E2M1,
  IME_E4M3,
  IME_E5M2,
  IME_FP16,
  IME_BF16,
  IME_FP32,
  IME_FP64,
}

// Exact FP value. A finite value is (-1)^sign * mant * 2^exp with mant >= 0;
// mant = 0 is a signed zero. NaN payloads are not significant.
union ime_fpx = {
  IME_FPX_NAN : unit,
  IME_FPX_INF : bits(1),
  IME_FPX_FIN : (bits(1), int, int),
}

// 2^n for n >= 0.
private function ime_pow2(n : int) -> int = shl_int(1, n)

function ime_fmt_ebits(f : ime_fp_fmt) -> int =
  match f {
    IME_E2M1 => 2,
    IME_E4M3 => 4,
    IME_E5M2 => 5,
    IME_FP16 => 5,
    IME_BF16 => 8,
    IME_FP32 => 8,
    IME_FP64 => 11,
  }

function ime_fmt_mbits(f : ime_fp_fmt) -> int =
  match f {
    IME_E2M1 => 1,
    IME_E4M3 => 3,
    IME_E5M2 => 2,
    IME_FP16 => 10,
    IME_BF16 => 7,
    IME_FP32 => 23,
    IME_FP64 => 52,
  }

function ime_fmt_bias(f : ime_fp_fmt) -> int =
  ime_pow2(ime_fmt_ebits(f) - 1) - 1

// Special values that a format encodes.
enum ime_fp_specials = {
  // +-inf at exponent all ones and fraction zero; NaN at the other
  // exponent-all-ones encodings.
  IME_SPECIALS_IEEE,
  // No infinity; one NaN at S.1...1.1...1 (OCP E4M3).
  IME_SPECIALS_NAN_ONLY,
  // No infinity and no NaN; every encoding is finite (OCP E2M1).
  IME_SPECIALS_NONE,
}

function ime_fmt_specials(f : ime_fp_fmt) -> ime_fp_specials =
  match f {
    IME_E2M1 => IME_SPECIALS_NONE,
    IME_E4M3 => IME_SPECIALS_NAN_ONLY,
    IME_E5M2 => IME_SPECIALS_IEEE,
    IME_FP16 => IME_SPECIALS_IEEE,
    IME_BF16 => IME_SPECIALS_IEEE,
    IME_FP32 => IME_SPECIALS_IEEE,
    IME_FP64 => IME_SPECIALS_IEEE,
  }

// Format of an FP element of width EEW; `alt` is altfmt/altfmt_A/altfmt_B.
// Example: (8, 0b1) -> E5M2, (16, 0b1) -> BF16.
function ime_fp_format_of(EEW : int, alt : bits(1)) -> ime_fp_fmt =
  match (EEW, alt) {
    (4, _)     => IME_E2M1,
    (8, 0b0)   => IME_E4M3,
    (8, 0b1)   => IME_E5M2,
    (16, 0b0)  => IME_FP16,
    (16, 0b1)  => IME_BF16,
    (32, _)    => IME_FP32,
    _          => IME_FP64,
  }

// Bits [lo + n - 1 .. lo] of the non-negative integer u.
function ime_field(u : int, lo : int, n : int) -> int =
  shr_int(u, lo) - shl_int(shr_int(u, lo + n), n)

// Number of significant bits of m >= 0. Example: 5 -> 3, 0 -> 0.
private function ime_bit_len(m : int) -> int = {
  var n : int = 0;
  var v : int = m;
  while v > 0 do {
    v = shr_int(v, 1);
    n = n + 1
  };
  n
}

// Decode raw format bits (zero-extended in v) to an exact value. Returns the
// value and whether it is a signaling NaN (IEEE formats only; OFP NaNs are
// quiet). Examples: FP16 0x3c00 -> (+, 1, 0); E4M3 0x7f -> NaN.
private function ime_fp_decode(f : ime_fp_fmt, v : bits(64)) -> (ime_fpx, bool) = {
  let ebits = ime_fmt_ebits(f);
  let mbits = ime_fmt_mbits(f);
  let bias = ime_fmt_bias(f);
  let u = unsigned(v);
  let m = ime_field(u, 0, mbits);
  let e = ime_field(u, mbits, ebits);
  let sign : bits(1) = if ime_field(u, mbits + ebits, 1) == 1 then 0b1 else 0b0;
  let e_all_ones = ime_pow2(ebits) - 1;
  let m_all_ones = ime_pow2(mbits) - 1;
  let specials = ime_fmt_specials(f);

  // Specials: IEEE-style encodings, and the single E4M3 NaN (S.1111.111).
  if specials == IME_SPECIALS_IEEE & e == e_all_ones & m == 0 then return (IME_FPX_INF(sign), false);
  if specials == IME_SPECIALS_IEEE & e == e_all_ones then {
    let quiet = ime_field(m, mbits - 1, 1) == 1;
    let signaling = not(quiet) & f != IME_E5M2;
    return (IME_FPX_NAN(), signaling)
  };
  if specials == IME_SPECIALS_NAN_ONLY & e == e_all_ones & m == m_all_ones then return (IME_FPX_NAN(), false);

  // Subnormal: m * 2^(1 - bias - mbits). Normal: (2^mbits + m) * 2^(e - bias - mbits).
  if e == 0
  then (IME_FPX_FIN(sign, m, 1 - bias - mbits), false)
  else (IME_FPX_FIN(sign, ime_pow2(mbits) + m, e - bias - mbits), false)
}

// Decode and report NV for a signaling NaN operand. Does not call
// accrue_fflags: the caller collects every flag of one active C element's
// computation and accrues them together, once, even when none is set
// (base-V convention; fflags_dirty_policy relies on one call per element).
function ime_fp_decode_flags(f : ime_fp_fmt, v : bits(64)) -> (bits_fflags, ime_fpx) = {
  let (x, signaling) = ime_fp_decode(f, v);
  (if signaling then nvFlag() else zeros(), x)
}

// Exact product. 0 * inf raises NV and yields NaN.
function ime_fpx_mul(a : ime_fpx, b : ime_fpx) -> (bits_fflags, ime_fpx) =
  match (a, b) {
    (IME_FPX_NAN(), _) => (zeros(), IME_FPX_NAN()),
    (_, IME_FPX_NAN()) => (zeros(), IME_FPX_NAN()),
    (IME_FPX_INF(sa), IME_FPX_INF(sb)) => (zeros(), IME_FPX_INF(sa ^ sb)),
    (IME_FPX_INF(sa), IME_FPX_FIN(sb, mb, _)) => {
      if mb == 0 then (nvFlag(), IME_FPX_NAN()) else (zeros(), IME_FPX_INF(sa ^ sb))
    },
    (IME_FPX_FIN(sa, ma, _), IME_FPX_INF(sb)) => {
      if ma == 0 then (nvFlag(), IME_FPX_NAN()) else (zeros(), IME_FPX_INF(sa ^ sb))
    },
    (IME_FPX_FIN(sa, ma, ea), IME_FPX_FIN(sb, mb, eb)) => (zeros(), IME_FPX_FIN(sa ^ sb, ma * mb, ea + eb)),
  }

// Exact sum. inf + -inf raises NV and yields NaN. An exact zero sum keeps
// the sign of two equal-signed zeros; otherwise it is +0, or -0 under RDN
// (IEEE 754 6.3). Example: (+3) + (-3) -> +0 (RNE), -0 (RDN).
function ime_fpx_add(a : ime_fpx, b : ime_fpx, rm : rounding_mode) -> (bits_fflags, ime_fpx) =
  match (a, b) {
    (IME_FPX_NAN(), _) => (zeros(), IME_FPX_NAN()),
    (_, IME_FPX_NAN()) => (zeros(), IME_FPX_NAN()),
    (IME_FPX_INF(sa), IME_FPX_INF(sb)) => {
      if sa == sb then (zeros(), IME_FPX_INF(sa)) else (nvFlag(), IME_FPX_NAN())
    },
    (IME_FPX_INF(sa), _) => (zeros(), IME_FPX_INF(sa)),
    (_, IME_FPX_INF(sb)) => (zeros(), IME_FPX_INF(sb)),
    (IME_FPX_FIN(sa, ma, ea), IME_FPX_FIN(sb, mb, eb)) => {
      let e = if ea < eb then ea else eb;
      let va = shl_int(ma, ea - e);
      let vb = shl_int(mb, eb - e);
      let sum = (if sa == 0b1 then negate(va) else va) + (if sb == 0b1 then negate(vb) else vb);
      (zeros(),
       if sum > 0 then IME_FPX_FIN(0b0, sum, e)
       else if sum < 0 then IME_FPX_FIN(0b1, negate(sum), e)
       else if ma == 0 & mb == 0 & sa == sb then IME_FPX_FIN(sa, 0, e)
       else if rm == RM_RDN then IME_FPX_FIN(0b1, 0, e)
       else IME_FPX_FIN(0b0, 0, e))
    },
  }

// Round m * 2^e (m > 0, sign s) to an integer multiple of 2^q under rm, or
// to odd when odd is true (rm is then ignored). Returns (r, inexact) with
// the rounded value r * 2^q. Round-to-odd truncates, then sets the least
// significant bit of r when the result is inexact.
// Examples (q = 0): 5 * 2^-1 RNE -> (2, true); 5 * 2^-1 odd -> (3, true);
// 6 * 2^-1 odd -> (3, false).
private function ime_round_int(s : bits(1), m : int, e : int, q : int, rm : rounding_mode,
                               odd : bool) -> (int, bool) = {
  if e >= q then return (shl_int(m, e - q), false);
  let shift = q - e;
  let r0 = shr_int(m, shift);
  let rem = m - shl_int(r0, shift);
  let half = shl_int(1, shift - 1);
  let r0_odd = ime_field(r0, 0, 1) == 1;
  let round_up : bool =
    if odd then rem > 0 & not(r0_odd)
    else match rm {
      RM_RNE => rem > half | (rem == half & r0_odd),
      RM_RDN => s == 0b1 & rem > 0,
      RM_RUP => s == 0b0 & rem > 0,
      RM_RMM => rem >= half,
      RM_RTZ => false,
      RM_DYN => false,
    };
  (if round_up then r0 + 1 else r0, rem != 0)
}

// Assemble an IEEE-style encoding from sign, biased exponent, and fraction.
function ime_fp_pack(f : ime_fp_fmt, s : bits(1), biased : int, frac : int) -> bits(64) = {
  let mbits = ime_fmt_mbits(f);
  let ebits = ime_fmt_ebits(f);
  let sign_val = if s == 0b1 then shl_int(1, mbits + ebits) else 0;
  to_bits_unsafe(64, sign_val + shl_int(biased, mbits) + frac)
}

// Canonical NaN: sign 0, exponent all ones, fraction MSB set. E4M3 has a
// single NaN encoding, S.1111.111, and uses its positive form.
// E2M1 has no NaN encoding.
// Examples: FP16 0x7e00, BF16 0x7fc0, FP32 0x7fc00000, E5M2 0x7e, E4M3 0x7f.
function ime_fp_canonical_nan(f : ime_fp_fmt) -> bits(64) = {
  let mbits = ime_fmt_mbits(f);
  let frac : int = match ime_fmt_specials(f) {
    IME_SPECIALS_IEEE     => shl_int(1, mbits - 1),
    IME_SPECIALS_NAN_ONLY => ime_pow2(mbits) - 1,
    IME_SPECIALS_NONE     => internal_error(__FILE__, __LINE__, "IME: E2M1 has no NaN encoding"),
  };
  ime_fp_pack(f, 0b0, ime_pow2(ime_fmt_ebits(f)) - 1, frac)
}

// Round an exact value to C format f (E4M3/E5M2/FP16/BF16/FP32/FP64) under
// rm. Returns the NV/NX/UF/OF flags the rounding raises and the encoding
// zero-extended to 64 bits; the caller accrues the flags (see
// ime_fp_decode_flags).
//
// E4M3 (AMB-03): the largest finite value is S.1111.110 (448). A finite
// overflow that IEEE 754 rounds to +-inf under rm gives the E4M3 NaN with
// OF and NX; one that IEEE 754 rounds to the largest finite value gives
// +-448 with OF and NX. An infinite x gives the E4M3 NaN with NV, the same
// flag RISC-V raises when an infinity is converted to an integer format.
// Examples (E4M3): 464 RNE -> 448 (NX, tie to even); 480 RNE -> NaN
// (OF|NX); 480 RTZ -> 448 (OF|NX).
//
// E2M1 is not a C format. Its overflow rules are not defined here.
//
// With odd = true the rounding is round-to-odd (see ime_fp_round_odd) and
// rm is ignored.
private function ime_fp_round_mode(f : ime_fp_fmt, x : ime_fpx, rm : rounding_mode,
                                   odd : bool) -> (bits_fflags, bits(64)) = {
  let mbits = ime_fmt_mbits(f);
  let bias = ime_fmt_bias(f);
  let emax_field = ime_pow2(ime_fmt_ebits(f)) - 1;
  let emin = 1 - bias;
  let has_inf : bool = match ime_fmt_specials(f) {
    IME_SPECIALS_IEEE     => true,
    IME_SPECIALS_NAN_ONLY => false,
    IME_SPECIALS_NONE     => internal_error(__FILE__, __LINE__, "IME: E2M1 is not a C format"),
  };
  // Largest finite encoding: (emax_field - 1, all-ones fraction) for IEEE
  // formats, (emax_field, all-ones fraction minus one) for E4M3.
  let max_biased = if has_inf then emax_field - 1 else emax_field;
  let max_frac = if has_inf then ime_pow2(mbits) - 1 else ime_pow2(mbits) - 2;

  match x {
    IME_FPX_NAN() => (zeros(), ime_fp_canonical_nan(f)),
    IME_FPX_INF(s) => {
      if has_inf then (zeros(), ime_fp_pack(f, s, emax_field, 0))
      else (nvFlag(), ime_fp_canonical_nan(f))
    },
    IME_FPX_FIN(s, m, e) => {
      if m == 0 then return (zeros(), ime_fp_pack(f, s, 0, 0));

      // Unbiased exponent of the leading one: value in [2^E, 2^(E+1)).
      let E = ime_bit_len(m) - 1 + e;

      // Tininess after rounding: round to mbits+1 bits with unbounded range.
      let (r_unb, _) = ime_round_int(s, m, e, E - mbits, rm, odd);
      let E_after = if r_unb == ime_pow2(mbits + 1) then E + 1 else E;
      let tiny = E_after < emin;

      // Round to the format's precision; subnormals share quantum 2^(emin - mbits).
      var q : int = (if E > emin then E else emin) - mbits;
      let (r0, inexact) = ime_round_int(s, m, e, q, rm, odd);
      var r : int = r0;
      if r == ime_pow2(mbits + 1) then {
        r = shr_int(r, 1);
        q = q + 1
      };

      let normal = r >= ime_pow2(mbits);
      let biased = if normal then q + mbits + bias else 0;
      let frac = if normal then r - ime_pow2(mbits) else r;

      // Overflow: inf (E4M3: NaN) or the largest finite value, depending on
      // rm and sign. Round-to-odd never rounds to inf: like round-towards-zero
      // it gives the largest finite value.
      if biased > max_biased | (biased == max_biased & frac > max_frac) then {
        let to_inf = not(odd) & (rm == RM_RNE | rm == RM_RMM |
                                 (rm == RM_RUP & s == 0b0) | (rm == RM_RDN & s == 0b1));
        return (ofFlag() | nxFlag(),
                if to_inf then (if has_inf then ime_fp_pack(f, s, emax_field, 0)
                                else ime_fp_canonical_nan(f))
                else ime_fp_pack(f, s, max_biased, max_frac))
      };

      (if inexact then (if tiny then ufFlag() | nxFlag() else nxFlag()) else zeros(),
       ime_fp_pack(f, s, biased, frac))
    },
  }
}

function ime_fp_round(f : ime_fp_fmt, x : ime_fpx, rm : rounding_mode) -> (bits_fflags, bits(64)) =
  ime_fp_round_mode(f, x, rm, false)

// fp_round_to_rto of the specification: round an exact value to C format f
// with round-to-odd. The flags are those of the conversion under that rule:
// NX when inexact, UF when also tiny (after rounding), OF and NX on
// overflow. Overflow gives the largest finite value of f, as under
// round-towards-zero; for E4M3 that is +-448, never the NaN.
// Examples (FP16): 1 + 2^-11 -> 0x3c01 (NX); 2^16 -> 0x7bff (OF|NX).
function ime_fp_round_odd(f : ime_fp_fmt, x : ime_fpx) -> (bits_fflags, bits(64)) =
  ime_fp_round_mode(f, x, RM_RTZ, true)

// fp_add_internal of the specification: add the exact value x to the C
// operand c (format f) and round the sum once under rm. Example (FP32, RNE):
// c = -1.0, x = 1 + 2^-11 + 2^-24 -> 2^-11 + 2^-24 (0x3a000400), no flags.
function ime_fp_add_internal(f : ime_fp_fmt, c : bits(64), x : ime_fpx,
                             rm : rounding_mode) -> (bits_fflags, bits(64)) = {
  let (fc, xc) = ime_fp_decode_flags(f, c);
  let (fadd, sum) = ime_fpx_add(xc, x, rm);
  let (fround, r) = ime_fp_round(f, sum, rm);
  (fc | fadd | fround, r)
}

// fp_add / fp_mul of the specification: operands and result in format f.
// Returns the NV/NX/UF/OF flags the operation raises together with the
// result; the caller accrues them (see ime_fp_decode_flags).
function ime_fp_add(f : ime_fp_fmt, a : bits(64), b : bits(64), rm : rounding_mode) -> (bits_fflags, bits(64)) = {
  let (fa, xa) = ime_fp_decode_flags(f, a);
  let (fb, xb) = ime_fp_decode_flags(f, b);
  let (fadd, sum) = ime_fpx_add(xa, xb, rm);
  let (fround, r) = ime_fp_round(f, sum, rm);
  (fa | fb | fadd | fround, r)
}

function ime_fp_mul(f : ime_fp_fmt, a : bits(64), b : bits(64), rm : rounding_mode) -> (bits_fflags, bits(64)) = {
  let (fa, xa) = ime_fp_decode_flags(f, a);
  let (fb, xb) = ime_fp_decode_flags(f, b);
  let (fmul, prod) = ime_fpx_mul(xa, xb);
  let (fround, r) = ime_fp_round(f, prod, rm);
  (fa | fb | fmul | fround, r)
}

// Exact value of an integer. Example: -3 -> (-, 3, 0).
function ime_fpx_of_int(v : int) -> ime_fpx =
  if v < 0 then IME_FPX_FIN(0b1, negate(v), 0) else IME_FPX_FIN(0b0, v, 0)
