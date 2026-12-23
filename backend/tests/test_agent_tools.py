from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.app.database import Base
from backend.app.models import ChatMessage, Conversation, Enquiry, IntegrationOutbox, Property
from backend.app.seed import seed_properties
from backend.app.seed import DEMO_PROPERTIES
from backend.app import agent
from backend.app.agent import _execute_tool, _save_enquiry, _sanitize_unverified_proximity


@pytest.fixture(autouse=True)
def enable_demo_listings_for_existing_tool_tests(monkeypatch):
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "true")


def make_db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    session.add(Conversation(id="test-conversation"))
    session.commit()
    seed_properties(session)
    return session


def test_search_properties_includes_haven_demo_inventory_without_crm(monkeypatch):
    db = make_db()
    monkeypatch.setattr(agent, "search_crm_properties", lambda filters: None)
    result = _execute_tool("search_properties", {"location": "Porur", "bhk": 2, "max_budget": 6000000}, db, "test-conversation")
    assert {item["property_ref"] for item in result["properties"]} == {"demo:CHN-001", "demo:CHN-002"}
    assert {item["source"] for item in result["properties"]} == {"haven_demo"}
    assert all(
        item["property_source"] == "LOCAL_AI"
        and item["original_source_property_id"] == item["property_id"]
        for item in result["properties"]
    )
    assert result["crm_status"] == "not_configured"
    db.close()


def test_website_inventory_and_tools_exclude_demo_properties_when_disabled(monkeypatch):
    from backend.app import main

    db = make_db()
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "false")
    crm_listing = {
        "property_id": "crm-live-porur",
        "name": "CRM Porur Apartment",
        "property_type": "Apartment",
        "location": "Porur, Chennai",
        "price": 7200000,
        "transaction_type": "sale",
        "bhk": 2,
        "square_feet": 850,
        "bedrooms": 2,
        "bathrooms": 2,
        "amenities": ["Lift"],
        "parking": 1,
        "availability": "Available",
        "description": "Two bedroom home.",
        "demo_data": False,
    }
    monkeypatch.setattr(
        agent,
        "search_crm_properties",
        lambda _filters: {
            "demo_data": False,
            "count": 1,
            "properties": [crm_listing],
            "alternatives": [],
            "alternatives_location_filter_relaxed": False,
        },
    )

    result = _execute_tool(
        "search_properties",
        {"location": "Porur"},
        db,
        "test-conversation",
    )
    api_result = main.list_inventory(
        location=None,
        city=None,
        bhk=None,
        transaction_type=None,
        property_type=None,
        min_budget=None,
        max_budget=None,
        min_area=None,
        max_area=None,
        availability=None,
        page=1,
        limit=50,
        db=db,
    )
    demo_details = _execute_tool(
        "get_property_details",
        {"property_ref": "demo:CHN-001"},
        db,
        "test-conversation",
    )
    demo_availability = _execute_tool(
        "check_property_availability",
        {"property_ref": "demo:CHN-001"},
        db,
        "test-conversation",
    )
    comparison = _execute_tool(
        "compare_properties",
        {"property_refs": ["demo:CHN-001", "crm:crm-live-porur"]},
        db,
        "test-conversation",
    )

    assert result["demo_listings_enabled"] is False
    assert result["demo_total"] > 0
    assert result["count"] == 1
    assert [item["source"] for item in result["properties"]] == ["crm"]
    assert api_result["demo_listings_enabled"] is False
    assert api_result["demo_total"] == 50
    assert api_result["crm_total"] == 1
    assert api_result["total"] == 1
    assert [item["source"] for item in api_result["properties"]] == ["crm"]
    assert "disabled" in demo_details["error"]
    assert "disabled" in demo_availability["error"]
    assert [item["source"] for item in comparison["properties"]] == ["crm"]
    assert comparison["demo_listings_enabled"] is False
    db.close()


