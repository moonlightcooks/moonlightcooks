"""Rebuild map/*.json, the background for the Provisions map.

You do NOT need this to add a dot: a card's `at:[[lat,lng]]` in index.html is enough.
Run it only when a new place is in a city that has no roads drawn yet:

    pip install pyarrow fsspec aiohttp requests shapely
    python3 tools/build-map.py          # everything again
    python3 tools/build-map.py --add    # only cities that aren't drawn yet, much smaller change

It reads every `at:` in index.html and map/lists.json, plus the cities in map/michelin.json with at
least five places (smaller towns get a plain background). It also reads every place that the plain
background's rough coast would leave in the water, even a lone one, then pulls coastlines and main roads around those
points from Overture Maps (OpenStreetMap data, ODbL) and the rest of the world from
Natural Earth (public domain).
"""
import collections, json, math, multiprocessing as mp, os, re, sys, xml.etree.ElementTree as ET
import pyarrow as pa, pyarrow.parquet as pq, requests, shapely
from fsspec.implementations.http import HTTPFileSystem
from shapely.geometry import LineString, Point, Polygon, box, shape
from shapely.ops import linemerge, unary_union

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
S3 = "https://overturemaps-us-west-2.s3.amazonaws.com/"
NE = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/"
NEAR, FAR = .035, .22          # degrees around a place: every main street / big roads and coast
BIG = {"motorway", "trunk"}
MAIN = {"motorway", "trunk", "primary", "secondary"}
POLY = {"Polygon", "MultiPolygon"}

def keys(prefix, delim=""):
    out, tok = [], None
    while True:
        q = {"list-type": "2", "prefix": prefix, "delimiter": delim}
        if tok: q["continuation-token"] = tok
        x = ET.fromstring(requests.get(S3, params=q, timeout=60).content)
        t = lambda n: [e.text for e in x.iter("{http://s3.amazonaws.com/doc/2006-03-01/}" + n)]
        out += t("Prefix")[1:] if delim else t("Key")
        tok = (t("NextContinuationToken") or [None])[0]
        if not tok: return out

def grow(p, d): return box(p[1] - d / math.cos(math.radians(p[0])), p[0] - d, p[1] + d / math.cos(math.radians(p[0])), p[0] + d)

def read(job):
    kind, key, near, far = job
    f = pq.ParquetFile(HTTPFileSystem(client_kwargs={"trust_env": True}).open(S3 + key, block_size=2**20, cache_type="readahead"))
    m = f.metadata
    ix = {m.schema.column(i).path: i for i in range(m.num_columns)}
    cols = {"road": ["bbox", "geometry", "class"], "water": ["bbox", "geometry", "subtype"],
            "town": ["bbox", "names.primary", "population", "subtype"]}[kind]
    out = []
    for g in range(m.num_row_groups):
        st = lambda c: m.row_group(g).column(ix["bbox." + c]).statistics
        if not far.intersects(box(st("xmin").min, st("ymin").min, st("xmax").max, st("ymax").max)): continue
        for b in f.iter_batches(8192, row_groups=[g], columns=cols):
            keep = shapely.intersects(far, shapely.box(*[b["bbox"].field(c).to_numpy(zero_copy_only=False) for c in ("xmin", "ymin", "xmax", "ymax")]))
            for r in b.filter(pa.array(keep)).to_pylist():
                if kind == "town":
                    if r["subtype"] == "locality" and (r["population"] or 0) > 25000:
                        out.append((r["names"]["primary"], r["bbox"]["ymin"], r["bbox"]["xmin"], r["population"]))
                    continue
                if kind == "road" and r["class"] not in MAIN: continue
                if kind == "water" and r["subtype"] not in ("ocean", "river", "lake", "reservoir", "canal", "water"): continue
                s = shapely.from_wkb(r["geometry"])
                if kind == "water" and (s.geom_type not in POLY or s.area < 4e-6): continue
                s = s.intersection(far if kind != "road" or r["class"] in BIG else near)
                if not s.is_empty: out.append((r.get("class"), shapely.to_wkb(s)))
    return kind, out

