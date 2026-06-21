"""
Settlement Reach Coverage Analysis — Web App v2 (port 5001)
Upgrades over v1:
  - Coverage categories: Fully / Partially / Poorly Covered / Not Visited
  - time_spent_min now equals track count (1 track = 1 min)
  - Admin boundary GeoJSON (state / LGA / ward) dissolved from Voronoi
  - Hierarchical filter tree (state → LGA → ward)
  - Admin-level coverage summary (state / LGA / ward aggregations)
  - /api/boundaries, /api/filter_tree, /api/admin_summary endpoints
  - eTally accepts CSV or Excel
"""

import os, re, uuid, shutil, warnings, traceback, threading, time, json
from pathlib import Path

from flask import Flask, render_template, request, jsonify, send_file, Response
import pandas as pd
import geopandas as gpd
import numpy as np
import fiona
from rapidfuzz import process, fuzz

warnings.filterwarnings("ignore")

app = Flask(__name__)
app.secret_key = os.urandom(24)

UPLOAD_FOLDER = Path("uploads")
UPLOAD_FOLDER.mkdir(exist_ok=True)

JOBS      = {}
JOBS_LOCK = threading.Lock()


# ─────────────────────────────────────────────────────────────────────────────
# SHARED HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def coverage_cat(cov):
    """Classify settlement coverage % into 4 named categories."""
    cov = float(cov) if cov is not None else 0
    if cov >= 75: return "Fully Covered"
    if cov >= 45: return "Partially Covered"
    if cov >  0:  return "Poorly Covered"
    return "Not Visited"

CAT_COLOR = {
    "Fully Covered":     "#15803d",
    "Partially Covered": "#f59e0b",
    "Poorly Covered":    "#ef4444",
    "Not Visited":       "#94a3b8",
}


