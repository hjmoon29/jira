#!/usr/bin/env python3
"""메일·메신저에서 단계별 일정(기한·예정일)을 찾아 제품별 진행상황 칸 날짜를 채운다.

- Jira 기한보다 최근 메일·메신저에서 말한 날짜를 우선한다 (사용자 요청 2026-12-09).
- 자료: 최근 DAYS일 Gmail(프로젝트 키워드 검색, 본문 포함) + 메신저 보관본(이 PC 안, 제품 키워드가 든 대화와 앞뒤 몇 줄).
- Claude(sonnet)가 '이 제품의 이 단계' 일정이 자료에 분명히 적힌 것만 골라 날짜로 돌려준다 (기간 표현은 그 기간의 끝 날짜).
- 칸 반영 규칙
    완료·해당없음·보류 칸은 건드리지 않음
    날짜가 없거나 Jira·메일/메신저(자동)로 채운 칸 → 새 날짜로 갱신
    그 밖의 칸(직접 입력·문서에서 정리)은 그 칸을 마지막으로 고친 날보다 나중에 나온 언급일 때만 갱신 (메모에 이전 날짜 남김)
- 같은 자료로 다시 돌리면 Claude를 부르지 않는다 (state: runs/product-status/chat_dates_state.json).
메신저 내용은 업무 일정 근거 한 줄만 메모에 남기고, 사적인 대화는 쓰지 않는다.
"""
import datetime, hashlib, json, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
BOTS = os.path.dirname(HERE)
for sub in ("projects", "spec-doc"):
    p = os.path.join(BOTS, sub)
    if p not in sys.path:
        sys.path.insert(0, p)
MSG_DIR = os.path.join(os.path.expanduser("~"), "scripts", "calendar_wallpaper")

DAYS = 30
CHAT_SRC = ("메일(자동)", "메신저(자동)")
SKIP_STATUS = ("완료", "해당없음", "보류")
MODEL = "sonnet"
MAX_MSG_LINES = 160
MAX_MAILS = 25


def _norm(s):
    return re.sub(r"[\s_\-·\[\]()]+", "", (s or "").lower())


def _project_for(p, projects):
    n = _norm(p.get("name"))
    for x in projects:
        if _norm(x.get("name")) == n:
            return x
    return None


REGION = {"말련향": ["말련", "말레이시아"], "태국향": ["태국"], "대만향": ["대만"], "미국향": ["미국", "북미"], "중국향": ["중국"]}


def _matchers(p, proj):
    """(키워드 목록, 지역어 목록) — 키워드 하나 + (지역어가 있으면 그중 하나)가 같이 나오면 그 제품 이야기로 본다."""
    name = p.get("name") or ""
    m = re.match(r"^\s*\[?([가-힣]+향)\]?\s*(.*)$", name)
    region = REGION.get(m.group(1), [m.group(1)[:-1]]) if m and m.group(1).endswith("향") else []
    core = m.group(2) if region else name
    kws = set(_norm(k) for k in (proj or {}).get("keywords") or [])
    kws.add(_norm(core))
    w = core.split()
    if len(w) >= 2 and len(_norm(" ".join(w[:-1]))) >= 4:  # '좌욕스파 비데' → '좌욕스파' ('아이콘'처럼 짧은 낱말은 흔해서 제외)
        kws.add(_norm(" ".join(w[:-1])))
    bare = [x for x in w if x not in ("비데", "정수기", "청정기", "매트리스")]  # '더매너 비데 플러스' → '더매너플러스'
    if bare and len(_norm("".join(bare))) >= 4:
        kws.add(_norm("".join(bare)))
    for mdl in re.findall(r"[A-Z]{2,}-?\d+[A-Z0-9_-]*", p.get("models") or ""):
        kws.add(_norm(mdl))
    kws = {k for k in kws if len(k) >= 3}
    reg = [_norm(r) for r in region]
    # 지역어가 붙은 제품은 키워드 자체에 지역어가 들어 있으면 그 키워드만으로도 인정
    return kws, reg


def _hit(text, kws, reg):
    t = _norm(text)
    for k in kws:
        if k in t and (not reg or any(r in k for r in reg) or any(r in t for r in reg)):
            return True
    return False


