#!/usr/bin/env python3
"""Local control panel for dataflow_testing's make targets.

Serves a page on http://127.0.0.1:8770 that lists the Makefile's documented
targets (the ones with a `## description`), runs them with their parameters
and streams the output, next to the stack's `docker compose ps` status.

The target list is read from the Makefile on every page load, so a new
documented target shows up without changes here. A target's parameters are
the `VAR ?= default` variables its recipe uses, plus any `NAME=` its
description mentions; `VAR (a|b)` in a description gives a fixed choice.
`CONFIRM=1` is not a field: the page asks before running such a target, and
before any reset, rebuild or down.

Only listed targets run, as `make <target> VAR=value` without a shell, one
job at a time (two demux plans fail on a shared Nextflow lock). Parameter
values are limited to plain characters so make can't expand them, and the
server only listens on 127.0.0.1 and checks Host and Origin, since whoever can
reach it can control Docker on this machine.

Usage: python3 ui/server.py [--port 8770]   (or: pixi run ui)
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

REPO = Path(__file__).resolve().parent.parent
MAKEFILE = REPO / "Makefile"
PAGE = Path(__file__).resolve().parent / "index.html"
WORKFLOWS = Path(__file__).resolve().parent / "workflows.json"

TARGET_RE = re.compile(r"^([A-Za-z0-9_.-]+):(?!=)[^#]*##\s*(.+)$")
DEFAULT_RE = re.compile(r"^([A-Z][A-Z0-9_]*)\s*\?=\s*(.*?)\s*$")
RECIPE_VAR_RE = re.compile(r"\$[({]([A-Z][A-Z0-9_]*)[)}]")
DESC_VAR_RE = re.compile(r"\b([A-Z][A-Z0-9_]{2,})=")
DESC_CHOICE_RE = re.compile(r"\b([A-Z][A-Z0-9_]{2,}) \(([a-z0-9_]+(?:\|[a-z0-9_]+)+)\)")
ASSIGN_RE = re.compile(r"^[A-Z][A-Z0-9_]*\s*[?:+]?=")
VAR_ASSIGN_RE = re.compile(r"\b([A-Z][A-Z0-9_]+)=")
COMMENT_PARAM_RE = re.compile(r"^\s*([A-Z][A-Z0-9_]{2,})=(\S*)\s+(.*)$")
VALUE_RE = re.compile(r"^[A-Za-z0-9_.,:/@+ -]*$")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

# Groups in page order; a target goes in the first group whose pattern matches
GROUPS = [
    ("Checks", r"check"),
    ("Reset", r"reset"),
    ("Data and scenarios", r"scenario|seed|load|inject|trigger|sync"),
    ("Demux execution", r"compose-demux"),
    ("Stack", r"compose-"),
    ("Other", r""),
]
# Groups in the order the page shows them
GROUP_ORDER = ["Stack", "Data and scenarios", "Demux execution", "Checks", "Reset", "Other"]
DESTRUCTIVE_RE = re.compile(r"reset|rebuild|-down\b")
HIDDEN = {"help"}
MAX_JOBS, MAX_LINES = 20, 20000


def comment_above(lines, i):
    """The `#` comment block above line i, skipping the variable assignments
    that often sit between it and the target. Returns (text, {VAR: help})."""
    block = []
    for line in reversed(lines[:i]):
        if ASSIGN_RE.match(line):
            continue
        if not line.startswith("#"):
            break
        block.insert(0, line[1:].removeprefix(" ").rstrip())
    param_help, current = {}, None
    for line in block:
        m = COMMENT_PARAM_RE.match(line)
        if m:
            current = m[1]
            # "FORCE=1 delete ..." -> "1: delete ..."; one line per value
            # (DEMUX_SOURCE=lims ..., DEMUX_SOURCE=seed ...) are joined
            value, rest = m[2].rstrip(":"), m[3].strip()
            text = f"{value}{' ' if rest.startswith('(') else ': '}{rest}" if value else rest
            param_help[current] = " ".join(filter(None, [param_help.get(current), text]))
        elif current and line.startswith("    ") and line.strip():
            param_help[current] += " " + line.strip()  # continuation of the line above
        else:
            current = None
    text = "\n".join(block).strip()
    # a one-line comment only repeats the ## description
    return (text if "\n" in text else ""), param_help


def parse_makefile(text):
    """Return the documented targets with their group, help and parameters."""
    lines = text.splitlines()
    defaults = {m[1]: m[2] for m in map(DEFAULT_RE.match, lines) if m}
    targets = []
    for i, line in enumerate(lines):
        m = TARGET_RE.match(line)
        if not m or m[1] in HIDDEN:
            continue
        name, description = m[1], m[2].strip()
        recipe = []
        for follow in lines[i + 1:]:
            if not follow.startswith("\t"):
                break
            recipe.append(follow)
        used = RECIPE_VAR_RE.findall("\n".join(recipe))
        help_text, param_help = comment_above(lines, i)
        choices = dict(DESC_CHOICE_RE.findall(description))
        # The description's order first, it is the one people read. A variable
        # the recipe uses is a parameter if it has a default or the comment
        # documents it (FORCE=1 ...); a comment's example for another target
        # doesn't count.
        names = (DESC_VAR_RE.findall(description) + list(choices)
                 + [v for v in used if v in defaults or v in param_help])
        params, confirm = [], False
        for var in dict.fromkeys(names):  # unique, in order
            if var == "CONFIRM":
                confirm = True
                continue
            params.append({
                "name": var,
                "default": defaults.get(var, ""),
                "choices": choices[var].split("|") if var in choices else None,
                "help": param_help.get(var, ""),
            })
        group = next(g for g, pattern in GROUPS if re.search(pattern, name))
        targets.append({
            "name": name,
            "description": description,
            "help": help_text,
            "calls": [(c, set(VAR_ASSIGN_RE.findall(l))) for l in recipe if "$(MAKE)" in l
                      for c in re.findall(r"\s([a-z][a-z0-9-]+)\b", l)],
            "group": group,
            "params": params,
            "confirm_param": confirm,
            "destructive": confirm or bool(DESTRUCTIVE_RE.search(name)),
        })
    # A target that runs another one with $(MAKE) passes its parameters on,
    # except those the call sets itself (YGG_NO_CACHE=--no-cache)
    by_name = {t["name"]: t for t in targets}
    for t in targets:
        own = {p["name"] for p in t["params"]}
        for callee, fixed in t.pop("calls"):
            for p in by_name.get(callee, {}).get("params", []):
                if p["name"] not in own and p["name"] not in fixed:
                    own.add(p["name"])
                    t["params"].append({**p, "help": f"Passed to {callee}. {p['help']}".strip()})
    targets.sort(key=lambda t: GROUP_ORDER.index(t["group"]))
    return targets


def suggestions():
    """Values to offer for parameters, by parameter name."""
    flowcells = sorted(p.stem.rsplit("_", 1)[-1] for p in (REPO / "deploy/seed/flowcell_status").glob("*.json"))
    found = {"FLOWCELL_ID": flowcells, "DEMUX_FLOWCELLS": flowcells,
             "DBS": ["flowcell_status demux_sample_info", "flowcell_status", "demux_sample_info"]}
    script = REPO / "deploy/seed/check_bclconvert_samplesheets.py"
    if script.is_file():
        try:
            out = subprocess.run([sys.executable, str(script), "--list"], capture_output=True, text=True, timeout=10)
            found["CASES"] = out.stdout.split()
        except (OSError, subprocess.SubprocessError):
            pass
    return found


def stack_status():
    """`docker compose ps` for the stack, one dict per container."""
    try:
        out = subprocess.run(["docker", "compose", "ps", "--all", "--format", "json"], cwd=REPO,
                             capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        return {"error": str(e), "services": []}
    if out.returncode != 0:
        return {"error": out.stderr.strip() or "docker compose ps failed", "services": []}
    text = out.stdout.strip()
    # Compose prints one JSON object per line (newer) or one JSON array (older)
    rows = json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines() if line]
    services = []
    for r in rows:
        ports = sorted({p["PublishedPort"] for p in r.get("Publishers") or [] if p.get("PublishedPort")})
        services.append({"service": r.get("Service"), "state": r.get("State"), "exit_code": r.get("ExitCode"),
                         "health": r.get("Health") or "", "status": r.get("Status"), "ports": ports})
    return {"error": None, "services": sorted(services, key=lambda s: s["service"] or "")}


class Job:
    def __init__(self, job_id, target, args):
        self.id, self.target, self.args = job_id, target, args
        self.lines, self.state, self.exit_code = [], "running", None
        self.started, self.ended = time.time(), None
        self.changed = threading.Condition()
        self.process = None

    def summary(self):
        return {"id": self.id, "target": self.target, "args": self.args, "state": self.state,
                "exit_code": self.exit_code, "started": self.started, "ended": self.ended}

    def add(self, line):
        with self.changed:
            if len(self.lines) < MAX_LINES:
                self.lines.append(line)
            elif len(self.lines) == MAX_LINES:
                self.lines.append(f"[output truncated after {MAX_LINES} lines]")
            self.changed.notify_all()

    def finish(self, state, exit_code):
        with self.changed:
            self.state, self.exit_code, self.ended = state, exit_code, time.time()
            self.changed.notify_all()


class Runner:
    """Runs one make target at a time and keeps the last jobs' output."""

    def __init__(self):
        self.jobs, self.lock, self.next_id = {}, threading.Lock(), 1

    def running(self):
        return next((j for j in self.jobs.values() if j.state == "running"), None)

    def start(self, target, args):
        with self.lock:
            busy = self.running()
            if busy:
                raise RuntimeError(f"make {busy.target} is still running")
            job = Job(self.next_id, target, args)
            self.next_id += 1
            self.jobs[job.id] = job
            for old in sorted(self.jobs)[:-MAX_JOBS]:
                del self.jobs[old]
        cmd = ["make", target, *args]
        job.add("$ " + " ".join(cmd))
        try:
            job.process = subprocess.Popen(cmd, cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           stdin=subprocess.DEVNULL, text=True, errors="replace", bufsize=1,
                                           start_new_session=True)
        except OSError as e:
            job.add(f"could not start make: {e}")
            job.finish("failed", None)
            return job
        threading.Thread(target=self._follow, args=(job,), daemon=True).start()
        return job

    def _follow(self, job):
        for line in job.process.stdout:
            job.add(ANSI_RE.sub("", line.rstrip("\n")))
        code = job.process.wait()
        if job.state == "stopping":
            job.finish("stopped", code)
        else:
            job.finish("succeeded" if code == 0 else "failed", code)

    def stop(self, job_id):
        job = self.jobs.get(job_id)
        if job is None or job.state != "running" or job.process is None:
            return False
        with job.changed:
            job.state = "stopping"
        try:
            os.killpg(job.process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        return True


def build_args(target, params):
    """Turn the submitted parameters into make arguments, or raise ValueError."""
    allowed = {p["name"] for p in target["params"]}
    args = []
    for name, value in (params or {}).items():
        if name not in allowed:
            raise ValueError(f"{target['name']} has no parameter {name}")
        value = str(value)
        if len(value) > 200 or not VALUE_RE.match(value):
            raise ValueError(f"{name}: only letters, digits, spaces and _.,:/@+- are allowed")
        choices = next(p["choices"] for p in target["params"] if p["name"] == name)
        if choices and value not in choices:
            raise ValueError(f"{name} must be one of {', '.join(choices)}")
        args.append(f"{name}={value}")
    if target["confirm_param"]:
        args.append("CONFIRM=1")
    return args


class Handler(BaseHTTPRequestHandler):
    runner = Runner()
    port = 8770

    def log_message(self, fmt, *args):
        pass  # keep the terminal for the URL and errors

    def _local(self):
        hosts = {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
        if self.headers.get("Host") not in hosts:
            return False
        origin = self.headers.get("Origin")
        return origin is None or urlparse(origin).netloc in hosts

    def _send(self, status, body, content_type="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._local():
            return self._send(HTTPStatus.FORBIDDEN, {"error": "local requests only"})
        path = urlparse(self.path).path
        if path == "/":
            return self._send(HTTPStatus.OK, PAGE.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/targets":
            return self._send(HTTPStatus.OK, {"targets": parse_makefile(MAKEFILE.read_text()),
                                              "suggestions": suggestions(),
                                              "guide": json.loads(WORKFLOWS.read_text())})
        if path == "/api/status":
            return self._send(HTTPStatus.OK, stack_status())
        if path == "/api/jobs":
            jobs = [j.summary() for j in sorted(self.runner.jobs.values(), key=lambda j: -j.id)]
            return self._send(HTTPStatus.OK, {"jobs": jobs})
        m = re.fullmatch(r"/api/jobs/(\d+)/stream", path)
        if m:
            return self._stream(int(m[1]))
        self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self):
        if not self._local() or self.headers.get("Content-Type") != "application/json":
            return self._send(HTTPStatus.FORBIDDEN, {"error": "local JSON requests only"})
        path = urlparse(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._send(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON"})
        if path == "/api/jobs":
            targets = {t["name"]: t for t in parse_makefile(MAKEFILE.read_text())}
            target = targets.get(body.get("target"))
            if target is None:
                return self._send(HTTPStatus.BAD_REQUEST, {"error": "unknown target"})
            try:
                job = self.runner.start(target["name"], build_args(target, body.get("params")))
            except ValueError as e:
                return self._send(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            except RuntimeError as e:
                return self._send(HTTPStatus.CONFLICT, {"error": str(e)})
            return self._send(HTTPStatus.CREATED, job.summary())
        m = re.fullmatch(r"/api/jobs/(\d+)/stop", path)
        if m:
            stopped = self.runner.stop(int(m[1]))
            return self._send(HTTPStatus.OK if stopped else HTTPStatus.CONFLICT, {"stopped": stopped})
        self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _stream(self, job_id):
        """Server-sent events: every output line, then an `end` event."""
        job = self.runner.jobs.get(job_id)
        if job is None:
            return self._send(HTTPStatus.NOT_FOUND, {"error": "no such job"})
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        sent = 0
        try:
            while True:
                with job.changed:
                    while sent == len(job.lines) and job.state in ("running", "stopping"):
                        job.changed.wait(timeout=15)
                        if sent == len(job.lines) and job.state in ("running", "stopping"):
                            break  # heartbeat
                    new, done = job.lines[sent:], job.state not in ("running", "stopping")
                sent += len(new)
                chunk = "".join(f"data: {json.dumps(line)}\n\n" for line in new) or ": keep-alive\n\n"
                if done:
                    chunk += f"event: end\ndata: {json.dumps(job.summary())}\n\n"
                self.wfile.write(chunk.encode())
                self.wfile.flush()
                if done:
                    return
        except (BrokenPipeError, ConnectionResetError):
            return


def self_test():
    targets = {t["name"]: t for t in parse_makefile(MAKEFILE.read_text())}
    assert "help" not in targets and "compose-up" in targets
    demux = targets["compose-check-demux"]
    assert demux["group"] == "Checks", demux
    assert [(p["name"], p["default"]) for p in demux["params"]] == [("FLOWCELL_ID", "A12GGASZR5")], demux
    load = targets["compose-load-demux"]
    source = next(p for p in load["params"] if p["name"] == "DEMUX_SOURCE")
    assert (source["default"], source["choices"]) == ("lims", ["lims", "seed"]) and "seed" in source["help"], source
    assert [p["name"] for p in load["params"]] == ["DEMUX_SOURCE", "DEMUX_FLOWCELLS", "FORCE"], load
    # inherited through $(MAKE) compose-load-demux; YGG_NO_CACHE is set by the call
    assert {p["name"] for p in targets["compose-rebuild"]["params"]} == {"DEMUX_SOURCE", "DEMUX_FLOWCELLS", "FORCE"}
    assert "Passed to compose-load-demux" in targets["compose-up"]["params"][0]["help"]
    reset = targets["compose-reset-statusdb"]
    assert reset["confirm_param"] and reset["destructive"], reset
    assert "CONFIRM" not in {p["name"] for p in reset["params"]}, reset
    assert targets["compose-down"]["destructive"] and not targets["compose-ps"]["destructive"]
    assert [p["name"] for p in targets["compose-inject"]["params"]] == ["COUNT", "LANES", "DIR"], targets["compose-inject"]
    assert build_args(load, {"DEMUX_SOURCE": "seed"}) == ["DEMUX_SOURCE=seed"]
    assert build_args(reset, {"DEMUX_SOURCE": "seed"}) == ["DEMUX_SOURCE=seed", "CONFIRM=1"]
    for bad in ({"DEMUX_SOURCE": "other"}, {"DEMUX_SOURCE": "$(shell id)"}, {"NOPE": "1"}):
        try:
            build_args(load, bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad}")
    guide = json.loads(WORKFLOWS.read_text())
    steps = 0
    for flow in guide["workflows"]:
        for step in flow["steps"]:
            target = targets.get(step["target"])
            assert target, f"{flow['title']}: no target {step['target']}"
            build_args(target, step.get("params"))  # names and values must be valid
            steps += 1
    print(f"self-test ok ({len(targets)} targets, {len(guide['workflows'])} workflows, {steps} steps)")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--port", type=int, default=8770)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    Handler.port = args.port
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.daemon_threads = True
    print(f"dataflow_testing control panel: http://127.0.0.1:{args.port}  (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        job = Handler.runner.running()
        if job:
            Handler.runner.stop(job.id)


if __name__ == "__main__":
    main()
