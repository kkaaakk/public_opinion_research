# 回归验证 RAG 配置、加载、分块、混合召回、重排、图扩展及记忆索引刷新。
import asyncio
import json
import sys
import textwrap
import types

import pytest
from langchain_core.messages import HumanMessage
from langchain_text_splitters import Language

from open_deep_research.configuration import Configuration
from open_deep_research.rag import loaders
from open_deep_research.rag import splitter as rag_splitter
from open_deep_research.rag.citations import build_answer_ready_context
from open_deep_research.rag.config import (
    ChunkingConfig,
    EmbeddingConfig,
    HybridRetrievalConfig,
    KeywordSearchConfig,
    MultimodalConfig,
    RerankerConfig,
    VectorstoreConfig,
)
from open_deep_research.rag.reranker import (
    CrossEncoderReranker,
    KeywordOverlapReranker,
)
from open_deep_research.rag.retriever import (
    BM25Index,
    HybridChunkRetriever,
    reciprocal_rank_fusion,
)
from open_deep_research.rag.service import (
    RAGPipeline,
    RAGPipelineConfig,
    apply_authority_adjustment,
    build_rag_index_id,
    reset_rag_pipeline_cache,
)
from open_deep_research.rag.splitter import split_documents
from open_deep_research.rag.types import RAGChunk, RAGDocument, RetrievalResult
from open_deep_research.rag.vectorstore import (
    InMemoryVectorStore,
    MilvusVectorStore,
    create_vectorstore_backend,
)
from open_deep_research.tools.registry import get_all_tools


# 在测试边界清理 RAG 管线缓存，避免案例相互影响。
@pytest.fixture(autouse=True)
def clear_rag_cache():
    reset_rag_pipeline_cache()
    yield
    reset_rag_pipeline_cache()


# 创建测试知识文本并返回路径。
def write_text_file(path, content: str) -> None:
    path.write_text(textwrap.dedent(content).strip(), encoding="utf-8")


# 写入测试 JSONL 记录，供记忆或结构化数据加载使用。
def write_jsonl_file(path, records: list[dict]) -> None:
    path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records),
        encoding="utf-8",
    )


# 验证持久化向量存储默认采用 Milvus。
def test_rag_defaults_to_milvus_for_persistent_vector_store():
    config = Configuration()
    pipeline_config = RAGPipelineConfig()

    assert config.rag_vectorstore_provider == "milvus"
    assert pipeline_config.vectorstore_provider == "milvus"


# 验证默认知识库和索引路径采用规范目录。
def test_rag_defaults_use_canonical_data_directories():
    config = Configuration()
    pipeline_config = RAGPipelineConfig()

    assert config.rag_knowledge_base_paths == ["data/knowledge"]
    assert config.rag_vectorstore_path == "data/indexes/rag"
    assert config.rag_milvus_uri == "data/indexes/rag/milvus.db"
    assert pipeline_config.knowledge_base_paths == ["data/knowledge"]
    assert pipeline_config.vectorstore_path == "data/indexes/rag"
    assert pipeline_config.milvus_uri == "data/indexes/rag/milvus.db"


# 验证多模态和视觉理解默认启用。
def test_rag_multimodal_vision_defaults_are_enabled():
    config = Configuration()
    pipeline_config = RAGPipelineConfig()

    assert config.rag_multimodal_enabled is True
    assert config.rag_multimodal_provider == "ocr"
    assert config.rag_vision_enabled is True
    assert config.rag_vision_model == "openai:gpt-4.1-mini"
    assert config.rag_vision_max_tokens == 512
    assert config.rag_query_image_enabled is True
    assert config.rag_query_image_max_images == 3
    assert pipeline_config.multimodal_enabled is True
    assert pipeline_config.vision_enabled is True
    assert pipeline_config.vision_model == "openai:gpt-4.1-mini"
    assert pipeline_config.vision_max_tokens == 512


# 验证默认元数据权重会参与检索。
def test_rag_structured_metadata_weight_defaults_to_enabled():
    config = Configuration()
    pipeline_config = RAGPipelineConfig()

    assert config.rag_structured_metadata_weight == pytest.approx(0.15)
    assert pipeline_config.structured_metadata_weight == pytest.approx(0.15)

def test_rag_structured_metadata_weight_rejects_negative_values():
    with pytest.raises(ValueError, match="rag_structured_metadata_weight"):
        Configuration(rag_structured_metadata_weight=-0.1)


# ---------------------------------------------------------------------------
# Sub-config class default values
# ---------------------------------------------------------------------------

# 验证子配置默认值与平铺字段一致。
def test_sub_config_defaults_match_flat_field_defaults():
    """Sub-config zero-arg construction matches RAGPipelineConfig flat defaults."""
    config = RAGPipelineConfig()

    assert config.embedding == EmbeddingConfig()
    assert config.vectorstore == VectorstoreConfig()
    assert config.reranker == RerankerConfig()
    assert config.multimodal == MultimodalConfig()
    assert config.keyword_search == KeywordSearchConfig()
    assert config.hybrid_retrieval == HybridRetrievalConfig()
    assert config.chunking == ChunkingConfig()


# ---------------------------------------------------------------------------
# Read-only view: flat field -> property derivation
# ---------------------------------------------------------------------------

# 验证平铺字段更新能反映到子配置只读视图。
def test_flat_field_writes_reflect_in_sub_config_property():
    """Setting a flat field should be reflected in the sub-config property."""
    config = RAGPipelineConfig(embedding_provider="hash", vectorstore_provider="memory")
    assert config.embedding.provider == "hash"
    assert config.vectorstore.provider == "memory"


# ---------------------------------------------------------------------------
# Read-only view: nested sub-config construction -> flat field unpacking
# ---------------------------------------------------------------------------

# 验证嵌套子配置可以展开为管线平铺字段。
def test_nested_sub_config_unpacks_to_flat_fields():
    """Passing embedding=EmbeddingConfig(...) should unpack to flat fields."""
    config = RAGPipelineConfig(embedding=EmbeddingConfig(provider="hash"))
    assert config.embedding_provider == "hash"


# 验证嵌套向量配置展开后触发 Milvus 路径推导。
def test_nested_vectorstore_config_unpacks_and_triggers_milvus_uri_derivation():
    """Passing vectorstore=VectorstoreConfig(persist_path=...) should trigger milvus_uri derivation."""
    config = RAGPipelineConfig(vectorstore=VectorstoreConfig(persist_path="custom/path"))
    assert config.vectorstore_path == "custom/path"
    assert config.milvus_uri == "custom/path/milvus.db"


# 验证显式平铺配置优先于嵌套子配置。
def test_explicit_flat_field_wins_over_sub_config():
    """When both flat field and sub-config are passed, the flat field wins."""
    config = RAGPipelineConfig(
        embedding=EmbeddingConfig(provider="hash"),
        embedding_provider="sentence_transformers",
    )
    assert config.embedding_provider == "sentence_transformers"


# ---------------------------------------------------------------------------
# model_fields / model_dump invariance
# ---------------------------------------------------------------------------

