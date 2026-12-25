import re
from datetime import datetime
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from .agent import (
    haven_demo_listings_enabled,
    interpret_customer_turn,
    phrase_sales_messages,
    search_inventory,
)
from .models import Enquiry
from .sales_flow import (
    SalesTurn,
    _extract_contact,
    _extract_location,
    _extract_name,
    _extract_property_preferences,
    _intent_from_text,
    _callback_enquiry_payload,
    _deduplicate_cross_source_properties,
    _store_callback_enquiry,
    parse_callback_window,
)


GREETING = "GREETING"
COLLECT_NAME = "COLLECT_NAME"
COLLECT_LOCATION = "COLLECT_LOCATION"
IDENTIFY_INTENT = "IDENTIFY_INTENT"
COLLECT_PROPERTY_TYPE = "COLLECT_PROPERTY_TYPE"
COLLECT_SELLER_DETAILS = "COLLECT_SELLER_DETAILS"
SHOW_PROPERTIES = "SHOW_PROPERTIES"
CONNECT_TEAM = "CONNECT_TEAM"
SELECT_COMMUNICATION = "SELECT_COMMUNICATION"
LIVE_CHAT_HANDOVER = "LIVE_CHAT_HANDOVER"
PHONE_AVAILABILITY = "PHONE_CALLBACK_AVAILABILITY"
PHONE_CONTACT = "PHONE_CALLBACK_CONTACT_DETAILS"
PHONE_SUBMISSION = "PHONE_CALLBACK_SUBMISSION"
SITE_VISIT_BOOKING = "SITE_VISIT_BOOKING"
COMPLETED = "COMPLETED"

COMMUNICATION_ACTIONS: list[dict[str, str]] = []
PROPERTY_FOLLOWUP = (
    "Can I connect you with my colleague for a better understanding? "
    "You can reply ‘Live chat’, ‘Phone call’, or ‘Book a site visit’."
)
COMMUNICATION_CHOICE_PROMPT = "Would you prefer a live chat or a phone call?"
PROPERTY_FOLLOWUP_ACTIONS: list[dict[str, str]] = []
YES_NO_ACTIONS = [
    {"label": "Yes", "value": "Yes"},
    {"label": "No", "value": "No"},
]


def _text(text: str) -> str:
    return " ".join(str(text or "").strip().split())


def _valid_customer_name(value: Any) -> bool:
    return isinstance(value, str) and 2 <= len(value.strip()) <= 160


