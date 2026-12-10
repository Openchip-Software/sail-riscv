// IME exact FP engine regression tests: cross-check the engine's IEEE add
// and multiply (result bits and fflags) against SoftFloat for FP16, FP32,
// and FP64 under all five rounding modes.

// 64-bit LCG (Knuth MMIX constants) for reproducible operands.
function ime_test_lcg(x : bits(64)) -> bits(64) =
  to_bits_unsafe(64, unsigned(x) * 6364136223846793005 + 1442695040888963407)

// Operand of format f from random bits r. The exponent class cycles through
// any encoding (incl. NaN/inf), a narrow band around 1.0 (so additions
// cancel and round), and the subnormal/minimum-normal range (underflow).
function ime_test_operand(f : ime_fp_fmt, r : bits(64), n : int) -> bits(64) = {
  let ebits = ime_fmt_ebits(f);
  let mbits = ime_fmt_mbits(f);
  let u = unsigned(r);
  let sign : bits(1) = if ime_field(u, 63, 1) == 1 then 0b1 else 0b0;
  let frac = ime_field(u, 0, mbits);
  let class = tmod_int(n, 3);
  let biased =
    if class == 0 then ime_field(u, mbits, ebits)
    else if class == 1 then ime_fmt_bias(f) - 2 + ime_field(u, 40, 2)
    else ime_field(u, 40, 1);
  ime_fp_pack(f, sign, biased, frac)
}

enum ime_test_op = { IME_TEST_ADD, IME_TEST_MUL }

// Run the engine op; return (fflags, result). ime_fp_mul/ime_fp_add report
// their flags directly and do not accrue them, so no fcsr save/restore is
// needed here.
function ime_test_engine(f : ime_fp_fmt, op : ime_test_op, a : bits(64), b : bits(64), rm : rounding_mode) -> (bits(5), bits(64)) =
  if op == IME_TEST_MUL then ime_fp_mul(f, a, b, rm) else ime_fp_add(f, a, b, rm)

$[test]
function test_ime_fp_vs_softfloat() -> unit = {
  let saved_fcsr = fcsr;
  var seed : bits(64) = 0x0123456789abcdef;

  foreach (n from 0 to 2999) {
    seed = ime_test_lcg(seed);
    let ra = seed;
    seed = ime_test_lcg(seed);
    let rb = seed;
    let rm_class = tmod_int(n, 5);
    let rm_bits : bits(3) = to_bits_unsafe(3, rm_class);
    let rm : rounding_mode = encdec_rounding_mode(rm_bits);
    let op = if tmod_int(n, 2) == 1 then IME_TEST_MUL else IME_TEST_ADD;
    let is_mul = op == IME_TEST_MUL;

    let a16 = ime_test_operand(IME_FP16, ra, n);
    let b16 = ime_test_operand(IME_FP16, rb, n + 1);
    let (fl16, r16) = ime_test_engine(IME_FP16, op, a16, b16, rm);
    let (sf_fl16, sf_r16) = if is_mul then riscv_f16Mul(rm_bits, a16[15 .. 0], b16[15 .. 0])
                            else riscv_f16Add(rm_bits, a16[15 .. 0], b16[15 .. 0]);
    assert(r16[15 .. 0] == sf_r16 & fl16 == sf_fl16, "IME engine FP16 mismatch vs SoftFloat");

    let a32 = ime_test_operand(IME_FP32, ra, n);
    let b32 = ime_test_operand(IME_FP32, rb, n + 1);
    let (fl32, r32) = ime_test_engine(IME_FP32, op, a32, b32, rm);
    let (sf_fl32, sf_r32) = if is_mul then riscv_f32Mul(rm_bits, a32[31 .. 0], b32[31 .. 0])
                            else riscv_f32Add(rm_bits, a32[31 .. 0], b32[31 .. 0]);
    assert(r32[31 .. 0] == sf_r32 & fl32 == sf_fl32, "IME engine FP32 mismatch vs SoftFloat");

    let a64 = ime_test_operand(IME_FP64, ra, n);
    let b64 = ime_test_operand(IME_FP64, rb, n + 1);
    let (fl64, r64) = ime_test_engine(IME_FP64, op, a64, b64, rm);
    let (sf_fl64, sf_r64) = if is_mul then riscv_f64Mul(rm_bits, a64, b64)
                            else riscv_f64Add(rm_bits, a64, b64);
    assert(r64 == sf_r64 & fl64 == sf_fl64, "IME engine FP64 mismatch vs SoftFloat")
  };

  fcsr = saved_fcsr
}