# 验证序列化结果不重复输出子配置键。
def test_model_dump_does_not_contain_sub_config_keys():
    """model_dump() should not contain sub-config property names."""
    dumped = RAGPipelineConfig().model_dump()
    assert "embedding" not in dumped
    assert "vectorstore" not in dumped
    assert "reranker" not in dumped
    assert "multimodal" not in dumped
    assert "keyword_search" not in dumped
    assert "hybrid_retrieval" not in dumped
    assert "chunking" not in dumped
    assert "embedding_provider" in dumped


# 验证只读子配置属性未变成 Pydantic 字段。
def test_model_fields_does_not_contain_sub_config_names():
    """model_fields should not contain sub-config property names."""
    field_names = set(RAGPipelineConfig.model_fields.keys())
    for sub_key in (
        "embedding", "vectorstore", "reranker", "multimodal",
        "keyword_search", "hybrid_retrieval", "chunking",
    ):
        assert sub_key not in field_names


# 验证加载器包导出知识文档与图片加载接口。
def test_rag_loader_package_exports_new_and_legacy_loader_apis():
    import open_deep_research.rag.loaders as loader_package
    from open_deep_research.rag import query_images as legacy_query_images

    assert loader_package.load_documents_from_paths is loaders.load_documents_from_paths
    assert callable(loader_package.build_query_image_context)
    assert callable(legacy_query_images.build_query_image_context)


# 验证历史路径可继续使用并产生迁移提示。
def test_rag_legacy_paths_warn_but_remain_usable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "examples" / "rag_data").mkdir(parents=True)
    (tmp_path / ".rag_index").mkdir()

    with pytest.warns(UserWarning, match="legacy RAG path"):
        config = Configuration(
            rag_knowledge_base_paths=["examples/rag_data"],
            rag_vectorstore_path=".rag_index",
            rag_milvus_uri=".rag_index/milvus.db",
        )

    assert config.rag_knowledge_base_paths == ["examples/rag_data"]
    assert config.rag_vectorstore_path == ".rag_index"
    assert config.rag_milvus_uri == ".rag_index/milvus.db"


# 验证规范目录缺失时按规则回退到已有旧知识目录。
def test_rag_defaults_fall_back_to_legacy_knowledge_path_when_needed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "examples" / "rag_data").mkdir(parents=True)

    with pytest.warns(UserWarning, match="rag_knowledge_base_paths uses legacy RAG path"):
        config = Configuration()

    assert config.rag_knowledge_base_paths == ["examples/rag_data"]
    assert config.rag_vectorstore_path == "data/indexes/rag"
    assert config.rag_milvus_uri == "data/indexes/rag/milvus.db"


def test_local_milvus_opens_database_and_retrieves_a_chunk(tmp_path):
    store = MilvusVectorStore(
        persist_path=str(tmp_path),
        collection_name="local_test",
        index_id="local_milvus",
    )
    chunk = RAGChunk(
        chunk_id="recall-policy",
        content="The recall plan requires a customer notice.",
        source="recall-policy.md",
    )
    vector = [1.0, 0.0, 0.0, 0.0]

    try:
        store.add([chunk], [vector])
        results = store.search(vector, top_k=1)

        assert store.is_ready()
        assert [result.chunk for result in results] == [chunk]
    finally:
        store.client.close()


# 验证 Milvus 分块写入、集合刷新和检索结果转换。
def test_milvus_vectorstore_backend_adds_and_searches_chunks(monkeypatch, tmp_path):
    # 以内存集合模拟 Milvus，验证写入与搜索契约。
    class FakeMilvusClient:
        # 初始化测试替身的 collections、db_name、token、uri 状态。
        def __init__(self, uri, token=None, db_name=None):
            self.uri = uri
            self.token = token
            self.db_name = db_name
            self.collections = {}

        # 检查测试集合是否已创建。
        def has_collection(self, collection_name):
            return collection_name in self.collections

        # 创建包含维数和空数据行的测试集合。
        def create_collection(self, collection_name, dimension, **kwargs):
            self.collections[collection_name] = {
                "dimension": dimension,
                "rows": [],
            }

        # 移除测试集合，模拟索引刷新。
        def drop_collection(self, collection_name):
            self.collections.pop(collection_name, None)

        # 向内存测试集合追加向量与分块数据。
        def insert(self, collection_name, data):
            self.collections[collection_name]["rows"].extend(data)

        # 返回测试集合实际数据行数。
        def get_collection_stats(self, collection_name):
            return {"row_count": len(self.collections[collection_name]["rows"])}

        # 按点积排序内存向量，构造 Milvus 风格命中结果。
        def search(self, collection_name, data, limit, output_fields, **kwargs):
            query_vector = data[0]
            rows = self.collections[collection_name]["rows"]

            # 计算查询向量与候选向量的点积。
            def dot(row):
                return sum(
                    left * right
                    for left, right in zip(query_vector, row["embedding"])
                )

            hits = []
            for row in sorted(rows, key=dot, reverse=True)[:limit]:
                hits.append(
                    {
                        "id": row["id"],
                        "distance": dot(row),
                        "entity": {
                            field: row[field]
                            for field in output_fields
                            if field in row
                        },
                    }
                )
            return [hits]

    monkeypatch.setitem(
        sys.modules,
        "pymilvus",
        types.SimpleNamespace(MilvusClient=FakeMilvusClient),
    )

    store = create_vectorstore_backend(
        provider="milvus",
        persist_path=str(tmp_path / "milvus.db"),
        collection_name="test_collection",
        index_id="abc123",
    )
    chunks = [
        RAGChunk(
            content="NimbusCRM pricing page mentions a free tier.",
            source="internal://nimbus",
            title="NimbusCRM",
            chunk_id="chunk-a",
        ),
        RAGChunk(
            content="AtlasCRM emphasizes enterprise governance.",
            source="internal://atlas",
            title="AtlasCRM",
            chunk_id="chunk-b",
        ),
    ]

    store.add(chunks, [[1.0, 0.0], [0.0, 1.0]])
    results = store.search([1.0, 0.0], top_k=1)

    assert store.is_ready()
    assert results[0].chunk.chunk_id == "chunk-a"
    assert results[0].vector_score == pytest.approx(1.0)

def test_reciprocal_rank_fusion_prefers_results_seen_by_both_retrievers():
    vector_only = RAGChunk(
        content="Dense-only result with a very large raw vector score.",
        source="internal://dense",
        title="Dense",
        chunk_id="dense-only",
    )
    shared = RAGChunk(
        content="Shared result returned by dense and BM25.",
        source="internal://shared",
        title="Shared",
        chunk_id="shared",
    )

    fused = reciprocal_rank_fusion(
        vector_results=[
            RetrievalResult(chunk=vector_only, score=100.0, vector_score=100.0),
            RetrievalResult(chunk=shared, score=1.0, vector_score=1.0),
        ],
        keyword_results=[
            RetrievalResult(chunk=shared, score=1.0, keyword_score=1.0),
        ],
        rank_constant=60,
    )

    assert [result.chunk.chunk_id for result in fused] == ["shared", "dense-only"]
    assert fused[0].score == pytest.approx((1 / 62) + (1 / 61))
    assert fused[0].vector_score == 1.0
    assert fused[0].keyword_score == 1.0


