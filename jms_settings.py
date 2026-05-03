#!/usr/bin/env python3
#
# jms_settings.py — safe firmware settings tool for the JMicron JMS567
# USB-to-SATA bridge chip.
#
# Copyright (c) 2026 jms567settings contributors
# Copyright (c) 2023 Angus Gratton
#   (the DF flash read/write/erase CDB layouts in this file, and the chip-info
#    and reset CDBs, are derived from projectgus/jms567ctl by Angus Gratton,
#    BSD-3-Clause licensed.  See ATTRIBUTION below.)
#
# SPDX-License-Identifier: BSD-3-Clause
#
# Original project the SCSI vendor-command primitives are derived from:
#   https://github.com/projectgus/jms567ctl
#
"""High-level settings tool for the JMicron JMS567 USB-to-SATA bridge.

Provides focused, safe operations for the most common firmware customizations:

    info             show VID/PID, USB strings, UAS state, spindown timer
    dump  FILE       save current flash to FILE
    restore FILE     reflash from a previously saved dump
    verify FILE      compare current flash to FILE (read-only)
    set-uas on|off   toggle the UAS alternate interface
    set-spindown N   set the disk-spindown timer (N seconds; 0 = disabled)

Safety features:

    - Always reads current flash and saves a timestamped backup before
      any write
    - Refuses to write if the firmware doesn't have the ##VER:0103 marker
      (the family on which the NVS gate offsets are verified) unless --force
      is given
    - Shows the byte-level diff and asks for confirmation; --yes to skip
    - Re-reads the flash after writing and verifies it matches bit-perfectly
    - All writes are reversible by re-flashing the saved backup

Usage requires py3_sg (`pip install py3_sg`) and root (the SCSI generic
ioctl needs CAP_SYS_RAWIO).  The DEVICE argument is any block device that
the JMS567 bridge has enumerated for an attached SATA disk
(e.g. /dev/sdh).  See the README for chip-specific details.
"""
import argparse
import hashlib
import re
import struct
import sys
import time
from datetime import datetime

try:
    import py3_sg
except ImportError:
    sys.exit("py3_sg not installed. `pip install py3_sg` (root or venv).")


# ---- flash layout constants ------------------------------------------------

FLASH_SIZE       = 0x10000
SECTOR           = 0x1000

NVS_OFFSET       = 0xC000
NVS_VID          = 0xC000   # 2 bytes LE  (USB idVendor)
NVS_PID          = 0xC002   # 2 bytes LE  (USB idProduct)
NVS_CONFIG_BLOCK = 0xC006   # 6 bytes; encodes chip-mode flags
NVS_IMANUFACTURER = 0xC00C  # length-prefixed ASCII string descriptor
NVS_IPRODUCT     = 0xC030
NVS_ISERIAL      = 0xC054
NVS_UAS_GATE     = 0xC0E7   # bit 6 = UAS enable (verified empirically)
NVS_SPINDOWN     = 0xC0F6   # 2 bytes BE, seconds (inferred from cross-firmware
                            # comparison; standard values map to standard
                            # spindown intervals)

VER_FAMILY       = b'##VER:0103'
DEFAULT_TIMEOUT  = 3000   # ms


# ---- low-level CDB layouts -------------------------------------------------
#
# These follow the wire-protocol format used by projectgus/jms567ctl. The
# `0xDF` vendor SCSI opcode is dispatched in the chip's firmware based on
# byte 1 (sub-opcode) and byte 11 (memory-area type).
#
#   sub=0x00, type=0xFB  ->  flash write
#   sub=0x02, type=0xFB  ->  flash erase
#   sub=0x10, type=0xFA  ->  flash read

def _cdb_flash_read(addr: int, length: int) -> bytes:
    return struct.pack(">BBBHIHB", 0xDF, 0x10, 0x00, length, 0, addr, 0xFA)

def _cdb_flash_write(addr: int, length: int) -> bytes:
    return struct.pack(">BBBHIHB", 0xDF, 0x00, 0x00, length, 0, addr, 0xFB)

