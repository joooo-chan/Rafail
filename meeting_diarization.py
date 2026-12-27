"""Диаризация спикеров (Speaker Clips): разделение удалённых участников созвона.

Рафаил пишет системный звук (loopback) одним миксом — все удалённые голоса
смешаны. Этот модуль по каждому фрагменту речи считает эмбеддинг голоса
(WeSpeaker ResNet34, ONNX, публичная модель без токена) и кластеризует их
онлайн — помечает реплики «Участник 1/2/3». Микрофон (сам пользователь) всегда
«Я» и диаризацию не проходит.

Модель: Alkd/speaker-embedding-onnx (cc-by-4.0), скачивается один раз в models/.
Признаки: Kaldi fbank 80 (через torchaudio.compliance.kaldi.fbank), ONNX-бэкбон
ResNet34 -> 256-мерный эмбеддинг, L2-нормализация, косинусная онлайн-кластеризация.
"""
from __future__ import annotations

import logging
from pathlib import Path

import numpy as np

log = logging.getLogger("rafail.diarization")

PROJECT_ROOT = Path(__file__).resolve().parent

DEFAULT_REPO = "Alkd/speaker-embedding-onnx"
DEFAULT_FILE = "model.onnx"
EMBED_DIM = 256


def _download_model(url: str, dest: Path) -> Path:
    import socket

    import requests

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    _orig = socket.getaddrinfo

    def _ipv4_only(*args, **kwargs):
        return [r for r in _orig(*args, **kwargs) if r[0] == socket.AF_INET]

    try:
        last: Exception | None = None
        for _attempt in range(3):
            try:
                with requests.get(url, stream=True, timeout=60) as r:
                    r.raise_for_status()
                    with open(tmp, "wb") as f:
                        for chunk in r.iter_content(chunk_size=1 << 20):
                            if chunk:
                                f.write(chunk)
                break
            except requests.RequestException as exc:
                last = exc
                # IPv6-путь к huggingface.co на этой машине падает (SSL EOF /
                # таймаут) — со второй попытки форсируем IPv4.
                socket.getaddrinfo = _ipv4_only
        else:
            raise last
    finally:
        socket.getaddrinfo = _orig

    tmp.replace(dest)
    return dest


def fbank_features(pcm: bytes, rate: int = 16000) -> np.ndarray | None:
    """int16 PCM -> Kaldi fbank (T, 80) float32, с вычитанием среднего по бинам.

    Рецепт обязан совпадать с экспортом WeSpeaker (см. README модели):
    kaldi.fbank(wav * 32768, 80 мел, 25/10 мс, hamming, snip_edges, dither=0),
    затем вычитание среднего по каждой частоте.
    """
    try:
        import torch
        import torchaudio.compliance.kaldi as kaldi
    except Exception as exc:  # torch/torchaudio недоступны — диаризация выключена
        log.warning("диаризация недоступна: %s", exc)
        return None
    if len(pcm) < rate // 4:   # меньше ~0.25 с — эмбеддинг будет шумом
        return None
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    t = torch.from_numpy(x).unsqueeze(0)   # (1, samples)
    feats = kaldi.fbank(
        t * 32768.0,
        num_mel_bins=80,
        frame_length=25,
        frame_shift=10,
        round_to_power_of_two=True,
        window_type="hamming",
        use_energy=False,
        snip_edges=True,
        dither=0.0,
        sample_frequency=rate,
    )  # (T, 80)
    feats = feats - feats.mean(dim=0)
    return feats.numpy().astype(np.float32)


class SpeakerDiarizer:
    """Онлайн-диаризация удалённых спикеров по эмбеддингам голоса."""

    def __init__(self, cfg: dict | None = None, model_dir: Path | None = None):
        cfg = cfg or {}
        dcfg = (((cfg.get("sensors", {}) or {}).get("meetings", {}) or {})
                .get("diarization", {}) or {})
        self.enabled: bool = dcfg.get("enabled", True)
        self.repo = dcfg.get("embedding_model", DEFAULT_REPO) or DEFAULT_REPO
        self.file = dcfg.get("embedding_file", DEFAULT_FILE) or DEFAULT_FILE
        self.model_dir: Path = model_dir or (PROJECT_ROOT / "models")
        self.threshold: float = float(dcfg.get("cosine_threshold", 0.6))
        self.max_speakers: int = int(dcfg.get("max_speakers", 12))
        self._session = None
        self._centroids: list[np.ndarray] = []
        self._labels: list[str] = []
        self._counts: list[int] = []

    # --- модель ---
    def _model_path(self) -> Path:
        return self.model_dir / "speaker_embedding.onnx"

    def _ensure_model(self):
        if self._session is not None:
            return self._session
        import onnxruntime as ort
        path = self._model_path()
        if not path.exists():
            url = f"https://huggingface.co/{self.repo}/resolve/main/{self.file}"
            log.info("скачиваю модель диаризации: %s", self.repo)
            _download_model(url, path)
        self._session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        return self._session

    # --- эмбеддинг ---
    def embed(self, pcm: bytes) -> np.ndarray | None:
        if not self.enabled or not pcm:
            return None
        feats = fbank_features(pcm)
        if feats is None or feats.shape[0] < 2:
            return None
        try:
            sess = self._ensure_model()
            out = sess.run(["embedding"],
                           {"input_features": feats[None, :, :]})[0]
        except Exception:
            log.exception("диаризация: сбой эмбеддинга")
            return None
        v = np.asarray(out, dtype=np.float32).reshape(-1)
        if v.shape[0] == 0:
            return None
        n = float(np.linalg.norm(v))
        if n < 1e-6:
            return None
        return v / n

    # --- кластеризация ---
    def _assign(self, v: np.ndarray) -> str:
        best_i, best_s = -1, self.threshold
        for i, c in enumerate(self._centroids):
            s = float(np.dot(v, c))
            if s > best_s:
                best_s, best_i = s, i
        if best_i >= 0:
            # скользящее среднее центроида, нормируем
            self._centroids[best_i] = self._l2(self._centroids[best_i] * self._counts[best_i] + v)
            self._counts[best_i] += 1
            return self._labels[best_i]
        if len(self._centroids) >= self.max_speakers:
            return "Участники"   # сверх лимита — без разделения
        label = f"Участник {len(self._centroids) + 1}"
        self._centroids.append(v)
        self._counts.append(1)
        self._labels.append(label)
        return label

    @staticmethod
    def _l2(v: np.ndarray) -> np.ndarray:
        n = float(np.linalg.norm(v))
        return v / n if n > 1e-9 else v

    def identify(self, pcm: bytes) -> str | None:
        """Метка спикера для фрагмента loopback, или None (нет эмбеддинга)."""
        if not self.enabled:
            return None
        v = self.embed(pcm)
        if v is None:
            return None
        return self._assign(v)

    def reset(self) -> None:
        """Сброс кластеров — в начале каждой встречи спикеры считаются заново."""
        self._centroids = []
        self._labels = []
        self._counts = []

    def speakers(self) -> list[str]:
        return list(self._labels)