# 验证查询匹配元数据时获得受控加分。
def test_hybrid_retriever_boosts_structured_metadata_matches():
    vector_preferred = RAGChunk(
        content="General operations note.",
        source="docs/support.md",
        title=None,
        chunk_id="vector-preferred",
        metadata={"file_type": "md", "h1": "Support"},
    )
    metadata_match = RAGChunk(
        content="General operations note.",
        source="docs/pricing.md",
        title=None,
        chunk_id="metadata-match",
        metadata={"file_type": "md", "h1": "Pricing", "h2": "FAQ"},
    )
    chunks = [vector_preferred, metadata_match]
    vectorstore = InMemoryVectorStore()
    vectorstore.add(chunks, [[1.0, 0.0], [0.99, 0.0]])
    retriever = HybridChunkRetriever(
        vectorstore=vectorstore,
        keyword_index=BM25Index(chunks),
        structured_metadata_weight=0.2,
    )

    results = retriever.retrieve(
        query="pricing faq",
        query_vector=[1.0, 0.0],
        top_k=2,
        keyword_top_k=2,
    )

    assert [result.chunk.chunk_id for result in results] == [
        "metadata-match",
        "vector-preferred",
    ]
    assert results[0].structured_score == pytest.approx(1.0)
    assert results[0].score > results[1].score


# 验证关键词重排使用分块结构化上下文。
def test_keyword_reranker_uses_structured_metadata_context():
    content_only = RetrievalResult(
        chunk=RAGChunk(
            content="General operations note.",
            source="docs/support.md",
            title="Support",
            chunk_id="content-only",
            metadata={"file_type": "md", "h1": "Support"},
        ),
        score=1.0,
    )
    metadata_match = RetrievalResult(
        chunk=RAGChunk(
            content="General operations note.",
            source="docs/pricing.md",
            title="Pricing",
            chunk_id="metadata-match",
            metadata={"file_type": "md", "h1": "Pricing", "h2": "FAQ"},
        ),
        score=1.0,
    )

    reranked = KeywordOverlapReranker().rerank(
        query="pricing faq",
        results=[content_only, metadata_match],
        top_k=2,
    )

    assert [result.chunk.chunk_id for result in reranked] == [
        "metadata-match",
        "content-only",
    ]
    assert reranked[0].rerank_score == pytest.approx(1.0)


# 验证交叉编码器候选文本包含结构化元数据。
def test_cross_encoder_reranker_includes_structured_metadata_in_pairs(monkeypatch):
    captured_pairs = []

    # 记录重排文本对并返回固定评分，避免下载真实模型。
    class FakeCrossEncoder:
        # 初始化测试替身的 device、model_name 状态。
        def __init__(self, model_name, device=None):
            self.model_name = model_name
            self.device = device

        # 保存交叉编码器输入文本对，并返回预设得分。
        def predict(self, pairs, show_progress_bar=False, activation_fn=None):
            assert activation_fn(-1.2) == -1.2
            captured_pairs.extend(pairs)
            return [0.42]

    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        types.SimpleNamespace(CrossEncoder=FakeCrossEncoder),
    )
    reranker = CrossEncoderReranker(model_name="fake-reranker", device="cpu")
    result = RetrievalResult(
        chunk=RAGChunk(
            content="The discount rules live here.",
            source="docs/pricing.md",
            title="Pricing",
            chunk_id="pricing-1",
            metadata={
                "file_type": "md",
                "h1": "Pricing",
                "h2": "FAQ",
                "json_path": "$.posts[0].content",
            },
        ),
        score=1.0,
    )

    reranked = reranker.rerank(
        query="pricing faq post content",
        results=[result],
        top_k=1,
    )

    assert reranked[0].rerank_score == pytest.approx(0.42)
    assert "h1: Pricing" in captured_pairs[0][1]
    assert "h2: FAQ" in captured_pairs[0][1]
    assert "json_path: $.posts[0].content" in captured_pairs[0][1]

def test_multimodal_image_loader_extracts_ocr_text(monkeypatch, tmp_path):
    image_path = tmp_path / "pricing.png"
    image_path.write_bytes(b"fake image bytes")

    monkeypatch.setattr(
        loaders,
        "extract_image_text",
        lambda path, provider, ocr_languages: "NimbusCRM pricing screenshot shows a free tier.",
    )

    documents = loaders.load_documents_from_paths(
        [str(image_path)],
        multimodal_enabled=True,
        multimodal_provider="ocr",
        ocr_languages="eng",
    )

    assert len(documents) == 1
    assert "free tier" in documents[0].content
    assert documents[0].metadata["modality"] == "image"
    assert documents[0].metadata["ocr_provider"] == "ocr"


# 验证代码加载时保留语言元数据。
def test_code_file_loader_marks_language_metadata(tmp_path):
    source_path = tmp_path / "auth_service.py"
    write_text_file(
        source_path,
        """
        def authenticate_user(token: str) -> bool:
            return token.startswith("user_")
        """,
    )

    documents = loaders.load_documents_from_paths(
        [str(tmp_path)],
        multimodal_enabled=False,
    )

    assert len(documents) == 1
    assert documents[0].source.endswith("auth_service.py")
    assert documents[0].title == "auth_service.py"
    assert documents[0].metadata["extension"] == ".py"
    assert documents[0].metadata["file_type"] == "code"
    assert documents[0].metadata["language"] == "python"


# 验证文字密集图片优先只使用 OCR。
def test_image_routing_uses_ocr_only_for_text_heavy_images(monkeypatch, tmp_path):
    image_path = tmp_path / "text_heavy.png"
    image_path.write_bytes(b"fake image bytes")
    vision_calls = []

    monkeypatch.setattr(
        loaders,
        "analyze_image_features",
        lambda path: {"edge_density": 0.05, "color_count": 24, "entropy": 3.0},
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "quick_ocr_probe_image_text",
        lambda path, provider, ocr_languages: "Quarterly pricing policy " * 8,
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "extract_image_text",
        lambda path, provider, ocr_languages: "Full OCR text about quarterly pricing policy.",
    )
    monkeypatch.setattr(
        loaders,
        "extract_image_vision_text",
        lambda *args, **kwargs: vision_calls.append(args) or "vision should not run",
        raising=False,
    )

    documents = loaders.load_documents_from_paths(
        [str(image_path)],
        multimodal_enabled=True,
        multimodal_provider="ocr",
        ocr_languages="eng",
        vision_enabled=True,
    )

    assert len(documents) == 1
    assert "Full OCR text" in documents[0].content
    assert "Vision description" not in documents[0].content
    assert documents[0].metadata["image_route"] == "ocr"
    assert vision_calls == []


