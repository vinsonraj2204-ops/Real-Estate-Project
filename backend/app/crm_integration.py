import json
import logging
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import ChatMessage, Conversation, Enquiry, IntegrationOutbox

logger = logging.getLogger(__name__)
POLL_INTERVAL_SECONDS = 2
REQUEST_TIMEOUT_SECONDS = 3
OUTBOX_REQUEST_TIMEOUT_SECONDS = 20
MAX_ATTEMPTS = 8
CUSTOMER_SESSION_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_configuration_warning_logged = False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


class CRMRequestError(Exception):
    def __init__(
        self,
        message: str,
        status: int | None = None,
        retry_after: str | None = None,
        upstream_message: str | None = None,
        upstream_code: str | None = None,
        reason_code: str | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.upstream_message = upstream_message
        self.upstream_code = upstream_code
        self.reason_code = reason_code or upstream_code or (
            "http_error" if status is not None else "unavailable"
        )


def _configuration() -> tuple[str, str] | None:
    global _configuration_warning_logged
    base_url = os.getenv("CRM_API_URL", "").strip().rstrip("/")
    token = os.getenv("CRM_INTEGRATION_TOKEN", "").strip()
    if not base_url and not token:
        return None
    if not base_url or not token:
        if not _configuration_warning_logged:
            logger.error("CRM integration is disabled because its URL or credential is missing.")
            _configuration_warning_logged = True
        return None
    if len(token) < 32:
        if not _configuration_warning_logged:
            logger.error("CRM integration is disabled because its credential is shorter than 32 characters.")
            _configuration_warning_logged = True
        return None
    parsed = urllib.parse.urlsplit(base_url)
    if (
        parsed.scheme != "https"
        and parsed.hostname not in {"localhost", "127.0.0.1"}
    ) or (
        not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        if not _configuration_warning_logged:
            logger.error("CRM integration is disabled because its URL is not a trusted HTTPS origin.")
            _configuration_warning_logged = True
        return None
    return base_url, token


def crm_integration_configured() -> bool:
    return _configuration() is not None


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_validation_path(value: object) -> str | None:
    if isinstance(value, list):
        value = ".".join(str(part) for part in value)
    if not isinstance(value, str):
        return None
    path = value.strip()
    return path if path and re.fullmatch(r"[A-Za-z0-9_.\[\]-]{1,200}", path) else None


def _log_validation_error_details(details: object) -> None:
    if isinstance(details, list):
        for item in details:
            _log_validation_error_details(item)
        return
    if not isinstance(details, dict):
        return

    field_path = next(
        (
            _safe_validation_path(details.get(key))
            for key in ("path", "field_path", "fieldPath", "field")
            if _safe_validation_path(details.get(key))
        ),
        None,
    )
    error_code = next(
        (
            details.get(key)
            for key in ("code", "error_code", "errorCode")
            if isinstance(details.get(key), str)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,100}", details[key])
        ),
        None,
    )
    if field_path and error_code:
        logger.warning(
            "CRM validation rejected field path=%s code=%s.",
            field_path,
            error_code,
        )
    for value in details.values():
        if isinstance(value, (dict, list)):
            _log_validation_error_details(value)


def build_sync_payload(conversation: Conversation, enquiry: Enquiry, messages: list[ChatMessage]) -> dict:
    channel = conversation.channel or "live_chat"
    identity_channel = channel if channel in {"email", "telegram"} else "live_chat"
    identity_id = conversation.external_id or conversation.id
    requirements = enquiry.requirements or {}
    budget = requirements.get("budget")
    if not isinstance(budget, (int, float)):
        budget = None
    customer_name = enquiry.customer_name
    customer_name = (
        customer_name.strip()
        if isinstance(customer_name, str) and 2 <= len(customer_name.strip()) <= 160
        else None
    )
    payload = {
        "schema_version": 1,
        "channel": channel,
        "customer": {
            "name": customer_name,
            "phone": enquiry.phone,
            "email": enquiry.email,
        },
        "identity": {
            "channel": identity_channel,
            "external_id": identity_id,
        },
        "enquiry": {
            "category": enquiry.category or "general",
            "summary": enquiry.summary or "",
            "budget": budget,
            "requirements": requirements,
        },
        "messages": [
            {
                "id": message.external_id or f"haven:{message.id}",
                "role": "customer" if message.role == "user" else (
                    "employee" if message.role == "employee" and (message.sender_name or "").strip()
                    else "assistant"
                ),
                "sender_name": message.sender_name,
                "content": message.content,
                "channel": channel,
                "occurred_at": _iso_utc(message.created_at),
            }
            for message in messages
        ],
    }
    if conversation.customer_session_token_hash:
        payload["customer_session_token_hash"] = conversation.customer_session_token_hash
    return payload


def queue_conversation_sync(
    db: Session,
    conversation: Conversation,
    enquiry: Enquiry,
    messages: list[ChatMessage],
) -> int | None:
    if _configuration() is None:
        return None
    record = IntegrationOutbox(
        conversation_id=conversation.id,
        payload=build_sync_payload(conversation, enquiry, messages),
        status="pending",
        attempts=0,
        available_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(record)
    db.flush()
    return record.id


def _request(
    path: str,
    method: str,
    token: str,
    payload: dict | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: int = REQUEST_TIMEOUT_SECONDS,
) -> dict:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(
        path,
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            **(extra_headers or {}),
            **({"Content-Type": "application/json"} if body is not None else {}),
        },
    )
    is_property_inventory_request = "/api/integrations/real-estate/properties" in path
    is_conversation_sync_request = (
        method == "PUT"
        and "/api/integrations/real-estate/conversations/" in path
    )
    try:
        opener = urllib.request.build_opener(_NoRedirect())
        with opener.open(request, timeout=timeout) as response:
            if is_property_inventory_request:
                logger.info("CRM property inventory API response status=%s", response.status)
            if is_conversation_sync_request:
                logger.info("CRM conversation sync response status=%s", response.status)
            data = json.loads(response.read().decode("utf-8"))
            if not isinstance(data, dict) or not data.get("success") or not isinstance(data.get("data"), dict):
                raise CRMRequestError(
                    "CRM returned an unsuccessful response.",
                    response.status,
                    reason_code="unsuccessful_response",
                )
            return data["data"]
    except urllib.error.HTTPError as error:
        if is_property_inventory_request:
            logger.warning("CRM property inventory API response status=%s", error.code)
        upstream_message = None
        upstream_code = None
        if 400 <= error.code < 500:
            try:
                body = json.loads(error.read(4096).decode("utf-8"))
                error_body = body.get("error") if isinstance(body, dict) else None
                candidate = error_body.get("message") if isinstance(error_body, dict) else None
                code_candidate = error_body.get("code") if isinstance(error_body, dict) else None
                details = error_body.get("details") if isinstance(error_body, dict) else None
                if isinstance(candidate, str) and candidate.strip():
                    upstream_message = candidate.strip()[:400]
                if isinstance(code_candidate, str) and re.fullmatch(r"[A-Z0-9_]{1,100}", code_candidate):
                    upstream_code = code_candidate
                if error.code == 400:
                    _log_validation_error_details(details)
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass
        reason_code = upstream_code or "http_error"
        logger.warning(
            "CRM request failed method=%s status=%s reason=%s.",
            method,
            error.code,
            reason_code,
        )
        raise CRMRequestError(
            f"CRM returned HTTP {error.code}.",
            error.code,
            error.headers.get("Retry-After") if error.headers else None,
            upstream_message,
            upstream_code,
            reason_code=reason_code,
        ) from error
    except (
        urllib.error.URLError,
        TimeoutError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        KeyError,
    ) as error:
        if isinstance(error, (UnicodeDecodeError, json.JSONDecodeError, KeyError)):
            reason_code = "invalid_response"
        elif isinstance(error, TimeoutError) or (
            isinstance(error, urllib.error.URLError)
            and isinstance(error.reason, TimeoutError)
        ):
            reason_code = "timeout"
        else:
            reason_code = "network_error"
        logger.warning(
            "CRM request failed method=%s status=unavailable reason=%s.",
            method,
            reason_code,
        )
        raise CRMRequestError(
            "CRM could not be reached or returned an invalid response.",
            reason_code=reason_code,
        ) from error


def _conversation_endpoint(base_url: str, conversation_id: str, suffix: str = "") -> str:
    encoded_id = urllib.parse.quote(conversation_id, safe="")
    return f"{base_url}/api/integrations/real-estate/conversations/{encoded_id}{suffix}"


def _validate_employee_messages(messages: object, meta: object, limit: int) -> bool:
    return (
        isinstance(messages, list)
        and len(messages) <= limit
        and isinstance(meta, dict)
        and isinstance(meta.get("has_more"), bool)
        and (meta.get("next_after_id") is None or isinstance(meta.get("next_after_id"), str))
        and all(
            isinstance(message, dict)
            and isinstance(message.get("id"), str)
            and message.get("role") == "employee"
            and isinstance(message.get("content"), str)
            and isinstance(message.get("occurred_at"), str)
            and (message.get("sender_name") is None or isinstance(message.get("sender_name"), str))
            and (message.get("external_id") is None or isinstance(message.get("external_id"), str))
            for message in messages
        )
    )


def import_crm_employee_messages(db: Session, conversation_id: str) -> int:
    configuration = _configuration()
    if configuration is None:
        return 0
    conversation = db.get(Conversation, conversation_id)
    if conversation is None:
        raise CRMRequestError("Conversation was not found.", 404)
    base_url, token = configuration
    after_id = None
    imported = 0
    for _page in range(100):
        query = urllib.parse.urlencode({"limit": 100, **({"after_id": after_id} if after_id else {})})
        result = _request(
            _conversation_endpoint(base_url, conversation_id, f"/messages?{query}"),
            "GET",
            token,
        )
        messages = result.get("messages")
        meta = result.get("meta")
        if not _validate_employee_messages(messages, meta, 100):
            raise CRMRequestError("CRM returned invalid employee conversation messages.")
        for item in messages:
            external_id = item.get("external_id") or f"crm:{item['id']}"
            if db.scalar(select(ChatMessage.id).where(ChatMessage.external_id == external_id)):
                continue
            try:
                occurred_at = datetime.fromisoformat(item["occurred_at"].replace("Z", "+00:00"))
            except ValueError as error:
                raise CRMRequestError("CRM returned an invalid employee message timestamp.") from error
            if occurred_at.tzinfo is not None:
                occurred_at = occurred_at.astimezone(timezone.utc).replace(tzinfo=None)
            db.add(ChatMessage(
                conversation_id=conversation_id,
                role="employee",
                content=item["content"],
                sender_name=item.get("sender_name"),
                channel=conversation.channel or "live_chat",
                external_id=external_id,
                created_at=occurred_at,
            ))
            imported += 1
        db.flush()
        if not meta["has_more"]:
            return imported
        after_id = meta["next_after_id"]
        if not after_id:
            raise CRMRequestError("CRM returned an invalid employee message cursor.")
    raise CRMRequestError("CRM returned too many employee message pages.")


def search_crm_properties(filters: dict, *, include_unavailable: bool = False) -> dict | None:
    configuration = _configuration()
    if configuration is None:
        if os.getenv("CRM_API_URL", "").strip() or os.getenv("CRM_INTEGRATION_TOKEN", "").strip():
            raise RuntimeError("The connected CRM property inventory is temporarily unavailable.")
        return None
    base_url, token = configuration
    endpoint = f"{base_url}/api/integrations/real-estate/properties"
    if include_unavailable:
        endpoint += "/all"
    filters = dict(filters)
    if isinstance(filters.get("location"), str):
        filters["location"] = re.sub(
            r"\bBangalore\b",
            "Bengaluru",
            filters["location"],
            flags=re.IGNORECASE,
        )
    page = 1
    all_properties = []
    alternatives = []
    total = 0
    while True:
        query = urllib.parse.urlencode({
            key: value
            for key, value in {**filters, "page": page, "limit": 50}.items()
            if value is not None and value != ""
        })
        try:
            result = _request(f"{endpoint}?{query}", "GET", token)
        except CRMRequestError as error:
            logger.warning("CRM property inventory request failed with status %s.", error.status)
            raise RuntimeError("The connected CRM property inventory is temporarily unavailable.") from error
        properties = result.get("properties")
        page_alternatives = result.get("alternatives", [])
        if (
            not isinstance(properties, list)
            or not isinstance(page_alternatives, list)
            or not isinstance(result.get("count"), int)
            or any(
                not isinstance(item, dict) or not isinstance(item.get("property_id"), str)
                for item in properties + page_alternatives
            )
        ):
            raise RuntimeError("The connected CRM returned an invalid property inventory response.")
        all_properties.extend(properties)
        if page == 1:
            alternatives = page_alternatives
        total = result.get("total", result["count"])
        has_more = result.get("has_more")
        if has_more is None:
            has_more = page * 50 < total
        if not has_more:
            return {
                **result,
                "properties": all_properties,
                "alternatives": alternatives,
                "count": len(all_properties),
                "total": total,
                "has_more": False,
            }
        page += 1
        if page > 10000:
            raise RuntimeError("The connected CRM returned too many inventory pages.")


def sync_crm_conversation_now(db: Session, conversation_id: str) -> dict:
    configuration = _configuration()
    if configuration is None:
        raise CRMRequestError("CRM integration is unavailable.")
    conversation = db.get(Conversation, conversation_id)
    if conversation is None:
        raise CRMRequestError("Conversation was not found.", 404)
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == conversation_id))
    if enquiry is None:
        raise CRMRequestError("Conversation enquiry was not found.", 404)
    messages = db.scalars(
        select(ChatMessage)
        .where(ChatMessage.conversation_id == conversation_id)
        .order_by(ChatMessage.id)
    ).all()
    base_url, token = configuration
    result = _request(
        _conversation_endpoint(base_url, conversation_id),
        "PUT",
        token,
        build_sync_payload(conversation, enquiry, messages),
    )
    control = result.get("control")
    if (
        not isinstance(control, dict)
        or control.get("mode") not in {"ai", "human"}
        or not isinstance(control.get("version"), int)
        or not isinstance(control.get("waiting_for_employee"), bool)
    ):
        raise CRMRequestError("CRM returned an invalid control state.")
    conversation.ai_control_mode = control["mode"]
    conversation.ai_control_version = control["version"]
    conversation.crm_linked = True
    db.commit()
    return control