def messenger_lines(p, proj, since):
    try:
        if MSG_DIR not in sys.path:
            sys.path.insert(0, MSG_DIR)
        import messenger_archive as ma
        msgs = ma.load(since)
    except Exception:
        return []
    kws, reg = _matchers(p, proj)
    by_room = {}
    for m in msgs:
        by_room.setdefault((m.get("room") or "", m.get("day") or ""), []).append(m)
    out, seen = [], set()
    for (room, day), ms in by_room.items():
        whole = _hit(room, kws, reg)  # 제품 전용 대화방이면 그날 대화 전부
        idx = set(range(len(ms))) if whole else set()
        for i, m in enumerate(ms):
            if not whole and _hit(m.get("text") or "", kws, reg):
                idx.update(range(max(0, i - 3), min(len(ms), i + 4)))  # 앞뒤 대화까지 (날짜가 다음 줄에 오는 경우)
        for i in sorted(idx):
            m = ms[i]
            txt = re.sub(r"\s+", " ", m.get("text") or "").strip()
            if not txt:
                continue
            k = (room, day, m.get("tm"), txt[:80])
            if k in seen:
                continue
            seen.add(k)
            who = re.sub(r"\s*님?\[.*$", "", m.get("who") or "")
            out.append((day, f"[msg] {day} {m.get('tm') or ''} · {room} · {who}: {txt[:400]}"))
    out.sort()
    return [x[1] for x in out][-MAX_MSG_LINES:]


def mail_items(proj, since, log):
    if not proj:
        return []
    try:
        import projects as pj
        ms = pj.fetch_mails(proj, since, lambda s: None)
    except Exception as e:
        log(f"  메일 확인 실패 — {e}")
        return []
    ms.sort(key=lambda m: m["when"], reverse=True)
    return ms[:MAX_MAILS]


def build_prompt(p, stages, cells, mails, lines):
    today = datetime.date.today()
    rows = []
    for s in stages:
        c = cells.get(s["id"]) or {}
        rows.append(f"- {s['id']}: {s['label']} (지금 {c.get('status') or '미착수'}" + (f" · 날짜 {c['date']}" if c.get("date") else " · 날짜 없음") + ")")
    mail_txt = "\n\n".join(f"[mail:{m['id']}] {m['when']} · 보낸 사람 {m['from']}\n제목: {m['subject']}\n{re.sub(chr(10) + '{3,}', chr(10) + chr(10), m.get('_body') or m.get('snippet') or '')[:1500]}"
                           for m in mails) or "(없음)"
    return f"""오늘은 {today:%Y-%m-%d}입니다. 제품 '{p['name']}' (모델: {p.get('models') or '미정'})의 진행 단계별 일정을 아래 최근 메일·메신저에서 찾아 주세요.

## 단계 (아직 끝나지 않은 것만)
{chr(10).join(rows)}

## 메일 (최근 {DAYS}일)
{mail_txt}

## 메신저 (최근 {DAYS}일, 이 제품 이야기와 그 앞뒤)
{chr(10).join(lines) or '(없음)'}

## 출력: JSON 하나만 (설명·코드블록 없이)
{{"dates": [{{"stage": "단계 id", "date": "YYYY-MM-DD", "text": "자료에 적힌 일정 표현 그대로 (예: 12/18까지, 12월 중순, 1Q)", "src": "메일|메신저", "ref": "근거 mail id(mail:…) 또는 빈 문자열", "when": "그 메일·메시지 날짜 YYYY-MM-DD", "who": "말한 사람 (이름+님)", "quote": "근거 문장 핵심 40자 이내", "done": false}}]}}
규칙:
- 이 제품('{p['name']}')의 그 단계 일정(마감·기한·예정일·완료 목표·회의/전달 예정일)이 자료에 분명히 적힌 것만. 다른 제품·다른 향지 일정, 추측, 일반 업무 일정은 넣지 않는다.
- 기간만 있으면 그 기간의 끝 날짜: 'M월 초'→M/10, 'M월 중순'→M/20, 'M월 말'·'M월'·'M월 중'→M월 마지막 날, 'n주차'→그 주 금요일, '1Q'→3/31, '상반기'→6/30. 원래 표현은 text 에.
- 연도가 없으면 오늘과 문맥으로 정한다 (지난 달 숫자면 보통 내년).
- 같은 단계를 여러 번 말했으면 가장 최근 자료의 날짜 하나만. 일정이 '미정·TBD'로 바뀐 것도 최근이면 date 를 빈 문자열로 넣는다.
- 단계 이름과 표현이 달라도 같은 일이면 그 단계로 (예: '양산 인정'=양산인정, '앱 배포'=운영 배포, '화면기획서'=Figma).
- done: 그 단계가 이미 열렸다·끝났다고 자료에 분명히 나오면 true (예: '금일 진행된 킥오프', '전달 완료') — 이때 date 는 실제로 한 날.
  남이 보낸 참고 자료를 그 단계 완료로 보지 않는다: 상품기획이 보낸 '기능정의서'(제품 기능정의서)·사양서는 'IoT 기능정의서'(IoT기획팀=본인 작성) 완료가 아니다. 어느 팀 일인지 애매하면 done 은 false, 기한만.
- 메신저의 사적인 대화는 절대 쓰지 않는다. 사람 이름에는 '님'. who 가 '나'(이 PC 주인)이면 '본인'.
- 찾은 게 없으면 {{"dates": []}}"""


