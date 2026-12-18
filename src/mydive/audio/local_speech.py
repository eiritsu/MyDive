"""Speech-to-text on this computer: open ONNX models via sherpa-onnx and onnx-asr.

Specs: `sensevoice:small`, `paraformer:zh`, `whisper:base`, `whisper:small`,
`whisper:turbo`, `parakeet:v3`, `canary:180m-flash`.
Models download on demand via HF_ENDPOINT (defaults to https://hf-mirror.com)
and can be enabled or deleted anytime to free disk space.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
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
    kind: str  # onnx-asr model type OR "sherpa-sensevoice" / "sherpa-paraformer"
    variant: str
    title: str = ""
    size_label: str = ""
    desc: str = ""
    tag: str = ""
    category: str = "multi"  # zh | multi | western
    languages: tuple[str, ...] = ()


MODELS: dict[str, LocalModel] = {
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
        desc="阿里 FunASR 中/英/日/韩/粤 5 语种超快高精度，中文语音指令首选。",
        tag="中文推荐",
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
        desc="阿里达摩院中文普通话与中英混说专精模型，标点断句稳定。",
        tag="中文专精",
        category="zh",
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
        desc="99 种语言超轻量版，下载最快、低内存占用。",
        tag="超轻量",
        category="multi",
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
        desc="99 种语言（含中文）均衡版，体积小、通用性强。",
        tag="均衡多语",
        category="multi",
    ),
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
        desc="99 种语言高精度版，多语混合识别更准（约占 2–4 GB 内存）。",
        tag="高精度",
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
DEFAULT = "sensevoice:small"
HF_ENDPOINT = os.environ.get("HF_ENDPOINT", "https://hf-mirror.com").rstrip("/")


def is_local(spec: str) -> bool:
    return spec in MODELS


def models_root() -> Path:
    root = os.environ.get("MYDIVE_MODELS_DIR")
    if root:
        return Path(root).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/MyDive/models"
    return Path.home() / ".mydive/models"


def model_dir(spec: str) -> Path:
    return models_root() / MODELS[spec].folder


def other_copies() -> list[Path]:
    return [Path.home() / "Library/Application Support/com.pais.handy/models"] if sys.platform == "darwin" else []


def python_supported() -> bool:
    return (3, 12) <= sys.version_info[:2] < (3, 14)


def _has_mod(name: str) -> bool:
    return importlib.util.find_spec(name) is not None


def runtime_available(spec: str | None = None) -> bool:
    if spec and spec in MODELS and MODELS[spec].kind.startswith("sherpa-"):
        return _has_mod("sherpa_onnx") and _has_mod("numpy")
    if spec:
        return _has_mod("onnx_asr") and _has_mod("onnxruntime") and _has_mod("numpy")
    return (_has_mod("onnx_asr") and _has_mod("onnxruntime") and _has_mod("numpy")) or (
        _has_mod("sherpa_onnx") and _has_mod("numpy")
    )


def sherpa_available() -> bool:
    return _has_mod("sherpa_onnx") and _has_mod("numpy")


def problem(spec: str) -> str | None:
    if spec not in MODELS:
        return f"未知离线语音模型：{spec}"
    if not python_supported():
        return UNSUPPORTED
    if not runtime_available(spec):
        return NO_RUNTIME
    if not installed(spec):
        return f"离线语音模型 {spec} 尚未下载，请先在设置 → 语音交互中下载。"
    return None


def installed(spec: str) -> bool:
    if spec not in MODELS:
        return False
    folder = model_dir(spec)
    return all((folder / n).is_file() and (folder / n).stat().st_size > 0 for n in MODELS[spec].files)


def disk_bytes(spec: str) -> int:
    if spec not in MODELS:
        return 0
    folder = model_dir(spec)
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
    for spec, m in MODELS.items():
        ready = installed(spec)
        items.append(
            {
                "id": spec,
                "title": m.title or spec,
                "size": m.size_label,
                "desc": m.desc,
                "tag": m.tag,
                "category": m.category,
                "engine": "sherpa-onnx" if m.kind.startswith("sherpa-") else "onnx-asr",
                "runtime_ok": runtime_available(spec),
                "installed": ready,
                "disk_bytes": disk_bytes(spec) if ready else 0,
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
    if spec not in MODELS:
        raise LocalSpeechError(f"未知的语音模型：{spec}")
    model = MODELS[spec]
    folder = model_dir(spec)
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
    if spec not in MODELS:
        return
    with _lock:
        if _model is not None and _model.spec == spec:
            _model = None
    folder = model_dir(spec)
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) and not folder.exists():
            return
        raise LocalSpeechError(f"删除模型失败：{exc.strerror or exc}") from exc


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
    def __init__(self, spec: str):
        import numpy as np

        m = MODELS[spec]
        self.np, self.spec, self.kind = np, spec, m.kind
        self.options = {"language": language(m.languages)} if m.languages else {}
        folder = str(model_dir(spec))
        threads = min(THREADS, os.cpu_count() or 1)

        if m.kind == "sherpa-sensevoice":
            import sherpa_onnx

            self.asr = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model_dir(spec) / "model.int8.onnx"),
                tokens=str(model_dir(spec) / "tokens.txt"),
                num_threads=threads,
                language="auto",
                use_itn=True,
                provider="cpu",
            )
        elif m.kind == "sherpa-paraformer":
            import sherpa_onnx

            self.asr = sherpa_onnx.OfflineRecognizer.from_paraformer(
                paraformer=str(model_dir(spec) / "model.int8.onnx"),
                tokens=str(model_dir(spec) / "tokens.txt"),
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
                m.kind, folder, quantization=m.variant, sess_options=opts, providers=["CPUExecutionProvider"]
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
        options = {"language": language_hint} if language_hint in MODELS[self.spec].languages else self.options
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
            _model = Model(spec)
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
        await asyncio.to_thread(_run, self.name, None)

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        t0 = time.perf_counter()
        text = await asyncio.to_thread(_run, self.name, pcm, rate, self.language_hint)
        self.last_ms = (time.perf_counter() - t0) * 1000
        return text
