from __future__ import annotations

"""Context Expander: Parent-Child, Sequential, Section, Table & Image Expansion.

Phase 1C/Prompt 04 + Phase 3 Implementation:
- Implements Small-to-Big contextual retrieval: expands granular child chunks into parent units,
  children, previous/next siblings, section siblings, table context, and image/OCR context.
- Enforces strict tenant_id, document_id, ACL, and deletion/tombstone validation on every candidate.
- Respects structural boundaries (preferring same-parent siblings, never crossing doc/tenant boundaries).
- Enforces token-budget-aware expansion BEFORE exceeding available context budget.
- Emits structured ContextExpansionDiagnostics without logging sensitive text or PII.
"""

from dataclasses import dataclass, field, asdict
from enum import Enum
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union


class ParentExpansionMode(str, Enum):
    """Strategy for handling child-to-parent chunk expansion."""
    REPLACE = "replace"  # Standard Small-to-Big: replace child with parent chunk
    APPEND = "append"    # Keep child chunk and append parent chunk
    ENRICH = "enrich"    # Keep child chunk and inject parent content into metadata


@dataclass
class ContextExpanderConfig:
    """Configuration for context expansion."""
    expand_parent: bool = True
    parent_mode: ParentExpansionMode = ParentExpansionMode.REPLACE
    expand_children: bool = False
    expand_siblings: bool = False
    expand_prev_next: bool = False
    expand_section: bool = False
    expand_tables: bool = False
    expand_images: bool = False
    max_siblings_per_chunk: int = 1
    max_prev_next_per_chunk: int = 1
    max_expansion_depth: int = 1
    max_total_chunks: int = 50
    preserve_child_scores: bool = True
    allow_cross_parent_units: bool = True
    allow_cross_parent_child_links: bool = False


@dataclass
class ContextExpansionDiagnostics:
    """Structured observability record for retrieval context expansion."""
    initial_chunk_count: int = 0
    expanded_chunk_count: int = 0
    parent_expansions: int = 0
    child_expansions: int = 0
    prev_next_expansions: int = 0
    section_expansions: int = 0
    table_expansions: int = 0
    image_expansions: int = 0
    deduplicated_chunks: int = 0
    rejected_unauthorized_chunks: int = 0
    rejected_cross_document_chunks: int = 0
    token_budget_before: int = 0
    token_budget_after: int = 0
    final_chunk_ids: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _get_meta(item: Any) -> Dict[str, Any]:
    meta = getattr(item, "metadata", None)
    if isinstance(meta, dict):
        return meta
    if meta is not None and callable(getattr(meta, "to_dict", None)):
        return meta.to_dict() or {}
    if isinstance(item, dict):
        m = item.get("metadata")
        if isinstance(m, dict):
            return m
    return {}


def _extract_attr_or_meta(item: Any, *keys: str) -> Any:
    for k in keys:
        if hasattr(item, "lineage") and getattr(item.lineage, k, None) is not None:
            return getattr(item.lineage, k)
        if hasattr(item, k) and getattr(item, k, None) is not None:
            return getattr(item, k)
        if isinstance(item, dict) and item.get(k) is not None:
            return item.get(k)
        meta = _get_meta(item)
        if meta.get(k) is not None:
            return meta.get(k)
    return None


def _extract_parent_id(item: Any) -> Optional[str]:
    val = _extract_attr_or_meta(item, "parent_chunk_id")
    return str(val) if val else None


def _extract_prev_id(item: Any) -> Optional[str]:
    val = _extract_attr_or_meta(item, "previous_chunk_id")
    return str(val) if val else None


def _extract_next_id(item: Any) -> Optional[str]:
    val = _extract_attr_or_meta(item, "next_chunk_id")
    return str(val) if val else None


def _extract_chunk_id(item: Any) -> Optional[str]:
    val = _extract_attr_or_meta(item, "chunk_id")
    return str(val) if val else None


def _extract_doc_id(item: Any) -> Optional[str]:
    val = _extract_attr_or_meta(item, "document_id")
    return str(val) if val else None


