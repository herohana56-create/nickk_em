#!/usr/bin/env python3
"""Opt-in, text-only Threads publisher. Python 3.11+, standard library only."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

UTC = timezone.utc
ACCOUNT = "nickkem_vl"
API = "https://graph.threads.com"
ACTIVE = ("READY", "CREATED", "VERIFYING")


class Problem(Exception):
    """A safe-to-print failure, never containing credentials or HTTP bodies."""


def now_utc():
    return datetime.now(UTC)


def stamp(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError
        return result.astimezone(UTC)
    except (ValueError, TypeError, AttributeError):
        raise Problem("Expected an ISO date with an explicit timezone") from None


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def write_private(path, data):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def credentials(path, clock=now_utc):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise Problem("Credentials file missing (run connect on the executor)")
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise Problem("Credentials must belong to this user and have mode 0600")
    try:
        data = json.loads(path.read_text())
        if not data["access_token"] or data["account"] != ACCOUNT or not str(data["user_id"]).isdigit():
            raise ValueError
        if stamp(data["expires_at"]) <= clock() + timedelta(days=1):
            raise Problem("Token expires within 24 hours: refresh or reconnect")
        return data
    except (KeyError, ValueError, TypeError):
        raise Problem("Invalid credentials file") from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward a credential-bearing request to another host.


class Meta:
    def __init__(self, token):
        self.token = token
        self.opener = urllib.request.build_opener(NoRedirect())

    def request(self, method, path, **params):
        params["access_token"] = self.token
        encoded = urllib.parse.urlencode(params).encode()
        url = API + path
        body = encoded if method == "POST" else None
        if method == "GET":
            url += "?" + encoded.decode()
        request = urllib.request.Request(url, data=body, method=method)
        try:
            with self.opener.open(request, timeout=25) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            # Do not include raw server messages, request URLs, or tracebacks.
            raise Problem(f"Meta HTTP {exc.code}; inspect the Meta dashboard") from None
        except (OSError, ValueError, urllib.error.URLError):
            raise Problem("Meta request outcome unavailable (network or invalid response)") from None
        if not isinstance(result, dict) or "error" in result:
            raise Problem("Meta returned an API error; inspect the Meta dashboard")
        return result

    def identity(self):
        return self.request("GET", "/v1.0/me", fields="id,username")

    def quota(self, user_id):
        data = self.request("GET", f"/v1.0/{user_id}/threads_publishing_limit", fields="quota_usage,config")
        try:
            item = data["data"][0]
            return int(item["config"]["quota_total"]) - int(item["quota_usage"])
        except (KeyError, IndexError, TypeError, ValueError):
            raise Problem("Missing publishing quota; publishing blocked") from None

    def create(self, user_id, text):
        return self.request("POST", f"/v1.0/{user_id}/threads", media_type="TEXT", text=text)

    def container(self, container_id):
        return self.request("GET", f"/v1.0/{container_id}", fields="status,error_message")

    def publish(self, user_id, container_id):
        return self.request("POST", f"/v1.0/{user_id}/threads_publish", creation_id=container_id)

    def post(self, remote_id):
        return self.request("GET", f"/v1.0/{remote_id}", fields="id,username,text,permalink,timestamp,media_type,owner")


class Queue:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=15)
        os.chmod(self.path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS posts (
                id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,
                payload TEXT NOT NULL, status TEXT NOT NULL,
                container_id TEXT, remote_id TEXT, url TEXT, error TEXT,
                polls INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, at TEXT NOT NULL, post_id TEXT,
                status TEXT NOT NULL, detail TEXT NOT NULL
            );
        """)

    def close(self):
        self.db.close()

    @contextmanager
    def lock(self):
        with open(str(self.path) + ".lock", "a") as handle:
            os.chmod(handle.name, 0o600)
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Problem("Another queue command is running") from None
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def rows(self):
        return self.db.execute("SELECT * FROM posts ORDER BY id").fetchall()

    def get(self, post_id):
        row = self.db.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        if row is None:
            raise Problem("Unknown queue ID")
        return row

    def change(self, post_id, status, detail="", **fields):
        if set(fields) - {"container_id", "remote_id", "url", "error", "polls"}:
            raise Problem("Unknown queue field")
        with self.db:
            assignment = ",".join(["status=?"] + [key + "=?" for key in fields])
            self.db.execute(f"UPDATE posts SET {assignment} WHERE id=?", [status, *fields.values(), post_id])
            self.db.execute("INSERT INTO events(at,post_id,status,detail) VALUES(?,?,?,?)", (now_utc().isoformat(), post_id, status, detail))

    def import_review(self, path, clock=now_utc):
        package = json.loads(Path(path).read_text())
        if package["account"] != ACCOUNT or package["timezone"] != "Asia/Vladivostok":
            raise Problem("Unexpected package account or timezone")
        prepared = []
        for day in package["days"]:
            for post in day["posts"]:
                proposal, approval = post["proposal"], post["approval"]
                if not all(approval.get(k) is True for k in ("approved_by_user", "text_approved", "media_approved", "publication_time_approved")):
                    raise Problem("Import requires explicit recorded approval of text, media, profile and time")
                if (proposal["account"] != ACCOUNT or approval["approved_text"] != proposal["text"]
                        or approval["approved_text_version"] != post["version"]):
                    raise Problem("Approved text/version/profile mismatch")
                text = proposal["text"]
                # Conservative API limit including multibyte characters; never edit approved text.
                if proposal["media"] or not text.strip() or len(text.encode("utf-8")) > 500:
                    raise Problem("This executor supports text only, conservatively capped at 500 UTF-8 bytes")
                when = stamp(proposal["publish_at"])
                if when.astimezone(ZoneInfo("Asia/Vladivostok")).date().isoformat() != day["date"]:
                    raise Problem("Review day and publication date differ")
                external = post.get("execution", {})
                payload = {"account": ACCOUNT, "text": text, "media": [], "publish_at": proposal["publish_at"],
                           "version": post["version"], "approval": approval, "external": external}
                key = f'{package["package_id"]}:{post["display_number"]}'
                fingerprint = digest({"account": ACCOUNT, "text": text, "media": [], "publish_at": proposal["publish_at"]})
                state = "STAGED"
                if external.get("published") is True or post["status"] == "PUBLISHED":
                    state = "PUBLISHED_EXTERNAL"
                elif when <= clock():
                    state = "EXPIRED"
                elif external.get("metricool_post_id"):
                    state = "EXTERNAL_QUEUE"
                prepared.append((key, fingerprint, payload, state))
        with self.db:
            for key, fingerprint, payload, state in prepared:
                old = self.db.execute("SELECT * FROM posts WHERE id=?", (key,)).fetchone()
                if old:
                    if old["fingerprint"] != fingerprint:
                        raise Problem("Imported content is immutable; review changed content separately")
                    continue  # Never re-arm a completed, failed or uncertain record on import.
                if self.db.execute("SELECT 1 FROM posts WHERE fingerprint=?", (fingerprint,)).fetchone():
                    raise Problem("Duplicate content/account/time under another queue ID")
                self.db.execute("INSERT INTO posts(id,fingerprint,payload,status) VALUES(?,?,?,?)", (key, fingerprint, json.dumps(payload, ensure_ascii=False), state))
        return len(prepared)

    def activate(self, post_id, fingerprint, release_reference="", clock=now_utc):
        row = self.get(post_id)
        payload = json.loads(row["payload"])
        if row["status"] not in ("STAGED", "EXTERNAL_QUEUE") or row["fingerprint"] != fingerprint:
            raise Problem("Activation requires a staged post and its full matching fingerprint")
        if stamp(payload["publish_at"]) <= clock():
            raise Problem("Past times cannot be activated or automatically moved")
        if payload["external"].get("metricool_post_id") and not release_reference.strip():
            raise Problem("Cancel the Metricool record and supply the verified release reference first")
        self.change(post_id, "READY", "Operator activated approved snapshot; external release: " + release_reference)


