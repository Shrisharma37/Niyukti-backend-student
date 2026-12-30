import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from dotenv import load_dotenv
from fastapi import Body, FastAPI, Form, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from schemas import (
    ResumeCallbackRequest,
    ResumeUpdateRequest,
    ResumeUploadTokenValidateRequest,
    TargetResumeSchema,
    merge_resume_data,
)
from security import (
    check_integration_secret,
    create_session_token,
    extract_bearer_token,
    generate_upload_token,
    get_upload_token_ttl_seconds,
    hash_upload_token,
    resolve_cors_config,
    verify_password,
    verify_session_token,
)

load_dotenv()

app = FastAPI(title="Niyukti Backend API")

# ---------------- CORS configuration ----------------
_allow_origins, _allow_credentials = resolve_cors_config(
    raw_origins=os.getenv("CORS_ORIGINS"),
    requested_credentials=os.getenv("CORS_ALLOW_CREDENTIALS", "true").lower() == "true",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allow_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Integration-Key", "Accept", "Origin"],
)

# ---------------- Niyukti cluster (niyukticluster) ----------------
_student_mongodb_uri = (os.getenv("STUDENT_MONGODB_URI") or "").strip()
niyukti_client = MongoClient(_student_mongodb_uri) if _student_mongodb_uri else None

# Student login credentials
student_db = niyukti_client[os.getenv("STUDENT_DB_NAME", "niyukti_db")] if niyukti_client else None
login_collection = student_db["login"] if student_db is not None else None

# Registration details (with parsed resume) + ranking results
resume_db = niyukti_client[os.getenv("RESUME_DB_NAME", "resume_parser_db")] if niyukti_client else None
registration = resume_db["student_registrations"] if resume_db is not None else None
ranking = resume_db["ranking"] if resume_db is not None else None

# ---------------- TnP portal database ----------------
_tnp_mongodb_uri = (os.getenv("TNP_MONGODB_URI") or "").strip()
tnp_client = MongoClient(_tnp_mongodb_uri) if _tnp_mongodb_uri else None
tnp_db = tnp_client[os.getenv("TNP_DB_NAME", "tnp_db")] if tnp_client else None
tnp_login_collection = tnp_db["login"] if tnp_db is not None else None  # expects fields: username, password

# Only these fields can be edited from the profile section of the dashboard.
PROFILE_FIELDS = ["email", "mobile", "current_cgpa", "backlogs", "semester"]


@app.exception_handler(PyMongoError)
async def pymongo_exception_handler(_request, _exc: PyMongoError):
    """Return a clean 503 without leaking MongoDB connection strings or stack traces."""
    return JSONResponse(
        status_code=503,
        content={"success": False, "message": "Database service temporarily unavailable"},
    )


