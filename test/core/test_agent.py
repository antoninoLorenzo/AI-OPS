import pytest

from litellm import (
    ModelResponse,
    ChatCompletionSystemMessage,
    ChatCompletionUserMessage,
    ChatCompletionAssistantMessage,
    ChatCompletionMessageToolCall,
    Choices, Usage, Function,
    Message as LiteLLMMessage
)

import ai_ops.core.agent    # we need to mock query so that it takes our mock_inference_client and raises on demand
from ai_ops.core.schema import (
    AgentMode,
    ChatCompletionEvent,
    StopReason,
    StopEvent,
    ToolCallEvent,
    ToolResultEvent,
)
from ai_ops.core.conversation import Message
from ai_ops.core.storage import Session
from ai_ops.core.agent import agent_loop, agent_loop_sync

from test.core.mocks.llm import InferenceClient, MockChatCompletion, mock_aquery, mock_model_config, mock_query
from test.core.mocks.tool import MockTool, MockConfirmTool, MockIn, MockOut, NOT_ADMITTED_VAL
from test.core.utils import assert_event_lists_equal
from ai_ops.core.tools import StopToolIn, StopTool


_message_list = [
    Message(agent_id="react", message=ChatCompletionSystemMessage(role="system", content="content")),
    Message(agent_id="react", message=ChatCompletionUserMessage(role="user", content="content"))
]

# the no-tool assistant response, reused so the expected ChatCompletionEvent is
# built from the exact same ModelResponse the mock client returns.
_NO_TOOL_RESPONSE = ModelResponse(
    id="chatcmpl-mock",
    model="gpt-4o",
    choices=[Choices(
        finish_reason="stop", index=0,
        message=LiteLLMMessage(role="assistant", content="content")
    )],
    usage=Usage(prompt_tokens=4, completion_tokens=4, total_tokens=8)
)

_AGENT_LOOP_TESTS = [
    # --- stop conditions
    # any error from query (RuntimeError) should be caught and the agent loop
    # should yield a StopEvent with StopReason.QUERY_ERROR
    {
        "parameters": {
            "client": InferenceClient(
                config=mock_model_config,
                client=MockChatCompletion(RuntimeError("whatever"))
            ),
            "session": Session(uuid="1234", short_id="1234", messages=_message_list),
            "tools": {MockTool.name : MockTool()},
        },
        "expected": [StopEvent(session_id="1234", issuer="agent", reason=StopReason.QUERY_ERROR)]
    },
    # when the agent doesn't call any tool the agent loop emits the
    # ChatCompletionEvent then yields a StopEvent
    {
        "parameters": {
            "client": InferenceClient(
                config=mock_model_config,
                client=MockChatCompletion(_NO_TOOL_RESPONSE)
            ),
            "session": Session(uuid="1234", short_id="1234", messages=_message_list),
            "tools": {MockTool.name : MockTool()},
        },
        "expected": [
            ChatCompletionEvent.from_model_response(session_id="1234", response=_NO_TOOL_RESPONSE),
            StopEvent(session_id="1234", issuer="agent", reason=StopReason.EMPTY_TOOLS)
        ]
    },
]


@pytest.mark.parametrize("test_case", _AGENT_LOOP_TESTS)
def test_agent_loop(test_case, monkeypatch):
    # mock query to completely isolate the agent_loop from external code, even though 
    # we can just pass mock_inference_client and it would be called in query.
    monkeypatch.setattr(
        target=ai_ops.core.agent,
        name="query",
        value=mock_query
    )

    event_stream = agent_loop_sync(**test_case["parameters"])
    if isinstance(test_case["expected"], list):
        assert_event_lists_equal(list(event_stream), test_case["expected"])
    elif issubclass(test_case["expected"], Exception):
        with pytest.raises(test_case["expected"]):
            for event in event_stream:
                pass


@pytest.mark.parametrize("test_case", _AGENT_LOOP_TESTS)
async def test_agent_loop_async(test_case, monkeypatch):
    # mock aquery to completely isolate the agent loop from external code.
    monkeypatch.setattr(
        target=ai_ops.core.agent,
        name="aquery",
        value=mock_aquery
    )

    event_stream = agent_loop(**test_case["parameters"])
    if isinstance(test_case["expected"], list):
        events = [event async for event in event_stream]
        assert_event_lists_equal(events, test_case["expected"])
    elif issubclass(test_case["expected"], Exception):
        with pytest.raises(test_case["expected"]):
            async for event in event_stream:
                pass


# --- confirmation flow (agent loop only)
# These drive a single blocked tool call (MockConfirmTool always blocks) and
# assert the admission/confirmation branch. Iterations are bounded to 1 since the
# mock model keeps returning the same tool call.

_CONFIRM_MESSAGE_LIST = [
    Message(agent_id="react", message=ChatCompletionSystemMessage(role="system", content="content")),
    Message(agent_id="react", message=ChatCompletionUserMessage(role="user", content="content"))
]


# with max_iterations=1 the loop always ends by exhausting its turns.
_MAX_TURNS_EVENT = StopEvent(
    session_id="1234", issuer="agent", reason=StopReason.MAX_TURNS
)


def _tool_call_response(tool_name: str, args_json: str, call_id: str = "call_1") -> ModelResponse:
    return ModelResponse(
        model="gpt-4o",
        choices=[Choices(
            finish_reason="tool_calls", index=0,
            message=LiteLLMMessage(
                role="assistant", content=None,
                tool_calls=[ChatCompletionMessageToolCall(
                    id=call_id, type="function",
                    function=Function(name=tool_name, arguments=args_json)
                )]
            )
        )],
        usage=Usage(prompt_tokens=4, completion_tokens=4, total_tokens=8)
    )


