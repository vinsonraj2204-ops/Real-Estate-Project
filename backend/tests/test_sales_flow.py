import json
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


def test_missing_for_in_property_request_enters_name_then_intent_workflow(db, monkeypatch):
    enquiry = enquiry_for(db)
    property_item = {
        "property_id": "crm-pallavaram-1",
        "property_ref": "crm:crm-pallavaram-1",
        "source": "crm",
        "demo_data": False,
        "name": "Pallavaram Homes",
        "location": "Pallavaram",
        "transaction_type": "sale",
    }
    search_calls = []
    monkeypatch.setattr(
        sales_flow,
        "search_inventory",
        lambda *_args, **_kwargs: search_calls.append(True) or {
            "crm_status": "connected",
            "properties": [property_item],
        },
    )

    turn = advance_sales_conversation(
        db, enquiry, "i am looking property in pallavaram", "Asia/Kolkata",
    )

    assert turn.message == (
        "Sure! I'd be happy to help you find a property in pallavaram. May I know your name?"
    )
    assert turn.properties == []
    assert enquiry.requirements["location"] == "pallavaram"
    assert enquiry.requirements["sales_assistant"]["step"] == "name"
    assert search_calls == []

    turn = advance_sales_conversation(db, enquiry, "Josh", "Asia/Kolkata")
    assert turn.message == (
        "Nice to meet you, Josh! Are you looking to buy, sell, or rent a property in pallavaram?"
    )

    turn = advance_sales_conversation(
        db, enquiry, "I am looking to buy", "Asia/Kolkata",
    )
    assert turn.message == "Great! What type of property are you interested in?"
    assert search_calls == []

    turn = advance_sales_conversation(db, enquiry, "Apartment", "Asia/Kolkata")
    assert turn.message == "Do you have a preferred BHK configuration?"
    turn = advance_sales_conversation(db, enquiry, "2 BHK", "Asia/Kolkata")
    assert turn.message == "Certainly! What's your approximate budget?"
    turn = advance_sales_conversation(db, enquiry, "Around 60 lakhs", "Asia/Kolkata")
    assert turn.message == "Perfect! Let me find matching properties in pallavaram."
    assert turn.properties == [property_item]
    assert turn.followup_message == (
        "Would you like to connect with our property team through Live Chat or Phone Call?"
    )
    assert turn.followup_actions == [
        {"label": "Live Chat", "value": "Live Chat"},
        {"label": "Phone Call", "value": "Phone Call"},
    ]
    assert search_calls == [True]

    turn = advance_sales_conversation(db, enquiry, "Phone call", "Asia/Kolkata")
    assert turn.message == "Certainly! May I know your availability for the call?"
    assert enquiry.requirements["sales_assistant"]["communication_state"] == "PHONE_CALLBACK_AVAILABILITY"


def test_missing_location_is_asked_after_name_before_intent(db, monkeypatch):
    enquiry = enquiry_for(db)
    monkeypatch.setattr(
        sales_flow,
        "search_inventory",
        lambda *_args, **_kwargs: pytest.fail("Listings must wait until the customer chooses intent."),
    )

    turn = advance_sales_conversation(db, enquiry, "I want a property", "Asia/Kolkata")
    assert turn.message == (
        "Sure! I'd be happy to help you find a property. May I know your name?"
    )

    turn = advance_sales_conversation(db, enquiry, "Josh", "Asia/Kolkata")
    assert turn.message == "Nice to meet you, Josh! Which area or city are you interested in?"

    turn = advance_sales_conversation(db, enquiry, "Porur", "Asia/Kolkata")
    assert turn.message == (
        "Nice to meet you, Josh! Are you looking to buy, sell, or rent a property in Porur?"
    )
    assert enquiry.requirements["sales_assistant"]["step"] == "intent"


