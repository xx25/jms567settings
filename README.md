# jms567settings

Safe firmware settings tool for the **JMicron JMS567** USB-to-SATA bridge chip — a Python CLI that lets you read/back-up the chip's firmware and flip a few well-understood NVS settings without flashing a different vendor firmware.

What it can do, with one command each:

- `info` — show the chip's USB IDs, descriptor strings, internal firmware version, current UAS state, and disk-spindown timer
- `dump FILE` — back up the firmware (64 KB) to a file
- `restore FILE` — re-flash from a previous dump
- `verify FILE` — compare current flash to a file, no writes
- `set-uas on|off` — toggle the UAS alternate USB interface
- `set-spindown N` — set the automatic disk-spindown timer (`N` seconds; 0 disables)

Every write operation:

- reads the current flash and saves a timestamped backup before doing anything;
- shows a byte-level diff and asks for confirmation (use `-y` to skip);
- refuses to proceed if the chip's firmware is from a family this tool hasn't been verified on (override with `--force`);
- re-reads the flash after writing and verifies it matches bit-perfectly;
- prints a one-line revert command pointing at the backup.

## Tested hardware

- **Yottamaster PS500C3** — 5-bay USB 3.0 SATA enclosure, JMS567 + SATA port multiplier. Stock firmware version 1.3.2.4 (chip-reported), internal version `0103`. UAS toggle and spindown-timer changes both verified end-to-end on this device.

If you try this on other JMS567-based hardware, please open an issue or PR documenting the result. The NVS offsets used here have been observed across many different vendor firmwares in the same `##VER:0103` family; older lineages (firmwares without that internal version marker) probably use different NVS layouts and are explicitly refused unless `--force` is given.

## Requirements

- Linux with the `sg` (SCSI generic) interface
- Python 3
- The `py3_sg` Python module (`pip install py3_sg`)
- Root (CAP_SYS_RAWIO) to issue raw SCSI vendor commands
- At least one SATA disk attached to the JMS567 bridge — the chip won't enumerate over USB without one. Pick any of the disks' block devices for the `-d` argument.

## Quick start

```sh
# Recommended: a venv to keep py3_sg out of the system Python
python3 -m venv .venv
.venv/bin/pip install py3_sg

# Read current settings (no writes; safe to run any time)
sudo .venv/bin/python jms_settings.py -d /dev/sdh info

# Back up the firmware before doing anything else
sudo .venv/bin/python jms_settings.py -d /dev/sdh dump my_firmware_backup.bin

# Enable UAS (faster transfer protocol, supported by the chip but disabled
# by default in many vendor firmware NVS profiles)
sudo .venv/bin/python jms_settings.py -d /dev/sdh set-uas on

# Set the auto-spindown timer to 30 minutes (1800 s) instead of the default
sudo .venv/bin/python jms_settings.py -d /dev/sdh set-spindown 1800

# Or disable spindown entirely
sudo .venv/bin/python jms_settings.py -d /dev/sdh set-spindown 0

# Revert to the backup if anything goes wrong
sudo .venv/bin/python jms_settings.py -d /dev/sdh restore firmware_backup_*.bin
```

After any write, **power-cycle the enclosure entirely** (mains off ~10 s, then back on). The chip's mask ROM only re-reads NVS at cold boot. An in-band reset isn't always enough.

For UAS specifically, after the power-cycle the kernel's `uas` driver should bind to the chip's interface 0 (alternate setting 1, protocol `0x62`). Verify with:

```sh
sudo lsusb -v -d 152d:0567 | grep -E 'bAlternate|bInterfaceProtocol'
```

You should see two alternate settings, with the second one reporting `bInterfaceProtocol  98 ` (decimal 98 = `0x62`).

## What the NVS edits actually change

The JMS567 firmware image is laid out as 48 KB of 8051 program code (flash `0x0000-0xBFEF`) followed by a build marker + checksum (`0xBFF0-0xBFFF`) and a 16 KB NVS region (`0xC000-0xFFFF`). The NVS holds USB descriptors, SCSI inquiry strings, and a small set of feature flags. The firmware checksum at `0xBFFE-0xBFFF` covers only the code section — NVS edits don't invalidate it (verified empirically: erasing NVS doesn't brick the chip, and a single-bit NVS modification flashed cleanly across cold-boot in our testing).

| Offset (flash) | What it is | Notes |
|---|---|---|
| `0xC0E7` bit 6 | UAS gate | `0x40` = UAS interface advertised; `0x00` = BOT only. Verified on `##VER:0103` family. |
| `0xC0F6` `0xC0F7` | Spindown timer | 16-bit big-endian seconds. Observed standard values in vendor firmwares: 1800 (30 min), 600 (10 min), 300 (5 min), 180 (3 min), 0 = disabled. |

