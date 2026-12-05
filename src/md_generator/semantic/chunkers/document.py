from __future__ import annotations

"""Contextual & Parent-Child Document Chunker for MDEngine Phase 1A.

Implements structure-preserving, context-aware, parent-child, and overlapping
document chunking for PDF, PPT/PPTX, Word, and Markdown documents.

Invariants & Guarantees:
1. Implements BaseChunker protocol: supports(), chunk_document(), extract_symbols().
2. Stable Chunk Identifiers: Deterministic SHA-256 chunk IDs based on (document_id, semantic_key, content_hash),
   preventing chunk ID invalidation when sibling chunks shift sequence indexes.
3. Strict Schema Compliance: Strictly conforms to SemanticChunk, ChunkLineage, and SourceLocation schemas.
   Validates permitted domain fields per location_type ('pdf' -> page, 'pptx' -> slide, etc.).
4. Hierarchical Parent-Child Linking: Every child chunk maintains its parent_chunk_id and document_id.
5. Sentence-Boundary Overlapping: 15% default overlap preserving sentence, table, and codeblock boundaries.
"""

from dataclasses import dataclass, field
import hashlib
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Set, Tuple

from md_generator.lineage.ids import (
    compute_content_hash,
    generate_chunk_id,
    normalize_source_uri,
)
from md_generator.semantic.chunkers.base import (
    BaseChunker,
    ParseStatus,
    SemanticDiagnostic,
    SymbolExtractionResult,
)
from md_generator.semantic.embedding_text import EmbeddingTextBuilder, EmbeddingTextConfig
from md_generator.semantic.model.schema import (
    CanonicalMetadata,
    ChunkLineage,
    Entity,
    Relationship,
    SecurityMetadata,
    SemanticChunk,
    SemanticDocument,
    SourceLocation,
)


# Supported source types for contextual document chunking
DOCUMENT_SOURCE_TYPES: Set[str] = {
    "doc.pdf",
    "pdf",
    "doc.ppt",
    "doc.pptx",
    "ppt",
    "pptx",
    "doc.word",
    "docx",
    "doc.xlsx",
    "doc.xls",
    "xlsx",
    "xls",
    "doc.markdown",
    "markdown",
    "md",
    "text.plain",
    "generic",
}

# Regex patterns for structural headers
PAGE_PATTERN = re.compile(r"^#{1,3}\s+Page\s+(\d+)", re.IGNORECASE | re.MULTILINE)
SLIDE_PATTERN = re.compile(r"^#{1,3}\s+Slide\s+(\d+)(?::\s*(.*))?", re.IGNORECASE | re.MULTILINE)
SHEET_PATTERN = re.compile(r"^#{1,3}\s+Sheet\s+([^\n]+)", re.IGNORECASE | re.MULTILINE)
SECTION_PATTERN = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)
TABLE_BLOCK_PATTERN = re.compile(r"((?:^\|[^\n]+\|(?:\r?\n|$))+)", re.MULTILINE)
IMAGE_REF_PATTERN = re.compile(r"!\[(.*?)\]\((.*?)\)")
SENTENCE_SPLIT_PATTERN = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])")
MULTILINGUAL_SENTENCE_SPLIT = re.compile(
    r"(?<=[।。！？؟۔])\s*|(?<=[.!?])\s+(?=[^\W\d_]|[\"'(0-9])",
    re.UNICODE,
)
FENCED_CODE_PATTERN = re.compile(
    r"(^[ \t]*```([a-zA-Z0-9_+\-]*)[ \t]*\r?\n[\s\S]*?^[ \t]*```[ \t]*$|^[ \t]*~~~([a-zA-Z0-9_+\-]*)[ \t]*\r?\n[\s\S]*?^[ \t]*~~~[ \t]*$)",
    re.MULTILINE,
)
LIST_LINE_PATTERN = re.compile(r"^([ \t]*)(?:[-*+]|\d+[.)])\s+.+$")
CAPTION_PREFIX_PATTERN = re.compile(
    r"^(?:\*{1,2}|_{1,2})?(?:Table|Tab\.|Figure|Fig\.|Caption)\s*[\dA-Za-z.\-]*\s*[:\-]\s*(.+?)(?:\*{1,2}|_{1,2})?$",
    re.IGNORECASE,
)


def _slugify(text: str) -> str:
    """Create a URL-safe deterministic slug from a section title."""
    cleaned = re.sub(r"[^a-zA-Z0-9_\-\s]", "", text.strip().lower())
    slug = re.sub(r"[\s\-]+", "_", cleaned).strip("_")
    return slug[:48] if slug else "section"


