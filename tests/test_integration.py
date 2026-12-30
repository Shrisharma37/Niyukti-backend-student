"""Integration tests for Niyukti backend, Resume Parser callback sync, and CORS."""
import copy
import io
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

import fitz  # PyMuPDF
import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PARSER_BACKEND_DIR = PROJECT_ROOT / "resume-parser" / "backend"


# ---------------------------------------------------------------------------
# Minimal in-memory MongoDB collection double (supports nested dot-paths)
# ---------------------------------------------------------------------------

def _get_nested(doc: Dict[str, Any], path: str) -> Any:
    cur: Any = doc
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return _MISSING
    return cur


def _set_nested(doc: Dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = doc
    for part in parts[:-1]:
        if part not in cur or not isinstance(cur[part], dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = copy.deepcopy(value)


_MISSING = object()


def _matches(doc: Dict[str, Any], query: Dict[str, Any]) -> bool:
    for key, cond in query.items():
        val = _get_nested(doc, key)
        if isinstance(cond, dict):
            if "$gt" in cond:
                if val is _MISSING or val is None or not (val > cond["$gt"]):
                    return False
            else:
                if val is _MISSING or val != cond:
                    return False
        else:
            if val is _MISSING or val != cond:
                return False
    return True


def _apply_projection(doc: Dict[str, Any], projection: Optional[Dict[str, int]]) -> Dict[str, Any]:
    out = copy.deepcopy(doc)
    if not projection:
        return out
    includes = [k for k, v in projection.items() if v == 1]
    excludes = [k for k, v in projection.items() if v == 0]
    if includes:
        res: Dict[str, Any] = {}
        if "_id" not in excludes and "_id" in out:
            res["_id"] = out["_id"]
        for k in includes:
            v = _get_nested(out, k)
            if v is not _MISSING:
                _set_nested(res, k, v)
        return res
    for k in excludes:
        out.pop(k, None)
    return out


class _UpdateResult:
    def __init__(self, matched_count: int, modified_count: int):
        self.matched_count = matched_count
        self.modified_count = modified_count


class FakeCollection:
    def __init__(self, docs: Optional[List[Dict[str, Any]]] = None):
        self.docs: List[Dict[str, Any]] = copy.deepcopy(docs or [])

    def find_one(self, query: Dict[str, Any], projection: Optional[Dict[str, int]] = None) -> Optional[Dict[str, Any]]:
        for doc in self.docs:
            if _matches(doc, query):
                return _apply_projection(doc, projection)
        return None

    def find(self, query: Dict[str, Any], projection: Optional[Dict[str, int]] = None) -> List[Dict[str, Any]]:
        return [_apply_projection(doc, projection) for doc in self.docs if _matches(doc, query)]

    def insert_one(self, doc: Dict[str, Any]) -> None:
        new_doc = copy.deepcopy(doc)
        new_doc.setdefault("_id", f"id_{len(self.docs) + 1}")
        self.docs.append(new_doc)

    def update_one(self, query: Dict[str, Any], update: Dict[str, Any]) -> _UpdateResult:
        for doc in self.docs:
            if _matches(doc, query):
                for path, value in (update.get("$set") or {}).items():
                    _set_nested(doc, path, value)
                return _UpdateResult(matched_count=1, modified_count=1)
        return _UpdateResult(matched_count=0, modified_count=0)


# ---------------------------------------------------------------------------
# Helpers & Fixtures
# ---------------------------------------------------------------------------

def _make_sample_pdf_bytes() -> bytes:
    """Build a valid in-memory PDF with profile, education, and skills (no AI needed)."""
    doc = fitz.open()
    page = doc.new_page()
    text = (
        "Priya Verma\n"
        "priya.verma@example.com | +91 9876543210 | Bhopal, India\n"
        "https://github.com/priyaverma\n"
        "https://linkedin.com/in/priyaverma\n\n"
        "EDUCATION\n"
        "B.Tech in Computer Science and Engineering\n"
        "LNCT University, Bhopal, MP\n"
        "2022 - 2026\n"
        "CGPA: 8.65 / 10\n"
        "Backlogs: 0\n"
        "Class XII: 91.2%\n"
        "Class X: 94.0%\n\n"
        "TECHNICAL SKILLS\n"
        "Languages: Python, SQL, JavaScript\n"
        "Frameworks: FastAPI, React\n"
        "Databases: MongoDB, PostgreSQL\n"
        "Tools: Docker, Git\n"
    )
    page.insert_text((72, 72), text)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


@pytest.fixture()
def env_setup(monkeypatch):
    monkeypatch.setenv("SESSION_SECRET_KEY", "test-session-secret-key-1234567890")
    monkeypatch.setenv("NIYUKTI_INTEGRATION_SECRET", "test-shared-integration-secret")
    monkeypatch.setenv("RESUME_PARSER_URL", "http://localhost:8001")
    monkeypatch.setenv("RESUME_UPLOAD_TOKEN_TTL_SECONDS", "600")
    monkeypatch.setenv("CORS_ORIGINS", "https://portal.niyukti.example,http://localhost:5173")
    monkeypatch.setenv("CORS_ALLOW_CREDENTIALS", "true")

    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    if "main" in sys.modules:
        del sys.modules["main"]
    if "security" in sys.modules:
        del sys.modules["security"]
    if "schemas" in sys.modules:
        del sys.modules["schemas"]

    import main as niyukti_main

    niyukti_main.tnp_login_collection = FakeCollection([
        {"username": "tnp_admin", "password": "tnp_password"},
    ])
    niyukti_main.login_collection = FakeCollection([
        {"enrollment": "EN001", "password": "pw1"},
        {"enrollment": "EN002", "password": "pw2"},
    ])
    niyukti_main.registration = FakeCollection()
    niyukti_main.ranking = FakeCollection([
        {"candidate_id": "EN001", "company": "Acme", "rank": 1, "score": 92},
    ])

    client = TestClient(niyukti_main.app)
    return niyukti_main, client


@pytest.fixture()
def parser_app_client(monkeypatch, env_setup):
    niyukti_main, niyukti_client = env_setup

    if str(PARSER_BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(PARSER_BACKEND_DIR))

    # Avoid colliding with root 'main' or 'app'
    for mod_name in list(sys.modules):
        if mod_name == "app" or mod_name.startswith("app."):
            del sys.modules[mod_name]

    monkeypatch.setenv("NIYUKTI_BACKEND_URL", "http://niyukti.internal")
    monkeypatch.setenv("NIYUKTI_INTEGRATION_SECRET", "test-shared-integration-secret")
    monkeypatch.setenv("CORS_ORIGINS", "https://portal.niyukti.example,http://localhost:8001")
    monkeypatch.setenv("CORS_ALLOW_CREDENTIALS", "true")

    from app import main as parser_main
    from app.api.routes import resumes as resumes_route
    from app.services.niyukti_client import NiyuktiIntegrationError

    # Route server-to-server calls directly into Niyukti TestClient
    def _fake_validate(upload_token: str):
        r = niyukti_client.post(
            "/student/resume/upload-session/validate",
            json={"upload_token": upload_token},
            headers={"X-Integration-Key": "test-shared-integration-secret"},
        )
        data = r.json()
        if r.status_code >= 400 or not data.get("valid"):
            raise NiyuktiIntegrationError(data.get("message", "Invalid token"), status_code=r.status_code)
        return data

    def _fake_forward(upload_token: str, parse_id: str, filename: Optional[str], resume_data: Dict[str, Any]):
        r = niyukti_client.post(
            "/student/resume/callback",
            json={
                "upload_token": upload_token,
                "parse_id": parse_id,
                "filename": filename,
                "resume": resume_data,
            },
            headers={"X-Integration-Key": "test-shared-integration-secret"},
        )
        data = r.json()
        if r.status_code >= 400:
            raise NiyuktiIntegrationError(data.get("message", "Callback failed"), status_code=r.status_code)
        return data

    monkeypatch.setattr(resumes_route, "validate_upload_token", _fake_validate)
    monkeypatch.setattr(resumes_route, "forward_parsed_resume", _fake_forward)

    parser_client = TestClient(parser_main.app)
    return niyukti_main, niyukti_client, parser_main, parser_client, resumes_route


def _register_student(client: TestClient, enrollment: str = "EN001", name: str = "Priya Verma", resume_data: Optional[str] = None):
    data = {
        "name": name,
        "enrollment": enrollment,
        "email": f"{enrollment.lower()}@example.com",
        "mobile": "9876543210",
        "branch": "CSE",
        "college": "LNCT",
        "current_cgpa": "8.65",
        "backlogs": "0",
        "passing_year": "2026",
        "semester": "8",
    }
    if resume_data is not None:
        data["resume_data"] = resume_data
    return client.post("/student/register", data=data)


def _login(client: TestClient, user_id: str, password: str):
    return client.post("/login", data={"user_id": user_id, "password": password})


# ---------------------------------------------------------------------------
# 1. Existing Niyukti Backend Functionality
# ---------------------------------------------------------------------------

def test_login_register_profile_dashboard_results_flow(env_setup):
    _, client = env_setup

    # TnP login
    r_tnp = _login(client, "tnp_admin", "tnp_password")
    assert r_tnp.status_code == 200
    assert r_tnp.json()["role"] == "tnp"
    assert r_tnp.json()["next_page"] == "tnp_dashboard"
    assert r_tnp.json()["access_token"]

    # Invalid login
    assert _login(client, "EN001", "wrong").status_code == 401

    # Unregistered student login -> registration
    r_stu = _login(client, "EN001", "pw1")
    assert r_stu.status_code == 200
    assert r_stu.json()["next_page"] == "registration"
    token = r_stu.json()["access_token"]

    # Register WITHOUT resume JSON (new required workflow)
    r_reg = _register_student(client, "EN001", "Priya Verma")
    assert r_reg.status_code == 200
    assert r_reg.json()["success"] is True

    # Duplicate registration rejected
    assert _register_student(client, "EN001", "Priya Verma").status_code == 409

    # Unknown enrollment rejected
    assert _register_student(client, "NOPE", "Ghost").status_code == 404

    # Registered student login -> portal
    r_stu2 = _login(client, "EN001", "pw1")
    assert r_stu2.json()["next_page"] == "portal"

    # Dashboard reports has_resume False initially
    r_dash = client.get("/student/dashboard?enrollment=EN001", headers={"Authorization": f"Bearer {token}"})
    assert r_dash.status_code == 200
    assert r_dash.json()["has_resume"] is False

    # Profile excludes sensitive fields
    r_prof = client.get("/student/profile?enrollment=EN001", headers={"Authorization": f"Bearer {token}"})
    assert r_prof.status_code == 200
    assert "resume" not in r_prof.json()
    assert "resume_upload_session" not in r_prof.json()

    # Profile update allows only PROFILE_FIELDS
    r_upd = client.put(
        "/student/profile",
        json={"enrollment": "EN001", "email": "new@example.com", "name": "Hacked Name"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r_upd.status_code == 200
    r_prof2 = client.get("/student/profile?enrollment=EN001", headers={"Authorization": f"Bearer {token}"})
    assert r_prof2.json()["email"] == "new@example.com"
    assert r_prof2.json()["name"] == "Priya Verma"

    # Reject unauthenticated & non-scalar NoSQL operator injection in profile update
    assert client.get("/student/profile?enrollment=EN001").status_code == 401
    assert client.get("/student/dashboard?enrollment=EN001").status_code == 401
    assert client.get("/student/results?enrollment=EN001").status_code == 401
    assert client.get("/student/resume?enrollment=EN001").status_code == 401
    assert client.put("/student/profile", json={"enrollment": "EN001", "email": "x@y.com"}).status_code == 401
    assert client.put(
        "/student/profile",
        json={"email": {"$ne": ""}},
        headers={"Authorization": f"Bearer {token}"},
    ).status_code == 400

    # Results endpoint works with auth
    r_res = client.get("/student/results?enrollment=EN001", headers={"Authorization": f"Bearer {token}"})
    assert r_res.status_code == 200
    assert r_res.json()["total_results"] == 1

    # Logout works
    assert client.post("/logout").status_code == 200


def test_register_validates_resume_data_when_supplied(env_setup):
    _, client = env_setup
    assert _register_student(client, "EN001", "Priya", resume_data="not-json").status_code == 400
    assert _register_student(client, "EN001", "Priya", resume_data='["a","b"]').status_code == 400
    assert _register_student(
        client,
        "EN001",
        "Priya",
        resume_data=json.dumps({"education": {"degree": {"cgpa": "not-a-number"}}}),
    ).status_code == 422

    valid_resume = json.dumps({"technical_skills": {"skills": ["Python", "FastAPI"]}})
    r = _register_student(client, "EN001", "Priya", resume_data=valid_resume)
    assert r.status_code == 200
    tok = _login(client, "EN001", "pw1").json()["access_token"]
    assert client.get(
        "/student/resume?enrollment=EN001",
        headers={"Authorization": f"Bearer {tok}"},
    ).json()["resume"]["technical_skills"]["skills"] == ["Python", "FastAPI"]


# ---------------------------------------------------------------------------
# 2. Full End-to-End Integration: Parser -> Niyukti Callback -> Student Resume
# ---------------------------------------------------------------------------

def test_end_to_end_resume_parser_integration_and_security(parser_app_client):
    niyukti_main, niyukti_client, _, parser_client, _ = parser_app_client

    # Register two students without resumes
    assert _register_student(niyukti_client, "EN001", "Priya Verma").status_code == 200
    assert _register_student(niyukti_client, "EN002", "Rohan Singh").status_code == 200

    tok1 = _login(niyukti_client, "EN001", "pw1").json()["access_token"]
    tok2 = _login(niyukti_client, "EN002", "pw2").json()["access_token"]
    tnp_tok = _login(niyukti_client, "tnp_admin", "tnp_password").json()["access_token"]

    # Unauthenticated & TnP cannot start a student resume upload session
    assert niyukti_client.post("/student/resume/upload-session").status_code == 401
    assert niyukti_client.post(
        "/student/resume/upload-session", headers={"Authorization": f"Bearer {tnp_tok}"}
    ).status_code == 403

    # Student 1 starts upload session
    r_sess = niyukti_client.post(
        "/student/resume/upload-session", headers={"Authorization": f"Bearer {tok1}"}
    )
    assert r_sess.status_code == 201
    sess = r_sess.json()
    upload_token = sess["token"]
    assert parse_qs(urlparse(sess["redirect_url"]).query)["token"][0] == upload_token

    # Raw token must NOT be stored in MongoDB (only SHA-256 hash)
    doc = niyukti_main.registration.find_one({"enrollment": "EN001"})
    assert upload_token not in json.dumps(doc)
    assert doc["resume_upload_session"]["used"] is False

    # Parsing failure (invalid file type) does NOT consume upload token
    r_bad = parser_client.post(
        "/api/resumes/parse",
        files={"file": ("bad.txt", io.BytesIO(b"hello"), "text/plain")},
        data={"upload_token": upload_token},
    )
    assert r_bad.status_code == 400
    assert niyukti_main.registration.find_one({"enrollment": "EN001"})["resume_upload_session"]["used"] is False

    # Standalone parse (no token) works identically without syncing to Niyukti
    pdf_bytes = _make_sample_pdf_bytes()
    r_standalone = parser_client.post(
        "/api/resumes/parse",
        files={"file": ("priya.pdf", io.BytesIO(pdf_bytes), "application/pdf")},
    )
    assert r_standalone.status_code == 200
    assert r_standalone.json()["niyukti_sync"] is None

    # Integrated parse (with token) extracts JSON and forwards securely to Niyukti
    r_int = parser_client.post(
        "/api/resumes/parse",
        files={"file": ("priya.pdf", io.BytesIO(pdf_bytes), "application/pdf")},
        data={"upload_token": upload_token},
    )
    assert r_int.status_code == 200
    parsed = r_int.json()
    assert parsed["niyukti_sync"]["forwarded"] is True
    assert parsed["niyukti_sync"]["duplicate"] is False

    # Verify stored on EN001 and NOT on EN002; registration fields preserved
    r_res1 = niyukti_client.get("/student/resume?enrollment=EN001", headers={"Authorization": f"Bearer {tok1}"})
    assert r_res1.status_code == 200
    resume1 = r_res1.json()["resume"]
    assert resume1["profile"]["contact"]["email"] == "priya.verma@example.com"
    assert "Python" in resume1["technical_skills"]["skills"]
    assert r_res1.json()["resume_parse_id"] == parsed["parse_id"]

    # EN002 remains untouched and cannot read EN001's resume/profile/results/dashboard
    assert niyukti_client.get(
        "/student/resume?enrollment=EN002", headers={"Authorization": f"Bearer {tok2}"}
    ).json()["resume"] is None
    assert niyukti_client.get(
        "/student/resume?enrollment=EN001", headers={"Authorization": f"Bearer {tok2}"}
    ).status_code == 403
    assert niyukti_client.get(
        "/student/profile?enrollment=EN001", headers={"Authorization": f"Bearer {tok2}"}
    ).status_code == 403
    assert niyukti_client.get(
        "/student/dashboard?enrollment=EN001", headers={"Authorization": f"Bearer {tok2}"}
    ).status_code == 403
    assert niyukti_client.get(
        "/student/results?enrollment=EN001", headers={"Authorization": f"Bearer {tok2}"}
    ).status_code == 403

    # Original registration fields intact & upload session hash hidden from /student/profile
    prof1 = niyukti_client.get("/student/profile?enrollment=EN001", headers={"Authorization": f"Bearer {tok1}"}).json()
    assert prof1["name"] == "Priya Verma"
    assert prof1["branch"] == "CSE"
    assert prof1["college"] == "LNCT"
    assert "resume_upload_session" not in prof1

    # Dashboard now reports has_resume True
    assert niyukti_client.get(
        "/student/dashboard?enrollment=EN001", headers={"Authorization": f"Bearer {tok1}"}
    ).json()["has_resume"] is True

    # Re-uploading with already-used token is rejected BEFORE parsing (409)
    r_reuse = parser_client.post(
        "/api/resumes/parse",
        files={"file": ("priya.pdf", io.BytesIO(pdf_bytes), "application/pdf")},
        data={"upload_token": upload_token},
    )
    assert r_reuse.status_code == 409

    # Exact duplicate callback with same parse_id is idempotent (200, duplicate=True)
    r_dup = niyukti_client.post(
        "/student/resume/callback",
        json={
            "upload_token": upload_token,
            "parse_id": parsed["parse_id"],
            "filename": "priya.pdf",
            "resume": parsed["data"],
        },
        headers={"X-Integration-Key": "test-shared-integration-secret"},
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["duplicate"] is True

    # Replay callback with different parse_id is rejected (409)
    r_replay = niyukti_client.post(
        "/student/resume/callback",
        json={
            "upload_token": upload_token,
            "parse_id": "different-parse-id",
            "filename": "evil.pdf",
            "resume": parsed["data"],
        },
        headers={"X-Integration-Key": "test-shared-integration-secret"},
    )
    assert r_replay.status_code == 409


def test_callback_security_and_non_destructive_merge(env_setup):
    niyukti_main, client = env_setup
    _register_student(client, "EN001", "Priya Verma")
    _register_student(client, "EN002", "Rohan Singh")
    tok1 = _login(client, "EN001", "pw1").json()["access_token"]
    tok2 = _login(client, "EN002", "pw2").json()["access_token"]

    # Create upload session for EN001
    upload_token = client.post(
        "/student/resume/upload-session", headers={"Authorization": f"Bearer {tok1}"}
    ).json()["token"]

    # Missing/wrong X-Integration-Key rejected
    assert client.post(
        "/student/resume/callback",
        json={"upload_token": upload_token, "parse_id": "p1", "resume": {}},
    ).status_code == 401
    assert client.post(
        "/student/resume/callback",
        json={"upload_token": upload_token, "parse_id": "p1", "resume": {}},
        headers={"X-Integration-Key": "wrong-secret"},
    ).status_code == 401

    # Caller-supplied enrollment in callback payload is forbidden (422)
    assert client.post(
        "/student/resume/callback",
        json={"upload_token": upload_token, "parse_id": "p1", "enrollment": "EN002", "resume": {}},
        headers={"X-Integration-Key": "test-shared-integration-secret"},
    ).status_code == 422

    # Invalid token rejected
    assert client.post(
        "/student/resume/callback",
        json={"upload_token": "invalid_token_1234567890", "parse_id": "p1", "resume": {}},
        headers={"X-Integration-Key": "test-shared-integration-secret"},
    ).status_code == 401

    # Expired token rejected
    expired_time = (datetime.now(timezone.utc) - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")
    niyukti_main.registration.update_one(
        {"enrollment": "EN001"},
        {"$set": {"resume_upload_session.expires_at": expired_time}},
    )
    assert client.post(
        "/student/resume/callback",
        json={"upload_token": upload_token, "parse_id": "p1", "resume": {}},
        headers={"X-Integration-Key": "test-shared-integration-secret"},
    ).status_code == 401

    # Direct POST /student/resume requires auth or upload_token
    assert client.post("/student/resume", json={"enrollment": "EN001", "resume": {}}).status_code == 401

    # Cross-student direct update forbidden
    assert client.post(
        "/student/resume",
        json={"enrollment": "EN001", "resume": {}},
        headers={"Authorization": f"Bearer {tok2}"},
    ).status_code == 403

    # First authenticated update sets initial fields
    r1 = client.post(
        "/student/resume",
        json={
            "resume": {
                "profile": {
                    "full_name": "Priya Verma",
                    "contact": {"email": "priya@example.com", "phone": "9876543210"},
                    "links": {"github": "https://github.com/priya"},
                },
                "education": {"degree": {"cgpa": 8.5, "backlogs": 2}},
                "technical_skills": {"skills": ["Python", "FastAPI"]},
                "certifications": {"skills": ["AWS"]},
            }
        },
        headers={"Authorization": f"Bearer {tok1}"},
    )
    assert r1.status_code == 200

    # Second update has null/blank/empty values PLUS new portfolio & backlogs=0
    r2 = client.post(
        "/student/resume",
        json={
            "resume": {
                "profile": {
                    "full_name": "",
                    "contact": {"email": None, "phone": "  "},
                    "links": {"github": None, "portfolio": "https://priya.dev"},
                },
                "education": {"degree": {"cgpa": None, "backlogs": 0}},
                "technical_skills": {"skills": ["Python", "React"]},
                "certifications": {"skills": []},
            }
        },
        headers={"Authorization": f"Bearer {tok1}"},
    )
    assert r2.status_code == 200

    merged = client.get(
        "/student/resume?enrollment=EN001", headers={"Authorization": f"Bearer {tok1}"}
    ).json()["resume"]
    assert merged["profile"]["full_name"] == "Priya Verma"
    assert merged["profile"]["contact"]["email"] == "priya@example.com"
    assert merged["profile"]["contact"]["phone"] == "9876543210"
    assert merged["profile"]["links"]["github"] == "https://github.com/priya"
    assert merged["profile"]["links"]["portfolio"] == "https://priya.dev"
    assert merged["education"]["degree"]["cgpa"] == 8.5
    assert merged["education"]["degree"]["backlogs"] == 0  # falsy 0 MUST update
    assert merged["technical_skills"]["skills"] == ["Python", "React"]
    assert merged["certifications"]["skills"] == ["AWS"]  # empty list preserved


def test_parser_save_endpoint_forwards_retry_to_niyukti(parser_app_client):
    _, niyukti_client, _, parser_client, _ = parser_app_client
    _register_student(niyukti_client, "EN001", "Priya Verma")
    tok1 = _login(niyukti_client, "EN001", "pw1").json()["access_token"]
    upload_token = niyukti_client.post(
        "/student/resume/upload-session", headers={"Authorization": f"Bearer {tok1}"}
    ).json()["token"]

    r = parser_client.post(
        "/api/resumes/save",
        json={
            "parse_id": "retry-parse-123",
            "filename": "priya.pdf",
            "upload_token": upload_token,
            "data": {"technical_skills": {"skills": ["Docker", "Kubernetes"]}},
        },
    )
    assert r.status_code == 200
    assert r.json()["niyukti_sync"]["forwarded"] is True
    assert niyukti_client.get(
        "/student/resume?enrollment=EN001", headers={"Authorization": f"Bearer {tok1}"}
    ).json()["resume"]["technical_skills"]["skills"] == [
        "Docker", "Kubernetes"
    ]


def test_security_hardening_passwords_tampering_and_fail_closed(env_setup, parser_app_client, monkeypatch):
    from pymongo.errors import PyMongoError
    import security

    niyukti_main, client = env_setup
    _, _, _, parser_client, _ = parser_app_client

    # 1. PBKDF2 hashed password login works & wrong password rejected
    hashed = security.hash_password("strong_secret_pw")
    assert hashed.startswith("pbkdf2_sha256$")
    assert hashed != "strong_secret_pw"
    niyukti_main.login_collection.insert_one({"enrollment": "EN003", "password": hashed})
    assert _login(client, "EN003", "wrong_pw").status_code == 401
    r_ok = _login(client, "EN003", "strong_secret_pw")
    assert r_ok.status_code == 200
    tok3 = r_ok.json()["access_token"]

    # 2. Tampered / malformed / expired session tokens rejected
    assert client.get("/student/profile?enrollment=EN003", headers={"Authorization": f"Bearer {tok3}x"}).status_code == 401
    assert client.get("/student/profile?enrollment=EN003", headers={"Authorization": "Bearer not.a.valid.token"}).status_code == 401
    expired_session = security.create_session_token("EN003", "student", ttl_seconds=-10)
    assert client.get("/student/profile?enrollment=EN003", headers={"Authorization": f"Bearer {expired_session}"}).status_code == 401

    # 3. Fail-closed when NIYUKTI_INTEGRATION_SECRET is unset (503)
    monkeypatch.delenv("NIYUKTI_INTEGRATION_SECRET", raising=False)
    r_no_sec = client.post("/student/resume/callback", json={"upload_token": "x" * 24, "parse_id": "p1", "resume": {}})
    assert r_no_sec.status_code == 503

    # 4. Empty & corrupted PDF uploads return 400 (no crashes)
    assert parser_client.post(
        "/api/resumes/parse",
        files={"file": ("empty.pdf", io.BytesIO(b""), "application/pdf")},
    ).status_code == 400
    assert parser_client.post(
        "/api/resumes/parse",
        files={"file": ("fake.pdf", io.BytesIO(b"not a real pdf"), "application/pdf")},
    ).status_code == 400

    # 5. PyMongoError returns clean 503 without leaking secrets
    class _BrokenCol:
        def find_one(self, *args, **kwargs):
            raise PyMongoError("mongodb+srv://user:supersecret@cluster.example")

    niyukti_main.registration = _BrokenCol()
    r_db_err = client.get("/student/profile?enrollment=EN003", headers={"Authorization": f"Bearer {tok3}"})
    assert r_db_err.status_code == 503
    assert "supersecret" not in r_db_err.text


# ---------------------------------------------------------------------------
# 3. CORS Configuration & Preflight OPTIONS Verification
# ---------------------------------------------------------------------------

def test_cors_niyukti_and_parser_preflight(parser_app_client):
    _, niyukti_client, _, parser_client, _ = parser_app_client

    # Niyukti trusted origin preflight
    r_ok = niyukti_client.options(
        "/student/resume/upload-session",
        headers={
            "Origin": "https://portal.niyukti.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Authorization,Content-Type",
        },
    )
    assert r_ok.status_code == 200
    assert r_ok.headers.get("access-control-allow-origin") == "https://portal.niyukti.example"
    assert r_ok.headers.get("access-control-allow-credentials") == "true"

    # Niyukti untrusted origin rejected (no allow-origin header)
    r_bad = niyukti_client.options(
        "/student/resume/upload-session",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert "access-control-allow-origin" not in r_bad.headers

    # Resume Parser trusted origin preflight
    rp_ok = parser_client.options(
        "/api/resumes/parse",
        headers={
            "Origin": "https://portal.niyukti.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type",
        },
    )
    assert rp_ok.status_code == 200
    assert rp_ok.headers.get("access-control-allow-origin") == "https://portal.niyukti.example"
    assert rp_ok.headers.get("access-control-allow-credentials") == "true"

    # Resume Parser untrusted origin rejected
    rp_bad = parser_client.options(
        "/api/resumes/parse",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert "access-control-allow-origin" not in rp_bad.headers


def test_wildcard_cors_never_enables_credentials():
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    if str(PARSER_BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(PARSER_BACKEND_DIR))

    from security import resolve_cors_config
    origins, creds = resolve_cors_config("*", requested_credentials=True)
    assert origins == ["*"]
    assert creds is False

    from app.core.config import Settings
    s = Settings(CORS_ORIGINS="*", CORS_ALLOW_CREDENTIALS=True)
    p_origins, p_creds = s.get_cors_settings()
    assert p_origins == ["*"]
    assert p_creds is False