def _explicit_name_candidate(text: str) -> str | None:
    match = re.search(
        r"\b(?:my name is|name is|i am|i'm|this is|call me)\s+"
        r"([\w][\w.'’\-]*(?:\s+[\w][\w.'’\-]*){0,3})",
        text,
        re.IGNORECASE,
    )
    if not match:
        return None
    candidate = re.split(
        r"\b(?:and i|i want|i'm looking|looking|buy|sell|rent|in|near|from)\b|[,;]",
        match.group(1),
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    return " ".join(candidate.strip(" \t\r\n.,!?").split())


def _is_invalid_name_length_reply(text: str) -> bool:
    if (
        _is_greeting(text)
        or _is_phone_call(text)
        or _is_live_chat(text)
        or _is_site_visit(text)
        or _is_human_request(text)
        or _is_yes(text)
        or _is_no(text)
        or "@" in text
        or re.search(r"\d{7}", text)
    ):
        return False
    explicit_candidate = _explicit_name_candidate(text)
    if explicit_candidate:
        return not _valid_customer_name(explicit_candidate)
    words = re.findall(r"[A-Za-z][A-Za-z.'-]*", text)
    if not 1 <= len(words) <= 4 or any(
        word.casefold() in {
            "hi", "hello", "looking", "buy", "buying", "sell", "selling",
            "rent", "renting", "lease", "property", "properties", "apartment",
            "flat", "house", "home", "villa", "land", "plot", "commercial",
            "want", "need", "searching", "find", "for", "in", "near",
        }
        for word in words
    ):
        return False
    return not _valid_customer_name(" ".join(words))


def _plain_name(text: str) -> str | None:
    if (
        _is_greeting(text)
        or _is_phone_call(text)
        or _is_live_chat(text)
        or _is_site_visit(text)
        or _is_human_request(text)
        or _is_yes(text)
        or _is_no(text)
    ):
        return None


    explicit_candidate = _explicit_name_candidate(text)
    if explicit_candidate is not None:
        return explicit_candidate if _valid_customer_name(explicit_candidate) else None
    name = _extract_name(text, True)
    if name:
        return name if _valid_customer_name(name) else None
    words = re.findall(r"[A-Za-z][A-Za-z.'-]*", text)
    if 1 <= len(words) <= 4 and not any(
        word.casefold() in {
            "hi", "hello", "looking", "buy", "buying", "sell", "selling",
            "rent", "renting", "lease", "property", "properties", "apartment",
            "flat", "house", "home", "villa", "land", "plot", "commercial",
            "want", "need", "searching", "find", "for", "in", "near",
        }
        for word in words
    ):
        candidate = " ".join(words)
        return candidate if _valid_customer_name(candidate) else None
    return None


def _format_customer_name(name: str) -> str:
    return " ".join(part[:1].upper() + part[1:] for part in name.split())


def _plain_location(text: str) -> str | None:
    location = _extract_location(text, True)
    if location:
        return location
    cleaned = _text(text).strip(" ,.!?")
    cleaned = re.sub(r"\b(?:instead|please|for me)\b.*$", "", cleaned, flags=re.IGNORECASE).strip(" ,.!?")
    if cleaned and len(cleaned) <= 80 and re.fullmatch(r"[A-Za-z][A-Za-z0-9 .'-]*", cleaned):
        return cleaned
    return None


def _normalize_location(location: str | None) -> str | None:
    if not location:
        return None
    cleaned = re.sub(
        r"\b(?:instead|please|for me)\b.*$",
        "",
        str(location),
        flags=re.IGNORECASE,
    ).strip(" ,.!?")
    return cleaned or None


def _search_filters(requirements: dict[str, Any]) -> dict[str, Any]:
    intent = requirements.get("customer_intent")
    return {
        "location": requirements.get("location"),
        "transaction_type": "rent" if intent == "RENT" else "sale" if intent == "BUY" else None,
        "property_type": requirements.get("property_type"),
        "bhk": requirements.get("bhk"),
        "max_budget": requirements.get("budget"),
        "min_area": requirements.get("min_area"),
        "max_area": requirements.get("max_area"),
        "furnishing": requirements.get("furnishing"),
        "amenities": requirements.get("amenities"),
    }


def _search(db: Session, requirements: dict[str, Any]) -> dict[str, Any]:
    filters = _search_filters(requirements)
    inventory = search_inventory(
        db,
        filters,
        include_crm=True,
        include_demo=False,
    )
    if inventory.get("properties") or not haven_demo_listings_enabled():
        return inventory

    demo_inventory = search_inventory(
        db,
        filters,
        include_crm=False,
        include_demo=True,
    )
    demo_properties = demo_inventory.get("properties") or []
    if not demo_properties:
        return inventory

    return {
        **inventory,
        "properties": [
            {
                **item,
                "source_label": "Illustrative Sample",
                "availability": "Sample only - not verified",
            }
            for item in demo_properties
        ],
        "alternatives": [],
        "demo_total": demo_inventory.get("demo_total", len(demo_properties)),
        "demo_listings_enabled": True,
    }


def _property_actions(properties: list[dict[str, Any]]) -> list[dict[str, str]]:
    actions = []
    for property_item in properties:
        property_ref = property_item.get("property_ref")
        if property_ref:
            actions.append({
                "type": "property_selection",
                "label": f"Select {property_item.get('name') or 'property'}",
                "value": property_ref,
            })
    return actions


def _selected_property(requirements: dict[str, Any], property_ref: str | None) -> dict[str, Any] | None:
    if not property_ref:
        property_ref = requirements.get("selected_property_ref")
    for property_item in requirements.get("recommended_properties") or []:
        if property_item.get("property_ref") == property_ref:
            return property_item
    return None


def _transition_callback_state(workflow: dict[str, Any], state: str) -> None:
    history = workflow.get("state_history")
    if not isinstance(history, list):
        history = []
    if not history or history[-1] != state:
        history.append(state)
    workflow["state"] = state
    workflow["state_history"] = history[-12:]


def _prepare_callback_request(
    enquiry: Enquiry,
    requirements: dict[str, Any],
    timezone_name: str,
) -> None:
    workflow = dict(requirements.get("callback_workflow") or {})
    request_id = workflow.get("request_id") or str(uuid4())
    requirements["preferred_callback_timezone"] = (
        requirements.get("preferred_callback_timezone") or timezone_name
    )
    workflow.update({
        "request_id": request_id,
        "status": "SUBMITTING",
        "preferred_callback_date": requirements.get("preferred_callback_date"),
        "preferred_callback_time": requirements.get("preferred_callback_time"),
        "preferred_callback_at": requirements.get("preferred_callback_at"),
        "timezone": requirements["preferred_callback_timezone"],
        "communication_type": "phone_call",
        "request_status": "pending_callback",
    })
    _transition_callback_state(workflow, "submitting_callback")
    requirements["callback_workflow"] = workflow
    requirements["callback_status"] = "SUBMITTING"
    requirements["callback_requested"] = True
    requirements["communication_type"] = "phone_call"
    sales_flow = dict(requirements.get("sales_assistant") or {})
    sales_flow.update(
        status="active",
        step="callback_submission",
        crm_sync_status="pending",
    )
    requirements["sales_assistant"] = sales_flow
    callback = _callback_enquiry_payload(enquiry, requirements, "SUBMITTING")
    callback.update({
        "communication_type": "phone_call",
        "request_status": "pending_callback",
    })
    _store_callback_enquiry(requirements, callback)


def _begin_callback_draft(
    requirements: dict[str, Any],
    flow: dict[str, Any],
    timezone_name: str,
) -> None:
    previous = dict(requirements.get("callback_workflow") or {})
    if previous.get("state") not in {
        "awaiting_callback_datetime",
        "awaiting_callback_phone",
        "awaiting_callback_email",
        "awaiting_callback_name",
        "submitting_callback",
    }:
        previous = {}
    previous.update({
        "request_id": previous.get("request_id") or str(uuid4()),
        "status": "COLLECTING",
        "communication_type": "phone_call",
        "timezone": requirements.get("preferred_callback_timezone") or timezone_name,
    })
    _transition_callback_state(previous, "awaiting_callback_datetime")
    requirements["callback_workflow"] = previous
    requirements["callback_status"] = "COLLECTING"
    requirements["communication_type"] = "phone_call"
    requirements.pop("callback_requested", None)
    flow["state"] = PHONE_AVAILABILITY
    flow["communication"] = "PHONE_CALL"
    requirements["universal_chat"] = flow


def _valid_callback_phone(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"\+91[6-9]\d{9}", value))


