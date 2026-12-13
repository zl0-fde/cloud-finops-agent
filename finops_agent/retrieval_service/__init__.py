"""The retrieval service: ingestion, the versioned index and hybrid search.

Locally the index, the embedding model and the reranker are deterministic
stand-ins behind the same interfaces as the hosted ones (OpenSearch, a hosted
embedding model and a cross-encoder reranker).
"""
