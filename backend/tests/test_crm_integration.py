import io
import hashlib
import re
import urllib.parse
import urllib.error
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import crm_integration, main, universal_chat
from backend.app.database import Base, get_db
from backend.app.main import (
    ChannelInboundRequest,
    ChatBookingCreateRequest,
    ChatBookingDraft,
    ChatBookingDraftRequest,
    ChatBookingHumanRequest,
    ChatRequest,
    _upgrade_existing_schema,
    _handle_telegram_flow,
    _telegram_browse_inventory,
    _telegram_property_images,
    chat,
    create_chat_site_visit_booking,
    customer_chat_history,
    get_chat_telegram_booking_bot,
    database_properties,
    database_property_detail,
    list_properties,
    list_inventory,
    inbound_channel_message,
    poll_customer_chat_messages,
    property_details,
    get_chat_site_visit_booking_availability,
    request_chat_site_visit_human_assistance,
    save_customer_booking_draft,
    _import_employee_history,
)
from backend.app.models import ChatMessage, Conversation, Enquiry, IntegrationOutbox, Property
from backend.app.seed import seed_properties

TEST_CRM_TOKEN = "test-integration-token-that-is-at-least-thirty-two-characters"


def test_crm_configuration_rejects_short_token_without_logging_it(monkeypatch, caplog):
    short_token = "short-private-token"
    monkeypatch.setenv("CRM_API_URL", "https://crm.example.com")
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", short_token)
    monkeypatch.setattr(crm_integration, "_configuration_warning_logged", False)

    assert crm_integration._configuration() is None
    assert "shorter than 32 characters" in caplog.text
    assert short_token not in caplog.text


def test_telegram_visits_command_lists_upcoming_and_previous_crm_visits(monkeypatch, db):
    from backend.app import main

    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(main, "list_crm_site_visits", lambda _conversation_id: [
        {
            "id": "future-visit",
            "reference": "SV-FUTURE",
            "property_name": "Porur Heights",
            "starts_at": (now + timedelta(days=1)).isoformat(),
            "status": "Pending Assignment",
        },
        {
            "id": "previous-visit",
            "reference": "SV-PAST",
            "property_name": "Chennai Gardens",
            "starts_at": (now - timedelta(days=1)).isoformat(),
            "status": "Completed",
        },
        {
            "id": "rescheduled-visit",
            "reference": "SV-RESCHEDULED",
            "property_name": "Anna Nagar Homes",
            "starts_at": (now + timedelta(days=2)).isoformat(),
            "status": "Rescheduled",
        },
    ])

    result = _handle_telegram_flow(db, conversation, enquiry, "/visits")

    assert result is not None
    message, persisted = result[:2]
    assert persisted is False
    assert "Upcoming:" in message
    assert "SV-FUTURE · Porur Heights" in message
    assert "Previous:" in message
    assert "SV-PAST · Chennai Gardens" in message
    assert "SV-RESCHEDULED · Anna Nagar Homes" in message
    assert message.index("SV-RESCHEDULED · Anna Nagar Homes") < message.index("Previous:")


def test_telegram_reschedule_uses_scoped_crm_site_visit_endpoint(monkeypatch):
    captured = {}
    monkeypatch.setattr(crm_integration, "_configuration", lambda: ("https://crm.test", "integration-token"))
    monkeypatch.setattr(
        crm_integration,
        "_request",
        lambda path, method, token, payload, **_kwargs: captured.update(
            path=path, method=method, token=token, payload=payload,
        ) or {"id": "visit-id"},
    )

    result = crm_integration.reschedule_crm_site_visit(
        "telegram-conversation",
        "visit-id",
        "2030-06-25T11:00:00+05:30",
        "Asia/Kolkata",
    )

    assert result == {"id": "visit-id"}
    assert captured["path"] == (
        "https://crm.test/api/integrations/real-estate/conversations/"
        "telegram-conversation/site-visits/visit-id"
    )
    assert captured["method"] == "PATCH"
    assert captured["payload"] == {
        "status": "Rescheduled",
        "starts_at": "2030-06-25T11:00:00+05:30",
        "timezone": "Asia/Kolkata",
    }


def test_telegram_booking_bot_username_uses_read_only_crm_configuration(monkeypatch):
    captured = {}
    monkeypatch.setattr(crm_integration, "_configuration", lambda: ("https://crm.test", "integration-token"))
    monkeypatch.setattr(
        crm_integration,
        "_request",
        lambda path, method, token, **_kwargs: captured.update(
            path=path, method=method, token=token,
        ) or {"bot_username": "@ShinecoreX_CRM_Bot"},
    )

    assert crm_integration.get_crm_telegram_bot_username() == {
        "bot_username": "ShinecoreX_CRM_Bot",
    }
    assert captured == {
        "path": "https://crm.test/api/integrations/real-estate/telegram-bot",
        "method": "GET",
        "token": "integration-token",
    }


def test_telegram_booking_bot_route_keeps_optional_lookup_failure_friendly(monkeypatch):
    from backend.app import main

    monkeypatch.setattr(main, "get_crm_telegram_bot_username", lambda: {"bot_username": None})
    assert get_chat_telegram_booking_bot() == {"bot_username": None}

    def unavailable():
        raise crm_integration.CRMRequestError("Upstream configuration failed.")

    monkeypatch.setattr(main, "get_crm_telegram_bot_username", unavailable)
    with pytest.raises(HTTPException) as error:
        get_chat_telegram_booking_bot()
    assert error.value.status_code == 503
    assert error.value.detail == "Telegram booking enquiry is temporarily unavailable."


def test_telegram_human_request_uses_existing_crm_handoff(monkeypatch, db):
    from backend.app import main

    conversation = db.get(Conversation, "integration-conversation")
    captured = {}
    monkeypatch.setattr(
        main,
        "request_crm_conversation_handoff",
        lambda _db, conversation_id, question: captured.update(
            conversation_id=conversation_id, question=question,
        ) or {"mode": "ai", "waiting_for_employee": True},
    )

    result = _handle_telegram_flow(
        db,
        conversation,
        db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id)),
        "Could I speak to a real person?",
    )

    assert result is not None
    assert result[0] == "A team member has been notified and will reply here soon. Please wait."
    assert captured == {
        "conversation_id": "integration-conversation",
        "question": "Could I speak to a real person?",
    }


@pytest.mark.parametrize("command", ["/human", "/agent"])
def test_telegram_handoff_commands_reply_with_team_notification_message(monkeypatch, db, command):
    from backend.app import main

    conversation = db.get(Conversation, "integration-conversation")
    monkeypatch.setattr(
        main,
        "request_crm_conversation_handoff",
        lambda *_args: {"mode": "human", "waiting_for_employee": True},
    )

    result = _handle_telegram_flow(
        db,
        conversation,
        db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id)),
        command,
    )

    assert result == ("A team member has been notified and will reply here soon. Please wait.", False)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    conversation = Conversation(
        id="integration-conversation",
    )
    enquiry = Enquiry(
        conversation_id=conversation.id,
        customer_name="Asha Kumar",
        phone="+919876543210",
        email="asha@example.com",
        category="availability",
        summary="Looking for a two-bedroom home.",
        requirements={"location": "Porur", "bhk": 2},
    )
    message = ChatMessage(
        conversation_id=conversation.id,
        role="user",
        content="I am looking for a two-bedroom home.",
        created_at=datetime(2026, 12, 5, 6, 30),
    )
    session.add_all([conversation, enquiry, message])
    session.commit()
    yield session
    session.close()
    engine.dispose()


@pytest.fixture
def telegram_api_client():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, expire_on_commit=False)

    def override_get_db():
        session = test_session()
        try:
            yield session
        finally:
            session.close()

    previous_override = main.app.dependency_overrides.get(get_db)
    main.app.dependency_overrides[get_db] = override_get_db
    client = TestClient(main.app)
    try:
        yield client, test_session
    finally:
        client.close()
        if previous_override is None:
            main.app.dependency_overrides.pop(get_db, None)
        else:
            main.app.dependency_overrides[get_db] = previous_override
        engine.dispose()


def _post_telegram_message(client, token, external_id, message_number, message):
    response = client.post(
        "/api/integrations/channels/telegram",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "external_id": external_id,
            "external_update_id": f"{external_id}-update-{message_number}",
            "message_id": str(message_number),
            "message": message,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_sync_payload_maps_customer_and_web_chat(db):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    messages = db.scalars(select(ChatMessage).where(ChatMessage.conversation_id == conversation.id)).all()

    payload = crm_integration.build_sync_payload(conversation, enquiry, messages)

    assert payload["customer"] == {
        "name": "Asha Kumar",
        "phone": "+919876543210",
        "email": "asha@example.com",
    }
    assert payload["messages"][0]["role"] == "customer"
    assert payload["messages"][0]["id"] == f"haven:{messages[0].id}"


@pytest.mark.parametrize("name", ["K", "A" * 161])
def test_sync_payload_omits_customer_name_outside_crm_length_limits(db, name):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    messages = db.scalars(
        select(ChatMessage).where(ChatMessage.conversation_id == conversation.id)
    ).all()
    enquiry.customer_name = name

    payload = crm_integration.build_sync_payload(conversation, enquiry, messages)

    assert payload["customer"]["name"] is None


def test_sync_payload_keeps_trimmed_name_at_crm_length_boundaries(db):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    messages = db.scalars(
        select(ChatMessage).where(ChatMessage.conversation_id == conversation.id)
    ).all()

    enquiry.customer_name = " Kx "
    assert crm_integration.build_sync_payload(conversation, enquiry, messages)["customer"]["name"] == "Kx"

    enquiry.customer_name = "  " + ("A" * 160) + "  "
    assert crm_integration.build_sync_payload(conversation, enquiry, messages)["customer"]["name"] == "A" * 160


def test_sync_payload_does_not_label_an_unidentified_agent_notice_as_an_employee(db):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    anonymous_handoff = ChatMessage(
        conversation_id=conversation.id,
        role="employee",
        sender_name=None,
        content="A member of our property team has taken over.",
        created_at=datetime(2026, 12, 5, 6, 30),
    )
    identified_employee = ChatMessage(
        conversation_id=conversation.id,
        role="employee",
        sender_name="Daniel Chen",
        content="I can help with that property.",
        created_at=datetime(2026, 12, 5, 6, 31),
    )

    payload = crm_integration.build_sync_payload(
        conversation,
        enquiry,
        [anonymous_handoff, identified_employee],
    )

    assert [message["role"] for message in payload["messages"]] == ["assistant", "employee"]

def test_local_property_booking_uses_verified_snapshot_and_null_crm_reference(monkeypatch, db):
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == "integration-conversation"))
    enquiry.requirements = {
        **enquiry.requirements,
        "callback_requested": True,
        "preferred_callback_date": "2026-12-24",
        "preferred_callback_time": "16:00",
        "sales_assistant": {"status": "active", "step": "phone"},
    }
    property_record = Property(
        id="CHN-001",
        name="Porur Garden Villa",
        property_type="Villa",
        location="Porur",
        city="Chennai",
        full_address="Porur, Chennai",
        price=12500000,
        square_feet=1800,
        bedrooms=3,
        bathrooms=3,
        description="A local demo home.",
        image_url="",
        is_demo=True,
    )
    db.add(property_record)
    db.commit()
    captured = {}
    monkeypatch.setattr(crm_integration, "get_crm_conversation_state", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr("backend.app.main.sync_crm_conversation_now", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })

    def create_booking(payload, conversation_id):
        captured.update(payload=payload, conversation_id=conversation_id)
        return {"id": "site-visit-1", "startsAt": payload["starts_at"]}

    monkeypatch.setattr("backend.app.main.create_crm_public_booking", create_booking)
    starts_at = "2030-12-20T04:30:00Z"
    result = create_chat_site_visit_booking(ChatBookingCreateRequest(
        conversation_id="integration-conversation",
        organization_id="haven",
        property_id=None,
        property_source="LOCAL_AI",
        original_source_property_id="CHN-001",
        property_snapshot={
            "property_id": "CHN-001",
            "property_name": "Untrusted submitted title",
            "location": "Wrong location",
            "price": 1,
            "property_type": "Apartment",
            "property_source": "LOCAL_AI",
            "original_source_property_id": "CHN-001",
        },
        customer_name="Asha Kumar",
        customer_email="asha@example.com",
        phone="+919876543210",
        meeting_location="Porur property location",
        starts_at=starts_at,
        timezone="Asia/Kolkata",
    ), db)

    assert result["booking"]["id"] == "site-visit-1"
    assert result["message"].startswith("Wonderful! Your site visit request has been successfully submitted!")
    assert captured["conversation_id"] == "integration-conversation"
    assert captured["payload"]["property_id"] is None
    assert captured["payload"]["property_source"] == "LOCAL_AI"
    assert captured["payload"]["original_source_property_id"] == "CHN-001"
    assert captured["payload"]["availability_status"] == "Not Yet Verified"
    assert "callback_requested" not in enquiry.requirements
    assert enquiry.requirements["callback_workflow"]["status"] == "PAUSED_BY_SITE_VISIT"
    assert enquiry.requirements["site_visit_workflow"]["status"] == "BOOKED"
    assert captured["payload"]["property_snapshot"] == {
        "property_id": "CHN-001",
        "property_name": "Porur Garden Villa",
        "location": "Porur, Chennai",
        "price": 12500000,
        "property_type": "Villa",
        "image_url": None,
        "property_source": "LOCAL_AI",
        "original_source_property_id": "CHN-001",
    }


def test_local_property_booking_recovers_missing_conversation_and_maps_chn006(monkeypatch, db):
    seed_properties(db)
    conversation_id = str(uuid4())
    starts_at = "2030-12-20T04:30:00Z"
    captured = {}
    monkeypatch.setattr("backend.app.main.get_crm_conversation_state", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr("backend.app.main.sync_crm_conversation_now", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })

    def create_booking(payload, submitted_conversation_id):
        captured.update(payload=payload, conversation_id=submitted_conversation_id)
        return {"id": "site-visit-chn006", "startsAt": starts_at}

    monkeypatch.setattr("backend.app.main.create_crm_public_booking", create_booking)
    result = create_chat_site_visit_booking(ChatBookingCreateRequest(
        conversation_id=conversation_id,
        property_id=None,
        property_source="LOCAL_AI",
        original_source_property_id="CHN-006",
        customer_name="Asha Kumar",
        customer_email="asha@example.test",
        phone="+919876543210",
        starts_at=starts_at,
        timezone="Asia/Kolkata",
    ), db)

    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation_id))
    assert db.get(Conversation, conversation_id) is not None
    assert enquiry is not None
    assert enquiry.category == "site_visit"
    assert captured["conversation_id"] == conversation_id
    assert captured["payload"]["property_id"] is None
    assert captured["payload"]["property_source"] == "LOCAL_AI"
    assert captured["payload"]["original_source_property_id"] == "CHN-006"
    assert captured["payload"]["property_snapshot"] == {
        "property_id": "CHN-006",
        "property_name": "Greenfield Enclave",
        "location": "Tambaram, Chennai",
        "price": 4300000,
        "property_type": "Apartment",
        "image_url": "https://images.unsplash.com/photo-1600607687939-ce8a6c25118c?auto=format&fit=crop&w=1000&q=85",
        "property_source": "LOCAL_AI",
        "original_source_property_id": "CHN-006",
    }
    assert result["booking"]["id"] == "site-visit-chn006"


