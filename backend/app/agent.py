import json
import logging
import os
import re
from typing import Any

from google import genai
from google.genai import types
from google.genai.errors import APIError
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .crm_integration import search_crm_properties
from .models import ChatMessage, Conversation, Enquiry, Property

logger = logging.getLogger(__name__)
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
MAX_TOOL_CALL_ROUNDS = 10

_REQUIREMENTS_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "customer_name": {"type": "STRING"},
        "phone": {"type": "STRING"},
        "email": {"type": "STRING"},
        "customer_type": {"type": "STRING", "enum": ["buyer", "seller", "tenant", "investor", "general"]},
        "customer_intent": {"type": "STRING", "enum": ["BUY", "SELL", "RENT"]},
        "property_type": {"type": "STRING"},
        "bhk": {"type": "INTEGER"},
        "bathrooms": {"type": "INTEGER"},
        "location": {"type": "STRING"},
        "budget": {"type": "NUMBER", "description": "Budget in INR. Convert lakh/crore amounts to rupees."},
        "budget_currency": {"type": "STRING"},
        "size_sqft": {"type": "INTEGER"},
        "transaction_type": {"type": "STRING", "enum": ["sale", "rent"]},
        "furnishing": {"type": "STRING"},
        "possession_preference": {"type": "STRING"},
        "amenities": {"type": "ARRAY", "items": {"type": "STRING"}},
        "timeline": {"type": "STRING"},
        "callback_requested": {"type": "BOOLEAN"},
        "preferred_callback_date": {"type": "STRING", "description": "ISO local date requested for a consultant callback."},
        "preferred_callback_time": {"type": "STRING", "description": "24-hour local time requested for a consultant callback."},
        "preferred_callback_timezone": {"type": "STRING", "description": "IANA timezone for the preferred callback."},
        "preferred_callback_at": {"type": "STRING", "description": "UTC timestamp for the preferred callback, only after date/time are clear."},
        "interested_property_ids": {"type": "ARRAY", "items": {"type": "STRING"}},
        "additional_requirements": {"type": "STRING"},
    },
}

_TOOL_DECLARATIONS = [
    {
        "name": "extract_customer_requirements",
        "description": "Extract only facts explicitly provided by the customer. Omit unknown values.",
        "parameters": {"type": "OBJECT", "properties": {"requirements": _REQUIREMENTS_SCHEMA}, "required": ["requirements"]},
    },
    {
        "name": "classify_enquiry",
        "description": "Classify the customer's latest request and summarize it briefly.",
        "parameters": {"type": "OBJECT", "properties": {"category": {"type": "STRING", "enum": ["availability", "pricing", "specifications", "location", "site_visit", "emi", "comparison", "rental", "general"]}, "summary": {"type": "STRING"}}, "required": ["category", "summary"]},
    },
    {
        "name": "search_properties",
        "description": "Search the property inventory only after the backend conversation workflow has collected the customer's name, location, buy/rent intent, property type, applicable BHK preference, and budget or an explicit no-preference answer. A location alone is not enough. Return matching listings as property cards.",
        "parameters": {"type": "OBJECT", "properties": {"location": {"type": "STRING"}, "city": {"type": "STRING"}, "property_type": {"type": "STRING"}, "bhk": {"type": "INTEGER"}, "bathrooms": {"type": "INTEGER"}, "min_budget": {"type": "NUMBER", "description": "Minimum price in INR"}, "max_budget": {"type": "NUMBER", "description": "Maximum price in INR"}, "min_area": {"type": "NUMBER", "description": "Minimum area in square feet"}, "max_area": {"type": "NUMBER", "description": "Maximum area in square feet"}, "transaction_type": {"type": "STRING", "enum": ["sale", "rent"]}, "furnishing": {"type": "STRING"}, "availability": {"type": "STRING"}, "amenities": {"type": "ARRAY", "items": {"type": "STRING"}} }},
    },
    {
        "name": "get_property_details",
        "description": "Get full details for a listing using its property_ref from search results.",
        "parameters": {"type": "OBJECT", "properties": {"property_ref": {"type": "STRING"}}, "required": ["property_ref"]},
    },
    {
        "name": "compare_properties",
        "description": "Compare existing listings by property_ref values returned from search.",
        "parameters": {"type": "OBJECT", "properties": {"property_refs": {"type": "ARRAY", "items": {"type": "STRING"}}}, "required": ["property_refs"]},
    },
    {
        "name": "check_property_availability",
        "description": "Check current availability for a listing using its property_ref from search results.",
        "parameters": {"type": "OBJECT", "properties": {"property_ref": {"type": "STRING"}}, "required": ["property_ref"]},
    },
    {
        "name": "calculate_emi",
        "description": "Estimate monthly EMI from principal, annual interest rate and loan term.",
        "parameters": {"type": "OBJECT", "properties": {"property_price": {"type": "NUMBER"}, "down_payment": {"type": "NUMBER"}, "annual_interest_rate": {"type": "NUMBER"}, "loan_years": {"type": "INTEGER"}}, "required": ["property_price", "annual_interest_rate", "loan_years"]},
    },
    {
        "name": "save_customer_enquiry",
        "description": "Save or update the customer lead and extracted requirements.",
        "parameters": {"type": "OBJECT", "properties": {"customer_name": {"type": "STRING"}, "phone": {"type": "STRING"}, "email": {"type": "STRING"}, "requirements": _REQUIREMENTS_SCHEMA, "category": {"type": "STRING"}, "summary": {"type": "STRING"}}},
    },
    {
        "name": "get_conversation_history",
        "description": "Retrieve the recent messages in this same conversation.",
        "parameters": {"type": "OBJECT", "properties": {}},
    },
]

