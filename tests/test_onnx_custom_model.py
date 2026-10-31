"""Tests for ONNX backend honoring a custom embedding model.

The ONNX backend used to be hardcoded to all-MiniLM-L6-v2 (Chroma S3), so any
other MCP_EMBEDDING_MODEL was silently ignored under USE_ONNX. These tests pin
the routing logic that decides between the default S3 path and a Hugging Face
Hub download for a custom model.

They exercise the routing decision only (no network / no model load), so they
run anywhere ONNX Runtime + tokenizers are importable.
"""

import pytest

try:
    import onnxruntime  # noqa: F401  (probe)
    import tokenizers  # noqa: F401  (probe)
    DEPS_AVAILABLE = True
except ImportError:
    DEPS_AVAILABLE = False

pytestmark = pytest.mark.skipif(
    not DEPS_AVAILABLE, reason="Requires onnxruntime + tokenizers"
)


def _make_without_io(monkeypatch, model_name, env=None):
    """Instantiate ONNXEmbeddingModel with download + init stubbed out.

    We only want to assert the routing attributes computed in __init__, not
    perform any network access or ONNX session creation.
    """
    from mcp_memory_service.embeddings import onnx_embeddings as mod

    for key, val in (env or {}).items():
        monkeypatch.setenv(key, val)

    monkeypatch.setattr(mod.ONNXEmbeddingModel, "_download_model_if_needed", lambda self: None)
    monkeypatch.setattr(mod.ONNXEmbeddingModel, "_init_model", lambda self: None)
    return mod.ONNXEmbeddingModel(model_name=model_name)


def test_default_model_uses_s3_path(monkeypatch):
    """all-MiniLM-L6-v2 keeps the original bundled S3 archive path."""
    m = _make_without_io(monkeypatch, "all-MiniLM-L6-v2")
    assert m._is_default_model is True
    assert m._hf_repo is None


def test_custom_model_resolves_to_onnx_community(monkeypatch):
    """A non-default model resolves to onnx-community/<base>-ONNX on the Hub."""
    m = _make_without_io(monkeypatch, "paraphrase-multilingual-MiniLM-L12-v2")
    assert m._is_default_model is False
    assert m._hf_repo == "onnx-community/paraphrase-multilingual-MiniLM-L12-v2-ONNX"
    # custom model must NOT reuse the default MiniLM cache dir
    assert m._model_dir.name == "paraphrase-multilingual-MiniLM-L12-v2"


def test_custom_model_repo_override(monkeypatch):
    """MCP_ONNX_MODEL_REPO overrides the default HF repo resolution."""
    m = _make_without_io(
        monkeypatch,
        "some-model",
        env={"MCP_ONNX_MODEL_REPO": "myorg/some-model-onnx"},
    )
    assert m._is_default_model is False
    assert m._hf_repo == "myorg/some-model-onnx"


def test_org_prefixed_model_name_uses_basename(monkeypatch):
    """A org/name model uses only the basename for repo + cache resolution."""
    m = _make_without_io(monkeypatch, "sentence-transformers/all-MiniLM-L6-v2")
    # basename is the default model -> S3 path
    assert m._is_default_model is True


def test_none_model_name_falls_back_to_default(monkeypatch):
    """A None model_name normalises to the default (no crash downstream)."""
    m = _make_without_io(monkeypatch, None)
    assert m.model_name == "all-MiniLM-L6-v2"
    assert m._is_default_model is True


def test_resolve_model_path_default_vs_custom(monkeypatch, tmp_path):
    """_resolve_model_path returns the S3 layout for default, custom dir otherwise."""
    from mcp_memory_service.embeddings import onnx_embeddings as mod

    default = _make_without_io(monkeypatch, "all-MiniLM-L6-v2")
    assert default._resolve_model_path() == (
        default.DOWNLOAD_PATH / default.EXTRACTED_FOLDER_NAME / "model.onnx"
    )

    custom = _make_without_io(monkeypatch, "paraphrase-multilingual-MiniLM-L12-v2")
    # point the custom dir at a tmp layout with onnx/model.onnx
    custom._model_dir = tmp_path
    (tmp_path / "onnx").mkdir()
    (tmp_path / "onnx" / "model.onnx").write_bytes(b"stub")
    assert custom._resolve_model_path() == tmp_path / "onnx" / "model.onnx"


