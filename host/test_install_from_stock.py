#!/usr/bin/env python3
"""install_from_stock.py and the on-pad installer against a simulated pad built from a backup.

    PAD_BACKUP=<512 KB dump of a 003 pad> python3 -B -m unittest host/test_install_from_stock.py

Without a dump the tests are skipped.

The simulation holds the *physical* flash. SINCO reads are modelled as the stock firmware
was seen to behave: sector 0 XORed, decrypted below the VM start, raw above it.
"""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import install_from_stock as I      # noqa: E402
import jlimage as J                 # noqa: E402

BACKUP = Path(os.environ.get("PAD_BACKUP") or HERE.parent / "dumps/pad_003.bin")
K = I.sector0_keystream()


def xor(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


def physical(view, vm):
    return bytearray(xor(view[:0x1000], K) + J.sfc_encrypt_at(view[0x1000:vm], 0x1000) + view[vm:])


class Sim:
    """Stands in for FlashLink. Faults: a set of (operation, address) predicates."""

    def __init__(self, view, vm=0x67000, name="SMC-PAD_003"):
        self.vm, self.name = vm, name
        self.flash = physical(view, vm)
        self.writes = []            # sectors erased or written
        self.fault = lambda op, addr: None
        self._reply = None

    def drain(self):
        pass

    def send(self, cmd, payload=b""):
        self._reply = (0x11, self.name.encode() + b"\0\0", True) if cmd == 0x11 else None

    def recv(self, timeout):
        r, self._reply = self._reply, None
        return r

    def read(self, ftype, addr, n):
        self.fault("read", addr)
        raw = bytes(self.flash[addr:addr + n])
        if addr < 0x1000:
            return xor(raw, K[addr:addr + n])
        if addr < self.vm:                  # the cipher works in 32 byte blocks
            base = addr & ~31
            return J.sfc_encrypt_at(bytes(self.flash[base:addr + n]), base)[addr - base:]
        return raw

    def erase(self, ftype, addr):
        self.writes.append(addr)
        if self.fault("erase", addr) == "ignored":
            return False, "timeout"
        self.flash[addr:addr + 0x1000] = b"\xff" * 0x1000
        return True, "ok"

    def write(self, ftype, addr, data):
        what = self.fault("write", addr)
        if what == "ignored":
            return False, "timeout"
        if what == "garbled":
            data = bytes([data[0] ^ 1]) + data[1:]
        for i, b in enumerate(data):
            self.flash[addr + i] &= b          # NOR: programming only clears bits
        return (what != "lost ack"), "ok"


@unittest.skipUnless(BACKUP.exists(), "no pad backup")
class HostScript(unittest.TestCase):
    def setUp(self):
        self.view = BACKUP.read_bytes()
        self.pad = Sim(self.view)
        self.start = bytes(self.pad.flash)

    def run_installer(self, *args, link=None):
        link = link or self.pad
        argv = ["install_from_stock.py", "--backup", str(BACKUP), *args]
        out = io.StringIO()
        dfu = mock.Mock(returncode=0)
        with mock.patch.object(I, "FlashLink", lambda: link), mock.patch.object(I, "open_link", lambda: link), \
             mock.patch.object(I, "in_dfu", lambda: True), mock.patch.object(I.subprocess, "run", lambda *a: dfu), \
             mock.patch.object(I.time, "sleep", lambda s: None), mock.patch.object(sys, "argv", argv), \
             redirect_stdout(out):
            try:
                I.main()
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def sector0(self):
        return bytes(self.pad.flash[:0x1000])

    def test_dry_run_writes_nothing(self):
        code, out = self.run_installer("--dry-run")
        self.assertIn("dry run: stopping here", out)
        self.assertEqual((self.pad.writes, bytes(self.pad.flash)), ([], self.start))

    def test_full_run_on_003(self):
        code, out = self.run_installer()
        self.assertEqual(code, 0, out)
        stage = I.build_stage()
        self.assertEqual(bytes(self.pad.flash[I.STAGE:I.STAGE + len(stage)]), stage)
        phys = self.sector0()
        self.assertEqual(I.app_dir_head(phys)[1], I.INSTALL_DIR)
        self.assertEqual(sum(a != b for a, b in zip(phys, self.start[:0x1000])), 3)
        self.assertEqual(self.pad.flash[0x1000:0x26000], self.start[0x1000:0x26000])

    def test_lost_acks_and_a_garbled_write_of_sector_0_are_recovered(self):
        for what in ("lost ack", "garbled", "ignored"):
            with self.subTest(what):
                self.setUp()
                left = [2]

                def fault(op, addr, what=what):
                    if op == "write" and addr < 0x1000 and left[0]:
                        left[0] -= 1
                        return what

                self.pad.fault = fault
                code, out = self.run_installer()
                self.assertEqual(code, 0, out)
                self.assertEqual(I.app_dir_head(self.sector0())[1], I.INSTALL_DIR)

    def test_usb_dropping_during_sector_0_is_survived(self):
        left = [3]

        def fault(op, addr):
            if op == "read" and addr == 0 and self.pad.writes[-1:] == [0] and left[0]:
                left[0] -= 1
                raise OSError("port gone")

        self.pad.fault = fault
        code, out = self.run_installer()
        self.assertEqual(code, 0, out)

    def test_a_good_write_is_not_erased_again_when_replies_stop(self):
        new = I.with_boot_dir(self.start[:0x1000], I.INSTALL_DIR)
        left = [8]                                  # read-backs lost, after the write has landed

        def fault(op, addr):
            if op == "read" and addr == 0 and bytes(self.pad.flash[:0x1000]) == new and left[0]:
                left[0] -= 1
                raise OSError("no reply")

        self.pad.fault = fault
        code, out = self.run_installer()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.pad.writes.count(0), 1)

    def test_a_closed_terminal_does_not_stop_the_write(self):
        left = [3]

        def fault(op, addr):
            if op == "write" and addr < 0x1000 and left[0]:
                left[0] -= 1
                raise OSError("port gone")

        def broken_print(*a, **k):
            if self.pad.writes[-1:] == [0]:
                raise BrokenPipeError

        self.pad.fault = fault
        with mock.patch("builtins.print", broken_print):
            code, _ = self.run_installer()
        self.assertEqual(code, 0)
        self.assertEqual(I.app_dir_head(self.sector0())[1], I.INSTALL_DIR)

    def test_the_original_goes_back_however_long_the_link_is_down(self):
        new = I.with_boot_dir(self.start[:0x1000], I.INSTALL_DIR)
        state = {"erased": False, "down": 200}

        def fault(op, addr):
            if op == "erase" and addr == 0:
                state["erased"] = True
            if state["erased"] and state["down"]:
                state["down"] -= 1
                raise OSError("unplugged")

        self.pad.fault = fault
        code, out = self.run_installer()
        self.assertIn("restored", str(code))
        self.assertEqual(self.sector0(), self.start[:0x1000])

    def test_sector_0_that_will_not_take_the_change_is_put_back(self):
        new = I.with_boot_dir(self.start[:0x1000], I.INSTALL_DIR)
        real = self.pad.write

        def write(t, addr, data):
            if addr < 0x1000 and data == new[addr:addr + len(data)] and data != self.start[addr:addr + len(data)]:
                return False, "refused"
            return real(t, addr, data)

        self.pad.write = write
        code, out = self.run_installer()
        self.assertIn("restored", str(code))
        self.assertEqual(self.sector0(), self.start[:0x1000])

    def test_004_needs_no_backup(self):
        pad = I.Pad.__new__(I.Pad)
        pad.name = "SMC-PAD_004"
        I.preflight(pad, b"\0" * 0x1000, None)         # returns without reading anything

    def test_refusals_write_nothing(self):
        bad_uboot = bytearray(self.view)
        bad_uboot[0x200] ^= 1
        other = bytearray(self.view)
        other[0x5000] ^= 1
        cases = {"unknown uboot": Sim(bytes(bad_uboot)), "differs from the backup": Sim(bytes(other)),
                 "has not been checked": Sim(self.view, name="SMC-PAD_005")}
        for text, pad in cases.items():
            with self.subTest(text):
                code, out = self.run_installer(link=pad)
                self.assertIn(text, str(code))
                self.assertEqual(pad.writes, [])


