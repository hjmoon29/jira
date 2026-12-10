#!/usr/bin/env python3
"""메일·메신저 확인 — Gmail 과 네이버웍스 메신저의 새 소식을 한곳에 모아 Claude 가 '답장 필요 / 할 일 / 참고'로 나눈다.

- 메일: 내 할 일·프로젝트 대응과 같은 Gmail 연결 (마지막 확인 이후 받은 메일, 홍보·소셜 제외, 내가 보낸 것 제외)
- 메신저: 월페이퍼 아침 루틴이 쌓는 이 PC 안 메신저 보관소(scripts/calendar_wallpaper/data/messenger_archive)를 읽는다.
  '메신저 새로 받기'를 켜면 먼저 보관소를 지금 갱신한다(로그인이 살아 있을 때만, 로그인 창은 띄우지 않음)
- 사적 대화는 Claude 가 'private' 으로 표시 → 화면·저장 모두 내용 없이 id 만 남긴다
- 결과: runs/inbox/items.json (최근 7일), state.json (마지막 확인 시각)
"""
import datetime as dt, hashlib, json, os, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
BOTS = os.path.dirname(HERE)
sys.path[:0] = [os.path.join(BOTS, "my-tasks"), os.path.join(BOTS, "spec-doc"), os.path.join(BOTS, "jira-tasks"),
                os.path.join(BOTS, "projects"), os.path.join(BOTS, "intimacy"), BOTS]
from hub_progress import progress, stage, waiting  # noqa: E402
import spec_doc as sd  # noqa: E402  http·Claude 실행
import my_tasks as mt  # noqa: E402  Gmail 호출·본문 정리·내 할 일 저장

BotError = sd.BotError
DIR = os.path.join(sd.RUNS, "inbox")
ITEMS = os.path.join(DIR, "items.json")
STATE = os.path.join(DIR, "state.json")
WALL = os.path.join(os.path.expanduser("~"), "scripts", "calendar_wallpaper")
ARCHIVE = os.path.join(WALL, "data", "messenger_archive")
TALK = "https://talk.worksmobile.com/"
KEEP_DAYS = 7
FIRST_HOURS = 24      # 처음 실행 때 거슬러 읽는 시간
CLS = ("reply", "todo", "info")
MINE = ("mine", "watch", "none")   # 내 업무 / 알아 두면 좋음 / 확실히 신경 안 써도 됨
MINE_RULE = ("- mine(내 업무 여부): mine = {me}님 담당 업무이거나 {me}님이 직접 대응·결정·작성해야 하는 것(reply/todo 는 대부분 mine). "
             "none = 확실히 {me}님 업무가 아니고 신경 쓰지 않아도 되는 것(다른 부서·다른 팀원 담당 건, 대량 공지, 자동 알림, 관련 없는 프로젝트, 이미 끝난 일). "
             "watch = 그 사이(담당 프로젝트 소식이라 알아 두면 좋은 참고 등). 확신이 없으면 watch — none 은 확실할 때만. "
             "{me}님 담당 프로젝트({projs})와 그 제품·모델(BASH53 등 좌욕스파 비데, 아이콘 프로, 엘리트 빌트인, 대만향 비데)에 관한 소식은 절대 none 이 아니다(최소 watch)\n")


def jload(p, d):
    try:
        return json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError):
        return d


