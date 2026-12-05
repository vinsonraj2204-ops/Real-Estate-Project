import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import String, func, inspect, select, text
from sqlalchemy.orm import Session, selectinload

from .agent import generate_response
from .database import Base, SessionLocal, engine, get_db
from .models import ChatMessage, Conversation, Enquiry, Property
from .seed import seed_properties

load_dotenv()
logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    if "created_at" not in {column["name"] for column in inspect(engine).get_columns("properties")}:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE properties ADD COLUMN created_at DATETIME"))
            connection.execute(text("UPDATE properties SET created_at = CURRENT_TIMESTAMP WHERE created_at IS NULL"))
    with SessionLocal() as db:
        seed_properties(db)
    yield


app = FastAPI(title="Haven Real Estate Enquiry Agent", version="1.0.0", lifespan=lifespan)
origins = [origin.strip() for origin in os.getenv("CORS_ORIGINS", "http://localhost:5173").split(",") if origin.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["Content-Type", "X-Admin-Key"],
)

LEAD_STATUSES = {"New", "Contacted", "Qualified", "Site Visit Scheduled", "Converted", "Lost"}


class ChatRequest(BaseModel):
    conversation_id: str | None = None
    message: str = Field(min_length=1, max_length=4000)


class StatusUpdate(BaseModel):
    status: str


class PropertyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    property_type: str
    location: str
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
    is_demo: bool
    created_at: datetime | None


def _admin_access(x_admin_key: str | None = Header(default=None)) -> None:
    expected = os.getenv("ADMIN_API_KEY")
    if not expected or not x_admin_key or x_admin_key != expected:
        raise HTTPException(status_code=401, detail="A valid admin key is required.")


def _enquiry_dict(enquiry: Enquiry) -> dict:
    return {
        "id": enquiry.id,
        "conversation_id": enquiry.conversation_id,
        "customer_name": enquiry.customer_name or "New customer",
        "phone": enquiry.phone or "",
        "email": enquiry.email or "",
        "category": enquiry.category,
        "requirements": enquiry.requirements or {},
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
    statement = select(Property)
    if location:
        statement = statement.where(Property.location.ilike(f"%{location.strip()}%"))
    if bhk is not None:
        statement = statement.where(Property.bhk == bhk)
    if transaction_type:
        statement = statement.where(Property.transaction_type == transaction_type)
    return list(db.scalars(statement.order_by(Property.location, Property.price)).all())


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
        if payload.conversation_id:
            raise HTTPException(status_code=404, detail="Conversation not found.")
        conversation = Conversation(id=conversation_id)
        db.add(conversation)
        db.commit()
    db.add(ChatMessage(conversation_id=conversation_id, role="user", content=payload.message.strip()))
    if conversation.enquiry is None:
        db.add(Enquiry(conversation_id=conversation_id))
    db.commit()
    try:
        answer, properties = generate_response(db, conversation_id)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    db.add(ChatMessage(conversation_id=conversation_id, role="model", content=answer))
    db.commit()
    return {"conversation_id": conversation_id, "message": answer, "properties": properties, "demo_data": True}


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
        "property_count": db.scalar(select(func.count()).select_from(Property)) or 0,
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
    return {"conversation_id": conversation_id, "messages": [{"role": message.role, "content": message.content, "created_at": message.created_at.isoformat() if message.created_at else None} for message in messages]}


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
    return {
        "total_properties": db.scalar(select(func.count()).select_from(Property)) or 0,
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
            Property.id.ilike(pattern) | Property.name.ilike(pattern) | Property.location.ilike(pattern)
        )
    if location:
        statement = statement.where(Property.location.ilike(f"%{location.strip()}%"))
    if transaction_type:
        statement = statement.where(Property.transaction_type == transaction_type)
    total = db.scalar(select(func.count()).select_from(statement.subquery())) or 0
    sort_column = getattr(Property, sort_by)
    statement = statement.order_by(sort_column.asc() if order == "asc" else sort_column.desc())
    records = db.scalars(statement.offset((page - 1) * page_size).limit(page_size)).all()
    items = [
        {
            **PropertyResponse.model_validate(item).model_dump(mode="json"),
            "rent": item.price if item.transaction_type == "rent" else None,
        }
        for item in records
    ]
    return _paginated(items, total, page, page_size)


@app.get("/api/admin/database/properties/{property_id}", dependencies=[Depends(_admin_access)])
def database_property_detail(property_id: str, db: Session = Depends(get_db)) -> dict:
    property_item = db.get(Property, property_id)
    if property_item is None:
        raise HTTPException(status_code=404, detail="Property not found.")
    return {
        **PropertyResponse.model_validate(property_item).model_dump(mode="json"),
        "rent": property_item.price if property_item.transaction_type == "rent" else None,
    }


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
            {"role": item.role, "content": item.content, "created_at": item.created_at.isoformat() if item.created_at else None}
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
