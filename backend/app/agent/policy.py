"""The operator owns the grants. No MCP input can create or expand one."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)
from sqlalchemy.orm import Session

from ..api.access import agent_token
from ..config import get_settings
from ..localization.timeline import language_tag
from ..models import AgentWorkflow, CreatorObservation, UploadTask, Video, utcnow

Platform = Literal["youtube", "bilibili", "douyin", "tiktok"]
Mode = Literal["subtitle", "dub", "interpret"]
Visibility = Literal["private", "unlisted", "public", "draft", "scheduled"]
Creator = Annotated[str, Field(pattern=r"^(youtube:UC[a-zA-Z0-9_-]{22}|bilibili:[0-9]{1,24})$")]
Source = Annotated[str, Field(
    pattern=r"^(youtube:[a-zA-Z0-9_-]{11}|bilibili:BV[a-zA-Z0-9]{10}|(douyin|tiktok):[0-9]{5,24})$",
    description="Platform and exact source video ID from search, e.g. youtube:abcdefghijk. Never a topic or URL.",
)]
Language = Annotated[str, Field(pattern=r"^[a-z]{2,3}(-[a-z0-9]{2,8})*$", max_length=32),
                     BeforeValidator(lambda value: language_tag(value) if isinstance(value, str) else value)]


def source_url(source: str) -> str:
    platform, _, key = source.partition(":")
    return {
        "youtube": "https://www.youtube.com/watch?v=",
        "bilibili": "https://www.bilibili.com/video/",
        "douyin": "https://www.douyin.com/video/",
        "tiktok": "https://www.tiktok.com/share/video/",
    }[platform] + key


class Blocked(Exception):
    """Only safe, actionable operator-facing messages belong here."""


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True)


class Target(StrictModel):
    platform: Platform
    title: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=5000)
    tags: list[Annotated[str, Field(min_length=1, max_length=30)]] = Field(default_factory=list, max_length=15)
    category_id: str = Field(default="", max_length=40)
    visibility: Visibility | None = Field(default=None, description="Defaults to Bilibili draft, private elsewhere.")
    scheduled_at: AwareDatetime | None = None
    subtitle_mode: Literal["native", "burn_in"] | None = None

    @model_validator(mode="after")
    def check_schedule(self) -> Self:
        if (self.visibility == "scheduled") != (self.scheduled_at is not None):
            raise ValueError("Provide scheduled_at with UTC offset exactly for scheduled visibility.")
        return self

    @property
    def effective_visibility(self) -> Visibility:
        return self.visibility or ("draft" if self.platform == "bilibili" else "private")


class Plan(StrictModel):
    source: Source
    topic: str = Field(min_length=1, max_length=160)
    target_language: Language
    targets: list[Target] = Field(min_length=1, max_length=4)
    mode: Mode = "dub"
    publication_policy: Literal["require_review", "auto_publish"] = "require_review"
    max_cost_fen: int | None = Field(default=None, gt=0, le=100_000_000)

    @model_validator(mode="after")
    def check_targets(self) -> Self:
        if len({t.platform for t in self.targets}) != len(self.targets):
            raise ValueError("Only one target per platform.")
        return self


class Release(StrictModel):
    account_revision: str = Field(pattern=r"^[a-f0-9]{32}$")
    visibility: Visibility


class Grant(StrictModel):
    expires_at: AwareDatetime
    languages: list[Language] = Field(min_length=1)
    modes: list[Mode] = Field(min_length=1)
    platforms: list[Platform] = Field(min_length=1)
    auto_publish: dict[Platform, Release] = Field(default_factory=dict)
    share_transcript: bool = False

    @property
    def valid(self) -> bool:
        return datetime.now(UTC) < self.expires_at


class Policy(StrictModel):
    grants: dict[Source, Grant] = Field(default_factory=dict)
    creator_grants: dict[Creator, Grant] = Field(default_factory=dict)
    share_library: bool = False
    daily_workflows: int = Field(default=5, ge=0, le=1000)
    daily_uploads: int = Field(default=5, ge=0, le=4000)
    daily_media_seconds: int = Field(default=1800, ge=0, le=86_400_000)
    fen_per_minute: int | None = Field(default=None, gt=0, le=1_000_000)
    daily_cost_fen: int | None = Field(default=None, ge=0, le=100_000_000)

    def estimate(self, seconds: int) -> int | None:
        if not self.fen_per_minute:
            return None
        return (seconds * self.fen_per_minute + 59) // 60

    def observed_creator(self, session: Session, source: str) -> str:
        if source in self.grants or not self.creator_grants:
            return ""
        item = session.get(CreatorObservation, source)
        if item and item.observed_at > utcnow() - timedelta(days=1):
            return item.creator
        return ""

    def grant_for(self, source: str, creator: str) -> Grant | None:
        if creator and source not in self.grants and source.partition(":")[0] == creator.partition(":")[0]:
            return self.creator_grants.get(creator)
        return self.grants.get(source)

    def require(self, plan: Plan, accounts: dict[str, str], creator: str) -> Grant:
        grant = self.grant_for(plan.source, creator)
        if not grant or not grant.valid:
            raise Blocked("No active source grant.")
        if plan.target_language not in grant.languages or plan.mode not in grant.modes:
            raise Blocked("Language or production mode not granted.")
        for target in plan.targets:
            if target.platform not in grant.platforms:
                raise Blocked("Destination not granted.")
            if target.scheduled_at and target.scheduled_at >= grant.expires_at:
                raise Blocked("Schedule exceeds the grant expiry.")
            if plan.publication_policy == "auto_publish":
                release = grant.auto_publish.get(target.platform)
                if (not release or release.visibility != target.effective_visibility
                        or release.account_revision != accounts.get(target.platform)):
                    raise Blocked("Automatic release not granted for this account and visibility.")
        if (plan.max_cost_fen is not None or self.daily_cost_fen is not None) and not self.fen_per_minute:
            raise Blocked("A cost limit requires an operator-configured estimate rate.")
        return grant


def read_policy() -> Policy:
    path = get_settings().data_dir / "agent-policy.json"
    try:
        return Policy.model_validate_json(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return Policy()
    except (OSError, ValueError) as exc:
        raise Blocked("Agent policy is unavailable or invalid. Ask the owner to check it.") from exc


def verify_creator(video: Video, expected: str) -> None:
    if not expected:
        return
    if video.platform == "youtube":
        try:
            creator_id = json.loads(video.raw_metadata).get("channel_id")
        except (ValueError, AttributeError):
            creator_id = None
    else:
        creator_id = video.uploader_id
    if f"{video.platform}:{creator_id}" != expected:
        raise Blocked("Downloaded creator does not match the discovery result.")


def check_release(session: Session, task: UploadTask) -> None:
    """A queued upload must still be authorized when it reaches the platform."""
    workflow_id = (task.activity or {}).get("agent_workflow_id")
    if not workflow_id:
        return
    if not agent_token():
        raise Blocked("Agent operations have been disabled.")
    row = session.get(AgentWorkflow, workflow_id)
    if (not row or row.status != "uploading"
            or not any(ref["execution_id"] == task.execution_id for ref in row.uploads)):
        raise Blocked("The workflow release has changed.")
    read_policy().require(Plan.model_validate(row.plan), row.accounts, row.creator)