# 验证图表类图片组合 OCR 与视觉理解。
def test_image_routing_uses_ocr_and_vision_for_diagrams(monkeypatch, tmp_path):
    image_path = tmp_path / "architecture.png"
    image_path.write_bytes(b"fake image bytes")

    monkeypatch.setattr(
        loaders,
        "analyze_image_features",
        lambda path: {"edge_density": 0.22, "color_count": 8, "entropy": 2.6},
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "quick_ocr_probe_image_text",
        lambda path, provider, ocr_languages: "API Gateway",
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "extract_image_text",
        lambda path, provider, ocr_languages: "API Gateway\nWorker\nMilvus",
    )
    monkeypatch.setattr(
        loaders,
        "extract_image_vision_text",
        lambda path, model, prompt, max_tokens: "Architecture diagram showing request flow.",
        raising=False,
    )

    documents = loaders.load_documents_from_paths(
        [str(image_path)],
        multimodal_enabled=True,
        multimodal_provider="ocr",
        ocr_languages="eng",
        vision_enabled=True,
        vision_model="openai:gpt-4.1-mini",
    )

    assert len(documents) == 1
    assert "OCR text:" in documents[0].content
    assert "API Gateway" in documents[0].content
    assert "Vision description:" in documents[0].content
    assert "request flow" in documents[0].content
    assert documents[0].metadata["image_route"] == "ocr_vision"


# 验证照片类图片使用视觉语义提取。
def test_image_routing_uses_vision_only_for_photos(monkeypatch, tmp_path):
    image_path = tmp_path / "scene.jpg"
    image_path.write_bytes(b"fake image bytes")
    ocr_calls = []

    monkeypatch.setattr(
        loaders,
        "analyze_image_features",
        lambda path: {"edge_density": 0.08, "color_count": 192, "entropy": 7.2},
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "quick_ocr_probe_image_text",
        lambda path, provider, ocr_languages: "",
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "extract_image_text",
        lambda *args, **kwargs: ocr_calls.append(args) or "ocr should not run",
    )
    monkeypatch.setattr(
        loaders,
        "extract_image_vision_text",
        lambda path, model, prompt, max_tokens: "Photo of a maintenance team inspecting equipment.",
        raising=False,
    )

    documents = loaders.load_documents_from_paths(
        [str(image_path)],
        multimodal_enabled=True,
        multimodal_provider="ocr",
        ocr_languages="eng",
        vision_enabled=True,
    )

    assert len(documents) == 1
    assert "maintenance team" in documents[0].content
    assert "OCR text:" not in documents[0].content
    assert documents[0].metadata["image_route"] == "vision"
    assert ocr_calls == []


# 验证低信息量图片可以跳过索引。
def test_image_routing_skips_low_information_images(monkeypatch, tmp_path):
    image_path = tmp_path / "blank.png"
    image_path.write_bytes(b"fake image bytes")
    extraction_calls = []

    monkeypatch.setattr(
        loaders,
        "analyze_image_features",
        lambda path: {"edge_density": 0.002, "color_count": 1, "entropy": 0.05},
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "quick_ocr_probe_image_text",
        lambda path, provider, ocr_languages: "",
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "extract_image_text",
        lambda *args, **kwargs: extraction_calls.append("ocr") or "",
    )
    monkeypatch.setattr(
        loaders,
        "extract_image_vision_text",
        lambda *args, **kwargs: extraction_calls.append("vision") or "",
        raising=False,
    )

    documents = loaders.load_documents_from_paths(
        [str(image_path)],
        multimodal_enabled=True,
        multimodal_provider="ocr",
        ocr_languages="eng",
        vision_enabled=True,
    )

    assert documents == []
    assert extraction_calls == []


# 验证本地规则无法确定时调用视觉分类辅助路由。
def test_image_routing_uses_vision_classification_when_rules_are_uncertain(
    monkeypatch,
    tmp_path,
):
    image_path = tmp_path / "uncertain.png"
    image_path.write_bytes(b"fake image bytes")
    classification_calls = []

    monkeypatch.setattr(
        loaders,
        "analyze_image_features",
        lambda path: {"edge_density": 0.11, "color_count": 48, "entropy": 4.2},
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "quick_ocr_probe_image_text",
        lambda path, provider, ocr_languages: "queue",
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "classify_image_with_vision",
        lambda path, model, prompt, max_tokens: classification_calls.append(path) or "ui",
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "extract_image_text",
        lambda path, provider, ocr_languages: "Queue depth: 92",
    )
    monkeypatch.setattr(
        loaders,
        "extract_image_vision_text",
        lambda path, model, prompt, max_tokens: "Monitoring dashboard with queue depth panels.",
        raising=False,
    )

    documents = loaders.load_documents_from_paths(
        [str(image_path)],
        multimodal_enabled=True,
        multimodal_provider="ocr",
        ocr_languages="eng",
        vision_enabled=True,
    )

    assert len(documents) == 1
    assert classification_calls == [image_path.resolve()]
    assert documents[0].metadata["image_route"] == "ocr_vision"
    assert "queue depth panels" in documents[0].content


# 验证视觉模型失败后回退到 OCR。
def test_image_routing_falls_back_to_ocr_when_vision_fails(monkeypatch, tmp_path):
    image_path = tmp_path / "diagram.png"
    image_path.write_bytes(b"fake image bytes")

    monkeypatch.setattr(
        loaders,
        "analyze_image_features",
        lambda path: {"edge_density": 0.24, "color_count": 10, "entropy": 2.8},
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "quick_ocr_probe_image_text",
        lambda path, provider, ocr_languages: "Worker",
        raising=False,
    )
    monkeypatch.setattr(
        loaders,
        "extract_image_text",
        lambda path, provider, ocr_languages: "Worker -> Indexer",
    )

    # 模拟视觉模型不可用，检查 OCR 回退路径。
    def failing_vision(*_args, **_kwargs):
        raise RuntimeError("vision unavailable")

    monkeypatch.setattr(loaders, "extract_image_vision_text", failing_vision, raising=False)

    documents = loaders.load_documents_from_paths(
        [str(image_path)],
        multimodal_enabled=True,
        multimodal_provider="ocr",
        ocr_languages="eng",
        vision_enabled=True,
    )

    assert len(documents) == 1
    assert "Worker -> Indexer" in documents[0].content
    assert documents[0].metadata["image_route"] == "ocr_vision"
    assert documents[0].metadata["vision_error"] == "vision unavailable"


# 验证用户问题图片直接复用视觉内容识别。
def test_query_image_context_reuses_vision_image_bytes(monkeypatch):
    from open_deep_research.rag import query_images
    from open_deep_research.rag.loaders import query_images as query_image_loader

    calls = []

    # 记录图片字节与视觉参数，返回预设图片描述。
    def fake_extract(
        image_bytes,
        *,
        model,
        prompt,
        max_tokens,
        mime_type,
    ):
        calls.append(
            {
                "image_bytes": image_bytes,
                "model": model,
                "prompt": prompt,
                "max_tokens": max_tokens,
                "mime_type": mime_type,
            }
        )
        return "Chart shows conversion drop-off."

    monkeypatch.setattr(
        query_images,
        "extract_image_bytes_vision_text",
        fake_extract,
    )
    monkeypatch.setattr(query_image_loader, "extract_image_bytes_vision_text", fake_extract)

    context = query_images.build_query_image_context(
        [
            HumanMessage(
                content=[
                    {"type": "text", "text": "这张图和知识库里的漏斗指标有什么关系？"},
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": "data:image/png;base64,ZmFrZSBpbWFnZSBieXRlcw=="
                        },
                    },
                ]
            )
        ],
        vision_model="openai:gpt-4.1-mini",
        vision_prompt="Describe the image.",
        vision_max_tokens=512,
        max_images=3,
    )

    assert "User image 1" in context
    assert "Route:" not in context
    assert "Reason:" not in context
    assert "conversion drop-off" in context
    assert calls == [
        {
            "image_bytes": b"fake image bytes",
            "model": "openai:gpt-4.1-mini",
            "prompt": "Describe the image.",
            "max_tokens": 512,
            "mime_type": "image/png",
        }
    ]


