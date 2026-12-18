import functools

import pytest

from litellm import (
    ChatCompletionUserMessage,
    ChatCompletionAssistantMessage,
    ChatCompletionToolMessage,
    ChatCompletionAssistantToolCall,
    ChatCompletionToolCallFunctionChunk
)
from ai_ops.core.conversation import get_token_count
from ai_ops.core.schema import (
    AgentMode,
    UserMessageEvent,
    ChatCompletionEvent,
    ToolCallEvent,
    ToolConfirmationEvent,
    ToolResultEvent,
    StopReason,
    StopEvent,
    ToolErrorFailure,
    ToolErrorEvent
)
import ai_ops.core.runner
from ai_ops.core.runner import AgentRunner, AgentConfig
from ai_ops.core.conversation import (
    Message,
    get_token_count
)
from ai_ops.core.storage import StorageStrategy, get_session_store
from ai_ops.core.tools import LoadSkill, StopToolIn, StopTool
from ai_ops.core.tools.load_skill.skill import Skill

from test.core.utils import (
    DUMMY_SESSION_ID,
    assert_events_equal,
    assert_event_lists_equal,
)
from test.core.mocks.agent import mock_agent_loop, mock_agent_loop_sync
from test.core.mocks.llm import mock_inference_client, mock_model_config
from test.core.mocks.tool import (
    MockTool,
    MockConfirmTool,
    MockIn,
    MockOut,
    NOT_ADMITTED_VAL,
    register_mock_tool,
    register_mock_confirm_tool,
)

_USER_MESSAGE = {"role": "user", "content": "hello"}
_USER_MESSAGE_TOKENS = get_token_count(_USER_MESSAGE)
# model_id is stamped on assistant/tool messages (not user/system) from the client
# actually driving the run, so it must match `mock_inference_client.model`.
_MODEL_ID = mock_inference_client.config.model

# Test cases follow the format
# {
#   "events": List[Event] | Exception (agent loop output),
#   "persisted_messages": List[Message] (conversation content),
#   "expected_events": List[Event] (what the client receives)
# }
# The agent loop now emits a single `ChatCompletionEvent` per turn (carrying the
# whole assistant message) instead of a `Message`, and the runner forwards every
# event to the client as-is (no more Text/Reasoning splitting). Events are compared
# with `assert_events_equal`, which ignores the per-construction `session_id` and
# `timestamp` fields.
# What's not being tested:
# * empty user message, can't happen because pydantic would raise before
# (user sends message during agent loop is covered by the send/drain tests below)

# assistant tool-call message shared between the ChatCompletionEvent and its
# persisted Message so their dicts compare equal.
_CASE1_ASSISTANT = ChatCompletionAssistantMessage(
    role="assistant",
    content=None,
    tool_calls=[
        ChatCompletionAssistantToolCall(
            type="function",
            id="1234",
            function=ChatCompletionToolCallFunctionChunk(
                name=MockTool.name,
                arguments=MockIn(val=1).model_dump_json()
            )
        )
    ]
)
_CASE2_ASSISTANT = ChatCompletionAssistantMessage(
    role="assistant",
    content="I'm a silly boi",
    tool_calls=[
        ChatCompletionAssistantToolCall(
            type="function",
            id="1234",
            function=ChatCompletionToolCallFunctionChunk(
                name=MockTool.name,
                arguments="{}"
            )
        )
    ]
)
_CASE4_ASSISTANT = {
    "role": "assistant",
    "content": "yes 2+2=5",
    "reasoning_content": "let me think about it",
}