// One ime_fp_round(fmt, x, rm) case: the encoding's low 8 bits match
// want_bits and the raised flags match want_flags.
private function ime_test_check_round_ofp8(fmt : ime_fp_fmt, x : ime_fpx, rm : rounding_mode,
                                    want_bits : bits(8), want_flags : bits_fflags) -> unit = {
  let (flags, bits) = ime_fp_round(fmt, x, rm);
  assert(bits[7 .. 0] == want_bits, "IME OFP8 rounding: wrong encoding");
  assert(flags == want_flags, "IME OFP8 rounding: wrong flags")
}

// ime_fp_round at the OFP8 C formats, under the OCP OFP8 non-saturating
// conversion (AMB-03): overflow in each rounding direction, the
// round-to-nearest-even tie at 464 (E4M3), an infinite input, and the
// subnormal boundary.
$[test]
function test_ime_fp_round_ofp8() -> unit = {
  // E5M2 overflows like an IEEE format: +-inf (OF|NX) under RNE/RUP, the
  // largest finite value (OF|NX) under RTZ.
  ime_test_check_round_ofp8(IME_E5M2, IME_FPX_FIN(0b0, 1, 16), RM_RNE, 0x7c, ofFlag() | nxFlag());
  ime_test_check_round_ofp8(IME_E5M2, IME_FPX_FIN(0b0, 1, 16), RM_RTZ, 0x7b, ofFlag() | nxFlag());
  ime_test_check_round_ofp8(IME_E5M2, IME_FPX_FIN(0b1, 1, 16), RM_RUP, 0xfb, ofFlag() | nxFlag());

  // E4M3 has no infinity; its largest finite value is 448 (S.1111.110),
  // exact and flag-free under every rounding mode.
  ime_test_check_round_ofp8(IME_E4M3, IME_FPX_FIN(0b0, 448, 0), RM_RNE, 0x7e, zeros());
  // 464 is the tie between 448 and 480; round-to-nearest-even rounds down
  // to 448, the even mantissa.
  ime_test_check_round_ofp8(IME_E4M3, IME_FPX_FIN(0b0, 464, 0), RM_RNE, 0x7e, nxFlag());
  // A finite overflow that IEEE 754 would round to +-inf gives the E4M3
  // NaN 0x7f instead, with OF and NX.
  ime_test_check_round_ofp8(IME_E4M3, IME_FPX_FIN(0b0, 480, 0), RM_RNE, 0x7f, ofFlag() | nxFlag());
  ime_test_check_round_ofp8(IME_E4M3, IME_FPX_FIN(0b1, 480, 0), RM_RMM, 0x7f, ofFlag() | nxFlag());
  // A finite overflow that IEEE 754 would round to the largest finite
  // value gives +-448 instead, with OF and NX.
  ime_test_check_round_ofp8(IME_E4M3, IME_FPX_FIN(0b0, 480, 0), RM_RTZ, 0x7e, ofFlag() | nxFlag());
  ime_test_check_round_ofp8(IME_E4M3, IME_FPX_FIN(0b1, 1024, 0), RM_RUP, 0xfe, ofFlag() | nxFlag());
  // An infinite exact value gives the E4M3 NaN with NV, the same flag
  // RISC-V raises when an infinity is converted to an integer format.
  ime_test_check_round_ofp8(IME_E4M3, IME_FPX_INF(0b0), RM_RNE, 0x7f, nvFlag());

  // Subnormal boundary: half of the minimum subnormal 2^-9 ties to zero
  // under round-to-nearest-even and rounds up to the minimum subnormal
  // under round-up.
  ime_test_check_round_ofp8(IME_E4M3, IME_FPX_FIN(0b0, 1, -10), RM_RNE, 0x00, ufFlag() | nxFlag());
  ime_test_check_round_ofp8(IME_E4M3, IME_FPX_FIN(0b0, 1, -10), RM_RUP, 0x01, ufFlag() | nxFlag())
}

