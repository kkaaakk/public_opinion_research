# 作为本地 RAG 查询门面，串联索引准备、混合召回、重排与引用格式化。
"""RAG query pipeline.

`RAGPipeline` is now only the query entry point:
1. ask `RAGIndexer` to make the retrieval index ready;
2. run hybrid retrieval;
3. run reranking;
4. format answer-ready cited context.
"""

import hashlib
import json
import os
import threading
from collections.abc import Mapping
from math import tanh
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field, model_validator

from open_deep_research.configuration import Configuration
from open_deep_research.observability.langsmith import trace_span
from open_deep_research.rag.citations import build_answer_ready_context, document_key
from open_deep_research.rag.config import (
    ChunkingConfig,
    EmbeddingConfig,
    HybridRetrievalConfig,
    KeywordSearchConfig,
    MultimodalConfig,
    RerankerConfig,
    VectorstoreConfig,
)
from open_deep_research.rag.indexer import RAGIndexer
from open_deep_research.rag.loaders import (
    DEFAULT_RAG_VISION_MODEL,
    DEFAULT_RAG_VISION_PROMPT,
)
from open_deep_research.rag.reranker import CrossEncoderReranker, create_reranker
from open_deep_research.rag.types import AnswerReadyContext, RetrievalResult


# 汇总本地 RAG 管线全部有效配置，并提供各子系统只读视图。
class RAGPipelineConfig(BaseModel):
    """Complete config needed by the local RAG subsystem."""

    knowledge_base_paths: list[str] = Field(default_factory=lambda: ["data/knowledge"])
    chunk_size: int = 1200
    chunk_overlap: int = 200
    top_k: int = 4
    rerank_top_n: int = 20
    embedding_provider: str = "sentence_transformers"
    embedding_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    embedding_device: Optional[str] = None
    vectorstore_provider: str = "milvus"
    vectorstore_path: str = "data/indexes/rag"
    collection_name: str = "open_deep_research"
    milvus_uri: Optional[str] = "data/indexes/rag/milvus.db"
    milvus_token: Optional[str] = None
    milvus_db_name: Optional[str] = None
    milvus_metric_type: str = "COSINE"
    reranker_provider: str = "cross_encoder"
    reranker_model: str = "BAAI/bge-reranker-base"
    reranker_device: Optional[str] = None
    json_text_fields: Optional[list[str]] = None
    multimodal_enabled: bool = True
    multimodal_provider: str = "ocr"
    ocr_languages: str = "eng+chi_sim"
    vision_enabled: bool = True
    vision_model: str = DEFAULT_RAG_VISION_MODEL
    vision_prompt: str = DEFAULT_RAG_VISION_PROMPT
    vision_max_tokens: int = 512
    hash_embedding_dimensions: int = 256
    keyword_top_k: int = 12
    keyword_backend: str = "memory"
    elasticsearch_url: str = "http://localhost:9200"
    elasticsearch_index: str = "rag_chunks"
    rrf_rank_constant: int = 60
    structured_metadata_weight: float = 0.15
    authority_rerank_enabled: bool = True

    # 展开显式设置的子配置字段；平铺字段优先，避免默认值污染字段设置状态。
    @model_validator(mode="before")
    @classmethod
    def _unpack_sub_configs(cls, data: Any) -> Any:
        """Unpack nested sub-config objects into flat fields (flat fields win).

        Only fields explicitly set on the sub-config are unpacked, so that
        default values from the sub-config do not pollute model_fields_set
        and break downstream validators (e.g. milvus_uri auto-derivation).
        """
        if not isinstance(data, dict):
            return data

        sub_config_map = {
            "embedding": EmbeddingConfig,
            "vectorstore": VectorstoreConfig,
            "reranker": RerankerConfig,
            "multimodal": MultimodalConfig,
            "keyword_search": KeywordSearchConfig,
            "hybrid_retrieval": HybridRetrievalConfig,
            "chunking": ChunkingConfig,
        }

        for sub_key, sub_cls in sub_config_map.items():
            sub_obj = data.get(sub_key)
            if not isinstance(sub_obj, BaseModel):
                continue
            data.pop(sub_key)
            for field_name in sub_obj.model_fields_set:
                flat_name = _sub_to_flat_field_name(sub_key, field_name)
                if flat_name is not None:
                    data.setdefault(flat_name, getattr(sub_obj, field_name))

        return data

    # 自定义向量目录时同步推导 Milvus Lite 路径，保持数据共址。
    @model_validator(mode="after")
    def apply_path_defaults(self) -> "RAGPipelineConfig":
        """Keep Milvus Lite colocated with custom vectorstore paths."""
        if "milvus_uri" not in self.model_fields_set and "vectorstore_path" in self.model_fields_set:
            self.milvus_uri = _milvus_uri_from_vectorstore_path(self.vectorstore_path)
        if not 0 <= self.structured_metadata_weight <= 1:
            raise ValueError("structured_metadata_weight must be between 0 and 1.")
        return self

    # ------------------------------------------------------------------
    # Read-only sub-config views (derived from flat fields in real-time).
    # These are @property, NOT model fields, so model_fields / model_dump
    # / model_json_schema are completely unaffected.
    # ------------------------------------------------------------------

    # 返回当前嵌入子配置的只读视图。
    @property
    def embedding(self) -> EmbeddingConfig:
        """Embedding subsystem configuration (read-only view)."""
        return EmbeddingConfig(
            provider=self.embedding_provider,
            model=self.embedding_model,
            device=self.embedding_device,
            hash_dimensions=self.hash_embedding_dimensions,
        )

    # 返回当前向量存储子配置的只读视图。
    @property
    def vectorstore(self) -> VectorstoreConfig:
        """Vector store subsystem configuration (read-only view)."""
        return VectorstoreConfig(
            provider=self.vectorstore_provider,
            persist_path=self.vectorstore_path,
            collection_name=self.collection_name,
            milvus_uri=self.milvus_uri,
            milvus_token=self.milvus_token,
            milvus_db_name=self.milvus_db_name,
            milvus_metric_type=self.milvus_metric_type,
        )

    # 返回当前重排子配置的只读视图。
    @property
    def reranker(self) -> RerankerConfig:
        """Reranker subsystem configuration (read-only view)."""
        return RerankerConfig(
            provider=self.reranker_provider,
            model=self.reranker_model,
            device=self.reranker_device,
        )

    # 返回当前 OCR 与视觉处理子配置的只读视图。
    @property
    def multimodal(self) -> MultimodalConfig:
        """Multimodal processing configuration (read-only view)."""
        return MultimodalConfig(
            enabled=self.multimodal_enabled,
            provider=self.multimodal_provider,
            ocr_languages=self.ocr_languages,
            vision_enabled=self.vision_enabled,
            vision_model=self.vision_model,
            vision_prompt=self.vision_prompt,
            vision_max_tokens=self.vision_max_tokens,
        )

    # 返回关键词检索子配置的只读视图。
    @property
    def keyword_search(self) -> KeywordSearchConfig:
        """Keyword search configuration (read-only view)."""
        return KeywordSearchConfig(
            top_k=self.keyword_top_k,
            backend=self.keyword_backend,
            elasticsearch_url=self.elasticsearch_url,
            elasticsearch_index=self.elasticsearch_index,
        )

    # 返回混合召回与融合参数的只读视图。
    @property
    def hybrid_retrieval(self) -> HybridRetrievalConfig:
        """Hybrid retrieval configuration (read-only view)."""
        return HybridRetrievalConfig(
            rrf_rank_constant=self.rrf_rank_constant,
            structured_metadata_weight=self.structured_metadata_weight,
        )

    # 返回文档分块子配置的只读视图。
    @property
    def chunking(self) -> ChunkingConfig:
        """Document chunking configuration (read-only view)."""
        return ChunkingConfig(
            knowledge_base_paths=self.knowledge_base_paths,
            chunk_size=self.chunk_size,
            chunk_overlap=self.chunk_overlap,
            top_k=self.top_k,
            rerank_top_n=self.rerank_top_n,
            json_text_fields=self.json_text_fields,
            authority_rerank_enabled=self.authority_rerank_enabled,
        )


