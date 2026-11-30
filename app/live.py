"""Живая расшифровка во время записи: отставание ~10–20 с.
Русский — GigaAM по кускам речи; другие языки — Whisper (сам узнаёт язык).
Через 15–30 с готовые соседние фразы переслушиваются одним куском: у модели больше контекста,
поэтому слова на стыках, знаки препинания и заглавные буквы выходят точнее. Уточнённая фраза
заменяет прежние (в окне строка меняется на месте).
Работает отдельным процессом (LiveProcess): после записи он завершается, и память модели (~2 ГБ)
гарантированно возвращается системе — внутри сервера Python её не отдавал."""
import json
import queue
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

from common import load_settings
from sysdeps import HIDDEN, pipe_python

SR = 16000
HEAD = struct.Struct("<dI")    # кусок звука в трубе: время записи (с), число отсчётов float32
MAX_CHUNK = 18.0       # с — дольше не ждём паузы, режем принудительно
MIN_PAUSE = 0.6        # с тишины после речи — конец фразы
RING = 60.0            # с звука держим для уточнения
REFINE_SPAN = 22.0     # с — длиннее кусок модель не берёт
REFINE_GAP = 1.5       # с — фразы с паузой больше не склеиваем: это уже разные мысли
REFINE_SETTLE = 8.0    # с после фразы ждём: вдруг следующая к ней ещё присоединится


def live_whisper() -> str:
    """Whisper для живого текста — самый лёгкий из скачанных: он должен успевать за разговором."""
    from components import WHISPER_MODELS, whisper_dir, whisper_downloaded
    for key in sorted(WHISPER_MODELS, key=lambda k: WHISPER_MODELS[k]["speed"]):
        if whisper_downloaded(key):
            return str(whisper_dir(key)) if (whisper_dir(key) / "model.bin").exists() else key
    return ""


