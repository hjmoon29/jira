#!/usr/bin/env python3
"""메신저 문의 대응 — 네이버웍스 대화방을 실시간으로 지켜보며, 새 질문마다 Claude 가 '무슨 뜻인지 + 답변 초안'을 만든다.

- watcher.py : 메신저 브라우저(업무봇 공용 프로필)를 열어 둔 채 방을 15초마다 읽고, 새 메시지를 items.json 에 쌓는다.
               다른 사람 메시지가 20초 동안 멈추면 묶어서 Claude 분석, 화면의 '보내기' 요청(outbox)도 이 브라우저로 보낸다.
- adapter.py : 업무봇 화면 ↔ 이 모듈 (보기·시작·중지·보내기·다시 만들기·논의 정리)
저장: runs/msg-watch/ — state.json(실행 상태) · items.json(메시지·분석) · config.json(방별 기준 문서·Q&A 기록 파일) · outbox/ · watcher.log
"""
import datetime as dt, json, os, re, subprocess, sys, time, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
BOTS = os.path.dirname(HERE)
sys.path[:0] = [os.path.join(BOTS, "spec-doc"), os.path.join(BOTS, "intimacy"), BOTS]
import spec_doc as sd  # noqa: E402  Claude 실행·Google 문서 읽기

BotError = sd.BotError
DIR = os.path.join(sd.RUNS, "msg-watch")
STATE = os.path.join(DIR, "state.json")
ITEMS = os.path.join(DIR, "items.json")
CONFIG = os.path.join(DIR, "config.json")
OUTBOX = os.path.join(DIR, "outbox")
LOG = os.path.join(DIR, "watcher.log")
DOCS_CACHE = os.path.join(DIR, "docs_cache.txt")
MEMORY = os.path.join(os.path.expanduser("~"), ".claude", "projects", "C--Users-20020911", "memory")
DOWNLOADS = os.path.join(os.path.expanduser("~"), "Downloads")
ME = "문효준"
MODEL = "opus"

DEFAULT_ROOMS = {
    "좌욕스파 비데": {
        "docs": ["https://docs.google.com/spreadsheets/d/1H73XpJDT4iqrOcZZf1i0RgW-AAK8Nsworl013zCrguY/edit",
                 "https://docs.google.com/spreadsheets/d/1EnSKS609tcgH5i3sCvWh_VNcbqM2lBU81u35hO01NtE/edit"],
        "qa_file": "project_spa_bidet_dev_qa.md",
        "notes": "좌욕스파 비데(BASH53-A) IoCare+ 개발 문의. IoT플랫폼개발팀(서진봉님·황혜련님)·IoT서비스개발팀(홍민재님)·IoT앱개발팀. "
                 "기준: 앱 설계 방향 정의_좌욕스파 비데(3. 디바이스 탭 ② 집계 규칙·③ 상황별·확인 사항), 비데군 BLE 프로토콜 v1.2.5.",
    }
}


# ---------- 파일 ----------
def jload(p, d):
    try:
        return json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError):
        return d


def jsave(p, o):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = f"{p}.{os.getpid()}.tmp"
    json.dump(o, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    for _ in range(20):  # 화면이 마침 읽는 중이면 잠깐 기다렸다 다시
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            time.sleep(0.1)
    os.replace(tmp, p)


def now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def config():
    c = jload(CONFIG, {})
    rooms = c.setdefault("rooms", {})
    for k, v in DEFAULT_ROOMS.items():
        rooms.setdefault(k, v)
    c.setdefault("last_room", "좌욕스파 비데")
    return c


def room_conf(name):
    rooms = config()["rooms"]
    return rooms.get(name) or next((v for k, v in rooms.items() if k.replace(" ", "") == name.replace(" ", "")), {})


def save_room_conf(name, docs=None, notes=None):
    c = config()
    r = c["rooms"].setdefault(name, {"docs": [], "qa_file": "", "notes": ""})
    if docs is not None:
        r["docs"] = docs
    if notes is not None:
        r["notes"] = notes
    c["last_room"] = name
    jsave(CONFIG, c)


# ---------- 실행 상태 ----------
def pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, encoding="cp949", errors="replace")
        return str(pid) in r.stdout
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def state():
    s = jload(STATE, {})
    if s.get("status") in ("starting", "running") and not pid_alive(s.get("pid")):
        s["status"], s["error"] = "stopped", s.get("error") or "감시 프로그램이 종료되었습니다"
    return s


