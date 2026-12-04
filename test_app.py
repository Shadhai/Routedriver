"""
Verification suite for RouteDriver.  Run from the project folder:

    pip install -r requirements-dev.txt
    pytest -v

No internet needed: OSRM and Nominatim are mocked (OSRM failure also exercises
the straight-line fallback). Every test gets its own empty SQLite database.
"""
import importlib, re, sys, types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent


# ---------------------------------------------------------------- fixtures
class FakeGeo:
    def __init__(self, *a, **k): pass
    def geocode(self, addr, timeout=10):
        if "nowhere" in addr.lower(): return None
        return types.SimpleNamespace(latitude=16.51, longitude=80.65)


@pytest.fixture
def mod(tmp_path, monkeypatch):
    pytest.importorskip("fastapi"); pytest.importorskip("ortools"); pytest.importorskip("shapely")
    monkeypatch.setenv("DB_FILE", str(tmp_path / "t.db"))
    monkeypatch.setenv("ADMIN_PASSWORD", "adminpw")
    monkeypatch.setenv("DRIVER_PASSWORD", "drvpw")
    monkeypatch.syspath_prepend(str(ROOT))
    sys.modules.pop("app", None)
    m = importlib.import_module("app")
    def no_network(*a, **k): raise ConnectionError("network disabled in tests")
    monkeypatch.setattr(m.requests, "get", no_network)   # forces haversine fallback
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    monkeypatch.setattr(m, "Nominatim", FakeGeo)
    return m


@pytest.fixture
def client(mod):
    from fastapi.testclient import TestClient
    return TestClient(mod.app)


def auth(client, user="admin", pw="adminpw"):
    r = client.post("/api/login", json={"username": user, "password": pw})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


@pytest.fixture
def admin(client): return auth(client)
@pytest.fixture
def d1(client): return auth(client, "driver1", "drvpw")
@pytest.fixture
def d2(client): return auth(client, "driver2", "drvpw")


# two well-separated clusters of 3 addresses each
CSV = (
    "address,phone,lat,lon\n"
    "A1,111,16.500,80.640\nA2,222,16.501,80.641\nA3,333,16.502,80.642\n"
    "B1,444,16.600,80.740\nB2,555,16.601,80.741\nB3,666,16.602,80.742\n"
)

def upload(client, admin, text=CSV, replace="false"):
    return client.post("/api/addresses/upload", headers=admin, data={"replace": replace},
                       files={"file": ("a.csv", text.encode(), "text/csv")})

def seed(client, admin, zones=2):
    assert upload(client, admin).json()["added"] == 6
    assert client.post("/api/zones/auto", headers=admin, data={"num_zones": zones}).status_code == 200
    r = client.post("/api/optimize", headers=admin); assert r.status_code == 200, r.text
    return r.json()

def state(client, h): return client.get("/api/state", headers=h).json()


# ---------------------------------------------------------------- auth & roles
def test_login_ok_and_bad_password(client):
    assert client.post("/api/login", json={"username": "admin", "password": "nope"}).status_code == 401
    assert client.post("/api/login", json={"username": "ghost", "password": "x"}).status_code == 401
    assert auth(client)["Authorization"].startswith("Bearer ")

def test_passwords_are_hashed(mod):
    with mod.get_db() as db:
        pw = db.execute("SELECT password FROM users WHERE username='admin'").fetchone()[0]
    assert "adminpw" not in pw and "$" in pw

def test_endpoints_require_login(client):
    assert client.get("/api/state").status_code == 401
    assert client.post("/api/optimize").status_code == 401
    assert client.post("/api/drivers/gps", json={"lat": 1, "lon": 1}).status_code == 401

def test_driver_cannot_use_admin_endpoints(client, d1):
    assert client.post("/api/optimize", headers=d1).status_code == 403
    assert client.post("/api/reset", headers=d1).status_code == 403
    assert client.post("/api/zones/auto", headers=d1, data={"num_zones": 2}).status_code == 403
    assert upload(client, d1).status_code == 403


# ---------------------------------------------------------------- addresses
def test_upload_dedupes_and_geocodes(client, admin):
    csv = "Address,Phone,Lat,Lon\nX1,1,16.5,80.6\nx1,1,16.5,80.6\n1 Main St,,,\nNowhere Land,,,\n"
    r = upload(client, admin, csv).json()
    assert r["added"] == 2                      # X1 once + geocoded Main St
    assert r["failed"] == ["Nowhere Land"]
    assert len(state(client, admin)["addresses"]) == 2

