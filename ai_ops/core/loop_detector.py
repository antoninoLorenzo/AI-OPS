import re
from collections import namedtuple
from enum import StrEnum, auto

from pydantic import BaseModel

from ai_ops.core.log import get_logger
from ai_ops.core.tools.base import Tool, is_valid_bash_tool

_logger = get_logger(__name__)


class RepetitionConfidence(StrEnum):
    """
    Repetition detection can flag an exact match (obvious repetition) or a fuzzy 
    match based on heuristic measurments, the two should be distinguished.
    """
    REPETITION     = "identical"
    MAYBE_REPETITION = "similar"
    NOT_REPETITION = auto()


STUCK_DETECTION_MESSAGE = """<ai_ops_warning>
The executed command and it's output are {confidence} to a previous command-output pair.

Previous Command: {prev_command}

Before going on consider whether your current approach is justified. If you have a strong reason 
to continue with your current approach proceed; otherwise you may have reached a dead-end and you 
should reconsider your approach based on what you found until now.
</ai_ops_warning>
"""

BashAction = namedtuple("BashAction", ["turn", "command", "output"])

DEFAULT_REPETITION_THRESHOLD = 0.85


def jaccard(s1: set, s2: set) -> float:
    return len(s1&s2) / len(s1|s2) if len(s1|s2) != 0 else 0

def jc_distance(s1: str, s2: str) -> float:
    prev_tokens = re.split(r"\s+", s1)
    cur_tokens = re.split(r"\s+", s2)
    return jaccard(set(prev_tokens), set(cur_tokens))


class LoopDetector:
    def __init__(
        self, 
        repetition_threshold: float = DEFAULT_REPETITION_THRESHOLD
    ):
        if max(min(repetition_threshold, 1.0), 0.0) != repetition_threshold:
            raise ValueError(
                "Invalid repetition_threshold, should be between "
                f"0.0 and 1.0, got {repetition_threshold:.2f}."
            )
        self.threshold = repetition_threshold
        # NOTE: this represents the full history but isn't compaction aware
        self.history: list[BashAction] = []


    def is_repetition(self, action: BashAction) -> tuple[RepetitionConfidence, BashAction | None]:
        self.history.append(action)
        for prev in self.history[:len(self.history)-1]:
            confidence = self._is_repetition_impl(prev, action)
            if confidence != RepetitionConfidence.NOT_REPETITION:
                return confidence, prev

        return RepetitionConfidence.NOT_REPETITION, None
    
    def _is_repetition_impl(self, prev: BashAction, cur: BashAction) -> RepetitionConfidence:
        if prev.command == cur.command and prev.output == cur.output:
            return RepetitionConfidence.REPETITION

        d_cmd = jc_distance(prev.command, cur.command)
        d_out = jc_distance(prev.output, cur.output)

        if d_cmd >= self.threshold and d_out >= self.threshold:
            return RepetitionConfidence.MAYBE_REPETITION

        return RepetitionConfidence.NOT_REPETITION


def apply_loop_detection(
    detector: LoopDetector,
    tool: Tool,
    turn: int,
    args: BaseModel,
    result: BaseModel,
) -> None:
    if not is_valid_bash_tool(tool):
        return

    try:
        confidence, prev = detector.is_repetition(
            BashAction(turn=turn, command=args.command, output=result.output or "")
        )
    except Exception:
        _logger.exception("Loop detection failed turn=%s", turn)
        return

    if confidence == RepetitionConfidence.NOT_REPETITION:
        return

    hint = STUCK_DETECTION_MESSAGE.format(
        confidence=confidence, 
        prev_command=prev.command
    )
    result.output = f"{result.output}\n{hint}" if result.output else hint
