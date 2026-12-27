"""Stand-ins for the two places a conversion can run.

`FakeServe` speaks the async API of docling-serve 1.41.0 on 127.0.0.1. `fake_local` is a
command that stands where the local Docling subprocess stands.
"""
from __future__ import annotations

import json
import sys
import threading
from contextlib import contextmanager
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class FakeServe:
    def __init__(self, document: dict, version: str = "2.156.0", status: str = "success",
                 errors: tuple[str, ...] = (), task_status: str = "success",
                 pending_polls: int = 1):
        self.document, self.version, self.status = document, version, status
        self.errors, self.task_status, self.pending_polls = errors, task_status, pending_polls
        self.received: list[dict[str, object]] = []
        self.requests: list[str] = []
        self.keys: list[str | None] = []
        self.url = ""

    def _reply(self, path: str) -> tuple[int, dict]:
        if path == "/version":
            return 200, {"docling": self.version, "docling-serve": "1.41.0"}
        if path.startswith("/v1/status/poll/"):
            if self.pending_polls:
                self.pending_polls -= 1
                return 200, {"task_id": "t1", "task_status": "started"}
            return 200, {"task_id": "t1", "task_status": self.task_status,
                         "error_message": "the task broke"}
        if path.startswith("/v1/result/"):
            # A function stands for a reader whose answer depends on the file it is sent.
            document = (self.document(self.received[-1]["data"]) if callable(self.document)
                        else self.document)
            return 200, {"status": self.status,
                         "errors": [{"error_message": e} for e in self.errors],
                         "document": {"json_content": document}}
        return 404, {"detail": "no such path"}


@contextmanager
def serving(fake: FakeServe):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path = self.path.partition("?")[0]
            fake.requests.append(path)
            fake.keys.append(self.headers.get("X-Api-Key"))
            self._send(*fake._reply(path))

        def do_POST(self):
            fake.requests.append(self.path)
            fake.keys.append(self.headers.get("X-Api-Key"))
            body = self.rfile.read(int(self.headers["Content-Length"]))
            header = f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode()
            message = BytesParser(policy=default).parsebytes(header + body)
            upload: dict[str, object] = {}
            for part in message.iter_parts():
                name = part.get_param("name", header="content-disposition")
                if name == "files":
                    upload["filename"] = part.get_filename()
                    upload["data"] = part.get_payload(decode=True)
                else:
                    upload[str(name)] = part.get_content().strip()
            fake.received.append(upload)
            self._send(200, {"task_id": "t1", "task_status": "pending"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()


_LOCAL = """\
import json, sys
spec = json.loads(open(sys.argv[1], encoding="utf-8").read())
source, target = sys.argv[2], sys.argv[3]
with open(spec["log"], "a", encoding="utf-8") as log:
    log.write(json.dumps({"source": source.rsplit("/", 1)[-1],
                          "size": len(open(source, "rb").read())}) + "\\n")
if spec["fail"]:
    sys.exit(spec["fail"])
with open(target, "w", encoding="utf-8") as out:
    json.dump({"status": "success", "errors": [], "document": spec["document"]}, out)
"""


def fake_local(directory: Path, document: dict | None = None, fail: str = "") -> tuple[list, Path]:
    """(the command, the log of what it was given)."""
    directory.mkdir(parents=True, exist_ok=True)
    script, spec, log = directory / "local.py", directory / "spec.json", directory / "log.jsonl"
    script.write_text(_LOCAL, encoding="utf-8")
    spec.write_text(json.dumps({"document": document, "fail": fail, "log": str(log)}),
                    encoding="utf-8")
    return [sys.executable, str(script), str(spec)], log