def test_local_property_booking_rejects_missing_property_before_crm_submission(monkeypatch, db):
    def unexpected_booking(*_args):
        raise AssertionError("Invalid local property must not be sent to CRM.")

    monkeypatch.setattr("backend.app.main.get_crm_conversation_state", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr("backend.app.main.create_crm_public_booking", unexpected_booking)
    with pytest.raises(HTTPException) as error:
        create_chat_site_visit_booking(ChatBookingCreateRequest(
            conversation_id="integration-conversation",
            property_id=None,
            property_source="LOCAL_AI",
            original_source_property_id="CHN-999",
            customer_name="Asha Kumar",
            customer_email="asha@example.test",
            phone="+919876543210",
            starts_at="2030-12-20T04:30:00Z",
            timezone="Asia/Kolkata",
        ), db)

    assert error.value.status_code == 404
    assert error.value.detail["code"] == "LOCAL_PROPERTY_NOT_FOUND"
    assert "Refresh the listings" in error.value.detail["message"]


def test_customer_identity_conflict_returns_actionable_booking_message(monkeypatch, db):
    from backend.app.crm_integration import CRMRequestError

    monkeypatch.setattr("backend.app.main.get_crm_conversation_state", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr("backend.app.main.sync_crm_conversation_now", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr(
        "backend.app.main.create_crm_public_booking",
        lambda *_args: (_ for _ in ()).throw(CRMRequestError(
            "CRM returned HTTP 409.",
            409,
            upstream_message="The booking contact details conflict with another CRM customer.",
            upstream_code="CUSTOMER_IDENTITY_CONFLICT",
        )),
    )
    with pytest.raises(HTTPException) as error:
        create_chat_site_visit_booking(ChatBookingCreateRequest(
            conversation_id="integration-conversation",
            property_id="crm-property-id",
            property_source="CRM",
            original_source_property_id="crm-property-id",
            customer_name="Asha Kumar",
            customer_email="asha@example.test",
            phone="+919876543210",
            starts_at="2030-12-20T04:30:00Z",
            timezone="Asia/Kolkata",
        ), db)

    assert error.value.status_code == 409
    assert error.value.detail["code"] == "CUSTOMER_IDENTITY_CONFLICT"
    assert "phone and email could not be matched to the same customer record" in error.value.detail["message"]
    assert "no records were merged" in error.value.detail["message"]


def test_booking_customer_link_conflict_returns_actionable_message(monkeypatch, db):
    from backend.app.crm_integration import CRMRequestError

    monkeypatch.setattr("backend.app.main.get_crm_conversation_state", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr("backend.app.main.sync_crm_conversation_now", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr(
        "backend.app.main.create_crm_public_booking",
        lambda *_args: (_ for _ in ()).throw(CRMRequestError(
            "CRM returned HTTP 409.",
            409,
            upstream_code="BOOKING_CUSTOMER_LINK_CONFLICT",
        )),
    )
    with pytest.raises(HTTPException) as error:
        create_chat_site_visit_booking(ChatBookingCreateRequest(
            conversation_id="integration-conversation",
            property_id="crm-property-id",
            property_source="CRM",
            original_source_property_id="crm-property-id",
            customer_name="Asha Kumar",
            customer_email="asha@example.test",
            phone="+919876543210",
            starts_at="2030-12-20T04:30:00Z",
            timezone="Asia/Kolkata",
        ), db)

    assert error.value.status_code == 409
    assert error.value.detail["code"] == "BOOKING_CUSTOMER_LINK_CONFLICT"
    assert "do not match the customer linked to this chat" in error.value.detail["message"]
    assert "no records were merged" in error.value.detail["message"]


def test_chat_booking_returns_a_specific_slot_conflict_code(monkeypatch, db):
    monkeypatch.setattr(crm_integration, "get_crm_conversation_state", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr("backend.app.main.sync_crm_conversation_now", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })

    def reject_booking(*_args):
        raise crm_integration.CRMRequestError(
            "CRM returned HTTP 409.",
            status=409,
            upstream_code="SITE_VISIT_TIME_UNAVAILABLE",
        )

    monkeypatch.setattr("backend.app.main.create_crm_public_booking", reject_booking)
    request = ChatBookingCreateRequest(
        conversation_id="integration-conversation",
        property_id="crm-porur-1",
        property_source="CRM",
        original_source_property_id="crm-porur-1",
        property_snapshot={
            "property_id": "crm-porur-1",
            "property_name": "Porur Heights",
            "location": "Porur, Chennai",
            "price": 7500000,
            "property_type": "Apartment",
            "property_source": "CRM",
            "original_source_property_id": "crm-porur-1",
        },
        customer_name="Asha Kumar",
        phone="+919876543210",
        meeting_location="At the property location",
        starts_at="2030-12-20T04:30:00Z",
        timezone="Asia/Kolkata",
    )

    with pytest.raises(HTTPException) as error:
        create_chat_site_visit_booking(request, db)

    assert error.value.status_code == 409
    assert error.value.detail["code"] == "SITE_VISIT_TIME_UNAVAILABLE"
    assert "no longer available" in error.value.detail["message"]


def test_chat_booking_displays_existing_verified_customer_visit(monkeypatch, db):
    monkeypatch.setattr(crm_integration, "get_crm_conversation_state", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr("backend.app.main.sync_crm_conversation_now", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr("backend.app.main.create_crm_public_booking", lambda *_args: {
        "id": "existing-visit",
        "already_booked": True,
        "existing_booking": {
            "id": "existing-visit",
            "reference": "SV-EXISTING",
            "property_name": "Porur Heights",
            "starts_at": "2030-12-20T04:30:00Z",
            "timezone": "Asia/Kolkata",
            "status": "Confirmed",
        },
    })

    result = create_chat_site_visit_booking(ChatBookingCreateRequest(
        conversation_id="integration-conversation",
        property_id="crm-porur-1",
        property_source="CRM",
        original_source_property_id="crm-porur-1",
        property_snapshot={
            "property_id": "crm-porur-1",
            "property_name": "Porur Heights",
            "location": "Porur, Chennai",
            "price": 7500000,
            "property_type": "Apartment",
            "property_source": "CRM",
            "original_source_property_id": "crm-porur-1",
        },
        customer_name="Asha Kumar",
        phone="+919876543210",
        meeting_location="At the property location",
        starts_at="2030-12-21T04:30:00Z",
        timezone="Asia/Kolkata",
    ), db)

    assert "active site visit is already linked" in result["message"]
    assert "Property: Porur Heights" in result["message"]
    assert "Date: 20 December 2030" in result["message"]
    assert "Status: Confirmed" in result["message"]
    assert "Reference: SV-EXISTING" in result["message"]
    assert "successfully submitted" not in result["message"]


def test_telegram_site_visit_confirmation_includes_actual_property_and_visit_time(monkeypatch, db):
    monkeypatch.setattr(crm_integration, "get_crm_conversation_state", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr("backend.app.main.sync_crm_conversation_now", lambda *_args: {
        "mode": "ai",
        "waiting_for_employee": False,
    })
    monkeypatch.setattr(
        "backend.app.main.create_crm_public_booking",
        lambda *_args: {"id": "site-visit-telegram", "emailCommunication": {"status": "Submitted"}},
    )
    visit_date = (datetime.now(timezone.utc) + timedelta(days=10)).date().isoformat()
    starts_at = f"{visit_date}T11:00:00+05:30"

    result = create_chat_site_visit_booking(ChatBookingCreateRequest(
        conversation_id="integration-conversation",
        property_id="crm-porur-1",
        property_source="CRM",
        original_source_property_id="crm-porur-1",
        property_snapshot={
            "property_id": "crm-porur-1",
            "property_name": "Porur Heights",
            "location": "Porur, Chennai",
            "price": 7500000,
            "property_type": "Apartment",
            "property_source": "CRM",
            "original_source_property_id": "crm-porur-1",
        },
        customer_name="Asha Kumar",
        phone="+919876543210",
        meeting_location="At the property location",
        customer_requirements="Site visit requested through Telegram.",
        starts_at=starts_at,
        timezone="Asia/Kolkata",
    ), db)

    assert "- Property: Porur Heights" in result["message"]
    assert "- Address: Porur, Chennai" in result["message"]
    assert "- Price: ₹7,500,000" in result["message"]
    assert "- Site Visit Time: 11:00 AM (Asia/Kolkata)" in result["message"]
    assert "- Assigned Employee: Employee Assignment Pending" in result["message"]
    assert "Property Map: https://www.google.com/maps/search/" in result["message"]
    assert "The property team will contact you shortly." in result["message"]


def test_employee_messages_from_crm_are_imported_once_for_agent_context(monkeypatch, db):
    monkeypatch.setattr(crm_integration, "_configuration", lambda: ("https://crm.example.com", "token"))
    monkeypatch.setattr(crm_integration, "_request", lambda *args, **kwargs: {
        "messages": [{
            "id": "42",
            "external_id": "crm:reply-42",
            "role": "employee",
            "sender_name": "Property Team",
            "content": "The two-bedroom home is available.",
            "occurred_at": "2026-12-05T07:00:00Z",
        }],
        "meta": { "has_more": False, "next_after_id": None },
    })

    imported = crm_integration.import_crm_employee_messages(db, "integration-conversation")
    repeated = crm_integration.import_crm_employee_messages(db, "integration-conversation")

    assert imported == 1
    assert repeated == 0
    employee_messages = db.scalars(
        select(ChatMessage).where(
            ChatMessage.conversation_id == "integration-conversation",
            ChatMessage.role == "employee",
        )
    ).all()
    assert len(employee_messages) == 1
    assert employee_messages[0].external_id == "crm:reply-42"


def test_control_state_lookup_does_not_mark_an_unlinked_conversation_as_linked(monkeypatch, db):
    conversation = db.get(Conversation, "integration-conversation")
    assert conversation.crm_linked is False
    monkeypatch.setattr(crm_integration, "_configuration", lambda: ("https://crm.example.com", "token"))
    monkeypatch.setattr(crm_integration, "_request", lambda *args, **kwargs: {
        "mode": "ai",
        "version": 1,
        "waiting_for_employee": False,
    })

    state = crm_integration.get_crm_conversation_state(db, conversation.id)

    assert state["mode"] == "ai"
    assert conversation.crm_linked is False


def test_control_state_syncs_callback_assignment_into_the_sales_workflow(monkeypatch, db):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    enquiry.requirements = {
        "callback_requested": True,
        "callback_workflow": {
            "request_id": "callback-1",
            "status": "PENDING_ASSIGNMENT",
        },
        "callback_enquiry": {
            "request_id": "callback-1",
            "status": "PENDING_ASSIGNMENT",
        },
        "callback_requests": [{"request_id": "callback-1", "status": "PENDING_ASSIGNMENT"}],
    }
    db.commit()
    monkeypatch.setattr(crm_integration, "_configuration", lambda: ("https://crm.example.com", "token"))
    monkeypatch.setattr(crm_integration, "_request", lambda *args, **kwargs: {
        "mode": "human",
        "version": 3,
        "waiting_for_employee": True,
        "callback_assignment_status": "ASSIGNED",
        "callback_assignee_id": "employee-1",
        "callback_assignee_name": "Sam",
    })

    state = crm_integration.get_crm_conversation_state(db, conversation.id)
    db.refresh(enquiry)

    assert state["mode"] == "human"
    assert enquiry.requirements["callback_workflow"]["status"] == "ASSIGNED"
    assert enquiry.requirements["callback_workflow"]["assigned_employee_name"] == "Sam"
    assert enquiry.requirements["callback_workflow"]["assigned_employee_id"] == "employee-1"
    assert enquiry.requirements["callback_enquiry"]["assignment_status"] == "ASSIGNED"
    assert enquiry.requirements["callback_requests"][0]["status"] == "ASSIGNED"


def test_control_state_syncs_callback_confirmation_into_the_sales_workflow(monkeypatch, db):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    enquiry.requirements = {
        "callback_requested": True,
        "callback_workflow": {
            "request_id": "callback-1",
            "state": "employee_assigned",
            "status": "ASSIGNED",
            "assigned_employee_id": "employee-1",
        },
        "callback_enquiry": {
            "request_id": "callback-1",
            "status": "ASSIGNED",
        },
        "callback_requests": [{"request_id": "callback-1", "status": "ASSIGNED"}],
    }
    db.commit()
    monkeypatch.setattr(crm_integration, "_configuration", lambda: ("https://crm.example.com", "token"))
    monkeypatch.setattr(crm_integration, "_request", lambda *args, **kwargs: {
        "mode": "human",
        "version": 4,
        "waiting_for_employee": False,
        "callback_assignment_status": "ASSIGNED",
        "callback_assignee_id": "employee-1",
        "callback_assignee_name": "Sam",
        "callback_confirmed_at": "2026-12-24T05:30:00Z",
        "requested_callback_date": "2026-12-26",
        "requested_callback_time": "11:00",
        "requested_callback_timezone": "Asia/Kolkata",
    })

    crm_integration.get_crm_conversation_state(db, conversation.id)
    db.refresh(enquiry)

    assert enquiry.requirements["callback_workflow"]["state"] == "callback_confirmed"
    assert enquiry.requirements["callback_workflow"]["status"] == "CONFIRMED"
    assert enquiry.requirements["callback_workflow"]["confirmed_callback"] == {
        "date": "2026-12-26",
        "time": "11:00",
        "timezone": "Asia/Kolkata",
    }


def test_returning_telegram_conversation_to_ai_clears_pending_flow_state(monkeypatch, db):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    conversation.channel = "telegram"
    conversation.ai_control_mode = "human"
    conversation.ai_control_version = 4
    enquiry.requirements = {
        "telegram_flow": {"type": "booking", "step": "date"},
        "telegram_search_state": {
            "pendingAction": "ask_visit_date",
            "pendingActionRetries": 2,
            "bookingDraft": {"propertyId": "demo-1"},
            "selectedPropertyId": "demo-1",
            "selectedVisitId": "visit-1",
            "filters": {"location": "Porur"},
        },
    }
    db.commit()
    monkeypatch.setattr(crm_integration, "_configuration", lambda: ("https://crm.example.com", "token"))
    monkeypatch.setattr(crm_integration, "_request", lambda *args, **kwargs: {
        "mode": "ai",
        "version": 5,
        "waiting_for_employee": False,
    })

    state = crm_integration.get_crm_conversation_state(db, conversation.id)
    db.refresh(enquiry)

    assert state["mode"] == "ai"
    assert "telegram_flow" not in enquiry.requirements
    search_state = enquiry.requirements["telegram_search_state"]
    assert search_state["pendingAction"] is None
    assert search_state["pendingActionRetries"] == 0
    assert search_state["bookingDraft"] is None
    assert search_state["selectedPropertyId"] is None
    assert search_state["selectedVisitId"] is None
    assert search_state["filters"] == {"location": "Porur"}


def test_chat_does_not_import_crm_history_before_the_conversation_is_synced(monkeypatch, db):
    requested_paths = []
    monkeypatch.setattr(crm_integration, "_configuration", lambda: ("https://crm.example.com", "token"))
    monkeypatch.setattr(
        "backend.app.main.advance_sales_conversation",
        lambda *args, **kwargs: None,
    )

    def fake_request(path, method, token, *args, **kwargs):
        requested_paths.append(path)
        return {
            "mode": "ai",
            "version": 1,
            "waiting_for_employee": False,
        }

    monkeypatch.setattr(crm_integration, "_request", fake_request)
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *args: 1)
    monkeypatch.setattr(
        "backend.app.main.generate_response",
        lambda *args: ("Here are some matching homes.", []),
    )

    result = chat(ChatRequest(
        conversation_id="integration-conversation",
        message="Find a home in Porur.",
    ), db)

    assert result["message"] == "Here are some matching homes."
    assert len(requested_paths) == 2
    assert all(path.endswith("/control") for path in requested_paths)
    assert db.get(Conversation, "integration-conversation").crm_linked is False


def test_employee_history_import_failure_returns_service_unavailable(monkeypatch, db, caplog):
    def fail_import(*args, **kwargs):
        raise crm_integration.CRMRequestError("CRM returned HTTP 404.", status=404)

    monkeypatch.setattr("backend.app.main.import_crm_employee_messages", fail_import)

    with pytest.raises(HTTPException) as error:
        _import_employee_history(db, "integration-conversation")

    assert error.value.status_code == 503
    assert error.value.detail == "Team conversation history is temporarily unavailable."
    assert "CRM employee conversation history could not be refreshed" in caplog.text


def test_crm_inventory_search_uses_read_only_integration_credential(monkeypatch):
    monkeypatch.setenv("CRM_API_URL", "https://crm.example.com")
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", TEST_CRM_TOKEN)
    captured = {}

    def fake_request(path, method, token):
        captured.update(path=path, method=method, token=token)
        return {
            "demo_data": False,
            "count": 1,
            "properties": [{"property_id": "property-a", "demo_data": False}],
            "alternatives": [],
            "alternatives_location_filter_relaxed": False,
        }

    monkeypatch.setattr(crm_integration, "_request", fake_request)

    result = crm_integration.search_crm_properties({
        "location": "Saidapet, Chennai",
        "transaction_type": "sale",
    })

    assert result["properties"][0]["property_id"] == "property-a"
    assert captured["method"] == "GET"
    assert captured["token"] == TEST_CRM_TOKEN
    assert "location=Saidapet%2C+Chennai" in captured["path"]


def test_crm_inventory_can_include_unavailable_records_for_admin(monkeypatch):
    monkeypatch.setenv("CRM_API_URL", "https://crm.example.com")
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", TEST_CRM_TOKEN)
    captured = {}

    def fake_request(path, method, token):
        captured.update(path=path, method=method, token=token)
        return {"properties": [], "alternatives": [], "count": 0, "total": 0, "has_more": False}

    monkeypatch.setattr(crm_integration, "_request", fake_request)

    result = crm_integration.search_crm_properties({}, include_unavailable=True)

    assert result["properties"] == []
    assert captured["path"].startswith("https://crm.example.com/api/integrations/real-estate/properties/all?")
    assert captured["method"] == "GET"
    assert captured["token"] == TEST_CRM_TOKEN


def test_crm_inventory_search_fetches_all_pages(monkeypatch):
    monkeypatch.setenv("CRM_API_URL", "https://crm.example.com")
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", TEST_CRM_TOKEN)
    requested_pages = []
    requested_paths = []

    def fake_request(path, method, token):
        parsed_path = urllib.parse.urlsplit(path)
        requested_paths.append(parsed_path.path)
        page = int(urllib.parse.parse_qs(parsed_path.query)["page"][0])
        requested_pages.append(page)
        properties = [
            {"property_id": f"crm-{page}-{index}"}
            for index in range(50 if page == 1 else 1)
        ]
        return {
            "properties": properties,
            "alternatives": [],
            "count": len(properties),
            "total": 51,
            "page": page,
            "limit": 50,
            "has_more": page == 1,
        }

    monkeypatch.setattr(crm_integration, "_request", fake_request)

    result = crm_integration.search_crm_properties({}, include_unavailable=True)

    assert requested_pages == [1, 2]
    assert requested_paths == [
        "/api/integrations/real-estate/properties/all",
        "/api/integrations/real-estate/properties/all",
    ]
    assert result["count"] == 51
    assert len(result["properties"]) == 51
    assert result["has_more"] is False


def test_inventory_endpoint_excludes_demo_listings_by_default(monkeypatch, db):
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "false")
    db.add(Property(
        id="demo-listing",
        name="Demo Listing",
        property_type="Apartment",
        location="Porur",
        price=5000000,
        square_feet=900,
        bedrooms=2,
        bathrooms=2,
        description="Demo property",
        image_url="",
    ))
    db.commit()
    crm_listing = {
        "property_id": "crm-listing",
        "name": "CRM Listing",
        "property_type": "Apartment",
        "location": "Saidapet, Chennai",
        "price": 90000000,
        "transaction_type": "sale",
        "bhk": 3,
        "square_feet": 0,
        "bedrooms": 3,
        "bathrooms": 3,
        "amenities": [],
        "parking": None,
        "furnishing": None,
        "availability": "Available",
        "possession_date": None,
        "description": "",
        "image_url": None,
        "demo_data": False,
    }
    monkeypatch.setattr("backend.app.main.search_inventory", lambda session, filters, *, include_demo: {
        "properties": [{
            **crm_listing,
            "id": "crm-listing",
            "property_ref": "crm:crm-listing",
            "source": "crm",
            "source_label": "Available property",
        }],
        "alternatives": [],
        "demo_total": 0,
        "demo_listings_enabled": include_demo,
        "crm_total": 1,
        "crm_status": "connected",
        "crm_error": None,
    })

    result = list_inventory(location=None, bhk=None, transaction_type=None, page=1, limit=50)

    assert result["source"] == "unified"
    assert result["total"] == 1
    assert {item["property_ref"] for item in result["properties"]} == {"crm:crm-listing"}
    assert {item["source"] for item in result["properties"]} == {"crm"}
    assert result["crm_total"] == 1
    assert result["demo_total"] == 0
    assert result["demo_listings_enabled"] is False


def test_inventory_endpoint_can_show_demos_when_enabled_and_crm_unconfigured(monkeypatch, db):
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "true")
    db.add(Property(
        id="demo-listing",
        name="Demo Listing",
        property_type="Apartment",
        location="Porur",
        price=5000000,
        square_feet=900,
        bedrooms=2,
        bathrooms=2,
        description="Demo property",
        image_url="",
    ))
    db.commit()
    monkeypatch.setattr("backend.app.main.search_inventory", lambda session, filters, *, include_demo: {
        "properties": [{
            "id": "demo-listing",
            "property_id": "demo-listing",
            "property_ref": "demo:demo-listing",
            "source": "haven_demo",
            "source_label": "Haven Demo Property",
            "demo_data": True,
        }],
        "alternatives": [],
        "demo_total": 1,
        "demo_listings_enabled": include_demo,
        "crm_total": 0,
        "crm_status": "not_configured",
        "crm_error": "Property listings are not currently available.",
    })

    result = list_inventory(location=None, bhk=None, transaction_type=None, page=1, limit=50)

    assert result["source"] == "unified"
    assert result["total"] == 1
    assert result["crm_status"] == "not_configured"
    assert result["properties"][0]["property_ref"] == "demo:demo-listing"
    assert result["demo_listings_enabled"] is True
    assert "not currently available" in result["crm_error"]


def test_inventory_endpoint_reports_crm_failure_with_explicit_demo_mode(monkeypatch, db):
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "true")
    db.add(Property(
        id="demo-listing",
        name="Demo Listing",
        property_type="Apartment",
        location="Porur",
        price=5000000,
        square_feet=900,
        bedrooms=2,
        bathrooms=2,
        description="Demo property",
        image_url="",
    ))
    db.commit()

    def fail_search(filters):
        raise RuntimeError("CRM inventory unavailable.")

    monkeypatch.setattr("backend.app.main.search_inventory", lambda session, filters, *, include_demo: {
        "properties": [{
            "id": "demo-listing",
            "property_id": "demo-listing",
            "property_ref": "demo:demo-listing",
            "source": "haven_demo",
            "source_label": "Haven Demo Property",
            "demo_data": True,
        }],
        "alternatives": [],
        "demo_total": 1,
        "demo_listings_enabled": include_demo,
        "crm_total": 0,
        "crm_status": "unavailable",
        "crm_error": "Property listings are temporarily unavailable.",
    })

    result = list_inventory(location=None, bhk=None, transaction_type=None, page=1, limit=50)

    assert result["source"] == "unified"
    assert result["crm_status"] == "unavailable"
    assert result["demo_listings_enabled"] is True
    assert "temporarily unavailable" in result["crm_error"]
    assert result["properties"][0]["property_ref"] == "demo:demo-listing"


def test_existing_local_demo_property_is_preserved_and_available_as_demo_details(db, monkeypatch):
    monkeypatch.setattr("backend.app.main.search_crm_properties", lambda filters, include_unavailable=False: None)
    property_item = Property(
        id="demo-listing",
        name="Demo Listing",
        property_type="Apartment",
        location="Porur",
        price=5000000,
        square_feet=900,
        bedrooms=2,
        bathrooms=2,
        description="Demo property",
        image_url="",
    )
    db.add(property_item)
    db.commit()

    assert list_properties(location=None, bhk=None, transaction_type=None, db=db) == []
    demo_items = database_properties(q="Porur", page=1, page_size=10, db=db)["items"]
    assert len(demo_items) == 1
    assert demo_items[0]["id"] == "demo-listing"
    assert property_details("demo-listing", db).is_demo is True
    with pytest.raises(HTTPException) as admin_detail_error:
        database_property_detail("demo-listing", db)
    assert admin_detail_error.value.status_code == 404
    assert db.get(Property, "demo-listing") is not None


def test_waiting_customer_request_suppresses_ai_and_issues_a_customer_session(monkeypatch, db):
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *args: 1)
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *args: {"mode": "ai", "version": 2, "waiting_for_employee": True},
    )
    monkeypatch.setattr(
        "backend.app.main.generate_response",
        lambda *args: pytest.fail("AI generation must be suppressed while a customer waits for an employee."),
    )

    result = chat(ChatRequest(
        conversation_id="integration-conversation",
        message="I need a person to help me.",
    ), db)

    assert result["control"] == "waiting"
    assert "property team" in result["message"]
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", result["customer_session_token"])
    assert db.get(Conversation, "integration-conversation").customer_session_token_hash == hashlib.sha256(
        result["customer_session_token"].encode()
    ).hexdigest()


def test_ordinary_ai_chat_issues_a_customer_session_and_rejects_missing_token(monkeypatch, db):
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *args: 1)
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        "backend.app.main.generate_response",
        lambda *args: ("Here are some matching homes.", []),
    )

    result = chat(ChatRequest(
        conversation_id="integration-conversation",
        message="Find a home in Porur.",
    ), db)

    assert result["control"] == "ai"
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", result["customer_session_token"])
    assert db.get(Conversation, "integration-conversation").customer_session_token_hash == hashlib.sha256(
        result["customer_session_token"].encode()
    ).hexdigest()
    with pytest.raises(HTTPException) as error:
        chat(ChatRequest(
            conversation_id="integration-conversation",
            message="A message without the session credential.",
        ), db)
    assert error.value.status_code == 401