def test_inventory_api_does_not_fall_back_to_demos_when_crm_is_unconfigured(monkeypatch):
    from backend.app import main

    db = make_db()
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "false")
    monkeypatch.setattr(agent, "search_crm_properties", lambda _filters: None)

    result = main.list_inventory(
        location=None,
        city=None,
        bhk=None,
        transaction_type=None,
        property_type=None,
        min_budget=None,
        max_budget=None,
        min_area=None,
        max_area=None,
        availability=None,
        page=1,
        limit=50,
        db=db,
    )

    assert result["total"] == 0
    assert result["demo_total"] == 50
    assert result["demo_listings_enabled"] is False
    assert result["crm_total"] == 0
    assert result["crm_status"] == "not_configured"
    assert result["properties"] == []
    db.close()


def test_demo_inventory_flag_rejects_invalid_values(monkeypatch):
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "sometimes")

    with pytest.raises(RuntimeError, match="HAVEN_ENABLE_DEMO_LISTINGS"):
        agent.haven_demo_listings_enabled()


def test_demo_inventory_is_enabled_by_default(monkeypatch):
    monkeypatch.delenv("HAVEN_ENABLE_DEMO_LISTINGS", raising=False)

    assert agent.haven_demo_listings_enabled() is True


def test_gemini_failure_uses_deterministic_property_fallback(monkeypatch):
    db = make_db()
    db.add(ChatMessage(
        conversation_id="test-conversation",
        role="user",
        content="Properties under ₹50 lakhs",
    ))
    db.commit()

    class FakeAPIError(Exception):
        pass

    monkeypatch.setattr(agent, "APIError", FakeAPIError)
    monkeypatch.setattr(agent, "respond", lambda *_args: (_ for _ in ()).throw(FakeAPIError("temporary Gemini failure")))
    monkeypatch.setattr(agent, "search_crm_properties", lambda filters: None)

    answer, properties = agent.generate_response(db, "test-conversation")

    assert "Here are a few options matching your request" in answer
    assert properties
    assert all(float(item["price"]) <= 5_000_000 for item in properties)
    assert all(item["demo_data"] is True for item in properties)
    db.close()


def test_gemini_fallback_does_not_recommend_demos_when_disabled(monkeypatch):
    db = make_db()
    monkeypatch.setenv("HAVEN_ENABLE_DEMO_LISTINGS", "false")
    db.add(ChatMessage(
        conversation_id="test-conversation",
        role="user",
        content="Show me apartments in Porur",
    ))
    db.commit()

    class FakeAPIError(Exception):
        pass

    monkeypatch.setattr(agent, "APIError", FakeAPIError)
    monkeypatch.setattr(agent, "respond", lambda *_args: (_ for _ in ()).throw(FakeAPIError("temporary Gemini failure")))
    monkeypatch.setattr(agent, "search_crm_properties", lambda _filters: None)

    answer, properties = agent.generate_response(db, "test-conversation")

    assert "Property listings are not currently available" in answer
    assert properties == []
    db.close()


def test_telegram_gemini_fallback_does_not_expose_demo_properties(monkeypatch):
    db = make_db()
    conversation = db.get(Conversation, "test-conversation")
    conversation.channel = "telegram"
    db.add(ChatMessage(
        conversation_id=conversation.id,
        role="user",
        content="Properties under 50 lakhs",
    ))
    db.commit()

    class FakeAPIError(Exception):
        pass

    monkeypatch.setattr(agent, "APIError", FakeAPIError)
    monkeypatch.setattr(agent, "respond", lambda *_args: (_ for _ in ()).throw(FakeAPIError("temporary Gemini failure")))
    monkeypatch.setattr(agent, "search_crm_properties", lambda _filters: None)

    answer, properties = agent.generate_response(db, "test-conversation")

    assert "Property listings are not currently available" in answer
    assert properties == []
    db.close()