def _cdb_flash_erase(addr: int, length: int) -> bytes:
    return struct.pack(">BBBHIHB", 0xDF, 0x02, 0x00, length, 0, addr, 0xFB)

def _cdb_chip_info() -> bytes:
    # 0xE0 sub-command 0xF4 0xE7 returns a 16-byte status block whose last
    # 4 bytes are the chip-reported firmware version (BCD, big-endian).
    return bytes([0xE0, 0xF4, 0xE7, 0x00] + [0] * 8)

def _cdb_reset() -> bytes:
    # 'JM' magic (the chip is JMicron); the call often errors at the SCSI
    # layer because the chip resets before sending its response.
    return bytes([0xFF, 0x04, 0x26, 0x4A, 0x4D] + [0] * 7)


# ---- chip wrapper ----------------------------------------------------------

class Chip:
    """Minimal JMS567 wrapper using SCSI generic via py3_sg."""

    def __init__(self, device_path: str):
        self.device_path = device_path
        self.f = open(device_path, "rb")

    def close(self) -> None:
        try:
            self.f.close()
        except Exception:
            pass

    def reopen(self, retries: int = 30, delay: float = 0.5) -> None:
        """Close and re-open after the chip has reset (post-write)."""
        self.close()
        for _ in range(retries):
            try:
                self.f = open(self.device_path, "rb")
                self.firmware_version()  # smoke test
                return
            except Exception:
                time.sleep(delay)
        raise RuntimeError(f"chip did not come back on {self.device_path}")

    def firmware_version(self) -> str:
        info = py3_sg.read_as_bin_str(self.f, _cdb_chip_info(), 16, DEFAULT_TIMEOUT)
        return f"{info[12]}.{info[13]}.{info[14]}.{info[15]}"

    def read_flash(self, offset: int = 0, length: int = FLASH_SIZE) -> bytes:
        out = bytearray()
        cur = offset
        end = offset + length
        while cur < end:
            n = min(SECTOR, end - cur)
            out.extend(py3_sg.read_as_bin_str(
                self.f, _cdb_flash_read(cur, n), n, DEFAULT_TIMEOUT))
            cur += n
        return bytes(out)

    def erase_chip(self) -> None:
        # The length field on the erase command is set to one sector (0x1000)
        # but the chip's firmware interprets `0xDF 02` as "erase whole flash"
        # regardless. The 4 KB of 0xFF data accompanies the CDB only because
        # SCSI BOT requires data-out for write-direction commands; the bytes
        # themselves are ignored.
        py3_sg.write(self.f, _cdb_flash_erase(0, SECTOR), b"\xff" * SECTOR)

    def write_flash(self, data: bytes, offset: int = 0) -> None:
        if len(data) % SECTOR:
            data = data + b"\xff" * (SECTOR - len(data) % SECTOR)
        cur = offset
        for chunk_off in range(0, len(data), SECTOR):
            chunk = data[chunk_off:chunk_off + SECTOR]
            py3_sg.write(self.f, _cdb_flash_write(cur, SECTOR), chunk)
            cur += SECTOR

    def reset(self) -> None:
        try:
            py3_sg.write(self.f, _cdb_reset(), b"")
        except Exception:
            # Expected: the chip often resets before sending the SCSI status,
            # so the kernel surfaces a SCSI error.
            pass


# ---- NVS parsing -----------------------------------------------------------

def _parse_string_descriptor(data: bytes, offset: int):
    """Length-prefixed ASCII string at NVS[offset]: <total_len><0x03><ascii...>
    where the string within the fixed-size field is null-terminated.
    """
    if offset + 2 >= len(data):
        return None
    ln = data[offset]
    if ln < 3 or ln > 0x60 or data[offset + 1] != 0x03:
        return None
    if offset + ln > len(data):
        return None
    s = data[offset + 2:offset + ln].split(b"\x00", 1)[0]
    try:
        return s.decode("ascii")
    except UnicodeDecodeError:
        return None


