from ai_ops.core.context._checkpoint import CheckpointCompaction
from ai_ops.core.context._reasoning import ReasoningCompaction
from ai_ops.core.context._summary import SummarizationCompaction
from ai_ops.core.context._terminal import (
    TerminalOutputCompaction,
    TerminalOutputCompactionConfig,
)
from ai_ops.core.context.transform import (
    ContextTransform,
    ContextTransformSettings,
    ContextTransformType,
    build_context,
)

ContextTransformRegistry: dict[ContextTransformType, type[ContextTransform]] = {
    ContextTransformType.CHECKPOINT: CheckpointCompaction,
    ContextTransformType.REASONING: ReasoningCompaction,
    ContextTransformType.TERMINAL: TerminalOutputCompaction,
    ContextTransformType.SUMMARIZATION: SummarizationCompaction
}


DEFAULT_CONTEXT_TRANSFORMS = [
    ContextTransformSettings(kind=ContextTransformType.TERMINAL, config=TerminalOutputCompactionConfig())
]