# 封装端到端检索查询，索引维护委托给 RAGIndexer。
class RAGPipeline:
    """End-to-end query facade for local RAG."""

    # 创建索引器和重排后端，并初始化查询管线状态。
    def __init__(self, config: RAGPipelineConfig, index_id: Optional[str] = None):
        self.config = config
        self.index_id = index_id or build_rag_index_id(config)
        self.indexer = RAGIndexer(config=config, index_id=self.index_id)
        reranker_config = config.reranker
        self.reranker = create_reranker(
            provider=reranker_config.provider,
            model_name=reranker_config.model,
            device=reranker_config.device,
        )

    # 确保索引可用后召回、过滤和重排证据，返回可直接用于回答的引用上下文。
    # 返回 AnswerReadyContext，包含选定片段及来源引用；无数据时返回说明性空结果。
    def query(self, query: str) -> AnswerReadyContext:
        """Retrieve cited local context for a natural-language query."""
        self.indexer.ensure_ready()

        if not self.indexer.documents or not self.indexer.chunks:
            return AnswerReadyContext(
                query=query,
                context=(
                    "No local RAG documents were loaded. "
                    "Check rag_knowledge_base_paths and supported file types before retrying."
                ),
            )
        if self.indexer.retriever is None:
            return AnswerReadyContext(
                query=query,
                context="Local RAG index is not ready.",
            )

        with trace_span(
            "embed_query",
            "chain",
            metadata={
                "embedding_provider": self.config.embedding_provider,
                "embedding_model": self.config.embedding_model,
            },
        ):
            query_vector = self.indexer.embedding_backend.embed_query(query)
        # 先召回多于最终输出数量的候选，为重排和可信度过滤保留选择空间。
        candidate_count = max(self.config.top_k, self.config.rerank_top_n)
        with trace_span(
            "rag_retrieval",
            "retriever",
            metadata={
                "retriever_type": "hybrid",
                "top_k": candidate_count,
                "keyword_top_k": max(candidate_count, self.config.keyword_top_k),
                "vectorstore_provider": self.config.vectorstore_provider,
            },
        ) as retrieval_run:
            retrieval_results = self.indexer.retriever.retrieve(
                query=query,
                query_vector=query_vector,
                top_k=candidate_count,
                keyword_top_k=max(candidate_count, self.config.keyword_top_k),
            )
            if retrieval_run is not None:
                retrieval_run.add_outputs({"result_count": len(retrieval_results)})
        with trace_span(
            "rerank",
            "chain",
            metadata={
                "reranker_provider": self.config.reranker_provider,
                "reranker_model": self.config.reranker_model,
                "input_count": len(retrieval_results),
                "top_k": candidate_count,
            },
        ) as rerank_run:
            retrieval_results = self.reranker.rerank(
                query=query,
                results=retrieval_results,
                top_k=candidate_count,
            )
            if rerank_run is not None:
                rerank_run.add_outputs({"output_count": len(retrieval_results)})
        # 语义相关性重排后再调整来源权威性，最后筛选并裁到输出数量上限。
        if self.config.authority_rerank_enabled:
            retrieval_results = apply_authority_adjustment(
                retrieval_results, scores_are_logits=isinstance(self.reranker, CrossEncoderReranker)
            )
        with trace_span(
            "result_selection",
            "chain",
            metadata={
                "authority_rerank_enabled": self.config.authority_rerank_enabled,
                "input_count": len(retrieval_results),
                "top_k": self.config.top_k,
            },
        ) as selection_run:
            filtered_results = self._filter_results(retrieval_results)
            if selection_run is not None:
                selection_run.add_outputs({"result_count": len(filtered_results)})
        unsafe_context = {
            document_key(chunk)
            for chunk in self.indexer.chunks
            if self._is_blocked_by_authority(chunk.metadata)
        }
        return build_answer_ready_context(
            query=query,
            matched_chunks=filtered_results,
            documents=self.indexer.documents,
            top_k=self.config.top_k,
            unsafe_context=unsafe_context,
        )

    # 保留显式索引准备接口，实际委托索引器执行。
    def ensure_indexed(self) -> None:
        """Compatibility hook for explicit indexing jobs."""
        self.indexer.ensure_ready()

    # 保留在语义或词汇层面相关的候选结果。
    def _filter_results(self, results: list[RetrievalResult]) -> list[RetrievalResult]:
        """Keep semantically or lexically relevant retrieval results."""
        return [
            result
            for result in results
            if not self._is_blocked_by_authority(result.chunk.metadata)
            and (
                result.rerank_score > 0.0 if result.rerank_score is not None
                else (result.vector_score or 0.0) >= 0.55 or (result.keyword_score or 0.0) > 0.0
            )
        ]

    # 检查候选来源的权威性或状态是否要求排除该证据。
    def _is_blocked_by_authority(self, metadata: dict) -> bool:
        if not self.config.authority_rerank_enabled:
            return False
        source_status = str(metadata.get("source_status", "")).lower().strip()
        return source_status in {"misleading", "unanswerable_trap"}


