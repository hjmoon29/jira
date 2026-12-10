#!/usr/bin/env python3
"""네이버웍스 메신저 '나와의 대화'(내 이름 대화방)에 알림 글 쓰기 — 업무봇 공용

- 공식 봇(관리자 승인)이 없어서, 업무봇 메신저 브라우저(~/.playwright-works-profile)로 내 대화방에 직접 쓴다
- 로그인이 풀려 있으면 저장된 비밀번호로 자동 로그인(works_login). 그래도 안 되면 실패로 돌려줌(메일은 따로 감)
- 메신저 브라우저를 다른 작업(아침 루틴 등)이 쓰고 있으면 잠깐 기다렸다 다시 시도
사용: send_self("첫 줄\n둘째 줄") → (True, "") / (False, 이유)
"""
import os, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "intimacy"))
SELF_KEY = "93346586"  # '문효준 님[IoT기획팀/팀원]' 대화방 목록 키 (못 찾으면 이름으로 찾음)
SELF_NAME = "문효준 님[IoT기획팀"


def _find_room(page):
    li = page.query_selector(f'li.item_chat[data-key="{SELF_KEY}"]')
    if li:
        return li
    for _ in range(15):  # 목록을 내려 가며 이름으로 찾기
        for x in page.query_selector_all("li.item_chat"):
            nm = (x.query_selector(".name") or x).text_content() or ""
            if nm.strip().startswith(SELF_NAME):
                return x
        page.evaluate("() => { const s = document.querySelector('.chat_rooms_scroll'); if (s) s.scrollTop += s.clientHeight; }")
        time.sleep(0.6)
    return None


def _send_once(text):
    import intimacy as im
    import works_login
    with im._pw()() as p:
        ctx = im._ctx(p, True)  # 화면 밖 창
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                page.goto(im.TALK, wait_until="commit", timeout=60000)
            except Exception:  # noqa: BLE001
                pass
            def has_list():
                try:
                    return bool(page.query_selector("li.item_chat"))
                except Exception:  # noqa: BLE001  로그인 화면으로 넘어가는 중
                    return False
            for _ in range(12):
                if has_list():
                    break
                time.sleep(1)
            if not has_list():
                time.sleep(2)
                r = works_login.try_login(page)
                if r != "ok":
                    return False, f"메신저 로그인 안 됨 ({r})"
            page.wait_for_selector("li.item_chat", timeout=60000)
            li = _find_room(page)
            if not li:
                return False, "내 대화방을 찾지 못함"
            li.scroll_into_view_if_needed()
            li.click()
            box = page.wait_for_selector("#message-input", timeout=20000)
            time.sleep(1)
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
            shown = page.evaluate("t => (document.querySelector('.chat_view') || document.body).innerText.includes(t)", lines[0][:40])
            return (True, "") if shown else (False, "보낸 글이 대화창에 안 보임")
        finally:
            ctx.close()


def send_self(text, tries=4, wait=45):
    why = ""
    for i in range(tries):
        try:
            return _send_once(text)
        except Exception as e:  # noqa: BLE001  메신저 브라우저 사용 중(잠금) 등
            why = str(e)[:200]
            if "이미 열려" not in why and "lock" not in why.lower():
                return False, why
            time.sleep(wait)
    return False, why or "메신저 브라우저가 계속 사용 중"


if __name__ == "__main__":
    print(send_self(sys.argv[1] if len(sys.argv) > 1 else "[IoT업무봇] 메신저 알림 시험입니다."))
