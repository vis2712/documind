import os
from pathlib import Path

import psycopg
import pytest

from app.config import settings
from app.demo import TEMPLATE_EMAIL
from tests.helpers import chat, make_pdf, new_user, upload

SAMPLES = {
    "handbook.pdf": [
        "Leave policy\nEmployees get 24 days of annual leave per year.",
        "Meals\nThe meal allowance is 1200.",
    ],
    "invoice.pdf": ["Invoice KL-0147\nTotal amount due: 407100 rupees."],
}


@pytest.fixture(scope="module")
def demo(client, tmp_path_factory):
    """Turns the demo on, with two small sample PDFs as the demo documents."""
    docs_dir = tmp_path_factory.mktemp("demo-docs")
    for name, pages in SAMPLES.items():
        (docs_dir / name).write_bytes(make_pdf(pages))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "demo_enabled", True)
        mp.setattr(settings, "demo_docs_dir", str(docs_dir))
        yield


def start_demo(client) -> dict:
    r = client.post("/auth/demo")
    if r.status_code == 503:  # first call: the template is being indexed (TestClient runs that before returning)
        r = client.post("/auth/demo")
    assert r.status_code == 200, r.text
    body = r.json()
    headers = {"Authorization": f"Bearer {body['access_token']}"}
    me = client.get("/auth/me", headers=headers).json()
    return {"headers": headers, "id": str(me["id"]), "email": me["email"], "session": body}


def sql(query: str, *params) -> None:
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        conn.execute(query, params)


def test_demo_is_off_by_default(client):
    assert client.get("/auth/demo").json() == {"enabled": False}
    assert client.post("/auth/demo").status_code == 404


def test_first_request_prepares_the_template_then_guests_get_the_samples(client, demo):
    assert client.get("/auth/demo").json() == {"enabled": True}
    guest = start_demo(client)
    assert guest["email"].endswith("@demo.invalid")
    assert guest["session"]["suggested_questions"]

    docs = client.get("/documents", headers=guest["headers"]).json()
    assert sorted(d["filename"] for d in docs) == sorted(SAMPLES)
    assert all(d["status"] == "ready" for d in docs)
    assert client.get(f"/documents/{docs[0]['id']}/file", headers=guest["headers"]).status_code == 200

    out = chat(client, guest["headers"], "What is the meal allowance?")
    top = out["sources"][0]
    assert (top["filename"], top["page"]) == ("handbook.pdf", 2)


def test_guests_are_isolated_from_each_other(client, demo):
    a, b = start_demo(client), start_demo(client)
    chat(client, a["headers"], "How many days of annual leave?")
    assert client.get("/conversations", headers=b["headers"]).json() == []

    a_docs = client.get("/documents", headers=a["headers"]).json()
    b_docs = client.get("/documents", headers=b["headers"]).json()
    assert not {d["id"] for d in a_docs} & {d["id"] for d in b_docs}

    for d in a_docs:  # deleting your copies doesn't touch anyone else's
        assert client.delete(f"/documents/{d['id']}", headers=a["headers"]).status_code == 204
    assert all(client.get(f"/documents/{d['id']}/file", headers=b["headers"]).status_code == 200 for d in b_docs)
    assert len(client.get("/documents", headers=start_demo(client)["headers"]).json()) == len(SAMPLES)


def test_nobody_can_sign_in_to_demo_accounts_with_a_password(client, demo):
    guest = start_demo(client)
    for email in (TEMPLATE_EMAIL, guest["email"]):
        r = client.post("/auth/login", data={"username": email, "password": "any-password-at-all"})
        assert r.status_code == 401
    assert client.post("/auth/register", json={"email": guest["email"], "password": "long-enough"}).status_code == 422


def test_guest_question_limit(client, demo, monkeypatch):
    monkeypatch.setattr(settings, "demo_max_questions", 1)
    guest = start_demo(client)
    chat(client, guest["headers"], "What is the total amount due?")
    r = client.post("/chat", headers=guest["headers"], json={"question": "And the invoice number?"})
    assert r.status_code == 429

    regular = new_user(client)  # regular accounts have no limit
    for _ in range(2):
        assert client.post("/chat", headers=regular, json={"question": "Anything?"}).status_code == 200


def test_guest_document_limit(client, demo, monkeypatch):
    monkeypatch.setattr(settings, "demo_max_documents", len(SAMPLES))
    guest = start_demo(client)
    r = client.post(
        "/documents", headers=guest["headers"], files={"file": ("x.pdf", make_pdf(["x"]), "application/pdf")}
    )
    assert r.status_code == 429

    regular = new_user(client)
    for _ in range(len(SAMPLES) + 1):
        upload(client, regular, make_pdf(["hello"]))


def test_new_guests_per_hour_limit(client, demo, monkeypatch):
    start_demo(client)
    monkeypatch.setattr(settings, "demo_max_new_per_hour", 1)
    assert client.post("/auth/demo").status_code == 429


def test_expired_guests_are_deleted_with_their_data(client, demo):
    guest = start_demo(client)
    chat(client, guest["headers"], "How many days of annual leave?")
    guest_files = Path(os.environ["UPLOAD_DIR"], guest["id"])
    assert any(guest_files.iterdir())

    sql("UPDATE users SET expires_at = now() - interval '1 minute' WHERE id = %s", guest["id"])
    start_demo(client)  # starting a demo cleans up expired guests

    assert client.get("/auth/me", headers=guest["headers"]).status_code == 401  # account gone
    assert client.get("/documents", headers=guest["headers"]).json() == []
    assert client.get("/conversations", headers=guest["headers"]).json() == []
    assert not any(guest_files.iterdir())