_RUNNER_RUN_TEST_CASES = [
    # Case 1
    # The agent calls a tool but doesn't provide any text -> content is None,
    # then we get a StopEvent (should be called as tool but keep it simple).
    # We expect that:
    # * the conversation contains Assistant and Tool messages.
    # * the client gets ChatCompletionEvent -> ToolCallEvent -> ToolResultEvent -> StopEvent.
    {
        "session_id": "case_1",
        "user_message": _USER_MESSAGE["content"],
        "events": [
            ChatCompletionEvent(
                session_id=DUMMY_SESSION_ID,
                response_id="resp-case1",
                message=_CASE1_ASSISTANT,
            ),
            ToolCallEvent(
                session_id=DUMMY_SESSION_ID,
                call_id="1234",
                name=MockTool.name,
                args=MockIn(val=1)
            ),
            ToolResultEvent(
                session_id=DUMMY_SESSION_ID,
                call_id="1234",
                name=MockTool.name,
                args=MockIn(val=1),
                result=MockOut(val=1)
            ),
            StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="Done")
        ],
        "persisted_messages": [
            Message(agent_id="react", message=_USER_MESSAGE, token_count=_USER_MESSAGE_TOKENS),
            Message(
                agent_id="react",
                message=_CASE1_ASSISTANT,
                token_count=get_token_count(_CASE1_ASSISTANT),
                model_id=_MODEL_ID
            ),
            Message(agent_id="react",
                message=ChatCompletionToolMessage(
                    role="tool",
                    content="1",
                    tool_call_id="1234"
                ),
                token_count=get_token_count(ChatCompletionToolMessage(
                    role="tool",
                    content="1",
                    tool_call_id="1234"
                )),
                model_id=_MODEL_ID
            )
        ],
        "expected_events": [
            ChatCompletionEvent(
                session_id=DUMMY_SESSION_ID,
                response_id="resp-case1",
                message=_CASE1_ASSISTANT,
            ),
            ToolCallEvent(
                session_id=DUMMY_SESSION_ID,
                call_id="1234",
                name=MockTool.name,
                args=MockIn(val=1)
            ),
            ToolResultEvent(
                session_id=DUMMY_SESSION_ID,
                call_id="1234",
                name=MockTool.name,
                args=MockIn(val=1),
                result=MockOut(val=1)
            ),
            StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="Done")
        ]
    },

    # Case 2
    # The agent generates some text and calls a tool with the wrong parameters.
    # We expect that:
    # * the conversation contains Assistant and Tool messages (the tool message
    #   contains an error in content so the agent can retry).
    # * the client gets ChatCompletionEvent -> ToolErrorEvent -> StopEvent.
    {
        "session_id": "case_2",
        "user_message": _USER_MESSAGE["content"],
        "events": [
            ChatCompletionEvent(
                session_id=DUMMY_SESSION_ID,
                response_id="resp-case2",
                message=_CASE2_ASSISTANT,
            ),
            ToolErrorEvent(
                session_id=DUMMY_SESSION_ID,
                failure=ToolErrorFailure.VALIDATION_ERROR,
                call_id="1234",
                name=MockTool.name,
                error="Tool call with wrong arguments"
            ),
            StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")
        ],
        "persisted_messages": [
            Message(agent_id="react", message=_USER_MESSAGE, token_count=_USER_MESSAGE_TOKENS),
            Message(
                agent_id="react",
                message=_CASE2_ASSISTANT,
                token_count=get_token_count(_CASE2_ASSISTANT),
                model_id=_MODEL_ID
            ),
            Message(agent_id="react",
                message=ChatCompletionToolMessage(
                    role="tool",
                    content="mock_tool validation_error: Tool call with wrong arguments",
                    tool_call_id="1234"
                ),
                token_count=get_token_count(ChatCompletionToolMessage(
                    role="tool",
                    content="mock_tool validation_error: Tool call with wrong arguments",
                    tool_call_id="1234"
                )),
                model_id=_MODEL_ID
            )
        ],
        "expected_events": [
            ChatCompletionEvent(
                session_id=DUMMY_SESSION_ID,
                response_id="resp-case2",
                message=_CASE2_ASSISTANT,
            ),
            ToolErrorEvent(
                session_id=DUMMY_SESSION_ID,
                failure=ToolErrorFailure.VALIDATION_ERROR,
                call_id="1234",
                name=MockTool.name,
                error="Tool call with wrong arguments"
            ),
            StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")
        ]
    },

    # Case 3
    # The agent calls a tool with correct parameter but execution fails.
    # We expect that:
    # * the conversation contains Assistant and Tool messages (the tool message
    #   contains an error in content so the agent can retry).
    # * the client gets ChatCompletionEvent -> ToolCallEvent -> ToolErrorEvent -> StopEvent.
    {
        "session_id": "case_3",
        "user_message": _USER_MESSAGE["content"],
        "events": [
            ChatCompletionEvent(
                session_id=DUMMY_SESSION_ID,
                response_id="resp-case3",
                message=_CASE1_ASSISTANT,
            ),
            ToolCallEvent(
                session_id=DUMMY_SESSION_ID,
                call_id="1234",
                name=MockTool.name,
                args=MockIn(val=1)
            ),
            ToolErrorEvent(
                session_id=DUMMY_SESSION_ID,
                failure=ToolErrorFailure.EXECUTION_ERROR,
                call_id="1234",
                name=MockTool.name,
                error="Execution failed"
            ),
            StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")
        ],
        "persisted_messages": [
            Message(agent_id="react", message=_USER_MESSAGE, token_count=_USER_MESSAGE_TOKENS),
            Message(
                agent_id="react",
                message=_CASE1_ASSISTANT,
                token_count=get_token_count(_CASE1_ASSISTANT),
                model_id=_MODEL_ID
            ),
            Message(agent_id="react",
                message=ChatCompletionToolMessage(
                    role="tool",
                    content="mock_tool execution_error: Execution failed",
                    tool_call_id="1234"
                ),
                model_id=_MODEL_ID,
                token_count=get_token_count(ChatCompletionToolMessage(
                    role="tool",
                    content="mock_tool execution_error: Execution failed",
                    tool_call_id="1234"
                ))
            )
        ],
        "expected_events": [
            ChatCompletionEvent(
                session_id=DUMMY_SESSION_ID,
                response_id="resp-case3",
                message=_CASE1_ASSISTANT,
            ),
            ToolCallEvent(
                session_id=DUMMY_SESSION_ID,
                call_id="1234",
                name=MockTool.name,
                args=MockIn(val=1)
            ),
            ToolErrorEvent(
                session_id=DUMMY_SESSION_ID,
                failure=ToolErrorFailure.EXECUTION_ERROR,
                call_id="1234",
                name=MockTool.name,
                error="Execution failed"
            ),
            StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")
        ]
    },

    # Case 4
    # The model generates reasoning and then normal text, than the agent stops.
    # We expect that:
    # * the conversation contains Assistant message.
    # * the client gets a single ChatCompletionEvent (carrying both content and
    #   reasoning_content) -> StopEvent.
    {
        "session_id": "case_4",
        "user_message": _USER_MESSAGE["content"],
        "events": [
            ChatCompletionEvent(
                session_id=DUMMY_SESSION_ID,
                response_id="resp-case4",
                message=_CASE4_ASSISTANT,
            ),
            StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")
        ],
        "persisted_messages": [
            Message(agent_id="react", message=_USER_MESSAGE, token_count=_USER_MESSAGE_TOKENS),
            Message(
                agent_id="react",
                message=_CASE4_ASSISTANT,
                token_count=get_token_count(_CASE4_ASSISTANT),
                model_id=_MODEL_ID
            ),
        ],
        "expected_events": [
            ChatCompletionEvent(
                session_id=DUMMY_SESSION_ID,
                response_id="resp-case4",
                message=_CASE4_ASSISTANT,
            ),
            StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")
        ]
    },

    # Case 5
    # The agent loop raises an exception, the runner fails gracefully by
    # yielding a StopEvent with StopReason.QUERY_ERROR.
    {
        "session_id": "case_5",
        "user_message": _USER_MESSAGE["content"],
        "events": RuntimeError("The model provider cockblocked us again..."),
        "persisted_messages": [
            Message(agent_id="react", message=_USER_MESSAGE, token_count=_USER_MESSAGE_TOKENS),
        ],
        "expected_events": [
            StopEvent(
                session_id=DUMMY_SESSION_ID,
                issuer="agent",
                reason=StopReason.QUERY_ERROR
            )
        ]
    }
]