def test_chat_uses_the_approved_first_greeting_once(monkeypatch, db):
    from backend.app import main

    monkeypatch.setattr(main, "queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        main,
        "get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        main,
        "generate_response",
        lambda *_args: ("Welcome back. What can I help you with?", []),
    )

    greeting = chat(ChatRequest(message="Hi"), db)
    followup = chat(
        ChatRequest(
            conversation_id=greeting["conversation_id"],
            customer_session_token=greeting["customer_session_token"],
            message="Hi",
        ),
        db,
    )

    assert greeting["message"] == "Hi! Welcome to HAVEN. How can I help you today?"
    assert greeting["followup_message"] == "May I know your name, please?"
    assert [message["content"] for message in greeting["assistant_messages"]] == [
        "Hi! Welcome to HAVEN. How can I help you today?",
        "May I know your name, please?",
    ]
    assert greeting["response_role"] == "assistant"
    assert followup["message"] == "May I know your name, please?"


def test_chat_name_reply_uses_the_persisted_name_step_and_session(monkeypatch, db):
    from backend.app import main

    monkeypatch.setattr(main, "queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        main,
        "get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        main,
        "generate_response",
        lambda *_args: pytest.fail("The deterministic qualification flow must handle name replies."),
    )

    greeting = chat(ChatRequest(message="Hi"), db)
    db.expire_all()
    name_turn = chat(
        ChatRequest(
            conversation_id=greeting["conversation_id"],
            customer_session_token=greeting["customer_session_token"],
            message="I am sakthi",
        ),
        db,
    )
    saved_enquiry = db.scalar(
        select(Enquiry).where(Enquiry.conversation_id == greeting["conversation_id"])
    )

    assert name_turn["message"] == (
        "Nice to meet you, Sakthi! Are you looking to buy, sell, or rent a property?"
    )
    assert saved_enquiry.customer_name == "Sakthi"
    assert saved_enquiry.requirements["universal_chat"]["state"] == "IDENTIFY_INTENT"
    assert "location" not in saved_enquiry.requirements


def test_chat_routes_property_location_wording_to_persisted_sales_workflow(monkeypatch, db):
    from backend.app import main
    from backend.app import universal_chat

    monkeypatch.setattr(main, "queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        main,
        "get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        main,
        "generate_response",
        lambda *_args: pytest.fail("A sales workflow turn must not fall through to the model."),
    )
    searches = []
    monkeypatch.setattr(
        universal_chat,
        "_search",
        lambda _db, requirements: searches.append(requirements.copy()) or {
            "crm_status": "connected",
            "properties": [],
        },
    )

    greeting = chat(ChatRequest(message="hi"), db)
    result = chat(ChatRequest(
        conversation_id=greeting["conversation_id"],
        customer_session_token=greeting["customer_session_token"],
        message="i am looking property in pallavaram",
    ), db)

    assert greeting["message"] == "Hi! Welcome to HAVEN. How can I help you today?"
    assert result["message"] == "May I know your name, please?"
    assert result["properties"] == []
    enquiry = db.scalar(
        select(Enquiry).where(Enquiry.conversation_id == greeting["conversation_id"])
    )
    assert enquiry.requirements["location"] == "pallavaram"
    assert enquiry.requirements["sales_assistant"]["step"] == "name"

    intent = chat(ChatRequest(
        conversation_id=greeting["conversation_id"],
        customer_session_token=greeting["customer_session_token"],
        message="Josh",
    ), db)
    assert intent["message"] == (
        "Nice to meet you, Josh! Are you looking to buy, sell or rent in pallavaram?"
    )
    results = chat(ChatRequest(
        conversation_id=greeting["conversation_id"],
        customer_session_token=greeting["customer_session_token"],
        message="I want to buy",
    ), db)
    assert "matching properties" in results["message"]
    assert searches[0]["location"] == "pallavaram"
    assert searches[0]["transaction_type"] == "sale"


