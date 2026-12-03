"""EmbeddingClient —— KB 向量化抽象层。

设计：所有 KB embedding 走这个抽象，provider 可换不动调用方。

默认 ONNX CPU 后端（384 维），依赖随基础包安装。资产显式安装：
`python -m core.embedding_assets`，约 487 MB。查询不下载模型。
缺少资产时，调用方保留词项检索并返回降级状态。
可显式选 sentence-transformers；模型/模板/修订变化使索引失效。
"""
from __future__ import annotations

import logging
import hashlib
import json
import os
from pathlib import Path
from abc import ABC, abstractmethod
from functools import lru_cache
from typing import Any

import numpy as np

# huggingface `tokenizers`（sentence-transformers 的依赖）会在首次用到时起一个
# 并行线程池；这个模块加载完模型后，进程里几乎必然会再 fork/spawn 子进程
# （run_bash / execute_python / compile_latex 等工具），tokenizers 检测到
# "线程池活跃时被 fork" 会打印一遍警告防死锁——不是错误，但**每次 fork 都打
# 一遍**，chat.py 一个 session 里刷屏好几次。官方文档写的解法就是这行：在
# sentence_transformers 真正被 import 之前（见下面 SentenceTransformersClient
# 里的懒加载）把并行关掉，连触发条件都不成立，不是"抑制警告"，是从根上不让
# 它需要警告。放在这个模块（不是各个 CLI 入口分别设）——这是仓库里唯一
# import sentence_transformers 的地方，任何调用路径最终都会先跑到这行。
# setdefault：不覆盖用户自己显式设置的值（真想要并行可以自己设 =true）。
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

log = logging.getLogger("embeddings")


# ── EmbeddingClient 抽象 ────────────────────────────────────────────────────

class EmbeddingClient(ABC):
    """嵌入提供方的统一接口。

    实现要求：
      - embed(texts) 返 (N, dim) float32 ndarray，每行 L2 归一化（cosine 直算）
      - dim 是常量（同一 model 期间不变）
      - model_id 是稳定字符串，决定 manifest signature
    """
    model_id: str
    dim: int

    @abstractmethod
    def embed(self, texts: list[str]) -> np.ndarray:
        """批量嵌入。空 list 返 shape (0, dim) 空矩阵。"""
        ...

    def embed_one(self, text: str) -> np.ndarray:
        """单条便捷方法。返 (dim,) 1-D 向量。"""
        return self.embed([text])[0]

    def embed_query(self, text: str) -> np.ndarray:
        return self.embed_one(text)


# ── 默认：sentence-transformers 本地 ────────────────────────────────────────

DEFAULT_MODEL = os.getenv(
    "HARNESS_EMBEDDING_MODEL",
    "intfloat/multilingual-e5-small",
)