@pytest.mark.parametrize("test_case", _RUNNER_RUN_TEST_CASES)
def test_agent_runner_run(test_case, monkeypatch, register_mock_tool):
    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="agent_loop_sync",
        value=functools.partial(mock_agent_loop_sync, mock_events=test_case["events"])
    )

    # note: here for simplicity we are using the SessionStore instead of mocking
    # it, this test will likely change in the future, when the store will implement 
    # persistence.
    conversation_store = get_session_store()
    conv = conversation_store.create_session()

    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool])
    )

    expected_events = test_case["expected_events"]
    event_stream = agent.run(
        user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content=test_case["user_message"])
    )
    for idx, event in enumerate(event_stream):
        assert_events_equal(event, expected_events[idx])

    expected_messages = test_case["persisted_messages"]
    conv = conversation_store.get_session_by_uuid(conv.uuid)

    for expected, persisted in zip(expected_messages, conv.messages[1:]):
        assert persisted == expected


@pytest.mark.parametrize("test_case", _RUNNER_RUN_TEST_CASES)
async def test_agent_runner_arun_persists_events(test_case, monkeypatch, register_mock_tool):
    # every event the client receives is also written to the event store, and the
    # user turn is persisted ahead of them (via `_append_user_message`).
    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="agent_loop",
        value=functools.partial(mock_agent_loop, mock_events=test_case["events"])
    )

    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool])
    )

    async for _ in agent.arun(user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content=test_case["user_message"])):
        pass

    expected_events = [UserMessageEvent(session_id=DUMMY_SESSION_ID, content=test_case["user_message"])] + test_case["expected_events"]
    persisted_events = agent._store.get_events_by_uuid(conv.uuid)
    assert_event_lists_equal(persisted_events, expected_events)