def verify_identity(api, user_id):
    identity = api.identity()
    if identity.get("username") != ACCOUNT or str(identity.get("id")) != str(user_id):
        raise Problem("Token is not bound to the expected Threads account and user ID")


def verify_post(api, row, user_id):
    payload = json.loads(row["payload"])
    result = api.post(row["remote_id"])
    url = urllib.parse.urlparse(result.get("permalink", ""))
    owner = result.get("owner", {})
    if isinstance(owner, dict):
        owner = owner.get("id")
    if (str(result.get("id")) != row["remote_id"] or result.get("username") != ACCOUNT
            or str(owner) != str(user_id) or result.get("text") != payload["text"]
            or result.get("media_type") != "TEXT_POST" or url.scheme != "https"
            or url.hostname not in ("www.threads.com", "www.threads.net", "threads.com", "threads.net")
            or not url.path.startswith(f"/@{ACCOUNT}/post/")
            or abs((stamp(result.get("timestamp")) - stamp(payload["publish_at"])).total_seconds()) > 600):
        raise Problem("Published post does not match the approved snapshot")
    return result["permalink"]


def run_once(queue, api=None, user_id=None, live=False, enabled=False, clock=now_utc, max_late=180):
    if live and (not enabled or api is None or user_id is None):
        raise Problem("Live publishing is disabled or credentials are missing")
    if live:
        verify_identity(api, user_id)  # Before any remote write.
    report = []
    for initial in queue.rows():
        row = queue.get(initial["id"])
        key, state = row["id"], row["status"]
        payload = json.loads(row["payload"])
        if state not in (*ACTIVE, "CREATING", "PUBLISHING"):
            continue
        if not live:
            report.append({"id": key, "status": state, "publish_at": payload["publish_at"], "would_run": stamp(payload["publish_at"]) <= clock()})
            continue
        if state in ("CREATING", "PUBLISHING"):
            queue.change(key, "UNCERTAIN", "Previous process stopped during a write; no automatic retry")
            continue
        try:
            if state == "VERIFYING":
                queue.change(key, "PUBLISHED", url=verify_post(api, row, user_id), error=None)
                continue
            due = stamp(payload["publish_at"])
            # Prepare a container in the preceding minute; publish only once due.
            if due > clock() and (state != "READY" or due - clock() > timedelta(seconds=60)):
                continue
            if (clock() - due).total_seconds() > max_late:
                queue.change(key, "EXPIRED", "Late window exceeded; no catch-up publication")
                continue
            if api.quota(user_id) <= 0:
                raise Problem("Threads publishing quota exhausted")
            if state == "READY":
                queue.change(key, "CREATING")  # Commit before sending a write.
                container = api.create(user_id, payload["text"])
                if not str(container.get("id", "")).isdigit():
                    raise Problem("Create outcome is ambiguous")
                queue.change(key, "CREATED", container_id=str(container["id"]))
                continue  # Next minute: container status check before publishing.
            status = api.container(row["container_id"]).get("status")
            if status == "IN_PROGRESS" and row["polls"] < 4:
                queue.change(key, "CREATED", polls=row["polls"] + 1)
                continue
            if status == "PUBLISHED":
                queue.change(key, "UNCERTAIN", "Container already published; reconcile its remote post ID")
                continue
            if status != "FINISHED":
                raise Problem("Container is not ready or was already published; inspect before retrying")
            queue.change(key, "PUBLISHING")
            published = api.publish(user_id, row["container_id"])
            if not str(published.get("id", "")).isdigit():
                raise Problem("Publish outcome is ambiguous")
            queue.change(key, "VERIFYING", remote_id=str(published["id"]))
            row = queue.get(key)
            queue.change(key, "PUBLISHED", url=verify_post(api, row, user_id), error=None)
        except Problem as exc:
            current = queue.get(key)["status"]
            if current == "VERIFYING":
                queue.change(key, "VERIFYING", error=str(exc))  # Retry GET only.
            else:
                queue.change(key, "UNCERTAIN" if current in ("CREATING", "PUBLISHING") else "ERROR", error=str(exc))
    if live:
        report = [{"id": r["id"], "status": r["status"], "url": r["url"], "error": r["error"]}
                  for r in queue.rows() if r["status"] in ("PUBLISHED", "ERROR", "UNCERTAIN", "VERIFYING")]
    return report