def test_name_and_all_search_requirements_in_one_message_search_without_reasking(db, monkeypatch):
    enquiry = enquiry_for(db)
    property_item = {
        "property_id": "crm-porur-2bhk",
        "property_ref": "crm:crm-porur-2bhk",
        "source": "crm",
        "demo_data": False,
        "name": "Porur Heights",
        "location": "Porur",
        "property_type": "Apartment",
        "bhk": 2,
        "price": 6_000_000,
        "availability": "Available",
    }
    search_calls = []
    monkeypatch.setattr(
        sales_flow,
        "search_inventory",
        lambda _db, filters, **kwargs: search_calls.append((filters, kwargs)) or {
            "crm_status": "connected",
            "properties": [property_item],
        },
    )

    turn = advance_sales_conversation(
        db,
        enquiry,
        "My name is Josh. I'm looking to buy a 2 BHK apartment in Porur for around 60 lakhs.",
        "Asia/Kolkata",
    )

    assert turn.message == "Perfect! Let me find matching properties in Porur."
    assert turn.properties == [property_item]
    assert enquiry.customer_name == "Josh"
    assert enquiry.requirements["customer_intent"] == "BUY"
    assert enquiry.requirements["location"] == "Porur"
    assert enquiry.requirements["property_type"] == "Apartment"
    assert enquiry.requirements["bhk"] == 2
    assert enquiry.requirements["budget"] == 6_000_000
    assert search_calls == [(
        {
            "location": "Porur",
            "transaction_type": "sale",
            "property_type": "Apartment",
            "bhk": 2,
            "max_budget": 6_000_000,
            "min_area": None,
            "max_area": None,
            "furnishing": None,
            "amenities": None,
        },
        {"include_crm": True, "include_demo": False},
    )]


def test_budget_change_after_recommendations_runs_a_new_crm_search(db, monkeypatch):
    enquiry = enquiry_for(db)
    search_calls = []
    property_item = {
        "property_id": "crm-porur-home",
        "property_ref": "crm:crm-porur-home",
        "source": "crm",
        "demo_data": False,
        "name": "Porur Home",
        "location": "Porur",
        "property_type": "Apartment",
        "bhk": 2,
        "availability": "Available",
    }
    monkeypatch.setattr(
        sales_flow,
        "search_inventory",
        lambda _db, filters, **_kwargs: search_calls.append(dict(filters)) or {
            "crm_status": "connected",
            "properties": [property_item],
        },
    )

    advance_sales_conversation(
        db,
        enquiry,
        "I'm Josh, buying a 2 BHK apartment in Porur under 60 lakhs.",
        "Asia/Kolkata",
    )
    updated = advance_sales_conversation(
        db, enquiry, "Actually, make my budget 50 lakhs.", "Asia/Kolkata"
    )

    assert len(search_calls) == 2
    assert search_calls[0]["max_budget"] == 6_000_000
    assert search_calls[1]["max_budget"] == 5_000_000
    assert updated.message == "Here are updated properties matching your preferences in Porur."
    assert updated.properties == [property_item]


def test_direct_callback_and_live_chat_skip_property_qualification(db):
    enquiry = enquiry_for(db)

    callback = advance_sales_conversation(
        db, enquiry, "Could someone call me?", "Asia/Kolkata"
    )
    assert callback.message == "Certainly! May I know your availability for the call?"
    assert enquiry.requirements["sales_assistant"]["step"] == "callback_time"
    assert "property_type" not in enquiry.requirements

    enquiry2 = Enquiry(conversation_id="direct-live-chat")
    db.add(enquiry2)
    db.commit()
    live_chat = advance_sales_conversation(
        db, enquiry2, "Please connect me with someone on Live Chat.", "Asia/Kolkata"
    )
    assert "valid mobile number or email address" in live_chat.message
    assert enquiry2.requirements["sales_assistant"]["step"] == "live_chat_contact"
    assert "callback_requested" not in enquiry2.requirements


