"""Голоса для перевода голосом: английский голос Piper (sherpa-onnx) и ваш тембр поверх него (OpenVoice).

- Голос Piper (models/tts/vits-piper-*) говорит перевод: быстро и с правильным произношением.
- Ваш тембр — «отпечаток» голоса, который считается один раз из ваших реплик в созвонах (левый канал
  стереозаписи — ваш микрофон; берём только куски, где собеседников не слышно). Хранится в Голоса/,
  как и остальные голоса, — личное, в репозиторий не попадает.
- Во время перевода речь Piper перекрашивается в ваш тембр (OpenVoice V2, app/openvoice).
- «Мой голос RVC» — точнее, но медленнее: речь Piper переделывает модель RVC, обученная на вашей речи
  (app/rvc; модель — Голоса/rvc/*.pth и признаки.npy, ContentVec и RMVPE — models/rvc)."""
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

from common import JOBS, MODELS, ROOT, list_jobs, load_settings, read_job
from sysdeps import HIDDEN

TTS_DIR = MODELS / "tts"
OV_DIR = MODELS / "openvoice"
MY_SE = ROOT / "Голоса" / "мой-тембр.pt"
MY_INFO = ROOT / "Голоса" / "мой-тембр.json"
OV_SR = 22050
RVC_DIR = ROOT / "Голоса" / "rvc"
RVC_BASE = MODELS / "rvc" / "rvc" / "models"
RVC_SHIFT = -3            # полутонов, если высота голоса модели неизвестна (Ryan → голос Дэни: так сходство наибольшее)
RVC_F0 = RVC_DIR / "piper-f0.json"      # обычная высота каждого голоса Piper (считается один раз)
RVC_LIFT = 1.5           # полутона выше вашей обычной высоты: так сходство наибольшее (Ryan → Дэни: −4,5 → −3)
COUNT = "1, 2, 3, 4, 5, 6, 7, 8, 9, 10. 11, 12, 13, 14, 15."   # цифры читает голос любого языка
WANT_SEC = 120.0          # столько вашей речи берём для тембра
CLIP = (2.0, 12.0)        # куски такой длины (с)

_lock = threading.Lock()
_rvc_lock = threading.Lock()   # модель RVC одна — загрузка и фразы по очереди
_cache = {}


# ---------- голоса Piper ----------

def piper_voices() -> dict:
    """Скачанные голоса Piper: {"ryan": папка} (имя — из названия модели en_US-ryan-medium)."""
    out = {}
    for d in sorted(TTS_DIR.glob("vits-piper-*")):
        onnx = next(d.glob("*.onnx"), None)
        if onnx and (d / "tokens.txt").exists():
            out[onnx.stem.split("-")[1]] = d
    return out


def ascii_path(p: Path) -> str:
    """espeak-ng (внутри Piper) не открывает пути с кириллицей — в Windows даём короткое имя (8.3)."""
    p = str(p)
    if p.isascii():
        return p
    from sysdeps import IS_WIN
    if IS_WIN:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.kernel32.GetShortPathNameW(p, buf, 1024) and buf.value.isascii():
            return buf.value
    return p


def _piper(name: str):
    key = "piper:" + name
    if key not in _cache:
        import sherpa_onnx
        d = piper_voices()[name]
        onnx = next(d.glob("*.onnx"))
        cfg = sherpa_onnx.OfflineTtsConfig(model=sherpa_onnx.OfflineTtsModelConfig(
            vits=sherpa_onnx.OfflineTtsVitsModelConfig(model=ascii_path(onnx), tokens=ascii_path(d / "tokens.txt"),
                                                         data_dir=ascii_path(d / "espeak-ng-data")),
            num_threads=load_settings()["threads"], provider="cpu"))
        _cache[key] = sherpa_onnx.OfflineTts(cfg)
    return _cache[key]


def piper_lang(name: str) -> str:
    d = piper_voices().get(name)
    onnx = next(d.glob("*.onnx"), None) if d else None
    return onnx.stem.split("-")[0].split("_")[0] if onnx else ""


def speak_piper(text: str, name: str) -> tuple:
    """Текст → (звук float32, частота)."""
    tts = _piper(name)
    a = tts.generate(text, sid=0, speed=1.0)
    return np.asarray(a.samples, dtype=np.float32), a.sample_rate


# ---------- перекраска OpenVoice ----------