def _parse(text):
    t = re.sub(r"^```(json)?|```$", "", (text or "").strip(), flags=re.M).strip()
    s, e = t.find("{"), t.rfind("}")
    try:
        return json.loads(t[s:e + 1]).get("dates") or []
    except (ValueError, AttributeError):
        return []


def _md(d):
    try:
        return f"{int(d[5:7])}/{int(d[8:10])}"
    except (ValueError, TypeError):
        return d or ""


def fill(d, stages_cfg, runs_dir, now, log, prog=lambda pct, msg: None, products=None):
    """d = product_status.load() 결과. 칸을 고친 개수를 돌려준다 (저장은 부르는 쪽에서)."""
    import spec_doc as sd
    try:
        projects = json.load(open(os.path.join(runs_dir, "projects", "projects.json"), encoding="utf-8")).get("projects", [])
    except (OSError, ValueError):
        projects = []
    st_path = os.path.join(runs_dir, "product-status", "chat_dates_state.json")
    try:
        state = json.load(open(st_path, encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    since_dt = datetime.datetime.now() - datetime.timedelta(days=DAYS)
    targets = [p for p in (products or d["products"]) if not p.get("ended")]
    changed = 0
    for k, p in enumerate(targets):
        prog(100 * k / max(len(targets), 1), f"{p['name']} · 메일·메신저 일정 확인 ({k + 1}/{len(targets)})")
        cells = p.setdefault("cells", {})
        live = [s for s in stages_cfg if (cells.get(s["id"]) or {}).get("status") not in SKIP_STATUS]
        if not live:
            continue
        proj = _project_for(p, projects)
        lines = messenger_lines(p, proj, since_dt.date())
        mails = mail_items(proj, since_dt, log)
        if not lines and not mails:
            continue
        key = hashlib.md5(json.dumps([[s["id"] for s in live], [m["id"] for m in mails], lines], ensure_ascii=False).encode()).hexdigest()
        cached = state.get(p["id"]) or {}
        if cached.get("key") == key:
            found = cached.get("dates") or []
        else:
            try:
                r = sd.run_claude(build_prompt(p, live, cells, mails, lines), MODEL, f"IoT업무봇: 진행상황 일정 · {p['name']}")
            except Exception as e:
                log(f"{p['name']}: 메일·메신저 일정 확인 실패 — {e}")
                continue
            found = _parse(r.get("result"))
            state[p["id"]] = {"key": key, "dates": found, "at": now()}
        ids = {s["id"]: s for s in live}
        mail_link = {m["id"]: m["link"] for m in mails}
        for f in found:
            sid, date = f.get("stage"), (f.get("date") or "").strip()[:10]
            if sid not in ids or not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
                continue
            cur = cells.get(sid) or {}
            when = (f.get("when") or "")[:10]
            src = "메신저(자동)" if (f.get("src") or "").startswith("메신저") else "메일(자동)"
            csrc = cur.get("src") or ""
            if cur.get("date") and csrc not in ("Jira",) + CHAT_SRC and when <= (cur.get("at") or "")[:10]:
                continue  # 직접·문서로 정리한 날짜가 그 언급보다 나중이면 유지
            if cur.get("date") == date and csrc in CHAT_SRC and (cur.get("status") == "완료") == (f.get("done") is True):
                continue
            prev = f" | 이전 ~{_md(cur['date'])} ({csrc or '직접'})" if cur.get("date") and cur.get("date") != date else ""
            ref = (f.get("ref") or "").replace("mail:", "")
            done = f.get("done") is True and date <= datetime.date.today().isoformat()
            status = "완료" if done else cur.get("status") if cur.get("status") in ("진행중", "예정") else "예정"
            new = {"status": status, "date": date,
                   "memo": f"{f.get('text') or _md(date)} — {f.get('who') or ''} {_md(when)} {src[:-4]}: “{(f.get('quote') or '')[:60]}”{prev}".replace("  ", " "),
                   "link": mail_link.get(ref) or cur.get("link") or "", "src": src, "at": now(), "said": when}
            cells[sid] = new
            changed += 1
            log(f"{p['name']} · {ids[sid]['label']} → {'완료 ' if done else '~'}{_md(date)} ({src[:-4]} {_md(when)} {f.get('who') or ''})")
    os.makedirs(os.path.dirname(st_path), exist_ok=True)
    json.dump(state, open(st_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return changed