def _callback_request_id(payload: dict) -> str | None:
    enquiry = payload.get("enquiry")
    requirements = enquiry.get("requirements") if isinstance(enquiry, dict) else None
    if not isinstance(requirements, dict):
        return None
    for key in ("callback_workflow", "callback_enquiry"):
        callback = requirements.get(key)
        request_id = callback.get("request_id") if isinstance(callback, dict) else None
        if isinstance(request_id, str) and request_id:
            return request_id
    return None


def _record_callback_state(workflow: dict, state: str) -> None:
    history = workflow.get("state_history")
    if not isinstance(history, list):
        history = []
    if not history or history[-1] != state:
        history.append(state)
    workflow["state"] = state
    workflow["state_history"] = history[-12:]


def _update_callback_delivery_state(
    db: Session,
    record: IntegrationOutbox,
    delivered: bool,
) -> None:
    request_id = _callback_request_id(record.payload)
    if not request_id:
        return
    record_enquiry = record.payload.get("enquiry") if isinstance(record.payload, dict) else None
    record_requirements = (
        record_enquiry.get("requirements")
        if isinstance(record_enquiry, dict)
        else None
    )
    if not isinstance(record_requirements, dict):
        record_requirements = {}
    record_workflow = record_requirements.get("callback_workflow")
    if not isinstance(record_workflow, dict):
        record_workflow = {}
    if (
        record_requirements.get("callback_requested") is not True
        or record_workflow.get("status") == "COLLECTING"
    ):
        return
    enquiry = db.scalar(select(Enquiry).where(Enquiry.conversation_id == record.conversation_id))
    conversation = db.get(Conversation, record.conversation_id)
    if enquiry is None or conversation is None:
        return

    requirements = dict(enquiry.requirements or {})
    workflow = dict(requirements.get("callback_workflow") or {})
    callback = dict(requirements.get("callback_enquiry") or {})
    if (
        requirements.get("callback_requested") is not True
        or workflow.get("status") == "COLLECTING"
    ):
        return
    current_request_id = workflow.get("request_id") or callback.get("request_id")
    if current_request_id != request_id:
        return
    sales_flow = dict(requirements.get("sales_assistant") or {})
    if (
        sales_flow.get("crm_sync_status") == "saved"
        or workflow.get("status") in {"RECORDED", "ASSIGNED"}
        or workflow.get("assignment_status") == "ASSIGNED"
    ):
        return

    status = "PENDING_ASSIGNMENT" if delivered else "RETRY_REQUIRED"
    workflow.update(
        status=status,
        assignment_status="PENDING" if delivered else "RETRY_REQUIRED",
    )
    if delivered:
        _record_callback_state(workflow, "callback_submitted")
        _record_callback_state(workflow, "awaiting_employee_assignment")
    else:
        _record_callback_state(workflow, "submitting_callback")
    callback.update(
        status=status,
        assignment_status="PENDING" if delivered else "RETRY_REQUIRED",
    )
    requirements["callback_workflow"] = workflow
    requirements["callback_enquiry"] = callback
    requirements["callback_status"] = status
    requests = requirements.get("callback_requests")
    if isinstance(requests, list):
        requirements["callback_requests"] = [
            {
                **item,
                "status": status,
                "state": "awaiting_employee_assignment" if delivered else "submitting_callback",
            }
            if isinstance(item, dict) and item.get("request_id") == request_id
            else item
            for item in requests
        ]
    sales_flow.update(
        status="active",
        step="callback_assignment_pending" if delivered else "crm_retry",
        crm_sync_status="saved" if delivered else "failed",
    )
    requirements["sales_assistant"] = sales_flow
    enquiry.requirements = requirements
    enquiry.lead_status = "New"
    db.flush()

    receipt_external_id = (
        f"haven:callback:{request_id}:received"
        if delivered
        else f"haven:callback:{request_id}:submission-failed"
    )
    if db.scalar(select(ChatMessage.id).where(ChatMessage.external_id == receipt_external_id)):
        return
    customer_name = (enquiry.customer_name or requirements.get("customer_name") or "").strip()
    customer_name = customer_name or "there"
    content = (
        f"Thank you, {customer_name}! Your callback request has been successfully submitted "
        "to our property team.\n\nWe have received your preferred callback date and time, phone "
        "number and email address. Your request is now awaiting employee assignment and callback "
        "confirmation. We will update you once a colleague is assigned."
        if delivered
        else (
            "I couldn’t submit your callback request to the property team. It has not been received. "
            "Please reply “retry” and I’ll safely try again."
        )
    )
    receipt = ChatMessage(
        conversation_id=record.conversation_id,
        role="model",
        content=content,
        external_id=receipt_external_id,
        channel=conversation.channel or "live_chat",
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
    )
    db.add(receipt)
    db.flush()
    queue_conversation_sync(db, conversation, enquiry, [receipt])


