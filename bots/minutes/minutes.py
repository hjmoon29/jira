#!/usr/bin/env python3
"""회의록 작성 봇: 회의 음성 → (PC 안에서) 글자로 바꾸기 → Claude가 회의록 정리 → 미리보기·수정 요청 → 위키 게시.

  start    올린 음성(또는 녹취 .txt)으로 작업을 만들고 백그라운드 작업(worker.py)을 띄운다 → 바로 목록으로 돌아감
  worker   음성 인식(faster-whisper, 오프라인) → 회의록 초안(v1). 진행률은 job.json 에 남겨 화면이 읽는다
  revise   수정 요청을 반영한 새 버전
  publish  상위 위키 페이지의 하위 문서로 게시 (같은 제목이 있으면 새 버전으로 갱신)

음성은 PC 밖으로 나가지 않는다. Claude 에는 글자로 바꾼 녹취록만 넘긴다.
저장: runs/minutes/<작업id>/ job.json · transcript.txt · v1.xml, v2.xml …
"""
import datetime, json, os, re, shutil, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "spec-doc"))
import spec_doc as sd  # noqa: E402  위키 호출, Claude 실행, storage 미리보기

BotError = sd.BotError
DIR = os.path.join(sd.RUNS, "minutes")
UPLOADS = os.path.join(sd.RUNS, "uploads")
CONFIG = os.path.join(HERE, "config.json")
LOCK = os.path.join(DIR, "stt.lock")
AUDIO_EXT = {".m4a", ".mp3", ".wav", ".webm", ".mp4", ".aac", ".ogg", ".flac", ".wma", ".amr", ".3gp", ".mov", ".mkv"}
TEXT_EXT = {".txt", ".vtt", ".srt"}
STATUS_LABEL = {"queued": "대기 중", "transcribing": "음성 인식 중", "drafting": "회의록 작성 중", "ready": "초안 완료",
                "published": "위키 게시됨", "error": "오류"}


