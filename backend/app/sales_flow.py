import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from .agent import search_inventory
from .models import Enquiry

_EMAIL_PATTERN = re.compile(
    r"(?<![\w.+-])[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?"
    r"(?:\.[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?)+(?![\w.-])",
    re.IGNORECASE,
)
_PHONE_PATTERN = re.compile(r"(?<!\w)\+?\d(?:[\d\s().-]{6,}\d)(?!\w)")
_CALLBACK_TIMEZONE = "Asia/Kolkata"
_COMMUNICATION_PROMPT = (
    "Would you like to connect with our property team through Live Chat or Phone Call?"
)
_COMMUNICATION_ACTIONS = [
    {"label": "Live Chat", "value": "Live Chat"},
    {"label": "Phone Call", "value": "Phone Call"},
]
_MONTHS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7,
    "jul": 7, "august": 8, "aug": 8, "september": 9, "sept": 9, "sep": 9,
    "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12,
    "dec": 12,
}
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


@dataclass
class SalesTurn:
    message: str
    properties: list[dict[str, Any]] = field(default_factory=list)
    actions: list[dict[str, str]] = field(default_factory=list)
    followup_message: str | None = None
    followup_actions: list[dict[str, str]] = field(default_factory=list)
    suppress_response: bool = False
    should_sync: bool = False
    should_handoff: bool = False
    retry_required: bool = False


def _intent_from_text(text: str) -> tuple[str | None, str | None, str | None]:
    normalized = text.casefold()
    if re.search(r"\b(?:sell|selling|seller|list my property|list my home)\b", normalized):
        return "SELL", "seller", "sale"
    if re.search(r"\b(?:rent|rental|tenant|lease)\b", normalized):
        return "RENT", "tenant", "rent"
    if re.search(r"\b(?:buy|buying|purchase|purchasing|buyer|invest|investor)\b", normalized):
        return "BUY", "investor" if re.search(r"\b(?:invest|investor)\b", normalized) else "buyer", "sale"
    return None, None, None


