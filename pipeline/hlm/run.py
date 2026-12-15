"""Entry point: `uv run --directory pipeline python -m hlm.run [--skip blocks,streets,osm]`.

Builds the static layers (base map, People, Wealth) into public/data/.
"""
from __future__ import annotations

import argparse
import copy
import json
import statistics

from shapely.geometry import mapping

from . import base, chronicle, coast, green, heat, names, osm, people, realms, wealth, water, wildlife, work
from .common import OUT, TODAY, Manifest, Provenance, round_coords, write_json


def quantile_breaks(values, n):
    v = sorted(x for x in values if x is not None)
    if not v:
        return []
    qs = statistics.quantiles(v, n=n, method="inclusive")
    nice = []
    for q in qs:
        mag = 10 ** max(len(str(int(q))) - 2, 0)
        b = round(q / mag) * mag
        if not nice or b > nice[-1]:
            nice.append(b)
    return nice


CARRY = {"wildlife": (("wildlife",), lambda k: k.startswith("w_")),
         "heat": (("heat",), lambda k: k == "lst"),
         "weather": (("weather",), lambda k: False),
         "green": (("green",), lambda k: k in ("ndvi", "p_green", "ndvi_ago", "p_tree")),
         "work": (("work",), lambda k: k.startswith("j_")),
         "water": (("water",), lambda k: k in ("a_n", "a_vol")),
         "names": ((), lambda k: k == "col")}  # colonias.json itself is simply left in place

# What each data step owns in manifest.json: (layers, sources). Used to stamp the day the data was
# retrieved and, when a source is down, to keep last good numbers with that day shown in the UI.
OWNS = {"wildlife": (("wildlife",), ("inaturalist",)),
        "heat": (("heat",), ("landsat_lst",)),
        "weather": ((), ("nasa_power",)),
        "green": (("green",), ("sentinel2_ndvi", "esa_worldcover")),
        "work": (("work",), ("inegi_denue",)),
        "water": (("water",), ("conagua_repda", "smn_sequia")),
        "water_rights": ((), ("conagua_repda",)),
        "water_drought": ((), ("smn_sequia",)),
        "landmarks": (("landmarks",), ()),
        "water_parks": (("water_parks",), ())}


def _previous():
    """Last run's stats.json and per-AGEB properties (empty on a first run)."""
    if not (OUT / "stats.json").exists() or not (OUT / "agebs.geojson").exists():
        return {}, {}
    old_stats = json.loads((OUT / "stats.json").read_text(encoding="utf-8"))
    old = {f["properties"]["cvegeo"]: f["properties"]
           for f in json.loads((OUT / "agebs.geojson").read_text(encoding="utf-8"))["features"]}
    return old_stats, old


def _carry_over(agebs, steps, prev, why="skipped"):
    """Copy per-AGEB fields and stats sections of `steps` from the previous output.

    Returns the stats sections that were actually there to keep."""
    old_stats, old = prev
    out = {}
    for step in [s for s in CARRY if s in steps]:
        sections, want = CARRY[step]
        for sec in sections:
            if old_stats.get(sec):
                out[sec] = old_stats[sec]
        if sections and not any(old_stats.get(sec) for sec in sections):
            continue  # nothing measured before either: the mode stays "sin datos"
        for a in agebs:
            a.update({k: v for k, v in old.get(a["cvegeo"], {}).items() if want(k)})
        print(f"  (kept previous {step} numbers: {why})")
    return out


def _stamp(m, step):
    """This run got fresh data for `step`: record the day on its layers and sources."""
    layers, sources = OWNS[step]
    for name in layers:
        if m.layers.get(name, {}).get("status") in ("ok", "partial"):
            m.layers[name].pop("kept", None)
            m.layers[name]["retrieved"] = TODAY
    for sid in sources:
        if m.sources.get(sid, {}).get("status") in ("ok", "partial"):
            m.sources[sid].pop("kept", None)
            m.sources[sid]["retrieved"] = TODAY


