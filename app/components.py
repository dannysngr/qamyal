"""Что программа докачивает по кнопке в Настройках: распознавание речи, Whisper, Claude Code, Codex.
Установщик для Mac ставит только саму программу; тяжёлое (библиотеки ≈ 230 МБ, модели от 0,6 до 3,6 ГБ)
пользователь скачивает сам, когда захочет. Скачивание идёт отдельным процессом
(python components.py <id> [вариант Whisper]) и переживает закрытие окна; ход — в Записи/.downloads/<что>.json.
Загрузки идут независимо: можно качать всё сразу.
Оборванная загрузка продолжается с того же места."""
import importlib.util
import os
import signal
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from common import JOBS, MODELS, ROOT, codex_status, find_claude, find_codex, load_settings, read_json, save_settings, write_json
from sysdeps import IS_WIN, find_program, gui_python, machine_info, open_console, pid_alive, spawn_detached

STATUS_DIR = JOBS / ".downloads"            # ход каждой загрузки — своим файлом: качать можно всё сразу
GIGAAM_URL = "https://cdn.chatwm.opensmodel.sberdevices.ru/GigaAM"
# SHA-256 файлов v3_e2e_rnnt (ckpt совпадает с MD5 из gigaam._MODEL_HASHES, токенизатор — с ai-sage/GigaAM-v3
# на Hugging Face): подлинность проверяем по ним, даже если сертификат сервера пришлось пропустить
GIGAAM_SHA256 = {"v3_e2e_rnnt.ckpt": "f60c62fe45902d967000770a12f260de7c5ac4d4b8e5e852f1df8c548e3958b5",
                 "v3_e2e_rnnt_tokenizer.model": "828c12c991019eef952a960661f25a92d6ad279591e2ea466b4aeddf1d20a18a"}
SHERPA = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
# голоса для перевода голосом (voiceclone.py): Piper Ryan и перекраска OpenVoice V2 (ревизия закреплена)
PIPER_RYAN = "vits-piper-en_US-ryan-medium"
OV_URL = "https://huggingface.co/myshell-ai/OpenVoiceV2/resolve/f36e7edfe1684461a8343844af60babc2efbb727/converter"
OV_SHA256 = {"checkpoint.pth": "9652c27e92b6b2a91632590ac9962ef7ae2b712e5c5b7f4c34ec55ee2b37ab9e",
             "config.json": "9dfff60350b8c63f2c664efd92a61b2516efb22671466960f0e5dfebd881fa47"}
# голос RVC (app/rvc): высота голоса RMVPE, признаки речи ContentVec и стартовые модели обучения (из Applio;
# ревизия закреплена, подлинность — по SHA-256). Пути — как у Applio: models/rvc/rvc/models/…
RVC_URL = "https://huggingface.co/IAHispano/Applio/resolve/4d83961296ca8f23007b7df994de7d7086b0d36e/Resources"
RVC_FILES = {   # путь у Applio → (папка в models/rvc/rvc/models, SHA-256)
    "predictors/rmvpe.pt": ("predictors", "6d62215f4306e3ca278246188607209f09af3dc77ed4232efdd069798c4ec193"),
    "embedders/contentvec/config.json": ("embedders/contentvec",
                                         "2ddde063b795d38d9051a7215a092fecf4cfe148b54251e38de51d88d356898b"),
    "embedders/contentvec/pytorch_model.bin": ("embedders/contentvec",
                                               "d8dd400e054ddf4e6be75dab5a2549db748cc99e756a097c496c099f65a4854e"),
    "pretrained_v2/f0G40k.pth": ("pretraineds", "3b2c44035e782c4b14ddc0bede9e2f4a724d025cd073f736d4f43708453adfcb"),
    "pretrained_v2/f0D40k.pth": ("pretraineds", "6b6ab091e70801b28e3f41f335f2fc5f3f35c75b39ae2628d419644ec2b0fa09"),
}
RVC_BASE = MODELS / "rvc" / "rvc" / "models"
# голоса Piper для других языков перевода (sherpa-onnx, SHA-256 — из выпуска tts-models на GitHub);
# по возможности мужские — их удобнее перекрашивать в мужской голос. Для узбекского и азербайджанского Piper нет.
PIPER_LANGS = {
    "de": ("vits-piper-de_DE-thorsten-medium", "50487d9c95fdf2191f31d2588569381063ba1591dcd4c7d4bdd30f12b2191714"),
    "fr": ("vits-piper-fr_FR-tom-medium", "3d8258ef8466b5d5f2cc46c06e1415d3d01c9cbaeed8b6d5b3d152073672472c"),
    "es": ("vits-piper-es_ES-davefx-medium", "a3f6beb54a9cb893279f72978a22f807a4d9fc9c7848157b524d5cc7b7f58b22"),
    "it": ("vits-piper-it_IT-miro-high", "4612a986f49680b571b8fe0b03f0b292b34c843178fd6e07826bf52de10157c4"),
    "tr": ("vits-piper-tr_TR-fettah-medium", "314a9910616fb17be882c77f0bcf76796a1914d4d606f3c984f9094cb9abf1e5"),
    "ar": ("vits-piper-ar_JO-kareem-medium", "9ebbcea30e0fbd588f7b2cb45ee897d6aeb1bf5791cbc037a7b5a3f641e3dbce"),
    "zh": ("vits-piper-zh_CN-chaowen-medium", "1b69bdcf10bb6331c7f8a7591940febeb175c6bb86caa3802d96531f8e4ad211"),
    "kk": ("vits-piper-kk_KZ-iseke-x_low", "1a995dd9a0e0760942af5c7a3d84a688344ddb17dc51e95942848f855c9347eb"),
}
SPEECH_MODULES = ["torch", "torchaudio", "gigaam", "faster_whisper", "sherpa_onnx", "sentencepiece"]

