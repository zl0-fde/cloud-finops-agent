"""The knowledge index built offline and shipped with the package.

Parsing about 100 documents (PDF guides, Word procedures, Excel catalogues,
HTML pages) and embedding about 2,000 passages takes far longer than a cold
start should. So the index is built once, offline, and its result is shipped:

    prebuilt/manifest.json         documents, passage count, hashes, models
    prebuilt/chunks.jsonl.gz       every passage with its metadata
    prebuilt/vectors-<model>.npz   one vector per passage, per embedding model

At start-up ``load_prebuilt`` reads these files; no parser and no document is
needed at run time. The loaded index still goes through the same validation as
a freshly built one before it serves searches (see ``IngestionPipeline``).

Vectors of different models are kept apart: an index built with the local
hashing model cannot answer a query embedded by Cohere, and the loader refuses
to pair them.

Build (from the repository root):

    python -m finops_agent.retrieval_service.prebuilt build --docs "finops documents"
    python -m finops_agent.retrieval_service.prebuilt embed --model cohere.embed-multilingual-v3

``build`` parses and splits the documents and writes the hashing vectors.
``embed`` adds the vectors of another model for the same passages; for the
Bedrock model it needs AWS credentials and costs a little (see the README).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

from finops_agent.retrieval_service.chunking import Chunk, chunk_document
from finops_agent.retrieval_service.documents import (
    SourceDocument,
    load_managed_documents,
    load_public_documents,
    packaged_corpus,
)
from finops_agent.retrieval_service.embedding import Embedder, HashingEmbedder
from finops_agent.retrieval_service.revocation import RevocationList

PREBUILT_DIR = Path(__file__).resolve().parent / "prebuilt"
REGISTER = "hypothetical/meridian/meridian_register.json"
HASHING_MODEL = "local-hashing-1024"
COHERE_MODEL = "cohere.embed-multilingual-v3"
BGE_SMALL = "BAAI/bge-small-en-v1.5"
EMBEDDING_ENV = "FINOPS_EMBEDDING_MODEL"
FORMAT_VERSION = 1


class PrebuiltIndexError(RuntimeError):
    pass


# ------------------------------------------------------------- embedders


def make_embedder(model_id: str | None = None) -> Embedder:
    """The embedder for a model id; the default comes from FINOPS_EMBEDDING_MODEL.

    The local hashing model is the default, so tests and offline evaluation
    never call a paid service. The Bedrock model needs boto3 and credentials.
    """
    model_id = model_id or os.environ.get(EMBEDDING_ENV) or HASHING_MODEL
    if model_id == HASHING_MODEL:
        return HashingEmbedder()
    if model_id == COHERE_MODEL:
        import boto3

        from finops_agent.retrieval_service.bedrock_embedder import BedrockCohereEmbedder

        region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or None
        return BedrockCohereEmbedder(boto3.client("bedrock-runtime", region_name=region))
    if model_id == BGE_SMALL:
        # Local, on the CPU; the model files are downloaded once on first use.
        from finops_agent.retrieval_service.local_models import FastEmbedEmbedder

        return FastEmbedEmbedder(BGE_SMALL)
    raise PrebuiltIndexError(f"Unknown embedding model {model_id!r}")


# ------------------------------------------------------- serialisation


def _chunk_record(chunk: Chunk) -> dict[str, Any]:
    record = asdict(chunk)
    for name in ("effective_from", "effective_to"):
        value = record[name]
        record[name] = value.isoformat() if value else None
    return record


def _chunk_from(record: dict[str, Any]) -> Chunk:
    values = dict(record)
    for name in ("effective_from", "effective_to"):
        values[name] = date.fromisoformat(values[name]) if values[name] else None
    for name in ("section_path", "business_units", "access_roles"):
        values[name] = tuple(values[name])
    return Chunk(**values)


def _document_record(document: SourceDocument) -> dict[str, Any]:
    return {
        "document_id": document.document_id,
        "version": document.version,
        "title": document.title,
        "doc_type": document.doc_type,
        "effective_from": document.effective_from.isoformat() if document.effective_from else None,
        "effective_to": document.effective_to.isoformat() if document.effective_to else None,
        "business_units": list(document.business_units),
        "cloud_provider": document.cloud_provider,
        "access_roles": list(document.access_roles),
        "source_uri": document.source_uri,
        "owner": document.owner,
        "source_format": document.source_format,
        "content_hash": document.content_hash,
    }


def _document_from(record: dict[str, Any]) -> SourceDocument:
    """A document header without its text: enough for validation and version checks."""
    return SourceDocument(
        document_id=record["document_id"],
        version=record["version"],
        title=record["title"],
        doc_type=record["doc_type"],
        blocks=(),
        effective_from=date.fromisoformat(record["effective_from"])
        if record["effective_from"]
        else None,
        effective_to=date.fromisoformat(record["effective_to"]) if record["effective_to"] else None,
        business_units=tuple(record["business_units"]),
        cloud_provider=record["cloud_provider"],
        access_roles=tuple(record["access_roles"]),
        source_uri=record["source_uri"],
        owner=record["owner"],
        source_format=record["source_format"],
        content_hash=record["content_hash"],
    )


def passages_hash(chunks: list[Chunk]) -> str:
    """Identifies the exact passage list a vector file belongs to."""
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk.chunk_id.encode("utf-8"))
        digest.update(chunk.content_hash.encode("utf-8"))
    return digest.hexdigest()


def _vector_path(folder: Path, model_id: str) -> Path:
    # A Hugging Face id has a slash ("BAAI/bge-small-en-v1.5"): keep the file flat.
    return folder / f"vectors-{model_id.replace('/', '--')}.npz"


@dataclass(frozen=True)
class PrebuiltIndex:
    manifest: dict[str, Any]
    documents: tuple[SourceDocument, ...]
    chunks: tuple[Chunk, ...]
    vectors: np.ndarray
    embedding_model: str


def available_models(folder: Path = PREBUILT_DIR) -> list[str]:
    manifest_path = folder / "manifest.json"
    if not manifest_path.exists():
        return []
    return list(json.loads(manifest_path.read_text(encoding="utf-8")).get("vectors", {}))


@lru_cache(maxsize=4)
def load_prebuilt(model_id: str, folder: Path = PREBUILT_DIR) -> PrebuiltIndex:
    """Read the shipped index for one embedding model. Cached per process."""
    manifest_path = folder / "manifest.json"
    if not manifest_path.exists():
        raise PrebuiltIndexError(f"No prebuilt index in {folder}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("format_version") != FORMAT_VERSION:
        raise PrebuiltIndexError("The prebuilt index has an unknown format version")
    if model_id not in manifest.get("vectors", {}):
        raise PrebuiltIndexError(
            f"The prebuilt index has no vectors for {model_id}; "
            f"available: {', '.join(manifest.get('vectors', {})) or 'none'}"
        )
    with gzip.open(folder / "chunks.jsonl.gz", "rt", encoding="utf-8") as handle:
        chunks = tuple(_chunk_from(json.loads(line)) for line in handle if line.strip())
    if (
        len(chunks) != manifest["passage_count"]
        or passages_hash(list(chunks)) != manifest["passages_hash"]
    ):
        raise PrebuiltIndexError("chunks.jsonl.gz does not match the manifest")
    with np.load(_vector_path(folder, model_id)) as data:
        vectors = data["vectors"].astype(np.float32)
        stored_hash = str(data["passages_hash"])
    if stored_hash != manifest["passages_hash"] or len(vectors) != len(chunks):
        raise PrebuiltIndexError(f"The {model_id} vectors belong to another passage list")
    documents = tuple(_document_from(record) for record in manifest["documents"])
    return PrebuiltIndex(manifest, documents, chunks, vectors, model_id)


# --------------------------------------------------------------- build


def collect_documents(docs_root: Path) -> tuple[list[SourceDocument], list[str]]:
    """Every source of the knowledge base: wiki pages, the document register, public pages."""
    documents = list(packaged_corpus())
    managed, skipped = load_managed_documents(docs_root, REGISTER)
    public, public_skipped = load_public_documents(docs_root)
    return documents + managed + public, skipped + public_skipped


def _embed_all(embedder: Embedder, chunks: list[Chunk]) -> np.ndarray:
    texts = [chunk.index_text for chunk in chunks]
    parts = []
    step = 96 * 4
    for start in range(0, len(texts), step):
        for attempt in range(5):
            try:
                parts.append(embedder.embed_documents(texts[start : start + step]))
                break
            except Exception:
                if attempt == 4:
                    raise
                time.sleep(2**attempt)
        print(f"  embedded {min(start + step, len(texts))}/{len(texts)}", flush=True)
    return np.vstack(parts) if parts else np.zeros((0, embedder.dimensions), dtype=np.float32)


def _write_vectors(folder: Path, model_id: str, vectors: np.ndarray, digest: str) -> None:
    np.savez_compressed(
        _vector_path(folder, model_id), vectors=vectors.astype(np.float16), passages_hash=digest
    )


def build(
    docs_root: Path, folder: Path = PREBUILT_DIR, revocations: RevocationList | None = None
) -> dict[str, Any]:
    """Parse, split and write the passages, with the hashing vectors.

    Versions revoked in ``revocations`` (default: FINOPS_REVOCATIONS) get no
    passages; the manifest lists them under "revoked".
    """
    started = time.perf_counter()
    documents, skipped = collect_documents(docs_root)
    revocations = revocations if revocations is not None else RevocationList.from_environment()
    revoked: list[dict[str, str]] = []
    kept: list[SourceDocument] = []
    for document in documents:
        hit = next(
            (
                item
                for item in revocations.active()
                if item.document_id == document.document_id
                and item.version in ("*", document.version)
            ),
            None,
        )
        if hit is None:
            kept.append(document)
        else:
            revoked.append(
                {
                    "document": f"{document.document_id} v{document.version}",
                    "revoked_at": hit.at,
                    "reason": hit.reason,
                    "sequence": str(hit.sequence),
                }
            )
    documents = kept
    seen: set[tuple[str, str]] = set()
    chunks: list[Chunk] = []
    for document in documents:
        if document.key in seen:
            raise PrebuiltIndexError(f"{document.document_id} v{document.version} supplied twice")
        seen.add(document.key)
        chunks += chunk_document(document)
    folder.mkdir(parents=True, exist_ok=True)
    with gzip.GzipFile(folder / "chunks.jsonl.gz", "wb", mtime=0) as raw:
        for chunk in chunks:
            raw.write((json.dumps(_chunk_record(chunk), ensure_ascii=False) + "\n").encode("utf-8"))
    digest = passages_hash(chunks)
    manifest_path = folder / "manifest.json"
    old = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    vectors_meta = {
        model: info
        for model, info in old.get("vectors", {}).items()
        if old.get("passages_hash") == digest and _vector_path(folder, model).exists()
    }
    for stale in folder.glob("vectors-*.npz"):
        if stale.name[len("vectors-") : -len(".npz")] not in vectors_meta:
            stale.unlink()
    hashing = HashingEmbedder()
    _write_vectors(folder, HASHING_MODEL, _embed_all(hashing, chunks), digest)
    vectors_meta[HASHING_MODEL] = {"dimensions": hashing.dimensions, "built_at": _now()}
    manifest = {
        "format_version": FORMAT_VERSION,
        "built_at": _now(),
        "document_count": len(documents),
        "passage_count": len(chunks),
        "passages_hash": digest,
        "max_tokens": max((chunk.token_count for chunk in chunks), default=0),
        "skipped": skipped,
        "revoked": revoked,
        "revocation_version": revocations.version,
        "vectors": vectors_meta,
        "documents": [_document_record(document) for document in documents],
    }
    manifest_path.write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n", "utf-8")
    load_prebuilt.cache_clear()
    print(
        f"{len(documents)} documents, {len(chunks)} passages "
        f"in {time.perf_counter() - started:.1f}s; skipped {len(skipped)}"
    )
    return manifest


def embed(model_id: str, folder: Path = PREBUILT_DIR) -> None:
    """Add the vectors of another model for the passages already built."""
    manifest_path = folder / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    with gzip.open(folder / "chunks.jsonl.gz", "rt", encoding="utf-8") as handle:
        chunks = [_chunk_from(json.loads(line)) for line in handle if line.strip()]
    embedder = make_embedder(model_id)
    tokens = sum(chunk.token_count for chunk in chunks)
    print(f"Embedding {len(chunks)} passages (about {tokens:,} tokens) with {model_id}")
    vectors = _embed_all(embedder, chunks)
    _write_vectors(folder, model_id, vectors, manifest["passages_hash"])
    manifest["vectors"][model_id] = {"dimensions": int(vectors.shape[1]), "built_at": _now()}
    manifest_path.write_text(json.dumps(manifest, indent=1, ensure_ascii=False) + "\n", "utf-8")
    load_prebuilt.cache_clear()


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m finops_agent.retrieval_service.prebuilt")
    commands = parser.add_subparsers(dest="command", required=True)
    build_cmd = commands.add_parser("build", help="parse, split and write hashing vectors")
    build_cmd.add_argument("--docs", type=Path, default=Path("finops documents"))
    embed_cmd = commands.add_parser("embed", help="add the vectors of another model")
    embed_cmd.add_argument("--model", default=COHERE_MODEL)
    args = parser.parse_args(argv)
    if args.command == "build":
        build(args.docs)
    else:
        embed(args.model)
    return 0


if __name__ == "__main__":
    sys.exit(main())
