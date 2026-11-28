"""Перевод голосом в звонок: держите клавишу — говорите по-русски — отпустите, и собеседники услышат перевод.

Как устроено:
- звук для звонка идёт через виртуальный кабель (VB-CABLE в Windows, BlackHole на Mac): в программе созвона
  микрофоном выбирают его выход. Пока клавиша не нажата, программа просто передаёт в кабель ваш микрофон —
  собеседники слышат вас как обычно;
- пока клавиша нажата (правый Ctrl в Windows, правый Option на Mac, или кнопка в окне), ваш голос в звонок
  не идёт: его слушает GigaAM;
- отпустили — фраза переводится (translate.py) и звучит в кабель выбранным голосом (voiceclone.py):
  голос системы, голос Piper или «мой голос» — Piper, перекрашенный в ваш тембр.
Кабеля нет — перевод звучит в динамиках: так можно проверить, как это работает."""
import queue
import re
import threading
import time
import numpy as np
import soundcard as sc

from common import load_settings
from recorder import BLOCK, SR, com_init, level
import voiceclone
from sysdeps import IS_MAC, is_virtual_mic, talk_key_down

WAIT_TEXT = 10.0         # с — столько ждём, пока GigaAM дорасшифрует фразу после отпускания клавиши
TAIL = 2.5               # с тишины после фразы: распознаватель берёт кусок от 2 с — по ней он понимает, что фраза кончилась


def virtual_output():
    """Устройство вывода — вход виртуального кабеля, или None."""
    com_init()
    for spk in sc.all_speakers():
        if is_virtual_mic(spk.name, any_cable=False):
            return spk
    return None


def pick_voice(lang: str, want: str = "", voices: list = None) -> str:
    """id голоса для языка: выбранный, если он есть для этого языка; иначе первый обычный (не «мой голос»)."""
    voices = voiceclone.voices(lang) if voices is None else voices
    ids = [v["id"] for v in voices]
    if want in ids:
        return want
    return next((i for i in ids if not i.startswith(("mine:", "rvc:"))), ids[0] if ids else "")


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

    def start(self, lang: str, mic_name: str = "", voice: str = "") -> None:
        from live import LiveProcess
        import translate
        with self.lock:
            if self.on:
                if lang != self.lang:
                    self.tr.close()
                    self.tr = translate.PhraseTranslator(lang)
                self.lang = lang
                self.voice = pick_voice(lang, voice)
                threading.Thread(target=self._warm, daemon=True).start()
                return
            if not translate.available():
                raise RuntimeError("Переводу нужен Claude Code или локальная модель (Настройки → «Кто делает итог»)")
            voice = pick_voice(lang, voice)
            if not voice:
                raise RuntimeError(f"Нет голоса для языка «{translate.LANGS.get(lang, (lang, lang))[1]}»")
            com_init()
            mic = sc.get_microphone(mic_name) if mic_name else sc.default_microphone()
            cable = virtual_output()
            self.lang, self.voice, self.cable = lang, voice, cable.name if cable else ""
            self.error, self.busy, self.said, self.t = "", "", [], 0.0
            self.out, self.jobs = queue.Queue(), queue.Queue()
            self.live = LiveProcess("ru")
            self.tr = translate.PhraseTranslator(lang)
            threading.Thread(target=self._warm, daemon=True).start()      # Claude и голос загружаются заранее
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
                "voice_name": next((v["name"] for v in voiceclone.voices(self.lang) if v["id"] == self.voice), ""),
                "talking": self.talking, "busy": self.busy, "error": self.error, "level": self.level,
                "ready": bool(self.live and self.live.ready), "said": self.said[-6:],
                "key": "правый Option" if IS_MAC else "правый Ctrl"}

    # ---------- потоки ----------

    def _warm(self):
        try:
            voiceclone.warm(self.voice)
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
                # распознаватель начинает фразу чуть раньше речи (запас по краю) — допуск 1 с назад:
                # прошлая фраза кончилась раньше, перед этой стоит TAIL тишины
                src = " ".join(s["text"] for s in segs if a - 1.0 <= s["t"] < b + TAIL and s.get("text")).strip()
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
        """Озвучить по предложениям: первое уже звучит, пока готовится следующее
        («мой голос» на слабом компьютере готовится почти столько же, сколько звучит)."""
        parts = [p for p in re.split(r"(?<=[.!?…])\s+", text) if p.strip()] or [text]
        if self.voice.startswith(("mine:", "rvc:")):     # перекраска идёт почти в реальном времени — куски короче,
            # а первый — ещё короче: пока он звучит, готовится следующий, и собеседник раньше слышит начало
            parts = split_long(parts[0], 35, 15) + [c for p in parts[1:] for c in split_long(p)]
        for part in parts:
            audio = voiceclone.speak(part, self.voice, SR)
            peak = float(np.abs(audio).max()) if len(audio) else 0.0
            if peak > 0.99:
                audio = audio / peak * 0.95
            for k in range(0, len(audio), BLOCK):
                chunk = audio[k:k + BLOCK]
                if len(chunk) < BLOCK:
                    chunk = np.pad(chunk, (0, BLOCK - len(chunk)))
                self.out.put(chunk.astype(np.float32))


