// Scratch test behind the numbers in PR.md. Not part of the patch.
// Drop into libhegel/tests/, then:
//   cargo test --release -p hegeltest-c --test scratch_wide_ints -- --nocapture
// Run it on main and on the branch: the fingerprint must match, the time drops.
mod common;
use common::{make_settings_no_db, next_case, ok, start};
use hegel_c::{
    hegel_context_new, hegel_generate_integer_big, hegel_mark_complete, hegel_settings_set_seed,
    hegel_settings_set_test_cases, hegel_status_t, hegel_test_case_free,
};
use std::ptr;
use std::time::Instant;

#[test]
fn wide_integer_draws_fingerprint() {
    let ctx = hegel_context_new();
    unsafe {
        let s = make_settings_no_db(ctx);
        ok(hegel_settings_set_test_cases(ctx, s, 400));
        ok(hegel_settings_set_seed(ctx, s, 12345, true));
        // [-2**128, 2**128] as two's-complement little-endian bytes
        let mut lo = vec![0u8; 17];
        lo[16] = 0xff;
        let mut hi = vec![0u8; 17];
        hi[16] = 0x01;
        let mut best = f64::MAX;
        let mut hash: u64 = 0;
        for _ in 0..7 {
            let run = start(ctx, s);
            hash = 1469598103934665603;
            let mut draws = 0u64;
            let t = Instant::now();
            loop {
                let tc = next_case(ctx, run);
                if tc.is_null() {
                    break;
                }
                for _ in 0..50 {
                    let mut out = vec![0u8; 20];
                    let mut len = 0usize;
                    ok(hegel_generate_integer_big(
                        ctx,
                        tc,
                        lo.as_ptr(),
                        lo.len(),
                        hi.as_ptr(),
                        hi.len(),
                        out.as_mut_ptr(),
                        out.len(),
                        &mut len,
                    ));
                    for b in &out[..len] {
                        hash ^= *b as u64;
                        hash = hash.wrapping_mul(1099511628211);
                    }
                    draws += 1;
                }
                ok(hegel_mark_complete(
                    ctx,
                    tc,
                    hegel_status_t::HEGEL_STATUS_VALID as u32,
                    ptr::null(),
                ));
                ok(hegel_test_case_free(ctx, tc));
            }
            best = best.min(t.elapsed().as_secs_f64() * 1e6 / draws as f64);
        }
        eprintln!("FINGERPRINT {hash:016x} best-of-7 per-draw {best:.2} us");
    }
}
