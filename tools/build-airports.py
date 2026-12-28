"""Rebuild map/airports.json, which turns a typed airport ("SNA", "O'Hare", "San Diego airport") into a spot on the map.

    pip install pyarrow fsspec aiohttp requests shapely
    python3 tools/build-airports.py     # about a minute

Airports with scheduled flights come from OurAirports (public domain). Its spots are in the middle of the
runways, where no car can go, so each one moves to the gate nearest the middle of all of its gates, which puts
it at the terminal. Gates come from Overture Maps (OpenStreetMap data, ODbL).
"""
import csv, importlib.util, io, json, math, os
from concurrent.futures import ProcessPoolExecutor
import pyarrow.compute as pc, pyarrow.parquet as pq, requests
from fsspec.implementations.http import HTTPFileSystem

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("build_map", os.path.join(HERE, "build-map.py"))
bm = importlib.util.module_from_spec(spec); spec.loader.exec_module(bm)
CSV = "https://raw.githubusercontent.com/davidmegginson/ourairports-data/main/airports.csv"

def parquet(key): return pq.ParquetFile(HTTPFileSystem(client_kwargs={"trust_env": True}).open(bm.S3 + key, block_size=2**18, cache_type="readahead"))

def groups(job):
    """The parts of one file that are near an airport."""
    key, spots = job
    m = parquet(key).metadata
    ix = {m.schema.column(i).path: i for i in range(m.num_columns)}
    out = []
    for g in range(m.num_row_groups):
        st = lambda c: m.row_group(g).column(ix["bbox." + c]).statistics
        w, e, s, n = st("xmin").min, st("xmax").max, st("ymin").min, st("ymax").max
        if any(s - .03 < a < n + .03 and w - .03 < b < e + .03 for a, b in spots): out.append(g)
    return [(key, out[i:i + 6]) for i in range(0, len(out), 6)]

def gates(job):
    key, gs = job
    f, out = parquet(key), []
    for g in gs:
        if not pc.any(pc.equal(f.read_row_group(g, columns=["class"])["class"], "airport_gate")).as_py(): continue
        t = f.read_row_group(g, columns=["class", "bbox"])
        for b in t.filter(pc.equal(t["class"], "airport_gate"))["bbox"].to_pylist():
            out.append(((b["ymin"] + b["ymax"]) / 2, (b["xmin"] + b["xmax"]) / 2))
    return out

def km(a, b): return 111.2 * math.hypot(a[0] - b[0], (a[1] - b[1]) * math.cos(math.radians(a[0])))

def main():
    text = requests.get(CSV, timeout=60); text.raise_for_status()
    rows = [r for r in csv.DictReader(io.StringIO(text.content.decode("utf-8"))) if r["iata_code"] and r["scheduled_service"] == "yes" and r["type"] in ("large_airport", "medium_airport")]
    spot = lambda r: (float(r["latitude_deg"]), float(r["longitude_deg"]))
    spots = [spot(r) for r in rows]
    keys = bm.keys(sorted(bm.keys("release/", "/"))[-1] + "theme=base/type=infrastructure/")
    with ProcessPoolExecutor(24) as pool:
        jobs = [j for js in pool.map(groups, [(k, spots) for k in keys]) for j in js]
        found = [t for ts in pool.map(gates, jobs) for t in ts]
    grid = {}
    for t in found: grid.setdefault((round(t[0], 1), round(t[1], 1)), []).append(t)
    out, moved = [], 0
    for r in rows:
        at = spot(r)
        near = [t for i in (-.1, 0, .1) for j in (-.1, 0, .1) for t in grid.get((round(round(at[0], 1) + i, 1), round(round(at[1], 1) + j, 1)), []) if km(at, t) < 4]
        if near:
            middle = [sorted(t[k] for t in near)[len(near) // 2] for k in (0, 1)]
            at = min(near, key=lambda t: km(middle, t)); moved += 1
        region = r["iso_region"] if r["iso_country"] == "US" else r["iso_country"]
        also = ", ".join(w.strip() for w in r["keywords"].split(",") if w.strip().isascii())
        out.append([r["iata_code"], r["name"], r["municipality"], region, round(at[0], 4), round(at[1], 4), int(r["type"] == "large_airport"), also])
    out.sort(key=lambda a: (-a[6], a[0]))
    with open(os.path.join(HERE, "..", "map", "airports.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, separators=(",", ":"))
    print(len(out), "airports,", moved, "moved to their gates")

if __name__ == "__main__": main()
