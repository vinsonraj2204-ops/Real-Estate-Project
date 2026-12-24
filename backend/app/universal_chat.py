import re
from datetime import datetime
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from .agent import haven_demo_listings_enabled, search_inventory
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
PROPERTY_FOLLOWUP_ACTIONS: list[dict[str, str]] = []
YES_NO_ACTIONS = [
    {"label": "Yes", "value": "Yes"},
    {"label": "No", "value": "No"},
]


def _text(text: str) -> str:
    return " ".join(str(text or "").strip().split())


def _plain_name(text: str) -> str | None:
    if _is_greeting(text):
        return None
    name = _extract_name(text, True)
    if name:
        return name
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
        return " ".join(words)
    return None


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


def _prepare_callback_request(
    enquiry: Enquiry,
    requirements: dict[str, Any],
    timezone_name: str,
) -> None:
    workflow = dict(requirements.get("callback_workflow") or {})
    existing_callback = dict(requirements.get("callback_enquiry") or {})
    request_id = (
        workflow.get("request_id")
        or existing_callback.get("request_id")
        or str(uuid4())
    )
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
    requirements["callback_workflow"] = workflow
    requirements["callback_status"] = "SUBMITTING"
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


def _is_live_chat(text: str) -> bool:
    return bool(re.search(r"\b(?:live\s*chat|chat)\b", text, re.IGNORECASE))


def _is_phone_call(text: str) -> bool:
    return bool(re.search(r"\b(?:phone\s*call|call|callback)\b", text, re.IGNORECASE))


