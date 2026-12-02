"""Architect client behaviour against a fake OpenAI client (no network)."""

from types import SimpleNamespace

import pytest

from orchestrator.architect import Architect, ArchitectContext, ArchitectError
from orchestrator.config import ArchitectConfig
from orchestrator.models import ArchitectResponse, Decision


def make_ctx():
    return ArchitectContext(
        goal="g",
        plan="# P",
        iteration=1,
        max_iterations=3,
        iterations_left=3,
        report=None,
        git_status="",
        git_diff="",
        file_listing=[],
    )


def completion(parsed=None, refusal=None):
    msg = SimpleNamespace(parsed=parsed, refusal=refusal)
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


class FakeClient:
    def __init__(self, completions):
        self.queue = list(completions)
        self.calls = []
        parse = lambda **kw: (self.calls.append(kw), self.queue.pop(0))[1]  # noqa: E731
        self.chat = SimpleNamespace(completions=SimpleNamespace(parse=parse))


def good():
    return ArchitectResponse(
        decision=Decision.NEXT_TASK,
        reasoning="r",
        updated_plan_markdown="# P",
        next_task_markdown="# T",
    )


def bad():
    return ArchitectResponse(
        decision=Decision.NEXT_TASK,
        reasoning="r",
        updated_plan_markdown="# P",
        next_task_markdown="",
    )


def test_decide_uses_structured_output_and_counts_tokens():
    client = FakeClient([completion(good())])
    result = Architect(ArchitectConfig(model="gpt-4.1"), client).decide(make_ctx())
    assert result.response.decision == Decision.NEXT_TASK
    assert (result.prompt_tokens, result.completion_tokens) == (10, 5)
    call = client.calls[0]
    assert call["response_format"] is ArchitectResponse and call["model"] == "gpt-4.1"
    assert "temperature" not in call
    assert call["messages"][0]["role"] == "system"


def test_decide_retries_on_inconsistent_answer_and_accumulates_usage():
    client = FakeClient([completion(bad()), completion(good())])
    result = Architect(ArchitectConfig(), client).decide(make_ctx())
    assert result.response.next_task_markdown == "# T"
    assert result.prompt_tokens == 20
    assert "invalid" in client.calls[1]["messages"][-1]["content"]


def test_decide_gives_up_after_retries_and_reports_refusals():
    client = FakeClient([completion(bad())] * 3)
    with pytest.raises(ArchitectError):
        Architect(ArchitectConfig(validation_retries=2), client).decide(make_ctx())
    with pytest.raises(ArchitectError, match="refused"):
        Architect(ArchitectConfig(), FakeClient([completion(None, refusal="no")])).decide(
            make_ctx()
        )


def test_missing_api_key_gives_clear_error(monkeypatch):
    from orchestrator.config import ConfigError

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        Architect(ArchitectConfig()).decide(make_ctx())
