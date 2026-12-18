import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ai_ops.config import (
    BASE_AGENT_ID,
    CONFIRMATION_TIMEOUT_S,
)
from ai_ops.core.agent import DEFAULT_ITERATION_LIMIT, agent_loop, agent_loop_sync
from ai_ops.core.context import (
    DEFAULT_CONTEXT_TRANSFORMS,
    ContextTransformRegistry,
    ContextTransformSettings,
    ContextTransformType,
)
from ai_ops.core.conversation import Message, get_token_count, is_valid_context
from ai_ops.core.llm import InferenceClient
from ai_ops.core.log import get_logger
from ai_ops.core.prompt import get_prompt
from ai_ops.core.schema import (
    AgentMode,
    ChatCompletionEvent,
    Event,
    StopEvent,
    StopReason,
    ToolCallEvent,
    ToolConfirmationEvent,
    ToolErrorEvent,
    ToolErrorFailure,
    ToolResultEvent,
    UserMessageEvent,
)
from ai_ops.core.storage import Session, get_session_store
from ai_ops.core.tools import (
    DEFAULT_TOOLS,
    CommandAdmissionPolicy,
    LoadSkill,
    Noop,
    StopTool,
    Tool,
    ToolContext,
    ToolRegistry,
    WhiteboardWrite,
    get_skill_registry,
    replay_whiteboard,
    validate_tool_call,
)
from ai_ops.core.tools.terminal.policy import COMMAND_POLICY_REGISTRY

_logger = get_logger(__name__)


@dataclass
class AgentConfig:
    agent_id: str = BASE_AGENT_ID
    """Agent identifier. Has to be a valid prompt id in the registry (see `ai_ops.core.prompt`)."""

    tools: list[type[Tool]] = field(default_factory=list)
    """Agent tools, classes not instances."""

    confirmation_timeout_s: float = CONFIRMATION_TIMEOUT_S
    """Time before the execution of tool that requires confirmation is automatically denied."""

    context_transforms: tuple[ContextTransformSettings] = field(default_factory=tuple)
    """Transformations applied to agent context at each turn."""

    command_policies: tuple[CommandAdmissionPolicy] = field(default_factory=tuple)
    """Only applies if `Terminal` tool is supplied."""

    prompt_extension: str | None = None
    """Optional instructions appended to the system prompt (useful for benchmarks)."""


class AgentSpec(BaseModel):
    """User-facing configuration for an AI-OPS agent."""
    model_config = ConfigDict(extra="forbid")

    tools: list[str] = Field(default=[tool.name for tool in DEFAULT_TOOLS])

    command_admission_policies: dict[str, dict] = Field(default_factory=dict)

    confirmation_timeout_s: float = Field(default=CONFIRMATION_TIMEOUT_S)

    context_transforms: list[dict] = Field(default=[
        {"kind": ctx_settings.kind, "config": ctx_settings.config} 
        for ctx_settings in DEFAULT_CONTEXT_TRANSFORMS
    ])
    
    prompt_extension: str | None = None

    # note: for now agent_id is not exposed 
    def build_config(self) -> AgentConfig:
        """
        Builds AgentConfig from the user specification.
        :raises ValueError: 
        """
        tools = []
        for tool_name in self.tools:
            tool_spec = ToolRegistry.get(tool_name)
            if tool_spec is None:
               raise ValueError(f"Tool \"{tool_name}\" is not registered (see ai_ops.core.tools.register_tool).")
            tools.append(tool_spec.tool)

        admission_policies = []
        for policy_name, policy_params in self.command_admission_policies.items():
            policy_cls = COMMAND_POLICY_REGISTRY.get(policy_name)
            if policy_cls is None:
                raise ValueError(f"Policy \"{policy_name}\" doesn't exist")

            try:
                admission_policies.append(policy_cls(**policy_params))
            except Exception as err:
                raise ValueError(f"Invalid parameters for \"{policy_name}\": {err}")
        
        # resolve client-provided [{"kind": "...", "config": {...}}] 
        # to concrete ContextTransformSettings.
        context_transforms = []
        for raw in self.context_transforms:
            kind_value = raw.get("kind")
            try:
                kind = ContextTransformType(kind_value)
            except ValueError:
                raise ValueError(f"Unknown context transform kind: {kind_value!r}")

            ctx_cls = ContextTransformRegistry[kind]
            config_cls = ctx_cls.config_schema()

            try:
                if config_cls is None:
                    settings = ContextTransformSettings(kind=kind)
                else:
                    settings = ContextTransformSettings(
                        kind=kind,
                        config=config_cls.model_validate(raw.get("config") or {})
                    )
            except ValidationError as verr:
                raise ValueError(f"Invalid config for context transform \"{kind}\": {verr}")

            context_transforms.append(settings)
       
        return AgentConfig(
            tools=tools,
            confirmation_timeout_s=self.confirmation_timeout_s,
            command_policies=tuple(admission_policies),
            context_transforms=tuple(context_transforms),
            prompt_extension=self.prompt_extension
        )