def _valid_callback_email(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(
        r"[^@\s]+@[^@\s]+\.[^@\s]+",
        value,
    ))


def _collect_callback_draft(
    enquiry: Enquiry,
    requirements: dict[str, Any],
    flow: dict[str, Any],
    text: str,
    timezone_name: str,
    *,
    now: datetime | None,
) -> SalesTurn:
    workflow = dict(requirements.get("callback_workflow") or {})
    state = workflow.get("state") or "awaiting_callback_datetime"
    if not workflow.get("request_id"):
        workflow["request_id"] = str(uuid4())
    requirements["communication_type"] = "phone_call"
    requirements["preferred_callback_timezone"] = (
        requirements.get("preferred_callback_timezone")
        or workflow.get("timezone")
        or timezone_name
    )

    if enquiry.phone and "phone" not in requirements:
        requirements["phone"] = enquiry.phone
    if enquiry.email and "email" not in requirements:
        requirements["email"] = enquiry.email

    if state == "awaiting_callback_name":
        name = _plain_name(text)
        if not name:
            return SalesTurn(
                message=(
                    "Please provide your full name (2 to 160 characters)."
                    if _is_invalid_name_length_reply(text)
                    else "May I know your name, please?"
                )
            )
        requirements["customer_name"] = name
        enquiry.customer_name = name

    contact = _extract_contact(
        text,
        awaiting_phone=not _valid_callback_phone(requirements.get("phone")),
        awaiting_email=False,
    )
    if contact.get("phone"):
        requirements["phone"] = contact["phone"]
        enquiry.phone = contact["phone"]
    if contact.get("email"):
        requirements["email"] = contact["email"]
        enquiry.email = contact["email"]
    if _valid_callback_phone(requirements.get("phone")):
        enquiry.phone = requirements["phone"]
    if _valid_callback_email(requirements.get("email")):
        enquiry.email = requirements["email"]

    parsed = parse_callback_window(
        text,
        requirements["preferred_callback_timezone"],
        existing_date=requirements.get("preferred_callback_date"),
        existing_time=requirements.get("preferred_callback_time"),
        now=now,
    )
    if parsed.get("date"):
        requirements["preferred_callback_date"] = parsed["date"]
    if parsed.get("time"):
        requirements["preferred_callback_time"] = parsed["time"]
    if parsed.get("at"):
        requirements["preferred_callback_at"] = parsed["at"]

    if parsed.get("clarification"):
        workflow.update(
            status="COLLECTING",
            preferred_callback_date=requirements.get("preferred_callback_date"),
            preferred_callback_time=requirements.get("preferred_callback_time"),
            timezone=requirements["preferred_callback_timezone"],
        )
        _transition_callback_state(workflow, "awaiting_callback_datetime")
        requirements["callback_workflow"] = workflow
        flow["state"] = PHONE_AVAILABILITY
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        if not requirements.get("preferred_callback_date") and not requirements.get("preferred_callback_time"):
            message = (
                "When would be a convenient date and time for our colleague to call you?"
                if state == "awaiting_callback_datetime"
                else parsed["clarification"]
            )
        else:
            message = parsed["clarification"]
        return SalesTurn(message=message)

    callback_at = requirements.get("preferred_callback_at")
    if not callback_at or not requirements.get("preferred_callback_date") or not requirements.get("preferred_callback_time"):
        workflow.update(status="COLLECTING")
        _transition_callback_state(workflow, "awaiting_callback_datetime")
        requirements["callback_workflow"] = workflow
        flow["state"] = PHONE_AVAILABILITY
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        return SalesTurn(
            message="When would be a convenient date and time for our colleague to call you?"
        )

    phone_valid = _valid_callback_phone(requirements.get("phone"))
    email_valid = _valid_callback_email(requirements.get("email"))
    if not phone_valid:
        workflow.update(status="COLLECTING")
        _transition_callback_state(workflow, "awaiting_callback_phone")
        requirements["callback_workflow"] = workflow
        flow["state"] = PHONE_CONTACT
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        if state == "awaiting_callback_phone" and text.strip() and contact.get("phone_invalid"):
            return SalesTurn(message="Please provide a valid phone number.")
        return SalesTurn(message="Thank you. May I have your phone number, please?")
    if not email_valid:
        workflow.update(status="COLLECTING")
        _transition_callback_state(workflow, "awaiting_callback_email")
        requirements["callback_workflow"] = workflow
        flow["state"] = PHONE_CONTACT
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        if state == "awaiting_callback_email" and text.strip() and not contact.get("email"):
            return SalesTurn(message="Please provide a valid email address.")
        return SalesTurn(message="May I have your email address, please?")

    customer_name = (enquiry.customer_name or requirements.get("customer_name") or "").strip()
    if not customer_name:
        workflow.update(status="COLLECTING")
        _transition_callback_state(workflow, "awaiting_callback_name")
        requirements["callback_workflow"] = workflow
        flow["state"] = PHONE_CONTACT
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        return SalesTurn(message="Please provide your full name (2 to 160 characters).")

    _prepare_callback_request(enquiry, requirements, timezone_name)
    workflow = dict(requirements.get("callback_workflow") or {})
    _transition_callback_state(workflow, "submitting_callback")
    requirements["callback_workflow"] = workflow
    flow["state"] = PHONE_SUBMISSION
    requirements["universal_chat"] = flow
    enquiry.requirements = requirements
    return SalesTurn(
        message="I’m submitting your callback request to the property team.",
        should_sync=True,
    )


