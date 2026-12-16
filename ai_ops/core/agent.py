# Agent Orchestrator Implementation
import asyncio
from collections.abc import AsyncIterator, Iterator

from ai_ops.core.context import ContextTransform, build_context
from ai_ops.core.llm import InferenceClient, aquery, query
from ai_ops.core.log import get_logger
from ai_ops.core.loop_detector import LoopDetector, apply_loop_detection
from ai_ops.core.schema import (
    AgentMode,
    ChatCompletionEvent,
    ConfirmCallback,
    Event,
    StopEvent,
    StopReason,
    ToolCallEvent,
    ToolErrorEvent,
    ToolErrorFailure,
    ToolResultEvent,
)
from ai_ops.core.storage import Session
from ai_ops.core.tools import StopTool, Tool, validate_tool_call

_logger = get_logger(__name__)

DEFAULT_ITERATION_LIMIT = {AgentMode.SUPERVISED: 30, AgentMode.UNSUPERVISED: 60}

def tool_calls_is_empty(tool_calls):
    return tool_calls is None or (isinstance(tool_calls, list) and len(tool_calls) == 0)


def agent_loop_sync(
    client: InferenceClient,
    session: Session,
    tools: dict[str, Tool],
    context_transforms: list[ContextTransform] | None = None,
    mode: AgentMode = AgentMode.SUPERVISED,
    max_iterations: int | None = None
) -> Iterator[Event]:
    turn_limit = max_iterations if max_iterations else DEFAULT_ITERATION_LIMIT[mode]
    agent_tools = [tool.serialize() for tool in tools.values()]
    agent_tools.append(StopTool().serialize())
    loop_detector = LoopDetector()

    turn, stop_called = 0, False
    while turn < turn_limit and not stop_called:
        _logger.info("session_id=%s turn=%s", session.uuid, turn)

        context = build_context(messages=session.messages, context_transforms=context_transforms)
        try:
            response = query(
                client=client, 
                messages=[m.message for m in context], 
                tools=agent_tools,
            )
        except RuntimeError as query_err:
            _logger.error("session_id=%s %s: %s", session.uuid, StopReason.QUERY_ERROR, str(query_err))
            yield StopEvent(session_id=session.uuid, issuer="agent", reason=StopReason.QUERY_ERROR)
            stop_called = True
            break
        
        yield ChatCompletionEvent.from_model_response(
            session_id=session.uuid, 
            response=response
        )

        response_message = response.choices[0].message
        tool_calls = response_message.tool_calls
        if tool_calls_is_empty(tool_calls):
            _logger.debug("session_id=%s %s", session.uuid, StopReason.EMPTY_TOOLS)
            yield StopEvent(session_id=session.uuid, issuer="agent", reason=StopReason.EMPTY_TOOLS)
            stop_called = True
            break

        for tool_call in tool_calls:
            _logger.debug(
                "session_id=%s model=%s tool_call=%s",
                session.uuid, response.model, tool_call.model_dump_json()
            )
            
            tool_name = tool_call.function.name
            
            if tool_name == StopTool.name:
                reason = StopTool.get_input_schema().model_validate_json(tool_call.function.arguments)
                # carry the stop tool_call id so the runner can persist the
                # synthetic tool result that answers it (keeps the trajectory
                # resumable, see AgentRunner._stop_to_message).
                yield StopEvent(
                    session_id=session.uuid,
                    issuer="agent", 
                    reason=reason.reason, 
                    call_id=tool_call.id
                )
                stop_called = True
                break
            
            tool, args = validate_tool_call(available_tools=tools, tool_call=tool_call)
            if tool is None:
                error_msg = args
                _logger.error(
                    "model=%s tool_error=%s",
                    response.model, f"\"{error_msg}\""
                )

                yield ToolErrorEvent(
                    session_id=session.uuid,
                    failure=ToolErrorFailure.VALIDATION_ERROR,
                    call_id=tool_call.id,
                    name=tool_name,
                    error=error_msg
                )
                continue

            # note: here we don't evaluate policy, at least for now
            yield ToolCallEvent(
                session_id=session.uuid, 
                call_id=tool_call.id, 
                name=tool_name, args=args
            )
            try:
                tool_result = tool(args)
                apply_loop_detection(
                    detector=loop_detector, 
                    tool=tool, turn=turn, 
                    args=args, result=tool_result
                )
                yield ToolResultEvent(
                    session_id=session.uuid,
                    call_id=tool_call.id, 
                    name=tool_name, args=args, 
                    result=tool_result
                )
            except Exception as tool_failure:
                yield ToolErrorEvent(
                    session_id=session.uuid,
                    failure=ToolErrorFailure.EXECUTION_ERROR,
                    call_id=tool_call.id,
                    name=tool_name,
                    error=str(tool_failure)
                )

        turn += 1

    if not stop_called:
        yield StopEvent(session_id=session.uuid, issuer="agent", reason=StopReason.MAX_TURNS)