def _is_site_visit(text: str) -> bool:
    return bool(re.search(
        r"\b(?:site[\s-]?visit|property visit|book(?:ing)? (?:a )?visit|"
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


def advance_universal_chat(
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
        enquiry.customer_name = requirements["customer_name"]
    elif enquiry.customer_name:
        requirements["customer_name"] = enquiry.customer_name
    if enquiry.phone:
        requirements["phone"] = enquiry.phone
    if enquiry.email:
        requirements["email"] = enquiry.email

    callback_ready = (
        flow.get("state") == PHONE_SUBMISSION
        or requirements.get("callback_status") == "READY_TO_SUBMIT"
    )
    callback_workflow = dict(requirements.get("callback_workflow") or {})
    if (
        flow.get("state") == PHONE_SUBMISSION
        and callback_workflow.get("status") == "PENDING_ASSIGNMENT"
    ):
        return SalesTurn(
            "Your callback request is recorded, and assignment to a colleague is pending."
        )
    if requirements.get("callback_requested"):
        old_sales_flow = dict(requirements.get("sales_assistant") or {})
        callback_status = callback_workflow
        if callback_status.get("status") == "ASSIGNED":
            employee_name = callback_status.get("assigned_employee_name")
            preferred = callback_status.get("preferred_callback") or {}
            callback_date = preferred.get("date") or requirements.get("preferred_callback_date")
            callback_time = preferred.get("time") or requirements.get("preferred_callback_time")
            timezone_name = (
                preferred.get("timezone")
                or requirements.get("preferred_callback_timezone")
                or "Asia/Kolkata"
            )
            assigned_to = (
                f"{employee_name} has been assigned to assist you."
                if employee_name
                else "A colleague has been assigned to assist you."
            )
            if callback_date and callback_time:
                assigned_to += (
                    f" Your requested callback time is {callback_date} at {callback_time} "
                    f"({timezone_name}); it has not yet been confirmed."
                )
            return SalesTurn(message=assigned_to)
        if (
            callback_status.get("status") == "RECORDED"
            or requirements.get("callback_status") == "RECORDED"
            or old_sales_flow.get("crm_sync_status") == "saved"
        ):
            return SalesTurn(message="Your callback request is already recorded.")
        compatibility_callback = old_sales_flow.get("step") in {"complete", "crm_retry"}
        if (
            old_sales_flow.get("crm_sync_status") != "saved"
            and (callback_ready or compatibility_callback)
        ):
            _prepare_callback_request(enquiry, requirements, timezone_name)
            old_sales_flow["crm_sync_status"] = "pending"
            requirements["sales_assistant"] = old_sales_flow
            flow["state"] = PHONE_SUBMISSION
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(
                message="I’m submitting your callback request to the property team.",
                should_sync=True,
            )

    intent, customer_type, transaction_type = _intent_from_text(text)
    if intent:
        requirements["customer_intent"] = intent
        requirements["customer_type"] = customer_type
        requirements["transaction_type"] = transaction_type

    location = _extract_location(text, False)
    if (
        location is None
        and state == COLLECT_LOCATION
        and intent is None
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

    name = _extract_name(text, state == COLLECT_NAME)
    if name is None and state == COLLECT_NAME:
        name = _plain_name(text)
    if name:
        requirements["customer_name"] = name
        enquiry.customer_name = name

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
        flow["state"] = PHONE_AVAILABILITY
        flow["communication"] = "PHONE_CALL"
        requirements["communication_type"] = "phone_call"
        requirements["callback_requested"] = True
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        _prepare_callback_request(enquiry, requirements, timezone_name)
        callback_window = parse_callback_window(
            text,
            timezone_name,
            now=now,
        )
        if callback_window.get("date"):
            requirements["preferred_callback_date"] = callback_window["date"]
        if callback_window.get("time"):
            requirements["preferred_callback_time"] = callback_window["time"]
        if callback_window.get("at"):
            requirements["preferred_callback_at"] = callback_window["at"]
        contact = _extract_contact(
            text,
            awaiting_phone=not requirements.get("phone"),
            awaiting_email=not requirements.get("email"),
        )
        if contact.get("phone"):
            requirements["phone"] = contact["phone"]
            enquiry.phone = contact["phone"]
        if contact.get("email"):
            requirements["email"] = contact["email"]
            enquiry.email = contact["email"]
        requirements["preferred_callback_timezone"] = timezone_name
        has_callback_time_context = bool(re.search(
            r"\b(?:today|tonight|tomorrow|morning|afternoon|evening|"
            r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
            r"next week|on \w+|\d{1,2}(?::\d{2})?\s*(?:am|pm)|at\s+\d)\b",
            text,
            re.IGNORECASE,
        ))
        if callback_window.get("clarification"):
            if not has_callback_time_context:
                _prepare_callback_request(enquiry, requirements, timezone_name)
                enquiry.requirements = requirements
                return SalesTurn(
                    message="When would be a convenient time for our colleague to call you?",
                    should_sync=True,
                )
            _prepare_callback_request(enquiry, requirements, timezone_name)
            enquiry.requirements = requirements
            return SalesTurn(
                message=callback_window["clarification"],
                should_sync=True,
            )
        if not requirements.get("preferred_callback_at"):
            _prepare_callback_request(enquiry, requirements, timezone_name)
            enquiry.requirements = requirements
            return SalesTurn(
                message="When would be a convenient time for our colleague to call you?",
                should_sync=True,
            )
        flow["state"] = PHONE_CONTACT
        missing = [
            label
            for key, label in (("phone", "phone number"), ("email", "email address"))
            if not requirements.get(key)
        ]
        if missing:
            _prepare_callback_request(enquiry, requirements, timezone_name)
            enquiry.requirements = requirements
            return SalesTurn(
                message=f"Please share your {' and '.join(missing)}.",
                should_sync=True,
            )
        flow["state"] = PHONE_SUBMISSION
        _prepare_callback_request(enquiry, requirements, timezone_name)
        enquiry.requirements = requirements
        return SalesTurn(
            message="I’m submitting your callback request to the property team.",
            should_sync=True,
        )

    if _is_human_request(text) and not _is_live_chat(text) and not _is_phone_call(text):
        flow["state"] = SELECT_COMMUNICATION
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        return SalesTurn(
            message=PROPERTY_FOLLOWUP,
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
        name = _extract_name(text, True) or _plain_name(text)
        if name:
            requirements["customer_name"] = name
            enquiry.customer_name = name
        else:
            requirements["universal_chat"] = flow
            requirements["sales_assistant"] = {
                **dict(requirements.get("sales_assistant") or {}),
                "status": "active",
                "step": "name",
            }
            enquiry.requirements = requirements
            return SalesTurn(message="May I know your name, please?")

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
                message="How would you prefer to connect with our team?",
                actions=COMMUNICATION_ACTIONS,
            )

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
            flow["state"] = PHONE_AVAILABILITY
            flow["communication"] = "PHONE_CALL"
            requirements["communication_type"] = "phone_call"
            requirements["callback_requested"] = True
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(message="Sure! May I know your availability for a call?")
        return SalesTurn(
            message="How would you prefer to connect with our team?",
            actions=COMMUNICATION_ACTIONS,
        )

    if state == PHONE_AVAILABILITY:
        contact = _extract_contact(
            text,
            awaiting_phone=not requirements.get("phone"),
            awaiting_email=not requirements.get("email"),
        )
        if contact.get("phone"):
            requirements["phone"] = contact["phone"]
            enquiry.phone = contact["phone"]
        if contact.get("email"):
            requirements["email"] = contact["email"]
            enquiry.email = contact["email"]
        parsed = parse_callback_window(
            text,
            timezone_name,
            existing_date=requirements.get("preferred_callback_date"),
            existing_time=requirements.get("preferred_callback_time"),
            now=now,
        )
        if parsed.get("date"):
            requirements["preferred_callback_date"] = parsed["date"]
        if parsed.get("time"):
            requirements["preferred_callback_time"] = parsed["time"]
        requirements["preferred_callback_timezone"] = timezone_name
        if parsed.get("clarification"):
            if parsed.get("date") or parsed.get("time"):
                _prepare_callback_request(enquiry, requirements, timezone_name)
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(
                message=parsed["clarification"],
                should_sync=bool(parsed.get("date") or parsed.get("time")),
            )
        requirements["preferred_callback_date"] = parsed["date"]
        requirements["preferred_callback_time"] = parsed["time"]
        requirements["preferred_callback_at"] = parsed["at"]
        flow["state"] = PHONE_CONTACT
        missing = [
            label
            for key, label in (("phone", "phone number"), ("email", "email address"))
            if not requirements.get(key)
        ]
        if not missing:
            flow["state"] = PHONE_SUBMISSION
            _prepare_callback_request(enquiry, requirements, timezone_name)
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(
                message="I’m submitting your callback request to the property team.",
                should_sync=True,
            )
        _prepare_callback_request(enquiry, requirements, timezone_name)
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        return SalesTurn(
            message=f"Please share your {' and '.join(missing)}.",
            should_sync=True,
        )

    if state == PHONE_CONTACT:
        contact = _extract_contact(
            text,
            awaiting_phone=not requirements.get("phone"),
            awaiting_email=not requirements.get("email"),
        )
        if contact.get("phone"):
            requirements["phone"] = contact["phone"]
            enquiry.phone = contact["phone"]
        if contact.get("email"):
            requirements["email"] = contact["email"]
            enquiry.email = contact["email"]
        missing = []
        if not requirements.get("phone"):
            missing.append("phone number")
        if not requirements.get("email"):
            missing.append("email address")
        if missing:
            requirements["universal_chat"] = flow
            enquiry.requirements = requirements
            return SalesTurn(message=f"Please share your valid {' and '.join(missing)}.")
        flow["state"] = PHONE_SUBMISSION
        _prepare_callback_request(enquiry, requirements, timezone_name)
        requirements["universal_chat"] = flow
        enquiry.requirements = requirements
        return SalesTurn(
            message="I’m submitting your callback request to the property team.",
            should_sync=True,
        )

    if state == PHONE_SUBMISSION and requirements.get("callback_status") == "RECORDED":
        return SalesTurn(message="Your callback request is already recorded.")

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
