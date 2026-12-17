#!/usr/bin/env python3
"""메신저 문의 대응 — 감시 프로그램 (adapter 가 화면 밖 프로세스로 띄움)

사용: python -I watcher.py "<방 이름>" <분>
- 업무봇 메신저 프로필로 Edge 를 화면 밖에 열고 대상 방만 연 채로 15초마다 읽는다
- 새 메시지 → items.json 에 추가 (같은 사람이 이어서 쓰면 한 묶음), 다른 사람 메시지가 20초 멈추면 Claude 분석
- outbox/*.req.json (화면의 '보내기') → 이 브라우저로 그 방에 입력·전송 → *.done.json
"""
import os, sys, threading, time, traceback, uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import msgwatch as mw  # noqa: E402
import intimacy as im  # noqa: E402
import works_login  # noqa: E402

ROOM = sys.argv[1] if len(sys.argv) > 1 else "좌욕스파 비데"
MINUTES = int(sys.argv[2]) if len(sys.argv) > 2 else 240
QUIET = 20       # 다른 사람 메시지가 이 초만큼 멈추면 분석
READ_EVERY = 15
LOCK = threading.Lock()
norm = lambda s: (s or "").replace(" ", "")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def set_state(**kw):
    with LOCK:
        s = mw.jload(mw.STATE, {})
        s.update(kw, heartbeat=mw.now())
        mw.jsave(mw.STATE, s)


def items_load():
    return mw.jload(mw.ITEMS, {"room": ROOM, "items": []})


def mkey(m):
    return (m.get("day"), m.get("tm"), m.get("who"), (m.get("text") or "")[:200])


def add_messages(new):
    """새 메시지를 묶음(item)으로: 같은 사람이 연달아 쓰고 아직 분석 전이면 같은 묶음에 붙인다"""
    with LOCK:
        d = items_load()
        its = d["items"]
        for m in new:
            mine = m.get("who") == "@ME"
            kind = "me" if mine else "in"
            who = mw.ME if mine else (m.get("who") or "")
            last = its[-1] if its else None
            msg = {"day": m.get("day", ""), "tm": m.get("tm", ""), "text": m.get("text", "")}
            if last and last["kind"] == kind and last.get("who") == who and not last.get("old") and (kind == "me" or last.get("status") == "waiting"):
                last["msgs"].append(msg)
                last["last_at"] = time.time()
            else:
                its.append({"id": uuid.uuid4().hex[:8], "kind": kind, "who": who, "msgs": [msg], "last_at": time.time(),
                            "status": "waiting" if kind == "in" else "", "first_seen": mw.now()})
        mw.jsave(mw.ITEMS, d)


def analyze_due():
    """조용해진 '들어온 묶음'을 하나씩 분석 (Claude 는 한 번에 하나)"""
    while True:
        time.sleep(3)
        target = None
        with LOCK:
            d = items_load()
            for it in d["items"]:
                if it["kind"] == "in" and it.get("status") in ("waiting", "redo") and time.time() - it.get("last_at", 0) >= QUIET:
                    it["status"] = "analyzing"
                    target = (it, it.pop("hint", ""))
                    mw.jsave(mw.ITEMS, d)
                    break
        if not target:
            continue
        it, hint = target
        log("분석:", it["who"], it["msgs"][-1]["text"][:60])
        try:
            r = mw.analyze(ROOM, it, items_load()["items"], hint)
            kw = {"status": "done", "type": r.get("type", ""), "meaning": r.get("meaning", ""), "draft": r.get("draft", ""),
                  "basis": r.get("basis", ""), "caution": r.get("caution", ""), "analyzed_at": mw.now()}
            if r.get("type") == "private":
                kw.update(private=True, meaning="", draft="", msgs=[{"day": m["day"], "tm": m["tm"], "text": ""} for m in it["msgs"]])
        except Exception as e:  # noqa: BLE001
            log("분석 실패:", e)
            kw = {"status": "error", "error": str(e)[:300]}
        with LOCK:
            d = items_load()
            for x in d["items"]:
                if x["id"] == it["id"]:
                    x.update(kw)
            mw.jsave(mw.ITEMS, d)


