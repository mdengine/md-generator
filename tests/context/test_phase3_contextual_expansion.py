from __future__ import annotations

"""Phase 3 Tests: Context Expansion Strategies, Security Boundaries, Dedup & Budgeting."""

import hashlib
import pytest

from md_generator.chat import ChatManager, ChatTurnRequest, ExecutionMode
from md_generator.context import (
    ContextExpander,
    ContextExpanderConfig,
    ContextExpansionDiagnostics,
    ContextManager,
    ParentExpansionMode,
)
from md_generator.retrieval import BM25Index, EnterpriseHybridRetriever
from md_generator.semantic.chunkers.document import ContextualDocumentChunker, DocumentChunkerConfig
from md_generator.semantic.model.schema import CanonicalMetadata, ChunkLineage, SemanticChunk, SemanticDocument, SourceLocation
from md_generator.vector.model import CollectionConfig, EmbeddingRecord
from md_generator.vector.providers.mock import MockEmbeddingProvider
from md_generator.vector.stores.in_memory import InMemoryVectorStore


def _hex(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _make_chunk(
    cid: str,
    did: str,
    text: str,
    tenant_id: str = "tenant_a",
    parent_id: str | None = None,
    prev_id: str | None = None,
    next_id: str | None = None,
    seq: int = 0,
    chunk_type: str = "paragraph",
    section_path: list[str] | None = None,
    table_id: str | None = None,
    figure_id: str | None = None,
    acl: list[str] | None = None,
    doc_version: str = "1.0",
    page: int | None = None,
) -> SemanticChunk:
    loc = SourceLocation(location_type="pdf", path="/uploads/doc.pdf", page=page) if page is not None else SourceLocation(location_type="generic", path="/uploads/doc.md")
    meta = CanonicalMetadata(
        document_id=did,
        tenant_id=tenant_id,
        document_version=doc_version,
        chunk_type=chunk_type,
        section_path=section_path or [],
        table_id=table_id,
        figure_id=figure_id,
        acl=acl or [],
    )
    return SemanticChunk(
        chunk_id=cid,
        document_id=did,
        sanitized_content=text,
        metadata=meta,
        lineage=ChunkLineage(
            parent_chunk_id=parent_id,
            previous_chunk_id=prev_id,
            next_chunk_id=next_id,
            sequence_index=seq,
            location=loc,
        ),
    )


def test_expander_parent_child_prev_next_section_table_and_image_strategies():
    did = _hex("doc-strategies")
    p1 = _hex("unit-1")
    p2 = _hex("unit-2")
    c1 = _hex("child-1")
    c2 = _hex("child-2")
    c3 = _hex("child-3")
    tbl = _hex("table-1")
    img = _hex("img-1")

    u1 = _make_chunk(p1, did, "Page 1 structural summary.", chunk_type="unit", prev_id=None, next_id=p2, seq=1, section_path=["Auth"], page=1)
    u2 = _make_chunk(p2, did, "Page 2 continuation context.", chunk_type="unit", prev_id=p1, next_id=None, seq=6, section_path=["Auth"], page=2)
    ch1 = _make_chunk(c1, did, "Part 1: Initial clause sentence end.", parent_id=p1, prev_id=None, next_id=c2, seq=2, section_path=["Auth", "JWT"], page=1)
    ch2 = _make_chunk(c2, did, "clause sentence end. Part 2: Token lifetime is 30 minutes.", parent_id=p1, prev_id=c1, next_id=c3, seq=3, section_path=["Auth", "JWT"], page=1)
    ch3 = _make_chunk(c3, did, "Part 3: Refresh policy details.", parent_id=p2, prev_id=c2, next_id=None, seq=7, section_path=["Auth", "Refresh"], page=2)
    t1 = _make_chunk(tbl, did, "| Tier | Limit |\n|---|---|\n| Pro | 1000 |", parent_id=p1, seq=4, chunk_type="table", table_id="tbl_tiers", section_path=["Auth", "JWT"], page=1)
    im1 = _make_chunk(img, did, "![Flow](flow.png)\n> **Extracted OCR Text**: Auth Flow", parent_id=p1, seq=5, chunk_type="image_ocr", figure_id="fig_flow", section_path=["Auth", "JWT"], page=1)

    store = {c.chunk_id: c for c in [u1, u2, ch1, ch2, ch3, t1, im1]}

    # 1. Parent APPEND + prev/next stays inside same parent (ch1 -> ch2 OK, ch2 -> ch3 blocked because different parent)
    exp = ContextExpander(
        chunk_store=store,
        config=ContextExpanderConfig(
            expand_parent=True,
            parent_mode=ParentExpansionMode.APPEND,
            expand_prev_next=True,
            expand_tables=True,
            expand_images=True,
            max_expansion_depth=1,
        ),
    )
    expanded = exp.expand([ch1], tenant_id="tenant_a")
    exp_ids = {c.chunk_id for c in expanded}
    assert p1 in exp_ids   # parent expanded
    assert c2 in exp_ids   # same-parent next sibling expanded
    assert c3 not in exp_ids  # different-parent child NOT jumped via doc-wide sequence
    assert exp.last_diagnostics is not None
    assert exp.last_diagnostics.parent_expansions >= 1
    assert exp.last_diagnostics.prev_next_expansions >= 1

    # 2. Cross-page unit-to-unit & child expansion when unit u1 is seed
    exp_unit = ContextExpander(
        chunk_store=store,
        config=ContextExpanderConfig(
            expand_parent=False,
            expand_children=True,
            expand_prev_next=True,
            expand_section=True,
            max_expansion_depth=1,
        ),
    )
    u_expanded = exp_unit.expand([u1], tenant_id="tenant_a")
    u_ids = {c.chunk_id for c in u_expanded}
    assert p2 in u_ids    # adjacent unit p1 <-> p2
    assert c1 in u_ids    # children of unit u1
    assert tbl in u_ids
    assert img in u_ids


def test_source_span_deduplication_token_budget_and_security_isolation():
    did_allowed = _hex("doc-allowed")
    did_secret = _hex("doc-secret")
    p_id = _hex("parent-a")
    c_a = _hex("c-a")
    c_b = _hex("c-b")
    c_cross_doc = _hex("c-cross-doc")
    c_cross_tenant = _hex("c-cross-tenant")
    c_acl_blocked = _hex("c-acl-blocked")
    c_deleted = _hex("c-deleted")

    parent = _make_chunk(p_id, did_allowed, "Container text", chunk_type="document_root", seq=0)
    ca = _make_chunk(c_a, did_allowed, "First paragraph introducing failover thresholds. Always verify optical cable loss exceeds minus 25 dBm.", parent_id=p_id, prev_id=c_cross_doc, next_id=c_b, seq=1, section_path=["Sec"], acl=["eng"])
    # cb repeats exact overlap suffix from ca ("Always verify optical cable loss exceeds minus 25 dBm.")
    cb = _make_chunk(c_b, did_allowed, "Always verify optical cable loss exceeds minus 25 dBm. Second unique clause escalates alerts.", parent_id=p_id, prev_id=c_a, next_id=c_acl_blocked, seq=2, section_path=["Sec"], acl=["eng"])
    cross_doc = _make_chunk(c_cross_doc, did_secret, "Confidential cross doc payload", parent_id=p_id, seq=3, section_path=["Sec"])
    cross_tenant = _make_chunk(c_cross_tenant, did_allowed, "Other tenant secret", tenant_id="tenant_evil", parent_id=p_id, seq=4, section_path=["Sec"])
    acl_blocked = _make_chunk(c_acl_blocked, did_allowed, "Restricted executive note", parent_id=p_id, prev_id=c_b, seq=5, section_path=["Sec"], acl=["exec"])
    deleted_chk = _make_chunk(c_deleted, did_allowed, "Deleted content", parent_id=p_id, prev_id=c_b, seq=6, section_path=["Sec"])

    class GuardedStore:
        def __init__(self) -> None:
            self._items = {
                p_id: parent,
                c_a: ca,
                c_b: cb,
                c_cross_doc: cross_doc,
                c_cross_tenant: cross_tenant,
                c_acl_blocked: acl_blocked,
                c_deleted: deleted_chk,
            }

        def is_deleted(self, cid: str) -> bool:
            return cid == c_deleted

        def get_chunk(self, cid: str):
            return self._items.get(cid)

        def get_document_chunks(self, doc_id: str):
            if doc_id == did_allowed:
                return [parent, ca, cb, cross_tenant, acl_blocked, deleted_chk]
            return []

    cm = ContextManager(
        expander=ContextExpander(
            config=ContextExpanderConfig(
                expand_parent=True,
                parent_mode=ParentExpansionMode.APPEND,
                expand_prev_next=True,
                expand_section=True,
            )
        ),
        chunk_store=GuardedStore(),
    )

    seed = {
        "chunk_id": c_a,
        "document_id": did_allowed,
        "tenant_id": "tenant_a",
        "parent_chunk_id": p_id,
        "previous_chunk_id": c_cross_doc,
        "next_chunk_id": c_b,
        "sequence_index": 1,
        "content": ca.sanitized_content,
        "score": 0.95,
        "section_path": ["Sec"],
        "acl": ["eng"],
        "document_version": "1.0",
    }

    assembled = cm.assemble_context(
        [seed],
        tenant_id="tenant_a",
        allowed_document_ids={did_allowed},
        allowed_acls={"eng"},
        max_tokens=500,
    )

    # Security assertions: cross-doc, cross-tenant, ACL-blocked, deleted chunks strictly rejected
    assert "Confidential cross doc payload" not in assembled.context_text
    assert "Other tenant secret" not in assembled.context_text
    assert "Restricted executive note" not in assembled.context_text
    assert "Deleted content" not in assembled.context_text

    # Unique content from sequential neighbor cb IS included
    assert "Second unique clause escalates alerts." in assembled.context_text
    # Repeated overlapping suffix/prefix span appears only ONCE in context_text
    assert assembled.context_text.count("Always verify optical cable loss exceeds minus 25 dBm.") == 1
    assert assembled.expansion_diagnostics is not None
    assert assembled.expansion_diagnostics.rejected_cross_document_chunks >= 1
    assert assembled.expansion_diagnostics.rejected_unauthorized_chunks >= 2

    # Tiny token budget bounds expansion cleanly
    tight = cm.assemble_context([seed], tenant_id="tenant_a", max_tokens=45)
    assert tight.token_count <= 45


def test_parent_child_retriever_dedup_preserves_child_and_chat_manager_uses_store():
    tenant = "tenant_chat_exp"
    did = _hex("chat-exp-doc")
    content = (
        "## Page 1\n"
        + " ".join([f"Introductory calibration procedure step {i} applies cleanly." for i in range(60)])
        + " Critical secret threshold is 914 megahertz for secondary failover."
    )
    doc = SemanticDocument(
        document_id=did,
        sanitized_content=content,
        metadata=CanonicalMetadata(document_id=did, tenant_id=tenant, source_type="doc.pdf", source_uri="file:///spec.pdf"),
    )
    chunks = ContextualDocumentChunker(DocumentChunkerConfig(chunk_size=80, overlap_pct=0.15)).chunk_document(doc)

    p384 = MockEmbeddingProvider(dimension=384)
    vstore = InMemoryVectorStore()
    vstore.initialize_collection(CollectionConfig(collection_name="col", dimension=384))
    bm25 = BM25Index()
    store_map = {c.chunk_id: c for c in chunks}

    records = []
    for i, c in enumerate(chunks):
        vec = p384.embed_texts([c.embedding_text or c.sanitized_content])[0]
        records.append(
            EmbeddingRecord(
                embedding_id=f"e_{i}",
                chunk_id=c.chunk_id,
                document_id=did,
                vector=vec,
                dimension=384,
                provider_name="mock",
                model_name="mock",
                model_version="1.0",
                sanitized_content=c.sanitized_content,
                semantic_key=f"k_{i}",
                tenant_id=tenant,
                parent_chunk_id=c.lineage.parent_chunk_id,
                source_location=c.lineage.location,
                payload={"document_id": did, "chunk_type": c.metadata.chunk_type},
                previous_chunk_id=c.lineage.previous_chunk_id,
                next_chunk_id=c.lineage.next_chunk_id,
                embedding_text=c.embedding_text,
            )
        )
        bm25.add_document(c.chunk_id, c.sanitized_content, tenant_id=tenant, metadata={"document_id": did})
    vstore.upsert_records(records, tenant_id=tenant)

    retriever = EnterpriseHybridRetriever(vstore, p384, tenant_id=tenant, bm25_index=bm25, enable_deduplication=True)
    ctx_mgr = ContextManager(
        expander=ContextExpander(
            config=ContextExpanderConfig(
                expand_parent=True,
                parent_mode=ParentExpansionMode.APPEND,
                expand_prev_next=True,
            )
        ),
    )
    chat_mgr = ChatManager(
        retriever=retriever,
        context_manager=ctx_mgr,
        chunk_store=store_map,
    )
    resp = chat_mgr.chat(ChatTurnRequest(query="What is the critical threshold megahertz?", tenant_id=tenant, mode=ExecutionMode.EXTRACTIVE))
    assert "914 megahertz" in resp.answer
    assert len(resp.citations) >= 1
    assert any(c.page == 1 for c in resp.citations)
