from pydantic import BaseModel, Field

from ai_ops.core.runner import AgentMode


class StartAgentRequest(BaseModel):
    content: str
    mode: AgentMode


class ModelInfo(BaseModel):
    model_id: str
    provider: str
    max_context_length: int


class ToolInfo(BaseModel):
    name: str
    requires_confirmation: bool
    capabilities: list[str] = Field(default_factory=list)


class ToolList(BaseModel):
    tools: list[ToolInfo]

