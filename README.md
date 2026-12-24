# Haven — AI Real Estate Enquiry Management Demo

Haven is a full-stack real estate assistant. A stateful sales flow handles buyer/seller enquiries and callback handover; Gemini remains available for open-ended requests and existing agent tools. Property recommendations are grounded in live ShinecoreX CRM listings. The admin workspace reviews enquiries and conversation history.

> Haven seeds 50 explicitly labeled illustrative properties for demonstration. Real CRM properties remain separate, authoritative records; the CRM database is never populated with demo listings.

## What is included

- FastAPI + Pydantic + SQLAlchemy + SQLite backend.
- Google Gen AI SDK (`google-genai`) with Gemini function calling and multi-turn tool responses.
- Nine agent tools: requirement extraction, classification, listing search/details/comparison/availability, EMI estimate, enquiry save, and conversation history.
- Unified search across Haven's labeled demo listings and active CRM inventory, with source labels and explicit CRM outage/missing-configuration reporting.
- Chat welcome prompts, session-scoped chat history, and property visit requests for verified CRM listings.
- Phone callbacks persist a conversation draft and are submitted to CRM only after a future date/time, valid phone number, and valid email are collected; assignment and employee time confirmation remain separate states.
- Stateful buyer/renter conversations qualify name, location, intent, property type, applicable BHK, and budget before recommending live CRM inventory; seller enquiries collect property type and expected price. Direct site-visit, callback, Live Chat, property-detail, and booking-lookup requests do not wait for optional search qualification.
- A separate property-search workspace using real unified inventory data: filters, sorting, grid/list display, comparison, browser-persisted saved/recent/search history, activity-based recommendations, and a mortgage EMI estimate.
- React + Vite + Tailwind CSS + Lucide interface with chat, property cards, overview, enquiry/lead management and conversation transcript views.
- Safe Markdown rendering for assistant messages and an admin-only, searchable database browser with SQLite-backed statistics, filters and pagination.
- Enquiry and conversation persistence; session-token-protected chat with CRM employee replies; authenticated email/Telegram ingress through the CRM; status updates protected by a backend admin key.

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

   Backend docs: `http://localhost:8000/docs`. On first startup, the Agent's SQLite tables are created and its 50 illustrative demo listings are seeded idempotently; existing records are preserved.

3. Configure the Agent frontend, then run it:

   ```powershell
   cd frontend
   Copy-Item .env.example .env.development.local
   # Set VITE_API_URL and leave the organization ID blank for the local CRM.
   npm install
   npm run dev
   ```

   The Real Estate AI Agent frontend runs at `http://localhost:5174`; ShinecoreX CRM runs independently at `http://localhost:5173`. `VITE_API_URL` points to the Agent API. The Agent backend uses the root `.env` setting `CRM_API_URL` to reach the CRM API origin (`http://localhost:4000`); `CRM_INTEGRATION_TOKEN` must match the backend-only CRM integration token. Booking availability is checked through the Agent backend, so the CRM URL and integration token are never exposed in frontend configuration. No organization ID is required by the new local CRM API. Restart Vite after changing frontend environment variables.

The CRM API CORS allowlist includes both frontend origins. Keep database credentials, the CRM JWT secret, and the CRM integration token in backend `.env` files only.

Run each application independently:

```powershell
# ShinecoreX CRM API (after configuring its backend\.env)
cd C:\Users\Vinsonraj\Downloads\shinecoreX_Products\shinecoreX_CRM\backend
npm run dev

# ShinecoreX CRM frontend
cd C:\Users\Vinsonraj\Downloads\shinecoreX_Products\shinecoreX_CRM
npm run dev -- --port 5173

# Real Estate AI Agent API
cd C:\Users\Vinsonraj\Downloads\real_estate
py -m uvicorn backend.app.main:app --reload --port 8000

# Real Estate AI Agent frontend
cd C:\Users\Vinsonraj\Downloads\real_estate\frontend
npm run dev -- --port 5174
```

From the Real Estate project root, `.\start-dev.ps1` starts both frontends and both APIs in separate PowerShell windows. It uses `C:\Users\Vinsonraj\Downloads\shinecoreX_Products\shinecoreX_CRM` by default; use `-CrmRoot` to override it.