def enc(pts, k):
    """Points as one flat list of whole-number steps, in 1/k degree."""
    o, x, y = [], 0, 0
    for a, b in pts:
        a, b = round(a * k), round(b * k)
        if o and a == x and b == y: continue
        o += [a - x, b - y]; x, y = a, b
    return o

def polys(g, tol, k, least=0):
    g = g.simplify(tol)
    return [[enc(r.coords, k) for r in [p.exterior, *p.interiors] if r.length > 4 / k]
            for p in getattr(g, "geoms", [g]) if p.geom_type == "Polygon" and p.area > least]

def lines(gs, tol, k):
    g = unary_union(gs)
    g = linemerge(g) if g.geom_type == "MultiLineString" else g
    return [enc(l.simplify(tol).coords, k) for l in getattr(g, "geoms", [g]) if isinstance(l, LineString) and l.length > tol * 2]

def michelin():
    m = json.load(open(os.path.join(ROOT, "map", "michelin.json"), encoding="utf-8"))
    many = collections.Counter(p[1] for p in m["places"])
    return [[p[2], p[3]] for p in m["places"] if many[p[1]] >= 5]

def every_dot():
    """Every place in the data files, as [lat, lng]."""
    read_json = lambda n: json.load(open(os.path.join(ROOT, "map", n), encoding="utf-8"))
    def walk(o):
        if isinstance(o, dict): return [p for v in o.values() for p in walk(v)]
        if not isinstance(o, list): return []
        if len(o) > 1 and all(isinstance(v, (int, float)) for v in o[:2]): return [o[:2]]
        return [p for v in o for p in walk(v)]
    return walk(read_json("approved.json")) + walk(read_json("lists.json")["places"]) + [[p[2], p[3]] for p in read_json("michelin.json")["places"]]

def in_water(pts):
    """The ones that world.json, the background everywhere else, draws in the sea or a lake."""
    world = json.load(open(os.path.join(ROOT, "map", "world.json"), encoding="utf-8"))
    def ring(a):
        o, x, y = [], 0, 0
        for i in range(0, len(a), 2):
            x += a[i]; y += a[i + 1]; o.append((x / 200, y / 200))
        return o
    whole = lambda g: unary_union([Polygon(ring(p[0]), [ring(h) for h in p[1:]]).buffer(0) for p in g])
    dry = whole(world["land"]).difference(whole(world["lakes"]))
    shapely.prepare(dry)
    return [p for p in pts if not dry.contains(Point(p[1], p[0]))]