def test_isolated_property_tools_never_query_live_crm(monkeypatch):
    db = make_db()

    def reject_crm(*_args, **_kwargs):
        raise AssertionError("Isolated test tools must not call CRM inventory.")

    monkeypatch.setattr(agent, "search_crm_properties", reject_crm)
    search = _execute_tool(
        "search_properties",
        {"location": "Porur"},
        db,
        "test-conversation",
        isolated_mode=True,
    )
    details = _execute_tool(
        "get_property_details",
        {"property_ref": "crm:production-property"},
        db,
        "test-conversation",
        isolated_mode=True,
    )
    availability = _execute_tool(
        "check_property_availability",
        {"property_ref": "crm:production-property"},
        db,
        "test-conversation",
        isolated_mode=True,
    )
    comparison = _execute_tool(
        "compare_properties",
        {"property_refs": ["crm:production-property"]},
        db,
        "test-conversation",
        isolated_mode=True,
    )

    assert search["crm_status"] == "disabled"
    assert all(item["source"] == "haven_demo" for item in search["properties"])
    assert "unavailable in isolated test mode" in details["error"]
    assert "unavailable in isolated test mode" in availability["error"]
    assert comparison["properties"] == []
    db.close()


def test_isolated_telegram_agent_endpoint_uses_only_ephemeral_database(monkeypatch):
    from backend.app import main

    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", "isolated-test-integration-token-123")
    payload = main.IsolatedTelegramTestRequest(
        session_id="a6bb25fa-24e5-4e4b-b7ec-20d994bbafe2",
        messages=[
            {"role": "customer", "content": "My name is SRK"},
            {"role": "assistant", "content": "Nice to meet you."},
            {"role": "customer", "content": "Show properties in Porur"},
        ],
    )
    captured = {}

    def fake_generate_response(db, conversation_id, *, isolated_mode=False):
        captured["database"] = str(db.bind.url)
        captured["isolated_mode"] = isolated_mode
        captured["conversation"] = db.get(Conversation, conversation_id)
        captured["messages"] = db.query(ChatMessage).order_by(ChatMessage.id).all()
        captured["outbox_count"] = db.query(IntegrationOutbox).count()
        return "Isolated AI response", []

    monkeypatch.setattr(main, "generate_response", fake_generate_response)
    result = main.isolated_telegram_test_message(
        payload,
        authorization="Bearer isolated-test-integration-token-123",
    )

    assert result == {"message": "Isolated AI response"}
    assert captured["database"] == "sqlite://"
    assert captured["isolated_mode"] is True
    assert captured["conversation"].channel == "telegram_test"
    assert captured["conversation"].crm_linked is False
    assert [(item.role, item.content) for item in captured["messages"]] == [
        ("user", "My name is SRK"),
        ("model", "Nice to meet you."),
        ("user", "Show properties in Porur"),
    ]
    assert captured["outbox_count"] == 0

    with pytest.raises(HTTPException) as error:
        main.isolated_telegram_test_message(payload, authorization="Bearer invalid")
    assert error.value.status_code == 401


def test_isolated_telegram_agent_endpoint_reports_gemini_failure(monkeypatch):
    from backend.app import main

    monkeypatch.setenv("CRM_INTEGRATION_TOKEN", "isolated-test-integration-token-123")
    payload = main.IsolatedTelegramTestRequest(
        session_id="a6bb25fa-24e5-4e4b-b7ec-20d994bbafe2",
        messages=[{"role": "customer", "content": "Hello"}],
    )

    def fail_generation(*_args, **_kwargs):
        raise RuntimeError("Gemini request failed.")

    monkeypatch.setattr(main, "generate_response", fail_generation)
    with pytest.raises(HTTPException) as error:
        main.isolated_telegram_test_message(
            payload,
            authorization="Bearer isolated-test-integration-token-123",
        )
    assert error.value.status_code == 502
    assert error.value.detail == {"code": "GEMINI_TEST_FAILED"}


def test_seed_creates_exactly_fifty_unique_demo_properties_with_complete_details():
    db = make_db()
    seed_properties(db)
    properties = db.query(Property).filter_by(is_demo=True).all()

    assert len(DEMO_PROPERTIES) == 50
    assert len(properties) == 50
    assert len({item.id for item in properties}) == 50
    assert all(
        item.city and item.full_address and item.contact_name and item.contact_phone and item.contact_email
        and item.image_url and item.description and item.amenities
        for item in properties
    )
    assert {item.city for item in properties} >= {
        "Chennai", "Bangalore", "Hyderabad", "Mumbai", "Pune",
        "Coimbatore", "Kochi", "Delhi", "Noida", "Kolkata", "Ahmedabad",
    }
    db.close()