The chip's firmware code never reads those NVS bytes directly (verified by static analysis: zero `MOV DPTR, #0xC0xx` instructions in the firmware binary across ~3300 surveyed DPTR loads). The most consistent explanation is that the mask ROM parses NVS at boot and propagates values to the USB controller's hardware descriptor RAM and chip registers — that's an inference from the static-analysis result, not a direct observation of the mask ROM. Either way, the practical consequence is that these are NVS edits, not firmware patches — the gate lives in data, not in patchable code.

### Finding the UAS gate on a different firmware family

If your chip's firmware doesn't carry the `##VER:0103` marker, the offsets above probably don't apply. The tool refuses to write in that case — but the same approach used to find the JMS567 0103-family gate works for other families too:

1. Run `info` — it prints the internal `##VER` string and the build marker at `0xBFF0`. Together those identify your family.
2. If you can obtain another firmware image for the same chip family that's known to expose UAS (some vendors publish firmware on their support sites, or you may have a second enclosure with a different vendor firmware), `cmp -l` its NVS region (`0xC000-0xC1FF` covers all the vendor-tunable bytes) against your own dump. Bytes that consistently differ between BOT-only and UAS-capable variants of the same family are candidate gate flags.
3. Flip one candidate bit at a time in a copy of your own dump, `restore --force` the modified image, power-cycle, and check `/sys/bus/usb/devices/<n>-<m>/descriptors` for an alt-1 UAS interface (`bInterfaceProtocol 0x62`, equivalently the configuration descriptor's `wTotalLength` jumping from the BOT-only ~`0x002C` to a UAS-inclusive ~`0x0079`). Revert from the backup if nothing changed.

The same diff-and-flip approach applies to other vendor-tunable settings (LED behavior, inquiry strings, alternative spindown encodings) — find a firmware variant with the behavior you want, diff its NVS against yours, and test the candidates.

## Protocol details

JMS567 exposes a few vendor SCSI opcodes through the BOT (Bulk-Only Transport) interface. This tool uses these:

| CDB | Purpose |
|---|---|
| `DF 10 00 LL LL 00 00 00 00 AA AA FA` | Read flash (`AA AA` = address, `LL LL` = length, both big-endian) |
| `DF 00 00 LL LL 00 00 00 00 AA AA FB` | Write flash sector |
| `DF 02 00 10 00 00 00 00 00 00 00 FB` | Erase whole flash |
| `E0 F4 E7 ...`                         | Read chip info / firmware version |
| `FF 04 26 'J' 'M' ...`                 | Reset chip |

The dispatch is keyed on opcode (CDB byte 0), sub-opcode (byte 1), and a memory-area selector at byte 11.

## Acknowledgements & references

The vendor-SCSI flash protocol used by this tool was originally reverse-engineered from packet captures by Angus Gratton in **`projectgus/jms567ctl`** (<https://github.com/projectgus/jms567ctl>, BSD-3-Clause). The CDB layouts in `jms_settings.py` are derived directly from that project.

## Safety notes

This tool writes to the bridge chip's firmware flash. The standard caveats apply:

- Don't run write commands while the disks are mounted with active I/O. Unmount filesystems and stop services that use the disks before flashing. The tool doesn't enforce this — it's your responsibility.
- The chip's mask-ROM checksum fallback recovers from failed writes (chip falls back to ROM mode if the new image fails to verify, leaving it reflashable via USB), but this is only a backstop. A *checksum-valid but functionally broken* firmware can leave the chip in a state where USB recovery is hard. Have the chip's SPI flash CS pin physically accessible (datasheet pinout) when running unfamiliar modifications, in case you need to force ROM mode by shorting CS at power-on. See projectgus/jms567ctl's "Unbricking" section for details.
- Disk data is stored on the SATA disks, not in the bridge chip's flash. Nothing this tool writes can damage the data on the disks. But disks become unreachable for ~30 seconds during a flash, and the tool issues a chip reset at the end, so any active filesystem I/O during that window will see errors and can corrupt the **filesystem** even though the disk surface is fine. Unmount first.
- The whole tool is read+verify+restore-able. Any change is reverted by re-flashing the backup file the tool saved before the change.

## License

BSD 3-Clause — see `LICENSE`. The license file retains attribution to Angus Gratton for the protocol primitives that originate in `projectgus/jms567ctl`.