def test_property_details_request_does_not_repeat_communication_prompt(db):
    enquiry = enquiry_for(db)
    last_search_key = json.dumps({
        "location": "Porur",
        "transaction_type": "sale",
        "property_type": "Apartment",
        "bhk": 2,
        "max_budget": 6_000_000,
        "min_area": None,
        "max_area": None,
        "furnishing": None,
        "amenities": None,
    }, sort_keys=True, separators=(",", ":"))
    enquiry.requirements = {
        "customer_name": "Josh",
        "location": "Porur",
        "customer_intent": "BUY",
        "property_type": "Apartment",
        "bhk": 2,
        "budget": 6_000_000,
        "recommended_properties": [{
            "property_id": "crm-porur-home",
            "property_ref": "crm:crm-porur-home",
            "name": "Porur Home",
        }],
        "sales_assistant": {
            "status": "active",
            "step": "communication_selection",
            "last_search_key": last_search_key,
        },
    }

    turn = advance_sales_conversation(
        db, enquiry, "Can you tell me more about Porur Home?", "Asia/Kolkata"
    )

    assert turn is None
    assert enquiry.requirements["selected_property_ref"] == "crm:crm-porur-home"


def test_live_chat_choice_creates_handoff_request_and_keeps_enquiry_context(db):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.email = "josh@example.com"
    enquiry.requirements = {
        "customer_name": "Josh",
        "email": "josh@example.com",
        "location": "Porur",
        "customer_intent": "BUY",
        "transaction_type": "sale",
        "recommended_property_ids": ["crm-porur-1"],
        "sales_assistant": {"status": "active", "step": "communication_selection"},
    }

    turn = advance_sales_conversation(db, enquiry, "Live chat", "Asia/Kolkata")

    assert turn.should_sync is True
    assert turn.should_handoff is True
    assert turn.message == ""
    assert enquiry.requirements["live_chat_requested"] is True
    assert enquiry.requirements["sales_assistant"]["step"] == "live_chat_pending"
    assert "Josh" in turn.message or enquiry.customer_name == "Josh"
    assert "Porur" in enquiry.summary


def test_live_chat_requires_one_valid_contact_without_starting_callback(db):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "customer_name": "Josh",
        "location": "Porur",
        "customer_intent": "BUY",
        "recommended_properties": [{
            "property_id": "crm-porur-1",
            "property_ref": "crm:crm-porur-1",
            "name": "Porur Heights",
        }],
        "sales_assistant": {"status": "active", "step": "communication_selection"},
    }

    turn = advance_sales_conversation(db, enquiry, "Live Chat", "Asia/Kolkata")
    assert turn.should_handoff is False
    assert "mobile number or email address" in turn.message
    assert enquiry.requirements["sales_assistant"]["step"] == "live_chat_contact"
    assert enquiry.requirements["sales_assistant"]["communication_state"] == "LIVE_CHAT_HANDOVER"

    turn = advance_sales_conversation(db, enquiry, "josh@", "Asia/Kolkata")
    assert turn.should_handoff is False
    assert "email address doesn't look valid" in turn.message
    assert "callback_requested" not in enquiry.requirements

    turn = advance_sales_conversation(db, enquiry, "josh@example.com", "Asia/Kolkata")
    assert turn.should_sync is True
    assert turn.should_handoff is True
    assert enquiry.email == "josh@example.com"
    assert "callback_requested" not in enquiry.requirements


def test_live_chat_contact_can_switch_to_phone_call_before_handoff(db):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "customer_name": "Josh",
        "location": "Porur",
        "customer_intent": "BUY",
        "live_chat_requested": True,
        "live_chat_status": "COLLECTING_CONTACT",
        "live_chat_workflow": {"status": "COLLECTING_CONTACT"},
        "sales_assistant": {"status": "active", "step": "live_chat_contact"},
    }

    turn = advance_sales_conversation(db, enquiry, "Phone Call", "Asia/Kolkata")

    assert turn.should_handoff is False
    assert turn.message == "Certainly! May I know your availability for the call?"
    assert "live_chat_requested" not in enquiry.requirements
    assert enquiry.requirements["sales_assistant"]["communication_state"] == "PHONE_CALLBACK_AVAILABILITY"


def test_new_callback_after_recorded_request_gets_a_new_idempotency_key(db):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "customer_name": "Josh",
        "location": "Porur",
        "customer_intent": "BUY",
        "callback_workflow": {"request_id": "previous-request", "status": "RECORDED"},
        "callback_enquiry": {"request_id": "previous-request", "status": "RECORDED"},
        "sales_assistant": {"status": "active", "step": "communication_selection"},
    }

    advance_sales_conversation(db, enquiry, "Phone Call", "Asia/Kolkata")

    callback = enquiry.requirements["callback_workflow"]
    assert callback["request_id"] != "previous-request"
    assert callback["status"] == "COLLECTING"


