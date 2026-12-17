import json

from ai_ops.api.config import APISettings
from ai_ops.core.llm import InferenceClient, query
from ai_ops.core.runner import AgentConfig, AgentSpec


def load_agent_config(api_settings: APISettings) -> AgentConfig:
    """
    :raises ValueError: invalid `agent_spec.json`
    """
    agent_config_path = api_settings.agent_config_path
    if agent_config_path.exists():
        try:
            with open(str(agent_config_path), "r") as fp:
                agent_spec_json = json.load(fp)
            agent_spec = AgentSpec(**agent_spec_json)
        except json.JSONDecodeError:
            raise ValueError(f"Failed loading {agent_config_path}: invalid JSON.")
    else:
        agent_spec = AgentSpec()

    return agent_spec.build_config()


def check_inference_client(client: InferenceClient) -> None:
    """
    :raises RuntimeError: 
    """
    query(
        client=client,
        messages=[{"role": "user", "content": "ping"}],
        tools=None,
        max_tokens=1
    )