# parts — что именно скачивается: пользователь должен видеть, что ставит к себе (размеры — сколько качается)
INFO = {
    "speech": {"title": "Распознавание речи и голосов", "size": "≈ 720 МБ", "need": True,
               "about": "Без него записи только сохраняются, но не расшифровываются.",
               "parts": [
                   {"name": "GigaAM v3", "what": "модель распознавания русской речи от Сбера (SaluteDevices)",
                    "size": "449 МБ", "from": "cdn.chatwm.opensmodel.sberdevices.ru"},
                   {"name": "pyannote segmentation 3.0 и WeSpeaker ResNet34",
                    "what": "модели разметки голосов: где кто говорит и чей это голос",
                    "size": "34 МБ", "from": "github.com/k2-fsa/sherpa-onnx"},
                   {"name": "PyTorch, ONNX Runtime, sherpa-onnx, faster-whisper",
                    "what": "библиотеки, которые запускают эти модели на компьютере",
                    "size": "≈ 230 МБ", "from": "pypi.org"}],
               "note": "У GigaAM есть и другие модели, но они почти одинаковые по размеру и качеству. Эта — лучшая "
                       "из них для русской речи: ставит знаки препинания и знает время каждого слова. "
                       "Поэтому выбора здесь нет."},
    "whisper": {"title": "Whisper — второй черновик", "size": "", "need": False,
                "about": "Модель распознавания речи от OpenAI (сборка для faster-whisper, с huggingface.co). "
                         "Лучше английские слова и имена. Выберите один вариант: больше — точнее, но дольше обработка.",
                "parts": []},
    "claude": {"title": "Claude Code — краткое содержание и задачи", "size": "", "need": False,
               "about": "Нужна подписка Claude (Pro или Max). Без него итог — текст разговора без краткого содержания и задач.",
               "parts": [
                   {"name": "Claude Code",
                    "what": "программа Anthropic: краткое содержание, решения, задачи; получает только текст, не звук",
                    "size": "", "from": "claude.ai"}]},
    "codex": {"title": "Codex — краткое содержание и задачи через ChatGPT", "size": "", "need": False,
              "about": "Codex доступен и на бесплатном тарифе ChatGPT Free. Лимиты зависят от тарифа. "
                       "Выберите ChatGPT в меню «Кто делает итог». Подключение MCP настраивается отдельно.",
              "parts": [
                  {"name": "Codex",
                   "what": "программа OpenAI: краткое содержание, решения, задачи; получает только текст, не звук",
                   "size": "", "from": "chatgpt.com"}]},
    "voices": {"title": "Голоса для перевода голосом", "size": "≈ 195 МБ", "need": False,
               "about": "Мужской английский голос Ryan и «Мой голос» — перевод звучит вашим тембром. "
                        "Без них перевод в звонок говорит голосами системы. Нужно «Распознавание речи».",
               "parts": [
                   {"name": "Piper Ryan (en_US, medium)",
                    "what": "английский мужской голос: говорит перевод прямо на компьютере",
                    "size": "≈ 64 МБ", "from": "github.com/k2-fsa/sherpa-onnx"},
                   {"name": "OpenVoice V2 — перекраска тембра",
                    "what": "делает «Мой голос»: перекрашивает Ryan в ваш тембр; ваша речь никуда не уходит",
                    "size": "131 МБ", "from": "huggingface.co/myshell-ai"}]},
    "rvc": {"title": "«Мой голос RVC» — обучение на вашей речи", "size": "≈ 740 МБ", "need": False,
            "about": "Qamyal обучит модель на ваших репликах из созвонов, и перевод зазвучит почти вашим голосом — "
                     "точнее, чем «Мой голос». Обучение идёт на этом компьютере несколько часов; быстрее всего — "
                     "на Mac с чипом Apple или с видеокартой NVIDIA. Нужны «Голоса для перевода голосом».",
            "parts": [
                {"name": "RMVPE", "what": "определяет высоту голоса", "size": "173 МБ",
                 "from": "huggingface.co/IAHispano/Applio"},
                {"name": "ContentVec", "what": "разбирает речь на звуки, не запоминая голос", "size": "361 МБ",
                 "from": "huggingface.co/IAHispano/Applio"},
                {"name": "Стартовые модели RVC v2 (40 кГц)",
                 "what": "основа, которую обучение подстраивает под ваш голос; ваша речь никуда не уходит",
                 "size": "206 МБ", "from": "huggingface.co/IAHispano/Applio"}]},
    "browser": {"title": "Расширение для Chrome — кто говорит в созвонах", "size": "", "need": False,
                "about": "Для созвонов в браузере: Телемост, Zoom, Teams, Google Meet, МТС Линк, Битрикс24. "
                         "Подсказывает Qamyal, кто сейчас говорит, — расшифровка подписывается именами из созвона.",
                "parts": [
                    {"name": "Qamyal — кто говорит",
                     "what": "смотрит только на страницы созвонов и только во время записи; данные уходят только в Qamyal на этом компьютере",
                     "size": "", "from": "папка программы"}]},
}
EXTENSION = ROOT / "app" / "extension"
EXT_SEEN = JOBS / ".extension.json"            # когда расширение последний раз заходило к Qamyal