def test_upload_requires_address_column(client, admin):
    assert upload(client, admin, "name,lat\nfoo,1\n").status_code == 400

def test_replace_wipes_old_data(client, admin):
    upload(client, admin)
    upload(client, admin, "address,lat,lon\nOnly,16.5,80.6\n", replace="true")
    assert len(state(client, admin)["addresses"]) == 1


# ---------------------------------------------------------------- zones
def test_manual_zone_validation_and_assignment(client, admin):
    upload(client, admin)
    assert client.post("/api/zones/manual", headers=admin,
                       json={"name": "bad", "coordinates": [[0, 0], [1, 1]]}).status_code == 400
    # square (lon,lat) around cluster A only
    sq = [[80.63, 16.49], [80.65, 16.49], [80.65, 16.51], [80.63, 16.51]]
    assert client.post("/api/zones/manual", headers=admin, json={"name": "A", "coordinates": sq}).status_code == 200
    zoned = [a for a in state(client, admin)["addresses"] if a["zone_id"]]
    assert sorted(a["address"] for a in zoned) == ["A1", "A2", "A3"]


# ---------------------------------------------------------------- optimization
def test_optimize_with_no_data_is_400(client, admin):
    assert client.post("/api/optimize", headers=admin).status_code == 400

def test_every_address_is_routed_exactly_once(client, admin):
    res = seed(client, admin)
    assert res["planned"] == 6 and res["unassigned"] == 0
    stops = state(client, admin)["stops"]
    assert sorted(s["address"] for s in stops) == ["A1", "A2", "A3", "B1", "B2", "B3"]
    for drv in {s["driver_id"] for s in stops}:           # sequence numbers run 1..n per driver
        seqs = sorted(s["seq"] for s in stops if s["driver_id"] == drv)
        assert seqs == list(range(1, len(seqs) + 1))

def test_zone_driver_assignment_is_respected(client, admin):
    seed(client, admin)
    st = state(client, admin)
    zone_driver = {z["id"]: z["driver_id"] for z in st["zones"]}
    addr_zone = {a["id"]: a["zone_id"] for a in st["addresses"]}
    for s in st["stops"]:
        assert s["driver_id"] == zone_driver[addr_zone[s["address_id"]]]

def test_inactive_driver_gets_no_route(client, admin):
    upload(client, admin)
    for did in (3, 4):  # ids: admin=1, driver1=2, driver2=3, driver3=4 -> deactivate driver2 & driver3
        client.post(f"/api/drivers/{did}/active", headers=admin, data={"active": "false"})
    client.post("/api/optimize", headers=admin)
    assert {s["driver_name"] for s in state(client, admin)["stops"]} == {"driver1"}


# ---------------------------------------------------------------- driver view
def test_driver_sees_only_own_stops_and_no_admin_data(client, admin, d1, d2):
    seed(client, admin)
    s1, s2 = state(client, d1), state(client, d2)
    assert s1["stops"] and all(s["driver_name"] == "driver1" for s in s1["stops"])
    assert all(s["driver_name"] == "driver2" for s in s2["stops"])
    assert s1["addresses"] == [] and s1["zones"] == [] and len(s1["drivers"]) == 1

def test_gps_updates_own_position(client, admin, d1):
    assert client.post("/api/drivers/gps", headers=d1, json={"lat": 17.1, "lon": 81.2}).status_code == 200
    me = next(d for d in state(client, admin)["drivers"] if d["username"] == "driver1")
    assert (me["lat"], me["lon"]) == (17.1, 81.2) and me["last_seen"] > 0


# ---------------------------------------------------------------- delivery locking
def first_stop(client, h): return next(s for s in state(client, h)["stops"] if s["status"] == "PENDING")

def test_delivered_is_permanently_locked(client, admin, d1):
    seed(client, admin)
    sid = first_stop(client, d1)["id"]
    assert client.post(f"/api/stops/{sid}/status", headers=d1, json={"status": "COMPLETED"}).status_code == 200
    # driver can't undo, and a duplicate (offline retry) is harmless
    assert client.post(f"/api/stops/{sid}/status", headers=d1, json={"status": "PENDING"}).status_code == 200
    assert client.post(f"/api/stops/{sid}/status", headers=d1, json={"status": "FAILED"}).status_code == 200
    st = next(s for s in state(client, d1)["stops"] if s["id"] == sid)
    assert st["status"] == "COMPLETED"
    # admin can undo
    client.post(f"/api/stops/{sid}/status", headers=admin, json={"status": "PENDING"})
    assert next(s for s in state(client, admin)["stops"] if s["id"] == sid)["status"] == "PENDING"

