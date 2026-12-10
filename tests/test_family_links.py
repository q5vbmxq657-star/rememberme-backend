from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes.family_links import router


def client():
    app = FastAPI()
    app.include_router(router)
    return TestClient(app, base_url="https://web-production-0f0c6.up.railway.app")


def test_apple_association_is_public_and_limits_links_to_the_two_family_paths():
    with client() as http:
        response = http.get("/.well-known/apple-app-site-association", follow_redirects=False)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"applinks": {"details": [{
        "appIDs": ["BJ74JQ9L82.com.obernburg2025.RemembermeAI"],
        "components": [{"/": "/family/join"}, {"/": "/family/room"}],
    }]}}


def test_browser_fallback_localizes_and_does_not_expose_invitation_tokens():
    token = "A" * 43
    with client() as http:
        page = http.get("/family/join#" + token, headers={"Accept-Language": "en;q=0.4,de-DE;q=0.9"})
        script = http.get("/family/invitation.js")
    assert page.status_code == 200
    assert page.headers["content-language"] == "de"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert page.headers["cache-control"] == "no-store"
    assert "STAY laden" in page.text and "Einladungslink kopieren" in page.text
    assert "https://apps.apple.com/app/id6780634832" in page.text
    assert token not in page.text
    assert script.status_code == 200
    assert "location.hash.slice(1)" in script.text
    assert "navigator.clipboard.writeText(link)" in script.text


def test_room_fallback_preserves_the_original_scan_without_showing_family_data():
    token = "R" * 43
    with client() as http:
        page = http.get("/family/room#" + token, headers={"Accept-Language": "de"})
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert "scanne den ursprünglichen QR-Code erneut" in page.text
    assert token not in page.text
    assert 'data-enabled="false"' in page.text