# Варианты Whisper (репозитории и ревизии закреплены). speed — доля от длины записи на этап Whisper
# для оценки «осталось ≈»: turbo измерен на ноутбуке Дэни, остальные — прикидка по устройству моделей.
WHISPER_MODELS = {
    "large-v3": {"repo": "Systran/faster-whisper-large-v3", "rev": "edaa852ec7e145841d8ffdb056a99866b5f0a478",
                 "files": ["config.json", "preprocessor_config.json", "tokenizer.json", "vocabulary.json", "model.bin"],
                 "size": "3,1 ГБ", "speed": 4.0,
                 "what": "самая большая и точная, но обрабатывает в несколько раз дольше turbo"},
    "large-v3-turbo": {"repo": "dropbox-dash/faster-whisper-large-v3-turbo",
                       "rev": "0a363e9161cbc7ed1431c9597a8ceaf0c4f78fcf",
                       "files": ["config.json", "preprocessor_config.json", "tokenizer.json", "vocabulary.json", "model.bin"],
                       "size": "1,6 ГБ", "speed": 1.3,
                       "what": "почти так же точна, как large-v3, но в разы быстрее"},
    "small": {"repo": "Systran/faster-whisper-small", "rev": "536b0662742c02347bc0e980a01041f333bce120",
              "files": ["config.json", "tokenizer.json", "vocabulary.txt", "model.bin"],
              "size": "486 МБ", "speed": 0.5,
              "what": "быстрая; русские слова узнаёт заметно хуже, английские слова и имена подсказывает"},
    "base": {"repo": "Systran/faster-whisper-base", "rev": "ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66",
             "files": ["config.json", "tokenizer.json", "vocabulary.txt", "model.bin"],
             "size": "148 МБ", "speed": 0.25,
             "what": "самая лёгкая и быстрая; по-русски часто ошибается — для слабого компьютера"},
}
WHISPER_DEFAULT = "large-v3-turbo"


# ---------- что уже есть ----------

def _has_modules() -> bool:
    importlib.invalidate_caches()
    return all(importlib.util.find_spec(m) is not None for m in SPEECH_MODULES)


def _diar_files() -> list:
    d = MODELS / "diar"
    return [d / "sherpa-onnx-pyannote-segmentation-3-0" / "model.onnx", d / "wespeaker_en_voxceleb_resnet34_LM.onnx"]


def _gigaam_files() -> list:
    return [MODELS / "gigaam" / "v3_e2e_rnnt.ckpt", MODELS / "gigaam" / "v3_e2e_rnnt_tokenizer.model"]


def whisper_model() -> str:
    """Какой вариант Whisper выбран."""
    key = load_settings().get("whisper_model")
    return key if key in WHISPER_MODELS else WHISPER_DEFAULT


def whisper_dir(key: str) -> Path:
    return MODELS / "whisper" / key                # готовая папка модели (а не кэш Hugging Face)


def whisper_downloaded(key: str) -> bool:
    if (whisper_dir(key) / "model.bin").exists():
        return True
    # в Windows модель когда-то скачал сам faster-whisper — в кэш Hugging Face
    return any((MODELS / "whisper").glob(f"models--*faster-whisper-{key}/snapshots/*/model.bin"))


def whisper_path() -> str:
    """Что отдавать WhisperModel: папку скачанной модели или имя (тогда — кэш Hugging Face)."""
    key = whisper_model()
    return str(whisper_dir(key)) if (whisper_dir(key) / "model.bin").exists() else key


def whisper_speed() -> float:
    return WHISPER_MODELS[whisper_model()]["speed"]


