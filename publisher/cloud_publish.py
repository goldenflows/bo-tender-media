#!/usr/bin/env python3
"""Cloud publisher (runs in GitHub Actions every 5 minutes; Python standard library only).

The Mac hands over an approved post as jobs/<run_id>/job.json + the exact approved JPEGs.
At the scheduled time this script publishes the carousel to Instagram and writes
jobs/<run_id>/result.json, which the Mac reads back into its ledger.

Secrets come only from environment variables (GitHub Actions secrets) and are sent in the
Authorization header, never in URLs, so they cannot appear in logs.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

GRAPH = "https://graph.facebook.com/v27.0"
JOBS = Path("jobs")
TOKEN = os.environ.get("META_TOKEN", "")
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
WAIT_LIMIT = 5 * 3600  # one Actions job may run 6h at most
EXPIRE_AFTER = timedelta(hours=20)  # containers / approvals are not meant to live longer


class Fail(Exception):
    pass


def graph(method: str, path: str, **params) -> dict:
    data = None
    url = f"{GRAPH}/{path}"
    if method == "GET":
        url += "?" + urllib.parse.urlencode(params)
    else:
        data = urllib.parse.urlencode(params).encode()
    last = None
    for attempt in range(5):
        req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": f"Bearer {TOKEN}"})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")[:400]
            if e.code >= 500 and method == "GET":
                last = f"HTTP {e.code} {body}"
            else:
                raise Fail(f"{path.split('/')[-1]}: HTTP {e.code} {body}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            last = str(e)
            if method != "GET":  # a write may have reached Meta: never resend blindly
                raise Fail(f"network error during {path.split('/')[-1]}: {last}") from None
        time.sleep(10 * (attempt + 1))
    raise Fail(f"network error: {last}")


def telegram(text: str) -> None:
    if not (TG_TOKEN and TG_CHAT):
        return
    try:
        data = urllib.parse.urlencode({"chat_id": TG_CHAT, "text": text, "disable_web_page_preview": "true"}).encode()
        urllib.request.urlopen(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data=data, timeout=30)
    except Exception:
        pass


def existing_post(ig: str, marker: str) -> dict | None:
    data = graph("GET", f"{ig}/media", fields="id,caption,permalink,timestamp", limit="15")
    return next((m for m in data.get("data", []) if marker in (m.get("caption") or "")), None)


def save(job_dir: Path, name: str, obj: dict) -> None:
    (job_dir / name).write_text(json.dumps(obj, ensure_ascii=False, indent=1), "utf-8")


def publish(job_dir: Path, job: dict) -> dict:
    ig = job["ig_user_id"]
    marker = job["caption"][:80]
    state_file = job_dir / "state.json"
    state = json.loads(state_file.read_text("utf-8")) if state_file.exists() else {}
    # idempotency: an earlier run may already have published or built the container
    found = existing_post(ig, marker)
    if found:
        return found
    container = state.get("container_id")
    if container:
        status = graph("GET", container, fields="status_code").get("status_code", "")
        if status in ("ERROR", "EXPIRED"):
            container = None
    if not container and job.get("video"):
        container = upload_reel(job_dir, job)
        save(job_dir, "state.json", {"container_id": container})
    elif not container:
        children = [graph("POST", f"{ig}/media", image_url=u, is_carousel_item="true")["id"] for u in job["images"]]
        container = graph("POST", f"{ig}/media", media_type="CAROUSEL", children=",".join(children),
                          caption=job["caption"])["id"]
        save(job_dir, "state.json", {"container_id": container})
    for _ in range(40):
        status = graph("GET", container, fields="status_code").get("status_code", "")
        if status in ("FINISHED", "PUBLISHED"):
            break
        if status in ("ERROR", "EXPIRED"):
            save(job_dir, "state.json", {})
            raise Fail(f"Instagram이 이미지를 처리하지 못했습니다 (상태 {status})")
        time.sleep(15)
    else:
        raise Fail("Instagram 이미지 처리 시간이 초과됐습니다")
    if status != "PUBLISHED":
        media_id = graph("POST", f"{ig}/media_publish", creation_id=container)["id"]
    else:
        media_id = (existing_post(ig, marker) or {}).get("id")
        if not media_id:
            raise Fail("게시 상태를 확인하지 못했습니다")
    return graph("GET", media_id, fields="id,permalink,timestamp")


def upload_reel(job_dir: Path, job: dict) -> str:
    """REELS container + resumable upload of the video file itself; the thumbnail is the cover."""
    c = graph("POST", f"{job['ig_user_id']}/media", media_type="REELS", upload_type="resumable",
              caption=job["caption"], cover_url=job["images"][0],
              share_to_feed="false" if job.get("share_to_feed") is False else "true")
    data = (job_dir / job["video"]).read_bytes()
    url = c.get("uri") or f"https://rupload.facebook.com/ig-api-upload/v27.0/{c['id']}"
    req = urllib.request.Request(url, data=data, method="POST", headers={
        "Authorization": f"OAuth {TOKEN}", "offset": "0", "file_size": str(len(data))})
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            r.read()
    except urllib.error.HTTPError as e:
        raise Fail(f"video upload: HTTP {e.code} {e.read().decode(errors='replace')[:300]}") from None
    except (urllib.error.URLError, TimeoutError) as e:
        raise Fail(f"network error during video upload: {e}") from None
    return c["id"]


def git_sync(message: str | None = None) -> None:
    """Pull new jobs; with a message, also commit and push results at once (so a post is never repeated)."""
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    run = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True)
    if message:
        run("config", "user.name", "publisher-bot")
        run("config", "user.email", "publisher-bot@users.noreply.github.com")
        run("add", "jobs")
        run("commit", "-m", message)
    for _ in range(3):
        if run("pull", "--rebase", "--autostash", "-q").returncode == 0 and (not message or run("push", "-q").returncode == 0):
            return
        time.sleep(5)
    print("git sync failed")


def process(now: datetime) -> list[datetime]:
    """Publish everything that is due. Returns the times of the jobs still waiting."""
    waiting: list[datetime] = []
    for job_file in sorted(JOBS.glob("*/job.json")):
        job_dir = job_file.parent
        if (job_dir / "result.json").exists():
            continue
        job = json.loads(job_file.read_text("utf-8"))
        when = datetime.fromisoformat(job["scheduled_at"])
        retry = datetime.fromisoformat(job["_retry_at"]) if job.get("_retry_at") else when
        if now < max(when, retry):
            waiting.append(max(when, retry))
            continue
        if now - when > EXPIRE_AFTER:
            save(job_dir, "result.json", {"ok": False, "error": "예약 시각이 너무 지나 게시하지 않았습니다", "at": now.isoformat()})
            git_sync(f"expired {job_dir.name}")
            telegram(f"⚠️ 예약 시각이 너무 지나 게시하지 않았어요 ({job_dir.name}). 다시 승인해 주세요.")
            continue
        attempts = int(job.get("_attempts", 0)) + 1
        try:
            info = publish(job_dir, job)
            if job.get("first_comment") and info.get("id"):
                try:  # 첫 댓글 실패는 게시 실패로 치지 않는다
                    graph("POST", f"{info['id']}/comments", message=job["first_comment"])
                except Exception as exc:
                    print(f"{job_dir.name}: first comment failed: {exc}")
            save(job_dir, "result.json", {"ok": True, "media_id": info.get("id"), "permalink": info.get("permalink"),
                                          "timestamp": info.get("timestamp"), "at": now.isoformat()})
            git_sync(f"published {job_dir.name}")
            late = int((now - when).total_seconds() // 60)
            telegram(f"✅ 인스타그램 게시 완료: {info.get('permalink')}" + (f"\n(예정보다 {late}분 늦음)" if late > 15 else ""))
            print(f"{job_dir.name}: published {info.get('permalink')}")
        except Fail as exc:
            print(f"{job_dir.name}: attempt {attempts} failed: {exc}")
            job["_attempts"] = attempts
            job["_retry_at"] = (now + timedelta(minutes=5)).isoformat()
            save(job_dir, "job.json", job)
            if attempts >= 4:
                save(job_dir, "result.json", {"ok": False, "error": str(exc)[:500], "at": now.isoformat()})
                telegram(f"❌ 인스타그램 게시 실패 ({job_dir.name}): {str(exc)[:300]}")
            else:
                waiting.append(now + timedelta(minutes=5))
                if attempts == 2:
                    telegram(f"⏳ 게시가 잠깐 지연되고 있어요. 5분마다 다시 시도합니다. ({str(exc)[:150]})")
            git_sync(f"attempt {attempts} {job_dir.name}")
    return waiting


def main() -> int:
    """Stay alive until every approved post is out: GitHub's cron is often hours late, so it can't be the clock."""
    if not TOKEN:
        print("META_TOKEN secret is missing")
        return 1
    stop = time.monotonic() + WAIT_LIMIT
    announced = None
    while True:
        git_sync()
        waiting = process(datetime.now(timezone.utc))
        if not waiting:
            return 0
        nxt = min(waiting)
        if nxt != announced:
            print(f"waiting until {nxt.isoformat()}", flush=True)
            announced = nxt
        if time.monotonic() >= stop:
            if out := os.environ.get("GITHUB_OUTPUT"):
                with open(out, "a") as fh:
                    fh.write("again=1\n")  # the workflow starts a fresh waiter
            return 0
        time.sleep(max(5, min(30, (nxt - datetime.now(timezone.utc)).total_seconds())))


if __name__ == "__main__":
    sys.exit(main())