# 验证临时图片上下文只追加一次。
def test_enrich_query_images_appends_synthetic_context_once(monkeypatch):
    from open_deep_research.workflow import intake

    calls = []

    # 记录图片上下文构建参数，并返回临时识别内容。
    def fake_context(messages, **kwargs):
        calls.append({"messages": messages, "kwargs": kwargs})
        return "User image 1\nRoute: vision\nVision description:\nUploaded UI screenshot."

    monkeypatch.setattr(
        intake.query_images,
        "build_query_image_context",
        fake_context,
    )

    state = {
        "messages": [
            HumanMessage(
                content=[
                    {"type": "text", "text": "这个截图说明了什么？"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,ZmFrZQ=="},
                    },
                ]
            )
        ]
    }

    message = asyncio.run(intake.enrich_query_images(state["messages"], {}))
    second_result = asyncio.run(
        intake.enrich_query_images([*state["messages"], message], {})
    )

    assert "Recognized image context from the user's question" in message.content
    assert "Uploaded UI screenshot" in message.content
    assert message.additional_kwargs["rag_query_image_context"] is True
    assert second_result is None
    assert len(calls) == 1



# 验证分块 ID 稳定且来源元数据不丢失。
def test_split_documents_creates_chunk_ids_and_preserves_metadata():
    document = RAGDocument(
        content=(
            "Atlas Launch requires quarterly risk reviews.\n\n"
            "The release process includes two approvals, a rollback plan, and a release note. "
            * 8
        ),
        source="memory://atlas",
        title="Atlas handbook",
        metadata={"team": "atlas"},
    )

    chunks = split_documents([document], chunk_size=120, chunk_overlap=20)

    assert len(chunks) >= 2
    assert all(chunk.chunk_id for chunk in chunks)
    assert all(chunk.source == "memory://atlas" for chunk in chunks)
    assert all(chunk.metadata["team"] == "atlas" for chunk in chunks)
    assert all("line_start" in chunk.metadata for chunk in chunks)
    assert all("heading_path" in chunk.metadata for chunk in chunks)
    assert all(len(chunk.content) <= 120 for chunk in chunks)


# 验证纯文本按递归字符边界切块。
def test_split_documents_uses_recursive_character_boundaries():
    document = RAGDocument(
        content=(
            "Alpha sentence one. Beta sentence two. "
            "Gamma sentence three. Delta sentence four."
        ),
        source="data/knowledge/sentences.md",
        title="Sentences",
    )

    chunks = split_documents([document], chunk_size=35, chunk_overlap=8)

    assert [chunk.content for chunk in chunks] == [
        "Alpha sentence one.",
        "Beta sentence two.",
        "Gamma sentence three.",
        "Delta sentence four.",
    ]
    assert [chunk.metadata["char_start"] for chunk in chunks] == [0, 20, 39, 61]


# 验证 Markdown 切块保留标题结构且不跨章节混合。
def test_split_documents_splits_markdown_by_headers_without_crossing_sections():
    document = RAGDocument(
        content=textwrap.dedent(
            """
            # Product Guide

            Intro overview belongs only to the product guide.

            ## Auth

            Auth overview belongs only to auth.

            ### Login

            Login details stay under the login section.

            ## Billing

            Billing details stay under the billing section.
            """
        ).strip(),
        source="data/knowledge/product.md",
        title="Product Guide",
        metadata={"extension": ".md", "path": "data/knowledge/product.md"},
    )

    chunks = split_documents([document], chunk_size=80, chunk_overlap=10)
    login_chunks = [
        chunk for chunk in chunks if chunk.metadata.get("h3") == "Login"
    ]
    billing_chunks = [
        chunk for chunk in chunks if chunk.metadata.get("h2") == "Billing"
    ]

    assert login_chunks
    assert billing_chunks
    assert login_chunks[0].metadata["h1"] == "Product Guide"
    assert login_chunks[0].metadata["h2"] == "Auth"
    assert login_chunks[0].metadata["file_type"] == "markdown"
    assert all("Billing details" not in chunk.content for chunk in login_chunks)
    assert all("Login details" not in chunk.content for chunk in billing_chunks)
    assert all("char_start" in chunk.metadata for chunk in chunks)
    assert all("char_end" in chunk.metadata for chunk in chunks)


# 验证 JSON 条目保持字段上下文，超长字段单独拆分。
def test_split_documents_groups_json_item_context_and_splits_long_fields():
    long_text = " ".join(f"alpha-{index}" for index in range(80))
    document = RAGDocument(
        content=json.dumps(
            {
                "posts": [
                    {"title": "First item title", "content": long_text},
                    {"title": "Second item title", "published": True},
                ],
                "count": 2,
            },
            ensure_ascii=False,
        ),
        source="data/knowledge/posts.json",
        title="Posts",
        metadata={"extension": ".json", "path": "data/knowledge/posts.json"},
    )

    chunks = split_documents([document], chunk_size=80, chunk_overlap=10)
    by_path = {}
    for chunk in chunks:
        by_path.setdefault(chunk.metadata.get("json_path"), []).append(chunk)

    assert "$.posts[0]" in by_path
    assert "$.posts[1]" in by_path
    assert "$.count" in by_path
    assert len(by_path["$.posts[0]"]) > 1
    assert all(
        chunk.metadata["primary_json_path"] == "$.posts[0].content"
        for chunk in by_path["$.posts[0]"]
    )
    assert all(
        chunk.metadata["field_paths"] == ["$.posts[0].title", "$.posts[0].content"]
        for chunk in by_path["$.posts[0]"]
    )
    assert all("title: First item title" in chunk.content for chunk in by_path["$.posts[0]"])
    assert any("content:" in chunk.content for chunk in by_path["$.posts[0]"])
    assert by_path["$.posts[1]"][0].metadata["field_paths"] == [
        "$.posts[1].title",
        "$.posts[1].published",
    ]
    assert "title: Second item title" in by_path["$.posts[1]"][0].content
    assert "published: true" in by_path["$.posts[1]"][0].content
    assert by_path["$.count"][0].content == "count: 2"
    assert all(chunk.metadata["file_type"] == "json" for chunk in chunks)
    assert all(
        "Second item title" not in chunk.content
        for chunk in by_path["$.posts[0]"]
    )


# 验证 JSON 标量数组元素不会错误合并。
def test_split_documents_keeps_json_scalar_array_items_separate():
    document = RAGDocument(
        content=json.dumps({"tags": ["alpha", "beta"]}, ensure_ascii=False),
        source="data/knowledge/tags.json",
        title="Tags",
        metadata={"extension": ".json", "path": "data/knowledge/tags.json"},
    )

    chunks = split_documents([document], chunk_size=80, chunk_overlap=10)
    by_path = {chunk.metadata.get("json_path"): chunk for chunk in chunks}

    assert by_path["$.tags[0]"].content == "[0]: alpha"
    assert by_path["$.tags[1]"].content == "[1]: beta"


