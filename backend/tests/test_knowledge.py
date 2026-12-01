from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import fakeredis
from langchain_core.documents import Document

from index_knowledge import booking_profiles
from knowledge import TOP_K, property_prefix, publish_knowledge, search_knowledge


class KnowledgeTests(TestCase):
    def setUp(self):
        self.client = fakeredis.FakeRedis()
        self.prop = SimpleNamespace(id="hotel-a", provider="mews", source_id="source-a")
        self.other = SimpleNamespace(id="hotel-b", provider="mews", source_id="source-b")
        self.url = "redis://localhost"
        connection = patch("knowledge.knowledge_connection", return_value=nullcontext(self.client))
        connection.start()
        self.addCleanup(connection.stop)
        env = patch.dict("os.environ", {"KNOWLEDGE_REDIS_URL": self.url})
        env.start()
        self.addCleanup(env.stop)
        factory = patch("knowledge.vector_store")
        self.factory = factory.start()
        self.addCleanup(factory.stop)

    def test_search_uses_only_the_authorized_property_generation(self):
        store = self.factory.return_value
        store.as_retriever.return_value.invoke.return_value = [
            Document(page_content="Check-in begins at 3 PM.", metadata={"source": "policy.md"})
        ]
        publish_knowledge(self.prop, [("policy.md", "Check-in begins at 3 PM.")], self.url)
        indexed_name = self.factory.call_args.args[1]

        result = search_knowledge(self.prop, {"query": "When is check-in?"})

        self.factory.assert_called_with(self.client, indexed_name, from_existing=True)
        store.as_retriever.assert_called_once_with(search_kwargs={"k": TOP_K})
        self.assertEqual(result["excerpts"][0]["document"], "policy.md")
        self.factory.reset_mock()
        self.assertEqual(search_knowledge(self.other, {"query": "Check-in?"}),
                         {"error": "knowledge_not_indexed"})
        self.assertEqual(search_knowledge(self.prop, {"query": "check-in", "property_id": "hotel-b"}),
                         {"error": "invalid_knowledge_query"})
        self.factory.assert_not_called()

    def test_failed_republication_keeps_previous_generation(self):
        publish_knowledge(self.prop, [("policy.md", "Check in at 3 PM.")], self.url)
        pointer = property_prefix(self.prop) + ":active"
        previous = self.client.get(pointer)
        self.factory.return_value.add_texts = Mock(side_effect=RuntimeError)
        with self.assertRaises(RuntimeError):
            publish_knowledge(self.prop, [("policy.md", "Check in at 4 PM.")], self.url)
        self.assertEqual(self.client.get(pointer), previous)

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
        publish_knowledge(self.prop, profiles, self.url, corpus="bookings")
        self.assertEqual(search_knowledge(self.prop, {"query": "Two nights?"}),
                         {"error": "knowledge_not_indexed"})