def test_explicit_second_phone_call_starts_a_fresh_callback_request(db):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "customer_name": "Josh",
        "location": "Porur",
        "customer_intent": "BUY",
        "callback_requested": True,
        "preferred_callback_date": "2026-12-24",
        "preferred_callback_time": "16:00",
        "preferred_callback_at": "2026-12-24T10:30:00+00:00",
        "preferred_callback_timezone": "Asia/Kolkata",
        "callback_workflow": {"request_id": "previous-request", "status": "RECORDED"},
        "callback_enquiry": {"request_id": "previous-request", "status": "RECORDED"},
        "sales_assistant": {
            "status": "active",
            "step": "communication_selection",
            "crm_sync_status": "saved",
        },
    }

    turn = advance_sales_conversation(db, enquiry, "Phone Call", "Asia/Kolkata")

    assert turn.message == "Certainly! May I know your availability for the call?"
    assert enquiry.requirements["callback_workflow"]["request_id"] != "previous-request"
    assert "preferred_callback_at" not in enquiry.requirements


def test_property_card_selection_saves_only_a_recommended_property(db):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "customer_name": "Josh",
        "location": "Porur",
        "customer_intent": "BUY",
        "recommended_properties": [{
            "property_id": "crm-porur-1",
            "property_ref": "crm:crm-porur-1",
            "name": "Porur Heights",
        }],
        "sales_assistant": {"status": "active", "step": "communication_selection"},
    }

    turn = advance_sales_conversation(
        db,
        enquiry,
        "I'd like to select this property.",
        "Asia/Kolkata",
        selected_property_ref="crm:crm-porur-1",
    )

    assert turn.message == "I've noted Porur Heights as your selected property."
    assert enquiry.requirements["selected_property_id"] == "crm-porur-1"
    assert enquiry.requirements["selected_property_ref"] == "crm:crm-porur-1"
    assert enquiry.requirements["interested_property_ids"] == ["crm-porur-1"]
    assert enquiry.requirements["sales_assistant"]["communication_state"] == "COMMUNICATION_SELECTION"