def test_driver_cannot_touch_other_drivers_stop(client, admin, d1, d2):
    seed(client, admin)
    other = first_stop(client, d2)["id"]
    assert client.post(f"/api/stops/{other}/status", headers=d1, json={"status": "COMPLETED"}).status_code == 403

def test_invalid_status_rejected(client, admin, d1):
    seed(client, admin)
    sid = first_stop(client, d1)["id"]
    assert client.post(f"/api/stops/{sid}/status", headers=d1, json={"status": "LOL"}).status_code == 400


# ---------------------------------------------------------------- mid-day re-optimization
def test_reoptimize_keeps_delivered_and_never_reroutes_them(client, admin, d1):
    seed(client, admin)
    done = first_stop(client, d1)
    client.post(f"/api/stops/{done['id']}/status", headers=d1, json={"status": "COMPLETED"})
    r = client.post("/api/optimize", headers=admin); assert r.status_code == 200
    assert r.json()["planned"] == 5                              # delivered one excluded
    stops = state(client, admin)["stops"]
    locked = [s for s in stops if s["address"] == done["address"]]
    assert len(locked) == 1 and locked[0]["status"] == "COMPLETED"   # history preserved, not duplicated

def test_failed_stop_is_replanned(client, admin, d1):
    seed(client, admin)
    bad = first_stop(client, d1)
    client.post(f"/api/stops/{bad['id']}/status", headers=d1, json={"status": "FAILED", "note": "Not home"})
    addr = next(a for a in state(client, admin)["addresses"] if a["id"] == bad["address_id"])
    assert addr["is_delivered"] == 0 and addr["fail_count"] == 1
    assert client.post("/api/optimize", headers=admin).json()["planned"] == 6
    again = [s for s in state(client, admin)["stops"] if s["address_id"] == bad["address_id"]]
    assert len(again) == 1 and again[0]["status"] == "PENDING"

def test_everything_delivered_then_optimize_is_400(client, admin, d1, d2):
    seed(client, admin)
    for h in (d1, d2):
        for s in state(client, h)["stops"]:
            client.post(f"/api/stops/{s['id']}/status", headers=h, json={"status": "COMPLETED"})
    assert client.post("/api/optimize", headers=admin).status_code == 400


# ---------------------------------------------------------------- misc backend
def test_haversine_sanity(mod):
    assert mod.haversine((0, 0), (0, 0)) == pytest.approx(0)
    assert mod.haversine((0, 0), (0, 1)) == pytest.approx(111_195, rel=0.01)  # 1 degree at equator

def test_pwa_endpoints(client):
    m = client.get("/manifest.json").json()
    assert m["display"] == "standalone" and m["icons"][0]["src"] == "/icon.svg"
    assert "addEventListener" in client.get("/sw.js").text
    assert client.get("/icon.svg").headers["content-type"].startswith("image/svg")
    assert "address" in client.get("/api/template.csv").text
    assert client.get("/").status_code == 200

def test_reset_clears_everything(client, admin):
    seed(client, admin)
    client.post("/api/reset", headers=admin)
    st = state(client, admin)
    assert st["addresses"] == [] and st["stops"] == [] and st["zones"] == []


# ---------------------------------------------------------------- frontend static checks
# (these need no server and caught the original truncated-JS problem)
HTML = (ROOT / "index.html").read_text(encoding="utf-8")
SCRIPT = HTML[HTML.index("<script>", HTML.index("id=\"map\"")):HTML.rindex("</script>")]

def test_every_inline_handler_is_defined():
    names = set(re.findall(r'on(?:click|change)="(\w+)\(', HTML))
    assert names, "no handlers found?"
    missing = [n for n in names if not re.search(rf"(function\s+{n}\b|(?:const|let)\s+{n}\s*=)", SCRIPT)]
    assert not missing, f"handlers referenced in HTML but not defined: {missing}"

def test_script_is_not_truncated():
    for a, b in ("{}", "()", "[]"):
        assert SCRIPT.count(a) == SCRIPT.count(b), f"unbalanced {a}{b} - file cut off?"
    assert HTML.rstrip().endswith("</html>")

def test_frontend_calls_only_existing_endpoints(mod):
    routes = {r.path for r in mod.app.routes}
    for path in set(re.findall(r"""['"`](/api/[\w/.\-${}]+)""", SCRIPT)):
        norm = re.sub(r"\$\{[^}]+\}", "x", path)
        ok = any(re.fullmatch(re.sub(r"\{\w+\}", r"[^/]+", rt), norm) for rt in routes)
        assert ok, f"frontend calls {path} but backend has no such route"
