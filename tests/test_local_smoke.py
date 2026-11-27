from __future__ import annotations

import argparse
import time
import unittest

from jarvis.local_smoke import (
    EXPECTED_VALUE,
    _MeasuredProvider,
    _confirm,
    _loaded_model_snapshot,
    _loopback_url,
    _version_snapshot,
)
from jarvis.models.base import ModelRequest, ModelResponse


class LocalSmokeSafetyTests(unittest.TestCase):
    def test_loaded_model_snapshot_is_bounded_and_contains_only_numeric_metrics(self) -> None:
        snapshot = _loaded_model_snapshot(
            {
                "models": [
                    {"name": "other-model", "size": 7},
                    {"name": ["malformed untrusted value"], "model": {"unexpected": True}},
                    {
                        "name": "test-model",
                        "size": 3_300_000_000,
                        "size_vram": 2_000_000_000,
                        "context_length": 8_192,
                        "private_metadata": "must not be copied",
                    },
                ]
            },
            "test-model",
        )

        self.assertEqual(snapshot, {
            "available": True,
            "loaded": True,
            "source": "ollama_api_ps_snapshot",
            "is_peak": False,
            "allocated_bytes": 3_300_000_000,
            "vram_bytes": 2_000_000_000,
            "context_tokens": 8_192,
        })
        self.assertEqual(_loaded_model_snapshot({"models": []}, "test-model")["loaded"], False)
        self.assertFalse(_loaded_model_snapshot({"models": "bad"}, "test-model")["available"])
        self.assertEqual(_version_snapshot({"version": "0.40.7"}), {"available": True, "version": "0.40.7"})
        self.assertFalse(_version_snapshot({"version": "bad\nvalue"})["available"])

    def test_measured_provider_reports_only_timings_and_token_counts(self) -> None:
        class Provider:
            def complete(self, _request: ModelRequest) -> ModelResponse:
                return ModelResponse(
                    "private model text is omitted",
                    usage={"input_tokens": 12, "output_tokens": 5},
                    raw={
                        "total_duration": 1_250_000_000,
                        "load_duration": 200_000_000,
                        "prompt_eval_duration": 300_000_000,
                        "eval_duration": 700_000_000,
                        "message": {"content": "private model text is omitted"},
                    },
                )

        started = time.perf_counter()
        measured = _MeasuredProvider(Provider(), started)
        measured.complete(ModelRequest("test", [], [], max_output_tokens=16))

        self.assertIsNotNone(measured.first_response_seconds)
        self.assertGreaterEqual(measured.first_response_seconds, 0)
        self.assertEqual(len(measured.requests), 1)
        request = measured.requests[0]
        self.assertEqual(request["input_tokens"], 12)
        self.assertEqual(request["output_tokens"], 5)
        self.assertEqual(request["provider_total_seconds"], 1.25)
        self.assertEqual(request["model_load_seconds"], 0.2)
        self.assertEqual(request["prompt_evaluation_seconds"], 0.3)
        self.assertEqual(request["generation_seconds"], 0.7)
        self.assertNotIn("private model text", str(request))

    def test_measured_provider_sanitizes_failed_request_details(self) -> None:
        class Provider:
            def complete(self, _request: ModelRequest) -> ModelResponse:
                raise RuntimeError("private prompt was rejected")

        measured = _MeasuredProvider(Provider(), time.perf_counter())
        with self.assertRaisesRegex(RuntimeError, "private prompt"):
            measured.complete(ModelRequest("test", [], [], max_output_tokens=16))

        self.assertEqual(len(measured.requests), 1)
        self.assertEqual(measured.requests[0]["error_type"], "RuntimeError")
        self.assertNotIn("private prompt", str(measured.requests[0]))

    def test_loopback_url_accepts_local_api_bases(self) -> None:
        self.assertEqual(_loopback_url("http://127.0.0.1:11434/api"), "http://127.0.0.1:11434/api")
        self.assertEqual(_loopback_url("http://[::1]:11434/api"), "http://[::1]:11434/api")

    def test_loopback_url_rejects_nonlocal_or_ambiguous_endpoints(self) -> None:
        for value in (
            "https://127.0.0.1/v1",
            "http://models.example/v1",
            "http://localhost:11434/v1",
            "http://127.0.0.1.evil.example/v1",
            "http://user:secret@127.0.0.1/v1",
            "http://127.0.0.1/v1?token=secret",
            "http://127.0.0.1:99999/v1",
            "http://[broken/v1",
            "http://127.0.0.1/proxy/api",
        ):
            with self.subTest(value=value), self.assertRaises(argparse.ArgumentTypeError):
                _loopback_url(value)

    def test_smoke_tool_only_returns_the_allowlisted_value(self) -> None:
        self.assertEqual(_confirm({"value": EXPECTED_VALUE}, None), {
            "confirmed": True,
            "value": EXPECTED_VALUE,
        })
        self.assertFalse(_confirm({"value": "anything-else"}, None)["confirmed"])


if __name__ == "__main__":
    unittest.main()
