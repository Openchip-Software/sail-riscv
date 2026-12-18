// Macros for the IME first-party tests, which run on RV32 and RV64. Include
// this file after encoding.h; it is not assembled on its own.

// A vtype value for vsetvl. `hi` is the most significant byte of vtype:
// vill[7], vlambda[6:4], vbs[3], altfmt_A[2], altfmt_B[1]. `lo` holds the
// XLEN-independent low bits: altfmt, vma, vta, vsew and vlmul.
#define IME_VTYPE(hi, lo) (((hi) << (__riscv_xlen - 8)) | (lo))

// Branch to `fail` unless the 64-bit value at off(base) equals val.
// Clobbers t0 and t1.
.macro check_dword off, base, val
#if __riscv_xlen == 64
    ld t0, (\off)(\base)
    li t1, \val
    bne t0, t1, fail
#else
    lw t0, (\off)(\base)
    li t1, (\val) & 0xffffffff
    bne t0, t1, fail
    lw t0, (\off + 4)(\base)
    li t1, ((\val) >> 32) & 0xffffffff
    bne t0, t1, fail
#endif
.endm
