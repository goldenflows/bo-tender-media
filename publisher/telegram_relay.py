"""텔레그램 업데이트(승인 버튼·수정 글)를 받아 비공개 공장 워크플로(tg-update)로 넘긴다. 표준 라이브러리만 사용."""
import json
import os
import urllib.parse
import urllib.request

TG = os.environ["TELEGRAM_TOKEN"]
GH = os.environ["FACTORY_TOKEN"]
REPO = os.environ["FACTORY_REPO"]


def tg(method, **data):
    req = urllib.request.Request(f"https://api.telegram.org/bot{TG}/{method}", urllib.parse.urlencode(data).encode())
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["result"]


def gh(method, path, body=None):
    req = urllib.request.Request(f"https://api.github.com{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {GH}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read()
        return json.loads(raw) if raw else {}


ups = tg("getUpdates", timeout=0, allowed_updates=json.dumps(["message", "callback_query"]))
if not ups:
    print("새 업데이트 없음")
    raise SystemExit(0)
# 대기 중인(아직 시작 안 한) 공장 실행이 있으면 이번엔 넘기지 않는다: 대기열은 하나만 남기 때문에 먼저 온 것이 사라질 수 있다.
q = gh("GET", f"/repos/{REPO}/actions/workflows/factory.yml/runs?status=queued&per_page=5")
if q.get("total_count", 0) > 0:
    print("공장 대기열이 차 있어 다음 회차에 넘김")
    raise SystemExit(0)
gh("POST", f"/repos/{REPO}/actions/workflows/factory.yml/dispatches",
   {"ref": "main", "inputs": {"cmd": "tg-update", "update": json.dumps(ups, ensure_ascii=False)}})
for u in ups:  # 버튼 로딩 표시를 바로 꺼 준다
    cb = u.get("callback_query")
    if cb:
        try:
            tg("answerCallbackQuery", callback_query_id=cb["id"], text="접수했어요. 1~3분 안에 결과를 보내 드려요.")
        except Exception:
            pass
tg("getUpdates", offset=max(u["update_id"] for u in ups) + 1, timeout=0)  # 넘겼으니 확정(다시 오지 않음)
print(f"{len(ups)}건 넘김")