# 验证中文边界、重叠内容和文本元数据都被保留。
def test_split_documents_keeps_text_metadata_chinese_boundaries_and_overlap():
    document = RAGDocument(
        content=(
            "第一句说明甲。第二句说明乙？"
            + "连续文本" * 30
            + "，最后一句收尾。"
        ),
        source="data/knowledge/notes.txt",
        title="Notes",
        metadata={"extension": ".txt", "path": "data/knowledge/notes.txt"},
    )

    chunks = split_documents([document], chunk_size=35, chunk_overlap=8)

    assert len(chunks) > 2
    assert all(len(chunk.content) <= 35 for chunk in chunks)
    assert all(chunk.metadata["file_type"] == "text" for chunk in chunks)
    assert all(chunk.metadata["source"] == "data/knowledge/notes.txt" for chunk in chunks)
    assert any(chunk.content.endswith(("。", "？")) for chunk in chunks)
    assert any(
        chunks[index].metadata["char_start"] < chunks[index - 1].metadata["char_end"]
        for index in range(1, len(chunks))
    )


# 验证代码使用对应语言的递归分块器。
def test_split_documents_uses_recursive_language_splitter_for_code(monkeypatch):
    calls = []
    original_from_language = rag_splitter.RecursiveCharacterTextSplitter.from_language

    # 记录语言分块器参数后委托原实现。
    def recording_from_language(language, **kwargs):
        calls.append((language, kwargs))
        return original_from_language(language=language, **kwargs)

    monkeypatch.setattr(
        rag_splitter.RecursiveCharacterTextSplitter,
        "from_language",
        staticmethod(recording_from_language),
    )
    document = RAGDocument(
        content=textwrap.dedent(
            """
            import hashlib

            def authenticate_user(token: str) -> bool:
                digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
                return digest.startswith("00")

            def rotate_api_key(user_id: str) -> str:
                return f"rotated-{user_id}"
            """
        ).strip(),
        source="data/knowledge/auth_service.py",
        title="auth_service.py",
        metadata={
            "extension": ".py",
            "file_type": "code",
            "language": "python",
        },
    )

    chunks = split_documents([document], chunk_size=120, chunk_overlap=10)

    assert calls
    assert calls[0][0] == Language.PYTHON
    assert calls[0][1]["chunk_size"] == 120
    assert calls[0][1]["chunk_overlap"] == 10
    assert all(chunk.metadata["file_type"] == "code" for chunk in chunks)
    assert all(chunk.metadata["language"] == "python" for chunk in chunks)
    assert all("line_start" in chunk.metadata for chunk in chunks)
    assert any("def authenticate_user" in chunk.content for chunk in chunks)