class Live:
    def __init__(self, lang: str = "ru"):
        self.lang = lang or "ru"
        self.buf = np.zeros(0, dtype=np.float32)
        self.buf_t = 0.0               # время записи, с которого начинается buf
        self.ring = np.zeros(0, dtype=np.float32)
        self.ring_t = 0.0              # время записи, с которого начинается ring
        self.segments = []             # [{"t": начало, "e": конец, "text": …, "lang"?: …}]
        self.fixes = []                # уточнения: {"i": фраза, "text": …, "merged": [поглощённые фразы]}
        self.refined = set()           # фразы, которые уже переслушаны
        self.lock = threading.Lock()
        self.running = True
        self.ready = False
        self.error = ""
        self.done_t = 0.0              # до какого времени записи текст уже готов
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def feed(self, block: np.ndarray, t: float) -> None:
        with self.lock:
            if not len(self.buf):
                self.buf_t = t
            self.buf = np.concatenate([self.buf, block])
            if not len(self.ring):
                self.ring_t = t
            elif abs(self.ring_t + len(self.ring) / SR - t) > 0.5:     # разрыв во времени (пауза записи)
                self.ring, self.ring_t = np.zeros(0, dtype=np.float32), t
            self.ring = np.concatenate([self.ring, block])
            extra = len(self.ring) - int(RING * SR)
            if extra > 0:
                self.ring = self.ring[extra:]
                self.ring_t += extra / SR

    def lag(self, now: float) -> float:
        return round(max(0.0, now - self.done_t), 1)

    def stop(self) -> list:
        self.running = False
        self.thread.join(timeout=60)
        return self.segments

    # ---------- распознавание ----------

    def _load(self):
        threads = load_settings()["threads"]
        if self.lang == "ru":
            import asr
            model = asr.load_gigaam(threads)
            return lambda audio: (asr.gigaam_text(model, audio), "")
        from faster_whisper import WhisperModel
        from common import MODELS
        path = live_whisper()
        if not path:
            raise RuntimeError("Whisper не скачан — живой текст на других языках недоступен")
        model = WhisperModel(path, device="cpu", compute_type="int8", cpu_threads=threads,
                             download_root=str(MODELS / "whisper"))
        lang = None if self.lang == "auto" else self.lang

        def run(audio):
            segs, info = model.transcribe(audio, language=lang, beam_size=1, vad_filter=False,
                                          condition_on_previous_text=False, without_timestamps=True)
            return " ".join(s.text.strip() for s in segs).strip(), info.language
        return run

    def _loop(self):
        from faster_whisper.vad import VadOptions, get_speech_timestamps

        try:
            recognize = self._load()
        except Exception as e:  # noqa: BLE001 — без модели живого текста нет, запись идёт дальше
            self.error = str(e)[:200]
            self.ready = True
            return
        self.ready = True
        opts = VadOptions(min_silence_duration_ms=int(MIN_PAUSE * 1000), speech_pad_ms=150)
        final = False
        while True:
            if not self.running:
                final = True
            with self.lock:
                buf, t0 = self.buf.copy(), self.buf_t
            dur = len(buf) / SR
            if dur < 2.0 and not final:
                if not self._refine(recognize):
                    time.sleep(0.5)
                continue
            speech = get_speech_timestamps(buf, opts, sampling_rate=SR) if dur >= 0.5 else []
            # где резать: конец последней фразы, после которой уже есть пауза
            cut = 0
            for sp in speech:
                if (len(buf) - sp["end"]) / SR >= MIN_PAUSE:
                    cut = sp["end"]
            if final:
                cut = len(buf)
            elif not cut and dur >= MAX_CHUNK:
                cut = len(buf)
            if not cut:
                if not speech:                         # одна тишина — выбрасываем, кроме хвоста
                    self._drop(max(0, len(buf) - SR // 2))
                    self.done_t = max(self.done_t, self.buf_t)      # в тишине ждать нечего: текст «готов»
                if final:
                    break
                if not self._refine(recognize):
                    time.sleep(0.5)
                continue
            parts = [sp for sp in speech if sp["start"] < cut]
            if parts:
                a, b = parts[0]["start"], min(parts[-1]["end"], cut)
                piece = buf[a:b]
                for k in range(0, len(piece), int(22 * SR)):     # GigaAM берёт до 25 с
                    sub = piece[k:k + int(22 * SR)]
                    if len(sub) < SR // 4:
                        continue
                    try:
                        text, lang = recognize(sub)
                    except Exception:  # noqa: BLE001 — живой текст необязателен
                        text, lang = "", ""
                    if text:
                        seg = {"t": round(t0 + (a + k) / SR, 1), "e": round(t0 + (a + k + len(sub)) / SR, 1),
                               "text": text}
                        if lang:
                            seg["lang"] = lang
                        self.segments.append(seg)
            self._drop(cut)
            self.done_t = t0 + cut / SR
            if final:
                break

    def _refine(self, recognize) -> bool:
        """Переслушать группу соседних готовых фраз одним куском. True — была работа."""
        segs, n = self.segments, len(self.segments)
        i = 0
        while i < n:
            if i in self.refined or not segs[i].get("text"):
                i += 1
                continue
            j = i
            while j + 1 < n and j + 1 not in self.refined and segs[j + 1].get("text") \
                    and segs[j + 1]["t"] - segs[j]["e"] < REFINE_GAP and segs[j + 1]["e"] - segs[i]["t"] <= REFINE_SPAN:
                j += 1
            # группа закрыта, если за ней уже есть фраза или после неё давно тишина
            closed = j + 1 < n or self.done_t - segs[j]["e"] >= REFINE_SETTLE
            if not closed:
                return False
            self.refined.update(range(i, j + 1))
            if j == i:                                  # одна фраза — та же модель скажет то же самое
                i += 1
                continue
            with self.lock:
                a = int((segs[i]["t"] - 0.15 - self.ring_t) * SR)
                b = int((segs[j]["e"] + 0.15 - self.ring_t) * SR)
                audio = self.ring[max(0, a):max(0, b)].copy() if a >= 0 else None
            if audio is None or len(audio) < SR:        # звук уже ушёл из памяти
                i = j + 1
                continue
            try:
                text, _ = recognize(audio)
            except Exception:  # noqa: BLE001
                text = ""
            if text:
                self.fixes.append({"i": i, "text": text, "e": segs[j]["e"], "merged": list(range(i + 1, j + 1))})
            return True
        return False

    def _drop(self, n: int) -> None:
        with self.lock:
            self.buf = self.buf[n:]
            self.buf_t += n / SR


class LiveProcess:
    """Тот же интерфейс, что у Live, но модель живёт в дочернем процессе: звук — ему в stdin,
    готовые фразы и уточнения — обратно строками JSON.

    Каждая фраза несёт rev — номер последнего изменения (новая, уточнена, переведена):
    окно спрашивает «что изменилось после rev N» и обновляет только эти строки."""

    def __init__(self, lang: str = "ru"):
        self.segments = []
        self.ready = False
        self.error = ""
        self.done_t = 0.0
        self.rev = 0
        self.lock = threading.Lock()
        self.proc = subprocess.Popen([pipe_python(), "-X", "utf8", str(Path(__file__).resolve()), "--child",
                                      "--lang", lang or "ru"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, cwd=str(Path(__file__).parent), **HIDDEN)
        self.thread = threading.Thread(target=self._listen, daemon=True)
        self.thread.start()
        # звук отдаём из своего потока: пока дочерний процесс запускается и грузит модель, он не читает stdin,
        # канал заполняется — и запись (а с ней таймер) не должна этого ждать
        self.outq = queue.Queue(maxsize=6000)      # ~10 мин по 0,1 с; больше — живой текст пропустит кусок
        self.sender = threading.Thread(target=self._send, daemon=True)
        self.sender.start()

    def feed(self, block: np.ndarray, t: float) -> None:
        try:
            self.outq.put_nowait(HEAD.pack(t, len(block)) + block.astype("<f4").tobytes())
        except queue.Full:
            pass                                   # живой текст необязателен, запись идёт дальше

    def _send(self) -> None:
        while (data := self.outq.get()) is not None:
            try:
                self.proc.stdin.write(data)
            except (OSError, ValueError):
                pass                               # процесс упал — дальше только разбираем очередь
        try:
            self.proc.stdin.close()                # конец звука: дочерний дорасшифрует хвост и выйдет
        except OSError:
            pass

    def lag(self, now: float) -> float:
        return round(max(0.0, now - self.done_t), 1)

    def stop(self) -> list:
        self.outq.put(None)                        # отправитель допишет остаток и закроет stdin
        self.sender.join(timeout=60)
        self.thread.join(timeout=60)
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        return [s for s in self.segments if s.get("text")]

    # ---------- изменения фраз ----------

    def _touch(self, seg: dict) -> None:
        with self.lock:
            self.rev += 1
            seg["rev"] = self.rev

    def set_translation(self, i: int, text: str, lang: str, of: str) -> None:
        seg = self.segments[i]
        if seg.get("text") != of:                  # пока переводили, фразу уточнили — переведём ещё раз
            return
        seg.update(tr=text, tr_lang=lang, tr_of=of)
        self._touch(seg)

    def clear_translation(self) -> None:
        for seg in self.segments:
            if seg.pop("tr", None) is not None:
                seg.pop("tr_lang", None)
                seg.pop("tr_of", None)
                self._touch(seg)

    def changes(self, start: int, rev: int) -> dict:
        """Для окна: фразы начиная с start и изменённые после rev более ранние."""
        segs = self.segments
        return {"live_segments": segs[start:], "live_from": start, "live_rev": self.rev,
                "live_patch": [[i, s] for i, s in enumerate(segs[:start]) if s.get("rev", 0) > rev]}

    def _listen(self):
        for line in self.proc.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("ready"):
                self.ready = True
            if m.get("error"):
                self.error = m["error"]
            if "seg" in m:
                seg = m["seg"]
                self._touch(seg)
                self.segments.append(seg)
            if "fix" in m:
                f = m["fix"]
                if f["i"] < len(self.segments):
                    seg = self.segments[f["i"]]
                    seg.update(text=f["text"], e=f.get("e", seg.get("e")), fixed=True)
                    self._touch(seg)
                    for k in f.get("merged") or []:
                        if k < len(self.segments):
                            self.segments[k]["text"] = ""          # слилась с первой фразой группы
                            self.segments[k].pop("tr", None)
                            self._touch(self.segments[k])
            if "done_t" in m:
                self.done_t = m["done_t"]


def child(lang: str = "ru"):
    """Дочерний процесс LiveProcess: читает звук из stdin, пишет фразы в stdout, на конце stdin — выходит."""
    out = sys.stdout
    lv = Live(lang)

    def read():
        inp = sys.stdin.buffer
        while True:
            head = inp.read(HEAD.size)
            if len(head) < HEAD.size:
                break
            t, n = HEAD.unpack(head)
            data = inp.read(n * 4)
            if len(data) < n * 4:
                break
            lv.feed(np.frombuffer(data, dtype="<f4"), t)
        lv.running = False

    threading.Thread(target=read, daemon=True).start()
    sent, fixed, ready, done, err = 0, 0, False, None, ""
    while True:
        alive = lv.thread.is_alive()
        if lv.error and lv.error != err:
            err = lv.error
            out.write(json.dumps({"error": err}, ensure_ascii=False) + "\n")
        if lv.ready and not ready:
            ready = True
            out.write(json.dumps({"ready": True}) + "\n")
        for s in lv.segments[sent:]:
            out.write(json.dumps({"seg": s}, ensure_ascii=False) + "\n")
        sent = len(lv.segments)
        for f in lv.fixes[fixed:]:
            out.write(json.dumps({"fix": f}, ensure_ascii=False) + "\n")
        fixed = len(lv.fixes)
        if lv.done_t != done:
            done = lv.done_t
            out.write(json.dumps({"done_t": done}) + "\n")
        out.flush()
        if not alive:
            break
        time.sleep(0.3)


if __name__ == "__main__":
    if "--child" in sys.argv:
        k = sys.argv.index("--lang") if "--lang" in sys.argv else -1
        child(sys.argv[k + 1] if 0 <= k < len(sys.argv) - 1 else "ru")
