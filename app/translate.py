"""Перевод коротких фраз: живые субтитры во время записи и перевод голосом в звонок.

Переводит тот, кто делает итог: Claude Code — быстрой моделью (haiku), локальная модель или Codex — как есть.
С «без редактора» перевода нет: текст никуда не уходит с компьютера."""
import json
import re
import threading
import time

from common import load_settings

# язык → (как назвать его в запросе, как показать в окне)
LANGS = {
    "ru": ("русский", "Русский"), "en": ("английский", "English"), "de": ("немецкий", "Deutsch"),
    "fr": ("французский", "Français"), "es": ("испанский", "Español"), "it": ("итальянский", "Italiano"),
    "tr": ("турецкий", "Türkçe"), "ar": ("арабский", "العربية"), "zh": ("китайский", "中文"),
    "kk": ("казахский", "Қазақша"), "uz": ("узбекский", "Oʻzbekcha"), "az": ("азербайджанский", "Azərbaycanca"),
}

SYSTEM = """Ты — синхронный переводчик. Тебе дают JSON-список фраз из автоматической живой расшифровки разговора (без имён, с ошибками распознавания). Переведи каждую фразу на {lang}. Переводи смысл, естественно и коротко, как говорят люди; очевидные ошибки распознавания исправляй по смыслу. Фразу, которая уже на этом языке, верни как есть. Ничего не добавляй и не объясняй.
Ответь только JSON, без markdown: {{"t": ["перевод 1-й фразы", "перевод 2-й фразы", …]}} — ровно столько строк, сколько фраз."""


def available() -> bool:
    s = load_settings()
    if s.get("editor") == "none":
        return False
    if s.get("editor") == "claude":
        from common import find_claude
        return bool(find_claude(s))
    return True


def translate(lines: list, lang: str, timeout: int = 60) -> list:
    """Список фраз → список переводов той же длины (пустая строка, если фразу перевести не вышло)."""
    if not lines:
        return []
    s = load_settings()
    system = SYSTEM.format(lang=LANGS.get(lang, (lang,))[0])
    prompt = json.dumps(lines, ensure_ascii=False)
    if s.get("editor") == "claude":
        from prompter import ask_claude
        text = ask_claude(system, prompt, timeout=timeout, model="haiku")
    else:
        import editor
        text = editor.ask_text(system, prompt, s)
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        out = json.loads(m.group(0)).get("t") if m else None
    except ValueError:
        out = None
    if not isinstance(out, list):
        raise RuntimeError("переводчик ответил не по форме")
    out = [str(x or "").strip() for x in out][:len(lines)]
    return out + [""] * (len(lines) - len(out))


class Subtitles:
    """Переводит фразы живой расшифровки по мере появления. Перевод кладёт в саму фразу (поле tr),
    уточнённые фразы переводит заново. Язык можно сменить посреди записи; пусто — не переводить."""

    BATCH = 6               # столько фраз за один вызов: отстали — переводим пачкой

    def __init__(self, live, lang: str = ""):
        self.live, self.lang = live, lang
        self.busy, self.error = False, ""
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def set_lang(self, lang: str) -> None:
        if lang != self.lang:
            self.lang = lang
            self.live.clear_translation()      # всё переведём заново, начиная с последних фраз

    def stop(self) -> None:
        self.running = False

    def status(self) -> dict:
        return {"lang": self.lang, "busy": self.busy, "error": self.error}

    def _loop(self):
        while self.running:
            time.sleep(0.7)
            lang = self.lang
            if not lang:
                continue
            todo = [(i, s) for i, s in enumerate(self.live.segments)
                    if s.get("text") and (s.get("tr_lang") != lang or s.get("tr_of") != s["text"])]
            if not todo:
                continue
            todo = todo[-self.BATCH:]            # сначала свежие: субтитры нужны сейчас, старое — потом
            self.busy = True
            try:
                out = translate([s["text"] for _, s in todo], lang)
                for (i, s), t in zip(todo, out):
                    if self.lang == lang:
                        self.live.set_translation(i, t, lang, s["text"])
                self.error = ""
            except Exception as e:  # noqa: BLE001 — субтитры необязательны, запись идёт дальше
                self.error = f"Перевод: {str(e)[:160]}"
                time.sleep(5)
            self.busy = False