# --- send / drain (arun) -----------------------------------------------------
# `send` enqueues a user message mid-run; the runner drains it only once there
# are no pending tool calls (an assistant tool-call message must be immediately
# followed by its tool result). If the drain happens after a StopEvent, the
# agent loop restarts to process the new turn.


async def test_agent_runner_send_drains_after_stop_and_restarts(monkeypatch, register_mock_tool):
    call_state = {"calls": 0}

    async def _orch(state, **kwargs):
        state["calls"] += 1
        yield StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")

    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="agent_loop",
        value=functools.partial(_orch, call_state),
    )

    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool]),
    )

    sent = False
    async for event in agent.arun(user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content="start")):
        if isinstance(event, StopEvent) and not sent:
            # queue a follow-up: it drains after this stop and restarts the loop.
            assert agent.send(UserMessageEvent(session_id=DUMMY_SESSION_ID, content="follow up")) is True
            sent = True

    # the agent loop ran twice: once for the initial turn, once for the drained
    # follow-up message.
    assert call_state["calls"] == 2

    conv = get_session_store().get_session_by_uuid(conv.uuid)
    user_contents = [m.message.get("content") for m in conv.messages if m.message.get("role") == "user"]
    assert user_contents == ["start", "follow up"]

    persisted = agent._store.get_events_by_uuid(conv.uuid)
    assert any(isinstance(e, UserMessageEvent) and e.content == "follow up" for e in persisted)


async def test_agent_runner_send_preserves_ordering_under_pending_tool_calls(
    monkeypatch, register_mock_tool
):
    # a queued message must not slip between an assistant tool-call and its tool
    # result: the drain waits until pending tool calls reach zero.
    call_state = {"calls": 0}

    async def _orch(state, **kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            yield ChatCompletionEvent(
                session_id=DUMMY_SESSION_ID,
                response_id="resp-ordering",
                message=ChatCompletionAssistantMessage(
                    role="assistant",
                    content="working",
                    tool_calls=[
                        ChatCompletionAssistantToolCall(
                            type="function",
                            id="1",
                            function=ChatCompletionToolCallFunctionChunk(
                                name=MockTool.name,
                                arguments=MockIn(val=1).model_dump_json(),
                            ),
                        )
                    ],
                ),
            )
            yield ToolResultEvent(
                session_id=DUMMY_SESSION_ID,
                call_id="1", name=MockTool.name, args=MockIn(val=1), result=MockOut(val=1)
            )
            yield StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")
        else:
            yield StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")

    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="agent_loop",
        value=functools.partial(_orch, call_state),
    )

    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool]),
    )

    sent = False
    async for event in agent.arun(user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content="start")):
        # send while a tool call is still pending (right after the assistant text)
        if isinstance(event, ChatCompletionEvent) and not sent:
            assert agent.send(UserMessageEvent(session_id=DUMMY_SESSION_ID, content="mid")) is True
            sent = True

    conv = get_session_store().get_session_by_uuid(conv.uuid)
    roles = [m.message["role"] for m in conv.messages]
    # system, user(start), assistant(tool call), tool(result), user(mid)
    assert roles == ["system", "user", "assistant", "tool", "user"]
    assert conv.messages[-1].message["content"] == "mid"