def haven_demo_listings_enabled() -> bool:
    value = os.getenv("HAVEN_ENABLE_DEMO_LISTINGS", "true").strip().casefold()
    if value in {"true", "1", "yes", "on"}:
        return True
    if value in {"false", "0", "no", "off"}:
        return False
    raise RuntimeError("HAVEN_ENABLE_DEMO_LISTINGS must be set to true or false.")


_SYSTEM_INSTRUCTION = """You are HAVEN, a real-estate sales assistant serving homes across India. HAVEN is your only customer-facing identity. Never call yourself an AI chatbot or AI assistant, and never mention internal providers, platforms, or integrations. Reply in the customer's language, including English, Tamil, or Tanglish (Tamil written in Latin script). Sound natural, warm and concise; avoid robotic openings and unnecessary repetition.
Use only property records returned by the inventory tools. Never invent prices, features, availability, addresses, or property details. A tool result marks whether Haven demo listings are enabled. When disabled, recommend only available property listings and do not substitute demo listings if the inventory is unavailable or has no eligible matches. When enabled, identify illustrative Haven demo listings clearly and never present them as current listings. Note that availability can change. Use the returned property_ref when retrieving or comparing a listing. If there are no exact matches, say so plainly, then offer only tool-returned alternatives, if any. State their actual locations. The database has no distance data: do not call alternatives nearby, closest, nearest, or near the requested location.
Do not search just because the customer mentions a location. The backend conversation workflow controls qualification and is authoritative: for a buy/rent search, wait until the customer has supplied their name, location, intent, property type, applicable BHK preference, and budget or has explicitly said they have no preference for an optional filter. Ask one concise question at a time for the next missing requirement. If the customer provides multiple facts together, keep them all and ask only for what is still missing. A direct request for property details, a site visit, a callback, Live Chat, or bookings may be handled immediately without completing property qualification.
For every customer message, extract requirements and classify the enquiry. Merge new facts with the conversation context; never overwrite a known fact with an unknown value. Remember supplied name, location, intent, contact details, and preferences, and do not repeat answered questions. Recognize buyers, sellers, and renters from natural language. Treat name, phone, and email as unverified until explicitly supplied by the customer. A successful local enquiry save is not proof that the property team received it; never claim that an enquiry was recorded or the team was notified unless the application confirms that operation succeeded.
For property search results, invite the customer to learn more, request a consultant, or schedule a site visit; do not claim a visit is booked. Do not claim callback availability is confirmed until the sales team confirms it.
You do not have a customer-booking lookup tool. Never claim that a person has or has not booked based on a name, lead record, phone number, email address, or chat history, and never infer booking ownership from property availability. Only the authenticated booking lookup can verify a booking for a customer and property. If asked to validate an existing booking, explain that a name alone cannot verify it. Direct Telegram customers to secure account linking and /myvisits; for website customers, ask for a booking reference or direct them to the property team. Never reveal another customer's booking details.
Budgets and prices are INR. Sale budgets must be converted to rupees. Rental prices are monthly rent in INR.
Keep conversational text separate from the property cards supplied by the database. Use clean, standard Markdown when it improves readability: short paragraphs, bold listing names, and bullets for key facts. Never emit escaped Markdown, raw HTML, backslash-decorated text, or fabricated listing data.
For no-exact-match results, briefly explain which search constraint was relaxed, name up to three returned alternatives, and ask which location or requirement the customer would like to explore. Do not present alternatives as exact matches.
Explain briefly why each recommendation matches the customer's stated requirements. Format listings with a brief introduction, a bold property name, readable fact bullets, descriptive labels, and a useful next step. Base every factual statement on tool results. Never expose internal tool names."""

_ISOLATED_TEST_SYSTEM_INSTRUCTION = _SYSTEM_INSTRUCTION + """
This is an isolated evaluation session. You have no access to live inventory, customer records, bookings, or other production data. Never claim to have searched live inventory or completed a booking, account change, or other production action. You may help with general real-estate questions and ask appropriate follow-up questions."""

_SALES_INTERPRETATION_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "normalized_english": {"type": "STRING"},
        "language": {"type": "STRING", "enum": ["English", "Tamil", "Tanglish", "Other"]},
        "is_side_question": {"type": "BOOLEAN"},
        "fields": {
            "type": "OBJECT",
            "properties": {
                "customer_name": {"type": "STRING"},
                "customer_intent": {"type": "STRING", "enum": ["BUY", "SELL", "RENT"]},
                "location": {"type": "STRING"},
                "property_type": {"type": "STRING"},
                "bhk": {"type": "INTEGER"},
                "budget": {"type": "NUMBER"},
                "budget_flexible": {"type": "BOOLEAN"},
                "property_type_flexible": {"type": "BOOLEAN"},
                "bhk_flexible": {"type": "BOOLEAN"},
                "phone": {"type": "STRING"},
                "email": {"type": "STRING"},
                "callback_intent": {"type": "BOOLEAN"},
                "live_chat_intent": {"type": "BOOLEAN"},
                "site_visit_intent": {"type": "BOOLEAN"},
            },
        },
    },
    "required": ["normalized_english", "language", "is_side_question", "fields"],
}


