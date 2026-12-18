"""On-device neural text-to-speech (TTS) via sherpa-onnx.

Downloads open Chinese/bilingual VITS & MeloTTS models via HF_ENDPOINT
(defaults to https://hf-mirror.com) and synthesizes WAV locally on CPU.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import threading
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

CHUNK = 1 << 20
HF_ENDPOINT = os.environ.get("HF_ENDPOINT", "https://hf-mirror.com").rstrip("/")


class LocalTTSError(RuntimeError):
    pass


_JIEBA_FILES: dict[str, tuple[str, int]] = {
    "dict/hmm_model.utf8": ("dict/hmm_model.utf8", 520_000),
    "dict/idf.utf8": ("dict/idf.utf8", 6_000_000),
    "dict/jieba.dict.utf8": ("dict/jieba.dict.utf8", 5_080_000),
    "dict/pos_dict/char_state_tab.utf8": ("dict/pos_dict/char_state_tab.utf8", 325_000),
    "dict/pos_dict/prob_emit.utf8": ("dict/pos_dict/prob_emit.utf8", 1_690_000),
    "dict/pos_dict/prob_start.utf8": ("dict/pos_dict/prob_start.utf8", 10_000),
    "dict/pos_dict/prob_trans.utf8": ("dict/pos_dict/prob_trans.utf8", 125_000),
    "dict/stop_words.utf8": ("dict/stop_words.utf8", 10_000),
    "dict/user.dict.utf8": ("dict/user.dict.utf8", 2_000),
    "date.fst": ("date.fst", 65_000),
    "new_heteronym.fst": ("new_heteronym.fst", 20_000),
    "number.fst": ("number.fst", 65_000),
    "phone.fst": ("phone.fst", 85_000),
}


@dataclass(frozen=True)
class LocalTTSModel:
    folder: str
    repo: str
    revision: str
    model_file: str
    files: dict[str, tuple[str, int]]
    title: str
    size_label: str
    desc: str
    tag: str
    num_speakers: int = 1


TTS_MODELS: dict[str, LocalTTSModel] = {
    "tts:melo-zh-en": LocalTTSModel(
        "tts-melo-zh-en-int8",
        "csukuangfj/vits-melo-tts-zh_en",
        "main",
        "model.int8.onnx",
        {
            "model.int8.onnx": ("model.int8.onnx", 53_500_000),
            "lexicon.txt": ("lexicon.txt", 6_840_000),
            "tokens.txt": ("tokens.txt", 4_000),
            **_JIEBA_FILES,
        },
        title="MeloTTS 中英女声 (Int8)",
        size_label="70 MB",
        desc="自然流畅的中英混读神经语音，体积小、合成快，离线默认推荐。",
        tag="离线推荐",
        num_speakers=1,
    ),
    "tts:vits-fanchen": LocalTTSModel(
        "tts-vits-zh-fanchen-C",
        "csukuangfj/vits-zh-hf-fanchen-C",
        "main",
        "vits-zh-hf-fanchen-C.onnx",
        {
            "vits-zh-hf-fanchen-C.onnx": ("vits-zh-hf-fanchen-C.onnx", 121_200_000),
            "lexicon.txt": ("lexicon.txt", 2_450_000),
            "tokens.txt": ("tokens.txt", 4_000),
            **_JIEBA_FILES,
        },
        title="VITS 凡尘多音色 (187 说话人)",
        size_label="131 MB",
        desc="内置 187 种中文男女声音色，可自由切换说话人编号（0–186）。",
        tag="多音色",
        num_speakers=187,
    ),
    "tts:vits-theresa": LocalTTSModel(
        "tts-vits-zh-theresa",
        "csukuangfj/vits-zh-hf-theresa",
        "main",
        "theresa.onnx",
        {
            "theresa.onnx": ("theresa.onnx", 122_000_000),
            "lexicon.txt": ("lexicon.txt", 2_450_000),
            "tokens.txt": ("tokens.txt", 4_000),
            **_JIEBA_FILES,
        },
        title="VITS 柔美中文女声",
        size_label="132 MB",
        desc="清晰柔和的中文女声神经语音模型，适合任务结果朗读。",
        tag="清晰女声",
        num_speakers=1,
    ),
}


def tts_root() -> Path:
    root = os.environ.get("MYDIVE_MODELS_DIR")
    if root:
        return Path(root).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/MyDive/models"
    return Path.home() / ".mydive/models"


def model_dir(spec: str) -> Path:
    return tts_root() / TTS_MODELS[spec].folder


def runtime_available() -> bool:
    return importlib.util.find_spec("sherpa_onnx") is not None and importlib.util.find_spec("numpy") is not None


def installed(spec: str) -> bool:
    if spec not in TTS_MODELS:
        return False
    folder = model_dir(spec)
    return all((folder / n).is_file() and (folder / n).stat().st_size > 0 for n in TTS_MODELS[spec].files)


def disk_bytes(spec: str) -> int:
    if spec not in TTS_MODELS:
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
    ok = runtime_available()
    out = []
    for spec, m in TTS_MODELS.items():
        ready = installed(spec)
        out.append(
            {
                "id": spec,
                "title": m.title,
                "size": m.size_label,
                "desc": m.desc,
                "tag": m.tag,
                "num_speakers": m.num_speakers,
                "runtime_ok": ok,
                "installed": ready,
                "disk_bytes": disk_bytes(spec) if ready else 0,
            }
        )
    return out


def install(spec: str, progress: Callable[[float], None] = lambda _: None) -> Path:
    if spec not in TTS_MODELS:
        raise LocalTTSError(f"未知的离线 TTS 模型：{spec}")
    m = TTS_MODELS[spec]
    folder = model_dir(spec)
    folder.mkdir(parents=True, exist_ok=True)
    total = max(1, sum(sz for _, sz in m.files.values()))
    done = 0
    endpoint = os.environ.get("HF_ENDPOINT", HF_ENDPOINT).rstrip("/")
    client = httpx.Client(
        follow_redirects=True,
        trust_env=True,
        timeout=httpx.Timeout(connect=30.0, read=180.0, write=30.0, pool=30.0),
    )
    try:
        for name, (remote, size) in m.files.items():
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() and target.stat().st_size > 0:
                done += size
                progress(min(1.0, done / total))
                continue
            url = f"{endpoint}/{m.repo}/resolve/{m.revision}/{remote}"
            got = 0
            fd, temp_path = tempfile.mkstemp(prefix=f"{target.name}.", suffix=".part", dir=target.parent)
            part = Path(temp_path)
            try:
                with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    with os.fdopen(fd, "wb") as f:
                        for chunk in resp.iter_bytes(CHUNK):
                            got += len(chunk)
                            f.write(chunk)
                            progress(min(0.99, (done + got) / total))
                if got == 0:
                    raise LocalTTSError(f"下载 {name} 为空。")
                part.replace(target)
            except httpx.HTTPError as exc:
                raise LocalTTSError(f"下载失败（{type(exc).__name__}），请检查网络或镜像地址。") from exc
            finally:
                part.unlink(missing_ok=True)
            done += size
    finally:
        client.close()
    progress(1.0)
    return folder


_tts_lock = threading.Lock()
_tts_cached: tuple[str, object] | None = None


def remove(spec: str) -> None:
    global _tts_cached
    if spec not in TTS_MODELS:
        return
    with _tts_lock:
        if _tts_cached is not None and _tts_cached[0] == spec:
            _tts_cached = None
    folder = model_dir(spec)
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise LocalTTSError(f"删除离线 TTS 模型失败：{exc.strerror or exc}") from exc


def _load_tts(spec: str):
    global _tts_cached
    if not runtime_available():
        raise LocalTTSError("缺少 sherpa-onnx 运行时。")
    if not installed(spec):
        raise LocalTTSError(f"离线 TTS 模型 {spec} 尚未下载。")
    with _tts_lock:
        if _tts_cached is not None and _tts_cached[0] == spec:
            return _tts_cached[1]
        import sherpa_onnx

        m = TTS_MODELS[spec]
        folder = model_dir(spec)
        fsts = ",".join(
            str(folder / f) for f in ("phone.fst", "date.fst", "number.fst", "new_heteronym.fst") if (folder / f).is_file()
        )
        cfg = sherpa_onnx.OfflineTtsConfig(
            model=sherpa_onnx.OfflineTtsModelConfig(
                vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                    model=str(folder / m.model_file),
                    lexicon=str(folder / "lexicon.txt"),
                    tokens=str(folder / "tokens.txt"),
                    dict_dir=str(folder / "dict"),
                ),
                num_threads=min(4, os.cpu_count() or 1),
                provider="cpu",
            ),
            rule_fsts=fsts,
        )
        tts = sherpa_onnx.OfflineTts(cfg)
        _tts_cached = (spec, tts)
        return tts


def synthesize_to_wav(spec: str, text: str, *, speed: float = 1.0, sid: int = 0) -> Path:
    """Generate a temporary 16-bit PCM WAV file and return its path."""
    import numpy as np

    tts = _load_tts(spec)
    m = TTS_MODELS[spec]
    speaker = max(0, min(m.num_speakers - 1, int(sid)))
    spd = max(0.6, min(1.8, float(speed or 1.0)))
    audio = tts.generate(text, sid=speaker, speed=spd)
    samples = np.asarray(audio.samples, dtype=np.float32)
    if samples.size == 0:
        raise LocalTTSError("语音合成结果为空。")
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    fd, wav_path = tempfile.mkstemp(prefix="mydive-tts-", suffix=".wav")
    os.close(fd)
    with wave.open(wav_path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(audio.sample_rate))
        wf.writeframes(pcm)
    return Path(wav_path)
