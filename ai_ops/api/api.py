import logging
from collections.abc import AsyncIterable
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request, status
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import StreamingResponse

# from ai_ops.api
from ai_ops.api.auth import handle_api_key
from ai_ops.api.config import get_settings
from ai_ops.api.model import (
    ModelInfo,
    SessionIdentifier,
    StartAgentRequest,
    ToolInfo,
    ToolList,
)
from ai_ops.api.profile import register_profile
from ai_ops.api.startup import check_inference_client, load_agent_config
from ai_ops.core.llm import (
    InferenceClient,
    ModelConfig,
    build_inference_client,
)
from ai_ops.core.runner import AgentConfig, AgentRunner
from ai_ops.core.schema import Event, ToolConfirmationEvent, UserMessageEvent
from ai_ops.core.storage import Session, SessionStore
from ai_ops.core.storage import get_session_store as _core_get_session_store
from ai_ops.core.tools.load_skill import SkillRegistry
from ai_ops.core.tools.load_skill import get_skill_registry as _core_get_skill_registry

_logger = logging.getLogger("uvicorn.error")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    _logger.info("Loaded API Settings:\n%s", settings.print_settings())
    
    try:
        agent_config = load_agent_config(settings)
    except ValueError as e:
        raise RuntimeError("Startup failed") from e
    
    inference_client = build_inference_client(config=ModelConfig(
        model=settings.model,
        api_base=settings.llm_provider_base,
        api_key=settings.llm_provider_key
    ))

    if not settings.debug:
        try:
            check_inference_client(inference_client)
        except Exception as e:
            raise RuntimeError("Startup failed") from e
        _logger.info(
            "%s (%s) is available", 
            inference_client.model_id, inference_client.model_provider
        )

    app.state.inference_client = inference_client
    app.state.agent_config = agent_config
    app.state.runner_map = {}
    
    # call get_session_store once with the intended strategy (pay init cost
    # at startup since the JSONL strategy init does disk i/o).
    _ = _core_get_session_store(strategy=settings.storage_strategy)
    _ = _core_get_skill_registry()

    yield


assert handle_api_key is not None, "Impl. error: `ai_ops.api.setup_auth` not called before app creation."

app = FastAPI(
    lifespan=lifespan, 
    dependencies=[Depends(handle_api_key)],
    docs_url=None, redoc_url=None, openapi_url=None
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=get_settings().allowed_hosts)

conversation_router = APIRouter(prefix="/conversation")


async def get_inference_client(request: Request) -> InferenceClient:
    return request.app.state.inference_client

async def get_store() -> SessionStore:
    return _core_get_session_store()

async def get_runner_map(request: Request) -> dict[int, AgentRunner]:
    return request.app.state.runner_map

async def get_agent_config(request: Request) -> AgentConfig:
    return request.app.state.agent_config

async def get_skill_registry() -> SkillRegistry:
    return _core_get_skill_registry()


@app.get("/health")
async def health():
    return {"status": "ok"}


# --- info

@app.get("/sessions")
async def list_sessions(
    store: Annotated[SessionStore, Depends(get_store)]
) -> list[SessionIdentifier]:
    session_map = store.get_sessions()
    
    sessions = []
    for session in session_map.values():
        title = 'undefined'
        for event in session.events:
            if isinstance(event, UserMessageEvent):
                title = event.content[:30]
                title += "..." if len(event.content) > 30 else ""
                break

        sessions.append(
            SessionIdentifier(short_id=session.short_id, title=title)
        )

    return sessions


@app.get("/model")
async def get_model(
    inference_client: Annotated[InferenceClient, Depends(get_inference_client)]
) -> ModelInfo:
    return ModelInfo(
        model_id=inference_client.model_id,
        provider=inference_client.model_provider, 
        max_context_length=inference_client.config.max_context_length
    )

@app.get("/tools")
async def get_available_tools(
    agent_config: Annotated[AgentConfig, Depends(get_agent_config)]
) -> ToolList:
    return ToolList(
        tools=[
            ToolInfo(
                name=tool.name, 
                requires_confirmation=tool.requires_confirmation,
                capabilities=[
                    str(cap) for cap in tool.capabilities
                ] if tool.capabilities else []
            ) 
            for tool in agent_config.tools
        ]
    )

@app.get("/skills")
async def get_available_skills(
    skill_registry: Annotated[SkillRegistry, Depends(get_skill_registry)]
) -> list[str]:
    return skill_registry.get_available()

# --- agent

@conversation_router.post("") # POST /conversation
async def create_conversation(
    store: Annotated[SessionStore, Depends(get_store)],
    inference_client: Annotated[InferenceClient, Depends(get_inference_client)],
    runner_map: Annotated[dict[int, AgentRunner], Depends(get_runner_map)],
    agent_config: Annotated[AgentConfig, Depends(get_agent_config)]
) -> Session:
    """Creates a session and initalizes the agent."""
    session = store.create_session()

    runner = AgentRunner(
        session_id=session.uuid,
        client=inference_client,
        config=agent_config
    )

    runner_map[session.short_id] = runner

    return session