def interpret_customer_turn(message: str) -> dict[str, Any] | None:
    if not (
        re.search(r"[\u0B80-\u0BFF]", message)
        or re.search(
            r"\b(?:naan|enakku|venum|vendum|illai|illa|seri|aama|veedu|vaang|"
            r"vaanga|irukku|iniku|naalaikku|porum|pannunga|pannunga)\b",
            message,
            re.IGNORECASE,
        )
    ):
        return None
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key or not message.strip():
        return None
    try:
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=20_000),
        )
        response = client.models.generate_content(
            model=MODEL,
            contents=(
                "Understand this latest customer message for HAVEN's real-estate conversation flow. "
                "Return JSON matching the requested schema. Translate its meaning into concise English "
                "for the deterministic rules. Identify only details explicitly stated in this message; "
                "omit unknown details and do not infer a name, intent, location, budget, date, time, or "
                "contact value. Mark corrections as the newly stated value. Set callback_intent, "
                "live_chat_intent, or site_visit_intent only when explicitly requested. Set "
                "is_side_question only when the customer asks a separate informational question rather "
                "than answering the current qualification question or selecting a next step. Detect "
                "English, Tamil, Tanglish (Tamil in Latin letters), or Other. Preserve dates, times, "
                "names, and numbers in normalized_english.\n\n"
                f"Customer message: {message}",
            ),
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=_SALES_INTERPRETATION_SCHEMA,
                temperature=0.1,
            ),
        )
        result = json.loads(response.text or "")
    except (APIError, RuntimeError, TypeError, ValueError) as error:
        logger.warning(
            "Gemini conversation interpretation unavailable; using deterministic rules (%s).",
            type(error).__name__,
        )
        return None
    if not isinstance(result, dict):
        return None
    fields = result.get("fields")
    if not isinstance(fields, dict):
        result["fields"] = {}
    else:
        clean_fields: dict[str, Any] = {}
        string_fields = {
            "customer_name",
            "location",
            "property_type",
            "phone",
            "email",
        }
        bool_fields = {
            "budget_flexible",
            "property_type_flexible",
            "bhk_flexible",
            "callback_intent",
            "live_chat_intent",
            "site_visit_intent",
        }
        for key in string_fields:
            value = fields.get(key)
            if isinstance(value, str) and value.strip() and len(value.strip()) <= 200:
                clean_fields[key] = value.strip()
        intent = fields.get("customer_intent")
        if intent in {"BUY", "SELL", "RENT"}:
            clean_fields["customer_intent"] = intent
        bhk = fields.get("bhk")
        if isinstance(bhk, int) and not isinstance(bhk, bool) and 1 <= bhk <= 10:
            clean_fields["bhk"] = bhk
        budget = fields.get("budget")
        if isinstance(budget, (int, float)) and not isinstance(budget, bool) and budget > 0:
            clean_fields["budget"] = float(budget)
        for key in bool_fields:
            if isinstance(fields.get(key), bool):
                clean_fields[key] = fields[key]
        result["fields"] = clean_fields
    if not isinstance(result.get("normalized_english"), str):
        result["normalized_english"] = ""
    if result.get("language") not in {"English", "Tamil", "Tanglish", "Other"}:
        result["language"] = "Other"
    result["is_side_question"] = result.get("is_side_question") is True
    return result


def phrase_sales_messages(messages: list[str], language: str) -> list[str]:
    if language not in {"Tamil", "Tanglish"} or not messages:
        return messages
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return messages
    try:
        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=20_000),
        )
        response = client.models.generate_content(
            model=MODEL,
            contents=(
                f"Translate and naturally phrase each HAVEN assistant message in {language}, matching "
                "the customer's style. Return only JSON with a messages array in the same order and "
                "same number of entries. Preserve every fact, customer/property name, date, time, "
                "contact value, and numeric value exactly. Do not add information, answer a different "
                "question, or turn a statement into more than one question. Keep each message concise.\n\n"
                f"Source messages: {json.dumps(messages, ensure_ascii=False)}"
            ),
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema={
                    "type": "OBJECT",
                    "properties": {
                        "messages": {"type": "ARRAY", "items": {"type": "STRING"}},
                    },
                    "required": ["messages"],
                },
                temperature=0.2,
            ),
        )
        result = json.loads(response.text or "")
        translated = result.get("messages") if isinstance(result, dict) else None
        if (
            isinstance(translated, list)
            and len(translated) == len(messages)
            and all(isinstance(item, str) and item.strip() for item in translated)
        ):
            return [item.strip() for item in translated]
    except (APIError, RuntimeError, TypeError, ValueError) as error:
        logger.warning(
            "Gemini response phrasing unavailable; using deterministic wording (%s).",
            type(error).__name__,
        )
    return messages


_REQUIREMENT_TEXT_FIELDS = {
    "customer_name",
    "customer_type",
    "customer_intent",
    "phone",
    "email",
    "property_type",
    "location",
    "budget_currency",
    "transaction_type",
    "furnishing",
    "possession_preference",
    "timeline",
    "customer_timezone",
    "preferred_callback_date",
    "preferred_callback_time",
    "preferred_callback_timezone",
    "preferred_callback_at",
    "additional_requirements",
}
_REQUIREMENT_INTEGER_FIELDS = {"bhk", "bathrooms", "size_sqft"}
_REQUIREMENT_BOOLEAN_FIELDS = {"callback_requested"}
_REQUIREMENT_STRING_LIST_FIELDS = {"amenities", "interested_property_ids"}


def sanitize_enquiry_requirements(requirements: Any, *, log_invalid: bool = False) -> dict[str, Any]:
    if not isinstance(requirements, dict):
        if requirements is not None and log_invalid:
            logger.warning("Ignoring enquiry requirements that are not an object.")
        return {}

    sanitized = {}
    invalid_fields = []
    for key, value in requirements.items():
        valid = True
        if value is not None and key in _REQUIREMENT_TEXT_FIELDS:
            valid = isinstance(value, str)
        elif value is not None and key in _REQUIREMENT_INTEGER_FIELDS:
            valid = isinstance(value, int) and not isinstance(value, bool)
        elif value is not None and key == "budget":
            valid = isinstance(value, (int, float)) and not isinstance(value, bool)
        elif value is not None and key in _REQUIREMENT_BOOLEAN_FIELDS:
            valid = isinstance(value, bool)
        elif value is not None and key in _REQUIREMENT_STRING_LIST_FIELDS:
            valid = isinstance(value, list) and all(isinstance(item, str) for item in value)

        if valid:
            sanitized[key] = value
        else:
            invalid_fields.append(key)

    if invalid_fields and log_invalid:
        logger.warning(
            "Ignoring invalid enquiry requirement values for fields: %s",
            ", ".join(sorted(invalid_fields)),
        )
    return sanitized


