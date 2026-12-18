"""Speech-to-text on this computer: open ONNX models via sherpa-onnx and onnx-asr.

Supports curated high-accuracy models (Whisper Large v3 Turbo, FireRedASR,
Whisper Medium, SenseVoice, Paraformer, Parakeet v3, Canary) PLUS dynamic
search & on-demand import of any compatible ONNX repo from HF_ENDPOINT
(defaults to https://hf-mirror.com).
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

import httpx

RATE = 16_000
THREADS = 4
CHUNK = 1 << 20

UNSUPPORTED = (
    "On-device speech needs Python 3.12 or 3.13; MyDive runs on "
    f"{sys.version_info[0]}.{sys.version_info[1]} here."
)
NO_RUNTIME = "On-device speech runtime (onnx-asr / sherpa-onnx) is not available."


class LocalSpeechError(RuntimeError):
    def __init__(self, message: str, detail: str | None = None):
        super().__init__(message)
        self.detail = detail or message


@dataclass(frozen=True)
class LocalModel:
    folder: str
    repo: str
    revision: str
    files: dict[str, tuple[str, int, str]]  # saved name: (remote path, approx bytes, optional sha)
    kind: str  # onnx-asr model type OR "sherpa-sensevoice" / "sherpa-paraformer" / "sherpa-whisper" / "sherpa-firered" / "sherpa-transducer"
    variant: str
    title: str = ""
    size_label: str = ""
    desc: str = ""
    tag: str = ""
    category: str = "multi"  # comma-separated tags: zh | multi | western
    languages: tuple[str, ...] = ()
    custom: bool = False


MODELS: dict[str, LocalModel] = {
    "whisper:turbo": LocalModel(
        "whisper-large-v3-turbo-quantized",
        "onnx-community/whisper-large-v3-turbo",
        "360ebcde2559d60bb474678be3c1de9ef347d01a",
        {
            "config.json": ("config.json", 1332, ""),
            "vocab.json": ("vocab.json", 1036558, ""),
            "added_tokens.json": ("added_tokens.json", 34648, ""),
            "encoder_model_quantized.onnx": ("onnx/encoder_model_quantized.onnx", 644822195, ""),
            "decoder_model_merged_quantized.onnx": ("onnx/decoder_model_merged_quantized.onnx", 439936716, ""),
        },
        "whisper",
        "quantized",
        title="Whisper Large v3 Turbo",
        size_label="1.05 GB",
        desc="99 种语言高精度首选，中英混合与专有名词识别最稳（约占 2–4 GB 内存）。",
        tag="高精度首选",
        category="zh,multi",
    ),
    "firered:zh-en": LocalModel(
        "firered-asr-large-zh-en-int8",
        "csukuangfj/sherpa-onnx-fire-red-asr-large-zh_en-2025-02-16",
        "main",
        {
            "encoder.int8.onnx": ("encoder.int8.onnx", 520_000_000, ""),
            "decoder.int8.onnx": ("decoder.int8.onnx", 310_000_000, ""),
            "tokens.txt": ("tokens.txt", 180_000, ""),
        },
        "sherpa-firered",
        "int8",
        title="FireRedASR Large 中英 (Int8)",
        size_label="830 MB",
        desc="小红书开源中英高精度 ASR 模型，中英混说与软件专词准确度远高于轻量模型。",
        tag="中英高精度",
        category="zh",
    ),
    "whisper:medium": LocalModel(
        "sherpa-whisper-medium-int8",
        "csukuangfj/sherpa-onnx-whisper-medium",
        "main",
        {
            "medium-encoder.int8.onnx": ("medium-encoder.int8.onnx", 335_000_000, ""),
            "medium-decoder.int8.onnx": ("medium-decoder.int8.onnx", 495_000_000, ""),
            "medium-tokens.txt": ("medium-tokens.txt", 830_000, ""),
        },
        "sherpa-whisper",
        "int8",
        title="Whisper Medium (Int8)",
        size_label="830 MB",
        desc="99 种语言高准确度量化版，体积比 Large v3 Turbo 更小且中英识别扎实。",
        tag="高精度均衡",
        category="zh,multi",
    ),
    "sensevoice:small": LocalModel(
        "sensevoice-small-int8",
        "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
        "main",
        {
            "model.int8.onnx": ("model.int8.onnx", 239_280_000, ""),
            "tokens.txt": ("tokens.txt", 315_000, ""),
        },
        "sherpa-sensevoice",
        "int8",
        title="SenseVoice Small (Int8)",
        size_label="228 MB",
        desc="阿里 FunASR 5 语种超快轻量模型，延迟极低，适合短指令快速触发。",
        tag="中文超快",
        category="zh",
        languages=("zh", "en", "ja", "ko", "yue"),
    ),
    "paraformer:zh": LocalModel(
        "paraformer-zh-int8",
        "csukuangfj/sherpa-onnx-paraformer-zh-2023-09-14",
        "main",
        {
            "model.int8.onnx": ("model.int8.onnx", 243_400_000, ""),
            "tokens.txt": ("tokens.txt", 110_000, ""),
        },
        "sherpa-paraformer",
        "int8",
        title="Paraformer 中文 (Int8)",
        size_label="232 MB",
        desc="阿里达摩院中文普通话轻量专精模型，标点断句稳定。",
        tag="中文轻量",
        category="zh",
    ),
    "whisper:small": LocalModel(
        "whisper-small-quantized",
        "onnx-community/whisper-small",
        "36050c46d777d46dc4b5f43f6d90574fc38f8732",
        {
            "config.json": ("config.json", 2227, ""),
            "vocab.json": ("vocab.json", 1036584, ""),
            "added_tokens.json": ("added_tokens.json", 34604, ""),
            "encoder_model_quantized.onnx": ("onnx/encoder_model_quantized.onnx", 92326160, ""),
            "decoder_model_merged_quantized.onnx": ("onnx/decoder_model_merged_quantized.onnx", 156750845, ""),
        },
        "whisper",
        "quantized",
        title="Whisper Small",
        size_label="240 MB",
        desc="99 种语言轻量均衡版，低内存占用。",
        tag="轻量多语",
        category="multi",
    ),
    "whisper:base": LocalModel(
        "whisper-base-quantized",
        "onnx-community/whisper-base",
        "main",
        {
            "config.json": ("config.json", 2_200, ""),
            "vocab.json": ("vocab.json", 1_037_000, ""),
            "added_tokens.json": ("added_tokens.json", 35_000, ""),
            "encoder_model_quantized.onnx": ("onnx/encoder_model_quantized.onnx", 23_200_000, ""),
            "decoder_model_merged_quantized.onnx": ("onnx/decoder_model_merged_quantized.onnx", 53_700_000, ""),
        },
        "whisper",
        "quantized",
        title="Whisper Base",
        size_label="75 MB",
        desc="99 种语言超轻量版，下载最快。",
        tag="超轻量",
        category="multi",
    ),
    "parakeet:v3": LocalModel(
        "parakeet-tdt-0.6b-v3-int8",
        "istupakov/parakeet-tdt-0.6b-v3-onnx",
        "36f28a2de19134f6ff12d6fe9da639041b92ae7f",
        {
            "config.json": ("config.json", 131, ""),
            "vocab.txt": ("vocab.txt", 93939, ""),
            "decoder_joint-model.int8.onnx": ("decoder_joint-model.int8.onnx", 18202004, ""),
            "encoder-model.int8.onnx": ("encoder-model.int8.onnx", 652183999, ""),
        },
        "nemo-conformer-tdt",
        "int8",
        title="Parakeet v3",
        size_label="670 MB",
        desc="NVIDIA 极速高准确度模型，适合英语及 25 种欧洲语言。",
        tag="欧美极速",
        category="western",
    ),
    "canary:180m-flash": LocalModel(
        "canary-180m-flash-mix",
        "istupakov/canary-180m-flash-onnx",
        "a9b578f6113a23995e1e75224ead44db1582e74b",
        {
            "config.json": ("config.json", 193, ""),
            "vocab.txt": ("vocab.txt", 53555, ""),
            "decoder-model.mix.onnx": ("decoder-model.int8.onnx", 85218444, ""),
            "encoder-model.mix.onnx": ("encoder-model.onnx", 497039619, ""),
        },
        "nemo-conformer-aed",
        "mix",
        title="Canary 180M Flash",
        size_label="580 MB",
        desc="轻量超快，支持英、法、德、西四种语言。",
        tag="轻快欧美",
        category="western",
        languages=("en", "de", "es", "fr"),
    ),
}
DEFAULT = "whisper:turbo"
HF_ENDPOINT = os.environ.get("HF_ENDPOINT", "https://hf-mirror.com").rstrip("/")


def _custom_store_path() -> Path:
    return Path.home() / ".config" / "mydive" / "custom_stt_models.json"


def _load_custom_models() -> dict[str, LocalModel]:
    p = _custom_store_path()
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, LocalModel] = {}
    for spec, row in (raw.items() if isinstance(raw, dict) else ()):
        if not isinstance(row, dict) or not row.get("repo") or not row.get("files"):
            continue
        files = {
            str(k): (str(v[0]), int(v[1] or 1_000_000), "")
            for k, v in row["files"].items()
            if isinstance(v, (list, tuple)) and len(v) >= 2
        }
        if not files:
            continue
        out[str(spec)] = LocalModel(
            folder=str(row.get("folder") or re.sub(r"[^a-zA-Z0-9._-]+", "-", str(row["repo"]))),
            repo=str(row["repo"]),
            revision=str(row.get("revision") or "main"),
            files=files,
            kind=str(row.get("kind") or "sherpa-whisper"),
            variant=str(row.get("variant") or "int8"),
            title=str(row.get("title") or row["repo"].split("/")[-1]),
            size_label=str(row.get("size_label") or "按需下载"),
            desc=str(row.get("desc") or f"镜像导入：{row['repo']}"),
            tag=str(row.get("tag") or "自定义镜像"),
            category=str(row.get("category") or "multi"),
            custom=True,
        )
    return out


def _save_custom_models(entries: dict[str, LocalModel]) -> None:
    p = _custom_store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {
        spec: {
            "folder": m.folder,
            "repo": m.repo,
            "revision": m.revision,
            "files": {k: [v[0], v[1]] for k, v in m.files.items()},
            "kind": m.kind,
            "variant": m.variant,
            "title": m.title,
            "size_label": m.size_label,
            "desc": m.desc,
            "tag": m.tag,
            "category": m.category,
        }
        for spec, m in entries.items()
    }
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def all_models() -> dict[str, LocalModel]:
    merged = dict(MODELS)
    merged.update(_load_custom_models())
    return merged


def _pick_onnx(files: list[str], pattern: str) -> str | None:
    hits = [f for f in files if re.search(pattern, f, re.I) and f.endswith(".onnx")]
    if not hits:
        return None
    int8 = [f for f in hits if "int8" in f.lower() or "quantized" in f.lower()]
    return sorted(int8 or hits, key=len)[0]


def register_hf_repo(repo: str) -> str:
    """Inspect a HuggingFace ONNX ASR repo via HF_ENDPOINT and register it locally."""
    repo_id = repo.strip().strip("/")
    if repo_id.startswith("hf-stt:"):
        repo_id = repo_id[7:]
    if "/" not in repo_id:
        raise LocalSpeechError("请输入完整的仓库名，格式如 owner/model-name。")
    spec = f"hf-stt:{repo_id}"
    endpoint = os.environ.get("HF_ENDPOINT", HF_ENDPOINT).rstrip("/")
    try:
        r = httpx.get(f"{endpoint}/api/models/{repo_id}", follow_redirects=True, timeout=15.0)
        if r.status_code >= 400:
            raise LocalSpeechError(f"无法读取仓库 {repo_id}（HTTP {r.status_code}）。")
        meta = r.json()
    except httpx.HTTPError as exc:
        raise LocalSpeechError(f"访问镜像失败：{exc}") from exc

    sibs = [str(s.get("rfilename") or "") for s in (meta.get("siblings") or []) if s.get("rfilename")]
    low_repo = repo_id.lower()
    files: dict[str, tuple[str, int, str]] = {}
    kind = ""
    variant = "int8"

    # 1. onnx-community / transformers.js style whisper (onnx-asr)
    if (
        "config.json" in sibs
        and "vocab.json" in sibs
        and any("encoder_model" in f and f.endswith(".onnx") for f in sibs)
        and any("decoder_model_merged" in f and f.endswith(".onnx") for f in sibs)
    ):
        enc = _pick_onnx(sibs, r"encoder_model")
        dec = _pick_onnx(sibs, r"decoder_model_merged")
        if enc and dec:
            kind = "whisper"
            variant = "quantized" if "quantized" in enc.lower() else ""
            files["config.json"] = ("config.json", 2_000, "")
            files["vocab.json"] = ("vocab.json", 1_000_000, "")
            if "added_tokens.json" in sibs:
                files["added_tokens.json"] = ("added_tokens.json", 35_000, "")
            files[Path(enc).name] = (enc, 200_000_000, "")
            files[Path(dec).name] = (dec, 200_000_000, "")
    else:
        tokens = next((f for f in sibs if f.endswith("tokens.txt") and "/" not in f), None) or next(
            (f for f in sibs if f.endswith("tokens.txt")), None
        )
        enc = _pick_onnx(sibs, r"encoder")
        dec = _pick_onnx(sibs, r"decoder")
        joiner = _pick_onnx(sibs, r"joiner")
        single = _pick_onnx(sibs, r"model")
        if tokens and enc and dec and joiner:
            kind = "sherpa-transducer"
            for f in (enc, dec, joiner, tokens):
                files[Path(f).name] = (f, 150_000_000 if f.endswith(".onnx") else 200_000, "")
        elif tokens and enc and dec and "fire-red" in low_repo:
            kind = "sherpa-firered"
            for f in (enc, dec, tokens):
                files[Path(f).name] = (f, 300_000_000 if f.endswith(".onnx") else 200_000, "")
        elif tokens and enc and dec:
            kind = "sherpa-whisper"
            for f in (enc, dec, tokens):
                files[Path(f).name] = (f, 300_000_000 if f.endswith(".onnx") else 500_000, "")
        elif tokens and single and "sense-voice" in low_repo:
            kind = "sherpa-sensevoice"
            for f in (single, tokens):
                files[Path(f).name] = (f, 240_000_000 if f.endswith(".onnx") else 300_000, "")
        elif tokens and single and "paraformer" in low_repo:
            kind = "sherpa-paraformer"
            for f in (single, tokens):
                files[Path(f).name] = (f, 240_000_000 if f.endswith(".onnx") else 200_000, "")

    if not kind or not files:
        raise LocalSpeechError(f"仓库 {repo_id} 未检测到兼容的 sherpa-onnx / onnx-asr 语音模型文件。")

    custom = _load_custom_models()
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", repo_id)
    cat = "zh,multi" if any(k in low_repo for k in ("zh", "whisper", "sense-voice", "paraformer", "fire-red")) else "western"
    custom[spec] = LocalModel(
        folder=f"custom-stt-{slug}",
        repo=repo_id,
        revision="main",
        files=files,
        kind=kind,
        variant=variant,
        title=repo_id.split("/")[-1],
        size_label="ONNX",
        desc=f"来自镜像仓库 {repo_id}（{kind}）",
        tag="镜像扩展",
        category=cat,
        custom=True,
    )
    _save_custom_models(custom)
    return spec


def search_hf(query: str, *, limit: int = 12) -> list[dict]:
    """Search compatible ONNX ASR repos on HF_ENDPOINT."""
    q = (query or "").strip()
    if not q:
        return []
    endpoint = os.environ.get("HF_ENDPOINT", HF_ENDPOINT).rstrip("/")
    existing = all_models()
    existing_repos = {m.repo.lower(): spec for spec, m in existing.items()}
    seen: set[str] = set()
    out: list[dict] = []
    queries = [q] if ("/" in q or "onnx" in q.lower()) else [f"sherpa-onnx {q}", f"{q} onnx"]
    with httpx.Client(follow_redirects=True, timeout=10.0) as c:
        for term in queries:
            try:
                r = c.get(f"{endpoint}/api/models", params={"search": term, "limit": limit})
                if r.status_code >= 400:
                    continue
                rows = r.json() if isinstance(r.json(), list) else []
            except Exception:
                continue
            for item in rows:
                repo = str(item.get("id") or "").strip()
                low = repo.lower()
                if not repo or low in seen:
                    continue
                if any(bad in low for bad in ("tts", "vits", "kokoro", "matcha", "libs", "apk", "vad", "speaker", "punct")):
                    continue
                if not any(ok in low for ok in ("whisper", "sense-voice", "sensevoice", "paraformer", "fire-red", "parakeet", "canary", "asr", "moonshine", "zipformer", "transducer")):
                    continue
                seen.add(low)
                spec = existing_repos.get(low, f"hf-stt:{repo}")
                ready = installed(spec) if spec in existing else False
                out.append(
                    {
                        "id": spec,
                        "repo": repo,
                        "title": repo.split("/")[-1],
                        "size": "ONNX",
                        "desc": f"镜像仓库：{repo}",
                        "tag": "在线镜像",
                        "category": "multi",
                        "engine": "sherpa-onnx" if "sherpa" in low else "onnx-asr",
                        "runtime_ok": runtime_available(),
                        "installed": ready,
                        "disk_bytes": disk_bytes(spec) if ready else 0,
                        "remote": spec not in existing,
                    }
                )
                if len(out) >= limit:
                    return out
    return out


def is_local(spec: str) -> bool:
    return spec in all_models() or spec.startswith("hf-stt:")


def models_root() -> Path:
    root = os.environ.get("MYDIVE_MODELS_DIR")
    if root:
        return Path(root).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/MyDive/models"
    return Path.home() / ".mydive/models"


def model_dir(spec: str) -> Path:
    return models_root() / all_models()[spec].folder


def other_copies() -> list[Path]:
    return [Path.home() / "Library/Application Support/com.pais.handy/models"] if sys.platform == "darwin" else []


def python_supported() -> bool:
    return (3, 12) <= sys.version_info[:2] < (3, 14)


def _has_mod(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def runtime_available(spec: str | None = None) -> bool:
    reg = all_models()
    if spec and spec in reg and reg[spec].kind.startswith("sherpa-"):
        return _has_mod("sherpa_onnx") and _has_mod("numpy")
    if spec and spec in reg:
        return _has_mod("onnx_asr") and _has_mod("onnxruntime") and _has_mod("numpy")
    return (_has_mod("onnx_asr") and _has_mod("onnxruntime") and _has_mod("numpy")) or (
        _has_mod("sherpa_onnx") and _has_mod("numpy")
    )


def sherpa_available() -> bool:
    return _has_mod("sherpa_onnx") and _has_mod("numpy")


def problem(spec: str) -> str | None:
    reg = all_models()
    if spec not in reg:
        return f"未知离线语音模型：{spec}"
    if not python_supported():
        return UNSUPPORTED
    if not runtime_available(spec):
        return NO_RUNTIME
    if not installed(spec):
        return f"离线语音模型 {spec} 尚未下载，请先在设置 → 语音交互中下载。"
    return None


def installed(spec: str) -> bool:
    reg = all_models()
    if spec not in reg:
        return False
    folder = models_root() / reg[spec].folder
    return all((folder / n).is_file() and (folder / n).stat().st_size > 0 for n in reg[spec].files)


def disk_bytes(spec: str) -> int:
    reg = all_models()
    if spec not in reg:
        return 0
    folder = models_root() / reg[spec].folder
    if not folder.is_dir():
        return 0
    total = 0
    for p in folder.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def catalog() -> list[dict]:
    items = []
    for spec, m in all_models().items():
        ready = installed(spec)
        items.append(
            {
                "id": spec,
                "repo": m.repo,
                "title": m.title or spec,
                "size": m.size_label,
                "desc": m.desc,
                "tag": m.tag,
                "category": m.category,
                "engine": "sherpa-onnx" if m.kind.startswith("sherpa-") else "onnx-asr",
                "runtime_ok": runtime_available(spec),
                "installed": ready,
                "disk_bytes": disk_bytes(spec) if ready else 0,
                "custom": m.custom,
            }
        )
    return items


def install(
    spec: str,
    progress: Callable[[float], None] = lambda _: None,
    *,
    copies: Iterable[Path] | None = None,
    http: httpx.Client | None = None,
) -> Path:
    """Download the model via HF_ENDPOINT (defaults to hf-mirror.com)."""
    if spec.startswith("hf-stt:") and spec not in all_models():
        spec = register_hf_repo(spec[7:])
    reg = all_models()
    if spec not in reg:
        raise LocalSpeechError(f"未知的语音模型：{spec}")
    model = reg[spec]
    folder = models_root() / model.folder
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LocalSpeechError(f"无法创建模型目录：{exc.strerror or exc}") from exc
    total = max(1, sum(size for _, size, _ in model.files.values()))
    done = 0
    endpoint = os.environ.get("HF_ENDPOINT", HF_ENDPOINT).rstrip("/")
    client = http or httpx.Client(
        follow_redirects=True,
        trust_env=True,
        timeout=httpx.Timeout(connect=30.0, read=180.0, write=30.0, pool=30.0),
    )
    try:
        for name, (remote, size, _sha) in model.files.items():
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() and target.stat().st_size > 0:
                done += size
                progress(min(1.0, done / total))
                continue

            def save(chunks: Iterable[bytes], target=target, done=done) -> bool:
                got = 0
                fd, temp_path = tempfile.mkstemp(prefix=f"{target.name}.", suffix=".part", dir=target.parent)
                part = Path(temp_path)
                try:
                    with os.fdopen(fd, "wb") as f:
                        for chunk in chunks:
                            got += len(chunk)
                            f.write(chunk)
                            progress(min(0.99, (done + got) / total))
                    if got == 0:
                        return False
                    part.replace(target)
                    return True
                finally:
                    part.unlink(missing_ok=True)

            def read(path: Path) -> Iterable[bytes]:
                with path.open("rb") as f:
                    while chunk := f.read(CHUNK):
                        yield chunk

            sources = [d / model.folder / remote for d in (other_copies() if copies is None else copies)]
            try:
                ok = any(p.is_file() and p.stat().st_size > 0 and save(read(p)) for p in sources)
                if not ok:
                    url = f"{endpoint}/{model.repo}/resolve/{model.revision}/{remote}"
                    with client.stream("GET", url) as resp:
                        resp.raise_for_status()
                        ok = save(resp.iter_bytes(CHUNK))
            except httpx.HTTPError as exc:
                raise LocalSpeechError(f"下载失败（{type(exc).__name__}），请检查网络或镜像地址。") from exc
            if not ok:
                raise LocalSpeechError(f"文件 {name} 下载为空。")
            done += size
    except OSError as exc:
        raise LocalSpeechError(f"保存模型失败：{exc.strerror or exc}") from exc
    finally:
        if http is None:
            client.close()
    progress(1.0)
    return folder


def remove(spec: str) -> None:
    global _model
    reg = all_models()
    if spec not in reg:
        return
    with _lock:
        if _model is not None and _model.spec == spec:
            _model = None
    folder = models_root() / reg[spec].folder
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        if not (isinstance(exc, FileNotFoundError) and not folder.exists()):
            raise LocalSpeechError(f"删除模型失败：{exc.strerror or exc}") from exc
    if reg[spec].custom:
        custom = _load_custom_models()
        if custom.pop(spec, None) is not None:
            _save_custom_models(custom)


def language(supported: tuple[str, ...]) -> str:
    wanted = [os.environ.get("MYDIVE_SPEECH_LANGUAGE", "")]
    if sys.platform == "darwin":
        try:
            from Foundation import NSLocale

            wanted += list(NSLocale.preferredLanguages())
        except ImportError:
            pass
    wanted.append(os.environ.get("LANG", ""))
    for tag in wanted:
        code = tag.replace("_", "-").split("-")[0].lower()
        if code in supported:
            return code
    return supported[0]


class Model:
    def __init__(self, spec: str, language_hint: str = ""):
        import numpy as np

        m = all_models()[spec]
        self.np, self.spec, self.kind, self.meta = np, spec, m.kind, m
        self.options = {"language": language(m.languages)} if m.languages else {}
        folder = models_root() / m.folder
        threads = min(THREADS, os.cpu_count() or 1)
        fnames = list(m.files.keys())

        if m.kind == "sherpa-sensevoice":
            import sherpa_onnx

            mod = next(n for n in fnames if n.endswith(".onnx"))
            tok = next(n for n in fnames if n.endswith("tokens.txt"))
            lang = language_hint if language_hint in ("zh", "en", "ja", "ko", "yue") else "auto"
            self.asr = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(folder / mod),
                tokens=str(folder / tok),
                num_threads=threads,
                language=lang,
                use_itn=True,
                provider="cpu",
            )
        elif m.kind == "sherpa-paraformer":
            import sherpa_onnx

            mod = next(n for n in fnames if n.endswith(".onnx"))
            tok = next(n for n in fnames if n.endswith("tokens.txt"))
            self.asr = sherpa_onnx.OfflineRecognizer.from_paraformer(
                paraformer=str(folder / mod),
                tokens=str(folder / tok),
                num_threads=threads,
                provider="cpu",
            )
        elif m.kind == "sherpa-firered":
            import sherpa_onnx

            enc = next(n for n in fnames if "encoder" in n.lower() and n.endswith(".onnx"))
            dec = next(n for n in fnames if "decoder" in n.lower() and n.endswith(".onnx"))
            tok = next(n for n in fnames if n.endswith("tokens.txt"))
            self.asr = sherpa_onnx.OfflineRecognizer.from_fire_red_asr(
                encoder=str(folder / enc),
                decoder=str(folder / dec),
                tokens=str(folder / tok),
                num_threads=threads,
                provider="cpu",
            )
        elif m.kind == "sherpa-whisper":
            import sherpa_onnx

            enc = next(n for n in fnames if "encoder" in n.lower() and n.endswith(".onnx"))
            dec = next(n for n in fnames if "decoder" in n.lower() and n.endswith(".onnx"))
            tok = next(n for n in fnames if n.endswith("tokens.txt"))
            self.asr = sherpa_onnx.OfflineRecognizer.from_whisper(
                encoder=str(folder / enc),
                decoder=str(folder / dec),
                tokens=str(folder / tok),
                language=language_hint or "",
                task="transcribe",
                num_threads=threads,
                provider="cpu",
            )
        elif m.kind == "sherpa-transducer":
            import sherpa_onnx

            enc = next(n for n in fnames if "encoder" in n.lower() and n.endswith(".onnx"))
            dec = next(n for n in fnames if "decoder" in n.lower() and n.endswith(".onnx"))
            joi = next(n for n in fnames if "joiner" in n.lower() and n.endswith(".onnx"))
            tok = next(n for n in fnames if n.endswith("tokens.txt"))
            self.asr = sherpa_onnx.OfflineRecognizer.from_transducer(
                encoder=str(folder / enc),
                decoder=str(folder / dec),
                joiner=str(folder / joi),
                tokens=str(folder / tok),
                num_threads=threads,
                provider="cpu",
            )
        else:
            import onnx_asr
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = threads
            opts.log_severity_level = 3
            self.asr = onnx_asr.load_model(
                m.kind, str(folder), quantization=m.variant or None, sess_options=opts, providers=["CPUExecutionProvider"]
            )

    def transcribe(self, pcm: bytes, rate: int, language_hint: str = "") -> str:
        np = self.np
        wave = np.frombuffer(pcm[: len(pcm) // 2 * 2], np.int16).astype(np.float32) / 32768
        if rate != RATE and len(wave):
            at = np.arange(int(len(wave) * RATE / rate)) * rate / RATE
            wave = np.interp(at, np.arange(len(wave)), wave).astype(np.float32)
        if len(wave) < RATE // 10:
            return ""
        if self.kind.startswith("sherpa-"):
            stream = self.asr.create_stream()
            stream.accept_waveform(RATE, wave.tolist())
            self.asr.decode_stream(stream)
            return str(stream.result.text or "").strip()
        options = {"language": language_hint} if (language_hint and (not self.meta.languages or language_hint in self.meta.languages)) else self.options
        return str(self.asr.recognize(wave, sample_rate=RATE, **options)).strip()


_model: Model | None = None
_lock = threading.Lock()


def _run(spec: str, pcm: bytes | None, rate: int = RATE, language_hint: str = "") -> str:
    global _model
    with _lock:
        if _model is None or _model.spec != spec:
            if why := problem(spec):
                raise LocalSpeechError(why)
            _model = None
            _model = Model(spec, language_hint=language_hint)
        return _model.transcribe(pcm, rate, language_hint) if pcm is not None else ""


def preload(spec: str) -> None:
    if problem(spec) is None:
        threading.Thread(target=_run, args=(spec, None), name="speech-model", daemon=True).start()


class LocalTranscription:
    def __init__(self, spec: str, language_hint: str = ""):
        self.name = spec
        self.language_hint = language_hint
        self.last_ms = 0.0

    async def warm(self) -> None:
        await asyncio.to_thread(_run, self.name, None, RATE, self.language_hint)

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        t0 = time.perf_counter()
        text = await asyncio.to_thread(_run, self.name, pcm, rate, self.language_hint)
        self.last_ms = (time.perf_counter() - t0) * 1000
        return text
