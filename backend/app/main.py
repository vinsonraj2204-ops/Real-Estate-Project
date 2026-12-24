import logging
import logging
import os
import hmac
import hashlib
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from typing import Annotated, Any, Literal
from urllib.parse import quote
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import String, create_engine, func, inspect, or_, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.pool import StaticPool
from google.genai.errors import APIError

from .agent import (
    generate_response,
    haven_demo_listings_enabled,
    sanitize_enquiry_requirements,
    search_inventory,
)
from .crm_integration import (
    CUSTOMER_SESSION_TOKEN_PATTERN,
    CRMRequestError,
    cancel_crm_site_visit,
    check_crm_public_booking_availability,
    crm_integration_configured,
    create_crm_public_booking,
    get_crm_booking_human_chat_status,
    get_crm_conversation_state,
    get_crm_telegram_bot_username,
    import_crm_employee_messages,
    queue_conversation_sync,
    reschedule_crm_site_visit,
    request_crm_booking_human_chat,
    request_crm_conversation_handoff,
    search_crm_properties,
    list_crm_site_visits,
    sync_crm_conversation_now,
    start_crm_outbox_worker,
)
from .database import Base, SessionLocal, engine, get_db
from .models import ChatMessage, Conversation, Enquiry, Property
from .sales_flow import build_handoff_summary
from .universal_chat import COLLECT_NAME, advance_universal_chat

# Compatibility name used by the existing web-chat integration tests and callers.
advance_sales_conversation = advance_universal_chat
from .seed import seed_properties

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    _upgrade_existing_schema(engine)
    with SessionLocal() as db:
        seed_properties(db)
    stop_outbox_worker = start_crm_outbox_worker()
    try:
        yield
    finally:
        stop_outbox_worker.set()


def _upgrade_existing_schema(database_engine: Engine) -> None:
    with database_engine.begin() as connection:
        property_columns = {
            column["name"] for column in inspect(connection).get_columns("properties")
        }
        if "created_at" not in property_columns:
            connection.execute(text("ALTER TABLE properties ADD COLUMN created_at DATETIME"))
            connection.execute(text("UPDATE properties SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL"))
        additive_property_columns = {
            "city": "VARCHAR(80) NOT NULL DEFAULT 'Chennai'",
            "full_address": "TEXT NOT NULL DEFAULT ''",
            "contact_name": "VARCHAR(100) NOT NULL DEFAULT ''",
            "contact_phone": "VARCHAR(40) NOT NULL DEFAULT ''",
            "contact_email": "VARCHAR(254) NOT NULL DEFAULT ''",
        }
        for column_name, column_definition in additive_property_columns.items():
            if column_name not in property_columns:
                connection.execute(text(
                    f"ALTER TABLE properties ADD COLUMN {column_name} {column_definition}"
                ))
        conversation_columns = {
            column["name"] for column in inspect(connection).get_columns("conversations")
        }
        additive_columns = {
            "ai_control_mode": "VARCHAR(20) NOT NULL DEFAULT 'ai'",
            "ai_control_version": "INTEGER NOT NULL DEFAULT 1",
            "crm_linked": "BOOLEAN NOT NULL DEFAULT FALSE",
            "channel": "VARCHAR(20) NOT NULL DEFAULT 'live_chat'",
            "external_id": "VARCHAR(200)",
            "customer_session_token_hash": "VARCHAR(64)",
        }
        for column_name, column_definition in additive_columns.items():
            if column_name not in conversation_columns:
                connection.execute(text(
                    f"ALTER TABLE conversations ADD COLUMN {column_name} {column_definition}"
                ))
        if inspect(connection).has_table("chat_messages"):
            message_columns = {
                column["name"] for column in inspect(connection).get_columns("chat_messages")
            }
            additive_message_columns = {
                "channel": "VARCHAR(20) NOT NULL DEFAULT 'web'",
                "sender_name": "VARCHAR(100)",
                "external_id": "VARCHAR(200)",
                "properties": "JSON",
                "actions": "JSON",
                "show_site_visit_action": "BOOLEAN NOT NULL DEFAULT FALSE",
                "telegram_reply_markup": "JSON",
            }
            for column_name, column_definition in additive_message_columns.items():
                if column_name not in message_columns:
                    connection.execute(text(
                        f"ALTER TABLE chat_messages ADD COLUMN {column_name} {column_definition}"
                    ))
            connection.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS chat_messages_external_id_uq "
                "ON chat_messages (external_id)"
            ))
            connection.execute(text(
                "UPDATE chat_messages SET channel = 'legacy' WHERE channel IN ('whatsapp', 'sms')"
            ))
        if inspect(connection).has_table("sms_inbound_events"):
            connection.execute(text("DROP TABLE sms_inbound_events"))
        for table_name, obsolete_columns in {
            "conversations": (
                "sms_consent",
                "consent_captured_at",
                "consent_source",
                "consent_notice_version",
            ),
            "chat_messages": ("provider_message_id", "delivery_status"),
        }.items():
            if not inspect(connection).has_table(table_name):
                continue
            columns = {column["name"] for column in inspect(connection).get_columns(table_name)}
            for column_name in obsolete_columns:
                if column_name in columns:
                    connection.execute(text(
                        f"ALTER TABLE {table_name} DROP COLUMN {column_name}"
                    ))
app = FastAPI(title="Haven Real Estate Enquiry Agent", version="1.0.0", lifespan=lifespan)


def cors_origins_for_environment(node_env: str | None, configured: str) -> list[str]:
    development_origins = (
        []
        if (node_env or "").strip().casefold() == "production"
        else ["http://localhost:5173", "http://localhost:5174"]
    )
    configured_origins = [origin.strip() for origin in configured.split(",") if origin.strip()]
    return list(dict.fromkeys([*development_origins, *configured_origins]))


origins = cors_origins_for_environment(
    os.getenv("NODE_ENV"),
    os.getenv("CORS_ORIGINS", ""),
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["Authorization", "Content-Type", "X-Admin-Key"],
)

LEAD_STATUSES = {"New", "Contacted", "Qualified", "Site Visit Scheduled", "Converted", "Lost"}


class ChatRequest(BaseModel):
    conversation_id: str | None = None
    message_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,120}$")
    message: str = Field(min_length=1, max_length=4000)
    selected_property_ref: str | None = Field(default=None, min_length=1, max_length=200)
    customer_session_token: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{43}$")
    customer_timezone: str = Field(default="Asia/Kolkata", min_length=1, max_length=80)
    greeting_shown: bool = False

    @field_validator("customer_timezone")
    @classmethod
    def valid_customer_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("A valid IANA timezone is required.") from error
        return value


class ChatHumanHandoffRequest(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=36)
    question: str = Field(default="Customer requested to speak with a property team employee.", min_length=1, max_length=4000)


class ChannelInboundRequest(BaseModel):
    external_id: str = Field(min_length=1, max_length=254)
    external_update_id: str = Field(min_length=1, max_length=200)
    message_id: str = Field(min_length=1, max_length=200)
    message: str = Field(min_length=1, max_length=4000)
    callback_data: str | None = Field(default=None, max_length=64)
    customer_name: str | None = Field(default=None, max_length=160)
    customer_email: str | None = Field(default=None, max_length=254)
    customer_phone: str | None = Field(default=None, max_length=24)

class IsolatedTelegramTestMessage(BaseModel):
    role: Literal["customer", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class IsolatedTelegramTestRequest(BaseModel):
    session_id: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    messages: list[IsolatedTelegramTestMessage] = Field(min_length=1, max_length=40)


class BookingTranscriptMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class BookingDraftAnswers(BaseModel):
    name: str = Field(default="", max_length=160)
    phone: str = Field(default="", max_length=24)
    email: str = Field(default="", max_length=254)
    date: str = Field(default="", max_length=40)
    time: str = Field(default="", max_length=40)
    meeting_location: str = Field(default="", max_length=1000)


class BookingPropertySnapshot(BaseModel):
    property_id: str = Field(min_length=1, max_length=100)
    property_name: str = Field(min_length=1, max_length=180)
    location: str = Field(min_length=1, max_length=500)
    price: float = Field(ge=0)
    property_type: str = Field(min_length=1, max_length=80)
    image_url: str | None = Field(default=None, max_length=1000)
    property_source: Literal["LOCAL_AI", "CRM"]
    original_source_property_id: str = Field(min_length=1, max_length=100)


class ChatBookingDraft(BaseModel):
    status: Literal["collecting", "summary", "editing", "confirming"]
    step: Literal["name", "phone", "email", "date", "time", "meeting_location", "summary"]
    property: BookingPropertySnapshot
    answers: BookingDraftAnswers
    availability_status: Literal["Verified Available", "Not Yet Verified"]
    transcript: list[BookingTranscriptMessage] = Field(default_factory=list, max_length=100)


class ChatBookingDraftRequest(BaseModel):
    draft: ChatBookingDraft | None


class ChatBookingCreateRequest(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=36)
    organization_id: str = Field(default="", max_length=100)
    property_id: str | None = Field(default=None, min_length=1, max_length=100)
    property_source: Literal["LOCAL_AI", "CRM"] = "CRM"
    original_source_property_id: str | None = Field(default=None, min_length=1, max_length=100)
    property_snapshot: BookingPropertySnapshot | None = None
    customer_name: str = Field(min_length=2, max_length=160)
    customer_email: str = Field(default="", max_length=254)
    phone: str = Field(min_length=10, max_length=18)
    meeting_location: str = Field(default="At the property location", min_length=2, max_length=1000)
    customer_requirements: str = Field(default="", max_length=1000)
    availability_status: Literal["Verified Available", "Not Yet Verified"] = "Not Yet Verified"
    starts_at: str = Field(min_length=1, max_length=40)
    timezone: str = Field(min_length=1, max_length=100)
    transcript: list[BookingTranscriptMessage] = Field(default_factory=list, max_length=100)


def _chat_customer_context(enquiry: Enquiry) -> dict[str, str | None]:
    requirements = enquiry.requirements or {}
    return {
        "name": enquiry.customer_name or requirements.get("customer_name"),
        "phone": enquiry.phone or requirements.get("phone"),
        "email": enquiry.email or requirements.get("email"),
        "selected_property_id": requirements.get("selected_property_id"),
        "selected_property_ref": requirements.get("selected_property_ref"),
    }


def _is_my_bookings_request(text: str) -> bool:
    return bool(re.search(
        r"\bmy\s+(?:bookings?|site visits?)\b|"
        r"\b(?:show|view|list|check|get)\s+(?:me\s+)?(?:my\s+)?(?:bookings?|site visits?)\b",
        text,
        re.IGNORECASE,
    ))


def _format_chat_bookings(visits: list[dict[str, Any]]) -> str:
    if not visits:
        return "I couldn't find any site visits linked to this chat."
    lines = ["Your site visits linked to this chat:"]
    for visit in visits[:10]:
        date_label, time_label = _telegram_visit_display_parts(
            visit.get("starts_at"),
            visit.get("timezone"),
        )
        lines.extend([
            "",
            f"Booking: {visit.get('reference') or visit.get('id') or 'Reference not provided'}",
            f"Property: {visit.get('property_name') or 'Property not listed'}",
            f"Date and time: {date_label}, {time_label}",
            f"Status: {visit.get('status') or 'Status not provided'}",
        ])
    return "\n".join(lines)


def _set_sales_communication_state(flow: dict[str, Any], state: str) -> None:
    history = flow.get("communication_state_history")
    if not isinstance(history, list):
        history = []
    if not history or history[-1] != state:
        history.append(state)
    flow["communication_state"] = state
    flow["communication_state_history"] = history[-12:]


def _web_chat_external_id(message_id: str | None, kind: str) -> str | None:
    return f"web:{message_id}:{kind}" if message_id else None


def _serialize_chat_message(message: ChatMessage) -> dict[str, Any]:
    return {
        "id": message.id,
        "conversation_id": message.conversation_id,
        "external_id": message.external_id,
        "sequence": message.id,
        "role": "assistant" if message.role == "model" else message.role,
        "content": message.content,
        "timestamp": message.created_at,
        "properties": message.properties or [],
        "actions": message.actions or [],
        "show_site_visit_action": bool(message.show_site_visit_action),
    }


def _serialize_chat_turn(
    opening_messages: list[ChatMessage],
    user_message: ChatMessage,
    assistant_messages: list[ChatMessage],
) -> list[dict[str, Any]]:
    return [
        _serialize_chat_message(message)
        for message in [*opening_messages, user_message, *assistant_messages]
    ]


def _booking_transcript_external_id(conversation_id: str, index: int) -> str:
    return f"booking:{conversation_id}:transcript:{index}"


class ChatBookingHumanRequest(BaseModel):
    reference: str = Field(pattern=r"^SCX-[A-F0-9]{20}$")
    booking_token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")
    question: str = Field(default="Customer requested a property specialist to follow up.", min_length=2, max_length=1000)


class StatusUpdate(BaseModel):
    status: str


class PropertyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    property_type: str
    location: str
    city: str
    full_address: str
    price: int
    transaction_type: str
    bhk: int | None
    square_feet: int
    bedrooms: int
    bathrooms: int
    amenities: list[str]
    parking: str
    furnishing: str
    availability: str
    possession_date: str
    description: str
    image_url: str
    contact_name: str
    contact_phone: str
    contact_email: str
    is_demo: bool
    created_at: datetime | None


def _admin_access(x_admin_key: str | None = Header(default=None)) -> None:
    expected = os.getenv("ADMIN_API_KEY")
    if not expected or not x_admin_key or x_admin_key != expected:
        raise HTTPException(status_code=401, detail="A valid admin key is required.")


def _integration_access(authorization: str | None) -> None:
    expected = os.getenv("CRM_INTEGRATION_TOKEN", "").strip()
    scheme, separator, token = (authorization or "").partition(" ")
    if (
        len(expected) < 32
        or scheme.lower() != "bearer"
        or not separator
        or not hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))
    ):
        raise HTTPException(status_code=401, detail="A valid server integration token is required.")


def _import_employee_history(db: Session, conversation_id: str) -> None:
    try:
        import_crm_employee_messages(db, conversation_id)
    except CRMRequestError as error:
        conversation = db.get(Conversation, conversation_id)
        if conversation and conversation.channel == "telegram":
            logger.warning("Telegram CRM employee conversation history could not be refreshed.")
        else:
            logger.warning("CRM employee conversation history could not be refreshed for %s.", conversation_id)
        raise HTTPException(status_code=503, detail="Team conversation history is temporarily unavailable.") from error


TELEGRAM_TIMEZONE = "Asia/Kolkata"
TELEGRAM_LEAD_LOOKUP_TTL = timedelta(minutes=10)
TELEGRAM_LEAD_LOCKOUT = timedelta(minutes=15)
TELEGRAM_LEAD_MAX_ATTEMPTS = 3


def _set_telegram_flow(enquiry: Enquiry, flow: dict[str, Any] | None) -> None:
    requirements = dict(enquiry.requirements or {})
    if flow is None:
        requirements.pop("telegram_flow", None)
    else:
        requirements["telegram_flow"] = flow
    enquiry.requirements = requirements


def _set_telegram_lead_lookup(enquiry: Enquiry, lookup: dict[str, Any] | None) -> None:
    requirements = dict(enquiry.requirements or {})
    if lookup is None:
        requirements.pop("telegram_lead_lookup", None)
    else:
        requirements["telegram_lead_lookup"] = lookup
    enquiry.requirements = requirements


def _telegram_stored_inbound_message(enquiry: Enquiry, message: str) -> str:
    normalized = message.strip()
    parts = normalized.split(maxsplit=1)
    if parts and parts[0].split("@", 1)[0].casefold() == "/leads":
        return "/leads [customer name omitted]" if len(parts) > 1 else normalized
    lookup = (enquiry.requirements or {}).get("telegram_lead_lookup")
    if isinstance(lookup, dict):
        return {
            "name": "[CRM lead name lookup]",
            "select": "[CRM lead selection]",
            "verify": "[CRM lead verification input]",
        }.get(lookup.get("step"), normalized)
    return normalized


def _telegram_expiry_timestamp() -> str:
    return (datetime.now(timezone.utc) + TELEGRAM_LEAD_LOOKUP_TTL).isoformat()


def _telegram_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return timestamp.replace(tzinfo=timezone.utc) if timestamp.tzinfo is None else timestamp


def _telegram_lead_verification_locked(enquiry: Enquiry) -> bool:
    security = (enquiry.requirements or {}).get("telegram_lead_security")
    locked_until = _telegram_timestamp(security.get("locked_until")) if isinstance(security, dict) else None
    return locked_until is not None and locked_until > datetime.now(timezone.utc)


def _telegram_start_lead_verification(db: Session, enquiry: Enquiry, lead: Enquiry) -> str:
    phone_digits = re.sub(r"\D", "", lead.phone or "")
    if len(phone_digits) < 4:
        _set_telegram_lead_lookup(enquiry, None)
        db.commit()
        return "This CRM lead has no registered mobile number on file, so identity cannot be verified here. Please contact the property team."
    _set_telegram_lead_lookup(enquiry, {
        "step": "verify",
        "lead_id": lead.id,
        "failed_attempts": 0,
        "expires_at": _telegram_expiry_timestamp(),
    })
    db.commit()
    return "Please enter the last 4 digits of the customer's registered mobile number to verify their identity."


def _telegram_search_leads(
    db: Session,
    conversation: Conversation,
    enquiry: Enquiry,
    name: str,
) -> tuple[str, bool]:
    normalized_name = " ".join(name.split())
    if len(normalized_name) < 2:
        _set_telegram_lead_lookup(enquiry, None)
        db.commit()
        return ("Enter at least 2 characters from the CRM lead's name.", False)
    escaped_name = normalized_name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    matches = db.scalars(
        select(Enquiry)
        .join(Conversation, Enquiry.conversation_id == Conversation.id)
        .where(
            Conversation.id != conversation.id,
            Conversation.channel.notin_(("telegram", "telegram_test")),
            Enquiry.customer_name.is_not(None),
            Enquiry.customer_name.ilike(f"%{escaped_name}%", escape="\\"),
        )
        .order_by(func.lower(Enquiry.customer_name), Enquiry.created_at.desc(), Enquiry.id)
        .limit(11)
    ).all()
    if not matches:
        _set_telegram_lead_lookup(enquiry, None)
        db.commit()
        return ("No CRM lead matched that name. Check the spelling and try /leads <name> again.", False)
    if len(matches) > 10:
        _set_telegram_lead_lookup(enquiry, None)
        db.commit()
        return ("Several CRM leads matched. Please search with a longer part of the customer's name.", False)
    if len(matches) == 1:
        return (_telegram_start_lead_verification(db, enquiry, matches[0]), False)

    labels = []
    for index, lead in enumerate(matches, 1):
        status = lead.lead_status or "Not recorded"
        created = lead.created_at.strftime("%d %b %Y") if lead.created_at else "Date not recorded"
        labels.append(f"{index}. {lead.customer_name} · Status: {status} · Added: {created}")
    _set_telegram_lead_lookup(enquiry, {
        "step": "select",
        "lead_ids": [lead.id for lead in matches],
        "selection_attempts": 0,
        "expires_at": _telegram_expiry_timestamp(),
    })
    db.commit()
    return (
        "I found multiple CRM leads. Select the matching record by number:\n\n"
        + "\n".join(labels)
        + "\n\nNo phone, property, or booking details are shown until verification.",
        False,
    )


def _telegram_verified_lead_details(
    db: Session,
    enquiry: Enquiry,
    lead_id: Any,
) -> tuple[str, bool]:
    lead = db.get(Enquiry, lead_id) if isinstance(lead_id, int) else None
    lead_conversation = db.get(Conversation, lead.conversation_id) if lead else None
    if (
        lead is None
        or not lead.customer_name
        or lead_conversation is None
        or lead_conversation.channel in {"telegram", "telegram_test"}
    ):
        _set_telegram_lead_lookup(enquiry, None)
        db.commit()
        return ("That CRM lead is no longer available. Start again with /leads.", False)
    try:
        visits = list_crm_site_visits(lead_conversation.id)
    except CRMRequestError:
        logger.warning("Telegram verified lead site-visit lookup failed.")
        _set_telegram_lead_lookup(enquiry, {
            "step": "verified",
            "lead_id": lead.id,
            "expires_at": _telegram_expiry_timestamp(),
        })
        db.commit()
        return ("Verification succeeded, but CRM site-visit details are temporarily unavailable. Ask me to retry.", False)

    lines = [
        f"Customer Name: {lead.customer_name}",
        "",
        "Verification: Successful",
    ]
    valid_visits = [visit for visit in visits if isinstance(visit, dict)]
    if not valid_visits:
        lines.extend([
            "",
            "Associated Property: No property linked in CRM",
            "Booking Status: No site visit recorded",
            "Booking Date: Not available",
        ])
    else:
        for index, visit in enumerate(valid_visits[:10], 1):
            lines.extend([
                "",
                f"Site Visit {index}:",
                f"Associated Property: {visit.get('property_name') or 'Not listed by CRM'}",
                f"Location: {visit.get('property_location') or visit.get('property_address') or 'Not listed by CRM'}",
                f"Booking Status: {visit.get('status') or 'Not provided by CRM'}",
                f"Booking Date: {_telegram_visit_display_time(visit.get('starts_at'))}",
            ])
    _set_telegram_lead_lookup(enquiry, None)
    requirements = dict(enquiry.requirements or {})
    requirements.pop("telegram_lead_security", None)
    enquiry.requirements = requirements
    db.commit()
    return ("\n".join(lines), False)