def split_long(sentence: str, limit: int = 60, least: int = 25) -> list:
    """Длинное предложение — на куски по запятым, не короче least знаков: первый кусок зазвучит раньше."""
    if len(sentence) <= limit:
        return [sentence]
    out, cur = [], ""
    for piece in re.split(r"(?<=[,;:—])\s+", sentence):
        cur = f"{cur} {piece}".strip()
        if len(cur) >= least:
            out.append(cur)
            cur = ""
    if cur:
        if out and len(cur) < least:
            out[-1] += " " + cur
        else:
            out.append(cur)
    return out


BUILD = {"on": False, "step": "", "pct": 0.0, "error": ""}     # сборка «моего голоса»


def build_my_voice() -> None:
    """Собрать ваш тембр в фоне (около минуты); ход — в BUILD."""
    if BUILD["on"]:
        return
    BUILD.update(on=True, step="Ищу вашу речь в созвонах", pct=0.0, error="")

    def run():
        try:
            voiceclone.build_my_voice(lambda step, pct: BUILD.update(step=step, pct=round(min(pct, 1.0), 2)))
            voiceclone.piper_se(next(iter(voiceclone.piper_voices())))       # отпечаток Ryan — заранее
        except Exception as e:  # noqa: BLE001 — показываем в окне
            BUILD["error"] = str(e)[:200]
        BUILD.update(on=False, step="", pct=1.0)
    threading.Thread(target=run, daemon=True).start()


TRAIN = {"on": False, "step": "", "error": ""}       # обучение «Моего голоса RVC»
_train_stop = threading.Event()


def train_rvc(on: bool = True) -> None:
    """Начать (или продолжить) обучение RVC в фоне; on=False — остановить. Ход — в TRAIN и в state.json обучения."""
    if not on:
        _train_stop.set()
        return
    if TRAIN["on"]:
        return
    if not voiceclone.rvc_can_train():
        raise RuntimeError("Сначала скачайте в Настройках «Мой голос RVC — обучение на вашей речи»")
    _train_stop.clear()
    TRAIN.update(on=True, step="Ищу вашу речь в созвонах", error="")

    def run():
        try:
            voiceclone.train_rvc(lambda step, pct: TRAIN.update(step=step), _train_stop)
        except Exception as e:  # noqa: BLE001 — показываем в окне
            TRAIN["error"] = str(e)[:300]
        TRAIN.update(on=False, step="")
    threading.Thread(target=run, daemon=True).start()


def train_info() -> dict:
    """Для окна: можно ли обучать, на чём, где сейчас обучение (эпоха, сколько осталось)."""
    st = voiceclone.rvc_train_state()
    out = dict(TRAIN, can=voiceclone.rvc_can_train(), epochs=voiceclone.RVC_EPOCHS,
               stage=st.get("stage", ""), epoch=st.get("saved", 0), batch=st.get("batch", 0),
               batches=st.get("batches", 0), done=st.get("done", 0), total=st.get("total", 0))
    if out["can"]:
        out["device"] = st.get("device") or voiceclone.rvc_device()
    if st.get("sec_epoch"):
        out["left_min"] = round(st["sec_epoch"] * max(0, voiceclone.RVC_EPOCHS - st.get("saved", 0)) / 60)
    return out


def piper_more() -> dict:
    """Голоса Piper, которые можно докачать для языков перевода: {язык: {name, ready, job}} — с ними на этом
    языке работают «Мой голос» и «Мой голос RVC». Нужны «Голоса для перевода голосом» (библиотеки и перекраска)."""
    import components
    if not components.voices_ready():
        return {}
    jobs = components.jobs()
    return {lang: {"name": name.split("-")[3].capitalize(), "ready": components.piper_ready(lang),
                   "job": jobs.get(components.job_key("voices", lang), {})}
            for lang, (name, _) in components.PIPER_LANGS.items()}


def info() -> dict:
    """Для окна: есть ли кабель, на какие языки и какими голосами можно говорить, готов ли «мой голос»."""
    import translate
    from sysdeps import virtual_mic_help
    cable = virtual_output()
    voices = {k: voiceclone.voices(k) for k in translate.LANGS if k != "ru"}
    more = piper_more()
    voices = {k: v for k, v in voices.items() if v or k in more}      # без голоса, но его можно скачать — тоже в списке
    s = load_settings()
    return {"cable": cable.name if cable else "", "help": virtual_mic_help(), "langs": list(voices),
            "voices": voices, "names": {k: v[1] for k, v in translate.LANGS.items()},
            "translate": translate.available(), "key": "правый Option" if IS_MAC else "правый Ctrl",
            "lang": s.get("interpret_lang") or "en", "voice": s.get("interpret_voice") or "",
            "mine": voiceclone.my_voice_info(), "can_mine": voiceclone.converter_ready() and bool(voiceclone.piper_voices()),
            "rvc": bool(voiceclone.rvc_model()), "train": train_info(), "piper": more,
            "build": dict(BUILD)}
