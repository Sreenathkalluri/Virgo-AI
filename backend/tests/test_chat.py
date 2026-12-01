import io
import unittest
from unittest.mock import patch
import main
import llm
from fastapi import HTTPException
from pydantic import ValidationError


class ChatTests(unittest.TestCase):
    def test_blank_question(self):
        with self.assertRaises(ValidationError):
            main.ChatRequest(question=" ",snapshot_date="2026-10-21")

    @patch("orchestrator.run_chat")
    @patch("pms_cache.cache")
    @patch("pms_config.authorized_property")
    def test_chat_uses_a_validated_property_and_live_tools(self, authorize, cache, run):
        from types import SimpleNamespace
        from datetime import timezone

        authorize.return_value = SimpleNamespace(id="hotel-001", timezone=timezone.utc)
        run.return_value = {"answer": "Ready"}
        user = {"email": "operator@example.com"}
        request = main.ChatRequest(question="Review", snapshot_date="2026-10-21")
        self.assertEqual(main.chat("hotel-001", request, user), {"answer": "Ready", "data_status": {}, "tool_calls": []})
        authorize.assert_called_once_with("hotel-001", user)
        self.assertTrue(callable(run.call_args.kwargs["tool_executor"]))
        self.assertIn("get_occupancy", [tool["function"]["name"] for tool in run.call_args.kwargs["definitions"]])

    @patch("routes.chat.chat")
    def test_alias(self, chat):
        request = main.ChatRequest(question="Review", snapshot_date="2026-10-21")
        user = {"email": "operator@example.com"}
        main.rag_chat("hotel-001", request, user)
        chat.assert_called_once_with("hotel-001", request, user)

    def test_only_unified_chat_in_docs(self):
        self.assertNotIn("/hotels/{hotel_id}/chat/rag",main.app.openapi()["paths"])

    @patch.dict("os.environ",{"LLM_API_KEY":""})
    def test_missing_key(self):
        with self.assertRaises(HTTPException):
            llm.complete([])

    @patch.dict("os.environ",{"LLM_API_KEY":"test"})
    @patch("llm.urlopen")
    def test_provider_response(self,urlopen):
        urlopen.return_value.__enter__.return_value=io.BytesIO(
            b'{"choices":[{"message":{"role":"assistant","content":"Answer"},"finish_reason":"stop"}]}')
        self.assertEqual(llm.complete([])[0],"Answer")