def _extract_name(text: str, awaiting_name: bool) -> str | None:
    match = re.search(
        r"\b(?:my name is|name is|i am|i'm|this is|call me)\s+"
        r"([\w][\w.'’\-]*(?:\s+[\w][\w.'’\-]*){0,3})",
        text,
        re.IGNORECASE,
    )
    candidate = match.group(1) if match else None
    if candidate:
        candidate = re.split(
            r"\b(?:and i|i want|i'm looking|looking|buy|sell|rent|in|near|from)\b",
            candidate,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
    elif awaiting_name and "@" not in text and not re.search(r"\d{7}", text):
        candidate = re.split(
            r"\b(?:and i|i want|buy|sell|rent|in|near|from)\b|[,;]",
            text,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
    if not candidate:
        return None
    candidate = " ".join(candidate.strip(" \t\r\n.,!?").split())
    if len(candidate) < 2 or len(candidate) > 100:
        return None
    if re.search(r"\b(?:looking|searching|interested|buying|selling|renting|property|home|house|apartment)\b", candidate, re.IGNORECASE):
        return None
    if _EMAIL_PATTERN.search(candidate) or _PHONE_PATTERN.search(candidate):
        return None
    return candidate


def _extract_location(text: str, awaiting_location: bool) -> str | None:
    match = re.search(
        r"\b(?:in|near|around|at)\s+"
        r"([A-Za-z][A-Za-z0-9 .'-]{1,70}?)"
        r"(?=,|[.!?;]|$|\b(?:under|below|within|over|budget|price|with|having|"
        r"and i|and my|with a|for a|for my|for|around|approximately|approx)\b)",
        text,
        re.IGNORECASE,
    )
    candidate = match.group(1) if match else None
    if candidate is None and awaiting_location:
        candidate = text.strip()
    if candidate is None:
        return None
    candidate = " ".join(candidate.strip(" \t\r\n.,!?;").split())
    if not candidate or len(candidate) > 80:
        return None
    if re.search(r"@", candidate) or _PHONE_PATTERN.search(candidate):
        return None
    return candidate


def _answers_current_sales_step(text: str, step: str) -> bool:
    if step == "name":
        if re.search(r"\b(?:my name is|name is|this is|call me)\s+\S+", text, re.IGNORECASE):
            return True
        words = re.sub(r"[?.!,]+$", "", text.strip()).split()
        return bool(
            1 <= len(words) <= 4
            and words[0].casefold() not in {
                "what", "who", "where", "when", "why", "how", "can", "could", "would",
            }
        )
    if step == "location":
        return bool(
            re.search(r"\b(?:in|near|around|at)\s+[A-Za-z]", text, re.IGNORECASE)
            or re.fullmatch(r"[A-Za-z][A-Za-z .'-]{0,78}[?.!]?", text.strip())
        )
    if step == "intent":
        return _intent_from_text(text)[0] is not None
    if step in {"seller_property_type", "property_type"}:
        return bool(_extract_property_preferences(text, current_step=step).get("property_type"))
    if step == "bhk":
        preferences = _extract_property_preferences(text, current_step=step)
        return "bhk" in preferences or preferences.get("bhk_flexible") is True
    if step in {"budget", "seller_expected_price"}:
        preferences = _extract_property_preferences(text, current_step=step)
        return "budget" in preferences or preferences.get("budget_flexible") is True
    if step == "callback_time":
        return bool(
            _parse_date(text, datetime.now(ZoneInfo(_CALLBACK_TIMEZONE)))[0]
            or _parse_time(text)[0]
        )
    if step == "phone":
        return bool(_extract_contact(text, awaiting_phone=True, awaiting_email=False).get("phone"))
    if step == "email":
        return bool(_extract_contact(text, awaiting_phone=False, awaiting_email=True).get("email"))
    if step in {"contact", "live_chat_contact"}:
        return bool(_extract_contact(
            text,
            awaiting_phone=False,
            awaiting_email=False,
            awaiting_contact=True,
        ))
    if step == "contact_method":
        return bool(re.search(r"\b(?:live\s*chat|chat|phone\s*call|call)\b", text, re.IGNORECASE))
    return False


def _extract_property_preferences(
    text: str,
    *,
    current_step: str | None = None,
) -> dict[str, Any]:
    values: dict[str, Any] = {}
    normalized = text.casefold()
    if re.fullmatch(r"\s*(?:any|no preference|doesn't matter|does not matter|flexible)\s*[.!]?\s*", normalized):
        if current_step == "property_type":
            values["property_type_flexible"] = True
        elif current_step == "bhk":
            values["bhk_flexible"] = True
        elif current_step in {"budget", "seller_expected_price"}:
            values["budget_flexible"] = True
    if re.search(r"\b(?:any|no preference|doesn't matter|does not matter)\b.{0,20}\b(?:type|property)\b", normalized):
        values["property_type_flexible"] = True
    bhk = re.search(r"\b([1-9])\s*(?:bhk|bed(?:room)?s?)\b", normalized)
    if bhk:
        values["bhk"] = int(bhk.group(1))
        values.pop("bhk_flexible", None)
    elif re.search(r"\b(?:any|no preference|doesn't matter|does not matter)\b.{0,20}\b(?:bhk|bedrooms?)\b", normalized):
        values["bhk_flexible"] = True

    property_types = (
        (r"\b(?:apartment|flat)\b", "Apartment"),
        (r"\b(?:villa)\b", "Villa"),
        (r"\b(?:land|plot)\b", "Plot"),
        (r"\b(?:independent house|house)\b", "House"),
        (r"\bcommercial\b", "Commercial"),
    )
    for pattern, property_type in property_types:
        if re.search(pattern, normalized):
            values["property_type"] = property_type
            break
    if values.get("property_type"):
        values.pop("property_type_flexible", None)

    budget = re.search(
        r"(?:under|below|less than|up to|upto|within|budget(?: is)?|price(?: is)?|₹|rs\.?|inr)?\s*"
        r"([0-9]+(?:[.,][0-9]+)?)\s*(lakh|lakhs|lac|lacs|crore|crores|cr)\b",
        normalized,
    )
    if budget:
        amount = float(budget.group(1).replace(",", ""))
        unit = budget.group(2)
        values["budget"] = amount * (10_000_000 if unit.startswith(("c", "cr")) else 100_000)
        values["budget_currency"] = "INR"
        values.pop("budget_flexible", None)
    elif re.search(
        r"\b(?:budget|price)\b.{0,20}\b(?:flexible|open|not fixed|no preference|no limit)\b|"
        r"\b(?:no|any)\s+(?:set\s+)?(?:budget|price)\b",
        normalized,
    ):
        values["budget_flexible"] = True

    furnishing = re.search(r"\b(fully furnished|semi[- ]furnished|unfurnished)\b", normalized)
    if furnishing:
        values["furnishing"] = furnishing.group(1).replace("-", " ").title()
    area = re.search(
        r"\b(?:at least|minimum|over|above)\s*([0-9][0-9,]*)\s*(?:sq\.?\s*ft|sqft|square feet)\b",
        normalized,
    )
    if area:
        values["min_area"] = int(area.group(1).replace(",", ""))
    area = re.search(
        r"\b(?:under|below|up to|maximum|max)\s*([0-9][0-9,]*)\s*(?:sq\.?\s*ft|sqft|square feet)\b",
        normalized,
    )
    if area:
        values["max_area"] = int(area.group(1).replace(",", ""))
    amenities = [
        amenity
        for pattern, amenity in (
            (r"\bpool\b|\bswimming pool\b", "pool"),
            (r"\bgym\b|\bfitness center\b", "gym"),
            (r"\bparking\b", "parking"),
            (r"\bgarden\b", "garden"),
            (r"\blift\b|\belevator\b", "lift"),
            (r"\bsecurity\b", "security"),
        )
        if re.search(pattern, normalized)
        and not re.search(rf"\b(?:no|without)\s+(?:a\s+)?{pattern}", normalized)
    ]
    if amenities:
        values["amenities"] = amenities

    additional_preferences = re.search(
        r"\b(?:with|prefer(?:ring)?|need(?:ing)?|want(?:ing)?)\s+([^.!?;]{2,120})",
        text,
        re.IGNORECASE,
    )
    if additional_preferences:
        values["additional_requirements"] = additional_preferences.group(1).strip(" ,")
    return values


def _extract_contact(
    text: str,
    *,
    awaiting_phone: bool,
    awaiting_email: bool,
    awaiting_contact: bool = False,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    email = _EMAIL_PATTERN.search(text)
    if email:
        candidate = email.group(0).strip().lower()
        if len(candidate) <= 254:
            result["email"] = candidate
    elif (
        "@" in text
        or (awaiting_email and text.strip())
        or (awaiting_contact and re.search(r"\bemail\b", text, re.IGNORECASE))
    ):
        result["email_invalid"] = True

    phone_matches = list(_PHONE_PATTERN.finditer(text))
    phone_match = next(
        (
            match for match in phone_matches
            if len(re.sub(r"\D", "", match.group(0))) in {10, 12}
        ),
        None,
    )
    phone_was_requested = awaiting_phone or bool(
        re.search(r"\b(?:phone|mobile|telephone|contact number)\b", text, re.IGNORECASE)
    )
    phone_context = _EMAIL_PATTERN.sub("", text)
    if awaiting_contact and (
        phone_match
        or re.search(r"\d|phone|mobile|telephone|contact number", phone_context, re.IGNORECASE)
    ):
        phone_was_requested = True
    if phone_match and (phone_was_requested or phone_match.group(0).lstrip().startswith("+")):
        raw_phone = phone_match.group(0).strip()
        digits = re.sub(r"\D", "", raw_phone)
        mobile = digits if len(digits) == 10 else digits[2:] if digits.startswith("91") else ""
        if len(mobile) == 10 and mobile[0] in "6789":
            result["phone"] = f"+91{mobile}"
        else:
            result["phone_invalid"] = True
    elif phone_was_requested and (awaiting_phone or awaiting_contact):
        result["phone_invalid"] = True
    return result


def _parse_date(text: str, local_now: datetime) -> tuple[date | None, str | None]:
    normalized = text.casefold()
    today = local_now.date()
    if re.search(r"\bday after tomorrow\b", normalized):
        return today + timedelta(days=2), None
    if re.search(r"\btomorrow\b", normalized):
        return today + timedelta(days=1), None
    if re.search(r"\btoday\b", normalized):
        return today, None

    iso = re.search(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", normalized)
    if iso:
        try:
            return date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3))), None
        except ValueError:
            return None, "That date does not exist. Which upcoming date would you prefer?"

    numeric = re.search(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{4}))?\b", normalized)
    if numeric:
        first, second = int(numeric.group(1)), int(numeric.group(2))
        year = int(numeric.group(3) or today.year)
        if first <= 12 and second <= 12 and first != second:
            return None, f"Could you clarify whether {numeric.group(0)} means {first}/{second} or {second}/{first}?"
        day, month = (first, second) if first > 12 else (second, first)
        try:
            value = date(year, month, day)
        except ValueError:
            return None, "That date does not exist. Which upcoming date would you prefer?"
        if not numeric.group(3) and value < today:
            value = date(year + 1, month, day)
        return value, None

    month_pattern = "|".join(sorted(_MONTHS, key=len, reverse=True))
    named = re.search(
        rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({month_pattern})(?:,?\s+(20\d{{2}}))?\b",
        normalized,
    )
    if not named:
        named = re.search(
            rf"\b({month_pattern})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(20\d{{2}}))?\b",
            normalized,
        )
        day = int(named.group(2)) if named else 0
        month = _MONTHS[named.group(1)] if named else 0
        year = int(named.group(3)) if named and named.group(3) else today.year
        explicit_year = bool(named and named.group(3))
    else:
        day = int(named.group(1))
        month = _MONTHS[named.group(2)]
        year = int(named.group(3)) if named.group(3) else today.year
        explicit_year = bool(named.group(3))
    if named:
        try:
            value = date(year, month, day)
        except ValueError:
            return None, "That date does not exist. Which upcoming date would you prefer?"
        if value < today and not explicit_year:
            try:
                value = date(year + 1, month, day)
            except ValueError:
                return None, "That date does not exist. Which upcoming date would you prefer?"
        return value, None

    weekday = re.search(r"\b(next|coming|this)?\s*(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", normalized)
    if weekday:
        target = _WEEKDAYS.index(weekday.group(2))
        offset = (target - today.weekday()) % 7
        if offset == 0 and weekday.group(1) != "this":
            offset = 7
        elif weekday.group(1) in {"next", "coming"} and offset < 7:
            offset += 7
        return today + timedelta(days=offset), None
    return None, None


