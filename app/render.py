"""Оформление итога: документ Word и страница с плеером."""
import html
import json
from pathlib import Path

from common import fmt_duration, fmt_time, projects_of


def meta_line(res: dict) -> str:
    ps = projects_of(res)
    parts = [(f"проекты: {', '.join(ps)}" if len(ps) > 1 else f"проект: {ps[0]}") if ps else "",
             res.get("date", ""), fmt_duration(res.get("duration", 0))]
    if res.get("participants"):
        parts.append("участники: " + ", ".join(res["participants"]))
    return " · ".join(p for p in parts if p)


def task_text(t, with_project: bool = False) -> str:
    if isinstance(t, str):
        return t
    s = t.get("what", "")
    if t.get("who"):
        s = f"{t['who']}: {s}"
    if t.get("when"):
        s += f" (срок: {t['when']})"
    if with_project and t.get("project"):
        s += f" — {t['project']}"
    return s


def sections(res: dict) -> list:
    many = len(projects_of(res)) > 1          # у записи несколько проектов — у задачи видно, к какому она
    out = [(title, [task_text(x, many) for x in res.get(key) or []])
           for title, key in (("Кратко", "summary"), ("Решения", "decisions"), ("Задачи", "tasks"))]
    marks = []
    for m in res.get("marks") or []:
        near = min(res["turns"], key=lambda t: abs(t["t"] - m["t"]), default=None)
        what = m.get("note") or (f"{near['who']}: {near['text'][:120]}…" if near else "")
        marks.append(f"{fmt_time(m['t'])} — {what}")
    out.append(("Отмеченные моменты", marks))
    total = sum(x["sec"] for x in res.get("stats") or []) or 1
    out.append(("Кто сколько говорил", [f"{x['who']}: {fmt_duration(x['sec'])} ({x['sec'] * 100 // total}%)"
                                         for x in res.get("stats") or []]))
    return out


def shot_caption(f: dict, res: dict) -> str:
    """«Экран, 12:34 — что на экране» (подпись Claude из краткого содержания, если есть)."""
    screens = res.get("screens")
    what = screens.get(f["file"].rsplit("/", 1)[-1], "") if isinstance(screens, dict) else ""
    what = what.strip() if isinstance(what, str) else ""          # ответ модели — не доверяем форме
    return f"Экран, {fmt_time(f['t'])}" + (f" — {what}" if what else "")


def frames_by_turn(turns: list, frames: list) -> dict:
    """Кадр экрана ставим перед репликой, во время которой он появился: {номер реплики: [кадры]}."""
    out = {}
    for f in frames or []:
        k = 0
        for i, t in enumerate(turns):
            if t["t"] <= f["t"] + 0.5:
                k = i
            else:
                break
        out.setdefault(k, []).append(f)
    return out


def write_docx(res: dict, path: Path, frames: list = None) -> None:
    """frames — кадры записи экрана [{t, file}], пути от папки записи."""
    from docx import Document
    from docx.shared import Cm, Pt, RGBColor

    doc = Document()
    st = doc.styles["Normal"]
    st.font.name, st.font.size = "Calibri", Pt(11)
    doc.add_heading(res["title"], level=1)
    p = doc.add_paragraph(meta_line(res))
    p.runs[0].font.color.rgb = RGBColor(0x66, 0x66, 0x66)
    for title, items in sections(res):
        if items:
            doc.add_heading(title, level=2)
            for it in items:
                doc.add_paragraph(it, style="List Bullet")
    doc.add_heading("Расшифровка", level=2)
    shots = frames_by_turn(res["turns"], frames)
    for i, t in enumerate(res["turns"]):
        for f in shots.get(i, []):
            img = path.parent / f["file"]
            if img.exists():
                doc.add_picture(str(img), width=Cm(16))
                cap = doc.add_paragraph().add_run(shot_caption(f, res))
                cap.font.size, cap.font.color.rgb = Pt(9), RGBColor(0x88, 0x88, 0x88)
        p = doc.add_paragraph()
        r = p.add_run(f"[{fmt_time(t['t'])}] ")
        r.font.color.rgb = RGBColor(0x88, 0x88, 0x88)
        r.font.size = Pt(9)
        p.add_run(f"{t['who']}: ").bold = True
        p.add_run(t["text"])
        p.paragraph_format.space_after = Pt(4)
    doc.save(str(path))


PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root{{--bg:#fafaf8;--fg:#1d1d1b;--muted:#6b6b66;--line:#e4e3de;--card:#fff;--accent:#1f5fbf;--now:#fff3c4}}
@media (prefers-color-scheme:dark){{:root{{--bg:#191917;--fg:#ecebe6;--muted:#9a9a93;--line:#33332f;--card:#22221f;--accent:#7fb0ff;--now:#3d3519}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);font:16px/1.55 "Segoe UI",system-ui,sans-serif}}
header{{position:sticky;top:0;z-index:1;background:var(--card);border-bottom:1px solid var(--line);padding:12px 16px}}
header h1{{font-size:19px;margin:0 0 2px}} header .meta{{color:var(--muted);font-size:13px;margin-bottom:8px}}
audio{{width:100%;height:36px}}
.media{{display:flex;gap:8px;align-items:center}} .media audio{{flex:1}}
.vbtn{{font:inherit;font-size:14px;padding:6px 12px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);cursor:pointer}}
.vbtn.on{{background:var(--accent);border-color:var(--accent);color:#fff}}
video{{display:block;width:100%;max-height:45vh;background:#000;border-radius:6px;margin-top:8px}} video[hidden]{{display:none}}
main{{max-width:860px;margin:0 auto;padding:8px 16px 80px}}
h2{{font-size:16px;margin:24px 0 6px}} ul{{margin:0;padding-left:22px}}
.turn{{display:grid;grid-template-columns:56px 1fr;gap:8px;padding:6px 8px;border-radius:6px}}
.turn.now{{background:var(--now)}}
.ts{{color:var(--accent);font-size:13px;padding-top:2px;cursor:pointer;text-decoration:none;font-variant-numeric:tabular-nums}}
.who{{font-weight:600}}
.shot{{margin:10px 0 10px 64px}} .shot img{{display:block;max-width:100%;border:1px solid var(--line);border-radius:6px;cursor:pointer}}
.shot figcaption{{color:var(--muted);font-size:12px;margin-top:3px}}
</style></head><body>
<header><h1>{title}</h1><div class="meta">{meta}</div><div class="media"><audio id="a" controls preload="metadata" src="запись.mp3"></audio>{vbtn}</div>{video}</header>
<main>{sections}<h2>Расшифровка</h2>
{turns}
</main>
<script>
const a=document.getElementById('a'),v=document.getElementById('v'),vb=document.getElementById('vb'),M={vmap};
const rows=[...document.querySelectorAll('.turn')],ts=rows.map(r=>+r.dataset.t);
// у видео свои секунды (паузы записи вырезаны по-своему): переводим по карте [запись с, по, видео]
const toV=t=>{{for(const [r0,r1,x] of M)if(t<r1)return x+Math.max(0,t-r0);const l=M[M.length-1];return l?l[2]+t-l[0]:t;}};
const fromV=x=>{{for(const [r0,r1,y] of M)if(x<y+r1-r0)return r0+Math.max(0,x-y);const l=M[M.length-1];return l?l[1]:x;}};
let m=a;const now=()=>m===v?fromV(v.currentTime):a.currentTime;
const seek=(t,play)=>{{if(m===v)v.currentTime=toV(t);else a.currentTime=t;if(play)m.play();}};
document.querySelectorAll('.ts').forEach(x=>x.onclick=e=>{{e.preventDefault();seek(+x.closest('.turn').dataset.t,true);}});
document.querySelectorAll('.shot img').forEach(x=>x.onclick=()=>{{const t=+x.closest('.shot').dataset.t;if(vb&&m!==v)vb.click();seek(t,true);}});
if(vb)vb.onclick=()=>{{const t=now(),go=!m.paused;m.pause();m=m===a?v:a;v.hidden=m!==v;vb.classList.toggle('on',m===v);seek(t,go);}};
let cur=-1;const upd=e=>{{if(e.target!==m)return;const t=now();let i=-1;for(let k=0;k<ts.length&&ts[k]<=t+0.3;k++)i=k;
if(i!==cur){{if(cur>=0)rows[cur].classList.remove('now');if(i>=0){{rows[i].classList.add('now');if(!m.paused)rows[i].scrollIntoView({{block:'center',behavior:'smooth'}});}}cur=i;}}}};
a.ontimeupdate=upd;if(v)v.ontimeupdate=upd;
</script></body></html>"""


def write_html(res: dict, path: Path, video: list = None, frames: list = None) -> None:
    """video — карта «время записи → время видео», если рядом лежит видео.mp4 (запись экрана);
    frames — кадры экрана [{t, file}], встают перед репликами."""
    e = html.escape
    shots = frames_by_turn(res["turns"], frames)

    def shot(f):
        return (f'<figure class="shot" data-t="{f["t"]:.1f}"><img loading="lazy" src="{e(f["file"])}" '
                f'alt="{e(shot_caption(f, res))}" title="Показать видео с этого места">'
                f'<figcaption>{e(shot_caption(f, res))}</figcaption></figure>')
    secs = "".join(f"<h2>{e(title)}</h2><ul>{''.join(f'<li>{e(i)}</li>' for i in items)}</ul>"
                   for title, items in sections(res) if items)
    turns = "\n".join(
        "".join(shot(f) for f in shots.get(i, [])) +
        f'<div class="turn" data-t="{t["t"]:.1f}"><a class="ts" href="#">{fmt_time(t["t"])}</a>'
        f'<div><span class="who">{e(t["who"])}:</span> {e(t["text"])}</div></div>'
        for i, t in enumerate(res["turns"]))
    has_video = video is not None
    path.write_text(PAGE.format(
        title=e(res["title"]), meta=e(meta_line(res)), sections=secs, turns=turns,
        vbtn='<button class="vbtn" id="vb" title="Показать запись экрана">▶ Видео</button>' if has_video else "",
        video='<video id="v" hidden controls preload="metadata" src="видео.mp4"></video>' if has_video else "",
        vmap=json.dumps(video or [])), encoding="utf-8")


SRT_CHARS = 84           # знаков в одном субтитре — две строки по 42


def _srt_time(sec: float) -> str:
    ms = int(round(max(0.0, sec) * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def _srt_pieces(text: str) -> list:
    """Реплика → куски для субтитров: по предложениям, не длиннее SRT_CHARS, без разрыва слов."""
    import re
    out, cur = [], ""
    for word in re.findall(r"\S+", text):
        if cur and len(cur) + 1 + len(word) > SRT_CHARS:
            out.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}" if cur else word
            if cur.endswith((".", "!", "?", "…")) and len(cur) > SRT_CHARS // 2:
                out.append(cur)
                cur = ""
    return out + ([cur] if cur else [])


def write_srt(res: dict, path: Path) -> None:
    """Субтитры ко звуку записи (запись.mp3): реплика делится на куски, время — по длине куска."""
    turns = [t for t in res.get("turns") or [] if t.get("text")]
    end_all = res.get("duration") or (turns[-1]["t"] + 10 if turns else 0)
    blocks = []
    for k, t in enumerate(turns):
        nxt = turns[k + 1]["t"] if k + 1 < len(turns) else end_all
        span = max(1.0, min(nxt - t["t"], len(t["text"]) / 12 + 2))      # не дольше, чем говорят ~12 знаков/с
        pieces = _srt_pieces(t["text"])
        total = sum(len(p) for p in pieces) or 1
        at = t["t"]
        for p in pieces:
            dur = span * len(p) / total
            blocks.append((at, at + dur, (f"{t['who']}: " if p is pieces[0] else "") + p))
            at += dur
    lines = []
    for n, (a, b, text) in enumerate(blocks, 1):
        lines += [str(n), f"{_srt_time(a)} --> {_srt_time(b)}", text, ""]
    path.write_text("\n".join(lines), encoding="utf-8-sig")       # с BOM: так кириллицу понимают все плееры


def _yaml(v) -> str:
    return json.dumps(v, ensure_ascii=False)       # JSON — подмножество YAML: кавычки и списки без сюрпризов


def write_md(res: dict, path: Path, job: dict = None) -> None:
    """Markdown для заметок (Obsidian и т.п.) и для агентов: сведения о записи — в шапке (frontmatter)."""
    job = job or {}
    many = len(projects_of(res)) > 1
    head = {"title": res.get("title", ""), "date": res.get("date", ""),
            "duration": fmt_duration(res.get("duration", 0)), "participants": res.get("participants") or [],
            "projects": projects_of(res), "service": job.get("service", ""), "source": "Qamyal",
            "qamyal_id": job.get("id", "")}
    out = ["---"] + [f"{k}: {_yaml(v)}" for k, v in head.items() if v not in ("", [], None)] + ["---", "",
                                                                                              f"# {res.get('title', '')}", ""]
    times = {"summary": res.get("summary_t") or [], "decisions": res.get("decisions_t") or []}
    for title, key in (("Кратко", "summary"), ("Решения", "decisions")):
        items = res.get(key) or []
        if items:
            out += [f"## {title}", ""]
            for i, x in enumerate(items):
                t = times[key][i] if i < len(times[key]) and isinstance(times[key][i], str) else ""
                out.append(f"- {x}" + (f" `[{t}]`" if t else ""))
            out.append("")
    tasks = res.get("tasks") or []
    if tasks:
        out += ["## Задачи", ""]
        for x in tasks:
            t = x.get("t", "") if isinstance(x, dict) else ""
            out.append(f"- [ ] {task_text(x, many)}" + (f" `[{t}]`" if t else ""))
        out.append("")
    for title, items in sections(res)[3:]:            # отмеченные моменты, кто сколько говорил
        if items:
            out += [f"## {title}", ""] + [f"- {x}" for x in items] + [""]
    out += ["## Расшифровка", ""]
    for t in res.get("turns") or []:
        out += [f"**[{fmt_time(t['t'])}] {t['who']}:** {t['text']}", ""]
    path.write_text("\n".join(out), encoding="utf-8")


def export(job_dir: Path, res: dict, what: str) -> Path:
    """Выгрузка рядом с Word: what — srt (субтитры) или md (Markdown). Возвращает путь к файлу."""
    from common import read_job
    path = job_dir / f"{file_base(res)}.{what}"
    if what == "srt":
        write_srt(res, path)
    else:
        write_md(res, path, read_job(job_dir))
    return path


def file_base(res: dict, what: str = "", limit: int = 70) -> str:
    """Имя файла: «2026-10-19 Замечания по тренажёру» (дата разговора + краткое название)."""
    import re
    from common import safe_name
    m = re.match(r"(\d{2})\.(\d{2})\.(\d{4})", res.get("date", ""))
    title = safe_name(res.get("title") or "Расшифровка")
    if len(title) > limit:
        title = title[:limit].rsplit(" ", 1)[0].rstrip(" ,.—-")
    parts = [f"{m[3]}-{m[2]}-{m[1]}" if m else "", f"{what} — {title}" if what else title]
    return " ".join(p for p in parts if p)


def outputs(job_dir: Path) -> dict:
    """Пути к готовым Word и странице записи (старые записи — «Итог.*»)."""
    names = json.loads((job_dir / "черновики" / "файлы.json").read_text(encoding="utf-8")) \
        if (job_dir / "черновики" / "файлы.json").exists() else {}
    return {k: job_dir / names.get(k, f"Итог.{k}") for k in ("docx", "html")}


def render(job_dir: Path, res: dict) -> None:
    participants = []
    for t in res["turns"]:
        if t["who"] not in participants and not t["who"].startswith("Спикер"):
            participants.append(t["who"])
    res["participants"] = participants
    (job_dir / "черновики" / "итог.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    base = file_base(res)
    new = {"docx": job_dir / f"{base}.docx", "html": job_dir / f"{base}.html"}
    for kind, old in outputs(job_dir).items():      # название поменялось — прежние файлы убираем
        if old != new[kind] and old.exists():
            try:
                old.unlink()
            except OSError:
                pass                                # открыт в Word — оставляем как есть
    video, frames = None, None
    if (job_dir / "видео.mp4").exists():
        from common import read_job
        j = read_job(job_dir)
        video = j.get("video_map") or []
        frames = [f for f in j.get("frames") or [] if (job_dir / f["file"]).exists()]
    write_docx(res, new["docx"], frames)
    write_html(res, new["html"], video, frames)
    (job_dir / "черновики" / "файлы.json").write_text(
        json.dumps({k: p.name for k, p in new.items()}, ensure_ascii=False), encoding="utf-8")