HARNESS = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <setjmp.h>
#include "boot.h"
u32 ram_load[1], ram_begin[1], ram_end[1], bss_begin[1], bss_end[1], stack_top[1];
static u8 flash[0x80000];
static jmp_buf stop;
static long ops, cut_at = -1;
static u32 words[4];
void sim_reset(u32 a, u32 b) { longjmp(stop, 1); }
void sim_irq(void) {}
/* every erase or page program is one step; power can be cut in the middle of any of them */
static void step(u32 addr, u32 len, int erase, const u8 *data) {
    if (ops++ == cut_at) {
        if (erase) memset(flash + addr, 0xFF, len / 2);
        else for (u32 i = 0; i < len / 2; i++) flash[addr + i] &= data[i];
        longjmp(stop, 2);
    }
    if (erase) memset(flash + addr, 0xFF, len);
    else for (u32 i = 0; i < len; i++) flash[addr + i] &= data[i];
}
int flash_begin(void) { return 0; }
int flash_erase_sector(u32 a) { step(a, 0x1000, 1, 0); return 0; }
int flash_program(u32 a, const u8 *d, u32 n) { step(a, n, 0, d); return 0; }
int flash_read(u32 a, u8 *b, u32 n) { memcpy(b, flash + a, n); return 0; }
int flash_read_sr(u32 *a, u32 *b) { *a = *b = 0; return 0; }
int flash_unprotect(void) { return 0; }
void wdt_kick(void) {}
void install_main(u32 key);
int main(int argc, char **argv) {
    FILE *f = fopen(argv[1], "rb");
    if (fread(flash, 1, sizeof flash, f) != sizeof flash) return 9;
    fclose(f);
    if (argc > 3) cut_at = atol(argv[3]);
    int how = setjmp(stop);
    if (!how) install_main(0x980F);
    f = fopen(argv[2], "wb");
    fwrite(flash, 1, sizeof flash, f);
    fclose(f);
    printf("%d %ld\n", how, ops);
    return 0;
}
"""


@unittest.skipUnless(BACKUP.exists() and shutil.which("cc"), "needs a backup and a C compiler")
class OnPadInstaller(unittest.TestCase):
    """The real fw/boot/install.c and jlfs.c, on the flash the host script leaves behind."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        boot = HERE.parent / "fw/boot"
        src = (boot / "install.c").read_text()
        # keep only the RAM part, and give its fixed RAM addresses somewhere to live
        head = src[:src.index("#define START   ")].replace("((volatile u32 *)0x31AC8u)", "(&sim_diag)")
        body = src[src.index("/* ------------------------------------------------------------------------- RAM part"):]
        (d / "install_sim.c").write_text(
            "static volatile unsigned sim_diag, sim_crumb;\n" + head.replace("(*(volatile u32 *)0x31AD0u)", "sim_crumb")
            + "#define CRUMB sim_crumb\n#undef ROM_CHIP_RESET\n#undef ROM_IRQ_DISABLE\n"
              "void sim_reset(u32, u32); void sim_irq(void);\n#define ROM_CHIP_RESET sim_reset\n"
              "#define ROM_IRQ_DISABLE sim_irq\n" + body)
        (d / "harness.c").write_text(HARNESS)
        cls.exe = d / "sim"
        subprocess.run(["cc", "-std=gnu11", "-w", "-I", str(boot), str(d / "harness.c"), str(d / "install_sim.c"),
                        str(boot / "jlfs.c"), "-o", str(cls.exe)], check=True)
        view = BACKUP.read_bytes()
        cls.original = bytes(physical(view, 0x67000))
        # the flash as the host script leaves it
        pad = Sim(view)
        inst = I.build_installer_area(mock.Mock(read=lambda a, n: pad.read(0, a, n)))
        cls.stage = I.build_stage()
        staged = bytearray(cls.original)
        for addr, data in ((I.INSTALL_DIR, J.sfc_encrypt_at(inst, I.INSTALL_DIR)), (I.STAGE, cls.stage)):
            end = addr + (len(data) + 0xFFF) // 0x1000 * 0x1000
            staged[addr:end] = data + b"\xff" * (end - addr - len(data))
        staged[:0x1000] = I.with_boot_dir(cls.original[:0x1000], I.INSTALL_DIR)
        cls.staged = bytes(staged)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def boot(self, flash, cut=None):
        d = Path(self.tmp.name)
        (d / "in.bin").write_bytes(flash)
        args = [str(self.exe), str(d / "in.bin"), str(d / "out.bin")] + ([] if cut is None else [str(cut)])
        how, ops = subprocess.run(args, check=True, capture_output=True, text=True).stdout.split()
        return int(how), int(ops), (d / "out.bin").read_bytes()

    def installed(self, flash):
        payload_len = int.from_bytes(self.stage[12:16], "little")
        want = J.sfc_encrypt_at(self.stage[0x1000:0x1000 + payload_len], 0x1000)
        return flash[:0x1000] == self.original[:0x1000] and flash[0x1000:0x1000 + payload_len] == want

    def test_installs_the_bootloader_and_points_back_to_it(self):
        how, _, out = self.boot(self.staged)
        self.assertEqual(how, 1)
        self.assertTrue(self.installed(out))

    def test_damaged_staging_goes_back_to_stock_untouched(self):
        bad = bytearray(self.staged)
        bad[I.STAGE + 0x1100] ^= 1
        _, _, out = self.boot(bytes(bad))
        self.assertEqual(out[:0x26000], self.original[:0x26000])

    def test_power_cut_at_every_step(self):
        _, total, _ = self.boot(self.staged)
        fatal = []
        for cut in range(total):
            _, _, out = self.boot(self.staged, cut)
            entry = [e for _, e in I.entries(out[:0x1000]) if e[16:28] == b"app_dir_head"]
            target = int.from_bytes(entry[0][4:8], "little") if entry else None
            if target == I.INSTALL_DIR:             # the installer runs again
                _, _, out = self.boot(out)
                if not self.installed(out):
                    fatal.append(cut)
            elif not (target == I.DEST and self.installed(out)):
                fatal.append(cut)
        print(f"\n   power cut at each of {total} flash steps: {len(fatal)} unrecoverable, at steps {fatal}")
        # only while sector 0 itself is being erased and rewritten (1 erase + 16 pages)
        self.assertLessEqual(len(fatal), 17)
        if fatal:
            self.assertLessEqual(fatal[-1] - fatal[0], 16)


if __name__ == "__main__":
    unittest.main()
