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
    import editor
    if s.get("editor") == "kimi_code":
        from common import find_kimi, kimi_model
        return bool(find_kimi() and kimi_model())
    if s.get("editor") in editor.PROVIDERS:
        return bool(editor.api_key(s, s["editor"]))
    if s.get("editor") == "codex":
        from common import find_codex
        return bool(find_codex(s))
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


PHRASE_SYSTEM = """Ты — синхронный переводчик на рабочем созвоне. Каждое сообщение пользователя — его фраза по-русски из автоматического распознавания речи (бывают ошибки — исправляй по смыслу). Переведи её на {lang} так, как сказал бы это человек вслух: естественно, коротко, без канцелярита. Учитывай предыдущие фразы — это один разговор. Ответь только переводом, без кавычек, пояснений и вариантов."""


class ClaudeStream:
    """Claude Code, который не закрывается между фразами: запуск (~6 с) — один раз, при включении.
    Перевод забираем сразу, как пришёл ответ: после него Claude Code ещё 2–3 с пишет служебную
    сводку хода — её не ждём. Каждые MAX_TURNS фраз начинаем заново, чтобы разговор не разрастался."""

    MAX_TURNS = 40

    def __init__(self, system: str):
        self.system = system
        self.proc, self.turns = None, 0
        self.texts = None
        self.lock = threading.Lock()

    def start(self):
        import queue
        import subprocess
        from common import APP, find_claude
        from sysdeps import HIDDEN
        s = load_settings()
        exe = find_claude(s)
        if not exe:
            raise RuntimeError("нет Claude Code")
        self.close()
        cwd = APP / "editor_cwd"
        cwd.mkdir(exist_ok=True)
        self.proc = subprocess.Popen(
            [exe, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
             "--tools", "", "--no-session-persistence", "--strict-mcp-config", "--disable-slash-commands",
             "--model", "haiku", "--settings", json.dumps({"disableAllHooks": True, "alwaysThinkingEnabled": False}),
             "--system-prompt", self.system],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=cwd, **HIDDEN)
        self.turns = 0
        self.texts = queue.Queue()
        threading.Thread(target=self._read, args=(self.proc, self.texts), daemon=True).start()

    def _read(self, proc, texts):
        for line in proc.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("type") == "assistant":
                text = "".join(b.get("text", "") for b in m.get("message", {}).get("content") or []
                               if isinstance(b, dict) and b.get("type") == "text").strip()
                if text:
                    texts.put(text)
            elif m.get("type") == "result" and m.get("is_error"):
                texts.put(RuntimeError(str(m.get("result"))[:200]))
        texts.put(None)                                   # процесс закрылся

    def ask(self, text: str, timeout: float = 30) -> str:
        import queue
        with self.lock:
            if not self.proc or self.proc.poll() is not None or self.turns >= self.MAX_TURNS:
                self.start()
            self.turns += 1
            msg = {"type": "user", "message": {"role": "user", "content": text}}
            try:
                self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
                self.proc.stdin.flush()
                out = self.texts.get(timeout=timeout)
            except (OSError, queue.Empty) as e:
                self.close()
                raise RuntimeError(f"переводчик не ответил: {e}")
            if out is None or isinstance(out, Exception):
                self.close()
                raise RuntimeError(str(out) if out else "переводчик закрылся")
            return out

    def close(self):
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            try:
                p.stdin.close()
                p.wait(timeout=3)
            except Exception:  # noqa: BLE001
                p.kill()


class PhraseTranslator:
    """Перевод одной фразы за другой (перевод голосом): Claude Code — постоянным процессом,
    локальная модель или Codex — обычным вызовом."""

    def __init__(self, lang: str):
        self.lang = lang
        self.stream = None
        self._sync_editor()

    def _sync_editor(self):
        if load_settings().get("editor") == "claude":
            if self.stream is None:
                self.stream = ClaudeStream(PHRASE_SYSTEM.format(lang=LANGS.get(self.lang, (self.lang,))[0]))
        elif self.stream:
            self.stream.close()
            self.stream = None

    def warm(self):
        """Запустить заранее — пока человек только включает перевод."""
        self._sync_editor()
        if self.stream and not self.stream.proc:
            self.stream.start()

    def __call__(self, text: str) -> str:
        self._sync_editor()
        if self.stream:
            return self.stream.ask(text)
        return translate([text], self.lang)[0]

    def close(self):
        if self.stream:
            self.stream.close()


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