def cfg():
    c = {"parent": "", "stt_model": "large-v3-turbo", "threads": 4, "claude_model": "", "glossary": ""}
    try:
        c.update(json.load(open(CONFIG, encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return c


def save_cfg(c):
    json.dump(c, open(CONFIG, "w", encoding="utf-8"), ensure_ascii=False, indent=2)


def jdir(jid):
    if not re.fullmatch(r"m\d{8}-\d{6}", jid or ""):
        raise BotError("작업을 찾을 수 없습니다")
    d = os.path.join(DIR, jid)
    if not os.path.isfile(os.path.join(d, "job.json")):
        raise BotError("작업을 찾을 수 없습니다")
    return d


def load(jid):
    with open(os.path.join(jdir(jid), "job.json"), encoding="utf-8") as f:  # 바로 닫아야 Windows 에서 삭제가 막히지 않음
        return json.load(f)


def save(job):
    d = os.path.join(DIR, job["id"])
    tmp = os.path.join(d, "job.json.tmp")
    json.dump(job, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(d, "job.json"))


def fmt_ts(sec):
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 else f"{sec // 60:02d}:{sec % 60:02d}"


# ---------- 시작 ----------
def start(q):
    src = (q.get("audio") or "").strip()
    if not src or not os.path.isfile(src):
        raise BotError("회의 음성 파일을 첨부하세요")
    src = os.path.abspath(src)
    if os.path.commonpath([src, os.path.abspath(UPLOADS)]) != os.path.abspath(UPLOADS):
        raise BotError("첨부 파일 경로가 올바르지 않습니다")
    ext = os.path.splitext(src)[1].lower()
    if ext not in AUDIO_EXT | TEXT_EXT:
        raise BotError(f"지원하지 않는 파일 형식입니다: {ext} (음성: m4a·mp3·wav·mp4 등 / 녹취록: txt·vtt·srt)")
    jid = "m" + time.strftime("%Y%m%d-%H%M%S")
    d = os.path.join(DIR, jid)
    os.makedirs(d)
    dst = os.path.join(d, "source" + ext)
    shutil.move(src, dst)
    job = {"id": jid, "created": time.strftime("%Y-%m-%d %H:%M"), "status": "queued", "progress": 0,
           "file": q.get("audio_name") or os.path.basename(src).split("_", 1)[-1], "source": os.path.basename(dst),
           "kind": "text" if ext in TEXT_EXT else "audio",
           "title": (q.get("title") or "").strip(), "date": (q.get("date") or "").strip() or time.strftime("%Y-%m-%d"),
           "place": (q.get("place") or "").strip(), "attendees": (q.get("attendees") or "").strip(),
           "notes": (q.get("notes") or "").strip(), "parent": (q.get("parent") or "").strip() or cfg().get("parent", ""),
           "transcript_in_wiki": q.get("transcript_in_wiki") in (True, "true"), "versions": [], "log": []}
    save(job)
    spawn(jid)
    return job


def spawn(jid):
    """화면 요청과 상관없이 끝까지 돌도록 따로 띄운다 (창 없음, 낮은 우선순위라 PC가 덜 느려짐)"""
    exe = sys.executable
    kw = {}
    if sys.platform == "win32":
        pyw = os.path.join(os.path.dirname(exe), "pythonw.exe")
        exe = pyw if os.path.isfile(pyw) else exe
        kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000 | 0x00004000  # DETACHED · NEW_GROUP · NO_WINDOW · BELOW_NORMAL
    else:
        kw["start_new_session"] = True
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", HF_HUB_DISABLE_SYMLINKS_WARNING="1")
    log = open(os.path.join(DIR, jid, "worker.log"), "a", encoding="utf-8")
    subprocess.Popen([exe, "-X", "utf8", os.path.join(HERE, "worker.py"), jid], cwd=HERE, env=env,
                     stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **kw)


# ---------- 음성 인식 ----------
def transcribe(job, set_progress):
    d = os.path.join(DIR, job["id"])
    src = os.path.join(d, job["source"])
    if job["kind"] == "text":
        raw = open(src, encoding="utf-8", errors="replace").read()
        if src.endswith((".vtt", ".srt")):  # 자막 형식: 번호·시각 줄 정리
            raw = re.sub(r"^WEBVTT.*$|^\d+\s*$", "", raw, flags=re.M)
            raw = re.sub(r"^(\d{1,2}:)?(\d{2}:\d{2})[.,]\d{3} --> .*$", r"[\2]", raw, flags=re.M)
        return re.sub(r"\n{3,}", "\n\n", raw).strip(), None
    from faster_whisper import WhisperModel
    c = cfg()
    set_progress(0, "음성 인식 모델 불러오는 중… (처음 한 번은 내려받기 때문에 오래 걸립니다)")
    model = WhisperModel(c["stt_model"], device="cpu", compute_type="int8", cpu_threads=int(c.get("threads") or 4))
    attendees = re.sub(r"\s+", " ", job.get("attendees", ""))
    hint = "코웨이 IoT기획팀 회의. IoCare+, 정수기, 비데, 매트리스, Jira, 위키, Figma, 기능정의서." + (f" 참석자: {attendees}." if attendees else "")
    segs, info = model.transcribe(src, language="ko", vad_filter=True, beam_size=5, initial_prompt=hint + " " + c.get("glossary", ""),
                                  condition_on_previous_text=False)
    dur = info.duration or 1
    lines, last = [], 0
    t0 = time.time()
    for s in segs:
        txt = s.text.strip()
        if txt:
            lines.append(f"[{fmt_ts(s.start)}] {txt}")
        if time.time() - last > 5:
            last = time.time()
            p = min(99, s.end / dur * 100)
            el = time.time() - t0
            eta = el / max(p, 1) * (100 - p)
            set_progress(p, f"음성 인식 중 {fmt_ts(s.end)} / {fmt_ts(dur)} · 남은 시간 약 {max(1, round(eta / 60))}분")
    return "\n".join(lines), round(dur)


# ---------- Claude 회의록 ----------
FORMAT = """위키(Confluence storage XML) 회의록 형식 — 아래 순서와 태그를 지킵니다.
<ac:structured-macro ac:name="info"><ac:rich-text-body><p><strong>일시</strong> … · <strong>장소</strong> … · <strong>참석자</strong> …님, …님</p>
<p><strong>작성</strong> {작성자} (IoT업무봇 회의록 — 음성 자동 인식 후 정리, 작성자 검토)</p></ac:rich-text-body></ac:structured-macro>
<h2>1. 회의 목적</h2> 한두 문장
<h2>2. 논의 내용</h2> 안건마다 <h3>2-1. 안건명</h3> + <ul><li>요점</li></ul> (누가 어떤 의견을 냈는지 '○○님:' 으로)
<h2>3. 결정 사항</h2> <table><tbody><tr><th>No.</th><th>결정 내용</th><th>비고</th></tr> … </tbody></table>
<h2>4. 액션 아이템</h2> <table><tbody><tr><th>No.</th><th>할 일</th><th>담당</th><th>기한</th><th>상태</th></tr> … 상태 칸은
  <ac:structured-macro ac:name="status"><ac:parameter ac:name="colour">Grey</ac:parameter><ac:parameter ac:name="title">진행 전</ac:parameter></ac:structured-macro></table>
<h2>5. 미결 · 추가 확인 사항</h2> <ul> (없으면 '없음')
<h2>6. 다음 회의</h2> 언급된 경우만 (일시·안건). 없으면 이 장을 뺍니다.
불확실한 값은 <ac:structured-macro ac:name="status"><ac:parameter ac:name="colour">Yellow</ac:parameter><ac:parameter ac:name="title">확인 필요</ac:parameter></ac:structured-macro> 를 붙입니다."""


def build_prompt(job, transcript, author, prev_xml=None, feedback=None):
    p = [f"당신은 코웨이 IoT기획팀 {author}님의 회의록 작성을 돕습니다. 아래 녹취록(음성 자동 인식 결과)으로 위키에 올릴 회의록을 작성합니다.",
         "규칙:",
         "- 녹취록에 없는 내용은 지어내지 않습니다. 모르는 값(담당·기한·장소 등)은 '확인 필요' 상태 표시.",
         "- 자동 인식이라 오타·잘못 들린 단어가 있습니다. 문맥과 참석자 이름·용어로 바로잡되, 확신이 없으면 원래 표현 옆에 '확인 필요'.",
         "- 화자 구분이 없는 녹취록입니다. 발언자는 문맥(호칭, '○○님이 해 주세요' 등)으로 추정하고, 추정이 어려우면 이름을 쓰지 않습니다.",
         "- 사람 이름에는 '님'을 붙이고 존댓말 명사형(…함, …하기로 함)으로 간결하게 씁니다. 잡담·인사는 뺍니다.",
         "- 기한은 회의 날짜 기준 실제 날짜(MM/DD(요일))로 바꿉니다. 예: '다음 주 금요일' → 11/14(금).",
         "- 액션 아이템은 '누가 무엇을 언제까지'가 분명한 것만, 결정 사항은 합의된 것만 씁니다.",
         FORMAT.replace("{작성자}", author),
         "출력: 첫 줄에 <<<TITLE 회의 제목 TITLE>>> (회의명이 주어졌으면 그대로), 이어서 <<<XML ... XML>>> 사이에 본문 storage XML 만. 다른 설명 금지.",
         "\n## 회의 정보",
         f"- 회의명: {job.get('title') or '(없음 — 내용으로 짧게 정해 주세요)'}",
         f"- 날짜: {job['date']} ({'월화수목금토일'[datetime.date.fromisoformat(job['date']).weekday()]})" if re.fullmatch(r"\d{4}-\d{2}-\d{2}", job["date"]) else f"- 날짜: {job['date']}",
         f"- 장소: {job.get('place') or '(확인 필요)'}",
         f"- 참석자: {job.get('attendees') or '(녹취록에서 추정)'}",
         f"- 작성자 메모·안건: {job.get('notes') or '(없음)'}"]
    if cfg().get("glossary"):
        p.append(f"- 용어: {cfg()['glossary']}")
    if prev_xml:
        p += ["\n## 지금 초안 (이 초안을 고칩니다. 수정 요청 외의 부분은 그대로 둡니다)", prev_xml, "\n## 수정 요청", feedback or ""]
    p += ["\n## 녹취록", transcript]
    return "\n".join(p)


def parse(text, fallback_title):
    m = re.search(r"<<<XML\s*(.*?)\s*XML>>>", text or "", re.S)
    body = re.sub(r"^```(?:xml|html)?\s*|\s*```$", "", (m.group(1) if m else text or "").strip())
    t = re.search(r"<<<TITLE\s*(.*?)\s*TITLE>>>", text or "", re.S)
    title = (t.group(1).strip() if t else "") or fallback_title
    err = None
    try:
        sd.check_xml(body)
    except Exception as e:  # noqa: BLE001
        err = f"XML 형식 오류: {e}"
    return title, body, err


def author_name():
    try:
        me = sd.wiki("GET", "/user/current")
        return re.sub(r"\[.*$", "", me.get("displayName", "")).strip() or "작성자"
    except Exception:  # noqa: BLE001
        return "작성자"


def page_title(job, title):
    d = job["date"].replace("-", "")[2:] if re.fullmatch(r"\d{4}-\d{2}-\d{2}", job["date"]) else time.strftime("%y%m%d")
    title = re.sub(r"^\[회의록\]\s*(\d{6}\s*)?", "", title).strip()
    return f"[회의록] {d} {title}"


def write_version(job, prompt, feedback=None):
    d = os.path.join(DIR, job["id"])
    v = len(job["versions"]) + 1
    open(os.path.join(d, f"v{v}.prompt.txt"), "w", encoding="utf-8").write(prompt)
    t0 = time.time()
    r = sd.run_claude(prompt, cfg().get("claude_model") or None, f"IoT업무봇: 회의록 ({job.get('title') or job['file']})")
    title, body, err = parse(r.get("result"), job.get("title") or os.path.splitext(job["file"])[0])
    open(os.path.join(d, f"v{v}.xml"), "w", encoding="utf-8").write(body)
    job["versions"].append({"v": v, "at": time.strftime("%Y-%m-%d %H:%M"), "feedback": feedback or "", "sec": round(time.time() - t0),
                            "cost": r.get("total_cost_usd"), "error": err})
    job["page_title"] = page_title(job, title)
    return job


def draft(job):
    transcript = open(os.path.join(DIR, job["id"], "transcript.txt"), encoding="utf-8").read()
    job["author"] = job.get("author") or author_name()
    return write_version(job, build_prompt(job, transcript, job["author"]))


def revise(jid, feedback):
    if not (feedback or "").strip():
        raise BotError("고칠 점을 적어 주세요")
    job = load(jid)
    if not job["versions"]:
        raise BotError("아직 초안이 없습니다")
    d = jdir(jid)
    prev = open(os.path.join(d, f"v{len(job['versions'])}.xml"), encoding="utf-8").read()
    transcript = open(os.path.join(d, "transcript.txt"), encoding="utf-8").read()
    sys.path.insert(0, os.path.dirname(HERE))  # bots/ (hub_progress)
    from hub_progress import progress, waiting
    progress(5, "회의록 수정 준비")
    prompt = build_prompt(job, transcript, job.get("author") or author_name(), prev, feedback.strip())
    est = sum(v.get("sec") or 0 for v in job["versions"]) / max(len(job["versions"]), 1) or 150
    waiting(8, 97, f"Claude가 회의록 v{len(job['versions']) + 1} 수정 중", lambda: write_version(job, prompt, feedback.strip()), est)
    save(job)
    return job


# ---------- 보기 · 게시 ----------
def body_for_wiki(job, xml):
    if not job.get("transcript_in_wiki"):
        return xml
    from html import escape
    tr = open(os.path.join(DIR, job["id"], "transcript.txt"), encoding="utf-8").read()
    paras = "".join(f"<p>{escape(x)}</p>" for x in tr.splitlines() if x.strip())
    return (xml + '<ac:structured-macro ac:name="expand"><ac:parameter ac:name="title">녹취록 원문 (음성 자동 인식 — 오타가 있을 수 있음)</ac:parameter>'
            f"<ac:rich-text-body>{paras}</ac:rich-text-body></ac:structured-macro>")


def view(jid, v=None):
    job = load(jid)
    out = {"job": job, "html": "", "transcript": ""}
    d = jdir(jid)
    tp = os.path.join(d, "transcript.txt")
    if os.path.isfile(tp):
        out["transcript"] = open(tp, encoding="utf-8").read()
    if job["versions"]:
        v = int(v or len(job["versions"]))
        xml = open(os.path.join(d, f"v{v}.xml"), encoding="utf-8").read()
        out["v"] = v
        try:
            out["html"] = sd.preview_html(body_for_wiki(job, xml))
        except Exception as e:  # noqa: BLE001
            out["html"] = f"<pre>{e}</pre>"
    return out


def publish(jid, parent=None, title=None):
    job = load(jid)
    if not job["versions"]:
        raise BotError("아직 초안이 없습니다")
    last = job["versions"][-1]
    if last.get("error"):
        raise BotError(f"마지막 초안에 형식 오류가 있어 게시할 수 없습니다 — 수정 요청으로 다시 만들어 주세요 ({last['error']})")
    parent = (parent or job.get("parent") or cfg().get("parent") or "").strip()
    if not parent:
        raise BotError("올릴 위치(상위 위키 페이지 주소)를 입력하세요")
    pp = sd.wiki_page(sd.page_id(parent))
    title = (title or "").strip() or job["page_title"]
    xml = body_for_wiki(job, open(os.path.join(jdir(jid), f"v{last['v']}.xml"), encoding="utf-8").read())
    sd.check_xml(xml)
    sp = pp["space"]["key"]
    same = sd.wiki("GET", "/content", params={"spaceKey": sp, "title": title, "expand": "version"}).get("results", [])
    if same:
        cur = same[0]
        r = sd.wiki("PUT", f"/content/{cur['id']}", {"id": cur["id"], "type": "page", "title": title,
                    "version": {"number": cur["version"]["number"] + 1, "message": "IoT업무봇 회의록 갱신"},
                    "body": {"storage": {"value": xml, "representation": "storage"}}})
        how = f"기존 페이지 v{cur['version']['number']} → v{r['version']['number']} 갱신"
    else:
        r = sd.wiki("POST", "/content", {"type": "page", "title": title, "space": {"key": sp}, "ancestors": [{"id": pp["id"]}],
                    "body": {"storage": {"value": xml, "representation": "storage"}}})
        how = "새 하위 문서 생성"
    job.update(status="published", parent=parent, page_title=title,
               published={"id": r["id"], "url": f"{sd.WIKI}/pages/viewpage.action?pageId={r['id']}", "v": last["v"],
                          "at": time.strftime("%Y-%m-%d %H:%M"), "how": how, "parent_title": pp["title"]})
    save(job)
    c = cfg()
    c["parent"] = parent  # 다음 회의록 기본 위치
    save_cfg(c)
    return job


def jobs():
    out = []
    gone = deleted_ids()
    for n in sorted(os.listdir(DIR) if os.path.isdir(DIR) else [], reverse=True):
        if n in gone:  # 지운 작업이 다른 PC·Drive 동기화로 되살아난 것 — 목록에서 빼고 다시 지움
            _rmtree(os.path.join(DIR, n), tries=1)
            continue
        try:
            j = load(n)
        except (BotError, OSError, ValueError):
            continue
        j.pop("log", None)
        j["status_label"] = STATUS_LABEL.get(j["status"], j["status"])
        out.append(j)
    return out


# 지운 작업 기록: Drive 동기화로 두 PC 가 공유(id 목록 합치기 규칙)하므로, 한 PC 에서 지우면 다른 PC·Drive 에서도 숨기고 지운다
TOMB = os.path.join(DIR, "deleted.json")


def deleted_ids():
    try:
        with open(TOMB, encoding="utf-8") as f:
            return {x.get("id") for x in json.load(f) if isinstance(x, dict)}
    except (OSError, ValueError, TypeError):
        return set()


def _rmtree(d, tries=10):
    """Windows 에서 목록 새로고침 등이 job.json 을 잠깐 열고 있으면 지우기가 실패하므로 몇 번 다시 시도"""
    for i in range(tries):
        try:
            shutil.rmtree(d)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            time.sleep(0.3 * (i + 1))
    return not os.path.exists(d)


def delete(jid):
    job = load(jid)
    if job["status"] in ("queued", "transcribing", "drafting"):
        raise BotError("진행 중인 작업은 끝난 뒤 삭제할 수 있습니다")
    try:
        with open(TOMB, encoding="utf-8") as f:
            tomb = [x for x in json.load(f) if isinstance(x, dict) and x.get("id")]
    except (OSError, ValueError, TypeError):
        tomb = []
    if jid not in {x["id"] for x in tomb}:
        tomb.append({"id": jid, "title": job.get("title") or job.get("file") or "", "deleted": time.strftime("%Y-%m-%d %H:%M")})
        tmp = TOMB + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(tomb[-2000:], f, ensure_ascii=False, indent=1)
        os.replace(tmp, TOMB)
    if not _rmtree(jdir(jid)):
        raise BotError("파일이 사용 중이라 일부를 지우지 못했습니다. 목록에서는 숨겼고, 다음에 목록을 열 때 다시 지웁니다")


# ---------- 클로바노트 대본 자동 감지 ----------
# 다운로드 폴더(설정 watch_dirs 로 추가 가능)에 새로 생긴 클로바노트 대본 txt 를 찾아 회의록 작업을 자동으로 시작한다.
# - 처음 켠 시각 이후에 생긴 파일만 (예전 파일은 건드리지 않음), 같은 파일은 한 번만
# - '화자 + 시각' 줄이 3개 이상인 클로바노트 형식만 — 업무메모(업무내용 txt) 등 다른 txt 는 열어 보기만 하고 무시
# - 원본은 그대로 두고 사본으로 작업. 위키 게시는 사람이 미리보기 보고 직접
WATCH_STATE = os.path.join(DIR, "clova_watch.json")
CLOVA_LINE = re.compile(r"^\s*(\S[^\n]{0,30}?)\s+(\d{1,2}:)?\d{1,2}:\d{2}\s*$", re.M)
SKIP_NAME = re.compile(r"업무내용|비번|password|계정", re.I)


def watch_dirs():
    c = cfg()
    ds = [os.path.join(os.path.expanduser("~"), "Downloads")] + [os.path.expanduser(x) for x in (c.get("watch_dirs") or [])]
    return [d for d in dict.fromkeys(ds) if os.path.isdir(d)]


def is_clova(text):
    """클로바노트 대본: '참석자 1 00:12' 처럼 화자 뒤에 시각만 있는 줄이 3개 이상"""
    hits = [m for m in CLOVA_LINE.finditer(text[:200000]) if not re.fullmatch(r"[\d:.\s]+", m.group(1))]
    return len(hits) >= 3


def clova_meta(text, name):
    """제목(첫 줄 또는 파일 이름)·날짜(머리말 'YYYY.MM.DD')"""
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    title = re.sub(r"\.(m4a|mp3|wav|txt)$", "", lines[0] if lines else "", flags=re.I) if lines and not CLOVA_LINE.match(lines[0]) else ""
    title = title or os.path.splitext(name)[0]
    m = re.search(r"(20\d\d)[.\-/ ]\s?(\d{1,2})[.\-/ ]\s?(\d{1,2})", "\n".join(lines[:4]))
    date = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else time.strftime("%Y-%m-%d")
    return title[:80], date


def notify(title, text):
    try:
        if sys.platform == "win32":
            import html
            esc = lambda s: html.escape(s).replace("'", "''")
            ps1 = ("[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
                   "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
                   f"$x = New-Object Windows.Data.Xml.Dom.XmlDocument; $x.LoadXml('<toast><visual><binding template=\"ToastGeneric\"><text>{esc(title)}</text><text>{esc(text)}</text></binding></visual></toast>');"
                   "$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
                   "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($x))")
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps1],
                           creationflags=0x08000000, timeout=60)
        elif sys.platform == "darwin":
            q = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.run(["osascript", "-e", f'display notification "{q(text)}" with title "{q(title)}"'], timeout=30)
    except Exception:  # noqa: BLE001  알림 실패는 무시
        pass


def watch_clova(log=print):
    c = cfg()
    if c.get("clova_watch") is False:
        return []
    os.makedirs(DIR, exist_ok=True)
    try:
        st = json.load(open(WATCH_STATE, encoding="utf-8"))
    except (OSError, ValueError):
        st = {}
    import platform
    host = platform.node() or "pc"
    me = st.setdefault(host, {"since": time.time(), "seen": {}})  # PC 마다 따로 (runs/ 가 Drive 로 두 PC 에 공유됨)
    started, now = [], time.time()
    for d in watch_dirs():
        for name in os.listdir(d):
            p = os.path.join(d, name)
            if not name.lower().endswith(".txt") or SKIP_NAME.search(name) or not os.path.isfile(p):
                continue
            try:
                s = os.stat(p)
            except OSError:
                continue
            key = f"{p}|{s.st_size}|{int(s.st_mtime)}"
            if s.st_mtime < me["since"] or key in me["seen"] or now - s.st_mtime < 10 or s.st_size > 5_000_000:
                continue  # 감지 켜기 전 파일 · 이미 본 파일 · 아직 내려받는 중 · 너무 큰 파일
            me["seen"][key] = "skip"
            try:
                raw = open(p, "rb").read()
                text = next((raw.decode(e) for e in ("utf-8-sig", "cp949", "utf-16") if _dec_ok(raw, e)), "")
            except OSError:
                continue
            if not is_clova(text):
                continue
            os.makedirs(UPLOADS, exist_ok=True)
            tmp = os.path.join(UPLOADS, f"clova_{int(now)}_{len(started)}.txt")
            open(tmp, "w", encoding="utf-8").write(text)
            title, date = clova_meta(text, name)
            job = start({"audio": tmp, "audio_name": name, "title": title, "date": date,
                         "notes": "클로바노트 대본(화자 구분 포함)에서 자동 시작"})
            job["auto_from"] = p
            save(job)
            me["seen"][key] = job["id"]
            started.append(job)
            log(f"클로바노트 대본 감지 → 회의록 작업 {job['id']} ({name})")
            notify("IoT업무봇 · 회의록 작성 시작", f"클로바노트 대본 '{name}'으로 회의록을 만들고 있어요. 끝나면 회의록 작성 화면에서 확인하세요.")
    if len(me["seen"]) > 2000:
        me["seen"] = dict(list(me["seen"].items())[-1000:])
    json.dump(st, open(WATCH_STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return started


def _dec_ok(raw, enc):
    try:
        raw.decode(enc)
        return True
    except UnicodeDecodeError:
        return False


# ---------- 완료 알림 (메일 · 네이버웍스) ----------
# 메일: 내 할 일·문서이력과 같은 Gmail 연결(~/.config/claude-daily/gmail.json, 받는 사람 = 그 'to'). 회의록 미리보기 본문을 함께 넣는다
# 네이버웍스: ~/.claude/naverworks-config.json 자격증명이 채워지면(봇 승인 후) 자동으로 메신저 알림도 같이 보낸다
GMAIL_CONF = os.path.join(os.path.expanduser("~"), ".config", "claude-daily", "gmail.json")
NW_DIR = os.path.join(os.path.expanduser("~"), "scripts")


def _gmail_send(subject, html_body):
    import base64, urllib.parse, urllib.request
    from email.mime.text import MIMEText
    c = json.load(open(GMAIL_CONF, encoding="utf-8"))
    body = urllib.parse.urlencode({"client_id": c["client_id"], "client_secret": c["client_secret"],
                                   "refresh_token": c["refresh_token"], "grant_type": "refresh_token"}).encode()
    tok = json.load(urllib.request.urlopen(urllib.request.Request("https://oauth2.googleapis.com/token", body), timeout=30))["access_token"]
    msg = MIMEText(html_body, "html", "utf-8")
    msg["To"] = cfg().get("notify_to") or c["to"]
    msg["Subject"] = subject
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    req = urllib.request.Request("https://gmail.googleapis.com/gmail/v1/users/me/messages/send", json.dumps({"raw": raw}).encode(),
                                 {"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=30)


def _naverworks_send(text):
    """봇 자격증명이 채워졌을 때만 보냄 (승인 전에는 조용히 건너뜀)"""
    if not os.path.isfile(os.path.join(NW_DIR, "naverworks_notify.py")):
        return False
    sys.path.insert(0, NW_DIR)
    try:
        import naverworks_notify as nw
        nw.send_text(text)
        return True
    except Exception:  # noqa: BLE001  설정 미완료(YOUR_… 값)·네트워크 오류
        return False
    finally:
        sys.path.remove(NW_DIR)


def notify_done(job):
    if cfg().get("notify") is False:
        return
    ok = job.get("status") == "ready"
    v = job["versions"][-1] if job.get("versions") else {}
    title = job.get("page_title") or job.get("title") or job.get("file", "")
    src = "클로바노트 대본" if job.get("auto_from") else ("업무봇 녹음" if str(job.get("file", "")).startswith("회의녹음_") else "첨부 파일")
    hub = "http://127.0.0.1:8765/"
    head = (f"회의록 초안이 완성됐어요: {title}" if ok else f"회의록 작성 중 오류: {title}")
    tail = "업무봇 › 회의록 작성에서 열어 확인·수정 요청 후 [위키에 게시]를 눌러 주세요." if ok else f"오류: {job.get('message', '')[:300]}"
    preview = ""
    if ok and v.get("v"):
        try:
            xml = open(os.path.join(DIR, job["id"], f"v{v['v']}.xml"), encoding="utf-8").read()
            preview = sd.preview_html(body_for_wiki(job, xml))
        except Exception:  # noqa: BLE001
            preview = ""
    html_body = (f"<div style='font-family:Pretendard,Malgun Gothic,sans-serif;font-size:14px'>"
                 f"<p style='font-size:16px;font-weight:700;margin:0 0 6px'>{'✅' if ok else '⚠️'} {head}</p>"
                 f"<p style='color:#555;margin:0 0 4px'>회의 날짜 {job.get('date', '')} · 출처 {src} ({job.get('file', '')}) · 작업 {job['id']}</p>"
                 f"<p style='margin:0 0 12px'>{tail} <a href='{hub}'>업무봇 열기</a> (이 메일을 받은 PC에서만 열림)</p>"
                 + (f"<hr><div>{preview}</div>" if preview else "") + "</div>")
    try:
        _gmail_send(f"[IoT업무봇] {'회의록 완성' if ok else '회의록 오류'} — {title}", html_body)
        job.setdefault("log", []).append(f"{time.strftime('%H:%M')} 완료 메일 보냄")
    except Exception as e:  # noqa: BLE001
        job.setdefault("log", []).append(f"{time.strftime('%H:%M')} 완료 메일 실패: {str(e)[:120]}")
    msg = f"[IoT업무봇] {head}\n회의 날짜 {job.get('date', '')} · {src}\n{tail}\n(회의록 전체는 메일로도 보냈어요)" if ok else f"[IoT업무봇] {head}\n{tail}"
    if _naverworks_send(msg):  # 공식 봇 승인되면 그쪽으로
        job["log"].append(f"{time.strftime('%H:%M')} 네이버웍스(봇) 알림 보냄")
    elif cfg().get("messenger_self", True):  # 승인 전: 업무봇 메신저 브라우저로 '나와의 대화'에 직접 씀
        try:
            sys.path.insert(0, os.path.join(HERE, ".."))
            import works_send
            sent, why = works_send.send_self(msg)
            job["log"].append(f"{time.strftime('%H:%M')} 메신저(나와의 대화) " + ("알림 보냄" if sent else f"실패: {why[:100]}"))
        except Exception as e:  # noqa: BLE001
            job["log"].append(f"{time.strftime('%H:%M')} 메신저 알림 실패: {str(e)[:100]}")
    notify("IoT업무봇 · " + ("회의록 완성" if ok else "회의록 오류"), head)
    save(job)
