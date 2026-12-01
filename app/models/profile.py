"""Structured resume extraction target."""
from __future__ import annotations

from pydantic import BaseModel, Field


class Role(BaseModel):
    title: str
    company: str
    start: str | None = None  # YYYY-MM
    end: str | None = None  # YYYY-MM or "present"
    location: str | None = None
    highlights: list[str] = Field(default_factory=list)


class Education(BaseModel):
    degree: str
    institution: str
    year: str | None = None


class Project(BaseModel):
    name: str
    summary: str | None = None
    tech: list[str] = Field(default_factory=list)
    url: str | None = None


class Certification(BaseModel):
    name: str
    issuer: str | None = None
    year: str | None = None
    url: str | None = None


class CandidateProfile(BaseModel):
    full_name: str | None = None
    email: str | None = None
    phone: str | None = None
    current_city: str | None = None
    current_country: str | None = None  # ISO alpha-2 if possible
    headline: str | None = None
    summary: str | None = None
    total_years_experience: float | None = None
    roles: list[Role] = Field(default_factory=list)
    projects: list[Project] = Field(default_factory=list)
    notice_period_days: int | None = None  # only if the resume states availability
    education: list[Education] = Field(default_factory=list)
    certifications: list[Certification] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=list)
    linkedin_url: str | None = None
    github_url: str | None = None
    portfolio_url: str | None = None