def converter_ready() -> bool:
    return (OV_DIR / "checkpoint.pth").exists() and (OV_DIR / "config.json").exists()


def _converter():
    if "ov" not in _cache:
        import torch
        from openvoice.models import SynthesizerTrn
        torch.set_num_threads(load_settings()["threads"])
        hp = json.loads((OV_DIR / "config.json").read_text(encoding="utf-8"))
        m = SynthesizerTrn(0, hp["data"]["filter_length"] // 2 + 1, n_speakers=hp["data"]["n_speakers"], **hp["model"])
        sd = torch.load(str(OV_DIR / "checkpoint.pth"), map_location="cpu", weights_only=False)
        m.load_state_dict(sd["model"], strict=False)
        m.eval()
        _cache["ov"] = (m, hp["data"])
    return _cache["ov"]


def _spec(audio: np.ndarray, d: dict):
    """Линейная спектрограмма — как spectrogram_torch в OpenVoice (center=False, отражение по краям)."""
    import torch
    y = torch.from_numpy(np.clip(audio, -1, 1).astype(np.float32))[None]
    n, hop, win = d["filter_length"], d["hop_length"], d["win_length"]
    pad = (n - hop) // 2
    y = torch.nn.functional.pad(y[:, None], (pad, pad), mode="reflect")[:, 0]
    s = torch.stft(y, n, hop_length=hop, win_length=win, window=torch.hann_window(win), center=False,
                   normalized=False, onesided=True, return_complex=True)
    return torch.sqrt(s.real ** 2 + s.imag ** 2 + 1e-6)


def resample(audio: np.ndarray, sr: int, to: int) -> np.ndarray:
    if sr == to or not len(audio):
        return audio.astype(np.float32)
    try:
        import torch
        import torchaudio.functional as AF
    except ImportError:                    # без PyTorch (Mac без речевых библиотек) — попроще, но работает
        x = np.arange(0, len(audio), sr / to)
        return np.interp(x, np.arange(len(audio)), audio).astype(np.float32)
    return AF.resample(torch.from_numpy(audio.astype(np.float32)), sr, to).numpy()


def embed(clips: list):
    """Отпечаток тембра по кускам речи (22 050 Гц): среднее по кускам, как extract_se в OpenVoice."""
    import torch
    m, d = _converter()
    gs = []
    with torch.no_grad():
        for c in clips:
            gs.append(m.ref_enc(_spec(c, d).transpose(1, 2)).unsqueeze(-1))
    return torch.stack(gs).mean(0)


def piper_se(name: str):
    """Отпечаток самого голоса Piper — от него перекраска отталкивается. Считается один раз.
    Ваши записи — 16 кГц (без верхних частот), поэтому и Piper слушаем так же: иначе разницу в «глухости»
    перекраска принимает за разницу голосов (по замеру сходство с вами 0,45 против 0,31)."""
    import torch
    path = piper_voices()[name] / "тембр-16к.pt"
    if path.exists():
        return torch.load(str(path))
    lines = ["Good morning, everyone. Let's start with the status of the project.",
             "We tested the new version yesterday, and most of the issues are already fixed.",
             "I think we can show it to the customer next week, if nobody objects.",
             "Please send me the numbers by Friday, so I can prepare the report.",
             "There is one more question about the schedule that we need to discuss."]
    clips = [resample(resample(*speak_piper(t, name), 16000), 16000, OV_SR) for t in lines]
    se = embed(clips)
    torch.save(se, str(path))
    return se


def convert(audio: np.ndarray, src_se, tgt_se, tau: float = 0.7) -> np.ndarray:
    """Речь (22 050 Гц) → та же речь с тембром tgt_se."""
    import torch
    m, d = _converter()
    with torch.no_grad():
        spec = _spec(audio, d)
        out = m.voice_conversion(spec, torch.LongTensor([spec.size(-1)]), sid_src=src_se, sid_tgt=tgt_se, tau=tau)[0]
    return out[0, 0].numpy().astype(np.float32)


# ---------- ваш тембр ----------

def _decode(path: Path, ch: int) -> np.ndarray:
    from asr import ffmpeg_exe
    pcm = subprocess.run([ffmpeg_exe(), "-nostdin", "-loglevel", "error", "-i", str(path), "-vn",
                          "-af", f"pan=mono|c0=c{ch}", "-ar", str(OV_SR), "-f", "s16le", "-"],
                         capture_output=True, check=True, **HIDDEN).stdout
    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768


def my_clips(progress=None, want: float = WANT_SEC, max_jobs: int = 12) -> list:
    """Ваши чистые куски речи из созвонов: микрофон говорит, звук компьютера молчит."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    clips, total = [], 0.0
    jobs = [(d, j) for d, j in list_jobs() if j.get("status") == "done" and j.get("recorded") == "both"]
    for n, (d, j) in enumerate(jobs[:max_jobs]):
        src = next((p for p in (d / "черновики").glob("исходник.*")), None)
        if not src:
            continue
        if progress:
            progress(f"Слушаю «{j.get('name', '')}»", total / want)
        try:
            mic, sysa = _decode(src, 0), _decode(src, 1)
        except (subprocess.CalledProcessError, OSError):
            continue
        mic16 = resample(mic, OV_SR, 16000)
        for ts in get_speech_timestamps(mic16, VadOptions(min_silence_duration_ms=400, speech_pad_ms=100),
                                        sampling_rate=16000):
            a, b = int(ts["start"] * OV_SR / 16000), int(ts["end"] * OV_SR / 16000)
            sec = (b - a) / OV_SR
            if not CLIP[0] <= sec <= CLIP[1]:
                continue
            m_rms = float(np.sqrt(np.mean(mic[a:b] ** 2)))
            s_rms = float(np.sqrt(np.mean(sysa[a:b] ** 2))) if b <= len(sysa) else 0.0
            if m_rms < 0.01 or s_rms > m_rms / 6:         # тихо или слышно собеседника — не берём
                continue
            clips.append(mic[a:b] / max(1e-3, np.abs(mic[a:b]).max()) * 0.9)
            total += sec
            if total >= want:
                return clips
    return clips


def build_my_voice(progress=None) -> dict:
    """Собрать ваш тембр. Возвращает сведения о нём (сколько речи взято)."""
    import torch
    with _lock:
        clips = my_clips(progress)
        sec = sum(len(c) for c in clips) / OV_SR
        if sec < 20:
            raise RuntimeError("Мало вашей чистой речи в созвонах — нужно хотя бы 20 секунд "
                               "(записи «Созвон», где собеседников в этот момент не слышно)")
        if progress:
            progress("Считаю тембр", 0.95)
        se = embed(clips)
        MY_SE.parent.mkdir(parents=True, exist_ok=True)
        torch.save(se, str(MY_SE))
        info = {"at": time.time(), "sec": round(sec), "clips": len(clips)}
        MY_INFO.write_text(json.dumps(info), encoding="utf-8")
        _cache.pop("my", None)
        return info


def my_voice_info() -> dict:
    try:
        return json.loads(MY_INFO.read_text(encoding="utf-8")) if MY_SE.exists() else {}
    except (OSError, ValueError):
        return {}


def _my_se():
    import torch
    if "my" not in _cache:
        _cache["my"] = torch.load(str(MY_SE))
    return _cache["my"]


# ---------- RVC ----------

def _rvc_feats(pth: Path) -> Path:
    """Признаки обучения модели: <имя>.npy рядом с ней (так сохраняет обучение в Qamyal) или общий признаки.npy."""
    own = pth.with_suffix(".npy")
    return own if own.exists() else RVC_DIR / "признаки.npy"


def rvc_model():
    """Модель RVC вашего голоса (самая свежая .pth) или None, если её нет или не хватает файлов."""
    pth = max(RVC_DIR.glob("*.pth"), key=lambda f: f.stat().st_mtime, default=None)
    if not pth:
        return None
    need = (_rvc_feats(pth), RVC_BASE / "predictors" / "rmvpe.pt",
            RVC_BASE / "embedders" / "contentvec" / "pytorch_model.bin")
    return pth if all(f.exists() for f in need) else None


def _rvc():
    pth = rvc_model()
    key = (pth, pth.stat().st_mtime if pth else 0)
    with _rvc_lock:
        if _cache.get("rvc_key") != key:
            from rvc import Voice
            _cache.pop("rvc", None)
            _cache["rvc"] = Voice(pth, _rvc_feats(pth), RVC_BASE)
            _cache["rvc_key"] = key
        return _cache["rvc"]


def _rvc_shift(name: str, v) -> float:
    """На сколько полутонов сдвинуть голос Piper, чтобы его высота стала как у владельца модели RVC
    (<модель>.json: {"f0": Гц}). Высота голоса Piper — по счёту до 15, один раз на голос."""
    try:
        target = json.loads(rvc_model().with_suffix(".json").read_text(encoding="utf-8"))["f0"]
    except (OSError, ValueError, KeyError, AttributeError):
        return RVC_SHIFT
    try:
        known = json.loads(RVC_F0.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        known = {}
    if name not in known:
        audio, sr = speak_piper(COUNT, name)
        f0 = v.rmvpe.infer_from_audio(resample(audio, sr, 16000), thred=0.03)
        known[name] = round(float(np.median(f0[f0 > 0])), 1)
        RVC_F0.write_text(json.dumps(known), encoding="utf-8")
    return round((12 * float(np.log2(target / known[name])) + RVC_LIFT) * 2) / 2


# ---------- обучение RVC на вашей речи ----------
# Сама работа — отдельным процессом (app/rvc/train.py): он копит память, поэтому идёт кусками по RVC_CHUNK эпох,
# а Qamyal перезапускает его. Прервали (закрыли Qamyal, «Остановить») — «Продолжить» идёт с последней эпохи.

RVC_WORK = ROOT / "Голоса" / "rvc-обучение"
RVC_MODEL_NAME = "мой-голос-rvc"
RVC_EPOCHS = 40           # на 15 минутах речи 35 и 100 эпох звучат одинаково (проверено на голосе Дэни)
RVC_CHUNK = 4            # процесс обучения копит память: на Mac с 8 ГБ к ~8-й эпохе её не хватает
RVC_WANT_SEC = 900.0      # 15 минут вашей речи — столько было у первой модели
RVC_MIN_SEC = 300.0


def rvc_can_train() -> bool:
    import components
    return components.rvc_ready()


def rvc_device() -> str:
    """На чём пойдёт обучение: cuda, mps (Mac с чипом Apple) или cpu (очень долго)."""
    import torch
    if torch.cuda.is_available():
        return "cuda"
    return "mps" if torch.backends.mps.is_available() else "cpu"


def rvc_train_state() -> dict:
    try:
        return json.loads((RVC_WORK / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _rvc_step(cmd: str, stop: threading.Event, *extra) -> None:
    """Один запуск app/rvc/train.py (prepare или train); stop — остановить его."""
    import sys
    log = (RVC_WORK / "log.txt").open("ab")
    try:
        p = subprocess.Popen([sys.executable, "-X", "utf8", "-m", "rvc.train", cmd, str(RVC_WORK), str(RVC_BASE),
                              *map(str, extra)], cwd=str(Path(__file__).parent), stdout=log, stderr=log, **HIDDEN)
        while p.poll() is None:
            if stop.wait(1.0):
                p.kill()
                p.wait()
                raise RuntimeError("Обучение остановлено. «Продолжить» начнёт с последней сохранённой эпохи.")
    finally:
        log.close()
    if p.returncode:
        raise RuntimeError(rvc_train_state().get("error") or f"Обучение прервалось (код {p.returncode})")


def train_rvc(progress, stop: threading.Event) -> None:
    """Обучить «Мой голос RVC»: ваша речь из созвонов → модель в Голоса/rvc. progress(шаг, доля)."""
    import shutil
    import soundfile as sf

    def look(step, pct):                      # поиск речи идёт минуты: «Остановить» должна работать и здесь
        if stop.is_set():
            raise RuntimeError("Обучение остановлено.")
        progress(step, pct * 0.05)

    RVC_WORK.mkdir(parents=True, exist_ok=True)
    st = rvc_train_state()
    if st.get("stage") not in ("prepared", "train", "done"):
        clips = my_clips(look, want=RVC_WANT_SEC, max_jobs=300)
        sec = sum(len(c) for c in clips) / OV_SR
        if sec < RVC_MIN_SEC:
            raise RuntimeError(f"Мало вашей чистой речи в созвонах: нашлось {round(sec / 60, 1)} мин, нужно хотя бы "
                               f"{round(RVC_MIN_SEC / 60)} (записи «Созвон», где собеседников в этот момент не слышно)")
        shutil.rmtree(RVC_WORK / "clips", ignore_errors=True)
        (RVC_WORK / "clips").mkdir()
        for i, c in enumerate(clips):
            sf.write(str(RVC_WORK / "clips" / f"{i:04d}.wav"), c, OV_SR, subtype="PCM_16")
        progress("Готовлю речь к обучению", 0.05)
        _rvc_step("prepare", stop)
    while rvc_train_state().get("stage") != "done":
        progress("Обучаю ваш голос", 0.05)
        before = rvc_train_state().get("saved", 0)
        _rvc_step("train", stop, RVC_EPOCHS, RVC_CHUNK)
        if rvc_train_state().get("stage") != "done" and rvc_train_state().get("saved", 0) <= before:
            raise RuntimeError("Обучение не продвигается — подробности в Голоса/rvc-обучение/log.txt")
    RVC_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(RVC_WORK / "признаки.npy", RVC_DIR / f"{RVC_MODEL_NAME}.npy")
    shutil.copyfile(RVC_WORK / "голос.json", RVC_DIR / f"{RVC_MODEL_NAME}.json")
    (RVC_DIR / f"{RVC_MODEL_NAME}.dec.onnx").unlink(missing_ok=True)
    os.replace(RVC_WORK / "model.pth", RVC_DIR / f"{RVC_MODEL_NAME}.pth")
    shutil.rmtree(RVC_WORK, ignore_errors=True)       # куски речи и черновики обучения (≈ 1,5 ГБ) больше не нужны



# ---------- для переводчика ----------

def voices(lang: str) -> list:
    """Голоса для языка: [{"id", "name"}]. id: "sys:<имя голоса системы>", "piper:<имя>", "mine:<имя>", "rvc:<имя>"."""
    from sysdeps import tts_voices
    out = []
    for name, _ in piper_voices().items():
        if piper_lang(name) == lang:
            out.append({"id": f"piper:{name}", "name": name.capitalize()})
            if converter_ready() and MY_SE.exists():
                out.append({"id": f"mine:{name}", "name": f"Мой голос (на основе {name.capitalize()})"})
            if rvc_model():
                out.append({"id": f"rvc:{name}", "name": f"Мой голос RVC (на основе {name.capitalize()})"})
    sys_v = [v for v in tts_voices() if v["lang"].lower().startswith(lang.lower())
             and v["name"].split(" (")[0].lower() not in NOVELTY]
    sys_v.sort(key=lambda v: v["name"].split(" (")[0] not in PREFERRED)
    out += [{"id": f"sys:{v['name']}", "name": v["name"]} for v in sys_v]
    return out


# шуточные голоса macOS — для перевода в звонок не годятся; хорошие — первыми
NOVELTY = {"albert", "bad news", "bahh", "bells", "boing", "bubbles", "cellos", "good news", "jester", "organ",
           "superstar", "trinoids", "whisper", "wobble", "zarvox", "junior", "ralph", "fred", "kathy"}
PREFERRED = ("Samantha", "Daniel", "Anna", "Thomas", "Amélie", "Mónica", "Alice", "Yelda", "Tingting")


def warm(voice_id: str) -> None:
    """Загрузить модели заранее — при включении перевода, а не на первой фразе."""
    kind, _, name = voice_id.partition(":")
    if kind in ("piper", "mine", "rvc"):
        _piper(name)
    if kind == "rvc":
        _rvc()
    if kind == "mine":
        _converter()
        piper_se(name)
        _my_se()
    if kind in ("piper", "mine", "rvc"):
        speak("Hello, this is a test.", voice_id)       # первый проход модели в разы медленнее — делаем его сейчас


def speak(text: str, voice_id: str, out_sr: int = 16000) -> np.ndarray:
    """Текст → звук float32 с частотой out_sr выбранным голосом."""
    kind, _, name = voice_id.partition(":")
    if kind == "sys":
        import tempfile
        import soundfile as sf
        from sysdeps import tts_wav
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "say.wav"
            tts_wav(text, name, path)
            audio, sr = sf.read(str(path), dtype="float32")
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        return resample(audio, sr, out_sr)
    audio, sr = speak_piper(text, name)
    if kind == "mine":
        audio = convert(resample(audio, sr, OV_SR), piper_se(name), _my_se())
        sr = OV_SR
    elif kind == "rvc":
        v = _rvc()
        with _rvc_lock:
            audio, sr = v.convert(audio, sr, shift=_rvc_shift(name, v)), v.sr
    return resample(audio, sr, out_sr)