def _extract_tenant_id(item: Any) -> Optional[str]:
    val = _extract_attr_or_meta(item, "tenant_id")
    return str(val) if val else None


def _extract_acl(item: Any) -> List[str]:
    val = _extract_attr_or_meta(item, "acl")
    if isinstance(val, (list, tuple, set)):
        return [str(x) for x in val if x is not None]
    return []


def _extract_chunk_type(item: Any) -> Optional[str]:
    val = _extract_attr_or_meta(item, "chunk_type")
    return str(val) if val else None


def _extract_section_path(item: Any) -> List[str]:
    val = _extract_attr_or_meta(item, "section_path")
    if isinstance(val, list):
        return [str(x) for x in val if x]
    sec = _extract_attr_or_meta(item, "section_title", "section")
    return [str(sec)] if sec else []


def _extract_table_id(item: Any) -> Optional[str]:
    val = _extract_attr_or_meta(item, "table_id")
    return str(val) if val else None


def _extract_figure_id(item: Any) -> Optional[str]:
    val = _extract_attr_or_meta(item, "figure_id")
    return str(val) if val else None


def _extract_seq(item: Any) -> int:
    val = _extract_attr_or_meta(item, "sequence_index")
    try:
        return int(val) if val is not None else 0
    except (ValueError, TypeError):
        return 0


def _extract_text(item: Any) -> str:
    if isinstance(item, dict):
        return str(item.get("sanitized_content") or item.get("page_content") or item.get("content") or "")
    return str(
        getattr(item, "sanitized_content", None)
        or getattr(item, "page_content", None)
        or getattr(item, "content", "")
        or ""
    )


