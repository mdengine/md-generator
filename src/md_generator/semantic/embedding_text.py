from __future__ import annotations

"""Configurable Embedding Text Builder separating synthetic prefixes from source content.

Phase 2 Implementation:
- Builds compact contextual prefixes (Document title, Section path, Source location, Structural label)
  for vector/lexical embedding ONLY.
- Never modifies or replaces Canonical sanitized_content used for LLM grounding and citations.
- Supports mandatory PII/secret redaction hook before building prefixes and embedding input.
"""

from dataclasses import dataclass
from typing import Callable, List, Optional

from md_generator.semantic.model.schema import CanonicalMetadata, SourceLocation


@dataclass
class EmbeddingTextConfig:
    """Configuration for contextual embedding text synthesis."""
    enabled: bool = True
    include_document_title: bool = True
    include_section_path: bool = True
    include_location: bool = True
    include_structural_labels: bool = True
    max_prefix_chars: int = 320


class EmbeddingTextBuilder:
    """Builds compacted, redacted embedding_text keeping sanitized_content pure."""

    def __init__(self, config: Optional[EmbeddingTextConfig] = None) -> None:
        self.config = config or EmbeddingTextConfig()

    @staticmethod
    def _clean(text: Optional[str], redact_fn: Optional[Callable[[str], str]]) -> str:
        if not text:
            return ""
        val = " ".join(str(text).split()).strip()
        if redact_fn is not None and val:
            val = redact_fn(val)
        return val.strip()

    @staticmethod
    def _format_location_part(
        location: Optional[SourceLocation],
        redact_fn: Optional[Callable[[str], str]],
    ) -> str:
        if location is None:
            return ""
        if location.location_type == "pdf" and location.page is not None:
            return f"Page: {location.page}"
        if location.location_type == "pptx" and location.slide is not None:
            return f"Slide: {location.slide}"
        if location.location_type == "xlsx" and location.sheet:
            sheet_lbl = EmbeddingTextBuilder._clean(location.sheet, redact_fn)
            if location.cell:
                return f"{sheet_lbl} ({EmbeddingTextBuilder._clean(location.cell, redact_fn)})"
            return sheet_lbl
        if location.location_type == "docx" and location.section:
            return f"SectionRef: {EmbeddingTextBuilder._clean(location.section, redact_fn)}"
        if location.location_type == "code" and location.line_start is not None:
            if location.line_end is not None and location.line_end != location.line_start:
                return f"Lines: {location.line_start}-{location.line_end}"
            return f"Line: {location.line_start}"
        return ""

    def build(
        self,
        sanitized_content: str,
        metadata: Optional[CanonicalMetadata] = None,
        location: Optional[SourceLocation] = None,
        redact_fn: Optional[Callable[[str], str]] = None,
    ) -> str:
        """Synthesizes embedding_text from sanitized_content and safe structural context."""
        safe_body = redact_fn(sanitized_content) if (redact_fn and sanitized_content) else (sanitized_content or "")
        if not self.config.enabled:
            return safe_body

        prefix_parts: List[str] = []

        if metadata is not None:
            if self.config.include_document_title:
                doc_label = metadata.document_title or metadata.filename
                clean_title = self._clean(doc_label, redact_fn)
                if clean_title:
                    prefix_parts.append(f"Document: {clean_title}")

            if self.config.include_section_path:
                if metadata.section_path:
                    cleaned_path = [
                        self._clean(seg, redact_fn)
                        for seg in metadata.section_path
                        if self._clean(seg, redact_fn)
                    ]
                    if cleaned_path:
                        prefix_parts.append(f"Section: {' > '.join(cleaned_path)}")
                elif metadata.section_title:
                    clean_sec = self._clean(metadata.section_title, redact_fn)
                    if clean_sec:
                        prefix_parts.append(f"Section: {clean_sec}")

        if self.config.include_location:
            loc_str = self._format_location_part(location, redact_fn)
            if loc_str:
                prefix_parts.append(loc_str)

        if self.config.include_structural_labels and metadata is not None:
            if metadata.caption:
                clean_cap = self._clean(metadata.caption, redact_fn)
                if clean_cap:
                    prefix_parts.append(f"Caption: {clean_cap}")
            elif metadata.table_id:
                prefix_parts.append(f"Table: {self._clean(metadata.table_id, redact_fn)}")
            elif metadata.figure_id:
                prefix_parts.append(f"Figure: {self._clean(metadata.figure_id, redact_fn)}")

        if not prefix_parts:
            return safe_body

        prefix = ". ".join(prefix_parts)
        if len(prefix) > self.config.max_prefix_chars:
            prefix = prefix[: self.config.max_prefix_chars].rstrip(" .")

        if safe_body:
            return f"{prefix}. Content: {safe_body}"
        return prefix