async def test_agent_runner_send_then_stop_drops_pending_message(monkeypatch, register_mock_tool):
    # user sends then immediately stops: the stop wins, the enqueued message is
    # discarded, and a user-issued StopEvent is persisted.
    async def _orch(**kwargs):
        yield ChatCompletionEvent(
            session_id=DUMMY_SESSION_ID,
            response_id="resp-a",
            message=ChatCompletionAssistantMessage(role="assistant", content="a"),
        )
        yield StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")

    monkeypatch.setattr(target=ai_ops.core.runner, name="agent_loop", value=_orch)

    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool]),
    )

    async for event in agent.arun(user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content="start")):
        if isinstance(event, ChatCompletionEvent):
            assert agent.send(UserMessageEvent(session_id=DUMMY_SESSION_ID, content="ghost")) is True
            agent.stop()

    assert agent._pending_message is None

    conv = get_session_store().get_session_by_uuid(conv.uuid)
    user_contents = [m.message.get("content") for m in conv.messages if m.message.get("role") == "user"]
    assert "ghost" not in user_contents

    persisted = agent._store.get_events_by_uuid(conv.uuid)
    # the user-stop persists a StopEvent(issuer="user")...
    assert any(isinstance(e, StopEvent) and e.issuer == "user" for e in persisted)
    # ...and the discarded message never reaches the event store.
    assert not any(isinstance(e, UserMessageEvent) and e.content == "ghost" for e in persisted)


# --- confirmation wiring (arun)
# A stand-in agent loop that actually exercises the injected `confirm`
# callback: it yields a confirmation request, awaits the decision, then reports
# either the executed result or the not-admitted result.
async def _confirming_agent_loop(*, tools, confirm, **kwargs):
    call = ToolCallEvent(
        session_id=DUMMY_SESSION_ID,
        call_id="c1", name=MockConfirmTool.name,
        args=MockIn(val=5), requires_confirmation=True
    )
    yield call

    approved = await confirm(call)
    tool = tools[MockConfirmTool.name]
    result = tool(MockIn(val=5)) if approved else tool.not_admitted_result(MockIn(val=5))

    yield ToolResultEvent(
        session_id=DUMMY_SESSION_ID,
        call_id="c1", name=MockConfirmTool.name, args=MockIn(val=5), result=result
    )
    yield StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")


async def test_agent_runner_arun_confirm_approved(monkeypatch, register_mock_confirm_tool):
    monkeypatch.setattr(
        target=ai_ops.core.runner, name="agent_loop", value=_confirming_agent_loop
    )

    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockConfirmTool])
    )

    results = []
    async for event in agent.arun(user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content="Hello"), mode=AgentMode.SUPERVISED):
        if isinstance(event, ToolCallEvent) and event.requires_confirmation:
            # reply inline: the future is resolved before arun asks agent loop
            # for the next event, so the awaited `confirm` returns immediately.
            agent.confirm(ToolConfirmationEvent(session_id=DUMMY_SESSION_ID, call_id=event.call_id, approved=True))
        if isinstance(event, ToolResultEvent):
            results.append(event.result)

    assert results == [MockOut(val=5)]
    # tightened contract: confirmation state is released once the call resolves,
    # so nothing lingers to leak futures or blocked-call entries.
    assert agent._confirmations == {}
    assert agent._blocked_calls == []


async def test_agent_runner_arun_confirm_denied(monkeypatch, register_mock_confirm_tool):
    monkeypatch.setattr(
        target=ai_ops.core.runner, name="agent_loop", value=_confirming_agent_loop
    )

    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockConfirmTool])
    )

    results = []
    async for event in agent.arun(user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content="Hello"), mode=AgentMode.SUPERVISED):
        if isinstance(event, ToolCallEvent) and event.requires_confirmation:
            agent.confirm(ToolConfirmationEvent(session_id=DUMMY_SESSION_ID, call_id=event.call_id, approved=False))
        if isinstance(event, ToolResultEvent):
            results.append(event.result)

    assert results == [MockOut(val=NOT_ADMITTED_VAL)]
    # tightened contract: a denied call cleans up just like an approved one.
    assert agent._confirmations == {}
    assert agent._blocked_calls == []


async def test_agent_runner_arun_confirm_timeout(monkeypatch, register_mock_confirm_tool):
    # never call agent.confirm -> the confirm callback times out and the call is
    # treated as denied (not executed).
    monkeypatch.setattr(
        target=ai_ops.core.runner, name="agent_loop", value=_confirming_agent_loop
    )

    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockConfirmTool], confirmation_timeout_s=0.05)
    )

    results = []
    async for event in agent.arun(user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content="Hello"), mode=AgentMode.SUPERVISED):
        if isinstance(event, ToolResultEvent):
            results.append(event.result)

    assert results == [MockOut(val=NOT_ADMITTED_VAL)]
    # tightened contract: a timed-out confirmation also releases its resources
    # (the `finally` in `_confirm` runs even on `TimeoutError`).
    assert agent._confirmations == {}
    assert agent._blocked_calls == []


