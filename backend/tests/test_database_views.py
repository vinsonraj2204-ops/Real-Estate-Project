from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.database import Base
from backend.app.main import database_conversations, database_enquiries, database_properties, database_stats
from backend.app.models import ChatMessage, Conversation, Enquiry
from backend.app.seed import seed_properties


def make_db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    seed_properties(session)
    session.add(Conversation(id="demo-conversation"))
    session.flush()
    session.add(Enquiry(
        conversation_id="demo-conversation",
        customer_name="Test Customer",
        category="rental",
        requirements={"location": "OMR", "bhk": 2, "transaction_type": "rent"},
        lead_status="Qualified",
        summary="Looking for a two-bedroom rental.",
    ))
    session.add_all([
        ChatMessage(conversation_id="demo-conversation", role="user", content="Need a furnished 2BHK on OMR."),
        ChatMessage(conversation_id="demo-conversation", role="model", content="I found a demo listing on OMR."),
    ])
    session.commit()
    return session


def test_database_properties_search_and_pagination():
    db = make_db()
    result = database_properties(q="Porur", sort_by="price", order="asc", page=1, page_size=1, db=db)
    assert result["total"] == 3
    assert len(result["items"]) == 1
    assert result["items"][0]["id"] == "CHN-002"
    assert result["items"][0]["created_at"]
    db.close()


def test_database_views_reflect_saved_enquiry_and_chat_records():
    db = make_db()
    stats = database_stats(db)
    assert stats == {
        "total_properties": 15,
        "total_enquiries": 1,
        "total_conversations": 1,
        "new_leads": 0,
        "qualified_leads": 1,
        "converted_leads": 0,
    }

    enquiries = database_enquiries(q="Test Customer", page=1, page_size=10, db=db)
    assert enquiries["total"] == 1
    assert enquiries["items"][0]["requirements"]["location"] == "OMR"

    conversations = database_conversations(q="furnished", page=1, page_size=10, db=db)
    assert conversations["total"] == 1
    assert conversations["items"][0]["customer_id"] == enquiries["items"][0]["id"]
    assert conversations["items"][0]["ai_response"] == "I found a demo listing on OMR."
    db.close()