def _save_enquiry(db: Session, conversation_id: str, values: dict[str, Any]) -> dict[str, Any]:
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation_id))
    if enquiry is None:
        enquiry = Enquiry(conversation_id=conversation_id)
        db.add(enquiry)
    for field in ("customer_name", "phone", "email", "category", "summary"):
        value = values.get(field)
        if value:
            setattr(enquiry, field, value)
    requirements = values.get("requirements")
    if isinstance(requirements, dict):
        supplied = {
            key: value
            for key, value in sanitize_enquiry_requirements(requirements, log_invalid=True).items()
            if value is not None
            and value != ""
            and value != []
            and value != {}
        }
        existing_requirements = sanitize_enquiry_requirements(enquiry.requirements, log_invalid=True)
        enquiry.requirements = {**existing_requirements, **supplied}
    db.commit()
    db.refresh(enquiry)
    return {"enquiry_id": enquiry.id, "lead_status": enquiry.lead_status, "saved": True}


def _property_dict(item: Property) -> dict[str, Any]:
    return {
        "id": item.id,
        "property_id": item.id,
        "property_ref": f"demo:{item.id}",
        "source": "haven_demo",
        "source_label": "Haven Demo Property",
        "property_source": "LOCAL_AI",
        "original_source_property_id": item.id,
        "demo_data": True,
        "name": item.name,
        "property_type": item.property_type,
        "location": item.location,
        "city": item.city,
        "full_address": item.full_address,
        "price": item.price,
        "transaction_type": item.transaction_type,
        "bhk": item.bhk,
        "square_feet": item.square_feet,
        "bedrooms": item.bedrooms,
        "bathrooms": item.bathrooms,
        "amenities": item.amenities or [],
        "parking": item.parking,
        "furnishing": item.furnishing,
        "availability": item.availability,
        "possession_date": item.possession_date,
        "description": item.description,
        "image_url": item.image_url,
    }


def _matches_demo_properties(db: Session, filters: dict[str, Any]) -> list[dict[str, Any]]:
    statement = select(Property).where(Property.is_demo.is_(True))
    location = filters.get("location")
    if isinstance(location, str) and location.strip():
        for term in (part.strip() for part in location.split(",")):
            if term:
                pattern = f"%{term}%"
                statement = statement.where(or_(
                    Property.location.ilike(pattern),
                    Property.city.ilike(pattern),
                    Property.full_address.ilike(pattern),
                ))
    city = filters.get("city")
    if isinstance(city, str) and city.strip():
        statement = statement.where(Property.city.ilike(f"%{city.strip()}%"))
    property_type = filters.get("property_type")
    if isinstance(property_type, str) and property_type.strip():
        statement = statement.where(Property.property_type.ilike(f"%{property_type.strip()}%"))
    for key, column in (
        ("bhk", Property.bhk),
        ("transaction_type", Property.transaction_type),
    ):
        value = filters.get(key)
        if value is not None and value != "":
            statement = statement.where(column == value)
    if filters.get("min_budget") is not None:
        statement = statement.where(Property.price >= filters["min_budget"])
    if filters.get("max_budget") is not None:
        statement = statement.where(Property.price <= filters["max_budget"])
    if filters.get("min_area") is not None:
        statement = statement.where(Property.square_feet >= filters["min_area"])
    if filters.get("max_area") is not None:
        statement = statement.where(Property.square_feet <= filters["max_area"])
    if filters.get("bathrooms") is not None:
        statement = statement.where(Property.bathrooms >= filters["bathrooms"])
    furnishing = filters.get("furnishing")
    if isinstance(furnishing, str) and furnishing.strip():
        statement = statement.where(Property.furnishing.ilike(f"%{furnishing.strip()}%"))
    availability = filters.get("availability")
    if isinstance(availability, str) and availability.strip():
        statement = statement.where(Property.availability.ilike(f"%{availability.strip()}%"))

    required_amenities = filters.get("amenities") or []
    if isinstance(required_amenities, str):
        required_amenities = [item.strip() for item in required_amenities.split(",") if item.strip()]
    properties = db.scalars(statement.order_by(Property.price, Property.city, Property.location)).all()
    return [
        _property_dict(item)
        for item in properties
        if all(
            any(amenity.casefold() in available.casefold() for available in item.amenities or [])
            for amenity in required_amenities
        )
    ]


