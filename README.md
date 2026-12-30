# RepoMind AI

Analyze any small public Python or JavaScript/TypeScript GitHub repository — **without executing any repo code** — using **FastAPI**, **LangGraph**, **Gemini Free Tier**, **local MongoDB**, and **React (Vite)**.

---

## How It Works

1. You paste a public GitHub URL (e.g. `https://github.com/pallets/click`) into the React UI and click **Analyze**.
2. The **FastAPI** backend resolves the repository's canonical name and exact **HEAD commit SHA** via the GitHub API.
3. It checks **local MongoDB** for a saved analysis keyed by `(repo, commit_sha)`.
   - **Cache hit:** returns the saved report immediately (**0 Gemini calls**, works even after server restarts).
   - **Cache miss:** fetches prioritized key files safely (ignoring lockfiles, binaries, `node_modules`, etc.), runs deterministic static extraction (dependencies, API endpoints, imports), runs a compact 2-call **LangGraph + Gemini** pipeline, and saves the report to MongoDB.
4. If MongoDB is stopped, the app **keeps working** using Gemini + in-memory cache (history endpoints return `503` until MongoDB is started again).
5. The **React (Vite)** frontend displays:
   - **Architecture** (interactive Mermaid diagram with source/copy toggle, components, data flow)
   - **Dependencies**
   - **API Endpoints**
   - **Likely Bugs**
   - **Documentation**
   - **Improvement Suggestions**
   - **Saved Analyses** sidebar with search, **View**, and **Delete**

### Security Notes
- Repo code is **never executed** — only fetched as plain text and analyzed statically + with Gemini.
- **API keys stay strictly in the backend** (`.env`). Never put `GEMINI_API_KEY` or `GITHUB_TOKEN` in `frontend/` or commit `.env`.

---

## Project Structure

```text
RepoMind AI/
├── backend/
│   ├── app/
│   │   ├── main.py             # FastAPI routes & lifecycle
│   │   ├── config.py           # Settings loaded from .env
│   │   ├── github_client.py    # Safe GitHub fetch & commit SHA resolution
│   │   ├── static_analyzer.py  # Deterministic dep/endpoint/import extraction
│   │   ├── llm_client.py       # Rate-limit-aware Gemini JSON client
│   │   ├── graph.py            # LangGraph analysis pipeline
│   │   ├── storage.py          # Local MongoDB persistence + graceful fallback
│   │   ├── cache.py            # In-memory TTL cache
│   │   └── schemas.py          # Pydantic request/response models
│   ├── tests/
│   │   └── test_repomind.py    # Offline unit & API tests
│   └── requirements.txt
├── frontend/
│   ├── src/
│   │   ├── App.jsx             # Main UI & 6 analysis tabs
│   │   ├── api.js              # Backend API client (no secrets)
│   │   ├── index.css           # Styles
│   │   └── components/
│   │       ├── MermaidDiagram.jsx
│   │       └── SavedAnalyses.jsx
│   ├── vite.config.js          # Dev proxy to http://127.0.0.1:8000
│   ├── .env.example
│   └── package.json
├── .env.example
├── .gitignore
└── README.md
```

---

## Free Tools Required

- **Python 3.11+**
- **Node.js 18+** (with `npm`)
- **MongoDB Community Server** (local, free — optional to run, recommended for persistent history)
  - Windows (Admin PowerShell): `winget install --id MongoDB.Server -e`
- **Free Gemini API Key** from Google AI Studio

---

## Setup Steps

### 1. Configure Environment Variables
Copy `.env.example` to `.env` in the project root (or `backend/.env`) and add your free Gemini API key:

```powershell
Copy-Item .env.example .env
```

Edit `.env`:
```env
GEMINI_API_KEY=your_real_key_here
GEMINI_MODEL=gemini-3.5-flash-lite
MONGODB_URI=mongodb://localhost:27017
MONGODB_DB_NAME=repomind_ai
```
*(Optional: add a free `GITHUB_TOKEN` to raise GitHub's rate limit from 60 to 5,000 req/hr.)*

### 2. Install & Start Backend
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt
.\.venv\Scripts\uvicorn app.main:app --reload
```
Backend API docs: `http://127.0.0.1:8000/docs`

### 3. Install & Start Frontend
In a second terminal:
```powershell
cd frontend
npm install
npm run dev
```
Open: `http://127.0.0.1:5173`

### 4. Make Sure MongoDB Is Running (Windows)
```powershell
Get-Service MongoDB
# If Stopped:
Start-Service MongoDB
```

---

## API Endpoints

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/health` | App, model, cache, and MongoDB connection status |
| `POST` | `/api/v1/repo/preview` | Validate URL and preview filtered repo snapshot |
| `POST` | `/api/v1/analyze` | Analyze repo (reuses saved MongoDB result for same repo + commit) |
| `GET` | `/api/v1/analyses` | List saved analyses (`repo`, `limit`, `offset`) |
| `GET` | `/api/v1/analyses/{id}` | View a single saved analysis |
| `DELETE` | `/api/v1/analyses/{id}` | Delete a saved analysis |
| `DELETE` | `/api/v1/cache` | Clear only the in-memory cache |

---

## Running Tests

The test suite runs offline (no GitHub/Gemini API calls or API keys needed):

```powershell
cd backend
.\.venv\Scripts\python -m unittest discover -s tests -v
```

Frontend production build check:

```powershell
cd frontend
npm run build
```

---

## Uploading to GitHub Safely

Never commit `.env`, `.venv/`, or `node_modules/` — all three are already ignored in `.gitignore`.

```powershell
git init
git add .
git status   # Double-check that .env, .venv, and node_modules are NOT listed!
git commit -m "Initial commit: RepoMind AI"
git branch -M main
git remote add origin https://github.com/<your-username>/<your-repo>.git
git push -u origin main
```
