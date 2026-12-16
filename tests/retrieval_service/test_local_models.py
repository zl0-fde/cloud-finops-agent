"""The CPU model adapters, with the model replaced by fakes: no download, no network."""

import numpy as np
import pytest

from finops_agent.retrieval_service.bootstrap import build_knowledge_base
from finops_agent.retrieval_service.local_models import (
    FastEmbedEmbedder,
    ModelUnavailable,
    OnnxCrossEncoderReranker,
    make_reranker,
)
from finops_agent.retrieval_service.prebuilt import _vector_path
from finops_agent.retrieval_service.rerank import LexicalReranker


class FakeTextEmbedding:
    """Stands in for fastembed: a fixed vector per text, a marker for queries."""

    def __init__(self, dimensions=384):
        self.dimensions = dimensions
        self.queries = []

    def _vector(self, text):
        rng = np.random.default_rng(abs(hash(text)) % 2**32)
        return rng.normal(size=self.dimensions) * 3

    def embed(self, texts, batch_size=64):
        return (self._vector(text) for text in texts)

    def query_embed(self, text):
        self.queries.append(text)
        return iter([self._vector("query: " + text)])


def test_embedder_returns_unit_vectors_of_the_declared_size():
    fake = FakeTextEmbedding()
    embedder = FastEmbedEmbedder(model=fake)
    assert (embedder.model_id, embedder.dimensions) == ("BAAI/bge-small-en-v1.5", 384)
    documents = embedder.embed_documents(["a", "b", "c"])
    assert documents.shape == (3, 384)
    assert np.allclose(np.linalg.norm(documents, axis=1), 1.0)
    query = embedder.embed_query("who approves")
    assert query.shape == (384,) and fake.queries == ["who approves"]
    assert embedder.embed_documents([]).shape == (0, 384)


def test_embedder_refuses_vectors_of_the_wrong_size():
    embedder = FastEmbedEmbedder(model=FakeTextEmbedding(dimensions=768))
    with pytest.raises(ModelUnavailable, match="768"):
        embedder.embed_documents(["a"])


def test_reranker_orders_by_the_model_and_keeps_the_calibrated_match_gate():
    def scorer(query, passages):
        return [5.0 if "approve" in passage else -5.0 for passage in passages]

    reranker = OnnxCrossEncoderReranker(scorer=scorer)
    passages = ["Retention of logs", "The CFO must approve commitment purchases"]
    ranked, matched = reranker.score_with_match("who must approve a purchase", passages)
    assert ranked[1] > 0.99 and ranked[0] < 0.01
    assert matched == LexicalReranker().match_scores("who must approve a purchase", passages)
    assert reranker.score_with_match("q", []) == ([], [])

    broken = OnnxCrossEncoderReranker(scorer=lambda q, p: [1.0])
    with pytest.raises(ModelUnavailable):
        broken.score("q", ["a", "b"])


def test_the_reranker_is_chosen_by_environment_and_defaults_to_the_stand_in(monkeypatch, tmp_path):
    monkeypatch.delenv("FINOPS_RERANK_MODEL", raising=False)
    assert isinstance(make_reranker(), LexicalReranker)
    assert isinstance(make_reranker("lexical"), LexicalReranker)
    with pytest.raises(ModelUnavailable):
        make_reranker("no-such-model")
    with pytest.raises(ModelUnavailable):  # a folder without a model in it
        make_reranker(str(tmp_path))


def test_a_model_reranker_plugs_into_the_search_without_changing_the_pipeline():
    def scorer(query, passages):
        return [float("POL-FIN-003" in passage) for passage in passages]

    knowledge = build_knowledge_base(reranker=OnnxCrossEncoderReranker(scorer=scorer))
    assert knowledge.service.rerank_model == "gte-reranker-modernbert-base"


def test_vector_files_for_hugging_face_ids_stay_in_one_folder(tmp_path):
    assert _vector_path(tmp_path, "BAAI/bge-small-en-v1.5").parent == tmp_path
    assert _vector_path(tmp_path, "local-hashing-1024").name == "vectors-local-hashing-1024.npz"