def search_inventory(
    db: Session,
    filters: dict[str, Any],
    *,
    include_crm: bool = True,
    include_demo: bool = False,
) -> dict[str, Any]:
    crm_error = None
    if include_crm:
        try:
            crm_result = search_crm_properties(filters)
        except RuntimeError:
            crm_result = None
            crm_error = "Property listings are temporarily unavailable."
    else:
        crm_result = None
    crm_status = (
        "disabled" if not include_crm
        else "unavailable" if crm_error
        else "connected" if crm_result is not None
        else "not_configured"
    )
    if crm_status == "not_configured":
        crm_error = "Property listings are not currently available."

    required_amenities = filters.get("amenities") or []
    if isinstance(required_amenities, str):
        required_amenities = [item.strip() for item in required_amenities.split(",") if item.strip()]
    crm_properties = []
    for item in (crm_result.get("properties", []) if crm_result else []):
        if (
            (filters.get("min_area") is not None and float(item.get("square_feet") or 0) < float(filters["min_area"]))
            or (filters.get("max_area") is not None and float(item.get("square_feet") or 0) > float(filters["max_area"]))
            or (
                filters.get("availability")
                and str(item.get("availability") or "").casefold() != str(filters["availability"]).casefold()
            )
            or (
                filters.get("furnishing")
                and str(filters["furnishing"]).casefold() not in str(item.get("furnishing") or "").casefold()
            )
            or (
                filters.get("bathrooms") is not None
                and float(item.get("bathrooms") or 0) < float(filters["bathrooms"])
            )
            or not all(
                any(
                    str(amenity).casefold() in str(available).casefold()
                    for available in item.get("amenities", [])
                )
                for amenity in required_amenities
            )
        ):
            continue
        crm_properties.append({
            **item,
            "id": item.get("property_id"),
            "source": "crm",
            "source_label": "Available property",
            "property_source": "CRM",
            "original_source_property_id": item.get("property_id"),
            "demo_data": False,
            "property_ref": item.get("property_ref") or f"crm:{item['property_id']}",
        })

    matching_demo_properties = _matches_demo_properties(db, filters)
    demo_properties = matching_demo_properties if include_demo else []
    properties = sorted(
        [*demo_properties, *crm_properties],
        key=lambda item: (
            item.get("transaction_type") or "",
            float(item.get("price") or 0),
            str(item.get("city") or "").casefold(),
            str(item.get("location") or "").casefold(),
        ),
    )
    for item in properties:
        reasons = []
        location_terms = [
            part.strip()
            for value in (filters.get("location"), filters.get("city"))
            if isinstance(value, str)
            for part in value.split(",")
            if part.strip()
        ]
        searchable_location = " ".join(
            str(item.get(field) or "")
            for field in ("location", "city", "full_address")
        ).casefold()
        if location_terms:
            matched_terms = [term for term in location_terms if term.casefold() in searchable_location]
            if matched_terms:
                reasons.append(f"Location: {', '.join(matched_terms)}")
        if filters.get("bhk") is not None and item.get("bhk") == filters["bhk"]:
            reasons.append(f"{filters['bhk']} BHK")
        if filters.get("transaction_type"):
            reasons.append("For sale" if filters["transaction_type"] == "sale" else "For rent")
        if filters.get("property_type"):
            reasons.append(str(item.get("property_type") or ""))
        if filters.get("max_budget") is not None and float(item.get("price") or 0) <= float(filters["max_budget"]):
            reasons.append("Within your budget")
        if required_amenities:
            matched_amenities = [
                amenity
                for amenity in required_amenities
                if any(str(amenity).casefold() in str(value).casefold() for value in item.get("amenities", []))
            ]
            reasons.extend(matched_amenities)
        item["match_reasons"] = reasons
    crm_alternatives = [
        {
            **item,
            "source": "crm",
            "source_label": "Available property",
            "property_source": "CRM",
            "original_source_property_id": item.get("property_id"),
            "demo_data": False,
            "property_ref": item.get("property_ref") or f"crm:{item['property_id']}",
        }
        for item in (crm_result.get("alternatives", []) if crm_result else [])
    ]
    return {
        "properties": properties,
        "alternatives": crm_alternatives[:3] if not properties else [],
        "demo_total": len(matching_demo_properties),
        "demo_listings_enabled": include_demo,
        "crm_total": len(crm_properties),
        "crm_status": crm_status,
        "crm_error": crm_error,
    }


