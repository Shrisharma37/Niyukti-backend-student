"""FastAPI application entry point for the Standalone Resume Parsing System."""
from pathlib import Path
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import settings
from app.api.routes.resumes import router as resumes_router

FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="Standalone Resume Parsing System with Deterministic Python Rules & OpenAI for Projects/Experience.",
)

# Configure CORS using environment-driven settings (never allows '*' with credentials)
_allow_origins, _allow_credentials = settings.get_cors_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allow_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Integration-Key", "Accept", "Origin"],
)

# Register API routes
app.include_router(resumes_router, prefix=settings.API_V1_PREFIX)

# Serve static frontend assets from top-level frontend/ directory
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/", include_in_schema=False)
def serve_frontend():
    """Serve the standalone HTML5/CSS3/Vanilla JS interface."""
    return FileResponse(str(FRONTEND_DIR / "index.html"))


@app.get("/health")
def health_check():
    return {"status": "healthy"}