def create_crm_public_booking(payload: dict, conversation_id: str) -> dict:
    configuration = _configuration()
    if configuration is None:
        raise CRMRequestError("CRM integration is unavailable.")
    base_url, token = configuration
    return _request(
        _conversation_endpoint(base_url, conversation_id, "/site-visit-bookings"),
        "POST",
        token,
        payload,
        timeout=20,
    )


def check_crm_public_booking_availability(
    property_id: str,
    property_source: str,
    starts_at: str,
) -> dict:
    configuration = _configuration()
    if configuration is None:
        raise CRMRequestError("CRM integration is unavailable.")
    base_url, token = configuration
    query = urllib.parse.urlencode({
        "propertyId": property_id,
        "propertySource": property_source,
        "startsAt": starts_at,
    })
    result = _request(
        f"{base_url}/api/public/site-visit-bookings/availability?{query}",
        "GET",
        token,
    )
    available = result.get("available")
    alternatives = result.get("alternatives")
    if (
        not isinstance(available, bool)
        or not isinstance(alternatives, list)
        or not all(isinstance(item, str) for item in alternatives)
    ):
        raise CRMRequestError("CRM returned an invalid site-visit availability response.")
    return {"available": available, "alternatives": alternatives}


def get_crm_telegram_bot_username() -> dict:
    configuration = _configuration()
    if configuration is None:
        raise CRMRequestError("CRM integration is unavailable.")
    base_url, token = configuration
    result = _request(
        f"{base_url}/api/integrations/real-estate/telegram-bot",
        "GET",
        token,
    )
    username = result.get("bot_username")
    if username is None:
        return {"bot_username": None}
    if not isinstance(username, str):
        raise CRMRequestError("CRM returned an invalid Telegram bot username.")
    username = username.removeprefix("@")
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        raise CRMRequestError("CRM returned an invalid Telegram bot username.")
    return {"bot_username": username}