@pytest.mark.parametrize("lookup_succeeds", [True, False])
def test_chat_my_bookings_uses_authenticated_conversation_scope(
    monkeypatch, db, lookup_succeeds,
):
    from backend.app import main

    conversation = db.get(Conversation, "integration-conversation")
    lookups = []

    def lookup(conversation_id):
        lookups.append(conversation_id)
        if not lookup_succeeds:
            raise crm_integration.CRMRequestError("CRM unavailable.", status=503)
        return [{
            "id": "visit-123",
            "reference": "HVN-123",
            "property_name": "Porur Heights",
            "starts_at": "2026-12-24T10:30:00+00:00",
            "timezone": "Asia/Kolkata",
            "status": "Pending confirmation",
        }]

    monkeypatch.setattr(main, "queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        main,
        "get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(main, "list_crm_site_visits", lookup)
    monkeypatch.setattr(
        main,
        "generate_response",
        lambda *_args: pytest.fail("Booking lookup must use the existing CRM API directly."),
    )

    result = chat(ChatRequest(
        conversation_id=conversation.id,
        message_id=f"my-bookings-{lookup_succeeds}",
        message="Can I see my bookings?",
        customer_session_token="C" * 43,
    ), db)

    assert lookups == [conversation.id]
    if lookup_succeeds:
        assert "HVN-123" in result["message"]
        assert "Porur Heights" in result["message"]
        assert "Pending confirmation" in result["message"]
    else:
        assert "couldn't load site visits" in result["message"]


@pytest.mark.parametrize("handoff_available", [True, False])
def test_live_chat_handoff_confirms_only_when_crm_accepts_and_offers_phone_fallback(
    monkeypatch, db, handoff_available,
):
    from backend.app import main

    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    enquiry.customer_name = "Josh"
    enquiry.email = "josh@example.com"
    enquiry.requirements = {
        "customer_name": "Josh",
        "email": "josh@example.com",
        "location": "Porur",
        "customer_intent": "BUY",
        "transaction_type": "sale",
        "sales_assistant": {"status": "active", "step": "communication_selection"},
    }
    db.commit()
    monkeypatch.setattr(main, "queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        main,
        "get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )

    def request_handoff(*_args):
        if not handoff_available:
            raise crm_integration.CRMRequestError("CRM handoff unavailable.", status=503)
        return {"mode": "ai", "version": 1, "waiting_for_employee": True}

    monkeypatch.setattr(main, "request_crm_conversation_handoff", request_handoff)
    result = chat(ChatRequest(
        conversation_id=conversation.id,
        message=        "Live Chat",
    ), db)

    if handoff_available:
        assert result["message"] == (
            "Sure, Josh! I'll connect you with an available property consultant. "
            "Please wait while we connect you."
        )
        assert result["control"] == "waiting"
        assert enquiry.requirements["sales_assistant"]["step"] == "live_chat"
        assert result["assistant_messages"][0]["actions"] == []
        assert enquiry.lead_status == "New"
    else:
        assert result["message"] == "Live chat isn't available right now. Would you prefer a phone call?"
        assert result["assistant_messages"][0]["actions"] == [
            {"label": "Phone Call", "value": "Phone Call"},
        ]
        assert result.get("retry_available") is None
        assert enquiry.requirements["sales_assistant"]["step"] == "communication_selection"


def test_frontend_greeting_is_saved_once_with_automatic_name_question(monkeypatch, db):
    from backend.app import main

    sync_batches = []
    monkeypatch.setattr(
        main,
        "queue_conversation_sync",
        lambda _db, _conversation, _enquiry, messages: sync_batches.append(messages) or 1,
    )
    monkeypatch.setattr(
        main,
        "get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )

    result = chat(ChatRequest(message="Hi", greeting_shown=True), db)
    assert db.get(Conversation, result["conversation_id"]) is not None
    conversation_messages = db.scalars(
        select(ChatMessage)
        .where(ChatMessage.conversation_id == result["conversation_id"])
        .order_by(ChatMessage.id)
    ).all()

    assert result["message"] == "May I know your name, please?"
    assert [message.role for message in conversation_messages] == ["model", "user", "model"]
    assert conversation_messages[0].content == (
        "Hi! Welcome to HAVEN. How can I help you today?"
    )
    assert conversation_messages[-1].content == "May I know your name, please?"
    assert len(sync_batches[0]) == 2
    assert len(sync_batches) == 2


def test_sales_followup_is_a_separate_persisted_assistant_turn(monkeypatch, db):
    from backend.app import main
    from backend.app.sales_flow import SalesTurn

    conversation = db.get(Conversation, "integration-conversation")
    monkeypatch.setattr(main, "queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        main,
        "get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        main,
        "advance_sales_conversation",
        lambda *_args, **_kwargs: SalesTurn(
            message="Here are some matching properties.",
            properties=[{"property_id": "listing-1", "demo_data": False}],
            followup_message=(
                "Would you like to connect with our property team through Live Chat or Phone Call?"
            ),
            followup_actions=[
                {"label": "Live Chat", "value": "Live Chat"},
                {"label": "Phone Call", "value": "Phone Call"},
            ],
        ),
    )

    result = chat(ChatRequest(conversation_id=conversation.id, message="Find Porur homes"), db)
    latest_messages = db.scalars(
        select(ChatMessage)
        .where(ChatMessage.conversation_id == conversation.id)
        .order_by(ChatMessage.id.desc())
        .limit(3)
    ).all()

    assert result["followup_message"] == (
        "Would you like to connect with our property team through Live Chat or Phone Call?"
    )
    assert result["followup_actions"] == [
        {"label": "Live Chat", "value": "Live Chat"},
        {"label": "Phone Call", "value": "Phone Call"},
    ]
    assert [message.content for message in reversed(latest_messages)] == [
        "Find Porur homes",
        "Here are some matching properties.",
        result["followup_message"],
    ]


def test_chat_property_selection_is_validated_and_persisted(monkeypatch, db):
    from backend.app import main

    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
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
    db.commit()
    monkeypatch.setattr(main, "queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        main,
        "get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        main,
        "generate_response",
        lambda *_args: pytest.fail("A selection should remain in the sales workflow."),
    )

    result = chat(ChatRequest(
        conversation_id=conversation.id,
        message="I'd like to select this property.",
        selected_property_ref="crm:crm-porur-1",
    ), db)

    assert result["message"] == "I've noted Porur Heights as your selected property."
    assert result["customer_context"]["selected_property_ref"] == "crm:crm-porur-1"
    assert enquiry.requirements["selected_property_id"] == "crm-porur-1"
    assert enquiry.requirements["interested_property_ids"] == ["crm-porur-1"]


def test_chat_send_retry_reuses_saved_user_and_property_card_messages(monkeypatch, db):
    from backend.app import main

    conversation = db.get(Conversation, "integration-conversation")
    property_card = {
        "property_id": "crm-porur-1",
        "property_ref": "crm:crm-porur-1",
        "source": "crm",
        "property_source": "CRM",
        "demo_data": False,
        "name": "Porur Heights",
    }
    monkeypatch.setattr(main, "queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        main,
        "get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        main,
        "advance_sales_conversation",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(main, "generate_response", lambda *_args: ("A CRM listing.", [property_card]))
    payload = ChatRequest(
        conversation_id=conversation.id,
        message_id="retryable-message-1",
        message="Show me a Porur property.",
        customer_session_token="A" * 43,
    )

    first = chat(payload, db)
    retry = chat(payload, db)
    user_messages = db.scalars(
        select(ChatMessage).where(
            ChatMessage.conversation_id == conversation.id,
            ChatMessage.external_id == "web:retryable-message-1:user",
        )
    ).all()
    assistant_messages = db.scalars(
        select(ChatMessage).where(
            ChatMessage.conversation_id == conversation.id,
            ChatMessage.external_id == "web:retryable-message-1:assistant",
        )
    ).all()

    assert len(user_messages) == 1
    assert len(assistant_messages) == 1
    assert assistant_messages[0].properties == [property_card]
    assert assistant_messages[0].show_site_visit_action is False
    assert first["messages"] == retry["messages"]
    assert retry["properties"] == [property_card]
    assert retry["messages"][-1]["show_site_visit_action"] is False


def test_customer_history_returns_all_messages_in_database_order(db):
    from backend.app.main import customer_chat_history

    conversation_id = "history-test-conversation"
    token = "B" * 43
    conversation = Conversation(
        id=conversation_id,
        customer_session_token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
    )
    messages = [
        ChatMessage(
            conversation_id=conversation_id,
            role="user" if index % 2 == 0 else "model",
            content=f"Exchange message {index}",
            external_id=f"history:{index}",
            properties=[{"property_id": "crm-porur-1"}] if index == 3 else [],
            created_at=datetime(2026, 12, 23, 8, 0, index),
        )
        for index in range(31)
    ]
    db.add(conversation)
    db.add_all(messages)
    db.commit()

    result = customer_chat_history(conversation_id, f"Bearer {token}", db)

    assert len(result["messages"]) == 31
    assert [item["content"] for item in result["messages"]] == [
        f"Exchange message {index}" for index in range(31)
    ]
    assert result["messages"][3]["properties"] == [{"property_id": "crm-porur-1"}]


def test_booking_draft_and_transcript_persist_idempotently_and_restore_from_history(db):
    conversation_id = "booking-draft-conversation"
    token = "C" * 43
    conversation = Conversation(
        id=conversation_id,
        customer_session_token_hash=hashlib.sha256(token.encode("utf-8")).hexdigest(),
    )
    enquiry = Enquiry(conversation_id=conversation_id, requirements={})
    db.add_all([conversation, enquiry])
    db.commit()
    draft = ChatBookingDraft(
        status="collecting",
        step="email",
        property={
            "property_id": "crm-property-1",
            "property_name": "Porur Heights",
            "location": "Porur, Chennai",
            "price": 7500000,
            "property_type": "Apartment",
            "image_url": "https://example.com/property.jpg",
            "property_source": "CRM",
            "original_source_property_id": "crm-property-1",
        },
        answers={"name": "Josh", "phone": "9876543210"},
        availability_status="Not Yet Verified",
        transcript=[
            {"role": "assistant", "content": "Which email address should we use?"},
            {"role": "user", "content": "josh@example.com"},
        ],
    )
    request = ChatBookingDraftRequest(draft=draft)

    save_customer_booking_draft(conversation_id, request, f"Bearer {token}", db)
    save_customer_booking_draft(conversation_id, request, f"Bearer {token}", db)
    history = customer_chat_history(conversation_id, f"Bearer {token}", db)

    booking_messages = [
        message for message in history["messages"]
        if message["external_id"].startswith(f"booking:{conversation_id}:transcript:")
    ]
    assert history["booking_draft"]["step"] == "email"
    assert len(booking_messages) == 2
    assert [message["content"] for message in booking_messages] == [
        "Which email address should we use?",
        "josh@example.com",
    ]

    save_customer_booking_draft(
        conversation_id,
        ChatBookingDraftRequest(draft=None),
        f"Bearer {token}",
        db,
    )
    assert customer_chat_history(conversation_id, f"Bearer {token}", db)["booking_draft"] is None


@pytest.mark.parametrize("crm_configured", [True, False])
def test_callback_submission_waits_for_background_crm_sync(monkeypatch, db, crm_configured):
    from backend.app import main

    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    enquiry.customer_name = "Josh"
    enquiry.phone = "+919876543210"
    enquiry.email = "josh@example.com"
    enquiry.category = "sales"
    enquiry.requirements = {
        "customer_name": "Josh",
        "phone": "+919876543210",
        "email": "josh@example.com",
        "location": "Porur",
        "customer_intent": "BUY",
        "transaction_type": "sale",
        "callback_requested": True,
        "preferred_callback_date": "2026-12-24",
        "preferred_callback_time": "16:00",
        "preferred_callback_at": "2026-12-24T10:30:00+00:00",
        "preferred_callback_timezone": "Asia/Kolkata",
        "sales_assistant": {
            "status": "active",
            "step": "complete",
            "crm_sync_status": "pending",
        },
    }
    db.commit()
    sync_calls = []
    handoff_calls = []
    monkeypatch.setattr(main, "queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        main,
        "get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(main, "crm_integration_configured", lambda: crm_configured)

    def sync(_db, conversation_id):
        sync_calls.append(conversation_id)
        if crm_configured:
            pytest.fail("Callback sync must run in the background.")
        raise crm_integration.CRMRequestError("CRM unavailable.")

    def handoff(*_args):
        handoff_calls.append(True)
        return {"mode": "human", "waiting_for_employee": True}

    monkeypatch.setattr(main, "sync_crm_conversation_now", sync)
    monkeypatch.setattr(main, "request_crm_conversation_handoff", handoff)

    payload = ChatRequest(
        conversation_id=conversation.id,
        message_id="callback-submit-1",
        message="Thanks",
        customer_session_token="B" * 43,
    )
    result = chat(payload, db)

    assert handoff_calls == []
    assert result["callback_requested"] is True
    if crm_configured:
        assert sync_calls == []
        assert result["message"] == "I’m submitting your callback request to the property team."
        assert result["crm_sync_status"] == "pending"
        assert enquiry.requirements["sales_assistant"]["crm_sync_status"] == "pending"
        assert enquiry.requirements["callback_enquiry"]["status"] == "SUBMITTING"
    else:
        assert sync_calls == [conversation.id]
        assert "has not confirmed receipt" in result["message"]
        assert "Your callback request has been shared" not in result["message"]
        assert result["crm_sync_status"] == "retry_required"
        assert result["retry_available"] is True
        assert enquiry.requirements["sales_assistant"]["crm_sync_status"] == "failed"
        assert enquiry.requirements["callback_enquiry"]["status"] == "RETRY_REQUIRED"


def test_channel_ingress_is_authenticated_and_idempotent(monkeypatch, db):
    integration_token = "test-channel-integration-token-1234567890"
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", integration_token)
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *args: 1)
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        "backend.app.main.generate_response",
        lambda *args: ("Here are a few options.", []),
    )
    payload = ChannelInboundRequest(
        external_id="telegram-chat-12",
        external_update_id="telegram-update-88",
        message_id="88",
        message="I am looking for a two-bedroom home.",
        customer_name="Asha Kumar",
    )

    with pytest.raises(HTTPException) as unauthorized:
        inbound_channel_message("telegram", payload, "Bearer wrong-token", db)
    assert unauthorized.value.status_code == 401

    result = inbound_channel_message(
        "telegram",
        payload,
        f"Bearer {integration_token}",
        db,
    )
    duplicate = inbound_channel_message(
        "telegram",
        payload,
        f"Bearer {integration_token}",
        db,
    )

    assert result["control"] == "ai"
    assert result["message"] == (
        "Nice to meet you, Asha Kumar! Are you looking to buy, sell, or rent a property?"
    )
    assert duplicate["duplicate"] is True
    conversation = db.get(Conversation, result["conversation_id"])
    assert conversation.channel == "telegram"
    assert db.query(ChatMessage).filter_by(conversation_id=conversation.id).count() == 2


@pytest.mark.parametrize("name", ["Acer", "SRK"])
def test_telegram_name_message_gets_ai_reply_without_account_link(monkeypatch, db, name):
    integration_token = "test-channel-integration-token-1234567890"
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", integration_token)
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        "backend.app.main.generate_response",
        lambda *_args: (f"Nice to meet you, {name}. How can I help with properties?", []),
    )
    result = inbound_channel_message(
        "telegram",
        ChannelInboundRequest(
            external_id=f"telegram-name-chat-{name.lower()}",
            external_update_id=f"telegram-name-update-{name.lower()}",
            message_id="1",
            message=name,
        ),
        f"Bearer {integration_token}",
        db,
    )

    assert result["control"] == "ai"
    assert result["message"].startswith(f"Nice to meet you, {name}!")
    assert "buy, sell" in result["message"]
    assert db.query(ChatMessage).filter_by(
        conversation_id=result["conversation_id"],
        role="user",
        content=name,
    ).one()


@pytest.mark.parametrize(
    ("reply", "expected_name"),
    [
        ("Vinod", "Vinod"),
        ("I am sakthi", "Sakthi"),
        ("I'm Sakthi", "Sakthi"),
        ("My name is Sakthi", "Sakthi"),
        ("Sakthi", "Sakthi"),
    ],
)
def test_telegram_start_persists_name_step_for_name_reply(monkeypatch, db, reply, expected_name):
    integration_token = "test-channel-integration-token-1234567890"
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", integration_token)
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        "backend.app.main.generate_response",
        lambda *_args: pytest.fail("The saved Telegram name step must use the sales workflow."),
    )

    def deliver(message_id, message):
        return inbound_channel_message(
            "telegram",
            ChannelInboundRequest(
                external_id="telegram-start-name-chat",
                external_update_id=f"update-{message_id}",
                message_id=message_id,
                message=message,
            ),
            f"Bearer {integration_token}",
            db,
        )

    start = deliver("start", "/start")
    db.expire_all()
    name_turn = deliver("name", reply)

    saved_enquiry = db.scalar(
        select(Enquiry).where(Enquiry.conversation_id == start["conversation_id"])
    )
    assert "May I know your name, please?" in start["message"]
    assert name_turn["message"] == (
        f"Nice to meet you, {expected_name}! Are you looking to buy, sell, or rent a property?"
    )
    assert saved_enquiry.customer_name == expected_name
    assert saved_enquiry.requirements["universal_chat"]["state"] == "IDENTIFY_INTENT"
    assert "location" not in saved_enquiry.requirements


def test_telegram_customer_commands_do_not_expose_crm_lead_or_visit_details(monkeypatch, db):
    integration_token = "test-channel-integration-token-1234567890"
    captured_conversations = []
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", integration_token)
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        "backend.app.main.list_crm_site_visits",
        lambda conversation_id: captured_conversations.append(conversation_id) or [{
            "id": "private-site-visit-id",
            "property_name": "Actual CRM Residence",
            "property_location": "Porur, Chennai",
            "starts_at": "2030-06-25T11:00:00+05:30",
            "status": "Confirmed",
        }],
    )

    def send_telegram_message(message_id, message):
        return inbound_channel_message(
            "telegram",
            ChannelInboundRequest(
                external_id="telegram-lead-verification-chat",
                external_update_id=f"update-{message_id}",
                message_id=message_id,
                message=message,
                customer_name="Telegram Display Name",
                customer_phone="+15551234567",
            ),
            f"Bearer {integration_token}",
            db,
        )

    lookup = send_telegram_message("lead-search", "/leads Asha Kumar")
    assert lookup["message"] == "Please send your request as a normal message."
    assert captured_conversations == []

    telegram_conversation = db.scalar(select(Conversation).where(
        Conversation.channel == "telegram",
        Conversation.external_id == "telegram-lead-verification-chat",
    ))
    telegram_enquiry = db.scalar(select(Enquiry).where(
        Enquiry.conversation_id == telegram_conversation.id,
    ))
    assert telegram_enquiry.customer_name == "Telegram Display Name"
    assert telegram_enquiry.phone == "+15551234567"
    assert telegram_enquiry.email is None
    stored_messages = db.scalars(select(ChatMessage).where(
        ChatMessage.conversation_id == telegram_conversation.id,
        ChatMessage.role == "user",
    )).all()
    assert stored_messages[0].content == "/leads [customer name omitted]"
    assert len(stored_messages) == 1


