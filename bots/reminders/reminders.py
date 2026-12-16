#!/usr/bin/env python3
"""알림 예약 (IoT업무봇) — 언제 어떤 알림(메일·메신저)이 갈지 한 곳에서 보고 추가·삭제한다.

- 예약 알림: runs/reminders/reminders.json. 정해진 시각에 내 메일·네이버웍스 '나와의 대화'로 보낸다.
  Windows 작업 스케줄러 'IoTWorkBot_Reminders' 가 5분마다 `reminders.py tick` 으로 확인해 보낸다
  (IoT업무봇 화면을 닫아도 동작, PC가 꺼져 있던 동안 지난 알림은 켜진 뒤 한 번 보냄).
- 정기 자동 알림: 다른 봇이 정해진 때 보내는 알림(문서이력 반영·팀 휴가 등)을 작업 스케줄러에서 읽어 보여 주고 켜고 끈다.
- 예전 방식 예약(작업 스케줄러 'Claude_Remind_*', 대화창에서 만든 1회성 알림)도 목록에 보여 주고 지울 수 있다.
보낸 기록: runs/reminders/sent.jsonl
"""
import base64, datetime, json, os, subprocess, sys, time, urllib.parse, urllib.request, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
BOTS = os.path.dirname(HERE)
RUNS = os.environ.get("BOT_HUB_RUNS") or os.path.abspath(os.path.join(BOTS, "..", "runs"))
DIR = os.path.join(RUNS, "reminders")
DATA = os.path.join(DIR, "reminders.json")
SENT = os.path.join(DIR, "sent.jsonl")
LOG = os.path.join(DIR, "tick.log")
LOCK = os.path.join(DIR, "tick.lock")
GMAIL_CONF = os.path.expanduser("~/.config/claude-daily/gmail.json")
TASK = "IoTWorkBot_Reminders"
NOWIN = 0x08000000 if os.name == "nt" else 0
ENC = "mbcs" if os.name == "nt" else "utf-8"  # schtasks 출력은 한글 Windows에서 CP949
REPEATS = ["한 번", "매일", "평일(월~금)", "매주 같은 요일"]
WD = "월화수목금토일"

# 다른 봇이 정해진 때 보내는 알림 — 작업 이름 · 무엇을 · 언제 보내는지
AUTO = [
    {"task": "WorkBotDocSync", "what": "문서이력 반영 결과", "how": "메일 + 윈도우 알림",
     "when_text": "평일 09:30·13:30·17:30", "cond": "모델별 기본정보·IoT기능정의서 문서이력에 내 담당 제품 관련 새 행이 있을 때만"},
    {"task": "WorkBotTeamLeave", "what": "팀 휴가 캘린더 새 일정", "how": "메일 + 윈도우 알림",
     "when_text": "평일 08:40·10:00·13:30", "cond": "팀 캘린더에 새로 등록된 일정이 있을 때만"},
    {"task": "IoTWorkBot_Startup", "what": "PC 시작 새로 받아오기 완료", "how": "윈도우 알림",
     "when_text": "PC를 켤 때", "cond": "매번 (문서이력 반영 결과가 있으면 메일도)"},
]
EVENT = [
    {"what": "회의록 작성 완료", "how": "메신저 + 메일", "when_text": "회의록 봇이 회의록을 다 쓴 때"},
]


class BotError(Exception):
    pass