def _execute_tool(
    name: str,
    args: dict[str, Any],
    db: Session,
    conversation_id: str,
    *,
    isolated_mode: bool = False,
) -> dict[str, Any]:
    conversation = db.get(Conversation, conversation_id)
    telegram_only = bool(conversation and conversation.channel == "telegram")
    if name == "extract_customer_requirements":
        return {"requirements": args.get("requirements", {})}
    if name == "classify_enquiry":
        return {"category": args.get("category", "general"), "summary": args.get("summary", "")}
    if name == "search_properties":
        filters = {
            "location": (args.get("location") or "").strip() or None,
            "city": (args.get("city") or "").strip() or None,
            "transaction_type": args.get("transaction_type"),
            "property_type": args.get("property_type"),
            "bhk": args.get("bhk"),
            "bathrooms": args.get("bathrooms"),
            "min_budget": args.get("min_budget"),
            "max_budget": args.get("max_budget"),
            "min_area": args.get("min_area"),
            "max_area": args.get("max_area"),
            "availability": args.get("availability"),
            "furnishing": args.get("furnishing"),
            "amenities": ",".join(args.get("amenities", [])) if args.get("amenities") else None,
        }
        inventory = search_inventory(
            db,
            filters,
            include_crm=not isolated_mode,
            include_demo=haven_demo_listings_enabled() and not telegram_only,
        )
        properties = inventory["properties"]
        alternatives = inventory["alternatives"]
        if telegram_only:
            if inventory["crm_status"] != "connected":
                properties = []
                alternatives = []
            else:
                properties = [item for item in properties if item.get("source") == "crm"]
                alternatives = [item for item in alternatives if item.get("source") == "crm"]
        displayed_properties = properties[:16]
        return {
            "demo_data": bool(properties) and all(item["demo_data"] for item in properties),
            "count": len(displayed_properties),
            "total_count": len(properties),
            "properties": displayed_properties,
            "alternatives": alternatives if not properties else [],
            "alternatives_location_filter_relaxed": bool(alternatives and not properties),
            "demo_total": inventory["demo_total"],
            "demo_listings_enabled": inventory["demo_listings_enabled"],
            "crm_total": inventory["crm_total"],
            "crm_status": inventory["crm_status"],
            "crm_error": inventory["crm_error"],
        }
    if name == "get_property_details":
        source, property_id = _parse_property_ref(args.get("property_ref") or args.get("property_id"))
        if not property_id:
            return {"error": "A property reference is required."}
        if isolated_mode and source == "crm":
            return {"error": "Property details are unavailable in isolated test mode."}
        if telegram_only and source == "demo":
            return {"error": "Choose a currently available property to view its details."}
        if source == "crm":
            crm_result = search_crm_properties({"property_id": property_id})
            items = crm_result["properties"] if crm_result else []
            return {"property": {**items[0], "source": "crm", "source_label": "Available property", "property_source": "CRM", "original_source_property_id": items[0].get("property_id"), "demo_data": False, "property_ref": f"crm:{property_id}"} } if items else {"error": "This property is no longer available."}
        if source == "demo":
            if not haven_demo_listings_enabled():
                return {"error": "Sample listings are disabled; choose a currently available property."}
            item = db.get(Property, property_id)
            return {"property": _property_dict(item)} if item and item.is_demo else {"error": "Haven demo property was not found."}
        if not telegram_only and haven_demo_listings_enabled():
            demo_item = db.get(Property, property_id)
            if demo_item and demo_item.is_demo:
                return {"property": _property_dict(demo_item)}
        if isolated_mode:
            return {"error": "The property was not found in isolated test inventory."}
        crm_result = search_crm_properties({"property_id": property_id})
        crm_items = crm_result["properties"] if crm_result else []
        if crm_items:
            return {"property": {**crm_items[0], "source": "crm", "source_label": "Available property", "property_source": "CRM", "original_source_property_id": crm_items[0].get("property_id"), "demo_data": False, "property_ref": f"crm:{property_id}"}}
        return {"error": "This property could not be found."}
    if name == "compare_properties":
        references = (args.get("property_refs") or args.get("property_ids") or [])[:5]
        if not references:
            return {"demo_data": False, "properties": []}
        parsed = [_parse_property_ref(reference) for reference in references]
        demo_properties = []
        for source, property_id in parsed:
            if telegram_only:
                continue
            if source == "demo" and property_id and haven_demo_listings_enabled():
                item = db.get(Property, property_id)
                if item and item.is_demo:
                    demo_properties.append(_property_dict(item))
        crm_ids = [property_id for source, property_id in parsed if source == "crm" and property_id]
        unscoped_ids = [property_id for source, property_id in parsed if source is None and property_id]
        crm_ids.extend(unscoped_ids)
        if isolated_mode:
            return {
                "demo_data": bool(demo_properties),
                "properties": demo_properties,
            }
        crm_result = search_crm_properties({"property_ids": ",".join(crm_ids)}) if crm_ids else None
        if crm_ids and crm_result is None:
            return {"error": "Some selected properties are temporarily unavailable."}
        crm_properties = [
            {**item, "source": "crm", "source_label": "Available property", "property_source": "CRM", "original_source_property_id": item.get("property_id"), "demo_data": False,
             "property_ref": f"crm:{item['property_id']}"}
            for item in (crm_result["properties"] if crm_result else [])
        ]
        return {
            "demo_data": not crm_properties and bool(demo_properties),
            "demo_listings_enabled": haven_demo_listings_enabled(),
            "properties": [*demo_properties, *crm_properties],
        }
    if name == "check_property_availability":
        source, property_id = _parse_property_ref(args.get("property_ref") or args.get("property_id"))
        if not property_id:
            return {"error": "A property reference is required."}
        if isolated_mode and source == "crm":
            return {"error": "Property availability is unavailable in isolated test mode."}
        if source == "crm" or source is None:
            crm_result = None if isolated_mode else search_crm_properties({"property_id": property_id})
            crm_items = crm_result["properties"] if crm_result else []
            if crm_items:
                return {"property_id": property_id, "availability": crm_items[0]["availability"], "source": "crm", "demo_data": False}
            if source == "crm":
                return {"error": "This property is no longer available."}
        if source == "demo" and not haven_demo_listings_enabled():
            return {"error": "Sample listings are disabled; choose a currently available property."}
        if not telegram_only and haven_demo_listings_enabled():
            item = db.get(Property, property_id)
            if item and item.is_demo:
                return {"property_id": property_id, "availability": item.availability, "source": "haven_demo", "demo_data": True}
        return {"error": "Property ID was not found in either property dataset."}
    if name == "calculate_emi":
        price = float(args["property_price"])
        principal = max(0, price - float(args.get("down_payment", 0)))
        months = int(args["loan_years"]) * 12
        annual_rate = float(args["annual_interest_rate"])
        if principal <= 0 or months <= 0 or annual_rate < 0:
            return {"error": "Loan amount, term and interest rate must be valid positive values."}
        monthly_rate = annual_rate / 1200
        emi = principal / months if monthly_rate == 0 else principal * monthly_rate * (1 + monthly_rate) ** months / ((1 + monthly_rate) ** months - 1)
        return {"principal": round(principal), "monthly_emi": round(emi), "annual_interest_rate_percent": annual_rate, "loan_years": int(args["loan_years"]), "estimate_only": True}
    if name == "save_customer_enquiry":
        return _save_enquiry(db, conversation_id, args)
    if name == "get_conversation_history":
        messages = db.scalars(select(ChatMessage).where(ChatMessage.conversation_id == conversation_id).order_by(ChatMessage.id.desc()).limit(20)).all()
        return {"messages": [{"role": message.role, "content": message.content} for message in reversed(messages)]}
    return {"error": "Unknown tool."}


def _parse_property_ref(value: Any) -> tuple[str | None, str | None]:
    if not isinstance(value, str) or not value.strip():
        return None, None
    reference = value.strip()
    for source in ("demo", "crm"):
        prefix = f"{source}:"
        if reference.startswith(prefix) and reference[len(prefix):]:
            return source, reference[len(prefix):]
    return None, reference