def _estimate_tokens(text: str) -> int:
    """Deterministic token estimation (approx 4 chars per token or whitespace split)."""
    if not text:
        return 0
    return max(len(text) // 4, len(text.split()))


@dataclass
class DocumentChunkerConfig:
    """Configuration options for contextual document chunking."""
    chunk_size: int = 512              # Target token count per child chunk
    min_chunk_size: int = 64           # Minimum token threshold for standalone chunk
    max_chunk_size: int = 1024         # Maximum token threshold before hard sentence split
    overlap_pct: float = 0.15          # Overlap fraction (0.15 = 15%)
    enable_parent_child: bool = True   # Generate parent sections/pages and child paragraphs
    enable_table_extraction: bool = True # Extract distinct table child chunks
    enable_image_ocr_extraction: bool = True # Extract image/OCR child chunks
    enable_code_extraction: bool = True # Extract distinct fenced code block child chunks
    preserve_sentences: bool = True    # Always split on sentence boundaries
    enable_embedding_text: bool = True # Build separate contextual embedding_text per chunk
    embedding_text_config: Optional[EmbeddingTextConfig] = None


class ContextualDocumentChunker:
    """Advanced contextual document chunker supporting PDF, PPTX, Word, and Markdown."""

    def __init__(self, config: Optional[DocumentChunkerConfig] = None) -> None:
        self.config = config or DocumentChunkerConfig()
        emb_cfg = self.config.embedding_text_config or EmbeddingTextConfig(
            enabled=self.config.enable_embedding_text
        )
        self.embedding_text_builder = EmbeddingTextBuilder(config=emb_cfg)

    def supports(self, source_type: str) -> bool:
        """Return True if this chunker handles the given source_type."""
        if not source_type:
            return False
        st = source_type.strip().lower()
        if st in DOCUMENT_SOURCE_TYPES:
            return True
        if st.startswith("doc.") or st.startswith("text."):
            return True
        return False

    def chunk_document(self, document: SemanticDocument) -> List[SemanticChunk]:
        """Parse SemanticDocument into structural, parent-child SemanticChunks."""
        if not isinstance(document, SemanticDocument):
            raise TypeError("document must be an instance of SemanticDocument.")

        content = document.sanitized_content or ""
        doc_id = document.document_id
        if not doc_id:
            raise ValueError("document must have a valid 64-char hex document_id.")

        metadata = document.metadata
        source_type = (metadata.source_type if metadata else "generic").lower()
        source_uri = metadata.source_uri if metadata else ""
        source_path = metadata.source_path if metadata else ""

        base_meta = (
            metadata.derive_child(document_id=doc_id)
            if metadata is not None
            else CanonicalMetadata(
                document_id=doc_id,
                source_type=source_type,
                source_uri=source_uri,
                source_path=source_path,
            )
        )

        # Determine location type for SourceLocation schema compliance
        loc_type = self._resolve_location_type(source_type, source_uri)

        # Step 1: Detect structural units (Pages for PDF, Slides for PPTX, or Sections)
        structural_units = self._parse_structural_units(content, loc_type)

        chunks: List[SemanticChunk] = []
        seq_index = 0

        # Step 2: Generate Document-level Parent Chunk
        doc_chunk_hash = compute_content_hash(content)
        doc_semantic_key = "document:root"
        doc_chunk_id = generate_chunk_id(doc_id, doc_semantic_key, doc_chunk_hash)
        doc_chunk_content = content[:1024] if len(content) > 1024 else content

        doc_location = self._create_source_location(loc_type, source_uri, source_path)
        doc_lineage = ChunkLineage(
            source_hash=doc_chunk_hash,
            chunk_hash=doc_chunk_hash,
            parent_chunk_id=None,
            sequence_index=seq_index,
            location=doc_location,
        )
        doc_meta = base_meta.derive_child(
            chunk_type="document_root",
            semantic_key=doc_semantic_key,
            content_hash=doc_chunk_hash,
            token_count=_estimate_tokens(doc_chunk_content),
        )

        doc_chunk = SemanticChunk(
            schema_version="1.0",
            chunk_id=doc_chunk_id,
            document_id=doc_id,
            sanitized_content=doc_chunk_content,
            metadata=doc_meta,
            lineage=doc_lineage,
            security=document.security,
            embedding_text=self._build_embedding_text(doc_chunk_content, doc_meta, doc_location),
        )
        if self.config.enable_parent_child:
            chunks.append(doc_chunk)
            seq_index += 1

        # Step 3: Process structural units (Pages, Slides, Sheets, or Major Sections)
        unit_chunks: List[SemanticChunk] = []
        all_child_chunks: List[SemanticChunk] = []
        prev_unit_trailing_table: Optional[Dict[str, Any]] = None

        for unit in structural_units:
            unit_title = unit["title"]
            unit_num = unit.get("number")
            unit_content = unit["content"]
            unit_hash = compute_content_hash(unit_content)
            unit_sec_path = list(unit.get("section_path") or [])
            unit_sec_title = unit.get("section_title")
            unit_heading_lvl = unit.get("heading_level")

            # Build unit semantic key for stable chunk ID
            if loc_type == "pdf" and unit_num is not None:
                unit_semantic_key = f"page:{unit_num}"
            elif loc_type == "pptx" and unit_num is not None:
                unit_semantic_key = f"slide:{unit_num}"
            elif loc_type == "xlsx":
                unit_semantic_key = f"sheet:{_slugify(unit_title)}"
            else:
                unit_semantic_key = f"section:{_slugify(unit_title)}"

            unit_chunk_id = generate_chunk_id(doc_id, unit_semantic_key, unit_hash)
            unit_location = self._create_source_location(
                loc_type, source_uri, source_path, page=unit_num if loc_type == "pdf" else None,
                slide=unit_num if loc_type == "pptx" else None,
                section=unit_title if loc_type == "docx" else None,
                sheet=unit_title if loc_type == "xlsx" else None,
            )

            unit_lineage = ChunkLineage(
                source_hash=doc_chunk_hash,
                chunk_hash=unit_hash,
                parent_chunk_id=doc_chunk_id if self.config.enable_parent_child else None,
                sequence_index=seq_index,
                location=unit_location,
            )
            unit_meta = base_meta.derive_child(
                chunk_type="unit",
                semantic_key=unit_semantic_key,
                section_title=unit_sec_title,
                section_path=unit_sec_path,
                heading_level=unit_heading_lvl,
                content_hash=unit_hash,
                token_count=_estimate_tokens(unit_content),
            )

            parent_unit_chunk = SemanticChunk(
                schema_version="1.0",
                chunk_id=unit_chunk_id,
                document_id=doc_id,
                sanitized_content=unit_content,
                metadata=unit_meta,
                lineage=unit_lineage,
                security=document.security,
                embedding_text=self._build_embedding_text(unit_content, unit_meta, unit_location),
            )
            chunks.append(parent_unit_chunk)
            unit_chunks.append(parent_unit_chunk)
            seq_index += 1

            # Step 4: Extract Child Chunks (Tables, Image OCR, Code Blocks, and Overlapping Paragraphs)
            if self.config.enable_parent_child:
                child_chunks, prev_unit_trailing_table = self._generate_child_chunks(
                    parent_chunk=parent_unit_chunk,
                    unit_content=unit_content,
                    unit_semantic_key=unit_semantic_key,
                    unit_location=unit_location,
                    doc_id=doc_id,
                    metadata=unit_meta,
                    security=document.security,
                    start_seq=seq_index,
                    prev_trailing_table=prev_unit_trailing_table,
                )
                chunks.extend(child_chunks)
                all_child_chunks.extend(child_chunks)
                seq_index += len(child_chunks)

        # Link previous/next relationships sequentially within this document only
        self._link_sequential_chunks(unit_chunks)
        self._link_sequential_chunks(all_child_chunks)

        return chunks

    def extract_symbols(self, document: SemanticDocument) -> SymbolExtractionResult:
        """Extract domain Entities, Relationships, and Diagnostics from document structure."""
        content = document.sanitized_content or ""
        doc_id = document.document_id
        metadata = document.metadata
        source_type = (metadata.source_type if metadata else "generic").lower()
        source_uri = metadata.source_uri if metadata else ""
        source_path = metadata.source_path if metadata else ""
        loc_type = self._resolve_location_type(source_type, source_uri)

        entities: List[Entity] = []
        relationships: List[Relationship] = []
        diagnostics: List[SemanticDiagnostic] = []

        doc_entity_id = doc_id[:16]
        doc_entity = Entity(
            entity_id=doc_entity_id,
            entity_type="document",
            name=metadata.source_path.split("/")[-1] if metadata and metadata.source_path else "document",
            qualified_name=f"document:{doc_id[:8]}",
            location=self._create_source_location(loc_type, source_uri, source_path),
        )
        entities.append(doc_entity)

        structural_units = self._parse_structural_units(content, loc_type)
        for unit in structural_units:
            u_num = unit.get("number")
            u_title = unit["title"]

            if loc_type == "pdf" and u_num is not None:
                ent_type = "page"
                ent_name = f"Page {u_num}"
                ent_key = f"page_{u_num}"
                loc = self._create_source_location(loc_type, source_uri, source_path, page=u_num)
            elif loc_type == "pptx" and u_num is not None:
                ent_type = "slide"
                ent_name = f"Slide {u_num}: {u_title}" if u_title else f"Slide {u_num}"
                ent_key = f"slide_{u_num}"
                loc = self._create_source_location(loc_type, source_uri, source_path, slide=u_num)
            elif loc_type == "xlsx":
                ent_type = "sheet"
                ent_name = u_title
                ent_key = f"sheet_{_slugify(u_title)}"
                loc = self._create_source_location(loc_type, source_uri, source_path, sheet=u_title)
            else:
                ent_type = "section"
                ent_name = u_title
                ent_key = f"sec_{_slugify(u_title)}"
                loc = self._create_source_location(loc_type, source_uri, source_path, section=u_title if loc_type == "docx" else None)

            raw_eid = f"{doc_entity_id}_{ent_key}"
            unit_eid = hashlib.sha256(raw_eid.encode("utf-8")).hexdigest()[:16]

            unit_entity = Entity(
                entity_id=unit_eid,
                entity_type=ent_type,
                name=ent_name,
                qualified_name=f"{ent_type}:{ent_key}",
                location=loc,
            )
            entities.append(unit_entity)

            # Relationship: Document CONTAINS Page/Slide/Section
            raw_rid = f"rel_contains_{doc_entity_id}_{unit_eid}"
            rel_id = hashlib.sha256(raw_rid.encode("utf-8")).hexdigest()[:16]
            rel = Relationship(
                relationship_id=rel_id,
                source_entity_id=doc_entity_id,
                target_entity_id=unit_eid,
                relationship_type="CONTAINS",
                confidence=1.0,
            )
            relationships.append(rel)

            # Detect images within this unit
            for img_match in IMAGE_REF_PATTERN.finditer(unit["content"]):
                img_alt, img_src = img_match.group(1), img_match.group(2)
                raw_img_id = f"img_{hashlib.sha256(img_src.encode('utf-8')).hexdigest()[:12]}"
                img_eid = hashlib.sha256(f"{doc_entity_id}_{raw_img_id}".encode("utf-8")).hexdigest()[:16]
                img_entity = Entity(
                    entity_id=img_eid,
                    entity_type="image",
                    name=img_alt or img_src.split("/")[-1],
                    qualified_name=f"image:{img_src}",
                    location=loc,
                )
                entities.append(img_entity)

                # Relationship: Page/Slide REFERENCES_IMAGE Image
                raw_rel_img = f"rel_ref_img_{unit_eid}_{img_eid}"
                rel_img_id = hashlib.sha256(raw_rel_img.encode("utf-8")).hexdigest()[:16]
                rel_img = Relationship(
                    relationship_id=rel_img_id,
                    source_entity_id=unit_eid,
                    target_entity_id=img_eid,
                    relationship_type="REFERENCES_IMAGE",
                    confidence=1.0,
                )
                relationships.append(rel_img)

        return SymbolExtractionResult(
            entities=entities,
            relationships=relationships,
            diagnostics=diagnostics,
            parse_status=ParseStatus.CLEAN,
        )

    # -------------------------------------------------------------------------
    # Internal Helpers: Structural Parsing, Overlap & Schema Location Handling
    # -------------------------------------------------------------------------

    def _resolve_location_type(self, source_type: str, source_uri: str) -> str:
        """Resolve valid SourceLocation location_type from source_type and URI."""
        st = (source_type or "").lower()
        uri = (source_uri or "").lower()
        if "pdf" in st or uri.endswith(".pdf"):
            return "pdf"
        if "ppt" in st or uri.endswith(".pptx") or uri.endswith(".ppt"):
            return "pptx"
        if "word" in st or "docx" in st or uri.endswith(".docx") or uri.endswith(".doc"):
            return "docx"
        if "xlsx" in st or "xls" in st or uri.endswith(".xlsx") or uri.endswith(".xls"):
            return "xlsx"
        return "generic"

    def _build_embedding_text(
        self,
        sanitized_content: str,
        metadata: Optional[CanonicalMetadata],
        location: Optional[SourceLocation],
    ) -> Optional[str]:
        if not self.config.enable_embedding_text:
            return None
        return self.embedding_text_builder.build(
            sanitized_content=sanitized_content,
            metadata=metadata,
            location=location,
        )

    @staticmethod
    def _is_synthetic_heading(title: str) -> bool:
        """Detects container headers emitted by binary converters so authentic hierarchy isn't polluted."""
        clean = (title or "").strip()
        if not clean:
            return True
        if re.match(r"^(Page|Slide|Sheet)\s+\d+$", clean, re.IGNORECASE):
            return True
        return clean.startswith((
            "Document:",
            "Word Document:",
            "Presentation:",
            "Spreadsheet:",
            "Image Analysis:",
            "Image:",
            "Data Table:",
        ))

    @classmethod
    def _resolve_local_heading_hierarchy(
        cls,
        text: str,
        pos: int,
        base_path: Optional[List[str]] = None,
    ) -> Tuple[List[str], Optional[str], Optional[int]]:
        """Computes authentic Markdown heading hierarchy preceding character offset pos."""
        stack: List[Tuple[int, str]] = []
        if base_path:
            for idx, seg in enumerate(base_path, start=1):
                stack.append((idx, seg))

        prefix = text[: max(0, pos)]
        for m in SECTION_PATTERN.finditer(prefix):
            lvl = len(m.group(1))
            title = m.group(2).strip()
            if cls._is_synthetic_heading(title):
                continue
            while stack and stack[-1][0] >= lvl:
                stack.pop()
            stack.append((lvl, title))

        if not stack:
            return [], None, None
        path = [item[1] for item in stack]
        return path, stack[-1][1], stack[-1][0]

    @staticmethod
    def _link_sequential_chunks(ordered_chunks: List[SemanticChunk]) -> None:
        """Assign previous_chunk_id and next_chunk_id across sequential document chunks."""
        for i, chk in enumerate(ordered_chunks):
            if chk.lineage is None:
                continue
            chk.lineage.previous_chunk_id = ordered_chunks[i - 1].chunk_id if i > 0 else None
            chk.lineage.next_chunk_id = ordered_chunks[i + 1].chunk_id if i + 1 < len(ordered_chunks) else None
            chk.lineage.validate()

    def _create_source_location(
        self,
        loc_type: str,
        source_uri: str,
        source_path: str,
        page: Optional[int] = None,
        slide: Optional[int] = None,
        section: Optional[str] = None,
        sheet: Optional[str] = None,
    ) -> SourceLocation:
        """Construct a schema-valid SourceLocation enforcing domain field constraints."""
        norm_uri = normalize_source_uri(source_uri) if source_uri else ""
        norm_path = source_path.replace("\\", "/") if source_path else ""

        if loc_type == "pdf":
            return SourceLocation(
                location_type="pdf",
                uri=norm_uri,
                path=norm_path,
                page=page,
            )
        elif loc_type == "pptx":
            return SourceLocation(
                location_type="pptx",
                uri=norm_uri,
                path=norm_path,
                slide=slide,
            )
        elif loc_type == "docx":
            return SourceLocation(
                location_type="docx",
                uri=norm_uri,
                path=norm_path,
                section=section,
            )
        elif loc_type == "xlsx":
            return SourceLocation(
                location_type="xlsx",
                uri=norm_uri,
                path=norm_path,
                sheet=sheet,
            )
        else:
            return SourceLocation(
                location_type="generic",
                uri=norm_uri,
                path=norm_path,
            )

    def _parse_structural_units(self, content: str, loc_type: str) -> List[Dict[str, Any]]:
        """Deconstruct document content into structural units (Pages, Slides, or Sections)."""
        units: List[Dict[str, Any]] = []

        if loc_type == "pdf" and PAGE_PATTERN.search(content):
            # Split on PDF page headers
            matches = list(PAGE_PATTERN.finditer(content))
            for i, m in enumerate(matches):
                page_num = int(m.group(1))
                start_pos = m.start()
                end_pos = matches[i + 1].start() if i + 1 < len(matches) else len(content)
                page_text = content[start_pos:end_pos].strip()
                units.append({
                    "title": f"Page {page_num}",
                    "number": page_num,
                    "content": page_text,
                })
        elif loc_type == "pptx" and SLIDE_PATTERN.search(content):
            # Split on PPTX slide headers
            matches = list(SLIDE_PATTERN.finditer(content))
            for i, m in enumerate(matches):
                slide_num = int(m.group(1))
                slide_title = m.group(2) or ""
                start_pos = m.start()
                end_pos = matches[i + 1].start() if i + 1 < len(matches) else len(content)
                slide_text = content[start_pos:end_pos].strip()
                units.append({
                    "title": slide_title.strip() if slide_title else f"Slide {slide_num}",
                    "number": slide_num,
                    "content": slide_text,
                })
        elif loc_type == "xlsx" and SHEET_PATTERN.search(content):
            # Split on XLSX sheet headers
            matches = list(SHEET_PATTERN.finditer(content))
            for i, m in enumerate(matches):
                sheet_name = m.group(1).strip()
                start_pos = m.start()
                end_pos = matches[i + 1].start() if i + 1 < len(matches) else len(content)
                sheet_text = content[start_pos:end_pos].strip()
                units.append({
                    "title": f"Sheet {sheet_name}",
                    "number": i + 1,
                    "content": sheet_text,
                })
        else:
            # Markdown / Word / General Text: split on top-level markdown headings (# or ##)
            h_matches = [m for m in SECTION_PATTERN.finditer(content) if len(m.group(1)) <= 2]
            if h_matches:
                heading_stack: List[Tuple[int, str]] = []
                for i, m in enumerate(h_matches):
                    lvl = len(m.group(1))
                    sec_title = m.group(2).strip()
                    start_pos = m.start()
                    end_pos = h_matches[i + 1].start() if i + 1 < len(h_matches) else len(content)
                    sec_text = content[start_pos:end_pos].strip()

                    if not self._is_synthetic_heading(sec_title):
                        while heading_stack and heading_stack[-1][0] >= lvl:
                            heading_stack.pop()
                        heading_stack.append((lvl, sec_title))

                    sec_path = [item[1] for item in heading_stack]
                    units.append({
                        "title": sec_title,
                        "number": i + 1,
                        "content": sec_text,
                        "section_path": sec_path,
                        "section_title": sec_path[-1] if sec_path else None,
                        "heading_level": heading_stack[-1][0] if heading_stack else None,
                    })
            else:
                # Fallback: single document unit
                units.append({
                    "title": "Document Content",
                    "number": 1,
                    "content": content.strip(),
                    "section_path": [],
                    "section_title": None,
                    "heading_level": None,
                })

        return units

    @staticmethod
    def _mask_fenced_code_blocks(text: str) -> Tuple[str, Dict[str, Tuple[str, str]]]:
        """Replaces fenced code blocks with stable tokens prior to paragraph/table splitting."""
        code_map: Dict[str, Tuple[str, str]] = {}
        counter = 0

        def _repl(m: re.Match) -> str:
            nonlocal counter
            token = f"@@MD_CODE_BLOCK_{counter}@@"
            counter += 1
            lang = (m.group(2) or m.group(3) or "").strip().lower()
            code_map[token] = (m.group(0).strip(), lang)
            return token

        masked = FENCED_CODE_PATTERN.sub(_repl, text)
        return masked, code_map

    @staticmethod
    def _restore_code_tokens(text: str, code_map: Dict[str, Tuple[str, str]]) -> str:
        out = text
        for tok, (block_str, _lang) in code_map.items():
            out = out.replace(tok, block_str)
        return out

    @staticmethod
    def _extract_preceding_caption(text: str, pos: int) -> Optional[str]:
        prefix_lines = [ln.strip() for ln in text[: max(0, pos)].splitlines() if ln.strip()]
        if not prefix_lines:
            return None
        cand = prefix_lines[-1]
        if cand.startswith("#"):
            return None
        m = CAPTION_PREFIX_PATTERN.match(cand)
        if m:
            return cand.strip("*_ ")
        if (cand.startswith("*") and cand.endswith("*")) or (cand.startswith("_") and cand.endswith("_")):
            return cand.strip("*_ ")
        return None

    @staticmethod
    def _extract_following_caption(text: str, end_pos: int) -> Optional[str]:
        rest_lines = [ln.strip() for ln in text[end_pos:].splitlines() if ln.strip()]
        if not rest_lines:
            return None
        first = rest_lines[0]
        if first.startswith(">"):
            return None
        m = CAPTION_PREFIX_PATTERN.match(first)
        if m:
            return first.strip("*_ ")
        if (first.startswith("*") and first.endswith("*")) or (first.startswith("_") and first.endswith("_")):
            return first.strip("*_ ")
        return None

    @staticmethod
    def _table_header_signature(table_str: str) -> Optional[Tuple[str, ...]]:
        lines = [ln.strip() for ln in table_str.splitlines() if ln.strip()]
        if len(lines) < 2:
            return None
        cells = [re.sub(r"\s+", " ", c.strip().lower()) for c in lines[0].strip("|").split("|")]
        return tuple(cells) if cells else None

    @staticmethod
    def _split_oversized_table(table_str: str, target_tokens: int) -> List[str]:
        """Splits an oversized markdown table along row boundaries while repeating headers."""
        lines = [ln.rstrip() for ln in table_str.splitlines() if ln.strip()]
        if len(lines) <= 3:
            return [table_str]
        header = lines[0]
        separator = lines[1]
        rows = lines[2:]
        header_tokens = _estimate_tokens(f"{header}\n{separator}")
        sub_tables: List[str] = []
        current_rows: List[str] = []
        current_tokens = header_tokens
        for row in rows:
            rtok = _estimate_tokens(row)
            if current_rows and current_tokens + rtok > target_tokens:
                sub_tables.append("\n".join([header, separator] + current_rows))
                current_rows = []
                current_tokens = header_tokens
            current_rows.append(row)
            current_tokens += rtok
        if current_rows:
            sub_tables.append("\n".join([header, separator] + current_rows))
        return sub_tables if sub_tables else [table_str]

    @staticmethod
    def _split_oversized_code_block(block_str: str, target_tokens: int) -> List[str]:
        """Splits oversized fenced code blocks cleanly at logical boundaries (blank lines / def / class)."""
        lines = block_str.splitlines()
        if len(lines) < 3 or _estimate_tokens(block_str) <= target_tokens:
            return [block_str]
        open_fence = lines[0]
        close_fence = lines[-1] if lines[-1].strip().startswith(("```", "~~~")) else "```"
        body_lines = lines[1:-1] if lines[-1].strip().startswith(("```", "~~~")) else lines[1:]

        chunks: List[str] = []
        cur: List[str] = []
        cur_tok = _estimate_tokens(open_fence) + 2
        for line in body_lines:
            ltok = _estimate_tokens(line)
            is_boundary = (not line.strip()) or re.match(r"^\s*(?:def |async def |class |function |func )", line)
            if cur and cur_tok + ltok > target_tokens and is_boundary:
                chunks.append("\n".join([open_fence] + cur + [close_fence]))
                cur = []
                cur_tok = _estimate_tokens(open_fence) + 2
            cur.append(line)
            cur_tok += ltok
        if cur:
            chunks.append("\n".join([open_fence] + cur + [close_fence]))
        return chunks if chunks else [block_str]

    def _generate_child_chunks(
        self,
        parent_chunk: SemanticChunk,
        unit_content: str,
        unit_semantic_key: str,
        unit_location: SourceLocation,
        doc_id: str,
        metadata: Optional[CanonicalMetadata],
        security: Optional[SecurityMetadata],
        start_seq: int,
        prev_trailing_table: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[SemanticChunk], Optional[Dict[str, Any]]]:
        """Generate structure-aware child chunks: Tables, Image OCR, Code blocks, and Paragraphs."""
        child_chunks: List[SemanticChunk] = []
        cur_seq = start_seq
        base_meta = metadata or CanonicalMetadata(document_id=doc_id)
        base_path = list(base_meta.section_path or [])
        masked_unit, code_map = self._mask_fenced_code_blocks(unit_content)
        trailing_table_info: Optional[Dict[str, Any]] = None

        # 1. Extract Standalone Table Chunks (with captions, row splitting, and multi-page continuity)
        if self.config.enable_table_extraction:
            tables = list(TABLE_BLOCK_PATTERN.finditer(masked_unit))
            for t_idx, t_match in enumerate(tables):
                table_str = t_match.group(1).strip()
                if table_str.count("\n") >= 2:  # Must have header + divider + at least 1 row
                    tbl_hash = compute_content_hash(table_str)
                    logical_table_id = f"{unit_semantic_key}:tbl:{tbl_hash[:12]}"
                    sig = self._table_header_signature(table_str)

                    # Multi-page continuity check: first table of unit immediately after unit header
                    if t_idx == 0 and prev_trailing_table is not None and sig and prev_trailing_table.get("signature") == sig:
                        before_tbl = masked_unit[: t_match.start()].strip()
                        before_lines = [ln.strip() for ln in before_tbl.splitlines() if ln.strip()]
                        non_hdr_lines = [ln for ln in before_lines if not ln.startswith("#")]
                        if not non_hdr_lines:
                            logical_table_id = str(prev_trailing_table["table_id"])

                    after_tbl = masked_unit[t_match.end():].strip()
                    if not after_tbl and sig is not None:
                        trailing_table_info = {"table_id": logical_table_id, "signature": sig}

                    caption = self._extract_preceding_caption(masked_unit, t_match.start())
                    table_parts = (
                        self._split_oversized_table(table_str, self.config.chunk_size)
                        if _estimate_tokens(table_str) > self.config.max_chunk_size
                        else [table_str]
                    )
                    local_path, local_sec, local_lvl = self._resolve_local_heading_hierarchy(
                        masked_unit, t_match.start(), base_path[:-1] if base_path else []
                    )

                    for part_idx, t_part in enumerate(table_parts):
                        part_hash = tbl_hash if len(table_parts) == 1 else compute_content_hash(t_part)
                        tbl_key = logical_table_id if len(table_parts) == 1 else f"{logical_table_id}:part{part_idx}"
                        tbl_chunk_id = generate_chunk_id(doc_id, tbl_key, part_hash)
                        tbl_meta = base_meta.derive_child(
                            chunk_type="table",
                            semantic_key=tbl_key,
                            table_id=logical_table_id,
                            caption=caption,
                            content_hash=part_hash,
                            token_count=_estimate_tokens(t_part),
                            section_path=local_path or base_path,
                            section_title=local_sec or base_meta.section_title,
                            heading_level=local_lvl or base_meta.heading_level,
                        )
                        tbl_lineage = ChunkLineage(
                            source_hash=parent_chunk.lineage.source_hash if parent_chunk.lineage else "",
                            chunk_hash=part_hash,
                            parent_chunk_id=parent_chunk.chunk_id,
                            sequence_index=cur_seq,
                            location=unit_location,
                        )
                        child_chunks.append(
                            SemanticChunk(
                                schema_version="1.0",
                                chunk_id=tbl_chunk_id,
                                document_id=doc_id,
                                sanitized_content=t_part,
                                metadata=tbl_meta,
                                lineage=tbl_lineage,
                                security=security,
                                embedding_text=self._build_embedding_text(t_part, tbl_meta, unit_location),
                            )
                        )
                        cur_seq += 1

        # 2. Extract Image OCR Blocks (associating captions/figure metadata while distinguishing OCR)
        if self.config.enable_image_ocr_extraction:
            ocr_pattern = re.compile(
                r"(!\[(.*?)\]\((.*?)\)(?:\s*(?:>\s*(?:\*\*Extracted OCR Text\*\*:|\[OCR:)[^\n]*(?:\r?\n\s*>[^\n]*)*))?)",
                re.MULTILINE,
            )
            for img_idx, img_match in enumerate(ocr_pattern.finditer(masked_unit)):
                img_block = img_match.group(1).strip()
                if img_block:
                    img_alt = (img_match.group(2) or "").strip() or None
                    img_src = (img_match.group(3) or "").strip()
                    nearby_cap = (
                        self._extract_preceding_caption(masked_unit, img_match.start())
                        or self._extract_following_caption(masked_unit, img_match.end())
                    )
                    resolved_caption = nearby_cap or img_alt
                    img_hash = compute_content_hash(img_block)
                    img_key = f"{unit_semantic_key}:img:{img_hash[:12]}"
                    img_chunk_id = generate_chunk_id(doc_id, img_key, img_hash)

                    local_path, local_sec, local_lvl = self._resolve_local_heading_hierarchy(
                        masked_unit, img_match.start(), base_path[:-1] if base_path else []
                    )
                    ocr_meta: Dict[str, Any] = {"image_path": img_src, "has_ocr": False}
                    if "Extracted OCR Text" in img_block or "[OCR:" in img_block:
                        ocr_meta["has_ocr"] = True
                        ocr_meta["ocr_disclaimer"] = "OCR extracted text; not verbatim verified prose."
                    img_meta = base_meta.derive_child(
                        chunk_type="image_ocr",
                        semantic_key=img_key,
                        figure_id=img_key,
                        caption=resolved_caption,
                        extraction_method="ocr" if ocr_meta["has_ocr"] else base_meta.extraction_method,
                        ocr_metadata=ocr_meta,
                        content_hash=img_hash,
                        token_count=_estimate_tokens(img_block),
                        section_path=local_path or base_path,
                        section_title=local_sec or base_meta.section_title,
                        heading_level=local_lvl or base_meta.heading_level,
                    )
                    img_lineage = ChunkLineage(
                        source_hash=parent_chunk.lineage.source_hash if parent_chunk.lineage else "",
                        chunk_hash=img_hash,
                        parent_chunk_id=parent_chunk.chunk_id,
                        sequence_index=cur_seq,
                        location=unit_location,
                    )
                    child_chunks.append(
                        SemanticChunk(
                            schema_version="1.0",
                            chunk_id=img_chunk_id,
                            document_id=doc_id,
                            sanitized_content=img_block,
                            metadata=img_meta,
                            lineage=img_lineage,
                            security=security,
                            embedding_text=self._build_embedding_text(img_block, img_meta, unit_location),
                        )
                    )
                    cur_seq += 1

        # 3. Extract Fenced Code Blocks intact (preserving language & avoiding prose merges)
        if self.config.enable_code_extraction and code_map:
            for tok, (block_str, lang) in code_map.items():
                tok_pos = masked_unit.find(tok)
                local_path, local_sec, local_lvl = self._resolve_local_heading_hierarchy(
                    masked_unit, max(0, tok_pos), base_path[:-1] if base_path else []
                )
                code_parts = self._split_oversized_code_block(block_str, self.config.max_chunk_size)
                for cp_idx, c_part in enumerate(code_parts):
                    c_hash = compute_content_hash(c_part)
                    c_key = f"{unit_semantic_key}:code:{c_hash[:12]}"
                    c_chunk_id = generate_chunk_id(doc_id, c_key, c_hash)
                    c_meta = base_meta.derive_child(
                        chunk_type="code",
                        semantic_key=c_key,
                        language=lang or base_meta.language,
                        content_hash=c_hash,
                        token_count=_estimate_tokens(c_part),
                        section_path=local_path or base_path,
                        section_title=local_sec or base_meta.section_title,
                        heading_level=local_lvl or base_meta.heading_level,
                    )
                    c_lineage = ChunkLineage(
                        source_hash=parent_chunk.lineage.source_hash if parent_chunk.lineage else "",
                        chunk_hash=c_hash,
                        parent_chunk_id=parent_chunk.chunk_id,
                        sequence_index=cur_seq,
                        location=unit_location,
                    )
                    child_chunks.append(
                        SemanticChunk(
                            schema_version="1.0",
                            chunk_id=c_chunk_id,
                            document_id=doc_id,
                            sanitized_content=c_part,
                            metadata=c_meta,
                            lineage=c_lineage,
                            security=security,
                            embedding_text=self._build_embedding_text(c_part, c_meta, unit_location),
                        )
                    )
                    cur_seq += 1

        # 4. Generate Structure-Aware Overlapping Paragraph Chunks if unit exceeds chunk_size
        est_tokens = _estimate_tokens(unit_content)
        if est_tokens > self.config.chunk_size:
            text_chunks = self._split_overlapping_sentences(
                text=unit_content,
                target_tokens=self.config.chunk_size,
                overlap_ratio=self.config.overlap_pct,
            )
            search_cursor = 0
            for p_idx, p_text in enumerate(text_chunks):
                p_hash = compute_content_hash(p_text)
                p_key = f"{unit_semantic_key}:p:{p_hash[:12]}"
                p_chunk_id = generate_chunk_id(doc_id, p_key, p_hash)

                anchor = p_text.strip()[:80]
                pos = unit_content.find(anchor, search_cursor)
                if pos < 0:
                    pos = unit_content.find(anchor)
                if pos >= 0:
                    search_cursor = pos
                local_path, local_sec, local_lvl = self._resolve_local_heading_hierarchy(
                    unit_content, max(0, pos), base_path[:-1] if base_path else []
                )
                p_meta = base_meta.derive_child(
                    chunk_type="paragraph",
                    semantic_key=p_key,
                    content_hash=p_hash,
                    token_count=_estimate_tokens(p_text),
                    section_path=local_path or base_path,
                    section_title=local_sec or base_meta.section_title,
                    heading_level=local_lvl or base_meta.heading_level,
                )

                p_lineage = ChunkLineage(
                    source_hash=parent_chunk.lineage.source_hash if parent_chunk.lineage else "",
                    chunk_hash=p_hash,
                    parent_chunk_id=parent_chunk.chunk_id,
                    sequence_index=cur_seq,
                    location=unit_location,
                )
                child_chunks.append(
                    SemanticChunk(
                        schema_version="1.0",
                        chunk_id=p_chunk_id,
                        document_id=doc_id,
                        sanitized_content=p_text,
                        metadata=p_meta,
                        lineage=p_lineage,
                        security=security,
                        embedding_text=self._build_embedding_text(p_text, p_meta, unit_location),
                    )
                )
                cur_seq += 1

        return child_chunks, trailing_table_info

    @staticmethod
    def _split_multilingual_sentences(para: str) -> List[str]:
        """Splits paragraph text respecting abbreviations and multilingual Unicode terminators."""
        if not para:
            return []
        protected = re.sub(
            r"\b(Dr|Mr|Mrs|Ms|Prof|Sr|Jr|Inc|Corp|Ltd|Co|vs|e\.g|i\.e)\.",
            lambda m: m.group(0).replace(".", "@@DOT@@"),
            para,
            flags=re.IGNORECASE,
        )
        # Protect decimal numbers such as 3.14 or 99.9
        protected = re.sub(r"(?<=\d)\.(?=\d)", "@@DOT@@", protected)
        parts = MULTILINGUAL_SENTENCE_SPLIT.split(protected)
        return [p.replace("@@DOT@@", ".").strip() for p in parts if p and p.strip()]

    def _tokenize_structural_elements(self, text: str) -> List[str]:
        """Splits text into structural elements preserving code blocks, tables, headings+intro, and lists."""
        masked, code_map = self._mask_fenced_code_blocks(text)
        raw_blocks = re.split(r"\r?\n\s*\r?\n", masked)
        elements: List[str] = []
        pending_intro: Optional[str] = None

        for raw in raw_blocks:
            block = raw.strip()
            if not block:
                continue

            if block in code_map:
                if pending_intro is not None:
                    elements.append(pending_intro)
                    pending_intro = None
                code_str, _lang = code_map[block]
                elements.extend(self._split_oversized_code_block(code_str, self.config.max_chunk_size))
                continue

            block = self._restore_code_tokens(block, code_map)

            # Check if block is a table
            if block.startswith("|"):
                if pending_intro is not None:
                    elements.append(f"{pending_intro}\n\n{block}")
                    pending_intro = None
                elif _estimate_tokens(block) > self.config.max_chunk_size:
                    elements.extend(self._split_oversized_table(block, self.config.chunk_size))
                else:
                    elements.append(block)
                continue

            # Check if block is a list block (possibly containing multi-line indented items)
            lines = [ln for ln in block.splitlines() if ln.strip()]
            is_list = any(LIST_LINE_PATTERN.match(ln) for ln in lines)
            if is_list:
                combined = f"{pending_intro}\n\n{block}" if pending_intro is not None else block
                pending_intro = None
                elements.append(combined)
                continue

            # Keep standalone heading or short intro ending in ":" paired with the next block
            if (len(lines) == 1 and lines[0].startswith("#")) or (
                len(lines) == 1 and lines[0].rstrip().endswith(":") and _estimate_tokens(lines[0]) <= 32
            ):
                if pending_intro is not None:
                    elements.append(f"{pending_intro}\n\n{block}")
                    pending_intro = None
                else:
                    pending_intro = block
                continue

            if self.config.preserve_sentences:
                pieces = self._split_multilingual_sentences(block)
            else:
                words = block.split()
                step = max(16, self.config.chunk_size // 2)
                pieces = [" ".join(words[idx: idx + step]) for idx in range(0, len(words), step)]

            if pending_intro is not None:
                if pieces:
                    elements.append(f"{pending_intro}\n\n{pieces[0]}")
                    elements.extend(pieces[1:])
                else:
                    elements.append(pending_intro)
                pending_intro = None
            else:
                elements.extend(pieces)

        if pending_intro is not None:
            elements.append(pending_intro)
        return elements

    def _split_overlapping_sentences(
        self,
        text: str,
        target_tokens: int,
        overlap_ratio: float,
    ) -> List[str]:
        """Split text into structure-aware overlapping windows respecting preserve_sentences."""
        sentences = self._tokenize_structural_elements(text)
        if not sentences:
            return [text]

        chunks: List[str] = []
        current_sentences: List[str] = []
        current_token_count = 0
        overlap_tokens = max(int(target_tokens * overlap_ratio), 16)

        for sentence in sentences:
            s_tokens = _estimate_tokens(sentence)
            if current_token_count + s_tokens > target_tokens and current_sentences:
                chunk_str = "\n\n".join(current_sentences) if any(
                    "\n" in s or s.startswith(("```", "|", "#", "- ", "* ")) for s in current_sentences
                ) else " ".join(current_sentences)
                chunks.append(chunk_str)

                # Keep overlap elements (skipping huge standalone code/table blocks from repeating bloat)
                overlap_sents: List[str] = []
                acc_overlap = 0
                for s in reversed(current_sentences):
                    if s.startswith(("```", "~~~")) and _estimate_tokens(s) > overlap_tokens:
                        break
                    acc_overlap += _estimate_tokens(s)
                    overlap_sents.insert(0, s)
                    if acc_overlap >= overlap_tokens:
                        break

                current_sentences = overlap_sents
                current_token_count = sum(_estimate_tokens(s) for s in current_sentences)

            current_sentences.append(sentence)
            current_token_count += s_tokens

        if current_sentences:
            final_str = "\n\n".join(current_sentences) if any(
                "\n" in s or s.startswith(("```", "|", "#", "- ", "* ")) for s in current_sentences
            ) else " ".join(current_sentences)
            if not chunks or final_str != chunks[-1]:
                chunks.append(final_str)

        return chunks if chunks else [text]
