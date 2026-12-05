from __future__ import annotations

"""Phase 2 Verification Tests: Metadata Inheritance, Section Paths & Separate embedding_text."""

import hashlib
import pytest

from md_generator.context import CitationManager, ContextManager
from md_generator.retrieval import BM25Index, EnterpriseHybridRetriever
from md_generator.semantic.chunkers.document import ContextualDocumentChunker, DocumentChunkerConfig
from md_generator.semantic.embedding_text import EmbeddingTextBuilder, EmbeddingTextConfig
from md_generator.semantic.model.schema import CanonicalMetadata, SemanticChunk, SemanticDocument, SourceLocation
from md_generator.vector.model import CollectionConfig, EmbeddingRecord
from md_generator.vector.providers.mock import MockEmbeddingProvider
from md_generator.vector.stores.in_memory import InMemoryVectorStore


def _doc_id(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def test_metadata_inheritance_immutability_and_no_shared_mutation():
    doc_id = _doc_id("phase2-inherit")
    parent_meta = CanonicalMetadata(
        source_type="doc.docx",
        source_path="/uploads/handbook.docx",
        source_uri="file:///uploads/handbook.docx",
        document_id=doc_id,
        tenant_id="tenant_hr",
        filename="handbook.docx",
        document_title="Employee Handbook",
        document_version="v2.1",
        acl=["role:employee"],
        security_classification="confidential",
    )

    content = (
        "# Architecture\n"
        "Core topology overview.\n\n"
        "## Authentication\n"
        "### JWT validation\n"
        "JWT tokens expire after 30 minutes.\n\n"
        "| Role | TTL |\n|---|---|\n| Admin | 15m |\n\n"
        "![Auth Flow](images/auth_flow.png)\n"
        "> **Extracted OCR Text**: Token Issuer Service\n"
    )
    doc = SemanticDocument(document_id=doc_id, sanitized_content=content, metadata=parent_meta)
    chunks = ContextualDocumentChunker().chunk_document(doc)

    tbl_chunks = [c for c in chunks if c.metadata and c.metadata.chunk_type == "table"]
    img_chunks = [c for c in chunks if c.metadata and c.metadata.chunk_type == "image_ocr"]
    unit_chunks = [c for c in chunks if c.metadata and c.metadata.chunk_type == "unit"]
    assert len(tbl_chunks) == 1
    assert len(img_chunks) == 1
    assert len(unit_chunks) >= 2

    # Parent metadata object must remain untouched
    assert parent_meta.table_id is None
    assert parent_meta.figure_id is None
    assert parent_meta.caption is None
    assert parent_meta.chunk_type is None

    # Table-specific metadata must NOT leak into sibling image or unit chunks
    assert tbl_chunks[0].metadata.table_id is not None
    assert img_chunks[0].metadata.table_id is None
    assert img_chunks[0].metadata.figure_id is not None
    assert img_chunks[0].metadata.caption == "Auth Flow"
    assert tbl_chunks[0].metadata.figure_id is None

    # Every chunk inherits immutable doc/tenant/ACL fields
    for c in chunks:
        c.validate()
        assert c.metadata.document_id == doc_id
        assert c.metadata.tenant_id == "tenant_hr"
        assert c.metadata.document_title == "Employee Handbook"
        assert c.metadata.document_version == "v2.1"
        assert c.metadata.acl == ["role:employee"]
        assert c.metadata.security_classification == "confidential"

    # Attempted immutable override via derive_child must not weaken tenant/doc/ACL/classification
    tampered = tbl_chunks[0].metadata.derive_child(
        tenant_id="evil_tenant",
        document_id="0" * 64,
        acl=[],
        security_classification="public",
    )
    assert tampered.tenant_id == "tenant_hr"
    assert tampered.document_id == doc_id
    assert tampered.acl == ["role:employee"]
    assert tampered.security_classification == "confidential"

    # Section hierarchy path accuracy on nested headings
    assert tbl_chunks[0].metadata.section_path == ["Architecture", "Authentication", "JWT validation"]
    assert unit_chunks[1].metadata.section_path == ["Architecture", "Authentication"]


def test_embedding_text_separation_redaction_and_citation_purity():
    builder = EmbeddingTextBuilder(EmbeddingTextConfig(max_prefix_chars=240))
    meta = CanonicalMetadata(
        document_title="Security Manual secret_key=sk-1234567890abcdef1234",
        section_path=["Auth", "JWT Validation"],
        table_id="tbl_1",
        caption="Token Policy for test@corp.com",
    )
    loc = SourceLocation(location_type="pdf", path="/uploads/sec.pdf", page=12)
    raw = "JWT tokens expire after 30 minutes."

    def simple_redact(s: str) -> str:
        return s.replace("sk-1234567890abcdef1234", "[REDACTED_KEY]").replace("test@corp.com", "[MASKED_EMAIL]")

    emb_text = builder.build(raw, metadata=meta, location=loc, redact_fn=simple_redact)
    assert "Document: Security Manual" in emb_text
    assert "Section: Auth > JWT Validation" in emb_text
    assert "Page: 12" in emb_text
    assert "Content: JWT tokens expire after 30 minutes." in emb_text
    assert "sk-1234567890abcdef1234" not in emb_text
    assert "test@corp.com" not in emb_text
    assert "[REDACTED_KEY]" in emb_text

    # Retrieval & CitationManager use sanitized_content ONLY, never embedding_text prefixes
    doc_id = _doc_id("emb-cit-purity")
    chunk = SemanticChunk(
        chunk_id=_doc_id("chk-1"),
        document_id=doc_id,
        sanitized_content=raw,
        metadata=meta,
        lineage=None,
        embedding_text=emb_text,
    )
    p384 = MockEmbeddingProvider(dimension=384)
    v_emb = p384.embed_texts([chunk.embedding_text])[0]
    vstore = InMemoryVectorStore()
    vstore.initialize_collection(CollectionConfig(collection_name="col", dimension=384))
    vstore.upsert_records([
        EmbeddingRecord(
            embedding_id="emb1",
            chunk_id=chunk.chunk_id,
            document_id=doc_id,
            vector=v_emb,
            dimension=384,
            provider_name="mock",
            model_name="mock",
            model_version="1.0",
            sanitized_content=chunk.sanitized_content,
            semantic_key="k1",
            tenant_id="tenant_a",
            source_location=loc,
            payload={"document_id": doc_id, "document_title": "Security Manual"},
            embedding_text=chunk.embedding_text,
        )
    ], tenant_id="tenant_a")

    bm25 = BM25Index()
    bm25.add_document(chunk.chunk_id, chunk.sanitized_content, tenant_id="tenant_a", metadata={"document_id": doc_id})

    retriever = EnterpriseHybridRetriever(vstore, p384, tenant_id="tenant_a", bm25_index=bm25)
    hits = retriever.retrieve("JWT tokens expire", top_k=3)
    assert len(hits) == 1
    assert hits[0].content == raw
    assert "Content:" not in hits[0].content

    cm = ContextManager()
    assembled = cm.assemble_context(hits, tenant_id="tenant_a")
    assert raw in assembled.context_text
    assert "Document: Security Manual" not in assembled.citations[0].preview_text
    assert assembled.citations[0].preview_text == raw