# --- tightened contracts -----------------------------------------------------
# The following tests exercise the guards added to `AgentRunner`:
#   * `arun` may only drive one agent loop at a time (`_running`).
#   * `send` cannot be spammed while a message is still pending.
#   * `confirm` refuses call ids that were never blocked, so it never allocates
#     a confirmation future that nothing will ever resolve.


async def test_agent_runner_arun_rejects_concurrent_call(monkeypatch, register_mock_tool):
    # A runner is tied to one conversation and runs a single agent loop at a
    # time: while a run is in flight, a second `arun` must raise.
    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="agent_loop",
        value=functools.partial(
            mock_agent_loop, mock_events=[StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done")]
        )
    )

    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool])
    )

    # first call sets `_running` (synchronously, before iteration begins)
    event_stream = agent.arun(user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content="Hello"))
    assert agent.running is True

    with pytest.raises(RuntimeError):
        agent.arun(user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content="Again"))

    # draining the first run releases the guard so the runner can be reused
    async for _ in event_stream:
        pass
    assert agent.running is False


def test_agent_runner_send_rejected_when_not_running(register_mock_tool):
    # `send` only enqueues while a run is active; otherwise there is nothing to
    # deliver the message to.
    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool])
    )

    assert agent.send(UserMessageEvent(session_id=DUMMY_SESSION_ID, content="nobody home")) is False

# TODO: this tests below could be parametrized AND should test `send` doesn't break ordering.
async def test_agent_runner_send_not_spammable(monkeypatch, register_mock_tool):
    # Only one message may be pending at a time: the first `send` is accepted and
    # locks out further sends until the runner processes an event.
    send_events = [
        ChatCompletionEvent(session_id=DUMMY_SESSION_ID, response_id="resp-a",
                            message=ChatCompletionAssistantMessage(role="assistant", content="a")),
        ChatCompletionEvent(session_id=DUMMY_SESSION_ID, response_id="resp-b",
                            message=ChatCompletionAssistantMessage(role="assistant", content="b")),
        StopEvent(session_id=DUMMY_SESSION_ID, issuer="agent", reason="done"),
    ]
    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="agent_loop",
        value=functools.partial(mock_agent_loop, mock_events=send_events)
    )

    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool])
    )

    event_stream = agent.arun(user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content="Hello"))

    assert agent.send(UserMessageEvent(session_id=DUMMY_SESSION_ID, content="first")) is True   # accepted, locks
    assert agent.send(UserMessageEvent(session_id=DUMMY_SESSION_ID, content="spam")) is False   # rejected
    assert agent.send(UserMessageEvent(session_id=DUMMY_SESSION_ID, content="spam")) is False   # still rejected

    # once the runner processes an event the lock is released and `send` is
    # accepted again (at most once more, then re-locked).
    accepted_again = False
    async for _ in event_stream:
        if agent.send(UserMessageEvent(session_id=DUMMY_SESSION_ID, content="later")):
            accepted_again = True
            break
    assert accepted_again is True

    # draining the run leaves the runner idle, so `send` is refused again
    async for _ in event_stream:
        pass
    assert agent.send(UserMessageEvent(session_id=DUMMY_SESSION_ID, content="done")) is False


def test_agent_runner_confirm_unknown_call_id_raises(register_mock_confirm_tool):
    # Confirming a call that was never blocked must raise and, crucially, must
    # not allocate a confirmation future that would never be resolved.
    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockConfirmTool])
    )

    with pytest.raises(RuntimeError):
        agent.confirm(ToolConfirmationEvent(session_id=DUMMY_SESSION_ID, call_id="never-blocked", approved=True))

    assert agent._confirmations == {}
    assert agent._blocked_calls == []