def _is_greeting(text: str) -> bool:
    return bool(re.fullmatch(
        r"\s*(?:hi|hello|hey|good (?:morning|afternoon|evening))(?:\s+there)?[!?., ]*",
        text,
        re.IGNORECASE,
    ))


def _is_human_request(text: str) -> bool:
    return bool(re.search(
        r"\b(?:speak|talk|connect|contact|hand ?over)\b.{0,40}\b(?:someone|person|employee|colleague|team|specialist|consultant|human|agent)\b"
        r"|^.{0,30}\b(?:live chat|callback|call me)\b",
        text,
        re.IGNORECASE,
    ))


def _is_colleague_acceptance(text: str) -> bool:
    return bool(re.search(
        r"\b(?:ok(?:ay)?|sure|yes|please)\b.{0,40}\bconnect\b.{0,30}\bcolleague\b"
        r"|\b(?:can|could|would)\s+you\s+(?:please\s+)?connect\b.{0,35}\bcolleague\b"
        r"|\bconnect\s+(?:me\s+)?with\s+(?:my|your|a|the)?\s*colleague\b",
        text,
        re.IGNORECASE,
    ))


def _is_live_chat(text: str) -> bool:
    return bool(re.search(r"\b(?:live\s*chat|chat)\b", text, re.IGNORECASE))


def _is_phone_call(text: str) -> bool:
    return bool(re.search(r"\b(?:phone\s*call{1,2}|call|callback)\b", text, re.IGNORECASE))


def _is_site_visit(text: str) -> bool:
    return bool(re.search(
        r"\b(?:site[\s-]?visit|property visit|book(?:ing)? (?:a )?visit|"
        r"book (?:this|the) (?:property|listing)|"
        r"schedule.{0,20}visit|arrange.{0,20}visit)\b",
        text,
        re.IGNORECASE,
    ))


def _is_property_details(text: str) -> bool:
    return bool(re.search(
        r"\b(?:tell me more|view details|property details|listing details|more details|show details|"
        r"know more about (?:these |the )?properties)\b",
        text,
        re.IGNORECASE,
    ))


def _is_no(text: str) -> bool:
    return bool(re.fullmatch(r"\s*(?:no|nope|not now|no thanks|nothing)\b[.! ]*", text, re.IGNORECASE))


def _is_yes(text: str) -> bool:
    return bool(re.fullmatch(r"\s*(?:yes|yeah|yep|sure|please|yes please)\b[.! ]*", text, re.IGNORECASE))