# 在语义重排后按来源可信度施加分数调整。
def apply_authority_adjustment(
    results: list[RetrievalResult], *, scores_are_logits: bool = False
) -> list[RetrievalResult]:
    """Apply source authority penalties after semantic reranking."""
    adjusted_results = []
    for result in results:
        metadata = dict(result.chunk.metadata or {})
        base_score = float(
            result.rerank_score if result.rerank_score is not None else result.score
        )
        if scores_are_logits and result.rerank_score is not None:
            # Authority penalties were calibrated against sigmoid scores.
            base_score = (1.0 + tanh(base_score / 2.0)) / 2.0
        penalty = float(metadata.get("authority_score_penalty", 0.0) or 0.0)
        adjusted_score = base_score + penalty
        metadata["authority_base_score"] = base_score
        metadata["authority_adjusted_score"] = adjusted_score
        adjusted_chunk = result.chunk.model_copy(update={"metadata": metadata})
        adjusted_results.append(
            result.model_copy(update={"chunk": adjusted_chunk, "score": adjusted_score})
        )
    adjusted_results.sort(key=lambda item: item.score, reverse=True)
    return adjusted_results


# 根据向量存储路径生成默认 Milvus Lite 地址。
def _milvus_uri_from_vectorstore_path(vectorstore_path: str) -> str:
    stripped = str(vectorstore_path).strip()
    if "://" in stripped or stripped.endswith(".db"):
        return stripped
    return str(Path(stripped).expanduser() / "milvus.db").replace("\\", "/")