def list_crm_site_visits(conversation_id: str) -> list[dict]:
    configuration = _configuration()
    if configuration is None:
        raise CRMRequestError("CRM integration is unavailable.")
    base_url, token = configuration
    result = _request(
        _conversation_endpoint(base_url, conversation_id, "/site-visits"),
        "GET",
        token,
    )
    visits = result.get("site_visits")
    if not isinstance(visits, list):
        raise CRMRequestError("CRM returned an invalid site-visit list.")
    return visits


def cancel_crm_site_visit(conversation_id: str, site_visit_id: str) -> dict:
    configuration = _configuration()
    if configuration is None:
        raise CRMRequestError("CRM integration is unavailable.")
    base_url, token = configuration
    return _request(
        _conversation_endpoint(
            base_url,
            conversation_id,
            f"/site-visits/{urllib.parse.quote(site_visit_id, safe='')}",
        ),
        "PATCH",
        token,
        {"status": "Cancelled"},
        timeout=20,
    )


def reschedule_crm_site_visit(
    conversation_id: str,
    site_visit_id: str,
    starts_at: str,
    timezone: str,
) -> dict:
    configuration = _configuration()
    if configuration is None:
        raise CRMRequestError("CRM integration is unavailable.")
    base_url, token = configuration
    return _request(
        _conversation_endpoint(
            base_url,
            conversation_id,
            f"/site-visits/{urllib.parse.quote(site_visit_id, safe='')}",
        ),
        "PATCH",
        token,
        {"status": "Rescheduled", "starts_at": starts_at, "timezone": timezone},
        timeout=20,
    )


