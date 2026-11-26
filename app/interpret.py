"""Перевод голосом в звонок: держите клавишу — говорите по-русски — отпустите, и собеседники услышат перевод.

Как устроено:
- звук для звонка идёт через виртуальный кабель (VB-CABLE в Windows, BlackHole на Mac): в программе созвона
  микрофоном выбирают его выход. Пока клавиша не нажата, программа просто передаёт в кабель ваш микрофон —
  собеседники слышат вас как обычно;
- пока клавиша нажата (правый Ctrl в Windows, правый Option на Mac, или кнопка в окне), ваш голос в звонок
  не идёт: его слушает GigaAM;
- отпустили — фраза переводится (как субтитры, translate.py) и звучит в кабель голосом системы.
Кабеля нет — перевод звучит в динамиках: так можно проверить, как это работает."""
import queue
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import soundcard as sc

from common import load_settings
from recorder import BLOCK, SR, com_init, level
from sysdeps import IS_MAC, is_virtual_mic, talk_key_down, tts_voices, tts_wav

WAIT_TEXT = 10.0         # с — столько ждём, пока GigaAM дорасшифрует фразу после отпускания клавиши
TAIL = 2.5               # с тишины после фразы: распознаватель берёт кусок от 2 с — по ней он понимает, что фраза кончилась


def virtual_output():
    """Устройство вывода — вход виртуального кабеля, или None."""
    com_init()
    for spk in sc.all_speakers():
        if is_virtual_mic(spk.name, any_cable=False):
            return spk
    return None


# шуточные голоса macOS — для перевода в звонок не годятся
NOVELTY = {"albert", "bad news", "bahh", "bells", "boing", "bubbles", "cellos", "good news", "jester", "organ",
           "superstar", "trinoids", "whisper", "wobble", "zarvox", "junior", "ralph", "fred", "kathy"}
PREFERRED = ("Samantha", "Daniel", "Anna", "Thomas", "Amélie", "Mónica", "Alice", "Yelda", "Tingting")


def pick_voice(lang: str, voices: list = None) -> str:
    voices = tts_voices() if voices is None else voices
    fit = [v for v in voices if v["lang"].lower().startswith(lang.lower())
           and v["name"].split(" (")[0].lower() not in NOVELTY]
    for v in fit:
        if v["name"].split(" (")[0] in PREFERRED:
            return v["name"]
    return fit[0]["name"] if fit else ""


