"""Local-only rules. No executable code, credentials or account defaults."""
from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator

type Weekday = Annotated[int, Field(ge=0, le=6)]
type Counts = list[tuple[PositiveInt, Annotated[int, Field(ge=1, le=30)]]]


class Derive(BaseModel):
    """Optional one-time copy with an explicitly approved ordering and set counts."""
    model_config = ConfigDict(extra="forbid")
    source: Weekday
    target: Weekday
    unit: Literal["kg", "lb"]
    expected: Counts = Field(min_length=1)
    desired: Counts = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_counts(self) -> Derive:
        before, after = dict(self.expected), dict(self.desired)
        if (len(before) != len(self.expected) or len(after) != len(self.desired)
                or before.keys() != after.keys() or self.source == self.target):
            raise ValueError("Both orders must contain the same unique exercises.")
        return self


class Messages(BaseModel):
    model_config = ConfigDict(extra="forbid")
    interrupted: str = "Interrupted write. Check Speediance before retrying."
    constraints: str = "Review training constraints before booking."
    template: str = "Check template {name} before booking."
    unconfirmed: str = "Booking for {date} unconfirmed. Check Speediance."
    booked: str = "Booked {name} on {date}."
    decrease: str = "{name} at {load}, {now} repetitions compared to {before} previously."
    steady: str = "{name} at {load}, at least 12 repetitions per set in both sessions."
    per_side: str = " per recorded side"


class Jobs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sockets: Path
    state: Path
    timezone: str
    schedule: dict[Weekday, str] = Field(min_length=1)
    derive: Derive | None = None
    messages: Messages = Field(default_factory=Messages)

    @model_validator(mode="after")
    def check(self) -> Jobs:
        ZoneInfo(self.timezone)
        if not self.sockets.is_absolute() or not self.state.is_absolute():
            raise ValueError("Job paths must be absolute.")
        if any(not name.strip() for name in self.schedule.values()):
            raise ValueError("Empty workout name.")
        if self.derive and not {self.derive.source, self.derive.target} <= self.schedule.keys():
            raise ValueError("Copy rule references a missing day.")
        return self