class AgentRunner:
    """
    `AgentRunner` separates the client from the agent loop implementation.
    It holds the agent state for a given conversation.
    """
    def __init__(
        self,
        session_id: str,
        client: InferenceClient,
        config: AgentConfig,
        is_new_conversation: bool = True,
        extra_tool_ctx: dict[str, Any] | None = None
    ):
        _logger.debug(
            "Initalizing AgentRunner session_id=%s is_new_conversation=%s",
            session_id, is_new_conversation
        )
        self.agent_config = config
        self.session_id = session_id
        self.client = client
        self._store = get_session_store()

        if is_new_conversation:
            # note: the mode can be toggled and the limit changes
            # REF: parameters depend on the prompt, should be injected
            prompt_parameters = {
                "turn_limit_info": f"You have a limit of {DEFAULT_ITERATION_LIMIT[AgentMode.UNSUPERVISED]} turns."
            }
            system_prompt = get_prompt(name=config.agent_id, parameters=prompt_parameters)
            if config.prompt_extension is not None:
                system_prompt += f"\n{config.prompt_extension}"
            _logger.debug(
                "Done building system_prompt agent_id=%s model=%s",
                config.agent_id, client.model_id
            )
            system_prompt_message = {"role": "system", "content": system_prompt}
            system_prompt_tokens = get_token_count(system_prompt_message)
            self._store.append_message(
                session_id=self.session_id,
                message=Message(message=system_prompt_message, token_count=system_prompt_tokens, agent_id=config.agent_id)
            )
        elif any(t in config.tools for t in (WhiteboardWrite, )):
            # rebuild the whiteboard from session events on resume
            replay_whiteboard(
                whiteboard_id=self.session_id,
                events=self._store.get_events_by_uuid(session_id=self.session_id)
            )
            _logger.debug("Done replaying whiteboard session_id=%s", self.session_id)

        ctx = ToolContext(
            session_id=session_id, 
            model_id=client.model_id,
            is_new_conversation=is_new_conversation,
            command_policies=config.command_policies,
            extra=extra_tool_ctx
        )
        
        if LoadSkill in config.tools and len(get_skill_registry().get_available()) == 0:
            config.tools = [tool for tool in config.tools if tool.name != LoadSkill.name]

        self.tools = {
            tool.name: spec.factory(ctx)
            for tool in config.tools
            if (spec := ToolRegistry.get(tool.name)) is not None
        }
        _logger.debug("Done loading tools")

        # agent state owned by runner injected into the transforms that declare 
        # the key in `required_state`
        available_state = {
            "tools": self.tools.values(),
            "client": self.client,
            "session_id": self.session_id,
        }

        self._context_transforms = []
        for ctx_settings in config.context_transforms:
            ctx_cls = ContextTransformRegistry[ctx_settings.kind]
            config_cls = ctx_cls.config_schema()
            if config_cls is not None and ctx_settings.config is not None:
                ctx_config = ctx_settings.config.model_dump()
            else:
                ctx_config = {}

            for key in ctx_cls.required_state:
                ctx_config[key] = available_state[key]

            self._context_transforms.append(ctx_cls(**ctx_config))

        # guards run from being invoked when it already was
        self._running = False
        # stop flag, non-preemptive
        self._user_stopped = False
        # pending tool confirmation keyed by tool call id
        self._confirmations: dict[str, asyncio.Future] = {}
        # list of blocked tool call ids to verify one actually exists (prevent 
        # creation of confirmation futures that will never be resolved).
        self._blocked_calls = []
        # when send is called the user message is temporarily set as pending until 
        # there are no pending tool calls, that is required because an assistant 
        # message with tool calls has to be followed with tool messages corresponding 
        # to them.
        # https://joseferben.com/posts/openai-tool-calls-must-be-followed-by-tool-messages/
        self._pending_message: UserMessageEvent | None = None
        # self._pending_tool_calls = 0
        self._pending_tool_calls = []
        self._started_calls = []
    
    @property
    def running(self):
        return self._running

    def run(
        self, 
        user_message: UserMessageEvent,
        mode: AgentMode = AgentMode.SUPERVISED,
        max_iterations: int | None = None
    ) -> Iterator[Event]:
        """
        :raises `ValueError`: Invalid conversation format. Expected [system, user, ...] message list.
        """
        if self._user_stopped:
            self._user_stopped = False

        self._append_user_message(user_message.content)

        session = self._store.get_session_by_uuid(session_id=self.session_id)
        valid, err = is_valid_context(session.messages)
        if not valid:
            raise ValueError(f"Invalid conversation. {err}")

        return self.__run_impl(session=session, mode=mode, max_iterations=max_iterations)

    def __run_impl(
        self,
        session: Session,
        mode: AgentMode = AgentMode.SUPERVISED,
        max_iterations: int | None = None
    ) -> Iterator[Event]:
        total_event_count = 0
        event_stream = agent_loop_sync(
            client=self.client,
            session=session,
            tools=self.tools,
            context_transforms=self._context_transforms,
            mode=mode,
            max_iterations=max_iterations,
        )

        for event in event_stream:
            total_event_count += 1
            self._store.append_event(session_id=self.session_id, event=event)
            self._append_message(event)            
            
            yield event

            if isinstance(event, ChatCompletionEvent):
                self._pending_tool_calls = event.message.get("tool_calls") or []
            elif isinstance(event, ToolCallEvent):
                self._started_calls.append(event.call_id)
            elif isinstance(event, (ToolResultEvent, ToolErrorEvent)):
                self._pending_tool_calls = [raw for raw in self._pending_tool_calls if raw["id"] != event.call_id]
                self._started_calls = [cid for cid in self._started_calls if cid != event.call_id]

            if self._user_stopped:
                self._drain_stop() 
                stop_event = StopEvent(session_id=self.session_id, issuer="user", reason=StopReason.USER_STOP)
                self._store.append_event(session_id=self.session_id, event=stop_event)
                self._running = False
                yield stop_event
                break
        
        _logger.info(
            "session_id=%s total_event_count=%s",
            self.session_id,
            total_event_count
        )

    def arun(
        self,
        user_message: UserMessageEvent,
        mode: AgentMode = AgentMode.SUPERVISED,
        max_iterations: int | None = None
    ) -> AsyncIterator[Event]:
        """
        :raises `RuntimeError`: Already running.
        :raises `ValueError`: Invalid conversation format. Expected [system, user, ...] message list.
        """
        if self._running:
            raise RuntimeError("Already running")
        if self._user_stopped:
            self._user_stopped = False

        self._append_user_message(user_message.content)
        session = self._store.get_session_by_uuid(session_id=self.session_id)
        valid, err = is_valid_context(session.messages)
        if not valid:
            raise ValueError(f"Invalid conversation. {err}")

        self._running = True
        return self.__arun_impl(session=session, mode=mode, max_iterations=max_iterations)

    async def __arun_impl(
        self,
        session: Session,
        mode: AgentMode = AgentMode.SUPERVISED,
        max_iterations: int | None = None
    ) -> AsyncIterator[Event]:
        total_event_count = 0

        while True:
            should_continue = False
            event_stream = agent_loop(
                client=self.client,
                session=session,
                tools=self.tools,
                context_transforms=self._context_transforms,
                mode=mode,
                max_iterations=max_iterations,
                confirm=self._confirm,
            )

            async for event in event_stream:
                total_event_count += 1
                # append here does both the in-memory update and the disk write, twice, in 
                # a for loop... at this scale that's nowhere near a performance issue (and 
                # I don't rlly think it will ever be); however the in-memory update has to 
                # be done before the next turn (agent loop iteration) to maintain consistency 
                # i.e don't move appends or everything falls apart.
                self._store.append_event(session_id=self.session_id, event=event)
                self._append_message(event)

                if isinstance(event, ChatCompletionEvent):
                    self._pending_tool_calls = event.message.get("tool_calls") or []
                elif isinstance(event, ToolCallEvent):
                    self._started_calls.append(event.call_id)
                    if event.requires_confirmation:
                        self._blocked_calls.append(event.call_id)
                elif isinstance(event, (ToolResultEvent, ToolErrorEvent)):
                    self._pending_tool_calls = [raw for raw in self._pending_tool_calls if raw["id"] != event.call_id]
                    self._started_calls = [cid for cid in self._started_calls if cid != event.call_id]
                elif isinstance(event, StopEvent) and event.call_id is not None:
                    self._pending_tool_calls = [raw for raw in self._pending_tool_calls if raw["id"] != event.call_id]
                
                # stream back only when pending _blocked_calls is already populated
                yield event

                if self._user_stopped:
                    self._drain_stop()
                    stop_event = StopEvent(session_id=self.session_id, issuer="user", reason=StopReason.USER_STOP)
                    self._store.append_event(session_id=self.session_id, event=stop_event)
                    self._pending_message = None
                    self._running = False
                    yield stop_event
                    return

                # drain send message
                if len(self._pending_tool_calls) == 0 and self._pending_message is not None:
                    self._append_user_message(self._pending_message.content)
                    self._pending_message = None
                    # if we get a user message when the agent issued a stop event the 
                    # loop restarts.
                    should_continue = True
            
            if not should_continue:
                break

        self._running = False
        # edge case: the user called send and then stop, before the enqueued message 
        # could have been consumed
        self._pending_message = None
        _logger.info(
            "session_id=%s total_event_count=%s",
            self.session_id,
            total_event_count
        )

    def send(self, user_event: UserMessageEvent) -> bool:
        """
        Enqueue a message in the conversation, the agent processes it after the current 
        event completes it's execution.

        :returns: True if the message is enqueued, False otherwise.
        """
        if self._running and self._pending_message is None:
            self._pending_message = user_event
            return True
        return False

    def stop(self):
        """
        Stop agent execution after the current event is completed (ex. tool execution).
        """
        self._user_stopped = True

    def _drain_stop(self):
        for tool_call_raw in self._pending_tool_calls:
            tool, args = validate_tool_call(
                available_tools=self.tools, 
                tool_call=tool_call_raw
            )
            
            if tool is None:
                res = ToolErrorEvent(
                    session_id=self.session_id,
                    failure=ToolErrorFailure.VALIDATION_ERROR,
                    call_id=tool_call_raw["id"],
                    name=tool_call_raw["function"]["name"],
                    error=args
                )
            else:
                call = ToolCallEvent(
                    session_id=self.session_id,
                    call_id=tool_call_raw["id"],
                    name=tool.name, args=args
                )
                res = ToolErrorEvent(
                    session_id=self.session_id,
                    failure=ToolErrorFailure.EXECUTION_ERROR,
                    call_id=tool_call_raw["id"],
                    name=tool.name,
                    error="User stopped"
                )
            
                if not call.call_id in self._started_calls:
                    self._store.append_event(session_id=self.session_id, event=call)
            self._store.append_event(session_id=self.session_id, event=res)
            self._append_message(res)

        self._pending_tool_calls = []
        self._started_calls = []

    def confirm(self, confirmation: ToolConfirmationEvent):
        """
        Confirm a tool call that was blocked in supervised mode (`AgentMode.SUPERVISED`).

        :raises `RuntimeError`: `tool_call_id` doesn't match any existing blocked call.
        """
        # prevent confirmation for non-existing blocked call or already confirmed call
        if not confirmation.call_id in self._blocked_calls:
            raise RuntimeError(f"No tool call with tool_call_id={confirmation.call_id}")

        future = self._get_confirmation_future(confirmation.call_id)
        if not future.done():
            future.set_result(confirmation.approved)

    async def _confirm(self, tool_call: ToolCallEvent) -> bool:
        # this is what gets awaited within `agent_loop`
        future = self._get_confirmation_future(tool_call.call_id)
        try:
            approved = await asyncio.wait_for(
                future, timeout=self.agent_config.confirmation_timeout_s
            )
        except TimeoutError:
            _logger.warning(
                "Tool confirmation timed out session_id=%s call_id=%s",
                self.session_id, tool_call.call_id
            )
            approved = False
        finally:
            self._confirmations.pop(tool_call.call_id, None)
            self._blocked_calls.remove(tool_call.call_id)
        return approved

    def _get_confirmation_future(self, call_id: str) -> asyncio.Future:
        future = self._confirmations.get(call_id)
        if future is None:
            future = asyncio.get_event_loop().create_future()
            self._confirmations[call_id] = future
        return future

    def _append_message(self, event: Event):
        agent_id = self.agent_config.agent_id
        model_id = self.client.config.model
        if isinstance(event, ChatCompletionEvent):
            self._store.append_message(
                session_id=self.session_id, 
                message=_chat_completion_to_message(
                    event=event, agent_id=agent_id, model_id=model_id
                )
            )
        elif isinstance(event, ToolResultEvent):
            self._store.append_message(
                session_id=self.session_id, 
                message=_tool_result_to_message(
                    event=event, tool=self.tools[event.name],
                    agent_id=agent_id, model_id=model_id
                )
            )
        elif isinstance(event, ToolErrorEvent):
            self._store.append_message(
                session_id=self.session_id,
                message=_tool_error_to_message(
                    event=event, agent_id=agent_id, model_id=model_id
                )
            )
        elif isinstance(event, StopEvent) and event.call_id is not None:
            self._store.append_message(
                session_id=self.session_id,
                message=_stop_to_message(
                    call_id=event.call_id, agent_id=agent_id, model_id=model_id
                )
            )

    def _append_user_message(self, content: str):
        user_message = {"role": "user", "content": content}

        self._store.append_message(
            session_id=self.session_id,
            message=Message(
                message=user_message,
                token_count=get_token_count(message=user_message),
                agent_id=self.agent_config.agent_id
            )
        )
        self._store.append_event(
            session_id=self.session_id,
            event=UserMessageEvent(session_id=self.session_id, content=content)
        )
    

