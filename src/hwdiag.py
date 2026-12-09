#!/usr/bin/env python3
"""hwdiag: hardware diagnostic collector.
Runs as root from a minimal live USB, without touching the machine's installed OS or disks.
Produces a JSON + HTML report per device and optionally POSTs the JSON to a collection server."""
import json, os, re, subprocess, glob, shutil, socket, sys, time, datetime, urllib.request, html

QUICK = "--quick" in sys.argv
HERE = os.path.dirname(os.path.abspath(__file__))
OUT_ROOT = os.environ.get("HWDIAG_OUT", os.path.join(HERE, "reports"))  # HWDATA partition = local report store
CONF = os.environ.get("HWDIAG_CONF", os.path.join(HERE, "hwdiag.conf"))


def sh(cmd, timeout=120):
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip()
    except Exception as e:
        return ""


def read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return None


def have(tool):
    return shutil.which(tool) is not None


def log(msg):
    print(f"[{datetime.datetime.now():%H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- setup
# ---------------------------------------------------------------- collectors
def dmi(key):
    return read(f"/sys/class/dmi/id/{key}")


def system_info():
    return {
        "manufacturer": dmi("sys_vendor"), "product": dmi("product_name"), "version": dmi("product_version"),
        "serial": dmi("product_serial"), "uuid": dmi("product_uuid"), "sku": dmi("product_sku"),
        "chassis_type": dmi("chassis_type"),
        "board": {"vendor": dmi("board_vendor"), "name": dmi("board_name"), "serial": dmi("board_serial")},
        "bios": {"vendor": dmi("bios_vendor"), "version": dmi("bios_version"), "date": dmi("bios_date")},
        "boot_mode": "UEFI" if os.path.isdir("/sys/firmware/efi") else "Legacy BIOS",
    }


def cpu_info():
    info = {}
    for line in sh("lscpu").splitlines():
        k, _, v = line.partition(":")
        info[k.strip()] = v.strip()
    ci = read("/proc/cpuinfo") or ""
    cf = lambda k: (re.search(rf"^{k}\s*:\s*(.*)$", ci, re.M) or [None, None])[1]
    info.setdefault("Model name", cf("model name"))
    info.setdefault("CPU(s)", str(ci.count("processor\t:")))
    info.setdefault("Core(s) per socket", cf("cpu cores"))
    res = {"model": info.get("Model name"), "cores": info.get("Core(s) per socket"),
           "threads": info.get("CPU(s)"), "max_mhz": info.get("CPU max MHz"),
           "virtualization": info.get("Virtualization"), "status": "OK"}
    if have("stress-ng"):
        secs = 15 if QUICK else 60
        log(f"Stress test CPU {secs}s...")
        out = sh(f"stress-ng --cpu 0 --cpu-method matrixprod --verify --timeout {secs}s --metrics-brief 2>&1", secs + 60)
        res["stress_test"] = {"seconds": secs, "passed": bool(re.search(r"failed: 0\b", out)) and "unsuccessful" not in out,
                              "output_tail": out.splitlines()[-4:]}
        if not res["stress_test"]["passed"]:
            res["status"] = "FAIL"
    return res


def memory_info():
    mods = []
    for block in sh("dmidecode -t 17").split("\n\n"):
        if "Memory Device" not in block:
            continue
        d = dict((m.group(1).strip(), m.group(2).strip()) for m in re.finditer(r"^\s*([^:\n]+):\s*(.*)$", block, re.M))
        if d.get("Size", "").startswith("No Module"):
            mods.append({"slot": d.get("Locator"), "empty": True})
            continue
        mods.append({"slot": d.get("Locator"), "size": d.get("Size"), "type": d.get("Type"),
                     "speed": d.get("Configured Memory Speed") or d.get("Speed"),
                     "manufacturer": d.get("Manufacturer"), "part_number": d.get("Part Number"),
                     "serial": d.get("Serial Number")})
    total_kb = int(re.search(r"MemTotal:\s+(\d+)", read("/proc/meminfo")).group(1))
    res = {"total_gb": round(total_kb / 1048576, 1), "modules": mods, "status": "OK"}
    if have("memtester"):
        avail = int(re.search(r"MemAvailable:\s+(\d+)", read("/proc/meminfo")).group(1)) // 1024
        mb = min(256 if QUICK else 1024, max(64, avail - 1024))
        limit = 180 if QUICK else 600
        log(f"Memtester {mb}MB (max {limit // 60} min)...")
        out, t0 = "", time.time()
        p = subprocess.Popen(["memtester", f"{mb}M", "1"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        try:
            for line in p.stdout:  # memtester prints one line per sub-test: show it live
                out += line
                clean = re.sub(r"[\b]+|\s{2,}", " ", line).strip()
                if clean:
                    print(f"    {clean[:70]}", flush=True)
                if time.time() - t0 > limit:
                    p.kill()
                    break
        finally:
            p.wait()
        ok = "FAILURE" not in out
        done = "Done." in out
        res["memtest"] = {"tested_mb": mb, "passed": ok, "completed": done, "seconds": round(time.time() - t0)}
        if not ok:
            res["status"] = "FAIL"
        elif not done:
            res["memtest"]["note"] = "time limit reached with no errors"
    return res


def storage_info():
    disks = []
    for dev in sorted(glob.glob("/sys/block/*")):
        name = os.path.basename(dev)
        if re.match(r"(loop|ram|zram|sr|dm-|fd)", name):
            continue
        removable = read(f"{dev}/removable") == "1"
        if "/usb" in os.path.realpath(dev):  # skip USB sticks (incl. this boot drive)
            continue
        d = {"device": f"/dev/{name}", "size_gb": round(int(read(f"{dev}/size") or 0) * 512 / 1e9, 1),
             "model": read(f"{dev}/device/model"), "removable": removable,
             "rotational": read(f"{dev}/queue/rotational") == "1", "status": "UNKNOWN"}
        if have("smartctl"):
            try:
                j = json.loads(sh(f"smartctl -a -j /dev/{name}", 60) or "{}")
                d.update({"model": j.get("model_name", d["model"]), "serial": j.get("serial_number"),
                          "firmware": j.get("firmware_version"),
                          "interface": (j.get("device") or {}).get("protocol"),
                          "smart_passed": (j.get("smart_status") or {}).get("passed"),
                          "power_on_hours": (j.get("power_on_time") or {}).get("hours"),
                          "temperature_c": (j.get("temperature") or {}).get("current")})
                nv = j.get("nvme_smart_health_information_log")
                if nv:
                    d.update({"percentage_used": nv.get("percentage_used"),
                              "health_pct": 100 - nv.get("percentage_used", 0),
                              "media_errors": nv.get("media_errors"),
                              "unsafe_shutdowns": nv.get("unsafe_shutdowns"),
                              "data_written_tb": round(nv.get("data_units_written", 0) * 512000 / 1e12, 2)})
                for a in (j.get("ata_smart_attributes") or {}).get("table", []):
                    if a["id"] in (5, 187, 197, 198):
                        d.setdefault("critical_attrs", {})[a["name"]] = a["raw"]["value"]
                    if a["id"] in (231, 233, 202) and "health_pct" not in d:
                        d["health_pct"] = a["value"]
                if d.get("smart_passed") is True:
                    bad = any(v for v in (d.get("critical_attrs") or {}).values()) or (d.get("media_errors") or 0) > 0
                    d["status"] = "WARN" if bad else "OK"
                elif d.get("smart_passed") is False:
                    d["status"] = "FAIL"
            except Exception as e:
                d["error"] = str(e)
        disks.append(d)
    internal = [x for x in disks if not x["removable"] and "usb" not in os.path.realpath(f"/sys/block/{x['device'][5:]}")]
    return {"disks": disks, "internal_disk_present": bool(internal), "status": "OK" if internal else "MISSING"}


def battery_info():
    bats = []
    for p in glob.glob("/sys/class/power_supply/*"):
        if read(f"{p}/type") != "Battery":
            continue
        g = lambda k: read(f"{p}/{k}")
        full = g("energy_full") or g("charge_full")
        design = g("energy_full_design") or g("charge_full_design")
        health = round(int(full) / int(design) * 100, 1) if full and design and int(design) else None
        b = {"name": os.path.basename(p), "manufacturer": g("manufacturer"), "model": g("model_name"),
             "serial": g("serial_number"), "technology": g("technology"), "status": g("status"),
             "capacity_pct": g("capacity"), "cycle_count": g("cycle_count"), "health_pct": health,
             "full_wh": round(int(full) / 1e6, 2) if full and g("energy_full") else None,
             "design_wh": round(int(design) / 1e6, 2) if design and g("energy_full_design") else None}
        b["grade"] = "OK" if health and health >= 80 else "WARN" if health and health >= 60 else "FAIL" if health else "UNKNOWN"
        bats.append(b)
    ac = [read(f"{p}/online") for p in glob.glob("/sys/class/power_supply/*") if read(f"{p}/type") == "Mains"]
    return {"batteries": bats, "ac_connected": "1" in ac,
            "status": "MISSING" if not bats else min((b["grade"] for b in bats), key=["FAIL", "WARN", "UNKNOWN", "OK"].index)}


def display_info():
    panels = []
    for e in glob.glob("/sys/class/drm/card*-*/edid"):
        conn = os.path.basename(os.path.dirname(e))
        status = read(os.path.join(os.path.dirname(e), "status"))
        try:
            raw = open(e, "rb").read()
        except Exception:
            raw = b""
        p = {"connector": conn, "status": status, "edid_present": len(raw) >= 128}
        if raw and len(raw) >= 128:
            mfg = ((raw[8] << 8) | raw[9])
            p["vendor"] = "".join(chr(((mfg >> s) & 0x1F) + 64) for s in (10, 5, 0))
            p["product_code"] = hex(raw[10] | raw[11] << 8)
            p["year"] = 1990 + raw[17]
            if raw[54] or raw[55]:
                p["native_resolution"] = f"{raw[56] | (raw[58] & 0xF0) << 4}x{raw[59] | (raw[61] & 0xF0) << 4}"
            for i in range(54, 126, 18):
                if raw[i:i + 3] == b"\0\0\0" and raw[i + 3] in (0xFC, 0xFE):
                    p.setdefault("name", raw[i + 5:i + 18].decode("ascii", "ignore").strip())
        panels.append(p)
    internal = [p for p in panels if re.search(r"eDP|LVDS|DSI", p["connector"])]
    return {"panels": panels, "status": "OK" if internal and internal[0]["edid_present"] else "CHECK"}


def pci_usb():
    gpus = [l.split(": ", 1)[-1] for l in sh("lspci").splitlines() if re.search(r"VGA|3D|Display", l)]
    net = []
    for n in glob.glob("/sys/class/net/*"):
        name = os.path.basename(n)
        if not os.path.exists(f"{n}/device"):  # skip lo, docker, bridges, VPN
            continue
        net.append({"iface": name, "mac": read(f"{n}/address"),
                    "type": "wifi" if os.path.isdir(f"{n}/wireless") or os.path.isdir(f"{n}/phy80211") else "ethernet",
                    "driver": os.path.basename(os.path.realpath(f"{n}/device/driver")) if os.path.exists(f"{n}/device/driver") else None,
                    "link": read(f"{n}/operstate")})
    bt = [os.path.basename(h) for h in glob.glob("/sys/class/bluetooth/hci*")]
    cams = []
    for v in sorted(glob.glob("/sys/class/video4linux/video*")):
        nm = read(f"{v}/name")
        if nm and nm not in cams:
            cams.append(nm)
    audio = [l.split(": ", 1)[-1] for l in sh("lspci").splitlines() if "Audio" in l]
    cards = [read(c) for c in glob.glob("/proc/asound/card*/id")]
    inputs = re.findall(r'N: Name="([^"]+)"', read("/proc/bus/input/devices") or "")
    kb = [i for i in inputs if re.search(r"keyboard", i, re.I)]
    tp = [i for i in inputs if re.search(r"touchpad|trackpad|synaptics|elan|alps", i, re.I)]
    return {
        "gpu": {"devices": gpus, "status": "OK" if gpus else "MISSING"},
        "network": {"interfaces": net, "wifi": any(x["type"] == "wifi" for x in net),
                    "ethernet": any(x["type"] == "ethernet" for x in net),
                    "status": "OK" if any(x["type"] == "wifi" for x in net) else "CHECK"},
        "bluetooth": {"adapters": bt, "status": "OK" if bt else "MISSING"},
        "webcam": {"devices": cams, "status": "OK" if cams else "MISSING"},
        "audio": {"controllers": audio, "alsa_cards": cards, "status": "OK" if cards else "CHECK" if audio else "MISSING",
                  "note": None if cards or not audio else "controller detected, driver/firmware not loaded in live env"},
        "input": {"keyboards": kb, "touchpads": tp, "status": "OK" if kb and tp else "CHECK"},
        "usb_devices": [l.split(" ", 6)[-1] for l in sh("lsusb").splitlines()],
    }


def sensors_info():
    temps = {}
    for z in glob.glob("/sys/class/thermal/thermal_zone*"):
        t = read(f"{z}/temp")
        if t:
            temps[f"{read(f'{z}/type')}_{os.path.basename(z)}"] = int(t) / 1000
    fans = {}
    for f in glob.glob("/sys/class/hwmon/hwmon*/fan*_input"):
        fans[f"{read(os.path.dirname(f) + '/name')}_{os.path.basename(f)}"] = read(f)
    hot = max(temps.values(), default=0)
    return {"temperatures_c": temps, "fans_rpm": fans, "max_temp_c": hot,
            "status": "FAIL" if hot >= 95 else "WARN" if hot >= 85 else "OK"}


# ---------------------------------------------------------------- report
COLORS = {"ERROR": "#8250df", "OK": "#1a7f37", "WARN": "#9a6700", "CHECK": "#9a6700", "UNKNOWN": "#6e7781", "MISSING": "#cf222e", "FAIL": "#cf222e"}


def overall(r):
    st = [r[k].get("status") for k in ("cpu", "memory", "storage", "battery", "display", "sensors")]
    st += [v.get("status") for v in r["devices"].values() if isinstance(v, dict)] + [r["devices"].get("status")]
    if "FAIL" in st:
        return "FAIL"
    if any(s in st for s in ("WARN", "MISSING", "CHECK", "ERROR")):
        return "REVIEW"
    return "PASS"


def badge(s):
    return f'<span class="b" style="background:{COLORS.get(s, "#6e7781")}">{s}</span>'


def to_html(r):
    def kv(d):
        return "<table>" + "".join(
            f"<tr><th>{html.escape(str(k))}</th><td>{html.escape(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v))}</td></tr>"
            for k, v in d.items() if v not in (None, "", [], {})) + "</table>"

    s = r["system"]
    sections = [("System", None, s), ("CPU", r["cpu"]["status"], r["cpu"]),
                ("Memory", r["memory"]["status"], {k: v for k, v in r["memory"].items() if k != "modules"})]
    for m in r["memory"]["modules"]:
        sections.append((f"RAM · {m.get('slot')}", None, m))
    sections.append(("Storage", r["storage"]["status"], {k: v for k, v in r["storage"].items() if k != "disks"}))
    for d in r["storage"]["disks"]:
        sections.append((f"Disk · {d['device']}", d["status"], d))
    sections.append(("Battery", r["battery"]["status"], {k: v for k, v in r["battery"].items() if k != "batteries"}))
    for b in r["battery"]["batteries"]:
        sections.append((f"Battery · {b['name']}", b["grade"], b))
    sections.append(("Display", r["display"]["status"], r["display"]))
    for k, v in r["devices"].items():
        sections.append((k.replace("_", " ").title(), v.get("status") if isinstance(v, dict) else None,
                         v if isinstance(v, dict) else {"devices": v}))
    sections.append(("Sensors", r["sensors"].get("status"), r["sensors"]))
    body = "".join(f"<section><h2>{html.escape(t)} {badge(st) if st else ''}</h2>{kv(d)}</section>" for t, st, d in sections)
    return f"""<!DOCTYPE html><html lang="en"><meta charset="utf-8"><title>Report {html.escape(str(s['serial']))}</title>
<style>body{{font:14px system-ui,sans-serif;max-width:960px;margin:2em auto;color:#1f2328}}h1{{margin:0}}
section{{border:1px solid #d0d7de;border-radius:8px;padding:.6em 1em;margin:.8em 0}}h2{{font-size:16px;margin:.3em 0}}
table{{border-collapse:collapse;width:100%}}th{{text-align:left;width:30%;color:#57606a;font-weight:500;vertical-align:top}}
td,th{{padding:3px 6px;border-top:1px solid #eaeef2;word-break:break-word}}.b{{color:#fff;border-radius:10px;padding:1px 8px;font-size:12px}}</style>
<h1>Device report {badge(r['overall'])}</h1>
<p><b>{html.escape(f"{s['manufacturer']} {s['product']}")}</b> · S/N {html.escape(str(s['serial']))} · {r['timestamp']} · ID {r['device_id']}</p>
{body}</html>"""


EMPTY = {"system": {"manufacturer": None, "product": None, "serial": None, "uuid": None},
         "memory": {"modules": []}, "storage": {"disks": [], "internal_disk_present": None},
         "battery": {"batteries": [], "ac_connected": None}, "display": {"panels": []},
         "devices": {k: {"status": "ERROR"} for k in ("gpu", "network", "bluetooth", "webcam", "audio", "input")}}


def safe(name, fn):
    """Run one collector; a bug or odd hardware in one section must never lose the whole report."""
    try:
        return fn()
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        log(f"ERROR in {name}: {e!r} (continuing; details saved in report)")
        print(tb, flush=True)
        res = dict(EMPTY.get(name, {}))
        res.update({"status": "ERROR", "error": repr(e), "traceback": tb})
        return res


def main():
    if os.geteuid() != 0:
        sys.exit("Must run as root: sudo python3 hwdiag.py")
    t0 = time.time()
    log("Collecting hardware information...")
    r = {"schema": 1, "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
         "tool": "hwdiag", "mode": "quick" if QUICK else "full", "system": safe("system", system_info)}
    r["device_id"] = re.sub(r"[^A-Za-z0-9_-]", "", (r["system"]["serial"] or r["system"]["uuid"] or socket.gethostname()))[:40] or "unknown"
    r["cpu"] = safe("cpu", cpu_info)
    r["memory"] = safe("memory", memory_info)
    log("Disks / SMART...")
    r["storage"] = safe("storage", storage_info)
    r["battery"] = safe("battery", battery_info)
    r["display"] = safe("display", display_info)
    r["devices"] = safe("devices", pci_usb)
    r["sensors"] = safe("sensors", sensors_info)
    r["overall"] = overall(r)
    r["duration_s"] = round(time.time() - t0)

    out = os.path.join(OUT_ROOT, f"{r['device_id']}_{datetime.datetime.now():%Y%m%d-%H%M%S}")
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "report.json"), "w") as f:
        json.dump(r, f, indent=2, ensure_ascii=False)
    try:
        with open(os.path.join(out, "report.html"), "w") as f:
            f.write(to_html(r))
    except Exception as e:
        log(f"ERROR writing HTML ({e!r}); report.json is complete")
    for name, cmd in [("lshw.txt", "lshw"), ("dmidecode.txt", "dmidecode"), ("lspci.txt", "lspci -nnk"),
                      ("lsusb.txt", "lsusb -v"), ("dmesg.txt", "dmesg")]:
        with open(os.path.join(out, name), "w") as f:
            f.write(sh(cmd, 120))
    log(f"Report: {out}  ->  {r['overall']}")

    cfg = read(CONF) or ""
    url = next((l.split("=", 1)[1].strip() for l in cfg.splitlines() if l.startswith("SERVER_URL=")), "")
    if url:
        try:
            req = urllib.request.Request(url, json.dumps(r).encode(), {"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=15)
            log(f"Sent to {url}")
        except Exception as e:
            log(f"Could not reach server ({e}); report kept on USB only.")
    sh("sync")


if __name__ == "__main__":
    main()
