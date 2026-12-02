
from healix.rag import ingest, retrieve

print("Indexing knowledge base...")
count = ingest()
print(f"Indexed {count} chunks")

print("\nTesting retrieval...")
results = retrieve("Why is a Kubernetes container being OOMKilled?")

for result in results:
    print("\nSource:", result["source"])
    print(result["text"])
