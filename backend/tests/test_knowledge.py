from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from embeddings import DIMENSIONS, EmbeddingResult
from index_knowledge import booking_profiles
from knowledge import TOP_K, property_prefix, publish_knowledge, search_knowledge


class KnowledgeTests(TestCase):
    def setUp(self):
        self.prop = SimpleNamespace(id="hotel-a", provider="mews", source_id="source-a")
        self.other = SimpleNamespace(id="hotel-b", provider="mews", source_id="source-b")

    @patch("knowledge.OpenAIEmbeddings")
    @patch("knowledge.knowledge_connection")
    def test_search_uses_only_authorized_property_and_limits_results(self, connect, model):
        connection = connect.return_value.__enter__.return_value
        connection.execute.return_value.fetchone.return_value = {"exists": 1}
        connection.execute.return_value.fetchall.return_value = [
            {"document": "policy.md", "text": "Check-in begins at 3 PM."}
        ]
        model.return_value.encode.return_value = EmbeddingResult([1] * DIMENSIONS)
        result = search_knowledge(self.prop, {"query": "When is check-in?"})
        params = connection.execute.call_args.args[1]
        self.assertEqual(params[0], property_prefix(self.prop))
        self.assertEqual(params[-1], TOP_K)
        self.assertEqual(result["excerpts"][0]["document"], "policy.md")
        connection.execute.return_value.fetchone.return_value = None
        self.assertEqual(search_knowledge(self.other, {"query": "Check-in?"}),
                         {"error": "knowledge_not_indexed"})
        self.assertEqual(search_knowledge(self.prop, {"query": "check-in", "property_id": "hotel-b"}),
                         {"error": "invalid_knowledge_query"})

    @patch("knowledge.knowledge_connection")
    @patch("knowledge.OpenAIEmbeddings")
    def test_failed_embeddings_leave_published_corpus_untouched(self, model, connect):
        model.return_value.encode.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            publish_knowledge(self.prop, [("policy.md", "Check in at 4 PM.")])
        connect.assert_not_called()

    def test_booking_profiles_omit_identifiers_and_use_a_separate_index(self):
        row = {"start": "2026-11-01", "end": "2026-11-03", "status": "confirmed",
               "party_size": 2, "id": "booking-secret", "guest_id": "guest-secret"}
        with patch("pms_cache.cache") as cache:
            cache.return_value.scan.return_value = ({}, [[row, row]])
            profiles = list(booking_profiles(self.prop))
            cache.return_value.scan.assert_called_once_with(self.prop, "reservations")
        self.assertEqual(len(profiles), 1)
        self.assertIn("2 nights", profiles[0][1])
        self.assertNotIn("secret", profiles[0][1])
