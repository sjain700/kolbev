# Kolbev / Molbev Marina Electrification Simulator

Discrete-event marina charging simulator, FastAPI + Pydantic v2 backend, and interactive browser prototypes for modeling autonomous mobile marine charging fleets (floating USVs and wheeled dock robots) against traditional fixed-wired pier installations.

## Repository Structure

```text
kolbev/
├── backend/
│   ├── __init__.py
│   ├── app.py                # FastAPI REST API (8 /api/v1 endpoints), error handlers, static frontend mount
│   ├── models.py             # Pydantic v2 schemas, confirmed Nov 4 hardware defaults, priority guardrails
│   ├── weather.py            # Cached Open-Meteo weather/solar client & Synthetic AIS demand forecast
│   └── simulator.py          # Haversine GeoJSON math, discrete-event sim core, Pareto fleet optimizer
├── frontend/
│   ├── index.html            # Prototype launcher page
│   ├── molbev_simulator_ui_v2.html                 # Interactive Simulator UI v2 (Priority modes, CAPEX, Sankey)
│   ├── marina_intelligence_orchestrator_dashboard.html  # Orchestrator Dashboard v1 (Map, charts, CO2 ledger)
│   └── molbev_visual_working_simulation.html       # 10-boat animated top-down marina visualizer
├── tests/
│   └── test_simulator.py     # Unit tests for all 8 endpoints, Sankey conservation, CAPEX, and Pareto sweep
├── Dockerfile                # Container image ready for Google Cloud Run
└── requirements.txt          # Python dependencies
```

## Quick Start

### 1. Run the Backend & Dashboards Together (FastAPI + Uvicorn)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn backend.app:app --reload --port 8000
```

- **Prototype Launcher & Dashboards:** `http://localhost:8000/`
- **Interactive Swagger UI:** `http://localhost:8000/docs`

### 2. Run Without Installing Dependencies (Zero-Dependency Smoke Check)

`backend/` includes a lightweight stdlib fallback so you can run the CLI simulation and full unit test suite without installing external packages first:

```bash
# Run the unit test suite
python3 -m unittest discover -s tests -v

# Run the 7-day CLI simulation & Pareto comparison for Marina Enge
python3 -m backend.app

# Serve the static HTML prototypes directly
python3 -m http.server 8765 --directory frontend
```

## API Endpoints (`/api/v1`)

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/v1/marinas` | List configured marinas (Marina Enge, Port de Cap d'Ail, custom) with Haversine pier lengths. |
| `GET` | `/api/v1/marinas/{marina_id}` | Return full `MarinaProfile`, GeoJSON piers/pontoons, tariffs, and boat classes. |
| `POST` | `/api/v1/marinas` | Validate GeoJSON, compute pier length, and save a custom marina. |
| `GET` | `/api/v1/marinas/{marina_id}/weather` | Fetch cached Open-Meteo hourly weather/solar and USV safety pause flags (`30 km/h` wind, `5 m` wave). |
| `GET` | `/api/v1/marinas/{marina_id}/forecast` | Return 7-day hourly predicted boat arrivals and kWh demand (Synthetic AIS Replay v1). |
| `POST` | `/api/v1/simulations` | Run the hourly discrete-event simulator (`sim core`) and return KPIs, CAPEX, CO₂e, Sankey, and Tri-State series. |
| `GET` | `/api/v1/simulations/{run_id}` | Retrieve a cached simulation result by ID. |
| `GET` | `/api/v1/marinas/{marina_id}/pareto` | Return optimal fleet recipes across all 3 priority modes plus the non-dominated Pareto frontier. |

## Cloud Run Deployment

```bash
gcloud run deploy kolbev-simulator \
  --source . \
  --region europe-west6 \
  --allow-unauthenticated
```