def request_crm_booking_human_chat(reference: str, booking_token: str, question: str) -> dict:
    configuration = _configuration()
    if configuration is None:
        raise CRMRequestError("CRM integration is unavailable.")
    base_url, integration_token = configuration
    result = _request(
        f"{base_url}/api/public/site-visit-bookings/status/{urllib.parse.quote(reference, safe='')}/request-human-chat",
        "POST",
        integration_token,
        {"question": question},
        extra_headers={"X-Booking-Token": booking_token},
    )
    return {**result, "token": booking_token}


def get_crm_booking_human_chat_status(reference: str, booking_token: str) -> dict:
    configuration = _configuration()
    if configuration is None:
        raise CRMRequestError("CRM integration is unavailable.")
    base_url, integration_token = configuration
    result = _request(
        f"{base_url}/api/public/site-visit-bookings/status/{urllib.parse.quote(reference, safe='')}",
        "GET",
        integration_token,
        extra_headers={"X-Booking-Token": booking_token},
    )
    return {**result, "token": booking_token}


def get_crm_conversation_state(db: Session, conversation_id: str) -> dict:
    conversation = db.get(Conversation, conversation_id)
    if not conversation:
        return {"mode": "human", "version": 0}
    local_state = {
        "mode": conversation.ai_control_mode,
        "version": conversation.ai_control_version,
    }
    configuration = _configuration()
    if configuration is None:
        if conversation.crm_linked:
            return {"mode": "human", "version": conversation.ai_control_version}
        return local_state
    base_url, token = configuration
    try:
        result = _request(
            _conversation_endpoint(base_url, conversation_id, "/control"),
            "GET",
            token,
        )
        if (
            result.get("mode") not in {"ai", "human"}
            or not isinstance(result.get("version"), int)
            or not isinstance(result.get("waiting_for_employee"), bool)
            or result.get("callback_assignment_status") not in {None, "ASSIGNED"}
            or (
                result.get("callback_assignee_name") is not None
                and not isinstance(result.get("callback_assignee_name"), str)
            )
            or (
                result.get("callback_assignee_id") is not None
                and not isinstance(result.get("callback_assignee_id"), str)
            )
            or (
                result.get("callback_confirmed_at") is not None
                and not isinstance(result.get("callback_confirmed_at"), str)
            )
        ):
            raise CRMRequestError("CRM returned an invalid control state.")
        previous_mode = conversation.ai_control_mode
        conversation.ai_control_mode = result["mode"]
        conversation.ai_control_version = result["version"]
        if result.get("callback_assignment_status") == "ASSIGNED" and conversation.enquiry:
            requirements = dict(conversation.enquiry.requirements or {})
            callback_request_id = None
            for key in ("callback_workflow", "callback_enquiry"):
                callback = requirements.get(key)
                if isinstance(callback, dict) and callback.get("request_id"):
                    callback_request_id = callback.get("request_id")
                    updated_callback = {
                        **callback,
                        "status": "ASSIGNED",
                        "assignment_status": "ASSIGNED",
                        "assigned_employee_id": result.get("callback_assignee_id"),
                        "assigned_employee_name": result.get("callback_assignee_name"),
                    }
                    _record_callback_state(updated_callback, "employee_assigned")
                    requirements[key] = updated_callback
            requirements["callback_status"] = "ASSIGNED"
            requests = requirements.get("callback_requests")
            if isinstance(requests, list):
                requirements["callback_requests"] = [
                    {
                        **item,
                        "state": "employee_assigned",
                        "status": "ASSIGNED",
                        "assignment_status": "ASSIGNED",
                        "assigned_employee_id": result.get("callback_assignee_id"),
                        "assigned_employee_name": result.get("callback_assignee_name"),
                    }
                    if isinstance(item, dict) and item.get("request_id") == callback_request_id
                    else item
                    for item in requests
                ]
            conversation.enquiry.requirements = requirements
        if result.get("callback_confirmed_at") and conversation.enquiry:
            requirements = dict(conversation.enquiry.requirements or {})
            callback_request_id = None
            for key in ("callback_workflow", "callback_enquiry"):
                callback = requirements.get(key)
                if isinstance(callback, dict) and callback.get("request_id"):
                    callback_request_id = callback.get("request_id")
                    updated_callback = {
                        **callback,
                        "status": "CONFIRMED",
                        "callback_confirmed_at": result["callback_confirmed_at"],
                        "confirmed_callback": {
                            "date": result.get("requested_callback_date"),
                            "time": result.get("requested_callback_time"),
                            "timezone": result.get("requested_callback_timezone") or "Asia/Kolkata",
                        },
                    }
                    _record_callback_state(updated_callback, "callback_confirmed")
                    requirements[key] = updated_callback
            requirements["callback_status"] = "CONFIRMED"
            requests = requirements.get("callback_requests")
            if isinstance(requests, list):
                requirements["callback_requests"] = [
                    {
                        **item,
                        "state": "callback_confirmed",
                        "status": "CONFIRMED",
                        "callback_confirmed_at": result["callback_confirmed_at"],
                    }
                    if isinstance(item, dict) and item.get("request_id") == callback_request_id
                    else item
                    for item in requests
                ]
            conversation.enquiry.requirements = requirements
        db.commit()
        if (
            conversation.channel == "telegram"
            and previous_mode == "human"
            and conversation.ai_control_mode == "ai"
        ):
            enquiry = db.scalar(
                select(Enquiry).where(Enquiry.conversation_id == conversation_id)
            )
            if enquiry is not None:
                requirements = dict(enquiry.requirements or {})
                changed_state = "telegram_flow" in requirements
                requirements.pop("telegram_flow", None)
                search_state = requirements.get("telegram_search_state")
                if isinstance(search_state, dict):
                    cleared_search_state = {
                        **search_state,
                        "pendingAction": None,
                        "pendingActionRetries": 0,
                        "bookingDraft": None,
                        "selectedPropertyId": None,
                        "selectedVisitId": None,
                    }
                    changed_state = changed_state or cleared_search_state != search_state
                    requirements["telegram_search_state"] = cleared_search_state
                if changed_state:
                    enquiry.requirements = requirements
                    db.commit()
            logger.info(
                "Telegram customer flow cleared after CRM returned conversation %s to AI.",
                conversation_id,
            )
        return {
            "mode": conversation.ai_control_mode,
            "version": conversation.ai_control_version,
            "waiting_for_employee": result["waiting_for_employee"],
        }
    except (CRMRequestError, ValueError, TypeError):
        logger.warning("CRM conversation state check failed for conversation %s.", conversation_id)
        if conversation.crm_linked:
            return {"mode": "human", "version": conversation.ai_control_version}
        return local_state