# ---------------- Internal helpers ----------------

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _parse_utc(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _get_authenticated_user(authorization: Optional[str]) -> Optional[Dict[str, Any]]:
    raw_token = extract_bearer_token(authorization)
    if not raw_token:
        return None
    return verify_session_token(raw_token)


def _require_student_access(
    enrollment: str,
    authorization: Optional[str],
    allow_tnp: bool = True,
) -> Optional[JSONResponse]:
    """Require a valid Bearer session token and prevent cross-student access."""
    user = _get_authenticated_user(authorization)
    if not user:
        return JSONResponse(
            status_code=401,
            content={"success": False, "message": "Authentication required"},
        )
    role = user.get("role")
    if role == "student":
        if user.get("sub") != enrollment:
            return JSONResponse(
                status_code=403,
                content={"success": False, "message": "Access denied for another student's record"},
            )
        return None
    if role == "tnp" and allow_tnp:
        return None
    return JSONResponse(
        status_code=403,
        content={"success": False, "message": "Insufficient permissions"},
    )


def _require_integration_key(x_integration_key: Optional[str]) -> Optional[JSONResponse]:
    err = check_integration_secret(x_integration_key)
    if err is None:
        return None
    status_code, message = err
    return JSONResponse(status_code=status_code, content={"success": False, "valid": False, "message": message})


def _build_parser_redirect_url(base_url: str, token: str) -> str:
    parsed = urlparse(base_url.strip())
    query_params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query_params["token"] = token
    return urlunparse(parsed._replace(query=urlencode(query_params)))


def _require_db_ready(*collections: Any) -> Optional[JSONResponse]:
    if any(col is None for col in collections):
        return JSONResponse(
            status_code=503,
            content={"success": False, "message": "Database connection is not configured on the server"},
        )
    return None


def _apply_resume_via_upload_token(
    upload_token: str,
    parse_id: Optional[str],
    filename: Optional[str],
    incoming_resume: Dict[str, Any],
    claimed_enrollment: Optional[str] = None,
) -> JSONResponse:
    """Validate and atomically consume a single-use upload token, merging parsed resume data."""
    db_err = _require_db_ready(registration)
    if db_err:
        return db_err

    token_hash = hash_upload_token(upload_token)
    student = registration.find_one({"resume_upload_session.token_hash": token_hash})
    if not student:
        return JSONResponse(
            status_code=401,
            content={"success": False, "message": "Invalid integration token"},
        )

    owner_enrollment = student.get("enrollment")
    if claimed_enrollment and claimed_enrollment != owner_enrollment:
        return JSONResponse(
            status_code=403,
            content={"success": False, "message": "Token does not belong to the specified enrollment"},
        )

    session = student.get("resume_upload_session") or {}
    now_dt = _utc_now()
    now_iso = _format_utc(now_dt)
    expires_at_dt = _parse_utc(session.get("expires_at"))

    if session.get("used"):
        if parse_id and session.get("parse_id") == parse_id:
            return JSONResponse(
                status_code=200,
                content={
                    "success": True,
                    "duplicate": True,
                    "parse_id": parse_id,
                    "message": "Resume submission already processed",
                },
            )
        return JSONResponse(
            status_code=409,
            content={"success": False, "message": "Integration token has already been used"},
        )

    if not expires_at_dt or now_dt >= expires_at_dt:
        return JSONResponse(
            status_code=401,
            content={"success": False, "message": "Integration token has expired"},
        )

    merged_resume = merge_resume_data(student.get("resume"), incoming_resume)
    set_fields: Dict[str, Any] = {
        "resume": merged_resume,
        "resume_updated_at": now_iso,
        "resume_upload_session.used": True,
        "resume_upload_session.used_at": now_iso,
        "resume_upload_session.parse_id": parse_id,
    }
    if parse_id:
        set_fields["resume_parse_id"] = parse_id
    if filename and filename.strip():
        set_fields["resume_filename"] = filename.strip()

    update_filter = {
        "enrollment": owner_enrollment,
        "resume_upload_session.token_hash": token_hash,
        "resume_upload_session.used": False,
        "resume_upload_session.expires_at": {"$gt": now_iso},
    }
    result = registration.update_one(update_filter, {"$set": set_fields})

    if result.modified_count == 0:
        # Handle concurrent duplicate callback or expiration race condition
        latest = registration.find_one({"enrollment": owner_enrollment}, {"resume_upload_session": 1})
        latest_session = (latest or {}).get("resume_upload_session") or {}
        if latest_session.get("token_hash") == token_hash and latest_session.get("used"):
            if parse_id and latest_session.get("parse_id") == parse_id:
                return JSONResponse(
                    status_code=200,
                    content={
                        "success": True,
                        "duplicate": True,
                        "parse_id": parse_id,
                        "message": "Resume submission already processed",
                    },
                )
            return JSONResponse(
                status_code=409,
                content={"success": False, "message": "Integration token has already been used"},
            )
        return JSONResponse(
            status_code=401,
            content={"success": False, "message": "Integration token is invalid or expired"},
        )

    return JSONResponse(
        status_code=200,
        content={
            "success": True,
            "duplicate": False,
            "parse_id": parse_id,
            "resume_updated_at": now_iso,
            "message": "Resume saved successfully",
        },
    )


@app.get("/")
def home():
    if os.path.exists("frontend/index.html"):
        return FileResponse("frontend/index.html")
    return {"service": "Niyukti Backend API", "status": "running"}


@app.get("/health")
def health_check():
    return {"status": "healthy"}


@app.post("/login")
def login(user_id: str = Form(...), password: str = Form(...)):
    """One login form for both portals. Checks TnP staff credentials first,
    then student credentials, and tells the frontend which dashboard to
    send the user to based on where the match was found."""
    db_err = _require_db_ready(tnp_login_collection, login_collection, registration)
    if db_err:
        return db_err

    tnp_user = tnp_login_collection.find_one({"username": user_id})
    if tnp_user and verify_password(password, tnp_user.get("password")):
        token = create_session_token(user_id=user_id, role="tnp")
        return {
            "success": True,
            "message": "Login Successful",
            "user_id": user_id,
            "role": "tnp",
            "next_page": "tnp_dashboard",
            "access_token": token,
            "token_type": "bearer",
        }

    student = login_collection.find_one({"enrollment": user_id})
    if student and verify_password(password, student.get("password")):
        token = create_session_token(user_id=user_id, role="student")
        registered_student = registration.find_one({"enrollment": user_id})
        if registered_student:
            return {
                "success": True,
                "message": "Login Successful",
                "enrollment": user_id,
                "name": registered_student.get("name", "Student"),
                "role": "student",
                "next_page": "portal",
                "access_token": token,
                "token_type": "bearer",
            }
        return {
            "success": True,
            "message": "Please complete your registration",
            "enrollment": user_id,
            "role": "student",
            "next_page": "registration",
            "access_token": token,
            "token_type": "bearer",
        }

    return JSONResponse(
        status_code=401,
        content={"success": False, "message": "Invalid Username or Password"},
    )


@app.post("/student/register")
async def student_register(
    name: str = Form(...),
    enrollment: str = Form(...),
    email: str = Form(...),
    mobile: str = Form(...),
    branch: str = Form(...),
    college: str = Form(...),
    current_cgpa: str = Form(...),
    backlogs: str = Form(...),
    passing_year: str = Form(...),
    semester: str = Form(...),
    resume_data: Optional[str] = Form(None),  # Optional: may be uploaded later via Resume Parser redirect
):
    db_err = _require_db_ready(login_collection, registration)
    if db_err:
        return db_err

    student = login_collection.find_one({"enrollment": enrollment})
    if not student:
        return JSONResponse(status_code=404, content={"message": "Invalid enrollment"})

    if registration.find_one({"enrollment": enrollment}):
        return JSONResponse(status_code=409, content={"message": "Already registered"})

    parsed_resume: Optional[Dict[str, Any]] = None
    if resume_data is not None and resume_data.strip() != "":
        try:
            raw_resume = json.loads(resume_data)
        except json.JSONDecodeError:
            return JSONResponse(status_code=400, content={"message": "Invalid resume data format"})
        if not isinstance(raw_resume, dict):
            return JSONResponse(status_code=400, content={"message": "Resume data must be a JSON object"})
        try:
            validated = TargetResumeSchema.model_validate(raw_resume)
        except ValidationError as exc:
            return JSONResponse(
                status_code=422,
                content={"message": "Resume data failed schema validation", "errors": exc.errors()},
            )
        parsed_resume = validated.model_dump(mode="json")

    student_data: Dict[str, Any] = {
        "name": name,
        "enrollment": enrollment,
        "email": email,
        "mobile": mobile,
        "branch": branch,
        "college": college,
        "current_cgpa": current_cgpa,
        "backlogs": backlogs,
        "passing_year": passing_year,
        "semester": semester,
        "resume": parsed_resume,
    }
    if parsed_resume is not None:
        student_data["resume_updated_at"] = _format_utc(_utc_now())

    registration.insert_one(student_data)
    return {"success": True, "message": "Registration Successful"}


@app.get("/student/dashboard")
def dashboard(
    enrollment: str,
    authorization: Optional[str] = Header(default=None),
):
    auth_err = _require_student_access(enrollment, authorization, allow_tnp=True)
    if auth_err:
        return auth_err
    db_err = _require_db_ready(registration)
    if db_err:
        return db_err

    student = registration.find_one({"enrollment": enrollment})
    if not student:
        return JSONResponse(status_code=404, content={"message": "Student not found"})
    return {
        "message": "Welcome to Niyukti Student Portal",
        "name": student.get("name", "Student"),
        "enrollment": enrollment,
        "has_resume": bool(student.get("resume")),
        "resume_updated_at": student.get("resume_updated_at"),
    }


# ---------- Section 1: Profile ----------

@app.get("/student/profile")
def get_profile(
    enrollment: str,
    authorization: Optional[str] = Header(default=None),
):
    auth_err = _require_student_access(enrollment, authorization, allow_tnp=True)
    if auth_err:
        return auth_err
    db_err = _require_db_ready(registration)
    if db_err:
        return db_err

    student = registration.find_one(
        {"enrollment": enrollment},
        {"_id": 0, "password": 0, "resume": 0, "resume_upload_session": 0},
    )
    if not student:
        return JSONResponse(status_code=404, content={"message": "Student not found"})
    return student


@app.put("/student/profile")
async def update_profile(
    payload: dict = Body(...),
    authorization: Optional[str] = Header(default=None),
):
    user = _get_authenticated_user(authorization)
    if not user:
        return JSONResponse(status_code=401, content={"success": False, "message": "Authentication required"})
    if user.get("role") != "student":
        return JSONResponse(status_code=403, content={"success": False, "message": "Only student accounts can update profile"})

    enrollment = user["sub"]
    claimed_enrollment = payload.get("enrollment")
    if claimed_enrollment and claimed_enrollment != enrollment:
        return JSONResponse(
            status_code=403,
            content={"success": False, "message": "Access denied for another student's record"},
        )

    db_err = _require_db_ready(registration)
    if db_err:
        return db_err

    updates: Dict[str, Any] = {}
    for k, v in payload.items():
        if k in PROFILE_FIELDS:
            if isinstance(v, (dict, list)):
                return JSONResponse(
                    status_code=400,
                    content={"success": False, "message": f"Invalid value type for field '{k}'"},
                )
            updates[k] = v

    if not updates:
        return JSONResponse(status_code=400, content={"message": "No valid profile fields to update"})

    result = registration.update_one({"enrollment": enrollment}, {"$set": updates})
    if result.matched_count == 0:
        return JSONResponse(status_code=404, content={"message": "Student not found"})

    return {"success": True, "message": "Profile updated successfully"}


# ---------- Section 2: Results ----------

@app.get("/student/results")
def results(
    enrollment: str,
    authorization: Optional[str] = Header(default=None),
):
    auth_err = _require_student_access(enrollment, authorization, allow_tnp=True)
    if auth_err:
        return auth_err
    db_err = _require_db_ready(ranking)
    if db_err:
        return db_err

    records = ranking.find({"candidate_id": enrollment}, {"_id": 0, "candidate_id": 0})
    result_list = list(records)
    return {"enrollment": enrollment, "total_results": len(result_list), "results": result_list}


# ---------- Section 3: Resume & Resume Parser Integration ----------

@app.get("/student/resume")
def get_resume(
    enrollment: str,
    authorization: Optional[str] = Header(default=None),
):
    auth_err = _require_student_access(enrollment, authorization, allow_tnp=True)
    if auth_err:
        return auth_err
    db_err = _require_db_ready(registration)
    if db_err:
        return db_err

    student = registration.find_one(
        {"enrollment": enrollment},
        {"_id": 0, "resume": 1, "resume_updated_at": 1, "resume_filename": 1, "resume_parse_id": 1},
    )
    if not student:
        return JSONResponse(status_code=404, content={"message": "Student not found"})
    return {
        "enrollment": enrollment,
        "resume": student.get("resume"),
        "resume_updated_at": student.get("resume_updated_at"),
        "resume_filename": student.get("resume_filename"),
        "resume_parse_id": student.get("resume_parse_id"),
    }


@app.post("/student/resume/upload-session", status_code=201)
def create_resume_upload_session(
    authorization: Optional[str] = Header(default=None),
):
    """Issue a short-lived, single-use integration token for redirecting an
    authenticated registered student to the Resume Parser service."""
    user = _get_authenticated_user(authorization)
    if not user:
        return JSONResponse(
            status_code=401,
            content={"success": False, "message": "Authentication required"},
        )
    if user.get("role") != "student":
        return JSONResponse(
            status_code=403,
            content={"success": False, "message": "Only student accounts can start a resume upload session"},
        )

    db_err = _require_db_ready(registration)
    if db_err:
        return db_err

    enrollment = user["sub"]
    student = registration.find_one({"enrollment": enrollment}, {"_id": 1})
    if not student:
        return JSONResponse(
            status_code=404,
            content={"success": False, "message": "Student registration not found"},
        )

    parser_base_url = (os.getenv("RESUME_PARSER_URL") or "").strip()
    if not parser_base_url:
        return JSONResponse(
            status_code=503,
            content={"success": False, "message": "RESUME_PARSER_URL is not configured on the server"},
        )

    raw_token = generate_upload_token()
    token_hash = hash_upload_token(raw_token)
    ttl_seconds = get_upload_token_ttl_seconds()
    now_dt = _utc_now()
    expires_at_dt = now_dt + timedelta(seconds=ttl_seconds)

    session_doc = {
        "token_hash": token_hash,
        "created_at": _format_utc(now_dt),
        "expires_at": _format_utc(expires_at_dt),
        "used": False,
        "used_at": None,
        "parse_id": None,
    }
    registration.update_one(
        {"enrollment": enrollment},
        {"$set": {"resume_upload_session": session_doc}},
    )

    redirect_url = _build_parser_redirect_url(parser_base_url, raw_token)
    return {
        "success": True,
        "token": raw_token,
        "expires_at": session_doc["expires_at"],
        "expires_in_seconds": ttl_seconds,
        "redirect_url": redirect_url,
    }


@app.post("/student/resume/upload-session/validate")
def validate_resume_upload_session(
    payload: ResumeUploadTokenValidateRequest,
    x_integration_key: Optional[str] = Header(default=None),
):
    """Lightweight pre-flight check used by the Resume Parser before invoking AI parsing.
    Exposes no student PII and does not consume the token."""
    key_err = _require_integration_key(x_integration_key)
    if key_err:
        return key_err

    db_err = _require_db_ready(registration)
    if db_err:
        return db_err

    token_hash = hash_upload_token(payload.upload_token)
    student = registration.find_one(
        {"resume_upload_session.token_hash": token_hash},
        {"_id": 0, "resume_upload_session": 1},
    )
    if not student:
        return JSONResponse(
            status_code=401,
            content={"valid": False, "message": "Invalid integration token"},
        )

    session = student.get("resume_upload_session") or {}
    if session.get("used"):
        return JSONResponse(
            status_code=409,
            content={"valid": False, "message": "Integration token has already been used"},
        )

    expires_at_dt = _parse_utc(session.get("expires_at"))
    if not expires_at_dt or _utc_now() >= expires_at_dt:
        return JSONResponse(
            status_code=401,
            content={"valid": False, "message": "Integration token has expired"},
        )

    return {"valid": True, "expires_at": session.get("expires_at")}


@app.post("/student/resume/callback")
def resume_parser_callback(
    payload: ResumeCallbackRequest,
    x_integration_key: Optional[str] = Header(default=None),
):
    """Server-to-server callback receiving parsed resume JSON from the Resume Parser.

    Student identity is resolved exclusively from the hashed single-use upload_token;
    enrollment numbers are forbidden in this payload.
    """
    key_err = _require_integration_key(x_integration_key)
    if key_err:
        return key_err

    validated_resume = payload.resume.model_dump(mode="json")
    return _apply_resume_via_upload_token(
        upload_token=payload.upload_token,
        parse_id=payload.parse_id,
        filename=payload.filename,
        incoming_resume=validated_resume,
    )


@app.post("/student/resume")
async def update_resume(
    payload: ResumeUpdateRequest,
    authorization: Optional[str] = Header(default=None),
    x_integration_key: Optional[str] = Header(default=None),
):
    """Update a student's parsed resume securely.

    Accepts either:
    - A verified single-use 'upload_token' in the body (Resume Parser callback flow), OR
    - A verified student Bearer session token in the Authorization header.
    """
    validated_resume = payload.resume.model_dump(mode="json")

    if payload.upload_token:
        key_err = _require_integration_key(x_integration_key)
        if key_err:
            return key_err
        return _apply_resume_via_upload_token(
            upload_token=payload.upload_token,
            parse_id=payload.parse_id,
            filename=payload.filename,
            incoming_resume=validated_resume,
            claimed_enrollment=payload.enrollment,
        )

    user = _get_authenticated_user(authorization)
    if not user:
        return JSONResponse(
            status_code=401,
            content={"success": False, "message": "Valid session token or upload_token is required"},
        )
    if user.get("role") != "student":
        return JSONResponse(
            status_code=403,
            content={"success": False, "message": "Only student accounts can update student resumes"},
        )

    enrollment = user["sub"]
    if payload.enrollment and payload.enrollment != enrollment:
        return JSONResponse(
            status_code=403,
            content={"success": False, "message": "Cannot update another student's resume"},
        )

    db_err = _require_db_ready(registration)
    if db_err:
        return db_err

    student = registration.find_one({"enrollment": enrollment}, {"resume": 1})
    if not student:
        return JSONResponse(status_code=404, content={"message": "Student not found"})

    now_iso = _format_utc(_utc_now())
    merged_resume = merge_resume_data(student.get("resume"), validated_resume)
    updates: Dict[str, Any] = {
        "resume": merged_resume,
        "resume_updated_at": now_iso,
    }
    if payload.parse_id:
        updates["resume_parse_id"] = payload.parse_id
    if payload.filename and payload.filename.strip():
        updates["resume_filename"] = payload.filename.strip()

    registration.update_one({"enrollment": enrollment}, {"$set": updates})
    return {
        "success": True,
        "message": "Resume updated successfully",
        "resume_updated_at": now_iso,
    }


@app.post("/logout")
def logout():
    return {"success": True, "message": "Logout Successful"}