def start(room, minutes, docs=None, notes=None):
    s = state()
    if s.get("status") in ("starting", "running"):
        raise BotError(f"이미 '{s.get('room')}' 방을 지켜보는 중입니다. 먼저 [그만 보기]를 눌러 주세요.")
    room = (room or "").strip()
    if not room:
        raise BotError("대화방 이름을 적어 주세요.")
    save_room_conf(room, docs, notes)
    os.makedirs(DIR, exist_ok=True)
    jsave(ITEMS, {"room": room, "items": []})
    jsave(STATE, {"status": "starting", "room": room, "minutes": minutes, "started": now(), "msg": "메신저 여는 중…"})
    logf = open(LOG, "w", encoding="utf-8")
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED | NEW_PROCESS_GROUP | NO_WINDOW
    else:
        kw["start_new_session"] = True
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    env.pop("BOT_HUB_PROGRESS", None)
    p = subprocess.Popen([sys.executable, "-I", "-X", "utf8", os.path.join(HERE, "watcher.py"), room, str(minutes)],
                         stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT, cwd=HERE, env=env, close_fds=True, **kw)
    s = jload(STATE, {})
    s["pid"] = p.pid
    jsave(STATE, s)
    return p.pid


def stop():
    s = state()
    pid = s.get("pid")
    if pid and pid_alive(pid):
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        else:
            import signal
            os.killpg(os.getpgid(pid), signal.SIGTERM)
    s["status"], s["ended"], s["msg"] = "stopped", now(), "그만 보기를 눌러 멈췄습니다"
    jsave(STATE, s)


def board():
    s = state()
    d = jload(ITEMS, {"room": s.get("room", ""), "items": []})
    c = config()
    room = s.get("room") or c.get("last_room", "")
    rc = room_conf(room)
    return {"state": s, "room": room, "items": d.get("items", []), "docs": rc.get("docs", []), "notes": rc.get("notes", ""),
            "rooms": sorted(c["rooms"].keys()), "summary": d.get("summary")}


# ---------- 보내기 (실제 전송은 브라우저를 쥔 watcher 가 함) ----------
def send(item_id, text, timeout=100):
    text = (text or "").strip()
    if not text:
        raise BotError("보낼 내용이 비어 있습니다.")
    if state().get("status") != "running":
        raise BotError("방을 지켜보는 중이 아니라 보낼 수 없습니다. 답변을 복사해서 메신저에 직접 붙여 넣어 주세요.")
    os.makedirs(OUTBOX, exist_ok=True)
    rid = uuid.uuid4().hex[:10]
    jsave(os.path.join(OUTBOX, rid + ".req.json"), {"id": rid, "item": item_id, "text": text, "at": now()})
    done = os.path.join(OUTBOX, rid + ".done.json")
    end = time.time() + timeout
    while time.time() < end:
        if os.path.isfile(done):
            r = jload(done, {})
            try:
                os.remove(done)
            except OSError:
                pass
            if not r.get("ok"):
                raise BotError("보내지 못했습니다: " + r.get("why", "알 수 없는 이유"))
            return r
        time.sleep(1)
    raise BotError("보내기 응답이 없습니다 (메신저 확인 필요). 대화방에 실제로 올라갔는지 확인해 주세요.")


def update_item(item_id, **kw):
    d = jload(ITEMS, {"items": []})
    for it in d.get("items", []):
        if it["id"] == item_id:
            it.update(kw)
    jsave(ITEMS, d)


# ---------- Claude 분석 ----------
def qa_text(rc):
    f = rc.get("qa_file")
    if not f:
        return ""
    p = f if os.path.isabs(f) else os.path.join(MEMORY, f)
    try:
        return open(p, encoding="utf-8").read()[:30000]
    except OSError:
        return ""


def load_docs(rc, log=print):
    out = []
    for u in rc.get("docs", []):
        try:
            s = sd.drive_source(u)
            out.append(f"### {s['title']}\n{s['head']}\n{s['text'][:120000]}")
            log(f"기준 문서 읽음: {s['title']} ({len(s['text']):,}자)")
        except Exception as e:  # noqa: BLE001
            log(f"기준 문서 못 읽음: {u} — {e}")
    txt = "\n\n".join(out)
    open(DOCS_CACHE, "w", encoding="utf-8").write(txt)
    return txt


def docs_cached():
    try:
        return open(DOCS_CACHE, encoding="utf-8").read()
    except OSError:
        return ""


