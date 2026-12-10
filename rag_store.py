"""Markdown-backed RAG store, rebuilt automatically when its source files change.

Render's free filesystem is ephemeral, so the Markdown files are the source of
truth. Chroma's local persistent directory is only a cache and can be recreated.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
import threading
from pathlib import Path
from typing import Any


KNOWLEDGE_DIR = Path(__file__).resolve().parent / "knowledge_base"
COLLECTION_NAME = "funding_rate_knowledge"
CHUNK_CHARS = 2400
CHUNK_OVERLAP = 250
EMBED_BATCH_SIZE = 64
_lock = threading.Lock()
_collection = None
_indexed_fingerprint: str | None = None


def _source_files() -> list[Path]:
    files = sorted(KNOWLEDGE_DIR.glob("*.md"))
    if not files:
        raise RuntimeError(f"RAG 知識文件不存在：{KNOWLEDGE_DIR}")
    return files


def _read_sources() -> tuple[list[tuple[str, str]], str]:
    sources = []
    digest = hashlib.sha256()
    for path in _source_files():
        content = path.read_text(encoding="utf-8")
        digest.update(path.name.encode("utf-8"))
        digest.update(content.encode("utf-8"))
        sources.append((path.name, content))
    return sources, digest.hexdigest()


def _split_markdown(source: str, content: str) -> list[dict[str, Any]]:
    """Split on Markdown headings first, then into bounded overlapping chunks."""
    sections: list[tuple[str, str]] = []
    current_heading = source
    current_lines: list[str] = []
    for line in content.splitlines():
        if line.startswith("#"):
            if current_lines:
                sections.append((current_heading, "\n".join(current_lines).strip()))
            current_heading = line.lstrip("# ").strip() or source
            current_lines = [line]
        else:
            current_lines.append(line)
    if current_lines:
        sections.append((current_heading, "\n".join(current_lines).strip()))

    chunks: list[dict[str, Any]] = []
    for heading, text in sections:
        if not text:
            continue
        start = 0
        while start < len(text):
            end = min(start + CHUNK_CHARS, len(text))
            if end < len(text):
                boundary = text.rfind("\n", start + CHUNK_CHARS // 2, end)
                if boundary > start:
                    end = boundary
            body = text[start:end].strip()
            if body:
                chunks.append({
                    "text": f"文件：{source}\n章節：{heading}\n\n{body}",
                    "source": source,
                    "section": heading[:300],
                    "chunk": len(chunks),
                })
            if end >= len(text):
                break
            start = max(start + 1, end - CHUNK_OVERLAP)
    return chunks


def _embed(client: Any, texts: list[str], task_type: str) -> list[list[float]]:
    from google.genai import types

    response = client.models.embed_content(
        model=os.environ.get("GEMINI_EMBEDDING_MODEL", "gemini-embedding-001"),
        contents=texts,
        config=types.EmbedContentConfig(task_type=task_type),
    )
    embeddings = getattr(response, "embeddings", None) or []
    vectors = [list(item.values) for item in embeddings]
    if len(vectors) != len(texts):
        raise RuntimeError("Gemini Embedding 回傳筆數與輸入不一致")
    return vectors


def _open_collection():
    import chromadb

    db_path = os.environ.get(
        "CHROMA_DB_PATH", os.path.join(tempfile.gettempdir(), "funding-rate-chroma")
    )
    os.makedirs(db_path, exist_ok=True)
    database = chromadb.PersistentClient(path=db_path)
    return database, database.get_or_create_collection(
        name=COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )


def _ensure_index(client: Any):
    global _collection, _indexed_fingerprint
    sources, fingerprint = _read_sources()
    chunks = [chunk for name, content in sources for chunk in _split_markdown(name, content)]
    if _collection is not None and _indexed_fingerprint == fingerprint:
        return _collection

    with _lock:
        if _collection is not None and _indexed_fingerprint == fingerprint:
            return _collection
        database, collection = _open_collection()
        stored_fingerprint = (collection.metadata or {}).get("source_fingerprint")
        if collection.count() == len(chunks) and stored_fingerprint == fingerprint:
            _collection = collection
            _indexed_fingerprint = fingerprint
            return collection

        # Re-index only our named collection; source Markdown remains authoritative.
        database.delete_collection(COLLECTION_NAME)
        collection = database.create_collection(
            name=COLLECTION_NAME,
            metadata={
                "hnsw:space": "cosine",
                "source_fingerprint": fingerprint,
            },
        )
        for offset in range(0, len(chunks), EMBED_BATCH_SIZE):
            batch = chunks[offset:offset + EMBED_BATCH_SIZE]
            vectors = _embed(client, [item["text"] for item in batch], "RETRIEVAL_DOCUMENT")
            collection.add(
                ids=[f"{item['source']}:{item['chunk']}" for item in batch],
                documents=[item["text"] for item in batch],
                embeddings=vectors,
                metadatas=[{"source": item["source"], "section": item["section"]} for item in batch],
            )
        if collection.count() != len(chunks):
            raise RuntimeError("ChromaDB 索引筆數不完整，請重新嘗試建立索引")
        _collection = collection
        _indexed_fingerprint = fingerprint
        return collection


def search_arbitrage_knowledge(query: str, client: Any, top_k: int = 4) -> dict[str, Any]:
    """Embed a query, run cosine similarity search, and return cited chunks."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query 必須是非空字串")
    query = query.strip()[:1500]
    collection = _ensure_index(client)
    vector = _embed(client, [query], "RETRIEVAL_QUERY")[0]
    result = collection.query(
        query_embeddings=[vector],
        n_results=min(max(1, int(top_k)), max(1, collection.count())),
        include=["documents", "metadatas", "distances"],
    )
    documents = (result.get("documents") or [[]])[0]
    metadatas = (result.get("metadatas") or [[]])[0]
    distances = (result.get("distances") or [[]])[0]
    matches = []
    for document, metadata, distance in zip(documents, metadatas, distances):
        matches.append({
            "source": metadata.get("source", "unknown"),
            "section": metadata.get("section", ""),
            "distance": round(float(distance), 4),
            "text": document,
        })
    return {"query": query, "count": len(matches), "matches": matches}