def _handle_telegram_lead_lookup(
    db: Session,
    conversation: Conversation,
    enquiry: Enquiry,
    text: str,
    command: str,
) -> tuple[str, bool] | None:
    requirements = dict(enquiry.requirements or {})
    lookup = requirements.get("telegram_lead_lookup")

    if command == "/cancel" and isinstance(lookup, dict):
        _set_telegram_lead_lookup(enquiry, None)
        db.commit()
        return ("The CRM lead lookup was cancelled.", False)

    if command == "/leads":
        if _telegram_lead_verification_locked(enquiry):
            return ("Too many verification attempts. Please wait 15 minutes before starting another CRM lead lookup.", False)
        parts = text.split(maxsplit=1)
        name = parts[1].strip() if len(parts) > 1 else ""
        if not name and isinstance(lookup, dict) and lookup.get("step") == "verified":
            if _telegram_timestamp(lookup.get("expires_at")) and _telegram_timestamp(lookup.get("expires_at")) > datetime.now(timezone.utc):
                return _telegram_verified_lead_details(db, enquiry, lookup.get("lead_id"))
            _set_telegram_lead_lookup(enquiry, None)
            db.commit()
            return ("That verified lookup expired. Start again with /leads.", False)
        if not name:
            _set_telegram_lead_lookup(enquiry, {
                "step": "name",
                "expires_at": _telegram_expiry_timestamp(),
            })
            db.commit()
            return ("Enter the customer's CRM Lead Name to search.", False)
        return _telegram_search_leads(db, conversation, enquiry, name)

    if not isinstance(lookup, dict):
        return None
    expires_at = _telegram_timestamp(lookup.get("expires_at"))
    if expires_at is None or expires_at <= datetime.now(timezone.utc):
        _set_telegram_lead_lookup(enquiry, None)
        db.commit()
        return ("That CRM lead lookup expired. Start again with /leads.", False)
    if command or text.startswith("__telegram_callback__:"):
        _set_telegram_lead_lookup(enquiry, None)
        db.commit()
        return None
    if _telegram_lead_verification_locked(enquiry):
        _set_telegram_lead_lookup(enquiry, None)
        db.commit()
        return ("Too many verification attempts. Please wait 15 minutes before starting another CRM lead lookup.", False)

    step = lookup.get("step")
    if step == "name":
        return _telegram_search_leads(db, conversation, enquiry, text)
    if step == "select":
        lead_ids = lookup.get("lead_ids")
        if not isinstance(lead_ids, list) or not re.fullmatch(r"[0-9]+", text):
            selection_attempts = int(lookup.get("selection_attempts", 0)) + 1
            if selection_attempts >= TELEGRAM_LEAD_MAX_ATTEMPTS:
                _set_telegram_lead_lookup(enquiry, None)
                db.commit()
                return ("The lead selection expired after too many invalid choices. Start again with /leads.", False)
            lookup["selection_attempts"] = selection_attempts
            _set_telegram_lead_lookup(enquiry, lookup)
            db.commit()
            return ("Enter one of the listed numbers to select a CRM lead.", False)
        selected_index = int(text) - 1
        if not 0 <= selected_index < len(lead_ids):
            lookup["selection_attempts"] = int(lookup.get("selection_attempts", 0)) + 1
            if lookup["selection_attempts"] >= TELEGRAM_LEAD_MAX_ATTEMPTS:
                _set_telegram_lead_lookup(enquiry, None)
                db.commit()
                return ("The lead selection expired after too many invalid choices. Start again with /leads.", False)
            _set_telegram_lead_lookup(enquiry, lookup)
            db.commit()
            return ("Enter one of the listed numbers to select a CRM lead.", False)
        lead = db.get(Enquiry, lead_ids[selected_index]) if isinstance(lead_ids[selected_index], int) else None
        if lead is None:
            _set_telegram_lead_lookup(enquiry, None)
            db.commit()
            return ("That CRM lead is no longer available. Start again with /leads.", False)
        return (_telegram_start_lead_verification(db, enquiry, lead), False)
    if step == "verify":
        lead = db.get(Enquiry, lookup.get("lead_id")) if isinstance(lookup.get("lead_id"), int) else None
        registered_digits = re.sub(r"\D", "", lead.phone or "") if lead else ""
        if len(registered_digits) < 4:
            _set_telegram_lead_lookup(enquiry, None)
            db.commit()
            return ("This CRM lead has no registered mobile number on file, so identity cannot be verified here. Please contact the property team.", False)
        entered_digits = text
        if not re.fullmatch(r"[0-9]{4}", entered_digits) or not hmac.compare_digest(registered_digits[-4:], entered_digits):
            security = dict(requirements.get("telegram_lead_security") or {})
            try:
                failed_attempts = int(security.get("failed_attempts", 0)) + 1
            except (TypeError, ValueError):
                failed_attempts = 1
            if failed_attempts >= TELEGRAM_LEAD_MAX_ATTEMPTS:
                security = {
                    "failed_attempts": 0,
                    "locked_until": (datetime.now(timezone.utc) + TELEGRAM_LEAD_LOCKOUT).isoformat(),
                }
                requirements["telegram_lead_security"] = security
                enquiry.requirements = requirements
                _set_telegram_lead_lookup(enquiry, None)
                db.commit()
                return ("Verification failed. Too many attempts; try again in 15 minutes.", False)
            security["failed_attempts"] = failed_attempts
            requirements["telegram_lead_security"] = security
            enquiry.requirements = requirements
            _set_telegram_lead_lookup(enquiry, lookup)
            db.commit()
            if not re.fullmatch(r"[0-9]{4}", entered_digits):
                return ("Enter exactly 4 digits. Verification failed; try again.", False)
            return (f"Verification failed. {TELEGRAM_LEAD_MAX_ATTEMPTS - failed_attempts} attempts remain.", False)
        requirements.pop("telegram_lead_security", None)
        enquiry.requirements = requirements
        _set_telegram_lead_lookup(enquiry, {
            "step": "verified",
            "lead_id": lead.id,
            "expires_at": _telegram_expiry_timestamp(),
        })
        db.commit()
        return _telegram_verified_lead_details(db, enquiry, lead.id)
    if step == "verified":
        return ("Verification succeeded, but CRM details are temporarily unavailable. Ask me to retry.", False)
    _set_telegram_lead_lookup(enquiry, None)
    db.commit()
    return None


def _telegram_filters(message: str) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    bhk = re.search(r"\b(\d+)\s*bhk\b", message, re.IGNORECASE)
    if bhk:
        filters["bhk"] = int(bhk.group(1))
    property_type = re.search(r"\b(apartments?|flats?|villas?|plots?|houses?|commercial)\b", message, re.IGNORECASE)
    if property_type:
        value = property_type.group(1).casefold()
        filters["property_type"] = (
            "Apartment" if value.startswith(("apartment", "flat"))
            else "Villa" if value.startswith("villa")
            else "Plot" if value.startswith("plot")
            else "Independent House" if value.startswith("house")
            else "Commercial"
        )
    budget = re.search(
        r"(?:under|below|budget(?:\s+of)?|up\s+to)?\s*([\d,.]+)\s*(crore|cr|lakhs?|lacs?|k)\b",
        message,
        re.IGNORECASE,
    )
    if budget:
        amount = float(budget.group(1).replace(",", ""))
        unit = budget.group(2).casefold()
        filters["max_budget"] = amount * (10_000_000 if unit in {"crore", "cr"} else 1_000 if unit == "k" else 100_000)
    location = re.search(r"\b(?:in|at|around|near)\s+(.+)", message, re.IGNORECASE)
    if location:
        value = re.split(r"\b(?:under|below|budget|up\s+to|max)\b", location.group(1), maxsplit=1, flags=re.IGNORECASE)[0]
        value = re.sub(r"\b\d+\s*bhk\b", "", value, flags=re.IGNORECASE).strip(" ,.-")
    else:
        value = message
        value = re.sub(r"\b\d+\s*bhk\b", "", value, flags=re.IGNORECASE)
        if budget:
            value = value.replace(budget.group(0), "")
        value = re.sub(
            r"\b(show|find|search|properties?|homes?|apartments?|available|please|all|any|anything|whatever|something|looking|for|under|below|budget)\b",
            " ",
            value,
            flags=re.IGNORECASE,
        ).strip(" ,.-")
    if value:
        filters["location"] = value
    return filters


def _valid_telegram_properties(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    properties = []
    seen_ids = set()
    ordered_items = sorted(items, key=lambda item: 0 if item.get("source") == "crm" else 1)
    for item in ordered_items:
        source = item.get("source")
        property_id = str(item.get("property_id") or item.get("id") or "")
        if (
            source not in {"crm", "haven_demo"}
            or not property_id
            or str(item.get("availability") or "").casefold() != "available"
            or property_id.casefold() in seen_ids
        ):
            continue
        seen_ids.add(property_id.casefold())
        properties.append({**item, "id": property_id, "property_id": property_id})
    return properties


def _telegram_inventory(
    db: Session,
    message: str,
    additional_filters: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], str | None]:
    filters = _telegram_filters(message)
    filters.update({
        key: value
        for key, value in (additional_filters or {}).items()
        if value is not None and value != ""
    })
    logger.info("Telegram inventory sources queried sources=crm,haven_demo filter_fields=%s", sorted(filters))
    inventory = search_inventory(db, filters)
    properties = _valid_telegram_properties(inventory["properties"])
    if not properties and filters.get("location") and not filters.get("bhk") and not filters.get("max_budget"):
        all_inventory = search_inventory(db, {})
        if all_inventory["properties"]:
            query = message.casefold()
            properties = [
                item for item in _valid_telegram_properties(all_inventory["properties"])
                if (
                    query in str(item.get("name") or "").casefold()
                    or query in str(item.get("property_id") or "").casefold()
                    or query in str(item.get("property_code") or "").casefold()
                )
            ]
    warning = None
    if inventory["crm_status"] != "connected":
        warning = "Property listings are temporarily unavailable."
        logger.warning(
            "Telegram CRM inventory unavailable; Haven demo results remain eligible status=%s",
            inventory["crm_status"],
        )
    logger.info(
        "Telegram inventory query completed crm_status=%s retrieved=%d valid=%d",
        inventory["crm_status"],
        inventory.get("crm_total", len(properties)),
        len(properties),
    )
    return properties[:100], warning if not properties else None


def _telegram_browse_inventory(db: Session, message: str) -> tuple[list[dict[str, Any]], str | None]:
    return _telegram_inventory(db, message)


def _telegram_property_images(properties: list[dict[str, Any]], limit: int = 5) -> list[dict[str, str]]:
    images = []
    for item in properties[:limit]:
        url = item.get("image_url")
        if isinstance(url, str) and url.startswith("https://"):
            name = item.get("name") or item.get("property_name") or "Property"
            source = "Illustrative sample" if item.get("demo_data") else "Available property"
            location = ", ".join(filter(None, (item.get("location"), item.get("city"))))
            try:
                price = f"₹{float(item.get('price')):,.0f}"
            except (TypeError, ValueError):
                price = "Price not listed"
            bedrooms = item.get("bhk") or item.get("bedrooms")
            property_type = item.get("property_type") or "Type not listed"
            property_id = item.get("property_code") or item.get("property_id") or "Not listed"
            images.append({
                "url": url,
                "caption": (
                    f"{name}\n{location or 'Location not listed'}\n{price} · "
                    f"{bedrooms or 'BHK not listed'} BHK · {property_type}\n"
                    f"ID: {property_id} · {source}"
                ),
            })
    return images


def _telegram_property_list(
    properties: list[dict[str, Any]],
    offset: int = 0,
    *,
    text_only: bool = False,
) -> str:
    lines = ["Available properties:"]
    page = properties[offset:offset + 5]
    logger.info(
        "Telegram properties serialized source=crm count=%d page=%d",
        len(page),
        offset // 5 + 1,
    )
    for index, item in enumerate(page, offset + 1):
        location = ", ".join(filter(None, (item.get("location"), item.get("city")))) or "Not listed"
        try:
            price = f"₹{float(item.get('price')):,.0f}"
        except (TypeError, ValueError):
            price = "Not listed"
        beds = item.get("bhk") or item.get("bedrooms")
        property_id = item.get("property_code") or item.get("property_id") or "Not listed"
        property_type = item.get("property_type") or "Not listed"
        source = "Illustrative sample" if item.get("source") == "haven_demo" else "Available property"
        area = item.get("square_feet")
        status = item.get("availability") or "Not listed"
        description = re.sub(r"\s+", " ", str(item.get("description") or "")).strip()
        lines.extend([
            "",
            f"{index}. {item.get('name') or 'Property'}",
            f"Property ID: {property_id}",
            f"Location: {location}",
            f"Price: {price}",
            f"BHK: {beds or 'Not listed'} · Type: {property_type}",
            f"Source: {source}",
            f"Area: {f'{area} sq ft' if area else 'Not listed'} · Availability: {status}",
            f"Description: {description[:180] or 'No description provided.'}",
        ])
    lines.extend(["", f"Page {offset // 5 + 1} of {max(1, (len(properties) + 4) // 5)}."])
    lines.append(
        "Reply with a property name or ID for details."
        if text_only
        else "Use View Details for more information or Book Site Visit to request a visit."
    )
    return "\n".join(lines)


def _telegram_property_keyboard(properties: list[dict[str, Any]], offset: int = 0) -> dict[str, Any] | None:
    buttons = []
    for item in properties[offset:offset + 5]:
        property_id = str(item.get("property_id") or item.get("id") or "")
        if not property_id or len(property_id.encode("utf-8")) > 52:
            continue
        is_demo = item.get("source") == "haven_demo" or item.get("demo_data") is True
        buttons.append([{
            "text": "View Details",
            "callback_data": f"{'viewdemo' if is_demo else 'viewcrm'}:{property_id}",
        }, {
            "text": "Book Site Visit",
            "callback_data": f"bookprop:{property_id}",
        }])
    navigation = []
    if offset > 0:
        navigation.append({"text": "Previous", "callback_data": f"propertypage:{offset - 5}"})
    if offset + 5 < len(properties):
        navigation.append({"text": "Next", "callback_data": f"propertypage:{offset + 5}"})
    if navigation:
        buttons.append(navigation)
    logger.info(
        "Telegram property keyboard prepared source=crm properties=%d offset=%d",
        len(buttons) - bool(navigation),
        offset,
    )
    return {"inline_keyboard": buttons} if buttons else None


def _telegram_property_options(properties: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "property_id": str(item["property_id"]),
            "property_code": item.get("property_code"),
            "id": str(item["property_id"]),
            "name": item.get("name") or "Property",
            "location": ", ".join(filter(None, (item.get("location"), item.get("city")))),
            "city": item.get("city") or "",
            "price": item.get("price"),
            "bhk": item.get("bhk") or item.get("bedrooms"),
            "property_type": item.get("property_type"),
            "square_feet": item.get("square_feet"),
            "description": str(item.get("description") or "")[:180],
            "availability": item.get("availability"),
            "image_url": item.get("image_url"),
            "source": item.get("source") or "crm",
            "demo_data": item.get("source") == "haven_demo" or item.get("demo_data") is True,
        }
        for item in properties
        if item.get("property_id")
    ]


def _telegram_property_detail_text(item: dict[str, Any]) -> str:
    property_id = item.get("property_code") or item.get("property_id") or "Not listed"
    location = ", ".join(filter(None, (item.get("location"), item.get("city")))) or "Not listed"
    price = f"₹{float(item['price']):,.0f}" if item.get("price") is not None else "Not listed"
    area = f"{item['square_feet']} sq ft" if item.get("square_feet") else "Not listed"
    description = re.sub(r"\s+", " ", str(item.get("description") or "")).strip()
    logger.info("Telegram property details serialized source=crm")
    return "\n".join([
        str(item.get("name") or "Property"),
        f"Property ID: {property_id}",
        f"Location: {location}",
        f"Price: {price}",
        f"BHK: {item.get('bhk') or item.get('bedrooms') or 'Not listed'}",
        f"Property type: {item.get('property_type') or 'Not listed'}",
        f"Area: {area}",
        f"Availability: {item.get('availability') or 'Not listed'}",
        f"Description: {description[:2500] or 'No description provided.'}",
    ])


def _telegram_find_property(reference: str) -> tuple[dict[str, Any] | None, str | None]:
    fields = ("property_code", "property_id") if re.fullmatch(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
        reference,
        re.IGNORECASE,
    ) else ("property_code",)
    for field in fields:
        try:
            result = search_crm_properties({field: reference})
        except RuntimeError as error:
            logger.warning("Telegram property detail query failed source=crm.")
            return None, "Live CRM property details are temporarily unavailable."
        if result is None:
            return None, "Live CRM property inventory is not configured."
        properties = result.get("properties", [])
        item = next((
            candidate for candidate in properties
            if (
                field == "property_id"
                and str(candidate.get("property_id") or candidate.get("id") or "").casefold() == reference.casefold()
            )
            or (
                field == "property_code"
                and str(candidate.get("property_code") or "").casefold() == reference.casefold()
            )
        ), None)
        if item:
            return item, None
    return None, None


def _telegram_save_property_flow(db: Session, enquiry: Enquiry, properties: list[dict[str, Any]]) -> None:
    _set_telegram_flow(enquiry, {
        "type": "property_search",
        "options": _telegram_property_options(properties),
        "page": 0,
    })
    db.commit()