The latest CRM is a static UI backed by the new API in its `backend` folder. Before starting it, create a **new, empty PostgreSQL database** for this CRM; do not point it at another application's database. Copy `backend\.env.example` to `backend\.env`, set a private `DATABASE_URL`, `JWT_SECRET`, `CRM_INTEGRATION_TOKEN`, and the bootstrap administrator's registered display name, email, and password. Then install the API dependencies and run the migrations:

```powershell
cd C:\Users\Vinsonraj\Downloads\shinecoreX_Products\shinecoreX_CRM\backend
npm install
npm run db:migrate
```

Set the same `CRM_INTEGRATION_TOKEN` in the Real Estate root `.env`, and set the real `GEMINI_API_KEY`. The CRM creates no properties or sample records; add real property records through the authenticated CRM UI or API. The bootstrap admin is created only when the new database has no users.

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
- `GET /api/properties` — non-demo records in the Agent's local database (optional `location`, `bhk`, and `transaction_type` filters).
- `GET /api/inventory` — paginated unified Haven-demo and live-CRM listings, with source counts and CRM connection status.
- `POST /api/chat` — `{ "conversation_id": null, "message": "...", "customer_session_token": null }`; returns the assistant response, matching property cards, and a customer session token on first use.
- `GET /api/customer-chat/messages?after_id=<external-message-id>&limit=100` — proxies CRM customer history using the session token in the `Authorization: Bearer` header.
- `GET /api/admin/dashboard`, `GET /api/admin/enquiries`, `GET /api/admin/conversations` — admin-key protected.
- `GET /api/admin/conversations/{id}` — private transcript.
- `GET /api/admin/database/stats`, `/api/admin/database/properties`, `/api/admin/database/enquiries`, and `/api/admin/database/conversations` — private database views with pagination and filters.
- `GET /api/admin/database/properties/{id}` and `/api/admin/database/enquiries/{id}` — private record details; public property cards use `GET /api/properties/{id}`.
- `PATCH /api/admin/enquiries/{id}/status` — update a lead status (`New`, `Contacted`, `Qualified`, `Site Visit Scheduled`, `Converted`, `Lost`).

## CRM integration

The Agent combines its local demo inventory with CRM inventory from `GET /api/integrations/real-estate/properties` and syncs customer/conversation information through `PUT /api/integrations/real-estate/conversations/{conversation_id}`. Live Chat uses `POST /api/integrations/real-estate/conversations/{conversation_id}/handoff`; site visits use `POST /api/integrations/real-estate/conversations/{conversation_id}/site-visit-bookings`. The CRM upserts a lead and creates an idempotent site visit in its existing bookings table. CRM properties retain their CRM property ID; local properties store a source ID and property snapshot without creating a CRM inventory record. Both booking sources appear in the CRM Site Visits module, with status `Pending confirmation`; site visits do not reserve properties. Live-chat conversations also use a separate random customer token; only its SHA-256 hash is stored in CRM. CRM writes require the integration bearer token held on the Agent server; the browser receives neither this token nor the CRM JWT secret.

Customers can start the same booking flow from a live property card or by asking Haven to arrange a visit. Haven accepts conversational dates and times, interprets them in `Asia/Kolkata`, and displays an editable summary. A detected scheduling conflict asks for another time; if availability cannot be checked, the booking continues as `Pending Confirmation` with availability marked `Not Yet Verified`.

The sales-enquiry flow stores customer intent, location, selected properties, and workflow state in the existing enquiry requirements. It filters recommendations to active CRM listings and does not show local/demo properties in this flow. Callback times use `Asia/Kolkata`; ambiguous or past times are clarified before contact details are requested. A typed phone-call request starts a persistent draft; it is submitted to CRM only after the customer's name, requested date/time, valid phone number, and valid email are available. CRM keeps assignment pending until an employee is actually assigned, then adds the assignment message to the same conversation and queues branded employee/customer emails when the requested time and recipient details are available. The requested time remains a customer preference until the employee confirms it. Delivery status and automatic retry are tracked in CRM; configure `CRM_WEB_URL` and an outbound email provider in the CRM backend to enable these notifications. Live Chat uses the CRM handoff endpoint and does not ask for callback availability.

