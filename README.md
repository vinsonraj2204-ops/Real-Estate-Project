# Haven — AI Real Estate Enquiry Management Demo

Haven is a full-stack Chennai property-enquiry prototype. Gemini interprets customer messages, chooses from nine database-backed tools, searches a SQLite inventory, and writes a grounded response. The admin workspace reviews leads and conversation history.

> **DEMO DATA:** All 15 sample property listings are fictional demonstration inventory. They are never represented as verified real-world availability.

## What is included

- FastAPI + Pydantic + SQLAlchemy + SQLite backend.
- Google Gen AI SDK (`google-genai`) with Gemini function calling and multi-turn tool responses.
- Nine agent tools: requirement extraction, classification, listing search/details/comparison/availability, EMI estimate, enquiry save, and conversation history.
- React + Vite + Tailwind CSS + Lucide interface with chat, property cards, overview, enquiry/lead management and conversation transcript views.
- Safe Markdown rendering for assistant messages and an admin-only, searchable database browser with SQLite-backed statistics, filters and pagination.
- Enquiry and conversation persistence; status updates protected by a backend admin key.

## Requirements

- Python 3.10+
- Node.js 18+
- A Google Gemini API key from Google AI Studio

## Run locally

1. Copy `.env.example` to `.env` at the project root and set `GEMINI_API_KEY` and a private `ADMIN_API_KEY`.
2. Install and start the backend from the project root:

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install -r backend\requirements.txt
   uvicorn backend.app.main:app --reload
   ```

   Backend docs: `http://localhost:8000/docs`. On first startup, SQLite tables and 15 sample listings are created.

3. In a second terminal:

   ```powershell
   cd frontend
   npm install
   npm run dev
   ```

   Open the Vite URL (usually `http://localhost:5173`). For a hosted backend, set `VITE_API_URL` to its base URL before building.

4. Open any admin section in the app and enter the `ADMIN_API_KEY` value from `.env`. Private enquiry and conversation APIs reject requests without it.

## Test

From the project root, install the backend requirements, then run:

```powershell
pytest backend\tests
```

Build the frontend with:

```powershell
cd frontend
npm run build
```

## API overview

- `GET /api/health` — backend status and Gemini configuration indicator.
- `GET /api/properties` — demo listings (optional `location`, `bhk`, and `transaction_type` filters).
- `POST /api/chat` — `{ "conversation_id": null, "message": "..." }`; returns the assistant response and matching property cards.
- `GET /api/admin/dashboard`, `GET /api/admin/enquiries`, `GET /api/admin/conversations` — admin-key protected.
- `GET /api/admin/conversations/{id}` — private transcript.
- `GET /api/admin/database/stats`, `/api/admin/database/properties`, `/api/admin/database/enquiries`, and `/api/admin/database/conversations` — private database views with pagination and filters.
- `GET /api/admin/database/properties/{id}` and `/api/admin/database/enquiries/{id}` — private record details; public property cards use `GET /api/properties/{id}`.
- `PATCH /api/admin/enquiries/{id}/status` — update a lead status (`New`, `Contacted`, `Qualified`, `Site Visit Scheduled`, `Converted`, `Lost`).

## Deployment notes

- **Render:** create a Blueprint from the repository root using [`render.yaml`](./render.yaml). It provisions the FastAPI service, a persistent 1 GB disk, a generated admin key, and a SQLite URL on that disk. Enter `GEMINI_API_KEY` when prompted. After the frontend deploys, set `CORS_ORIGINS` to its exact HTTPS origin in the Render service environment.
- **Vercel:** import the repository, set the project root to `frontend`, and add `VITE_API_URL` with the Render service URL (for example, `https://your-service.onrender.com`). The frontend build and SPA fallback are configured in [`frontend/vercel.json`](./frontend/vercel.json).
- **Existing local database:** SQLite files are intentionally excluded from Git. The hosted service will start a new database and seed demo listings; existing local enquiries and conversations are not transferred by deployment and must be migrated separately through a secure method if they need to be retained.

This is a demo, not a production CRM: use real authentication, HTTPS, retention controls, monitored database backups, and verified inventory before handling real customer data.
