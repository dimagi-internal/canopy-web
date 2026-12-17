import pytest
from django.contrib.auth import get_user_model
from django.test import Client

User = get_user_model()


@pytest.mark.django_db
def test_openapi_schema_serves():
    client = Client()
    response = client.get("/api/openapi.json")
    assert response.status_code == 200
    payload = response.json()
    assert payload["info"]["title"] == "canopy-web API"
    assert payload["openapi"].startswith("3.1")


@pytest.mark.django_db
def test_unknown_route_returns_404():
    """Unmatched paths under /api/ resolve to 404. The response shape
    depends on whether Django's URLconf or Ninja's dispatch fires first.
    A content-type assertion is intentionally omitted; a routing-level
    catchall for problem+json is deferred to Phase 0.4 or later.
    """
    client = Client()
    response = client.get("/api/does-not-exist")
    assert response.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize("path, marker", [("/api/docs/", b"api-reference"), ("/api/redoc/", b"redoc")])
def test_api_docs_serve_html(path, marker):
    response = Client().get(path)
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/html")
    assert marker in response.content


@pytest.mark.django_db
def test_session_auth_rejects_anonymous(client):
    response = client.get("/api/_auth_smoke/")
    assert response.status_code == 401
    body = response.json()
    assert body["status"] == 401
    assert body["type"].endswith("/auth")


@pytest.mark.django_db
def test_session_auth_accepts_logged_in_user(client):
    user = User.objects.create_user(
        username="alice", email="alice@dimagi.com", password="pw"
    )
    client.force_login(user)
    response = client.get("/api/_auth_smoke/")
    assert response.status_code == 200
    assert response.json() == {"email": "alice@dimagi.com"}
