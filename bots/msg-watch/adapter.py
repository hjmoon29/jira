#!/usr/bin/env python3
# IoT업무봇 ↔ msgwatch.py 연결. 입력: argv[1]=기능, stdin=화면 입력(JSON) / 출력: JSON
import json, os, re, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import msgwatch as mw  # noqa: E402


def out(**kw):
    print(json.dumps(kw, ensure_ascii=False))
    sys.exit(0)


def view(**kw):
    out(ok=True, view="msgwatch", data=mw.board(), **kw)


def main(act, q):
    try:
        if act == "board":
            view(quiet=True)
        if act == "start":
            docs = [x.strip() for x in re.split(r"[\n,]+", q.get("docs") or "") if x.strip()] or None
            minutes = int(re.sub(r"\D", "", str(q.get("minutes") or "240")) or 240)
            mw.start(q.get("room", ""), minutes, docs, q.get("notes") or None)
            view(summary=f"'{q.get('room')}' 방 지켜보기 시작 ({minutes}분)")
        if act == "stop":
            mw.stop()
            view(summary="지켜보기 멈춤")
        if act == "send":
            mw.send(q.get("id", ""), q.get("text", ""))
            view(summary="메신저로 보냄")
        if act == "redraft":
            mw.update_item(q.get("id", ""), status="redo", hint=q.get("hint", ""), draft="", meaning="")
            view(quiet=True)
        if act == "dismiss":
            mw.update_item(q.get("id", ""), dismissed=q.get("v", True) in (True, "true"))
            view(quiet=True)
        if act == "summary":
            s = mw.summarize()
            view(summary=f"논의 정리 {len(s.get('rows', []))}건 · 워드 저장")
        out(ok=False, text="알 수 없는 기능")
    except mw.BotError as e:
        out(ok=False, view="msgwatch", data=mw.board(), text=str(e))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "board", json.loads(sys.stdin.read() or "{}"))