def test_buyer_flow_collects_name_intent_and_searches_only_real_crm_listings(db, monkeypatch):
    enquiry = enquiry_for(db)
    now = datetime(2026, 12, 23, 11, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    turn = advance_sales_conversation(
        db, enquiry, "I'm looking for a 3 BHK apartment in Porur under ₹1 crore.",
        "Asia/Kolkata", now=now,
    )
    assert turn.message == (
        "Sure! I'd be happy to help you find a property in Porur. May I know your name?"
    )
    assert enquiry.requirements["location"] == "Porur"
    assert enquiry.requirements["bhk"] == 3
    assert enquiry.requirements["budget"] == 10_000_000

    turn = advance_sales_conversation(db, enquiry, "Josh", "Asia/Kolkata", now=now)
    assert turn.message == (
        "Nice to meet you, Josh! Are you looking to buy, sell, or rent a property in Porur?"
    )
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

    assert turn.properties == [crm_property]
    assert "Perfect! Let me find matching properties in Porur." in turn.message
    assert turn.followup_message == (
        "Would you like to connect with our property team through Live Chat or Phone Call?"
    )
    assert turn.followup_actions == [
        {"label": "Live Chat", "value": "Live Chat"},
        {"label": "Phone Call", "value": "Phone Call"},
    ]
    assert search_calls == [({
        "location": "Porur",
        "transaction_type": "sale",
        "property_type": "Apartment",
        "bhk": 3,
        "max_budget": 10_000_000,
        "min_area": None,
        "max_area": None,
        "furnishing": None,
        "amenities": None,
    }, True, False)]
    assert enquiry.requirements["recommended_property_ids"] == ["crm-porur-1"]

    turn = advance_sales_conversation(db, enquiry, "Phone call", "Asia/Kolkata", now=now)
    assert turn.message == "Certainly! May I know your availability for the call?"
    assert enquiry.requirements["interested_property_ids"] == ["crm-porur-1"]


def test_tl_buyer_flow_includes_all_deduplicated_crm_results(db, monkeypatch):
    enquiry = enquiry_for(db)
    crm_properties = [
        {
            "property_id": f"crm-{index}",
            "property_ref": f"crm:crm-{index}",
            "source": "crm",
            "name": f"Porur Home {index}",
            "location": "Porur",
            "property_type": "Apartment",
            "availability": "Available",
        }
        for index in range(1, 6)
    ]
    demo_properties = [
        {
            **crm_properties[0],
            "property_id": "demo-duplicate",
            "property_ref": "demo:demo-duplicate",
            "source": "haven_demo",
            "demo_data": True,
        },
        *[
            {
                "property_id": f"demo-{index}",
                "property_ref": f"demo:demo-{index}",
                "source": "haven_demo",
                "demo_data": True,
                "name": f"Porur Demo Home {index}",
                "location": "Porur",
                "property_type": "Apartment",
                "availability": "Available",
            }
            for index in range(1, 4)
        ],
    ]
    monkeypatch.setattr(
        sales_flow,
        "search_inventory",
        lambda *_args, **_kwargs: {
            "properties": crm_properties + demo_properties,
            "crm_status": "connected",
        },
    )
    now = datetime(2026, 12, 23, 8, 0, tzinfo=ZoneInfo("UTC"))

    turn = advance_sales_conversation(
        db, enquiry, "I'm looking for a property at Porur.", "Asia/Kolkata", now=now
    )
    assert (
        turn.message
        == "Sure! I'd be happy to help you find a property in Porur. May I know your name?"
    )
    turn = advance_sales_conversation(db, enquiry, "Josh", "Asia/Kolkata", now=now)
    assert turn.message == (
        "Nice to meet you, Josh! Are you looking to buy, sell, or rent a property in Porur?"
    )
    turn = advance_sales_conversation(
        db, enquiry, "I'm looking to buy in Porur.", "Asia/Kolkata", now=now
    )
    assert turn.message == "Great! What type of property are you interested in?"
    turn = advance_sales_conversation(db, enquiry, "Apartment", "Asia/Kolkata", now=now)
    assert turn.message == "Do you have a preferred BHK configuration?"
    turn = advance_sales_conversation(db, enquiry, "2 BHK", "Asia/Kolkata", now=now)
    assert turn.message == "Certainly! What's your approximate budget?"
    turn = advance_sales_conversation(
        db, enquiry, "Around 60 lakhs", "Asia/Kolkata", now=now
    )
    assert len(turn.properties) == 5
    assert all(item.get("demo_data") is not True for item in turn.properties)
    assert len({item["name"] for item in turn.properties}) == 5
    assert turn.message == "Perfect! Let me find matching properties in Porur."
    assert turn.followup_message == (
        "Would you like to connect with our property team through Live Chat or Phone Call?"
    )
    assert turn.followup_actions == [
        {"label": "Live Chat", "value": "Live Chat"},
        {"label": "Phone Call", "value": "Phone Call"},
    ]
    turn = advance_sales_conversation(db, enquiry, "Phone call", "Asia/Kolkata", now=now)
    assert turn.message == "Certainly! May I know your availability for the call?"
    turn = advance_sales_conversation(
        db,
        enquiry,
        "3:00 PM today for Porur Home 2",
        "Asia/Kolkata",
        now=now,
    )
    assert "23 December 2026 at 3:00 PM IST" in turn.message
    assert "May I have your mobile number and email address?" in turn.message
    assert enquiry.requirements["selected_property_id"] == "crm-2"

    turn = advance_sales_conversation(
        db,
        enquiry,
        "+91 98765 43210 and josh@example.com",
        "Asia/Kolkata",
        now=now,
    )
    assert turn.should_sync is True
    assert turn.should_handoff is False
    assert enquiry.requirements["phone"] == "+919876543210"
    assert enquiry.requirements["email"] == "josh@example.com"
    assert enquiry.requirements["preferred_callback_date"] == "2026-12-23"
    assert enquiry.requirements["preferred_callback_time"] == "15:00"
    assert enquiry.requirements["selected_property_id"] == "crm-2"


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("Yes", "Sure! What else can I help you with?"),
        ("No", "Thank you for contacting HAVEN Real Estate. Have a wonderful day!"),
    ],
)
def test_post_callback_yes_and_no_responses(db, answer, expected):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "sales_assistant": {
            "status": "complete",
            "step": "after_callback",
            "crm_sync_status": "saved",
        }
    }

    turn = advance_sales_conversation(db, enquiry, answer, "Asia/Kolkata")

    assert turn.message == expected