def test_connected_crm_inventory_remains_distinct_from_haven_demo_listings(monkeypatch):
    db = make_db()
    crm_listing = {
        "property_id": "crm-saidapet",
        "name": "Saidapet Apartment",
        "property_type": "Apartment",
        "location": "Saidapet, Chennai",
        "price": 7200000,
        "transaction_type": "sale",
        "bhk": 2,
        "square_feet": 850,
        "bedrooms": 2,
        "bathrooms": 2,
        "amenities": ["Lift"],
        "parking": 1,
        "availability": "Available",
        "description": "Two bedroom home.",
        "demo_data": False,
    }
    monkeypatch.setattr(
        agent,
        "search_crm_properties",
        lambda filters: {
            "demo_data": False,
            "count": 1,
            "properties": [crm_listing],
            "alternatives": [],
            "alternatives_location_filter_relaxed": False,
        },
    )

    result = _execute_tool(
        "search_properties",
        {"location": "Saidapet", "transaction_type": "sale", "bhk": 2},
        db,
        "test-conversation",
    )

    assert result["count"] == 1
    assert {item["source"] for item in result["properties"]} == {"crm"}
    assert {item["property_ref"] for item in result["properties"]} == {"crm:crm-saidapet"}
    assert all(
        item["property_source"] == "CRM"
        and item["original_source_property_id"] == item["property_id"]
        for item in result["properties"]
    )
    assert result["demo_data"] is False
    db.close()


def test_telegram_property_search_never_returns_demo_inventory(monkeypatch):
    db = make_db()
    conversation = db.get(Conversation, "test-conversation")
    conversation.channel = "telegram"
    db.commit()
    monkeypatch.setattr(agent, "search_crm_properties", lambda _filters: None)

    result = _execute_tool("search_properties", {}, db, "test-conversation")

    assert result["properties"] == []
    assert result["alternatives"] == []
    assert result["crm_status"] == "not_configured"
    db.close()


def test_connected_crm_search_includes_exact_haven_demo_match(monkeypatch):
    db = make_db()
    monkeypatch.setattr(
        agent,
        "search_crm_properties",
        lambda filters: {
            "demo_data": False,
            "count": 0,
            "properties": [],
            "alternatives": [],
            "alternatives_location_filter_relaxed": False,
        },
    )

    result = _execute_tool(
        "search_properties",
        {"location": "Saidapet", "transaction_type": "sale", "bhk": 3},
        db,
        "test-conversation",
    )

    assert {item["property_ref"] for item in result["properties"]} == {"demo:CHN-019"}
    assert result["properties"][0]["source"] == "haven_demo"
    assert result["crm_status"] == "connected"
    db.close()


def test_configured_crm_failure_is_reported_with_labeled_demo_fallback(monkeypatch):
    db = make_db()

    def fail_search(filters):
        raise RuntimeError("The connected CRM property inventory is temporarily unavailable.")

    monkeypatch.setattr(agent, "search_crm_properties", fail_search)

    result = _execute_tool(
        "search_properties",
        {"location": "Saidapet", "transaction_type": "sale"},
        db,
        "test-conversation",
    )

    assert result["crm_status"] == "unavailable"
    assert "temporarily unavailable" in result["crm_error"]
    assert result["properties"]
    assert all(item["source"] == "haven_demo" and item["demo_data"] for item in result["properties"])
    db.close()


def test_search_matches_city_and_area_and_deduplicates_crm_copy(monkeypatch):
    db = make_db()
    crm_listing = {
        "property_id": "crm-bengaluru",
        "name": "Bengaluru Orchid Heights",
        "property_type": "Apartment",
        "location": "Whitefield, Bengaluru",
        "city": "Bengaluru",
        "price": 11200000,
        "transaction_type": "sale",
        "bhk": 3,
        "square_feet": 1510,
        "bedrooms": 3,
        "bathrooms": 3,
        "availability": "Available",
    }
    monkeypatch.setattr(
        agent,
        "search_crm_properties",
        lambda filters: {"properties": [crm_listing], "alternatives": [], "count": 1},
    )

    result = _execute_tool(
        "search_properties",
        {"city": "Bangalore", "min_area": 1400, "max_area": 1600},
        db,
        "test-conversation",
    )

    assert result["count"] == 2
    assert {item["property_ref"] for item in result["properties"]} == {
        "demo:BLR-001", "crm:crm-bengaluru",
    }
    assert {item["source"] for item in result["properties"]} == {"haven_demo", "crm"}
    db.close()


