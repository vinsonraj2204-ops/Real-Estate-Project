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


def test_buyer_flow_collects_name_intent_and_searches_live_crm_only(db, monkeypatch):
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
    }

    def search(_db, filters, *, include_crm, include_demo):
        search_calls.append((filters, include_crm, include_demo))
        return {
            "crm_status": "connected",
            "properties": [
                crm_property,
                {"property_id": "demo-1", "source": "haven_demo", "demo_data": True},
            ],
        }

    monkeypatch.setattr(sales_flow, "search_inventory", search)
    turn = advance_sales_conversation(db, enquiry, "Looking to buy in Porur.", "Asia/Kolkata", now=now)

    assert turn.properties == [crm_property]
    assert "1 available listing" in turn.message
    assert search_calls == [({
        "location": "Porur",
        "transaction_type": "sale",
        "property_type": "Apartment",
        "bhk": 3,
        "max_budget": 10_000_000,
    }, True, False)]
    assert enquiry.requirements["recommended_property_ids"] == ["crm-porur-1"]

    turn = advance_sales_conversation(db, enquiry, "Yes", "Asia/Kolkata", now=now)
    assert "what day and specific time" in turn.message.casefold()
    assert enquiry.requirements["interested_property_ids"] == ["crm-porur-1"]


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
        "My name is Josh. I want to sell my apartment in Chennai.",
        "Asia/Kolkata",
    )

    assert enquiry.requirements["customer_intent"] == "SELL"
    assert enquiry.requirements["customer_type"] == "seller"
    assert "consultant" in turn.message
    assert turn.properties == []


@pytest.mark.parametrize(
    ("crm_status", "expected_text"),
    [
        ("connected", "couldn't find a matching available property"),
        ("unavailable", "can't access current property listings"),
        ("not_configured", "temporarily unavailable"),
    ],
)
def test_missing_or_unavailable_crm_inventory_never_returns_demo_properties(
    db, monkeypatch, crm_status, expected_text,
):
    enquiry = enquiry_for(db)
    monkeypatch.setattr(
        sales_flow,
        "search_inventory",
        lambda *_args, **_kwargs: {
            "crm_status": crm_status,
            "properties": [
                {"property_id": "demo-1", "source": "haven_demo", "demo_data": True},
            ],
        },
    )

    turn = advance_sales_conversation(
        db, enquiry, "I want to buy a home in Porur. My name is Josh.",
        "Asia/Kolkata",
    )

    assert expected_text in turn.message
    assert turn.properties == []


def test_customer_can_start_a_second_enquiry_without_repeating_their_name(db, monkeypatch):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "customer_name": "Josh",
        "customer_type": "buyer",
        "customer_intent": "BUY",
        "location": "Porur",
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
    assert "consultant" in turn.message
