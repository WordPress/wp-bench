"""Tests for recording the provider stop reason and flagging truncation."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import wp_bench.models as models_module
from wp_bench import output
from wp_bench.config import (
    DatasetConfig,
    GraderConfig,
    HarnessConfig,
    ModelConfig,
    OutputConfig,
    RunConfig,
)
from wp_bench.core import BenchmarkRunner
from wp_bench.datasets import ExecutionTest
from wp_bench.environment import ExecutionResult
from wp_bench.models import ModelInterface
from wp_bench.records import truncated_test_ids


def _response(content: str | None, finish_reason: Any = "stop") -> SimpleNamespace:
    choice = SimpleNamespace(message={"content": content})
    if finish_reason is not None:
        choice.finish_reason = finish_reason
    return SimpleNamespace(
        choices=[choice],
        id="resp-1",
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


def _generate(monkeypatch: pytest.MonkeyPatch, response: SimpleNamespace) -> Any:
    monkeypatch.setattr(models_module, "completion", lambda **kwargs: response)
    monkeypatch.setattr(models_module, "completion_cost", lambda response: 0.0)
    return ModelInterface(ModelConfig(name="gpt-4o-mini")).generate_with_metadata("hi")


def test_length_stop_is_flagged_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    # A reasoning model that spent its budget thinking returns no content.
    generation = _generate(monkeypatch, _response(None, "length"))

    assert generation.finish_reason == "length"
    assert generation.truncated is True
    assert generation.text == ""


def test_normal_stop_is_not_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    generation = _generate(monkeypatch, _response("ok", "stop"))

    assert generation.finish_reason == "stop"
    assert generation.truncated is False


@pytest.mark.parametrize("finish_reason", [None, "", 42])
def test_missing_or_malformed_finish_reason_is_none(
    monkeypatch: pytest.MonkeyPatch, finish_reason: Any
) -> None:
    generation = _generate(monkeypatch, _response("ok", finish_reason))

    assert generation.finish_reason is None
    assert generation.truncated is False


def test_dict_choice_finish_reason_is_read() -> None:
    assert models_module._extract_finish_reason({"finish_reason": "length"}) == "length"


def test_truncated_test_ids_ignores_records_without_model_call() -> None:
    records = [
        {"test_id": "e-b", "model_call": {"truncated": True}},
        {"test_id": "e-a", "model_call": {"truncated": True}},
        {"test_id": "e-c", "model_call": {"truncated": False}},
        {"test_id": "e-d", "model_call": None},  # reference / errored record
        {"test_id": "e-e"},
    ]

    assert truncated_test_ids(records) == ["e-a", "e-b"]


def _execution_test(test_id: str) -> ExecutionTest:
    return ExecutionTest(
        id=test_id,
        suite="wp-core-v1",
        prompt=f"Prompt {test_id}",
        expected_behavior="expected",
        category="hooks",
        requirements=[],
        test_function=None,
        static_checks={},
        runtime_checks={
            "assertions": [{"type": "custom_assertion", "code": "return true;", "weight": 1}]
        },
        reference_solution=None,
        metadata={},
    )


def test_run_records_finish_reason_and_lists_truncated_tests(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    tests = [_execution_test("e-cut"), _execution_test("e-full")]
    config = HarnessConfig(
        dataset=DatasetConfig(source="local", name="wp-core-v1"),
        model=ModelConfig(name="gpt-4o-mini"),
        grader=GraderConfig(kind="cli"),
        run=RunConfig(),
        output=OutputConfig(path=tmp_path / "results.json", jsonl_path=None),
    )
    monkeypatch.setattr("wp_bench.core.load_tests", lambda dataset: tests)

    def fake_completion(**kwargs: Any) -> SimpleNamespace:
        prompt = kwargs["messages"][-1]["content"]
        if "e-cut" in prompt:
            return _response(None, "length")
        return _response("<?php echo 1;", "stop")

    monkeypatch.setattr(models_module, "completion", fake_completion)
    monkeypatch.setattr(models_module, "completion_cost", lambda response: 0.0)
    runner = BenchmarkRunner(config)
    runner.environment.setup = lambda **kwargs: None  # type: ignore[method-assign]
    runner.environment.reset = lambda: None  # type: ignore[method-assign]
    raw = {
        "success": True,
        "static": {"score": 1.0, "details": {"total_weight": 1}},
        "runtime": {"score": 1.0, "details": {"total_weight": 1}},
    }
    runner.environment.execute_artifact = lambda artifact, verification_spec: ExecutionResult(  # type: ignore[method-assign]
        success=True, raw=raw, stdout="", stderr=""
    )

    with output.console.capture() as captured:
        payload = runner.run()

    by_id = {record["test_id"]: record for record in payload["results"]}
    assert by_id["e-cut"]["model_call"]["finish_reason"] == "length"
    assert by_id["e-cut"]["model_call"]["truncated"] is True
    assert by_id["e-full"]["model_call"]["finish_reason"] == "stop"
    assert by_id["e-full"]["model_call"]["truncated"] is False
    assert payload["metadata"]["truncated_test_ids"] == ["e-cut"]
    assert "1 of 2 completion(s) hit the token limit" in captured.get()


def test_truncation_warning_is_silent_when_nothing_truncated() -> None:
    with output.console.capture() as captured:
        output.print_truncation_warning([], total=5)

    assert captured.get() == ""


def test_truncation_warning_names_model_and_tests() -> None:
    with output.console.capture() as captured:
        output.print_truncation_warning(["e-a", "e-b"], total=10, label="qwen4")

    text = captured.get()
    assert "2 of 10 completion(s) for qwen4 hit the token limit" in text
    assert "e-a, e-b" in text


def test_multi_model_payload_lists_truncated_tests_per_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json

    from wp_bench.core import MultiModelRunner
    from wp_bench.models import ModelGeneration

    class FakeEnvironment:
        image_id = "sha256:test"

        def release(self) -> None: ...
        def close(self) -> None: ...
        def setup(self, *, capture_baseline: bool = True) -> None: ...
        def reset(self) -> None: ...

        def execute_artifact(self, artifact: object, spec: dict) -> ExecutionResult:
            raw = {
                "success": True,
                "static": {"score": 1.0, "details": {"total_weight": 1}},
                "runtime": {"score": 1.0, "details": {"total_weight": 1}},
            }
            return ExecutionResult(success=True, raw=raw, stdout="", stderr="")

    class FakeModel:
        def __init__(self, model_config: ModelConfig, system_prompt: str | None = None):
            self.name = model_config.name

        def generate_with_metadata(self, prompt: str) -> ModelGeneration:
            cut = self.name == "thinker"
            return ModelGeneration(
                text="" if cut else "<?php echo 1;",
                raw_response=None,
                retry_count=0,
                latency_ms=1.0,
                provider_response_id="r",
                finish_reason="length" if cut else "stop",
            )

    config = HarnessConfig(
        dataset=DatasetConfig(source="local", name="wp-core-v1"),
        models=[ModelConfig(name="thinker"), ModelConfig(name="answerer")],
        grader=GraderConfig(kind="cli"),
        run=RunConfig(),
        output=OutputConfig(path=tmp_path / "results.json", jsonl_path=None),
    )
    monkeypatch.setattr("wp_bench.core.ModelInterface", FakeModel)
    monkeypatch.setattr("wp_bench.core.load_tests", lambda dataset: [_execution_test("e-one")])
    runner = MultiModelRunner(config)
    runner.environment = FakeEnvironment()  # type: ignore[assignment]

    with output.console.capture() as captured:
        runner.run()

    payload = json.loads(max(tmp_path.glob("results_*.json")).read_text())
    assert payload["models"]["thinker"]["truncated_test_ids"] == ["e-one"]
    assert payload["models"]["answerer"]["truncated_test_ids"] == []
    text = captured.get()
    assert "1 of 1 completion(s) for thinker hit the token limit" in text
    assert "for answerer" not in text