async def agent_loop(
    client: InferenceClient,
    session: Session,
    tools: dict[str, Tool],
    context_transforms: list[ContextTransform] | None = None,
    mode: AgentMode = AgentMode.SUPERVISED,
    max_iterations: int | None = None,
    confirm: ConfirmCallback | None = None,
) -> AsyncIterator[Event]:
    turn_limit = max_iterations if max_iterations else DEFAULT_ITERATION_LIMIT[mode]
    agent_tools = [tool.serialize() for tool in tools.values()]
    agent_tools.append(StopTool().serialize())
    loop_detector = LoopDetector()

    turn, stop_called = 0, False
    while turn < turn_limit and not stop_called:
        _logger.info("session_id=%s turn=%s", session.uuid, turn)

        context = build_context(messages=session.messages, context_transforms=context_transforms)
        try:
            response = await aquery(
                client=client,
                messages=[m.message for m in context],
                tools=agent_tools,
            )
        except RuntimeError as query_err:
            _logger.error("session_id=%s %s: %s", session.uuid, StopReason.QUERY_ERROR, str(query_err))
            yield StopEvent(session_id=session.uuid, issuer="agent", reason=StopReason.QUERY_ERROR)
            stop_called = True
            break

        yield ChatCompletionEvent.from_model_response(
            session_id=session.uuid, 
            response=response
        )
        
        tool_calls = response.choices[0].message.tool_calls
        if tool_calls_is_empty(tool_calls):
            _logger.debug("session_id=%s %s", session.uuid, StopReason.EMPTY_TOOLS)
            yield StopEvent(session_id=session.uuid, issuer="agent", reason=StopReason.EMPTY_TOOLS)
            stop_called = True
            break
        
        for tool_call in tool_calls:
            _logger.debug(
                "session_id=%s model=%s tool_call=%s",
                session.uuid, response.model, tool_call.model_dump_json()
            )

            tool_name = tool_call.function.name

            if tool_name == StopTool.name:
                reason = StopTool.get_input_schema().model_validate_json(tool_call.function.arguments)
                yield StopEvent(
                    session_id=session.uuid,
                    issuer="agent", 
                    reason=reason.reason, 
                    call_id=tool_call.id
                )
                stop_called = True
                break

            tool, args = validate_tool_call(available_tools=tools, tool_call=tool_call)
            if tool is None:
                error_msg = args
                _logger.error(
                    "Invalid tool call model=%s tool_error=%s", 
                    response.model, f"\"{error_msg}\""
                )

                yield ToolErrorEvent(
                    session_id=session.uuid,
                    failure=ToolErrorFailure.VALIDATION_ERROR,
                    call_id=tool_call.id,
                    name=tool_name,
                    error=error_msg
                )
                continue

            # admission: `evaluate` decides whether the call is blocked. A blocked
            # call is not executed in UNSUPERVISED; in SUPERVISED the user is asked
            # to confirm (the injected `confirm` awaits the decision, applying its
            # own timeout policy). A not-executed call still reports a result so
            # the conversation stays well-formed.
            blocked = tool.evaluate(args)
            will_confirm = blocked and mode == AgentMode.SUPERVISED
            tool_call_event = ToolCallEvent(
                session_id=session.uuid,
                call_id=tool_call.id, name=tool_name, args=args,
                requires_confirmation=will_confirm
            )
            yield tool_call_event

            if blocked:
                approved = False
                if will_confirm and confirm is not None:
                    approved = await confirm(tool_call_event)
                if not approved:
                    yield ToolResultEvent(
                        session_id=session.uuid,
                        call_id=tool_call.id, name=tool_name, args=args,
                        result=tool.not_admitted_result(args)
                    )
                    continue

            try:
                # tools are synchronous and may block (ex. Terminal waits on a
                # subprocess up to MAX_COMMAND_TIMEOUT_S); run off the event loop
                # so a blocking tool doesn't freeze the whole loop (and with it
                # every other conversation and the stop/confirm endpoints).
                tool_result = await asyncio.to_thread(tool, args)
                apply_loop_detection(
                    detector=loop_detector, 
                    tool=tool, turn=turn, 
                    args=args, result=tool_result
                )
                yield ToolResultEvent(
                    session_id=session.uuid,
                    call_id=tool_call.id, 
                    name=tool_name, args=args, 
                    result=tool_result
                )
            except Exception as tool_failure:
                yield ToolErrorEvent(
                    session_id=session.uuid,
                    failure=ToolErrorFailure.EXECUTION_ERROR,
                    call_id=tool_call.id,
                    name=tool_name,
                    error=str(tool_failure)
                )

        turn += 1
    
    if not stop_called:
        yield StopEvent(session_id=session.uuid, issuer="agent", reason=StopReason.MAX_TURNS)
