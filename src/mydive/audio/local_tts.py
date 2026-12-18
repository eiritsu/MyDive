"""On-device neural text-to-speech (TTS) via sherpa-onnx.

Supports curated Chinese/bilingual VITS & MeloTTS models PLUS dynamic search
and import of compatible sherpa-onnx VITS repos via HF_ENDPOINT
(defaults to https://hf-mirror.com).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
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
    category: str = "zh"  # comma-separated: zh | multi_spk | bilingual
    num_speakers: int = 1
    custom: bool = False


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
        category="zh,bilingual",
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
        category="zh,multi_spk",
        num_speakers=187,
    ),
    "tts:vits-aishell3": LocalTTSModel(
        "tts-vits-zh-aishell3-int8",
        "csukuangfj/vits-zh-aishell3",
        "main",
        "vits-aishell3.int8.onnx",
        {
            "vits-aishell3.int8.onnx": ("vits-aishell3.int8.onnx", 31_000_000),
            "lexicon.txt": ("lexicon.txt", 2_300_000),
            "tokens.txt": ("tokens.txt", 4_000),
            "date.fst": ("date.fst", 65_000),
            "new_heteronym.fst": ("new_heteronym.fst", 20_000),
            "number.fst": ("number.fst", 65_000),
            "phone.fst": ("phone.fst", 85_000),
        },
        title="VITS AISHELL3 (174 说话人 · Int8)",
        size_label="33 MB",
        desc="超轻量化 174 说话人中文神经语音，下载极快、低内存占用。",
        tag="超轻多音色",
        category="multi_spk",
        num_speakers=174,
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
        category="zh",
        num_speakers=1,
    ),
}


def _custom_store_path() -> Path:
    return Path.home() / ".config" / "mydive" / "custom_tts_models.json"


def _load_custom_models() -> dict[str, LocalTTSModel]:
    p = _custom_store_path()
    if not p.is_file():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, LocalTTSModel] = {}
    for spec, row in (raw.items() if isinstance(raw, dict) else ()):
        if not isinstance(row, dict) or not row.get("repo") or not row.get("files"):
            continue
        files = {
            str(k): (str(v[0]), int(v[1] or 1_000_000))
            for k, v in row["files"].items()
            if isinstance(v, (list, tuple)) and len(v) >= 2
        }
        if not files:
            continue
        out[str(spec)] = LocalTTSModel(
            folder=str(row.get("folder") or re.sub(r"[^a-zA-Z0-9._-]+", "-", str(row["repo"]))),
            repo=str(row["repo"]),
            revision=str(row.get("revision") or "main"),
            model_file=str(row.get("model_file") or next((k for k in files if k.endswith(".onnx")), "")),
            files=files,
            title=str(row.get("title") or row["repo"].split("/")[-1]),
            size_label=str(row.get("size_label") or "ONNX"),
            desc=str(row.get("desc") or f"镜像导入：{row['repo']}"),
            tag=str(row.get("tag") or "镜像扩展"),
            category=str(row.get("category") or "zh"),
            num_speakers=int(row.get("num_speakers") or 1),
            custom=True,
        )
    return out


def _save_custom_models(entries: dict[str, LocalTTSModel]) -> None:
    p = _custom_store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {
        spec: {
            "folder": m.folder,
            "repo": m.repo,
            "revision": m.revision,
            "model_file": m.model_file,
            "files": {k: [v[0], v[1]] for k, v in m.files.items()},
            "title": m.title,
            "size_label": m.size_label,
            "desc": m.desc,
            "tag": m.tag,
            "category": m.category,
            "num_speakers": m.num_speakers,
        }
        for spec, m in entries.items()
    }
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def all_models() -> dict[str, LocalTTSModel]:
    merged = dict(TTS_MODELS)
    merged.update(_load_custom_models())
    return merged


def register_hf_repo(repo: str) -> str:
    """Inspect a HuggingFace sherpa-onnx VITS TTS repo via HF_ENDPOINT and register it."""
    repo_id = repo.strip().strip("/")
    if repo_id.startswith("hf-tts:"):
        repo_id = repo_id[7:]
    if "/" not in repo_id:
        raise LocalTTSError("请输入完整的仓库名，格式如 owner/vits-model-name。")
    spec = f"hf-tts:{repo_id}"
    endpoint = os.environ.get("HF_ENDPOINT", HF_ENDPOINT).rstrip("/")
    try:
        r = httpx.get(f"{endpoint}/api/models/{repo_id}", follow_redirects=True, timeout=15.0)
        if r.status_code >= 400:
            raise LocalTTSError(f"无法读取仓库 {repo_id}（HTTP {r.status_code}）。")
        meta = r.json()
    except httpx.HTTPError as exc:
        raise LocalTTSError(f"访问镜像失败：{exc}") from exc

    sibs = [str(s.get("rfilename") or "") for s in (meta.get("siblings") or []) if s.get("rfilename")]
    onnx_files = [f for f in sibs if f.endswith(".onnx") and "/" not in f] or [f for f in sibs if f.endswith(".onnx")]
    int8_onnx = [f for f in onnx_files if "int8" in f.lower()]
    model_remote = sorted(int8_onnx or onnx_files, key=len)[0] if onnx_files else ""
    tokens_remote = next((f for f in sibs if f == "tokens.txt"), None) or next((f for f in sibs if f.endswith("tokens.txt")), None)
    if not model_remote or not tokens_remote:
        raise LocalTTSError(f"仓库 {repo_id} 缺少兼容的 .onnx 模型或 tokens.txt。")

    files: dict[str, tuple[str, int]] = {
        Path(model_remote).name: (model_remote, 90_000_000),
        "tokens.txt": (tokens_remote, 5_000),
    }
    lex = next((f for f in sibs if f == "lexicon.txt"), None) or next((f for f in sibs if f.endswith("lexicon.txt")), None)
    if lex:
        files["lexicon.txt"] = (lex, 2_500_000)
    for fst in ("date.fst", "new_heteronym.fst", "number.fst", "phone.fst"):
        if fst in sibs:
            files[fst] = (fst, 65_000)
    for f in sibs:
        if f.startswith("dict/") and not f.endswith("/"):
            files[f] = (f, 500_000)

    low = repo_id.lower()
    cat = "zh,bilingual" if ("zh_en" in low or "zh-en" in low or "melo" in low) else "zh" if "zh" in low else "bilingual"
    custom = _load_custom_models()
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", repo_id)
    custom[spec] = LocalTTSModel(
        folder=f"custom-tts-{slug}",
        repo=repo_id,
        revision="main",
        model_file=Path(model_remote).name,
        files=files,
        title=repo_id.split("/")[-1],
        size_label="ONNX",
        desc=f"来自镜像仓库 {repo_id}",
        tag="镜像扩展",
        category=cat,
        num_speakers=1,
        custom=True,
    )
    _save_custom_models(custom)
    return spec


def search_hf(query: str, *, limit: int = 12) -> list[dict]:
    """Search compatible sherpa-onnx VITS TTS repos on HF_ENDPOINT."""
    q = (query or "").strip()
    if not q:
        return []
    endpoint = os.environ.get("HF_ENDPOINT", HF_ENDPOINT).rstrip("/")
    existing = all_models()
    existing_repos = {m.repo.lower(): spec for spec, m in existing.items()}
    seen: set[str] = set()
    out: list[dict] = []
    queries = [q] if "/" in q else [f"csukuangfj/vits {q}", f"sherpa-onnx vits {q}", f"vits-piper {q}"]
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
                if not any(ok in low for ok in ("vits", "melo", "tts", "piper")):
                    continue
                if any(bad in low for bad in ("asr", "whisper", "sense-voice", "paraformer", "so-vits-svc", "sovits", "rvc", "visual-chatgpt")):
                    continue
                seen.add(low)
                spec = existing_repos.get(low, f"hf-tts:{repo}")
                ready = installed(spec) if spec in existing else False
                out.append(
                    {
                        "id": spec,
                        "repo": repo,
                        "title": repo.split("/")[-1],
                        "size": "ONNX",
                        "desc": f"镜像仓库：{repo}",
                        "tag": "在线镜像",
                        "category": "bilingual",
                        "num_speakers": 1,
                        "runtime_ok": runtime_available(),
                        "installed": ready,
                        "disk_bytes": disk_bytes(spec) if ready else 0,
                        "remote": spec not in existing,
                    }
                )
                if len(out) >= limit:
                    return out
    return out


def tts_root() -> Path:
    root = os.environ.get("MYDIVE_MODELS_DIR")
    if root:
        return Path(root).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/MyDive/models"
    return Path.home() / ".mydive/models"


def model_dir(spec: str) -> Path:
    return tts_root() / all_models()[spec].folder


def runtime_available() -> bool:
    return importlib.util.find_spec("sherpa_onnx") is not None and importlib.util.find_spec("numpy") is not None


def installed(spec: str) -> bool:
    reg = all_models()
    if spec not in reg:
        return False
    folder = tts_root() / reg[spec].folder
    return all((folder / n).is_file() and (folder / n).stat().st_size > 0 for n in reg[spec].files)


def disk_bytes(spec: str) -> int:
    reg = all_models()
    if spec not in reg:
        return 0
    folder = tts_root() / reg[spec].folder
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
    for spec, m in all_models().items():
        ready = installed(spec)
        out.append(
            {
                "id": spec,
                "repo": m.repo,
                "title": m.title,
                "size": m.size_label,
                "desc": m.desc,
                "tag": m.tag,
                "category": m.category,
                "num_speakers": m.num_speakers,
                "runtime_ok": ok,
                "installed": ready,
                "disk_bytes": disk_bytes(spec) if ready else 0,
                "custom": m.custom,
            }
        )
    return out


def install(spec: str, progress: Callable[[float], None] = lambda _: None) -> Path:
    if spec.startswith("hf-tts:") and spec not in all_models():
        spec = register_hf_repo(spec[7:])
    reg = all_models()
    if spec not in reg:
        raise LocalTTSError(f"未知的离线 TTS 模型：{spec}")
    m = reg[spec]
    folder = tts_root() / m.folder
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
    reg = all_models()
    if spec not in reg:
        return
    with _tts_lock:
        if _tts_cached is not None and _tts_cached[0] == spec:
            _tts_cached = None
    folder = tts_root() / reg[spec].folder
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise LocalTTSError(f"删除离线 TTS 模型失败：{exc.strerror or exc}") from exc
    if reg[spec].custom:
        custom = _load_custom_models()
        if custom.pop(spec, None) is not None:
            _save_custom_models(custom)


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

        m = all_models()[spec]
        folder = tts_root() / m.folder
        fsts = ",".join(
            str(folder / f) for f in ("phone.fst", "date.fst", "number.fst", "new_heteronym.fst") if (folder / f).is_file()
        )
        lex_path = folder / "lexicon.txt"
        dict_path = folder / "dict"
        cfg = sherpa_onnx.OfflineTtsConfig(
            model=sherpa_onnx.OfflineTtsModelConfig(
                vits=sherpa_onnx.OfflineTtsVitsModelConfig(
                    model=str(folder / m.model_file),
                    lexicon=str(lex_path) if lex_path.is_file() else "",
                    tokens=str(folder / "tokens.txt"),
                    dict_dir=str(dict_path) if dict_path.is_dir() else "",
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
    m = all_models()[spec]
    speaker = max(0, min(max(0, m.num_speakers - 1), int(sid)))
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