Configure these values in the Real Estate hosting secret manager (do not put them in the frontend):

 - `CRM_API_URL` — CRM origin only, e.g. `http://localhost:4000`.
 - `CRM_INTEGRATION_TOKEN` — private shared token; use the same value in the CRM and Agent backend `.env` files.
 - `HAVEN_ENABLE_DEMO_LISTINGS` — defaults to `true` so the original illustrative Haven demo records remain available when live CRM inventory is empty. Set to `false` to hide demos; they remain stored and are excluded from website AI and inventory results while disabled.

The CRM Communication inbox supports live-chat replies, employee assignment, takeover/AI handback, and database-backed notifications. CRM email/Telegram webhooks forward inbound messages to the Agent backend and deliver replies through configured SMTP/Telegram credentials. See the ShinecoreX CRM README for provider setup. The Agent's SQLite store keeps its own chat history and sync outbox; CRM leads, conversations, and site visits live in the CRM PostgreSQL database, while local demo properties remain in the Agent database.

Telegram supports `/start`, `/help`, `/properties`, `/property <ID or code>`, `/search`, `/location`, `/budget <amount>`, `/book`, `/booking`, and `/cancel`. Property results in Telegram come only from the live, non-demo CRM inventory; the Agent's illustrative SQLite listings are intentionally excluded. Results include property details, available images, detail/site-visit buttons, and pagination. A zero-result query is reported separately from an inventory connection error. Site-visit requests collect customer and visit details and are created in CRM as `Pending Confirmation` after the customer confirms the summary. Natural-language property searches are supported as well.

**Not yet configured/implemented:** Google Sheets synchronization and user invitation/management. CRM site-visit confirmation emails are implemented but require Resend or SMTP credentials in the CRM backend environment; email and Telegram delivery remain inactive until their provider credentials and publicly reachable HTTPS webhooks are configured. Property search uses eligible live CRM listings; Reserved, Sold, demo, and archived CRM records are not presented as available properties. Haven's seeded demo records remain in its database but are excluded from website AI and inventory results unless `HAVEN_ENABLE_DEMO_LISTINGS=true`. Do not copy Haven demo properties into CRM. The property workspace keeps saved/recent/search history in browser storage; there is no nearby-places data source or endpoint to list a customer's historical site visits, so those are not presented as live results.

Run Agent tests from the project root with `py -m pytest backend\tests`. Run the CRM backend unit/API checks with `npm test` in its `backend` folder; the booking integration test can run against a separate test PostgreSQL database with `RUN_CRM_DB_TESTS=1`. Build the Agent and CRM frontends with `npm run build` in each frontend folder.

## Deployment notes

- **Render:** create a Blueprint from the repository root using [`render.yaml`](./render.yaml). It provisions the FastAPI service, a persistent 1 GB disk, a generated admin key, and a SQLite URL on that disk. Set `GEMINI_API_KEY`, the publicly reachable `CRM_API_URL`, and `CRM_INTEGRATION_TOKEN` when prompted. The blueprint enables Haven demo listings by default; set `HAVEN_ENABLE_DEMO_LISTINGS=false` to hide them. After the frontend deploys, set `CORS_ORIGINS` to its exact HTTPS origin in the Render service environment.
- **Vercel:** import the repository, set the project root to `frontend`, and add `VITE_API_URL` with the Render service URL (for example, `https://your-service.onrender.com`). The frontend build and SPA fallback are configured in [`frontend/vercel.json`](./frontend/vercel.json).
- **Existing local database:** SQLite files are intentionally excluded from Git. A new Agent database seeds Haven's original illustrative demo listings unless `HAVEN_ENABLE_DEMO_LISTINGS=false`; it does not import CRM inventory. Existing local enquiries and conversations are not transferred by deployment and must be migrated separately through a secure method if they need to be retained.

This is a demo, not a production CRM: use real authentication, HTTPS, retention controls, monitored database backups, and verified inventory before handling real customer data.