def test_telegram_lead_lookup_disambiguates_duplicate_names_before_verification(monkeypatch, db):
    from backend.app import main

    lead_conversation = Conversation(id="duplicate-lead-conversation", channel="live_chat")
    duplicate_lead = Enquiry(
        conversation_id=lead_conversation.id,
        customer_name="Asha Kumar",
        phone="+919876540555",
        lead_status="Qualified",
    )
    telegram_conversation = Conversation(id="telegram-lead-search", channel="telegram")
    telegram_enquiry = Enquiry(conversation_id=telegram_conversation.id)
    db.add_all([lead_conversation, duplicate_lead, telegram_conversation, telegram_enquiry])
    db.flush()
    visited = []
    monkeypatch.setattr(
        main,
        "list_crm_site_visits",
        lambda conversation_id: visited.append(conversation_id) or [{
            "property_name": "Second CRM Property",
            "property_location": "Anna Nagar",
            "starts_at": "2030-07-01T10:00:00+05:30",
            "status": "Pending Confirmation",
        }],
    )

    matches = _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "/leads Asha Kumar")
    assert "1. Asha Kumar" in matches[0]
    assert "2. Asha Kumar" in matches[0]
    assert "Status: Qualified" in matches[0]
    assert "+919876540555" not in matches[0]
    assert "Second CRM Property" not in matches[0]
    assert visited == []

    lead_ids = telegram_enquiry.requirements["telegram_lead_lookup"]["lead_ids"]
    selected_number = lead_ids.index(duplicate_lead.id) + 1
    prompt = _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, str(selected_number))
    assert prompt[0] == (
        "Please enter the last 4 digits of the customer's registered mobile number to verify their identity."
    )
    assert str(duplicate_lead.id) not in prompt[0]
    verified = _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "0555")
    assert "Customer Name: Asha Kumar" in verified[0]
    assert "Associated Property: Second CRM Property" in verified[0]
    assert visited == ["duplicate-lead-conversation"]


def test_telegram_lead_verification_limits_attempts_and_expires(db):
    from backend.app import main

    telegram_conversation = Conversation(id="telegram-lead-security", channel="telegram")
    telegram_enquiry = Enquiry(conversation_id=telegram_conversation.id)
    db.add_all([telegram_conversation, telegram_enquiry])
    db.flush()

    started = _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "/leads Asha Kumar")
    assert "last 4 digits" in started[0]
    _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "0000")
    _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "1111")
    denied = _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "2222")
    assert "Too many attempts" in denied[0]
    locked = _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "/leads Asha Kumar")
    assert "wait 15 minutes" in locked[0]

    requirements = dict(telegram_enquiry.requirements)
    requirements["telegram_lead_security"] = {
        "failed_attempts": 0,
        "locked_until": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
    }
    telegram_enquiry.requirements = requirements
    _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "/leads Asha Kumar")
    requirements = dict(telegram_enquiry.requirements)
    lookup = dict(requirements["telegram_lead_lookup"])
    lookup["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    requirements["telegram_lead_lookup"] = lookup
    telegram_enquiry.requirements = requirements
    expired = _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "3210")
    assert "expired" in expired[0].casefold()


def test_telegram_lead_lookup_handles_missing_phone_and_unbooked_lead(monkeypatch, db):
    from backend.app import main

    missing_phone_conversation = Conversation(id="lead-without-phone", channel="live_chat")
    missing_phone_lead = Enquiry(
        conversation_id=missing_phone_conversation.id,
        customer_name="No Phone Lead",
        phone=None,
    )
    telegram_conversation = Conversation(id="telegram-unbooked-lead", channel="telegram")
    telegram_enquiry = Enquiry(conversation_id=telegram_conversation.id)
    db.add_all([missing_phone_conversation, missing_phone_lead, telegram_conversation, telegram_enquiry])
    db.flush()
    unavailable = _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "/leads No Phone Lead")
    assert "no registered mobile number" in unavailable[0]

    monkeypatch.setattr(main, "list_crm_site_visits", lambda _conversation_id: [])
    prompt = _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "/leads Asha Kumar")
    assert "last 4 digits" in prompt[0]
    verified = _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "3210")
    assert "Verification: Successful" in verified[0]
    assert "Associated Property: No property linked in CRM" in verified[0]
    assert "Booking Status: No site visit recorded" in verified[0]
    assert "Booking Date: Not available" in verified[0]


def test_telegram_lead_lookup_does_not_log_crm_error_details(monkeypatch, db, caplog):
    from backend.app import main

    telegram_conversation = Conversation(id="telegram-lead-log-safety", channel="telegram")
    telegram_enquiry = Enquiry(conversation_id=telegram_conversation.id)
    db.add_all([telegram_conversation, telegram_enquiry])
    db.flush()

    def fail_site_visit_lookup(_conversation_id):
        raise crm_integration.CRMRequestError("Sensitive CRM response with +919876543210")

    monkeypatch.setattr(main, "list_crm_site_visits", fail_site_visit_lookup)
    _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "/leads Asha Kumar")
    unavailable = _handle_telegram_flow(db, telegram_conversation, telegram_enquiry, "3210")

    assert "Verification succeeded" in unavailable[0]
    assert "+919876543210" not in caplog.text
    assert "Asha Kumar" not in caplog.text
    assert "Sensitive CRM response" not in caplog.text


def test_telegram_human_mode_suppresses_ai_until_crm_returns_it_to_ai(monkeypatch, db):
    integration_token = "test-channel-integration-token-1234567890"
    control = {"mode": "human", "version": 2, "waiting_for_employee": False}
    generated = []
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", integration_token)
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *_args: dict(control),
    )
    monkeypatch.setattr(
        "backend.app.main.generate_response",
        lambda *_args: generated.append(True) or ("AI is back.", []),
    )

    def deliver(update_id, message):
        return inbound_channel_message(
            "telegram",
            ChannelInboundRequest(
                external_id="telegram-control-mode-chat",
                external_update_id=update_id,
                message_id=update_id,
                message=message,
            ),
            f"Bearer {integration_token}",
            db,
        )

    human_reply = deliver("human-command-update", "/help")
    assert human_reply["control"] == "human"
    assert human_reply["message"] == ""
    assert generated == []

    human_text = deliver("human-text-update", "Hi")
    assert human_text["control"] == "human"
    assert human_text["message"] == ""
    assert generated == []

    control.update(mode="ai", version=3)
    ai_reply = deliver("ai-update", "Hi")
    assert ai_reply["control"] == "ai"
    assert "Hi! Welcome to HAVEN" in ai_reply["message"]
    assert generated == []


def test_telegram_start_help_and_property_commands_return_responses_without_inventory(monkeypatch, db):
    from backend.app.main import _handle_telegram_flow

    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    monkeypatch.setattr(
        "backend.app.main.search_inventory",
        lambda *_args: {
            "crm_status": "connected",
            "crm_error": None,
            "properties": [],
            "alternatives": [],
        },
    )

    start = _handle_telegram_flow(db, conversation, enquiry, "/start")
    help_reply = _handle_telegram_flow(db, conversation, enquiry, "/help")
    properties = _handle_telegram_flow(db, conversation, enquiry, "/properties")
    property_prompt = _handle_telegram_flow(db, conversation, enquiry, "/property")

    assert start and "May I know your name, please?" in start[0]
    assert help_reply and "/properties" in help_reply[0]
    assert properties and "zero available listings" in properties[0]
    assert property_prompt and "property ID or code" in property_prompt[0]


def test_telegram_ingress_only_accepts_start_as_a_command(monkeypatch, db):
    monkeypatch.setattr("backend.app.main._integration_access", lambda _authorization: None)
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )

    start = inbound_channel_message(
        "telegram",
        ChannelInboundRequest(
            external_id="telegram-start-greeting",
            external_update_id="update-start-greeting",
            message_id="start-greeting",
            message="/start",
        ),
        "Bearer test-token",
        db,
    )
    assert start["message"] == (
        "Hi! Welcome to HAVEN. How can I help you today?\n\n"
        "May I know your name, please?"
    )

    result = inbound_channel_message(
        "telegram",
        ChannelInboundRequest(
            external_id="telegram-plain-text-only",
            external_update_id="update-help-command",
            message_id="help-command",
            message="/help",
        ),
        "Bearer test-token",
        db,
    )

    assert result["message"] == "Please send your request as a normal message."
    assert result["control"] == "ai"


def test_telegram_http_flow_uses_universal_chat_and_persists_callback_details(
    monkeypatch, telegram_api_client
):
    client, test_session = telegram_api_client
    integration_token = "test-channel-integration-token-1234567890"
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", integration_token)
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(universal_chat, "interpret_customer_turn", lambda _text: None)
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    crm_sync_snapshots = []

    def sync_crm_conversation(db, conversation_id):
        enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation_id))
        crm_sync_snapshots.append(dict(enquiry.requirements or {}))
        return {"mode": "ai", "version": 1, "waiting_for_employee": False}

    monkeypatch.setattr(
        "backend.app.main.sync_crm_conversation_now", sync_crm_conversation
    )
    property_record = {
        "property_id": "crm-porur-001",
        "name": "Porur Heights",
        "property_type": "Apartment",
        "location": "Porur",
        "city": "Chennai",
        "price": 7500000,
        "bhk": 2,
        "availability": "Available",
        "source": "crm",
        "image_url": "https://example.test/property.jpg",
    }
    def fake_search_inventory(*_args, **_kwargs):
        return {
            "crm_status": "connected",
            "crm_error": None,
            "properties": [property_record, dict(property_record)],
            "alternatives": [],
        }

    monkeypatch.setattr(universal_chat, "search_inventory", fake_search_inventory)
    external_id = "telegram-universal-http-chat"
    texts = [
        "Hi",
        "I'm Arjun",
        "I am looking to buy",
        "2 BHK in Porur",
        "Can you connect me with your colleague?",
        "Phone call",
        "December 30, 2099 at 10 AM",
        "+91 9876543210",
        "arjun@example.test",
    ]
    results = [
        _post_telegram_message(
            client, integration_token, external_id, index, text
        )
        for index, text in enumerate(texts, start=1)
    ]

    assert "May I know your name" in results[0]["message"]
    assert "buy, sell, or rent" in results[1]["message"].casefold()
    assert "Porur" in results[3]["message"]
    assert results[3]["message"].count("\n1. Porur Heights") == 1
    assert "\n2. Porur Heights" not in results[3]["message"]
    assert "Can I connect you with my colleague for a better understanding?" in results[3]["message"]
    assert "Would you prefer a live chat or a phone call?" in results[4]["message"]
    assert "When would be a convenient date and time" in results[5]["message"]
    assert "phone number" in results[6]["message"].casefold()
    assert "email" in results[7]["message"].casefold()
    assert "awaiting employee assignment" in results[8]["message"].casefold()
    assert "property_images" not in results[3]
    assert "reply_markup" not in results[3]

    with test_session() as db:
        enquiry = db.scalar(
            select(Enquiry)
            .join(Conversation)
            .where(Conversation.external_id == external_id)
        )
        assert enquiry is not None
        assert enquiry.customer_name == "Arjun"
        assert enquiry.phone == "+919876543210"
        assert enquiry.email == "arjun@example.test"
        requirements = dict(enquiry.requirements or {})
        assert requirements["location"] == "Porur"
        assert requirements["customer_intent"] == "BUY"
        callback = requirements["callback_enquiry"]
        assert callback["customer"]["name"] == "Arjun"
        assert callback["customer"]["phone"] == "+919876543210"
        assert callback["customer"]["email"] == "arjun@example.test"
        assert callback["preferred_callback"]["date"] == "2099-12-30"
        assert callback["preferred_callback"]["time"] == "10:00"
        assert callback["preferred_callback"]["timezone"] == "Asia/Kolkata"
    assert crm_sync_snapshots
    assert crm_sync_snapshots[-1]["callback_enquiry"]["customer"]["name"] == "Arjun"


def test_telegram_http_handoff_silences_ai_during_employee_control(
    monkeypatch, telegram_api_client
):
    client, _test_session = telegram_api_client
    integration_token = "test-channel-integration-token-1234567890"
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", integration_token)
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(universal_chat, "interpret_customer_turn", lambda _text: None)
    control = {"mode": "ai", "version": 1, "waiting_for_employee": False}
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state", lambda *_args: dict(control)
    )
    handoffs = []

    def request_handoff(_db, conversation_id, summary):
        handoffs.append((conversation_id, summary))
        control.update(mode="human", version=2)
        return {"mode": "human", "version": 2, "waiting_for_employee": False}

    monkeypatch.setattr(
        "backend.app.main.request_crm_conversation_handoff", request_handoff
    )
    generated = []
    original_advance = universal_chat.advance_universal_chat

    def record_advance(*args, **kwargs):
        generated.append(True)
        return original_advance(*args, **kwargs)

    monkeypatch.setattr(universal_chat, "advance_universal_chat", record_advance)
    monkeypatch.setattr(
        "backend.app.main.advance_universal_chat", record_advance
    )
    external_id = "telegram-human-control-http-chat"
    _post_telegram_message(client, integration_token, external_id, 1, "Hi")
    _post_telegram_message(client, integration_token, external_id, 2, "I'm Mira")
    _post_telegram_message(client, integration_token, external_id, 3, "Buy in Porur")
    handoff = _post_telegram_message(
        client, integration_token, external_id, 4, "Live chat"
    )
    generated_before_employee_message = len(generated)
    employee_controlled = _post_telegram_message(
        client, integration_token, external_id, 5, "Do you have 3 BHK homes?"
    )

    assert handoff["control"] == "human"
    assert "connect you" in handoff["message"].casefold()
    assert len(handoffs) == 1
    assert employee_controlled["control"] == "human"
    assert employee_controlled["message"] == ""
    assert len(generated) == generated_before_employee_message


def test_telegram_http_site_visit_uses_text_choices_and_completes_shared_flow(
    monkeypatch, telegram_api_client
):
    client, test_session = telegram_api_client
    integration_token = "test-channel-integration-token-1234567890"
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", integration_token)
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(universal_chat, "interpret_customer_turn", lambda _text: None)
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    property_record = {
        "property_id": "crm-porur-visit-001",
        "name": "Porur Residency",
        "property_type": "Apartment",
        "location": "Porur",
        "city": "Chennai",
        "price": 8200000,
        "bhk": 2,
        "availability": "Available",
        "source": "crm",
    }
    def fake_search_inventory(*_args, **_kwargs):
        return {
            "crm_status": "connected",
            "crm_error": None,
            "properties": [property_record],
            "alternatives": [],
        }

    monkeypatch.setattr(universal_chat, "search_inventory", fake_search_inventory)
    monkeypatch.setattr("backend.app.main.search_inventory", fake_search_inventory)
    booking_requests = []

    def create_booking(request, _db):
        booking_requests.append(request)
        return {"message": "Your site visit request has been submitted."}

    monkeypatch.setattr(
        "backend.app.main.create_chat_site_visit_booking", create_booking
    )
    monkeypatch.setattr(
        "backend.app.main.search_crm_properties",
        lambda _filters: {"properties": [property_record]},
    )
    external_id = "telegram-site-visit-http-chat"
    texts = [
        "Hi",
        "My name is Nila",
        "Buy",
        "2 BHK in Porur",
        "Book a site visit",
        "1",
        "+91 9876543210",
        "2099-12-30",
        "11:00 AM",
        "skip",
        "yes",
    ]
    results = [
        _post_telegram_message(
            client, integration_token, external_id, index, text
        )
        for index, text in enumerate(texts, start=1)
    ]

    assert "What time would you prefer" in results[7]["message"], [
        result["message"] for result in results
    ]
    assert "Please confirm this site-visit request" in results[9]["message"]
    assert "submitted" in results[10]["message"].casefold()
    assert len(booking_requests) == 1
    assert booking_requests[0].customer_name == "Nila"
    assert booking_requests[0].phone == "+919876543210"
    with test_session() as db:
        enquiry = db.scalar(
            select(Enquiry)
            .join(Conversation)
            .where(Conversation.external_id == external_id)
        )
        requirements = dict(enquiry.requirements or {})
        assert requirements["universal_chat"]["state"] == "COMPLETED"
        assert "telegram_flow" not in requirements


