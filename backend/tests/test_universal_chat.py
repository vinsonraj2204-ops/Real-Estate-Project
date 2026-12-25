import pytest
from datetime import datetime
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from zoneinfo import ZoneInfo

from backend.app.database import Base
from backend.app.models import Conversation, Enquiry
from backend.app import agent, main, universal_chat
from backend.app.seed import seed_properties


def make_db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine, expire_on_commit=False)()
    db.add(Conversation(id="universal-chat"))
    db.add(Enquiry(conversation_id="universal-chat"))
    db.commit()
    return db


def enquiry(db):
    return db.query(Enquiry).filter_by(conversation_id="universal-chat").one()


def test_porur_location_only_asks_name_before_search(monkeypatch):
    db = make_db()
    called = []
    monkeypatch.setattr(universal_chat, "_search", lambda *_args: called.append(True) or {})

    turn = universal_chat.advance_universal_chat(
        db, enquiry(db), "Hi", "Asia/Kolkata",
    )
    assert "Welcome to HAVEN" in turn.message

    turn = universal_chat.advance_universal_chat(
        db, enquiry(db), "I'm looking for a property in Porur", "Asia/Kolkata",
    )
    assert turn.message == "May I know your name, please?"
    turn = universal_chat.advance_universal_chat(
        db, enquiry(db), "Josh", "Asia/Kolkata",
    )
    assert turn.message == (
        "Nice to meet you, Josh! Are you looking to buy, sell or rent in Porur?"
    )
    assert called == []