def test_property_reference_keeps_demo_and_crm_ids_unambiguous(monkeypatch):
    db = make_db()
    crm_listing = {
        "property_id": "CHN-001",
        "name": "CRM Canopy",
        "availability": "Available",
        "demo_data": False,
    }
    monkeypatch.setattr(
        agent,
        "search_crm_properties",
        lambda filters: {
            "properties": [crm_listing] if filters.get("property_id") == "CHN-001" else [],
            "alternatives": [],
            "count": 1,
        },
    )

    demo = _execute_tool("get_property_details", {"property_ref": "demo:CHN-001"}, db, "test-conversation")
    crm = _execute_tool("get_property_details", {"property_ref": "crm:CHN-001"}, db, "test-conversation")

    assert demo["property"]["source"] == "haven_demo"
    assert demo["property"]["demo_data"] is True
    assert crm["property"]["name"] == "CRM Canopy"
    db.close()


def test_search_without_transaction_filter_includes_sale_and_rent(monkeypatch):
    db = make_db()
    monkeypatch.setattr(agent, "search_crm_properties", lambda filters: {
        "properties": [
            {"property_id": "sale", "name": "Sale home", "transaction_type": "sale", "price": 100},
            {"property_id": "rent", "name": "Rental home", "transaction_type": "rent", "price": 200},
        ],
        "alternatives": [],
    })

    result = _execute_tool("search_properties", {}, db, "test-conversation")

    assert {item["transaction_type"] for item in result["properties"]} == {"sale", "rent"}
    assert result["count"] == len(result["properties"])
    db.close()


def test_emi_tool_returns_estimate_for_interest_free_loan():
    db = make_db()
    result = _execute_tool("calculate_emi", {"property_price": 1200000, "down_payment": 0, "annual_interest_rate": 0, "loan_years": 10}, db, "test-conversation")
    assert result["monthly_emi"] == 10000
    assert result["estimate_only"] is True
    db.close()


def test_rental_search_and_no_match_use_crm_results(monkeypatch):
    db = make_db()
    def fake_search(filters):
        if filters.get("location") == "OMR":
            return {
                "properties": [{
                    "property_id": "crm-omr-rental",
                    "name": "CRM OMR Rental",
                    "location": "OMR",
                    "price": 49000,
                    "transaction_type": "rent",
                    "bhk": 2,
                    "furnishing": "Furnished",
                    "availability": "Available",
                    "square_feet": 900,
                }],
                "alternatives": [],
            }
        return {"properties": [], "alternatives": []}

    monkeypatch.setattr(agent, "search_crm_properties", fake_search)
    rentals = _execute_tool(
        "search_properties",
        {"location": "OMR", "bhk": 2, "transaction_type": "rent", "furnishing": "Furnished"},
        db,
        "test-conversation",
    )
    by_id = {item["property_id"]: item for item in rentals["properties"]}
    assert "crm-omr-rental" in by_id
    assert by_id["crm-omr-rental"]["price"] == 49000
    assert by_id["CHN-005"]["source"] == "haven_demo"

    no_matches = _execute_tool(
        "search_properties",
        {"location": "Porur", "bhk": 4, "max_budget": 1000000, "transaction_type": "sale"},
        db,
        "test-conversation",
    )
    assert no_matches["count"] == 0
    assert no_matches["properties"] == []
    db.close()


def test_missing_location_returns_only_crm_alternatives_without_exact_matches(monkeypatch):
    db = make_db()
    monkeypatch.setattr(agent, "search_crm_properties", lambda filters: {
        "properties": [],
        "alternatives": [
            {"property_id": "crm-alt-1", "name": "Alternative 1", "location": "Anna Nagar", "price": 4000000},
            {"property_id": "crm-alt-2", "name": "Alternative 2", "location": "Velachery", "price": 5000000},
        ],
    })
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
    assert [item["property_id"] for item in result["alternatives"]] == ["crm-alt-1", "crm-alt-2"]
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