# response_model=None: the return is List[Event] (an ABC, not a pydantic field),
# so let jsonable_encoder serialize the concrete event instances directly.
@conversation_router.get("/{short_id}", response_model=None)
async def load_conversation(
    short_id: int,
    store: Annotated[SessionStore, Depends(get_store)],
    inference_client: Annotated[InferenceClient, Depends(get_inference_client)],
    runner_map: Annotated[dict[int, AgentRunner], Depends(get_runner_map)],
    agent_config: Annotated[AgentConfig, Depends(get_agent_config)]
) -> list[Event]:
    try:
        session_id = store.get_session_uuid(short_id=short_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    runner = runner_map.get(short_id)
    if runner is None:
        runner = AgentRunner(
            session_id=session_id,
            client=inference_client,
            config=agent_config,
            is_new_conversation=False
        )
        runner_map[short_id] = runner

    try:
        return store.get_events_by_uuid(session_id=session_id)
    except RuntimeError:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)


@conversation_router.post("/{short_id}")
async def start_agent(
    short_id: int,
    body: StartAgentRequest,
    runner_map: Annotated[dict[int, AgentRunner], Depends(get_runner_map)]
) -> StreamingResponse:
    runner = runner_map.get(short_id)
    if runner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    # `arun` raises before returning the async iterator, so resolving the stream here lets 
    # us surface errors as proper status codes before the streaming response starts. 
    try:
        event_stream = runner.arun(
            user_message=UserMessageEvent(session_id=runner.session_id, content=body.content),
            mode=body.mode
        )
    except RuntimeError:
        # here we assume `RuntimeError` is raised only because the agent is already running
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    except ValueError:
        # here we assume `ValueError` is raised because the conversation format is invalid,
        # that is an implementation error somewhere in conversation management.
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)

    async def event_generator() -> AsyncIterable[str]:
        async for event in event_stream:
            yield event.model_dump_json() + "\n"

    return StreamingResponse(event_generator(), media_type="application/x-ndjson")


@conversation_router.post("/{short_id}/send")
async def send_message(
    short_id: int,
    runner_map: Annotated[dict[int, AgentRunner], Depends(get_runner_map)],
    content: str = Body(..., embed=True),
):
    runner = runner_map.get(short_id)
    if runner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) 
    
    if not runner.send(UserMessageEvent(session_id=runner.session_id, content=content)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT)

    return {"enqueued": True}

    
@conversation_router.delete("/{short_id}")
async def delete_agent(
    short_id: int,
    runner_map: Annotated[dict[int, AgentRunner], Depends(get_runner_map)]
):
    """Close the agent instance on CLI-exit."""
    # note: duplicated of `stop_agent`
    runner = runner_map.get(short_id)
    if runner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    
    # technically it will keep running until end of last event because stop is 
    # non-preemptive and doesn't tell us when it's done.
    if runner.running:
        runner.stop()

    runner_map.pop(short_id, None)


@conversation_router.post("/{short_id}/stop")
async def stop_agent(
    short_id: int,
    runner_map: Annotated[dict[int, AgentRunner], Depends(get_runner_map)]
):
    runner = runner_map.get(short_id)
    if runner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    
    # technically it will keep running until end of last event because stop is 
    # non-preemptive and doesn't tell us when it's done.
    if runner.running:
        runner.stop()


@conversation_router.post("/{short_id}/confirmation/{tool_call_id}")
async def confirm_tool_call(
    short_id: int, 
    tool_call_id: str, 
    approved: bool,
    runner_map: Annotated[dict[int, AgentRunner], Depends(get_runner_map)]
):
    runner = runner_map.get(short_id)
    if runner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    try:
        runner.confirm(confirmation=ToolConfirmationEvent(
            session_id=runner.session_id, call_id=tool_call_id, approved=approved
        ))
    except RuntimeError:
        # here we assume `RuntimeError` is raised because `tool_call_id` doesn't match any existing 
        # pending tool call.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)


@conversation_router.get("/{short_id}/usage")
async def get_usage(
    short_id: int,
    inference_client: Annotated[InferenceClient, Depends(get_inference_client)],
    store: Annotated[SessionStore, Depends(get_store)]
):
    try:
        session_id = store.get_session_uuid(short_id=short_id)
        session = store.get_session_by_uuid(session_id=session_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    total = sum(
        message.token_count
        for message in session.messages
        if message.token_count is not None
    )

    return {
        "total_tokens": total,
        "max_context_length": inference_client.config.max_context_length
    }


app.include_router(conversation_router)
register_profile(app)
