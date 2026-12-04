# RouteDriver

**100% Cost-Free Delivery Route Optimization & Live Driver Dispatch PWA**

RouteDriver is a lightweight, full-stack dispatch and mobile-first driver app built with **FastAPI**, **Google OR-Tools**, **OpenStreetMap / Leaflet**, **Nominatim**, **OSRM**, and **SQLite**—with zero paid APIs or subscriptions.

---

## Key Features

### Admin Dashboard
- **Unified Login**: Single sign-in screen for both Admins and Drivers with isolated per-tab sessions (`sessionStorage`).
- **CSV & Manual Address Ingestion**:
  - Upload CSVs with automatic deduplication, `house_name` / landmark, `phone`, and `lat`/`lon`.
  - Automatic free geocoding via **Nominatim** when coordinates are omitted.
  - Paste **Google Maps** (`maps.app.goo.gl`, `?q=`, `@lat,lon`) or **OpenStreetMap** links directly to extract coordinates.
- **Multi-Day & Zone Planning**:
  - **Split into Days**: Cluster pending deliveries into balanced day batches (`Day 1..N`) using K-Means.
  - **Auto-Split Zones** or **Draw Polygons** directly on the map and assign zones to specific drivers.
- **OR-Tools Route Optimization**:
  - Computes road-network duration matrices via **OSRM** (with Haversine straight-line fallback).
  - Balances workloads across active drivers and respects zone assignments.
  - Mid-day re-optimization keeps completed stops locked and starts from each driver's live GPS.
- **Live Monitoring & Reports**:
  - Color-coded routes and live driver GPS pins on the map.
  - **Logs** tab with driver completion bar graphs, `ALL_DONE` alerts, and filterable activity history.
  - Undo/revert delivered or deleted addresses, reset driver passwords, and **Export CSV Report**.

### Driver Mobile PWA
- **Installable App**: Install directly on Android, iOS, or Desktop via **Download / Install App** (`/manifest.json` + `/sw.js`).
- **Live GPS & Wake-Lock**: Streams driver location to the dispatcher and keeps the screen awake.
- **Offline-Safe Queue**: Delivery updates (`Delivered ✓` / `Failed`) queue locally when offline and auto-sync when back online.
- **Turn-by-Turn Navigation**: One-tap Google Maps navigation for individual stops or the next 9 stops in a batch, plus quick-tap **Failed** reason picker.

---

## Quick Start (Local)

```bash
pip install -r requirements.txt
uvicorn app:app --reload
```

Open `http://127.0.0.1:8000` in your browser.

- **Default Admin**: `admin` / `admin123`
- **Default Drivers**: `driver1`, `driver2`, `driver3` / `1234`

---

## Deploy to the Cloud (24/7 + Mobile HTTPS)

### Option 1: Render.com (Free Tier)
1. Push this repository to GitHub.
2. On [Render](https://render.com), click **New → Blueprint** (uses [render.yaml](render.yaml)) or **New → Web Service**:
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `uvicorn app:app --host 0.0.0.0 --port $PORT`
3. Open your `https://...onrender.com` URL on mobile and tap **📲 Download / Install App**.

### Option 2: Docker (Fly.io / Railway / Koyeb)
```bash
docker build -t routedriver .
docker run -p 8000:8000 routedriver
```

---

## CSV Format

```csv
address,house_name,phone,lat,lon
12-1-5 Benz Circle Vijayawada,X House,9876543210,16.4971,80.6540
MG Road Labbipet Vijayawada,Sai Nilayam,9876543211,,
```

---

## Run Tests

```bash
pip install -r requirements-dev.txt
pytest -v
```