def _parse_time(text: str) -> tuple[time | None, str | None]:
    normalized = text.casefold()
    if re.search(r"\b(?:noon|midday)\b", normalized):
        return time(12, 0), None
    if re.search(r"\bmidnight\b", normalized):
        return time(0, 0), None

    natural_period = re.search(
        r"\b(\d{1,2})(?::([0-5]\d))?\s*(?:in the\s+)?(morning|afternoon|evening)\b",
        normalized,
    )
    if natural_period:
        hour = int(natural_period.group(1))
        minute = int(natural_period.group(2) or 0)
        if not 1 <= hour <= 12:
            return None, "What specific time would you prefer?"
        if natural_period.group(3) in {"afternoon", "evening"} and hour < 12:
            hour += 12
        if natural_period.group(3) == "morning" and hour == 12:
            hour = 0
        return time(hour, minute), None

    twelve_hour = re.search(r"\b(\d{1,2})(?::([0-5]\d))?\s*(a\.?m\.?|p\.?m\.?)\b", normalized)
    if twelve_hour:
        hour = int(twelve_hour.group(1))
        if not 1 <= hour <= 12:
            return None, "What specific time would you prefer?"
        hour = hour % 12 + (12 if twelve_hour.group(3).startswith("p") else 0)
        return time(hour, int(twelve_hour.group(2) or 0)), None

    twenty_four_hour = re.search(r"\b(?:at\s*)?([01]?\d|2[0-3]):([0-5]\d)\b", normalized)
    if twenty_four_hour:
        return time(int(twenty_four_hour.group(1)), int(twenty_four_hour.group(2))), None
    if re.search(r"\b(?:morning|afternoon|evening)\b", normalized):
        period = re.search(r"\b(morning|afternoon|evening)\b", normalized).group(1)
        return None, f"What specific time in the {period} would suit you?"
    if re.search(r"\b(?:at|around|about)\s+\d{1,2}\b", normalized):
        return None, "Would you prefer AM or PM for that time?"
    if re.fullmatch(r"\s*\d{1,2}\s*", normalized):
        return None, "Would you prefer AM or PM for that time?"
    return None, None


def parse_callback_window(
    text: str,
    timezone_name: str,
    *,
    existing_date: str | None = None,
    existing_time: str | None = None,
    now: datetime | None = None,
) -> dict[str, str | None]:
    zone = ZoneInfo(timezone_name)
    current = now or datetime.now(zone)
    current = current.replace(tzinfo=zone) if current.tzinfo is None else current.astimezone(zone)
    parsed_date, date_error = _parse_date(text, current)
    parsed_time, time_error = _parse_time(text)
    if date_error:
        return {"date": None, "time": None, "at": None, "clarification": date_error}
    if time_error:
        return {"date": parsed_date.isoformat() if parsed_date else existing_date, "time": None, "at": None, "clarification": time_error}

    if parsed_date is None and existing_date:
        try:
            parsed_date = date.fromisoformat(existing_date)
        except ValueError:
            parsed_date = None
    if parsed_time is None and existing_time:
        try:
            parsed_time = time.fromisoformat(existing_time)
        except ValueError:
            parsed_time = None
    if parsed_date is None:
        return {"date": None, "time": parsed_time.strftime("%H:%M") if parsed_time else None, "at": None, "clarification": "What day would be convenient for our consultant to call?"}
    if parsed_time is None:
        return {"date": parsed_date.isoformat(), "time": None, "at": None, "clarification": "What specific time would be convenient for the callback?"}

    local_callback = datetime.combine(parsed_date, parsed_time, tzinfo=zone)
    if local_callback <= current:
        return {"date": None, "time": None, "at": None, "clarification": "That time has already passed. What future date and time would be convenient?"}
    return {
        "date": parsed_date.isoformat(),
        "time": parsed_time.strftime("%H:%M"),
        "at": local_callback.astimezone(timezone.utc).isoformat(),
        "clarification": None,
    }


def _looks_like_sales_request(text: str) -> bool:
    intent, _, _ = _intent_from_text(text)
    return bool(
        intent
        or re.search(
            r"\b(?:site[\s-]?visit|property visit|(?:book|schedule|arrange|request|plan).{0,35}\bvisit\b|"
            r"\bvisit\b.{0,50}\b(?:property|home|listing)\b)",
            text,
            re.IGNORECASE,
        )
        or re.search(
            r"\b(?:callback|call back|call me|phone call|consultant|real person|human|"
            r"speak to someone|talk to someone|connect me (?:with|to)|live\s*chat|"
            r"chat with (?:a )?(?:person|colleague|team|agent))\b|"
            r"\b(?:request|schedule|arrange|book|get|need|want).{0,30}\b(?:call|callback)\b",
            text,
            re.IGNORECASE,
        )
        or re.search(
            r"\b(?:tell me more|property details|listing details|more details|show details|"
            r"explore more properties|show me more properties)\b",
            text,
            re.IGNORECASE,
        )
        or re.search(
            r"\b(?:looking(?:\s+for)?|search(?:ing)?\s+for|find|need|want)\b.{0,60}\b"
            r"(?:property|properties|home|house|apartment|flat|villa|land|plot|3\s*bhk|2\s*bhk)\b",
            text,
            re.IGNORECASE,
        )
    )


def _deduplicate_cross_source_properties(properties: list[dict[str, Any]]) -> list[dict[str, Any]]:
    crm_fingerprints: set[tuple[str, str, str]] = set()
    seen_refs: set[str] = set()
    seen_source_ids: set[tuple[str, str]] = set()
    result: list[dict[str, Any]] = []

    def fingerprint(item: dict[str, Any]) -> tuple[str, str, str] | None:
        name = re.sub(r"\W+", " ", str(item.get("name") or item.get("title") or "").casefold()).strip()
        location = re.sub(
            r"\W+",
            " ",
            str(item.get("location") or item.get("locality") or item.get("full_address") or "").casefold(),
        ).strip()
        city = re.sub(r"\W+", " ", str(item.get("city") or "").casefold()).strip()
        if city and city not in location:
            location = f"{location} {city}".strip()
        property_type = re.sub(r"\W+", " ", str(item.get("property_type") or "").casefold()).strip()
        return (name, location, property_type) if name and location else None

    for item in properties:
        if item.get("source") == "crm" or item.get("property_source") == "CRM":
            key = fingerprint(item)
            if key:
                crm_fingerprints.add(key)

    for item in properties:
        source = str(item.get("source") or item.get("property_source") or "").casefold()
        property_id = str(item.get("property_id") or item.get("id") or "").casefold()
        source_id = (source, property_id) if source and property_id else None
        if source_id and source_id in seen_source_ids:
            continue
        property_ref = str(item.get("property_ref") or "")
        if property_ref and property_ref in seen_refs:
            continue
        if source_id:
            seen_source_ids.add(source_id)
        if property_ref:
            seen_refs.add(property_ref)
        is_demo = item.get("demo_data") is True or item.get("source") == "haven_demo"
        key = fingerprint(item)
        if is_demo and key and key in crm_fingerprints:
            continue
        result.append(item)
    return result


def _format_requirements_summary(requirements: dict[str, Any]) -> str:
    intent = requirements.get("customer_intent") or "PROPERTY"
    location = requirements.get("location") or "location not provided"
    parts = [f"{intent} enquiry for {location}"]
    if requirements.get("property_type"):
        parts.append(str(requirements["property_type"]))
    if requirements.get("bhk"):
        parts.append(f"{requirements['bhk']} BHK")
    try:
        budget = float(requirements.get("budget"))
    except (TypeError, ValueError):
        budget = 0
    if budget:
        parts.append(f"budget INR {budget:,.0f}")
    interested_refs = requirements.get("interested_property_refs", [])
    if interested_refs:
        parts.append(f"interested property references {', '.join(interested_refs)}")
    elif requirements.get("interested_property_ids"):
        parts.append(f"interested property IDs {', '.join(requirements['interested_property_ids'])}")
    if requirements.get("seller_property_details"):
        parts.append(f"seller property details: {requirements['seller_property_details']}")
    if requirements.get("preferred_callback_at"):
        parts.append(
            "preferred callback "
            f"{requirements.get('preferred_callback_date')} "
            f"{requirements.get('preferred_callback_time')} "
            f"({requirements.get('preferred_callback_timezone')})"
        )
    return "; ".join(parts)[:2000]