# Maps sub-config field names to RAGPipelineConfig flat field names.
# Most are identity (e.g. embedding.provider -> embedding_provider), but
# some differ (e.g. vectorstore.persist_path -> vectorstore_path).
_SUB_TO_FLAT: dict[str, dict[str, str]] = {
    "embedding": {
        "provider": "embedding_provider",
        "model": "embedding_model",
        "device": "embedding_device",
        "hash_dimensions": "hash_embedding_dimensions",
    },
    "vectorstore": {
        "provider": "vectorstore_provider",
        "persist_path": "vectorstore_path",
        "collection_name": "collection_name",
        "milvus_uri": "milvus_uri",
        "milvus_token": "milvus_token",
        "milvus_db_name": "milvus_db_name",
        "milvus_metric_type": "milvus_metric_type",
    },
    "reranker": {
        "provider": "reranker_provider",
        "model": "reranker_model",
        "device": "reranker_device",
    },
    "multimodal": {
        "enabled": "multimodal_enabled",
        "provider": "multimodal_provider",
        "ocr_languages": "ocr_languages",
        "vision_enabled": "vision_enabled",
        "vision_model": "vision_model",
        "vision_prompt": "vision_prompt",
        "vision_max_tokens": "vision_max_tokens",
    },
    "keyword_search": {        "top_k": "keyword_top_k",
        "backend": "keyword_backend",
        "elasticsearch_url": "elasticsearch_url",
        "elasticsearch_index": "elasticsearch_index",
    },
    "hybrid_retrieval": {
        "rrf_rank_constant": "rrf_rank_constant",
        "structured_metadata_weight": "structured_metadata_weight",
    },
    "chunking": {
        "knowledge_base_paths": "knowledge_base_paths",
        "chunk_size": "chunk_size",
        "chunk_overlap": "chunk_overlap",
        "top_k": "top_k",
        "rerank_top_n": "rerank_top_n",
        "json_text_fields": "json_text_fields",
        "authority_rerank_enabled": "authority_rerank_enabled",
    },
}


# 将子配置字段映射为管线平铺字段；未知映射返回 None。
def _sub_to_flat_field_name(sub_key: str, field_name: str) -> str | None:
    """Return the flat field name for a sub-config field, or None if unknown."""
    return _SUB_TO_FLAT.get(sub_key, {}).get(field_name)


