"""Property-scoped semantic retrieval over operator-approved documents."""
import hashlib
import json
import logging
import os
from contextlib import contextmanager

from fastapi import HTTPException
from langchain_core.embeddings import Embeddings
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis import Redis

from embeddings import BATCH_SIZE, DIMENSIONS, MODEL, OpenAIEmbeddings
from pms_privacy import redact
from text_splitting import split_record_text

TOOL_NAME = "search_hotel_knowledge"
BOOKING_TOOL_NAME = "search_similar_bookings"
TOP_K = 5
logger = logging.getLogger(__name__)


class KnowledgeQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=1000)


TOOL = {"type": "function", "function": {
    "name": TOOL_NAME,
    "description": "Search the selected hotel's policies, SOPs and reference documents. "
                   "Do not use for operational counts, exact reservations or live availability.",
    "parameters": KnowledgeQuery.model_json_schema(),
}}
BOOKING_TOOL = {"type": "function", "function": {
    "name": BOOKING_TOOL_NAME,
    "description": "Find similar anonymized booking profiles by stay dates, duration, status or party size. "
                   "Use exact reservation lookup first if the user supplies a reservation reference.",
    "parameters": KnowledgeQuery.model_json_schema(),
}}


class KnowledgeEmbeddings(Embeddings):
    def embed_documents(self, texts):
        return OpenAIEmbeddings().encode(texts).tolist()

    def embed_query(self, text):
        return OpenAIEmbeddings().encode(text).tolist()


def property_prefix(prop, corpus="knowledge"):
    identity = json.dumps([prop.id, prop.provider, prop.source_id])
    return f"hotel-{corpus}-v1-" + hashlib.sha256(identity.encode()).hexdigest()


@contextmanager
def knowledge_connection(url):
    tls = {"ssl_check_hostname": True} if url.startswith("rediss://") else {}
    with Redis.from_url(url, socket_connect_timeout=3, socket_timeout=5, **tls) as client:
        yield client


def vector_store(client, index_name, *, from_existing):
    from langchain_redis import RedisConfig, RedisVectorStore

    config = RedisConfig(
        redis_client=client, index_name=index_name, from_existing=from_existing,
        embedding_dimensions=DIMENSIONS, distance_metric="COSINE",
        metadata_schema=[{"name": "source", "type": "text"}],
    )
    return RedisVectorStore(KnowledgeEmbeddings(), config=config)


def publish_knowledge(prop, documents, url, *, corpus="knowledge"):
    """Publish a complete corpus only after every batch has been indexed."""
    chunks = [
        (redact(source), chunk.strip())
        for source, text in documents
        for chunk in split_record_text(redact(text))
        if chunk.strip()
    ]
    if not chunks and corpus == "knowledge":
        raise ValueError("No searchable document text was found.")
    digest = hashlib.sha256(json.dumps([MODEL, chunks]).encode()).hexdigest()
    prefix = property_prefix(prop, corpus)
    index_name = f"{prefix}-{digest}"
    with knowledge_connection(url) as client:
        pointer = prefix + ":active"
        if client.get(pointer) != digest.encode("ascii"):
            store = vector_store(client, index_name, from_existing=False)
            for start in range(0, len(chunks), BATCH_SIZE):
                batch = chunks[start:start + BATCH_SIZE]
                store.add_texts(
                    [text for _, text in batch],
                    metadatas=[{"source": source} for source, _ in batch],
                    keys=[str(index) for index in range(start, start + len(batch))],
                )
            client.set(pointer, digest)
    return len(chunks)


def search_knowledge(prop, arguments, *, corpus="knowledge"):
    try:
        query = KnowledgeQuery.model_validate(arguments).query
    except ValidationError:
        return {"error": "invalid_knowledge_query"}
    url = os.getenv("KNOWLEDGE_REDIS_URL")
    if not url:
        return {"error": "knowledge_not_configured"}

    prefix = property_prefix(prop, corpus)
    try:
        with knowledge_connection(url) as client:
            digest = client.get(prefix + ":active")
            if not digest:
                return {"error": "knowledge_not_indexed"}
            generation = digest.decode("ascii")
            if len(generation) != 64 or any(c not in "0123456789abcdef" for c in generation):
                return {"error": "knowledge_unavailable"}
            store = vector_store(client, f"{prefix}-{generation}", from_existing=True)
            retriever = store.as_retriever(search_kwargs={"k": TOP_K})
            documents = retriever.invoke(redact(query))
    except HTTPException:
        return {"error": "knowledge_embeddings_unavailable"}
    except Exception as exc:
        # RedisVL versions expose different connection and index exception classes.
        logger.warning("Hotel knowledge retrieval failed (%s)", type(exc).__name__)
        return {"error": "knowledge_unavailable"}
    return {
        "data": {"available": True, "matches": len(documents)},
        "excerpts": [
            {"document": doc.metadata.get("source"), "text": doc.page_content}
            for doc in documents
        ],
    }