def _format_callback_confirmation(requirements: dict[str, Any]) -> str:
    callback_at = datetime.fromisoformat(str(requirements["preferred_callback_at"]))
    local_callback = callback_at.astimezone(ZoneInfo(_CALLBACK_TIMEZONE))
    date_label = local_callback.strftime("%d %B %Y").lstrip("0")
    time_label = local_callback.strftime("%I:%M %p").lstrip("0")
    return f"I have your availability as {date_label} at {time_label} IST. "


def _callback_enquiry_payload(
    enquiry: Enquiry,
    requirements: dict[str, Any],
    status: str,
) -> dict[str, Any]:
    flow = dict(requirements.get("sales_assistant") or {})
    callback = requirements.get("callback_workflow")
    if not isinstance(callback, dict):
        callback = {}
    existing_callback = requirements.get("callback_enquiry")
    if not isinstance(existing_callback, dict):
        existing_callback = {}
    request_id = callback.get("request_id") or existing_callback.get("request_id")
    recommended_properties = requirements.get("recommended_properties")
    if not isinstance(recommended_properties, list):
        recommended_properties = []
    selected_property = next(
        (
            item for item in recommended_properties
            if isinstance(item, dict)
            and (
                item.get("property_ref") == requirements.get("selected_property_ref")
                or item.get("property_id") == requirements.get("selected_property_id")
            )
        ),
        {},
    )
    return {
        "request_id": request_id,
        "idempotency_key": request_id,
        "status": status,
        "conversation_id": enquiry.conversation_id,
        "customer": {
            "name": enquiry.customer_name or requirements.get("customer_name"),
            "phone": enquiry.phone or requirements.get("phone"),
            "email": enquiry.email or requirements.get("email"),
        },
        "location": requirements.get("location"),
        "intent": requirements.get("customer_intent"),
        "selected_property": {
            "id": requirements.get("selected_property_id"),
            "reference": requirements.get("selected_property_ref"),
            "name": selected_property.get("name"),
        } if requirements.get("selected_property_id") or requirements.get("selected_property_ref") else None,
        "interested_property_ids": list(requirements.get("interested_property_ids") or []),
        "interested_property_refs": list(requirements.get("interested_property_refs") or []),
        "requirements": {
            key: requirements[key]
            for key in (
                "property_type",
                "bhk",
                "budget",
                "seller_property_details",
            )
            if requirements.get(key) is not None
        },
        "preferred_callback": {
            "date": requirements.get("preferred_callback_date"),
            "time": requirements.get("preferred_callback_time"),
            "at": requirements.get("preferred_callback_at"),
            "timezone": requirements.get("preferred_callback_timezone"),
        },
        "workflow_step": flow.get("step"),
    }


def _store_callback_enquiry(requirements: dict[str, Any], callback_enquiry: dict[str, Any]) -> None:
    request_id = callback_enquiry.get("request_id")
    requests = requirements.get("callback_requests")
    if not isinstance(requests, list):
        requests = []
    updated = False
    for index, item in enumerate(requests):
        if isinstance(item, dict) and item.get("request_id") == request_id:
            requests[index] = callback_enquiry
            updated = True
            break
    if not updated:
        requests.append(callback_enquiry)
    requirements["callback_requests"] = requests[-20:]
    requirements["callback_enquiry"] = callback_enquiry


def _start_callback_request(
    enquiry: Enquiry,
    requirements: dict[str, Any],
    flow: dict[str, Any],
) -> None:
    callback_workflow = requirements.get("callback_workflow")
    if not isinstance(callback_workflow, dict):
        callback_workflow = {}
    existing_callback = requirements.get("callback_enquiry")
    if not isinstance(existing_callback, dict):
        existing_callback = {}
    existing_request_id = (
        callback_workflow.get("request_id")
        if callback_workflow.get("status") != "RECORDED"
        else None
    ) or (
        existing_callback.get("request_id")
        if existing_callback.get("status") != "RECORDED"
        else None
    )
    request_id = existing_request_id or str(uuid4())
    requirements["callback_requested"] = True
    requirements["callback_status"] = "CALLBACK_REQUESTED"
    requirements["preferred_callback_timezone"] = _CALLBACK_TIMEZONE
    callback_workflow.update(
        request_id=request_id,
        status="COLLECTING",
        preferred_callback_date=requirements.get("preferred_callback_date"),
        preferred_callback_time=requirements.get("preferred_callback_time"),
        preferred_callback_at=requirements.get("preferred_callback_at"),
        timezone=_CALLBACK_TIMEZONE,
    )
    requirements["callback_workflow"] = callback_workflow
    flow["crm_sync_status"] = "pending"


def build_handoff_summary(enquiry: Enquiry) -> str:
    requirements = dict(enquiry.requirements or {})
    flow = requirements.get("sales_assistant") or {}
    recommended_properties = requirements.get("recommended_properties")
    if not isinstance(recommended_properties, list):
        recommended_properties = []
    selected_property = next(
        (
            item for item in recommended_properties
            if isinstance(item, dict)
            and item.get("property_ref") == requirements.get("selected_property_ref")
        ),
        {},
    )
    lines = [
        "HAVEN property-team handover request",
        f"Customer: {enquiry.customer_name or 'Not provided'}",
        f"Phone: {enquiry.phone or 'Not provided'}",
        f"Email: {enquiry.email or 'Not provided'}",
        f"Location: {requirements.get('location') or 'Not provided'}",
        f"Intent: {requirements.get('customer_intent') or 'Not provided'}",
        f"Property: {requirements.get('property_type') or 'Not specified'}"
        + (f", {requirements['bhk']} BHK" if requirements.get("bhk") else ""),
        f"Budget (INR): {requirements.get('budget') or 'Not specified'}",
        f"Interested properties: {', '.join(requirements.get('interested_property_refs', [])) or ', '.join(requirements.get('interested_property_ids', [])) or 'Not specified'}",
        f"Selected property: {selected_property.get('name') or requirements.get('selected_property_ref') or 'Not selected'}",
        f"Seller property details: {requirements.get('seller_property_details') or 'Not provided'}",
        f"Preferred callback: {requirements.get('preferred_callback_date') or 'Not specified'} "
        f"{requirements.get('preferred_callback_time') or ''} "
        f"({requirements.get('preferred_callback_timezone') or 'timezone not specified'})",
    ]
    if flow.get("customer_notes"):
        lines.append(f"Customer context: {str(flow['customer_notes'])[:500]}")
    return "\n".join(lines)[:4000]