@pytest.mark.skip(
    reason="Legacy slash-command and inline-keyboard workflow is replaced by the shared text flow."
)
def test_telegram_commands_and_site_visit_flow_use_live_crm(monkeypatch, db):
    integration_token = "test-channel-integration-token-1234567890"
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", integration_token)
    monkeypatch.setattr("backend.app.main.queue_conversation_sync", lambda *_args: 1)
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *_args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    property_record = {
        "property_id": "crm-porur-1",
        "name": "Porur Heights",
        "property_type": "Apartment",
        "location": "Porur",
        "city": "Chennai",
        "price": 7500000,
        "bhk": 2,
        "bedrooms": 2,
        "availability": "Available",
        "image_url": None,
    }
    def search_inventory(_db, filters):
        properties = [] if filters.get("location") == "Porur Heights" else [{**property_record, "source": "crm"}]
        return {
            "crm_status": "connected",
            "crm_error": None,
            "properties": properties,
            "alternatives": [],
        }

    monkeypatch.setattr("backend.app.main.search_inventory", search_inventory)
    monkeypatch.setattr(
        "backend.app.main.search_crm_properties",
        lambda *_args: {"properties": [property_record]},
    )
    captured = {}

    def submit_booking(payload, _db):
        captured["payload"] = payload
        confirmation = "Site visit request saved."
        db.add(ChatMessage(
            conversation_id=payload.conversation_id,
            role="model",
            content=confirmation,
            channel="telegram",
        ))
        db.commit()
        return {"booking": {"id": "site-visit-telegram-1"}, "message": confirmation}

    monkeypatch.setattr("backend.app.main.create_chat_site_visit_booking", submit_booking)
    visit_id = "site-visit-reschedule-1"
    monkeypatch.setattr("backend.app.main.list_crm_site_visits", lambda _conversation_id: [{
        "id": visit_id,
        "reference": "SV-RESCHEDULE",
        "property_name": "Porur Heights",
        "starts_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
        "status": "Confirmed",
    }])
    rescheduled = {}
    monkeypatch.setattr(
        "backend.app.main.reschedule_crm_site_visit",
        lambda _conversation_id, booking_id, starts_at, timezone_name: rescheduled.update(
            id=booking_id, starts_at=starts_at, timezone=timezone_name,
        ) or {"starts_at": starts_at},
    )
    monkeypatch.setattr(
        "backend.app.main.generate_response",
        lambda *_args: ("Here are matching homes.", [{**property_record, "source": "crm", "demo_data": False}]),
    )

    def deliver(message, message_id, callback_data=None):
        return inbound_channel_message(
            "telegram",
            ChannelInboundRequest(
                external_id="telegram-booking-chat",
                external_update_id=f"update-{message_id}",
                message_id=str(message_id),
                message=message,
                callback_data=callback_data,
                customer_name="Telegram Display Name",
            ),
            f"Bearer {integration_token}",
            db,
        )

    help_reply = deliver("/help", 1)
    assert "/property" in help_reply["message"]
    assert help_reply["control"] == "ai"

    property_prompt = deliver("/property", 2)
    assert "property ID or code" in property_prompt["message"]
    command_search = deliver("Porur Heights", 3)
    assert "Porur Heights" in command_search["message"]
    natural_search = deliver("Show properties", 4)
    assert "Here are matching homes." in natural_search["message"]
    assert "Availability: Available" in natural_search["message"]
    assert natural_search["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "viewcrm:crm-porur-1"
    assert natural_search["reply_markup"]["inline_keyboard"][0][1]["callback_data"] == "bookprop:crm-porur-1"
    followup_search = deliver("Anything under 80 lakhs?", 41)
    assert "Here are matching homes." in followup_search["message"]
    assert followup_search["reply_markup"]["inline_keyboard"][0][1]["callback_data"] == "bookprop:crm-porur-1"

    deliver("/booking", 5)
    cancel_reply = deliver("/cancel", 6)
    assert "cancelled" in cancel_reply["message"]
    cancelled_enquiry = db.scalar(
        select(Enquiry).where(Enquiry.conversation_id == cancel_reply["conversation_id"])
    )
    assert "telegram_flow" not in cancelled_enquiry.requirements
    natural_booking = deliver("I want to book this property", 61)
    assert "Choose a property from CRM or Haven inventory" in natural_booking["message"]
    assert natural_booking["reply_markup"]["inline_keyboard"][0][1]["callback_data"] == "bookprop:crm-porur-1"
    reschedule_menu = deliver("/reschedule", 62)
    assert reschedule_menu["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"reschedulevisit:{visit_id}"
    reschedule_date_prompt = deliver("Selected an option", 63, f"reschedulevisit:{visit_id}")
    assert "What new date" in reschedule_date_prompt["message"]
    new_visit_date = (datetime.now() + timedelta(days=30)).date().isoformat()
    deliver(new_visit_date, 64)
    reschedule_confirmation = deliver("11 AM", 65)
    assert "Confirm new time" == reschedule_confirmation["reply_markup"]["inline_keyboard"][0][0]["text"]
    deliver("Selected an option", 66, f"confirmreschedule:{visit_id}")
    assert rescheduled["id"] == visit_id
    assert rescheduled["starts_at"].startswith(new_visit_date)
    booking_menu = deliver("/book", 7)
    assert booking_menu["reply_markup"]["inline_keyboard"][0][1]["callback_data"] == "bookprop:crm-porur-1"
    search_reply = deliver("Selected an option", 8, "bookprop:crm-porur-1")
    assert "full name" in search_reply["message"]
    deliver("Asha Kumar", 9)
    deliver("+919876543210", 10)
    visit_date = (datetime.now() + timedelta(days=10)).date().isoformat()
    deliver(visit_date, 11)
    deliver("11:00 AM", 12)
    deliver("skip", 13)
    confirmation = deliver("yes", 14)

    booking = captured["payload"]
    assert confirmation["message"] == "Site visit request saved."
    assert booking.customer_name == "Asha Kumar"
    assert booking.phone == "+919876543210"
    assert booking.property_id == "crm-porur-1"
    assert booking.property_source == "CRM"
    assert booking.starts_at.endswith("+05:30")
    assert booking.timezone == "Asia/Kolkata"
    assert booking.property_snapshot.property_name == "Porur Heights"
    visit_id = "7e41b0cf-9196-46be-8ed9-2f0880366b23"
    monkeypatch.setattr(
        "backend.app.main.list_crm_site_visits",
        lambda _conversation_id: [{
            "id": visit_id,
            "reference": "SV-7E41B0CF9196",
            "lead_id": "lead-asha",
            "customer_id": "customer-asha",
            "customer_name": "Asha Kumar",
            "phone": "+91 98765 43210",
            "property_name": "Porur Heights",
            "property_reference": "PROP-001",
            "property_type": "Apartment",
            "property_location": "Porur",
            "property_city": "Chennai",
            "property_address": "12 Example Road",
            "starts_at": (datetime.now(timezone.utc) + timedelta(days=10)).isoformat(),
            "timezone": "Asia/Kolkata",
            "status": "Pending Assignment",
            "assigned_to_name": "Maya Chen",
            "assigned_to_designation": "Relationship Manager",
            "assigned_to_email": "maya@example.test",
            "assigned_to_contact_authorized": True,
        }, {
            "id": "completed-visit",
            "reference": "SV-COMPLETED",
            "lead_id": "lead-asha",
            "customer_id": "customer-asha",
            "customer_name": "Asha Kumar",
            "phone": "9876543210",
            "property_name": "Chennai Gardens",
            "property_reference": "PROP-002",
            "property_type": "Villa",
            "property_location": "Adyar",
            "property_city": "Chennai",
            "starts_at": (datetime.now(timezone.utc) - timedelta(days=10)).isoformat(),
            "timezone": "Asia/Kolkata",
            "status": "Completed",
        }, {
            "id": "unrelated-visit",
            "reference": "SV-UNRELATED",
            "lead_id": "lead-other",
            "customer_id": "customer-other",
            "customer_name": "Asha Kumar",
            "phone": "+91 99999 00000",
            "property_name": "Private Property",
            "starts_at": (datetime.now(timezone.utc) + timedelta(days=12)).isoformat(),
            "timezone": "Asia/Kolkata",
            "status": "Confirmed",
        }, {
            "id": "different-name-visit",
            "reference": "SV-DIFFERENT-NAME",
            "lead_id": "lead-another",
            "customer_id": "customer-another",
            "customer_name": "Another Customer",
            "phone": "+91 11111 43210",
            "property_name": "Another Private Property",
            "starts_at": (datetime.now(timezone.utc) + timedelta(days=13)).isoformat(),
            "timezone": "Asia/Kolkata",
            "status": "Confirmed",
        }],
    )
    cancelled = {}
    monkeypatch.setattr(
        "backend.app.main.cancel_crm_site_visit",
        lambda _conversation_id, selected_id: cancelled.update(site_visit_id=selected_id)
        or {"reference": "SV-7E41B0CF9196"},
    )
    verification_prompt = deliver("/mybookings", 15)
    assert "registered full name" in verification_prompt["message"]
    assert "Porur Heights" not in verification_prompt["message"]
    last_four_prompt = deliver("Asha Kumar", 16)
    assert "last 4 digits" in last_four_prompt["message"]
    assert "Porur Heights" not in last_four_prompt["message"]
    invalid_digits = deliver("9876543210", 17)
    assert "exactly 4 numeric digits" in invalid_digits["message"]
    mismatch = deliver("9999", 18)
    assert "did not match the same customer record" in mismatch["message"]
    assert "Porur Heights" not in mismatch["message"]
    last_four_prompt = deliver("Asha Kumar", 19)
    assert "last 4 digits" in last_four_prompt["message"]
    upcoming = deliver("3210", 20)
    assert "Customer Name: Asha Kumar" in upcoming["message"]
    assert "Booking ID: SV-7E41B0CF9196" in upcoming["message"]
    assert "Property: Porur Heights" in upcoming["message"]
    assert "Property ID: PROP-001" in upcoming["message"]
    assert "Property Location: 12 Example Road, Porur, Chennai" in upcoming["message"]
    assert "Booking Status: Pending Assignment" in upcoming["message"]
    assert "Assigned relationship manager: Maya Chen" in upcoming["message"]
    assert "Employee designation: Relationship Manager" in upcoming["message"]
    assert "Employee contact: maya@example.test" in upcoming["message"]
    assert "Booking ID: SV-COMPLETED" in upcoming["message"]
    assert "Booking Status: Completed" in upcoming["message"]
    assert "Your employee has not been assigned yet." in upcoming["message"]
    assert "SV-UNRELATED" not in upcoming["message"]
    assert "Private Property" not in upcoming["message"]
    assert "SV-DIFFERENT-NAME" not in upcoming["message"]
    assert "Another Private Property" not in upcoming["message"]
    assert "9876543210" not in upcoming["message"]
    assert "cancelvisit:" in upcoming["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    cancellation_prompt = deliver("Selected an option", 21, f"cancelvisit:{visit_id}")
    assert "Cancel site visit" in cancellation_prompt["message"]
    assert cancellation_prompt["reply_markup"]["inline_keyboard"][0][0]["text"] == "Confirm cancellation"
    assert cancellation_prompt["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == f"confirmcancel:{visit_id}"
    cancellation = deliver("Selected an option", 22, f"confirmcancel:{visit_id}")
    assert "has been cancelled" in cancellation["message"]
    assert cancelled["site_visit_id"] == visit_id


def test_telegram_mybookings_verification_cancel_and_attempt_limit(monkeypatch, db):
    from backend.app import main

    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    monkeypatch.setattr(main, "list_crm_site_visits", lambda _conversation_id: [{
        "id": "private-visit",
        "reference": "SV-PRIVATE",
        "lead_id": "lead-private",
        "customer_id": "customer-private",
        "customer_name": "Asha Kumar",
        "phone": "+91 98765 43210",
        "property_name": "Private Property",
        "starts_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        "status": "Confirmed",
    }])

    started = _handle_telegram_flow(db, conversation, enquiry, "Check my booking status")
    assert "registered full name" in started[0]
    cancelled = _handle_telegram_flow(db, conversation, enquiry, "cancel")
    assert "No booking details were displayed" in cancelled[0]
    assert "telegram_flow" not in (enquiry.requirements or {})

    for attempt in range(3):
        started = _handle_telegram_flow(db, conversation, enquiry, "Check my booking status")
        name_prompt = _handle_telegram_flow(db, conversation, enquiry, "Asha Kumar")
        assert "last 4 digits" in name_prompt[0]
        mismatch = _handle_telegram_flow(db, conversation, enquiry, "9999")
        assert "Private Property" not in mismatch[0]
        if attempt < 2:
            assert "registered full name again" in mismatch[0]
        else:
            assert "could not verify" in mismatch[0]

    blocked = _handle_telegram_flow(db, conversation, enquiry, "Check my booking status")
    assert "Too many booking verification attempts" in blocked[0]
    assert "Private Property" not in blocked[0]


def test_telegram_mybookings_ambiguous_customer_match_requires_account_link(monkeypatch, db):
    from backend.app import main

    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    monkeypatch.setattr(main, "list_crm_site_visits", lambda _conversation_id: [
        {
            "id": "private-visit-one",
            "reference": "SV-PRIVATE-ONE",
            "lead_id": "lead-one",
            "customer_id": "customer-one",
            "customer_name": "Asha Kumar",
            "phone": "+91 98765 43210",
            "property_name": "Private Property One",
            "starts_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            "status": "Confirmed",
        },
        {
            "id": "private-visit-two",
            "reference": "SV-PRIVATE-TWO",
            "lead_id": "lead-two",
            "customer_id": "customer-two",
            "customer_name": "Asha Kumar",
            "phone": "9876543210",
            "property_name": "Private Property Two",
            "starts_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
            "status": "Confirmed",
        },
    ])

    _handle_telegram_flow(db, conversation, enquiry, "Check my booking status")
    _handle_telegram_flow(db, conversation, enquiry, "Asha Kumar")
    result = _handle_telegram_flow(db, conversation, enquiry, "3210")

    assert "More than one CRM account matches" in result[0]
    assert "Private Property One" not in result[0]
    assert "Private Property Two" not in result[0]


def test_configured_crm_property_search_fails_closed(monkeypatch):
    monkeypatch.setenv("CRM_API_URL", "https://crm.example.com")
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", TEST_CRM_TOKEN)

    def fail_request(*args, **kwargs):
        raise crm_integration.CRMRequestError("CRM returned HTTP 403.", status=403)

    monkeypatch.setattr(crm_integration, "_request", fail_request)

    with pytest.raises(RuntimeError, match="connected CRM property inventory"):
        crm_integration.search_crm_properties({"location": "Saidapet"})

def test_crm_booking_uses_authenticated_conversation_integration_endpoint(monkeypatch):
    monkeypatch.setenv("CRM_API_URL", "https://crm.example.com")
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", TEST_CRM_TOKEN)
    captured = {}

    def request(path, method, token, payload, **options):
        captured.update(path=path, method=method, token=token, payload=payload, options=options)
        return {"reference": "SCX-0123456789ABCDEF0123"}

    monkeypatch.setattr(crm_integration, "_request", request)
    payload = {"property_id": "property-1", "customer_email": "customer@example.com"}

    result = crm_integration.create_crm_public_booking(payload, "haven-conversation")

    assert result["reference"] == "SCX-0123456789ABCDEF0123"
    assert captured["path"] == (
        "https://crm.example.com/api/integrations/real-estate/conversations/"
        "haven-conversation/site-visit-bookings"
    )
    assert captured["method"] == "POST"
    assert captured["token"] == TEST_CRM_TOKEN
    assert captured["payload"] == payload
    assert captured["options"] == {"timeout": 20}


def test_crm_booking_availability_uses_configured_public_endpoint(monkeypatch):
    monkeypatch.setenv("CRM_API_URL", "https://crm.example.com")
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", TEST_CRM_TOKEN)
    captured = {}

    def request(path, method, token, payload=None, **options):
        captured.update(path=path, method=method, token=token, payload=payload, options=options)
        return {"available": False, "alternatives": ["2026-04-05T05:30:00Z"]}

    monkeypatch.setattr(crm_integration, "_request", request)

    result = crm_integration.check_crm_public_booking_availability(
        "property / 1",
        "CRM",
        "2026-04-05T04:30:00Z",
    )

    parsed = urllib.parse.urlsplit(captured["path"])
    assert parsed.path == "/api/public/site-visit-bookings/availability"
    assert urllib.parse.parse_qs(parsed.query) == {
        "propertyId": ["property / 1"],
        "propertySource": ["CRM"],
        "startsAt": ["2026-04-05T04:30:00Z"],
    }
    assert captured["method"] == "GET"
    assert captured["token"] == TEST_CRM_TOKEN
    assert captured["payload"] is None
    assert result == {"available": False, "alternatives": ["2026-04-05T05:30:00Z"]}


def test_chat_booking_availability_proxy_returns_unavailable_when_crm_fails(monkeypatch):
    def fail_availability(*_args):
        raise crm_integration.CRMRequestError("Upstream unavailable.")

    monkeypatch.setattr(
        "backend.app.main.check_crm_public_booking_availability",
        fail_availability,
    )

    with pytest.raises(HTTPException) as error:
        get_chat_site_visit_booking_availability(
            "property-1",
            "CRM",
            "2026-04-05T04:30:00Z",
        )

    assert error.value.status_code == 503
    assert error.value.detail == "Site-visit availability is temporarily unavailable."


def test_telegram_site_visit_lookup_and_cancellation_use_scoped_crm_routes(monkeypatch):
    monkeypatch.setenv("CRM_API_URL", "https://crm.example.com")
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", TEST_CRM_TOKEN)
    requests = []

    def request(path, method, token, payload=None, **options):
        requests.append((path, method, token, payload, options))
        return {"site_visits": []} if method == "GET" else {"reference": "SV-123"}

    monkeypatch.setattr(crm_integration, "_request", request)
    conversation_id = "haven-conversation"
    crm_integration.list_crm_site_visits(conversation_id)
    result = crm_integration.cancel_crm_site_visit(
        conversation_id,
        "7e41b0cf-9196-46be-8ed9-2f0880366b23",
    )

    assert requests[0][0].endswith("/conversations/haven-conversation/site-visits")
    assert requests[0][1:] == ("GET", TEST_CRM_TOKEN, None, {})
    assert requests[1][0].endswith(
        "/conversations/haven-conversation/site-visits/7e41b0cf-9196-46be-8ed9-2f0880366b23"
    )
    assert requests[1][1:4] == ("PATCH", TEST_CRM_TOKEN, {"status": "Cancelled"})
    assert result["reference"] == "SV-123"


def test_crm_request_logs_status_and_safe_reason_without_request_data(monkeypatch, caplog):
    class FailedOpener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(
                request.full_url,
                400,
                "Bad Request",
                {},
                io.BytesIO(
                    b'{"success":false,"error":{"code":"VALIDATION_FAILED","message":"Invalid request.",'
                    b'"details":[{"path":"customer.name","code":"too_small","value":"Sensitive Name"}]}}'
                ),
            )

    monkeypatch.setattr(crm_integration.urllib.request, "build_opener", lambda *args: FailedOpener())
    private_phone = "+919876543210"
    private_email = "test.customer@example.com"
    private_token = "test-private-integration-token"

    with pytest.raises(crm_integration.CRMRequestError) as error:
        crm_integration._request(
            "https://crm.example.com/api/public/bookings",
            "POST",
            private_token,
            {"phone": private_phone, "email": private_email},
        )

    assert error.value.status == 400
    assert error.value.upstream_message == "Invalid request."
    assert error.value.upstream_code == "VALIDATION_FAILED"
    assert "status=400" in caplog.text
    assert "reason=VALIDATION_FAILED" in caplog.text
    assert "path=customer.name" in caplog.text
    assert "code=too_small" in caplog.text
    assert "Sensitive Name" not in caplog.text
    assert private_phone not in caplog.text
    assert private_email not in caplog.text
    assert private_token not in caplog.text


@pytest.mark.parametrize("email_status", ["Submitted", "Not configured", "Failed"])
def test_chat_booking_syncs_customer_transcript_before_creating_booking(monkeypatch, db, email_status):
    conversation_id = "integration-conversation"
    session_token = "D" * 43
    transcript = [
        {"role": "assistant", "content": "What is your full name?"},
        {"role": "user", "content": "Asha Kumar"},
        {"role": "assistant", "content": "What date would you prefer?"},
    ]
    conversation = db.get(Conversation, conversation_id)
    conversation.customer_session_token_hash = hashlib.sha256(
        session_token.encode("utf-8")
    ).hexdigest()
    save_customer_booking_draft(
        conversation_id,
        ChatBookingDraftRequest(draft=ChatBookingDraft(
            status="collecting",
            step="date",
            property={
                "property_id": "property-1",
                "property_name": "Porur Home",
                "location": "Porur, Chennai",
                "price": 7500000,
                "property_type": "Apartment",
                "property_source": "CRM",
                "original_source_property_id": "property-1",
            },
            answers={
                "name": "Asha Kumar",
                "phone": "+919876543210",
                "email": "asha@example.com",
                "meeting_location": "Porur property location",
            },
            availability_status="Not Yet Verified",
            transcript=transcript,
        )),
        f"Bearer {session_token}",
        db,
    )
    monkeypatch.setattr(
        "backend.app.main.get_crm_conversation_state",
        lambda *args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    monkeypatch.setattr(
        "backend.app.main.queue_conversation_sync",
        lambda *args: 1,
    )
    monkeypatch.setattr(
        "backend.app.main.sync_crm_conversation_now",
        lambda *args: {"mode": "ai", "version": 1, "waiting_for_employee": False},
    )
    captured = {}

    def create_booking(payload, conversation_id):
        captured.update(payload)
        captured["conversation_id"] = conversation_id
        return {
            "reference": "SCX-0123456789ABCDEF0123",
            "status": "Confirmed",
            "startsAt": "2027-01-01T10:00:00Z",
            "property": {"title": "Porur Home"},
            "employee": {"fullName": "Vijay"},
            "bookingAccessToken": "B" * 43,
            "responseDeadlineAt": "2026-12-10T12:02:00Z",
            "emailCommunication": {"status": email_status},
        }

    monkeypatch.setattr("backend.app.main.create_crm_public_booking", create_booking)

    result = create_chat_site_visit_booking(ChatBookingCreateRequest(
        conversation_id=conversation_id,
        organization_id="org-public",
        property_id="property-1",
        customer_name="Asha Kumar",
        customer_email="asha@example.com",
        phone="+919876543210",
        meeting_location="Porur property location",
        customer_requirements="Please call before arriving.",
        starts_at="2027-01-01T10:00:00Z",
        timezone="Asia/Kolkata",
        transcript=transcript,
    ), db)

    messages = db.scalars(
        select(ChatMessage)
        .where(ChatMessage.conversation_id == conversation_id)
        .order_by(ChatMessage.id)
    ).all()
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation_id))
    assert result["booking"]["reference"] == "SCX-0123456789ABCDEF0123"
    assert captured["conversation_id"] == conversation_id
    assert captured["customer_requirements"] == "Please call before arriving."
    assert captured["meeting_location"] == "Porur property location"
    assert captured["status"] == "Pending Confirmation"
    assert [message.content for message in messages[-4:-1]] == [item["content"] for item in transcript]
    assert len([
        message for message in messages
        if message.external_id and message.external_id.startswith(f"booking:{conversation_id}:transcript:")
    ]) == len(transcript)
    assert enquiry.customer_name == "Asha Kumar"
    assert enquiry.lead_status == "Site Visit Scheduled"
    assert enquiry.requirements["site_visit"]["status"] == "Pending Confirmation"
    assert "booking_draft" not in enquiry.requirements
    assert enquiry.requirements["site_visit"]["meeting_location"] == "Porur property location"
    assert result["booking"]["emailCommunication"]["status"] == email_status
    email_message = (
        "We've submitted the confirmation email to asha@example.com for delivery."
        if email_status == "Submitted"
        else "Your booking is saved, but we couldn't submit the confirmation email. Our team will still contact you."
    )
    assert result["message"] == (
        "Wonderful! Your site visit request has been successfully submitted!\n\n"
        f"{email_message}\n\n"
        "Would you like to know more about this property?\n\n"
        "I can help you with pricing, amenities, floor plans, nearby facilities and other property details."
    )


def test_chat_booking_human_request_uses_booking_scoped_token(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "backend.app.main.request_crm_booking_human_chat",
        lambda reference, token, question: captured.update(reference=reference, token=token, question=question) or {
            "conversation_id": "integration-conversation",
            "token": "S" * 43,
            "status": "waiting",
        },
    )

    result = request_chat_site_visit_human_assistance(ChatBookingHumanRequest(
        reference="SCX-0123456789ABCDEF0123",
        booking_token="B" * 43,
        question="Please have an employee contact me.",
    ))

    assert result["status"] == "waiting"
    assert captured == {
        "reference": "SCX-0123456789ABCDEF0123",
        "token": "B" * 43,
        "question": "Please have an employee contact me.",
    }


def test_crm_human_chat_response_returns_the_booking_scoped_token(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        crm_integration,
        "_configuration",
        lambda: ("https://crm.example.com", "integration-secret"),
    )

    def request_crm(path, method, token, payload, extra_headers=None):
        captured.update(path=path, method=method, token=token, payload=payload, headers=extra_headers)
        return {"conversation_id": "integration-conversation", "status": "waiting"}

    monkeypatch.setattr(crm_integration, "_request", request_crm)
    booking_token = "B" * 43

    result = crm_integration.request_crm_booking_human_chat(
        "SCX-0123456789ABCDEF0123",
        booking_token,
        "Please have an employee contact me.",
    )

    assert result["token"] == booking_token
    assert result["status"] == "waiting"
    assert captured["method"] == "POST"
    assert captured["token"] == "integration-secret"
    assert captured["payload"] == {"question": "Please have an employee contact me."}
    assert captured["headers"] == {"X-Booking-Token": booking_token}


def test_existing_sqlite_schema_gets_additive_integration_columns():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE properties (id TEXT PRIMARY KEY)"))
        connection.execute(text("INSERT INTO properties (id) VALUES ('legacy-property')"))
        connection.execute(text(
            "CREATE TABLE conversations (id TEXT PRIMARY KEY, created_at DATETIME, updated_at DATETIME, "
            "sms_consent VARCHAR(20), consent_captured_at DATETIME, consent_source VARCHAR(40), "
            "consent_notice_version VARCHAR(80))"
        ))
        connection.execute(text(
            "CREATE TABLE chat_messages (id INTEGER PRIMARY KEY, conversation_id TEXT, role TEXT, content TEXT, "
            "channel TEXT, provider_message_id VARCHAR(200), delivery_status VARCHAR(20))"
        ))
        connection.execute(text(
            "INSERT INTO conversations (id, sms_consent) VALUES ('legacy-conversation', 'granted')"
        ))
        connection.execute(text(
            "INSERT INTO chat_messages (id, conversation_id, role, content, channel, provider_message_id, delivery_status) "
            "VALUES (1, 'legacy-conversation', 'user', 'Old message', 'whatsapp', 'legacy-id', 'sent')"
        ))
        connection.execute(text(
            "CREATE TABLE sms_inbound_events (id INTEGER PRIMARY KEY, provider_message_id TEXT)"
        ))

    _upgrade_existing_schema(engine)

    property_columns = {column["name"] for column in inspect(engine).get_columns("properties")}
    conversation_columns = {column["name"] for column in inspect(engine).get_columns("conversations")}
    message_columns = {column["name"] for column in inspect(engine).get_columns("chat_messages")}
    with engine.connect() as connection:
        created_at = connection.scalar(text("SELECT created_at FROM properties WHERE id = 'legacy-property'"))
        legacy_channel = connection.scalar(text(
            "SELECT channel FROM chat_messages WHERE id = 1"
        ))
        legacy_content = connection.scalar(text(
            "SELECT content FROM chat_messages WHERE id = 1"
        ))
    assert "created_at" in property_columns
    assert {
        "city", "full_address", "contact_name", "contact_phone", "contact_email",
    }.issubset(property_columns)
    assert created_at is not None
    assert {
        "ai_control_mode",
        "ai_control_version",
        "crm_linked",
    }.issubset(conversation_columns)
    assert not {
        "sms_consent",
        "consent_captured_at",
        "consent_source",
        "consent_notice_version",
    }.intersection(conversation_columns)
    assert {
        "properties", "actions", "show_site_visit_action",
    }.issubset(message_columns)
    assert not {"provider_message_id", "delivery_status"}.intersection(message_columns)
    assert not inspect(engine).has_table("sms_inbound_events")
    assert legacy_channel == "legacy"
    assert legacy_content == "Old message"
    engine.dispose()


def test_universal_telegram_search_preserves_intent_location_and_budget(db, monkeypatch):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    enquiry.customer_name = "Asha Kumar"
    enquiry.requirements = {
        "customer_name": "Asha Kumar",
        "universal_chat": {"state": universal_chat.IDENTIFY_INTENT},
    }
    inventory_queries = []
    def search_inventory(_db, filters, **_kwargs):
        inventory_queries.append(filters)
        return {
            "crm_status": "connected",
            "crm_error": None,
            "crm_total": 1,
            "properties": [{
                "property_id": "crm-porur-1",
                "property_ref": "crm:crm-porur-1",
                "name": "Porur Heights",
                "location": "Porur",
                "city": "Chennai",
                "price": 20_000_000,
                "availability": "Available",
                "source": "crm",
                "demo_data": False,
                "property_code": "SCX-101",
            }],
            "alternatives": [],
        }

    monkeypatch.setattr(universal_chat, "search_inventory", search_inventory)

    turn = universal_chat.advance_universal_chat(
        db, enquiry, "Buy in Porur under 2 crore", "Asia/Kolkata"
    )

    assert turn is not None
    assert [item["property_id"] for item in turn.properties] == ["crm-porur-1"]
    assert inventory_queries[0]["location"] == "Porur"
    assert inventory_queries[0]["max_budget"] == 20_000_000
    assert enquiry.requirements["customer_intent"] == "BUY"


def test_telegram_property_details_use_the_shared_text_flow(monkeypatch, db):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    property_record = {
        "property_id": "123e4567-e89b-42d3-a456-426614174000",
        "property_ref": "crm:123e4567-e89b-42d3-a456-426614174000",
        "property_code": "SCX-101",
        "name": "Porur Heights",
        "property_type": "Apartment",
        "location": "Porur",
        "city": "Chennai",
        "price": 20_000_000,
        "bhk": 3,
        "square_feet": 1450,
        "description": "Bright apartment close to transit.",
        "availability": "Available",
        "image_url": "https://example.test/porur.jpg",
        "source": "crm",
    }
    enquiry.customer_name = "Asha Kumar"
    enquiry.requirements = {
        "customer_name": "Asha Kumar",
        "customer_intent": "BUY",
        "location": "Porur",
        "recommended_properties": [property_record],
        "selected_property_ref": property_record["property_ref"],
        "universal_chat": {"state": universal_chat.SHOW_PROPERTIES},
    }

    details = universal_chat.advance_universal_chat(
        db,
        enquiry,
        "Tell me more about this property",
        "Asia/Kolkata",
        selected_property_ref=property_record["property_ref"],
    )

    assert details is not None
    assert "Porur Heights" in details.message
    assert "Property: Porur Heights" in details.message
    assert "₹20,000,000" in details.message
    assert "1450 sq ft" in details.message
    assert details.actions == []


def test_telegram_property_results_support_details_booking_and_pagination(monkeypatch, db):
    from backend.app.main import _handle_telegram_flow

    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    properties = [
        {
            "property_id": f"crm-property-{index}",
            "property_code": f"SCX-{index:03d}",
            "name": f"CRM Home {index}",
            "location": "Porur",
            "city": "Chennai",
            "price": 5_000_000 + index,
            "bhk": 2,
            "availability": "Available",
            "image_url": None,
            "source": "crm",
            "demo_data": False,
        }
        for index in range(1, 7)
    ]
    monkeypatch.setattr(
        "backend.app.main.search_inventory",
        lambda *_args: {
            "crm_status": "connected",
            "crm_error": None,
            "crm_total": len(properties),
            "properties": properties,
            "alternatives": [],
        },
    )

    first_page = _handle_telegram_flow(db, conversation, enquiry, "/properties")
    assert first_page is not None
    assert "Page 1 of 2" in first_page[0]
    buttons = first_page[2]["inline_keyboard"]
    assert buttons[0][0]["text"] == "View Details"
    assert buttons[0][1]["text"] == "Book Site Visit"
    assert buttons[-1][0]["callback_data"] == "propertypage:5"

    next_page = _handle_telegram_flow(
        db,
        conversation,
        enquiry,
        "__telegram_callback__:propertypage:5",
    )
    assert next_page is not None
    assert "Page 2 of 2" in next_page[0]
    assert next_page[2]["inline_keyboard"][-1][0]["callback_data"] == "propertypage:0"


def test_telegram_inventory_filters_parse_location_budget_bhk_and_property_type():
    from backend.app.main import _telegram_filters

    filters = _telegram_filters("Show 3 BHK apartments in Porur under 2 crore")
    any_filters = _telegram_filters("anything")

    assert filters == {
        "bhk": 3,
        "property_type": "Apartment",
        "max_budget": 20_000_000,
        "location": "Porur",
    }
    assert any_filters == {}


def test_telegram_fallback_budget_and_context_are_preserved(db, monkeypatch):
    from backend.app import agent

    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    enquiry.requirements = {"location": "Porur"}
    db.add(ChatMessage(conversation_id=conversation.id, role="user", content="My budget is 2 crore"))
    db.commit()
    monkeypatch.setattr(
        agent,
        "search_inventory",
        lambda *_args, **_kwargs: {
            "crm_status": "connected",
            "crm_error": None,
            "properties": [],
            "alternatives": [],
        },
    )

    extracted = agent._fallback_requirements("My budget is 2 crore", db)
    answer, properties = agent._fallback_response(db, conversation.id)

    assert extracted["budget"] == 20_000_000
    assert properties == []
    assert "matching property" in answer


def test_telegram_unsupported_command_returns_a_clear_response(db):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))

    result = _handle_telegram_flow(db, conversation, enquiry, "/does-not-exist")

    assert result is not None
    assert "normal message" in result[0]
    assert result[1] is False


def test_telegram_property_browse_merges_crm_and_haven_demo_inventory(monkeypatch, db):
    monkeypatch.setattr(
        "backend.app.main.search_inventory",
        lambda _db, _filters: {
            "crm_status": "connected",
            "properties": [
                {
                    "property_id": "crm-porur",
                    "property_ref": "crm:crm-porur",
                    "name": "Porur Heights",
                    "location": "Porur",
                    "city": "Chennai",
                    "price": 7500000,
                    "bhk": 3,
                    "availability": "Available",
                    "image_url": "https://example.test/crm-porur.jpg",
                    "source": "crm",
                    "demo_data": False,
                },
                {
                    "property_id": "CHN-001",
                    "property_ref": "demo:CHN-001",
                    "name": "The Canopy Residences",
                    "location": "Porur",
                    "city": "Chennai",
                    "price": 5800000,
                    "bhk": 2,
                    "availability": "Available",
                    "image_url": "https://example.test/canopy.jpg",
                    "source": "haven_demo",
                    "demo_data": True,
                },
            ],
        },
    )
    properties, warning = _telegram_browse_inventory(db, "show properties in Porur")
    assert warning is None
    assert {item["source"] for item in properties} == {"crm", "haven_demo"}
    assert {item["property_id"] for item in properties} == {"crm-porur", "CHN-001"}

    images = _telegram_property_images(properties)
    assert len(images) == 2
    assert all(item["url"].startswith("https://") for item in images)
    assert any("Available property" in item["caption"] for item in images)
    assert any("Illustrative sample" in item["caption"] for item in images)
    assert all("ID:" in item["caption"] and "BHK" in item["caption"] for item in images)

    monkeypatch.setattr(
        "backend.app.main.search_inventory",
        lambda *_args: {
            "crm_status": "connected",
            "properties": [{
                "property_id": "CHN-001",
                "availability": "Available",
                "source": "haven_demo",
                "demo_data": True,
            }],
            "crm_total": 0,
        },
    )
    demo_only, demo_warning = _telegram_browse_inventory(db, "all")
    assert len(demo_only) == 1
    assert demo_only[0]["source"] == "haven_demo"
    assert demo_warning is None


def test_outbox_retries_transient_crm_failure(db, monkeypatch):
    monkeypatch.setenv("CRM_API_URL", "https://crm.example.com")
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", TEST_CRM_TOKEN)
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    message = db.scalar(select(ChatMessage).where(ChatMessage.conversation_id == conversation.id))
    record = IntegrationOutbox(
        conversation_id=conversation.id,
        payload=crm_integration.build_sync_payload(conversation, enquiry, [message]),
        status="pending",
        attempts=0,
        available_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(record)
    db.commit()
    db.refresh(record)

    def fail_request(*args, **kwargs):
        raise crm_integration.CRMRequestError("CRM returned HTTP 503.", status=503)

    monkeypatch.setattr(crm_integration, "_request", fail_request)
    crm_integration._send_outbox_record(db, record.id)

    db.refresh(record)
    assert record.status == "pending"
    assert record.attempts == 1
    assert record.last_error == "CRM returned HTTP 503."
    assert record.available_at > datetime.now(timezone.utc).replace(tzinfo=None)


def test_outbox_callback_success_is_idempotent_and_records_receipt(db, monkeypatch):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    enquiry.customer_name = "Test Customer"
    enquiry.phone = "+919876543210"
    enquiry.email = "test.customer@example.com"
    enquiry.requirements = {
        "callback_requested": True,
        "callback_status": "SUBMITTING",
        "preferred_callback_date": "2026-12-26",
        "preferred_callback_time": "11:00",
        "preferred_callback_at": "2026-12-26T05:30:00+00:00",
        "preferred_callback_timezone": "Asia/Kolkata",
        "callback_workflow": {
            "request_id": "callback-request-1",
            "status": "SUBMITTING",
            "communication_type": "phone_call",
        },
        "callback_enquiry": {
            "request_id": "callback-request-1",
            "status": "SUBMITTING",
            "idempotency_key": "callback-request-1",
            "communication_type": "phone_call",
            "request_status": "pending_callback",
        },
        "callback_requests": [{
            "request_id": "callback-request-1",
            "status": "SUBMITTING",
        }],
        "sales_assistant": {
            "status": "active",
            "step": "complete",
            "crm_sync_status": "pending",
        },
    }
    db.commit()
    message = db.scalar(select(ChatMessage).where(ChatMessage.conversation_id == conversation.id))
    record = IntegrationOutbox(
        conversation_id=conversation.id,
        payload=crm_integration.build_sync_payload(conversation, enquiry, [message]),
        status="pending",
        attempts=0,
        available_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    monkeypatch.setattr(
        crm_integration,
        "_configuration",
        lambda: ("https://crm.example.com", TEST_CRM_TOKEN),
    )
    requested = []

    def succeed(path, method, token, payload, **options):
        requested.append((path, method, token, payload, options))
        return {"control": {"mode": "ai", "version": 1, "waiting_for_employee": False}}

    monkeypatch.setattr(crm_integration, "_request", succeed)

    crm_integration._send_outbox_record(db, record.id)
    db.refresh(record)
    db.refresh(enquiry)

    assert record.status == "sent"
    assert requested[0][4]["timeout"] == crm_integration.OUTBOX_REQUEST_TIMEOUT_SECONDS
    assert enquiry.requirements["callback_workflow"]["status"] == "PENDING_ASSIGNMENT"
    assert enquiry.requirements["callback_workflow"]["state"] == "awaiting_employee_assignment"
    assert enquiry.requirements["callback_workflow"]["state_history"][-2:] == [
        "callback_submitted",
        "awaiting_employee_assignment",
    ]
    assert enquiry.requirements["callback_enquiry"]["status"] == "PENDING_ASSIGNMENT"
    assert enquiry.requirements["sales_assistant"]["crm_sync_status"] == "saved"
    receipt_id = "haven:callback:callback-request-1:received"
    receipt = db.scalar(select(ChatMessage).where(ChatMessage.external_id == receipt_id))
    assert receipt.content == (
        "Thank you, Test Customer! Your callback request has been successfully submitted to our "
        "property team.\n\nWe have received your preferred callback date and time, phone number "
        "and email address. Your request is now awaiting employee assignment and callback "
        "confirmation. We will update you once a colleague is assigned."
    )
    assert db.scalar(select(func.count(ChatMessage.id)).where(
        ChatMessage.external_id == receipt_id,
    )) == 1
    receipt_outbox = db.scalar(
        select(IntegrationOutbox)
        .where(IntegrationOutbox.id != record.id)
        .order_by(IntegrationOutbox.id.desc())
    )
    assert receipt_outbox.payload["messages"][0]["id"] == receipt_id
    assert receipt_outbox.payload["enquiry"]["requirements"]["callback_workflow"]["status"] == "PENDING_ASSIGNMENT"

    crm_integration._send_outbox_record(db, record.id)
    assert len(requested) == 1
    assert db.scalar(select(func.count(ChatMessage.id)).where(
        ChatMessage.external_id == receipt_id,
    )) == 1


def test_callback_draft_request_id_waits_until_submission_for_one_receipt(db, monkeypatch):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    monkeypatch.setattr(crm_integration, "_configuration", lambda: None)
    request_id = "callback-draft-request"
    draft_requirements = {
        "callback_requested": True,
        "callback_workflow": {
            "request_id": request_id,
            "status": "COLLECTING",
        },
        "callback_enquiry": {
            "request_id": request_id,
            "status": "COLLECTING",
        },
    }
    enquiry.requirements = draft_requirements
    record = IntegrationOutbox(
        conversation_id=conversation.id,
        payload={"enquiry": {"requirements": draft_requirements}},
        status="pending",
        attempts=0,
        available_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(record)
    db.commit()

    crm_integration._update_callback_delivery_state(db, record, delivered=True)
    assert enquiry.requirements["callback_workflow"]["status"] == "COLLECTING"
    assert db.scalar(select(func.count(ChatMessage.id)).where(
        ChatMessage.external_id == f"haven:callback:{request_id}:received",
    )) == 0

    not_submitted_requirements = {
        **draft_requirements,
        "callback_requested": False,
        "callback_workflow": {**draft_requirements["callback_workflow"], "status": "SUBMITTING"},
        "callback_enquiry": {**draft_requirements["callback_enquiry"], "status": "SUBMITTING"},
    }
    enquiry.requirements = not_submitted_requirements
    record.payload = {"enquiry": {"requirements": not_submitted_requirements}}
    db.commit()
    crm_integration._update_callback_delivery_state(db, record, delivered=True)
    assert enquiry.requirements["callback_workflow"]["status"] == "SUBMITTING"
    assert db.scalar(select(func.count(ChatMessage.id)).where(
        ChatMessage.external_id == f"haven:callback:{request_id}:received",
    )) == 0

    submitted_requirements = {
        **not_submitted_requirements,
        "callback_requested": True,
        "callback_status": "SUBMITTING",
        "preferred_callback_date": "2026-12-26",
        "preferred_callback_time": "11:00",
        "preferred_callback_at": "2026-12-26T05:30:00+00:00",
        "preferred_callback_timezone": "Asia/Kolkata",
        "callback_workflow": {**not_submitted_requirements["callback_workflow"], "status": "SUBMITTING"},
    }
    enquiry.requirements = submitted_requirements
    record.payload = {"enquiry": {"requirements": submitted_requirements}}
    enquiry.customer_name = "Test Customer"
    enquiry.phone = "+919876543210"
    enquiry.email = "test.customer@example.com"
    db.commit()
    crm_integration._update_callback_delivery_state(db, record, delivered=True)
    crm_integration._update_callback_delivery_state(db, record, delivered=True)

    assert enquiry.requirements["callback_workflow"]["status"] == "PENDING_ASSIGNMENT"
    assert db.scalar(select(func.count(ChatMessage.id)).where(
        ChatMessage.external_id == f"haven:callback:{request_id}:received",
    )) == 1


def test_outbox_callback_failure_logs_safe_reason_and_enables_retry(db, monkeypatch, caplog):
    conversation = db.get(Conversation, "integration-conversation")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation.id))
    private_phone = "+919876543210"
    private_email = "test.customer@example.com"
    secret_token = "test-integration-token-that-is-at-least-thirty-two-characters"
    enquiry.customer_name = "Test Customer"
    enquiry.phone = private_phone
    enquiry.email = private_email
    enquiry.requirements = {
        "callback_requested": True,
        "callback_workflow": {"request_id": "callback-request-2", "status": "SUBMITTING"},
        "callback_enquiry": {"request_id": "callback-request-2", "status": "SUBMITTING"},
        "sales_assistant": {"status": "active", "step": "complete", "crm_sync_status": "pending"},
    }
    db.commit()
    message = db.scalar(select(ChatMessage).where(ChatMessage.conversation_id == conversation.id))
    record = IntegrationOutbox(
        conversation_id=conversation.id,
        payload=crm_integration.build_sync_payload(conversation, enquiry, [message]),
        status="pending",
        attempts=0,
        available_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    monkeypatch.setattr(
        crm_integration,
        "_configuration",
        lambda: ("https://crm.example.com", secret_token),
    )
    monkeypatch.setattr(
        crm_integration,
        "_request",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            crm_integration.CRMRequestError(
                "CRM returned HTTP 422.",
                status=422,
                upstream_message="The HAVEN callback request is missing its stable request reference.",
                upstream_code="CALLBACK_REFERENCE_MISSING",
                reason_code="CALLBACK_REFERENCE_MISSING",
            )
        ),
    )

    crm_integration._send_outbox_record(db, record.id)
    db.refresh(record)
    db.refresh(enquiry)

    assert record.status == "failed"
    assert enquiry.requirements["callback_workflow"]["status"] == "RETRY_REQUIRED"
    assert enquiry.requirements["sales_assistant"]["crm_sync_status"] == "failed"
    assert enquiry.requirements["callback_workflow"]["state"] == "submitting_callback"
    failure_message = db.scalar(select(ChatMessage).where(
        ChatMessage.external_id == "haven:callback:callback-request-2:submission-failed",
    ))
    assert failure_message is not None
    assert "has not been received" in failure_message.content
    assert record.last_error == "CRM returned HTTP 422."
    assert "status=422" in caplog.text
    assert "reason=CALLBACK_REFERENCE_MISSING" in caplog.text
    assert private_phone not in caplog.text
    assert private_email not in caplog.text
    assert secret_token not in caplog.text


def test_customer_chat_poll_uses_authenticated_conversation_history(monkeypatch, db):
    from backend.app import main

    conversation = db.get(Conversation, "integration-conversation")
    session_token = "B" * 43
    conversation.customer_session_token_hash = hashlib.sha256(
        session_token.encode("utf-8")
    ).hexdigest()
    conversation.crm_linked = True
    db.commit()

    def import_history(session, conversation_id):
        if session.scalar(select(ChatMessage.id).where(
            ChatMessage.external_id == "crm:employee-message-1"
        )):
            return
        session.add(ChatMessage(
            conversation_id=conversation_id,
            role="employee",
            sender_name="Asha",
            content="I can help with that property.",
            external_id="crm:employee-message-1",
            created_at=datetime(2026, 12, 23, 9, 0),
        ))
        session.flush()

    monkeypatch.setattr(main, "_import_employee_history", import_history)

    result = poll_customer_chat_messages(
        authorization=f"Bearer {session_token}",
        after_id="crm:employee-message-0",
        limit=100,
        db=db,
    )

    assert result == {
        "success": True,
        "data": {
            "data": [{
                "id": "crm:employee-message-1",
                "external_id": "crm:employee-message-1",
                "role": "employee",
                "sender_name": "Asha",
                "content": "I can help with that property.",
                "occurred_at": "2026-12-23T09:00:00Z",
            }],
            "meta": {
                "has_more": False,
                "next_after_id": "crm:employee-message-1",
            },
        },
    }


def test_customer_message_proxy_rejects_missing_or_malformed_bearer_token(monkeypatch):
    monkeypatch.setattr(
        crm_integration,
        "_request",
        lambda *args, **kwargs: pytest.fail("CRM must not be called for malformed sessions."),
    )

    with pytest.raises(HTTPException) as error:
        poll_customer_chat_messages(authorization="Bearer short", after_id=None, limit=100)

    assert error.value.status_code == 401


def test_linked_conversation_fails_closed_when_crm_control_is_unavailable(db, monkeypatch):
    monkeypatch.setenv("CRM_API_URL", "https://crm.example.com")
    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", TEST_CRM_TOKEN)
    conversation = db.get(Conversation, "integration-conversation")
    conversation.crm_linked = True
    conversation.ai_control_mode = "ai"
    db.commit()

    def fail_request(*args, **kwargs):
        raise crm_integration.CRMRequestError("CRM could not be reached.")

    monkeypatch.setattr(crm_integration, "_request", fail_request)

    assert crm_integration.get_crm_control(db, conversation.id) == "human"
