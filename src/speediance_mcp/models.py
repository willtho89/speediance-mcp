"""Shared shapes for the data we normalize from Speediance and local storage."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

# Unstructured API objects and open-ended MCP dictionaries. Keep the alias
# transparent so existing tool inputs retain their inline JSON schema.
JsonObject = dict[str, Any]
type ExerciseKind = Literal["reps", "timed", "level"]


class SetLog(TypedDict):
    setIndex: int
    reps: int | None
    targetReps: int | None
    seconds: int
    weight: float | None
    level: int | None
    side: int | str | None
    maxHeartRate: float | None
    distance: NotRequired[float]
    pace: NotRequired[float]
    strokeRate: NotRequired[float]


class Exercise(TypedDict):
    name: str
    groupId: int | None
    kind: ExerciseKind
    sets: int
    skippedSets: int
    reps: list[int | None]
    weights: list[float]
    setLog: list[SetLog]
    topWeight: float | None
    volume: float
    avgLoad: float | None
    avgLoadEstimated: bool
    personalBests: NotRequired[list[str]]
    modeHint: NotRequired[list[str]]
    source: NotRequired[str]
    location: NotRequired[str]
    notes: NotRequired[list[str]]


class ParsedSession(TypedDict):
    exercises: list[Exercise]
    warnings: list[str]


class LibraryExercise(TypedDict):
    groupId: int | None
    name: str
    category: str
    bodyParts: list[str]
    muscles: list[str]
    secondaryMuscles: list[str]
    equipmentIds: list[int]
    equipment: list[str]
    unilateral: bool
    kind: ExerciseKind
    recommendedWeightKg: float | None
    mark: NotRequired[str | None]


class OffMachineSet(TypedDict):
    id: int
    day: str
    trainingId: int | None
    groupId: int | None
    name: str
    setIndex: int
    reps: int
    weight: float
    side: str
    location: str
    note: str
