#!/usr/bin/env python3
"""팀 휴가 캘린더 — 자동 실행기. Windows 작업 스케줄러 'WorkBotTeamLeave' 가 평일 설정 시각에 실행한다.
(11/30) 팀 캘린더에 새로 등록한 일정이 있으면 윈도우 알림 + 내 메일로 알린다."""
import base64
import datetime as dt
import json, os, subprocess, sys
from email.mime.text import MIMEText

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import team_leave as tl  # noqa: E402

GMAIL_CFG = os.path.join(os.path.expanduser("~"), ".config", "claude-daily", "gmail.json")
NOWIN = 0x08000000 if os.name == "nt" else 0


def log(msg):
    os.makedirs(tl.DIR, exist_ok=True)
    with open(tl.LOG, "a", encoding="utf-8") as f:
        f.write(f"{dt.datetime.now(tl.KST):%Y-%m-%d %H:%M:%S} {msg}\n")


def toast(title, body):
    """윈도우 알림(오른쪽 아래). 실패해도 메일은 나간다."""
    esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("'", "''")
    ps = ("[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
          "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null;"
          f"$x = New-Object Windows.Data.Xml.Dom.XmlDocument; $x.LoadXml('<toast><visual><binding template=\"ToastGeneric\"><text>{esc(title)}</text><text>{esc(body)}</text></binding></visual></toast>');"
          "$id = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
          "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show([Windows.UI.Notifications.ToastNotification]::new($x))")
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True, creationflags=NOWIN, timeout=30)


def mail(subject, body):
    import requests
    c = json.load(open(GMAIL_CFG, encoding="utf-8"))
    tok = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": c["client_id"], "client_secret": c["client_secret"],
        "refresh_token": c["refresh_token"], "grant_type": "refresh_token"}, timeout=30).json()["access_token"]
    m = MIMEText(body, "plain", "utf-8")
    m["To"], m["Subject"] = c["to"], subject
    r = requests.post("https://gmail.googleapis.com/gmail/v1/users/me/messages/send", timeout=30,
                      headers={"Authorization": "Bearer " + tok},
                      json={"raw": base64.urlsafe_b64encode(m.as_bytes()).decode()})
    r.raise_for_status()


def notify(r):
    cal = tl.config().get("calendar", "IoT기획팀")
    day = dt.date.fromisoformat(r["date"])
    titles = r["added"]
    subject = f"[IoT업무봇] 팀 휴가 캘린더 등록 {len(titles)}건 ({day:%m/%d})"
    body = (f"메신저 상태를 보고 '{cal}' 공유 캘린더에 {day:%Y-%m-%d} 종일 일정으로 새로 등록했습니다.\n\n"
            + "\n".join(f"- {t}" for t in titles)
            + "\n\n(자동 실행: 작업 스케줄러 WorkBotTeamLeave · 잘못 등록됐으면 캘린더에서 지워 주세요)")
    for name, fn in (("윈도우 알림", lambda: toast(subject, ", ".join(titles))), ("메일", lambda: mail(subject, body))):
        try:
            fn()
            log(f"알림 보냄: {name}")
        except Exception as e:  # noqa: BLE001
            log(f"알림 실패({name}): {e!r}")


if __name__ == "__main__":
    try:
        r = tl.check(log=log, auto_login=False)  # 자동 실행 중엔 로그인 창을 띄우지 않음
        log(f"완료: 새로 등록 {len(r['added'])}건, 실패 {len(r['errors'])}건")
        if r["added"]:
            notify(r)
    except tl.BotError as e:
        log(f"오류: {e}")
    except Exception as e:  # noqa: BLE001
        log(f"예상 못한 오류: {e!r}")