class SentenceTransformersClient(EmbeddingClient):
    """本地 sentence-transformers CPU/GPU 推理。

    懒加载：首次 embed 时才 load model（避免 import 时阻塞 / 自动测试时绕过）。
    模型缓存在 `~/.cache/huggingface/`，首次下载 ~120MB（multilingual-e5-small）。

    e5 系列要求 query / passage 加 prefix —— 但我们 KB dedup 是 symmetric 比较
    （claim vs claim），不区分 query/passage，统一用 'passage: ' prefix。
    """

    def __init__(self, model_name: str = DEFAULT_MODEL) -> None:
        self.model_name = model_name
        self.model_id = f"st:{model_name}"
        self._model = None
        self._dim: int | None = None

    @property
    def dim(self) -> int:  # type: ignore[override]
        if self._dim is None:
            self._ensure_loaded()
        return self._dim  # type: ignore[return-value]

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore
        except ImportError as e:
            raise RuntimeError(
                "sentence-transformers 未安装（v0.x 起为 optional dependency）。\n"
                "修法 1（推荐，本仓库 root 跑）：\n"
                "    pip install -e \".[embeddings]\"\n"
                "修法 2：\n"
                "    pip install sentence-transformers\n"
                "或临时跳过 KB semantic dedup：\n"
                "    export HARNESS_DISABLE_SEMANTIC_DEDUP=1"
            ) from e
        log.info("Loading embedding model %s (lazy)...", self.model_name)
        try:
            self._model = SentenceTransformer(self.model_name)
        except Exception as e:
            raise RuntimeError(
                f"加载 embedding model {self.model_name!r} 失败：{type(e).__name__}: {e}\n\n"
                "可能原因：\n"
                "  1. 模型未下载且网络不通 —— 跑 `bash scripts/install_embedding_model.sh` 预下载\n"
                "     中国大陆慢：脚本已自动设 HF mirror（hf-mirror.com）\n"
                "  2. 离线 GPU server —— 在有网机器跑脚本，然后拷 `~/.cache/huggingface/`\n"
                "     到目标机，设 `HF_HOME=<拷过来的路径>` 指向它\n"
                "  3. 模型名错 —— 检查 `HARNESS_EMBEDDING_MODEL` env var\n"
                "  4. 临时绕过：`export HARNESS_DISABLE_SEMANTIC_DEDUP=1`（KB 仍可用，"
                "只是退到 substring 匹配）"
            ) from e
        # 探维度
        probe = self._model.encode(["probe"], show_progress_bar=False)
        self._dim = int(probe.shape[1])
        log.info("Model loaded: dim=%d", self._dim)

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        self._ensure_loaded()
        # e5 prefix（symmetric 任务用 passage:）
        prefixed = [f"passage: {t}" for t in texts]
        emb = self._model.encode(  # type: ignore[union-attr]
            prefixed,
            show_progress_bar=False,
            normalize_embeddings=True,         # L2 归一化，cosine = 点积
            convert_to_numpy=True,
        )
        return emb.astype(np.float32)

    def embed_query(self, text):
        self._ensure_loaded()
        return self._model.encode([f"query: {text}"], show_progress_bar=False,
                                  normalize_embeddings=True, convert_to_numpy=True)[0].astype(np.float32)


class OnnxEmbeddingClient(EmbeddingClient):
    """Local E5 inference without PyTorch; assets are installed explicitly.

    Uses the official tokenizer, attention-mask mean pooling and L2
    normalization. No model download or external data transfer during a query.
    """
    dim = 384

    def __init__(self, model_dir: str | Path | None = None):
        from core.paths import home

        self.model_dir = Path(model_dir or os.getenv("HARNESS_EMBEDDING_ONNX_DIR")
                              or home() / "models" / "multilingual-e5-small-onnx")
        manifest = self.model_dir / "source.json"
        self.source = json.loads(manifest.read_text()) if manifest.exists() else {}
        revision = self.source.get("revision") or "uninstalled"
        self.model_id = f"onnx:intfloat/multilingual-e5-small:{revision}"
        self._session = self._tokenizer = None

    def _load(self):
        if self._session is not None:
            return
        if not self.model_dir.exists():
            raise RuntimeError("Embedding assets missing; run python -m core.embedding_assets")
        from shared.lib.filelock import exclusive
        with exclusive(self.model_dir / ".install.lock"):
            self._load_unlocked()

    def _load_unlocked(self):
        if self._session is not None:
            return
        if self.source.get("model") != "intfloat/multilingual-e5-small" or set(self.source.get("sha256", {})) != {"model.onnx", "tokenizer.json"}:
            raise RuntimeError("Embedding asset manifest missing; run python -m core.embedding_assets")
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:
            raise RuntimeError("Local embeddings require onnxruntime and tokenizers; lexical retrieval remains available.") from exc
        model = self.model_dir / "model.onnx"
        tokenizer = self.model_dir / "tokenizer.json"
        if not model.is_file() or not tokenizer.is_file():
            raise RuntimeError("Local embedding assets missing; run python -m core.embedding_assets. Lexical retrieval remains available.")
        for name, digest in self.source.get("sha256", {}).items():
            if name not in {"model.onnx", "tokenizer.json"}:
                continue
            if hashlib.sha256((self.model_dir / name).read_bytes()).hexdigest() != digest:
                raise RuntimeError("Embedding asset integrity mismatch; reinstall assets. Lexical retrieval remains available.")
        options = ort.SessionOptions()
        options.intra_op_num_threads = max(1, min(8, int(os.getenv("HARNESS_EMBEDDING_THREADS", "2"))))
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(str(model), sess_options=options, providers=["CPUExecutionProvider"])
        encoder = Tokenizer.from_file(str(tokenizer))
        encoder.enable_truncation(max_length=512)
        encoder.enable_padding(pad_id=1, pad_token="<pad>")
        self._session, self._tokenizer = session, encoder

    def _encode(self, texts, prefix):
        if not texts:
            return np.empty((0, self.dim), dtype=np.float32)
        self._load()
        batches = []
        names = {x.name for x in self._session.get_inputs()}
        for start in range(0, len(texts), 16):
            encodings = self._tokenizer.encode_batch([prefix + t for t in texts[start:start + 16]])
            ids = np.asarray([e.ids for e in encodings], dtype=np.int64)
            mask = np.asarray([e.attention_mask for e in encodings], dtype=np.int64)
            inputs = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in names:
                inputs["token_type_ids"] = np.zeros_like(ids)
            hidden = self._session.run(None, {k: v for k, v in inputs.items() if k in names})[0]
            if hidden.ndim == 3:
                weights = mask[..., None].astype(np.float32)
                vectors = (hidden * weights).sum(axis=1) / np.maximum(weights.sum(axis=1), 1)
            else:
                vectors = hidden
            if vectors.shape != (len(encodings), self.dim) or not np.isfinite(vectors).all():
                raise ValueError("Invalid embedding model output")
            vectors = vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)
            batches.append(vectors.astype(np.float32))
        return np.concatenate(batches)

    def embed(self, texts):
        return self._encode(texts, "passage: ")

    def embed_query(self, text):
        return self._encode([text], "query: ")[0]


