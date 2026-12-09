# usb-hardware-diagnostics

A bootable USB stick that diagnoses a computer's hardware **without using its operating system or its disk**,
and saves a report ("device record") for every machine it runs on.

Plug it in, boot from it, wait a few minutes, power off. The machine can have no OS, a broken OS,
an encrypted disk, or no disk at all. Nothing on the machine is modified.

```
 ┌───────────────────────── USB stick ─────────────────────────┐
 │  Partition 1: HWBOOT  (1 GB)       │  Partition 2: HWDATA   │
 │  The code the machine runs:        │  The reports:          │
 │   - minimal Linux (Alpine, ~200MB) │   reports/             │
 │   - bootloaders (UEFI + BIOS)      │     <serial>_<date>/   │
 │   - hwdiag.py (the diagnostic)     │       report.html      │
 │   - test tools (offline)           │       report.json      │
 │                                    │       raw logs         │
 │                                    │   logs/ (screen logs)  │
 │                                    │   hwdiag.conf          │
 └─────────────────────────────────────────────────────────────┘
```

- **HWBOOT** holds everything that runs on the target machine. You never need to touch it.
- **HWDATA** acts as the local "server": every tested machine adds one folder named after its serial number.
  Plug the stick into any Windows/Mac/Linux computer to read the reports.

## What gets checked

| Component | What is recorded | Pass/fail logic |
|---|---|---|
| System | Manufacturer, model, **serial number**, SKU, BIOS version, board | – |
| CPU | Model, cores/threads | Stress test (60 s, 15 s in quick mode) with result verification |
| RAM | Each slot: size, type, speed, manufacturer, serial; empty slots | Memory test (memtester, time-limited) |
| Storage | Every internal disk: model, serial, firmware, power-on hours, TB written, wear %, errors | SMART health + critical attributes; flags machines with **no disk** |
| Battery | Design vs. current capacity (**health %**), cycle count, serial | ≥80% OK, 60–80% WARN, <60% FAIL |
| Display | Internal panel vendor, model, native resolution (from EDID) | Panel detected |
| GPU, Wi-Fi, Ethernet, Bluetooth, webcam, audio, keyboard, touchpad | Detected devices, MAC addresses, drivers | Present / missing |
| Sensors | Temperatures, fans | Over-temperature warning |

Every component gets a status (`OK`, `WARN`, `CHECK`, `MISSING`, `FAIL`) and the machine gets an overall verdict:
**PASS**, **REVIEW** or **FAIL**.

**Example:** a real (anonymized) run on an HP EliteBook 840 G9 → [report.json](examples/report.json) · [report.html](examples/report.html)
(verdict FAIL because the battery is at 59% health; everything else OK).

Each run produces `report.json` (machine-readable, for a database or inventory system),
`report.html` (human-readable), and raw `lshw`, `dmidecode`, `lspci`, `lsusb` and `dmesg` output.

## Quick start

### Option A: flash the ready-made image (Windows / macOS / Linux, fully offline)

1. Download `hwdiag.img.xz` from the [latest release](../../releases/latest).
2. Flash it to a USB stick (≥ 2 GB) with [balenaEtcher](https://etcher.balena.io/) or [Rufus](https://rufus.ie/) (choose "DD image" mode if asked).
   The data partition in the image is 512 MB, which holds hundreds of reports.

### Option B: build the stick from a Linux terminal (uses the full stick size)

```bash
git clone https://github.com/tomasnizetich/usb-hardware-diagnostics.git && cd usb-hardware-diagnostics
sudo ./build-usb.sh
```

The script lists **only USB drives** (internal disks are never offered) and asks two questions:

```
USB drives found:
  [1] /dev/sda  57.7G  Kingston DataTraveler 3.0
Select drive number: 1
ALL DATA ON /dev/sda WILL BE ERASED. Type 'yes' to continue: yes
```
It downloads Alpine Linux and the test tools once, into `cache/`.

**Fully offline:** download `hwdiag-offline-cache.tar.gz` from the release and extract it inside the repo folder
(`tar xzf hwdiag-offline-cache.tar.gz`). The script then needs no network at all.

Other modes: `sudo ./build-usb.sh --device /dev/sdX` or `sudo ./build-usb.sh --image hwdiag.img`.
Requirements: `curl python3 sfdisk mkfs.vfat grub-common grub2-common` (standard on Debian/Ubuntu).

## Running a test

1. **Disable Secure Boot** in the machine's firmware settings (see limitations).
2. Plug in the stick and pick it from the boot menu (usually F12, F11, F9 or Esc at power-on).
3. Choose **full test** (about 12 min) or **quick test** (about 2–5 min). Full is chosen automatically after 3 seconds.
4. Progress is shown on screen. When it says `Done. Report saved`, press Enter to power off.
5. Read the reports from the `HWDATA` partition on any computer.

## Sending reports over the LAN (optional)

To collect reports centrally, the way a test bench network would, run the included receiver on any machine on the network:

```bash
python3 server.py 8080        # stores incoming reports in ./reports/, GET / lists them
```

Then edit `hwdiag.conf` on the HWDATA partition and set `SERVER_URL=http://<server-ip>:8080/`.
The stick brings up wired Ethernet with DHCP and POSTs each `report.json`. The report is always saved on the stick too.

## How it works

1. **Boot:** the stick uses an MBR partition table. UEFI machines boot `EFI/BOOT/BOOTX64.EFI`, and legacy BIOS machines boot
   GRUB from the MBR. Both load the same Alpine Linux kernel, so the machine's boot mode is detected automatically.
2. **Startup:** Alpine runs entirely in RAM. An overlay (`hwdiag.apkovl.tar.gz`) adds one startup script
   (`overlay/etc/local.d/hwdiag.start`) that installs the bundled tools from the stick, with no network needed.
3. **Diagnostics:** `src/hwdiag.py` reads `/sys`, DMI/SMBIOS, SMART and EDID data and runs the stress and memory tests.
   It then writes the report to HWDATA and optionally sends it to the server.

## Repository layout

```
build-usb.sh                 builds a stick or an image
src/hwdiag.py                the diagnostic program (Python 3, standard library only)
src/server.py                optional LAN collection server
src/hwdiag.conf              config template (copied to HWDATA)
overlay/etc/local.d/         autostart script for the live system
boot/                        GRUB menu and the EFI bootstrap config
tools/fetch_apks.py          downloads Alpine packages + dependencies without apk-tools
```

## Limitations

- **Secure Boot must be off.** The bootloader is not signed by Microsoft, so firmware with Secure Boot enabled
  refuses to start it. The same applies to most network-boot diagnostic setups that don't use signed loaders.
- 64-bit x86 machines only (practically every PC since about 2007). Not supported: 32-bit-only CPUs, 32-bit UEFI tablets, ARM/Apple Silicon.
- The memory test checks a portion of RAM with a time limit, enough to catch failing modules at intake.
  A full multi-hour RAM test is out of scope.
- Audio controllers that need extra firmware may show `CHECK` (controller detected, driver not loaded).

## License

MIT