def main():
    set_state(status="starting", msg="메신저 여는 중…")
    rc = mw.room_conf(ROOM)
    threading.Thread(target=lambda: mw.load_docs(rc, log), daemon=True).start()
    with im._pw()() as pw:
        ctx = im._ctx(pw, True)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(im.TALK, wait_until="commit", timeout=60000)
        except Exception:  # noqa: BLE001
            pass
        try:
            page.wait_for_selector("li.item_chat, #j_password", timeout=40000)
        except Exception:  # noqa: BLE001
            pass
        r = works_login.try_login(page)
        log("login:", r)
        try:
            page.wait_for_selector("li.item_chat", timeout=40000)
        except Exception:  # noqa: BLE001
            set_state(status="error", error="메신저 로그인이 안 됩니다. 업무봇 '직원 커뮤니케이션'의 메신저 로그인(비밀번호 저장)을 확인해 주세요.")
            return
        time.sleep(2)
        room = None
        for _ in range(20):
            for x in page.evaluate(im.LIST):
                if norm(x["name"]) == norm(ROOM):
                    room = x
                    break
                if not room and norm(ROOM) in norm(x["name"]):
                    room = room or dict(x, partial=True)
            if room and not room.get("partial"):
                break
            page.evaluate("() => { const s = document.querySelector('.chat_rooms_scroll'); if (s) s.scrollTop += s.clientHeight; }")
            time.sleep(0.6)
        if not room:
            set_state(status="error", error=f"'{ROOM}' 대화방을 찾지 못했습니다. 메신저에 보이는 방 이름 그대로 적어 주세요.")
            return
        page.evaluate("() => { const s = document.querySelector('.chat_rooms_scroll'); if (s) s.scrollTop = 0; }")

        def open_room():
            for _ in range(20):
                li = page.query_selector(f'li.item_chat[data-key="{room["key"]}"]')
                if li:
                    li.scroll_into_view_if_needed()
                    li.click()
                    time.sleep(1.5)
                    return page.evaluate(im.READ_ROOM) or []
                page.evaluate("() => { const s = document.querySelector('.chat_rooms_scroll'); if (s) s.scrollTop += s.clientHeight; }")
                time.sleep(0.5)
            return None

        ms = open_room() or []
        today0 = time.strftime("%Y-%m-%d")
        for _ in range(15):  # 오늘 대화가 처음부터 다 보이게 위로 넘겨 읽기
            first = next((m["day"] for m in ms if m.get("day")), "")
            if not ms or (first and first < today0):
                break
            n0 = len(ms)
            page.evaluate("() => { const v = document.querySelector('.chat_view'); let s = v; while (s && s.scrollHeight <= s.clientHeight) s = s.parentElement; if (s) s.scrollTop = 0; }")
            time.sleep(1.2)
            ms = page.evaluate(im.READ_ROOM) or ms
            if len(ms) <= n0:
                break
        seen = {mkey(m) for m in ms}
        # 지난 대화 30개는 참고용으로, 마지막 내 답 뒤에 온 남의 메시지는 바로 분석 대상으로
        last_me = max((i for i, m in enumerate(ms) if m.get("who") == "@ME"), default=-1)
        today = time.strftime("%Y-%m-%d")
        before = ms[:last_me + 1]
        hist, pending = [m for m in before if m.get("day") == today] or before[-30:], ms[last_me + 1:]
        hist = hist if len(hist) >= 30 else before[-max(30, len(hist)):]
        with LOCK:
            d = {"room": room["name"], "items": []}
            for m in hist:
                mine = m.get("who") == "@ME"
                who = mw.ME if mine else (m.get("who") or "")
                last = d["items"][-1] if d["items"] else None
                msg = {"day": m.get("day", ""), "tm": m.get("tm", ""), "text": m.get("text", "")}
                if last and last["who"] == who:
                    last["msgs"].append(msg)
                else:
                    d["items"].append({"id": uuid.uuid4().hex[:8], "kind": "me" if mine else "in", "who": who, "msgs": [msg], "old": True})
            mw.jsave(mw.ITEMS, d)
        if pending:
            add_messages(pending)
        set_state(status="running", room=room["name"], room_key=room["key"], members=room.get("num", ""), msg="", error="",
                  ends=time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + MINUTES * 60)))
        log("감시 시작:", room["name"])
        threading.Thread(target=analyze_due, daemon=True).start()

        end = time.time() + MINUTES * 60
        next_read = 0
        while time.time() < end:
            # 1) 보내기 요청
            for f in sorted(os.listdir(mw.OUTBOX)) if os.path.isdir(mw.OUTBOX) else []:
                if not f.endswith(".req.json"):
                    continue
                req = mw.jload(os.path.join(mw.OUTBOX, f), {})
                os.remove(os.path.join(mw.OUTBOX, f))
                ok, why = send_text(page, open_room, req.get("text", ""))
                log("보내기:", ok, why)
                if ok and req.get("item"):
                    with LOCK:
                        mw.update_item(req["item"], sent={"at": mw.now(), "text": req["text"]})
                mw.jsave(os.path.join(mw.OUTBOX, req["id"] + ".done.json"), {"ok": ok, "why": why})
                next_read = 0
            # 2) 새 메시지 읽기
            if time.time() >= next_read:
                next_read = time.time() + READ_EVERY
                try:
                    ms = page.evaluate(im.READ_ROOM)
                    if ms is None:
                        ms = open_room() or []
                except Exception:  # noqa: BLE001
                    ms = open_room() or []
                new = [m for m in ms if mkey(m) not in seen]
                for m in new:
                    seen.add(mkey(m))
                if new:
                    log("새 메시지", len(new))
                    add_messages(new)
                set_state(status="running")
            time.sleep(2)
        set_state(status="stopped", ended=mw.now(), msg=f"{MINUTES}분이 지나 감시를 마쳤습니다")
        ctx.close()


def send_text(page, open_room, text):
    try:
        if open_room() is None:
            return False, "대화방을 다시 열지 못함"
        box = page.wait_for_selector("#message-input", timeout=15000)
        box.click()
        lines = text.strip().split("\n")
        for i, line in enumerate(lines):
            if line:
                page.keyboard.insert_text(line)
            if i < len(lines) - 1:
                page.keyboard.press("Shift+Enter")
        time.sleep(0.5)
        page.keyboard.press("Enter")
        time.sleep(2.5)
        left = (page.query_selector("#message-input").inner_text() or "").strip()
        if left:
            return False, "입력창에 글이 남아 있음 (전송 실패)"
        return True, ""
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:200]


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        log(traceback.format_exc())
        msg = str(e)
        if "lock" in msg.lower() or "already" in msg.lower() or "이미 열려" in msg:
            msg = "메신저 브라우저를 다른 작업(아침·수시 갱신, 메일·메신저 확인 등)이 쓰고 있습니다. 잠시 뒤 다시 시작해 주세요."
        set_state(status="error", error=msg[:300])
