from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


def test_health_returns_application_name_and_status() -> None:
    app = create_app(Settings(app_name="ClientLaunch AI Test", _env_file=None))

    with TestClient(app) as client:
        response = client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {
        "app_name": "ClientLaunch AI Test",
        "status": "healthy",
    }
