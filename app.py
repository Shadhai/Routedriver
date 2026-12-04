import io, json, math, os, re, secrets, sqlite3, time, hashlib
from contextlib import contextmanager
from typing import Optional
import pandas as pd, requests
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends, Header
from fastapi.responses import FileResponse, JSONResponse, Response, PlainTextResponse
from pydantic import BaseModel
from geopy.geocoders import Nominatim
from sklearn.cluster import KMeans
from shapely.geometry import Point, Polygon, MultiPoint
from ortools.constraint_solver import routing_enums_pb2, pywrapcp

BASE = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.environ.get("DB_FILE", os.path.join(BASE, "delivery.db"))
OSRM = os.environ.get("OSRM_URL", "https://router.project-osrm.org")
SERVICE_SEC = 120
COLORS = ["#ef4444", "#2563eb", "#16a34a", "#9333ea", "#ea580c", "#0891b2"]
app = FastAPI()

# ---------- DB ----------
@contextmanager
def get_db():
    conn = sqlite3.connect(DB_FILE, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback(); raise
    finally:
        conn.close()

def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(8)
    return f"{salt}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt.encode(), 100_000).hex()}"

def check_pw(pw, stored):
    return secrets.compare_digest(hash_pw(pw, stored.split("$", 1)[0]), stored)

def init_db():
    with get_db() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE, password TEXT,
            role TEXT, lat REAL DEFAULT 16.5062, lon REAL DEFAULT 80.6480, last_seen REAL DEFAULT 0, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id INTEGER, created REAL);
        CREATE TABLE IF NOT EXISTS addresses (id INTEGER PRIMARY KEY AUTOINCREMENT, address TEXT, house_name TEXT DEFAULT '', phone TEXT DEFAULT '',
            lat REAL, lon REAL, zone_id INTEGER, delivery_day INTEGER DEFAULT 1, priority INTEGER DEFAULT 0, is_delivered INTEGER DEFAULT 0, delivered_at REAL, fail_count INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS zones (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, color TEXT, polygon_json TEXT, driver_id INTEGER);
        CREATE TABLE IF NOT EXISTS routes (id INTEGER PRIMARY KEY AUTOINCREMENT, driver_id INTEGER, polyline_json TEXT,
            total_distance_m INTEGER, active INTEGER DEFAULT 1, created REAL);
        CREATE TABLE IF NOT EXISTS route_stops (id INTEGER PRIMARY KEY AUTOINCREMENT, route_id INTEGER, address_id INTEGER,
            seq INTEGER, status TEXT DEFAULT 'PENDING', note TEXT DEFAULT '', updated_at REAL);
        CREATE TABLE IF NOT EXISTS driver_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, driver_id INTEGER, action TEXT,
            detail TEXT DEFAULT '', created_at REAL);
        """)
        adm, drv = os.environ.get("ADMIN_PASSWORD", "admin123"), os.environ.get("DRIVER_PASSWORD", "1234")
        for n, pw, role, la, lo in [("admin", adm, "ADMIN", 16.5062, 80.6480), ("driver1", drv, "DRIVER", 16.5080, 80.6450),
                                    ("driver2", drv, "DRIVER", 16.5020, 80.6520), ("driver3", drv, "DRIVER", 16.5120, 80.6400)]:
            db.execute("INSERT OR IGNORE INTO users (username,password,role,lat,lon) VALUES (?,?,?,?,?)", (n, hash_pw(pw), role, la, lo))
        for col_sql in ("ALTER TABLE addresses ADD COLUMN house_name TEXT DEFAULT ''",
                        "ALTER TABLE addresses ADD COLUMN delivery_day INTEGER DEFAULT 1",
                        "ALTER TABLE addresses ADD COLUMN priority INTEGER DEFAULT 0"):
            try:
                db.execute(col_sql)
            except sqlite3.OperationalError:
                pass
init_db()

# ---------- Auth ----------
def current_user(authorization: Optional[str] = Header(None)):
    token = (authorization or "").replace("Bearer ", "").strip()
    with get_db() as db:
        u = db.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=?", (token,)).fetchone()
    if not u: raise HTTPException(401, "Please log in")
    return dict(u)

def admin_only(u=Depends(current_user)):
    if u["role"] != "ADMIN": raise HTTPException(403, "Admin only")
    return u

class LoginReq(BaseModel):
    username: str
    password: str

def log_driver(db, driver_id: int, action: str, detail: str = ""):
    db.execute("INSERT INTO driver_logs (driver_id,action,detail,created_at) VALUES (?,?,?,?)",
               (driver_id, action, detail, time.time()))

@app.post("/api/login")
def login(req: LoginReq):
    with get_db() as db:
        u = db.execute("SELECT * FROM users WHERE username=?", (req.username,)).fetchone()
        if not u or not check_pw(req.password, u["password"]): raise HTTPException(401, "Invalid username or password")
        t = secrets.token_urlsafe(32)
        db.execute("INSERT INTO sessions VALUES (?,?,?)", (t, u["id"], time.time()))
        if u["role"] == "DRIVER":
            log_driver(db, u["id"], "LOGIN", "Signed in")
    return {"token": t, "user": {"id": u["id"], "username": u["username"], "role": u["role"]}}

@app.get("/api/me")
def me(u=Depends(current_user)):
    return {"id": u["id"], "username": u["username"], "role": u["role"]}

# ---------- PWA ----------
ICON = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" rx="96" fill="#2563eb"/><path d="M256 96a110 110 0 0 0-110 110c0 82 110 210 110 210s110-128 110-210A110 110 0 0 0 256 96zm0 150a40 40 0 1 1 0-80 40 40 0 0 1 0 80z" fill="#fff"/></svg>'
@app.get("/icon.svg")
def icon(): return Response(ICON, media_type="image/svg+xml")

@app.get("/manifest.json")
def manifest():
    return JSONResponse({"name": "RouteDriver Delivery App", "short_name": "RouteDriver", "start_url": "/", "display": "standalone",
        "orientation": "portrait", "background_color": "#0f172a", "theme_color": "#2563eb",
        "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}]})

SW = """const C='rd-v1';
self.addEventListener('install',e=>{e.waitUntil(caches.open(C).then(c=>c.addAll(['/'])));self.skipWaiting();});
self.addEventListener('activate',e=>e.waitUntil(clients.claim()));
self.addEventListener('fetch',e=>{if(e.request.method!=='GET'||e.request.url.includes('/api/'))return;
e.respondWith(fetch(e.request).then(r=>{const cp=r.clone();caches.open(C).then(c=>c.put(e.request,cp));return r;}).catch(()=>caches.match(e.request)));});"""
@app.get("/sw.js")
def sw(): return Response(SW, media_type="application/javascript")

@app.get("/")
def home(): return FileResponse(os.path.join(BASE, "index.html"))

@app.get("/api/template.csv")
def template():
    return PlainTextResponse("address,house_name,phone,lat,lon\n12-1-5 Benz Circle Vijayawada,X House,9876543210,,\n", media_type="text/csv")

# ---------- GPS ----------
class GpsReq(BaseModel):
    lat: float
    lon: float

@app.post("/api/drivers/gps")
def gps(req: GpsReq, u=Depends(current_user)):
    now = time.time()
    with get_db() as db:
        db.execute("UPDATE users SET lat=?,lon=?,last_seen=? WHERE id=?", (req.lat, req.lon, now, u["id"]))
        if u["role"] == "DRIVER":
            last = db.execute("SELECT created_at FROM driver_logs WHERE driver_id=? AND action='GPS' ORDER BY id DESC LIMIT 1", (u["id"],)).fetchone()
            if not last or now - last["created_at"] >= 60:
                log_driver(db, u["id"], "GPS", f"{req.lat:.4f}, {req.lon:.4f}")
    return {"ok": True}

# ---------- State (role-filtered) ----------
@app.get("/api/state")
def state(u=Depends(current_user)):
    adm = u["role"] == "ADMIN"
    with get_db() as db:
        flt, args = ("", ()) if adm else ("AND r.driver_id=?", (u["id"],))
        stops = [dict(r) for r in db.execute(f"""
            SELECT rs.*, a.address,a.house_name,a.phone,a.lat,a.lon,a.priority,r.driver_id,r.active AS route_active,us.username AS driver_name
            FROM route_stops rs JOIN addresses a ON a.id=rs.address_id JOIN routes r ON r.id=rs.route_id
            JOIN users us ON us.id=r.driver_id WHERE (r.active=1 OR rs.status='COMPLETED') {flt}
            ORDER BY r.active DESC, rs.seq""", args)]
        routes = [dict(r) for r in db.execute(f"SELECT * FROM routes r WHERE active=1 {flt}", args)]
        drivers = [dict(r) for r in db.execute("SELECT id,username,lat,lon,last_seen,active FROM users WHERE role='DRIVER'" + ("" if adm else " AND id=%d" % u["id"]))]
        addresses = [dict(r) for r in db.execute("SELECT * FROM addresses")] if adm else []
        zones = [dict(r) for r in db.execute("SELECT * FROM zones")] if adm else []
        logs = [dict(r) for r in db.execute("""
            SELECT l.*, u.username AS driver_name FROM driver_logs l
            JOIN users u ON u.id=l.driver_id ORDER BY l.created_at DESC, l.id DESC LIMIT 100
        """)] if adm else []
    return {"stops": stops, "routes": routes, "drivers": drivers, "addresses": addresses, "zones": zones, "logs": logs, "now": time.time()}

def parse_coords(text: str):
    if not text: return None, None
    targets = [text]
    if re.match(r"^https?://", text.strip(), re.I):
        try:
            r = requests.get(text.strip(), allow_redirects=True, timeout=6, stream=True)
            targets.append(r.url)
        except Exception:
            pass
    for t in targets:
        for pat in (
            r"[?@&](?:q|ll)=?\s*(-?\d+\.\d+)\s*,\s*\+?(-?\d+\.\d+)",
            r"/maps/(?:search|place)/(-?\d+\.\d+)\s*,\s*\+?(-?\d+\.\d+)",
            r"@(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)",
            r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)",
            r"mlat=(-?\d+\.\d+).*?mlon=(-?\d+\.\d+)",
            r"^\s*(-?\d+\.\d+)\s*,\s*(-?\d+\.\d+)\s*$",
        ):
            m = re.search(pat, t)
            if m:
                la, lo = float(m.group(1)), float(m.group(2))
                if -90 <= la <= 90 and -180 <= lo <= 180:
                    return la, lo
    return None, None

# ---------- Addresses ----------
def ingest(rows, replace=False):
    geo, added, failed = Nominatim(user_agent="routedriver_app"), 0, []
    with get_db() as db:
        if replace:
            for t in ("route_stops", "routes", "zones", "addresses", "driver_logs"): db.execute(f"DELETE FROM {t}")
        seen = {r["address"].strip().lower() for r in db.execute("SELECT address FROM addresses")}
        for r in rows:
            addr = str(r.get("address") or "").strip()
            if not addr or addr.lower() in seen: continue
            try:
                lat, lon = float(r.get("lat")), float(r.get("lon"))
                if math.isnan(lat) or math.isnan(lon):
                    raise ValueError("NaN coords")
            except (TypeError, ValueError):
                lat, lon = parse_coords(addr)
                if lat is None:
                    try:
                        loc = geo.geocode(addr, timeout=10); time.sleep(1.1)  # Nominatim limit: 1 req/sec
                        lat, lon = (loc.latitude, loc.longitude) if loc else (None, None)
                    except Exception:
                        lat = lon = None
            if lat is None or math.isnan(lat): failed.append(addr); continue
            ph = r.get("phone"); ph = "" if ph is None or (isinstance(ph, float) and math.isnan(ph)) else str(ph)
            hn = r.get("house_name") or r.get("house") or ""
            hn = "" if hn is None or (isinstance(hn, float) and math.isnan(hn)) else str(hn).strip()
            pr_raw = str(r.get("priority") or "0").strip().lower()
            pr = 1 if pr_raw in ("1", "true", "high", "yes") else 0
            db.execute("INSERT INTO addresses (address,house_name,phone,lat,lon,priority) VALUES (?,?,?,?,?,?)", (addr, hn, ph, lat, lon, pr))
            seen.add(addr.lower()); added += 1
    return {"added": added, "failed": failed}

@app.post("/api/addresses/upload")
def upload_csv(file: UploadFile = File(...), replace: bool = Form(False), _=Depends(admin_only)):
    df = pd.read_csv(file.file, dtype=str)
    df.columns = [c.strip().lower() for c in df.columns]
    if "address" not in df.columns: raise HTTPException(400, "CSV needs an 'address' column")
    return ingest(df.to_dict("records"), replace)

class AddrReq(BaseModel):
    address: str
    house_name: str = ""
    phone: str = ""
    priority: int = 0
    lat: Optional[float] = None
    lon: Optional[float] = None

@app.post("/api/addresses")
def add_address(req: AddrReq, _=Depends(admin_only)):
    return ingest([req.dict()])

@app.delete("/api/addresses/{aid}")
def del_address(aid: int, _=Depends(admin_only)):
    with get_db() as db:
        db.execute("DELETE FROM route_stops WHERE address_id=? AND status!='COMPLETED'", (aid,))
        db.execute("DELETE FROM addresses WHERE id=? AND is_delivered=0", (aid,))
    return {"ok": True}

@app.post("/api/addresses/{aid}/revert")
def revert_address(aid: int, _=Depends(admin_only)):
    with get_db() as db:
        db.execute("UPDATE addresses SET is_delivered=0, delivered_at=NULL WHERE id=?", (aid,))
        db.execute("UPDATE route_stops SET status='PENDING', updated_at=? WHERE address_id=? AND status='COMPLETED'", (time.time(), aid))
    return {"ok": True}

@app.post("/api/addresses/{aid}/priority")
def toggle_priority(aid: int, priority: int = Form(...), _=Depends(admin_only)):
    with get_db() as db:
        db.execute("UPDATE addresses SET priority=? WHERE id=?", (1 if priority else 0, aid))
    return {"ok": True}

@app.post("/api/reset")
def reset_day(_=Depends(admin_only)):
    with get_db() as db:
        for t in ("route_stops", "routes", "zones", "addresses", "driver_logs"): db.execute(f"DELETE FROM {t}")
    return {"ok": True}

# ---------- Drivers ----------
@app.post("/api/drivers/{did}/active")
def set_active(did: int, active: bool = Form(...), _=Depends(admin_only)):
    with get_db() as db: db.execute("UPDATE users SET active=? WHERE id=? AND role='DRIVER'", (int(active), did))
    return {"ok": True}

class NewDriver(BaseModel):
    username: str
    password: str

class PwReq(BaseModel):
    password: str

@app.post("/api/drivers/{did}/password")
def reset_driver_pw(did: int, req: PwReq, _=Depends(admin_only)):
    with get_db() as db:
        db.execute("UPDATE users SET password=? WHERE id=? AND role='DRIVER'", (hash_pw(req.password), did))
    return {"ok": True}

@app.post("/api/drivers")
def add_driver(req: NewDriver, _=Depends(admin_only)):
    with get_db() as db:
        try: db.execute("INSERT INTO users (username,password,role) VALUES (?,?,'DRIVER')", (req.username.strip(), hash_pw(req.password)))
        except sqlite3.IntegrityError: raise HTTPException(400, "Username exists")
    return {"ok": True}

# ---------- Zones ----------
@app.post("/api/zones/auto")
def auto_zones(num_zones: int = Form(3), _=Depends(admin_only)):
    with get_db() as db:
        rows = db.execute("SELECT id,lat,lon FROM addresses WHERE is_delivered=0").fetchall()
        if not rows: raise HTTPException(400, "No pending addresses")
        drivers = [r["id"] for r in db.execute("SELECT id FROM users WHERE role='DRIVER' AND active=1")]
        df = pd.DataFrame([dict(r) for r in rows]); k = max(1, min(num_zones, len(df)))
        med_lat, med_lon = df["lat"].median(), df["lon"].median()
        inliers = df[(df["lat"].sub(med_lat).abs() < 0.5) & (df["lon"].sub(med_lon).abs() < 0.5)]
        fit_df = inliers if len(inliers) >= k else df
        km = KMeans(n_clusters=k, random_state=42, n_init=10).fit(fit_df[["lat", "lon"]])
        df["zone"] = km.predict(df[["lat", "lon"]])
        db.execute("DELETE FROM zones"); db.execute("UPDATE addresses SET zone_id=NULL")
        for z in range(k):
            sub = df[df["zone"] == z]
            hull = MultiPoint(list(zip(sub["lon"], sub["lat"]))).convex_hull
            poly = [list(c) for c in hull.exterior.coords] if hull.geom_type == "Polygon" else []
            cur = db.execute("INSERT INTO zones (name,color,polygon_json,driver_id) VALUES (?,?,?,?)",
                (f"Zone {z+1}", COLORS[z % len(COLORS)], json.dumps(poly), drivers[z % len(drivers)] if drivers else None))
            db.executemany("UPDATE addresses SET zone_id=? WHERE id=?", [(cur.lastrowid, int(i)) for i in sub["id"]])
    return {"ok": True}

class ManualZone(BaseModel):
    name: str
    color: str = "#9333ea"
    coordinates: list[list[float]]  # [lon, lat]
    driver_id: Optional[int] = None

@app.post("/api/zones/manual")
def manual_zone(req: ManualZone, _=Depends(admin_only)):
    if len(req.coordinates) < 3: raise HTTPException(400, "Polygon needs 3+ points")
    poly = Polygon(req.coordinates)
    if not poly.is_valid: raise HTTPException(400, "Invalid polygon")
    with get_db() as db:
        cur = db.execute("INSERT INTO zones (name,color,polygon_json,driver_id) VALUES (?,?,?,?)",
                         (req.name, req.color, json.dumps(req.coordinates), req.driver_id))
        for r in db.execute("SELECT id,lat,lon FROM addresses WHERE is_delivered=0").fetchall():
            if poly.contains(Point(r["lon"], r["lat"])):
                db.execute("UPDATE addresses SET zone_id=? WHERE id=?", (cur.lastrowid, r["id"]))
    return {"ok": True}

@app.post("/api/zones/{zid}/driver")
def zone_driver(zid: int, driver_id: Optional[int] = Form(None), _=Depends(admin_only)):
    with get_db() as db: db.execute("UPDATE zones SET driver_id=? WHERE id=?", (driver_id, zid))
    return {"ok": True}

@app.post("/api/zones/clear")
def clear_zones(_=Depends(admin_only)):
    with get_db() as db: db.execute("DELETE FROM zones"); db.execute("UPDATE addresses SET zone_id=NULL")
    return {"ok": True}

@app.post("/api/days/split")
def split_days(num_days: int = Form(4), _=Depends(admin_only)):
    with get_db() as db:
        rows = db.execute("SELECT id,lat,lon FROM addresses WHERE is_delivered=0").fetchall()
        if not rows: raise HTTPException(400, "No pending addresses")
        df = pd.DataFrame([dict(r) for r in rows])
        k = max(1, min(num_days, len(df)))
        df["day"] = KMeans(n_clusters=k, random_state=42, n_init=10).fit_predict(df[["lat", "lon"]]) + 1
        db.executemany("UPDATE addresses SET delivery_day=? WHERE id=?", [(int(d), int(i)) for i, d in zip(df["id"], df["day"])])
    return {"ok": True, "days": k}

@app.delete("/api/zones/{zid}")
def delete_zone(zid: int, _=Depends(admin_only)):
    with get_db() as db:
        db.execute("UPDATE addresses SET zone_id=NULL WHERE zone_id=?", (zid,))
        db.execute("DELETE FROM zones WHERE id=?", (zid,))
    return {"ok": True}

@app.delete("/api/drivers/{did}")
def delete_driver(did: int, _=Depends(admin_only)):
    with get_db() as db:
        has_active = db.execute("SELECT 1 FROM routes WHERE driver_id=? AND active=1", (did,)).fetchone()
        if has_active: raise HTTPException(400, "Driver has an active route; reset or re-optimize first")
        db.execute("UPDATE zones SET driver_id=NULL WHERE driver_id=?", (did,))
        db.execute("DELETE FROM users WHERE id=? AND role='DRIVER'", (did,))
    return {"ok": True}

@app.get("/api/export.csv")
def export_csv(_=Depends(admin_only)):
    import csv
    with get_db() as db:
        rows = db.execute("""
            SELECT a.id, a.address, a.phone, a.lat, a.lon, a.is_delivered, a.fail_count,
                   z.name AS zone_name, u.username AS driver_name,
                   rs.status AS stop_status, rs.note AS stop_note
            FROM addresses a
            LEFT JOIN zones z ON z.id=a.zone_id
            LEFT JOIN route_stops rs ON rs.address_id=a.id
            LEFT JOIN routes r ON r.id=rs.route_id AND (r.active=1 OR rs.status='COMPLETED')
            LEFT JOIN users u ON u.id=r.driver_id
            GROUP BY a.id
            ORDER BY a.id
        """).fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "address", "phone", "lat", "lon", "is_delivered", "fail_count", "zone", "driver", "stop_status", "note"])
    for r in rows:
        w.writerow([r["id"], r["address"], r["phone"], r["lat"], r["lon"], r["is_delivered"], r["fail_count"],
                    r["zone_name"] or "", r["driver_name"] or "", r["stop_status"] or "UNASSIGNED", r["stop_note"] or ""])
    return PlainTextResponse(buf.getvalue(), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=routedriver_report.csv"})

# ---------- Optimization ----------
def haversine(a, b):
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
    return 12742000 * math.asin(math.sqrt(h))

def duration_matrix(coords):
    raw = None
    try:
        s = ";".join(f"{lo},{la}" for la, lo in coords)
        r = requests.get(f"{OSRM}/table/v1/driving/{s}?annotations=duration", timeout=30).json()
        if r.get("code") == "Ok": raw = r["durations"]
    except Exception: pass
    n = len(coords)  # fallback: straight-line at ~30 km/h
    return [[0 if i == j else int(raw[i][j]) if raw and raw[i][j] is not None else int(haversine(coords[i], coords[j]) / 8.3)
             for j in range(n)] for i in range(n)]

def road_route(pts):
    try:
        s = ";".join(f"{lo},{la}" for la, lo in pts)
        rt = requests.get(f"{OSRM}/route/v1/driving/{s}?overview=full&geometries=geojson", timeout=30).json()["routes"][0]
        return [[la, lo] for lo, la in rt["geometry"]["coordinates"]], int(rt["distance"])
    except Exception:
        return [list(p) for p in pts], int(sum(haversine(pts[i], pts[i+1]) for i in range(len(pts) - 1)))

@app.post("/api/optimize")
def optimize(day: Optional[int] = Form(None), _=Depends(admin_only)):
    with get_db() as db:
        drivers = [dict(r) for r in db.execute("SELECT * FROM users WHERE role='DRIVER' AND active=1")]
        if day and day > 0:
            addrs = [dict(r) for r in db.execute("SELECT * FROM addresses WHERE is_delivered=0 AND delivery_day=?", (day,))]
        else:
            addrs = [dict(r) for r in db.execute("SELECT * FROM addresses WHERE is_delivered=0")]
        zone_driver = {z["id"]: z["driver_id"] for z in db.execute("SELECT id,driver_id FROM zones")}
        if not drivers or not addrs: raise HTTPException(400, "Need active drivers and undelivered addresses")
        nd, na = len(drivers), len(addrs); n = nd + na
        coords = [(d["lat"], d["lon"]) for d in drivers] + [(a["lat"], a["lon"]) for a in addrs]
        M = duration_matrix(coords)
        manager = pywrapcp.RoutingIndexManager(n + 1, nd, list(range(nd)), [n] * nd)  # node n = dummy end
        routing = pywrapcp.RoutingModel(manager)
        def cb(i, j):
            u, v = manager.IndexToNode(i), manager.IndexToNode(j)
            return 0 if v == n else (M[u][v] if u < n else 0) + SERVICE_SEC
        t = routing.RegisterTransitCallback(cb)
        routing.SetArcCostEvaluatorOfAllVehicles(t)
        routing.AddDimension(t, 0, 10 * 3600, True, "Time")
        routing.GetDimensionOrDie("Time").SetGlobalSpanCostCoefficient(100)  # balance workloads
        d_index = {d["id"]: i for i, d in enumerate(drivers)}
        for k, a in enumerate(addrs):
            idx = manager.NodeToIndex(nd + k)
            drv = zone_driver.get(a["zone_id"])
            if drv in d_index: routing.SetAllowedVehiclesForIndex([d_index[drv]], idx)  # respect zones
            routing.AddDisjunction([idx], 10_000_000 if a.get("priority") else 1_000_000)  # prioritize VIP stops
        p = pywrapcp.DefaultRoutingSearchParameters()
        p.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
        p.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
        p.time_limit.seconds = 8
        sol = routing.SolveWithParameters(p)
        if not sol: raise HTTPException(400, "Optimization failed")

        # keep delivered history; replace only unfinished work
        db.execute("UPDATE routes SET active=0")
        db.execute("DELETE FROM route_stops WHERE status!='COMPLETED'")
        planned = 0
        for di, d in enumerate(drivers):
            order, idx = [], routing.Start(di)
            while not routing.IsEnd(idx):
                node = manager.IndexToNode(idx)
                if nd <= node < n: order.append(addrs[node - nd])
                idx = sol.Value(routing.NextVar(idx))
            if not order: continue
            line, dist = road_route([(d["lat"], d["lon"])] + [(a["lat"], a["lon"]) for a in order])
            rid = db.execute("INSERT INTO routes (driver_id,polyline_json,total_distance_m,active,created) VALUES (?,?,?,1,?)",
                             (d["id"], json.dumps(line), dist, time.time())).lastrowid
            db.executemany("INSERT INTO route_stops (route_id,address_id,seq) VALUES (?,?,?)", [(rid, a["id"], s) for s, a in enumerate(order, 1)])
            planned += len(order)
    return {"planned": planned, "unassigned": na - planned}

# ---------- Delivery status ----------
class StatusReq(BaseModel):
    status: str   # COMPLETED | FAILED | PENDING (admin undo)
    note: str = ""

@app.post("/api/stops/{sid}/status")
def stop_status(sid: int, req: StatusReq, u=Depends(current_user)):
    if req.status not in ("COMPLETED", "FAILED", "PENDING"): raise HTTPException(400, "Bad status")
    with get_db() as db:
        s = db.execute("SELECT rs.*, r.driver_id FROM route_stops rs JOIN routes r ON r.id=rs.route_id WHERE rs.id=?", (sid,)).fetchone()
        if not s: raise HTTPException(404, "Stop not found")
        if u["role"] != "ADMIN" and s["driver_id"] != u["id"]: raise HTTPException(403, "Not your stop")
        if s["status"] == "COMPLETED" and u["role"] != "ADMIN": return {"ok": True}  # permanent lock (idempotent for offline retries)
        if req.status == "PENDING" and u["role"] != "ADMIN": raise HTTPException(403, "Admin only")
        db.execute("UPDATE route_stops SET status=?,note=?,updated_at=? WHERE id=?", (req.status, req.note, time.time(), sid))
        if req.status == "COMPLETED": db.execute("UPDATE addresses SET is_delivered=1,delivered_at=? WHERE id=?", (time.time(), s["address_id"]))
        elif req.status == "FAILED": db.execute("UPDATE addresses SET fail_count=fail_count+1 WHERE id=?", (s["address_id"],))
        else: db.execute("UPDATE addresses SET is_delivered=0,delivered_at=NULL WHERE id=?", (s["address_id"],))
        addr_row = db.execute("SELECT address FROM addresses WHERE id=?", (s["address_id"],)).fetchone()
        addr_txt = addr_row["address"] if addr_row else f"Stop #{sid}"
        detail = f"{addr_txt}" + (f" ({req.note})" if req.note else "")
        log_driver(db, s["driver_id"], req.status, detail if u["role"] == "DRIVER" else f"[Admin] {detail}")
        if req.status == "COMPLETED":
            rem = db.execute("SELECT COUNT(*) FROM route_stops rs JOIN routes r ON r.id=rs.route_id WHERE r.driver_id=? AND r.active=1 AND rs.status!='COMPLETED'", (s["driver_id"],)).fetchone()[0]
            if rem == 0:
                tot = db.execute("SELECT COUNT(*) FROM route_stops rs JOIN routes r ON r.id=rs.route_id WHERE r.driver_id=? AND r.active=1", (s["driver_id"],)).fetchone()[0]
                if tot > 0:
                    log_driver(db, s["driver_id"], "ALL_DONE", f"All {tot} deliveries completed!")
    return {"ok": True}