def _keep(m, old, step):
    """`step`'s source failed this run and its last good numbers were kept: restore last run's
    manifest entries, flagged `kept`, with the day those numbers were retrieved."""
    since = old.get("generated", "")[:10]  # manifests written before `retrieved` existed
    layers, sources = OWNS[step]
    for name in layers:
        prev = old.get("layers", {}).get(name)
        if prev and prev.get("status") in ("ok", "partial"):
            reason = m.layers.get(name, {}).get("reason") or "la fuente no respondió"
            m.layers[name] = {**prev, "kept": True, "retrieved": prev.get("retrieved") or since, "reason": reason}
    for sid in sources:
        prev = old.get("sources", {}).get(sid)
        if prev and prev.get("status") in ("ok", "partial"):
            reason = m.sources.get(sid, {}).get("notes") or "la fuente no respondió"
            m.sources[sid] = {**prev, "kept": True, "retrieved": prev.get("retrieved") or since,
                              "kept_reason": reason}


def _same_composite(old) -> bool:
    """The previous output holds a Calor composite of the same summers this run would build."""
    src, lay = old.get("sources", {}).get("landsat_lst", {}), old.get("layers", {}).get("heat", {})
    return (src.get("status") == "ok" and lay.get("status") in ("ok", "partial")
            and src.get("vintage") == f"jun–ago {heat.SUMMERS[0]}–{heat.SUMMERS[-1]}")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip", default="", help="comma list: blocks,streets,osm,wildlife,heat,green,work,water,names")
    args = ap.parse_args(argv)
    skip = set(filter(None, args.skip.split(",")))

    if "heat" in skip:
        skip.add("weather")

    m = Manifest()
    old = {}
    if (OUT / "manifest.json").exists():  # keep provenance of layers this run does not rebuild
        old = json.loads((OUT / "manifest.json").read_text(encoding="utf-8"))
        m.sources.update(copy.deepcopy(old.get("sources", {})))
        m.layers.update(copy.deepcopy(old.get("layers", {})))
    prev = _previous()

    print("• base geometry")
    agebs = base.load_agebs(m)
    print("• people (census 2020)")
    census, block_pop, totals = people.load_census(m)
    print("• wealth (CONAPO / CONEVAL)")
    imu = wealth.load_imu(m)
    grs = wealth.load_grs(m)
    print("• sea (Natural Earth)")
    coast.build_sea(m)
    if "osm" not in skip:
        print("• OpenStreetMap")
        places = osm.build_osm(m)
        for name in ("landmarks", "water_parks"):  # their files are only rewritten on success
            if m.layers.get(name, {}).get("status") == "unavailable":
                _keep(m, old, name)
            else:
                _stamp(m, name)
    else:
        places = osm.cached_places()

    for a in agebs:
        c = census.get(a["cvegeo"])
        a["in_census"] = c is not None
        a.update({k: v for k, v in (c or {}).items() if k != "loc_name"})
        a.update(people.derive(c or {}, a["area_km2"]))
        a.update(imu.get(a["cvegeo"], {"imu_grade": None, "imu": None, "imu_n": None}))
        a.update(grs.get(a["cvegeo"], {"grs_grade": None}))
    people.check_ratios(agebs)

    wild = {}
    if "wildlife" not in skip:
        print("• wildlife (iNaturalist)")
        wild = wildlife.build_wildlife(m, agebs)

    lst, weather = {}, {}
    if "heat" not in skip:
        print("• heat (Landsat + NASA POWER)")
        lst = heat.build_heat(m, agebs)
        weather = heat.build_weather(m)

    veg = {}
    if "green" not in skip:
        print("• green (Sentinel-2 + WorldCover)")
        veg = green.build_green(m, agebs)

    jobs = {}
    if "work" not in skip:
        print("• work (INEGI DENUE)")
        jobs = work.build_work(m, agebs)

    wat = {}
    if "water" not in skip:
        print("• water (CONAGUA REPDA + Monitor de Sequía)")
        wat = water.build_water(m, agebs)

    if "names" not in skip:
        print("• colonias (INEGI DENUE + catálogo de asentamientos)")
        names.build_names(m, agebs)

    # A skipped data step keeps last run's numbers instead of blanking its map mode, and so does a
    # step whose source failed this run: the UI then shows the day those numbers were retrieved.
    fresh = (wild, lst, weather, veg, jobs, wat)  # La Gaceta only reports what this run actually measured
    results = {"wildlife": wild, "heat": lst, "weather": weather, "green": veg, "work": jobs, "water": wat}
    failed = {k for k, v in results.items() if k not in skip and not v}
    if "heat" in failed and _same_composite(old):
        # Calor is a fixed summer composite: Planetary Computer refusing a token only means it can't be rebuilt,
        # and the last one is still the current one. Keep it as it was, not as "the source didn't answer".
        failed.discard("heat")
        skip.add("heat")
        m.layers["heat"] = {k: v for k, v in old["layers"]["heat"].items() if k not in ("kept", "reason")}
        m.sources["landsat_lst"] = {k: v for k, v in old["sources"]["landsat_lst"].items()
                                    if k not in ("kept", "kept_reason")}
        print("  (Calor: same summers as the last composite; reusing it)")
    for k in results:
        if k not in skip and k not in failed:
            _stamp(m, k)
    carried = _carry_over(agebs, skip, prev)
    rescued = _carry_over(agebs, failed, prev, why="source failed this run")
    for k in failed:
        if rescued.get(k):
            _keep(m, old, k)
    carried.update(rescued)
    wild = wild or carried.get("wildlife", {})
    lst = lst or carried.get("heat", {})
    weather = weather or carried.get("weather", {})
    veg = veg or carried.get("green", {})
    jobs = jobs or carried.get("work", {})
    wat = wat or carried.get("water", {})

    # Agua has two independent sources: keep the half that failed.
    old_wat = prev[0].get("water") or {}
    if "water" not in skip and "water" not in failed:
        if not wat.get("rights") and old_wat.get("rights"):
            wat["rights"] = old_wat["rights"]
            _carry_over(agebs, {"water"}, prev, why="REPDA failed this run")
            _keep(m, old, "water_rights")
        if not wat.get("drought") and old_wat.get("drought"):
            wat["drought"] = old_wat["drought"]
            _keep(m, old, "water_drought")
        if wat.get("rights") and wat.get("drought"):
            m.layers["water"].update(status="ok", sources=["conagua_repda", "smn_sequia", "inegi_censo2020"])

    print("• realms")
    loc_names = {k: v["name"] for k, v in totals.items() if k != "municipio" and "name" in v}
    rs = realms.build_realms(agebs, loc_names, places)
    m.add(Provenance(id="hlm_realms", name="Territorios (agrupación visual)", url="pipeline/hlm/realms.py",
                     license="CC-BY 4.0 (derived)", publisher="Hermosillo: The Living Map", vintage="derived",
                     modeled=True, notes="k-means of population-weighted AGEB centroids; not an official district."))
    realm_by_id = {r["id"]: r for r in rs}

    feats = []
    skipkeys = {"geom"}
    for a in agebs:
        props = {k: v for k, v in a.items() if k not in skipkeys}
        props["area_km2"] = round(a["area_km2"], 4)
        props["color"] = realm_by_id[a["realm"]]["color"]
        feats.append({"type": "Feature", "id": int(a["cvegeo"][5:9] + "".join(
            str(ord(ch) - 55) if ch.isalpha() else ch for ch in a["cvegeo"][9:])),
            "geometry": round_coords(mapping(a["geom"].simplify(0.00001, preserve_topology=True)), 6),
            "properties": props})
    write_json(OUT / "agebs.geojson", {"type": "FeatureCollection", "features": feats})

    rfeats = []
    for r in rs:
        props = {k: v for k, v in r.items() if k not in ("geom",)}
        props["area_km2"] = round(r["area_km2"], 2)
        props["dens"] = round(r["pop"] / r["area_km2"]) if r["area_km2"] else None
        members = [a for a in agebs if a["realm"] == r["id"]]
        graded = [(a["imu_grade"], a.get("pop") or 0) for a in members if a.get("imu_grade")]
        wsum = sum(p for _, p in graded)
        props["imu_grade_avg"] = round(sum(g * p for g, p in graded) / wsum, 2) if wsum else None
        rfeats.append({"type": "Feature", "geometry": round_coords(mapping(r["geom"]), 5), "properties": props})
    write_json(OUT / "realms.geojson", {"type": "FeatureCollection", "features": rfeats})

    have_imu = any(a["imu_grade"] for a in agebs)
    have_grs = any(a["grs_grade"] for a in agebs)
    m.layer("realm", "ok", ["inegi_mg_ageb", "hlm_realms", "osm"])
    m.layer("people", "ok", ["inegi_censo2020", "inegi_mg_ageb"])
    m.layer("wealth", "ok" if (have_imu or have_grs) else "unavailable",
            [s for s, ok in (("conapo_imu2020", have_imu), ("coneval_grs2020", have_grs)) if ok]
            or ["conapo_imu2020", "coneval_grs2020"],
            primary="imu" if have_imu else "grs" if have_grs else None)
    for mode in ("heat", "green", "wildlife", "work", "water", "names"):
        m.layers.setdefault(mode, {"status": "not_built", "sources": []})

    city = totals.get("0001", {})
    stats = {
        "municipio": {"pop": totals["municipio"]["pop"], "homes": totals["municipio"]["homes"]},
        "city": {"name": city.get("name"), "pop": city.get("pop"),
                 "area_km2": round(sum(a["area_km2"] for a in agebs if a["loc"] == "0001"), 1)},
        "localities": {k: {"name": v.get("name"), "pop": v.get("pop")} for k, v in totals.items() if k != "municipio"},
        "n_ageb": len(agebs), "n_ageb_without_census": sum(not a["in_census"] for a in agebs),
        "breaks": {
            "dens": quantile_breaks([a["dens"] for a in agebs if a.get("pop")], 7),
            "w_n": quantile_breaks([a["w_n"] for a in agebs if a.get("w_n")], 6),
            "lst": [round(x, 1) for x in statistics.quantiles([a["lst"] for a in agebs if a.get("lst") is not None], n=7)]
            if any(a.get("lst") is not None for a in agebs) else [],
            "ndvi": [round(x, 3) for x in statistics.quantiles([a["ndvi"] for a in agebs if a.get("ndvi") is not None], n=6)]
            if any(a.get("ndvi") is not None for a in agebs) else [],
            "j_dens": quantile_breaks([a["j_dens"] for a in agebs if a.get("j_dens")], 6),
            "p_tinaco": [round(x, 1) for x in statistics.quantiles([a["p_tinaco"] for a in agebs if a.get("p_tinaco") is not None], n=6)],
        },
        "work": jobs or None,
        "water": wat or None,
        "heat": lst or None,
        "green": veg or None,
        "weather": weather or None,
        "wildlife": wild or None,
        "ranges": {k: [min(vals), max(vals), round(statistics.median(vals), 1)] for k in
                   ("dens", "school", "p_inet", "p_car", "p_young", "p_old", "occ", "p_water", "p_tinaco", "p_cister")
                   if (vals := [a[k] for a in agebs if a.get(k) is not None])},
    }
    write_json(OUT / "stats.json", stats, compact=False)

    if "streets" not in skip:
        print("• streets")
        base.build_streets(m)
    if "blocks" not in skip:
        print("• blocks")
        base.build_blocks(m, block_pop)

    f_wild, f_lst, f_weather, f_veg, f_jobs, f_wat = fresh
    chronicle.update(f_wild, f_lst, f_weather, agebs, rs, f_veg, f_jobs, f_wat)
    write_json(OUT / "manifest.json", {"generated": m.generated, "sources": m.sources, "layers": m.layers},
               compact=False)
    print("done.")


if __name__ == "__main__":
    main()