def parse_nvs(flash: bytes) -> dict:
    """Decode the NVS fields this tool can read or modify."""
    if len(flash) != FLASH_SIZE:
        raise ValueError(f"flash data must be {FLASH_SIZE} bytes, got {len(flash)}")

    out = {
        "vid":              struct.unpack("<H", flash[NVS_VID:NVS_VID + 2])[0],
        "pid":              struct.unpack("<H", flash[NVS_PID:NVS_PID + 2])[0],
        "config_block":     flash[NVS_CONFIG_BLOCK:NVS_CONFIG_BLOCK + 6].hex(),
        "imanufacturer":    _parse_string_descriptor(flash, NVS_IMANUFACTURER),
        "iproduct":         _parse_string_descriptor(flash, NVS_IPRODUCT),
        "iserial":          _parse_string_descriptor(flash, NVS_ISERIAL),
        "uas_gate_byte":    flash[NVS_UAS_GATE],
        "uas_enabled":      bool(flash[NVS_UAS_GATE] & 0x40),
        "spindown_seconds": struct.unpack(">H", flash[NVS_SPINDOWN:NVS_SPINDOWN + 2])[0],
    }

    m = re.search(rb"##VER:([0-9A-Za-z._-]+)", flash[:NVS_OFFSET])
    out["internal_version"] = m.group(1).decode("ascii", "replace") if m else None

    # Build marker at 0xBFF0: "55 AA AA 55 <ASCII model+ver> <2-byte checksum>"
    if flash[0xBFF0:0xBFF4] == b"\x55\xAA\xAA\x55":
        out["build_marker"] = flash[0xBFF4:0xBFFC].rstrip(b"\x00").decode("ascii", "replace")
        out["firmware_checksum"] = flash[0xBFFE:0xC000].hex()
    return out


def format_spindown(seconds: int) -> str:
    if seconds == 0:
        return "0 (disabled)"
    if seconds % 60 == 0:
        return f"{seconds} s ({seconds // 60} min)"
    return f"{seconds} s ({seconds / 60:.1f} min)"


# ---- subcommands -----------------------------------------------------------

def cmd_info(args) -> None:
    chip = Chip(args.device)
    print(f"Device: {args.device}")
    print(f"Firmware version (chip-reported): {chip.firmware_version()}")
    flash = chip.read_flash()
    print(f"Flash SHA256: {hashlib.sha256(flash).hexdigest()}")
    nvs = parse_nvs(flash)
    print()
    print(f"USB VID:PID:    {nvs['vid']:04x}:{nvs['pid']:04x}")
    print(f"iManufacturer:  {nvs['imanufacturer']!r}")
    print(f"iProduct:       {nvs['iproduct']!r}")
    print(f"iSerialNumber:  {nvs['iserial']!r}")
    print(f"Internal ver:   {nvs['internal_version']!r}")
    if "build_marker" in nvs:
        print(f"Build marker:   {nvs['build_marker']!r}, checksum {nvs['firmware_checksum']}")
    print()
    print(f"UAS gate (NVS[0xC0E7]):  0x{nvs['uas_gate_byte']:02x}  "
          f"(bit 6 = {'set, UAS enabled' if nvs['uas_enabled'] else 'clear, BOT only'})")
    print(f"Spindown timer:          {format_spindown(nvs['spindown_seconds'])}")
    print(f"6-byte config block:     {nvs['config_block']}")
    chip.close()


def cmd_dump(args) -> None:
    chip = Chip(args.device)
    flash = chip.read_flash()
    with open(args.file, "wb") as f:
        f.write(flash)
    print(f"Wrote {len(flash)} bytes to {args.file}")
    print(f"SHA256: {hashlib.sha256(flash).hexdigest()}")
    chip.close()


def cmd_verify(args) -> None:
    chip = Chip(args.device)
    flash = chip.read_flash()
    with open(args.file, "rb") as f:
        ref = f.read()
    if len(ref) != FLASH_SIZE:
        sys.exit(f"{args.file} is {len(ref)} bytes; expected {FLASH_SIZE}")
    if flash == ref:
        print(f"PASS — flash matches {args.file} bit-perfectly")
        return
    diffs = [(i, a, b) for i, (a, b) in enumerate(zip(flash, ref)) if a != b]
    print(f"DIFFER — {len(diffs)} bytes differ:")
    for off, a, b in diffs[:30]:
        print(f"  flash[0x{off:04x}]: 0x{a:02x} on chip / 0x{b:02x} in {args.file}")
    if len(diffs) > 30:
        print(f"  ... and {len(diffs) - 30} more")
    chip.close()
    sys.exit(1)


