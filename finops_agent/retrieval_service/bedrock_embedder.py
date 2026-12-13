"""The production embedder: Cohere Embed on Amazon Bedrock, behind the ``Embedder`` interface.

Documents are embedded with ``input_type="search_document"`` and questions with
``"search_query"``, as the model expects. Vectors are normalised to unit length
so the index can use a dot product as cosine similarity.

It is tested with a fake client only. Nothing in this repository calls Bedrock.
"""

from __future__ import annotations

import json
from typing import Any

import numpy as np

DEFAULT_MODEL = "cohere.embed-multilingual-v3"
BATCH_SIZE = 96  # the most texts one request accepts


class EmbeddingFailed(RuntimeError):
    pass


class BedrockCohereEmbedder:
    def __init__(self, client: Any, model_id: str = DEFAULT_MODEL, dimensions: int = 1024) -> None:
        self._client = client
        self.model_id = model_id
        self.dimensions = dimensions

    def _embed(self, texts: list[str], input_type: str) -> np.ndarray:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), BATCH_SIZE):
            batch = texts[start : start + BATCH_SIZE]
            try:
                response = self._client.invoke_model(
                    modelId=self.model_id,
                    body=json.dumps({"texts": batch, "input_type": input_type, "truncate": "END"}),
                    accept="application/json",
                    contentType="application/json",
                )
                embeddings = json.loads(response["body"].read())["embeddings"]
            except Exception as exc:
                raise EmbeddingFailed(f"Embedding failed: {type(exc).__name__}") from None
            if len(embeddings) != len(batch):
                raise EmbeddingFailed("The model returned a different number of vectors")
            vectors += embeddings
        matrix = np.asarray(vectors, dtype=np.float32).reshape(len(texts), -1)
        if matrix.size and matrix.shape[1] != self.dimensions:
            raise EmbeddingFailed(f"Expected {self.dimensions} dimensions, got {matrix.shape[1]}")
        norms = np.linalg.norm(matrix, axis=1, keepdims=True)
        return matrix / np.where(norms == 0, 1, norms)

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dimensions), dtype=np.float32)
        return self._embed(texts, "search_document")

    def embed_query(self, text: str) -> np.ndarray:
        return self._embed([text], "search_query")[0]