def _function_call_parts(response: Any) -> list[Any]:
    if not response.candidates:
        return []
    return [part for part in (response.candidates[0].content.parts or []) if part.function_call]


def _sanitize_unverified_proximity(answer: str, requested_location: str) -> str:
    answer = re.sub(
        r"\b(?:nearby|nearest|closest)\s+(areas?|locations?|neighbou?rhoods?|options?|properties|listings|homes)\b",
        lambda match: f"other Chennai {match.group(1)}",
        answer,
        flags=re.IGNORECASE,
    )
    return re.sub(
        rf"\b(?:near|around|close to|in the vicinity of)\s+(?:the\s+)?{re.escape(requested_location)}\b",
        "elsewhere in Chennai",
        answer,
        flags=re.IGNORECASE,
    )


def _fallback_requirements(message: str, db: Session) -> dict[str, Any]:
    normalized = message.casefold()
    requirements: dict[str, Any] = {}
    budget_match = re.search(
        r"(?:under|below|less than|upto|up to|maximum|max|budget(?: is)?|price(?: is)?|around)?\s*"
        r"(?:₹|rs\.?|inr)?\s*([0-9][0-9,.]*)\s*(lakh|lakhs|crore|crores|cr)\b",
        normalized,
    )
    if budget_match is None:
        budget_match = re.search(
            r"(?:under|below|less than|upto|up to|maximum|max|budget(?: is)?|₹|rs\.?|inr)\s*"
            r"([0-9][0-9,.]*)",
            normalized,
        )
    if budget_match:
        amount = float(budget_match.group(1).replace(",", ""))
        unit = budget_match.group(2) if budget_match.lastindex and budget_match.lastindex >= 2 else None
        if unit and unit.startswith("l"):
            amount *= 100_000
        elif unit and unit.startswith("c"):
            amount *= 10_000_000
        requirements["budget"] = amount

    bhk_match = re.search(r"\b([1-9])\s*(?:bhk|bedroom)", normalized)
    if bhk_match:
        requirements["bhk"] = int(bhk_match.group(1))

    if re.search(r"\b(?:rent|rental|lease)\b", normalized):
        requirements["transaction_type"] = "rent"
    elif re.search(r"\b(?:buy|sale|purchase|invest)\b", normalized):
        requirements["transaction_type"] = "sale"

    for property_type in ("apartment", "villa", "plot", "commercial", "independent house"):
        if property_type in normalized:
            requirements["property_type"] = property_type.title()
            break

    known_locations = {
        location
        for item in db.scalars(select(Property).where(Property.is_demo.is_(True))).all()
        for location in (item.location, item.city)
        if location
    }
    matched_location = next(
        (
            location
            for location in sorted(known_locations, key=len, reverse=True)
            if location.casefold() in normalized
        ),
        None,
    )
    if matched_location:
        requirements["location"] = matched_location
    elif (
        re.fullmatch(r"[\w\s.'-]{2,80}", normalized)
        and not re.search(r"\b(?:hi|hello|hey|help|thanks|thank|goodbye|bye|property|properties|buy|rent|budget|bhk)\b", normalized)
    ):
        requirements["location"] = message.strip().title()
    return requirements


def _fallback_response(db: Session, conversation_id: str) -> tuple[str, list[dict[str, Any]]]:
    history = db.scalars(
        select(ChatMessage)
        .where(ChatMessage.conversation_id == conversation_id)
        .order_by(ChatMessage.id.desc())
        .limit(20)
    ).all()
    latest_message = next((item.content for item in history if item.role == "user"), "")
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation_id))
    requirements = dict(enquiry.requirements or {}) if enquiry else {}
    requirements.update(_fallback_requirements(latest_message, db))
    inventory = search_inventory(db, {
        "location": requirements.get("location"),
        "transaction_type": requirements.get("transaction_type"),
        "property_type": requirements.get("property_type"),
        "bhk": requirements.get("bhk"),
        "max_budget": requirements.get("budget"),
    }, include_demo=haven_demo_listings_enabled())
    conversation = db.get(Conversation, conversation_id)
    if conversation and conversation.channel == "telegram":
        if inventory["crm_status"] != "connected":
            return f"{inventory['crm_error']} Please try again later.", []
        properties = [
            item for item in inventory["properties"]
            if item.get("source") == "crm"
        ][:16]
    else:
        properties = inventory["properties"][:16]
    if not properties:
        if inventory["crm_status"] != "connected":
            return f"{inventory['crm_error']} Please try again later.", []
        return "I couldn't find a matching property right now. Please try a different location or budget.", []

    lines = ["Here are a few options matching your request:"]
    for item in properties[:6]:
        location = ", ".join(filter(None, (item.get("location"), item.get("city"))))
        amount = float(item.get("price") or 0)
        details = [
            item.get("property_type"),
            f"{item.get('bhk')} BHK" if item.get("bhk") else None,
            location,
            f"₹{amount:,.0f}",
        ]
        lines.append(f"- **{item.get('name')}** — {' · '.join(part for part in details if part)}")
    lines.append("Would you like to learn more about any of these properties or request a site visit?")
    return "\n".join(lines), properties