def recommend_whisper(m: dict) -> tuple:
    """Какой вариант Whisper советовать этому компьютеру и почему. Модель работает на процессоре:
    в памяти large-v3 занимает ~2 ГБ, turbo ~1 ГБ, small ~0,3 ГБ, и рядом ещё GigaAM и сама система."""
    ram, cores = m.get("ram_gb") or 0, m.get("cores") or 0
    if ram and ram < 4:
        return "base", "памяти меньше 4 ГБ — большие модели не поместятся"
    if ram and ram < 6:
        return "small", "памяти меньше 6 ГБ — большие модели будут тормозить компьютер"
    if ram >= 16 and cores >= 10:
        return "large-v3", "памяти и ядер хватит на самую точную модель; если важнее скорость — large-v3-turbo"
    return "large-v3-turbo", "лучшее сочетание точности и скорости для этого компьютера"


_speech_ok = [False]


def speech_ready() -> bool:
    if not _speech_ok[0]:                 # окно спрашивает часто; раз появилось — уже не пропадёт
        _speech_ok[0] = all(p.exists() for p in _gigaam_files() + _diar_files()) and _has_modules()
    return _speech_ok[0]


def whisper_ready() -> bool:
    return whisper_downloaded(whisper_model())


def voices_ready() -> bool:
    return (MODELS / "tts" / PIPER_RYAN / "en_US-ryan-medium.onnx").exists() and \
        all((MODELS / "openvoice" / f).exists() for f in OV_SHA256)


def rvc_ready() -> bool:
    return all((RVC_BASE / d / Path(f).name).exists() for f, (d, _) in RVC_FILES.items())


def ready(cid: str) -> bool:
    if cid == "speech":
        return speech_ready()
    if cid == "whisper":
        return whisper_ready()
    if cid == "voices":
        return voices_ready()
    if cid == "rvc":
        return rvc_ready()
    if cid == "browser":
        return time.time() - (read_json(EXT_SEEN, {}) or {}).get("seen", 0) < 30 * 86400
    if cid == "codex":
        return bool(find_codex(load_settings()))
    return bool(find_claude(load_settings()))


def extension_seen() -> None:
    """Расширение Chrome заглянуло к Qamyal — значит, оно установлено (пишем не чаще раза в минуту)."""
    if time.time() - (read_json(EXT_SEEN, {}) or {}).get("seen", 0) > 60:
        JOBS.mkdir(exist_ok=True)
        write_json(EXT_SEEN, {"seen": time.time()})


def job_key(cid: str, model: str = "") -> str:
    return cid + ("-" + model if model else "")


def _job(path: Path) -> dict:
    st = read_json(path, {}) or {}
    # pid 0 — процесс только запускается (несколько секунд)
    lost = st.get("pid") and not pid_alive(st["pid"]) or not st.get("pid") and time.time() - st.get("at", 0) > 60
    if st.get("state") == "running" and lost:
        st.update(state="error", error="Загрузка прервалась. Нажмите «Скачать» ещё раз — она продолжится с того же места.")
    return st


def jobs() -> dict:
    """Все загрузки — идущие и последние: {«speech» | «whisper-small» …: состояние}. Идут независимо друг от друга."""
    return {p.stem: _job(p) for p in STATUS_DIR.glob("*.json")} if STATUS_DIR.exists() else {}


def running() -> list:
    return [j for j in jobs().values() if j.get("state") == "running"]


def status() -> dict:
    """Для окна: что установлено и что сейчас качается."""
    all_jobs = jobs()
    items = [{"id": k, **v, "ready": ready(k)} for k, v in INFO.items()]
    by_id = {x["id"]: x for x in items}
    active = whisper_model()
    machine = machine_info()
    advice, why = recommend_whisper(machine)
    by_id["whisper"]["variants"] = [{"key": k, "size": m["size"], "what": m["what"], "best": k == advice,
                                     "downloaded": whisper_downloaded(k), "active": k == active,
                                     "deletable": whisper_downloaded(k) and k != active}
                                    for k, m in WHISPER_MODELS.items()]
    by_id["whisper"]["advice"] = {"key": advice, "why": why, "machine": machine}
    by_id["browser"]["folder"] = str(EXTENSION)
    import claude_auth
    by_id["claude"]["login"] = claude_auth.status()
    by_id["codex"]["login"] = codex_status(load_settings())
    return {"items": items, "jobs": all_jobs}


def use_whisper(key: str) -> None:
    if key not in WHISPER_MODELS or not whisper_downloaded(key):
        raise RuntimeError("Этот вариант Whisper ещё не скачан")
    s = load_settings()
    s["whisper_model"] = key
    save_settings(s)


def delete_whisper(key: str) -> None:
    """Удалить скачанный вариант: его папку и копию в кэше Hugging Face (выбранный — нельзя)."""
    import shutil
    if key not in WHISPER_MODELS or key == whisper_model():
        raise RuntimeError("Выбранный вариант удалить нельзя — сначала выберите другой")
    if jobs().get(job_key("whisper", key), {}).get("state") == "running":
        raise RuntimeError("Этот вариант сейчас скачивается")
    shutil.rmtree(whisper_dir(key), ignore_errors=True)
    shutil.rmtree(whisper_dir(key).with_name(key + ".part"), ignore_errors=True)
    base = MODELS / "whisper"
    for d in base.glob(f"models--*faster-whisper-{key}"):
        shutil.rmtree(d, ignore_errors=True)
        shutil.rmtree(base / ".locks" / d.name, ignore_errors=True)
    _drop_shared_blobs(base)