def test_post_callback_followup_does_not_resubmit_saved_callback(db, monkeypatch):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "location": "Porur",
        "customer_intent": "BUY",
        "transaction_type": "sale",
        "callback_requested": True,
        "phone": "+919876543210",
        "email": "josh@example.com",
        "preferred_callback_date": "2026-12-23",
        "preferred_callback_time": "15:00",
        "preferred_callback_at": "2026-12-23T15:00:00+05:30",
        "preferred_callback_timezone": "Asia/Kolkata",
        "sales_assistant": {
            "status": "complete",
            "step": "after_callback",
            "crm_sync_status": "saved",
            "last_search_key": "Porur|sale|||",
        },
    }
    search_calls = []
    monkeypatch.setattr(
        sales_flow,
        "search_inventory",
        lambda *_args, **_kwargs: search_calls.append(True),
    )

    turn = advance_sales_conversation(db, enquiry, "Yes", "Asia/Kolkata")
    assert turn.message == "Sure! What else can I help you with?"
    turn = advance_sales_conversation(
        db, enquiry, "Tell me more about Porur Home", "Asia/Kolkata"
    )

    assert turn is None
    assert search_calls == []


def test_declining_live_chat_or_phone_does_not_collect_contact_details(db):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "location": "Porur",
        "customer_intent": "BUY",
        "sales_assistant": {"status": "active", "step": "consultant"},
    }

    first = advance_sales_conversation(db, enquiry, "No", "Asia/Kolkata")
    assert first.message == "No problem. What else can I help you with?"
    assert "callback_requested" not in enquiry.requirements
    assert "phone" not in enquiry.requirements
    assert "email" not in enquiry.requirements
    assert enquiry.requirements["sales_assistant"]["step"] == "continue"

    second = advance_sales_conversation(
        db, enquiry, "Can you explain the mortgage process?", "Asia/Kolkata"
    )
    assert second is None
    assert "callback_requested" not in enquiry.requirements
    assert "phone" not in enquiry.requirements
    assert "email" not in enquiry.requirements


def test_direct_site_visit_search_skips_callback_and_offers_matching_properties(db, monkeypatch):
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
    assert first_turn.properties == [property_item]
    assert enquiry.requirements.get("customer_intent") is None
    assert first_turn.followup_message is None
    assert first_turn.should_sync is False
    assert enquiry.requirements["site_visit_workflow"]["status"] == "SEARCHING"
    assert search_calls == [({
        "location": "Porur",
        "transaction_type": None,
        "property_type": None,
        "bhk": None,
        "max_budget": None,
        "min_area": None,
        "max_area": None,
        "furnishing": None,
        "amenities": None,
    }, True, False)]

    turn = advance_sales_conversation(
        db, enquiry, "I want to visit Porur Home.", "Asia/Kolkata",
    )
    assert turn.message == ""
    assert turn.suppress_response is True
    assert turn.followup_message is None
    assert enquiry.requirements["selected_property_id"] == "crm-porur-1"
    assert enquiry.requirements["site_visit_workflow"]["status"] == "PROPERTY_SELECTED"


