# NeuralRoots – Sell Smart, Not Fast (Backend)

Python Flask backend for **NeuralRoots**, powered by **MongoDB Atlas** (PyMongo connection pooling), exact market comparison and Sell Now vs. Wait calculations, What-If simulations, and Google Gemini AI (text + push-to-talk voice) integration.

## Project Structure

```text
backend/
├── app.py                  # Flask application entrypoint
├── config.py               # Environment-based configuration
├── Procfile                # Render / Gunicorn start command
├── requirements.txt        # Production Python dependencies
├── .env.example            # Environment variable template
├── data/
│   └── agmarknet_mandi_prices.csv  # Imported AGMARKNET CSV dataset (read-only)
├── scripts/
│   └── import_mandi_csv.py     # Idempotent CLI importer for AGMARKNET CSVs
├── database/
│   └── db.py               # Pooled PyMongo client, indexes, & seed data
├── routes/
│   ├── crop_routes.py
│   ├── crop_session_routes.py # Conversational Gemini voice/text crop interview APIs
│   ├── mandi_routes.py     # AGMARKNET mandi prices & location filter APIs
│   ├── market_routes.py
│   ├── recommendation_routes.py
│   ├── ai_routes.py
│   ├── voice_routes.py
│   └── simulation_routes.py
├── services/
│   ├── calculation_service.py  # 1:1 port of frontend calculations.js
│   ├── crop_session_service.py # 9-step stateful interview, extraction & confirmation
│   ├── mandi_import_service.py # CSV parsing, normalization, dedup & upsert
│   ├── mandi_service.py        # Mandi price queries & net-earnings breakdown
│   ├── market_service.py       # MongoDB queries + Pandas analytics
│   ├── recommendation_service.py
│   ├── gemini_service.py       # Official google-genai SDK integration
│   └── voice_service.py        # Audio validation, temp-file handling, Gemini audio
├── utils/
│   ├── validators.py
│   └── formatters.py
└── tests/
    ├── conftest.py
    ├── test_calculations.py      # Includes Node.js parity tests against calculations.js
    ├── test_api.py               # MongoDB collection, API, Gemini & voice tests
    ├── test_crop_session.py      # 9-step conversational voice/text interview tests
    ├── test_mandi_integration.py # CSV import, dedup, mandi API & comparison tests
    └── test_unified_integration.py # 23-mandi directory, history, dashboard & no-fake-data tests
```

## MongoDB Atlas Collections

1. `farmers` — Minimal farmer details (`location`, `preferredLanguage`, `createdAt`)
2. `crops` — Reference crop metadata (`recordType: "reference"`) and farmer crop submissions (`recordType: "submission"`, `farmerRef`, `quantity`, `qualityGrade`, `harvestDate`, `storageAvailability`)
3. `markets` — Market metadata, crop price factors, transport parameters, and `dataSource: "sample"`
4. `recommendations` — Saved market comparisons + Sell Now vs. Wait decisions (`cropId`, `recommendedMarket`, `netProceeds`, `sellNowVsWait`, `aiExplanation`, `createdAt`)
5. `simulations` — What-If simulator inputs, baseline, and calculated results
6. `chat_history` — Typed and voice AI questions, answers, language, and timestamps
7. `comparison_history` — Full market comparison snapshots with `ObjectId` references
8. `mandi_prices` — Imported AGMARKNET mandi market price records with compound unique index preventing duplicates (`stateKey`, `districtKey`, `marketKey`, `commodityKey`, `varietyKey`, `gradeKey`, `arrivalDate`)
9. `crop_interview_sessions` — Stateful 9-step Gemini AI conversational crop-intake sessions (`sessionId`, `language`, `status`, `collectedFields`, `fieldSources`, `skippedOptionalFields`, `messages`, `updatedAt`)

## Importing / Updating AGMARKNET CSV Data

The importer never modifies or deletes the original CSV file and is safe to run multiple times without creating duplicate records.

