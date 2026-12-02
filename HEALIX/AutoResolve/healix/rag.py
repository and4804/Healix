
from pathlib import Path

import chromadb
from fastembed import TextEmbedding

# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

KB_DIR = Path("data/kb")
DB_DIR = Path("data/chroma")

MODEL_NAME = "BAAI/bge-small-en-v1.5"
TOP_K = 3

# --------------------------------------------------
# INITIALIZE EMBEDDINGS AND VECTOR DATABASE
# --------------------------------------------------

embedding_model = TextEmbedding(MODEL_NAME)

db = chromadb.PersistentClient(path=str(DB_DIR))

collection = db.get_or_create_collection(
    name="healix_knowledge"
)


# --------------------------------------------------
# LOAD KNOWLEDGE BASE DOCUMENTS
# --------------------------------------------------

def load_documents():
    documents = []

    KB_DIR.mkdir(parents=True, exist_ok=True)

    for file in KB_DIR.glob("*.md"):
        text = file.read_text(encoding="utf-8")

        documents.append((file.name, text))

    return documents


# --------------------------------------------------
# SPLIT DOCUMENTS INTO CHUNKS
# --------------------------------------------------

def chunk_text(text, size=800, overlap=100):
    chunks = []

    start = 0

    while start < len(text):
        end = start + size

        chunks.append(text[start:end])

        start += size - overlap

    return chunks


# --------------------------------------------------
# GENERATE LOCAL EMBEDDINGS
# --------------------------------------------------

def embed(text):
    return list(
        embedding_model.embed([text])
    )[0].tolist()


# --------------------------------------------------
# INGEST DOCUMENTS INTO CHROMADB
# --------------------------------------------------

def ingest():
    documents = load_documents()

    ids = []
    texts = []
    metadatas = []
    embeddings = []

    for filename, content in documents:

        chunks = chunk_text(content)

        for i, chunk in enumerate(chunks):

            ids.append(f"{filename}-{i}")

            texts.append(chunk)

            metadatas.append({
                "source": filename
            })

            embeddings.append(embed(chunk))

    if ids:

        collection.upsert(
            ids=ids,
            documents=texts,
            metadatas=metadatas,
            embeddings=embeddings
        )

    return len(ids)


# --------------------------------------------------
# RETRIEVE RELEVANT KNOWLEDGE
# --------------------------------------------------

def retrieve(query, top_k=TOP_K):

    query_embedding = embed(query)

    results = collection.query(
        query_embeddings=[query_embedding],
        n_results=top_k
    )

    retrieved = []

    if not results["documents"]:
        return retrieved

    for text, metadata, distance in zip(
        results["documents"][0],
        results["metadatas"][0],
        results["distances"][0]
    ):

        retrieved.append({
            "text": text,
            "source": metadata["source"],
            "distance": distance
        })

    return retrieved
