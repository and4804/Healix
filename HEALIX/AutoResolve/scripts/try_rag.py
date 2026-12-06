import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # run from anywhere


from healix.rag import ingest, retrieve

print("Indexing knowledge base...")
count = ingest()
print(f"Indexed {count} chunks")

print("\nTesting retrieval...")
results = retrieve("Why is a Kubernetes container being OOMKilled?")

for result in results:
    print("\nSource:", result["source"])
    print(result["text"])