```powershell
cd backend
# Dry-run validation without writing to MongoDB
.venv\Scripts\python.exe scripts/import_mandi_csv.py --csv data/agmarknet_mandi_prices.csv --dry-run

# Import into MongoDB Atlas (uses MONGODB_URI & MONGODB_DATABASE from backend/.env)
.venv\Scripts\python.exe scripts/import_mandi_csv.py --csv data/agmarknet_mandi_prices.csv

# Import an updated CSV file downloaded elsewhere
.venv\Scripts\python.exe scripts/import_mandi_csv.py --csv "C:\path\to\updated_agmarknet.csv"
```

## Local Setup Instructions

### 1. Prerequisites
- **Python 3.10+**
- **MongoDB Atlas** cluster (free M0 tier works)
- **Node.js** (optional, for running the JS-vs-Python calculation parity test)

### 2. Virtual Environment & Dependencies

```powershell
cd backend
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

### 3. MongoDB Atlas Setup

1. Create a free cluster in [MongoDB Atlas](https://www.mongodb.com/atlas).
2. Under **Database Access**, create a database user with `readWrite` permission on the `neuralroots` database.
3. Under **Network Access**, add your local IP address (for development) or Render's outbound IPs (for production).
4. Under **Database → Connect → Drivers**, copy your SRV connection string (`mongodb+srv://...`).

### 4. Environment Variables

Copy `.env.example` to `.env` (never commit `.env`):

```powershell
copy .env.example .env
```

Required variables in `backend/.env`:
- `MONGODB_URI`: Your MongoDB Atlas SRV connection string (`mongodb+srv://...`)
- `MONGODB_DATABASE`: `neuralroots`
- `GEMINI_API_KEY`: Your Google AI Studio API key
- `GEMINI_MODEL`: `gemini-3.5-flash-lite` (configurable)
- `CORS_ORIGINS`: Allowed frontend origins (e.g. `http://localhost:5173,https://your-user.github.io`)
- `PORT`: `5000` locally (Render sets `PORT` automatically)

### 5. Run Locally

Collections, indexes, and the 6 crops + 5 markets are automatically initialized on startup:

```powershell
python app.py
```

## Render Deployment Instructions

