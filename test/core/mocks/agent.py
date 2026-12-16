from typing import AsyncIterator, Dict, Iterator, Optional, Sequence

from litellm import (
    ChatCompletionAssistantMessage,
    ChatCompletionToolMessage,
)

from ai_ops.core.schema import (
    AgentMode, 
    Event,
    ToolCallEvent,
    ToolResultEvent,
    StopReason,
    StopEvent
)
from ai_ops.core.llm import InferenceClient
from ai_ops.core.tools import Tool
from ai_ops.core.storage import Session
from ai_ops.core.context import ContextTransform


def mock_agent_loop_sync(
    client: InferenceClient,
    session: Session,
    tools: Dict[str, Tool],
    context_transforms: list[ContextTransform] | None = None,
    mode: AgentMode = AgentMode.SUPERVISED,
    max_iterations: Optional[int] = None,
    mock_events: Sequence[Event] | Exception | None = None,
    **kwargs
) -> Iterator[Event]:
    if isinstance(mock_events, Sequence):
        for event in mock_events:
            yield event
    elif isinstance(mock_events, Exception):
        yield StopEvent(session_id=session.uuid, issuer="agent", reason=StopReason.QUERY_ERROR)


async def mock_agent_loop(
    client: InferenceClient,
    session: Session,
    tools: Dict[str, Tool],
    context_transforms: list[ContextTransform] | None = None,
    mode: AgentMode = AgentMode.SUPERVISED,
    max_iterations: Optional[int] = None,
    mock_events: Sequence[Event] | Exception | None = None,
    **kwargs
) -> AsyncIterator[Event]:
    if isinstance(mock_events, Sequence):
        for event in mock_events:
            yield event
    elif isinstance(mock_events, Exception):
        yield StopEvent(session_id=session.uuid, issuer="agent", reason=StopReason.QUERY_ERROR)