def _advance_sales_conversation_impl(
    db: Session,
    enquiry: Enquiry,
    message: str,
    timezone_name: str,
    *,
    selected_property_ref: str | None = None,
    now: datetime | None = None,
) -> SalesTurn | None:
    requirements = dict(enquiry.requirements or {})
    original_search_criteria = {
        key: requirements.get(key)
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
            "additional_requirements",
        )
    }
    original_property_type = requirements.get("property_type")
    flow = dict(requirements.get("sales_assistant") or {})
    site_visit_workflow = dict(requirements.get("site_visit_workflow") or {})
    text = message.strip()
    step = flow.get("step", "")
    is_retry = step == "crm_retry"
    active = (
        flow.get("status") == "active"
        or is_retry
        or requirements.get("site_visit_requested") is True
        or site_visit_workflow.get("status") in {"SEARCHING", "PROPERTY_SELECTED"}
    )
    affirmative = bool(re.fullmatch(
        r"\s*(?:yes|yeah|yep|sure|please|yes please|that would be great)[.! ]*\s*",
        text,
        re.IGNORECASE,
    ))
    negative = bool(re.fullmatch(
        r"\s*(?:no|no thanks|no thank you|not now|maybe later)[.! ]*\s*",
        text,
        re.IGNORECASE,
    ))
    communication_steps = {"consultant", "contact_method", "communication_selection"}

    if step == "after_callback" and affirmative:
        flow.update(status="active", step="continue")
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        return SalesTurn(message="Sure! What else can I help you with?")
    if step == "after_callback" and negative:
        flow.update(status="complete", step="finished")
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        return SalesTurn(message="Thank you for contacting HAVEN Real Estate. Have a wonderful day!")
    if step == "declined_callback_followup" and affirmative:
        flow.update(status="active", step="continue")
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        return SalesTurn(message="Sure! What else can I help you with?")
    if step == "declined_callback_followup" and negative:
        flow.update(status="complete", step="finished")
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        return SalesTurn(message="Thank you for contacting HAVEN Real Estate. Have a wonderful day!")
    if step == "declined_callback_followup":
        flow.update(status="active", step="continue")
        step = "continue"
    if step in communication_steps and negative:
        flow.update(status="active", step="continue", consultant_declined=True)
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        enquiry.category = "sales"
        enquiry.summary = _format_requirements_summary(requirements)
        return SalesTurn(message="No problem. What else can I help you with?")

    if (
        active
        and "?" in text
        and not affirmative
        and not negative
        and not _looks_like_sales_request(text)
        and not _answers_current_sales_step(text, step)
    ):
        return None

    if not active and not _looks_like_sales_request(text):
        return None
    if flow.get("status") == "complete" and _looks_like_sales_request(text):
        for key in (
            "location", "customer_intent", "customer_type", "transaction_type",
            "property_type", "bhk", "budget", "budget_currency", "callback_requested",
            "preferred_callback_date", "preferred_callback_time", "preferred_callback_at",
            "preferred_callback_timezone", "recommended_property_ids", "recommended_property_refs",
            "recommended_properties", "interested_property_ids", "interested_property_refs",
            "selected_property_id", "selected_property_ref", "site_visit_requested",
            "callback_status",
            "seller_property_details", "seller_property_details_collected",
        ):
            requirements.pop(key, None)
        flow = {"status": "active", "step": "location"}
        flow.pop("last_search_key", None)
        step = "location"

    requirements["customer_timezone"] = timezone_name
    if enquiry.customer_name and not requirements.get("customer_name"):
        requirements["customer_name"] = enquiry.customer_name
    if enquiry.phone and not requirements.get("phone"):
        requirements["phone"] = enquiry.phone
    if enquiry.email and not requirements.get("email"):
        requirements["email"] = enquiry.email

    intent, customer_type, transaction_type = _intent_from_text(text)
    if intent:
        requirements["customer_intent"] = intent
        requirements["customer_type"] = customer_type
        requirements["transaction_type"] = transaction_type
    explicit_site_visit_request = bool(re.search(
        r"\b(?:site[\s-]?visit|property visit|(?:book|schedule|arrange|request|plan).{0,35}\bvisit\b|"
        r"\bvisit\b.{0,50}\b(?:property|home|listing)\b)",
        text,
        re.IGNORECASE,
    ))
    legacy_site_visit_requested = requirements.pop("site_visit_requested", False) is True
    site_visit_requested = (
        explicit_site_visit_request
        or legacy_site_visit_requested
        or site_visit_workflow.get("status") in {"SEARCHING", "PROPERTY_SELECTED"}
    )
    if site_visit_requested:
        site_visit_workflow["status"] = "SEARCHING"
        requirements["site_visit_workflow"] = site_visit_workflow

    name = _extract_name(text, step == "name")
    if name:
        requirements["customer_name"] = name
        enquiry.customer_name = name

    location = _extract_location(text, step == "location")
    if location:
        requirements["location"] = location

    property_preferences = _extract_property_preferences(text, current_step=step)
    requirements.update(property_preferences)
    if "property_type" in property_preferences:
        requirements.pop("property_type_flexible", None)
    if property_preferences.get("property_type_flexible") is True:
        requirements.pop("property_type", None)
    if "bhk" in property_preferences:
        requirements.pop("bhk_flexible", None)
    if property_preferences.get("bhk_flexible") is True:
        requirements.pop("bhk", None)
    if "budget" in property_preferences:
        requirements.pop("budget_flexible", None)
    if property_preferences.get("budget_flexible") is True:
        requirements.pop("budget", None)
        requirements.pop("budget_currency", None)
    current_property_type = requirements.get("property_type")
    if current_property_type != original_property_type:
        if current_property_type in {"Plot", "Commercial"}:
            requirements.pop("bhk", None)
            requirements["bhk_flexible"] = True
        elif current_property_type in {"Apartment", "Villa", "House"} and original_property_type in {
            "Plot",
            "Commercial",
        }:
            requirements.pop("bhk_flexible", None)
    if requirements.get("customer_intent") == "SELL" and "budget" in property_preferences:
        requirements["seller_expected_price"] = requirements["budget"]
    if explicit_site_visit_request and requirements.get("callback_requested") and (
        flow.get("crm_sync_status") != "saved"
    ):
        requirements["callback_workflow"] = {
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
    if requirements.get("customer_intent") == "SELL" and step == "seller_details":
        requirements["seller_property_details_collected"] = True
        if text.casefold() not in {"no", "no thanks", "nothing", "not now"}:
            requirements["seller_property_details"] = text[:500]
    elif (
        requirements.get("customer_intent") == "SELL"
        and re.search(
            r"\b\d{3,5}\s*(?:sq\.?\s*ft|sqft|square feet)\b|\b(?:floor|facing|renovated|"
            r"condition|built in|parking|corner plot)\b",
            text,
            re.IGNORECASE,
        )
    ):
        requirements["seller_property_details_collected"] = True
        requirements["seller_property_details"] = text[:500]
    contact = _extract_contact(
        text,
        awaiting_phone=step == "phone",
        awaiting_email=step == "email",
        awaiting_contact=step in {"contact", "live_chat_contact"},
    )
    phone_invalid = bool(contact.pop("phone_invalid", False))
    email_invalid = bool(contact.pop("email_invalid", False))
    requirements.update(contact)
    if contact.get("phone"):
        enquiry.phone = contact["phone"]
    if contact.get("email"):
        enquiry.email = contact["email"]

    recommended_properties = requirements.get("recommended_properties", [])
    if not isinstance(recommended_properties, list):
        recommended_properties = []
    selected_property_name = None
    explicit_property_selected = False
    for property_item in recommended_properties:
        if not isinstance(property_item, dict):
            continue
        property_ref = str(property_item.get("property_ref") or "")
        property_name = str(property_item.get("name") or "").strip()
        explicit_selection = bool(
            selected_property_ref
            and property_ref
            and property_ref == selected_property_ref
        )
        name_matches = bool(
            property_name
            and re.search(
                rf"(?<!\w){re.escape(property_name)}(?!\w)",
                text,
                re.IGNORECASE,
            )
        )
        if explicit_selection or (property_ref and property_ref.casefold() in text.casefold()) or name_matches:
            property_id = str(property_item.get("property_id") or "")
            if not property_id and property_ref:
                property_id = property_ref.split(":", 1)[-1]
            interested = list(requirements.get("interested_property_ids", []))
            if property_id and property_id not in interested:
                interested.append(property_id)
            requirements["interested_property_ids"] = interested
            interested_refs = list(requirements.get("interested_property_refs", []))
            if property_ref and property_ref not in interested_refs:
                interested_refs.append(property_ref)
            requirements["interested_property_refs"] = interested_refs
            if property_id:
                requirements["selected_property_id"] = property_id
            if property_ref:
                requirements["selected_property_ref"] = property_ref
            selected_property_name = property_name or None
            explicit_property_selected = explicit_selection
            break

    if selected_property_ref and not explicit_property_selected:
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        return SalesTurn(
            message="I couldn't match that property to the listings shown. Please choose from those listings.",
        )
    if explicit_property_selected:
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        enquiry.category = "sales"
        enquiry.summary = _format_requirements_summary(requirements)
        return SalesTurn(
            message=f"I've noted {selected_property_name or 'that property'} as your selected property.",
        )

    if site_visit_requested and requirements.get("selected_property_id"):
        site_visit_workflow.update(
            status="PROPERTY_SELECTED",
            property_id=requirements["selected_property_id"],
            property_ref=requirements.get("selected_property_ref"),
        )
        requirements["site_visit_workflow"] = site_visit_workflow
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        enquiry.category = "sales"
        enquiry.summary = _format_requirements_summary(requirements)
        return SalesTurn(message="", suppress_response=True)

    live_chat_selected = bool(re.search(
        r"\b(?:live\s*chat|chat with (?:a )?(?:person|colleague|team|agent))\b",
        text,
        re.IGNORECASE,
    ))
    phone_call_selected = bool(re.search(
        r"\b(?:phone\s*call|call me|call back|callback)\b",
        text,
        re.IGNORECASE,
    ))
    callback_asked = bool(re.search(
        r"\b(?:callback|call back|call me|phone\s*call|consultant|real person|human|"
        r"speak to someone|talk to someone|connect me (?:with|to))\b|"
        r"\b(?:request|schedule|arrange|book|get|need|want).{0,30}\b(?:call|callback)\b",
        text,
        re.IGNORECASE,
    ))
    property_details_requested = bool(re.search(
        r"\b(?:details?|tell me more|more about|price|amenities|features|specifications|"
        r"photos|images|floor plan)\b",
        text,
        re.IGNORECASE,
    ))
    explore_more_requested = bool(re.search(
        r"\b(?:explore more|show me more|more properties|other properties|different options)\b",
        text,
        re.IGNORECASE,
    ))
    search_criteria_changed = any(
        requirements.get(key) != original_value
        for key, original_value in original_search_criteria.items()
    )
    if live_chat_selected and phone_call_selected:
        flow.update(status="active", step="communication_selection")
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        return SalesTurn(
            message=_COMMUNICATION_PROMPT,
            actions=list(_COMMUNICATION_ACTIONS),
        )
    if step == "live_chat_contact":
        if phone_call_selected:
            requirements.pop("live_chat_requested", None)
            requirements.pop("live_chat_status", None)
            requirements.pop("live_chat_workflow", None)
            flow.update(status="active", step="communication_selection")
            step = "communication_selection"
            live_chat_selected = False
        elif requirements.get("phone") or requirements.get("email"):
            live_chat_selected = True
        else:
            flow.update(status="active", step="live_chat_contact")
            requirements["sales_assistant"] = flow
            enquiry.requirements = requirements
            if phone_invalid and email_invalid:
                response = "That mobile number and email address don't look valid. Please share a valid 10-digit Indian mobile number or email address."
            elif phone_invalid:
                response = "That mobile number doesn't look valid. Please try again or share an email address."
            elif email_invalid:
                response = "That email address doesn't look valid. Please try again or share a mobile number."
            else:
                response = "Before I connect you, may I have a valid mobile number or email address?"
            return SalesTurn(message=response)

    if step in communication_steps and affirmative and not search_criteria_changed:
        flow.update(status="active", step="communication_selection")
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        enquiry.category = "sales"
        enquiry.summary = _format_requirements_summary(requirements)
        return SalesTurn(
            message=_COMMUNICATION_PROMPT,
            actions=list(_COMMUNICATION_ACTIONS),
        )

    if (
        step in communication_steps
        and not live_chat_selected
        and not phone_call_selected
        and not callback_asked
        and not site_visit_requested
        and not property_details_requested
        and not explore_more_requested
        and not search_criteria_changed
    ):
        flow.update(status="active", step="communication_selection")
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        return SalesTurn(
            message=_COMMUNICATION_PROMPT,
            actions=list(_COMMUNICATION_ACTIONS),
        )

    callback_confirmed = False
    if (
        (phone_call_selected or callback_asked)
        and requirements.get("callback_requested")
        and flow.get("crm_sync_status") == "saved"
    ):
        for key in (
            "callback_requested",
            "callback_status",
            "preferred_callback_date",
            "preferred_callback_time",
            "preferred_callback_at",
            "preferred_callback_timezone",
        ):
            requirements.pop(key, None)
        flow.pop("crm_sync_status", None)
    if not live_chat_selected and (phone_call_selected or callback_asked):
        requirements.pop("live_chat_requested", None)
        if requirements.get("live_chat_status") in {"COLLECTING_CONTACT", "UNAVAILABLE"}:
            requirements.pop("live_chat_status", None)
        live_chat_workflow = requirements.get("live_chat_workflow")
        if isinstance(live_chat_workflow, dict) and live_chat_workflow.get("status") in {
            "COLLECTING_CONTACT",
            "UNAVAILABLE",
        }:
            requirements.pop("live_chat_workflow", None)
    if (
        not live_chat_selected
        and (phone_call_selected or callback_asked)
        and not requirements.get("callback_requested")
    ):
        _start_callback_request(enquiry, requirements, flow)
        if not requirements.get("interested_property_ids"):
            requirements["interested_property_ids"] = list(
                requirements.get("recommended_property_ids") or []
            )
        if not requirements.get("interested_property_refs"):
            requirements["interested_property_refs"] = list(
                requirements.get("recommended_property_refs") or []
            )
    if requirements.get("callback_requested") and flow.get("crm_sync_status") not in {
        "saved",
        "failed",
    }:
        callback_workflow = requirements.get("callback_workflow")
        callback_enquiry = requirements.get("callback_enquiry")
        if (
            not isinstance(callback_workflow, dict)
            or not callback_workflow.get("request_id")
        ) and (
            not isinstance(callback_enquiry, dict)
            or not callback_enquiry.get("request_id")
        ):
            _start_callback_request(enquiry, requirements, flow)
        if not requirements.get("interested_property_ids"):
            requirements["interested_property_ids"] = list(
                requirements.get("recommended_property_ids") or []
            )
        if not requirements.get("interested_property_refs"):
            requirements["interested_property_refs"] = list(
                requirements.get("recommended_property_refs") or []
            )
        requirements["preferred_callback_timezone"] = _CALLBACK_TIMEZONE
        requirements["callback_workflow"] = {
            **(requirements.get("callback_workflow") or {}),
            "status": "COLLECTING",
            "preferred_callback_date": requirements.get("preferred_callback_date"),
            "preferred_callback_time": requirements.get("preferred_callback_time"),
            "preferred_callback_at": requirements.get("preferred_callback_at"),
            "timezone": _CALLBACK_TIMEZONE,
        }
    if live_chat_selected:
        requirements["live_chat_requested"] = True
        if not (requirements.get("phone") or requirements.get("email")):
            requirements["live_chat_status"] = "COLLECTING_CONTACT"
            requirements["live_chat_workflow"] = {
                "status": "COLLECTING_CONTACT",
                "conversation_id": enquiry.conversation_id,
            }
            flow.update(status="active", step="live_chat_contact")
            requirements["sales_assistant"] = flow
            enquiry.requirements = requirements
            enquiry.category = "sales"
            enquiry.summary = _format_requirements_summary(requirements)
            return SalesTurn(
                message="Before I connect you, may I have a valid mobile number or email address?",
            )
        requirements["live_chat_status"] = "REQUESTING"
        flow.update(status="active", step="live_chat_pending")
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        enquiry.category = "sales"
        enquiry.summary = _format_requirements_summary(requirements)
        return SalesTurn(
            message="",
            should_sync=True,
            should_handoff=True,
        )
    callback_pending = bool(requirements.get("callback_requested")) and not site_visit_requested and (
        flow.get("crm_sync_status") != "saved"
    )
    if is_retry:
        retry_request = bool(re.search(r"\b(?:retry|try again|save|submit)\b", text, re.IGNORECASE)) or affirmative
        if not retry_request:
            return SalesTurn(
                message="Your details are still here, but your enquiry hasn't been confirmed yet. Would you like me to try again?",
                retry_required=True,
            )
        flow.update(status="active", step="crm_retry", crm_sync_status="pending")
        if requirements.get("callback_requested"):
            callback_workflow = dict(requirements.get("callback_workflow") or {})
            callback_workflow["status"] = "SUBMITTING"
            requirements["callback_workflow"] = callback_workflow
            _store_callback_enquiry(
                requirements,
                _callback_enquiry_payload(enquiry, requirements, "SUBMITTING"),
            )
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        return SalesTurn(
            message="I’m trying to save your enquiry now.",
            should_sync=True,
        )

    callback_time_supplied = bool(re.search(
        r"\b(?:today|tomorrow|day after tomorrow|monday|tuesday|wednesday|thursday|friday|"
        r"saturday|sunday|january|february|march|april|may|june|july|august|september|"
        r"october|november|december|20\d{2}-\d{1,2}-\d{1,2})\b|"
        r"\b(?:at|around|about)\s+\d{1,2}\b|\d{1,2}:\d{2}|\b\d{1,2}\s*(?:a\.?m\.?|p\.?m\.?)\b",
        text,
        re.IGNORECASE,
    ))
    if callback_pending and (step == "callback_time" or callback_time_supplied):
        callback = parse_callback_window(
            text,
            _CALLBACK_TIMEZONE,
            existing_date=requirements.get("preferred_callback_date"),
            existing_time=requirements.get("preferred_callback_time"),
            now=now,
        )
        if callback["date"]:
            requirements["preferred_callback_date"] = callback["date"]
        if callback["time"]:
            requirements["preferred_callback_time"] = callback["time"]
        if callback["at"]:
            requirements["preferred_callback_at"] = callback["at"]
            callback_confirmed = True
        if callback["clarification"]:
            flow.update(status="active", step="callback_time")
            requirements["sales_assistant"] = flow
            enquiry.requirements = requirements
            return SalesTurn(message=str(callback["clarification"]))

    if property_details_requested or explore_more_requested:
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        return None

    properties: list[dict[str, Any]] = []
    actions: list[dict[str, str]] = []
    followup_message: str | None = None
    followup_actions: list[dict[str, str]] = []
    if callback_pending and not requirements.get("preferred_callback_at"):
        flow.update(status="active", step="callback_time")
        response = "Certainly! May I know your availability for the call?"
    elif callback_pending and not requirements.get("phone") and not requirements.get("email"):
        flow.update(status="active", step="contact")
        if phone_invalid and email_invalid:
            response = "That phone number and email address don't look valid. Please enter a valid 10-digit Indian mobile number and email address."
        elif phone_invalid:
            response = "That phone number doesn't look valid. Please enter a valid 10-digit Indian mobile number."
        elif email_invalid:
            response = "That email address doesn't look valid. Please enter a valid email address."
        else:
            response = (
                f"{_format_callback_confirmation(requirements)}"
                "May I have your mobile number and email address?"
                if callback_confirmed
                else "May I have your mobile number and email address?"
            )
    elif callback_pending and not requirements.get("phone"):
        flow.update(status="active", step="phone")
        if phone_invalid:
            response = "That phone number doesn't look valid. Please enter a valid 10-digit Indian mobile number."
        else:
            response = (
                f"{_format_callback_confirmation(requirements)}May I have your phone number?"
                if callback_confirmed
                else "May I have your phone number?"
            )
    elif callback_pending and not requirements.get("email"):
        flow.update(status="active", step="email")
        if email_invalid:
            response = "That email address doesn't look valid. Please enter a valid email address."
        else:
            response = (
                f"{_format_callback_confirmation(requirements)}May I have your email address?"
                if callback_confirmed
                else "May I have your email address?"
            )
    elif callback_pending:
        flow.update(status="complete", step="complete", crm_sync_status="pending")
        response = "I’m submitting your callback request to the property team."
        callback_workflow = dict(requirements.get("callback_workflow") or {})
        callback_workflow["status"] = "SUBMITTING"
        requirements["callback_workflow"] = callback_workflow
        _store_callback_enquiry(
            requirements,
            _callback_enquiry_payload(enquiry, requirements, "SUBMITTING"),
        )
        requirements["sales_assistant"] = flow
        enquiry.requirements = requirements
        enquiry.category = "sales"
        enquiry.summary = _format_requirements_summary(requirements)
        return SalesTurn(message=response, should_sync=True)
    elif not requirements.get("customer_name") and not site_visit_requested:
        flow.update(status="active", step="name")
        location = requirements.get("location")
        response = (
            f"Sure! I'd be happy to help you find a property in {location}. May I know your name?"
            if location
            else "Sure! I'd be happy to help you find a property. May I know your name?"
        )
    elif not requirements.get("location"):
        flow.update(status="active", step="location")
        name = requirements.get("customer_name")
        response = (
            f"Nice to meet you, {name}! Which area or city are you interested in?"
            if name
            else "Which area or city are you interested in?"
        )
    elif not requirements.get("customer_intent") and not site_visit_requested:
        flow.update(status="active", step="intent")
        response = (
            f"Nice to meet you, {requirements['customer_name']}! Are you looking to buy, sell, "
            f"or rent a property in {requirements['location']}?"
        )
    elif (
        not site_visit_requested
        and requirements.get("customer_intent") == "SELL"
        and not requirements.get("property_type")
    ):
        flow.update(status="active", step="seller_property_type")
        response = "What type of property are you looking to sell, such as an apartment, house, or plot?"
    elif (
        not site_visit_requested
        and requirements.get("customer_intent") == "SELL"
        and not requirements.get("seller_expected_price")
    ):
        flow.update(status="active", step="seller_expected_price")
        response = "What is your expected selling price?"
    elif (
        not site_visit_requested
        and requirements.get("customer_intent") in {"BUY", "RENT"}
        and not requirements.get("property_type")
        and not requirements.get("property_type_flexible")
    ):
        flow.update(status="active", step="property_type")
        response = "Great! What type of property are you interested in?"
    elif (
        not site_visit_requested
        and requirements.get("customer_intent") in {"BUY", "RENT"}
        and requirements.get("property_type") in {"Apartment", "Villa", "House"}
        and not requirements.get("bhk")
        and not requirements.get("bhk_flexible")
    ):
        flow.update(status="active", step="bhk")
        response = "Do you have a preferred BHK configuration?"
    elif (
        not site_visit_requested
        and requirements.get("customer_intent") in {"BUY", "RENT"}
        and not requirements.get("budget")
        and not requirements.get("budget_flexible")
    ):
        flow.update(status="active", step="budget")
        response = "Certainly! What's your approximate budget?"
    else:
        intent = requirements.get("customer_intent")
        if intent in {"BUY", "RENT"} or (site_visit_requested and not intent):
            filters = {
                "location": requirements.get("location"),
                "transaction_type": (
                    "rent" if intent == "RENT"
                    else "sale" if intent == "BUY"
                    else None
                ),
                "property_type": requirements.get("property_type"),
                "bhk": requirements.get("bhk"),
                "max_budget": requirements.get("budget"),
                "min_area": requirements.get("min_area"),
                "max_area": requirements.get("max_area"),
                "furnishing": requirements.get("furnishing"),
                "amenities": requirements.get("amenities"),
            }
            search_key = json.dumps(filters, sort_keys=True, separators=(",", ":"))
            if flow.get("last_search_key") != search_key or explicit_site_visit_request:
                previous_search = bool(flow.get("last_search_key"))
                for key in (
                    "interested_property_ids",
                    "interested_property_refs",
                    "selected_property_id",
                    "selected_property_ref",
                ):
                    requirements.pop(key, None)
                inventory = search_inventory(
                    db,
                    filters,
                    include_crm=True,
                    include_demo=False,
                )
                eligible_properties = [
                    item
                    for item in inventory.get("properties", [])
                    if item.get("demo_data") is not True
                    and item.get("source") != "haven_demo"
                    and (
                        item.get("source") == "crm"
                        or item.get("property_source") == "CRM"
                    )
                ]
                properties = _deduplicate_cross_source_properties(eligible_properties)
                flow["last_search_key"] = search_key
                flow["previous_search"] = previous_search
                flow["inventory_status"] = inventory.get("crm_status")
                requirements["recommended_property_ids"] = [
                    str(item.get("property_id") or item.get("id"))
                    for item in properties
                    if item.get("property_id") or item.get("id")
                ]
                requirements["recommended_property_refs"] = [
                    str(item.get("property_ref") or "")
                    for item in properties
                    if item.get("property_ref")
                ]
                requirements["recommended_properties"] = [
                    {
                        "property_id": str(item.get("property_id") or item.get("id") or ""),
                        "property_ref": str(item.get("property_ref") or ""),
                        "name": str(item.get("name") or item.get("title") or ""),
                    }
                    for item in properties
                    if (item.get("property_id") or item.get("id"))
                    and item.get("property_ref")
                ]
            else:
                requirements["sales_assistant"] = flow
                enquiry.requirements = requirements
                return None

            crm_status = inventory.get("crm_status")
            if crm_status in {"unavailable", "not_configured"}:
                response = (
                    "I can't access live property listings right now. Any Haven demo listings are "
                    "illustrative and aren't verified available properties."
                )
            elif properties:
                response = (
                    f"Here are updated properties matching your preferences in {requirements['location']}."
                    if flow.get("previous_search")
                    else f"Perfect! Let me find matching properties in {requirements['location']}."
                )
            elif inventory.get("demo_total"):
                response = (
                    f"I couldn't find matching live CRM properties in {requirements['location']}. "
                    "I found only illustrative demo listings, which aren't verified available properties. "
                    "Would you like to adjust your budget or preferences?"
                )
            else:
                response = (
                    f"I couldn't find live CRM properties matching those preferences in "
                    f"{requirements['location']}. Would you like to adjust your budget or preferences?"
                )
            if not site_visit_requested:
                followup_message = (
                    _COMMUNICATION_PROMPT
                )
                followup_actions = list(_COMMUNICATION_ACTIONS)
                actions = [
                    {
                        "type": "property_selection",
                        "label": "Select property",
                        "value": str(item["property_ref"]),
                    }
                    for item in properties
                    if item.get("property_ref")
                ]
        else:
            expected_price = requirements.get("seller_expected_price")
            response = (
                f"Thanks, I've noted your {str(requirements.get('property_type') or 'property').lower()} "
                f"in {requirements['location']} with an expected price of ₹{expected_price:,.0f}."
            )
            followup_message = (
                _COMMUNICATION_PROMPT
            )
            followup_actions = list(_COMMUNICATION_ACTIONS)
        if site_visit_requested:
            site_visit_workflow.update(
                status="SEARCHING",
                location=requirements.get("location"),
                intent=requirements.get("customer_intent"),
            )
            requirements["site_visit_workflow"] = site_visit_workflow
        else:
            flow.update(status="active", step="communication_selection")

    if requirements.get("customer_name"):
        enquiry.customer_name = requirements["customer_name"]
    if requirements.get("phone"):
        enquiry.phone = requirements["phone"]
    if requirements.get("email"):
        enquiry.email = requirements["email"]
    enquiry.category = "sales"
    enquiry.summary = _format_requirements_summary(requirements)
    requirements["sales_assistant"] = flow

    enquiry.requirements = requirements

    return SalesTurn(
        message=response,
        properties=properties,
        actions=actions,
        followup_message=followup_message,
        followup_actions=followup_actions,
    )


def advance_sales_conversation(
    db: Session,
    enquiry: Enquiry,
    message: str,
    timezone_name: str,
    *,
    selected_property_ref: str | None = None,
    now: datetime | None = None,
) -> SalesTurn | None:
    turn = _advance_sales_conversation_impl(
        db,
        enquiry,
        message,
        timezone_name,
        selected_property_ref=selected_property_ref,
        now=now,
    )
    requirements = dict(enquiry.requirements or {})
    flow = dict(requirements.get("sales_assistant") or {})
    if not flow:
        return turn

    step = flow.get("step")
    if requirements.get("callback_requested") and step in {"complete", "crm_retry"} and (
        flow.get("crm_sync_status") != "saved"
    ):
        communication_state = "PHONE_CALLBACK_SUBMISSION"
    elif step in {"after_callback", "finished"} or flow.get("status") == "complete":
        communication_state = "COMPLETED"
    elif step in {"live_chat_contact", "live_chat_pending", "live_chat"}:
        communication_state = "LIVE_CHAT_HANDOVER"
    elif step == "callback_time":
        communication_state = "PHONE_CALLBACK_AVAILABILITY"
    elif step in {"contact", "phone", "email"} and requirements.get("callback_requested"):
        communication_state = "PHONE_CALLBACK_CONTACT_DETAILS"
    elif step in {"consultant", "contact_method", "communication_selection"}:
        communication_state = "COMMUNICATION_SELECTION"
    else:
        communication_state = "AI_CONVERSATION"

    state_history = flow.get("communication_state_history")
    if not isinstance(state_history, list):
        state_history = []
    if turn and turn.properties and (
        not state_history or state_history[-1] != "PROPERTY_RECOMMENDATION"
    ):
        state_history.append("PROPERTY_RECOMMENDATION")
    if not state_history or state_history[-1] != communication_state:
        state_history.append(communication_state)
    flow["communication_state"] = communication_state
    flow["communication_state_history"] = state_history[-12:]
    requirements["sales_assistant"] = flow
    enquiry.requirements = requirements
    return turn