def _confirm(args, prompt: str) -> bool:
    if args.yes:
        return True
    return input(f"{prompt} [y/N]: ").strip().lower() == "y"


def _diff_summary(current: bytes, new: bytes, max_lines: int = 16) -> None:
    diffs = [(i, a, b) for i, (a, b) in enumerate(zip(current, new)) if a != b]
    print(f"  Bytes that will change: {len(diffs)}")
    for off, a, b in diffs[:max_lines]:
        in_nvs = " (in NVS)" if off >= NVS_OFFSET else ""
        print(f"    0x{off:04x}: 0x{a:02x} -> 0x{b:02x}{in_nvs}")
    if len(diffs) > max_lines:
        print(f"    ... and {len(diffs) - max_lines} more")


def _write_with_safety(chip: Chip, new_image: bytes, args, action_desc: str) -> bool:
    """Common safety wrapper for any flash write."""
    if len(new_image) != FLASH_SIZE:
        sys.exit(f"new image must be {FLASH_SIZE} bytes; got {len(new_image)}")

    print("Reading current flash for backup and comparison...")
    current = chip.read_flash()

    # Family check: require the verified-family marker in BOTH the current
    # chip flash AND the new image about to be written. The new-image check
    # specifically catches accidental restore from an unrelated firmware
    # family — without it, a user could silently overwrite their NVS with
    # data whose offsets we don't understand.
    current_has_marker = VER_FAMILY in current
    new_has_marker     = VER_FAMILY in new_image
    if not (current_has_marker and new_has_marker) and not args.force:
        print(f"WARNING: firmware-family check failed (looking for {VER_FAMILY!r}):")
        if not current_has_marker:
            print( "         - chip's current firmware lacks the marker")
        if not new_has_marker:
            print( "         - the new image lacks the marker")
        print( "         The UAS / spindown offsets used by this tool are only")
        print( "         verified for that family. Pass --force to bypass.")
        return False
    if args.force and not (current_has_marker and new_has_marker):
        print(f"WARNING: --force is bypassing the firmware-family check.")
        print( "         If the new image's NVS layout differs from this tool's")
        print( "         assumptions, the result is undefined.")

    if current == new_image:
        print("Flash already matches the new image — nothing to do.")
        return True

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"firmware_backup_{ts}.bin"
    with open(backup_path, "wb") as f:
        f.write(current)
    backup_hash = hashlib.sha256(current).hexdigest()
    print(f"Backup of current flash saved to: {backup_path}")
    print(f"  SHA256: {backup_hash}")

    print()
    print(f"Action: {action_desc}")
    _diff_summary(current, new_image)
    print()

    if not _confirm(args, "Proceed with flash write?"):
        print("Cancelled. No writes performed.")
        return False

    # The erase+write window is the destructive section. If we crash here,
    # the chip may be in a partly-erased / partly-written state — recoverable
    # but worth flagging clearly to the user so they know not to assume
    # everything's fine.
    try:
        print("Erasing flash...")
        chip.erase_chip()
        print("Writing new image...")
        chip.write_flash(new_image)
    except Exception as e:
        print(f"ERROR during erase/write: {e}")
        print(f"  The chip's flash may now be partly erased or partly written.")
        print(f"  If it stops enumerating, the mask ROM checksum check should")
        print(f"  fall it back to ROM-mode and you can reflash via:")
        print(f"    jms_settings.py -d {chip.device_path} restore {backup_path} --force")
        print(f"  Backup of the original is at: {backup_path}")
        raise

    print("Resetting chip...")
    chip.reset()
    print("Waiting for chip to come back...")
    chip.reopen()

    print("Re-reading flash to verify...")
    rb = chip.read_flash()
    if rb == new_image:
        print(f"VERIFIED — flash matches new image (SHA256 {hashlib.sha256(rb).hexdigest()[:16]}...)")
    else:
        diff_count = sum(1 for a, b in zip(rb, new_image) if a != b)
        print(f"VERIFY FAILED — {diff_count} bytes differ. Backup is at {backup_path}")
        return False

    print()
    print("=" * 64)
    print("IMPORTANT: power-cycle the enclosure for the change to take full")
    print("           effect (the chip's mask ROM only re-reads NVS at chip")
    print("           cold-boot).")
    print(f"To revert: jms_settings.py -d {chip.device_path} restore {backup_path}")
    print("=" * 64)
    return True


