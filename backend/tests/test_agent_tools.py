from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.database import Base
from backend.app.models import Conversation
from backend.app.seed import seed_properties
from backend.app.agent import _execute_tool, _sanitize_unverified_proximity


def make_db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    session.add(Conversation(id="test-conversation"))
    session.commit()
    seed_properties(session)
    return session


def test_search_properties_filters_actual_demo_inventory():
    db = make_db()
    result = _execute_tool("search_properties", {"location": "Porur", "bhk": 2, "max_budget": 6000000}, db, "test-conversation")
    assert [item["property_id"] for item in result["properties"]] == ["CHN-002", "CHN-001"]
    assert all(item["demo_data"] for item in result["properties"])
    db.close()


def test_emi_tool_returns_estimate_for_interest_free_loan():
    db = make_db()
    result = _execute_tool("calculate_emi", {"property_price": 1200000, "down_payment": 0, "annual_interest_rate": 0, "loan_years": 10}, db, "test-conversation")
    assert result["monthly_emi"] == 10000
    assert result["estimate_only"] is True
    db.close()


def test_rental_search_and_no_match_use_database_results():
    db = make_db()
    rentals = _execute_tool(
        "search_properties",
        {"location": "OMR", "bhk": 2, "transaction_type": "rent", "furnishing": "Furnished"},
        db,
        "test-conversation",
    )
    assert [item["property_id"] for item in rentals["properties"]] == ["CHN-005"]
    assert rentals["properties"][0]["price"] == 49000

    no_matches = _execute_tool(
        "search_properties",
        {"location": "Porur", "bhk": 4, "max_budget": 1000000, "transaction_type": "sale"},
        db,
        "test-conversation",
    )
    assert no_matches["count"] == 0
    assert no_matches["properties"] == []
    db.close()


def test_missing_location_returns_real_alternatives_without_exact_matches():
    db = make_db()
    result = _execute_tool(
        "search_properties",
        {
            "location": "T Nagar",
            "bhk": 2,
            "max_budget": 6000000,
            "transaction_type": "sale",
        },
        db,
        "test-conversation",
    )
    assert result["count"] == 0
    assert result["properties"] == []
    assert result["alternatives_location_filter_relaxed"] is True
    assert [item["property_id"] for item in result["alternatives"]] == [
        "CHN-006",
        "CHN-002",
        "CHN-011",
    ]
    assert all(item["location"] != "T Nagar" for item in result["alternatives"])
    db.close()


def test_alternative_response_does_not_claim_unverified_proximity():
    response = _sanitize_unverified_proximity(
        "There are options in nearby areas, including homes near T Nagar and around T Nagar.",
        "T Nagar",
    )
    assert "nearby" not in response.lower()
    assert "near t nagar" not in response.lower()
    assert "around t nagar" not in response.lower()
    assert "other Chennai areas" in response
    assert "elsewhere in Chennai" in response
