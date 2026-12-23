from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.database import Base
from backend.app.models import Conversation, Enquiry
from backend.app import universal_chat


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
    assert "May I know your name?" in turn.message
    assert called == []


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

    assert "matching properties" in turn.message
    assert turn.properties == [listing]
    assert turn.followup_message == (
        "Would you like me to connect you with my colleague for a better understanding?"
    )
    assert turn.followup_actions == universal_chat.YES_NO_ACTIONS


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

    assert "matching properties" in turn.message
    assert searches[-1]["location"] == "Porur"


def test_phone_call_collects_availability_and_valid_contact(monkeypatch):
    db = make_db()
    eq = enquiry(db)
    eq.requirements = {
        "customer_name": "Sam",
        "location": "Porur",
        "customer_intent": "BUY",
        "property_type": "Apartment",
    }
    db.commit()

    turn = universal_chat.advance_universal_chat(
        db, eq, "Phone call", "Asia/Kolkata",
    )
    assert "availability" in turn.message

    turn = universal_chat.advance_universal_chat(
        db, eq, "Tomorrow at 3 PM", "Asia/Kolkata",
        now=None,
    )
    assert "phone number and email address" in turn.message

    turn = universal_chat.advance_universal_chat(
        db, eq, "+91 98765 43210 sam@example.com", "Asia/Kolkata",
    )
    assert turn.should_sync is True
    assert eq.phone == "+919876543210"
    assert eq.email == "sam@example.com"
    assert eq.requirements["callback_requested"] is True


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
    assert eq.requirements["live_chat_requested"] is True


def test_direct_site_visit_does_not_enter_team_communication(monkeypatch):
    db = make_db()
    turn = universal_chat.advance_universal_chat(
        db,
        enquiry(db),
        "I want to book a site visit",
        "Asia/Kolkata",
    )
    assert "property" in turn.message.lower()