def convo_text(items, upto=None, n=60):
    lines = []
    for it in items:
        if it.get("private"):
            continue
        for m in it.get("msgs", []):
            lines.append(f"[{m.get('day', '')} {m.get('tm', '')}] {'나(' + ME + ')' if it['kind'] == 'me' else it.get('who', '')}: {m.get('text', '')}")
        if upto and it["id"] == upto:
            break
    return "\n".join(lines[-n:])


def parse_json(s):
    m = re.search(r"\{.*\}", s or "", re.S)
    if not m:
        raise BotError("Claude 응답을 읽지 못했습니다")
    return json.loads(m.group(0))


def analyze(room, item, items, hint=""):
    rc = room_conf(room)
    q = "\n".join(m.get("text", "") for m in item.get("msgs", []))
    prompt = f"""너는 코웨이 IoT기획팀 {ME}님의 업무 보조다. {ME}님은 IoCare+ 앱 기획 담당이고, 네이버웍스 메신저 '{room}' 방에서 개발팀 문의에 답한다.
아래 [새 메시지]가 무슨 뜻인지 쉽게 풀고, {ME}님이 그대로 붙여 넣어 보낼 수 있는 답변 초안을 만들어라.

규칙
- 답은 [기준 문서]와 [그동안 답한 내용]에 근거한다. 이미 답한 내용과 말이 바뀌지 않게 한다. 근거 없는 내용은 지어내지 말고, 모르면 '확인 후 회신드리겠습니다'처럼 쓴다.
- 답변 초안은 메신저 말투의 존댓말, 짧고 쉽게(필요하면 줄바꿈·'- ' 목록·짧은 예시). 사람 이름에는 '님'. 마크다운 굵게(**) 쓰지 않는다.
- 단순 인사·감사·잡담이라 답할 필요가 없으면 type=chat, draft 는 짧은 맞장구(필요 없으면 빈 문자열).
- 업무와 무관한 사적인 대화면 type=private, meaning·draft 비움.
- 기준 문서와 {ME}님이 앞서 보낸 답이 어긋나면 caution 에 짚는다. 추정은 추정이라고 caution 에 쓴다.
{('- 추가 요청: ' + hint) if hint else ''}

출력은 JSON 하나만:
{{"type": "question|request|info|chat|private", "meaning": "무슨 뜻인지 1~2문장(쉽게)", "draft": "보낼 답변", "basis": "근거 문서·위치 짧게", "caution": "주의·추정·확인 필요(없으면 빈 문자열)"}}

[방 안내]
{rc.get('notes', '')}

[그동안 답한 내용]
{qa_text(rc) or '(없음)'}

[최근 대화]
{convo_text(items, upto=item['id'])}

[새 메시지] ({item.get('who', '')})
{q}

[기준 문서]
{docs_cached()[:300000] or '(없음)'}
"""
    r = sd.run_claude(prompt, model=MODEL, label=f"메신저 문의 대응 · {room}")
    return parse_json(r.get("result", ""))


# ---------- 논의 정리 ----------
def summarize(day=None):
    d = jload(ITEMS, {"items": []})
    room = d.get("room") or state().get("room", "")
    day = day or dt.date.today().isoformat()
    its = [it for it in d.get("items", []) if not it.get("private") and any(m.get("day") == day for m in it.get("msgs", []))]
    if not its:
        its = [it for it in d.get("items", []) if not it.get("private")]
    if not its:
        raise BotError("정리할 대화가 없습니다.")
    prompt = f"""아래는 네이버웍스 '{room}' 방에서 오늘({day}) 개발팀 문의에 {ME}님(IoT기획팀)이 답한 대화다.
오늘 논의를 나중에 다시 보고 기억할 수 있게 아주 쉽게 정리하라. 결론은 {ME}님이 실제로 보낸 답 기준(초안이 아니라 대화에 나온 것).
출력은 JSON 하나만:
{{"title": "한 줄 제목", "people": "참여자(소속·님)", "rows": [{{"q": "질문(누가)", "a": "결론(짧고 쉽게, 예시 있으면 '예)'로)"}}], "todo": ["아직 남은 확인 사항"]}}

[대화]
{convo_text(its, n=400)}
"""
    r = sd.run_claude(prompt, model=MODEL, label=f"메신저 논의 정리 · {room}")
    s = parse_json(r.get("result", ""))
    times = [m.get("tm", "") for it in its for m in it.get("msgs", []) if m.get("tm")]
    s.update({"room": room, "day": day, "span": f"{times[0]} ~ {times[-1]}" if times else ""})
    s["docx"] = save_docx(s)
    s["memory"] = append_memory(room, s)
    d["summary"] = s
    jsave(ITEMS, d)
    return s