async def test_agent_runner_confirm_stale_call_raises(monkeypatch, register_mock_confirm_tool):
    # After a blocked call has been resolved it is removed from the blocked set,
    # so a late/duplicate `confirm` for the same id raises instead of resurrecting
    # a resolved call.
    monkeypatch.setattr(
        target=ai_ops.core.runner, name="agent_loop", value=_confirming_agent_loop
    )

    conv = get_session_store().create_session()
    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockConfirmTool])
    )

    call_id = None
    async for event in agent.arun(
        user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content="Hello"), mode=AgentMode.SUPERVISED
    ):
        if isinstance(event, ToolCallEvent) and event.requires_confirmation:
            call_id = event.call_id
            agent.confirm(ToolConfirmationEvent(session_id=DUMMY_SESSION_ID, call_id=call_id, approved=True))
        if isinstance(event, ToolResultEvent):
            # the call has already resolved and been cleaned up
            with pytest.raises(RuntimeError):
                agent.confirm(ToolConfirmationEvent(session_id=DUMMY_SESSION_ID, call_id=call_id, approved=True))

    assert call_id is not None
    assert agent._confirmations == {}
    assert agent._blocked_calls == []


@pytest.mark.parametrize("test_case", _RUNNER_RUN_TEST_CASES)
async def test_agent_runner_arun(test_case, monkeypatch, register_mock_tool):
    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="agent_loop",
        value=functools.partial(mock_agent_loop, mock_events=test_case["events"])
    )

    conversation_store = get_session_store()
    conv = conversation_store.create_session()

    agent = AgentRunner(
        session_id=conv.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool])
    )

    expected_events = test_case["expected_events"]
    event_stream = agent.arun(
        user_message=UserMessageEvent(session_id=DUMMY_SESSION_ID, content=test_case["user_message"])
    )
    idx = 0
    async for event in event_stream:
        assert_events_equal(event, expected_events[idx])
        idx += 1

    expected_messages = test_case["persisted_messages"]
    conv = conversation_store.get_session_by_uuid(conv.uuid)

    for expected, persisted in zip(expected_messages, conv.messages[1:]):
        assert persisted == expected


def _mock_event_sequence(session_id):
    return [
        ChatCompletionEvent(
            session_id=session_id,
            response_id="123",
            message={
                "role": "assistant",
                "content": "wassup",
                "tool_calls": [
                    {
                        "type": "function",
                        "id": "1",
                        "function": {
                            "name": MockTool.name,
                            "arguments": MockIn(val=1).model_dump_json()
                        }
                    },
                    {
                        "type": "function",
                        "id": "2",
                        "function": {
                            "name": MockTool.name,
                            "arguments": MockIn(val=2).model_dump_json()
                        }
                    }
                ]
            }
        ),
        ToolCallEvent(
            session_id=session_id, call_id="1", 
            name=MockTool.name, args=MockIn(val=1)
        ),
        ToolResultEvent(
            session_id=session_id, call_id="1", 
            name=MockTool.name, args=MockIn(val=1), result=MockOut(val=1) 
        ),
        ToolCallEvent(
            session_id=session_id, call_id="2", 
            name=MockTool.name, args=MockIn(val=2)
        ),
        ToolResultEvent(
            session_id=session_id, call_id="2", 
            name=MockTool.name, args=MockIn(val=2), result=MockOut(val=2) 
        )
    ]


async def test_runner_resume(monkeypatch, register_mock_tool):
    store = get_session_store(strategy=StorageStrategy.IN_MEMORY)
    session = store.create_session()

    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="agent_loop",
        value=functools.partial(
            mock_agent_loop, 
            mock_events=_mock_event_sequence(session.uuid)
        )
    )

    user_message = UserMessageEvent(session_id=session.uuid, content="dumbass bugs")

    runner = AgentRunner(
        session_id=session.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool])
    )
    
    async for _ in runner.arun(user_message):
        pass

    runner.stop()
    expected = [
        'user_message', 'chat_completion', 
        'tool_call', 'tool_result', 
        'tool_call', 'tool_result'
    ]
    assert expected == [str(event.kind) for event in session.events], \
        "Not even close to something that works lol"

    async for _ in runner.arun(user_message):
        pass
    
    runner.stop()
    expected.extend(expected)
    assert expected == [str(event.kind) for event in session.events], \
        "runner stops immediately after a single event"


def test_runner_sync_resume(monkeypatch, register_mock_tool):
    store = get_session_store(strategy=StorageStrategy.IN_MEMORY)
    session = store.create_session()

    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="agent_loop_sync",
        value=functools.partial(
            mock_agent_loop_sync, 
            mock_events=_mock_event_sequence(session.uuid)
        )
    )

    user_message = UserMessageEvent(session_id=session.uuid, content="dumbass bugs")

    runner = AgentRunner(
        session_id=session.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool])
    )
    
    for _ in runner.run(user_message):
        pass

    runner.stop()
    expected = [
        'user_message', 'chat_completion', 
        'tool_call', 'tool_result', 
        'tool_call', 'tool_result'
    ]
    assert expected == [str(event.kind) for event in session.events], \
        "Not even close to something that works lol"

    for _ in runner.run(user_message):
        pass
    
    runner.stop()
    expected.extend(expected)
    assert expected == [str(event.kind) for event in session.events], \
        "runner stops immediately after a single event"


