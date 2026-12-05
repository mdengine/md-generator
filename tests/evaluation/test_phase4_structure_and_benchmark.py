from __future__ import annotations

"""Phase 4 Tests: Structure-Aware Chunking, Multilingual Splitting & Benchmark Evaluation."""

import hashlib
import pytest

from md_generator.context import ContextExpander, ContextExpanderConfig, ContextManager, ParentExpansionMode
from md_generator.evaluation import BenchmarkRunner, EvaluationDataset, EvaluationSample
from md_generator.retrieval import BM25Index, EnterpriseHybridRetriever
from md_generator.semantic.chunkers.document import ContextualDocumentChunker, DocumentChunkerConfig
from md_generator.semantic.model.schema import CanonicalMetadata, SemanticDocument
from md_generator.vector.model import CollectionConfig, EmbeddingRecord
from md_generator.vector.providers.mock import MockEmbeddingProvider
from md_generator.vector.stores.in_memory import InMemoryVectorStore


def _doc_id(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def test_code_blocks_with_blank_lines_and_lists_stay_intact():
    did = _doc_id("p4-code-list")
    content = (
        "# Service Runtime\n\n"
        "Deployment prerequisites:\n\n"
        "1. Verify TLS 1.3 certificates exist\n"
        "   including intermediate CA bundles.\n"
        "2. Confirm port 8443 is listening.\n\n"
        "```python\n"
        "def verify_tls(cert_path: str) -> bool:\n"
        "    loaded = bool(cert_path)\n\n"
        "    return loaded\n"
        "```\n\n"
        + ("Additional operational notes follow here to ensure windowing splits cleanly without cutting code. " * 8)
    )
    doc = SemanticDocument(
        document_id=did,
        sanitized_content=content,
        metadata=CanonicalMetadata(document_id=did, source_type="doc.markdown", document_title="Runtime Guide"),
    )
    chunker = ContextualDocumentChunker(DocumentChunkerConfig(chunk_size=60, overlap_pct=0.15))
    chunks = chunker.chunk_document(doc)

    code_chunks = [c for c in chunks if c.metadata and c.metadata.chunk_type == "code"]
    assert len(code_chunks) == 1
    assert code_chunks[0].metadata.language == "python"
    assert "def verify_tls" in code_chunks[0].sanitized_content
    assert "return loaded" in code_chunks[0].sanitized_content

    para_chunks = [c for c in chunks if c.metadata and c.metadata.chunk_type == "paragraph"]
    assert any("Deployment prerequisites:" in c.sanitized_content and "intermediate CA bundles" in c.sanitized_content for c in para_chunks)
    # Multi-paragraph fenced code block in paragraph windowing stays unsplit
    code_window_hits = [c for c in para_chunks if "def verify_tls" in c.sanitized_content]
    assert all("return loaded" in c.sanitized_content for c in code_window_hits)


def test_table_captions_oversized_split_multipage_continuity_and_figure_ocr():
    did = _doc_id("p4-tables-figs")
    many_rows = "\n".join([f"| svc-{i} | {99 - (i % 5)}.9% | Active |" for i in range(1, 28)])
    content = (
        "## Page 1\n"
        "Table 1: Cluster Health Metrics\n\n"
        "| Service | Uptime | Status |\n"
        "|---|---|---|\n"
        f"{many_rows}\n\n"
        "## Page 2\n"
        "| Service | Uptime | Status |\n"
        "|---|---|---|\n"
        "| svc-99 | 99.95% | Active |\n\n"
        "Figure 2: Edge Failover Topology\n\n"
        "![Failover Diagram](images/failover.png)\n"
        "> **Extracted OCR Text**: Primary Ring -> Secondary Ring\n"
    )
    doc = SemanticDocument(
        document_id=did,
        sanitized_content=content,
        metadata=CanonicalMetadata(document_id=did, source_type="doc.pdf", source_uri="file:///ops.pdf"),
    )
    chunker = ContextualDocumentChunker(DocumentChunkerConfig(chunk_size=80, max_chunk_size=140, overlap_pct=0.15))
    chunks = chunker.chunk_document(doc)

    p1_tables = [c for c in chunks if c.metadata and c.metadata.chunk_type == "table" and c.lineage.location.page == 1]
    p2_tables = [c for c in chunks if c.metadata and c.metadata.chunk_type == "table" and c.lineage.location.page == 2]
    assert len(p1_tables) >= 2
    assert len(p2_tables) == 1
    shared_tid = p1_tables[0].metadata.table_id
    for t in p1_tables:
        assert t.metadata.caption == "Table 1: Cluster Health Metrics"
        assert t.metadata.table_id == shared_tid
        assert t.sanitized_content.startswith("| Service | Uptime | Status |")
    # Page 2 table continues directly across page boundary with identical headers -> shares logical table_id
    assert p2_tables[0].metadata.table_id == shared_tid

    img_chunks = [c for c in chunks if c.metadata and c.metadata.chunk_type == "image_ocr"]
    assert len(img_chunks) == 1
    assert img_chunks[0].metadata.figure_id is not None
    assert img_chunks[0].metadata.caption == "Figure 2: Edge Failover Topology"
    assert img_chunks[0].metadata.ocr_metadata.get("has_ocr") is True
    assert "not verbatim verified prose" in img_chunks[0].metadata.ocr_metadata.get("ocr_disclaimer", "")


def test_multilingual_sentence_splitting_and_preserve_sentences_flag():
    text = (
        "पहला वाक्य यहाँ समाप्त होता है। दूसरा वाक्य सिस्टम की सुरक्षा बताता है। "
        "第一句在此结束。第二句描述网关延迟。 "
        "v3.14 works cleanly with Dr. Rao."
    )
    sents = ContextualDocumentChunker._split_multilingual_sentences(text)
    assert len(sents) >= 4
    assert any("Dr. Rao." in s for s in sents)
    assert any("v3.14" in s for s in sents)

    # preserve_sentences=False disables sentence splitting boundary enforcement
    did = _doc_id("p4-nosent")
    words = " ".join([f"token{i}" for i in range(180)])
    doc = SemanticDocument(document_id=did, sanitized_content=f"# Block\n\n{words}.")
    chunks_nosent = ContextualDocumentChunker(
        DocumentChunkerConfig(chunk_size=50, overlap_pct=0.15, preserve_sentences=False)
    ).chunk_document(doc)
    assert len([c for c in chunks_nosent if c.metadata and c.metadata.chunk_type == "paragraph"]) >= 2


def test_phase4_benchmark_baseline_to_structure_aware_comparison():
    """Runs deterministic benchmark across Phase 1 baseline vs Phase 2/3/4 improvements."""
    tenant = "tenant_bench_p4"
    did = _doc_id("bench-doc-1")
    doc_text = (
        "# Cloud Architecture\n\n"
        "## Authentication\n"
        "JWT tokens expire after 30 minutes and require RS256 signature validation. "
        + " ".join([f"Background token verification detail {i} preserves zero-trust identity." for i in range(40)])
        + " Refresh tokens rotate after 7 days in cold vault storage.\n\n"
        "### Failover Code\n"
        "```python\n"
        "def failover_switch(primary_ok: bool) -> str:\n"
        "    state = 'primary'\n\n"
        "    return state if primary_ok else 'standby-9921'\n"
        "```\n\n"
        "Table 1: SLA Latency Targets\n\n"
        "| Tier | Region | Latency |\n"
        "|---|---|---|\n"
        "| Gold | EU-West | 8ms |\n\n"
        "## Page 2\n"
        "Emergency Escalation List:\n\n"
        "1. Isolate compromised gateway node\n"
        "2. Notify SOC lead on pager channel\n"
    )

    # Run evaluation comparing Baseline (no emb_text, no expansion, flat dedup) vs Full P4 Pipeline
    def _eval_mode(enable_emb_text: bool, expand_ctx: bool, enable_code_list: bool):
        cfg = DocumentChunkerConfig(
            chunk_size=80,
            overlap_pct=0.15,
            enable_embedding_text=enable_emb_text,
            enable_code_extraction=enable_code_list,
        )
        doc = SemanticDocument(
            document_id=did,
            sanitized_content=doc_text,
            metadata=CanonicalMetadata(
                document_id=did,
                tenant_id=tenant,
                source_type="doc.markdown",
                document_title="Cloud Architecture Spec",
                document_version="4.0",
            ),
        )
        chunks = ContextualDocumentChunker(cfg).chunk_document(doc)
        p384 = MockEmbeddingProvider(dimension=384)
        vstore = InMemoryVectorStore()
        vstore.initialize_collection(CollectionConfig(collection_name="bench", dimension=384))
        bm25 = BM25Index()
        cstore = {c.chunk_id: c for c in chunks}

        recs = []
        for idx, c in enumerate(chunks):
            emb_inp = (c.embedding_text if (enable_emb_text and c.embedding_text) else c.sanitized_content)
            vec = p384.embed_texts([emb_inp])[0]
            recs.append(
                EmbeddingRecord(
                    embedding_id=f"e_{idx}",
                    chunk_id=c.chunk_id,
                    document_id=did,
                    vector=vec,
                    dimension=384,
                    provider_name="mock",
                    model_name="mock",
                    model_version="1.0",
                    sanitized_content=c.sanitized_content,
                    semantic_key=c.metadata.semantic_key or f"k_{idx}",
                    tenant_id=tenant,
                    parent_chunk_id=c.lineage.parent_chunk_id,
                    source_location=c.lineage.location,
                    payload={"document_id": did, "chunk_type": c.metadata.chunk_type},
                    previous_chunk_id=c.lineage.previous_chunk_id,
                    next_chunk_id=c.lineage.next_chunk_id,
                    embedding_text=c.embedding_text if enable_emb_text else None,
                )
            )
            bm25.add_document(c.chunk_id, c.sanitized_content, tenant_id=tenant, metadata={"document_id": did})
        vstore.upsert_records(recs, tenant_id=tenant)

        # Pick expected chunk IDs dynamically for this chunker run
        jwt_cids = [c.chunk_id for c in chunks if "RS256 signature validation" in c.sanitized_content]
        code_cids = [c.chunk_id for c in chunks if "standby-9921" in c.sanitized_content]
        tbl_cids = [c.chunk_id for c in chunks if "EU-West" in c.sanitized_content]
        list_cids = [c.chunk_id for c in chunks if "Isolate compromised gateway node" in c.sanitized_content]

        ds = EvaluationDataset(
            dataset_id="phase4_curated_suite",
            name="Phase 4 Structure-Aware Suite",
            description="Deterministic curated fixtures covering headings, overlap, code, tables, lists, and abstention.",
            dataset_type="curated",
            samples=[
                EvaluationSample(
                    sample_id="s_jwt",
                    query="How long do JWT tokens last under RS256 authentication?",
                    ground_truth_answer="JWT tokens expire after 30 minutes and require RS256 signature validation.",
                    expected_chunk_ids=jwt_cids,
                    expected_passages=["JWT tokens expire after 30 minutes"],
                    tenant_id=tenant,
                ),
                EvaluationSample(
                    sample_id="s_code",
                    query="What fallback state does failover_switch return when primary_ok is false?",
                    ground_truth_answer="standby-9921",
                    expected_chunk_ids=code_cids,
                    expected_passages=["standby-9921"],
                    tenant_id=tenant,
                ),
                EvaluationSample(
                    sample_id="s_table",
                    query="What is the SLA latency target for Gold Tier EU-West?",
                    ground_truth_answer="8ms latency in EU-West",
                    expected_chunk_ids=tbl_cids,
                    expected_passages=["8ms"],
                    tenant_id=tenant,
                ),
                EvaluationSample(
                    sample_id="s_list",
                    query="What is the Emergency Escalation List procedure step 1 and 2?",
                    ground_truth_answer="Isolate compromised gateway node and Notify SOC lead on pager channel",
                    expected_chunk_ids=list_cids,
                    expected_passages=["Isolate compromised gateway node", "Notify SOC lead"],
                    tenant_id=tenant,
                ),
                EvaluationSample(
                    sample_id="s_abstain",
                    query="What is the quantum cryptography satellite orbit altitude?",
                    ground_truth_answer="Insufficient evidence",
                    expected_chunk_ids=[],
                    metadata={"expected_abstain": True},
                    tenant_id=tenant,
                ),
            ],
        )

        retriever = EnterpriseHybridRetriever(vstore, p384, tenant_id=tenant, bm25_index=bm25, top_k=3)
        ctx_mgr = ContextManager(
            expander=ContextExpander(
                chunk_store=cstore if expand_ctx else None,
                config=ContextExpanderConfig(
                    expand_parent=True,
                    parent_mode=ParentExpansionMode.APPEND,
                    expand_prev_next=True,
                    expand_tables=True,
                    expand_section=True,
                ),
            ),
            chunk_store=cstore if expand_ctx else None,
        )
        runner = BenchmarkRunner(
            retriever=retriever,
            context_manager=ctx_mgr,
            top_k=3,
            chunk_store=cstore if expand_ctx else None,
            expand_context=expand_ctx,
        )
        return runner.run_benchmark(ds)

    baseline_run = _eval_mode(enable_emb_text=False, expand_ctx=False, enable_code_list=False)
    p4_run = _eval_mode(enable_emb_text=True, expand_ctx=True, enable_code_list=True)

    assert baseline_run.status == "completed"
    assert p4_run.status == "completed"
    assert p4_run.aggregate_metrics["context_recall"] >= baseline_run.aggregate_metrics["context_recall"]
    # Answerable samples (4 of 5) must achieve 1.0 citation_precision; 5th sample tests abstention
    answerable_p4 = [s for s in p4_run.sample_results if s.sample_id != "s_abstain"]
    assert all(s.citation_metrics["citation_precision"] == 1.0 for s in answerable_p4)
    assert p4_run.aggregate_metrics["unsupported_citation_rate"] == 0.0
    assert p4_run.aggregate_metrics["abstention_accuracy"] == 1.0
    assert p4_run.aggregate_metrics["duplicate_context_ratio"] <= baseline_run.aggregate_metrics["duplicate_context_ratio"] + 0.05
    assert p4_run.aggregate_metrics["context_expansion_success_rate"] > 0.0
