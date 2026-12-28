"""A small GitHub for the tests: a bare git repository and the REST endpoints the action uses.

`gh` talks to it through a Unix socket (`http_unix_socket`). For the host github.localhost it uses plain HTTP, so the
tests run the real `gh` and the real `git`, and only the server is replaced.
"""

import http.server
import json
import os
import re
import socketserver
import subprocess
import threading
import urllib.parse

REPO = "octo/demo"
USER_IDS = {"github-actions[bot]": 41898282, "demo-bot[bot]": 1234, "alice": 7}


class FakeGitHub:
    def __init__(self, directory):
        self.origin = os.path.join(directory, "origin.git")
        self.config_dir = os.path.join(directory, "gh")
        self.pulls = []
        self.login = None  # the login /user returns, None for tokens that have no user (HTTP 403)
        self.failures = {}  # (method, path pattern): how many requests fail
        self.requests = []  # (method, path) of the requests that change something

        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True)
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")
        os.mkdir(self.config_dir)
        socket = os.path.join(directory, "gh.sock")
        with open(os.path.join(self.config_dir, "config.yml"), "w", encoding="utf-8") as config:
            config.write(f'version: "1"\nhttp_unix_socket: {socket}\n')

        github = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def handle_request(self):
                url = urllib.parse.urlsplit(self.path)
                body = self.read_body()
                query = dict(urllib.parse.parse_qsl(url.query))
                path = urllib.parse.unquote(url.path)
                status, answer = github.handle(self.command, path, query, json.loads(body or b"{}"))
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def read_body(self):
                if self.headers.get("Transfer-Encoding") != "chunked":
                    return self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = b""
                while size := int(self.rfile.readline(), 16):
                    body += self.rfile.read(size)
                    self.rfile.readline()
                self.rfile.readline()
                return body

            do_GET = do_POST = do_PATCH = handle_request

            def address_string(self):
                return "gh"

            def log_message(self, *args):
                pass

        self.server = socketserver.ThreadingUnixStreamServer(socket, Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", self.origin, *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def branch_sha(self, branch):
        return self.git("for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")

    # --- what people do on the website ---------------------------------------

    def add_pull(self, branch, user, base="main", repo=REPO, title="A pull request", body=""):
        pull = {
            "number": len(self.pulls) + 1,
            "state": "open",
            "merged_at": None,
            "user": {"login": user},
            "head": {"ref": branch, "sha": self.branch_sha(branch), "repo": {"full_name": repo}},
            "base": {"ref": base},
            "title": title,
            "body": body,
            "labels": [],
            "comments": [],
            "closed_by": None,
        }
        pull["html_url"] = f"https://github.localhost/{REPO}/pull/{pull['number']}"
        self.pulls.append(pull)
        return pull

    def close_pull(self, pull, user):
        self.refresh(pull)
        pull["state"] = "closed"
        pull["closed_by"] = {"login": user}

    def merge_pull(self, pull):
        """Squash merge, as GitHub does it."""
        self.refresh(pull)
        head, base = pull["head"]["sha"], pull["base"]["ref"]
        tree = self.git("merge-tree", "--write-tree", base, head)
        commit = self.git(
            "-c", "user.name=GitHub", "-c", "user.email=noreply@github.com",
            "commit-tree", tree, "-p", self.branch_sha(base), "-m", pull["title"],
        )  # fmt: skip
        self.git("update-ref", f"refs/heads/{base}", commit)
        self.close_pull(pull, "alice")
        pull["merged_at"] = "2026-01-01T00:00:00Z"

    def refresh(self, pull):
        """An open pull request follows its branch, a closed one keeps its commits."""
        if pull["state"] == "open" and pull["head"]["repo"]["full_name"] == REPO:
            pull["head"]["sha"] = self.branch_sha(pull["head"]["ref"]) or pull["head"]["sha"]
        self.git("update-ref", f"refs/pull/{pull['number']}/head", pull["head"]["sha"])

    # --- the API -------------------------------------------------------------

    def commits(self, base, head):
        merge_base = self.git("merge-base", base, head)
        log = self.git("log", "--reverse", "--topo-order", "--format=%H%x09%P%x09%ae", f"{merge_base}..{head}")
        rows = [line.split("\t") for line in log.splitlines()]
        return [
            {"sha": sha, "parents": [{"sha": p} for p in parents.split()], "commit": {"author": {"email": email}}}
            for sha, parents, email in rows
        ]

    def handle(self, method, path, query, data):
        if method != "GET":
            self.requests.append((method, path))
        for (failing_method, pattern), count in self.failures.items():
            if count and failing_method == method and re.fullmatch(pattern, path):
                self.failures[(failing_method, pattern)] -= 1
                return 502, {"message": "Bad gateway"}

        if path == "/user":
            return (200, {"login": self.login}) if self.login else (403, {"message": "Resource not accessible"})
        if match := re.fullmatch(r"/users/(.+)", path):
            user_id = USER_IDS.get(match[1])
            return (200, {"id": user_id}) if user_id else (404, {"message": "Not Found"})
        if not path.startswith(f"/repos/{REPO}/"):
            return 404, {"message": "Not Found"}
        path = path.removeprefix(f"/repos/{REPO}/")
        for pull in self.pulls:
            self.refresh(pull)

        if path == "pulls" and method == "GET":
            branch = query["head"].removeprefix("octo:")
            return 200, [p for p in reversed(self.pulls) if p["head"]["ref"] == branch]
        if path == "pulls" and method == "POST":
            if len(data["body"]) > 65536:
                return 422, {"message": "body is too long"}
            same = [
                p for p in self.pulls if p["head"]["ref"] == data["head"] and p["head"]["repo"]["full_name"] == REPO
            ]
            if any(p["state"] == "open" for p in same):
                return 422, {"message": "A pull request already exists"}
            user = self.login or "demo-bot[bot]"
            return 201, self.add_pull(data["head"], user, data["base"], title=data["title"], body=data["body"])
        if match := re.match(r"compare/(.+)\.\.\.(\w+)$", path):
            return 200, {"commits": self.commits(match[1], match[2])}

        match = re.fullmatch(r"(?:pulls|issues)/(\d+)(?:/(\w+))?", path)
        if not match:
            return 404, {"message": "Not Found"}
        pull = self.pulls[int(match[1]) - 1]
        if match[2] == "commits":
            return 200, self.commits(pull["base"]["ref"], pull["head"]["sha"])
        if match[2] == "comments":
            pull["comments"].append(data["body"])
            return 201, {"html_url": pull["html_url"]}
        if match[2] == "labels":
            pull["labels"] += data["labels"]
            return 200, []
        if method == "PATCH":
            if len(data.get("body") or "") > 65536:
                return 422, {"message": "body is too long"}
            if data.get("state") == "closed":
                self.close_pull(pull, self.login or "demo-bot[bot]")
            pull.update({key: data[key] for key in ("title", "body") if key in data})
            if "base" in data:
                pull["base"]["ref"] = data["base"]
        return 200, pull
