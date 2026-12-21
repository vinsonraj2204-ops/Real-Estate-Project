import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.database import Base
from backend.app.main import (
    app,
    database_conversations,
    database_enquiries,
    database_properties,
    database_property_detail,
    database_stats,
    enquiries as admin_enquiries,
    get_db,
)
from backend.app.models import ChatMessage, Conversation, Enquiry, Property
from backend.app.seed import seed_properties


def make_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    seed_properties(session)
    session.add(Conversation(id="demo-conversation"))
    session.flush()
    session.add(Enquiry(
        conversation_id="demo-conversation",
        customer_name="Test Customer",
        category="rental",
        requirements={"location": "OMR", "bhk": 2, "transaction_type": "rent"},
        lead_status="Qualified",
        summary="Looking for a two-bedroom rental.",
    ))
    session.add_all([
        ChatMessage(conversation_id="demo-conversation", role="user", content="Need a furnished 2BHK on OMR."),
        ChatMessage(conversation_id="demo-conversation", role="model", content="I found a demo listing on OMR."),
    ])
    session.commit()
    return session


def test_database_properties_includes_existing_local_demo_inventory(monkeypatch):
    monkeypatch.setattr("backend.app.main.search_crm_properties", lambda filters, include_unavailable=False: None)
    db = make_db()
    result = database_properties(q="Porur", sort_by="price", order="asc", page=1, page_size=1, db=db)
    assert result["total"] == 4
    assert result["items"][0]["id"] in {"CHN-001", "CHN-002", "CHN-003", "CHN-021"}
    assert result["items"][0]["demo_data"] is True
    db.close()


def test_database_properties_includes_crm_records_and_excludes_demo_data(monkeypatch):
    crm_properties = [
        {
            "property_id": "crm-reserved",
            "name": "Reserved CRM Home",
            "property_type": "Apartment",
            "location": "Porur",
            "transaction_type": "sale",
            "price": 6000000,
            "availability": "Reserved",
            "created_at": "2025-01-01T00:00:00Z",
        },
        {
            "property_id": "crm-sold",
            "name": "Sold CRM Home",
            "property_type": "Apartment",
            "location": "Porur",
            "transaction_type": "sale",
            "price": 7000000,
            "availability": "Sold",
            "created_at": "2025-02-01T00:00:00Z",
        },
    ]
    calls = []

    def fake_search(filters, *, include_unavailable=False):
        calls.append((filters, include_unavailable))
        return {"properties": crm_properties}

    monkeypatch.setattr("backend.app.main.search_crm_properties", fake_search)
    db = make_db()
    result = database_properties(
        q="Porur",
        sort_by="created_at",
        order="desc",
        page=1,
        page_size=10,
        db=db,
    )

    assert calls == [({"q": "Porur", "location": None, "transaction_type": None}, True)]
    assert result["total"] == 6
    assert {item["id"] for item in result["items"]} == {
        "CHN-001",
        "CHN-002",
        "CHN-003",
        "CHN-021",
        "crm-reserved",
        "crm-sold",
    }
    assert {item["id"] for item in result["items"] if item["demo_data"]} == {
        "CHN-001",
        "CHN-002",
        "CHN-003",
        "CHN-021",
    }
    assert {item["id"] for item in result["items"] if not item["demo_data"]} == {"crm-reserved", "crm-sold"}
    assert {item["availability"] for item in result["items"] if item["id"].startswith("crm-")} == {"Reserved", "Sold"}

    detail = database_property_detail("crm-reserved", db=db)
    assert detail["id"] == "crm-reserved"
    assert detail["availability"] == "Reserved"
    db.close()


def test_database_properties_surfaces_crm_unavailability(monkeypatch):
    def fail_search(_filters, *, include_unavailable=False):
        raise RuntimeError("CRM unavailable")

    monkeypatch.setattr("backend.app.main.search_crm_properties", fail_search)
    db = make_db()
    with pytest.raises(HTTPException) as error:
        database_properties(q="", page=1, page_size=10, db=db)
    assert error.value.status_code == 503
    db.close()