def _stop_tool_parameters():
    return {
        "client": InferenceClient(
            config=mock_model_config,
            client=MockChatCompletion(_tool_call_response(
                StopTool.name,
                StopToolIn(reason="objective reached").model_dump_json(),
                call_id="stop1",
            ))
        ),
        "session": Session(uuid="1234", short_id="1234", messages=list(_message_list)),
        "tools": {MockTool.name: MockTool()},
    }


def test_agent_loop_sync_stop_tool_carries_call_id(monkeypatch):
    # the stop tool is an orchestration primitive; the StopEvent must carry the
    # stop tool_call id so the runner can answer it with a synthetic tool result.
    monkeypatch.setattr(target=ai_ops.core.agent, name="query", value=mock_query)

    stop_events = [e for e in agent_loop_sync(**_stop_tool_parameters()) if isinstance(e, StopEvent)]
    assert_event_lists_equal(
        stop_events,
        [StopEvent(session_id="1234", issuer="agent", reason="objective reached", call_id="stop1")],
    )


async def test_agent_loop_stop_tool_carries_call_id(monkeypatch):
    monkeypatch.setattr(target=ai_ops.core.agent, name="aquery", value=mock_aquery)

    events = await _collect_events(agent_loop(**_stop_tool_parameters()))
    stop_events = [e for e in events if isinstance(e, StopEvent)]
    assert_event_lists_equal(
        stop_events,
        [StopEvent(session_id="1234", issuer="agent", reason="objective reached", call_id="stop1")],
    )


def test_agent_loop_sync_turn_limit(monkeypatch):
    # exhausting the turns yields exactly one StopEvent, with StopReason.MAX_TURNS.
    monkeypatch.setattr(target=ai_ops.core.agent, name="query", value=mock_query)

    event_stream = agent_loop_sync(
        client=InferenceClient(
            config=mock_model_config,
            client=MockChatCompletion(_tool_call_response(MockTool.name, MockIn(val=5).model_dump_json()))
        ),
        session=Session(uuid="1234", short_id="1234", messages=list(_message_list)),
        tools={MockTool.name: MockTool()},
        max_iterations=1,
    )
    stop_events = [e for e in event_stream if isinstance(e, StopEvent)]
    assert_event_lists_equal(stop_events, [_MAX_TURNS_EVENT])


async def _collect_events(event_stream):
    """Drain an agent loop stream, keeping only Event instances (dropping the
    raw assistant Message whose token_count is brittle to assert on)."""
    events = []
    async for event in event_stream:
        if isinstance(event, (ToolCallEvent, ToolResultEvent, StopEvent)):
            events.append(event)
    return events


def _run_confirm_case(monkeypatch, mode, confirm, call_id="call_1", val=5):
    monkeypatch.setattr(target=ai_ops.core.agent, name="aquery", value=mock_aquery)

    client = InferenceClient(
        config=mock_model_config,
        client=MockChatCompletion(_tool_call_response(
            tool_name=MockConfirmTool.name,
            args_json=MockIn(val=val).model_dump_json(),
            call_id=call_id
        ))
    )
    return agent_loop(
        client=client,
        session=Session(uuid="1234", short_id="1234", messages=_CONFIRM_MESSAGE_LIST),
        tools={MockConfirmTool.name: MockConfirmTool()},
        mode=mode,
        max_iterations=1,
        confirm=confirm
    )


async def test_agent_loop_unsupervised_blocked_skips(monkeypatch):
    # UNSUPERVISED: a blocked call is not executed and `confirm` is never awaited.
    async def confirm_must_not_be_called(_):
        raise AssertionError("confirm should not be called in UNSUPERVISED mode")

    events = await _collect_events(_run_confirm_case(
        monkeypatch, AgentMode.UNSUPERVISED, confirm_must_not_be_called
    ))

    assert_event_lists_equal(events, [
        ToolCallEvent(session_id="1234", call_id="call_1", name=MockConfirmTool.name, args=MockIn(val=5), requires_confirmation=False),
        ToolResultEvent(session_id="1234", call_id="call_1", name=MockConfirmTool.name, args=MockIn(val=5), result=MockOut(val=NOT_ADMITTED_VAL)),
        _MAX_TURNS_EVENT,
    ])


async def test_agent_loop_supervised_blocked_approved_executes(monkeypatch):
    # SUPERVISED: a blocked call prompts; on approval it executes normally.
    async def approve(_):
        return True

    events = await _collect_events(_run_confirm_case(
        monkeypatch, AgentMode.SUPERVISED, approve
    ))

    assert_event_lists_equal(events, [
        ToolCallEvent(session_id="1234", call_id="call_1", name=MockConfirmTool.name, args=MockIn(val=5), requires_confirmation=True),
        ToolResultEvent(session_id="1234", call_id="call_1", name=MockConfirmTool.name, args=MockIn(val=5), result=MockOut(val=5)),
        _MAX_TURNS_EVENT,
    ])


async def test_agent_loop_supervised_blocked_denied_skips(monkeypatch):
    # SUPERVISED: a blocked call prompts; on denial it is not executed.
    async def deny(_):
        return False

    events = await _collect_events(_run_confirm_case(
        monkeypatch, AgentMode.SUPERVISED, deny
    ))

    assert_event_lists_equal(events, [
        ToolCallEvent(session_id="1234", call_id="call_1", name=MockConfirmTool.name, args=MockIn(val=5), requires_confirmation=True),
        ToolResultEvent(session_id="1234", call_id="call_1", name=MockConfirmTool.name, args=MockIn(val=5), result=MockOut(val=NOT_ADMITTED_VAL)),
        _MAX_TURNS_EVENT,
    ])