# ── Explicit external providers ───────────────────────────────────────────

class MaasEmbeddingClient(EmbeddingClient):
    """团队 Maas embedding endpoint 占位。

    待 maas 提供 embedding endpoint 后实现（参考 LLMClient 写法）。
    """
    def __init__(self) -> None:
        raise NotImplementedError(
            "MaasEmbeddingClient 待实现。当前用 SentenceTransformersClient。"
        )

    def embed(self, texts):
        raise NotImplementedError()


class OpenAIEmbeddingClient(EmbeddingClient):
    """OpenAI text-embedding-3 占位。要 OPENAI_API_KEY。"""
    def __init__(self) -> None:
        raise NotImplementedError(
            "OpenAIEmbeddingClient 待实现。当前用 SentenceTransformersClient。"
        )

    def embed(self, texts):
        raise NotImplementedError()


# ── Factory ────────────────────────────────────────────────────────────────

def get_default_embedding_client() -> EmbeddingClient:
    """全局单例 client。重 import 不重 load model。

    Provider 选择优先级：
      HARNESS_EMBEDDING_PROVIDER env var → 'local' | 'maas' | 'openai'
      默认 'local'。
    """
    from core.paths import home
    directory = Path(os.getenv("HARNESS_EMBEDDING_ONNX_DIR") or home() / "models" / "multilingual-e5-small-onnx")
    manifest = directory / "source.json"
    generation = hashlib.sha256(manifest.read_bytes()).hexdigest() if manifest.exists() else "uninstalled"
    return _configured_client(os.getenv("HARNESS_EMBEDDING_PROVIDER", "local").lower(),
        str(directory), os.getenv("HARNESS_EMBEDDING_MODEL", DEFAULT_MODEL), generation)


@lru_cache(maxsize=4)
def _configured_client(provider, directory, model, generation):
    if provider in {"local", "onnx"}:
        return OnnxEmbeddingClient(directory)
    if provider in {"sentence-transformers", "st"}:
        return SentenceTransformersClient(model)
    if provider == "maas":
        return MaasEmbeddingClient()
    if provider == "openai":
        return OpenAIEmbeddingClient()
    raise ValueError(f"未知 HARNESS_EMBEDDING_PROVIDER={provider!r}")


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """归一化向量的 cosine 就是点积。

    a: (dim,) 单向量
    b: (N, dim) 矩阵
    返：(N,) 相似度
    """
    if b.ndim == 1:
        return float(np.dot(a, b))  # type: ignore[return-value]
    return b @ a   # (N, dim) @ (dim,) → (N,)


def cosine_matrix(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """批量 cosine：a (M, dim) × b (N, dim) → (M, N)。"""
    return a @ b.T