def _advance_universal_chat_rules(
    db: Session,
    enquiry: Enquiry,
    message: str,
    timezone_name: str,
    *,
    selected_property_ref: str | None = None,
    now: datetime | None = None,
) -> SalesTurn | None:
    text = _text(message)
    requirements = dict(enquiry.requirements or {})
    flow = dict(requirements.get("universal_chat") or {})
    state = flow.get("state") or GREETING
    if state == LIVE_CHAT_HANDOVER:
        if requirements.get("recommended_properties"):
            state = SHOW_PROPERTIES
        elif requirements.get("customer_name"):
            state = IDENTIFY_INTENT
        else:
            state = COLLECT_NAME
        flow["state"] = state
        requirements.pop("live_chat_requested", None)
    sales_assistant = requirements.get("sales_assistant") or {}
    if (
        state not in {GREETING, COLLECT_NAME}
        and not requirements.get("customer_name")
        and isinstance(sales_assistant, dict)
        and sales_assistant.get("step") == "name"
    ):
        state = COLLECT_NAME
        flow["state"] = state

    if selected_property_ref:
        requirements["selected_property_ref"] = selected_property_ref
        for property_item in requirements.get("recommended_properties") or []:
            if property_item.get("property_ref") == selected_property_ref:
                requirements["selected_property_id"] = property_item.get("property_id")
                requirements["interested_property_ids"] = [property_item.get("property_id")]
                break
        selected = _selected_property(requirements, selected_property_ref)
        if selected and re.search(r"\b(?:select|selected|choose|chosen)\b", text, re.IGNORECASE):
            flow["state"] = SHOW_PROPERTIES
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(
                message=f"I've noted {selected.get('name') or 'this property'} as your selected property.",
                properties=[selected],
                actions=_property_actions([selected]),
            )

    if requirements.get("customer_name"):
        if _valid_customer_name(requirements["customer_name"]):
            enquiry.customer_name = requirements["customer_name"]
        else:
            requirements.pop("customer_name", None)
            enquiry.customer_name = None
    elif enquiry.customer_name:
        if _valid_customer_name(enquiry.customer_name):
            requirements["customer_name"] = enquiry.customer_name
        else:
            enquiry.customer_name = None
    if enquiry.phone:
        requirements["phone"] = enquiry.phone
    if enquiry.email:
        requirements["email"] = enquiry.email

    callback_workflow = dict(requirements.get("callback_workflow") or {})
    callback_state = callback_workflow.get("state")
    if callback_state in {
        "awaiting_callback_datetime",
        "awaiting_callback_phone",
        "awaiting_callback_email",
        "awaiting_callback_name",
    } or flow.get("state") in {PHONE_AVAILABILITY, PHONE_CONTACT}:
        if callback_state not in {
            "awaiting_callback_datetime",
            "awaiting_callback_phone",
            "awaiting_callback_email",
            "awaiting_callback_name",
        }:
            _begin_callback_draft(requirements, flow, timezone_name)
        return _collect_callback_draft(
            enquiry,
            requirements,
            flow,
            text,
            timezone_name,
            now=now,
        )

    callback_status = callback_workflow.get("status")
    callback_is_pending = callback_status in {"PENDING_ASSIGNMENT", "RECORDED"}
    callback_followup_already_handled = (
        state == COMPLETED and callback_is_pending
    )
    if requirements.get("callback_requested") and not callback_followup_already_handled:
        if callback_is_pending and _is_no(text):
            flow["state"] = COMPLETED
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(message="Thanks for contacting HAVEN. Have a lovely day!")
        if callback_is_pending and _is_yes(text):
            flow["state"] = COMPLETED
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(message="Of course! What else can I help you with?")
        if (
            callback_status is None
            and _valid_callback_phone(requirements.get("phone") or enquiry.phone)
            and _valid_callback_email(requirements.get("email") or enquiry.email)
            and requirements.get("preferred_callback_date")
            and requirements.get("preferred_callback_time")
            and requirements.get("preferred_callback_at")
            and (enquiry.customer_name or requirements.get("customer_name"))
        ):
            _prepare_callback_request(enquiry, requirements, timezone_name)
            flow["state"] = PHONE_SUBMISSION
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(
                message="I’m submitting your callback request to the property team.",
                should_sync=True,
            )
        if callback_status == "ASSIGNED":
            employee_name = callback_workflow.get("assigned_employee_name")
            preferred = callback_workflow.get("preferred_callback") or {}
            callback_date = preferred.get("date") or requirements.get("preferred_callback_date")
            callback_time = preferred.get("time") or requirements.get("preferred_callback_time")
            assigned_to = (
                f"{employee_name} has been assigned to assist you."
                if employee_name
                else "A colleague has been assigned to assist you."
            )
            if callback_date and callback_time:
                assigned_to += (
                    f" Your requested callback time is {callback_date} at {callback_time} "
                    f"({preferred.get('timezone') or requirements.get('preferred_callback_timezone') or 'Asia/Kolkata'}); "
                    "it has not yet been confirmed."
                )
            return SalesTurn(message=assigned_to)
        if callback_state == "callback_confirmed" or callback_status == "CONFIRMED":
            return SalesTurn(message="Your colleague has confirmed the callback time.")
        if callback_status in {"PENDING_ASSIGNMENT", "RECORDED"}:
            return SalesTurn(
                message=(
                    "Your callback request has been submitted and is awaiting employee assignment "
                    "and callback confirmation."
                )
            )
        if callback_status == "RETRY_REQUIRED" and re.search(
            r"\b(?:retry|try again|resubmit)\b",
            text,
            re.IGNORECASE,
        ):
            _prepare_callback_request(enquiry, requirements, timezone_name)
            requirements["callback_workflow"]["state"] = "submitting_callback"
            flow["state"] = PHONE_SUBMISSION
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(
                message="I’m retrying your callback request submission.",
                should_sync=True,
            )
        if callback_status in {"SUBMITTING", "RETRY_REQUIRED"}:
            return SalesTurn(
                message="Your callback request is being submitted. I’ll update you when the property team receives it."
            )

    awaiting_name = state in {GREETING, COLLECT_NAME}
    name = _plain_name(text) if awaiting_name else _extract_name(text, False)
    if name:
        name = _format_customer_name(name)
        requirements["customer_name"] = name
        enquiry.customer_name = name

    intent, customer_type, transaction_type = _intent_from_text(text)
    if intent:
        requirements["customer_intent"] = intent
        requirements["customer_type"] = customer_type
        requirements["transaction_type"] = transaction_type

    location = None if _is_phone_call(text) else _extract_location(text, False)
    if (
        location is None
        and state == COLLECT_LOCATION
        and intent is None
        and not name
        and not _is_phone_call(text)
        and not re.search(
            r"\b(?:want|need|looking|searching|find|buy|buying|sell|selling|rent|rental|renting|lease|"
            r"property|properties|home|house|apartment|flat|villa|plot|land|commercial|bhk|budget)\b",
            text,
            re.IGNORECASE,
        )
        and not re.search(
            r"\b(?:lakhs?|crores?|under|below|up to|budget)\b",
            text,
            re.IGNORECASE,
        )
    ):
        location = _plain_location(text)
    if location:
        requirements["location"] = _normalize_location(location)

    preferences = _extract_property_preferences(text, current_step=None)
    for key in (
        "property_type",
        "bhk",
        "budget",
        "min_area",
        "max_area",
        "furnishing",
        "amenities",
        "additional_requirements",
    ):
        if key in preferences:
            requirements[key] = preferences[key]
    if intent == "SELL" and "budget" in preferences:
        requirements["seller_expected_price"] = preferences["budget"]
    if preferences.get("property_type_flexible"):
        requirements.pop("property_type", None)
    if preferences.get("bhk_flexible"):
        requirements.pop("bhk", None)
    if preferences.get("budget_flexible"):
        requirements.pop("budget", None)

    if _is_greeting(text):
        if state == GREETING:
            flow["state"] = COLLECT_NAME
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(
                message="Hi! Welcome to HAVEN. How can I help you today?",
                followup_message="May I know your name, please?",
            )
        if state == COLLECT_NAME:
            return SalesTurn(message="May I know your name, please?")
        if state == SHOW_PROPERTIES:
            return SalesTurn(
                message=(
                    "Hi again! Would you like details about the properties above, "
                    "to connect with a colleague, or to book a site visit?"
                ),
                actions=PROPERTY_FOLLOWUP_ACTIONS,
            )
        return None

    if _is_property_details(text):
        property_item = _selected_property(requirements, selected_property_ref)
        if property_item:
            details = [
                *(
                    ["Illustrative sample listing only; availability is not verified."]
                    if property_item.get("demo_data") is True
                    else []
                ),
                f"Property: {property_item.get('name') or 'Property'}",
                f"Location: {property_item.get('location') or property_item.get('city') or 'Not listed'}",
                f"Type: {property_item.get('property_type') or 'Not listed'}",
            ]
            if property_item.get("bhk"):
                details.append(f"Configuration: {property_item['bhk']} BHK")
            if property_item.get("price") is not None:
                details.append(f"Price: ₹{float(property_item['price']):,.0f}")
            if property_item.get("square_feet"):
                details.append(f"Area: {property_item['square_feet']} sq ft")
            if property_item.get("amenities"):
                details.append("Amenities: " + ", ".join(property_item["amenities"]))
            flow["state"] = SHOW_PROPERTIES
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(message="\n".join(details))
        if requirements.get("recommended_properties"):
            return SalesTurn(
                message="Which property would you like to know more about? You can select one of the property cards above."
            )
        return SalesTurn(message="I can help with property details once we find some matching listings.")

    if _is_site_visit(text):
        recommended_properties = requirements.get("recommended_properties") or []
        if recommended_properties and all(
            item.get("demo_data") is True for item in recommended_properties
        ):
            flow["state"] = SHOW_PROPERTIES
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(
                message=(
                    "These are illustrative samples and cannot be booked for a site visit. "
                    "Would you like me to connect you with a colleague or search another area?"
                ),
                actions=[{
                    "label": "Connect with a Colleague",
                    "value": "Connect with a Colleague",
                }],
            )
        flow["state"] = SITE_VISIT_BOOKING
        requirements["universal_chat"] = flow
        requirements["site_visit_workflow"] = {"status": "SEARCHING"}
        enquiry.requirements = requirements
        selected = _selected_property(requirements, selected_property_ref)
        if selected:
            return SalesTurn(
                message="Sure! When would you like to visit this property?",
            )
        name = requirements.get("customer_name")
        return SalesTurn(
            message=(
                f"Absolutely, {name}! Which property would you like to visit?"
                if name
                else "Which property would you like to visit?"
            ),
        )

    if _is_phone_call(text) or re.search(r"\bphone\b", text, re.IGNORECASE):
        _begin_callback_draft(requirements, flow, timezone_name)
        enquiry.requirements = requirements
        return _collect_callback_draft(
            enquiry,
            requirements,
            flow,
            text,
            timezone_name,
            now=now,
        )

    if _is_human_request(text) and not _is_live_chat(text) and not _is_phone_call(text):
        flow["state"] = SELECT_COMMUNICATION
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        return SalesTurn(
            message=(
                COMMUNICATION_CHOICE_PROMPT
                if _is_colleague_acceptance(text)
                else PROPERTY_FOLLOWUP
            ),
        )

    if _is_live_chat(text):
        flow["state"] = LIVE_CHAT_HANDOVER
        flow["communication"] = "LIVE_CHAT"
        requirements["universal_chat"] = flow
        requirements["live_chat_status"] = "WAITING"
        requirements["live_chat_requested"] = True
        enquiry.requirements = requirements
        name = requirements.get("customer_name")
        return SalesTurn(
            message=(
                f"Sure, {name}! I'll connect you with an available property consultant. "
                "Please wait while we connect you."
                if name
                else "I'll connect you with an available property consultant. Please wait while we connect you."
            ),
            should_sync=True,
            should_handoff=True,
        )

    if state == COLLECT_NAME:
        if not name:
            requirements["universal_chat"] = flow
            requirements["sales_assistant"] = {
                **dict(requirements.get("sales_assistant") or {}),
                "status": "active",
                "step": "name",
            }
            enquiry.requirements = requirements
            return SalesTurn(
                message=(
                    "Please provide your full name (2 to 160 characters)."
                    if _is_invalid_name_length_reply(text)
                    else "May I know your name, please?"
                )
            )

    if state == COLLECT_LOCATION:
        location = _normalize_location(location)
        if location:
            requirements["location"] = location
        elif not requirements.get("location"):
            flow["state"] = COLLECT_LOCATION
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(message="Which location are you interested in?")

    if not requirements.get("customer_name") and state not in {PHONE_AVAILABILITY, PHONE_CONTACT, LIVE_CHAT_HANDOVER}:
        flow["state"] = COLLECT_NAME
        requirements["universal_chat"] = flow
        requirements["sales_assistant"] = {
            **dict(requirements.get("sales_assistant") or {}),
            "status": "active",
            "step": "name",
        }
        enquiry.requirements = requirements
        return SalesTurn(message="May I know your name, please?")

    if not requirements.get("customer_intent"):
        flow["state"] = IDENTIFY_INTENT
        name = requirements.get("customer_name")
        location = requirements.get("location")
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        return SalesTurn(
            message=(
                f"Nice to meet you, {name}! Are you looking to buy, sell or rent in {location}?"
                if location
                else f"Nice to meet you, {name}! Are you looking to buy, sell, or rent a property?"
            )
        )

    if not requirements.get("location"):
        flow["state"] = COLLECT_LOCATION
        name = requirements.get("customer_name")
        requirements["universal_chat"] = flow
        requirements["sales_assistant"] = {
            **dict(requirements.get("sales_assistant") or {}),
            "status": "active",
            "step": "location",
        }
        enquiry.requirements = requirements
        return SalesTurn(
            message=(
                f"Sure, {name}! Which location or area are you interested in?"
                if name
                else "Which location or area are you interested in?"
            )
        )

    intent = requirements["customer_intent"]
    if intent == "SELL":
        if not requirements.get("property_type"):
            flow["state"] = COLLECT_SELLER_DETAILS
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(message="What type of property are you looking to sell?")
        if not requirements.get("seller_expected_price"):
            flow["state"] = COLLECT_SELLER_DETAILS
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(message="What is your expected selling price?")
        flow["state"] = CONNECT_TEAM
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        return SalesTurn(
            message="Thank you. Would you like me to connect you with my colleague for a better understanding?",
            followup_actions=YES_NO_ACTIONS,
        )

    if state in {SELECT_COMMUNICATION, CONNECT_TEAM}:
        if _is_no(text):
            flow["state"] = COMPLETED
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(message="No problem. You can continue exploring properties or ask me about a listing.")
        if _is_yes(text):
            flow["state"] = SELECT_COMMUNICATION
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(
                message=COMMUNICATION_CHOICE_PROMPT,
                actions=COMMUNICATION_ACTIONS,
            )

    if state == SHOW_PROPERTIES and _is_yes(text):
        flow["state"] = SELECT_COMMUNICATION
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        return SalesTurn(message=COMMUNICATION_CHOICE_PROMPT)

    if state == SELECT_COMMUNICATION:
        if _is_live_chat(text):
            flow["state"] = LIVE_CHAT_HANDOVER
            flow["communication"] = "LIVE_CHAT"
            requirements["live_chat_requested"] = True
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(
                message="Sure! I'm connecting you with our team. One of our colleagues will assist you shortly.",
                should_sync=True,
                should_handoff=True,
            )
        if _is_phone_call(text):
            _begin_callback_draft(requirements, flow, timezone_name)
            enquiry.requirements = requirements
            return _collect_callback_draft(
                enquiry,
                requirements,
                flow,
                text,
                timezone_name,
                now=now,
            )
        return SalesTurn(
            message=COMMUNICATION_CHOICE_PROMPT,
            actions=COMMUNICATION_ACTIONS,
        )

    if intent in {"BUY", "RENT"}:
        filters = _search_filters(requirements)
        search_key = repr(sorted((key, value) for key, value in filters.items() if value is not None))
        if flow.get("state") == SHOW_PROPERTIES and flow.get("search_key") == search_key:
            if state == SHOW_PROPERTIES:
                if requirements.get("recommended_properties"):
                    return SalesTurn(
                        message=(
                            "I've already shared the matching properties above. "
                            "Would you like details, a colleague, or a site visit?"
                        ),
                        actions=PROPERTY_FOLLOWUP_ACTIONS,
                    )
                return SalesTurn(
                    message=(
                        "I couldn't find matching properties in the live CRM inventory. "
                        "Would you like to change the location or requirements?"
                    ),
                    actions=[
                        {"label": "Change location", "value": "Change location"},
                        {"label": "Connect with a Colleague", "value": "Connect with a Colleague"},
                    ],
                )

        inventory = _search(db, requirements)
        properties = _deduplicate_cross_source_properties(inventory.get("properties") or [])[:4]
        if inventory.get("crm_status") != "connected" and not properties:
            flow["state"] = COMPLETED
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(
                message="Property listings are temporarily unavailable. I can connect you with my colleague instead.",
                actions=COMMUNICATION_ACTIONS,
            )
        if not properties:
            alternatives = _deduplicate_cross_source_properties(
                inventory.get("alternatives") or [],
            )[:4]
            flow["state"] = SHOW_PROPERTIES
            flow["search_key"] = search_key
            requirements["universal_chat"] = flow
            requirements["recommended_properties"] = alternatives
            requirements["interested_property_ids"] = []
            requirements["site_visit_workflow"] = {"status": "PROPERTY_SELECTED"} if alternatives else {"status": "SEARCHING"}
            enquiry.requirements = requirements
            if alternatives:
                return SalesTurn(
                    message="I couldn't find an exact match, but here are other available listings.",
                    properties=alternatives,
                    actions=_property_actions(alternatives),
                    followup_message=PROPERTY_FOLLOWUP,
                    followup_actions=PROPERTY_FOLLOWUP_ACTIONS,
                )
            return SalesTurn(
                message="I couldn't find matching properties in the live CRM inventory. Would you like to change the location or requirements?",
                actions=[
                    {"label": "Change location", "value": "Change location"},
                        {"label": "Speak to a property consultant", "value": "Speak to a property consultant"},
                ],
            )

        flow["state"] = SHOW_PROPERTIES
        flow["search_key"] = search_key
        requirements["universal_chat"] = flow
        requirements["recommended_properties"] = properties
        requirements["interested_property_ids"] = [
            item.get("property_id") for item in properties if item.get("property_id")
        ]
        requirements["interested_property_refs"] = [
            item.get("property_ref") for item in properties if item.get("property_ref")
        ]
        demo_only = all(item.get("demo_data") is True for item in properties)
        requirements["site_visit_workflow"] = {
            "status": "SAMPLES_SHOWN" if demo_only else "PROPERTY_SELECTED"
        }
        enquiry.requirements = requirements
        location_text = requirements.get("location")
        if demo_only:
            inventory_status = inventory.get("crm_status")
            if inventory_status == "unavailable":
                inventory_message = "The live CRM inventory is temporarily unavailable"
            elif inventory_status == "not_configured":
                inventory_message = "The live CRM inventory isn't connected"
            else:
                inventory_message = "I couldn't find matching live CRM properties"
            sample_message = (
                f"{inventory_message} in {location_text}. These are illustrative sample listings only; "
                "their availability is not verified."
            )
            return SalesTurn(
                message=sample_message,
                properties=properties[:50],
                actions=_property_actions(properties[:50]),
                followup_message=(
                    f"{PROPERTY_FOLLOWUP} These sample listings cannot be booked for a site visit."
                ),
                followup_actions=PROPERTY_FOLLOWUP_ACTIONS,
            )
        return SalesTurn(
            message=(
                f"Certainly, {requirements['customer_name']}! "
                f"Let me find properties available in {location_text}."
            ),
            properties=properties[:50],
            actions=_property_actions(properties[:50]),
            followup_message=PROPERTY_FOLLOWUP,
            followup_actions=PROPERTY_FOLLOWUP_ACTIONS,
        )

    return None


