"""Regression test: Gemini sometimes answers the planner with nothing (MALFORMED_FUNCTION_CALL)."""
import io
import json
import os
import unittest
from unittest.mock import patch

from brain import llm

MALFORMED = RuntimeError(f"{llm.GEMINI_EMPTY_PREFIX} (finishReason=MALFORMED_FUNCTION_CALL). If this says MAX_TOKENS, raise JARVIS_MAX_TOKENS.")


class GeminiEmptyAnswerTests(unittest.TestCase):
    @patch.dict(os.environ, {"JARVIS_GEMINI_API_KEY": "k", "JARVIS_CLOUD_PROVIDER": "gemini",
                             "JARVIS_GEMINI_BACKUP_MODEL": "gemini-flash-latest"})
    @patch.object(llm, "is_internet_available", return_value=True)
    def test_malformed_function_call_is_asked_again_instead_of_falling_back(self, _online):
        plan = '{"actions": [{"tool": "read_last_written", "args": {}}], "reply": "Reading it."}'
        with patch.object(llm, "_request_gemini", side_effect=[MALFORMED, ("gemini-3.5-flash-lite", plan)]) as request, \
                patch.object(llm.local_model, "available") as local:
            content, ok = llm.complete([{"role": "user", "content": "read it to me"}], "SYS", json_mode=True)
        self.assertTrue(ok)
        self.assertEqual(content, plan)
        self.assertEqual(request.call_count, 2)
        self.assertIsNone(request.call_args.kwargs.get("model"))  # the same fast model, not the slower backup
        local.assert_not_called()

    @patch.dict(os.environ, {"JARVIS_GEMINI_API_KEY": "k"})
    def test_request_turns_off_native_function_calling(self):
        sent = {}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None):
            sent.update(json.loads(request.data))
            return Response(json.dumps({"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}).encode())

        with patch.object(llm.urllib.request, "urlopen", side_effect=fake_urlopen):
            llm._request_gemini([{"role": "user", "content": "hi"}], "SYS", json_mode=True)
        self.assertEqual(sent["toolConfig"], {"functionCallingConfig": {"mode": "NONE"}})


if __name__ == "__main__":
    unittest.main()