def _telegram_booking_is_upcoming(visit: dict[str, Any]) -> bool:
    if visit.get("status") in {"Cancelled", "Completed"}:
        return False
    try:
        starts_at = datetime.fromisoformat(str(visit["starts_at"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return False
    if starts_at.tzinfo is None:
        starts_at = starts_at.replace(tzinfo=timezone.utc)
    return starts_at > datetime.now(timezone.utc)


def _telegram_verification_name(value: Any) -> str:
    return " ".join(str(value or "").split()).casefold()


def _telegram_registered_phone_suffix(value: Any) -> str | None:
    digits = re.sub(r"\D", "", str(value or ""))
    if digits.startswith("0091") and len(digits) == 14:
        digits = digits[4:]
    elif digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    if len(digits) != 10:
        return None
    return digits[-4:]


def _telegram_customer_record_key(visit: dict[str, Any]) -> str:
    customer_id = str(visit.get("customer_id") or "").strip()
    if customer_id:
        return f"customer:{customer_id}"
    lead_id = str(visit.get("lead_id") or "").strip()
    if lead_id:
        return f"lead:{lead_id}"
    return (
        f"details:{_telegram_verification_name(visit.get('customer_name'))}:"
        f"{_telegram_registered_phone_suffix(visit.get('phone')) or ''}"
    )


def _telegram_booking_verification_attempts(enquiry: Enquiry) -> int:
    requirements = dict(enquiry.requirements or {})
    state = requirements.get("telegram_booking_verification")
    now = datetime.now(timezone.utc)
    if not isinstance(state, dict):
        state = {}
    try:
        window_started_at = datetime.fromisoformat(str(state.get("window_started_at", "")))
    except ValueError:
        window_started_at = datetime.min.replace(tzinfo=timezone.utc)
    if window_started_at.tzinfo is None:
        window_started_at = window_started_at.replace(tzinfo=timezone.utc)
    if now - window_started_at >= timedelta(minutes=15):
        state = {"attempts": 0, "window_started_at": now.isoformat()}
    attempts = state.get("attempts", 0)
    if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 0:
        state = {"attempts": 0, "window_started_at": now.isoformat()}
    requirements["telegram_booking_verification"] = state
    enquiry.requirements = requirements
    return state["attempts"]


def _telegram_record_booking_verification_failure(enquiry: Enquiry) -> int:
    attempts = _telegram_booking_verification_attempts(enquiry) + 1
    requirements = dict(enquiry.requirements or {})
    state = dict(requirements["telegram_booking_verification"])
    state["attempts"] = attempts
    requirements["telegram_booking_verification"] = state
    enquiry.requirements = requirements
    return attempts


def _telegram_clear_booking_verification_attempts(enquiry: Enquiry) -> None:
    requirements = dict(enquiry.requirements or {})
    requirements.pop("telegram_booking_verification", None)
    enquiry.requirements = requirements


def _telegram_booking_list(
    db: Session,
    conversation: Conversation,
    enquiry: Enquiry,
    heading: str,
    flow_type: str = "cancel_booking",
    include_history: bool = False,
    verified_visits: list[dict[str, Any]] | None = None,
) -> tuple[str, bool] | tuple[str, bool, dict[str, Any] | None]:
    if verified_visits is None:
        try:
            visits = list_crm_site_visits(conversation.id)
        except CRMRequestError:
            logger.warning("Telegram site-visit lookup failed.")
            return ("I could not load your CRM site visits right now. Please try again later.", False)
    else:
        visits = verified_visits
    selected_visits = visits if include_history else [
        visit for visit in visits if _telegram_booking_is_upcoming(visit)
    ]
    if not selected_visits:
        _set_telegram_flow(enquiry, None)
        db.commit()
        if include_history:
            return (
                "No bookings were found under the CRM account linked to this Telegram conversation. "
                "Please contact our team for assistance.",
                False,
            )
        return ("You have no upcoming site visits in the CRM.", False)
    lines = [heading]
    buttons = []
    options = []
    for visit in selected_visits[:10]:
        reference = visit.get("reference") or "Not provided by CRM"
        options.append({
            "id": str(visit.get("id") or ""),
            "reference": str(reference),
            "property_name": visit.get("property_name") or "your property",
        })
        property_location = ", ".join(
            part for part in (
                visit.get("property_address"),
                visit.get("property_location"),
                visit.get("property_city"),
            )
            if part
        ) or "Not provided by CRM"
        visit_date, visit_time = _telegram_visit_display_parts(
            visit.get("starts_at"),
            visit.get("timezone"),
        )
        lines.extend([
            "",
            f"Customer Name: {visit.get('customer_name') or 'Not provided by CRM'}",
            f"Booking ID: {reference}",
            f"Property: {visit.get('property_name') or 'Not provided by CRM'}",
            f"Property ID: {visit.get('property_reference') or 'Not provided by CRM'}",
            f"Property Type: {visit.get('property_type') or 'Not provided by CRM'}",
            f"Property Location: {property_location}",
            f"Site Visit Date: {visit_date}",
            f"Site Visit Time: {visit_time}",
            f"Booking Status: {visit.get('status') or 'Not provided by CRM'}",
        ])
        if visit.get("assigned_to_name"):
            lines.append(f"Assigned relationship manager: {visit['assigned_to_name']}")
            lines.append(
                f"Employee designation: {visit.get('assigned_to_designation') or 'Not recorded in CRM'}"
            )
            if visit.get("assigned_to_contact_authorized") is True and visit.get("assigned_to_email"):
                lines.append(f"Employee contact: {visit['assigned_to_email']}")
        elif visit.get("assigned_to"):
            lines.append("Assigned relationship manager: Name not recorded in CRM")
        else:
            lines.append("Your employee has not been assigned yet.")
        if visit.get("customer_location"):
            lines.append(f"Site Visit Location: {visit['customer_location']}")

        if _telegram_booking_is_upcoming(visit):
            action = "Reschedule" if flow_type == "reschedule_visit" else "Cancel"
            callback = "reschedulevisit" if flow_type == "reschedule_visit" else "cancelvisit"
            button_reference = visit.get("reference") or "Booking"
            buttons.append([{
                "text": f"{action} {str(button_reference)[:30]}",
                "callback_data": f"{callback}:{visit['id']}",
            }])
    if flow_type in {"cancel_booking", "reschedule_visit"}:
        lines.extend(["", "Reply with a Booking ID to choose a visit."])
    _set_telegram_flow(
        enquiry,
        {"type": flow_type, "step": "select", "options": options} if buttons else None,
    )
    db.commit()
    reply_markup = {"inline_keyboard": buttons} if buttons else None
    return ("\n".join(lines), False, reply_markup)


def _telegram_visit_history(
    conversation: Conversation,
    enquiry: Enquiry,
) -> tuple[str, bool]:
    try:
        visits = list_crm_site_visits(conversation.id)
    except CRMRequestError:
        logger.warning("Telegram site-visit history lookup failed.")
        return ("I could not load your CRM site visits right now. Please try again later.", False)
    upcoming = [visit for visit in visits if _telegram_booking_is_upcoming(visit)]
    previous = [visit for visit in visits if visit not in upcoming]
    if not upcoming and not previous:
        return ("There are no site visits linked to this Telegram conversation.", False)
    lines = ["Your CRM site-visit history:"]
    for heading, items in (("Upcoming", upcoming), ("Previous", previous)):
        if not items:
            continue
        lines.extend(["", f"{heading}:"])
        for visit in items[:10]:
            reference = visit.get("reference") or visit.get("id")
            lines.append(
                f"{reference} · {visit.get('property_name') or 'Property'}"
                f" · {_telegram_visit_display_time(visit.get('starts_at'))}"
                f" · {visit.get('status') or 'Pending Assignment'}"
            )
    return ("\n".join(lines), False)


def _telegram_visit_display_time(value: Any) -> str:
    try:
        starts_at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if starts_at.tzinfo is None:
            starts_at = starts_at.replace(tzinfo=timezone.utc)
        return starts_at.astimezone(ZoneInfo(TELEGRAM_TIMEZONE)).strftime("%d %B %Y, %I:%M %p IST")
    except (TypeError, ValueError):
        return "Date and time unavailable"


def _telegram_visit_display_parts(
    value: Any,
    timezone_name: Any = None,
) -> tuple[str, str]:
    try:
        starts_at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if starts_at.tzinfo is None:
            starts_at = starts_at.replace(tzinfo=timezone.utc)
        try:
            visit_timezone = ZoneInfo(str(timezone_name or TELEGRAM_TIMEZONE))
        except (TypeError, ValueError, KeyError):
            visit_timezone = ZoneInfo(TELEGRAM_TIMEZONE)
        localized = starts_at.astimezone(visit_timezone)
        return localized.strftime("%d %B %Y"), localized.strftime("%I:%M %p")
    except (TypeError, ValueError):
        return "Date and time unavailable", "Date and time unavailable"


def _telegram_visit_date(value: str) -> date | None:
    today = datetime.now(ZoneInfo(TELEGRAM_TIMEZONE)).date()
    if value.strip().casefold() == "tomorrow":
        return today + timedelta(days=1)
    for pattern in ("%Y-%m-%d", "%d/%m/%Y", "%d %B %Y", "%d %b %Y"):
        try:
            return datetime.strptime(value.strip(), pattern).date()
        except ValueError:
            pass
    for pattern in ("%d %B", "%d %b"):
        try:
            parsed = datetime.strptime(value.strip(), pattern)
            candidate = date(today.year, parsed.month, parsed.day)
            return candidate if candidate >= today else date(today.year + 1, parsed.month, parsed.day)
        except ValueError:
            pass
    return None


def _telegram_visit_time(value: str) -> time | None:
    normalized = value.strip().upper().replace(".", "")
    for pattern in ("%I:%M %p", "%I %p", "%H:%M", "%H"):
        try:
            return datetime.strptime(normalized, pattern).time()
        except ValueError:
            pass
    return None


def _handle_telegram_flow(
    db: Session,
    conversation: Conversation,
    enquiry: Enquiry,
    message: str,
) -> tuple[str, bool] | tuple[str, bool, dict[str, Any] | None] | None:
    text = message.strip()
    raw_command = text.split(maxsplit=1)[0].split("@", 1)[0].casefold() if text.startswith("/") else ""
    command = raw_command
    if raw_command and raw_command != "/start":
        text = re.sub(r"^/[A-Za-z0-9_]+(?:@[A-Za-z0-9_]{5,32})?\s*", "", text).strip()
    requirements = dict(enquiry.requirements or {})
    flow = requirements.get("telegram_flow")
    callback = text.removeprefix("__telegram_callback__:") if text.startswith("__telegram_callback__:") else ""
    lead_lookup_reply = _handle_telegram_lead_lookup(db, conversation, enquiry, text, command)
    if lead_lookup_reply is not None:
        return lead_lookup_reply
    requirements = dict(enquiry.requirements or {})
    flow = requirements.get("telegram_flow")

    known_customer_commands = {
        "/start", "/help", "/properties", "/property", "/search", "/location", "/budget",
        "/book", "/booking", "/agent", "/status",
        "/bookings", "/mybookings", "/visit", "/visits", "/myvisits",
        "/reschedule", "/human", "/cancel", "/leads", "/followup",
        "/myprofile", "/link", "/unlink",
    }
    known_employee_commands = {
        "/employee", "/myconversations", "/myconversation", "/takeover",
        "/returnai", "/mytasks", "/mytask", "/followups",
    }
    if command and command not in known_customer_commands | known_employee_commands:
        return (
            "Please send your request as a normal message.",
            False,
        )
    if command == "/help":
        return (
            "I can help you find properties and request a site visit.\n\n"
            "/properties — browse available CRM properties\n"
            "/property <ID or code> — show live CRM property details or search\n"
            "/search — search properties using a location, budget, or BHK\n"
            "/location — set or update your preferred location\n"
            "/budget <amount> — save and apply a maximum budget filter\n"
            "/book — request a site visit\n"
            "/bookings — view permitted booking information\n"
            "/visit — view your next upcoming site visit\n"
            "/myvisits — view upcoming and previous site visits\n"
            "/reschedule — change an upcoming site-visit time\n"
            "/human — ask the property team to take over\n"
            "/agent — ask for human assistance (alias)\n"
            "/status — show your current conversation and booking status\n"
            "/cancel — cancel a flow or choose a site visit to cancel\n"
            "/leads <name> — search CRM leads and verify the selected customer\n"
            "/followup — request a sales follow-up\n"
            "/myprofile — view your linked CRM profile\n"
            "/link — get secure account-link instructions\n"
            "/unlink — disconnect your linked account\n"
            "\n"
            "CRM employee commands require a secure employee account link:\n"
            "/employee — show authorized employee commands\n"
            "/myconversations — show assigned conversations (/myconversation alias)\n"
            "/takeover <conversation-id> — take over a conversation\n"
            "/returnai <conversation-id> — return a conversation to AI\n"
            "/mytasks — show assigned tasks (/mytask alias)\n"
            "/followups — view authorized employee follow-ups\n"
            "/visits — view visits permitted for your role\n"
            "/help — show these instructions\n\n"
            "You can also ask naturally, for example: “2 BHK in Porur under 50 lakhs.”",
            False,
        )
    if command == "/search":
        search_text = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        if not search_text:
            _set_telegram_flow(enquiry, {"type": "property_search"})
            db.commit()
            return ("What location, BHK, or budget should I search?", False)
        properties, error = _telegram_browse_inventory(db, search_text)
        if error and not properties:
            return (f"{error} Please try again later.", False)
        if not properties:
            return ("The live CRM inventory query returned zero available listings matching those criteria. Try another location, BHK, or budget.", False)
        _telegram_save_property_flow(db, enquiry, properties)
        prompt = _telegram_property_list(properties)
        if error:
            prompt = f"{error}\n\n{prompt}"
        return (prompt, False, _telegram_property_keyboard(properties), _telegram_property_images(properties))
    if command == "/location":
        location = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        if not location:
            return ("Which area do you prefer? For example, Porur.", False)
        requirements = dict(enquiry.requirements or {})
        requirements["location"] = location[:200]
        enquiry.requirements = requirements
        db.commit()
        return (f"Preferred location updated to {location}. What maximum budget would you like to set?", False)
    if command == "/budget":
        budget_text = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        if not budget_text:
            return ("What maximum budget would you like to set?", False)
        normalized = budget_text.casefold().replace(",", "").replace("₹", "").replace("rs.", "")
        match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(crore|cr|crores|lakh|lakhs)?", normalized)
        if match is None:
            return ("Please provide a budget such as 2 crore or 200 lakhs.", False)
        amount = float(match.group(1))
        unit = match.group(2) or ""
        if unit.startswith("c"):
            amount *= 10_000_000
        elif unit.startswith("l"):
            amount *= 100_000
        requirements = dict(enquiry.requirements or {})
        requirements["budget"] = amount
        enquiry.requirements = requirements
        db.commit()
        properties, error = _telegram_inventory(db, "all", {
            "location": requirements.get("preferred_location") or requirements.get("location"),
            "bhk": requirements.get("bhk"),
            "property_type": requirements.get("property_type"),
            "max_budget": amount,
        })
        if error:
            return (f"Maximum budget saved as ₹{amount:,.0f}, but live CRM inventory could not be queried: {error}", False)
        if not properties:
            return (f"Maximum budget saved as ₹{amount:,.0f}. The live CRM inventory query returned zero available listings within that budget.", False)
        _telegram_save_property_flow(db, enquiry, properties)
        prompt = f"Maximum budget saved as ₹{amount:,.0f}.\n\n{_telegram_property_list(properties)}"
        return (prompt, False, _telegram_property_keyboard(properties), _telegram_property_images(properties))
    if command == "/status":
        control = get_crm_conversation_state(db, conversation.id)
        mode = "AI assistant" if control["mode"] == "ai" else "Human employee"
        flow = (enquiry.requirements or {}).get("telegram_flow")
        flow_status = "No active booking or search flow" if not isinstance(flow, dict) else f"Active flow: {flow.get('type', 'property')}"
        return (f"Conversation mode: {mode}\n{flow_status}", False)
    if command == "/cancel":
        if isinstance(flow, dict) and flow.get("type") == "my_bookings_verification":
            _set_telegram_flow(enquiry, None)
            db.commit()
            return ("Booking verification was cancelled. No booking details were displayed.", False)
        if isinstance(flow, dict) and flow.get("type") == "property_search":
            _set_telegram_flow(enquiry, None)
            db.commit()
            return ("Your property search was stopped. No booking was created.", False)
        if isinstance(flow, dict) and flow.get("type") == "reschedule_visit":
            _set_telegram_flow(enquiry, None)
            db.commit()
            return ("Rescheduling stopped. Your site visit has not been changed.", False)
        if isinstance(flow, dict) and flow.get("type") == "cancel_booking" and flow.get("step") == "confirm":
            _set_telegram_flow(enquiry, None)
            db.commit()
            return ("Booking cancellation stopped. Your site visit has not been changed.", False)
        if isinstance(flow, dict) and flow.get("type") == "cancel_booking":
            return _telegram_booking_list(db, conversation, enquiry, "Select an upcoming site visit to cancel.")
        if isinstance(flow, dict) and flow.get("type") == "booking":
            _set_telegram_flow(enquiry, None)
            db.commit()
            return ("Your current booking flow was cancelled. No additional booking was created.", False)
        return _telegram_booking_list(db, conversation, enquiry, "Select an upcoming site visit to cancel.")
    if command == "/property":
        query = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) > 1 else ""
        if not query:
            _set_telegram_flow(enquiry, {"type": "property_search"})
            db.commit()
            return ("Send a property ID or code for details, or tell me a location and filters to search.", False)
        if len(query.split()) == 1:
            property_item, error = _telegram_find_property(query)
            if error:
                return (f"{error} Please try again later.", False)
            if property_item:
                return (
                    _telegram_property_detail_text(property_item),
                    False,
                    None,
                    _telegram_property_images([property_item]),
                )
        properties, error = _telegram_browse_inventory(db, query)
        if error and not properties:
            return (f"{error} Please try again later.", False)
        if not properties:
            return ("No live CRM property matched that ID, code, or search criteria. Tell me an area to browse available listings.", False)
        _telegram_save_property_flow(db, enquiry, properties)
        return (
            _telegram_property_list(properties),
            False,
            _telegram_property_keyboard(properties),
            _telegram_property_images(properties),
        )
    if command in {"/properties", "/book", "/booking"}:
        if command == "/properties":
            properties, error = _telegram_browse_inventory(db, "all")
        else:
            properties, error = _telegram_inventory(db, "all")
        if error and not properties:
            return (f"{error} Please try again later.", False)
        if not properties:
            return ("The live CRM inventory query returned zero available listings.", False)
        options = _telegram_property_options(properties)
        if command == "/properties":
            _telegram_save_property_flow(db, enquiry, properties)
            prompt = _telegram_property_list(properties)
            if error:
                prompt = f"{error}\n\n{prompt}"
            return (prompt, False, _telegram_property_keyboard(properties), _telegram_property_images(properties))
        _set_telegram_flow(enquiry, {"type": "booking", "step": "select", "options": options, "page": 0})
        db.commit()
        prompt = "Choose a property to book a site visit for:\n\n" + _telegram_property_list(properties)
        return (
            prompt,
            False,
            _telegram_property_keyboard(properties),
            _telegram_property_images(properties),
        )
    if not command and re.search(
        r"\b(?:check|show|view|look up)\b.{0,30}\b(?:my )?(?:booking|site visit)\b|"
        r"\b(?:booking|site visit)\s+(?:status|details)\b",
        text,
        re.IGNORECASE,
    ):
        if _telegram_booking_verification_attempts(enquiry) >= 3:
            _set_telegram_flow(enquiry, None)
            db.commit()
            return (
                "Too many booking verification attempts. Please wait 15 minutes before trying again.",
                False,
            )
        _set_telegram_flow(enquiry, {
            "type": "my_bookings_verification",
            "step": "name",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        })
        db.commit()
        return ("Please enter your registered full name to verify your booking.", False)
    if not command and isinstance(flow, dict) and flow.get("type") == "my_bookings_verification":
        if text.casefold() in {"cancel", "stop", "never mind"}:
            _set_telegram_flow(enquiry, None)
            db.commit()
            return ("Booking verification was cancelled. No booking details were displayed.", False)
        try:
            expires_at = datetime.fromisoformat(str(flow.get("expires_at", "")))
        except ValueError:
            expires_at = datetime.min.replace(tzinfo=timezone.utc)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if expires_at <= datetime.now(timezone.utc):
            _set_telegram_flow(enquiry, None)
            db.commit()
            return ("Booking verification expired. Ask me to check your booking again.", False)

        if flow.get("step") == "name":
            normalized_name = _telegram_verification_name(text)
            if not normalized_name or len(normalized_name) > 200:
                return ("Please enter the registered full name.", False)
            flow["customer_name"] = normalized_name
            flow["step"] = "digits"
            _set_telegram_flow(enquiry, flow)
            db.commit()
            return ("Please enter the last 4 digits of your registered mobile number.", False)

        if not re.fullmatch(r"[0-9]{4}", text):
            return ("Please enter exactly 4 numeric digits.", False)
        try:
            visits = list_crm_site_visits(conversation.id)
        except CRMRequestError:
            logger.warning("Telegram booking verification lookup failed.")
            return ("I could not verify your CRM details right now. Please try again later.", False)
        if not visits:
            _set_telegram_flow(enquiry, None)
            db.commit()
            return (
                "No bookings were found under the CRM account linked to this Telegram conversation. "
                "Please contact our team for assistance.",
                False,
            )
        matches = [
            visit for visit in visits
            if _telegram_verification_name(visit.get("customer_name")) == flow.get("customer_name")
            and _telegram_registered_phone_suffix(visit.get("phone")) == text
        ]
        if not matches:
            attempts = _telegram_record_booking_verification_failure(enquiry)
            if attempts >= 3:
                _set_telegram_flow(enquiry, None)
                db.commit()
                return (
                    "We could not verify those details. For your privacy, please contact our team.",
                    False,
                )
            flow.update({"step": "name"})
            flow.pop("customer_name", None)
            _set_telegram_flow(enquiry, flow)
            db.commit()
            return (            "Those details did not match the same customer record. Please enter your registered full name again.", False)

        matching_keys = {_telegram_customer_record_key(visit) for visit in matches}
        if len(matching_keys) != 1:
            _set_telegram_flow(enquiry, None)
            db.commit()
            return (
                "More than one CRM account matches those details. Please contact our property team before viewing bookings.",
                False,
            )
        customer_key = next(iter(matching_keys))
        customer_visits = [
            visit for visit in visits
            if _telegram_customer_record_key(visit) == customer_key
        ]
        _telegram_clear_booking_verification_attempts(enquiry)
        return _telegram_booking_list(
            db,
            conversation,
            enquiry,
            "Your verified bookings from the live CRM:",
            include_history=True,
            verified_visits=customer_visits,
        )
    if command in {"/visits", "/myvisits"}:
        return _telegram_visit_history(conversation, enquiry)
    if command == "/visit":
        try:
            visits = list_crm_site_visits(conversation.id)
        except CRMRequestError:
            logger.warning("Telegram next-visit lookup failed.")
            return ("I could not load your next site visit right now. Please try again later.", False)
        upcoming = [visit for visit in visits if _telegram_booking_is_upcoming(visit)]
        if not upcoming:
            return ("There is no upcoming site visit linked to this Telegram account.", False)
        visit = upcoming[0]
        return (
            "\n".join([
                "Your next upcoming site visit:",
                f"Property: {visit.get('property_name') or 'Property'}",
                f"Location: {visit.get('property_location') or visit.get('property_address') or 'Not listed'}",
                f"Date and time: {_telegram_visit_display_time(visit.get('starts_at'))}",
                f"Status: {visit.get('status') or 'Pending Confirmation'}",
                f"Assigned employee: {visit.get('assigned_to_name') or 'Employee assignment pending'}",
            ]),
            False,
        )
    if command == "/reschedule":
        return _telegram_booking_list(
            db,
            conversation,
            enquiry,
            "Select an upcoming site visit to reschedule:",
            flow_type="reschedule_visit",
        )
    if not command and re.search(r"\b(?:cancel|call off)\b.{0,35}\b(?:visit|booking|appointment)\b", text, re.IGNORECASE):
        return _telegram_booking_list(db, conversation, enquiry, "Select an upcoming site visit to cancel.")
    if not command and re.search(
        r"\b(?:who is (?:coming|assigned|showing)|who will (?:show|meet)|assigned employee)\b",
        text,
        re.IGNORECASE,
    ):
        return _telegram_booking_list(
            db,
            conversation,
            enquiry,
            "Here are your upcoming visits and their assigned team members:",
        )
    if not command and re.search(
        r"\b(?:reschedule|move|change)\b.{0,30}\b(?:visit|booking|time|date)\b|"
        r"\bchange\s+my\s+(?:site\s+)?visit\s+time\b",
        text,
        re.IGNORECASE,
    ):
        return _telegram_booking_list(
            db,
            conversation,
            enquiry,
            "Select an upcoming site visit to reschedule:",
            flow_type="reschedule_visit",
        )
    if command == "/start":
        if isinstance(flow, dict) and flow.get("type") == "my_bookings_verification":
            _set_telegram_flow(enquiry, None)
            db.commit()
        requirements = dict(enquiry.requirements or {})
        universal_flow = dict(requirements.get("universal_chat") or {})
        universal_flow["state"] = COLLECT_NAME
        requirements["universal_chat"] = universal_flow
        enquiry.requirements = requirements
        db.commit()
        return (
            "Hi! Welcome to HAVEN. How can I help you today?\n\n"
            "May I know your name, please?",
            False,
        )
    if command in {"/human", "/agent"} or re.search(
        r"\b(?:human|real person|representative|live agent|customer support|"
        r"talk to someone|speak to someone|talk to a person|speak to a person|"
        r"talk to an agent|speak to an agent|connect me with (?:a )?(?:person|agent|team))\b",
        text,
        re.IGNORECASE,
    ):
        try:
            control = request_crm_conversation_handoff(db, conversation.id, text)
        except CRMRequestError:
            logger.warning("Telegram customer handoff request failed.")
            return ("I could not connect you to the property team just now. Please try again shortly.", False)
        return ("A team member has been notified and will reply here soon. Please wait.", False)
    if callback.startswith("propertypage:"):
        try:
            offset = int(callback.removeprefix("propertypage:"))
        except ValueError:
            return ("That property page is invalid. Ask me to show the properties again.", False)
        options = flow.get("options", []) if isinstance(flow, dict) else []
        if (
            not isinstance(flow, dict)
            or flow.get("type") not in {"booking", "property_search"}
            or offset < 0
            or offset % 5 != 0
            or offset >= len(options)
        ):
            return ("That property page expired. Ask me to show the properties again.", False)
        flow["page"] = offset
        _set_telegram_flow(enquiry, flow)
        db.commit()
        return (
            _telegram_property_list(options, offset),
            False,
            _telegram_property_keyboard(options, offset),
            _telegram_property_images(options[offset:offset + 5]),
        )

    if callback.startswith("viewcrm:"):
        property_id = callback.removeprefix("viewcrm:").strip()
        property_item, error = _telegram_find_property(property_id)
        if error:
            return (f"{error} Please try again later.", False)
        if property_item is None:
            return ("That live CRM property is no longer available. Ask me to refresh the listings.", False)
        return (
            _telegram_property_detail_text(property_item),
            False,
            None,
            _telegram_property_images([property_item]),
        )

    if callback.startswith("viewdemo:"):
        property_id = callback.removeprefix("viewdemo:").strip()
        property_item = db.get(Property, property_id)
        if property_item is None or not property_item.is_demo:
            return ("That demo property could not be found.", False)
        details = [
            f"{property_item.name}",
            f"Source: Haven demo property",
            f"Location: {property_item.location}",
            f"Property type: {property_item.property_type}",
            f"BHK: {property_item.bhk or 'Not listed'}",
            f"Price: ₹{float(property_item.price):,.0f}",
            f"Built-up area: {property_item.square_feet or 'Not listed'} sq ft",
            f"Bedrooms: {property_item.bedrooms}",
            f"Bathrooms: {property_item.bathrooms}",
            f"Amenities: {', '.join(property_item.amenities or []) or 'Not listed'}",
            f"Availability: {property_item.availability}",
            property_item.description,
        ]
        images = _telegram_property_images([{"property_id": property_id, "name": property_item.name, "location": property_item.location, "city": property_item.city, "image_url": property_item.image_url, "demo_data": True}])
        return ("\n".join(details), False, None, images)

    if callback.startswith("bookprop:"):
        property_id = callback.removeprefix("bookprop:").strip()
        options = flow.get("options", []) if isinstance(flow, dict) else []
        selected = next((item for item in options if item.get("id") == property_id), None)
        if not selected:
            properties, error = _telegram_inventory(db, "all")
            if error:
                return (f"{error} Please try again later.", False)
            selected_property = next(
                (item for item in properties if str(item.get("property_id")) == property_id),
                None,
            )
            if selected_property:
                selected = {
                    "id": property_id,
                    "name": selected_property.get("name") or "Property",
                    "location": ", ".join(filter(None, (
                        selected_property.get("location"), selected_property.get("city"),
                    ))),
                    "source": selected_property.get("source") or "crm",
                }
        if not selected:
            return ("That property is no longer available. Tell me which available property you'd like instead.", False)
        _set_telegram_flow(enquiry, {
            "type": "booking",
            "step": "name",
            "property_id": selected["id"],
            "property_name": selected["name"],
            "property_location": selected["location"],
            "property_source": selected.get("source") or "crm",
        })
        db.commit()
        return ("What full name should I use for the site-visit request?", False)
    if callback.startswith("cancelvisit:"):
        visit_id = callback.removeprefix("cancelvisit:").strip()
        try:
            bookings = list_crm_site_visits(conversation.id)
        except CRMRequestError:
            logger.warning("Telegram site-visit lookup failed.")
            return ("I could not load your CRM site visits right now. Please try again.", False)
        selected_visit = next(
            (visit for visit in bookings if str(visit.get("id")) == visit_id
             and visit.get("status") not in {"Cancelled", "Completed"}
             and _telegram_booking_is_upcoming(visit)),
            None,
        )
        if selected_visit is None:
            return ("That upcoming site visit could not be found. Ask me to check your bookings again.", False)
        _set_telegram_flow(enquiry, {"type": "cancel_booking", "step": "confirm", "booking_id": visit_id})
        db.commit()
        reference = selected_visit.get("reference") or visit_id
        return (
            f"Cancel site visit {reference} for {selected_visit.get('property_name') or 'your property'}?",
            False,
            {"inline_keyboard": [[
                {"text": "Confirm cancellation", "callback_data": f"confirmcancel:{visit_id}"},
                {"text": "Keep booking", "callback_data": "abortcancel"},
            ]]},
        )
    if callback.startswith("reschedulevisit:"):
        visit_id = callback.removeprefix("reschedulevisit:").strip()
        try:
            bookings = list_crm_site_visits(conversation.id)
        except CRMRequestError:
            logger.warning("Telegram site-visit lookup failed.")
            return ("I could not load your CRM site visits right now. Please try again.", False)
        selected_visit = next(
            (visit for visit in bookings if str(visit.get("id")) == visit_id
             and visit.get("status") not in {"Cancelled", "Completed"}
             and _telegram_booking_is_upcoming(visit)),
            None,
        )
        if selected_visit is None:
            return ("That upcoming site visit could not be found. Ask me to check your bookings again.", False)
        _set_telegram_flow(enquiry, {
            "type": "reschedule_visit",
            "step": "date",
            "booking_id": visit_id,
            "property_name": selected_visit.get("property_name") or "your property",
        })
        db.commit()
        return ("What new date would you prefer? For example, tomorrow or 25 June.", False)
    if callback.startswith("confirmreschedule:"):
        visit_id = callback.removeprefix("confirmreschedule:").strip()
        if (
            not isinstance(flow, dict)
            or flow.get("type") != "reschedule_visit"
            or flow.get("step") != "confirm"
            or flow.get("booking_id") != visit_id
        ):
            return ("This rescheduling request expired. Ask me to reschedule the visit again.", False)
        starts_at = datetime.combine(
            date.fromisoformat(flow["visit_date"]),
            time.fromisoformat(flow["visit_time"]),
            tzinfo=ZoneInfo(TELEGRAM_TIMEZONE),
        )
        if starts_at <= datetime.now(ZoneInfo(TELEGRAM_TIMEZONE)):
            _set_telegram_flow(enquiry, {**flow, "step": "date"})
            db.commit()
            return ("That visit time has passed. What new date would you prefer?", False)
        try:
            result = reschedule_crm_site_visit(
                conversation.id,
                visit_id,
                starts_at.isoformat(),
                TELEGRAM_TIMEZONE,
            )
        except CRMRequestError:
            logger.warning("Telegram site-visit rescheduling failed.")
            return ("I could not update that site visit right now. Please try again.", False)
        _set_telegram_flow(enquiry, None)
        db.commit()
        updated = result.get("starts_at") or starts_at.isoformat()
        return (
            f"Your site visit for {flow.get('property_name') or 'the property'} has been rescheduled to "
            f"{_telegram_visit_display_time(updated)}.",
            False,
        )
    if callback == "abortreschedule":
        _set_telegram_flow(enquiry, None)
        db.commit()
        return ("Your original site-visit time is unchanged.", False)
    if callback.startswith("confirmcancel:"):
        visit_id = callback.removeprefix("confirmcancel:").strip()
        if not isinstance(flow, dict) or flow.get("type") != "cancel_booking" or flow.get("booking_id") != visit_id:
            return ("This cancellation request expired. Ask me to cancel a booking again.", False)
        try:
            result = cancel_crm_site_visit(conversation.id, visit_id)
        except CRMRequestError as error:
            logger.warning("Telegram site-visit cancellation failed.")
            return (str(error), False)
        _set_telegram_flow(enquiry, None)
        db.commit()
        return (f"Site visit {result.get('reference') or visit_id} has been cancelled.", False)
    if callback == "abortcancel":
        _set_telegram_flow(enquiry, None)
        db.commit()
        return ("Your site visit remains booked.", False)

    if isinstance(flow, dict) and flow.get("type") == "cancel_booking":
        flow = dict(flow)
        if flow.get("step") == "select":
            options = flow.get("options") or []
            selected = next((
                item for item in options
                if text.casefold() in {
                    str(item.get("id") or "").casefold(),
                    str(item.get("reference") or "").casefold(),
                }
            ), None)
            if selected is None and text.isdigit() and 1 <= int(text) <= len(options):
                selected = options[int(text) - 1]
            if selected is None:
                return ("Reply with one of the Booking IDs listed above.", False)
            flow.update(
                step="confirm",
                booking_id=selected["id"],
                property_name=selected.get("property_name") or "your property",
            )
            _set_telegram_flow(enquiry, flow)
            db.commit()
            return (
                f"Cancel site visit {selected['reference']} for {flow['property_name']}? "
                "Reply yes to cancel or no to keep it.",
                False,
            )
        if text.casefold() in {"no", "stop", "keep", "keep booking"}:
            _set_telegram_flow(enquiry, None)
            db.commit()
            return ("Your site visit remains booked.", False)
        if text.casefold() not in {"yes", "y", "confirm", "cancel"}:
            return ("Reply yes to cancel the site visit or no to keep it.", False)
        try:
            result = cancel_crm_site_visit(conversation.id, flow["booking_id"])
        except CRMRequestError:
            logger.warning("Telegram site-visit cancellation failed.")
            return ("I could not cancel that site visit right now. Please try again.", False)
        _set_telegram_flow(enquiry, None)
        db.commit()
        return (f"Site visit {result.get('reference') or flow['booking_id']} has been cancelled.", False)
    if isinstance(flow, dict) and flow.get("type") == "reschedule_visit":
        flow = dict(flow)
        if flow.get("step") == "select":
            options = flow.get("options") or []
            selected = next((
                item for item in options
                if text.casefold() in {
                    str(item.get("id") or "").casefold(),
                    str(item.get("reference") or "").casefold(),
                }
            ), None)
            if selected is None and text.isdigit() and 1 <= int(text) <= len(options):
                selected = options[int(text) - 1]
            if selected is None:
                return ("Reply with one of the Booking IDs listed above.", False)
            flow.update(
                step="date",
                booking_id=selected["id"],
                property_name=selected.get("property_name") or "your property",
            )
            _set_telegram_flow(enquiry, flow)
            db.commit()
            return ("What new date would you prefer? For example, tomorrow or 25 June.", False)
        if flow.get("step") == "date":
            visit_date = _telegram_visit_date(text)
            if visit_date is None:
                return ("Please send a date such as tomorrow or 25 June.", False)
            flow.update(visit_date=visit_date.isoformat(), step="time")
            _set_telegram_flow(enquiry, flow)
            db.commit()
            return ("What time would you prefer? For example, 11 AM.", False)
        if flow.get("step") == "time":
            visit_time = _telegram_visit_time(text)
            if visit_time is None:
                return ("Please send a time such as 11 AM or 14:30.", False)
            starts_at = datetime.combine(
                date.fromisoformat(flow["visit_date"]),
                visit_time,
                tzinfo=ZoneInfo(TELEGRAM_TIMEZONE),
            )
            if starts_at <= datetime.now(ZoneInfo(TELEGRAM_TIMEZONE)):
                flow["step"] = "date"
                _set_telegram_flow(enquiry, flow)
                db.commit()
                return ("That visit time has passed. What new date would you prefer?", False)
            flow.update(visit_time=visit_time.isoformat(), step="confirm")
            _set_telegram_flow(enquiry, flow)
            db.commit()
            return (
                f"Reschedule the visit for {flow.get('property_name') or 'your property'} to "
                f"{_telegram_visit_display_time(starts_at.isoformat())}?",
                False,
                {"inline_keyboard": [[
                    {"text": "Confirm new time", "callback_data": f"confirmreschedule:{flow['booking_id']}"},
                    {"text": "Keep original time", "callback_data": "abortreschedule"},
                ]]},
            )
        if flow.get("step") == "confirm" and text.casefold() in {"yes", "y", "confirm"}:
            starts_at = datetime.combine(
                date.fromisoformat(flow["visit_date"]),
                time.fromisoformat(flow["visit_time"]),
                tzinfo=ZoneInfo(TELEGRAM_TIMEZONE),
            )
            try:
                result = reschedule_crm_site_visit(
                    conversation.id,
                    flow["booking_id"],
                    starts_at.isoformat(),
                    TELEGRAM_TIMEZONE,
                )
            except CRMRequestError:
                logger.warning("Telegram site-visit rescheduling failed.")
                return ("I could not update that site visit right now. Please try again.", False)
            _set_telegram_flow(enquiry, None)
            db.commit()
            return (
                f"Your site visit has been rescheduled to "
                f"{_telegram_visit_display_time(result.get('starts_at') or starts_at.isoformat())}.",
                False,
            )
        if flow.get("step") == "confirm" and text.casefold() in {"no", "n", "keep"}:
            _set_telegram_flow(enquiry, None)
            db.commit()
            return ("Your original site-visit time is unchanged.", False)
        return ("Reply yes to confirm the new time, or no to keep the original appointment.", False)

    if not isinstance(flow, dict):
        return None
    flow = dict(flow)

    if flow.get("type") == "property_search":
        if flow.get("options"):
            _set_telegram_flow(enquiry, None)
            db.commit()
            return _handle_telegram_flow(db, conversation, enquiry, text)
        _set_telegram_flow(enquiry, None)
        db.commit()
        properties, error = _telegram_browse_inventory(db, text)
        if error and not properties:
            return (f"{error} Please try again later.", False)
        if not properties:
            return ("The live CRM inventory query returned zero available listings matching those criteria. Try another location, BHK, or budget.", False)
        _telegram_save_property_flow(db, enquiry, properties)
        prompt = _telegram_property_list(properties)
        if error:
            prompt = f"{error}\n\n{prompt}"
        return (prompt, False, _telegram_property_keyboard(properties), _telegram_property_images(properties))

    if flow.get("type") != "booking":
        _set_telegram_flow(enquiry, None)
        db.commit()
        return None

    step = flow.get("step")
    if step == "name":
        if not 2 <= len(text) <= 160:
            return ("Please enter your full name (2 to 160 characters).", False)
        requirements = dict(enquiry.requirements or {})
        requirements["customer_name"] = text
        enquiry.requirements = requirements
        enquiry.customer_name = text
        flow.update(customer_name=text, step="phone")
        _set_telegram_flow(enquiry, flow)
        db.commit()
        return ("What phone number should our property team use to contact you?", False)
    if step == "phone":
        phone = re.sub(r"[^\d+]", "", text)
        if not 10 <= len(re.sub(r"\D", "", phone)) <= 15 or len(phone) > 18:
            return ("Please enter a valid phone number with 10 to 15 digits.", False)
        requirements = dict(enquiry.requirements or {})
        requirements["phone"] = phone
        enquiry.requirements = requirements
        enquiry.phone = phone
        flow.update(phone=phone, step="date")
        _set_telegram_flow(enquiry, flow)
        db.commit()
        return ("What date would you prefer? For example, 20 December or 2027-01-20.", False)
    if step == "property":
        properties, error = _telegram_inventory(db, text)
        if error:
            return (f"{error} Please try the property search again later.", False)
        if not properties:
            return ("No matching live CRM properties were found. Try another location, BHK, or budget.", False)
        flow["options"] = [
            {
                "id": str(item["property_id"]),
                "property_code": item.get("property_code"),
                "name": item.get("name") or "Property",
                "location": ", ".join(filter(None, (item.get("location"), item.get("city")))),
                "source": item.get("source") or "crm",
            }
            for item in properties
        ]
        flow["step"] = "select"
        _set_telegram_flow(enquiry, flow)
        db.commit()
        return (
            _telegram_property_list(properties, text_only=True)
            + "\nReply with a property name, property ID, or list number to continue.",
            False,
            None,
            None,
        )
    if step == "select":
        options = flow.get("options", [])
        selected = options[int(text) - 1] if text.isdigit() and 1 <= int(text) <= len(options) else None
        if selected is None:
            matches = [
                item for item in options
                if text.casefold() in {
                    item["id"].casefold(),
                    item["name"].casefold(),
                    str(item.get("property_code") or "").casefold(),
                }
            ]
            selected = matches[0] if len(matches) == 1 else None
        if selected is None:
            _set_telegram_flow(enquiry, None)
            db.commit()
            return None
        flow.update(
            property_id=selected["id"],
            property_name=selected["name"],
            property_location=selected["location"],
            property_source=selected.get("source") or "crm",
            step="name",
        )
        flow.pop("options", None)
        requirements = dict(enquiry.requirements or {})
        customer_name = (
            flow.get("customer_name")
            or enquiry.customer_name
            or requirements.get("customer_name")
        )
        phone = flow.get("phone") or enquiry.phone or requirements.get("phone")
        if customer_name:
            flow["customer_name"] = customer_name
        if phone:
            flow["phone"] = phone
        flow["step"] = "date" if customer_name and phone else "name" if not customer_name else "phone"
        _set_telegram_flow(enquiry, flow)
        db.commit()
        if not customer_name:
            return ("What full name should I use for the site-visit request?", False)
        if not phone:
            return ("What phone number should our property team use to contact you?", False)
        return ("What date would you prefer? For example, 20 December or 2027-01-20.", False)
    if step == "date":
        visit_date = _telegram_visit_date(text)
        if visit_date is None:
            return ("Please enter a visit date such as 20 December or 2027-01-20.", False)
        flow.update(visit_date=visit_date.isoformat(), step="time")
        _set_telegram_flow(enquiry, flow)
        db.commit()
        return ("What time would you prefer? For example, 11:00 AM.", False)
    if step == "time":
        visit_time = _telegram_visit_time(text)
        if visit_time is None:
            return ("Please enter a visit time such as 11:00 AM or 14:30.", False)
        starts_at = datetime.combine(date.fromisoformat(flow["visit_date"]), visit_time, tzinfo=ZoneInfo(TELEGRAM_TIMEZONE))
        if starts_at <= datetime.now(ZoneInfo(TELEGRAM_TIMEZONE)):
            flow["step"] = "date"
            _set_telegram_flow(enquiry, flow)
            db.commit()
            return ("That time has passed. Please choose a future visit date.", False)
        flow.update(visit_time=visit_time.strftime("%H:%M"), step="location")
        _set_telegram_flow(enquiry, flow)
        db.commit()
        return ("Where would you like to meet? Send a location/address, or reply “skip” to meet at the property.", False)
    if step == "location":
        flow.update(
            meeting_location="At the property location" if text.casefold() == "skip" else text[:1000],
            step="confirm",
        )
        _set_telegram_flow(enquiry, flow)
        db.commit()
        return (
            "Please confirm this site-visit request:\n\n"
            f"Property: {flow['property_name']}\nLocation: {flow['property_location'] or 'See listing'}\n"
            f"Date: {flow['visit_date']}\nTime: {flow['visit_time']} ({TELEGRAM_TIMEZONE})\n"
            f"Meeting point: {flow['meeting_location']}\n\nReply yes to submit, or no to stop.",
            False,
        )
    if step == "confirm":
        if text.casefold() not in {"yes", "y", "confirm"}:
            return ("Reply yes to submit this request, or no to stop.", False)
        property_source = flow.get("property_source") or "crm"
        is_haven_demo = property_source in {"haven_demo", "LOCAL_AI"}
        if is_haven_demo:
            local_property = db.get(Property, flow["property_id"])
            if (
                local_property is None
                or not local_property.is_demo
                or local_property.availability.casefold() != "available"
            ):
                flow["step"] = "property"
                _set_telegram_flow(enquiry, flow)
                db.commit()
                return ("That Haven property is no longer available. Please choose another.", False)
            property_result = {"properties": [_property_dict(local_property)]}
        else:
            try:
                property_result = search_crm_properties({"property_id": flow["property_id"]})
            except RuntimeError:
                logger.warning("Telegram booking property verification failed.")
                return ("We couldn't verify this property right now. Your details are saved; please try again shortly.", False)
            if not property_result or not property_result["properties"]:
                flow["step"] = "property"
                _set_telegram_flow(enquiry, flow)
                db.commit()
                return ("That property is no longer available in the CRM. Please choose another.", False)
        starts_at = datetime.combine(
            date.fromisoformat(flow["visit_date"]),
            time.fromisoformat(flow["visit_time"]),
            tzinfo=ZoneInfo(TELEGRAM_TIMEZONE),
        )
        if starts_at <= datetime.now(ZoneInfo(TELEGRAM_TIMEZONE)):
            flow["step"] = "date"
            _set_telegram_flow(enquiry, flow)
            db.commit()
            return ("That visit time has passed. Please choose a new date.", False)
        clean_requirements = dict(enquiry.requirements or {})
        clean_requirements.pop("telegram_flow", None)
        enquiry.requirements = clean_requirements
        db.flush()
        property_item = property_result["properties"][0]
        property_location = ", ".join(filter(None, (property_item.get("location"), property_item.get("city"))))
        booking = ChatBookingCreateRequest(
            conversation_id=conversation.id,
            property_id=None if is_haven_demo else flow["property_id"],
            property_source="LOCAL_AI" if is_haven_demo else "CRM",
            original_source_property_id=flow["property_id"],
            property_snapshot=BookingPropertySnapshot(
                property_id=flow["property_id"],
                property_name=property_item.get("name") or property_item.get("property_name") or flow["property_name"],
                location=property_location or flow.get("property_location") or "Location not listed",
                price=float(property_item.get("price") or 0),
                property_type=property_item.get("property_type") or "Property",
                image_url=property_item.get("image_url") or None,
                property_source="LOCAL_AI" if is_haven_demo else "CRM",
                original_source_property_id=flow["property_id"],
            ),
            customer_name=flow["customer_name"],
            customer_email=enquiry.email or "",
            phone=flow["phone"],
            meeting_location=flow["meeting_location"],
            customer_requirements="Site visit requested through Telegram.",
            starts_at=starts_at.isoformat(),
            timezone=TELEGRAM_TIMEZONE,
        )
        try:
            result = create_chat_site_visit_booking(booking, db)
        except HTTPException as error:
            restored = dict(enquiry.requirements or {})
            restored["telegram_flow"] = flow
            enquiry.requirements = restored
            db.commit()
            return (error.detail if isinstance(error.detail, str) else "The booking could not be submitted.", False)
        requirements = dict(enquiry.requirements or {})
        universal_flow = dict(requirements.get("universal_chat") or {})
        if universal_flow.get("state") == "SITE_VISIT_BOOKING":
            universal_flow["state"] = "COMPLETED"
            requirements["universal_chat"] = universal_flow
            enquiry.requirements = requirements
            db.commit()
        logger.info("Telegram site visit booking submitted.")
        return (result["message"], True)

    _set_telegram_flow(enquiry, None)
    db.commit()
    return ("The site-visit flow expired. Ask me to book a site visit again.", False)


def _advance_telegram_sales_turn(
    db: Session,
    conversation: Conversation,
    enquiry: Enquiry,
    text: str,
) -> tuple[str, bool, dict[str, Any] | None, list[dict[str, str]] | None, str] | None:
    sales_turn = advance_universal_chat(
        db,
        enquiry,
        text,
        TELEGRAM_TIMEZONE,
    )
    if sales_turn is None:
        return None

    reply_control: dict[str, Any] = {}
    if sales_turn.should_sync:
        try:
            if sales_turn.should_handoff:
                reply_control = request_crm_conversation_handoff(
                    db,
                    conversation.id,
                    build_handoff_summary(enquiry),
                )
                if (
                    reply_control.get("mode") != "human"
                    and not reply_control.get("waiting_for_employee")
                ):
                    raise CRMRequestError("No colleague is currently available for live chat.")
            else:
                reply_control = sync_crm_conversation_now(db, conversation.id)
        except CRMRequestError as error:
            logger.warning(
                "HAVEN Telegram CRM sync failed (status=%s reason=%s).",
                error.status if error.status is not None else "unavailable",
                error.reason_code,
            )
            requirements = dict(enquiry.requirements or {})
            if sales_turn.should_handoff:
                requirements["live_chat_status"] = "UNAVAILABLE"
                requirements["live_chat_workflow"] = {
                    "status": "UNAVAILABLE",
                    "conversation_id": conversation.id,
                }
                sales_turn.message = "Live chat isn't available right now. Would you prefer a phone call?"
            else:
                workflow = dict(requirements.get("callback_workflow") or {})
                workflow.update(status="RETRY_REQUIRED", state="submitting_callback")
                requirements["callback_workflow"] = workflow
                callback = dict(requirements.get("callback_enquiry") or {})
                callback.update(status="RETRY_REQUIRED", assignment_status="PENDING")
                requirements["callback_enquiry"] = callback
                requirements["callback_status"] = "RETRY_REQUIRED"
                callback_requests = requirements.get("callback_requests")
                if isinstance(callback_requests, list):
                    requirements["callback_requests"] = [
                        callback
                        if isinstance(item, dict)
                        and item.get("request_id") == callback.get("request_id")
                        else item
                        for item in callback_requests
                    ]
                sales_turn.message = (
                    "I couldn't confirm that the property team received your callback request. "
                    "Your request is still here; please ask me to retry."
                )
                sales_turn.retry_required = True
            enquiry.requirements = requirements
        else:
            requirements = dict(enquiry.requirements or {})
            sales_state = dict(requirements.get("sales_assistant") or {})
            if sales_turn.should_handoff:
                sales_state.update(
                    status="active",
                    step="live_chat",
                    live_chat_status="WAITING",
                    crm_sync_status="saved",
                )
                requirements["live_chat_status"] = "WAITING"
                requirements["live_chat_workflow"] = {
                    "status": "WAITING_FOR_EMPLOYEE",
                    "conversation_id": conversation.id,
                }
                enquiry.lead_status = "New"
                sales_turn.message = (
                    "I'll connect you with an available property consultant. "
                    "Please wait while we connect you."
                )
            elif requirements.get("callback_requested"):
                sales_state.update(
                    status="complete",
                    step="after_callback",
                    crm_sync_status="saved",
                )
                workflow = dict(requirements.get("callback_workflow") or {})
                workflow.update(
                    status="PENDING_ASSIGNMENT",
                    assignment_status="PENDING",
                    state="awaiting_employee_assignment",
                )
                requirements["callback_workflow"] = workflow
                callback = dict(requirements.get("callback_enquiry") or {})
                callback.update(status="PENDING_ASSIGNMENT", assignment_status="PENDING")
                requirements["callback_enquiry"] = callback
                requirements["callback_status"] = "PENDING_ASSIGNMENT"
                callback_requests = requirements.get("callback_requests")
                if isinstance(callback_requests, list):
                    requirements["callback_requests"] = [
                        callback
                        if isinstance(item, dict)
                        and item.get("request_id") == callback.get("request_id")
                        else item
                        for item in callback_requests
                    ]
                enquiry.lead_status = "New"
                sales_turn.message = (
                    "Your callback request has been received by our property team and is awaiting "
                    "employee assignment. We’ll update you when a colleague is assigned."
                )
            requirements["sales_assistant"] = sales_state
            enquiry.requirements = requirements

    response_parts = [sales_turn.message]
    if sales_turn.properties:
        response_parts.append(_telegram_property_list(sales_turn.properties[:4], text_only=True))
    if sales_turn.followup_message:
        response_parts.append(sales_turn.followup_message)
    requirements = dict(enquiry.requirements or {})
    universal_state = (requirements.get("universal_chat") or {}).get("state")
    if universal_state == "SITE_VISIT_BOOKING":
        properties = requirements.get("recommended_properties") or []
        options = _telegram_property_options(properties)
        if options:
            requirements["telegram_flow"] = {
                "type": "booking",
                "step": "select",
                "options": options,
                "page": 0,
            }
            response_parts.append("Reply with the property name, property ID, or list number to continue.")
        else:
            requirements["telegram_flow"] = {"type": "booking", "step": "property"}
        enquiry.requirements = requirements
        db.commit()
    control = (
        "human"
        if reply_control.get("mode") == "human"
        else "waiting"
        if reply_control.get("waiting_for_employee")
        else "ai"
    )
    return (
        "\n\n".join(part for part in response_parts if part),
        False,
        None,
        None,
        control,
    )


def _persist_channel_reply(
    db: Session,
    conversation: Conversation,
    enquiry: Enquiry,
    channel: str,
    answer: str,
    was_duplicate: bool,
    reply_markup: dict[str, Any] | None = None,
    property_images: list[dict[str, str]] | None = None,
    control: str = "ai",
) -> dict:
    assistant_message = ChatMessage(
        conversation_id=conversation.id,
        role="model",
        content=answer,
        channel=channel,
        telegram_reply_markup=reply_markup if channel == "telegram" else None,
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(assistant_message)
    conversation.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.flush()
    queue_conversation_sync(db, conversation, enquiry, [assistant_message])
    db.commit()
    return {
        "conversation_id": conversation.id,
        "message": answer,
        "message_id": assistant_message.external_id or f"haven:{assistant_message.id}",
        "control": control,
        "duplicate": was_duplicate,
        **({"reply_markup": reply_markup} if reply_markup else {}),
        **({"property_images": property_images} if property_images else {}),
    }


def _enquiry_dict(enquiry: Enquiry) -> dict:
    return {
        "id": enquiry.id,
        "conversation_id": enquiry.conversation_id,
        "customer_name": enquiry.customer_name or "New customer",
        "phone": enquiry.phone or "",
        "email": enquiry.email or "",
        "category": enquiry.category,
        "requirements": sanitize_enquiry_requirements(enquiry.requirements, log_invalid=True),
        "summary": enquiry.summary or "",
        "lead_status": enquiry.lead_status,
        "created_at": enquiry.created_at.isoformat() if enquiry.created_at else None,
        "updated_at": enquiry.updated_at.isoformat() if enquiry.updated_at else None,
    }


@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "gemini_configured": bool(os.getenv("GEMINI_API_KEY"))}


@app.get("/api/properties", response_model=list[PropertyResponse])
def list_properties(
    location: str | None = None,
    bhk: int | None = Query(default=None, ge=1, le=10),
    transaction_type: str | None = Query(default=None, pattern="^(sale|rent)$"),
    db: Session = Depends(get_db),
) -> list[Property]:
    statement = select(Property).where(Property.is_demo.is_(False))
    if location:
        statement = statement.where(or_(
            Property.location.ilike(f"%{location.strip()}%"),
            Property.city.ilike(f"%{location.strip()}%"),
            Property.full_address.ilike(f"%{location.strip()}%"),
        ))
    if bhk is not None:
        statement = statement.where(Property.bhk == bhk)
    if transaction_type:
        statement = statement.where(Property.transaction_type == transaction_type)
    return list(db.scalars(statement.order_by(Property.location, Property.price)).all())


@app.get("/api/inventory")
def list_inventory(
    location: str | None = None,
    city: str | None = None,
    bhk: int | None = Query(default=None, ge=1, le=10),
    transaction_type: str | None = Query(default=None, pattern="^(sale|rent)$"),
    property_type: str | None = None,
    min_budget: Annotated[int | None, Query(ge=1)] = None,
    max_budget: Annotated[int | None, Query(ge=1)] = None,
    min_area: Annotated[int | None, Query(ge=1)] = None,
    max_area: Annotated[int | None, Query(ge=1)] = None,
    availability: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=50),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    filters = {
        "location": location,
        "city": city,
        "bhk": bhk,
        "transaction_type": transaction_type,
        "property_type": property_type,
        "min_budget": min_budget,
        "max_budget": max_budget,
        "min_area": min_area,
        "max_area": max_area,
        "availability": availability,
    }
    inventory = search_inventory(
        db,
        filters,
        include_demo=haven_demo_listings_enabled(),
    )
    all_properties = inventory["properties"]
    return {
        "source": "unified",
        "properties": all_properties[(page - 1) * limit:page * limit],
        "count": min(limit, max(0, len(all_properties) - (page - 1) * limit)),
        "total": len(all_properties),
        "demo_total": inventory["demo_total"],
        "demo_listings_enabled": inventory["demo_listings_enabled"],
        "crm_total": inventory["crm_total"],
        "crm_status": inventory["crm_status"],
        "crm_error": inventory["crm_error"],
        "page": page,
        "limit": limit,
        "pages": (len(all_properties) + limit - 1) // limit,
    }


@app.get("/api/properties/{property_id}", response_model=PropertyResponse)
def property_details(property_id: str, db: Session = Depends(get_db)) -> Property:
    property_item = db.get(Property, property_id)
    if property_item is None:
        raise HTTPException(status_code=404, detail="Property not found.")
    return property_item


@app.post("/api/chat")
def chat(payload: ChatRequest, db: Session = Depends(get_db)) -> dict:
    conversation_id = payload.conversation_id or str(uuid4())
    conversation = db.get(Conversation, conversation_id)
    if conversation is None:
        if payload.conversation_id and not payload.message_id:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        conversation = Conversation(id=conversation_id)
        db.add(conversation)
        db.commit()
    issued_session_token = None
    if conversation.customer_session_token_hash:
        if not payload.customer_session_token:
            raise HTTPException(status_code=401, detail="A valid customer chat session is required.")
        candidate_hash = hashlib.sha256(payload.customer_session_token.encode("utf-8")).hexdigest()
        if not hmac.compare_digest(candidate_hash, conversation.customer_session_token_hash):
            raise HTTPException(status_code=401, detail="The customer chat session is invalid.")
    else:
        issued_session_token = payload.customer_session_token or secrets.token_urlsafe(32)
        conversation.customer_session_token_hash = hashlib.sha256(
            issued_session_token.encode("utf-8")
        ).hexdigest()

    user_external_id = _web_chat_external_id(payload.message_id, "user")
    existing_user_message = (
        db.scalar(select(ChatMessage).where(ChatMessage.external_id == user_external_id))
        if user_external_id
        else None
    )
    if existing_user_message:
        if (
            existing_user_message.conversation_id != conversation_id
            or existing_user_message.content != payload.message.strip()
        ):
            raise HTTPException(status_code=409, detail="This message retry does not match the saved conversation.")
        saved_replies = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.external_id.in_([
                _web_chat_external_id(payload.message_id, "assistant"),
                _web_chat_external_id(payload.message_id, "followup"),
            ]))
            .order_by(ChatMessage.id)
        ).all()
        primary_reply = next(
            (
                item for item in saved_replies
                if item.external_id == _web_chat_external_id(payload.message_id, "assistant")
            ),
            None,
        )
        followup_reply = next(
            (
                item for item in saved_replies
                if item.external_id == _web_chat_external_id(payload.message_id, "followup")
            ),
            None,
        )
        if primary_reply or followup_reply:
            assistant_messages = [_serialize_chat_message(item) for item in saved_replies]
            requirements = (conversation.enquiry.requirements or {}) if conversation.enquiry else {}
            flow = requirements.get("sales_assistant") or {}
            return {
                "conversation_id": conversation_id,
                "message": primary_reply.content if primary_reply else "",
                "properties": primary_reply.properties or [] if primary_reply else [],
                **({"followup_message": followup_reply.content} if followup_reply else {}),
                "messages": _serialize_chat_turn([], existing_user_message, saved_replies),
                "assistant_messages": assistant_messages,
                "allow_site_visit_action": bool(primary_reply and primary_reply.show_site_visit_action),
                "demo_data": bool(primary_reply and primary_reply.properties)
                and all(item.get("demo_data") is True for item in primary_reply.properties),
                "response_role": primary_reply.role if primary_reply else "assistant",
                "suppress_response": primary_reply is None,
                "customer_context": _chat_customer_context(conversation.enquiry)
                if conversation.enquiry else {},
                "control": "human" if primary_reply and primary_reply.role == "employee" else "ai",
                **({"crm_sync_status": flow.get("crm_sync_status")} if flow.get("crm_sync_status") else {}),
                **({"customer_session_token": issued_session_token} if issued_session_token else {}),
            }

    has_prior_messages = db.scalar(
        select(ChatMessage.id)
        .where(ChatMessage.conversation_id == conversation_id)
        .limit(1)
    ) is not None
    opening_external_id = f"web:{conversation_id}:greeting" if payload.message_id else None
    opening_messages = []
    if not existing_user_message and not has_prior_messages and payload.greeting_shown:
        opening_greeting = ChatMessage(
            conversation_id=conversation_id,
            role="model",
            content="Hi! Welcome to HAVEN. How can I help you today?",
            external_id=opening_external_id,
            channel=conversation.channel or "live_chat",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(opening_greeting)
        opening_messages.append(opening_greeting)
    if existing_user_message:
        user_message = existing_user_message
    else:
        user_message = ChatMessage(
            conversation_id=conversation_id,
            role="user",
            content=payload.message.strip(),
            external_id=user_external_id,
            channel=conversation.channel or "live_chat",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(user_message)
    if conversation.enquiry is None:
        enquiry = Enquiry(conversation_id=conversation_id)
        db.add(enquiry)
        db.flush()
    else:
        enquiry = conversation.enquiry
    conversation.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.flush()
    if not existing_user_message:
        queue_conversation_sync(db, conversation, enquiry, [*opening_messages, user_message])
    db.commit()
    control_state = get_crm_conversation_state(db, conversation_id)
    if control_state["mode"] == "human":
        answer = "Your message has been shared with the property team. A team member will reply here."
        status_message = ChatMessage(
            conversation_id=conversation_id,
            role="model",
            content=answer,
            external_id=_web_chat_external_id(payload.message_id, "assistant"),
            channel=conversation.channel or "live_chat",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(status_message)
        db.flush()
        queue_conversation_sync(db, conversation, enquiry, [status_message])
        db.commit()
        return {
            "conversation_id": conversation_id,
            "message": answer,
            "properties": [],
            "messages": _serialize_chat_turn(opening_messages, user_message, [status_message]),
            "assistant_messages": [_serialize_chat_message(status_message)],
            "demo_data": False,
            "control": "human",
            **({"customer_session_token": issued_session_token} if issued_session_token else {}),
        }
    if control_state.get("waiting_for_employee"):
        answer = "Your request is with our property team. A team member will reply here shortly."
        status_message = ChatMessage(
            conversation_id=conversation_id,
            role="model",
            content=answer,
            external_id=_web_chat_external_id(payload.message_id, "assistant"),
            channel=conversation.channel or "live_chat",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(status_message)
        db.flush()
        queue_conversation_sync(db, conversation, enquiry, [status_message])
        db.commit()
        return {
            "conversation_id": conversation_id,
            "message": answer,
            "properties": [],
            "messages": _serialize_chat_turn(opening_messages, user_message, [status_message]),
            "assistant_messages": [_serialize_chat_message(status_message)],
            "demo_data": False,
            "control": "waiting",
            **({"customer_session_token": issued_session_token} if issued_session_token else {}),
        }
    if (not has_prior_messages or opening_messages) and re.fullmatch(
        r"\s*(?:hi|hello|hey|good (?:morning|afternoon|evening))(?:\s+there)?[!?., ]*",
        payload.message,
        re.IGNORECASE,
    ):
        name_question = ChatMessage(
            conversation_id=conversation_id,
            role="model",
            content="May I know your name, please?",
            external_id=_web_chat_external_id(payload.message_id, "followup"),
            channel=conversation.channel or "live_chat",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        if payload.greeting_shown:
            requirements = dict(enquiry.requirements or {})
            requirements["universal_chat"] = {"state": COLLECT_NAME}
            enquiry.requirements = requirements
            db.add(name_question)
            db.flush()
            queue_conversation_sync(db, conversation, enquiry, [name_question])
            db.commit()
            return {
                "conversation_id": conversation_id,
                "message": name_question.content,
                "properties": [],
                "messages": _serialize_chat_turn(opening_messages, user_message, [name_question]),
                "assistant_messages": [_serialize_chat_message(name_question)],
                "demo_data": False,
                "control": "ai",
                "response_role": "assistant",
                "customer_context": _chat_customer_context(enquiry),
                **({"customer_session_token": issued_session_token} if issued_session_token else {}),
            }
        answer = "Hi! Welcome to HAVEN. How can I help you today?"
        requirements = dict(enquiry.requirements or {})
        requirements["universal_chat"] = {"state": COLLECT_NAME}
        enquiry.requirements = requirements
        assistant_message = ChatMessage(
            conversation_id=conversation_id,
            role="model",
            content=answer,
            external_id=_web_chat_external_id(payload.message_id, "assistant"),
            channel=conversation.channel or "live_chat",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        name_question.external_id = _web_chat_external_id(payload.message_id, "followup")
        db.add_all([assistant_message, name_question])
        conversation.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.flush()
        queue_conversation_sync(db, conversation, enquiry, [assistant_message, name_question])
        db.commit()
        return {
            "conversation_id": conversation_id,
            "message": answer,
            "properties": [],
            "followup_message": name_question.content,
            "messages": _serialize_chat_turn(opening_messages, user_message, [assistant_message, name_question]),
            "assistant_messages": [
                _serialize_chat_message(assistant_message),
                _serialize_chat_message(name_question),
            ],
            "demo_data": False,
            "control": "ai",
            "response_role": "assistant",
            "customer_context": _chat_customer_context(enquiry),
            **({"customer_session_token": issued_session_token} if issued_session_token else {}),
        }
    if _is_my_bookings_request(payload.message):
        try:
            answer = _format_chat_bookings(list_crm_site_visits(conversation_id))
        except CRMRequestError:
            logger.warning("Website customer booking lookup failed for conversation %s.", conversation_id)
            answer = "I couldn't load site visits for this chat right now. Please try again later."
        assistant_message = ChatMessage(
            conversation_id=conversation_id,
            role="model",
            content=answer,
            external_id=_web_chat_external_id(payload.message_id, "assistant"),
            channel=conversation.channel or "live_chat",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(assistant_message)
        conversation.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.flush()
        queue_conversation_sync(db, conversation, conversation.enquiry, [assistant_message])
        db.commit()
        return {
            "conversation_id": conversation_id,
            "message": answer,
            "properties": [],
            "messages": _serialize_chat_turn(opening_messages, user_message, [assistant_message]),
            "assistant_messages": [_serialize_chat_message(assistant_message)],
            "demo_data": False,
            "control": "ai",
            "customer_context": _chat_customer_context(conversation.enquiry)
            if conversation.enquiry else {},
            **({"customer_session_token": issued_session_token} if issued_session_token else {}),
        }
    if conversation.crm_linked:
        _import_employee_history(db, conversation_id)
    sales_turn = advance_sales_conversation(
        db,
        enquiry,
        payload.message.strip(),
        payload.customer_timezone,
        selected_property_ref=payload.selected_property_ref,
    )
    if sales_turn is not None:
        crm_sync_status = None
        reply_control = control_state
        callback_sync_pending = (
            sales_turn.should_sync
            and not sales_turn.should_handoff
            and bool((enquiry.requirements or {}).get("callback_requested"))
            and crm_integration_configured()
        )
        if callback_sync_pending:
            sales_turn.should_sync = False
            crm_sync_status = "pending"
        if sales_turn.should_sync:
            try:
                if sales_turn.should_handoff:
                    reply_control = request_crm_conversation_handoff(
                        db,
                        conversation_id,
                        build_handoff_summary(enquiry),
                    )
                    if (
                        reply_control.get("mode") != "human"
                        and not reply_control.get("waiting_for_employee")
                    ):
                        raise CRMRequestError("No colleague is currently available for live chat.")
                else:
                    reply_control = sync_crm_conversation_now(db, conversation_id)
            except CRMRequestError as error:
                logger.warning(
                    "HAVEN CRM sync failed (status=%s reason=%s).",
                    error.status if error.status is not None else "unavailable",
                    error.reason_code,
                )
                requirements = dict(enquiry.requirements or {})
                flow = dict(requirements.get("sales_assistant") or {})
                if sales_turn.should_handoff:
                    flow.update(
                        status="active",
                        step="communication_selection",
                        live_chat_status="UNAVAILABLE",
                    )
                    requirements["live_chat_status"] = "UNAVAILABLE"
                    requirements["live_chat_workflow"] = {
                        "status": "UNAVAILABLE",
                        "conversation_id": conversation_id,
                    }
                    _set_sales_communication_state(flow, "COMMUNICATION_SELECTION")
                    sales_turn.message = "Live chat isn't available right now. Would you prefer a phone call?"
                    sales_turn.actions = [{"label": "Phone Call", "value": "Phone Call"}]
                    crm_sync_status = None
                else:
                    flow.update(
                        status="active",
                        step="crm_retry",
                        crm_sync_status="failed",
                    )
                    _set_sales_communication_state(flow, "PHONE_CALLBACK_SUBMISSION")
                    if requirements.get("callback_requested"):
                        callback_workflow = dict(requirements.get("callback_workflow") or {})
                        callback_workflow["state"] = "submitting_callback"
                        callback_workflow["status"] = "RETRY_REQUIRED"
                        requirements["callback_workflow"] = callback_workflow
                        callback_enquiry = dict(requirements.get("callback_enquiry") or {})
                        callback_enquiry["status"] = "RETRY_REQUIRED"
                        requirements["callback_enquiry"] = callback_enquiry
                        callback_requests = requirements.get("callback_requests")
                        if isinstance(callback_requests, list):
                            requirements["callback_requests"] = [
                                callback_enquiry
                                if isinstance(item, dict)
                                and item.get("request_id") == callback_enquiry.get("request_id")
                                else item
                                for item in callback_requests
                            ]
                        requirements["callback_status"] = "RETRY_REQUIRED"
                    sales_turn.message = (
                        "I’ve kept your enquiry details in this conversation, but the property team "
                        "has not confirmed receipt. Please retry; I won’t mark it as "
                        "recorded until the property team confirms."
                    )
                    sales_turn.retry_required = True
                    crm_sync_status = "retry_required"
                requirements["sales_assistant"] = flow
                enquiry.requirements = requirements
            else:
                requirements = dict(enquiry.requirements or {})
                flow = dict(requirements.get("sales_assistant") or {})
                callback_requested = bool(requirements.get("callback_requested"))
                if sales_turn.should_handoff:
                    flow.update(
                        status="active",
                        step="live_chat",
                        live_chat_status="WAITING",
                        crm_sync_status="saved",
                    )
                    _set_sales_communication_state(flow, "LIVE_CHAT_HANDOVER")
                    requirements["live_chat_workflow"] = {
                        "status": "WAITING_FOR_EMPLOYEE",
                        "conversation_id": conversation_id,
                    }
                    enquiry.lead_status = "New"
                    customer_name = enquiry.customer_name or "there"
                    sales_turn.message = (
                        f"Sure, {customer_name}! I'll connect you with an available property "
                        "consultant. Please wait while we connect you."
                    )
                else:
                    flow.update(
                        status="complete",
                        step="after_callback" if callback_requested else "complete",
                        crm_sync_status="saved",
                    )
                    _set_sales_communication_state(
                        flow,
                        "COMPLETED" if callback_requested else "AI_CONVERSATION",
                    )
                requirements["sales_assistant"] = flow
                if callback_requested and not sales_turn.should_handoff:
                    callback_workflow = dict(requirements.get("callback_workflow") or {})
                    callback_history = callback_workflow.get("state_history")
                    if not isinstance(callback_history, list):
                        callback_history = []
                    for callback_state in ("callback_submitted", "awaiting_employee_assignment"):
                        if not callback_history or callback_history[-1] != callback_state:
                            callback_history.append(callback_state)
                    callback_workflow["state_history"] = callback_history[-12:]
                    callback_workflow["state"] = "awaiting_employee_assignment"
                    callback_workflow["status"] = "PENDING_ASSIGNMENT"
                    callback_workflow["assignment_status"] = "PENDING"
                    requirements["callback_workflow"] = callback_workflow
                    callback_enquiry = dict(requirements.get("callback_enquiry") or {})
                    callback_enquiry["status"] = "PENDING_ASSIGNMENT"
                    callback_enquiry["assignment_status"] = "PENDING"
                    requirements["callback_enquiry"] = callback_enquiry
                    requirements["callback_status"] = "PENDING_ASSIGNMENT"
                    callback_requests = requirements.get("callback_requests")
                    if isinstance(callback_requests, list):
                        requirements["callback_requests"] = [
                            callback_enquiry
                            if isinstance(item, dict)
                            and item.get("request_id") == callback_enquiry.get("request_id")
                            else item
                            for item in callback_requests
                        ]
                enquiry.requirements = requirements
                enquiry.lead_status = "New"
                crm_sync_status = "saved"
                if callback_requested and not sales_turn.should_handoff:
                    customer_name = enquiry.customer_name or "there"
                    sales_turn.message = (
                        f"Thank you, {customer_name}! Your callback request has been successfully "
                        "submitted to our property team.\n\nWe have received your preferred callback "
                        "date and time, phone number and email address. Your request is now awaiting "
                        "employee assignment and callback confirmation. We will update you once a "
                        "colleague is assigned."
                    )
                elif not sales_turn.should_handoff:
                    customer_name = enquiry.customer_name or "Thank you"
                    sales_turn.message = (
                        f"Thank you, {customer_name}. Your property enquiry has been recorded. "
                        "If you’d like a consultant to call, just let me know."
                    )

        assistant_messages = []
        if not sales_turn.suppress_response:
            allow_site_visit_action = bool(
                ((enquiry.requirements or {}).get("site_visit_workflow") or {}).get("status")
                in {"SEARCHING", "PROPERTY_SELECTED"}
            )
            assistant_message = ChatMessage(
                conversation_id=conversation_id,
                role="model",
                content=sales_turn.message,
                external_id=_web_chat_external_id(payload.message_id, "assistant"),
                properties=sales_turn.properties,
                actions=sales_turn.actions,
                show_site_visit_action=allow_site_visit_action,
                channel=conversation.channel or "live_chat",
                created_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
            db.add(assistant_message)
            assistant_messages.append(assistant_message)
        if sales_turn.followup_message:
            assistant_followup = ChatMessage(
                conversation_id=conversation_id,
                role="model",
                content=sales_turn.followup_message,
                external_id=_web_chat_external_id(payload.message_id, "followup"),
                actions=sales_turn.followup_actions,
                channel=conversation.channel or "live_chat",
                created_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
            db.add(assistant_followup)
            assistant_messages.append(assistant_followup)
        conversation.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.flush()
        if assistant_messages:
            queue_conversation_sync(db, conversation, enquiry, assistant_messages)
        db.commit()
        current_requirements = dict(enquiry.requirements or {})
        live_chat_workflow = current_requirements.get("live_chat_workflow")
        sales_assistant_state = current_requirements.get("sales_assistant")
        live_chat_status = (
            live_chat_workflow.get("status")
            if isinstance(live_chat_workflow, dict)
            else None
        ) or (
            sales_assistant_state.get("live_chat_status")
            if isinstance(sales_assistant_state, dict)
            else None
        )
        return {
            "conversation_id": conversation_id,
            "message": sales_turn.message,
            "properties": sales_turn.properties,
            **({"followup_message": sales_turn.followup_message} if sales_turn.followup_message else {}),
            **({"followup_actions": sales_turn.followup_actions} if sales_turn.followup_actions else {}),
            "messages": _serialize_chat_turn(opening_messages, user_message, assistant_messages),
            "assistant_messages": [
                _serialize_chat_message(item)
                for item in assistant_messages
            ],
            "allow_site_visit_action": bool(
                ((enquiry.requirements or {}).get("site_visit_workflow") or {}).get("status")
                in {"SEARCHING", "PROPERTY_SELECTED"}
            ),
            "demo_data": bool(sales_turn.properties) and all(
                item.get("demo_data") is True for item in sales_turn.properties
            ),
            "response_role": "assistant",
            **({"suppress_response": True} if sales_turn.suppress_response else {}),
            "customer_context": _chat_customer_context(enquiry),
            "control": (
                "human" if reply_control.get("mode") == "human"
                else "waiting" if reply_control.get("waiting_for_employee")
                else "ai"
            ),
            **({"live_chat_status": live_chat_status} if live_chat_status else {}),
            "callback_requested": bool(
                (enquiry.requirements or {}).get("callback_requested")
            ),
            **({"crm_sync_status": crm_sync_status} if crm_sync_status else {}),
            **({"retry_available": True} if sales_turn.retry_required else {}),
            **({"customer_session_token": issued_session_token} if issued_session_token else {}),
        }
    try:
        answer, properties = generate_response(db, conversation_id)
    except RuntimeError as exc:
        if issued_session_token:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": str(exc),
                    "conversation_id": conversation_id,
                    "customer_session_token": issued_session_token,
                },
            )
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    latest_control = get_crm_conversation_state(db, conversation_id)
    human_handoff = latest_control["mode"] == "human"
    if human_handoff:
        answer = (
            "Sure! I’ve notified our property team and will connect you with an employee. "
            "Please wait while we assign someone to assist you.\n\nEstimated waiting time: 02:00"
        )
        properties = []
    elif latest_control.get("waiting_for_employee"):
        answer = (
            "Your request is with our property team. Please wait while we assign an employee to assist you.\n\n"
            "Estimated waiting time: 02:00"
        )
        properties = []
    properties = [
        item
        for item in properties
        if item.get("demo_data") is not True
        and item.get("source") != "haven_demo"
        and (item.get("source") == "crm" or item.get("property_source") == "CRM")
    ]
    assistant_message = ChatMessage(
        conversation_id=conversation_id,
        role="model",
        content=answer,
        external_id=_web_chat_external_id(payload.message_id, "assistant"),
        properties=properties,
        channel=conversation.channel or "live_chat",
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(assistant_message)
    conversation.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.flush()
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation_id))
    sync_record_id = queue_conversation_sync(db, conversation, enquiry, [assistant_message])
    db.commit()
    return {
        "conversation_id": conversation_id,
        "message": answer,
        "properties": properties,
        "messages": _serialize_chat_turn(opening_messages, user_message, [assistant_message]),
        "assistant_messages": [_serialize_chat_message(assistant_message)],
        "demo_data": bool(properties) and all(item.get("demo_data", True) for item in properties),
        "control": "human" if human_handoff else "waiting" if latest_control.get("waiting_for_employee") else "ai",
        "customer_context": _chat_customer_context(enquiry),
        **({"customer_session_token": issued_session_token} if issued_session_token else {}),
    }


@app.get("/api/chat/{conversation_id}/history")
def customer_chat_history(
    conversation_id: str,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conversation = _require_customer_chat_conversation(conversation_id, authorization, db)
    messages = db.scalars(
        select(ChatMessage)
        .where(ChatMessage.conversation_id == conversation_id)
        .order_by(ChatMessage.id)
    ).all()
    requirements = conversation.enquiry.requirements if conversation.enquiry else {}
    return {
        "conversation_id": conversation_id,
        "messages": [_serialize_chat_message(message) for message in messages],
        "customer_context": _chat_customer_context(conversation.enquiry)
        if conversation.enquiry else {},
        "requirements": requirements,
        "booking_draft": requirements.get("booking_draft"),
    }


def _require_customer_chat_conversation(
    conversation_id: str,
    authorization: str | None,
    db: Session,
) -> Conversation:
    scheme, separator, token = (authorization or "").partition(" ")
    if (
        scheme.lower() != "bearer"
        or not separator
        or CUSTOMER_SESSION_TOKEN_PATTERN.fullmatch(token) is None
    ):
        raise HTTPException(status_code=401, detail="A valid customer chat session is required.")

    conversation = db.get(Conversation, conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    candidate_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if (
        not conversation.customer_session_token_hash
        or not hmac.compare_digest(candidate_hash, conversation.customer_session_token_hash)
    ):
        raise HTTPException(status_code=401, detail="The customer chat session is invalid.")
    return conversation


@app.put("/api/chat/{conversation_id}/booking-draft")
def save_customer_booking_draft(
    conversation_id: str,
    payload: ChatBookingDraftRequest,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conversation = _require_customer_chat_conversation(conversation_id, authorization, db)
    enquiry = conversation.enquiry
    if enquiry is None:
        raise HTTPException(status_code=404, detail="Conversation enquiry not found.")

    requirements = dict(enquiry.requirements or {})
    if payload.draft is None:
        requirements.pop("booking_draft", None)
    else:
        draft = payload.draft
        requirements["booking_draft"] = draft.model_dump(mode="json")
        existing_ids = [
            _booking_transcript_external_id(conversation_id, index)
            for index in range(len(draft.transcript))
        ]
        existing_messages = {
            message.external_id: message
            for message in db.scalars(
                select(ChatMessage).where(ChatMessage.external_id.in_(existing_ids))
            ).all()
        } if existing_ids else {}
        for index, transcript_message in enumerate(draft.transcript):
            external_id = _booking_transcript_external_id(conversation_id, index)
            message = existing_messages.get(external_id)
            if message is None:
                message = ChatMessage(
                    conversation_id=conversation_id,
                    external_id=external_id,
                    role="user" if transcript_message.role == "user" else "model",
                    content=transcript_message.content.strip(),
                    created_at=datetime.now(timezone.utc).replace(tzinfo=None),
                )
                db.add(message)
            else:
                message.role = "user" if transcript_message.role == "user" else "model"
                message.content = transcript_message.content.strip()

    enquiry.requirements = requirements
    conversation.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.flush()
    db.commit()
    return {
        "conversation_id": conversation_id,
        "booking_draft": requirements.get("booking_draft"),
    }


@app.post("/api/integrations/channels/{channel}")
def inbound_channel_message(
    channel: Literal["email", "telegram"],
    payload: ChannelInboundRequest,
    authorization: Annotated[str | None, Header()] = None,
    db: Session = Depends(get_db),
) -> dict:
    _integration_access(authorization)
    conversation_id = str(uuid5(NAMESPACE_URL, f"haven:{channel}:{payload.external_id}"))
    conversation = db.get(Conversation, conversation_id)
    if conversation is None:
        conversation = Conversation(
            id=conversation_id,
            channel=channel,
            external_id=payload.external_id,
        )
        db.add(conversation)
        db.flush()
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation_id))
    if enquiry is None:
        enquiry = Enquiry(conversation_id=conversation_id)
        db.add(enquiry)
    if channel == "telegram":
        enquiry.customer_name = payload.customer_name or enquiry.customer_name
        enquiry.email = payload.customer_email or enquiry.email
        enquiry.phone = payload.customer_phone or enquiry.phone
        stored_message = _telegram_stored_inbound_message(enquiry, payload.message)
    else:
        enquiry.customer_name = payload.customer_name or enquiry.customer_name
        enquiry.email = payload.customer_email or enquiry.email
        enquiry.phone = payload.customer_phone or enquiry.phone
        stored_message = payload.message.strip()
    enquiry.summary = stored_message[:2000]
    message_digest = hashlib.sha256(
        f"{payload.external_id}:{payload.message_id}".encode("utf-8")
    ).hexdigest()
    message_external_id = f"{channel}:{message_digest}"
    incoming = db.scalar(select(ChatMessage).where(ChatMessage.external_id == message_external_id))
    was_duplicate = incoming is not None
    if incoming is None:
        incoming = ChatMessage(
            conversation_id=conversation_id,
            role="user",
            content=stored_message,
            channel=channel,
            external_id=message_external_id,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(incoming)
        db.flush()
        conversation.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        queue_conversation_sync(db, conversation, enquiry, [incoming])
        db.commit()
    else:
        db.refresh(conversation)

    latest_reply = db.scalar(
        select(ChatMessage)
        .where(
            ChatMessage.conversation_id == conversation_id,
            ChatMessage.id > incoming.id,
            ChatMessage.role.in_(("model", "employee")),
        )
        .order_by(ChatMessage.id.desc())
        .limit(1)
    )
    if latest_reply is not None:
        return {
            "conversation_id": conversation_id,
            "message": latest_reply.content,
            "message_id": latest_reply.external_id or f"haven:{latest_reply.id}",
            "control": "human" if latest_reply.role == "employee" else "ai",
            "duplicate": was_duplicate,
            **({"reply_markup": latest_reply.telegram_reply_markup} if latest_reply.telegram_reply_markup else {}),
        }

    control_state = get_crm_conversation_state(db, conversation_id)
    if (
        (control_state["mode"] == "human" or control_state.get("waiting_for_employee"))
    ):
        return {
            "conversation_id": conversation_id,
            "message": "",
            "control": "human" if control_state["mode"] == "human" else "waiting",
            "duplicate": was_duplicate,
        }
    if conversation.crm_linked:
        _import_employee_history(db, conversation_id)
    if channel == "telegram":
        telegram_message = (
            f"__telegram_callback__:{payload.callback_data}"
            if payload.callback_data is not None
            else payload.message
        )
        raw_message = (payload.message or "").strip()
        raw_command = (
            raw_message.split(maxsplit=1)[0].split("@", 1)[0].casefold()
            if raw_message.startswith("/")
            else ""
        )
        if raw_command and raw_command != "/start" and payload.callback_data is None:
            telegram_reply = (
                "Please send your request as a normal message.",
                False,
            )
        else:
            telegram_reply = _handle_telegram_flow(db, conversation, enquiry, telegram_message)
        if telegram_reply is None and payload.callback_data is None:
            telegram_reply = _advance_telegram_sales_turn(
                db,
                conversation,
                enquiry,
                payload.message,
            )
        if telegram_reply is not None:
            answer, already_persisted = telegram_reply[:2]
            reply_markup = telegram_reply[2] if len(telegram_reply) > 2 else None
            property_images = telegram_reply[3] if len(telegram_reply) > 3 else None
            command_control = telegram_reply[4] if len(telegram_reply) > 4 else (
                "human"
                if control_state["mode"] == "human"
                else "waiting"
                if control_state.get("waiting_for_employee")
                else "ai"
            )
            if already_persisted:
                assistant_message = db.scalar(
                    select(ChatMessage)
                    .where(
                        ChatMessage.conversation_id == conversation_id,
                        ChatMessage.role == "model",
                    )
                    .order_by(ChatMessage.id.desc())
                    .limit(1)
                )
                return {
                    "conversation_id": conversation_id,
                    "message": answer,
                    "message_id": (
                        assistant_message.external_id or f"haven:{assistant_message.id}"
                        if assistant_message else None
                    ),
                    "control": command_control,
                    "duplicate": was_duplicate,
                    **({"reply_markup": assistant_message.telegram_reply_markup} if assistant_message and assistant_message.telegram_reply_markup else {}),
                    **({"property_images": property_images} if property_images else {}),
                }
            return _persist_channel_reply(
                db,
                conversation,
                enquiry,
                channel,
                answer,
                was_duplicate,
                reply_markup,
                property_images,
                command_control,
            )
    try:
        answer, properties = generate_response(db, conversation_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    latest_control = get_crm_conversation_state(db, conversation_id)
    if latest_control["mode"] == "human" or latest_control.get("waiting_for_employee"):
        return {
            "conversation_id": conversation_id,
            "message": "",
            "control": "human" if latest_control["mode"] == "human" else "waiting",
            "duplicate": False,
        }
    telegram_reply_markup = None
    if channel == "telegram":
        telegram_properties = _valid_telegram_properties(properties)
        if telegram_properties:
            answer = f"{answer.rstrip()}\n\n{_telegram_property_list(telegram_properties[:100])}"
            options = _telegram_property_options(telegram_properties[:100])
            _set_telegram_flow(
                enquiry,
                {"type": "booking", "step": "select", "options": options, "page": 0},
            )
            db.commit()
            telegram_reply_markup = _telegram_property_keyboard(telegram_properties[:100])
    return _persist_channel_reply(
        db,
        conversation,
        enquiry,
        channel,
        answer,
        was_duplicate,
        telegram_reply_markup,
        _telegram_property_images(properties) if channel == "telegram" and properties else None,
    )


@app.post("/api/integrations/channels/telegram/test")
def isolated_telegram_test_message(
    payload: IsolatedTelegramTestRequest,
    authorization: Annotated[str | None, Header()] = None,
) -> dict:
    _integration_access(authorization)
    test_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    try:
        Base.metadata.create_all(bind=test_engine)
        test_conversation_id = str(uuid5(NAMESPACE_URL, f"haven:telegram-test:{payload.session_id}"))
        with Session(test_engine) as test_db:
            conversation = Conversation(
                id=test_conversation_id,
                channel="telegram_test",
                external_id=payload.session_id,
                crm_linked=False,
            )
            test_db.add(conversation)
            for message in payload.messages:
                test_db.add(ChatMessage(
                    conversation_id=test_conversation_id,
                    role="user" if message.role == "customer" else "model",
                    content=message.content,
                    channel="telegram_test",
                ))
            test_db.commit()
            try:
                answer, _ = generate_response(test_db, test_conversation_id, isolated_mode=True)
            except (APIError, RuntimeError) as error:
                logger.warning("[GEMINI] Isolated Telegram test request failed.")
                raise HTTPException(
                    status_code=502,
                    detail={"code": "GEMINI_TEST_FAILED"},
                ) from error
            return {"message": answer}
    finally:
        test_engine.dispose()


@app.post("/api/chat/request-human-chat")
def request_chat_human_assistance(
    payload: ChatHumanHandoffRequest,
    db: Session = Depends(get_db),
) -> dict:
    conversation = db.get(Conversation, payload.conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    try:
        control = request_crm_conversation_handoff(db, payload.conversation_id, payload.question)
    except CRMRequestError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return {
        "conversation_id": payload.conversation_id,
        "control": control["mode"],
        "response_deadline_at": control.get("response_deadline_at"),
        "status": "WAITING_FOR_EMPLOYEE",
    }


def _log_site_visit_booking(
    level: int,
    event: str,
    stage: str,
    property_source: str,
    source_property_id: str | None,
    *,
    status: int | None = None,
    code: str | None = None,
) -> None:
    logger.log(
        level,
        "site_visit_booking event=%s stage=%s property_source=%s property_id=%s status=%s code=%s",
        event,
        stage,
        property_source,
        source_property_id or "unknown",
        status if status is not None else "-",
        code or "-",
    )


@app.post("/api/chat/site-visit-bookings")
def create_chat_site_visit_booking(
    payload: ChatBookingCreateRequest,
    db: Session = Depends(get_db),
) -> dict:
    telegram_booking = payload.customer_requirements.strip() == "Site visit requested through Telegram."
    source_property_id = payload.original_source_property_id or payload.property_id
    _log_site_visit_booking(
        logging.INFO,
        "received",
        "property_validation",
        payload.property_source,
        source_property_id,
    )
    original_property_id = payload.original_source_property_id or payload.property_id
    if payload.property_source == "CRM" and original_property_id != payload.property_id:
        _log_site_visit_booking(
            logging.WARNING,
            "failed",
            "property_validation",
            payload.property_source,
            source_property_id,
            status=422,
            code="INVALID_PROPERTY_SOURCE_ID",
        )
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_PROPERTY_SOURCE_ID",
                "message": "The selected CRM property reference is inconsistent. Refresh the listing and try again.",
            },
        )
    if payload.property_source == "LOCAL_AI":
        if payload.property_id is not None or not original_property_id:
            _log_site_visit_booking(
                logging.WARNING,
                "failed",
                "property_validation",
                payload.property_source,
                source_property_id,
                status=422,
                code="INVALID_LOCAL_PROPERTY_REFERENCE",
            )
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "INVALID_LOCAL_PROPERTY_REFERENCE",
                    "message": "The Haven property reference is invalid. Refresh the listings and select the property again.",
                },
            )
        local_property = db.get(Property, original_property_id)
        if local_property is None or not local_property.is_demo:
            _log_site_visit_booking(
                logging.WARNING,
                "failed",
                "property_validation",
                payload.property_source,
                source_property_id,
                status=404,
                code="LOCAL_PROPERTY_NOT_FOUND",
            )
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "LOCAL_PROPERTY_NOT_FOUND",
                    "message": "That Haven property is no longer available. Refresh the listings and select a current property.",
                },
            )
        property_snapshot = {
            "property_id": local_property.id,
            "property_name": local_property.name,
            "location": ", ".join(filter(None, (local_property.location, local_property.city))),
            "price": local_property.price,
            "property_type": local_property.property_type,
            "image_url": local_property.image_url or None,
            "property_source": "LOCAL_AI",
            "original_source_property_id": local_property.id,
        }
    else:
        if not original_property_id:
            _log_site_visit_booking(
                logging.WARNING,
                "failed",
                "property_validation",
                payload.property_source,
                source_property_id,
                status=422,
                code="CRM_PROPERTY_SOURCE_ID_REQUIRED",
            )
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "CRM_PROPERTY_SOURCE_ID_REQUIRED",
                    "message": "Choose a current CRM property before submitting the visit request.",
                },
            )
        property_snapshot = (
            payload.property_snapshot.model_dump()
            if payload.property_snapshot
            else None
        )

    stage = "conversation_lookup"
    conversation = db.get(Conversation, payload.conversation_id)
    if conversation is None:
        try:
            UUID(payload.conversation_id)
        except ValueError:
            _log_site_visit_booking(
                logging.WARNING,
                "failed",
                stage,
                payload.property_source,
                source_property_id,
                status=404,
                code="CONVERSATION_NOT_FOUND",
            )
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "CONVERSATION_NOT_FOUND",
                    "message": "This chat session has expired. Start a new conversation and submit the booking again.",
                },
            )
        conversation = Conversation(id=payload.conversation_id, channel="live_chat")
        db.add(conversation)
        db.flush()
        _log_site_visit_booking(
            logging.WARNING,
            "recovered",
            stage,
            payload.property_source,
            source_property_id,
            code="MISSING_LOCAL_CONVERSATION",
        )

    stage = "enquiry_lookup"
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == payload.conversation_id))
    if enquiry is None:
        enquiry = Enquiry(conversation_id=payload.conversation_id)
        db.add(enquiry)
        db.flush()
        _log_site_visit_booking(
            logging.WARNING,
            "recovered",
            stage,
            payload.property_source,
            source_property_id,
            code="MISSING_LOCAL_ENQUIRY",
        )

    stage = "conversation_state"
    try:
        control = get_crm_conversation_state(db, payload.conversation_id)
    except (CRMRequestError, ValueError, TypeError) as error:
        _log_site_visit_booking(
            logging.ERROR,
            "failed",
            stage,
            payload.property_source,
            source_property_id,
            status=503,
            code="CRM_CONVERSATION_STATE_UNAVAILABLE",
        )
        raise HTTPException(
            status_code=503,
            detail={
                "code": "CRM_CONVERSATION_STATE_UNAVAILABLE",
                "message": "The property team is temporarily unavailable. Your booking details are preserved; please retry shortly.",
            },
        ) from error
    if control["mode"] != "ai" or control.get("waiting_for_employee"):
        _log_site_visit_booking(
            logging.WARNING,
            "failed",
            stage,
            payload.property_source,
            source_property_id,
            status=409,
            code="CONVERSATION_WITH_TEAM",
        )
        raise HTTPException(
            status_code=409,
            detail={
                "code": "CONVERSATION_WITH_TEAM",
                "message": "This conversation is already with the property team. Please continue with them to schedule the visit.",
            },
        )

    enquiry.customer_name = payload.customer_name.strip()
    enquiry.phone = payload.phone.strip()
    enquiry.email = payload.customer_email.strip()
    enquiry.category = "site_visit"
    requirements = dict(enquiry.requirements or {})
    requirements.pop("site_visit_requested", None)
    sales_flow_state = dict(requirements.get("sales_assistant") or {})
    if requirements.get("callback_requested") and sales_flow_state.get("crm_sync_status") != "saved":
        requirements["callback_workflow"] = {
            **dict(requirements.get("callback_workflow") or {}),
            "status": "PAUSED_BY_SITE_VISIT",
            "preferred_callback_date": requirements.get("preferred_callback_date"),
            "preferred_callback_time": requirements.get("preferred_callback_time"),
            "preferred_callback_at": requirements.get("preferred_callback_at"),
            "timezone": requirements.get("preferred_callback_timezone"),
        }
        for key in (
            "callback_requested",
            "callback_status",
            "preferred_callback_date",
            "preferred_callback_time",
            "preferred_callback_at",
            "preferred_callback_timezone",
        ):
            requirements.pop(key, None)
    sales_flow_state.update(status="active", step="continue")
    requirements["sales_assistant"] = sales_flow_state
    enquiry.requirements = {
        **requirements,
        "site_visit": {
            "property_id": payload.property_id,
            "property_source": payload.property_source,
            "original_source_property_id": original_property_id,
            "property_snapshot": property_snapshot,
            "starts_at": payload.starts_at,
            "timezone": payload.timezone,
            "meeting_location": payload.meeting_location.strip(),
            "availability_status": payload.availability_status,
            "status": "Pending Confirmation",
            "additional_requirements": payload.customer_requirements.strip(),
        },
    }
    pending_messages = []
    transcript_ids = [
        _booking_transcript_external_id(payload.conversation_id, index)
        for index in range(len(payload.transcript))
    ]
    existing_transcript_messages = {
        message.external_id: message
        for message in db.scalars(
            select(ChatMessage).where(ChatMessage.external_id.in_(transcript_ids))
        ).all()
    } if transcript_ids else {}
    for index, transcript_message in enumerate(payload.transcript):
        external_id = _booking_transcript_external_id(payload.conversation_id, index)
        message = existing_transcript_messages.get(external_id)
        if message is None:
            message = ChatMessage(
                conversation_id=payload.conversation_id,
                external_id=external_id,
                role="user" if transcript_message.role == "user" else "model",
                content=transcript_message.content.strip(),
                created_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
            db.add(message)
        else:
            message.role = "user" if transcript_message.role == "user" else "model"
            message.content = transcript_message.content.strip()
        pending_messages.append(message)
    if not pending_messages:
        pending_messages.append(ChatMessage(
            conversation_id=payload.conversation_id,
            role="user",
            content=(
                f"Site visit details confirmed by customer: {payload.customer_name.strip()}; "
                f"phone {payload.phone.strip()}; email {payload.customer_email.strip()}; "
                f"visit {payload.starts_at} ({payload.timezone}); additional requirements: "
                f"{payload.customer_requirements.strip() or 'none'}."
            ),
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        ))
        db.add(pending_messages[0])
    conversation.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.flush()
    queue_conversation_sync(db, conversation, enquiry, pending_messages)
    db.commit()
    stage = "crm_conversation_sync"
    try:
        sync_control = sync_crm_conversation_now(db, payload.conversation_id)
        if sync_control["mode"] != "ai" or sync_control.get("waiting_for_employee"):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "CONVERSATION_WITH_TEAM",
                    "message": "This conversation is already with the property team. Please continue with them to schedule the visit.",
                },
            )
        _log_site_visit_booking(
            logging.INFO,
            "completed",
            stage,
            payload.property_source,
            source_property_id,
        )
        stage = "crm_booking_submission"
        booking = create_crm_public_booking({
            "property_id": payload.property_id if payload.property_source == "CRM" else None,
            "property_source": payload.property_source,
            "original_source_property_id": original_property_id,
            "property_snapshot": property_snapshot,
            "customer_name": payload.customer_name.strip(),
            "customer_email": payload.customer_email.strip(),
            "phone": payload.phone.strip(),
            "customer_requirements": payload.customer_requirements.strip(),
            "meeting_location": payload.meeting_location.strip(),
            "starts_at": payload.starts_at,
            "timezone": payload.timezone,
            "availability_status": payload.availability_status,
            "status": "Pending Confirmation",
        }, payload.conversation_id)
    except CRMRequestError as error:
        status = error.status if error.status and 400 <= error.status < 500 else 503
        _log_site_visit_booking(
            logging.ERROR,
            "failed",
            stage,
            payload.property_source,
            source_property_id,
            status=error.status,
            code=error.upstream_code or "CRM_REQUEST_FAILED",
        )
        if status in {400, 422}:
            message = "I couldn't submit the visit request with those details. Your answers are still here; please review the visit time and try again."
        elif error.upstream_code == "SITE_VISIT_TIME_UNAVAILABLE":
            message = "That visit time is no longer available for this property. Choose one of the currently open alternatives or another time."
        elif error.upstream_code == "CUSTOMER_IDENTITY_CONFLICT":
            message = "The phone and email could not be matched to the same customer record. Please verify both details or contact the property team; no records were merged or overwritten."
        elif error.upstream_code == "BOOKING_CUSTOMER_LINK_CONFLICT":
            message = "These details do not match the customer linked to this chat. Please verify the details or contact the property team; no records were merged or overwritten."
        elif error.upstream_code == "CUSTOMER_IDENTITY_AMBIGUOUS":
            message = "These contact details match multiple customer records. Please contact the property team to reconcile them; no records were merged or overwritten."
        elif status == 409:
            message = "We couldn't complete this booking request because some details need checking. Your answers are still here."
        elif status == 404:
            message = "We couldn't find this booking or property. Refresh the listing and retry, or start a new conversation."
        else:
            message = "I'm sorry, the property team is temporarily unavailable. Your answers are still here; please try again shortly."
        raise HTTPException(
            status_code=status,
            detail={
                "code": error.upstream_code or "CRM_BOOKING_REJECTED",
                "message": message,
            },
        ) from error
    if telegram_booking:
        logger.info("Telegram site-visit booking persisted.")
    else:
        logger.info(
            "Booking persisted: conversation=%s booking_id=%s property_id=%s duplicate=%s",
            payload.conversation_id,
            booking.get("id"),
            booking.get("property_id"),
            booking.get("duplicate"),
        )
    email_status = (booking.get("emailCommunication") or {}).get("status")
    email_message = (
        f"We've submitted the confirmation email to {payload.customer_email} for delivery."
        if email_status == "Submitted"
        else "Your booking is saved, but we couldn't submit the confirmation email. Our team will still contact you."
    )
    if booking.get("already_booked") and isinstance(booking.get("existing_booking"), dict):
        existing = booking["existing_booking"]
        existing_timezone = existing.get("timezone") or payload.timezone
        existing_visit_time = datetime.fromisoformat(
            str(existing["starts_at"]).replace("Z", "+00:00")
        ).astimezone(ZoneInfo(existing_timezone))
        confirmation = (
            "An active site visit is already linked to your verified customer record.\n\n"
            f"Property: {existing.get('property_name') or 'Property'}\n"
            f"Date: {existing_visit_time.strftime('%d %B %Y')}\n"
            f"Time: {existing_visit_time.strftime('%I:%M %p')} ({existing_timezone})\n"
            f"Status: {existing.get('status') or 'Pending Confirmation'}\n"
            f"Reference: {existing.get('reference') or existing.get('id')}"
        )
    elif payload.customer_requirements == "Site visit requested through Telegram." and property_snapshot:
        visit_time = datetime.fromisoformat(payload.starts_at.replace("Z", "+00:00")).astimezone(
            ZoneInfo(payload.timezone)
        )
        actual_property = booking.get("property") if isinstance(booking.get("property"), dict) else property_snapshot
        property_name = actual_property.get("name") or actual_property.get("property_name") or property_snapshot["property_name"]
        property_address = actual_property.get("full_address") or actual_property.get("location") or property_snapshot["location"]
        property_city = actual_property.get("city")
        if property_city and property_city not in property_address:
            property_address = f"{property_address}, {property_city}"
        property_price = actual_property.get("price", property_snapshot.get("price"))
        try:
            formatted_price = f"₹{float(property_price):,.0f}" if property_price is not None else "Not listed"
        except (TypeError, ValueError):
            formatted_price = "Not listed"
        booking_id = booking.get("reference") or booking.get("id") or "Request received"
        booking_date = booking.get("created_at")
        if booking_date:
            try:
                booking_date = datetime.fromisoformat(
                    str(booking_date).replace("Z", "+00:00")
                ).astimezone(ZoneInfo(TELEGRAM_TIMEZONE)).strftime("%d %B %Y")
            except ValueError:
                booking_date = "Recorded today"
        else:
            booking_date = "Recorded today"
        map_url = (
            f"https://www.google.com/maps/search/?api=1&query={quote(property_address)}"
            if property_address else None
        )
        employee_name = booking.get("assigned_to_name")
        employee_contact = booking.get("assigned_to_email")
        confirmation = (
            f"🏡 HAVEN — SITE VISIT REQUEST RECEIVED\n\n"
            f"Hello {payload.customer_name}!\n\n"
            f"Phone: {payload.phone}\n\n"
            "Your property site visit request has been received.\n\n"
            "Property Details:\n"
            f"- Property: {property_name}\n"
            f"- Property ID: {booking.get('source_property_id') or original_property_id}\n"
            f"- Type: {actual_property.get('property_type') or property_snapshot.get('property_type') or 'Not listed'}\n"
            f"- Address: {property_address or 'Not listed'}\n"
            f"- Price: {formatted_price}\n\n"
            "Booking Details:\n"
            f"- Booking ID: {booking_id}\n"
            f"- Booking Date: {booking_date}\n"
            f"- Site Visit Date: {visit_time.strftime('%d %B %Y')}\n"
            f"- Site Visit Time: {visit_time.strftime('%I:%M %p')} ({payload.timezone})\n"
            f"- Assigned Employee: {employee_name or 'Employee Assignment Pending'}\n"
            + (f"- Employee Contact: {employee_contact}\n" if employee_contact else "")
            + (f"\n📍 Property Map: {map_url}\n" if map_url else "")
            + "\nThe property team will contact you shortly. Thank you for choosing HAVEN!"
        )
    else:
        confirmation = (
            "Wonderful! Your site visit request has been successfully submitted!\n\n"
            f"{email_message}\n\n"
            "Would you like to know more about this property?\n\n"
            "I can help you with pricing, amenities, floor plans, nearby facilities and other property details."
        )
    saved_requirements = dict(enquiry.requirements or {})
    saved_requirements.pop("booking_draft", None)
    site_visit_workflow = dict(saved_requirements.get("site_visit_workflow") or {})
    site_visit_workflow.update(
        status="BOOKED",
        property_id=payload.property_id,
        property_source=payload.property_source,
        booking_id=booking.get("id") or booking.get("reference"),
        starts_at=payload.starts_at,
        timezone=payload.timezone,
    )
    saved_requirements["site_visit_workflow"] = site_visit_workflow
    enquiry.requirements = saved_requirements
    confirmation_message = ChatMessage(
        conversation_id=payload.conversation_id,
        role="model",
        content=confirmation,
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    enquiry.lead_status = "Site Visit Scheduled"
    db.add(confirmation_message)
    conversation.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.flush()
    queue_conversation_sync(db, conversation, enquiry, [confirmation_message])
    db.commit()
    return {"conversation_id": payload.conversation_id, "booking": booking, "message": confirmation}


@app.get("/api/chat/site-visit-bookings/availability")
def get_chat_site_visit_booking_availability(
    property_id: str = Query(min_length=1, max_length=100),
    property_source: Literal["LOCAL_AI", "CRM"] = Query(default="CRM"),
    starts_at: str = Query(min_length=1, max_length=40),
) -> dict:
    try:
        return check_crm_public_booking_availability(
            property_id,
            property_source,
            starts_at,
        )
    except CRMRequestError as error:
        raise HTTPException(
            status_code=503,
            detail="Site-visit availability is temporarily unavailable.",
        ) from error


@app.post("/api/chat/site-visit-bookings/request-human-chat")
def request_chat_site_visit_human_assistance(
    payload: ChatBookingHumanRequest,
) -> dict:
    try:
        return request_crm_booking_human_chat(
            payload.reference,
            payload.booking_token,
            payload.question,
        )
    except CRMRequestError as error:
        status = error.status if error.status and 400 <= error.status < 500 else 503
        message = "A confirmed booking linked to this chat is required." if status in {404, 409} else (
            "The property team is temporarily unavailable."
        )
        raise HTTPException(status_code=status, detail=message) from error


@app.get("/api/chat/telegram-booking-bot")
def get_chat_telegram_booking_bot() -> dict:
    try:
        return get_crm_telegram_bot_username()
    except CRMRequestError as error:
        raise HTTPException(
            status_code=503,
            detail="Telegram booking enquiry is temporarily unavailable.",
        ) from error


@app.post("/api/chat/site-visit-bookings/status")
def get_chat_site_visit_human_status(payload: ChatBookingHumanRequest) -> dict:
    try:
        return get_crm_booking_human_chat_status(payload.reference, payload.booking_token)
    except CRMRequestError as error:
        status = error.status if error.status and 400 <= error.status < 500 else 503
        raise HTTPException(
            status_code=status,
            detail="The team chat status is temporarily unavailable.",
        ) from error


@app.get("/api/customer-chat/messages")
def poll_customer_chat_messages(
    authorization: str | None = Header(default=None),
    after_id: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=100, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    scheme, separator, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not separator or CUSTOMER_SESSION_TOKEN_PATTERN.fullmatch(token) is None:
        raise HTTPException(status_code=401, detail="A valid customer chat session is required.")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    conversation = db.scalar(
        select(Conversation).where(
            Conversation.customer_session_token_hash == token_hash
        )
    )
    if conversation is None:
        raise HTTPException(
            status_code=401,
            detail="The customer chat session is invalid or expired.",
        )
    if conversation.crm_linked:
        _import_employee_history(db, conversation.id)
        get_crm_conversation_state(db, conversation.id)

    employee_messages = db.scalars(
        select(ChatMessage)
        .where(
            ChatMessage.conversation_id == conversation.id,
            ChatMessage.role == "employee",
        )
        .order_by(ChatMessage.id)
    ).all()
    if after_id:
        cursor_index = next(
            (
                index for index, message in enumerate(employee_messages)
                if after_id in {
                    message.external_id,
                    f"haven:{message.id}",
                    str(message.id),
                }
            ),
            None,
        )
        if cursor_index is not None:
            employee_messages = employee_messages[cursor_index + 1:]
    page = employee_messages[:limit]
    serialized_messages = [
        {
            "id": message.external_id or f"haven:{message.id}",
            "external_id": message.external_id,
            "role": "employee",
            "sender_name": message.sender_name,
            "content": message.content,
            "occurred_at": message.created_at.replace(
                tzinfo=timezone.utc
            ).isoformat().replace("+00:00", "Z"),
        }
        for message in page
    ]
    return {
        "success": True,
        "data": {
            "data": serialized_messages,
            "meta": {
                "has_more": len(employee_messages) > limit,
                "next_after_id": (
                    serialized_messages[-1]["id"]
                    if serialized_messages else after_id
                ),
            },
        },
    }


@app.get("/api/admin/dashboard", dependencies=[Depends(_admin_access)])
def dashboard(db: Session = Depends(get_db)) -> dict:
    enquiries = db.scalars(select(Enquiry).order_by(Enquiry.created_at.desc())).all()
    statuses = [item.lead_status for item in enquiries]
    return {
        "total_enquiries": len(enquiries),
        "new_enquiries": statuses.count("New"),
        "qualified_leads": statuses.count("Qualified"),
        "follow_up_required": statuses.count("Contacted"),
        "interested_customers": statuses.count("Site Visit Scheduled"),
        "recent_enquiries": [_enquiry_dict(item) for item in enquiries[:6]],
        "property_count": db.scalar(
            select(func.count()).select_from(Property).where(Property.is_demo.is_(False))
        ) or 0,
        "conversation_count": db.scalar(select(func.count()).select_from(Conversation)) or 0,
        "converted_leads": statuses.count("Converted"),
        "lead_pipeline": [
            {"status": status, "count": statuses.count(status)}
            for status in sorted(LEAD_STATUSES)
        ],
    }


@app.get("/api/admin/enquiries", dependencies=[Depends(_admin_access)])
def enquiries(db: Session = Depends(get_db)) -> list[dict]:
    records = db.scalars(select(Enquiry).order_by(Enquiry.created_at.desc())).all()
    return [_enquiry_dict(item) for item in records]


@app.patch("/api/admin/enquiries/{enquiry_id}/status", dependencies=[Depends(_admin_access)])
def update_lead_status(enquiry_id: int, payload: StatusUpdate, db: Session = Depends(get_db)) -> dict:
    if payload.status not in LEAD_STATUSES:
        raise HTTPException(status_code=422, detail=f"Status must be one of: {', '.join(sorted(LEAD_STATUSES))}.")
    enquiry = db.get(Enquiry, enquiry_id)
    if enquiry is None:
        raise HTTPException(status_code=404, detail="Enquiry not found.")
    enquiry.lead_status = payload.status
    db.commit()
    db.refresh(enquiry)
    return _enquiry_dict(enquiry)


@app.get("/api/admin/conversations", dependencies=[Depends(_admin_access)])
def conversations(db: Session = Depends(get_db)) -> list[dict]:
    items = db.scalars(select(Conversation).order_by(Conversation.updated_at.desc())).all()
    results = []
    for item in items:
        latest = db.scalar(select(ChatMessage).where(ChatMessage.conversation_id == item.id).order_by(ChatMessage.id.desc()).limit(1))
        results.append({
            "conversation_id": item.id,
            "customer_name": item.enquiry.customer_name if item.enquiry and item.enquiry.customer_name else "New customer",
            "message_count": len(item.messages),
            "last_message": latest.content if latest else "",
            "updated_at": item.updated_at.isoformat() if item.updated_at else None,
        })
    return results


@app.get("/api/admin/conversations/{conversation_id}", dependencies=[Depends(_admin_access)])
def conversation_history(conversation_id: str, db: Session = Depends(get_db)) -> dict:
    item = db.get(Conversation, conversation_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    messages = db.scalars(select(ChatMessage).where(ChatMessage.conversation_id == conversation_id).order_by(ChatMessage.id)).all()
    return {
        "conversation_id": conversation_id,
        "messages": [{
            "role": message.role,
            "sender_name": message.sender_name,
            "content": message.content,
            "channel": message.channel,
            "created_at": message.created_at.isoformat() if message.created_at else None,
        } for message in messages],
    }


def _paginated(items: list[dict], total: int, page: int, page_size: int) -> dict:
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": (total + page_size - 1) // page_size,
    }


@app.get("/api/admin/database/stats", dependencies=[Depends(_admin_access)])
def database_stats(db: Session = Depends(get_db)) -> dict:
    statuses = db.scalars(select(Enquiry.lead_status)).all()
    local_properties = db.scalars(select(Property)).all()
    demo_property_ids = {item.id for item in local_properties if item.is_demo}
    local_non_demo_ids = {item.id for item in local_properties if not item.is_demo}
    try:
        crm_inventory = search_crm_properties({}, include_unavailable=True)
    except RuntimeError as error:
        raise HTTPException(
            status_code=503,
            detail="Connected CRM property inventory is temporarily unavailable.",
        ) from error
    crm_property_ids = {
        item["property_id"]
        for item in (crm_inventory or {}).get("properties", [])
    }
    property_ids = demo_property_ids | local_non_demo_ids | crm_property_ids
    return {
        "total_properties": len(property_ids),
        "demo_total": len(demo_property_ids),
        "crm_total": len(crm_property_ids),
        "other_local_total": len(local_non_demo_ids - crm_property_ids),
        "total_enquiries": db.scalar(select(func.count()).select_from(Enquiry)) or 0,
        "total_conversations": db.scalar(select(func.count()).select_from(Conversation)) or 0,
        "new_leads": statuses.count("New"),
        "qualified_leads": statuses.count("Qualified"),
        "converted_leads": statuses.count("Converted"),
    }


@app.get("/api/admin/database/properties", dependencies=[Depends(_admin_access)])
def database_properties(
    q: str = "",
    location: str | None = None,
    transaction_type: Literal["sale", "rent"] | None = None,
    sort_by: Literal["created_at", "price", "name", "location", "bhk"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    statement = select(Property)
    if q.strip():
        pattern = f"%{q.strip()}%"
        statement = statement.where(
            Property.id.ilike(pattern)
            | Property.name.ilike(pattern)
            | Property.location.ilike(pattern)
            | Property.city.ilike(pattern)
            | Property.property_type.ilike(pattern)
            | Property.full_address.ilike(pattern)
        )
    if location:
        statement = statement.where(Property.location.ilike(f"%{location.strip()}%"))
    if transaction_type:
        statement = statement.where(Property.transaction_type == transaction_type)
    records = db.scalars(statement).all()
    items = [
        {
            **PropertyResponse.model_validate(item).model_dump(mode="json"),
            "rent": item.price if item.transaction_type == "rent" else None,
            "demo_data": item.is_demo,
            "source": "haven_demo" if item.is_demo else "local",
        }
        for item in records
    ]
    filters = {
        "q": q.strip() or None,
        "location": location,
        "transaction_type": transaction_type,
    }
    try:
        crm_inventory = search_crm_properties(filters, include_unavailable=True)
    except RuntimeError as error:
        raise HTTPException(
            status_code=503,
            detail="Connected CRM property inventory is temporarily unavailable.",
        ) from error
    if crm_inventory:
        items_by_id = {item["id"]: item for item in items}
        for property_item in crm_inventory["properties"]:
            mapped = {
                **property_item,
                "id": property_item["property_id"],
                "demo_data": False,
                "source": "crm",
                "rent": property_item["price"] if property_item.get("transaction_type") == "rent" else None,
            }
            items_by_id[mapped["id"]] = mapped
        items = list(items_by_id.values())

    def sort_key(item: dict) -> str | float:
        value = item.get(sort_by)
        if sort_by == "price":
            return float(value or 0)
        if sort_by == "bhk":
            return float(value or 0)
        if sort_by in {"name", "location"}:
            return str(value or "").casefold()
        return str(value or "")

    items.sort(key=sort_key, reverse=order == "desc")
    total = len(items)
    start = (page - 1) * page_size
    return _paginated(items[start:start + page_size], total, page, page_size)


@app.get("/api/admin/database/properties/{property_id}", dependencies=[Depends(_admin_access)])
def database_property_detail(property_id: str, db: Session = Depends(get_db)) -> dict:
    property_item = db.get(Property, property_id)
    if property_item is not None and not property_item.is_demo:
        return {
            **PropertyResponse.model_validate(property_item).model_dump(mode="json"),
            "rent": property_item.price if property_item.transaction_type == "rent" else None,
            "demo_data": False,
        }
    try:
        crm_inventory = search_crm_properties(
            {"property_id": property_id},
            include_unavailable=True,
        )
    except RuntimeError as error:
        raise HTTPException(
            status_code=503,
            detail="Connected CRM property inventory is temporarily unavailable.",
        ) from error
    if crm_inventory:
        property_record = next(
            (
                item for item in crm_inventory["properties"]
                if item["property_id"] == property_id
            ),
            None,
        )
        if property_record is not None:
            return {
                **property_record,
                "id": property_record["property_id"],
                "demo_data": False,
                "rent": property_record["price"] if property_record.get("transaction_type") == "rent" else None,
            }
    raise HTTPException(status_code=404, detail="Property not found.")


@app.get("/api/admin/database/enquiries", dependencies=[Depends(_admin_access)])
def database_enquiries(
    q: str = "",
    status: str | None = None,
    sort_by: Literal["created_at", "customer_name", "lead_status", "category"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    statement = select(Enquiry)
    if q.strip():
        pattern = f"%{q.strip()}%"
        statement = statement.where(
            Enquiry.customer_name.ilike(pattern)
            | Enquiry.email.ilike(pattern)
            | Enquiry.phone.ilike(pattern)
            | Enquiry.summary.ilike(pattern)
            | Enquiry.category.ilike(pattern)
        )
    if status:
        statement = statement.where(Enquiry.lead_status == status)
    total = db.scalar(select(func.count()).select_from(statement.subquery())) or 0
    sort_column = getattr(Enquiry, sort_by)
    statement = statement.order_by(sort_column.asc() if order == "asc" else sort_column.desc())
    records = db.scalars(statement.offset((page - 1) * page_size).limit(page_size)).all()
    return _paginated([_enquiry_dict(item) for item in records], total, page, page_size)


@app.get("/api/admin/database/enquiries/{enquiry_id}", dependencies=[Depends(_admin_access)])
def database_enquiry_detail(enquiry_id: int, db: Session = Depends(get_db)) -> dict:
    enquiry = db.get(Enquiry, enquiry_id)
    if enquiry is None:
        raise HTTPException(status_code=404, detail="Enquiry not found.")
    messages = db.scalars(
        select(ChatMessage).where(ChatMessage.conversation_id == enquiry.conversation_id).order_by(ChatMessage.id)
    ).all()
    return {
        **_enquiry_dict(enquiry),
        "messages": [
            {
                "role": item.role,
                "sender_name": item.sender_name,
                "content": item.content,
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
            for item in messages
        ],
    }


@app.get("/api/admin/database/conversations", dependencies=[Depends(_admin_access)])
def database_conversations(
    q: str = "",
    sort_by: Literal["updated_at", "created_at"] = "updated_at",
    order: Literal["asc", "desc"] = "desc",
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    db: Session = Depends(get_db),
) -> dict:
    statement = select(Conversation).options(
        selectinload(Conversation.messages),
        selectinload(Conversation.enquiry),
    )
    if q.strip():
        pattern = f"%{q.strip()}%"
        statement = statement.join(Enquiry, isouter=True).where(
            Conversation.id.ilike(pattern)
            | Enquiry.customer_name.ilike(pattern)
            | Enquiry.id.cast(String).ilike(pattern)
            | Conversation.messages.any(ChatMessage.content.ilike(pattern))
        )
    total = db.scalar(select(func.count()).select_from(statement.order_by(None).subquery())) or 0
    sort_column = getattr(Conversation, sort_by)
    conversations_page = db.scalars(
        statement.order_by(sort_column.asc() if order == "asc" else sort_column.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    rows = []
    for conversation in conversations_page:
        customer_id = conversation.enquiry.id if conversation.enquiry else None
        messages = conversation.messages
        last_user_index = next(
            (index for index in range(len(messages) - 1, -1, -1) if messages[index].role == "user"),
            None,
        )
        if last_user_index is None:
            continue
        message = messages[last_user_index]
        response = next(
            (candidate for candidate in messages[last_user_index + 1 :] if candidate.role == "model"),
            None,
        )
        rows.append(
            {
                "conversation_id": conversation.id,
                "customer_id": customer_id,
                "customer_message": message.content,
                "ai_response": response.content if response else "",
                "timestamp": message.created_at.isoformat() if message.created_at else None,
            }
        )
    return _paginated(rows, total, page, page_size)
