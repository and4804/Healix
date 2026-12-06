"""Local RAG over the troubleshooting knowledge base: fastembed embeddings + ChromaDB.

Heavy dependencies (chromadb, fastembed) are imported lazily, so importing this module is
cheap and the rest of HEALIX works without them. The index is built automatically on first
use and rebuilt from data/kb/*.md each process start (the KB is small).

Paths (override with env vars; set HEALIX_VECTOR_DIR to a writable volume in containers):
  HEALIX_KB_DIR      default <project>/data/kb
  HEALIX_VECTOR_DIR  default <project>/data/chroma
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODEL_NAME = os.environ.get("HEALIX_EMBED_MODEL", "BAAI/bge-small-en-v1.5")
TOP_K = 3
MAX_CHUNK_CHARS = 1200

_lock = threading.Lock()
_state: dict = {}


def kb_dir() -> Path:
    return Path(os.environ.get("HEALIX_KB_DIR") or PROJECT_ROOT / "data" / "kb")


def vector_dir() -> Path:
    return Path(os.environ.get("HEALIX_VECTOR_DIR") or PROJECT_ROOT / "data" / "chroma")


# ---------------------------------------------------------------- loading and chunking (no heavy deps)

def load_documents() -> list[tuple[str, str]]:
    d = kb_dir()
    if not d.is_dir():
        return []
    return [(f.name, f.read_text(encoding="utf-8")) for f in sorted(d.glob("*.md"))]


def chunk_text(text: str, size: int = 800, overlap: int = 100) -> list[str]:
    """Fixed-size fallback chunker."""
    step = max(1, size - overlap)
    return [text[i:i + size] for i in range(0, len(text), step) if text[i:i + size].strip()]


def chunk_markdown(text: str) -> list[tuple[str, str]]:
    """Split on '## ' sections so each chunk is one failure type. Returns (section, chunk) pairs."""
    text = text.replace("\r\n", "\n")
    sections: list[tuple[str, list[str]]] = []
    for line in text.split("\n"):
        if line.startswith("## "):
            sections.append((line[3:].strip(), [line]))
        elif sections:
            sections[-1][1].append(line)
        # text before the first '## ' (the document title) is intentionally dropped
    out: list[tuple[str, str]] = []
    for title, lines in sections:
        body = "\n".join(lines).strip()
        if len(body) <= MAX_CHUNK_CHARS:
            out.append((title, body))
        else:
            out.extend((title, c) for c in chunk_text(body, MAX_CHUNK_CHARS, 150))
    if not out and text.strip():                       # document without '## ' headings
        out = [("", c) for c in chunk_text(text)]
    return out


# ---------------------------------------------------------------- lazy heavy components

def _collection():
    with _lock:
        if "collection" not in _state:
            import chromadb
            vector_dir().mkdir(parents=True, exist_ok=True)
            client = chromadb.PersistentClient(path=str(vector_dir()))
            _state["collection"] = client.get_or_create_collection(name="healix_knowledge")
        return _state["collection"]


def _embedder():
    with _lock:
        if "embedder" not in _state:
            from fastembed import TextEmbedding
            _state["embedder"] = TextEmbedding(MODEL_NAME)
        return _state["embedder"]


def embed(text: str) -> list[float]:
    return [float(x) for x in list(_embedder().embed([text]))[0]]


# ---------------------------------------------------------------- ingest / retrieve

def ingest() -> int:
    """(Re)build the index from the KB. Returns the number of chunks indexed."""
    col = _collection()
    ids, texts, metas, vecs = [], [], [], []
    for filename, content in load_documents():
        try:
            col.delete(where={"source": filename})        # drop stale chunks of this file
        except Exception:                                  # noqa: BLE001 - empty collection etc.
            pass
        for i, (section, chunk) in enumerate(chunk_markdown(content)):
            ids.append(f"{filename}-{i}")
            texts.append(chunk)
            metas.append({"source": filename, "section": section})
            vecs.append(embed(chunk))
    if ids:
        col.upsert(ids=ids, documents=texts, metadatas=metas, embeddings=vecs)
    _state["indexed"] = True
    return len(ids)


def ensure_index() -> None:
    if not _state.get("indexed"):
        ingest()


def retrieve(query: str, top_k: int = TOP_K) -> list[dict]:
    """Top-k KB chunks for the query: [{text, source, section, distance}]. Raises if RAG deps are missing."""
    ensure_index()
    col = _collection()
    total = col.count()
    if total == 0:
        return []
    res = col.query(query_embeddings=[embed(query)], n_results=max(1, min(int(top_k), total)))
    if not res.get("documents"):
        return []
    return [
        {"text": t, "source": m.get("source", "unknown"), "section": m.get("section", ""), "distance": d}
        for t, m, d in zip(res["documents"][0], res["metadatas"][0], res["distances"][0])
    ]