class Interpreter:
    def __init__(self):
        self.lock = threading.Lock()
        self.on = False
        self.lang = "en"
        self.voice = ""
        self.cable = ""                  # имя кабеля; пусто — перевод звучит в динамиках
        self.talking = False
        self.busy = ""
        self.error = ""
        self.level = 0.0
        self.said = []                   # [{"at", "src", "tr"}] — последние переведённые фразы
        self.live = None
        self.t = 0.0                     # время «звука для распознавания»: идёт только пока говорите
        self.talk_t = 0.0
        self.out = queue.Queue()         # озвученный перевод — кусками по BLOCK
        self.jobs = queue.Queue()        # фразы на перевод, по порядку
        self.threads = []
        self.tr = None

    # ---------- управление ----------

    def start(self, lang: str, mic_name: str = "") -> None:
        from live import LiveProcess
        import translate
        with self.lock:
            if self.on:
                if lang != self.lang:
                    self.tr.close()
                    self.tr = translate.PhraseTranslator(lang)
                self.lang = lang
                self.voice = pick_voice(lang)
                return
            if not translate.available():
                raise RuntimeError("Переводу нужен Claude Code или локальная модель (Настройки → «Кто делает итог»)")
            voice = pick_voice(lang)
            if not voice:
                raise RuntimeError(f"В системе нет голоса для языка «{translate.LANGS.get(lang, (lang, lang))[1]}»")
            com_init()
            mic = sc.get_microphone(mic_name) if mic_name else sc.default_microphone()
            cable = virtual_output()
            self.lang, self.voice, self.cable = lang, voice, cable.name if cable else ""
            self.error, self.busy, self.said, self.t = "", "", [], 0.0
            self.out, self.jobs = queue.Queue(), queue.Queue()
            self.live = LiveProcess("ru")
            self.tr = translate.PhraseTranslator(lang)
            threading.Thread(target=self._warm, daemon=True).start()      # Claude запускается ~6 с — заранее
            self.on = True
            self.threads = [threading.Thread(target=f, args=a, daemon=True) for f, a in
                            ((self._audio, (mic, cable)), (self._keys, ()), (self._work, ()))]
            for t in self.threads:
                t.start()

    def stop(self) -> None:
        with self.lock:
            if not self.on:
                return
            self.on = False
            self.talking = False
            self.jobs.put(None)
            for t in self.threads:
                t.join(timeout=5)
            live, self.live = self.live, None
        if live:
            live.stop()
        if self.tr:
            self.tr.close()

    def talk(self, on: bool) -> None:
        """Начать или закончить фразу для перевода (клавиша или кнопка в окне)."""
        if not self.on or on == self.talking:
            return
        self.talking = on               # фразу закрывает поток звука (_audio): время распознавания ведёт только он

    def status(self) -> dict:
        return {"on": self.on, "lang": self.lang, "voice": self.voice, "cable": self.cable,
                "talking": self.talking, "busy": self.busy, "error": self.error, "level": self.level,
                "ready": bool(self.live and self.live.ready), "said": self.said[-6:],
                "key": "правый Option" if IS_MAC else "правый Ctrl"}

    # ---------- потоки ----------

    def _warm(self):
        try:
            self.tr.warm()
        except Exception as e:  # noqa: BLE001
            self.error = f"Перевод: {str(e)[:160]}"

    def _audio(self, mic, cable):
        """Микрофон → (распознаватель, пока говорите переводом | кабель, пока нет). Озвученный перевод → кабель."""
        com_init()
        try:
            was = False
            with mic.recorder(samplerate=SR, channels=1, blocksize=None if IS_MAC else BLOCK) as r:
                player = (cable or sc.default_speaker()).player(samplerate=SR, channels=1,
                                                                blocksize=None if IS_MAC else BLOCK)
                with player as p:
                    while self.on:
                        data = r.record(numframes=BLOCK)
                        block = (data[:, 0] if data.ndim > 1 else data).astype(np.float32)
                        self.level = level(block)
                        talking = self.talking
                        if talking and not was:
                            self.talk_t = self.t
                        elif was and not talking and self.live:      # фраза кончилась: тишина — и в перевод
                            end = self.t
                            self.live.feed(np.zeros(int(TAIL * SR), dtype=np.float32), self.t)
                            self.t += TAIL
                            self.jobs.put((self.talk_t, end))
                        was = talking
                        if talking and self.live:
                            self.live.feed(block, self.t)
                            self.t += len(block) / SR
                        try:
                            p.play(self.out.get_nowait())
                        except queue.Empty:
                            if cable:                   # в кабель — ваш голос, пока вы говорите не переводом
                                p.play(block if not self.talking else np.zeros_like(block))
        except Exception as e:  # noqa: BLE001 — ошибку устройства показываем в окне
            self.error = f"Звук: {e}"
            self.on = False

    def _keys(self):
        was = False
        while self.on:
            try:
                down = talk_key_down()
            except Exception:  # noqa: BLE001 — клавиша не читается (нет разрешения) — остаётся кнопка в окне
                return
            if down != was:
                was = down
                self.talk(down)
            time.sleep(0.04)

    def _work(self):
        while True:
            job = self.jobs.get()
            if job is None or not self.on:
                return
            a, b = job
            try:
                self.busy = "Распознаю…"
                t0 = time.time()
                deadline = t0 + WAIT_TEXT
                while self.live and self.live.done_t < b and time.time() < deadline:
                    time.sleep(0.1)
                segs = self.live.segments if self.live else []
                src = " ".join(s["text"] for s in segs if a - 0.05 <= s["t"] < b + TAIL and s.get("text")).strip()
                if not src:
                    continue
                self.busy = "Перевожу…"
                t1 = time.time()
                text = self.tr(src)
                if not text:
                    continue
                self.busy = "Говорю…"
                t2 = time.time()
                self._say(text)
                t3 = time.time()
                # сколько заняли этапы — видно в окне: распознавание, перевод, голос
                self.said.append({"at": t3, "src": src, "tr": text,
                                  "sec": [round(t1 - t0, 1), round(t2 - t1, 1), round(t3 - t2, 1)]})
                self.error = ""
            except Exception as e:  # noqa: BLE001 — одна фраза не перевелась — следующие пойдут
                self.error = f"Перевод: {str(e)[:160]}"
            finally:
                self.busy = ""

    def _say(self, text: str):
        import soundfile as sf
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "say.wav"
            tts_wav(text, self.voice, path)
            audio, sr = sf.read(str(path), dtype="float32")
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        if sr != SR:
            audio = np.interp(np.arange(0, len(audio), sr / SR), np.arange(len(audio)), audio).astype(np.float32)
        for k in range(0, len(audio), BLOCK):
            chunk = audio[k:k + BLOCK]
            if len(chunk) < BLOCK:
                chunk = np.pad(chunk, (0, BLOCK - len(chunk)))
            self.out.put(chunk)


def info() -> dict:
    """Для окна: есть ли кабель и голоса, на какие языки можно говорить."""
    import translate
    from sysdeps import virtual_mic_help
    cable = virtual_output()
    voices = tts_voices()
    langs = [k for k in translate.LANGS if k != "ru" and pick_voice(k, voices)]
    return {"cable": cable.name if cable else "", "help": virtual_mic_help(), "langs": langs,
            "names": {k: v[1] for k, v in translate.LANGS.items()}, "translate": translate.available(),
            "key": "правый Option" if IS_MAC else "правый Ctrl",
            "lang": load_settings().get("interpret_lang") or "en"}