def connect(path):
    if Path(path).exists():
        raise Problem("Credentials already exist; use refresh or choose a new private path")
    secret = getpass.getpass("Threads app secret (hidden): ")
    token = getpass.getpass("Unexpired short-lived Threads token (hidden): ")
    if not secret or not token:
        raise Problem("App secret and token are required")
    api = Meta(token)
    data = api.request("GET", "/access_token", grant_type="th_exchange_token", client_secret=secret)
    if not data.get("access_token") or int(data.get("expires_in", 0)) < 86400:
        raise Problem("No valid long-lived token returned")
    identity = Meta(data["access_token"]).identity()
    if identity.get("username") != ACCOUNT or not str(identity.get("id", "")).isdigit():
        raise Problem("Authorization is for a different account")
    write_private(path, {"account": ACCOUNT, "user_id": str(identity["id"]), "access_token": data["access_token"],
                         "expires_at": (now_utc() + timedelta(seconds=int(data["expires_in"]))).isoformat(),
                         "issued_at": now_utc().isoformat()})
    return {"connected_account": ACCOUNT, "publishing_enabled": False}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", default=str(Path.home() / ".local/state/nickkem-threads"))
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("import-review")
    p.add_argument("paths", nargs="+")
    sub.add_parser("status")
    sub.add_parser("connect")
    sub.add_parser("check")
    sub.add_parser("refresh")
    p = sub.add_parser("activate")
    p.add_argument("id")
    p.add_argument("--fingerprint", required=True)
    p.add_argument("--release-reference", default="")
    p = sub.add_parser("run-once")
    p.add_argument("--live", action="store_true")
    p = sub.add_parser("reconcile")
    p.add_argument("id")
    p.add_argument("--remote-id", required=True)
    args = parser.parse_args()
    state = Path(args.state).expanduser().resolve()
    queue = Queue(state / "queue.sqlite3")
    try:
        with queue.lock():
            cred_path = state / "credentials.json"
            output = None
            if args.command == "connect":
                output = connect(cred_path)
            elif args.command in ("check", "refresh", "reconcile") or (args.command == "run-once" and args.live):
                cred = credentials(cred_path)
                api = Meta(cred["access_token"])
                verify_identity(api, cred["user_id"])
                if args.command == "check":
                    output = {"account": ACCOUNT, "quota_remaining": api.quota(cred["user_id"]), "expires_at": cred["expires_at"], "publishing_enabled": os.environ.get("THREADS_PUBLISH_ENABLED") == "1"}
                elif args.command == "refresh":
                    if now_utc() - stamp(cred["issued_at"]) < timedelta(days=1) or stamp(cred["expires_at"]) - now_utc() > timedelta(days=30):
                        output = {"refreshed": False, "reason": "Refresh not due", "expires_at": cred["expires_at"]}
                    else:
                        data = api.request("GET", "/refresh_access_token", grant_type="th_refresh_token")
                        if not data.get("access_token") or int(data.get("expires_in", 0)) < 86400:
                            raise Problem("Refresh failed; stored token unchanged")
                        verify_identity(Meta(data["access_token"]), cred["user_id"])
                        cred.update(access_token=data["access_token"], expires_at=(now_utc() + timedelta(seconds=int(data["expires_in"]))).isoformat(), issued_at=now_utc().isoformat())
                        write_private(cred_path, cred)
                        output = {"refreshed": True, "expires_at": cred["expires_at"]}
                elif args.command == "reconcile":
                    row = dict(queue.get(args.id))
                    if row["status"] not in ("UNCERTAIN", "VERIFYING") or not args.remote_id.isdigit():
                        raise Problem("Only uncertain or verifying posts can be reconciled")
                    row["remote_id"] = args.remote_id
                    url = verify_post(api, row, cred["user_id"])
                    queue.change(args.id, "PUBLISHED", remote_id=args.remote_id, url=url, error=None)
                    output = {"verified_url": url}
                else:
                    output = run_once(queue, api, cred["user_id"], live=True, enabled=os.environ.get("THREADS_PUBLISH_ENABLED") == "1")
            elif args.command == "import-review":
                output = {"reviewed_records": sum(queue.import_review(p) for p in args.paths), "activated": 0}
            elif args.command == "activate":
                queue.activate(args.id, args.fingerprint, args.release_reference)
                output = {"activated": args.id}
            elif args.command == "run-once":
                output = run_once(queue)
            if args.command == "status":
                output = [{"id": r["id"], "status": r["status"], "fingerprint": r["fingerprint"], "publish_at": json.loads(r["payload"])["publish_at"], "url": r["url"], "error": r["error"]} for r in queue.rows()]
            print(json.dumps(output, ensure_ascii=False, indent=2))
            if args.command == "run-once" and args.live and any(
                    r["status"] in ("ERROR", "UNCERTAIN") or r["error"] for r in output):
                return 2  # systemd records failure; errors must not look like success.
            return 0
    finally:
        queue.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Problem as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    except (KeyError, ValueError, TypeError, sqlite3.Error, OSError):
        # Never print arbitrary exceptions: they may include secrets or credential-bearing URLs.
        print("Command failed. Check account, approval, queue state and private configuration. No automatic write retry.", file=sys.stderr)
        sys.exit(1)
