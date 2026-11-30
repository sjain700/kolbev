# Kolbev / Molbev Marina Electrification Simulator

Discrete-event marina charging simulator, FastAPI + Pydantic v2 backend, and interactive browser prototypes for modeling autonomous mobile marine charging fleets (floating USVs and wheeled dock robots) against traditional fixed-wired pier installations.

## Repository Structure

```text
kolbev/
├── backend/
│   ├── __init__.py
│   └── app.py                # FastAPI + Pydantic v2 API, Haversine GeoJSON math, 168-hour sim core
├── frontend/
│   ├── index.html            # Prototype launcher page
│   ├── molbev_simulator_ui_v2.html                 # Interactive Simulator UI v2 (Priority modes, CAPEX, Sankey)
│   ├── marina_intelligence_orchestrator_dashboard.html  # Orchestrator Dashboard v1 (Map, charts, CO2 ledger)
│   └── molbev_visual_working_simulation.html       # 10-boat animated top-down marina visualizer
├── tests/
│   └── test_simulator.py     # Unit tests for simulator physics, GeoJSON length, CAPEX, and Pareto tiers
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

`backend/app.py` includes a stdlib fallback so you can run the 7-day pilot marina simulations or serve the static dashboards immediately:

```bash
# Run the 7-day CLI simulation for Marina Enge & Port de Cap d'Ail
python3 -m backend.app

# Run the unit test suite
python3 -m unittest discover -s tests -v

# Serve the static HTML prototypes directly
python3 -m http.server 8765 --directory frontend
```

## API Endpoints

| Method | Endpoint | Purpose |
| :--- | :--- | :--- |
| `GET` | `/api/v1/marinas` | List configured marinas (Marina Enge, Port de Cap d'Ail) with Haversine pier cable lengths. |
| `POST` | `/api/v1/marinas/onboard` | Validate and register a custom marina GeoJSON profile. |
| `POST` | `/api/v1/simulate` | Run the hourly discrete-event simulator (`sim core`) and return KPIs, CAPEX savings, CO₂e offset, and hourly series. |
| `GET` | `/api/v1/marinas/{marina_id}/pareto-recommendations` | Evaluate candidate fleet sizing tiers for comparison cards and Pareto frontiers. |

## Cloud Run Deployment

```bash
gcloud run deploy kolbev-simulator \
  --source . \
  --region europe-west6 \
  --allow-unauthenticated
```
