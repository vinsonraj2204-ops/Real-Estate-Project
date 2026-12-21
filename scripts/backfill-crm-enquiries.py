import json
import os
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
AI_DATABASE = PROJECT_ROOT / "real_estate.db"
CRM_API_URL = os.getenv("CRM_API_URL", "http://localhost:4000").rstrip("/")
CRM_TOKEN = os.getenv("CRM_INTEGRATION_TOKEN", "")


def request(method, path, payload=None):
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{CRM_API_URL}/api{path}",
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {CRM_TOKEN}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.loads(response.read().decode("utf-8")).get("data")


def main():
    if not CRM_TOKEN:
        raise SystemExit("CRM_INTEGRATION_TOKEN is required.")
    if not AI_DATABASE.exists():
        raise SystemExit(f"AI database not found: {AI_DATABASE}")

    connection = sqlite3.connect(AI_DATABASE)
    connection.row_factory = sqlite3.Row
    rows = connection.execute(
        """
        SELECT conversation_id, customer_name, phone, email, category,
               summary, requirements, lead_status
        FROM enquiries
        WHERE conversation_id IS NOT NULL
        ORDER BY created_at
        """
    ).fetchall()

    synced = 0
    bookings = 0
    for row in rows:
        conversation_id = row["conversation_id"]
        requirements = json.loads(row["requirements"] or "{}")
        budget = requirements.get("budget")
        if not isinstance(budget, (int, float)):
            budget = None

        payload = {
            "schema_version": 1,
            "channel": "web",
            "customer": {
                "name": row["customer_name"],
                "phone": row["phone"],
                "email": row["email"],
            },
            "identity": {
                "channel": "live_chat",
                "external_id": conversation_id,
            },
            "enquiry": {
                "category": row["category"] or "general",
                "summary": row["summary"] or "",
                "budget": budget,
                "requirements": requirements,
            },
            "messages": [],
        }

        try:
            request("PUT", f"/integrations/real-estate/conversations/{conversation_id}", payload)
            synced += 1

            site_visit = requirements.get("site_visit")
            if isinstance(site_visit, dict) and site_visit.get("starts_at"):
                snapshot = site_visit.get("property_snapshot")
                source = site_visit.get("property_source") or (
                    snapshot or {}
                ).get("property_source") or "LOCAL_AI"
                original_id = site_visit.get("original_source_property_id") or (
                    snapshot or {}
                ).get("original_source_property_id")
                if source == "LOCAL_AI" and original_id and snapshot:
                    booking_payload = {
                        "property_source": "LOCAL_AI",
                        "original_source_property_id": original_id,
                        "property_snapshot": snapshot,
                        "property_id": None,
                        "customer_name": row["customer_name"] or "Name not provided",
                        "customer_email": row["email"] or "",
                        "phone": row["phone"] or "",
                        "customer_requirements": site_visit.get("additional_requirements") or "",
                        "meeting_location": site_visit.get("meeting_location") or "",
                        "starts_at": site_visit["starts_at"],
                        "timezone": site_visit.get("timezone") or "Asia/Kolkata",
                        "availability_status": site_visit.get("availability_status") or "Not Yet Verified",
                        "status": "Pending Confirmation",
                    }
                    if row["customer_name"] and row["phone"]:
                        request(
                            "POST",
                            f"/integrations/real-estate/conversations/{conversation_id}/site-visit-bookings",
                            booking_payload,
                        )
                        bookings += 1
        except urllib.error.HTTPError as error:
            print(f"Skipped {conversation_id}: HTTP {error.code}")
        except urllib.error.URLError as error:
            print(f"Skipped {conversation_id}: {error.reason}")

    print(f"Synced {synced} conversations; replayed {bookings} site visits.")


if __name__ == "__main__":
    main()