def save_docx(s):
    from docx import Document
    from docx.shared import Pt, Cm, RGBColor
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    font = "맑은 고딕"
    doc = Document()
    sec = doc.sections[0]
    sec.left_margin = sec.right_margin = sec.top_margin = sec.bottom_margin = Cm(2)
    st = doc.styles["Normal"]
    st.font.name, st.font.size = font, Pt(10)
    st.element.rPr.rFonts.set(qn("w:eastAsia"), font)

    def run(p, text, bold=False, size=None, gray=False):
        r = p.add_run(text)
        r.bold = bold
        r.font.name = font
        r._element.rPr.rFonts.set(qn("w:eastAsia"), font)
        if size:
            r.font.size = Pt(size)
        if gray:
            r.font.color.rgb = RGBColor(0x55, 0x55, 0x55)

    run(doc.add_paragraph(), s.get("title") or f"{s['room']} 논의 정리", bold=True, size=16)
    p = doc.add_paragraph()
    run(p, f"일시: {s['day']} {s.get('span', '')} · 네이버웍스 '{s['room']}' 대화방\n", size=9, gray=True)
    run(p, f"참여: {s.get('people', '')}", size=9, gray=True)
    run(doc.add_paragraph(), "1. 논의 결과", bold=True, size=12)
    t = doc.add_table(rows=1, cols=2)
    t.style = "Table Grid"
    for c, h in zip(t.rows[0].cells, ("질문", "결론")):
        c.text = ""
        run(c.paragraphs[0], h, bold=True)
        sh = OxmlElement("w:shd"); sh.set(qn("w:val"), "clear"); sh.set(qn("w:color"), "auto"); sh.set(qn("w:fill"), "D9E2F3")
        c._element.get_or_add_tcPr().append(sh)
    for row in s.get("rows", []):
        cs = t.add_row().cells
        for c, v in zip(cs, (row.get("q", ""), row.get("a", ""))):
            c.text = ""
            for i, line in enumerate(str(v).split("\n")):
                run(c.paragraphs[0] if i == 0 else c.add_paragraph(), line)
    for r in t.rows:
        r.cells[0].width, r.cells[1].width = Cm(4.5), Cm(12.5)
    if s.get("todo"):
        run(doc.add_paragraph(), "2. 남은 확인 사항", bold=True, size=12)
        for x in s["todo"]:
            run(doc.add_paragraph(style="List Bullet"), x)
    name = re.sub(r'[\\/:*?"<>|]', "_", s["room"]).replace(" ", "")
    path = os.path.join(DOWNLOADS, f"{name}_메신저논의정리_{s['day'][2:].replace('-', '')}.docx")
    doc.save(path)
    return path


def append_memory(room, s):
    """방에 Q&A 기록 파일이 있으면 그날 논의 표를 이어 붙인다 (다음 답변 때 Claude 가 참고)"""
    f = room_conf(room).get("qa_file")
    if not f:
        return ""
    p = f if os.path.isabs(f) else os.path.join(MEMORY, f)
    if not os.path.isfile(p):
        return ""
    mark = f"## {s['day']} 논의 (메신저 '{room}', 업무봇 정리)"
    body = open(p, encoding="utf-8").read()
    rows = "\n".join(f"| {r.get('q', '')} | {str(r.get('a', '')).replace(chr(10), ' / ')} |" for r in s.get("rows", []))
    block = f"{mark}\n| 질문 | 답한 내용 |\n|---|---|\n{rows}\n" + (f"\n남은 것: {' / '.join(s.get('todo') or [])}\n" if s.get("todo") else "")
    if mark in body:  # 같은 날 다시 정리하면 그 부분만 바꿈
        body = re.sub(re.escape(mark) + r".*?(?=\n## |\n\*\*How to apply|\Z)", block.rstrip() + "\n", body, flags=re.S)
    elif "**How to apply:**" in body:
        body = body.replace("**How to apply:**", block + "\n**How to apply:**", 1)
    else:
        body = body.rstrip() + "\n\n" + block
    open(p, "w", encoding="utf-8").write(body)
    return p