def test_database_views_reflect_saved_enquiry_and_chat_records(monkeypatch):
    monkeypatch.setattr("backend.app.main.search_crm_properties", lambda filters, include_unavailable=False: None)
    db = make_db()
    stats = database_stats(db)
    assert stats == {
        "total_properties": 50,
        "demo_total": 50,
        "crm_total": 0,
        "other_local_total": 0,
        "total_enquiries": 1,
        "total_conversations": 1,
        "new_leads": 0,
        "qualified_leads": 1,
        "converted_leads": 0,
    }

    enquiries = database_enquiries(q="Test Customer", page=1, page_size=10, db=db)
    assert enquiries["total"] == 1
    assert enquiries["items"][0]["requirements"]["location"] == "OMR"

    conversations = database_conversations(q="furnished", page=1, page_size=10, db=db)
    assert conversations["total"] == 1
    assert conversations["items"][0]["customer_id"] == enquiries["items"][0]["id"]
    assert conversations["items"][0]["ai_response"] == "I found a demo listing on OMR."
    db.close()


def test_admin_enquiry_responses_omit_legacy_schema_metadata():
    db = make_db()
    enquiry = db.query(Enquiry).one()
    enquiry.requirements = {
        "location": {"type": "string"},
        "bhk": {"type": "integer"},
        "budget": {"type": "number"},
        "transaction_type": {"type": "string", "enum": ["sale", "rent"]},
        "site_visit": {"property_id": "crm-property"},
    }
    db.commit()

    regular_result = admin_enquiries(db)[0]["requirements"]
    database_result = database_enquiries(page=1, page_size=10, db=db)["items"][0]["requirements"]

    for requirements in (regular_result, database_result):
        assert "location" not in requirements
        assert "bhk" not in requirements
        assert "budget" not in requirements
        assert "transaction_type" not in requirements
        assert requirements["site_visit"] == {"property_id": "crm-property"}
    db.close()


def test_database_stats_count_non_demo_crm_inventory(monkeypatch):
    crm_properties = [
        {"property_id": "local-listing"},
        {"property_id": "crm-listing"},
    ]
    monkeypatch.setattr(
        "backend.app.main.search_crm_properties",
        lambda filters, include_unavailable=False: {"properties": crm_properties},
    )
    db = make_db()
    db.add(Property(
        id="local-listing",
        name="Local Listing",
        property_type="Apartment",
        location="Porur",
        price=5000000,
        square_feet=900,
        bedrooms=2,
        bathrooms=2,
        description="Local non-demo property",
        image_url="",
        is_demo=False,
    ))
    db.commit()

    stats = database_stats(db)
    assert stats["total_properties"] == 52
    assert stats["demo_total"] == 50
    assert stats["crm_total"] == 2
    assert stats["other_local_total"] == 0
    db.close()


def test_database_sections_share_the_same_admin_key(monkeypatch):
    db = make_db()
    monkeypatch.setenv("ADMIN_API_KEY", "shared-database-test-key")
    monkeypatch.setattr("backend.app.main.search_crm_properties", lambda filters, include_unavailable=False: None)
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)
    endpoints = [
        "/api/admin/database/stats",
        "/api/admin/database/properties?page=1&page_size=100",
        "/api/admin/database/enquiries?page=1&page_size=10",
        "/api/admin/database/conversations?page=1&page_size=10",
    ]
    try:
        for endpoint in endpoints:
            assert client.get(endpoint).status_code == 401
            response = client.get(endpoint, headers={"X-Admin-Key": "shared-database-test-key"})
            assert response.status_code == 200
            payload = response.json()
            assert payload
            if endpoint.endswith("/stats"):
                assert payload["total_properties"] == 50
                assert payload["demo_total"] == 50
                assert payload["crm_total"] == 0
            elif "/properties?" in endpoint:
                assert payload["total"] == 50
                assert all(item["demo_data"] for item in payload["items"])
            elif "/enquiries?" in endpoint:
                assert payload["total"] == 1
            elif "/conversations?" in endpoint:
                assert payload["total"] == 1
    finally:
        app.dependency_overrides.pop(get_db, None)
        db.close()