@pytest.mark.parametrize(
    "reply",
    ["I am sakthi", "I'm Sakthi", "My name is Sakthi", "Sakthi"],
)
def test_name_reply_is_not_misclassified_as_location(reply, monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {"universal_chat": {"state": universal_chat.COLLECT_NAME}}
    monkeypatch.setattr(
        universal_chat,
        "_search",
        lambda *_args: pytest.fail("Property search must wait for intent and location."),
    )

    turn = universal_chat.advance_universal_chat(db, eq, reply, "Asia/Kolkata")

    assert turn.message == (
        "Nice to meet you, Sakthi! Are you looking to buy, sell, or rent a property?"
    )
    assert eq.customer_name == "Sakthi"
    assert eq.requirements["customer_name"] == "Sakthi"
    assert "location" not in eq.requirements
    assert eq.requirements["universal_chat"]["state"] == universal_chat.IDENTIFY_INTENT


@pytest.mark.parametrize("reply", ["K", "A" * 161])
def test_invalid_customer_name_is_rejected_while_collecting_name(reply, monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {"universal_chat": {"state": universal_chat.COLLECT_NAME}}
    monkeypatch.setattr(universal_chat, "interpret_customer_turn", lambda _text: None)
    monkeypatch.setattr(
        universal_chat,
        "_search",
        lambda *_args: pytest.fail("A property search must wait for a valid full name."),
    )

    turn = universal_chat.advance_universal_chat(db, eq, reply, "Asia/Kolkata")

    assert turn.message == "Please provide your full name (2 to 160 characters)."
    assert eq.customer_name is None
    assert "customer_name" not in eq.requirements
    assert eq.requirements["universal_chat"]["state"] == universal_chat.COLLECT_NAME


@pytest.mark.parametrize("reply", ["My name is K", "I am " + ("A" * 161)])
def test_invalid_explicit_customer_name_is_rejected(reply, monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {"universal_chat": {"state": universal_chat.COLLECT_NAME}}
    monkeypatch.setattr(universal_chat, "interpret_customer_turn", lambda _text: None)

    turn = universal_chat.advance_universal_chat(db, eq, reply, "Asia/Kolkata")

    assert turn.message == "Please provide your full name (2 to 160 characters)."
    assert eq.customer_name is None
    assert "customer_name" not in eq.requirements


def test_invalid_interpreted_customer_name_is_not_saved(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {"universal_chat": {"state": universal_chat.COLLECT_NAME}}
    monkeypatch.setattr(
        universal_chat,
        "interpret_customer_turn",
        lambda _text: {
            "normalized_english": "K",
            "language": "English",
            "fields": {"customer_name": "K"},
        },
    )

    turn = universal_chat.advance_universal_chat(db, eq, "K", "Asia/Kolkata")

    assert turn.message == "Please provide your full name (2 to 160 characters)."
    assert eq.customer_name is None
    assert "customer_name" not in eq.requirements


def test_name_reply_does_not_become_a_location_when_sales_step_state_is_out_of_sync(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {
        "customer_intent": "BUY",
        "universal_chat": {"state": universal_chat.COLLECT_LOCATION},
        "sales_assistant": {"step": "name"},
    }
    monkeypatch.setattr(
        universal_chat,
        "_search",
        lambda *_args: pytest.fail("An unprovided location must not trigger property search."),
    )

    turn = universal_chat.advance_universal_chat(db, eq, "I am sakthi", "Asia/Kolkata")

    assert turn.message == "Sure, Sakthi! Which location or area are you interested in?"
    assert eq.customer_name == "Sakthi"
    assert "location" not in eq.requirements
    assert eq.requirements["universal_chat"]["state"] == universal_chat.COLLECT_LOCATION


@pytest.mark.parametrize(
    ("reply", "intent"),
    [
        ("I want to buy", "BUY"),
        ("I want to sell", "SELL"),
        ("I want to rent", "RENT"),
    ],
)
def test_buy_sell_rent_answers_advance_to_missing_location(reply, intent, monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Sakthi"
    eq.requirements = {
        "customer_name": "Sakthi",
        "universal_chat": {"state": universal_chat.IDENTIFY_INTENT},
    }
    monkeypatch.setattr(
        universal_chat,
        "_search",
        lambda *_args: pytest.fail("Property search must wait for a location."),
    )

    turn = universal_chat.advance_universal_chat(db, eq, reply, "Asia/Kolkata")

    assert turn.message == "Sure, Sakthi! Which location or area are you interested in?"
    assert eq.requirements["customer_intent"] == intent
    assert "location" not in eq.requirements
    assert eq.requirements["universal_chat"]["state"] == universal_chat.COLLECT_LOCATION


def test_location_reply_advances_to_missing_intent_without_search(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Sakthi"
    eq.requirements = {
        "customer_name": "Sakthi",
        "universal_chat": {"state": universal_chat.COLLECT_LOCATION},
    }
    monkeypatch.setattr(
        universal_chat,
        "_search",
        lambda *_args: pytest.fail("Property search must wait for an intent."),
    )

    turn = universal_chat.advance_universal_chat(db, eq, "Porur", "Asia/Kolkata")

    assert turn.message == (
        "Nice to meet you, Sakthi! Are you looking to buy, sell or rent in Porur?"
    )
    assert eq.requirements["location"] == "Porur"


def test_combined_name_intent_and_location_are_saved_before_search(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {"universal_chat": {"state": universal_chat.COLLECT_NAME}}
    searches = []
    listing = {
        "property_id": "porur-1",
        "property_ref": "crm:porur-1",
        "name": "Porur Home",
        "location": "Porur",
        "source": "crm",
        "demo_data": False,
    }

    def fake_search(_db, requirements):
        searches.append(dict(requirements))
        return {"crm_status": "connected", "properties": [listing]}

    monkeypatch.setattr(universal_chat, "_search", fake_search)

    turn = universal_chat.advance_universal_chat(
        db,
        eq,
        "I am Sakthi, looking to buy in Porur",
        "Asia/Kolkata",
    )

    assert turn.properties == [listing]
    assert turn.followup_message == universal_chat.PROPERTY_FOLLOWUP
    assert eq.requirements["customer_name"] == "Sakthi"
    assert eq.requirements["customer_intent"] == "BUY"
    assert eq.requirements["location"] == "Porur"
    assert searches[0]["location"] == "Porur"
    assert searches[0]["transaction_type"] == "sale"


def test_natural_buy_flow_extracts_all_initial_facts(monkeypatch):
    db = make_db()
    listing = {
        "property_id": "vel-1",
        "property_ref": "crm:vel-1",
        "name": "Velachery Homes",
        "location": "Velachery",
        "property_type": "Apartment",
        "bhk": 3,
        "price": 8_500_000,
        "source": "crm",
        "demo_data": False,
    }
    monkeypatch.setattr(
        universal_chat,
        "_search",
        lambda *_args: {"crm_status": "connected", "properties": [listing]},
    )

    universal_chat.advance_universal_chat(
        db, enquiry(db), "My name is Priya and I'm looking for a 3 BHK apartment in Velachery under 90 lakhs", "Asia/Kolkata",
    )
    turn = universal_chat.advance_universal_chat(
        db, enquiry(db), "I want to buy", "Asia/Kolkata",
    )

    assert turn.message == (
        "Certainly, Priya! Let me find properties available in Velachery."
    )
    assert turn.properties == [listing]
    assert turn.followup_message == universal_chat.PROPERTY_FOLLOWUP
    assert turn.followup_actions == universal_chat.PROPERTY_FOLLOWUP_ACTIONS


def test_changed_location_performs_a_new_search(monkeypatch):
    db = make_db()
    item = {
        "property_id": "coimbatore-1",
        "property_ref": "crm:coimbatore-1",
        "name": "Coimbatore Residence",
        "location": "Coimbatore",
        "property_type": "Apartment",
        "source": "crm",
        "demo_data": False,
    }
    searches = []

    def fake_search(_db, requirements):
        searches.append(dict(requirements))
        return {"crm_status": "connected", "properties": [item]}

    monkeypatch.setattr(universal_chat, "_search", fake_search)

    universal_chat.advance_universal_chat(
        db, enquiry(db), "My name is Arjun. I'm looking to buy an apartment in Coimbatore", "Asia/Kolkata",
    )
    turn = universal_chat.advance_universal_chat(
        db, enquiry(db), "Actually, show me properties in Porur instead", "Asia/Kolkata",
    )

    assert "Let me find properties available in Porur." in turn.message
    assert searches[-1]["location"] == "Porur"


def test_phone_callback_submits_only_after_datetime_phone_and_email(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {
        "customer_name": "Bachan",
        "location": "Saidapet",
        "customer_intent": "BUY",
        "property_type": "Apartment",
    }
    db.commit()
    now = datetime(2026, 12, 24, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    turn = universal_chat.advance_universal_chat(
        db, eq, "Phone call", "Asia/Kolkata", now=now,
    )
    assert turn.message == "When would be a convenient date and time for our colleague to call you?"
    assert turn.should_sync is False
    assert eq.requirements["callback_workflow"]["state"] == "awaiting_callback_datetime"
    assert eq.requirements["callback_workflow"]["state_history"] == ["awaiting_callback_datetime"]
    assert "callback_requested" not in eq.requirements
    assert "callback_enquiry" not in eq.requirements
    assert "callback_requests" not in eq.requirements

    turn = universal_chat.advance_universal_chat(
        db, eq, "December 26, 2026, 11 AM", "Asia/Kolkata", now=now,
    )
    assert turn.message == "Thank you. May I have your phone number, please?"
    assert turn.should_sync is False
    assert eq.requirements["callback_workflow"]["state"] == "awaiting_callback_phone"
    assert "awaiting_callback_datetime" in eq.requirements["callback_workflow"]["state_history"]
    assert "callback_requested" not in eq.requirements
    db.commit()
    db.expire_all()
    eq = enquiry(db)
    assert eq.requirements["callback_workflow"]["state"] == "awaiting_callback_phone"

    turn = universal_chat.advance_universal_chat(
        db, eq, "+91 98765 43210", "Asia/Kolkata", now=now,
    )
    assert turn.message == "May I have your email address, please?"
    assert turn.should_sync is False
    assert eq.phone == "+919876543210"
    assert eq.requirements["callback_workflow"]["state"] == "awaiting_callback_email"
    assert "callback_requested" not in eq.requirements

    turn = universal_chat.advance_universal_chat(
        db, eq, "bachan@example.com", "Asia/Kolkata", now=now,
    )
    assert turn.should_sync is True
    assert turn.message == "I’m submitting your callback request to the property team."
    assert eq.email == "bachan@example.com"
    assert eq.requirements["callback_requested"] is True
    callback = eq.requirements["callback_enquiry"]
    assert callback["communication_type"] == "phone_call"
    assert callback["request_status"] == "pending_callback"
    assert callback["conversation_id"] == eq.conversation_id
    assert callback["preferred_callback"]["date"] == "2026-12-26"
    assert callback["preferred_callback"]["time"] == "11:00"
    assert callback["customer"] == {
        "name": "Bachan",
        "phone": "+919876543210",
        "email": "bachan@example.com",
    }
    assert callback["location"] == "Saidapet"
    assert callback["intent"] == "BUY"
    assert callback["requirements"]["property_type"] == "Apartment"
    assert eq.requirements["callback_workflow"]["state"] == "submitting_callback"
    assert eq.requirements["callback_workflow"]["state_history"][-1] == "submitting_callback"
    request_id = callback["request_id"]
    assert len(eq.requirements["callback_requests"]) == 1
    retry = universal_chat.advance_universal_chat(
        db, eq, "Please retry", "Asia/Kolkata", now=now,
    )
    assert retry.should_sync is False
    assert eq.requirements["callback_enquiry"]["request_id"] == request_id
    assert len(eq.requirements["callback_requests"]) == 1

    workflow = dict(eq.requirements["callback_workflow"])
    workflow["status"] = "RETRY_REQUIRED"
    eq.requirements["callback_workflow"] = workflow
    eq.requirements["callback_status"] = "RETRY_REQUIRED"
    retry = universal_chat.advance_universal_chat(
        db, eq, "Please retry", "Asia/Kolkata", now=now,
    )
    assert retry.should_sync is True
    assert eq.requirements["callback_workflow"]["request_id"] == request_id
    assert len(eq.requirements["callback_requests"]) == 1


@pytest.mark.parametrize("selection", ["phonecall", "phonecalll", "phone call"])
def test_phone_call_selection_variants_start_callback_draft(selection):
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Bachan"
    eq.requirements = {
        "customer_name": "Bachan",
        "location": "Saidapet",
        "customer_intent": "BUY",
    }

    turn = universal_chat.advance_universal_chat(
        db, eq, selection, "Asia/Kolkata",
        now=datetime(2026, 12, 24, 6, 41, tzinfo=ZoneInfo("Asia/Kolkata")),
    )

    assert turn.message == "When would be a convenient date and time for our colleague to call you?"
    assert eq.requirements["callback_workflow"]["state"] == "awaiting_callback_datetime"


@pytest.mark.parametrize(
    ("message", "expected_time", "expected_utc"),
    [
        ("today 7pm", "19:00", "2026-12-24T13:30:00+00:00"),
        ("today 12:11 pm", "12:11", "2026-12-24T06:41:00+00:00"),
    ],
)
def test_callback_draft_keeps_today_times_in_asia_kolkata(
    message, expected_time, expected_utc,
):
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Bachan"
    eq.requirements = {
        "customer_name": "Bachan",
        "location": "Saidapet",
        "customer_intent": "BUY",
        "callback_workflow": {"state": "awaiting_callback_datetime"},
    }
    now = datetime(2026, 12, 24, 6, 41, tzinfo=ZoneInfo("Asia/Kolkata"))

    turn = universal_chat.advance_universal_chat(
        db, eq, message, "Asia/Kolkata", now=now,
    )

    assert turn.message == "Thank you. May I have your phone number, please?"
    assert eq.requirements["preferred_callback_date"] == "2026-12-24"
    assert eq.requirements["preferred_callback_time"] == expected_time
    assert eq.requirements["preferred_callback_at"] == expected_utc
    assert eq.requirements["preferred_callback_timezone"] == "Asia/Kolkata"


def test_colleague_acceptance_asks_for_communication_choice_once():
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Bachan"
    eq.requirements = {
        "customer_name": "Bachan",
        "location": "Saidapet",
        "customer_intent": "BUY",
    }

    turn = universal_chat.advance_universal_chat(
        db, eq, "ok connect with your colleague", "Asia/Kolkata",
    )

    assert turn.message == "Would you prefer a live chat or a phone call?"
    assert turn.actions == []
    assert eq.requirements["universal_chat"]["state"] == universal_chat.SELECT_COMMUNICATION

    selected = universal_chat.advance_universal_chat(
        db, eq, "Live chat", "Asia/Kolkata",
    )
    assert selected.should_handoff is True
    assert "Would you prefer" not in selected.message


def test_yes_after_colleague_question_asks_communication_choice():
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Bachan"
    eq.requirements = {
        "customer_name": "Bachan",
        "location": "Saidapet",
        "customer_intent": "BUY",
        "recommended_properties": [{"property_ref": "property-1"}],
        "universal_chat": {"state": universal_chat.SHOW_PROPERTIES},
    }

    turn = universal_chat.advance_universal_chat(db, eq, "yes", "Asia/Kolkata")

    assert turn.message == universal_chat.COMMUNICATION_CHOICE_PROMPT
    assert turn.actions == []
    assert eq.requirements["universal_chat"]["state"] == universal_chat.SELECT_COMMUNICATION


def test_tanglish_turn_uses_gemini_interpretation_and_phrases_the_next_prompt(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    monkeypatch.setattr(
        universal_chat,
        "interpret_customer_turn",
        lambda _text: {
            "normalized_english": "I want to buy a flat in Porur",
            "language": "Tanglish",
            "is_side_question": False,
            "fields": {
                "customer_intent": "BUY",
                "location": "Porur",
                "property_type": "Apartment",
            },
        },
    )
    monkeypatch.setattr(
        universal_chat,
        "phrase_sales_messages",
        lambda messages, language: [
            f"Tanglish:{language}:{message}" for message in messages
        ],
    )

    turn = universal_chat.advance_universal_chat(
        db, eq, "Porur la flat vaanganum", "Asia/Kolkata",
    )

    assert turn.message.startswith("Tanglish:Tanglish:")
    assert eq.requirements["location"] == "Porur"
    assert eq.requirements["customer_intent"] == "BUY"
    assert eq.requirements["property_type"] == "Apartment"


def test_side_question_does_not_advance_the_qualification_state(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {"universal_chat": {"state": universal_chat.COLLECT_NAME}}
    monkeypatch.setattr(
        universal_chat,
        "interpret_customer_turn",
        lambda _text: {
            "normalized_english": "What is the maintenance cost?",
            "language": "English",
            "is_side_question": True,
            "fields": {},
        },
    )

    turn = universal_chat.advance_universal_chat(
        db, eq, "maintenance evlo?", "Asia/Kolkata",
    )

    assert turn is None
    assert eq.requirements["universal_chat"]["state"] == universal_chat.COLLECT_NAME


def test_telegram_phone_callback_syncs_once_and_leaves_pending_assignment(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    conversation = db.query(Conversation).filter_by(id=eq.conversation_id).one()
    eq.customer_name = "Bachan"
    eq.requirements = {
        "customer_name": "Bachan",
        "location": "Porur",
        "customer_intent": "BUY",
        "property_type": "Apartment",
    }
    sync_calls = []
    monkeypatch.setattr(
        main,
        "sync_crm_conversation_now",
        lambda *_args: sync_calls.append(True) or {"mode": "ai"},
    )

    assert main._advance_telegram_sales_turn(
        db, conversation, eq, "Phone call",
    )[0] == "When would be a convenient date and time for our colleague to call you?"
    main._advance_telegram_sales_turn(db, conversation, eq, "December 30, 2099, 10 AM")
    main._advance_telegram_sales_turn(db, conversation, eq, "+91 98765 43210")
    final = main._advance_telegram_sales_turn(db, conversation, eq, "bachan@example.com")

    assert "awaiting employee assignment" in final[0]
    assert sync_calls == [True]
    request_id = eq.requirements["callback_enquiry"]["request_id"]
    retry = main._advance_telegram_sales_turn(db, conversation, eq, "bachan@example.com")
    assert sync_calls == [True]
    assert eq.requirements["callback_enquiry"]["request_id"] == request_id
    assert "callback_requests" not in eq.requirements or len(eq.requirements["callback_requests"]) == 1


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("no thanks", "Thanks for contacting HAVEN. Have a lovely day!"),
        ("yes", "Of course! What else can I help you with?"),
    ],
)
def test_callback_pending_assignment_accepts_post_submission_yes_no(reply, expected):
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Customer"
    eq.requirements = {
        "customer_name": "Customer",
        "callback_requested": True,
        "callback_status": "PENDING_ASSIGNMENT",
        "callback_workflow": {
            "status": "PENDING_ASSIGNMENT",
            "assignment_status": "PENDING",
        },
        "universal_chat": {"state": universal_chat.PHONE_SUBMISSION},
    }

    turn = universal_chat.advance_universal_chat(db, eq, reply, "Asia/Kolkata")

    assert turn.message == expected
    assert eq.requirements["universal_chat"]["state"] == universal_chat.COMPLETED


def test_telegram_live_chat_handoff_enters_waiting_state(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    conversation = db.query(Conversation).filter_by(id=eq.conversation_id).one()
    eq.customer_name = "Bachan"
    eq.requirements = {
        "customer_name": "Bachan",
        "location": "Porur",
        "customer_intent": "BUY",
    }
    handoffs = []
    monkeypatch.setattr(
        main,
        "request_crm_conversation_handoff",
        lambda *_args: handoffs.append(True) or {"waiting_for_employee": True},
    )

    response = main._advance_telegram_sales_turn(
        db, conversation, eq, "Live chat",
    )

    assert response[4] == "waiting"
    assert "Please wait" in response[0]
    assert response[2] is None
    assert response[3] is None
    assert handoffs == [True]


def test_telegram_colleague_request_advances_to_text_communication_choices():
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Bachan"
    eq.requirements = {
        "customer_name": "Bachan",
        "customer_intent": "BUY",
        "location": "Porur",
        "universal_chat": {"state": universal_chat.SHOW_PROPERTIES},
    }

    turn = universal_chat.advance_universal_chat(
        db, eq, "Can you connect with your colleague?", "Asia/Kolkata",
    )

    assert turn.message == universal_chat.COMMUNICATION_CHOICE_PROMPT
    assert eq.requirements["universal_chat"]["state"] == universal_chat.SELECT_COMMUNICATION
    assert turn.actions == []


def test_phone_call_is_not_interpreted_as_location_during_location_collection():
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Bachan"
    eq.requirements = {
        "customer_name": "Bachan",
        "customer_intent": "BUY",
        "universal_chat": {"state": universal_chat.COLLECT_LOCATION},
    }

    turn = universal_chat.advance_universal_chat(
        db, eq, "Phone call", "Asia/Kolkata",
    )

    assert turn.message == "When would be a convenient date and time for our colleague to call you?"
    assert "location" not in eq.requirements
    assert eq.requirements["callback_workflow"]["state"] == "awaiting_callback_datetime"


def test_telegram_plain_text_booking_check_keeps_identity_verification(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    conversation = db.query(Conversation).filter_by(id=eq.conversation_id).one()
    lookup_calls = []
    monkeypatch.setattr(
        main,
        "list_crm_site_visits",
        lambda *_args: lookup_calls.append(True) or [{
            "id": "visit-1",
            "reference": "SV-123",
            "customer_name": "Bachan",
            "phone": "+919876543210",
            "property_name": "Porur Heights",
            "starts_at": "2099-12-30T04:30:00+00:00",
            "timezone": "Asia/Kolkata",
            "status": "Pending Assignment",
        }],
    )

    first = main._handle_telegram_flow(
        db, conversation, eq, "Check my booking status",
    )
    assert "registered full name" in first[0]
    assert lookup_calls == []

    main._handle_telegram_flow(db, conversation, eq, "Bachan")
    verified = main._handle_telegram_flow(db, conversation, eq, "3210")
    assert "SV-123" in verified[0]
    assert "Pending Assignment" in verified[0]
    assert lookup_calls == [True]


def test_telegram_plain_text_site_visit_uses_existing_booking_confirmation(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    conversation = db.query(Conversation).filter_by(id=eq.conversation_id).one()
    eq.customer_name = "Bachan"
    eq.email = "bachan@example.com"
    property_item = {
        "property_id": "property-1",
        "property_code": "POR-001",
        "name": "Porur Heights",
        "location": "Porur",
        "city": "Chennai",
        "price": 8_500_000,
        "property_type": "Apartment",
        "source": "crm",
        "availability": "Available",
    }
    eq.requirements = {
        "customer_name": "Bachan",
        "customer_intent": "BUY",
        "location": "Porur",
        "recommended_properties": [property_item],
        "universal_chat": {"state": universal_chat.SHOW_PROPERTIES},
    }
    monkeypatch.setattr(universal_chat, "interpret_customer_turn", lambda _text: None)
    monkeypatch.setattr(
        main,
        "_telegram_inventory",
        lambda *_args: ([property_item], None),
    )
    monkeypatch.setattr(
        main,
        "search_crm_properties",
        lambda *_args: {"properties": [property_item]},
    )
    submitted = []
    monkeypatch.setattr(
        main,
        "create_chat_site_visit_booking",
        lambda payload, _db: submitted.append(payload) or {"message": "Site visit request received."},
    )

    started = main._advance_telegram_sales_turn(
        db, conversation, eq, "Book a site visit",
    )
    assert started is not None
    assert "visit this property" in started[0]
    selection = main._handle_telegram_flow(db, conversation, eq, "1")
    assert selection is not None
    assert "phone number" in selection[0]
    main._handle_telegram_flow(db, conversation, eq, "+91 98765 43210")
    main._handle_telegram_flow(db, conversation, eq, "30 December 2099")
    main._handle_telegram_flow(db, conversation, eq, "11:30 AM")
    main._handle_telegram_flow(db, conversation, eq, "skip")
    confirmation = main._handle_telegram_flow(db, conversation, eq, "yes")

    assert confirmation[0] == "Site visit request received."
    assert len(submitted) == 1
    assert submitted[0].customer_email == "bachan@example.com"
    assert submitted[0].timezone == "Asia/Kolkata"
    assert submitted[0].starts_at.endswith("+05:30")


def test_callback_draft_reuses_details_given_together_and_rejects_bad_contacts():
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Bachan"
    eq.requirements = {"customer_name": "Bachan"}
    now = datetime(2026, 12, 24, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    universal_chat.advance_universal_chat(
        db, eq, "Phone call", "Asia/Kolkata", now=now,
    )
    turn = universal_chat.advance_universal_chat(
        db,
        eq,
        "December 26, 2026, 11 AM +1 415 555 0142",
        "Asia/Kolkata",
        now=now,
    )
    assert turn.message == "Thank you. May I have your phone number, please?"
    assert "phone" not in (eq.requirements or {})
    assert "callback_requested" not in eq.requirements

    turn = universal_chat.advance_universal_chat(
        db, eq, "12345", "Asia/Kolkata", now=now,
    )
    assert "valid phone number" in turn.message
    assert "callback_requested" not in eq.requirements


def test_callback_draft_accepts_datetime_phone_and_email_in_one_message():
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Bachan"
    eq.requirements = {"customer_name": "Bachan"}
    now = datetime(2026, 12, 24, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    universal_chat.advance_universal_chat(db, eq, "Phone call", "Asia/Kolkata", now=now)
    turn = universal_chat.advance_universal_chat(
        db,
        eq,
        "December 26, 2026 at 11 AM, +91 98765 43210, bachan@example.com",
        "Asia/Kolkata",
        now=now,
    )

    assert turn.should_sync is True
    assert eq.requirements["callback_requested"] is True
    assert eq.phone == "+919876543210"
    assert eq.email == "bachan@example.com"
    assert eq.requirements["callback_enquiry"]["preferred_callback"] == {
        "date": "2026-12-26",
        "time": "11:00",
        "at": "2026-12-26T05:30:00+00:00",
        "timezone": "Asia/Kolkata",
    }


def test_callback_draft_rejects_invalid_email_until_a_valid_address_is_supplied():
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Bachan"
    eq.requirements = {"customer_name": "Bachan"}
    now = datetime(2026, 12, 24, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    universal_chat.advance_universal_chat(db, eq, "Phone call", "Asia/Kolkata", now=now)
    universal_chat.advance_universal_chat(
        db, eq, "December 26, 2026 at 11 AM", "Asia/Kolkata", now=now,
    )
    universal_chat.advance_universal_chat(
        db, eq, "+91 98765 43210", "Asia/Kolkata", now=now,
    )
    invalid = universal_chat.advance_universal_chat(
        db, eq, "not-an-email", "Asia/Kolkata", now=now,
    )
    assert "valid email address" in invalid.message
    assert invalid.should_sync is False
    assert "callback_requested" not in eq.requirements

    valid = universal_chat.advance_universal_chat(
        db, eq, "bachan@example.com", "Asia/Kolkata", now=now,
    )
    assert valid.should_sync is True
    assert eq.requirements["callback_requested"] is True


def test_callback_draft_reuses_existing_verified_contact_details():
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {
        "customer_name": "Bachan",
        "phone": "+919876543210",
        "email": "bachan@example.com",
    }
    now = datetime(2026, 12, 24, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    universal_chat.advance_universal_chat(db, eq, "Phone call", "Asia/Kolkata", now=now)
    turn = universal_chat.advance_universal_chat(
        db, eq, "December 26, 2026 at 11 AM", "Asia/Kolkata", now=now,
    )

    assert turn.should_sync is True
    assert eq.phone == "+919876543210"
    assert eq.email == "bachan@example.com"
    assert eq.requirements["callback_enquiry"]["customer"] == {
        "name": "Bachan",
        "phone": "+919876543210",
        "email": "bachan@example.com",
    }


def test_callback_draft_clarifies_ambiguous_and_past_times_without_submission():
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Bachan"
    eq.requirements = {"customer_name": "Bachan"}
    now = datetime(2026, 12, 24, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))

    universal_chat.advance_universal_chat(db, eq, "Phone call", "Asia/Kolkata", now=now)
    ambiguous = universal_chat.advance_universal_chat(
        db, eq, "December 26 at 11", "Asia/Kolkata", now=now,
    )
    assert "AM or PM" in ambiguous.message
    assert ambiguous.should_sync is False
    assert "callback_requested" not in eq.requirements

    past = universal_chat.advance_universal_chat(
        db, eq, "December 23, 2026 at 11 AM", "Asia/Kolkata", now=now,
    )
    assert "already passed" in past.message
    assert past.should_sync is False
    assert "callback_requested" not in eq.requirements


def test_assigned_callback_is_not_reported_as_pending_or_confirmed():
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {
        "callback_requested": True,
        "callback_workflow": {
            "request_id": "callback-1",
            "status": "ASSIGNED",
            "assigned_employee_name": "Sam",
            "preferred_callback": {
                "date": "2026-12-24",
                "time": "3:00 PM",
                "timezone": "Asia/Kolkata",
            },
        },
        "universal_chat": {"state": universal_chat.PHONE_SUBMISSION},
    }

    turn = universal_chat.advance_universal_chat(
        db, eq, "Is my callback scheduled?", "Asia/Kolkata",
    )

    assert turn.message == (
        "Sam has been assigned to assist you. Your requested callback time is "
        "2026-12-24 at 3:00 PM (Asia/Kolkata); it has not yet been confirmed."
    )


def test_live_chat_selects_handoff(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {
        "customer_name": "Maya",
        "location": "Saidapet",
        "customer_intent": "BUY",
        "property_type": "Apartment",
        "universal_chat": {"state": "SELECT_COMMUNICATION"},
    }
    db.commit()

    turn = universal_chat.advance_universal_chat(
        db, eq, "Live Chat", "Asia/Kolkata",
    )
    assert turn.should_handoff is True
    assert turn.should_sync is True


def test_returning_from_live_chat_resumes_sales_qualification(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Maya"
    eq.requirements = {
        "customer_name": "Maya",
        "universal_chat": {"state": universal_chat.LIVE_CHAT_HANDOVER},
        "live_chat_requested": True,
    }
    db.commit()
    monkeypatch.setattr(
        universal_chat,
        "_search",
        lambda *_args: pytest.fail("Qualification should resume before property search."),
    )

    turn = universal_chat.advance_universal_chat(
        db, eq, "I want to buy", "Asia/Kolkata",
    )

    assert turn.message == "Sure, Maya! Which location or area are you interested in?"
    assert eq.requirements["customer_intent"] == "BUY"
    assert eq.requirements["universal_chat"]["state"] == universal_chat.COLLECT_LOCATION
    assert "live_chat_requested" not in eq.requirements


def test_direct_site_visit_does_not_enter_team_communication(monkeypatch):
    db = make_db()
    turn = universal_chat.advance_universal_chat(
        db,
        enquiry(db),
        "I want to book a site visit",
        "Asia/Kolkata",
    )
    assert "property" in turn.message.lower()


def test_dynamic_name_intent_location_order_and_isolated_inventory_filters(monkeypatch):
    profile_cases = [
        ("Roshan", "buy", "Porur", "sale"),
        ("Arun", "rent", "Velachery", "rent"),
        ("Priya", "buy", "Anna Nagar", "sale"),
    ]
    search_requests = []

    def fake_search(_db, requirements):
        filters = universal_chat._search_filters(requirements)
        search_requests.append(filters)
        listing = {
            "property_id": f"crm-{len(search_requests)}",
            "property_ref": f"crm:crm-{len(search_requests)}",
            "name": f"Inventory result {len(search_requests)}",
            "location": filters["location"],
            "transaction_type": filters["transaction_type"],
            "source": "crm",
            "demo_data": False,
        }
        return {"crm_status": "connected", "properties": [listing]}

    monkeypatch.setattr(universal_chat, "_search", fake_search)

    for customer_name, intent, location, transaction_type in profile_cases:
        db = make_db()
        eq = enquiry(db)
        greeting = universal_chat.advance_universal_chat(db, eq, "Hi", "Asia/Kolkata")
        assert greeting.message == "Hi! Welcome to HAVEN. How can I help you today?"
        assert greeting.followup_message == "May I know your name, please?"

        name_turn = universal_chat.advance_universal_chat(
            db, eq, customer_name, "Asia/Kolkata",
        )
        assert customer_name in name_turn.message
        assert "buy, sell, or rent" in name_turn.message

        intent_turn = universal_chat.advance_universal_chat(
            db, eq, f"I want to {intent}", "Asia/Kolkata",
        )
        assert customer_name in intent_turn.message
        assert "Which location or area" in intent_turn.message

        results = universal_chat.advance_universal_chat(
            db, eq, location, "Asia/Kolkata",
        )
        assert results.properties[0]["location"] == location
        assert eq.customer_name == customer_name
        assert search_requests[-1]["location"] == location
        assert search_requests[-1]["transaction_type"] == transaction_type
        db.close()


def test_location_and_requirement_in_first_message_are_not_requested_again(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    monkeypatch.setattr(
        universal_chat,
        "_search",
        lambda *_args: {"crm_status": "connected", "properties": []},
    )

    universal_chat.advance_universal_chat(db, eq, "Hi", "Asia/Kolkata")
    turn = universal_chat.advance_universal_chat(
        db,
        eq,
        "I am looking to rent a 2 BHK apartment in Coimbatore under 30 lakhs",
        "Asia/Kolkata",
    )
    assert turn.message == "May I know your name, please?"
    assert eq.requirements["location"] == "Coimbatore"
    assert eq.requirements["customer_intent"] == "RENT"
    assert eq.requirements["property_type"] == "Apartment"
    assert eq.requirements["bhk"] == 2
    assert eq.requirements["budget"] == 3_000_000


def test_seller_location_and_intent_are_kept_without_property_search(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    searches = []
    monkeypatch.setattr(
        universal_chat,
        "_search",
        lambda *_args: searches.append(True) or {},
    )

    universal_chat.advance_universal_chat(db, eq, "Hi", "Asia/Kolkata")
    universal_chat.advance_universal_chat(db, eq, "Kumar", "Asia/Kolkata")
    turn = universal_chat.advance_universal_chat(
        db, eq, "I want to sell my property", "Asia/Kolkata",
    )
    assert turn.message == "Sure, Kumar! Which location or area are you interested in?"

    turn = universal_chat.advance_universal_chat(
        db, eq, "Tambaram", "Asia/Kolkata",
    )
    assert turn.message == "What type of property are you looking to sell?"
    assert eq.requirements["customer_intent"] == "SELL"
    assert eq.requirements["location"] == "Tambaram"
    assert searches == []


def test_human_request_offers_typed_live_chat_and_callback_choices():
    db = make_db()
    eq = enquiry(db)
    eq.customer_name = "Customer"
    eq.requirements = {"customer_name": "Customer"}
    db.commit()

    turn = universal_chat.advance_universal_chat(
        db, eq, "Can I speak to someone?", "Asia/Kolkata",
    )

    assert turn.message == universal_chat.PROPERTY_FOLLOWUP
    assert turn.actions == []
    assert turn.should_handoff is False


def test_property_followup_text_routes_to_colleague_site_visit_and_details(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    listing = {
        "property_id": "listing-1",
        "property_ref": "crm:listing-1",
        "name": "Available Apartment",
        "location": "Porur",
        "source": "crm",
        "demo_data": False,
    }
    eq.customer_name = "Customer"
    eq.requirements = {
        "customer_name": "Customer",
        "customer_intent": "BUY",
        "location": "Porur",
        "recommended_properties": [listing],
        "universal_chat": {"state": universal_chat.SHOW_PROPERTIES},
    }
    db.commit()

    connect = universal_chat.advance_universal_chat(
        db, eq, "Connect with a Colleague", "Asia/Kolkata",
    )
    assert connect.actions == []
    assert connect.message == universal_chat.COMMUNICATION_CHOICE_PROMPT

    visit = universal_chat.advance_universal_chat(
        db, eq, "Book a Site Visit", "Asia/Kolkata",
    )
    assert "Which property" in visit.message
    assert eq.requirements["universal_chat"]["state"] == universal_chat.SITE_VISIT_BOOKING

    details = universal_chat.advance_universal_chat(
        db, eq, "Know More About Properties", "Asia/Kolkata",
    )
    assert "Which property" in details.message


def test_identical_search_filters_do_not_return_duplicate_property_cards(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    listing = {
        "property_id": "listing-1",
        "property_ref": "crm:listing-1",
        "name": "Available Apartment",
        "location": "Porur",
        "source": "crm",
        "demo_data": False,
    }
    listings = [
        {
            **listing,
            "property_id": f"listing-{index}",
            "property_ref": f"crm:listing-{index}",
            "name": f"Available Apartment {index}",
        }
        for index in range(1, 6)
    ]
    searches = []
    monkeypatch.setattr(
        universal_chat,
        "_search",
        lambda *_args: searches.append(True) or {
            "crm_status": "connected",
            "properties": [*listings, listings[0]],
        },
    )
    eq.requirements = {
        "customer_name": "Customer",
        "customer_intent": "BUY",
        "location": "Porur",
        "universal_chat": {"state": universal_chat.IDENTIFY_INTENT},
    }
    db.commit()

    first = universal_chat.advance_universal_chat(db, eq, "Buy", "Asia/Kolkata")
    repeated = universal_chat.advance_universal_chat(db, eq, "Show me those properties", "Asia/Kolkata")

    assert first.properties == listings[:4]
    assert len({item["property_ref"] for item in first.properties}) == 4
    assert first.followup_message == universal_chat.PROPERTY_FOLLOWUP
    assert first.followup_actions == []
    assert repeated.properties == []
    assert "already shared" in repeated.message
    assert len(searches) == 1


@pytest.mark.parametrize(
    ("crm_mode", "expected_status"),
    [
        ("not_configured", "not_configured"),
        ("unavailable", "unavailable"),
        ("no_matches", "connected"),
    ],
)
def test_demo_inventory_fallback_is_labelled_and_only_used_when_crm_has_no_match(
    monkeypatch, crm_mode, expected_status,
):
    db = make_db()
    seed_properties(db)
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "true")
    if crm_mode == "not_configured":
        monkeypatch.setattr(agent, "search_crm_properties", lambda _filters: None)
    elif crm_mode == "unavailable":
        def unavailable(_filters):
            raise RuntimeError("CRM request failed")

        monkeypatch.setattr(agent, "search_crm_properties", unavailable)
    else:
        monkeypatch.setattr(
            agent,
            "search_crm_properties",
            lambda _filters: {"properties": [], "alternatives": []},
        )

    result = universal_chat._search(
        db,
        {"customer_intent": "BUY", "location": "Porur"},
    )

    assert result["crm_status"] == expected_status
    assert result["demo_listings_enabled"] is True
    assert result["properties"]
    assert all(item["demo_data"] is True for item in result["properties"])
    assert all(item["source_label"] == "Illustrative Sample" for item in result["properties"])
    assert all(item["availability"] == "Sample only - not verified" for item in result["properties"])
    db.close()


def test_universal_flow_shows_sample_cards_and_followup_when_crm_is_unavailable(monkeypatch):
    db = make_db()
    seed_properties(db)
    eq = enquiry(db)
    eq.requirements = {
        "customer_name": "Josh",
        "customer_intent": "BUY",
        "location": "Porur",
        "universal_chat": {"state": universal_chat.IDENTIFY_INTENT},
    }
    db.commit()
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "true")

    def unavailable(_filters):
        raise RuntimeError("CRM request failed")

    monkeypatch.setattr(agent, "search_crm_properties", unavailable)

    turn = universal_chat.advance_universal_chat(
        db, eq, "Buy", "Asia/Kolkata",
    )

    assert "live CRM inventory is temporarily unavailable" in turn.message
    assert "illustrative sample listings only" in turn.message
    assert turn.properties
    assert turn.followup_message.startswith(universal_chat.PROPERTY_FOLLOWUP)
    assert "cannot be booked for a site visit" in turn.followup_message
    assert eq.requirements["site_visit_workflow"]["status"] == "SAMPLES_SHOWN"
    db.close()


def test_demo_fallback_respects_disabled_flag_and_prefers_real_crm_matches(monkeypatch):
    db = make_db()
    seed_properties(db)
    filters = {"customer_intent": "BUY", "location": "Porur"}
    monkeypatch.setattr(agent, "search_crm_properties", lambda _filters: None)
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "false")

    disabled = universal_chat._search(db, filters)
    assert disabled["properties"] == []

    crm_listing = {
        "property_id": "crm-porur",
        "name": "Actual CRM Home",
        "location": "Porur",
        "transaction_type": "sale",
        "price": 7_000_000,
        "availability": "Available",
    }
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "true")
    monkeypatch.setattr(
        agent,
        "search_crm_properties",
        lambda _filters: {"properties": [crm_listing], "alternatives": []},
    )

    connected = universal_chat._search(db, filters)
    assert [item["source"] for item in connected["properties"]] == ["crm"]
    assert connected["properties"][0]["demo_data"] is False
    db.close()


def test_sample_listings_cannot_be_submitted_for_site_visits():
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {
        "customer_name": "Customer",
        "recommended_properties": [{"demo_data": True, "property_ref": "demo:CHN-001"}],
        "site_visit_workflow": {"status": "SAMPLES_SHOWN"},
        "universal_chat": {"state": universal_chat.SHOW_PROPERTIES},
    }
    db.commit()

    turn = universal_chat.advance_universal_chat(
        db, eq, "Book a Site Visit", "Asia/Kolkata",
    )

    assert "cannot be booked for a site visit" in turn.message
    assert eq.requirements["universal_chat"]["state"] == universal_chat.SHOW_PROPERTIES
