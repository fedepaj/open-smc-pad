#!/usr/bin/env python3
"""Install our bootloader + firmware on a pad that runs the stock firmware. No Pico, no sudo.

    host/package_fw.sh boot          # once: work/flash/boot_area.bin, fw_area.bin
    uv run --with mido --with python-rtmidi host/install_from_stock.py [--dry-run]

What happens (fw/boot/install.c has the other half, docs/bootloader.md the whole story):

1. Over USB-MIDI the stock firmware (SINCO 0x21/0x22/0x23) writes, into free flash:
   - the installer as an app area at 0x41000, SFC-encrypted;
   - a staging area at 0x43000: header + the bootloader's app area (plaintext);
   and every byte is read back.
2. It points sector 0's app_dir_head at 0x41000 (read, patch one entry, write, read back;
   on any mismatch the original sector is written back and nothing else has changed).
3. You power-cycle the pad. The uboot now runs the installer, which replaces the stock
   firmware with the bootloader and points sector 0 back at 0x1000 (if the staging area does
   not check out it only points sector 0 back: the stock firmware boots again).
4. The bootloader finds no application, comes up as DFU 1209:0002, and this script hands over
   to host/dfu_flash.sh to write the application.

Sector 0 as the stock firmware reads it is the physical sector XOR an ENC keystream (key
0xFFFF, restarting every 256 bytes); its writes are raw. The file list in it is 32-byte
entries, each ENC-ciphered (key 0xFFFF) on its own, with a CRC16 over their last 30 bytes.
"""
import argparse
import hashlib
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import bootpkg                                       # noqa: E402
import jlimage as J                                  # noqa: E402
from sinco_flash import FlashLink                    # noqa: E402

INSTALL_DIR, STAGE, STAGE_END, DEST = bootpkg.INSTALL_DIR, bootpkg.STAGE, bootpkg.STAGE_END, bootpkg.DEST
SECTOR = 0x1000
CHUNK = 1024                    # the stock firmware's write limit
DFU_ID = "1209:0002"

# Where the stock firmware's VM starts. Below it the flash is SFC-encrypted and SINCO reads
# come back decrypted; from it on, reads are what is stored. 004: 0x26000. 003: 0x67000.
KNOWN_VM = {"SMC-PAD_003": 0x67000, "SMC-PAD_004": 0x26000}
# JieLi's uboot as found on the pad this was checked on (fw 003). The boot process is only
# understood for a known one.
KNOWN_UBOOT = {"f0299cee29deeda8e7817bbcf5002cca7a91ecf411060d0e1c8739df698f95ff"}
UBOOT_AT, UBOOT_LEN = 0xA0, 0xE4C
STOCK_END = 0x26000             # the stock program is below this on every known version


def say(msg):
    try:
        print(msg, flush=True)
    except (OSError, ValueError):   # a closed terminal or pipe must not stop a write half way
        pass


def die(msg):
    sys.exit(f"!! {msg}")


# ------------------------------------------------------------------ sector 0

def sector0_keystream():
    k = bytearray(SECTOR)
    for off in range(0, SECTOR, 256):
        J.enc_cipher(k, off, 256)
    return bytes(k)


def entries(phys):
    """(offset, decrypted entry bytes) of sector 0's file list."""
    out = []
    for off in range(0x20, 0x200, 32):
        e = bytearray(phys[off:off + 32])
        J.enc_cipher(e, 0, 32)
        if J.crc16(bytes(e[2:])) != struct.unpack_from("<H", e)[0]:
            break
        out.append((off, bytes(e)))
    return out


def app_dir_head(phys):
    for off, e in entries(phys):
        if e[16:28] == b"app_dir_head":
            return off, struct.unpack_from("<I", e, 4)[0]
    die("no app_dir_head in sector 0: not the layout this tool knows")


def with_boot_dir(phys, target):
    off, _ = app_dir_head(phys)
    e = bytearray(phys[off:off + 32])
    J.enc_cipher(e, 0, 32)
    struct.pack_into("<I", e, 4, target)
    struct.pack_into("<H", e, 0, J.crc16(bytes(e[2:])))
    J.enc_cipher(e, 0, 32)
    out = bytearray(phys)
    out[off:off + 32] = e
    return bytes(out)


# ------------------------------------------------------------------ the link

def open_link():
    # macOS loses the first reply if the port is opened before CoreMIDI is up.
    import mido
    mido.get_input_names()
    mido.get_output_names()
    time.sleep(1)
    return FlashLink()


