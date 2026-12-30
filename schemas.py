"""Pydantic v2 schemas and non-destructive merge helpers for Niyukti resume integration."""
from typing import Any, Dict, List, Optional
from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class TargetContactSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    email: Optional[str] = None
    phone: Optional[str] = None
    location: Optional[str] = None


class TargetLinksSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    github: Optional[str] = None
    linkedin: Optional[str] = None
    portfolio: Optional[str] = None


class TargetProfileSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    full_name: Optional[str] = None
    contact: TargetContactSchema = Field(default_factory=TargetContactSchema)
    links: TargetLinksSchema = Field(default_factory=TargetLinksSchema)


class TargetDegreeSchema(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    institution: Optional[str] = None
    Course: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("Course", "course"),
    )
    specialization: Optional[str] = None
    start_year: Optional[int] = None
    end_year: Optional[int] = None
    cgpa: Optional[float] = None
    backlogs: Optional[int] = None


class TargetSchoolingSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    class_10_percentage: Optional[float] = None
    class_12_percentage: Optional[float] = None


class TargetEducationSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    degree: TargetDegreeSchema = Field(default_factory=TargetDegreeSchema)
    schooling: TargetSchoolingSchema = Field(default_factory=TargetSchoolingSchema)


class TargetSkillsContainerSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    skills: List[str] = Field(default_factory=list)


class TargetResumeSchema(BaseModel):
    """Matches the fixed output schema produced by the Resume Parser."""
    model_config = ConfigDict(extra="ignore")

    profile: TargetProfileSchema = Field(default_factory=TargetProfileSchema)
    education: TargetEducationSchema = Field(default_factory=TargetEducationSchema)
    technical_skills: TargetSkillsContainerSchema = Field(default_factory=TargetSkillsContainerSchema)
    projects: TargetSkillsContainerSchema = Field(default_factory=TargetSkillsContainerSchema)
    experience: TargetSkillsContainerSchema = Field(default_factory=TargetSkillsContainerSchema)
    certifications: TargetSkillsContainerSchema = Field(default_factory=TargetSkillsContainerSchema)


class ResumeUploadTokenValidateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    upload_token: str = Field(..., min_length=16, max_length=256)


class ResumeCallbackRequest(BaseModel):
    """Server-to-server callback payload from Resume Parser -> Niyukti.

    Strictly forbids unexpected fields such as a caller-supplied 'enrollment'.
    Student association happens exclusively via the hashed single-use upload_token.
    """
    model_config = ConfigDict(extra="forbid")

    upload_token: str = Field(..., min_length=16, max_length=256)
    parse_id: str = Field(..., min_length=1, max_length=128)
    filename: Optional[str] = Field(default=None, max_length=255)
    resume: TargetResumeSchema


class ResumeUpdateRequest(BaseModel):
    """Authenticated direct resume update payload for POST /student/resume."""
    model_config = ConfigDict(extra="ignore")

    enrollment: Optional[str] = None
    upload_token: Optional[str] = Field(default=None, min_length=16, max_length=256)
    parse_id: Optional[str] = Field(default=None, max_length=128)
    filename: Optional[str] = Field(default=None, max_length=255)
    resume: TargetResumeSchema


def _is_empty_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, list):
        return len([item for item in value if not _is_empty_value(item)]) == 0
    if isinstance(value, dict):
        return all(_is_empty_value(v) for v in value.values())
    return False


def _clean_list(items: List[Any]) -> List[Any]:
    return [
        item.strip() if isinstance(item, str) else item
        for item in items
        if not _is_empty_value(item)
    ]


def merge_resume_data(existing: Any, incoming: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge incoming resume data into existing data without losing values.

    - Null or whitespace-only scalar values never overwrite existing non-empty values.
    - Empty lists never overwrite existing non-empty lists.
    - Valid falsy numbers like 0 or 0.0 (e.g., backlogs=0) DO update properly.
    """
    base: Dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}

    for key, new_val in incoming.items():
        old_val = base.get(key)

        if isinstance(new_val, dict):
            base[key] = merge_resume_data(old_val if isinstance(old_val, dict) else {}, new_val)
        elif isinstance(new_val, list):
            cleaned_new = _clean_list(new_val)
            if cleaned_new:
                base[key] = cleaned_new
            elif key not in base or base[key] is None:
                base[key] = []
        else:
            if not _is_empty_value(new_val):
                base[key] = new_val.strip() if isinstance(new_val, str) else new_val
            elif key not in base:
                base[key] = None

    return base
