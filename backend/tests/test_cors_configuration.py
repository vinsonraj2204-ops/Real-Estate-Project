from backend.app.main import cors_origins_for_environment


def test_production_cors_uses_only_configured_origins():
    assert cors_origins_for_environment(
        "production",
        "https://haven.example,https://crm.example,https://haven.example",
    ) == ["https://haven.example", "https://crm.example"]


def test_development_cors_keeps_local_origins():
    assert cors_origins_for_environment("development", "https://haven.example") == [
        "http://localhost:5173",
        "http://localhost:5174",
        "https://haven.example",
    ]