def _estimate_tokens_fast(item: Any, token_estimator: Optional[Callable[[str], int]] = None) -> int:
    txt = _extract_text(item)
    if not txt:
        return 0
    if token_estimator is not None:
        return max(0, int(token_estimator(txt)))
    return max(len(txt) // 4 + 1, len(txt.split()))


def _extract_score(item: Any) -> float:
    """Extracts relevance score from item."""
    if hasattr(item, "hybrid_score"):
        return float(item.hybrid_score)
    meta = getattr(item, "metadata", None)
    if isinstance(meta, dict) and "score" in meta:
        try:
            return float(meta["score"])
        except (ValueError, TypeError):
            pass
    if isinstance(item, dict):
        if "score" in item:
            try:
                return float(item["score"])
            except (ValueError, TypeError):
                pass
        meta = item.get("metadata")
        if isinstance(meta, dict) and "score" in meta:
            try:
                return float(meta["score"])
            except (ValueError, TypeError):
                pass
    return 1.0


def _set_score(item: Any, score: float) -> None:
    if hasattr(item, "metadata") and isinstance(item.metadata, dict):
        item.metadata["score"] = score
    elif hasattr(item, "hybrid_score"):
        item.hybrid_score = score
    elif isinstance(item, dict):
        if "metadata" not in item or not isinstance(item["metadata"], dict):
            item["metadata"] = {}
        item["metadata"]["score"] = score
    else:
        setattr(item, "_expanded_score", score)


def _resolve_chunk_from_store(store: Any, chunk_id: str) -> Optional[Any]:
    """Retrieves a chunk from store supporting dict, callable, or object interfaces."""
    if store is None or not chunk_id:
        return None
    if callable(store):
        return store(chunk_id)
    if isinstance(store, dict):
        return store.get(chunk_id)
    if hasattr(store, "get_chunk"):
        return store.get_chunk(chunk_id)
    if hasattr(store, "get"):
        return store.get(chunk_id)
    return None


def _list_doc_chunks_from_store(store: Any, document_id: Optional[str]) -> List[Any]:
    """Lists all chunks for a document when the store exposes document enumeration."""
    if store is None or not document_id:
        return []
    if hasattr(store, "get_document_chunks"):
        return list(store.get_document_chunks(document_id) or [])
    if isinstance(store, dict):
        matches = [v for v in store.values() if _extract_doc_id(v) == document_id]
        matches.sort(key=_extract_seq)
        return matches
    return []


def _is_chunk_deleted(store: Any, chunk_id: Optional[str], item: Any) -> bool:
    if item is not None:
        if bool(_extract_attr_or_meta(item, "is_deleted", "deleted")):
            return True
    if store is not None and chunk_id and hasattr(store, "is_deleted"):
        return bool(store.is_deleted(chunk_id))
    return False


class ContextExpander:
    """Expands retrieved candidates with parent, sibling, sequential, section, table, or image context."""

    def __init__(
        self,
        chunk_store: Optional[Union[Dict[str, Any], Callable[[str], Optional[Any]], Any]] = None,
        config: Optional[ContextExpanderConfig] = None,
    ) -> None:
        self.chunk_store = chunk_store
        self.config = config or ContextExpanderConfig()
        self.last_diagnostics: Optional[ContextExpansionDiagnostics] = None

    def _authorize_candidate(
        self,
        candidate: Any,
        seed_doc_id: Optional[str],
        tenant_id: Optional[str],
        allowed_document_ids: Optional[Set[str]],
        allowed_acls: Optional[Set[str]],
        active_store: Any,
        diag: ContextExpansionDiagnostics,
    ) -> bool:
        if candidate is None:
            return False
        cid = _extract_chunk_id(candidate)
        if _is_chunk_deleted(active_store, cid, candidate):
            diag.rejected_unauthorized_chunks += 1
            return False

        cand_tenant = _extract_tenant_id(candidate)
        if tenant_id and cand_tenant and cand_tenant.strip() != tenant_id.strip():
            diag.rejected_unauthorized_chunks += 1
            return False

        cand_doc = _extract_doc_id(candidate)
        if seed_doc_id and cand_doc and cand_doc != seed_doc_id:
            diag.rejected_cross_document_chunks += 1
            return False

        if allowed_document_ids is not None and cand_doc and cand_doc not in allowed_document_ids:
            diag.rejected_unauthorized_chunks += 1
            return False

        if allowed_acls is not None:
            cand_acl = _extract_acl(candidate)
            if cand_acl and not set(cand_acl).intersection(allowed_acls):
                diag.rejected_unauthorized_chunks += 1
                return False

        return True

    def expand(
        self,
        retrieved_items: List[Any],
        chunk_store: Optional[Any] = None,
        tenant_id: Optional[str] = None,
        allowed_document_ids: Optional[Set[str]] = None,
        allowed_acls: Optional[Set[str]] = None,
        token_budget: Optional[int] = None,
        token_estimator: Optional[Callable[[str], int]] = None,
    ) -> List[Any]:
        """Expands retrieved items safely according to hierarchy, ACL, and token budgets."""
        diag = ContextExpansionDiagnostics(initial_chunk_count=len(retrieved_items or []))
        self.last_diagnostics = diag

        if not retrieved_items:
            return []

        diag.token_budget_before = sum(_estimate_tokens_fast(it, token_estimator) for it in retrieved_items)

        active_store = chunk_store if chunk_store is not None else self.chunk_store
        if active_store is None:
            diag.expanded_chunk_count = len(retrieved_items)
            diag.token_budget_after = diag.token_budget_before
            diag.final_chunk_ids = [cid for cid in (_extract_chunk_id(it) for it in retrieved_items) if cid]
            return list(retrieved_items)

        config = self.config
        expanded_list: List[Any] = []
        seen_chunks: Dict[str, Any] = {}
        parent_map: Dict[str, Tuple[Any, float]] = {}

        # Track consumed token budget starting with primary retrieved seeds (when APPEND/ENRICH)
        running_tokens = 0
        if config.parent_mode != ParentExpansionMode.REPLACE:
            running_tokens = diag.token_budget_before

        def _within_limits(candidate: Any, current_count: int) -> bool:
            if current_count >= config.max_total_chunks:
                return False
            if token_budget is not None:
                c_tok = _estimate_tokens_fast(candidate, token_estimator)
                if current_count > 0 and running_tokens + c_tok > token_budget:
                    return False
            return True

        for item in retrieved_items:
            chunk_id = _extract_chunk_id(item)
            parent_id = _extract_parent_id(item)
            child_score = _extract_score(item)
            seed_doc_id = _extract_doc_id(item)

            if config.expand_parent and parent_id:
                parent_chunk = _resolve_chunk_from_store(active_store, parent_id)
                if self._authorize_candidate(
                    parent_chunk, seed_doc_id, tenant_id, allowed_document_ids, allowed_acls, active_store, diag
                ):
                    if config.parent_mode == ParentExpansionMode.REPLACE:
                        if parent_id in parent_map:
                            existing_p, existing_score = parent_map[parent_id]
                            parent_map[parent_id] = (existing_p, max(existing_score, child_score))
                        else:
                            parent_map[parent_id] = (parent_chunk, child_score)
                            diag.parent_expansions += 1
                        continue

                    elif config.parent_mode == ParentExpansionMode.APPEND:
                        if chunk_id:
                            seen_chunks[chunk_id] = item
                        if (
                            parent_id not in seen_chunks
                            and _extract_chunk_type(parent_chunk) != "document_root"
                            and _within_limits(parent_chunk, len(seen_chunks) + len(expanded_list))
                        ):
                            _set_score(parent_chunk, max(0.0, child_score * 0.92))
                            seen_chunks[parent_id] = parent_chunk
                            running_tokens += _estimate_tokens_fast(parent_chunk, token_estimator)
                            diag.parent_expansions += 1
                        continue

                    elif config.parent_mode == ParentExpansionMode.ENRICH:
                        parent_content = _extract_text(parent_chunk)
                        if hasattr(item, "metadata") and isinstance(item.metadata, dict):
                            item.metadata["parent_content"] = parent_content
                        elif isinstance(item, dict):
                            item.setdefault("metadata", {})["parent_content"] = parent_content
                        if chunk_id:
                            seen_chunks[chunk_id] = item
                        diag.parent_expansions += 1
                        continue

            if chunk_id:
                seen_chunks[chunk_id] = item
            else:
                expanded_list.append(item)

        if config.expand_parent and config.parent_mode == ParentExpansionMode.REPLACE:
            for pid, (p_item, inherited_score) in parent_map.items():
                if config.preserve_child_scores:
                    _set_score(p_item, inherited_score)
                if pid not in seen_chunks and _within_limits(p_item, len(seen_chunks) + len(expanded_list)):
                    seen_chunks[pid] = p_item
                    running_tokens += _estimate_tokens_fast(p_item, token_estimator)

        final_items = list(seen_chunks.values()) + expanded_list

        # Secondary expansions bounded by max_expansion_depth, token_budget, and max_total_chunks
        if config.max_expansion_depth >= 1:
            frontier = list(final_items)
            for _depth in range(config.max_expansion_depth):
                next_frontier: List[Any] = []
                for seed in frontier:
                    if len(final_items) >= config.max_total_chunks:
                        break
                    seed_cid = _extract_chunk_id(seed)
                    seed_doc_id = _extract_doc_id(seed)
                    seed_parent = _extract_parent_id(seed)
                    seed_score = _extract_score(seed)
                    seed_type = _extract_chunk_type(seed)
                    seed_table_id = _extract_table_id(seed)
                    seed_figure_id = _extract_figure_id(seed)
                    seed_sec_path = _extract_section_path(seed)

                    def _try_add(candidate: Any, score_decay: float, counter_attr: str) -> bool:
                        nonlocal running_tokens
                        cand_cid = _extract_chunk_id(candidate)
                        if not cand_cid or cand_cid in seen_chunks:
                            return False
                        if not self._authorize_candidate(
                            candidate, seed_doc_id, tenant_id, allowed_document_ids, allowed_acls, active_store, diag
                        ):
                            return False
                        if not _within_limits(candidate, len(final_items)):
                            return False
                        _set_score(candidate, max(0.01, seed_score * score_decay))
                        seen_chunks[cand_cid] = candidate
                        final_items.append(candidate)
                        next_frontier.append(candidate)
                        running_tokens += _estimate_tokens_fast(candidate, token_estimator)
                        setattr(diag, counter_attr, getattr(diag, counter_attr) + 1)
                        return True

                    # A. Explicit legacy sibling_chunk_ids when present
                    if config.expand_siblings:
                        meta = _get_meta(seed)
                        for sid in (meta.get("sibling_chunk_ids") or [])[: config.max_siblings_per_chunk]:
                            s_chunk = _resolve_chunk_from_store(active_store, sid)
                            _try_add(s_chunk, 0.90, "prev_next_expansions")

                    # B. Sequential previous_chunk_id / next_chunk_id expansion respecting parent scope
                    if config.expand_prev_next and config.max_prev_next_per_chunk > 0:
                        added_pn = 0
                        for nb_id in (_extract_prev_id(seed), _extract_next_id(seed)):
                            if added_pn >= config.max_prev_next_per_chunk * 2:
                                break
                            if not nb_id or nb_id in seen_chunks:
                                continue
                            nb_chunk = _resolve_chunk_from_store(active_store, nb_id)
                            if nb_chunk is None:
                                continue
                            nb_parent = _extract_parent_id(nb_chunk)
                            # Enforce Rule 4.3: same-parent siblings preferred; cross-parent units allowed
                            # when unit-to-unit, but skip unrelated child jumps unless explicitly allowed.
                            same_parent = bool(seed_parent and nb_parent and seed_parent == nb_parent)
                            is_unit_pair = (_extract_chunk_type(seed) == "unit" and _extract_chunk_type(nb_chunk) == "unit")
                            if not (same_parent or (is_unit_pair and config.allow_cross_parent_units) or config.allow_cross_parent_child_links):
                                continue
                            if _try_add(nb_chunk, 0.90, "prev_next_expansions"):
                                added_pn += 1

                    # Document-scoped enumeration for Child / Section / Table / Image expansion
                    if seed_doc_id and (config.expand_children or config.expand_section or config.expand_tables or config.expand_images):
                        doc_chunks = _list_doc_chunks_from_store(active_store, seed_doc_id)

                        # C. Child expansion when a structural parent unit is selected
                        if config.expand_children and seed_cid and seed_type == "unit":
                            for dc in doc_chunks:
                                if _extract_parent_id(dc) == seed_cid:
                                    _try_add(dc, 0.88, "child_expansions")

                        # D. Section expansion (chunks sharing hierarchical section_path)
                        if config.expand_section and seed_sec_path:
                            for dc in doc_chunks:
                                if not config.expand_children and _extract_parent_id(dc) in seen_chunks:
                                    continue
                                dc_path = _extract_section_path(dc)
                                if dc_path and dc_path == seed_sec_path:
                                    _try_add(dc, 0.87, "section_expansions")

                        # E. Table expansion (shared table_id or parent unit for retrieved table)
                        if config.expand_tables and (seed_table_id or seed_type == "table" or "|" in _extract_text(seed)):
                            for dc in doc_chunks:
                                dc_tid = _extract_table_id(dc)
                                if seed_table_id and dc_tid == seed_table_id:
                                    _try_add(dc, 0.91, "table_expansions")
                                elif seed_parent and _extract_chunk_id(dc) == seed_parent and _extract_chunk_type(dc) != "document_root":
                                    _try_add(dc, 0.86, "table_expansions")

                        # F. Image/OCR expansion (shared figure_id or surrounding unit context)
                        if config.expand_images and (seed_figure_id or seed_type == "image_ocr" or "![" in _extract_text(seed)):
                            for dc in doc_chunks:
                                dc_fid = _extract_figure_id(dc)
                                if seed_figure_id and dc_fid == seed_figure_id:
                                    _try_add(dc, 0.91, "image_expansions")
                                elif seed_parent and _extract_chunk_id(dc) == seed_parent and _extract_chunk_type(dc) != "document_root":
                                    _try_add(dc, 0.86, "image_expansions")

                if not next_frontier:
                    break
                frontier = next_frontier

        bounded = final_items[: config.max_total_chunks]
        diag.expanded_chunk_count = len(bounded)
        diag.token_budget_after = sum(_estimate_tokens_fast(it, token_estimator) for it in bounded)
        diag.final_chunk_ids = [cid for cid in (_extract_chunk_id(it) for it in bounded) if cid]
        return bounded