def _drop_shared_blobs(base: Path) -> None:
    """Новый кэш Hugging Face держит большие файлы в общей папке blobs/ и ссылается на них из папок моделей.
    Удаляем те общие файлы, на которые больше не ссылается ни одна модель."""
    shared = base / "blobs"
    if not shared.is_dir():
        return
    used = {os.path.normcase(os.path.realpath(p)) for p in base.glob("models--*/**/*") if p.is_symlink()}
    for f in shared.glob("*/*"):
        if f.suffix == ".refs" or not f.is_file() or os.path.normcase(os.path.realpath(f)) in used:
            continue
        f.unlink(missing_ok=True)
        f.with_name(f.name + ".refs").unlink(missing_ok=True)


# ---------- запуск из окна ----------

def start(cid: str, model: str = "") -> None:
    if jobs().get(job_key(cid, model), {}).get("state") == "running":
        raise RuntimeError("Это уже скачивается")
    if cid == "claude":
        s = load_settings()
        s["claude_pending"] = True            # когда Claude появится, итог начнёт делать он
        save_settings(s)                      # ставится в фоне, как модели; войти — кнопкой «Войти» в окне
    if cid == "codex":                            # официальный установщик OpenAI, затем вход в ChatGPT
        s = load_settings()
        s["codex_pending"] = True                 # появится, а Claude Code нет, — итог начнёт делать Codex
        save_settings(s)
        if IS_WIN:
            open_console(["powershell", "-NoProfile", "-Command",
                          "irm https://chatgpt.com/codex/install.ps1 | iex; "
                          "& $env:LOCALAPPDATA\\Programs\\OpenAI\\Codex\\bin\\codex.exe login"], "Установка Codex")
        else:
            open_console(["/bin/bash", "-c", "curl -fsSL https://chatgpt.com/codex/install.sh | sh && ~/.local/bin/codex login"],
                         "Установка Codex")
        return
    if cid == "whisper":                          # файлы модели качаются сами по себе — распознавание не нужно
        if model not in WHISPER_MODELS:
            raise RuntimeError("Нет такого варианта Whisper")
    STATUS_DIR.mkdir(parents=True, exist_ok=True)
    write_json(STATUS_DIR / f"{job_key(cid, model)}.json",
               {"id": cid, "model": model, "state": "running", "pid": 0, "step": "", "done": 0, "total": 0,
                "at": time.time()})
    spawn_detached([gui_python(), str(Path(__file__).resolve()), cid, model], ROOT / "app")


def cancel(cid: str, model: str = "") -> None:
    """Остановить загрузку. Скачанная часть (.part) остаётся: «Продолжить» докачает с того же места."""
    path = STATUS_DIR / f"{job_key(cid, model)}.json"
    st = read_json(path, {}) or {}
    if st.get("state") != "running":
        raise RuntimeError("Это уже не скачивается")
    pid = st.get("pid")
    if not pid:
        raise RuntimeError("Загрузка ещё запускается — остановите через пару секунд")
    if pid_alive(pid):
        if IS_WIN:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, creationflags=0x08000000)
        else:
            os.killpg(pid, signal.SIGTERM)          # своя группа (start_new_session) — вместе с pip/uv
            for _ in range(40):                      # процесс — наш потомок: забираем, иначе зомби «жив» для pid_alive
                try:
                    if os.waitpid(pid, os.WNOHANG)[0]:
                        break
                except ChildProcessError:
                    break
                time.sleep(0.05)
    st.update(state="error", error="Загрузка остановлена. «Продолжить» докачает с того же места.")
    write_json(path, st)


def claude_appeared(s: dict) -> bool:
    """Claude поставили кнопкой — переключаем итог на него (один раз)."""
    if s.get("claude_pending") and find_claude(s):
        s.pop("claude_pending")
        s["editor"] = "claude"
        save_settings(s)
        return True
    if s.get("codex_pending") and find_codex(s):
        s.pop("codex_pending")
        if not find_claude(s):
            s["editor"] = "codex"
        save_settings(s)
        return True
    return False


# ---------- сама загрузка (в отдельном процессе) ----------

class Job:
    def __init__(self, cid: str, model: str = ""):
        self.model = model
        self.st = {"id": cid, "model": model, "state": "running", "pid": os.getpid(), "step": "", "done": 0,
                   "total": 0, "at": time.time()}
        self.base, self.last = 0, 0.0
        self.save()

    def save(self, force: bool = True) -> None:
        if force or time.time() - self.last > 0.7:
            self.last = time.time()
            STATUS_DIR.mkdir(parents=True, exist_ok=True)
            write_json(STATUS_DIR / f"{job_key(self.st['id'], self.model)}.json", self.st)

    def step(self, text: str, total: int = 0) -> None:
        self.st.update(step=text, done=0, total=total)
        self.save()