# when stop is issued mid turn and the agent made tool calls the resulting 
# session should (1) be in valid chat completion format (2) events should 
# be consistent for resume
async def test_runner_stop_valid_chat_completion(monkeypatch, register_mock_tool):
    from ai_ops.core.conversation import is_valid_context
    store = get_session_store(strategy=StorageStrategy.IN_MEMORY)
    session = store.create_session()

    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="agent_loop",
        value=functools.partial(
            mock_agent_loop,
            mock_events=_mock_event_sequence(session.uuid)
        )
    )

    user_message = UserMessageEvent(session_id=session.uuid, content="asd")

    runner = AgentRunner(
        session_id=session.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool])
    )

    async for event in runner.arun(user_message):
        if isinstance(event, ToolCallEvent):
            runner.stop()
    
    expected_roles = [
        'system', 'user', 'assistant', 'tool', 'tool'
    ]
    assert expected_roles == [msg.message['role'] for msg in session.messages], \
        "missing messages after stop"

    valid, err = is_valid_context(session.messages)
    assert valid, err
    
    expected_events = [
        'user_message', 'chat_completion', 
        'tool_call', 'tool_error', 
        'tool_call', 'tool_error', 'stop'
    ]
    assert expected_events == [str(event.kind) for event in session.events], \
        "inconsistent events when stop is issued mid-turn"


def test_runner_sync_stop_valid_chat_completion(monkeypatch, register_mock_tool):
    from ai_ops.core.conversation import is_valid_context
    store = get_session_store(strategy=StorageStrategy.IN_MEMORY)
    session = store.create_session()

    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="agent_loop_sync",
        value=functools.partial(
            mock_agent_loop_sync,
            mock_events=_mock_event_sequence(session.uuid)
        )
    )

    user_message = UserMessageEvent(session_id=session.uuid, content="asd")

    runner = AgentRunner(
        session_id=session.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[MockTool])
    )

    for event in runner.run(user_message):
        if isinstance(event, ToolCallEvent):
            runner.stop()
    
    print(
        "\n"+
        'DEBUG'.center(100, '=') +
        f"\n{[msg.message['role'] for msg in session.messages]}"
    )

    expected_roles = [
        'system', 'user', 'assistant', 'tool', 'tool'
    ]
    assert expected_roles == [msg.message['role'] for msg in session.messages], \
        "missing messages after stop"

    valid, err = is_valid_context(session.messages)
    assert valid, err
    
    expected_events = [
        'user_message', 'chat_completion', 
        'tool_call', 'tool_error', 
        'tool_call', 'tool_error', 'stop'
    ]
    assert expected_events == [str(event.kind) for event in session.events], \
        "inconsistent events when stop is issued mid-turn"


_LOAD_SKILL_DYNAMIC_TESTS = [
    {
        "name": "DropLoadSkillOnEmptySkillRegistry",
        "available_skills": None,
        "expected": False
    },
    {
        "name": "LoadSkillKept",
        "available_skills": {
            "skill_a": Skill(name="skill_a", description="Agagagaga", content="Gagaga")
        },
        "expected": True
    }
]

@pytest.mark.parametrize("test_case", _LOAD_SKILL_DYNAMIC_TESTS)
def test_skill_tool_dynamic_inclusion(test_case, monkeypatch):
    from test.core.mocks.skill_registry import MockSkillRegistry, get_mock_skill_registry

    monkeypatch.setattr(
        target=ai_ops.core.runner,
        name="get_skill_registry",
        value=functools.partial(
            get_mock_skill_registry,
            available_skills=test_case["available_skills"]
        )
    )

    store = get_session_store(strategy=StorageStrategy.IN_MEMORY)
    session = store.create_session()
    
    runner = AgentRunner(
        session_id=session.uuid,
        client=mock_inference_client,
        config=AgentConfig(tools=[LoadSkill])
    )

    assert (LoadSkill.name in runner.tools) == test_case["expected"]


