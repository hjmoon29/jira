#!/usr/bin/env python3
# IoT업무봇 ↔ inbox.py 연결. 입력: argv[1]=기능, stdin=화면 입력(JSON) / 출력: JSON
import json, os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import inbox as ib  # noqa: E402


def out(**kw):
    print(json.dumps(kw, ensure_ascii=False))
    sys.exit(0)


def view(**kw):
    out(ok=True, view="inbox", data=ib.board(), **kw)


def main(action, q):
    try:
        if action == "board":
            view(quiet=True)
        if action == "refresh":
            srcs = q.get("sources") or ["메일", "메신저"]
            if isinstance(srcs, str):
                srcs = [srcs]
            srcs = [{"메일": "mail", "메신저": "msg"}.get(s, s) for s in srcs]
            log = []
            n, errs = ib.refresh(srcs, q.get("fresh_msg", True) in (True, "true"), log=log.append)
            c = ib.board()["counts"]
            view(text="\n".join(log + errs), summary=f"새 소식 {n}건 · 답장 필요 {c['reply']} · 할 일 {c['todo']}" + (f" · 실패 {len(errs)}" if errs else ""))
        if action == "done":
            ib.set_done(q.get("id"), q.get("done", True) in (True, "true"))
            view(quiet=True)
        if action == "read":
            ib.mark_read(q.get("id"))
            view(quiet=True)
        if action == "task":
            ib.to_task(q.get("id"))
            view(quiet=True, summary="내 할 일에 넣었습니다")
        if action == "draft":
            ib.reply_draft(q.get("id"))
            view(quiet=True)
        out(ok=False, text="알 수 없는 기능")
    except ib.BotError as e:
        out(ok=False, text=str(e))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "", json.loads(sys.stdin.read() or "{}"))