_CONFIG_TO_PIPELINE_FIELDS: dict[str, str] = {
    "knowledge_base_paths": "rag_knowledge_base_paths",
    "chunk_size": "rag_chunk_size",
    "chunk_overlap": "rag_chunk_overlap",
    "top_k": "rag_top_k",
    "rerank_top_n": "rag_rerank_top_n",
    "embedding_provider": "rag_embedding_provider",
    "embedding_model": "rag_embedding_model",
    "embedding_device": "rag_embedding_device",
    "vectorstore_provider": "rag_vectorstore_provider",
    "vectorstore_path": "rag_vectorstore_path",
    "collection_name": "rag_collection_name",
    "milvus_uri": "rag_milvus_uri",
    "milvus_token": "rag_milvus_token",
    "milvus_db_name": "rag_milvus_db_name",
    "milvus_metric_type": "rag_milvus_metric_type",
    "reranker_provider": "rag_reranker_provider",
    "reranker_model": "rag_reranker_model",
    "reranker_device": "rag_reranker_device",
    "json_text_fields": "rag_json_text_fields",
    "multimodal_enabled": "rag_multimodal_enabled",
    "multimodal_provider": "rag_multimodal_provider",
    "ocr_languages": "rag_ocr_languages",
    "vision_enabled": "rag_vision_enabled",
    "vision_model": "rag_vision_model",
    "vision_prompt": "rag_vision_prompt",
    "vision_max_tokens": "rag_vision_max_tokens",
    "hash_embedding_dimensions": "rag_hash_embedding_dimensions",
    "keyword_top_k": "rag_keyword_top_k",
    "keyword_backend": "rag_keyword_backend",
    "elasticsearch_url": "rag_elasticsearch_url",
    "elasticsearch_index": "rag_elasticsearch_index",
    "rrf_rank_constant": "rag_rrf_rank_constant",
    "structured_metadata_weight": "rag_structured_metadata_weight",
    "authority_rerank_enabled": "rag_authority_rerank_enabled",
}


# 合并应用级 rag_ 配置与直接映射，形成统一有效配置。
def build_rag_pipeline_config(
    configurable: Configuration | Mapping[str, Any] | RAGPipelineConfig | None = None,
) -> RAGPipelineConfig:
    """Build one effective RAG config for queries and indexing jobs.

    ``Configuration`` supplies the application-level ``rag_*`` settings while
    mappings support both direct and ``rag_``-prefixed fields.
    """
    if isinstance(configurable, RAGPipelineConfig):
        payload = configurable.model_dump()
    elif isinstance(configurable, Configuration):
        payload = {
            pipeline_field: getattr(configurable, configuration_field)
            for pipeline_field, configuration_field in _CONFIG_TO_PIPELINE_FIELDS.items()
        }
    else:
        raw_config = dict(configurable or {})
        nested_config = raw_config.get("configurable")
        if isinstance(nested_config, Mapping):
            raw_config = dict(nested_config)
        payload = {}
        for pipeline_field in RAGPipelineConfig.model_fields:
            prefixed_field = f"rag_{pipeline_field}"
            if pipeline_field in raw_config:
                payload[pipeline_field] = raw_config[pipeline_field]
            elif prefixed_field in raw_config:
                payload[pipeline_field] = raw_config[prefixed_field]
        for sub_config_name in _SUB_TO_FLAT:
            if sub_config_name in raw_config:
                payload[sub_config_name] = raw_config[sub_config_name]

    if "knowledge_base_paths" in payload and payload["knowledge_base_paths"] is None:
        # Configuration normalizes an explicitly empty path list to None, while
        # the pipeline keeps the historical empty-list meaning for this field.
        payload["knowledge_base_paths"] = []
    if not payload.get("milvus_token"):
        payload["milvus_token"] = os.environ.get("RAG_MILVUS_TOKEN") or None

    return RAGPipelineConfig(**payload)


_PIPELINE_CACHE: dict[str, RAGPipeline] = {}
_PIPELINE_CACHE_LOCK = threading.Lock()


# 根据配置生成稳定索引 ID，不将来源内容指纹混入名称。
def build_rag_index_id(config: RAGPipelineConfig) -> str:
    """Build a stable index id from config, not source-content fingerprints."""
    payload = config.model_dump()
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def get_cached_rag_pipeline(index_id: str) -> RAGPipeline | None:
    """Return the existing pipeline for the index, or None on a cache miss."""
    with _PIPELINE_CACHE_LOCK:
        return _PIPELINE_CACHE.get(index_id)


# 按有效配置复用缓存管线，避免重复加载模型及索引。
def get_or_create_rag_pipeline(config: RAGPipelineConfig) -> RAGPipeline:
    """Return a cached pipeline for the effective RAG configuration."""
    index_id = build_rag_index_id(config)
    with _PIPELINE_CACHE_LOCK:
        # 在锁内同时完成查找与构造，防止并发请求重复加载嵌入和重排模型。
        cached_pipeline = _PIPELINE_CACHE.get(index_id)
        if cached_pipeline is not None:
            return cached_pipeline

        created_pipeline = RAGPipeline(config, index_id=index_id)
        _PIPELINE_CACHE[index_id] = created_pipeline
        return created_pipeline


# 清空当前进程的 RAG 管线缓存。
def reset_rag_pipeline_cache() -> None:
    """Clear in-process RAG pipeline cache."""
    with _PIPELINE_CACHE_LOCK:
        _PIPELINE_CACHE.clear()
