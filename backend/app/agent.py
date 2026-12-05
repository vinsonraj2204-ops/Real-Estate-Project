import json
import logging
import os
import re
from typing import Any

from google import genai
from google.genai import types
from google.genai.errors import APIError
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import ChatMessage, Conversation, Enquiry, Property

logger = logging.getLogger(__name__)
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

_REQUIREMENTS_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "customer_name": {"type": "STRING"},
        "phone": {"type": "STRING"},
        "email": {"type": "STRING"},
        "property_type": {"type": "STRING"},
        "bhk": {"type": "INTEGER"},
        "location": {"type": "STRING"},
        "budget": {"type": "NUMBER", "description": "Budget in INR. Convert lakh/crore amounts to rupees."},
        "size_sqft": {"type": "INTEGER"},
        "transaction_type": {"type": "STRING", "enum": ["sale", "rent"]},
        "furnishing": {"type": "STRING"},
        "possession_preference": {"type": "STRING"},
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
        "description": "Search the actual local property database; call before recommending any listing.",
        "parameters": {"type": "OBJECT", "properties": {"location": {"type": "STRING"}, "property_type": {"type": "STRING"}, "bhk": {"type": "INTEGER"}, "max_budget": {"type": "NUMBER", "description": "Maximum price in INR"}, "transaction_type": {"type": "STRING", "enum": ["sale", "rent"]}, "furnishing": {"type": "STRING"}, "availability": {"type": "STRING"} }},
    },
    {
        "name": "get_property_details",
        "description": "Get full details for a listing by its exact property ID.",
        "parameters": {"type": "OBJECT", "properties": {"property_id": {"type": "STRING"}}, "required": ["property_id"]},
    },
    {
        "name": "compare_properties",
        "description": "Compare existing listings by property ID using database facts.",
        "parameters": {"type": "OBJECT", "properties": {"property_ids": {"type": "ARRAY", "items": {"type": "STRING"}}}, "required": ["property_ids"]},
    },
    {
        "name": "check_property_availability",
        "description": "Check current availability for an existing listing ID.",
        "parameters": {"type": "OBJECT", "properties": {"property_id": {"type": "STRING"}}, "required": ["property_id"]},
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

_SYSTEM_INSTRUCTION = """You are Haven, an experienced, friendly Chennai real-estate sales consultant. Sound natural, professional and concise; avoid robotic openings and unnecessary repetition.
Inventory is DEMO DATA only, not verified real-world availability; clearly disclose this whenever discussing a listing.
Never invent prices, features, availability, or property details. Search the database before recommending listings and use only returned results. If there are no exact matches, say so plainly, then offer the database-backed alternatives returned by the search tool. State their actual locations. The database has no distance data: do not call alternatives nearby, closest, nearest, or near the requested location.
For every customer message, extract requirements, classify the enquiry and save the lead. Merge new facts with the conversation context; never overwrite a known fact with an unknown value.
Ask only for useful missing information and never repeat questions already answered. For a property search result, invite the customer to learn more or request a site visit; do not claim a visit is booked.
Budgets and prices are INR. Sale budgets must be converted to rupees. Rental prices are monthly rent in INR.
Keep conversational text separate from the property cards supplied by the database. Use clean, standard Markdown when it improves readability: short paragraphs, bold listing names, and bullets for key facts. Never emit escaped Markdown, raw HTML, backslash-decorated text, or fabricated listing data.
For no-exact-match results, briefly explain which search constraint was relaxed, name up to three actual alternatives, and ask which location or requirement the customer would like to explore. Do not present alternatives as exact matches.
Format listings with a brief introduction, a bold property name, readable fact bullets, a useful next step, and a short demonstration-inventory disclaimer. Base every factual statement on tool results. Never expose internal tool names."""


def _property_dict(property: Property) -> dict[str, Any]:
    return {
        "property_id": property.id,
        "name": property.name,
        "property_type": property.property_type,
        "location": property.location,
        "price": property.price,
        "transaction_type": property.transaction_type,
        "bhk": property.bhk,
        "square_feet": property.square_feet,
        "bedrooms": property.bedrooms,
        "bathrooms": property.bathrooms,
        "amenities": property.amenities,
        "parking": property.parking,
        "furnishing": property.furnishing,
        "availability": property.availability,
        "possession_date": property.possession_date,
        "description": property.description,
        "image_url": property.image_url,
        "demo_data": True,
    }


def _save_enquiry(db: Session, conversation_id: str, values: dict[str, Any]) -> dict[str, Any]:
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation_id))
    if enquiry is None:
        enquiry = Enquiry(conversation_id=conversation_id)
        db.add(enquiry)
    for field in ("customer_name", "phone", "email", "category", "summary"):
        value = values.get(field)
        if value:
            setattr(enquiry, field, value)
    if values.get("requirements"):
        enquiry.requirements = {**(enquiry.requirements or {}), **values["requirements"]}
    db.commit()
    db.refresh(enquiry)
    return {"enquiry_id": enquiry.id, "lead_status": enquiry.lead_status, "saved": True}