# 验证 JSON 加载保留原始结构供后续分块。
@pytest.mark.parametrize("json_text_fields", [None, ["faq.answer"], ["faq[0].answer"]])
def test_knowledge_json_loader_preserves_raw_json_for_structured_split(
    tmp_path, json_text_fields
):
    json_path = tmp_path / "faq.json"
    json_path.write_text(
        json.dumps(
            {"faq": [{"question": "How many approvals?", "answer": "Two approvals."}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    documents = loaders.load_documents_from_paths(
        [str(json_path)], json_text_fields=json_text_fields
    )
    chunks = split_documents(documents, chunk_size=120, chunk_overlap=10)

    assert documents[0].content == json_path.read_text(encoding="utf-8")
    assert any(
        "$.faq[0].answer" in chunk.metadata.get("field_paths", [])
        for chunk in chunks
    )
    if json_text_fields:
        assert documents[0].metadata["json_text_fields"] == json_text_fields
        assert all("question:" not in chunk.content for chunk in chunks)


# 验证分块附带来源权威性与状态信息。
def test_split_documents_marks_source_authority_metadata():
    documents = [
        RAGDocument(
            content="# Atlas Handbook\n\nCurrent release policy.",
            source="C:/repo/data/knowledge/team_handbook.md",
            title="Atlas handbook",
        ),
        RAGDocument(
            content="# Atlas Handbook\n\n## Deprecated guidance archive\n\nOld release policy.",
            source="C:/repo/data/knowledge/team_handbook.md",
            title="Atlas handbook",
        ),
        RAGDocument(
            content="# Atlas Launch Misleading Archive\n\n1. [deprecated] Wrong rule.",
            source="C:/repo/data/knowledge/misleading_archive.md",
            title="Misleading archive",
        ),
    ]

    chunks = split_documents(documents, chunk_size=300, chunk_overlap=20)

    assert chunks[0].metadata["source_status"] == "authoritative"
    assert chunks[0].metadata["authority_weight"] == 1.0
    assert chunks[1].metadata["source_status"] == "deprecated"
    assert chunks[1].metadata["authority_score_penalty"] < 0
    assert chunks[2].metadata["source_status"] == "misleading"
    assert chunks[2].metadata["authority_score_penalty"] < chunks[1].metadata["authority_score_penalty"]


# 验证低可信或误导来源在重排后降权。
def test_authority_adjustment_downranks_misleading_rerank_hits():
    authoritative = RAGChunk(
        content="Current rule: rollback owners stay online until verification completes.",
        source="runbook.txt",
        title="Runbook",
        chunk_id="auth",
        metadata={"source_status": "authoritative", "authority_score_penalty": 0.0},
    )
    misleading = RAGChunk(
        content="Misleading archive repeats the same rollback owner terms.",
        source="misleading_archive.md",
        title="Archive",
        chunk_id="misleading",
        metadata={"source_status": "misleading", "authority_score_penalty": -8.0},
    )
    results = [
        RetrievalResult(
            chunk=misleading,
            score=0.9,
            vector_score=0.9,
            rerank_score=8.0,
        ),
        RetrievalResult(
            chunk=authoritative,
            score=0.4,
            vector_score=0.4,
            rerank_score=4.0,
        ),
    ]

    adjusted = apply_authority_adjustment(results)

    assert [result.chunk.chunk_id for result in adjusted] == ["auth", "misleading"]
    assert adjusted[0].score == pytest.approx(4.0)
    assert adjusted[1].score == pytest.approx(0.0)
    assert adjusted[1].chunk.metadata["authority_adjusted_score"] == pytest.approx(0.0)


def test_cross_encoder_authority_penalty_remains_on_the_existing_scale():
    penalized = RetrievalResult(
        chunk=RAGChunk(
            chunk_id="penalized", source="old.md",
            content="Older material about the same product.",
            metadata={"authority_score_penalty": -4.0},
        ),
        score=0.2,
        rerank_score=7.0,
    )
    preferred = RetrievalResult(
        chunk=RAGChunk(chunk_id="preferred", source="notice.md", content="Current product notice."),
        score=0.1,
        rerank_score=1.9,
    )

    first, second = apply_authority_adjustment([penalized, preferred], scores_are_logits=True)

    assert first.chunk.chunk_id == "preferred" and first.score == pytest.approx(0.86989, abs=1e-5)
    assert second.chunk.chunk_id == "penalized" and second.score == pytest.approx(-3.00091, abs=1e-5)
    assert (first.rerank_score, second.rerank_score) == (1.9, 7.0)


# 验证不可信候选不会进入最终回答上下文。
def test_authority_filter_blocks_misleading_final_context():
    pipeline = object.__new__(RAGPipeline)
    pipeline.config = types.SimpleNamespace(authority_rerank_enabled=True)
    authoritative = RetrievalResult(
        chunk=RAGChunk(
            content="Current release policy.",
            source="runbook.txt",
            title="Runbook",
            chunk_id="auth",
            metadata={"source_status": "authoritative"},
        ),
        score=1.0,
        rerank_score=1.0,
    )
    misleading = RetrievalResult(
        chunk=RAGChunk(
            content="Wrong release policy.",
            source="misleading_archive.md",
            title="Archive",
            chunk_id="misleading",
            metadata={"source_status": "misleading"},
        ),
        score=10.0,
        rerank_score=10.0,
    )

    filtered = pipeline._filter_results([misleading, authoritative])

    assert [result.chunk.chunk_id for result in filtered] == ["auth"]


# 验证本地知识查询返回相关证据及引用。
@pytest.mark.integration
def test_rag_pipeline_retrieves_relevant_local_context(tmp_path):
    write_text_file(
        tmp_path / "handbook.md",
        """
        # Atlas Launch Handbook

        Atlas Launch requires quarterly risk reviews and two approvals before production releases.
        """,
    )
    write_text_file(
        tmp_path / "notes.txt",
        """
        The cafeteria serves noodles on Tuesdays.
        """,
    )

    pipeline = RAGPipeline(
        RAGPipelineConfig(
            knowledge_base_paths=[str(tmp_path)],
            chunk_size=180,
            chunk_overlap=20,
            top_k=2,
            rerank_top_n=3,
            embedding_provider="sentence_transformers",
            vectorstore_provider="memory",
            reranker_provider="simple",
        )
    )

    result = pipeline.query("Which team requires quarterly risk reviews before releases?")

    assert result.citations
    assert "quarterly risk reviews" in result.context.lower()
    assert any("handbook.md" in citation.source for citation in result.citations)


# 验证代码文件可加载并被本地检索命中。
def test_rag_pipeline_retrieves_code_file_context(tmp_path):
    write_text_file(
        tmp_path / "auth_service.py",
        """
        def authenticate_user(token: str) -> bool:
            if not token.startswith("user_"):
                return False
            return validate_token_signature(token)


        def validate_token_signature(token: str) -> bool:
            return token.endswith("_signed")
        """,
    )

    pipeline = RAGPipeline(
        RAGPipelineConfig(
            knowledge_base_paths=[str(tmp_path)],
            chunk_size=220,
            chunk_overlap=20,
            top_k=2,
            rerank_top_n=3,
            embedding_provider="hash",
            vectorstore_provider="memory",
            reranker_provider="simple",
            multimodal_enabled=False,
            vision_enabled=False,
        )
    )

    result = pipeline.query("Where is authenticate_user token signature checked?")

    assert result.citations
    assert "authenticate_user" in result.context
    assert "validate_token_signature" in result.context
    assert any("auth_service.py" in citation.source for citation in result.citations)


# 验证嵌入、召回与重排均使用 Agent 提供的查询。
def test_rag_pipeline_uses_the_supplied_query_at_every_stage():
    chunk = RAGChunk(
        content="Milvus Lite stores the vector index under data/indexes/rag.",
        source="data/knowledge/rag.md",
        title="RAG Notes",
        chunk_id="chunk-1",
        metadata={"source": "data/knowledge/rag.md"},
    )
    retrieval_result = RetrievalResult(chunk=chunk, score=0.5, vector_score=0.5)
    calls = {}

    # 记录实际嵌入查询，返回固定向量。
    class FakeEmbeddingBackend:
        # 保存传入的查询文本并返回测试向量。
        def embed_query(self, text):
            calls["embedded_query"] = text
            return [1.0]

    # 提供预设候选结果，隔离真实检索后端。
    class FakeRetriever:
        # 返回预设检索候选，供漏召诊断检查。
        def retrieve(self, *, query, query_vector, top_k, keyword_top_k):
            calls["retriever_query"] = query
            calls["query_vector"] = query_vector
            return [retrieval_result]

    # 提供可控候选排序结果，隔离真实重排模型。
    class FakeReranker:
        # 返回测试所需的候选顺序和评分。
        def rerank(self, query, results, top_k):
            calls["reranker_query"] = query
            return [
                item.model_copy(update={"rerank_score": 1.0})
                for item in results
            ]

    pipeline = RAGPipeline(
        RAGPipelineConfig(
            knowledge_base_paths=[],
            embedding_provider="hash",
            vectorstore_provider="memory",
            reranker_provider="simple",
            authority_rerank_enabled=False,
        )
    )
    pipeline.indexer.ensure_ready = lambda force=False: None
    pipeline.indexer.documents = [
        RAGDocument(
            content=chunk.content,
            source=chunk.source,
            title=chunk.title,
            metadata={},
        )
    ]
    pipeline.indexer.chunks = [chunk]
    pipeline.indexer.embedding_backend = FakeEmbeddingBackend()
    pipeline.indexer.retriever = FakeRetriever()
    pipeline.reranker = FakeReranker()

    answer = pipeline.query("Milvus vector index path")

    assert answer.query == "Milvus vector index path"
    assert calls["embedded_query"] == "Milvus vector index path"
    assert calls["retriever_query"] == "Milvus vector index path"
    assert calls["reranker_query"] == "Milvus vector index path"


def test_relevance_gate_drops_negative_rerank_even_with_keyword_support():
    pipeline = RAGPipeline(RAGPipelineConfig(
        embedding_provider="hash", vectorstore_provider="memory", reranker_provider="simple",
    ))
    chunk = RAGChunk(chunk_id="recall", source="manual.md", content="Different product")
    weak = RetrievalResult(chunk=chunk, score=0.9, keyword_score=2.0, rerank_score=-1.0)
    semantic = weak.model_copy(update={"score": 0.01, "keyword_score": None, "rerank_score": 1.0})
    assert pipeline._filter_results([weak, semantic]) == [semantic]
    weak_dense = weak.model_copy(update={"vector_score": 0.2, "keyword_score": None, "rerank_score": None})
    assert pipeline._filter_results([weak_dense]) == []


def test_rag_merges_relevant_passages_and_returns_short_document_with_locators():
    lead = "明确批次编号和召回时间。\n"
    detail = "召回从 11 月 29 日开始。过渡期间保留受理凭证。"
    short = RAGDocument(content=lead + detail, source="notice.md", title="召回通知")
    long = RAGDocument(
        content=("其他背景。" * 520) + "\n" + lead + detail + ("附录。" * 520),
        source="manual.pdf#page=3",
        title="执行手册",
        metadata={"page_number": 3},
    )
    start = long.content.index(lead)

    def hit(doc, index, key, loc, content):
        return RetrievalResult(
            chunk=RAGChunk(
                source=doc.source, title=doc.title, chunk_id=key, content=content,
                metadata={
                    **doc.metadata, "document_index": index, "char_start": loc,
                    "char_end": loc + len(content), "line_start": 2, "line_end": 3,
                },
            ),
            score=1,
        )

    left = hit(long, 1, "left", start, lead + detail[:19])
    right = hit(long, 1, "right", start + len(lead), detail)
    duplicate = left.model_copy(update={"chunk": left.chunk.model_copy(update={"chunk_id": "copy"})})
    only_short_hit = hit(short, 0, "short", 0, lead.strip())
    answer = build_answer_ready_context(
        "召回", [left, duplicate, only_short_hit, right], documents=[short, long], top_k=2,
    )
    manual, notice = answer.citations
    assert manual.excerpt == lead + detail
    assert manual.metadata["chunk_ids"] == ["left", "right"]
    assert "page=3" in answer.context and "lines=2-3" in answer.context
    assert notice.excerpt == short.content and notice.source == "notice.md"
    assert [row.chunk.chunk_id for row in answer.matched_chunks] == ["left", "short", "right"]


# 验证空知识源可以安全初始化和查询。
@pytest.mark.integration
def test_rag_pipeline_handles_empty_documents(tmp_path):
    write_text_file(tmp_path / "empty.md", "")

    pipeline = RAGPipeline(
        RAGPipelineConfig(
            knowledge_base_paths=[str(tmp_path)],
            chunk_size=100,
            chunk_overlap=10,
            embedding_provider="sentence_transformers",
            vectorstore_provider="memory",
            reranker_provider="simple",
        )
    )

    result = pipeline.query("anything")

    assert "No local RAG documents or memory records were loaded" in result.context
    assert result.citations == []


# 验证无召回结果时返回合法空上下文。
@pytest.mark.integration
def test_rag_pipeline_handles_empty_results(tmp_path):
    write_text_file(
        tmp_path / "policy.txt",
        """
        Budget approvals are reviewed by the finance committee every month.
        """,
    )

    pipeline = RAGPipeline(
        RAGPipelineConfig(
            knowledge_base_paths=[str(tmp_path)],
            chunk_size=140,
            chunk_overlap=10,
            top_k=2,
            rerank_top_n=3,
            embedding_provider="sentence_transformers",
            vectorstore_provider="memory",
            reranker_provider="simple",
        )
    )

    result = pipeline.query("quantum entanglement experiment schedule")

    assert "No relevant local knowledge base results were found" in result.context
    assert result.citations == []

def test_rag_index_id_stays_stable_when_file_changes(tmp_path):
    document_path = tmp_path / "policy.txt"
    write_text_file(document_path, "first policy")
    config = RAGPipelineConfig(
        knowledge_base_paths=[str(tmp_path)],
        embedding_provider="sentence_transformers",
        vectorstore_provider="memory",
        reranker_provider="simple",
    )

    first_index_id = build_rag_index_id(config)
    write_text_file(document_path, "changed policy")
    second_index_id = build_rag_index_id(config)

    assert first_index_id == second_index_id


# 验证文件修改触发原索引刷新而非创建新索引身份。
@pytest.mark.integration
def test_pipeline_refreshes_same_index_when_file_changes(tmp_path):
    document_path = tmp_path / "policy.txt"
    write_text_file(document_path, "first policy requires alpha review")
    pipeline = RAGPipeline(
        RAGPipelineConfig(
            knowledge_base_paths=[str(tmp_path)],
            embedding_provider="sentence_transformers",
            vectorstore_provider="memory",
            reranker_provider="simple",
            top_k=1,
        )
    )

    first_result = pipeline.query("alpha review")
    write_text_file(document_path, "changed policy requires beta review")
    second_result = pipeline.query("beta review")

    assert "alpha review" in first_result.context
    assert "beta review" in second_result.context


def test_rag_index_id_changes_for_vision_extraction_settings():
    base_config = RAGPipelineConfig(
        knowledge_base_paths=["data/knowledge"],
        embedding_provider="sentence_transformers",
        vectorstore_provider="memory",
        reranker_provider="simple",
    )
    changed_model_config = base_config.model_copy(
        update={"vision_model": "openai:gpt-4.1"}
    )
    changed_prompt_config = base_config.model_copy(
        update={"vision_prompt": "Describe charts and UI only."}
    )

    assert build_rag_index_id(base_config) != build_rag_index_id(changed_model_config)
    assert build_rag_index_id(base_config) != build_rag_index_id(changed_prompt_config)


# 验证混合模式同时提供网页与 RAG 检索工具。
def test_hybrid_mode_exposes_web_and_rag_tools(tmp_path):
    write_text_file(
        tmp_path / "handbook.md",
        """
        Atlas Launch requires quarterly risk reviews.
        """,
    )

    hybrid_tools = asyncio.run(
        get_all_tools(
            {
                "configurable": {
                    "search_api": "tavily",
                    "rag_enabled": True,
                    "retrieval_mode": "hybrid",
                    "rag_knowledge_base_paths": [str(tmp_path)],
                    "rag_embedding_provider": "sentence_transformers",
                    "rag_vectorstore_provider": "memory",
                    "rag_reranker_provider": "simple",
                }
            }
        )
    )
    hybrid_names = [
        tool.name if hasattr(tool, "name") else tool.get("name", "web_search")
        for tool in hybrid_tools
    ]

    rag_only_tools = asyncio.run(
        get_all_tools(
            {
                "configurable": {
                    "search_api": "tavily",
                    "rag_enabled": True,
                    "retrieval_mode": "rag_only",
                    "rag_knowledge_base_paths": [str(tmp_path)],
                    "rag_embedding_provider": "sentence_transformers",
                    "rag_vectorstore_provider": "memory",
                    "rag_reranker_provider": "simple",
                }
            }
        )
    )
    rag_only_names = [
        tool.name if hasattr(tool, "name") else tool.get("name", "web_search")
        for tool in rag_only_tools
    ]

    assert "web_search" in hybrid_names
    assert "rag_search" in hybrid_names
    assert "rag_search" in rag_only_names
    assert "web_search" not in rag_only_names


# 验证启用预算时仍正确装配混合检索工具。
def test_hybrid_mode_with_budget_exposes_web_and_rag_tools(tmp_path):
    write_text_file(
        tmp_path / "handbook.md",
        """
        Atlas Launch requires quarterly risk reviews.
        """,
    )

    tools = asyncio.run(
        get_all_tools(
            {
                "configurable": {
                    "search_api": "tavily",
                    "rag_enabled": True,
                    "retrieval_mode": "hybrid",
                    "rag_knowledge_base_paths": [str(tmp_path)],
                    "rag_embedding_provider": "sentence_transformers",
                    "rag_vectorstore_provider": "memory",
                    "rag_reranker_provider": "simple",
                    "budget_enabled": True,
                    "max_tool_calls": 4,
                    "max_search_calls": 4,
                }
            }
        )
    )
    tool_names = [
        tool.name if hasattr(tool, "name") else tool.get("name", "web_search")
        for tool in tools
    ]

    assert "web_search" in tool_names
    assert "rag_search" in tool_names
