import pytest

from ai_ops.core.loop_detector import (
    LoopDetector,
    BashAction,
    RepetitionConfidence,
    apply_loop_detection
)
from ai_ops.core.tools import Terminal
from ai_ops.core.tools.terminal.terminal import TerminalRequest, TerminalResult

from test.core.mocks.tool import MockTool, MockIn


_IS_REPETITION_TCS = [
    {
        "init": {"repetition_threshold": 0.9},
        "input": [
            {"action": BashAction(turn=0, command="ls -la", output="")},
            {"action": BashAction(turn=1, command="ls -la", output="")}
        ],
        "output": [
            (RepetitionConfidence.NOT_REPETITION, None),
            (
                RepetitionConfidence.REPETITION, 
                BashAction(turn=0, command="ls -la", output="")
            )
        ]
    },
    {
        "init": {"repetition_threshold": 0.5},
        "input": [
            {"action": BashAction(turn=0, command="nmap 10.0.0.20", output="")},
            {"action": BashAction(turn=0, command="nmap -sV 10.0.0.20", output="")},
        ],
        "output": [
            (RepetitionConfidence.NOT_REPETITION, None),
            (
                RepetitionConfidence.MAYBE_REPETITION, 
                BashAction(turn=0, command="nmap 10.0.0.20", output="")
            )
        ]

    }
]


@pytest.mark.parametrize("test_case", _IS_REPETITION_TCS)
def test_is_repetition(test_case):
    detector = LoopDetector(**test_case['init'])
    for input, output in zip(test_case['input'], test_case['output']):
        assert output == detector.is_repetition(**input)


def _apply(detector, turn, command, output):
    result = TerminalResult(session_id="s", command=command, allowed=True, output=output)
    apply_loop_detection(
        detector=detector, tool=Terminal, turn=turn,
        args=TerminalRequest(command=command), result=result
    )
    return result.output


@pytest.mark.parametrize("output", ["uid=0(root)", "", None])
def test_apply_loop_detection_repetition(output):
    detector = LoopDetector()

    # first occurrence is left untouched
    assert _apply(detector, 0, "id -u", output) == output

    # the original output is preserved and followed by the formatted warning
    repeated = _apply(detector, 1, "id -u", output)
    assert repeated.startswith(output or "<ai_ops_warning>")
    assert "identical" in repeated
    assert "Previous Command: id -u" in repeated
    assert "{confidence}" not in repeated
    assert "{prev_command}" not in repeated

    # the warning must not leak into the history, or this wouldn't be identical
    assert _apply(detector, 2, "id -u", output) == repeated



def test_apply_loop_detection_ignores_non_bash_tools():
    detector = LoopDetector()
    for turn in range(2):
        apply_loop_detection(
            detector=detector, tool=MockTool(), turn=turn,
            args=MockIn(val=1), result=None
        )
    assert detector.history == []


def test_apply_loop_detection_failure_keeps_result(monkeypatch):
    def _raise(action):
        raise RuntimeError("boom")

    detector = LoopDetector()
    monkeypatch.setattr(detector, "is_repetition", _raise)
    assert _apply(detector, 0, "id", "uid=0(root)") == "uid=0(root)"