def test_requirement_updates_preserve_known_facts_when_new_extraction_is_empty():
    db = make_db()
    _save_enquiry(
        db,
        "test-conversation",
        {"requirements": {"location": "Porur", "budget": 6000000, "customer_type": "buyer"}},
    )
    _save_enquiry(
        db,
        "test-conversation",
        {"requirements": {"location": "", "budget": None, "bhk": 2, "amenities": []}},
    )
    enquiry = db.query(Conversation).filter_by(id="test-conversation").one().enquiry
    assert enquiry.requirements == {
        "location": "Porur",
        "budget": 6000000,
        "customer_type": "buyer",
        "bhk": 2,
    }
    db.close()


def test_save_enquiry_ignores_schema_descriptors_but_preserves_workflow_objects():
    db = make_db()
    _save_enquiry(
        db,
        "test-conversation",
        {
            "requirements": {
                "location": {"type": "string"},
                "bhk": {"type": "integer"},
                "budget": {"type": "number"},
                "customer_type": "buyer",
                "site_visit": {"property_id": "crm-property"},
            },
        },
    )
    enquiry = db.query(Conversation).filter_by(id="test-conversation").one().enquiry
    assert enquiry.requirements == {
        "customer_type": "buyer",
        "site_visit": {"property_id": "crm-property"},
    }
    db.close()


def test_respond_allows_more_than_six_sequential_tool_turns(monkeypatch):
    db = make_db()
    tool_responses = [
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[
                            SimpleNamespace(
                                function_call=SimpleNamespace(
                                    name="extract_customer_requirements",
                                    args={"requirements": {}},
                                )
                            )
                        ]
                    )
                )
            ],
            text=None,
        )
        for _ in range(7)
    ]
    tool_responses.append(
        SimpleNamespace(
            candidates=[
                SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(function_call=None)]))
            ],
            text="Here is a grounded response.",
        )
    )

    class FakeModels:
        def generate_content(self, **kwargs):
            return tool_responses.pop(0)

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(agent.genai, "Client", lambda **kwargs: SimpleNamespace(models=FakeModels()))

    answer, properties = agent.respond(db, "test-conversation")

    assert answer == "Here is a grounded response."
    assert properties == []
    assert tool_responses == []
    db.close()


def test_respond_does_not_search_after_extracting_location_without_requirements(monkeypatch):
    db = make_db()
    tool_responses = [
        SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    content=SimpleNamespace(
                        parts=[
                            SimpleNamespace(
                                function_call=SimpleNamespace(
                                    name="extract_customer_requirements",
                                    args={"requirements": {"location": "Saidapet, Chennai"}},
                                )
                            )
                        ]
                    )
                )
            ],
            text=None,
        ),
        SimpleNamespace(
            candidates=[
                SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(function_call=None)]))
            ],
            text="May I know your name?",
        ),
    ]
    searched_filters = []

    class FakeModels:
        def generate_content(self, **kwargs):
            return tool_responses.pop(0)

    def fake_search(filters):
        searched_filters.append(filters)
        return {
            "properties": [{
                "property_id": "crm-saidapet",
                "name": "Saidapet Apartment",
                "location": "Saidapet, Chennai",
                "price": 90000000,
                "transaction_type": "sale",
                "availability": "Available",
                "demo_data": False,
            }],
            "alternatives": [],
            "count": 1,
        }

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(agent.genai, "Client", lambda **kwargs: SimpleNamespace(models=FakeModels()))
    monkeypatch.setattr(agent, "search_crm_properties", fake_search)

    answer, properties = agent.respond(db, "test-conversation")

    assert answer == "May I know your name?"
    assert searched_filters == []
    assert properties == []
    enquiry = db.query(Enquiry).filter_by(conversation_id="test-conversation").one()
    assert enquiry.requirements["location"] == "Saidapet, Chennai"
    db.close()