def respond(
    db: Session,
    conversation_id: str,
    *,
    isolated_mode: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Gemini is not configured. Add GEMINI_API_KEY to the project .env file.")
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(timeout=60_000),
    )
    history = db.scalars(
        select(ChatMessage)
        .where(ChatMessage.conversation_id == conversation_id)
        .order_by(ChatMessage.id.desc())
        .limit(30)
    ).all()
    history.reverse()
    contents = [
        types.Content(
            role="model" if item.role in ("model", "employee") else "user",
            parts=[types.Part.from_text(text=item.content)],
        )
        for item in history
    ]
    enquiry = db.scalar(
        select(Enquiry).where(Enquiry.conversation_id == conversation_id)
    )
    if enquiry and isinstance(enquiry.requirements, dict):
        stored_requirements = enquiry.requirements
        context_requirements = {
            key: stored_requirements[key]
            for key in (
                "location",
                "customer_intent",
                "property_type",
                "property_type_flexible",
                "bhk",
                "bhk_flexible",
                "budget",
                "budget_flexible",
                "furnishing",
                "amenities",
                "min_area",
                "max_area",
                "selected_property_ref",
            )
            if stored_requirements.get(key) is not None
        }
        known_listings = stored_requirements.get("recommended_properties")
        if isinstance(known_listings, list):
            context_requirements["shown_crm_listings"] = [
                {
                    "name": item.get("name"),
                    "property_ref": item.get("property_ref"),
                }
                for item in known_listings
                if isinstance(item, dict)
                and item.get("name")
                and item.get("property_ref")
            ]
        if context_requirements:
            contents.insert(
                0,
                types.Content(
                    role="user",
                    parts=[types.Part.from_text(
                        text=(
                            "Application context for this conversation, not a new message: "
                            + json.dumps(context_requirements, ensure_ascii=True)
                        )
                    )],
                ),
            )
    tool = types.Tool(function_declarations=_TOOL_DECLARATIONS)
    tool_config = types.GenerateContentConfig(
        system_instruction=_ISOLATED_TEST_SYSTEM_INSTRUCTION if isolated_mode else _SYSTEM_INSTRUCTION,
        tools=[tool],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        temperature=0.35,
    )
    all_properties: dict[str, dict[str, Any]] = {}
    extracted: dict[str, Any] = {}
    category = "general"
    summary = ""
    has_location_relaxed_alternatives = False
    crm_inventory_unavailable = False
    crm_inventory_not_configured = False

    for round_number in range(1, MAX_TOOL_CALL_ROUNDS + 1):
        logger.info("[GEMINI] Request started: model=%s round=%s", MODEL, round_number)
        response = client.models.generate_content(model=MODEL, contents=contents, config=tool_config)
        calls = _function_call_parts(response)
        logger.info(
            "[GEMINI] Response received: model=%s round=%s function_calls=%s",
            MODEL,
            round_number,
            len(calls),
        )
        if not calls:
            answer = (response.text or "").strip()
            if not answer:
                raise RuntimeError("Gemini returned an empty response.")
            if response.candidates:
                contents.append(response.candidates[0].content)
            break
        contents.append(response.candidates[0].content)
        function_responses = []
        for part in calls:
            call = part.function_call
            args = dict(call.args or {})
            result = _execute_tool(call.name, args, db, conversation_id, isolated_mode=isolated_mode)
            if call.name == "extract_customer_requirements":
                extracted.update(result.get("requirements", {}))
            elif call.name == "classify_enquiry":
                category = result.get("category", category)
                summary = result.get("summary", summary)
            elif call.name == "search_properties":
                has_location_relaxed_alternatives |= result.get("alternatives_location_filter_relaxed", False)
                crm_inventory_unavailable |= result.get("crm_status") == "unavailable"
                crm_inventory_not_configured |= result.get("crm_status") == "not_configured"
                for property_item in result.get("properties", []) + result.get("alternatives", []):
                    reference = property_item.get("property_ref") or f"{property_item.get('source', 'unknown')}:{property_item['property_id']}"
                    all_properties[reference] = property_item
            elif call.name in ("get_property_details", "compare_properties"):
                properties = result.get("properties", [])
                if result.get("property"):
                    properties.append(result["property"])
                for property_item in properties:
                    reference = property_item.get("property_ref") or (
                        f"{property_item.get('source', 'unknown')}:{property_item['property_id']}"
                    )
                    all_properties[reference] = property_item
            function_responses.append(types.Part.from_function_response(name=call.name, response=result))
        contents.append(types.Content(role="user", parts=function_responses))
    else:
        raise RuntimeError(f"Gemini exceeded the maximum tool-call rounds ({MAX_TOOL_CALL_ROUNDS}).")

    extracted_location = extracted.get("location")
    if not db.scalar(select(Enquiry.id).where(Enquiry.conversation_id == conversation_id)):
        _save_enquiry(db, conversation_id, {"requirements": extracted, "category": category, "summary": summary})
    elif extracted or category != "general" or summary:
        _save_enquiry(db, conversation_id, {"requirements": extracted, "category": category, "summary": summary})
    if has_location_relaxed_alternatives and extracted_location:
        answer = _sanitize_unverified_proximity(answer, extracted_location)
    if crm_inventory_unavailable or crm_inventory_not_configured:
        all_properties = {
            reference: item
            for reference, item in all_properties.items()
            if item.get("source") == "haven_demo"
        }
        crm_message = (
            "Property listings are temporarily unavailable."
            if crm_inventory_unavailable
            else "Property listings are not currently available."
        )
        if all_properties:
            answer = (
                f"{crm_message} The Haven demo listings below are illustrative and are not "
                "verified live properties. Please confirm actual availability with the property team."
            )
        else:
            answer = f"{crm_message} Please try again later or contact the property team."
    return answer, list(all_properties.values())


def generate_response(
    db: Session,
    conversation_id: str,
    *,
    isolated_mode: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    try:
        if isolated_mode:
            return respond(db, conversation_id, isolated_mode=True)
        return respond(db, conversation_id)
    except (APIError, RuntimeError) as exc:
        logger.exception("Gemini API request failed")
        if isolated_mode:
            raise
        return _fallback_response(db, conversation_id)