class Pad:
    def __init__(self, dry_run):
        self.link = open_link()
        self.dry = dry_run
        self.vm = None          # set by detect_layout()
        for _ in range(3):
            self.link.drain()
            self.link.send(0x11)
            r = self.link.recv(1.0)
            if r and r[0] == 0x11:
                break
        else:
            die("the stock firmware does not answer on SINCO SMC-PAD-Private")
        self.name = r[1].rstrip(b"\0").decode(errors="replace")

    def detect_layout(self):
        """Read the VM start from the pad's own directory; refuse anything unexpected."""
        area = self.read(DEST, 0x200)
        for i, e in enumerate(J.read_dir(area)):
            raw = area[i * 32:i * 32 + 32]
            if J.crc16(raw[2:]) != struct.unpack_from("<H", raw)[0]:
                die(f"directory entry {i} has a bad CRC")
            if e.name.split(b"\0")[0].rstrip(b"\xff") == b"VM":
                self.vm = e.offset
        if self.name not in KNOWN_VM:
            die(f"{self.name}: its flash layout has not been checked, not touching it")
        if self.vm != KNOWN_VM[self.name]:
            die(f"VM starts at {self.vm and hex(self.vm)}, expected {KNOWN_VM[self.name]:#x} on {self.name}")

    def stored(self, addr, n):
        """The bytes physically in flash at addr (not sector 0): re-encrypts what the
        stock firmware decrypted on the way out."""
        assert self.vm and addr >= DEST and addr % SECTOR == 0
        view = self.read(addr, n)
        low = max(0, min(n, self.vm - addr))
        return (J.sfc_encrypt_at(view[:low], addr) if low else b"") + view[low:]

    def read(self, addr, n):
        out = b""
        while len(out) < n:
            k = min(256, n - len(out))
            out += self.link.read(0, addr + len(out), k)
        return out

    def write(self, addr, data):
        """Erase the sectors, write in 1 KB pieces, read back. addr sector aligned."""
        assert addr % SECTOR == 0
        if self.dry:
            return
        for a in range(addr, addr + len(data), SECTOR):
            ok, info = self.link.erase(0, a)
            if not ok:
                die(f"erase {a:#x} failed ({info})")
        for o in range(0, len(data), CHUNK):
            ok, info = self.link.write(0, addr + o, data[o:o + CHUNK])
            if not ok:
                die(f"write {addr + o:#x} failed ({info})")


def read_sector0(pad, K):
    return bytes(x ^ y for x, y in zip(pad.read(0, SECTOR), K))


def try_write_sector0(pad, data, K, attempts=None):
    """Make sector 0 read back as `data`; attempts=None means never give up.

    It is only ever erased straight after a complete read showed it is not already `data`:
    a write that landed, followed by a lost reply, must not be erased again. Nothing raised
    in here gets out, so the script cannot leave while the sector is erased."""
    tries = erased = 0
    while attempts is None or tries < 60:       # about a minute of lost replies
        tries += 1
        try:
            if read_sector0(pad, K) == data:
                return True
            if attempts is not None and erased == attempts:
                return False
            erased += 1
            pad.link.erase(0, 0)                    # replies are not trusted, reading back is
            for o in range(0, SECTOR, CHUNK):
                pad.link.write(0, o, data[o:o + CHUNK])
        except Exception as e:
            say(f"   sector 0, try {tries}: {e}  (keep the pad plugged in and switched on)")
            time.sleep(1)
            try:
                pad.link = open_link()              # the port may have gone and come back
            except Exception as e2:
                say(f"   cannot reopen the port: {e2}")
    return False


def switch_boot_slot(pad, old, new, K):
    """The one step that can brick the pad: ignore anything that would stop it half way."""
    signals = [getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT", "SIGTSTP")
               if hasattr(signal, n)]
    previous = {n: signal.signal(n, signal.SIG_IGN) for n in signals}
    try:
        if try_write_sector0(pad, new, K, attempts=5):
            return
        say("!! sector 0 would not take the change: putting the original back")
        try_write_sector0(pad, old, K)              # returns only once it reads back
        die("restored: nothing changed in how the pad boots")
    finally:
        for n, handler in previous.items():
            signal.signal(n, handler)


