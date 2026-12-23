from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.database import Base
from backend.app.models import Conversation, Enquiry
from backend.app import sales_flow
from backend.app.sales_flow import advance_sales_conversation, parse_callback_window


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    conversation = Conversation(id="sales-flow-conversation")
    enquiry = Enquiry(conversation_id=conversation.id)
    session.add_all([conversation, enquiry])
    session.commit()
    yield session
    session.close()
    engine.dispose()


def enquiry_for(db):
    return db.query(Enquiry).filter_by(conversation_id="sales-flow-conversation").one()


def test_buyer_flow_collects_name_intent_and_searches_crm_and_demo_listings(db, monkeypatch):
    enquiry = enquiry_for(db)
    now = datetime(2026, 12, 23, 11, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    turn = advance_sales_conversation(
        db, enquiry, "I'm looking for a 3 BHK apartment in Porur under ₹1 crore.",
        "Asia/Kolkata", now=now,
    )
    assert turn.message == "I'd be happy to help in Porur. What name should I use?"
    assert enquiry.requirements["location"] == "Porur"
    assert enquiry.requirements["bhk"] == 3
    assert enquiry.requirements["budget"] == 10_000_000

    turn = advance_sales_conversation(db, enquiry, "Josh", "Asia/Kolkata", now=now)
    assert "buy, sell, or rent" in turn.message
    assert enquiry.customer_name == "Josh"

    search_calls = []
    crm_property = {
        "property_id": "crm-porur-1",
        "property_ref": "crm:crm-porur-1",
        "source": "crm",
        "demo_data": False,
        "name": "Porur Apartment",
        "location": "Porur",
        "city": "Chennai",
        "property_type": "Apartment",
        "availability": "Available",
    }
    duplicate_demo = {
        "property_id": "demo-duplicate",
        "property_ref": "demo:demo-duplicate",
        "source": "haven_demo",
        "property_source": "LOCAL_AI",
        "demo_data": True,
        "name": "Porur Apartment",
        "location": "Porur",
        "city": "Chennai",
        "property_type": "Apartment",
        "availability": "Available",
    }
    sample_property = {
        "property_id": "demo-porur-2",
        "property_ref": "demo:demo-porur-2",
        "source": "haven_demo",
        "property_source": "LOCAL_AI",
        "demo_data": True,
        "name": "Sample Porur Villa",
        "location": "Porur",
        "city": "Chennai",
        "property_type": "Villa",
        "availability": "Available",
    }
    sold_sample = {
        "property_id": "demo-porur-sold",
        "property_ref": "demo:demo-porur-sold",
        "source": "haven_demo",
        "property_source": "LOCAL_AI",
        "demo_data": True,
        "name": "Unavailable Porur Villa",
        "location": "Porur",
        "city": "Chennai",
        "property_type": "Villa",
        "availability": "Sold",
    }

    def search(_db, filters, *, include_crm, include_demo):
        search_calls.append((filters, include_crm, include_demo))
        return {
            "crm_status": "connected",
            "properties": [crm_property, duplicate_demo, sample_property, sold_sample],
        }

    monkeypatch.setattr(sales_flow, "search_inventory", search)
    turn = advance_sales_conversation(db, enquiry, "Looking to buy in Porur.", "Asia/Kolkata", now=now)

    assert turn.properties == [crm_property, sample_property]
    assert "1 current listing and 1 illustrative sample listing" in turn.message
    assert search_calls == [({
        "location": "Porur",
        "transaction_type": "sale",
        "property_type": "Apartment",
        "bhk": 3,
        "max_budget": 10_000_000,
    }, True, True)]
    assert enquiry.requirements["recommended_property_ids"] == ["crm-porur-1", "demo-porur-2"]

    turn = advance_sales_conversation(db, enquiry, "Yes", "Asia/Kolkata", now=now)
    assert "what day and specific time" in turn.message.casefold()
    assert "interested_property_ids" not in enquiry.requirements


def test_site_visit_request_searches_properties_without_assuming_buy_or_sell(db, monkeypatch):
    enquiry = enquiry_for(db)
    search_calls = []
    property_item = {
        "property_id": "crm-porur-1",
        "property_ref": "crm:crm-porur-1",
        "source": "crm",
        "demo_data": False,
        "name": "Porur Home",
        "location": "Porur",
    }

    def search(_db, filters, *, include_crm, include_demo):
        search_calls.append((filters, include_crm, include_demo))
        return {"crm_status": "connected", "properties": [property_item]}

    monkeypatch.setattr(sales_flow, "search_inventory", search)
    first_turn = advance_sales_conversation(
        db, enquiry, "I want to book a site visit in Porur.", "Asia/Kolkata",
    )
    assert "name should I use" in first_turn.message

    turn = advance_sales_conversation(db, enquiry, "Josh", "Asia/Kolkata")

    assert turn.properties == [property_item]
    assert enquiry.requirements.get("customer_intent") is None
    assert search_calls == [({
        "location": "Porur",
        "transaction_type": None,
        "property_type": None,
        "bhk": None,
        "max_budget": None,
    }, True, True)]


def test_callback_request_parses_tomorrow_in_customer_timezone(db):
    now = datetime(2026, 12, 23, 11, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    result = parse_callback_window("tomorrow at 4:00 PM", "Asia/Kolkata", now=now)

    assert result == {
        "date": "2026-12-24",
        "time": "16:00",
        "at": "2026-12-24T10:30:00+00:00",
        "clarification": None,
    }


def test_callback_window_asks_for_clarification_when_date_is_ambiguous():
    now = datetime(2026, 12, 23, 11, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    result = parse_callback_window("04/05 at 4 PM", "Asia/Kolkata", now=now)

    assert result["at"] is None
    assert "clarify" in result["clarification"]


def test_callback_requests_use_asia_kolkata_even_when_customer_browser_is_elsewhere(db):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "customer_name": "Josh",
        "location": "Porur",
        "customer_intent": "BUY",
        "callback_requested": True,
        "sales_assistant": {"status": "active", "step": "callback_time"},
    }
    now = datetime(2026, 12, 23, 11, 30, tzinfo=ZoneInfo("Asia/Kolkata"))

    turn = advance_sales_conversation(
        db,
        enquiry,
        "tomorrow at 4 PM",
        "America/New_York",
        now=now,
    )

    assert turn.message.startswith("What phone number")
    assert enquiry.requirements["preferred_callback_date"] == "2026-12-24"
    assert enquiry.requirements["preferred_callback_time"] == "16:00"
    assert enquiry.requirements["preferred_callback_at"] == "2026-12-24T10:30:00+00:00"
    assert enquiry.requirements["preferred_callback_timezone"] == "Asia/Kolkata"


def test_invalid_phone_and_email_do_not_discard_previously_collected_details(db):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "customer_name": "Josh",
        "location": "Porur",
        "customer_intent": "BUY",
        "customer_type": "buyer",
        "transaction_type": "sale",
        "callback_requested": True,
        "preferred_callback_date": "2026-12-24",
        "preferred_callback_time": "16:00",
        "preferred_callback_at": "2026-12-24T10:30:00+00:00",
        "sales_assistant": {"status": "active", "step": "phone"},
    }
    db.commit()

    turn = advance_sales_conversation(db, enquiry, "12345", "Asia/Kolkata")
    assert "include the country code" in turn.message
    assert "phone" not in enquiry.requirements

    turn = advance_sales_conversation(db, enquiry, "+91 98765 43210", "Asia/Kolkata")
    assert "email address" in turn.message
    assert enquiry.phone == "+919876543210"

    turn = advance_sales_conversation(db, enquiry, "josh@", "Asia/Kolkata")
    assert "doesn't look valid" in turn.message
    assert enquiry.phone == "+919876543210"
    assert "email" not in enquiry.requirements

    turn = advance_sales_conversation(db, enquiry, "josh@example.com", "Asia/Kolkata")
    assert turn.should_sync is True
    assert turn.should_handoff is True
    assert enquiry.email == "josh@example.com"


def test_sell_request_offers_consultant_without_searching_inventory(db, monkeypatch):
    enquiry = enquiry_for(db)
    monkeypatch.setattr(
        sales_flow,
        "search_inventory",
        lambda *_args, **_kwargs: pytest.fail("A seller enquiry must not search buyer inventory."),
    )

    turn = advance_sales_conversation(
        db,
        enquiry,
        "My name is Josh. I want to sell my property in Chennai.",
        "Asia/Kolkata",
    )

    assert enquiry.requirements["customer_intent"] == "SELL"
    assert enquiry.requirements["customer_type"] == "seller"
    assert "what type of property" in turn.message.casefold()

    turn = advance_sales_conversation(db, enquiry, "A plot.", "Asia/Kolkata")
    assert enquiry.requirements["property_type"] == "Plot"
    assert "what else should we tell" in turn.message.casefold()

    turn = advance_sales_conversation(
        db,
        enquiry,
        "It is 1200 sq ft and needs minor repairs.",
        "Asia/Kolkata",
    )

    assert "consultant" in turn.message
    assert enquiry.requirements["seller_property_details"] == "It is 1200 sq ft and needs minor repairs."
    assert turn.properties == []


@pytest.mark.parametrize(
    ("crm_status", "expected_text"),
    [
        ("connected", "illustrative sample listing"),
        ("unavailable", "sample availability cannot be confirmed"),
        ("not_configured", "sample availability cannot be confirmed"),
    ],
)
def test_missing_or_unavailable_live_inventory_preserves_available_demo_results(
    db, monkeypatch, crm_status, expected_text,
):
    enquiry = enquiry_for(db)
    monkeypatch.setattr(
        sales_flow,
        "search_inventory",
        lambda *_args, **_kwargs: {
            "crm_status": crm_status,
            "properties": [
                {
                    "property_id": "demo-1",
                    "source": "haven_demo",
                    "demo_data": True,
                    "availability": "Available",
                },
            ],
        },
    )

    turn = advance_sales_conversation(
        db, enquiry, "I want to buy a home in Porur. My name is Josh.",
        "Asia/Kolkata",
    )

    assert expected_text in turn.message
    assert len(turn.properties) == 1
    assert turn.properties[0]["demo_data"] is True


def test_customer_can_start_a_second_enquiry_without_repeating_their_name(db, monkeypatch):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "customer_name": "Josh",
        "customer_type": "buyer",
        "customer_intent": "BUY",
        "location": "Porur",
        "callback_requested": True,
        "preferred_callback_at": "2026-12-24T10:30:00+00:00",
        "interested_property_ids": ["old-listing"],
        "sales_assistant": {"status": "complete", "step": "complete", "last_search_key": "old"},
    }
    db.commit()
    monkeypatch.setattr(
        sales_flow,
        "search_inventory",
        lambda *_args, **_kwargs: {"crm_status": "connected", "properties": []},
    )

    turn = advance_sales_conversation(
        db, enquiry, "I'd like to rent a 2 BHK in Anna Nagar.",
        "Asia/Kolkata",
    )

    assert enquiry.customer_name == "Josh"
    assert enquiry.requirements["customer_intent"] == "RENT"
    assert enquiry.requirements["location"] == "Anna Nagar"
    assert "callback_requested" not in enquiry.requirements
    assert "preferred_callback_at" not in enquiry.requirements
    assert "interested_property_ids" not in enquiry.requirements
    assert "consultant" in turn.message