1. Push the repository to GitHub (ensure `.env` is ignored via `.gitignore`).
2. Create a new **Web Service** on [Render](https://render.com) pointing to the `backend/` root directory.
3. Set **Build Command**:
   ```bash
   pip install -r requirements.txt
   ```
4. Set **Start Command**:
   ```bash
   gunicorn app:app --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 60
   ```
5. Add **Environment Variables** in Render Dashboard:
   - `MONGODB_URI` = `mongodb+srv://...`
   - `MONGODB_DATABASE` = `neuralroots`
   - `GEMINI_API_KEY` = `...`
   - `GEMINI_MODEL` = `gemini-3.5-flash-lite`
   - `CORS_ORIGINS` = `https://<your-github-username>.github.io`
6. In **MongoDB Atlas → Network Access**, allow Render's outbound IP addresses (or `0.0.0.0/0` only if dynamic IPs are required, keeping strong DB user credentials).
7. In the React frontend (`Agriculture.fend`), set:
   ```env
   VITE_API_BASE_URL=https://your-backend.onrender.com
   ```

## API Endpoints

| Method | Endpoint | Description |
| --- | --- | --- |
| `GET` | `/api/health` | Health check, MongoDB connection status, and Gemini status |
| `GET` | `/api/crops` | List all crops, quality grades, and storage options |
| `GET` | `/api/crops/<id>` | Get metadata and price history for a single crop |
| `POST` | `/api/crops` | Add a new custom crop |
| `POST` | `/api/crops/details` | Save farmer & crop submission, compute comparison, save history |
| `GET` | `/api/dashboard/summary` | Real MongoDB counts, mandi dataset summary, directory counts & explicit `unavailableStats` |
| `GET` | `/api/mandi/summary` | Mandi dataset counts, date range, freshness, and source metadata |
| `GET` | `/api/mandi/directory` | Unified 23 verified mapped yards + 9 unmapped AP yards + imported DB prices (`?state=`, `?district=`, `?crop=`, `?includeUnmapped=`) |
| `GET` | `/api/mandi/markets/<marketId>` | Full mandi details including provenance and all latest commodity prices at that yard |
| `GET` | `/api/mandi/commodities` | Available AGMARKNET commodities with min/max/avg modal prices |
| `GET` | `/api/mandi/locations` | Available states, districts, and markets (optional `?state=`, `?district=`, `?crop=`) |
| `GET` | `/api/mandi/states` | Available states |
| `GET` | `/api/mandi/districts` | Available districts (optional `?state=`) |
| `GET` | `/api/mandi/markets` | Available mandi markets enriched with verified coordinates where mapped (optional `?state=`, `?district=`) |
| `GET` | `/api/mandi/prices` | Filtered, paginated mandi prices (`crop`, `state`, `district`, `market`, `date`, `dateFrom`, `dateTo`, `latestOnly`) |
| `GET` | `/api/mandi/prices/crop/<cropId>` | Crop-specific mandi prices |
| `GET` | `/api/mandi/prices/history` | Actual multi-day historical price series only (`hasHistory: false` when < 2 dates exist) |
| `GET` | `/api/mandi/prices/latest` | Latest available price for a crop and market (`?crop=&market=`) |
| `GET` | `/api/assistant/status` | Gemini readiness status & available features (`configured`, `manualFormAvailable: true`, never leaks API key) |
| `GET` | `/api/markets` | List seeded markets (optional `?type=` filter) plus `mandiSummary` |
| `POST` | `/api/markets/compare` | Compare & rank markets (`sortBy`, `marketType`, `waitDays`) |
| `POST` | `/api/recommendations` | Generate & save Sell Now vs. Wait recommendation |
| `POST` | `/api/recommendations/sell-decision` | Compute Sell Now vs. Wait analysis |
| `POST` | `/api/simulator/calculate` | Compute What-If scenario vs. baseline (`save: true` stores in `simulations`) |
| `GET` | `/api/history` | Retrieve recent comparison history |
| `GET` | `/api/history/<id>` | Retrieve full saved breakdown by MongoDB `ObjectId` |
| `POST` | `/api/assistant/chat` | Ask Gemini a typed question & persist to `chat_history` |
| `GET` | `/api/assistant/history` | Retrieve recent AI chat history |
| `POST` | `/api/assistant/analyze` | Get structured Gemini market comparison analysis |
| `POST` | `/api/assistant/explain-recommendation` | Get personalized Gemini explanation of top recommendation |
| `POST` | `/api/assistant/voice` | Upload `multipart/form-data` audio, returns transcript, answer & saves to `chat_history` |
| `POST` | `/api/assistant/crop-session/start` | Start a 9-step Gemini guided crop interview (`language`, optional `initialFormData`) |
| `POST` | `/api/assistant/crop-session/message` | Submit one voice (`multipart/form-data`) or text turn; extracts fields, returns next question & TTS metadata |
| `GET` | `/api/assistant/crop-session/<sessionId>` | Retrieve full interview state, real-time `formFields`, `progress`, and `submission` preview |
| `PATCH` | `/api/assistant/crop-session/<sessionId>` | Sync manual form edits (`fields`, optional `clearFields`) so AI preserves them |
| `POST` | `/api/assistant/crop-session/<sessionId>/repeat` | Replay the latest question & TTS metadata without advancing state |
| `POST` | `/api/assistant/crop-session/<sessionId>/confirm` | Explicitly confirm & transfer details into the existing Sell My Crop comparison workflow |

## Running Tests

```powershell
cd backend
.venv\Scripts\pytest.exe -v
```
