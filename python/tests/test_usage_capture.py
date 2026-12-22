"""Tests for token usage, latency, and cost capture."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import wp_bench.models as models_module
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
from wp_bench.scoring import UsageAggregator


def _response(with_usage: bool = True) -> SimpleNamespace:
    usage = SimpleNamespace(prompt_tokens=100, completion_tokens=50, total_tokens=150)
    return SimpleNamespace(
        choices=[SimpleNamespace(message={"content": "answer"})],
        id="resp-1",
        usage=usage if with_usage else None,
    )


def test_generate_with_metadata_extracts_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(models_module, "completion", lambda **kwargs: _response())
    monkeypatch.setattr(models_module, "completion_cost", lambda response: 0.0123)
    model = ModelInterface(ModelConfig(name="gpt-4o-mini"))

    generation = model.generate_with_metadata("hello")

    assert generation.prompt_tokens == 100
    assert generation.completion_tokens == 50
    assert generation.total_tokens == 150
    assert generation.cost_usd == 0.0123
    assert generation.latency_ms >= 0


def test_generate_with_metadata_handles_missing_usage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(models_module, "completion", lambda **kwargs: _response(with_usage=False))
    monkeypatch.setattr(models_module, "completion_cost", lambda response: 0.0)
    model = ModelInterface(ModelConfig(name="gpt-4o-mini"))

    generation = model.generate_with_metadata("hello")

    assert generation.prompt_tokens is None
    assert generation.completion_tokens is None
    assert generation.total_tokens is None


def test_cost_estimation_failure_does_not_abort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken_cost(response: object) -> float:
        raise RuntimeError("no pricing for model")

    monkeypatch.setattr(models_module, "completion", lambda **kwargs: _response())
    monkeypatch.setattr(models_module, "completion_cost", broken_cost)
    model = ModelInterface(ModelConfig(name="local/unknown-model"))

    generation = model.generate_with_metadata("hello")

    assert generation.text == "answer"
    assert generation.cost_usd is None


def test_usage_dict_shape_matches_canonical_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(models_module, "completion", lambda **kwargs: _response())
    monkeypatch.setattr(models_module, "completion_cost", lambda response: 0.01)
    model = ModelInterface(ModelConfig(name="gpt-4o-mini"))

    usage = model.generate_with_metadata("hello").usage_dict()

    assert set(usage.keys()) == {
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cost_usd",
        "latency_ms",
    }


def test_usage_aggregator_sums_and_percentiles() -> None:
    aggregator = UsageAggregator()
    for latency in (100.0, 200.0, 300.0, 400.0, 500.0):
        aggregator.add(
            {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
                "cost_usd": 0.01,
                "latency_ms": latency,
            }
        )

    summary = aggregator.summary()

    assert summary["prompt_tokens"] == 50
    assert summary["completion_tokens"] == 25
    assert summary["total_tokens"] == 75
    assert summary["estimated_cost_usd"] == 0.05
    assert summary["median_latency_ms"] == 300.0
    assert summary["p95_latency_ms"] == 500.0


def test_usage_aggregator_tolerates_missing_fields() -> None:
    aggregator = UsageAggregator()
    aggregator.add({"latency_ms": 100.0})
    aggregator.add(None)
    aggregator.add({"prompt_tokens": None, "cost_usd": None})

    summary = aggregator.summary()

    assert summary["total_tokens"] == 0
    assert summary["estimated_cost_usd"] is None
    assert summary["median_latency_ms"] == 100.0


def test_result_record_contains_usage_and_model_call(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    test = ExecutionTest(
        id="e-one",
        suite="wp-core-v1",
        prompt="Prompt",
        expected_behavior="expected",
        category="hooks",
        requirements=[],
        test_function=None,
        static_checks={},
        runtime_checks={"assertions": [{"type": "custom_assertion", "code": "return true;", "weight": 1}]},
        reference_solution=None,
        metadata={},
    )
    config = HarnessConfig(
        dataset=DatasetConfig(source="local", name="wp-core-v1"),
        model=ModelConfig(name="gpt-4o-mini"),
        grader=GraderConfig(kind="cli"),
        run=RunConfig(),
        output=OutputConfig(path=tmp_path / "results.json", jsonl_path=None),
    )
    monkeypatch.setattr("wp_bench.core.load_tests", lambda dataset: [test])
    monkeypatch.setattr(models_module, "completion", lambda **kwargs: _response())
    monkeypatch.setattr(models_module, "completion_cost", lambda response: 0.002)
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

    payload = runner.run()

    record = payload["results"][0]
    assert record["usage"]["prompt_tokens"] == 100
    assert record["usage"]["cost_usd"] == 0.002
    assert record["usage"]["latency_ms"] >= 0
    assert record["model_call"]["retry_count"] == 0
    assert record["model_call"]["provider_response_id"] == "resp-1"
    run_usage = payload["metadata"]["usage"]
    assert run_usage["total_tokens"] == 150
    assert run_usage["estimated_cost_usd"] == 0.002


def test_cost_estimation_resolves_litellm_alias_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import litellm
    from litellm.utils import ModelResponse, Usage

    monkeypatch.setitem(
        litellm.model_cost,
        "gemini/test-alias-target",
        {
            "input_cost_per_token": 1.5e-06,
            "output_cost_per_token": 7.5e-06,
            "litellm_provider": "gemini",
            "mode": "chat",
        },
    )
    monkeypatch.setitem(
        litellm.model_cost,
        "gemini/test-alias-model",
        {"alias_of": "gemini/test-alias-target"},
    )

    prefixed = ModelResponse(
        model="gemini/test-alias-model",
        choices=[{"message": {"role": "assistant", "content": "answer"}}],
        usage=Usage(prompt_tokens=178, completion_tokens=2041, total_tokens=2219),
    )
    monkeypatch.setattr(models_module, "completion", lambda **kwargs: prefixed)
    model = ModelInterface(ModelConfig(name="gemini/test-alias-model"))

    generation = model.generate_with_metadata("hello")
    expected = 178 * 1.5e-06 + 2041 * 7.5e-06
    assert generation.cost_usd == pytest.approx(expected)
    assert ModelInterface.estimate_cost(prefixed) == pytest.approx(expected)


def test_cost_estimation_resolves_unprefixed_response_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import litellm
    from litellm.utils import ModelResponse, Usage

    monkeypatch.setitem(
        litellm.model_cost,
        "gemini/test-alias-target-unprefixed",
        {
            "input_cost_per_token": 2.0e-06,
            "output_cost_per_token": 8.0e-06,
            "litellm_provider": "gemini",
            "mode": "chat",
        },
    )
    monkeypatch.setitem(
        litellm.model_cost,
        "gemini/test-alias-unprefixed",
        {"alias_of": "gemini/test-alias-target-unprefixed"},
    )

    # Provider returns bare model name with custom_llm_provider in _hidden_params.
    response = ModelResponse(
        model="test-alias-unprefixed",
        choices=[{"message": {"role": "assistant", "content": "answer"}}],
        usage=Usage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
    )
    response._hidden_params = {"custom_llm_provider": "gemini"}
    monkeypatch.setattr(models_module, "completion", lambda **kwargs: response)
    model = ModelInterface(ModelConfig(name="gemini/test-alias-unprefixed"))

    generation = model.generate_with_metadata("hello")
    expected = 100 * 2.0e-06 + 50 * 8.0e-06
    assert generation.cost_usd == pytest.approx(expected)


def test_resolve_model_cost_alias_handles_chains_cycles_and_concrete_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import litellm

    monkeypatch.setattr(
        litellm,
        "model_cost",
        {
            "provider/concrete": {"input_cost_per_token": 1e-06, "output_cost_per_token": 2e-06},
            "provider/hop-1": {"alias_of": "provider/hop-2"},
            "provider/hop-2": {"alias_of": "provider/concrete"},
            "provider/cycle-a": {"alias_of": "provider/cycle-b"},
            "provider/cycle-b": {"alias_of": "provider/cycle-a"},
            "provider/dangling": {"alias_of": "provider/missing"},
        },
    )

    assert (
        models_module._resolve_model_cost_alias(SimpleNamespace(model="provider/hop-1"))
        == "provider/concrete"
    )
    assert (
        models_module._resolve_model_cost_alias(SimpleNamespace(model="provider/cycle-a"))
        is None
    )
    assert (
        models_module._resolve_model_cost_alias(SimpleNamespace(model="provider/dangling"))
        is None
    )
    # Concrete response model must not be overridden by a configured alias.
    assert (
        models_module._resolve_model_cost_alias(
            SimpleNamespace(model="provider/concrete"),
            configured_model="provider/hop-1",
        )
        is None
    )
    # Unrecognized bare response model falls back to configured alias.
    assert (
        models_module._resolve_model_cost_alias(
            SimpleNamespace(model="unknown-bare-name"),
            configured_model="provider/hop-1",
        )
        == "provider/concrete"
    )