def test_find_onnx_file_ignores_quantized_variants(monkeypatch, tmp_path):
    """Only the canonical model.onnx is selected, not model_quantized.onnx."""
    m = _make_without_io(monkeypatch, "some-multilingual-model")
    m._model_dir = tmp_path
    onnx_dir = tmp_path / "onnx"
    onnx_dir.mkdir()
    (onnx_dir / "model_quantized.onnx").write_bytes(b"q")
    # no canonical model.onnx yet -> None (won't silently pick the quantized one)
    assert m._find_onnx_file() is None
    (onnx_dir / "model.onnx").write_bytes(b"full")
    assert m._find_onnx_file() == onnx_dir / "model.onnx"


@pytest.mark.parametrize("bad_name", [
    "bad name with spaces",   # space in base
    "weird$model",            # shell/path metachar
    "..",                     # base resolves to parent-dir token
    "model;rm -rf",           # command-ish separators
])
def test_custom_model_name_is_validated(monkeypatch, bad_name):
    """A non-default model name whose base (after the last '/') is not a plain
    identifier is rejected before it becomes a filesystem path or Hub repo id.

    Note: a leading path like ``a/b/base`` is reduced to ``base`` first, so this
    guards the residual component that actually reaches the path/repo builders.
    """
    from mcp_memory_service.embeddings import onnx_embeddings as mod

    monkeypatch.setattr(mod.ONNXEmbeddingModel, "_download_model_if_needed", lambda self: None)
    monkeypatch.setattr(mod.ONNXEmbeddingModel, "_init_model", lambda self: None)
    with pytest.raises(ValueError):
        mod.ONNXEmbeddingModel(model_name=bad_name)


class _FakeSession:
    def __init__(self, outputs):
        self._outputs = outputs

    def get_outputs(self):
        from types import SimpleNamespace
        return [SimpleNamespace(name=name) for name in self._outputs]

    def get_providers(self):
        return ["CPUExecutionProvider"]

    def run(self, _names, _inputs):
        return list(self._outputs.values())


class _FakeTokenizer:
    def encode_batch(self, texts):
        from types import SimpleNamespace
        return [SimpleNamespace(ids=[1, 2], attention_mask=[1, 1], type_ids=[0, 0]) for _ in texts]


@pytest.mark.parametrize("outputs, expected", [
    # A dedicated sentence_embedding output wins over mean pooling of the hidden states
    ({"last_hidden_state": [[[1.0, 0.0], [1.0, 0.0]]], "sentence_embedding": [[0.0, 2.0]]}, [0.0, 1.0]),
    ({"last_hidden_state": [[[3.0, 0.0], [3.0, 0.0]]]}, [1.0, 0.0]),
])
def test_encode_prefers_sentence_embedding_output(monkeypatch, outputs, expected):
    import numpy as np

    m = _make_without_io(monkeypatch, "embeddinggemma-300m")
    m._tokenizer = _FakeTokenizer()
    m._model = _FakeSession({name: np.array(value, dtype=np.float32) for name, value in outputs.items()})
    m._input_names = {"input_ids", "attention_mask"}
    assert m.encode("text").tolist() == [expected]


@pytest.mark.parametrize("files, expected", [
    ({"tokenizer_config.json": {"model_max_length": 2048}}, 2048),
    ({"tokenizer_config.json": {"model_max_length": int(1e30)}, "config.json": {"max_position_embeddings": 512}}, 512),
    ({}, None),
])
def test_max_sequence_length_from_model_files(monkeypatch, tmp_path, files, expected):
    import json

    m = _make_without_io(monkeypatch, "embeddinggemma-300m")
    m._model_dir = tmp_path
    for name, content in files.items():
        (tmp_path / name).write_text(json.dumps(content))
    assert m._max_sequence_length() == expected


def test_default_model_name_never_validated(monkeypatch):
    """The default model skips validation entirely (backward compatible)."""
    m = _make_without_io(monkeypatch, "all-MiniLM-L6-v2")
    assert m._is_default_model is True