def jsave(p, o):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    json.dump(o, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M")


# ---------- 메일 ----------
def fetch_mail(since, log):
    q = f"after:{int(since.timestamp())} -category:promotions -category:social -from:me"
    ids, page = [], None
    for _ in range(3):
        r = mt.gmail("/messages", {"q": q, "maxResults": 100, **({"pageToken": page} if page else {})})
        ids += [m["id"] for m in r.get("messages") or []]
        page = r.get("nextPageToken")
        if not page:
            break
    out = []
    with stage(8, 35, "메일 읽는 중") as sub:
        for i, mid in enumerate(ids[:150]):
            sub(i, len(ids), f"{i + 1}/{len(ids)}")
            m = mt.gmail(f"/messages/{mid}", {"format": "full"})
            h = {x["name"].lower(): x["value"] for x in m.get("payload", {}).get("headers", [])}
            body = mt.mail_body(m.get("payload", {}))
            ts = int(m.get("internalDate", "0")) / 1000
            out.append({"id": f"mail:{mid}", "src": "mail", "mid": mid, "at": dt.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M"),
                        "from": re.sub(r"\s*<[^>]+>", "", h.get("from", "")).strip('" ') or h.get("from", ""),
                        "title": h.get("subject", "(제목 없음)"), "to": h.get("to", ""), "cc": h.get("cc", ""),
                        "unread": "UNREAD" in (m.get("labelIds") or []),
                        "link": f"https://mail.google.com/mail/u/0/#all/{m.get('threadId', mid)}",
                        "text": mt.clip(body or m.get("snippet", ""), 1500)})
    log(f"메일 {len(out)}건")
    return out


# ---------- 메신저 ----------
def tm_to_dt(day, tm):
    m = re.search(r"(오전|오후)?\s*(\d{1,2}):(\d{2})", tm or "")
    try:
        d = dt.date.fromisoformat(day)
    except (TypeError, ValueError):
        return None
    if not m:
        return dt.datetime.combine(d, dt.time(0, 0))
    hh, mm = int(m.group(2)), int(m.group(3))
    if m.group(1) == "오후" and hh < 12:
        hh += 12
    if m.group(1) == "오전" and hh == 12:
        hh = 0
    return dt.datetime.combine(d, dt.time(min(hh, 23), mm))


def refresh_messenger_archive(log):
    """월페이퍼 루틴의 메신저 읽기를 지금 한 번 (로그인 창은 띄우지 않음)"""
    sys.path.insert(0, WALL)
    try:
        import morning_routine as mr
        mr.read_messenger(dt.date.today(), allow_login=False)
        log("메신저 보관소를 지금 새로 받았습니다")
        return True
    except Exception as e:  # noqa: BLE001
        log(f"메신저 새로 받기 건너뜀: {str(e)[:120]} (보관된 대화로 확인)")
        return False


def fetch_messenger(since, log):
    """보관소에서 마지막 확인 이후 남이 보낸 메시지를 방별로 묶는다 (방 하나 = 항목 하나)"""
    import glob
    rooms = {}
    for f in sorted(glob.glob(os.path.join(ARCHIVE, "*.jsonl"))):
        if os.path.basename(f)[:10] < since.date().isoformat():
            continue
        for line in open(f, encoding="utf-8"):
            try:
                m = json.loads(line)
            except ValueError:
                continue
            t = tm_to_dt(m.get("day"), m.get("tm"))
            if not t or t <= since:
                continue
            rooms.setdefault(m.get("room") or "(방 이름 없음)", []).append((t, m))
    out = []
    for room, ms in rooms.items():
        ms.sort(key=lambda x: x[0])
        others = [x for x in ms if x[1].get("who") not in ("나", "@ME")]
        if not others:  # 내가 보낸 것만 있으면 확인할 것 없음
            continue
        last = ms[-1][0]
        lines = [f"[{t:%m/%d %H:%M}] {m.get('who') or '?'}: {(m.get('text') or '').strip()[:400]}" for t, m in ms[-25:]]
        key = hashlib.sha1(f"{room}|{last:%Y-%m-%d %H:%M}|{len(ms)}".encode()).hexdigest()[:16]
        out.append({"id": f"msg:{key}", "src": "msg", "room": room, "at": f"{last:%Y-%m-%d %H:%M}",
                    "from": ", ".join(sorted({m.get('who') for _, m in others if m.get('who')}))[:80],
                    "title": room, "count": len(others), "link": room_link(room), "text": mt.clip("\n".join(lines), 2500)})
    log(f"메신저 대화방 {len(out)}개 (새 메시지 {sum(x['count'] for x in out)}건)")
    return out


def room_link(room):
    """대화방 주소 — 메신저 읽기(아침 루틴)가 방을 열 때 기억해 둔 주소. 없으면(아직 안 읽은 방) 메신저 첫 화면"""
    try:
        u = (json.load(open(os.path.join(ARCHIVE, "rooms.json"), encoding="utf-8")).get(room) or {}).get("url") or ""
    except (OSError, ValueError, AttributeError):
        u = ""
    return u if u.startswith(TALK) and u.rstrip("/") != TALK.rstrip("/") else TALK


# ---------- Claude 분류 ----------
def project_names():
    try:
        import projects as pj
        return [p["name"] for p in pj.load_projects()["projects"]]
    except Exception:  # noqa: BLE001
        return []


def classify(items, me, log, email=""):
    if not items:
        return {}
    projs = project_names()
    blocks = []
    for it in items:
        head = (f"### {it['id']} | 메일 | {it['at']} | 보낸 사람: {it['from']} | 제목: {it['title']}\n받는 사람: {it.get('to', '')[:200]} / 참조: {it.get('cc', '')[:200]}"
                if it["src"] == "mail" else f"### {it['id']} | 메신저 | {it['at']} | 대화방: {it['room']} | 새 메시지 {it['count']}건")
        blocks.append(head + "\n" + it["text"])
    prompt = (f"당신은 코웨이 IoT기획팀 {me}님의 업무 비서입니다. 아래는 마지막 확인 이후 새로 온 메일과 네이버웍스 메신저 대화입니다.\n"
              "각 항목을 하나씩 판단해 JSON 배열만 출력하세요(설명 없이). 원소: "
              '{"id": 항목 id, "cls": "reply"|"todo"|"info"|"private", "summary": 한 줄 요약(존댓말, 60자 이내), '
              '"why": 그렇게 나눈 이유(25자 이내), "project": 관련 프로젝트 이름 또는 "", "due": "YYYY-MM-DD" 또는 "", '
              '"mine": "mine"|"watch"|"none"}\n'
              + MINE_RULE.format(me=me, projs=', '.join(projs) or '없음') +
              f"- {me}님 메일 주소: {email or '모름'}. 메일의 '받는 사람'에 이 주소가 있으면 {me}님에게 직접 온 메일, '참조'에만 있으면 참조\n"
              f"- 메신저 대화에서 '나:'로 시작하는 줄은 {me}님이 보낸 메시지. 마지막 질문·요청에 {me}님이 이미 답했으면 info\n"
              f"- reply: {me}님에게(직접 수신·이름 호명·@태그·1:1 대화) 묻거나 회신·확인·의견·자료를 요청했는데 아직 {me}님 답이 없는 것\n"
              f"- todo: 답장보다 {me}님이 해야 할 작업(작성·검토·반영·일정 대응·회의 참석 준비)이 생긴 것. 기한이 보이면 due 에\n"
              "- info: 공지·참조(CC)만·자동 알림·다른 사람끼리의 대화·이미 끝난 대화·단순 공유\n"
              f"- 놓치면 곤란한 것을 찾는 게 목적이다. {me}님 담당 프로젝트이고 {me}님 대응이 필요해 보이면 reply/todo 쪽으로\n"
              "- private: 업무와 무관한 사적 대화(안부·잡담·개인 약속 등). 애매하면 private. private 은 summary 를 빈 문자열로\n"
              "- 사람 이름에는 '님'. 계정·비밀번호·카드번호 같은 민감정보는 요약에 절대 쓰지 말 것\n"
              f"- 프로젝트 목록: {', '.join(projs) or '없음'}\n\n" + "\n\n".join(blocks))
    est = 40 + len(items) * 2
    r = waiting(40, 92, f"Claude가 {len(items)}건 분류하는 중", lambda: sd.run_claude(prompt, "sonnet", "IoT업무봇: 메일·메신저 확인"), est_sec=est)
    txt = (r.get("result") or "").strip()
    m = re.search(r"\[.*\]", txt, re.S)
    try:
        arr = json.loads(m.group(0)) if m else []
    except ValueError:
        arr = []
    out = {a["id"]: a for a in arr if isinstance(a, dict) and a.get("id")}
    log(f"분류 {len(out)}/{len(items)}건")
    return out


# ---------- 새로 확인 ----------
def refresh(srcs=("mail", "msg"), fresh_msg=True, log=print):
    os.makedirs(DIR, exist_ok=True)
    st = jload(STATE, {})
    since = dt.datetime.fromisoformat(st["last_check"]) if st.get("last_check") else dt.datetime.now() - dt.timedelta(hours=FIRST_HOURS)
    started = dt.datetime.now()
    who = mt.whoami()
    me, email = who.get("name") or "나", who.get("email") or ""
    progress(3, "시작하는 중")
    new = []
    errs = []
    if "mail" in srcs:
        try:
            new += fetch_mail(since - dt.timedelta(minutes=5), log)
        except Exception as e:  # noqa: BLE001
            errs.append(f"메일: {e}")
            log(f"메일 읽기 실패: {e}")
    if "msg" in srcs:
        if fresh_msg:
            progress(36, "메신저 새로 받는 중 (보통 1~3분)")
            refresh_messenger_archive(log)
        progress(38, "메신저 보관소 읽는 중")
        try:
            new += fetch_messenger(since, log)
        except Exception as e:  # noqa: BLE001
            errs.append(f"메신저: {e}")
    old = jload(ITEMS, [])
    have = {x["id"] for x in old}
    new = [x for x in new if x["id"] not in have]
    cls = classify(new, me, log, email) if new else {}
    progress(94, "정리하는 중")
    try:
        backfill_mine(log)  # 예전 항목 중 '내 업무' 판단이 없는 것 (보통 0건)
    except Exception as e:  # noqa: BLE001
        log(f"내 업무 판단 실패: {e}")
    added = 0
    for it in new:
        c = cls.get(it["id"], {})
        k = c.get("cls") if c.get("cls") in CLS + ("private",) else "info"
        if k == "private":  # 사적 대화: 내용은 남기지 않는다
            old.append({"id": it["id"], "src": it["src"], "at": it["at"], "cls": "private"})
            continue
        it.update(mine="mine" if k != "info" else (c.get("mine") if c.get("mine") in MINE else "watch"), cls=k, summary=(c.get("summary") or it["title"])[:120], why=(c.get("why") or "")[:60],
                  project=c.get("project") or "", due=c.get("due") if re.fullmatch(r"\d{4}-\d\d-\d\d", c.get("due") or "") else "",
                  done=False, found=now())
        it["text"] = it["text"][:600]  # 화면 미리보기용으로만 짧게
        old.append(it)
        added += 1
    cut = (dt.datetime.now() - dt.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
    old = [x for x in old if (x.get("at") or "") >= cut]
    jsave(ITEMS, old)
    if not errs or new:
        st["last_check"] = started.isoformat(timespec="seconds")
    st["last_run"] = now()
    jsave(STATE, st)
    progress(100, "끝")
    return added, errs


def backfill_mine(log=print):
    """'내 업무' 판단(mine)이 없는 예전 항목만 Claude 로 한 번 판단해 채운다"""
    items = jload(ITEMS, [])
    todo = [x for x in items if x.get("cls") != "private" and x.get("mine") not in MINE]
    if not todo:
        return 0
    me = (mt.whoami() or {}).get("name") or "나"
    rows = [f"### {x['id']} | {'메일' if x['src'] == 'mail' else '메신저'} | 분류 {x['cls']} | 보낸 사람 {x.get('from', '')} | "
            f"받는 사람 {x.get('to', '')[:150]} | 참조 {x.get('cc', '')[:150]} | 제목 {x.get('title', '')}\n요약: {x.get('summary', '')} / 이유: {x.get('why', '')}\n{(x.get('text') or '')[:300]}"
            for x in todo]
    prompt = (f"당신은 코웨이 IoT기획팀 {me}님의 업무 비서입니다. 아래 메일·메신저 항목마다 {me}님 업무인지 판단해 "
              'JSON 배열만 출력하세요(설명 없이). 원소: {"id": 항목 id, "mine": "mine"|"watch"|"none"}\n'
              + MINE_RULE.format(me=me, projs=", ".join(project_names()) or "없음") + "\n" + "\n\n".join(rows))
    r = sd.run_claude(prompt, "sonnet", "IoT업무봇: 메일·메신저 내 업무 판단")
    m = re.search(r"\[.*\]", (r.get("result") or ""), re.S)
    try:
        got = {a["id"]: a.get("mine") for a in json.loads(m.group(0)) if isinstance(a, dict)} if m else {}
    except ValueError:
        got = {}
    n = 0
    for x in todo:
        v = got.get(x["id"])
        if v in MINE:
            x["mine"] = "mine" if x.get("cls") in ("reply", "todo") else v  # 답장 필요·할 일은 항상 내 업무
            n += 1
    jsave(ITEMS, items)
    log(f"내 업무 판단 {n}/{len(todo)}건")
    return n


# ---------- 화면 ----------
def board():
    items = [x for x in jload(ITEMS, []) if x.get("cls") != "private"]
    for x in items:  # 저장 뒤에 알게 된 대화방 주소도 반영
        if x.get("src") == "msg" and x.get("link") == TALK:
            x["link"] = room_link(x.get("room") or x.get("title") or "")
    items.sort(key=lambda x: x.get("at", ""), reverse=True)
    st = jload(STATE, {})
    cnt = {k: sum(1 for x in items if x["cls"] == k and not x.get("done")) for k in CLS}
    cnt["mine"] = sum(1 for x in items if x.get("mine") == "mine" and not x.get("done"))
    return {"items": items, "counts": cnt, "last_run": st.get("last_run"), "last_check": st.get("last_check"),
            "archive_at": (jload(os.path.join(ARCHIVE, "state.json"), {}) or {}).get("at", "")}


def find(iid):
    items = jload(ITEMS, [])
    it = next((x for x in items if x["id"] == iid), None)
    if not it:
        raise BotError("항목을 찾지 못했습니다 (새로 고쳐 주세요)")
    return items, it


def set_done(iid, done=True):
    items, it = find(iid)
    it["done"] = bool(done)
    it["done_at"] = now() if done else ""
    jsave(ITEMS, items)


def mark_read(iid):
    items, it = find(iid)
    if it["src"] != "mail":
        raise BotError("메신저는 대화방을 열면 읽음 처리됩니다")
    try:
        tok = mt.GTOK or (mt.gmail("/profile") and mt.GTOK)
        sd.http("POST", f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{it['mid']}/modify",
                {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                json.dumps({"removeLabelIds": ["UNREAD"]}).encode())
    except Exception as e:  # noqa: BLE001
        if "403" in str(e) or "insufficient" in str(e).lower():
            raise BotError("Gmail 연결에 '읽음 처리' 권한이 없습니다. [Gmail에서 열기]로 열면 읽음이 됩니다.")
        raise BotError(f"읽음 처리 실패: {str(e)[:200]}")
    it["unread"] = False
    jsave(ITEMS, items)


def reply_draft(iid):
    items, it = find(iid)
    if it["src"] != "mail":
        raise BotError("답장 초안은 메일만 만듭니다")
    m = mt.gmail(f"/messages/{it['mid']}", {"format": "full"})
    h = {x["name"].lower(): x["value"] for x in m["payload"].get("headers", [])}
    me = mt.whoami().get("name") or ""
    prompt = (f"당신은 코웨이 IoT기획팀 {me}님입니다. 아래 메일에 보낼 회신 초안을 한국어 존댓말로 써 주세요.\n"
              "- 사내 메일 말투, 사람 이름에는 '님'. 모르는 사실은 지어내지 말고 [확인 필요]로 표시.\n"
              "- 인사·본문·맺음말만 (서명 제외). 설명 없이 초안 본문만 출력.\n\n"
              f"제목: {h.get('subject', '')}\n보낸 사람: {h.get('from', '')}\n받는 사람: {h.get('to', '')}\n참조: {h.get('cc', '')}\n\n"
              f"{mt.clip(mt.mail_body(m['payload']), 8000)}")
    r = sd.run_claude(prompt, "sonnet", "IoT업무봇: 메일·메신저 확인 답장 초안")
    it["draft"] = (r.get("result") or "").strip()
    jsave(ITEMS, items)
    return it["draft"]


def to_task(iid):
    """내 할 일에 넣기 (내 할 일 목록 파일에 직접 추가)"""
    items, it = find(iid)
    tasks = mt.jload(mt.TASKS, [])
    if any(it["id"] in (t.get("evidence") or []) for t in tasks):
        raise BotError("이미 내 할 일에 있습니다")
    n = max([int(re.sub(r"\D", "", t["id"]) or 0) for t in tasks] + [0]) + 1
    src = "메일" if it["src"] == "mail" else "메신저"
    tasks.append({"id": f"t{n}", "title": it.get("summary") or it["title"], "status": "open", "priority": "보통",
                  "due": it.get("due") or "", "due_text": f"{src}에서 ({it['due'][5:].replace('-', '/')})" if it.get("due") else "",
                  "requester": (it.get("from") or "").split(",")[0][:20], "found": now(), "updated": now(),
                  "how": f"{it['at'][5:].replace('-', '/')} {src} — {it['title'][:80]} (메일·메신저 확인에서 추가)",
                  "detail": it.get("why") or "", "quote": "", "links": [it["link"]], "evidence": [it["id"]], "guessed": False, "history": []})
    mt.jsave(mt.TASKS, tasks)
    it["task"] = f"t{n}"
    jsave(ITEMS, items)