def _stop_to_message(
    call_id: str, 
    agent_id: str, 
    model_id: str | None = None
) -> Message:
    # The stop tool is an orchestration primitive that never yields a real
    # tool result, so the assistant message carrying its tool_call would be
    # left unanswered (breaking the tool_calls/tool contract on resume). We
    # persist the synthetic empty result the tool schema describes.
    tool_message = {
        "role": "tool",
        "tool_call_id": call_id,
        "content": StopTool.format_result(Noop()),
    }

    return Message(
        message=tool_message,
        token_count=0,
        agent_id=agent_id,
        model_id=model_id
    )

def _chat_completion_to_message(
    event: ChatCompletionEvent, 
    agent_id: str, 
    model_id: str | None = None
) -> Message:
    if event.usage is not None:
        token_count = event.usage.completion_tokens
    else:
        token_count = get_token_count(event.message)

    return Message(
        message=event.message,
        token_count=token_count,
        agent_id=agent_id,
        model_id=model_id
    )

def _tool_result_to_message(
    event: ToolResultEvent,
    tool: Tool,
    agent_id: str,
    model_id: str | None = None
) -> Message:
    tool_content = tool.format_result(event.result)
    tool_message = {
        "role": "tool",
        "tool_call_id": event.call_id,
        "content": tool_content
    }

    return Message(
        message=tool_message,
        token_count=get_token_count(tool_message),
        agent_id=agent_id,
        model_id=model_id
    )
    
def _tool_error_to_message(
    event: ToolErrorEvent,
    agent_id: str,
    model_id: str | None = None
) -> Message:
    tool_message = {
        "role": "tool",
        "tool_call_id": event.call_id,
        "content": f"{event.name} {event.failure}: {event.error}"
    }

    return Message(
        message=tool_message,
        token_count=get_token_count(tool_message),
        agent_id=agent_id,
        model_id=model_id,
    )

