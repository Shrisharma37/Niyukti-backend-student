"""Server-to-server HTTP client for sending validated parsed resumes back to Niyukti."""
import json
import logging
from typing import Any, Dict, Optional, Tuple
from urllib import error as urllib_error
from urllib import request as urllib_request

from app.core.config import settings

logger = logging.getLogger(__name__)


class NiyuktiIntegrationError(Exception):
    """Raised when communication with the Niyukti backend fails."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _post_json(
    path: str,
    payload: Dict[str, Any],
    timeout_seconds: Optional[float] = None,
) -> Tuple[int, Dict[str, Any]]:
    base_url = (settings.NIYUKTI_BACKEND_URL or "").strip().rstrip("/")
    if not base_url:
        raise NiyuktiIntegrationError(
            "NIYUKTI_BACKEND_URL is not configured on the Resume Parser backend.",
            status_code=503,
        )

    url = f"{base_url}{path}"
    body_bytes = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    integration_secret = (settings.NIYUKTI_INTEGRATION_SECRET or "").strip()
    if integration_secret:
        headers["X-Integration-Key"] = integration_secret

    req = urllib_request.Request(url, data=body_bytes, headers=headers, method="POST")
    timeout = timeout_seconds or settings.NIYUKTI_CALLBACK_TIMEOUT_SECONDS or 15.0

    try:
        with urllib_request.urlopen(req, timeout=timeout) as resp:
            status_code = int(resp.getcode() or 200)
            raw_text = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw_text) if raw_text else {}
            return status_code, data if isinstance(data, dict) else {}
    except urllib_error.HTTPError as exc:
        raw_err = exc.read().decode("utf-8", errors="replace")
        err_msg = f"Niyukti backend returned HTTP {exc.code}."
        try:
            err_json = json.loads(raw_err)
            if isinstance(err_json, dict):
                detail_val = err_json.get("message") or err_json.get("detail")
                if isinstance(detail_val, str) and detail_val.strip():
                    err_msg = detail_val.strip()
                elif detail_val is not None:
                    err_msg = json.dumps(detail_val)[:300]
        except json.JSONDecodeError:
            if raw_err.strip():
                err_msg = raw_err.strip()[:300]
        raise NiyuktiIntegrationError(err_msg, status_code=int(exc.code)) from exc
    except urllib_error.URLError as exc:
        logger.error(f"[NIYUKTI_CALLBACK] Failed to reach {url}: {exc.reason}")
        raise NiyuktiIntegrationError(
            f"Unable to reach Niyukti backend: {exc.reason}",
            status_code=503,
        ) from exc
    except json.JSONDecodeError as exc:
        logger.error(f"[NIYUKTI_CALLBACK] Invalid JSON response from {url}: {exc}")
        raise NiyuktiIntegrationError(
            "Invalid JSON response received from Niyukti backend.",
            status_code=502,
        ) from exc
    except Exception as exc:
        logger.error(f"[NIYUKTI_CALLBACK] Unexpected error calling {url}: {exc}")
        raise NiyuktiIntegrationError(
            f"Unexpected integration error: {exc}",
            status_code=502,
        ) from exc


def validate_upload_token(upload_token: str) -> Dict[str, Any]:
    """Pre-flight validation of a student's single-use upload token with Niyukti."""
    _, resp_data = _post_json(
        path="/student/resume/upload-session/validate",
        payload={"upload_token": upload_token.strip()},
    )
    if not resp_data.get("valid"):
        raise NiyuktiIntegrationError(
            resp_data.get("message") or "Invalid integration token.",
            status_code=401,
        )
    return resp_data


def forward_parsed_resume(
    upload_token: str,
    parse_id: str,
    filename: Optional[str],
    resume_data: Dict[str, Any],
) -> Dict[str, Any]:
    """Forward validated parsed resume JSON to Niyukti's callback endpoint."""
    _, resp_data = _post_json(
        path="/student/resume/callback",
        payload={
            "upload_token": upload_token.strip(),
            "parse_id": parse_id.strip(),
            "filename": filename,
            "resume": resume_data,
        },
    )
    return resp_data