def preflight(pad, phys, backup):
    """Refuse to write unless this is the pad, and the boot code, that we understand.

    Required on 003. On 004, where the install was first proven, it only runs with --backup."""
    if pad.name != "SMC-PAD_003" and not backup:
        return
    uboot = hashlib.sha256(phys[UBOOT_AT:UBOOT_AT + UBOOT_LEN]).hexdigest()
    if pad.name == "SMC-PAD_003" and uboot not in KNOWN_UBOOT:
        die(f"unknown uboot ({uboot[:16]}...): this boot process has not been checked")
    if not backup:
        die("on 003, --backup <full 512 KB dump of this pad> is required (host/sinco_dump.py)")
    saved = Path(backup).read_bytes()
    if len(saved) != 0x80000:
        die("the backup is not 512 KB")
    say(f"   comparing the pad with the backup up to {pad.vm:#x}")
    live = pad.read(0, pad.vm)
    differ = [a for a in range(0, pad.vm, SECTOR) if live[a:a + SECTOR] != saved[a:a + SECTOR]]
    # an earlier attempt may have left the installer's own range changed; nothing else may be
    bad = [a for a in differ if not INSTALL_DIR <= a < STAGE_END]
    if bad:
        die(f"the pad differs from the backup at {', '.join(hex(a) for a in bad[:6])}")


def build_installer_area(pad):
    """The installer as an app area for INSTALL_DIR, directory modelled on the pad's own."""
    template = J.read_dir(pad.read(DEST, 0x120))
    cfg_e = template[2]
    return bootpkg.installer_area(template, pad.read(DEST + cfg_e.offset, cfg_e.size))


def build_stage():
    return bootpkg.stage(bootpkg.ERASE_STOCK)


def in_dfu():
    r = subprocess.run(["dfu-util", "-l"], capture_output=True, text=True)
    return f"[{DFU_ID}]" in r.stdout


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="read and check everything, write nothing")
    ap.add_argument("--backup", help="full dump of this pad (required on 003 unless --dry-run)")
    ap.add_argument("--app", default=str(ROOT / "work/flash/fw_area.bin"),
                    help="application area to write over DFU at the end")
    a = ap.parse_args()

    pad = Pad(a.dry_run)
    say(f"== stock firmware {pad.name} on USB-MIDI")
    if not pad.name.startswith("SMC-PAD"):
        die("not an SMC-PAD")

    K = sector0_keystream()
    phys = read_sector0(pad, K)
    pad.detect_layout()
    say(f"   VM starts at {pad.vm:#x}: reads below it are decrypted")
    if a.backup or not a.dry_run:     # a plain dry run needs no dump
        preflight(pad, phys, a.backup)
    off, boot_dir = app_dir_head(phys)
    say(f"   sector 0: {len(entries(phys))} entries, app_dir_head at +{off:#x} -> {boot_dir:#x}")
    if boot_dir not in (DEST, INSTALL_DIR):
        die(f"sector 0 boots {boot_dir:#x}, expected {DEST:#x}")

    installer = build_installer_area(pad)
    stage = build_stage()
    say(f"   installer {len(installer):#x} bytes at {INSTALL_DIR:#x}, "
        f"staging {len(stage):#x} bytes at {STAGE:#x}")

    used = pad.stored(INSTALL_DIR, STAGE_END - INSTALL_DIR)
    if used.count(0xFF) != len(used):
        say("   note: the target area is not blank (on 003 it is inside the stock sample pack):"
            " it gets erased")

    say("== writing the installer and the staging area")
    raw = J.sfc_encrypt_at(installer, INSTALL_DIR)
    pad.write(INSTALL_DIR, raw)
    pad.write(STAGE, stage)
    if not a.dry_run:
        if pad.stored(INSTALL_DIR, len(raw)) != raw or pad.stored(STAGE, len(stage)) != stage:
            die("read-back mismatch in free flash (sector 0 untouched, nothing to undo)")
        say("   read back OK")

    new_phys = with_boot_dir(phys, INSTALL_DIR)
    changed = sum(1 for x, y in zip(phys, new_phys) if x != y)
    say(f"== pointing sector 0 at the installer ({changed} bytes change)")
    if a.dry_run:
        say("   dry run: stopping here, nothing was written")
        return
    if boot_dir != INSTALL_DIR:
        switch_boot_slot(pad, phys, new_phys, K)
    say("   sector 0 OK")

    say("\n>> now switch the pad OFF and ON again, ONCE, with USB left in: the installer replaces\n"
        "   the stock firmware. Do not touch the switch again until the SHIFT light blinks.\n"
        "   The bootloader then comes up as DFU " + DFU_ID + " (macOS may ask to allow the device).\n"
        "   If this script gives up waiting, do NOT run it again: run host/dfu_flash.sh <app>.")
    for _ in range(600):
        if in_dfu():
            break
        time.sleep(0.5)
    else:
        die("the bootloader did not show up within 5 minutes")
    say("== bootloader up: writing the application")
    sys.exit(subprocess.run([str(HERE / "dfu_flash.sh"), a.app]).returncode)


if __name__ == "__main__":
    main()