def main():
    add = "--add" in sys.argv
    src = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
    pts = [p for a in re.findall(r"^  at:(\[\[.*\]\]),$", src, re.M) for p in json.loads(a)]
    pts += [a for p in json.load(open(os.path.join(ROOT, "map", "lists.json"), encoding="utf-8"))["places"] for a in p["at"]]
    pts += michelin()
    wet = in_water(pts + every_dot())
    if not add: pts += wet
    if add:
        old = json.load(open(os.path.join(ROOT, "map", "world.json"), encoding="utf-8"))
        pts, wet = ([p for p in ps if not any(b[0] <= p[1] <= b[2] and b[1] <= p[0] <= b[3] for b in old["metros"])] for ps in (pts, wet))
        # Leave out a stray address far from the rest of its city
        pts = [p for p in pts if sum(abs(p[0] - q[0]) < .15 and abs(p[1] - q[1]) < .2 for q in pts) > 3] + wet
        if not pts: return print("Every city is drawn already")
    near, far = (unary_union([grow(p, d) for p in pts]) for d in (NEAR, FAR))
    # Metro boxes: join overlapping ones into rectangles
    boxes = list(getattr(far, "geoms", [far]))
    while True:
        merged = unary_union([box(*b.bounds) for b in boxes]); nxt = list(getattr(merged, "geoms", [merged]))
        if len(nxt) == len(boxes) and all(b.equals(box(*b.bounds)) for b in nxt): boxes = nxt; break
        boxes = nxt
    far = unary_union(boxes)
    rel = keys("release/", "/")[-1]
    jobs = [(k, f, near, far) for k, d in (("road", "theme=transportation/type=segment/"), 
            ("water", "theme=base/type=water/"), ("town", "theme=divisions/type=division/")) for f in keys(rel + d)]
    assert len(jobs) > 3, "Overture layout changed"
    got = {"road": [], "water": [], "town": []}
    with mp.get_context("spawn").Pool(8) as pool:
        for i, (k, o) in enumerate(pool.imap_unordered(read, jobs), 1):
            got[k] += o
            if i % 50 == 0: print(f"{i}/{len(jobs)} files", flush=True)
    K, k0 = 10000, 200
    un = lambda k, f=lambda c: True: [shapely.from_wkb(w) for c, w in got[k] if f(c)]
    big, main_, water = un("road", BIG.__contains__), un("road", lambda c: c not in BIG), un("water")
    metros = []
    for b in boxes:
        clip = lambda gs: [x for x in (g.intersection(b) for g in gs if g.intersects(b)) if not x.is_empty]
        metros.append({"box": [round(v, 4) for v in b.bounds], "water": polys(unary_union(clip(water)), .0003, K, 8e-6),
                       "big": lines(clip(big), .0004, K), "main": lines(clip(main_), .00015, K)})
    ne = lambda n: [(f["properties"], shape(f["geometry"])) for f in requests.get(NE + n + ".geojson", timeout=120).json()["features"]]
    out = os.path.join(ROOT, "map")
    def save(name, d):
        with open(os.path.join(out, name), "w", encoding="utf-8") as f: json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
    if add:
        for i, m in enumerate(metros, len(old["metros"])): save(f"metro-{i}.json", m)
        old["metros"] += [m["box"] for m in metros]
        for n, y, x, pop in got["town"]:
            if not any(abs(t[1] - y) + abs(t[2] - x) < .08 and t[0] == n for t in old["towns"]):
                old["towns"].append([n, round(y, 3), round(x, 3), 9 if pop > 250000 else 10 if pop > 80000 else 11])
        save("world.json", old)
        return print(rel, "added", len(metros), "metros", {k: len(v) for k, v in got.items()})
    world = {"land": polys(unary_union([g for _, g in ne("ne_50m_land")]), .02, k0, .002),
             "lakes": polys(unary_union([g for p, g in ne("ne_50m_lakes") if p["scalerank"] < 3]), .02, k0),
             "borders": lines([g for _, g in ne("ne_50m_admin_0_boundary_lines_land")], .03, k0),
             "states": lines([g for p, g in ne("ne_50m_admin_1_states_provinces_lines") if p["ADM0_A3"] in ("USA", "CAN")], .02, k0)}
    # Town names: [name, lat, lng, smallest zoom that shows it]
    towns = {}
    for p, g in ne("ne_10m_populated_places_simple"):
        if p["scalerank"] <= 4: towns[p["name"]] = [p["name"], round(g.y, 3), round(g.x, 3), 3 + p["scalerank"]]
    for n, y, x, pop in got["town"]:
        if not any(abs(t[1] - y) + abs(t[2] - x) < .08 and t[0] == n for t in towns.values()):
            towns.setdefault(n, [n, round(y, 3), round(x, 3), 9 if pop > 250000 else 10 if pop > 80000 else 11])
    # world.json loads with the page; each metro-N.json loads when someone zooms in there
    os.makedirs(out, exist_ok=True)
    for f in os.listdir(out):
        if re.fullmatch(r"(metro-\d+|world)\.json", f): os.remove(os.path.join(out, f))
    for i, m in enumerate(metros): save(f"metro-{i}.json", m)
    save("world.json", {**world, "metros": [m["box"] for m in metros], "towns": list(towns.values())})
    print(rel, len(boxes), "metros", {k: len(v) for k, v in got.items()})

if __name__ == "__main__": main()
