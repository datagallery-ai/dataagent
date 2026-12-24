"""Checkpointed business state for the de-agent plugin."""

import operator
from typing import Annotated

from typing_extensions import NotRequired, TypedDict


class Feedback(TypedDict):
    id: str
    content: str
    question: NotRequired[str]
    options: NotRequired[list[str]]
    query_index: int


class Clarification(TypedDict):
    task_id: str
    query: str
    turns: int
    fingerprints: dict[str, int]
    fields: dict[str, int]
    answers: list[Feedback]


class GuardReply(TypedDict):
    scope: str
    count: int
    answer: str
    question: NotRequired[str]
    options: NotRequired[list[str]]
    query: str
    reply_id: str


class DeAgentState(TypedDict, total=False):
    ir_clarification: Clarification
    ir_caliber_feedback: Annotated[dict[str, Feedback], operator.or_]
    ir_caliber_reviews: Annotated[dict[str, bool], operator.or_]
    ir_caliber_review_fires: Annotated[dict[str, int], operator.or_]
    completion_guards: Annotated[dict[str, GuardReply], operator.or_]