def request_crm_conversation_handoff(db: Session, conversation_id: str, question: str) -> dict:
    conversation = db.get(Conversation, conversation_id)
    if not conversation:
        raise CRMRequestError("Conversation not found.")
    configuration = _configuration()
    if configuration is None:
        raise CRMRequestError("CRM integration is not configured.")
    base_url, token = configuration
    sync_crm_conversation_now(db, conversation_id)
    result = _request(
        _conversation_endpoint(base_url, conversation_id, "/handoff"),
        "POST",
        token,
        {"question": question[:4000]},
    )
    control = result.get("control")
    if not isinstance(control, dict) or control.get("mode") not in {"ai", "human"}:
        raise CRMRequestError("CRM returned an invalid handoff state.")
    conversation.ai_control_mode = control["mode"]
    conversation.ai_control_version = control["version"]
    db.commit()
    return control


def get_crm_control(db: Session, conversation_id: str) -> str | None:
    if not db.get(Conversation, conversation_id):
        return None
    return get_crm_conversation_state(db, conversation_id)["mode"]


def _send_outbox_record(db: Session, record_id: int) -> None:
    claim_time = datetime.now(timezone.utc).replace(tzinfo=None)
    result = db.execute(
        update(IntegrationOutbox)
        .where(IntegrationOutbox.id == record_id, IntegrationOutbox.status == "pending")
        .values(status="processing", claimed_at=claim_time, attempts=IntegrationOutbox.attempts + 1)
    )
    if not result.rowcount:
        db.rollback()
        return
    db.commit()
    record = db.get(IntegrationOutbox, record_id)
    if record is None:
        return

    configuration = _configuration()
    if configuration is None:
        record.status = "failed"
        record.last_error = "CRM integration is not configured."
        db.commit()
        return
    base_url, token = configuration
    try:
        result_data = _request(
            _conversation_endpoint(base_url, record.conversation_id),
            "PUT",
            token,
            record.payload,
            timeout=OUTBOX_REQUEST_TIMEOUT_SECONDS,
        )
        control = result_data.get("control")
        if (
            not isinstance(control, dict)
            or control.get("mode") not in {"ai", "human"}
            or not isinstance(control.get("version"), int)
            or not isinstance(control.get("waiting_for_employee"), bool)
        ):
            raise CRMRequestError("CRM returned an invalid control state.")
        conversation = db.get(Conversation, record.conversation_id)
        if conversation:
            conversation.ai_control_mode = control["mode"]
            conversation.ai_control_version = control["version"]
            conversation.crm_linked = True
        record.status = "sent"
        record.claimed_at = None
        record.last_error = None
        _update_callback_delivery_state(db, record, delivered=True)
        db.commit()
    except CRMRequestError as error:
        retryable = error.status is None or error.status in (408, 429) or error.status >= 500
        exhausted = record.attempts >= MAX_ATTEMPTS
        if retryable and not exhausted:
            retry_seconds = 0
            try:
                retry_seconds = max(0, min(int(error.retry_after or 0), 3600))
            except ValueError:
                retry_seconds = 0
            delay = retry_seconds or min(5 * (2 ** max(0, record.attempts - 1)), 900)
            record.status = "pending"
            record.available_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=delay)
        else:
            record.status = "failed"
        record.claimed_at = None
        record.last_error = str(error)[:240]
        if record.status == "failed":
            _update_callback_delivery_state(db, record, delivered=False)
        db.commit()
        logger.warning(
            "CRM sync %s status=%s reason=%s attempt=%s/%s.",
            "will retry" if record.status == "pending" else "failed",
            error.status if error.status is not None else "unavailable",
            error.reason_code,
            record.attempts,
            MAX_ATTEMPTS,
        )