# ─────────────────────────────────────────────────────────────────────────────
# PEEK endpoints
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/peek/csv", methods=["POST"])
def peek_csv():
    f = request.files.get("file")
    if not f: return jsonify({"error": "No file"}), 400
    try:
        df = pd.read_csv(f, nrows=0, encoding="latin1", on_bad_lines="skip")
        return jsonify({"columns": df.columns.tolist()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/peek/etally", methods=["POST"])
def peek_etally():
    f = request.files.get("file")
    if not f: return jsonify({"error": "No file"}), 400
    fn = f.filename.lower()
    tmp_ext = ".xlsx" if fn.endswith((".xlsx", ".xls")) else ".csv"
    tmp = UPLOAD_FOLDER / f"peek_{uuid.uuid4()}{tmp_ext}"
    try:
        f.save(str(tmp))
        df = pd.read_excel(str(tmp), nrows=0) if tmp_ext == ".xlsx" \
             else pd.read_csv(str(tmp), nrows=0, encoding="latin1", on_bad_lines="skip")
        return jsonify({"columns": df.columns.tolist(), "format": tmp_ext})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        tmp.unlink(missing_ok=True)


@app.route("/peek/sqlite", methods=["POST"])
def peek_sqlite():
    f = request.files.get("file")
    if not f: return jsonify({"error": "No file"}), 400
    tmp = UPLOAD_FOLDER / f"peek_{uuid.uuid4()}.sqlite"
    try:
        f.save(str(tmp))
        layers = fiona.listlayers(str(tmp))
        if not layers: return jsonify({"error": "No layers found"}), 422
        gdf = gpd.read_file(str(tmp), layer=layers[0], rows=1, encoding="utf-8")
        cols = [c for c in gdf.columns if c != "geometry"]
        return jsonify({"columns": cols, "layer": layers[0]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        tmp.unlink(missing_ok=True)


@app.route("/peek/track_sample", methods=["POST"])
def peek_track_sample():
    f = request.files.get("file")
    if not f: return jsonify({"error": "No file"}), 400
    try:
        df = pd.read_csv(f, nrows=0, encoding="latin1", on_bad_lines="skip")
        return jsonify({"columns": df.columns.tolist()})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ─────────────────────────────────────────────────────────────────────────────
# MAIN ROUTES
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/run", methods=["POST"])
def run():
    try:
        baseline_f  = request.files.get("baseline_file")
        voronoi_f   = request.files.get("voronoi_file")
        grid_f      = request.files.get("grid_file")
        etally_f    = request.files.get("etally_file")
        mst_f       = request.files.get("mst_file")
        track_files = request.files.getlist("track_files")

        # Optional pre-built admin boundary files (skip Voronoi dissolve if provided)
        state_bnd_f = request.files.get("state_boundary_file")
        lga_bnd_f   = request.files.get("lga_boundary_file")
        ward_bnd_f  = request.files.get("ward_boundary_file")

        missing = [n for n, f in [("Baseline CSV", baseline_f), ("Voronoi SQLite", voronoi_f),
                                   ("Grid SQLite", grid_f), ("eTally", etally_f), ("MST CSV", mst_f)]
                   if not f]
        if not track_files: missing.append("GTS Tracks")
        if missing: return jsonify({"error": f"Missing: {', '.join(missing)}"}), 400

        col_maps = {k: v.strip() for k, v in request.form.items()}
        settings = {
            "crs_metric":   request.form.get("crs_metric",   "EPSG:32631").strip(),
            "speed_max":    float(request.form.get("speed_max",    "1")),
            "buffer_m":     float(request.form.get("buffer_m",     "50")),
            "fuzzy_cutoff": float(request.form.get("fuzzy_cutoff", "98")),
        }

        job_id      = str(uuid.uuid4())
        session_dir = UPLOAD_FOLDER / job_id
        session_dir.mkdir(parents=True, exist_ok=True)
        tracks_dir  = session_dir / "tracks"; tracks_dir.mkdir(exist_ok=True)

        paths = {}
        for key, f in [("baseline",baseline_f),("voronoi",voronoi_f),("grid",grid_f),("mst",mst_f)]:
            dest = session_dir / Path(f.filename).name
            f.save(str(dest)); paths[key] = str(dest)

        etally_ext = Path(etally_f.filename).suffix.lower()
        etally_dest = session_dir / f"etally{etally_ext}"
        etally_f.save(str(etally_dest))
        paths["etally"] = str(etally_dest); paths["etally_ext"] = etally_ext

        for tf in track_files:
            if tf.filename.endswith(".csv"):
                tf.save(str(tracks_dir / Path(tf.filename).name))
        paths["tracks_dir"] = str(tracks_dir)

        # Save optional admin boundary files
        for bnd_key, bnd_file in [("state_boundary", state_bnd_f),
                                   ("lga_boundary",   lga_bnd_f),
                                   ("ward_boundary",  ward_bnd_f)]:
            if bnd_file:
                dest = session_dir / f"{bnd_key}.sqlite"
                bnd_file.save(str(dest))
                paths[bnd_key] = str(dest)

        with JOBS_LOCK:
            JOBS[job_id] = {
                "status":"running","pct":0,"step_num":0,"step":"Initialising…",
                "log":[],"result":None,"error":None,"started":time.time(),
            }

        threading.Thread(target=_run_analysis, args=(job_id,paths,col_maps,settings),
                         daemon=True).start()
        return jsonify({"job_id": job_id})

    except Exception as e:
        return jsonify({"error": traceback.format_exc()}), 500


@app.route("/status/<job_id>")
def status(job_id):
    with JOBS_LOCK: job = JOBS.get(job_id)
    if not job: return jsonify({"error":"Job not found"}), 404
    return jsonify({
        "status":   job["status"],  "pct":      job["pct"],
        "step_num": job["step_num"],"step":     job["step"],
        "log":      job["log"][-80:],
        "elapsed":  int(time.time()-job["started"]),
        "result":   job["result"],  "error":    job["error"],
    })


@app.route("/download/<job_id>")
def download(job_id):
    if ".." in job_id or "/" in job_id: return "Invalid", 400
    out = UPLOAD_FOLDER / job_id / "reach_output.csv"
    if not out.exists(): return "Not found", 404
    return send_file(str(out), as_attachment=True, download_name="Reach_Coverage_Analysis.csv")


@app.route("/cleanup/<job_id>", methods=["DELETE"])
def cleanup(job_id):
    if ".." in job_id or "/" in job_id: return "Invalid", 400
    d = UPLOAD_FOLDER / job_id
    if d.exists(): shutil.rmtree(d, ignore_errors=True)
    with JOBS_LOCK: JOBS.pop(job_id, None)
    return "", 204


# ─────────────────────────────────────────────────────────────────────────────
# MAP / BOUNDARY / SUMMARY  API
# ─────────────────────────────────────────────────────────────────────────────

def _load_map_pts(job_id):
    p = UPLOAD_FOLDER / job_id / "map_data.json"
    if not p.exists(): return None
    with open(str(p)) as f: return json.load(f)


@app.route("/api/mapdata/<job_id>")
def map_data(job_id):
    if ".." in job_id or "/" in job_id: return "Invalid", 400
    pts = _load_map_pts(job_id)
    if pts is None: return jsonify({"error":"Map data not ready"}), 404

    st  = request.args.get("status","")
    lga = request.args.get("lga","")
    state = request.args.get("state","")
    ward  = request.args.get("ward","")
    by  = request.args.get("reached_by","")
    cat = request.args.get("cat","")
    limit = int(request.args.get("limit","60000"))

    if st:    pts = [p for p in pts if p["st"]==st]
    if lga:   pts = [p for p in pts if p["lga"]==lga]
    if state: pts = [p for p in pts if p["state"]==state]
    if ward:  pts = [p for p in pts if p["ward"]==ward]
    if by:    pts = [p for p in pts if by in p["by"]]
    if cat:   pts = [p for p in pts if p.get("cat","")==cat]
    pts = pts[:limit]

    features = [{"type":"Feature",
                 "geometry":{"type":"Point","coordinates":[p["lon"],p["lat"]]},
                 "properties":{
                     "name":p["name"],"ward":p["ward"],"lga":p["lga"],
                     "state":p["state"],"status":p["st"],"cov":p["cov"],
                     "cat":p.get("cat",""),"by":p["by"],
                     "time":p.get("time",p["trk"]),"trk":p["trk"],
                     "grids":p["grids"],"vgrids":p["vgrids"],
                 }} for p in pts]

    return Response(
        json.dumps({"type":"FeatureCollection","features":features,
                    "total_returned":len(features)}),
        mimetype="application/json")


@app.route("/api/boundaries/<job_id>")
def boundaries(job_id):
    """Serve admin boundary GeoJSON (state / lga / ward)."""
    if ".." in job_id or "/" in job_id: return "Invalid", 400
    level = request.args.get("level","lga")
    fname = {"state":"state_boundaries.geojson",
             "lga":"lga_boundaries.geojson",
             "ward":"ward_boundaries.geojson"}.get(level,"lga_boundaries.geojson")
    p = UPLOAD_FOLDER / job_id / fname
    if not p.exists(): return jsonify({"error":f"{level} boundaries not ready"}), 404
    # Optional filter for ward-level to avoid loading all wards
    state_f = request.args.get("state","")
    lga_f   = request.args.get("lga","")
    if not state_f and not lga_f:
        with open(str(p)) as f: return Response(f.read(), mimetype="application/json")
    # Filtered response
    with open(str(p)) as f: gj = json.load(f)
    feats = gj.get("features",[])
    if state_f: feats = [ft for ft in feats if ft["properties"].get("state_name","")==state_f]
    if lga_f:   feats = [ft for ft in feats if ft["properties"].get("lga_name","")  ==lga_f]
    gj["features"] = feats
    return Response(json.dumps(gj), mimetype="application/json")


@app.route("/api/filter_tree/<job_id>")
def filter_tree(job_id):
    """Return hierarchical state→LGA→ward filter options."""
    if ".." in job_id or "/" in job_id: return "Invalid", 400
    p = UPLOAD_FOLDER / job_id / "filter_tree.json"
    if not p.exists(): return jsonify({}), 404
    with open(str(p)) as f: return Response(f.read(), mimetype="application/json")


@app.route("/api/admin_summary/<job_id>")
def admin_summary(job_id):
    """Return aggregated coverage stats at state/lga/ward level."""
    if ".." in job_id or "/" in job_id: return "Invalid", 400
    p = UPLOAD_FOLDER / job_id / "admin_summary.json"
    if not p.exists(): return jsonify({"error":"Not ready"}), 404

    level  = request.args.get("level","state")
    state_f = request.args.get("state","")
    lga_f   = request.args.get("lga","")

    with open(str(p)) as f: data = json.load(f)
    rows = data.get(level, [])

    if state_f: rows = [r for r in rows if r.get("state_name","")==state_f]
    if lga_f:   rows = [r for r in rows if r.get("lga_name","")  ==lga_f]

    return Response(json.dumps(rows), mimetype="application/json")


@app.route("/api/lgas/<job_id>")
def lga_list(job_id):
    if ".." in job_id or "/" in job_id: return "Invalid", 400
    pts = _load_map_pts(job_id)
    if pts is None: return jsonify([])
    state_f = request.args.get("state","")
    if state_f: pts = [p for p in pts if p["state"]==state_f]
    return jsonify(sorted(set(p["lga"] for p in pts if p.get("lga"))))


@app.route("/api/wards/<job_id>")
def ward_list(job_id):
    if ".." in job_id or "/" in job_id: return "Invalid", 400
    pts = _load_map_pts(job_id)
    if pts is None: return jsonify([])
    lga_f   = request.args.get("lga","")
    state_f = request.args.get("state","")
    if state_f: pts = [p for p in pts if p["state"]==state_f]
    if lga_f:   pts = [p for p in pts if p["lga"]==lga_f]
    return jsonify(sorted(set(p["ward"] for p in pts if p.get("ward"))))


# ─────────────────────────────────────────────────────────────────────────────
# VORONOI SETTLEMENTS  +  GRID CELLS  API
# ─────────────────────────────────────────────────────────────────────────────

def _load_job_paths(job_id):
    p = UPLOAD_FOLDER / job_id / "job_paths.json"
    if not p.exists(): return {}
    with open(str(p)) as f: return json.load(f)


def _load_settlement_stats(job_id):
    p = UPLOAD_FOLDER / job_id / "settlement_stats.json"
    if not p.exists(): return {}
    with open(str(p)) as f: return json.load(f)


@app.route("/api/voronoi_settlements/<job_id>")
def voronoi_settlements(job_id):
    """
    Return Voronoi settlement polygons coloured by coverage category.
    Always filtered to a specific ward (or LGA) to keep response size manageable.
    """
    if ".." in job_id or "/" in job_id: return "Invalid", 400

    state_f = request.args.get("state", "")
    lga_f   = request.args.get("lga",   "")
    ward_f  = request.args.get("ward",  "")
    limit   = int(request.args.get("limit", "3000"))

    jp    = _load_job_paths(job_id)
    stats = _load_settlement_stats(job_id)   # sid (str) → {cov,cat,name,ward,lga,state,...}

    if not jp.get("voronoi"):
        return jsonify({"error": "Voronoi path not saved — re-run the analysis"}), 404
    if not stats:
        return jsonify({"error": "Settlement stats not ready"}), 404

    try:
        # Filter stats to target admin unit first so we only read what we need
        target_sids = {
            sid for sid, s in stats.items()
            if (not state_f or s.get("state") == state_f)
            and (not lga_f   or s.get("lga")   == lga_f)
            and (not ward_f  or s.get("ward")   == ward_f)
        }
        if not target_sids:
            return Response(json.dumps({"type":"FeatureCollection","features":[]}),
                            mimetype="application/json")

        # Read Voronoi SQLite — only needed rows
        try:
            gdf = gpd.read_file(jp["voronoi"], encoding="utf-8").to_crs("EPSG:4326")
        except Exception:
            gdf = gpd.read_file(jp["voronoi"], encoding="latin1").to_crs("EPSG:4326")

        gdf = gdf.reset_index(drop=True)
        gdf["settlement_id"] = gdf.index        # mirrors analysis STEP 2 logic
        gdf = gdf[gdf["settlement_id"].astype(str).isin(target_sids)].head(limit)

        if gdf.empty:
            return Response(json.dumps({"type":"FeatureCollection","features":[]}),
                            mimetype="application/json")

        # Simplify for performance
        gdf["geometry"] = gdf.geometry.simplify(0.0002, preserve_topology=True)

        features = []
        for _, row in gdf.iterrows():
            sid  = str(row["settlement_id"])
            s    = stats.get(sid, {})
            if row.geometry is None or row.geometry.is_empty: continue
            features.append({
                "type": "Feature",
                "geometry": row.geometry.__geo_interface__,
                "properties": {
                    "sid":    sid,
                    "name":   s.get("name",  ""),
                    "ward":   s.get("ward",  ""),
                    "lga":    s.get("lga",   ""),
                    "state":  s.get("state", ""),
                    "cov":    s.get("cov",   0),
                    "cat":    s.get("cat",   "Not Visited"),
                    "grids":  s.get("grids", 0),
                    "vgrids": s.get("vgrids",0),
                    "time":   s.get("time",  0),
                    "by":     s.get("by",    "None"),
                    "status": s.get("status","Not Visited"),
                },
            })
        return Response(
            json.dumps({"type":"FeatureCollection","features":features,
                        "total_returned": len(features)}),
            mimetype="application/json")

    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/grid_cells/<job_id>")
def grid_cells(job_id):
    """
    Return individual grid cells for a ward (or LGA/state) coloured green (visited)
    or red (not visited).  Reads the Grid SQLite on-demand to keep storage small.
    """
    if ".." in job_id or "/" in job_id: return "Invalid", 400

    state_f = request.args.get("state", "")
    lga_f   = request.args.get("lga",   "")
    ward_f  = request.args.get("ward",  "")
    limit   = int(request.args.get("limit", "5000"))

    if not ward_f and not lga_f:
        return jsonify({"error": "Please filter to at least an LGA before loading grid cells"}), 400

    jp    = _load_job_paths(job_id)
    stats = _load_settlement_stats(job_id)

    if not jp.get("grid"):
        return jsonify({"error": "Grid path not saved — re-run the analysis"}), 404

    visited_file = UPLOAD_FOLDER / job_id / "visited_grid_ids.json"
    if not visited_file.exists():
        return jsonify({"error": "Visited grid IDs not saved — re-run the analysis"}), 404

    with open(str(visited_file)) as f:
        visited_ids = set(json.load(f))    # set of int grid IDs

    try:
        # Find settlement_ids for the target admin unit
        target_sids_int = {
            int(sid) for sid, s in stats.items()
            if (not state_f or s.get("state") == state_f)
            and (not lga_f   or s.get("lga")   == lga_f)
            and (not ward_f  or s.get("ward")   == ward_f)
        }
        if not target_sids_int:
            return Response(json.dumps({"type":"FeatureCollection","features":[]}),
                            mimetype="application/json")

        # Read Grid SQLite
        try:
            gdf_g = gpd.read_file(jp["grid"], encoding="utf-8").to_crs("EPSG:4326")
        except Exception:
            gdf_g = gpd.read_file(jp["grid"], encoding="latin1").to_crs("EPSG:4326")

        gdf_g = gdf_g.reset_index(drop=True)
        gdf_g["grid_id"] = gdf_g.index

        # Load grid→settlement mapping saved during analysis
        gmap_file = UPLOAD_FOLDER / job_id / "grid_settlement_map.json"
        if gmap_file.exists():
            with open(str(gmap_file)) as f:
                gmap = json.load(f)   # {grid_id_str: settlement_id_str}
            target_grid_ids = [
                int(gid) for gid, sid in gmap.items()
                if int(sid) in target_sids_int
            ]
            gdf_g = gdf_g[gdf_g["grid_id"].isin(target_grid_ids)].head(limit)
        else:
            # Fallback: spatial approach not available without mapping
            return jsonify({"error": "grid_settlement_map.json not found — re-run analysis"}), 404

        gdf_g["geometry"] = gdf_g.geometry.simplify(0.00005, preserve_topology=True)

        features = []
        for _, row in gdf_g.iterrows():
            if row.geometry is None or row.geometry.is_empty: continue
            is_vis = int(row["grid_id"]) in visited_ids
            features.append({
                "type": "Feature",
                "geometry": row.geometry.__geo_interface__,
                "properties": {
                    "grid_id":  int(row["grid_id"]),
                    "visited":  is_vis,
                    "color":    "#16a34a" if is_vis else "#dc2626",   # green / red
                    "opacity":  0.75 if is_vis else 0.55,
                },
            })

        return Response(
            json.dumps({"type":"FeatureCollection","features":features,
                        "total_returned": len(features)}),
            mimetype="application/json")

    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ─────────────────────────────────────────────────────────────────────────────
# ANALYSIS  (background thread)
# ─────────────────────────────────────────────────────────────────────────────

def _run_analysis(job_id, paths, col_maps, settings):

    def _log(msg):
        with JOBS_LOCK: JOBS[job_id]["log"].append(msg)

    def _prog(pct, step_num, step):
        with JOBS_LOCK:
            j = JOBS[job_id]
            j["pct"]=pct; j["step_num"]=step_num; j["step"]=step

    def _clean_cols(df):
        df.columns = (df.columns.str.strip().str.lower()
                      .str.replace("﻿","").str.replace(" ","_").str.replace("-","_"))
        return df

    def _clean_text(x):
        x = str(x).lower().strip()
        x = re.sub(r"[^a-z0-9 ]","",x)
        x = x.replace("ward","").replace("lga","").replace("state","")
        return x.replace(" ","")

    def _build_key(df):
        return (df["state_name"].map(_clean_text)+"_"+df["lga_name"].map(_clean_text)+
                "_"+df["ward_name"].map(_clean_text)+"_"+df["settlement_name"].map(_clean_text))

    def _build_block(df):
        return df["lga_name"].map(_clean_text)+"_"+df["ward_name"].map(_clean_text)

    def _rename(df, mapping):
        return df.rename(columns={v:k for k,v in mapping.items() if v and v in df.columns})

    CRS  = settings["crs_metric"]
    SPD  = settings["speed_max"]
    BUF  = settings["buffer_m"]
    FUZZ = settings["fuzzy_cutoff"]

    try:
        # ── STEP 1  Baseline ────────────────────────────────────────────────
        _prog(2,1,"Loading baseline…")
        _log("="*60); _log("STEP 1 — Baseline")

        df_base = _clean_cols(pd.read_csv(paths["baseline"],encoding="latin1",
                                           on_bad_lines="skip",low_memory=False))
        bm = {"state_name":col_maps.get("b_state","state_name"),
              "lga_name":  col_maps.get("b_lga",  "lga_name"),
              "ward_name": col_maps.get("b_ward",  "ward_name"),
              "settlement_name":col_maps.get("b_settlement","settlement_name"),
              "latitude":  col_maps.get("b_lat","latitude"),
              "longitude": col_maps.get("b_lon","longitude")}
        df_base = _rename(df_base, bm)

        BASELINE_COUNT = len(df_base)
        df_base["_bid"] = range(len(df_base))
        df_base = df_base.drop_duplicates(
            subset=["state_name","lga_name","ward_name","settlement_name","latitude","longitude"],
            keep="first")
        DEDUP_COUNT = len(df_base)
        _log(f"Rows: {BASELINE_COUNT:,} → dedup: {DEDUP_COUNT:,}")

        df_base[["latitude","longitude"]] = df_base[["latitude","longitude"]].apply(
            pd.to_numeric, errors="coerce")
        gdf_base = gpd.GeoDataFrame(df_base,
            geometry=gpd.points_from_xy(df_base.longitude, df_base.latitude),
            crs="EPSG:4326").to_crs(CRS)
        df_base["_bid"] = range(len(df_base))
        _log(f"GeoDataFrame: {len(gdf_base):,} ✓")

        # ── STEP 2  Spatial data ────────────────────────────────────────────
        _prog(8,2,"Loading spatial data…")
        _log("\nSTEP 2 — Voronoi + Grid")

        def _read_sqlite(path):
            try:
                return _clean_cols(gpd.read_file(path, encoding="utf-8")).to_crs(CRS)
            except Exception:
                return _clean_cols(gpd.read_file(path, encoding="latin1")).to_crs(CRS)

        gdf_voronoi = _read_sqlite(paths["voronoi"])
        gdf_voronoi = gdf_voronoi.reset_index(drop=True)
        gdf_voronoi["settlement_id"] = gdf_voronoi.index
        _log(f"Voronoi: {len(gdf_voronoi):,}")

        gdf_grid = _read_sqlite(paths["grid"])
        gdf_grid = gdf_grid.reset_index(drop=True)
        gdf_grid["grid_id"] = gdf_grid.index
        _log(f"Grid cells: {len(gdf_grid):,}")

        # ── STEP 3  Spatial joins ───────────────────────────────────────────
        _prog(16,3,"Spatial joins…")
        _log("\nSTEP 3 — Spatial joins")

        gdf_base = gpd.sjoin(gdf_base,gdf_voronoi[["settlement_id","geometry"]],
            how="left",predicate="intersects"
        ).drop(columns="index_right",errors="ignore")
        gdf_base = gdf_base.drop_duplicates(subset="_bid",keep="first")

        unassigned = gdf_base["settlement_id"].isna().sum()
        if unassigned > 0:
            max_id = gdf_voronoi["settlement_id"].max()
            mask = gdf_base["settlement_id"].isna()
            for i,idx in enumerate(gdf_base[mask].index):
                gdf_base.at[idx,"settlement_id"] = int(max_id+i+1)
        _log(f"Baseline→Voronoi: {len(gdf_base):,}  ({unassigned:,} unassigned)")

        grid_join = gpd.sjoin(gdf_grid,gdf_voronoi[["settlement_id","geometry"]],
            how="left",predicate="intersects"
        ).drop_duplicates(subset="grid_id",keep="first")[["grid_id","settlement_id"]]
        if "settlement_id" in gdf_grid.columns: gdf_grid=gdf_grid.drop(columns="settlement_id")
        gdf_grid = gdf_grid.drop_duplicates(subset="grid_id",keep="first")
        grid_join = grid_join.drop_duplicates(subset="grid_id",keep="first")
        gdf_grid = gdf_grid.merge(grid_join,on="grid_id",how="left",validate="one_to_one")
        _log(f"Grid→Voronoi: {len(gdf_grid):,} cells")

        # ── STEP 4  GTS Tracks ─────────────────────────────────────────────
        _prog(20,4,"Processing GTS tracks…")
        _log("\nSTEP 4 — GTS Tracks")

        visited_grids=set(); track_counts={}; gts_hit_ids=set()
        lat_g=col_maps.get("gts_lat","lat"); lon_g=col_maps.get("gts_lon","lon")
        spd_g=col_maps.get("gts_speed","")
        track_files=sorted(Path(paths["tracks_dir"]).glob("*.csv"))
        n=len(track_files); _log(f"Track files: {n}")

        for fi,fpath in enumerate(track_files):
            _prog(20+int(fi/max(n,1)*35),4,f"GTS {fi+1}/{n} — {fpath.name}")
            for chunk in pd.read_csv(str(fpath),chunksize=200_000,low_memory=False,
                                     on_bad_lines="skip",encoding="latin1"):
                chunk = _clean_cols(chunk)
                if lat_g in chunk.columns: chunk["lat"]=chunk[lat_g]
                if lon_g in chunk.columns: chunk["lon"]=chunk[lon_g]
                chunk["lat"]=pd.to_numeric(chunk.get("lat"),errors="coerce")
                chunk["lon"]=pd.to_numeric(chunk.get("lon"),errors="coerce")
                sc=spd_g if spd_g in chunk.columns else next(
                    (c for c in chunk.columns if "speed" in c),None)
                if sc:
                    chunk[sc]=pd.to_numeric(chunk[sc],errors="coerce")
                    chunk=chunk[chunk[sc]<=SPD]
                chunk=chunk.dropna(subset=["lat","lon"])
                if len(chunk)==0: continue
                gdf_c=gpd.GeoDataFrame(chunk,
                    geometry=gpd.points_from_xy(chunk.lon,chunk.lat),
                    crs="EPSG:4326").to_crs(CRS)
                visited_grids.update(gpd.sjoin(gdf_c,gdf_grid,how="inner")["grid_id"].unique())
                for sid in gpd.sjoin(gdf_c,gdf_voronoi,how="inner")["settlement_id"].unique():
                    track_counts[sid]=track_counts.get(sid,0)+1
                    gts_hit_ids.add(sid)

        _log(f"Grids visited: {len(visited_grids):,}  |  Settlements hit: {len(gts_hit_ids):,}")

        # ── STEP 5  eTally & MST ───────────────────────────────────────────
        _prog(56,5,"Loading eTally & MST…")
        _log("\nSTEP 5 — eTally & MST")

        etally_ext=paths.get("etally_ext",".csv")
        df_etally = _clean_cols(pd.read_excel(paths["etally"])) if etally_ext in (".xlsx",".xls") \
                    else _clean_cols(pd.read_csv(paths["etally"],encoding="latin1",on_bad_lines="skip"))
        df_mst = _clean_cols(pd.read_csv(paths["mst"],encoding="latin1",on_bad_lines="skip"))

        em={"state_name":col_maps.get("e_state","state_name"),"lga_name":col_maps.get("e_lga","lga_name"),
            "ward_name":col_maps.get("e_ward","ward_name"),"settlement_name":col_maps.get("e_settlement","settlement_name"),
            "latitude":col_maps.get("e_lat","latitude"),"longitude":col_maps.get("e_lon","longitude")}
        mm={"state_name":col_maps.get("m_state","state_name"),"lga_name":col_maps.get("m_lga","lga_name"),
            "ward_name":col_maps.get("m_ward","ward_name"),"settlement_name":col_maps.get("m_settlement","settlement_name"),
            "latitude":col_maps.get("m_lat","latitude"),"longitude":col_maps.get("m_lon","longitude")}
        df_etally=_rename(df_etally,em); df_mst=_rename(df_mst,mm)
        for df in [df_etally,df_mst]:
            df[["latitude","longitude"]]=df[["latitude","longitude"]].apply(pd.to_numeric,errors="coerce")

        def _geo_ids(pts_df,base_gdf,buf=BUF):
            pts_df=pts_df.dropna(subset=["latitude","longitude"])
            if pts_df.empty: return set()
            gdf=gpd.GeoDataFrame(pts_df,geometry=gpd.points_from_xy(pts_df.longitude,pts_df.latitude),
                crs="EPSG:4326").to_crs(CRS)
            bb=base_gdf.copy(); bb["geometry"]=bb.geometry.buffer(buf)
            return set(gpd.sjoin(gdf,bb[["settlement_id","geometry"]],how="inner")["settlement_id"].dropna().unique())

        etally_ids=_geo_ids(df_etally,gdf_base); mst_ids=_geo_ids(df_mst,gdf_base)
        _log(f"eTally geo: {len(etally_ids):,}  |  MST geo: {len(mst_ids):,}")

        # ── STEP 6  Settlement stats ────────────────────────────────────────
        _prog(64,6,"Settlement statistics…")
        _log("\nSTEP 6 — Statistics")

        df_stats=gdf_grid.groupby("settlement_id",as_index=False).agg(no_of_grids=("grid_id","count"))
        vis=gdf_grid[gdf_grid["grid_id"].isin(visited_grids)].groupby("settlement_id").size()
        df_stats["visited_grids"]       = df_stats["settlement_id"].map(vis).fillna(0).astype(int)
        df_stats["missed_grids"]        = df_stats["no_of_grids"]-df_stats["visited_grids"]
        df_stats["settlement_coverage"] = (df_stats["visited_grids"]/df_stats["no_of_grids"]*100).round(2)
        df_stats["tracks"]              = df_stats["settlement_id"].map(track_counts).fillna(0).astype(int)
        # ✅ time_spent_min = track count (1 track point = 1 minute)
        df_stats["time_spent_min"]      = df_stats["tracks"]
        _log(f"Stats rows: {len(df_stats):,}")

        # ── STEP 7  Merge + reach flags ─────────────────────────────────────
        _prog(72,7,"Merging & reach flags…")
        _log("\nSTEP 7 — Merge + reach flags")

        gdf_base_m = gdf_base.drop(columns=["geometry"],errors="ignore").copy()
        gdf_base_m["settlement_id"] = pd.to_numeric(gdf_base_m["settlement_id"],errors="coerce")

        final = gdf_base_m.merge(
            df_stats[["settlement_id","no_of_grids","visited_grids","missed_grids",
                       "settlement_coverage","tracks","time_spent_min"]],
            on="settlement_id",how="left")

        for c in ["no_of_grids","visited_grids","missed_grids","tracks","time_spent_min"]:
            final[c]=final[c].fillna(0).astype(int)
        final["settlement_coverage"]=final["settlement_coverage"].fillna(0.0)

        final["apr_gts"]    = final["settlement_id"].isin(gts_hit_ids)
        final["apr_etally"] = final["settlement_id"].isin(etally_ids)
        final["apr_mst"]    = final["settlement_id"].isin(mst_ids)
        # ── Preliminary visitation based on GTS grid visits only (updated after name matching)
        final["apr_visitation_status"] = final["visited_grids"].apply(
            lambda x:"Visited" if x>0 else "Not Visited")
        final["reached_by"] = final.apply(
            lambda r:",".join([s for s,f in [("GTS",r.apr_gts),("eTally",r.apr_etally),("MST",r.apr_mst)] if f]) or "None",
            axis=1)
        # ✅ Coverage category (grid-based %)
        final["coverage_category"] = final["settlement_coverage"].apply(coverage_cat)

        # ── STEP 8  Fuzzy matching ──────────────────────────────────────────
        _prog(80,8,"Name matching…")
        _log("\nSTEP 8 — Exact + fuzzy matching")

        final=final.reset_index(drop=True)
        for df in [df_etally,df_mst]:
            for old,new in [("state","state_name"),("lga","lga_name"),
                             ("ward","ward_name"),("settlement","settlement_name")]:
                if old in df.columns and new not in df.columns:
                    df.rename(columns={old:new},inplace=True)

        df_etally["key"]=_build_key(df_etally); df_mst["key"]=_build_key(df_mst)
        final["key"]=_build_key(final); final["block"]=_build_block(final)
        df_etally["block"]=_build_block(df_etally); df_mst["block"]=_build_block(df_mst)

        final["etally_name"]=final["key"].isin(set(df_etally["key"]))
        final["mst_name"]   =final["key"].isin(set(df_mst["key"]))
        _log(f"Exact eTally:{final['etally_name'].sum():,}  MST:{final['mst_name'].sum():,}")

        etally_lkp=df_etally.groupby("block")["key"].apply(list).to_dict()
        mst_lkp   =df_mst.groupby("block")["key"].apply(list).to_dict()

        def _fuzzy(unmatched,lkp):
            hits=pd.Series(False,index=final.index)
            for idx,row in unmatched.iterrows():
                blk=row["block"]
                if blk not in lkp: continue
                r=process.extractOne(row["key"],lkp[blk],scorer=fuzz.ratio,score_cutoff=FUZZ)
                if r: hits[idx]=True
            return hits

        final["etally_name"]|=_fuzzy(final[~final["etally_name"]],etally_lkp)
        final["mst_name"]   |=_fuzzy(final[~final["mst_name"]],   mst_lkp)
        _log(f"Final eTally:{final['etally_name'].sum():,}  MST:{final['mst_name'].sum():,}")

        # ── ✅ COMBINED VISITATION STATUS ────────────────────────────────────
        # A settlement is VISITED if reached by ANY source:
        #   GTS grid visit  OR  eTally geo  OR  MST geo  OR  eTally name  OR  MST name
        final["apr_visitation_status"] = (
            (final["visited_grids"] > 0) |   # GTS: track entered a grid in this settlement
            final["apr_etally"]            |   # eTally: geo-matched within buffer
            final["apr_mst"]               |   # MST: geo-matched within buffer
            final["etally_name"]           |   # eTally: name-matched (fuzzy/exact)
            final["mst_name"]                  # MST: name-matched
        ).map({True: "Visited", False: "Not Visited"})

        # Update reached_by to include name-matched sources
        def _rby_full(row):
            srcs = []
            if row["apr_gts"]:       srcs.append("GTS")
            if row["apr_etally"]:    srcs.append("eTally-Geo")
            if row["apr_mst"]:       srcs.append("MST-Geo")
            if row["etally_name"]:   srcs.append("eTally-Name")
            if row["mst_name"]:      srcs.append("MST-Name")
            return ",".join(srcs) if srcs else "None"
        final["reached_by"] = final.apply(_rby_full, axis=1)

        _log(f"Combined visited: {(final['apr_visitation_status']=='Visited').sum():,}")

        # ── STEP 9  Save CSV + compact map data ────────────────────────────
        _prog(88,9,"Saving CSV…")
        _log("\nSTEP 9 — Saving CSV and map data")

        col_order=["state_name","lga_name","ward_name","settlement_name","latitude","longitude",
                   "population","no_of_grids","visited_grids","missed_grids","settlement_coverage",
                   "coverage_category","tracks","time_spent_min","apr_visitation_status",
                   "apr_gts","apr_etally","apr_mst","reached_by","etally_name","mst_name"]
        col_order=[c for c in col_order if c in final.columns]
        final_out=final[col_order].copy()
        final_out.drop(columns=[c for c in final_out.columns if "geometry" in c or "buffer" in c],
                       errors="ignore",inplace=True)

        out_csv=UPLOAD_FOLDER/job_id/"reach_output.csv"
        final_out.to_csv(str(out_csv),index=False)
        _log(f"CSV: {len(final_out):,} rows")

        # ── Save file paths (needed by Voronoi / grid endpoints) ──────────
        job_paths = {"voronoi": paths["voronoi"], "grid": paths["grid"]}
        with open(str(UPLOAD_FOLDER/job_id/"job_paths.json"),"w") as fh:
            json.dump(job_paths, fh)

        # ── Save visited grid IDs for grid-cell coloring ──────────────────
        with open(str(UPLOAD_FOLDER/job_id/"visited_grid_ids.json"),"w") as fh:
            json.dump(list(int(g) for g in visited_grids), fh)
        _log(f"Visited grid IDs saved: {len(visited_grids):,}")

        # ── Save grid→settlement mapping (grid_id → settlement_id) ───────
        gmap = {int(r.grid_id): int(r.settlement_id)
                for _, r in gdf_grid[["grid_id","settlement_id"]].dropna().iterrows()
                if pd.notna(r.settlement_id)}
        with open(str(UPLOAD_FOLDER/job_id/"grid_settlement_map.json"),"w") as fh:
            json.dump({str(k): str(v) for k, v in gmap.items()}, fh)
        _log(f"Grid-settlement map: {len(gmap):,} entries")

        # ── Save per-settlement stats for Voronoi layer ───────────────────
        need_cols = ["settlement_id","settlement_name","ward_name","lga_name","state_name",
                     "settlement_coverage","coverage_category","tracks","time_spent_min",
                     "visited_grids","no_of_grids","apr_visitation_status","reached_by",
                     "latitude","longitude"]
        need_cols = [c for c in need_cols if c in final.columns]
        stats_dict = {}
        for _, r in final[need_cols].iterrows():
            sid = str(int(r.settlement_id)) if pd.notna(r.settlement_id) else None
            if not sid: continue
            stats_dict[sid] = {
                "name":   str(r.settlement_name),
                "ward":   str(r.ward_name),
                "lga":    str(r.lga_name),
                "state":  str(r.state_name),
                "cov":    round(float(r.settlement_coverage), 1),
                "cat":    str(r.coverage_category),
                "time":   int(r.time_spent_min),
                "grids":  int(r.no_of_grids),
                "vgrids": int(r.visited_grids),
                "by":     str(r.reached_by),
                "status": str(r.apr_visitation_status),
            }
        with open(str(UPLOAD_FOLDER/job_id/"settlement_stats.json"),"w") as fh:
            json.dump(stats_dict, fh)
        _log(f"Settlement stats saved: {len(stats_dict):,} entries")

        # Compact map JSON
        map_df=final_out[["settlement_name","ward_name","lga_name","state_name",
                           "latitude","longitude","apr_visitation_status","coverage_category",
                           "settlement_coverage","reached_by","tracks","time_spent_min",
                           "no_of_grids","visited_grids"]].copy()
        map_df=map_df.dropna(subset=["latitude","longitude"])
        map_df[["latitude","longitude"]]=map_df[["latitude","longitude"]].apply(
            pd.to_numeric,errors="coerce")
        map_df=map_df.dropna(subset=["latitude","longitude"])

        map_pts=[{
            "lat":  round(float(r.latitude),6),
            "lon":  round(float(r.longitude),6),
            "name": str(r.settlement_name),
            "ward": str(r.ward_name),
            "lga":  str(r.lga_name),
            "state":str(r.state_name),
            # combined visitation (GTS grid + eTally geo + MST geo + name matches)
            "st":   str(r.apr_visitation_status),
            "cat":  str(r.coverage_category),
            "cov":  round(float(r.settlement_coverage),1),
            "by":   str(r.reached_by),
            "trk":  int(r.tracks),
            "time": int(r.time_spent_min),
            "grids":int(r.no_of_grids),
            "vgrids":int(r.visited_grids),
        } for _,r in map_df.iterrows()]

        with open(str(UPLOAD_FOLDER/job_id/"map_data.json"),"w") as fh:
            json.dump(map_pts,fh)
        _log(f"Map pts: {len(map_pts):,}")

        # Filter tree
        tree={}
        for _,r in final_out.iterrows():
            s,l,w=str(r.get("state_name","")),str(r.get("lga_name","")),str(r.get("ward_name",""))
            if s not in tree: tree[s]={}
            if l not in tree[s]: tree[s][l]=set()
            tree[s][l].add(w)
        tree={s:{l:sorted(ws) for l,ws in lgs.items()} for s,lgs in tree.items()}
        with open(str(UPLOAD_FOLDER/job_id/"filter_tree.json"),"w") as fh:
            json.dump(tree,fh)
        _log(f"Filter tree: {len(tree)} states")

        # Admin summary (state / LGA / ward)
        def _make_summary(df, gcols):
            s=df.groupby(gcols).agg(
                total=("settlement_name","count"),
                visited=("apr_visitation_status",lambda x:(x=="Visited").sum()),
                avg_cov=("settlement_coverage","mean"),
                total_time=("time_spent_min","sum"),
                fully_covered   =("settlement_coverage",lambda x:((x>=75)).sum()),
                partially_covered=("settlement_coverage",lambda x:((x>=45)&(x<75)).sum()),
                poorly_covered  =("settlement_coverage",lambda x:((x>0)&(x<45)).sum()),
                not_visited_n   =("apr_visitation_status",lambda x:(x=="Not Visited").sum()),
            ).reset_index()
            s["visit_pct"]=(s["visited"]/s["total"]*100).round(1)
            s["avg_cov"]=s["avg_cov"].round(1).fillna(0)
            s["cat"]=s["avg_cov"].apply(coverage_cat)
            s["total_time"]=s["total_time"].astype(int)
            return json.loads(s.to_json(orient="records"))

        admin_data={
            "state": _make_summary(final_out,["state_name"]),
            "lga":   _make_summary(final_out,["state_name","lga_name"]),
            "ward":  _make_summary(final_out,["state_name","lga_name","ward_name"]),
        }
        with open(str(UPLOAD_FOLDER/job_id/"admin_summary.json"),"w") as fh:
            json.dump(admin_data,fh)
        _log(f"Admin summary: {len(admin_data['state'])} states, "
             f"{len(admin_data['lga'])} LGAs, {len(admin_data['ward'])} wards")

        # ── STEP 10  Admin boundaries ───────────────────────────────────────
        _prog(93,10,"Generating admin boundaries…")
        _log("\nSTEP 10 — Admin boundary polygons")

        # Helper: compute coverage stats per admin unit from analysis results
        def _admin_stats(df, gcols):
            s = df.groupby(gcols).agg(
                total=("settlement_name","count"),
                visited=("apr_visitation_status",lambda x:(x=="Visited").sum()),
                avg_cov=("settlement_coverage","mean"),
                total_time=("time_spent_min","sum"),
                fully_covered    =("settlement_coverage",lambda x:(x>=75).sum()),
                partially_covered=("settlement_coverage",lambda x:((x>=45)&(x<75)).sum()),
                poorly_covered   =("settlement_coverage",lambda x:((x>0)&(x<45)).sum()),
                not_visited_n    =("apr_visitation_status",lambda x:(x=="Not Visited").sum()),
            ).reset_index()
            s["visit_pct"]=(s["visited"]/s["total"]*100).round(1)
            s["avg_cov"]=s["avg_cov"].round(1).fillna(0)
            s["cat"]=s["avg_cov"].apply(coverage_cat)
            s["total_time"]=s["total_time"].astype(int)
            return s

        def _read_bnd(path):
            try:    return gpd.read_file(path, encoding="utf-8").to_crs("EPSG:4326")
            except: return gpd.read_file(path, encoding="latin1").to_crs("EPSG:4326")

        # Auto-detect column name by keyword match
        def _af(gdf, kws, excl=()):
            for c in gdf.columns:
                cl = c.lower()
                if any(k in cl for k in kws) and not any(e in cl for e in excl):
                    return c
            return None

        for level, gcols, fname, tol, bnd_key, col_map_keys in [
            ("state", ["state_name"],
             "state_boundaries.geojson", 500,
             "state_boundary",
             {"state_name": "sb_state_col"}),
            ("lga",   ["state_name","lga_name"],
             "lga_boundaries.geojson", 200,
             "lga_boundary",
             {"state_name":"lb_state_col","lga_name":"lb_lga_col"}),
            ("ward",  ["state_name","lga_name","ward_name"],
             "ward_boundaries.geojson", 100,
             "ward_boundary",
             {"state_name":"wb_state_col","lga_name":"wb_lga_col","ward_name":"wb_ward_col"}),
        ]:
            out_path = UPLOAD_FOLDER / job_id / fname
            bnd_path = paths.get(bnd_key)

            # ── Only process if the user uploaded a boundary file ────────────
            if not bnd_path:
                _log(f"  {level}: no boundary file uploaded — skipping")
                continue

            try:
                _log(f"  {level}: using uploaded boundary file")
                gdf_bnd = _read_bnd(bnd_path)

                # Rename user-selected columns → standard internal names
                rename = {col_maps.get(v, ""): k
                          for k, v in col_map_keys.items()
                          if col_maps.get(v, "") and col_maps.get(v, "") in gdf_bnd.columns}
                if rename:
                    gdf_bnd = gdf_bnd.rename(columns=rename)

                # Auto-detect missing standard columns by keyword
                for std_col, kws, excl in [
                    ("state_name", ["statename","state"], ["code"]),
                    ("lga_name",   ["lganame","lga"],     ["code"]),
                    ("ward_name",  ["wardname","ward"],   ["code"]),
                ]:
                    if std_col not in gdf_bnd.columns:
                        found = _af(gdf_bnd, kws, excl)
                        if found:
                            gdf_bnd = gdf_bnd.rename(columns={found: std_col})

                # Standardise join-key columns to uppercase strings
                for col in gcols:
                    if col in gdf_bnd.columns:
                        gdf_bnd[col] = (
                            pd.Series(gdf_bnd[col].values)
                            .fillna("").astype(str).str.strip().str.upper().values
                        )

                # Standardise the same cols in final_out for a clean join
                final_out_bnd = final_out.copy()
                for col in gcols:
                    if col in final_out_bnd.columns:
                        final_out_bnd[col] = (
                            pd.Series(final_out_bnd[col].values)
                            .fillna("").astype(str).str.strip().str.upper().values
                        )

                # Compute stats from analysis results
                bnd_stats = _admin_stats(final_out_bnd, gcols)

                # Ensure all join-key columns are present in boundary GDF
                missing_gcols = [c for c in gcols if c not in gdf_bnd.columns]
                if missing_gcols:
                    _log(f"  ⚠ {level}: cols {missing_gcols} not found in boundary file — skipping")
                    continue

                gdf_bnd = gdf_bnd.drop(
                    columns=[c for c in bnd_stats.columns
                             if c not in gcols and c in gdf_bnd.columns],
                    errors="ignore")
                gdf_bnd = gdf_bnd.merge(bnd_stats, on=gcols, how="left")
                gdf_bnd["geometry"] = gdf_bnd.geometry.simplify(
                    tol * 0.000001 * 111, preserve_topology=True)
                gdf_bnd.to_file(str(out_path), driver="GeoJSON")
                _log(f"  {level}: {len(gdf_bnd)} boundaries written ✓")

            except Exception as ex:
                _log(f"  ⚠ {level} boundary failed: {ex}")

        # ── Result summary ──────────────────────────────────────────────────
        visited_n=(final_out["apr_visitation_status"]=="Visited").sum()
        total=len(final_out)

        # Category counts
        cat_counts = final_out["coverage_category"].value_counts().to_dict()

        result={
            "total":total,"visited":int(visited_n),
            "not_visited":total-int(visited_n),
            "gts_reached":  int(final_out["apr_gts"].sum()),
            "etally_reached":int(final_out["apr_etally"].sum()),
            "mst_reached":  int(final_out["apr_mst"].sum()),
            "etally_name":  int(final_out["etally_name"].sum()),
            "mst_name":     int(final_out["mst_name"].sum()),
            "visit_pct":    round(visited_n/total*100,1) if total else 0,
            "fully_covered":      int(cat_counts.get("Fully Covered",0)),
            "partially_covered":  int(cat_counts.get("Partially Covered",0)),
            "poorly_covered":     int(cat_counts.get("Poorly Covered",0)),
            "not_visited_cat":    int(cat_counts.get("Not Visited",0)),
        }

        _log(f"\n{'='*60}")
        _log(f"COMPLETE — {total:,} records")
        _log(f"  Visited: {visited_n:,}  ({result['visit_pct']}%)")
        _log(f"  Fully Covered:     {result['fully_covered']:,}")
        _log(f"  Partially Covered: {result['partially_covered']:,}")
        _log(f"  Poorly Covered:    {result['poorly_covered']:,}")
        _log(f"  Not Visited:       {result['not_visited_cat']:,}")
        _log(f"{'='*60}")

        with JOBS_LOCK:
            JOBS[job_id]["status"]="done"; JOBS[job_id]["pct"]=100
            JOBS[job_id]["step"]="Complete ✓"; JOBS[job_id]["result"]=result

    except Exception as exc:
        tb=traceback.format_exc()
        with JOBS_LOCK:
            JOBS[job_id]["status"]="error"; JOBS[job_id]["error"]=tb
            JOBS[job_id]["log"].append(f"\n❌ ERROR:\n{tb}")


# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    print("\n  Reach Coverage Analysis v2  —  http://127.0.0.1:5001")
    print("  (MLoS QA on 5000 · this app on 5001)\n")
    app.run(debug=False, port=5001, threaded=True)