def _execute_tool(name: str, args: dict[str, Any], db: Session, conversation_id: str) -> dict[str, Any]:
    if name == "extract_customer_requirements":
        return {"requirements": args.get("requirements", {})}
    if name == "classify_enquiry":
        return {"category": args.get("category", "general"), "summary": args.get("summary", "")}
    if name == "search_properties":
        non_location_filters = [Property.transaction_type == args.get("transaction_type", "sale")]
        location = (args.get("location") or "").strip()
        location_filter = location and location.casefold() not in {
            "chennai",
            "near chennai",
            "greater chennai",
            "chennai city",
        }
        for key in ("property_type", "furnishing", "availability"):
            if args.get(key):
                non_location_filters.append(getattr(Property, key).ilike(f"%{args[key].strip()}%"))
        if args.get("bhk") is not None:
            non_location_filters.append(Property.bhk == args["bhk"])
        if args.get("max_budget") is not None:
            non_location_filters.append(Property.price <= args["max_budget"])
        exact_filters = list(non_location_filters)
        if location_filter:
            exact_filters.append(Property.location.ilike(f"%{location}%"))
        matches = db.scalars(select(Property).where(*exact_filters).order_by(Property.price).limit(8)).all()
        alternatives = []
        if not matches and location_filter:
            alternatives = db.scalars(
                select(Property).where(*non_location_filters).order_by(Property.price).limit(3)
            ).all()
        return {
            "demo_data": True,
            "count": len(matches),
            "properties": [_property_dict(item) for item in matches],
            "alternatives": [_property_dict(item) for item in alternatives],
            "alternatives_location_filter_relaxed": bool(alternatives),
        }
    if name == "get_property_details":
        property_item = db.get(Property, args["property_id"])
        return {"property": _property_dict(property_item)} if property_item else {"error": "Property ID not found in the database."}
    if name == "compare_properties":
        items = [db.get(Property, property_id) for property_id in args["property_ids"][:5]]
        return {"demo_data": True, "properties": [_property_dict(item) for item in items if item]}
    if name == "check_property_availability":
        property_item = db.get(Property, args["property_id"])
        return {"property_id": args["property_id"], "availability": property_item.availability, "demo_data": True} if property_item else {"error": "Property ID not found in the database."}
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


def respond(db: Session, conversation_id: str) -> tuple[str, list[dict[str, Any]]]:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("Gemini is not configured. Add GEMINI_API_KEY to the project .env file.")
    client = genai.Client(api_key=api_key)
    history = db.scalars(
        select(ChatMessage)
        .where(ChatMessage.conversation_id == conversation_id)
        .order_by(ChatMessage.id.desc())
        .limit(30)
    ).all()
    history.reverse()
    contents = [types.Content(role=item.role, parts=[types.Part.from_text(text=item.content)]) for item in history]
    tool = types.Tool(function_declarations=_TOOL_DECLARATIONS)
    tool_config = types.GenerateContentConfig(
        system_instruction=_SYSTEM_INSTRUCTION,
        tools=[tool],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        temperature=0.35,
    )
    all_properties: dict[str, dict[str, Any]] = {}
    extracted: dict[str, Any] = {}
    category = "general"
    summary = ""
    has_location_relaxed_alternatives = False

    for _ in range(6):
        response = client.models.generate_content(model=MODEL, contents=contents, config=tool_config)
        calls = _function_call_parts(response)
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
            result = _execute_tool(call.name, args, db, conversation_id)
            if call.name == "extract_customer_requirements":
                extracted.update(result.get("requirements", {}))
            elif call.name == "classify_enquiry":
                category = result.get("category", category)
                summary = result.get("summary", summary)
            elif call.name == "search_properties":
                has_location_relaxed_alternatives |= result.get("alternatives_location_filter_relaxed", False)
                for property_item in result.get("properties", []) + result.get("alternatives", []):
                    all_properties[property_item["property_id"]] = property_item
            elif call.name in ("get_property_details", "compare_properties"):
                properties = result.get("properties", [])
                if result.get("property"):
                    properties.append(result["property"])
                for property_item in properties:
                    all_properties[property_item["property_id"]] = property_item
            function_responses.append(types.Part.from_function_response(name=call.name, response=result))
        contents.append(types.Content(role="user", parts=function_responses))
    else:
        raise RuntimeError("Gemini exceeded the maximum tool-call rounds.")

    if not db.scalar(select(Enquiry.id).where(Enquiry.conversation_id == conversation_id)):
        _save_enquiry(db, conversation_id, {"requirements": extracted, "category": category, "summary": summary})
    elif extracted or category != "general" or summary:
        _save_enquiry(db, conversation_id, {"requirements": extracted, "category": category, "summary": summary})
    if has_location_relaxed_alternatives and extracted.get("location"):
        answer = _sanitize_unverified_proximity(answer, extracted["location"])
    return answer, list(all_properties.values())


def generate_response(db: Session, conversation_id: str) -> tuple[str, list[dict[str, Any]]]:
    try:
        return respond(db, conversation_id)
    except APIError as exc:
        logger.exception("Gemini API request failed")
        if getattr(exc, "code", None) == 429:
            raise RuntimeError("Gemini is rate limited right now. Please try again shortly.") from exc
        raise RuntimeError("Gemini could not process this message. Please try again.") from exc