def test_site_visit_request_pauses_unsubmitted_callback_workflow(db, monkeypatch):
    enquiry = enquiry_for(db)
    enquiry.requirements = {
        "location": "Porur",
        "customer_name": "Josh",
        "customer_intent": "BUY",
        "callback_requested": True,
        "preferred_callback_date": "2026-12-24",
        "preferred_callback_time": "16:00",
        "sales_assistant": {"status": "active", "step": "phone"},
    }
    monkeypatch.setattr(sales_flow, "search_inventory", lambda *_args, **_kwargs: {
        "crm_status": "connected",
        "properties": [],
    })

    turn = advance_sales_conversation(
        db, enquiry, "I want to book a site visit in Porur.", "Asia/Kolkata",
    )

    assert turn.should_sync is False
    assert "callback_requested" not in enquiry.requirements
    assert enquiry.requirements["callback_workflow"] == {
        "status": "PAUSED_BY_SITE_VISIT",
        "preferred_callback_date": "2026-12-24",
        "preferred_callback_time": "16:00",
        "preferred_callback_at": None,
        "timezone": None,
    }
    assert enquiry.requirements["site_visit_workflow"]["status"] == "SEARCHING"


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

    assert "I have your availability as 24 December 2026 at 4:00 PM IST." in turn.message
    assert "May I have your mobile number and email address?" in turn.message
    assert enquiry.requirements["preferred_callback_date"] == "2026-12-24"
    assert enquiry.requirements["preferred_callback_time"] == "16:00"
    assert enquiry.requirements["preferred_callback_at"] == "2026-12-24T10:30:00+00:00"
    assert enquiry.requirements["preferred_callback_timezone"] == "Asia/Kolkata"


@pytest.mark.parametrize(
    ("phone", "expected"),
    [
        ("9876543210", "+919876543210"),
        ("+91 98765 43210", "+919876543210"),
    ],
)
def test_callback_accepts_indian_mobile_with_or_without_country_code(db, phone, expected):
    enquiry = enquiry_for(db)
    enquiry.requirements = {
        "location": "Porur",
        "customer_name": "Josh",
        "customer_intent": "BUY",
        "callback_requested": True,
        "preferred_callback_date": "2026-12-24",
        "preferred_callback_time": "16:00",
        "preferred_callback_at": "2026-12-24T10:30:00+00:00",
        "sales_assistant": {"status": "active", "step": "phone"},
    }

    turn = advance_sales_conversation(db, enquiry, phone, "Asia/Kolkata")

    assert enquiry.requirements["phone"] == expected
    assert turn.message == "May I have your email address?"


def test_callback_rejects_non_indian_or_invalid_mobile_numbers(db):
    enquiry = enquiry_for(db)
    enquiry.requirements = {
        "location": "Porur",
        "customer_name": "Josh",
        "customer_intent": "BUY",
        "callback_requested": True,
        "preferred_callback_date": "2026-12-24",
        "preferred_callback_time": "16:00",
        "preferred_callback_at": "2026-12-24T10:30:00+00:00",
        "sales_assistant": {"status": "active", "step": "phone"},
    }

    turn = advance_sales_conversation(db, enquiry, "+1 202 555 0100", "Asia/Kolkata")

    assert "phone" not in enquiry.requirements
    assert "doesn't look valid" in turn.message


def test_side_question_during_callback_keeps_current_collection_step(db):
    enquiry = enquiry_for(db)
    enquiry.requirements = {
        "location": "Porur",
        "customer_name": "Josh",
        "customer_intent": "BUY",
        "callback_requested": True,
        "preferred_callback_date": "2026-12-24",
        "preferred_callback_time": "16:00",
        "preferred_callback_at": "2026-12-24T10:30:00+00:00",
        "sales_assistant": {"status": "active", "step": "phone"},
    }

    turn = advance_sales_conversation(db, enquiry, "Is Porur a good area?", "Asia/Kolkata")

    assert turn is None
    assert enquiry.requirements["sales_assistant"]["step"] == "phone"
    assert "phone" not in enquiry.requirements