def process_outbox_batch(db: Session, batch_size: int = 20) -> int:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    stale_before = now - timedelta(minutes=5)
    db.execute(
        update(IntegrationOutbox)
        .where(IntegrationOutbox.status == "processing", IntegrationOutbox.claimed_at < stale_before)
        .values(status="pending", claimed_at=None, available_at=now)
    )
    db.commit()
    record_ids = db.scalars(
        select(IntegrationOutbox.id)
        .where(IntegrationOutbox.status == "pending", IntegrationOutbox.available_at <= now)
        .order_by(IntegrationOutbox.created_at, IntegrationOutbox.id)
        .limit(batch_size)
    ).all()
    for record_id in record_ids:
        _send_outbox_record(db, record_id)
    return len(record_ids)


def start_crm_outbox_worker() -> threading.Event:
    stop_event = threading.Event()

    def run() -> None:
        while not stop_event.is_set():
            try:
                with SessionLocal() as db:
                    process_outbox_batch(db)
            except (SQLAlchemyError, ValueError, TypeError, KeyError, OSError):
                logger.exception("CRM outbox dispatcher database operation failed.")
            stop_event.wait(POLL_INTERVAL_SECONDS)

    threading.Thread(target=run, name="crm-outbox-dispatcher", daemon=True).start()
    return stop_event