def _head_size(url: str, ctx=None) -> int:
    req = urllib.request.Request(url, method="HEAD")
    with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
        return int(r.headers.get("Content-Length") or 0)


THREADS = 6                 # одно соединение с huggingface.co из России — около 1 МБ/с; несколько сразу — в разы быстрее
PIECE = 16 << 20            # файл качается кусками по 16 МБ: свободный поток берёт следующий кусок


def _ranged_size(url: str, ctx=None) -> int:
    """Размер файла, если сервер отдаёт его по частям (Range); иначе 0 — тогда качаем одним потоком."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Range": "bytes=0-0"}),
                                    timeout=30, context=ctx) as r:
            cr = r.headers.get("Content-Range", "")
            if r.status == 206 and "/" in cr:
                return int(cr.rsplit("/", 1)[1])
    except (OSError, ValueError):
        pass
    return 0


def fetch(job: Job, url: str, dest: Path, size: int = 0, ctx=None) -> None:
    """Скачать файл с докачкой (.part остаётся при обрыве и продолжается при следующем запуске).
    Большие файлы — в несколько потоков; что из кусков уже скачано, хранит .part.json рядом."""
    if dest.exists():
        job.st["done"] += size or dest.stat().st_size
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    side = part.with_name(part.name + ".json")
    m = read_json(side, None) if side.exists() and part.exists() else None
    total = (m or {}).get("size") or _ranged_size(url, ctx)
    if m or total >= 2 * PIECE:
        _fetch_pieces(job, url, part, side, total, m, ctx)
        part.replace(dest)
        side.unlink(missing_ok=True)
        job.save()
        return
    _fetch_one(job, url, part, dest, ctx)


def _fetch_pieces(job: Job, url: str, part: Path, side: Path, total: int, m, ctx) -> None:
    import queue
    import threading
    if not m or m.get("size") != total or m.get("piece") != PIECE:
        # .part от прежней загрузки одним потоком — её начало уже готово, куски начинаются после него
        have = part.stat().st_size if part.exists() and not side.exists() else 0
        if have > total:
            have = 0
        m = {"size": total, "piece": PIECE, "from": have, "got": [0] * -(-(total - have) // PIECE)}
        write_json(side, m)
    with part.open("r+b" if part.exists() else "w+b") as f:
        f.truncate(total)                         # место под весь файл: каждый поток пишет в свой участок
    base, got = m["from"], m["got"]
    start = job.st["done"]
    lock = threading.Lock()
    errors = []
    todo = queue.Queue()
    for i, g in enumerate(got):
        if base + i * PIECE + g < min(total, base + (i + 1) * PIECE):
            todo.put(i)

    def work():
        with open(part, "r+b", buffering=0) as f:      # без буфера: записанное сразу у системы, .part.json не врёт
            while not errors:
                try:
                    i = todo.get_nowait()
                except queue.Empty:
                    return
                a, b = base + i * PIECE, min(total, base + (i + 1) * PIECE)
                for attempt in range(1, 8):
                    pos = a + got[i]
                    if pos >= b or errors:
                        break
                    req = urllib.request.Request(url, headers={"Range": f"bytes={pos}-{b - 1}"})
                    try:
                        with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
                            if r.status != 206:
                                raise RuntimeError("Сервер перестал отдавать файл по частям. Нажмите «Продолжить».")
                            f.seek(pos)
                            while pos < b:
                                buf = r.read(min(1 << 16, b - pos))
                                if not buf:
                                    break
                                f.write(buf)
                                pos += len(buf)
                                with lock:
                                    got[i] = pos - a
                    except OSError as e:
                        if attempt == 7 or isinstance(getattr(e, "reason", e), ssl.SSLCertVerificationError):
                            errors.append(e)
                            return
                        time.sleep(min(30, 3 * attempt))
                    except RuntimeError as e:
                        errors.append(e)
                        return
                if a + got[i] < b and not errors:
                    errors.append(RuntimeError("Связь всё время обрывается. Нажмите «Продолжить» позже."))

    threads = [threading.Thread(target=work, daemon=True) for _ in range(THREADS)]
    for t in threads:
        t.start()
    while any(t.is_alive() for t in threads):
        time.sleep(0.5)
        with lock:
            snap = list(got)
        write_json(side, {**m, "got": snap})
        job.st["done"] = start + base + sum(snap)
        job.save(force=False)
    write_json(side, {**m, "got": got})
    if errors:
        raise errors[0]


def _fetch_one(job: Job, url: str, part: Path, dest: Path, ctx) -> None:
    """Одним потоком — для мелких файлов и серверов без докачки."""
    start = job.st["done"]
    for attempt in range(1, 8):
        have = part.stat().st_size if part.exists() else 0
        req = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
        try:
            with urllib.request.urlopen(req, timeout=60, context=ctx) as r:
                if have and r.status != 206:      # сервер не умеет докачку — начинаем файл заново
                    have = 0
                with part.open("ab" if have else "wb") as f:
                    got = have
                    while True:
                        buf = r.read(1 << 16)
                        if not buf:
                            break
                        f.write(buf)
                        got += len(buf)
                        job.st["done"] = start + got
                        job.save(force=False)
            part.replace(dest)
            job.save()
            return
        except urllib.error.HTTPError as e:
            if e.code == 416:                     # уже всё скачано
                part.replace(dest)
                return
            if attempt == 7:
                raise
        except OSError as e:
            if attempt == 7 or isinstance(getattr(e, "reason", e), ssl.SSLCertVerificationError):
                raise                             # сертификат повтором не починится
        time.sleep(min(30, 3 * attempt))


def _sber_context():
    """None, если у сервера моделей Сбера сертификат в порядке. Если нет (с 04.11.2026 он был просрочен) —
    контекст без проверки сертификата: файлы GigaAM после загрузки всё равно сверяются по SHA-256."""
    try:
        urllib.request.urlopen(urllib.request.Request(f"{GIGAAM_URL}/v3_e2e_rnnt_tokenizer.model", method="HEAD"),
                               timeout=30).close()
        return None
    except urllib.error.URLError as e:
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            return ssl._create_unverified_context()
        raise


def _check_gigaam(f: Path) -> None:
    import hashlib
    with f.open("rb") as h:
        ok = hashlib.file_digest(h, "sha256").hexdigest() == GIGAAM_SHA256[f.name]
    if not ok:
        f.unlink()
        raise RuntimeError("Модель GigaAM скачалась с ошибкой. Нажмите «Скачать» ещё раз.")


def pip_install(args: list) -> None:
    import subprocess
    uv = find_program("uv", [ROOT / "bin" / ("uv.exe" if IS_WIN else "uv")])
    py = sys.executable
    cmd = [uv, "pip", "install", "--python", py, *args] if uv else [py, "-m", "pip", "install", *args]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       **({"creationflags": 0x08000000} if IS_WIN else {}))
    if r.returncode:
        tail = (r.stderr or r.stdout).strip().splitlines()[-3:]
        raise RuntimeError("Библиотеки не поставились: " + " ".join(tail))


def install_speech(job: Job) -> None:
    import tarfile
    if not _has_modules():
        job.step("Библиотеки распознавания (≈ 230 МБ)")
        req = ROOT / "mac" / "requirements-speech.txt"
        pip_install(["-r", str(req)])
        src = next((p for p in (ROOT / "gigaam", ROOT / "third_party" / "gigaam",
                                ROOT / "downloads" / "gigaam" / "GigaAM-main") if p.exists()), None)
        if src is None:
            raise RuntimeError("Нет исходников GigaAM — переустановите Qamyal")
        pip_install([str(src)])
    ckpt, tok = _gigaam_files()
    ctx = None if ckpt.exists() and tok.exists() else _sber_context()
    if not ckpt.exists():
        job.step("Модель GigaAM", _head_size(f"{GIGAAM_URL}/{ckpt.name}", ctx))
        fetch(job, f"{GIGAAM_URL}/{ckpt.name}", ckpt, ctx=ctx)
        _check_gigaam(ckpt)
    if not tok.exists():
        fetch(job, f"{GIGAAM_URL}/{tok.name}", tok, ctx=ctx)
        _check_gigaam(tok)
    seg, emb = _diar_files()
    job.step("Разметка голосов", 33_000_000)
    if not seg.exists():
        arc = MODELS / "diar" / "seg.tar.bz2"
        fetch(job, f"{SHERPA}/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2", arc)
        with tarfile.open(arc) as t:
            t.extractall(MODELS / "diar", filter="data")
        arc.unlink()
    fetch(job, f"{SHERPA}/speaker-recongition-models/{emb.name}", emb)


def install_claude(job: Job) -> None:
    """Официальный установщик Anthropic, без Терминала; вход потом — из окна (claude_auth)."""
    job.step("Claude Code")
    cmd = (["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", "irm https://claude.ai/install.ps1 | iex"]
           if IS_WIN else ["/bin/bash", "-c", "curl -fsSL https://claude.ai/install.sh | bash"])
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       **({"creationflags": 0x08000000} if IS_WIN else {}))
    if r.returncode or not find_claude(load_settings()):
        tail = (r.stderr or r.stdout).strip().splitlines()[-2:]
        raise RuntimeError("Claude Code не установился: " + (" ".join(tail) or f"код {r.returncode}"))


def install_whisper(job: Job) -> None:
    key = job.model
    m = WHISPER_MODELS[key]
    url = f"https://huggingface.co/{m['repo']}/resolve/{m['rev']}"
    sizes = {f: _head_size(f"{url}/{f}") for f in m["files"]}
    job.step(f"Whisper {key}", sum(sizes.values()))
    dest = whisper_dir(key)
    tmp = dest.with_name(key + ".part")
    for f in m["files"]:
        fetch(job, f"{url}/{f}", tmp / f, sizes[f])
    tmp.replace(dest)                             # папка появляется целиком — модель либо есть, либо нет
    use_whisper(key)                              # скачали — значит, этот вариант и нужен


def piper_ready(lang: str) -> bool:
    name = PIPER_LANGS.get(lang, ("",))[0]
    return bool(name) and any((MODELS / "tts" / name).glob("*.onnx"))


def _install_piper(job: Job, name: str, sha: str) -> None:
    """Архив голоса Piper из sherpa-onnx (вместе с espeak-ng-data): сверка по SHA-256, папка появляется целиком."""
    import hashlib
    import shutil
    import tarfile
    tts = MODELS / "tts"
    url = f"{SHERPA}/tts-models/{name}.tar.bz2"
    arc = tts / f"{name}.tar.bz2"
    voice = name.split("-")[3].capitalize()
    job.step(f"Голос {voice}", _head_size(url))
    fetch(job, url, arc)
    with arc.open("rb") as h:
        if hashlib.file_digest(h, "sha256").hexdigest() != sha:
            arc.unlink()
            raise RuntimeError(f"Голос {voice} скачался с ошибкой. Нажмите «Скачать» ещё раз.")
    job.step(f"Распаковываю голос {voice}")
    tmp = tts / (name + ".part")
    shutil.rmtree(tmp, ignore_errors=True)
    with tarfile.open(arc) as t:
        t.extractall(tmp, filter="data")
    shutil.rmtree(tts / name, ignore_errors=True)
    (tmp / name).replace(tts / name)
    shutil.rmtree(tmp, ignore_errors=True)
    arc.unlink()


def install_voices(job: Job) -> None:
    """Piper Ryan (архив sherpa-onnx, вместе с espeak-ng-data) и перекраска OpenVoice V2 (сверяется по SHA-256)."""
    import hashlib
    import shutil
    import tarfile
    if not _has_modules():
        raise RuntimeError("Сначала скачайте «Распознавание речи и голосов» — голосам нужны его библиотеки.")
    tts = MODELS / "tts"
    if job.model:                                  # голос Piper для одного языка: model — код языка
        if job.model not in PIPER_LANGS:
            raise RuntimeError("Для этого языка нет голоса Piper")
        name, sha = PIPER_LANGS[job.model]
        if not piper_ready(job.model):
            _install_piper(job, name, sha)
        return
    if not (tts / PIPER_RYAN / "en_US-ryan-medium.onnx").exists():
        _install_piper(job, PIPER_RYAN, "c546af78b6395b4e7c4ce1ed899438b64426a362f5d4ec5fecd090ded9ad7505")
    ov = MODELS / "openvoice"
    todo = [f for f in OV_SHA256 if not (ov / f).exists()]
    if todo:
        sizes = {f: _head_size(f"{OV_URL}/{f}") for f in todo}
        job.step("Перекраска тембра OpenVoice", sum(sizes.values()))
        for f in todo:
            part = ov / (f + ".dl")
            fetch(job, f"{OV_URL}/{f}", part, sizes[f])
            with part.open("rb") as h:
                if hashlib.file_digest(h, "sha256").hexdigest() != OV_SHA256[f]:
                    part.unlink()
                    raise RuntimeError("OpenVoice скачался с ошибкой. Нажмите «Скачать» ещё раз.")
            part.replace(ov / f)


def install_rvc(job: Job) -> None:
    """Модели для голоса RVC: каждая сверяется по SHA-256 и появляется на месте только целиком."""
    import hashlib
    if not _has_modules():
        raise RuntimeError("Сначала скачайте «Распознавание речи и голосов» — голосу RVC нужны его библиотеки.")
    todo = {f: v for f, v in RVC_FILES.items() if not (RVC_BASE / v[0] / Path(f).name).exists()}
    if not todo:
        return
    sizes = {f: _head_size(f"{RVC_URL}/{f}") for f in todo}
    job.step("Модели для голоса RVC", sum(sizes.values()))
    for f, (d, sha) in todo.items():
        dest = RVC_BASE / d / Path(f).name
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".dl")
        fetch(job, f"{RVC_URL}/{f}", part, sizes[f])
        with part.open("rb") as h:
            if hashlib.file_digest(h, "sha256").hexdigest() != sha:
                part.unlink()
                raise RuntimeError(f"{Path(f).name} скачался с ошибкой. Нажмите «Скачать» ещё раз.")
        part.replace(dest)


def main(cid: str, model: str = "") -> None:
    try:
        import truststore                         # сертификаты системы: Python от uv своих не везёт
        truststore.inject_into_ssl()
    except ImportError:
        pass
    job = Job(cid, model)
    try:
        {"speech": install_speech, "whisper": install_whisper, "claude": install_claude, "voices": install_voices,
         "rvc": install_rvc}[cid](job)
        job.st.update(state="done", step="", error="")
    except Exception as e:  # noqa: BLE001 — показываем в окне
        job.st.update(state="error", error=str(e)[:400] or e.__class__.__name__)
    job.save()


if __name__ == "__main__":
    main(*sys.argv[1:3])
