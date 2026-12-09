#!/usr/bin/env python3
"""Download Alpine packages plus all their dependencies, without needing apk-tools.
Usage: fetch_apks.py <alpine-branch e.g. v3.25> <out-dir> <pkg> [pkg ...]"""
import io, os, re, sys, tarfile, urllib.request

branch, out, wanted = sys.argv[1], sys.argv[2], sys.argv[3:]
base = f"https://dl-cdn.alpinelinux.org/alpine/{branch}"
pkgs, prov = {}, {}
for repo in ("main", "community"):
    data = urllib.request.urlopen(f"{base}/{repo}/x86_64/APKINDEX.tar.gz").read()
    index = tarfile.open(fileobj=io.BytesIO(data)).extractfile("APKINDEX").read().decode()
    for blk in index.split("\n\n"):
        e = {l[0]: l[2:] for l in blk.splitlines() if len(l) > 2 and l[1] == ":"}
        if "P" not in e:
            continue
        e["repo"] = repo
        pkgs[e["P"]] = e
        for p in e.get("p", "").split():
            prov.setdefault(re.split(r"[=<>~]", p)[0], e["P"])

need, todo = set(), list(wanted)
while todo:
    n = re.split(r"[=<>~]", todo.pop())[0]
    if n.startswith("!"):
        continue
    n = n if n in pkgs else prov.get(n)
    if not n or n in need:
        continue
    need.add(n)
    todo += pkgs[n].get("D", "").split()

missing = [w for w in wanted if w not in pkgs and w not in prov]
if missing:
    sys.exit(f"Unknown packages: {missing}")
os.makedirs(out, exist_ok=True)
for n in sorted(need):
    e = pkgs[n]
    f = f"{n}-{e['V']}.apk"
    if not os.path.exists(os.path.join(out, f)):
        urllib.request.urlretrieve(f"{base}/{e['repo']}/x86_64/{f}", os.path.join(out, f))
print(f"{len(need)} packages in {out}")
