"""FinRAG 配置。

设计说明：
- 所有配置走环境变量（pydantic-settings，大小写不敏感），.env 仅本地开发用
- embedding 维度是运行期常量：换模型必须同步改 dim，否则 pgvector 建列会错。
  用 dim_from_model 在启动时校验，避免"模型换了维度没换"的静默错误
- pg_dsn 默认指向 localhost 开发实例；容器内部署由 compose 注入服务名
"""
from functools import lru_cache
from typing import Literal, Self
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "dev"
    log_level: str = "INFO"

    # ---- PostgreSQL（pgvector）----
    pg_dsn: str = Field(
        default="postgresql://postgres:postgres@localhost:5433/finrag"
    )
    # 评测专用库（FR-2）：默认由 pg_dsn 派生 <db>_eval，评测只 TRUNCATE 这里，
    # 绝不再动开发库 rag.documents。显式设置 EVAL_PG_DSN 可覆盖。
    eval_pg_dsn: str = ""
    pg_pool_min: int = 2
    pg_pool_max: int = 10

    @property
    def resolved_eval_dsn(self) -> str:
        if self.eval_pg_dsn:
            return self.eval_pg_dsn
        parts = urlsplit(self.pg_dsn)
        db = (parts.path or "/finrag").lstrip("/") or "finrag"
        return urlunsplit(parts._replace(path="/" + db + "_eval"))

    # ---- Embedding ----
    # bge-small-zh-v1.5：本地 ONNX 推理，中文金融语料够用，维度 512
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    embedding_dim: int = Field(default=512, gt=0)
    embedding_backend: Literal["fastembed", "bge_m3"] = "fastembed"
    embedding_device: str = "auto"
    embedding_fp16: bool = True
    embedding_batch_size: int = Field(default=64, gt=0)
    lexical_mode: Literal["bm25", "bge_m3_sparse"] = "bm25"
    rerank_backend: Literal["auto", "flag", "fastembed"] = "auto"
    # mock 模式：确定性哈希向量，CI 不依赖模型下载，向量不可复现换真模型
    embedding_mode: str = "local"  # local | mock

    # ---- 分块 ----
    chunk_max_chars: int = 600     # 单块字符上限（中文约 300-400 字）
    chunk_overlap_chars: int = 60  # 相邻块重叠，缓解边界切断
    scanned_render_dpi: int = Field(default=200, ge=72, le=600)

    # ---- 检索 ----
    retrieve_top_k: int = 8
    max_context_chars: int = Field(default=12000, ge=1)
    max_chunk_chars_in_prompt: int = Field(default=3000, ge=1)
    # FR-6 融合策略：minmax（当前默认）/ rrf / rrf_rerank
    fusion_strategy: str = "minmax"
    rerank_model: str = "BAAI/bge-reranker-base"
    rerank_candidates: int = 20
    # FR-5：ONNX 查询推理是否放线程池。默认开；保留开关用于压测 A/B
    # （关掉即旧行为：同步推理阻塞事件循环，并发 P95 会明显恶化）
    embed_in_thread: bool = True
    # 融合权重：向量路管语义相关，关键词路管实体精确。初始 6:4，
    # D6 评测数据说话后调（mock 模式向量是噪声，自动降为 0——见 retrieve.py）
    vector_weight: float = 0.6
    keyword_weight: float = 0.4        # 关键词路权重（向量 0.6 : 0.4）
    retrieve_keyword_k: int = 4    # 关键词召回条数（并数去重后重排）

    # ---- 引用校验（D5）----

    # ---- LLM ----
    # mock：规则假模型（CI/无 key 可复现，含幻觉型威胁模拟）
    # real：OpenAI 兼容协议，DeepSeek/Qwen 换 base_url + key 即切
    llm_mode: str = "mock"
    llm_base_url: str = "https://api.deepseek.com"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_review_model: str = ""
    review_short_timeout: float = 8
    review_long_timeout: float = 12
    review_total_timeout: float = 20
    llm_prompt_usd_per_million: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    llm_completion_usd_per_million: float = Field(default=0.0, ge=0, allow_inf_nan=False)

    # ---- Redis / API 安全（FR-8）----
    redis_url: str = "redis://localhost:6379/0"
    api_keys: str = "dev-key-001"          # 逗号分隔白名单；空 = 不鉴权（仅本地）
    rate_limit_per_min: int = 20           # 每 key 每分钟令牌数（Lua 原子桶）
    # CORS 收紧到前端源：dev 是 Vite 5173；生产由 CORS_ORIGINS 覆盖
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # ---- Langfuse 可观测（留空自动降级为本地日志）----
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "https://us.cloud.langfuse.com"

    @model_validator(mode="after")
    def validate_retrieval(self) -> Self:
        if (self.embedding_mode == "local" and self.lexical_mode == "bge_m3_sparse"
                and self.embedding_backend != "bge_m3"):
            raise ValueError("bge_m3_sparse requires EMBEDDING_BACKEND=bge_m3 in local mode")
        return self

    @property
    def api_key_set(self) -> set[str]:
        return {k.strip() for k in self.api_keys.split(",") if k.strip()}

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def langfuse_enabled(self) -> bool:
        return bool(self.langfuse_public_key and self.langfuse_secret_key)


@lru_cache
def get_settings() -> Settings:
    return Settings()
