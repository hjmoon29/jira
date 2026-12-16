#!/usr/bin/env python3
# IoT업무봇 ↔ reminders.py 연결. 입력: argv[1]=기능, stdin=화면 입력(JSON) / 출력: JSON
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import reminders as rm  # noqa: E402


def out(**kw):
    print(json.dumps(kw, ensure_ascii=False))
    sys.exit(0)


def show(msg="", ok=True, summary=None, quiet=False):
    data = rm.view()
    data["msg"] = msg
    data["msg_ok"] = ok
    out(ok=True, view="reminders", data=data, summary=summary or msg, quiet=quiet)


def main():
    act = sys.argv[1] if len(sys.argv) > 1 else "list"
    try:
        q = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        q = {}
    try:
        if act == "list":
            n = len(rm.load())
            show(quiet=True, summary=f"예정 알림 {n}건")
        elif act == "add":
            item, note = rm.add(q)
            show(f"예약했습니다: {item['title']} — 다음 발송 {item['next']}" + (f" · {note}" if note else ""),
                 summary=f"알림 예약: {item['title']} ({item['next']})")
        elif act == "delete":
            item = rm.delete(q.get("id", ""))
            show(f"삭제했습니다: {item['title']}", summary=f"알림 삭제: {item['title']}")
        elif act == "send_now":
            item, res = rm.send_now(q.get("id", ""))
            show(f"지금 보냈습니다: {item['title']} — {res}", ok="실패" not in res, summary=f"알림 지금 보냄: {item['title']}")
        elif act == "set_auto":
            on = bool(q.get("on"))
            rm.set_auto(q.get("task", ""), on)
            show(f"{q.get('task')} {'켰습니다' if on else '껐습니다'}", summary=f"정기 알림 {'켬' if on else '끔'}: {q.get('task')}")
        elif act == "delete_legacy":
            rm.delete_legacy(q.get("task", ""))
            show(f"예전 알림 작업을 지웠습니다: {q.get('task')}", summary=f"예전 알림 작업 삭제: {q.get('task')}")
        else:
            out(ok=False, text=f"모르는 기능: {act}")
    except rm.BotError as e:
        if act in ("list",):
            out(ok=False, text=str(e))
        show(str(e), ok=False, summary=str(e))


if __name__ == "__main__":
    main()