def now_s():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def log(msg):
    os.makedirs(DIR, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


def load():
    try:
        return json.load(open(DATA, encoding="utf-8"))
    except (OSError, ValueError):
        return []


def save(items):
    os.makedirs(DIR, exist_ok=True)
    tmp = DATA + ".tmp"
    json.dump(items, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, DATA)


def sent_log(n=15):
    try:
        lines = open(SENT, encoding="utf-8").read().splitlines()
    except OSError:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except ValueError:
            continue
        if len(out) >= n:
            break
    return out


# ---------- 다음 보낼 시각 ----------
def parse_time(t):
    t = (t or "").strip().replace("시", ":").replace(" ", "")
    if t.endswith(":"):
        t += "00"
    if ":" not in t and t.isdigit():
        t = t[:-2] + ":" + t[-2:] if len(t) > 2 else t + ":00"
    try:
        h, m = [int(x) for x in t.split(":")[:2]]
        return datetime.time(h, m)
    except (ValueError, TypeError):
        raise BotError(f"시각을 알아볼 수 없습니다: '{t}' (예: 09:00, 14:30)")


def fits(d, repeat, base):
    if repeat == "평일(월~금)":
        return d.weekday() < 5
    if repeat == "매주 같은 요일":
        return d.weekday() == base.weekday()
    return True


def next_after(item, after):
    """after(datetime) 이후 첫 발송 시각. 한 번이면 None."""
    base = datetime.date.fromisoformat(item["date"])
    t = parse_time(item["time"])
    if item.get("repeat", "한 번") == "한 번":
        return None
    d = max(base, after.date())
    for _ in range(400):
        dt = datetime.datetime.combine(d, t)
        if dt > after and fits(d, item["repeat"], base):
            return dt
        d += datetime.timedelta(days=1)
    return None


def first_at(item):
    base = datetime.date.fromisoformat(item["date"])
    t = parse_time(item["time"])
    dt = datetime.datetime.combine(base, t)
    if item.get("repeat", "한 번") != "한 번" and not fits(base, item["repeat"], base):
        dt = next_after(item, dt)
    return dt


def when_text(item):
    r = item.get("repeat", "한 번")
    t = parse_time(item["time"]).strftime("%H:%M")
    if r == "한 번":
        d = datetime.date.fromisoformat(item["date"])
        return f"{d:%m/%d}({WD[d.weekday()]}) {t} 한 번"
    if r == "매주 같은 요일":
        return f"매주 {WD[datetime.date.fromisoformat(item['date']).weekday()]}요일 {t}"
    return f"{r} {t}"


# ---------- 보내기 ----------
def send_mail(subject, text):
    from email.mime.text import MIMEText
    c = json.load(open(GMAIL_CONF, encoding="utf-8"))
    body = urllib.parse.urlencode({"client_id": c["client_id"], "client_secret": c["client_secret"],
                                   "refresh_token": c["refresh_token"], "grant_type": "refresh_token"}).encode()
    tok = json.load(urllib.request.urlopen(urllib.request.Request("https://oauth2.googleapis.com/token", body), timeout=30))["access_token"]
    esc = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    html = ("<pre style='font-family:sans-serif;font-size:14px;white-space:pre-wrap'>" + esc + "</pre>"
            "<p style='color:#616A75;font-size:12px'>IoT업무봇 알림 예약 · 바꾸거나 지우려면 IoT업무봇 › 알림 예약</p>")
    msg = MIMEText(html, "html", "utf-8")
    msg["To"] = c.get("to")
    msg["Subject"] = subject
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    req = urllib.request.Request("https://gmail.googleapis.com/gmail/v1/users/me/messages/send", json.dumps({"raw": raw}).encode(),
                                 {"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=30)


def deliver(item, late=False):
    subject = f"[알림] {item['title']}"
    text = item.get("body") or ""
    res = []
    if item.get("mail", True):
        try:
            send_mail(subject, text or item["title"])
            res.append("메일 OK")
        except Exception as e:
            res.append(f"메일 실패({e})")
    if item.get("messenger"):
        try:
            sys.path.insert(0, BOTS)
            from works_send import send_self
            ok, why = send_self(subject + ("\n" + text if text else ""))
            res.append("메신저 OK" if ok else f"메신저 실패({why})")
        except Exception as e:
            res.append(f"메신저 실패({e})")
    result = ", ".join(res) or "보낼 곳 없음"
    rec = {"at": now_s(), "id": item["id"], "title": item["title"], "result": result, "late": late}
    os.makedirs(DIR, exist_ok=True)
    with open(SENT, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return result


def tick():
    """작업 스케줄러가 5분마다 실행: 때가 된 알림을 보낸다."""
    if os.path.isfile(LOCK) and time.time() - os.path.getmtime(LOCK) < 1800:
        return
    os.makedirs(DIR, exist_ok=True)
    open(LOCK, "w").write(str(os.getpid()))
    try:
        now = datetime.datetime.now()
        for item in load():
            if not item.get("next") or item.get("paused"):
                continue
            due = datetime.datetime.strptime(item["next"], "%Y-%m-%d %H:%M")
            if due > now:
                continue
            late = (now - due).total_seconds() > 30 * 60
            result = deliver(item, late)
            log(f"보냄 {item['id']} {item['title']} (예정 {item['next']}) → {result}")
            cur = load()  # 보내는 동안 화면에서 고쳤을 수 있어 다시 읽어 이 알림만 갱신
            for x in cur:
                if x["id"] == item["id"]:
                    nx = next_after(x, now)
                    x.update(last_sent=now_s(), last_result=result, next=nx.strftime("%Y-%m-%d %H:%M") if nx else None)
            save([x for x in cur if x.get("next")])
            # 한 번짜리는 보낸 뒤 목록에서 빠지고 '보낸 기록'에 남는다
    finally:
        os.remove(LOCK)


# ---------- 작업 스케줄러 ----------
def ensure_task():
    if sys.platform != "win32":
        return "이 PC는 Mac이라 알림은 Windows PC의 IoT업무봇이 보냅니다 (예약 목록은 Drive로 같이 씀)"
    if subprocess.run(["schtasks", "/query", "/tn", TASK], capture_output=True, creationflags=NOWIN).returncode == 0:
        return ""
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    exe = pyw if os.path.isfile(pyw) else sys.executable
    tr = f'"{exe}" -X utf8 "{os.path.join(HERE, "reminders.py")}" tick'
    p = subprocess.run(["schtasks", "/create", "/tn", TASK, "/sc", "minute", "/mo", "5", "/tr", tr, "/f"],
                       capture_output=True, text=True, encoding=ENC, errors="replace", creationflags=NOWIN)
    if p.returncode:
        raise BotError("작업 스케줄러 등록 실패: " + (p.stderr or p.stdout))
    return f"Windows 작업 스케줄러 '{TASK}' 등록 (5분마다 확인)"


def tasks_info(names=None, like=None):
    """작업 스케줄러에서 작업 상태·다음 실행 시각 읽기 (Windows만)"""
    if sys.platform != "win32":
        return {}
    flt = " -or ".join([f"$_.TaskName -eq '{n}'" for n in (names or [])] + ([f"$_.TaskName -like '{like}'"] if like else [])) or "$false"
    ps = ("$r=@(Get-ScheduledTask | ? { " + flt + " } | % { $i=$_ | Get-ScheduledTaskInfo; "
          "[pscustomobject]@{name=$_.TaskName; state=[string]$_.State; "
          "next=$(if($i.NextRunTime){$i.NextRunTime.ToString('yyyy-MM-dd HH:mm')}else{''}); "
          "last=$(if($i.LastRunTime -and $i.LastRunTime.Year -gt 2000){$i.LastRunTime.ToString('yyyy-MM-dd HH:mm')}else{''}); "
          "args=[string]$_.Actions[0].Arguments} }); "
          "[Console]::OutputEncoding=[Text.Encoding]::UTF8; ConvertTo-Json -InputObject $r -Compress")
    p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, creationflags=NOWIN, timeout=60)
    try:
        rows = json.loads(p.stdout.decode("utf-8", "replace") or "[]")
    except ValueError:
        return {}
    if isinstance(rows, dict):
        rows = [rows]
    return {r["name"]: r for r in rows}


def legacy_preview(args):
    """예전 1회성 알림 스크립트(Claude_Remind_*)에서 제목 줄 뽑기"""
    path = (args or "").strip().strip('"')
    try:
        src = open(path, encoding="utf-8").read()
    except OSError:
        return os.path.basename(path)
    import re
    m = re.search(r'send_email\([^,]+,\s*"([^"]+)"', src) or re.search(r'"(\[[^"]*알림[^"]*\][^"]*)"', src)
    return m.group(1) if m else os.path.basename(path)


# ---------- 화면 기능 ----------
def view():
    items = sorted(load(), key=lambda x: x.get("next") or "9999")
    for x in items:
        x["when_text"] = when_text(x)
    info = tasks_info([a["task"] for a in AUTO] + [TASK], like="Claude_Remind*")
    auto = []
    for a in AUTO:
        t = info.get(a["task"])
        auto.append(dict(a, state=(t or {}).get("state", "없음" if info else "알 수 없음"),
                         next=(t or {}).get("next", ""), last=(t or {}).get("last", "")))
    legacy = [{"task": n, "title": legacy_preview(t.get("args")), "next": t.get("next", ""), "last": t.get("last", ""), "state": t.get("state")}
              for n, t in info.items() if n.startswith("Claude_Remind")]
    tick_task = info.get(TASK)
    return {"items": items, "auto": auto, "events": EVENT, "legacy": legacy, "sent": sent_log(),
            "ticker": ({"state": tick_task["state"], "last": tick_task.get("last", "")} if tick_task else None),
            "repeats": REPEATS, "today": datetime.date.today().isoformat()}


def add(q):
    title = (q.get("title") or "").strip()
    if not title:
        raise BotError("제목을 적어 주세요.")
    item = {"id": uuid.uuid4().hex[:8], "title": title, "body": (q.get("body") or "").strip(),
            "date": (q.get("date") or datetime.date.today().isoformat())[:10],
            "time": parse_time(q.get("time") or "09:00").strftime("%H:%M"),
            "repeat": q.get("repeat") if q.get("repeat") in REPEATS else "한 번",
            "mail": bool(q.get("mail", True)), "messenger": bool(q.get("messenger")), "created": now_s()}
    if not (item["mail"] or item["messenger"]):
        raise BotError("메일·메신저 중 하나는 골라 주세요.")
    at = first_at(item)
    if at is None:
        raise BotError("보낼 날짜를 찾지 못했습니다.")
    if item["repeat"] == "한 번" and at < datetime.datetime.now() - datetime.timedelta(minutes=1):
        raise BotError(f"이미 지난 시각입니다: {at:%Y-%m-%d %H:%M}")
    if item["repeat"] != "한 번" and at < datetime.datetime.now():
        at = next_after(item, datetime.datetime.now())
    item["next"] = at.strftime("%Y-%m-%d %H:%M")
    items = load()
    items.append(item)
    save(items)
    return item, ensure_task()


def delete(i):
    items = load()
    left = [x for x in items if x["id"] != i]
    if len(left) == len(items):
        raise BotError("이미 없는 알림입니다.")
    save(left)
    return next(x for x in items if x["id"] == i)


def send_now(i):
    item = next((x for x in load() if x["id"] == i), None)
    if not item:
        raise BotError("이미 없는 알림입니다.")
    return item, deliver(item)


def set_auto(task, on):
    if task not in [a["task"] for a in AUTO]:
        raise BotError("목록에 없는 작업입니다.")
    if sys.platform != "win32":
        raise BotError("Windows PC에서만 켜고 끌 수 있습니다.")
    p = subprocess.run(["schtasks", "/change", "/tn", task, "/enable" if on else "/disable"], capture_output=True, text=True, encoding=ENC, errors="replace", creationflags=NOWIN)
    if p.returncode:
        raise BotError((p.stderr or p.stdout).strip())


def delete_legacy(task):
    if not task.startswith("Claude_Remind"):
        raise BotError("예전 알림 작업(Claude_Remind_*)만 지울 수 있습니다.")
    p = subprocess.run(["schtasks", "/delete", "/tn", task, "/f"], capture_output=True, text=True, encoding=ENC, errors="replace", creationflags=NOWIN)
    if p.returncode:
        raise BotError((p.stderr or p.stdout).strip())


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "tick":
        try:
            tick()
        except Exception as e:
            import traceback
            log(f"오류 {e}\n{traceback.format_exc()}")