def cmd_restore(args) -> None:
    with open(args.file, "rb") as f:
        new_image = f.read()
    chip = Chip(args.device)
    _write_with_safety(chip, new_image, args, f"Restore flash from {args.file}")
    chip.close()


def cmd_set_uas(args) -> None:
    chip = Chip(args.device)
    current = chip.read_flash()
    new_image = bytearray(current)
    cur_byte = new_image[NVS_UAS_GATE]
    new_image[NVS_UAS_GATE] = (cur_byte | 0x40) if args.state == "on" else (cur_byte & ~0x40)
    if new_image[NVS_UAS_GATE] == cur_byte:
        print(f"UAS is already {args.state}; nothing to do.")
        chip.close()
        return
    desc = (f"Set UAS {args.state}: NVS[0xC0E7] 0x{cur_byte:02x} -> "
            f"0x{new_image[NVS_UAS_GATE]:02x}")
    _write_with_safety(chip, bytes(new_image), args, desc)
    chip.close()


def cmd_set_spindown(args) -> None:
    seconds = args.seconds
    if not (0 <= seconds <= 65535):
        sys.exit("seconds must be in range 0..65535 (0 = disabled)")
    chip = Chip(args.device)
    current = chip.read_flash()
    cur_val = struct.unpack(">H", current[NVS_SPINDOWN:NVS_SPINDOWN + 2])[0]
    if cur_val == seconds:
        print(f"Spindown already at {format_spindown(seconds)}; nothing to do.")
        chip.close()
        return
    new_image = bytearray(current)
    struct.pack_into(">H", new_image, NVS_SPINDOWN, seconds)
    desc = (f"Set spindown timer: {format_spindown(cur_val)} -> "
            f"{format_spindown(seconds)}")
    _write_with_safety(chip, bytes(new_image), args, desc)
    chip.close()


# ---- main ------------------------------------------------------------------

def main() -> None:
    p = argparse.ArgumentParser(
        prog="jms_settings.py",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("-d", "--device", required=True,
                   help="block device (e.g. /dev/sdh) — any disk attached to "
                        "the JMS567 bridge")
    p.add_argument("-y", "--yes", action="store_true",
                   help="skip confirmation prompts")
    p.add_argument("--force", action="store_true",
                   help="skip the firmware-family safety check (use only if "
                        "you know what you're doing)")

    sp = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    sp.add_parser("info", help="show current chip settings (no writes)")

    p_dump = sp.add_parser("dump", help="dump flash to file (no writes)")
    p_dump.add_argument("file")

    p_verify = sp.add_parser("verify", help="compare current flash against a file")
    p_verify.add_argument("file")

    p_restore = sp.add_parser("restore", help="reflash from a previously saved dump")
    p_restore.add_argument("file")

    p_uas = sp.add_parser("set-uas",
                          help="enable/disable UAS (toggles bit 6 of NVS 0xC0E7)")
    p_uas.add_argument("state", choices=["on", "off"])

    p_sd = sp.add_parser("set-spindown",
                         help="set the disk-spindown timer in seconds (0 = disabled)")
    p_sd.add_argument("seconds", type=int)

    args = p.parse_args()

    handlers = {
        "info":         cmd_info,
        "dump":         cmd_dump,
        "verify":       cmd_verify,
        "restore":      cmd_restore,
        "set-uas":      cmd_set_uas,
        "set-spindown": cmd_set_spindown,
    }
    handlers[args.cmd](args)


if __name__ == "__main__":
    main()