// Round x to odd in format fmt and check the zero-extended encoding and
// the flags.
private function ime_test_check_round_odd(fmt : ime_fp_fmt, x : ime_fpx,
                                          want_bits : bits(64), want_flags : bits(5)) -> unit = {
  let (flags, bits) = ime_fp_round_odd(fmt, x);
  assert(bits == want_bits, "IME round-to-odd: wrong encoding");
  assert(flags == want_flags, "IME round-to-odd: wrong flags")
}

$[test]
function test_ime_fp_round_odd() -> unit = {
  // FP16 1 + 2^-11 lies between 1.0 and 1 + 2^-10: truncate, then set the
  // least significant bit because the result is inexact.
  ime_test_check_round_odd(IME_FP16, IME_FPX_FIN(0b0, 2049, -11), 0x0000_0000_0000_3c01, nxFlag());
  // 1 + 3*2^-11 truncates to 1 + 2^-10, which is already odd.
  ime_test_check_round_odd(IME_FP16, IME_FPX_FIN(0b0, 2051, -11), 0x0000_0000_0000_3c01, nxFlag());
  // An exact value is unchanged and raises no flags.
  ime_test_check_round_odd(IME_FP16, IME_FPX_FIN(0b1, 1, 0), 0x0000_0000_0000_bc00, zeros());
  // Overflow gives the largest finite value, never inf: 2^16 -> 65504.
  ime_test_check_round_odd(IME_FP16, IME_FPX_FIN(0b0, 1, 16), 0x0000_0000_0000_7bff, ofFlag() | nxFlag());
  ime_test_check_round_odd(IME_FP16, IME_FPX_FIN(0b1, 1, 16), 0x0000_0000_0000_fbff, ofFlag() | nxFlag());
  // E4M3: 512 overflows to 448 (0x7e), not to the NaN 0x7f.
  ime_test_check_round_odd(IME_E4M3, IME_FPX_FIN(0b0, 1, 9), 0x0000_0000_0000_007e, ofFlag() | nxFlag());
  // A value just above 448 also overflows: the odd neighbour of 448 would be
  // the NaN encoding.
  ime_test_check_round_odd(IME_E4M3, IME_FPX_FIN(0b0, 449, 0), 0x0000_0000_0000_007e, ofFlag() | nxFlag());
  // Below the minimum FP32 subnormal 2^-149: truncates to 0, then becomes
  // the minimum subnormal, UF|NX.
  ime_test_check_round_odd(IME_FP32, IME_FPX_FIN(0b0, 1, -150), 0x0000_0000_0000_0001, ufFlag() | nxFlag())
}

$[test]
function test_ime_fp_add_internal() -> unit = {
  // FP32 C = -1.0 plus the exact product (1 + 2^-12)^2 = 1 + 2^-11 + 2^-24:
  // one rounding keeps 2^-24, no flags.
  let x = IME_FPX_FIN(0b0, 16785409, -24);
  let (flags, r) = ime_fp_add_internal(IME_FP32, 0x0000_0000_bf80_0000, x, RM_RNE);
  assert(r == 0x0000_0000_3a00_0400 & flags == zeros(), "IME fp_add_internal: FP32 fused result");
  // FP16 C = -65504 plus the exact 2^16 gives 32 with no overflow.
  let (flags16, r16) = ime_fp_add_internal(IME_FP16, 0x0000_0000_0000_fbff, IME_FPX_FIN(0b0, 1, 16), RM_RNE);
  assert(r16 == 0x0000_0000_0000_5000 & flags16 == zeros(), "IME fp_add_internal: FP16 no overflow");
  // A signaling NaN C raises NV and gives the canonical NaN.
  let (flagsn, rn) = ime_fp_add_internal(IME_FP16, 0x0000_0000_0000_7c01, IME_FPX_FIN(0b0, 1, 0), RM_RNE);
  assert(rn == 0x0000_0000_0000_7e00 & flagsn == nvFlag(), "IME fp_add_internal: sNaN C")
}