def test_respond_includes_saved_crm_listing_refs_for_property_detail_requests(monkeypatch):
    db = make_db()
    enquiry = Enquiry(
        conversation_id="test-conversation",
        phone="+919876543210",
        requirements={
            "location": "Porur",
            "customer_intent": "BUY",
            "property_type": "Apartment",
            "bhk": 2,
            "budget": 6_000_000,
            "recommended_properties": [{
                "property_id": "crm-porur-1",
                "property_ref": "crm:crm-porur-1",
                "name": "Porur Heights",
            }],
        },
    )
    db.add(enquiry)
    db.commit()
    db.add(ChatMessage(
        conversation_id="test-conversation",
        role="user",
        content="Can you tell me more about Porur Heights?",
    ))
    db.commit()
    captured = []

    class FakeModels:
        def generate_content(self, **kwargs):
            captured.append(kwargs)
            return SimpleNamespace(
                candidates=[SimpleNamespace(content=SimpleNamespace(parts=[]))],
                text="I can share more details about that listing.",
            )

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(
        agent.genai,
        "Client",
        lambda **kwargs: SimpleNamespace(models=FakeModels()),
    )

    answer, properties = agent.respond(db, "test-conversation")

    context = captured[0]["contents"][0].parts[0].text
    assert answer == "I can share more details about that listing."
    assert properties == []
    assert "crm:crm-porur-1" in context
    assert "Porur Heights" in context
    assert "+919876543210" not in context
    db.close()


def test_respond_does_not_search_when_message_is_only_a_location(monkeypatch):
    db = make_db()
    db.add(ChatMessage(conversation_id="test-conversation", role="user", content="Saidapet, Chennai"))
    db.commit()
    tool_responses = [
        SimpleNamespace(
            candidates=[
                SimpleNamespace(content=SimpleNamespace(parts=[SimpleNamespace(function_call=None)]))
            ],
            text="What type of property are you looking for in Saidapet?",
        )
    ]
    searched_filters = []

    class FakeModels:
        def generate_content(self, **kwargs):
            return tool_responses.pop(0)

    def fake_search(filters):
        searched_filters.append(filters)
        return {
            "properties": [{
                "property_id": "crm-saidapet",
                "name": "Saidapet Apartment",
                "location": "Saidapet, Chennai",
                "price": 90000000,
                "transaction_type": "sale",
                "availability": "Available",
                "demo_data": False,
            }],
            "alternatives": [],
            "count": 1,
        }

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(agent.genai, "Client", lambda **kwargs: SimpleNamespace(models=FakeModels()))
    monkeypatch.setattr(agent, "search_crm_properties", fake_search)

    answer, properties = agent.respond(db, "test-conversation")

    assert answer == "What type of property are you looking for in Saidapet?"
    assert searched_filters == []
    assert properties == []
    db.close()


def test_respond_does_not_repeat_model_property_claims_when_crm_is_unavailable(monkeypatch):
    db = make_db()
    responses = [
        SimpleNamespace(
            candidates=[SimpleNamespace(content=SimpleNamespace(parts=[
                SimpleNamespace(function_call=SimpleNamespace(
                    name="search_properties",
                    args={"location": "Chennai", "bhk": 3},
                ))
            ]))],
            text=None,
        ),
        SimpleNamespace(
            candidates=[SimpleNamespace(content=SimpleNamespace(parts=[
                SimpleNamespace(function_call=None)
            ]))],
            text="I found three 3 BHK apartments in Chennai.",
        ),
    ]

    class FakeModels:
        def generate_content(self, **kwargs):
            return responses.pop(0)

    def fail_search(filters):
        raise RuntimeError("CRM inventory unavailable.")

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(agent.genai, "Client", lambda **kwargs: SimpleNamespace(models=FakeModels()))
    monkeypatch.setattr(agent, "search_crm_properties", fail_search)

    answer, properties = agent.respond(db, "test-conversation")

    assert "Haven demo listings below are illustrative" in answer
    assert "three 3 BHK apartments" not in answer
    assert properties
    assert {item["source"] for item in properties} == {"haven_demo"}
    db.close()
