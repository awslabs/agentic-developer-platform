"""Closed Responses profiles shared by admission and provider dispatch."""

from dataclasses import dataclass

from pydantic import BaseModel

from src.agentauth.task_model_input import TASK_MODEL_INPUT_REQUEST_SHAPE, TASK_MODEL_INPUT_REVISION, TaskBoardResponsesRequest
from src.agentauth.task_responses_contract import (
    TASK_RESPONSES_REQUEST_SHAPE,
    TASK_RESPONSES_REVISION,
    TaskResponsesRequest,
    TaskResponsesResult,
)
from src.agentauth.task_responses_tools_contract import (
    TASK_RESPONSES_TOOLS_REQUEST_SHAPE,
    TASK_RESPONSES_TOOLS_REVISION,
    TaskToolsResponsesRequest,
    TaskToolsResponsesResult,
)
from src.tasks.store import TaskStoreError


@dataclass(frozen=True)
class ResponsesProfile:
    revision: str
    shape: str
    request: type[BaseModel]
    result: type[BaseModel]
    tools: bool = False
    input_transport: bool = False


INLINE = ResponsesProfile(TASK_RESPONSES_REVISION, TASK_RESPONSES_REQUEST_SHAPE, TaskResponsesRequest, TaskResponsesResult)
TOOLS = ResponsesProfile(TASK_RESPONSES_TOOLS_REVISION, TASK_RESPONSES_TOOLS_REQUEST_SHAPE, TaskToolsResponsesRequest, TaskToolsResponsesResult, True)
BOARD = ResponsesProfile(TASK_MODEL_INPUT_REVISION, TASK_MODEL_INPUT_REQUEST_SHAPE, TaskBoardResponsesRequest, TaskToolsResponsesResult, True, True)


def responses_profile(shape):
    for profile in (INLINE, TOOLS, BOARD):
        if shape == profile.shape:
            return profile
    raise TaskStoreError("task Responses request shape is not admitted")


def responses_input_profile(*, tools=False, input_transport=False):
    if input_transport and not tools:
        raise TaskStoreError("task Responses input transport requires tools")
    return BOARD if input_transport else TOOLS if tools else INLINE