def test_seller_flow_collects_property_type_location_and_expected_price(db):
    enquiry = enquiry_for(db)

    turn = advance_sales_conversation(
        db, enquiry, "I want to sell my apartment in Chennai.", "Asia/Kolkata",
    )
    assert turn.message == (
        "Sure! I'd be happy to help you find a property in Chennai. May I know your name?"
    )
    turn = advance_sales_conversation(db, enquiry, "Josh", "Asia/Kolkata")
    assert turn.message == "What is your expected selling price?"
    turn = advance_sales_conversation(db, enquiry, "₹80 lakhs", "Asia/Kolkata")

    assert enquiry.requirements["location"] == "Chennai"
    assert enquiry.requirements["customer_intent"] == "SELL"
    assert enquiry.requirements["property_type"] == "Apartment"
    assert enquiry.requirements["seller_expected_price"] == 8_000_000
    assert turn.followup_message == (
        "Would you like to connect with our property team through Live Chat or Phone Call?"
    )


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
    assert "valid 10-digit Indian mobile number" in turn.message
    assert "phone" not in enquiry.requirements

    turn = advance_sales_conversation(db, enquiry, "+91 98765 43210", "Asia/Kolkata")
    assert turn.message == "May I have your email address?"
    assert enquiry.phone == "+919876543210"

    turn = advance_sales_conversation(db, enquiry, "josh@", "Asia/Kolkata")
    assert "doesn't look valid" in turn.message
    assert enquiry.phone == "+919876543210"
    assert "email" not in enquiry.requirements

    turn = advance_sales_conversation(db, enquiry, "josh@example.com", "Asia/Kolkata")
    assert turn.should_sync is True
    assert turn.should_handoff is False
    assert enquiry.email == "josh@example.com"


def test_combined_contact_step_keeps_valid_detail_and_reasks_only_invalid_email(db):
    enquiry = enquiry_for(db)
    enquiry.customer_name = "Josh"
    enquiry.requirements = {
        "customer_name": "Josh",
        "location": "Porur",
        "customer_intent": "BUY",
        "callback_requested": True,
        "preferred_callback_date": "2026-12-24",
        "preferred_callback_time": "16:00",
        "preferred_callback_at": "2026-12-24T10:30:00+00:00",
        "preferred_callback_timezone": "Asia/Kolkata",
        "sales_assistant": {"status": "active", "step": "contact"},
    }

    turn = advance_sales_conversation(
        db, enquiry, "+91 98765 43210 and josh@", "Asia/Kolkata",
    )

    assert enquiry.requirements["phone"] == "+919876543210"
    assert "email" not in enquiry.requirements
    assert "email address doesn't look valid" in turn.message

    turn = advance_sales_conversation(db, enquiry, "josh@example.com", "Asia/Kolkata")

    assert turn.should_sync is True
    assert enquiry.requirements["phone"] == "+919876543210"
    assert enquiry.requirements["email"] == "josh@example.com"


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
    assert turn.message == "What is your expected selling price?"

    turn = advance_sales_conversation(db, enquiry, "₹80 lakhs", "Asia/Kolkata")

    assert enquiry.requirements["seller_expected_price"] == 8_000_000
    assert turn.followup_message == (
        "Would you like to connect with our property team through Live Chat or Phone Call?"
    )
    assert turn.properties == []


@pytest.mark.parametrize(
    ("crm_status", "expected_text"),
    [
        ("connected", "only illustrative demo listings"),
        ("unavailable", "can't access live property listings"),
        ("not_configured", "can't access live property listings"),
    ],
)
def test_missing_or_unavailable_live_inventory_never_shows_demo_results(
    db, monkeypatch, crm_status, expected_text,
):
    enquiry = enquiry_for(db)
    monkeypatch.setattr(
        sales_flow,
        "search_inventory",
        lambda *_args, **_kwargs: {
            "crm_status": crm_status,
            "demo_total": 1,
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
        db, enquiry,
        "I want to buy a 2 BHK apartment in Porur for 60 lakhs. My name is Josh.",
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
        db, enquiry, "I'd like to rent a 2 BHK apartment in Anna Nagar.",
        "Asia/Kolkata",
    )

    assert enquiry.customer_name == "Josh"
    assert enquiry.requirements["customer_intent"] == "RENT"
    assert enquiry.requirements["location"] == "Anna Nagar"
    assert "callback_requested" not in enquiry.requirements
    assert "preferred_callback_at" not in enquiry.requirements
    assert "interested_property_ids" not in enquiry.requirements
    assert turn.message == "Certainly! What's your approximate budget?"

    turn = advance_sales_conversation(db, enquiry, "No budget preference", "Asia/Kolkata")
    assert turn.followup_message == (
        "Would you like to connect with our property team through Live Chat or Phone Call?"
    )