def advance_universal_chat(
    db: Session,
    enquiry: Enquiry,
    text: str,
    timezone_name: str,
    *,
    now: datetime | None = None,
    selected_property_ref: str | None = None,
) -> SalesTurn | None:
    interpretation = interpret_customer_turn(text)
    rules_text = text
    language = "English"
    if interpretation:
        language = interpretation.get("language", "English")
        normalized = interpretation.get("normalized_english")
        if isinstance(normalized, str) and normalized.strip():
            rules_text = normalized.strip()
        facts = interpretation.get("fields") or {}
        requirements = dict(enquiry.requirements or {})
        fact_fields = {
            "customer_name",
            "customer_intent",
            "location",
            "property_type",
            "bhk",
            "budget",
            "budget_flexible",
            "property_type_flexible",
            "bhk_flexible",
        }
        for key in fact_fields:
            if key in facts:
                if key == "customer_name" and not _valid_customer_name(facts[key]):
                    continue
                requirements[key] = facts[key]
        if _valid_customer_name(facts.get("customer_name")):
            enquiry.customer_name = facts["customer_name"]
        if facts.get("phone") and _valid_callback_phone(facts["phone"]):
            requirements["phone"] = facts["phone"]
            enquiry.phone = facts["phone"]
        if facts.get("email") and _valid_callback_email(facts["email"]):
            requirements["email"] = facts["email"]
            enquiry.email = facts["email"]
        if facts.get("callback_intent") is True and not rules_text.strip():
            rules_text = "phone call"
        elif facts.get("live_chat_intent") is True and not rules_text.strip():
            rules_text = "live chat"
        elif facts.get("site_visit_intent") is True and not rules_text.strip():
            rules_text = "site visit"
        enquiry.requirements = requirements
        if interpretation.get("is_side_question") and not any(
            key in facts
            for key in (
                "customer_name",
                "customer_intent",
                "location",
                "property_type",
                "bhk",
                "budget",
                "callback_intent",
                "live_chat_intent",
                "site_visit_intent",
            )
        ):
            return None

    turn = _advance_universal_chat_rules(
        db,
        enquiry,
        rules_text,
        timezone_name,
        now=now,
        selected_property_ref=selected_property_ref,
    )
    if turn and language in {"Tamil", "Tanglish"}:
        message_slots = [turn.message]
        if turn.followup_message:
            message_slots.append(turn.followup_message)
        phrased = phrase_sales_messages(message_slots, language)
        turn.message = phrased[0]
        if turn.followup_message:
            turn.followup_message = phrased[1]
    return turn
