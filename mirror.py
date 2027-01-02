"""Fixed operations for a single trusted local operator."""
import argparse
import rollback
import cloud_vm
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import time

DEMO_IMAGE = "sha256:" + "a" * 64
STORIES = {
    "checkout": {"edge": 34, "checkout": 72, "ledger": 49},
    "disk": {"edge": 34, "checkout": 72, "ledger": 94},
}
DEMO = STORIES["checkout"]
STATE = Path(os.getenv("MIRROR_HOME", Path.home() / ".ssh-mirror"))
NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}"
PROBES = {
    "disk": "LC_ALL=C df -P / | awk 'NR==2 {print $5}'",
    "load": "cut -d ' ' -f1 /proc/loadavg",
    "containers": "docker ps --format '{{.ID}}' && echo END",
}


def ssh(alias, command):
    args = ["ssh", "-nT", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oClearAllForwardings=yes", "-oForwardAgent=no", "-oConnectTimeout=5",
            "--", alias, command]
    # Drain a bounded result and never relay arbitrary remote text.
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        import threading
        timer = threading.Timer(12, proc.kill)
        timer.start()
        try:
            data = proc.stdout.read(8193)
            if len(data) > 8192:
                proc.kill()
                raise ValueError("Result too large")
            if proc.wait() != 0:
                raise ValueError("SSH operation failed or timed out")
            return data.decode("ascii").strip()
        finally:
            timer.cancel()


def valid_target(target):
    """Explicit remote kubectl context, namespace and deployment."""
    return (isinstance(target, dict)
            and set(target) == {"context", "namespace", "deployment"}
            and all(isinstance(value, str) and re.fullmatch(
                r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", value)
                    for value in target.values()))


class UserInputError(ValueError):
    """An expected error in operator input, not a programming failure."""


class Mirror:
    def __init__(self, config=None, root=STATE, *, story="checkout"):
        self.demo = config is None
        if story not in STORIES:
            raise UserInputError(f"Unknown story: {story!r}")
        if not self.demo and story != "checkout":
            raise UserInputError("--story cannot be used with --config")
        self.story = story
        if self.demo:
            self.hosts = {h: {"service": "shop.service", "restart": True, "container": h, "expected_image": DEMO_IMAGE} for h in DEMO}
        else:
            try:
                self.hosts = json.loads(Path(config).read_text())
            except (OSError, UnicodeError) as exc:
                raise UserInputError(f"Cannot read host configuration: {str(config)!r}") from exc
            except json.JSONDecodeError as exc:
                raise UserInputError(
                    f"Invalid host configuration JSON at line {exc.lineno}, column {exc.colno}"
                ) from exc
        if not isinstance(self.hosts, dict) or not self.hosts:
            raise UserInputError("Expected a host map")
        if self.demo:
            self.hosts["edge"]["depends_on"] = ["checkout"]
            self.hosts["checkout"]["depends_on"] = ["ledger"]
        for index, (host, spec) in enumerate(self.hosts.items(), 1):
            if not re.fullmatch(NAME, host):
                raise UserInputError(f"Invalid host policy: host entry {index}, alias")

            def invalid(field):
                # Only the validated alias and fixed field names are reported.
                raise UserInputError(f"Invalid host policy: {host}, {field}")

            if not isinstance(spec, dict):
                invalid("policy")
            if set(spec) - {"service", "restart", "container", "expected_image",
                            "allow_start", "kubernetes", "depends_on", "rollback", "cloud"}:
                invalid("unknown field")
            if "cloud" in spec and not cloud_vm.valid(spec["cloud"]):
                invalid("cloud")
            if "rollback" in spec and ("kubernetes" not in spec or not rollback.valid(spec["rollback"])):
                invalid("rollback")
            if type(spec.get("allow_start", False)) is not bool or (spec.get("allow_start") and "container" not in spec):
                invalid("allow_start")
            if "kubernetes" in spec and not valid_target(spec["kubernetes"]):
                invalid("kubernetes")
            if "container" in spec and "expected_image" not in spec:
                invalid("expected_image")
            if "expected_image" in spec and "container" not in spec:
                invalid("container")
            if "container" in spec:
                if not isinstance(spec["container"], str) or not re.fullmatch(NAME, spec["container"]):
                    invalid("container")
                if not isinstance(spec["expected_image"], str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", spec["expected_image"]):
                    invalid("expected_image")
            if not isinstance(spec.get("service"), str) or not re.fullmatch(NAME + r"\.service", spec["service"]):
                invalid("service")
            if type(spec.get("restart", False)) is not bool:
                invalid("restart")
            deps = spec.get("depends_on", [])
            if (not isinstance(deps, list)
                    or any(not isinstance(d, str) or d not in self.hosts or d == host for d in deps)
                    or len(deps) != len(set(deps))):
                invalid("depends_on")
        identity_parts = [self.demo, self.hosts]
        if self.demo and self.story != "checkout":
            identity_parts.append(self.story)
        identity = json.dumps(identity_parts, sort_keys=True)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = root / (hashlib.sha256(identity.encode()).hexdigest() + ".db")
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY, at INTEGER, host TEXT, task TEXT,
                result TEXT, ticket TEXT)""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS decisions ON events(ticket)
                         WHERE task IN ('approved','denied')""")

            db.executescript("""
                CREATE TABLE IF NOT EXISTS event_actor(
                    event_id INTEGER PRIMARY KEY, actor_uid INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS observations ON events(host,task,id);
                CREATE TABLE IF NOT EXISTS incidents(
                    id INTEGER PRIMARY KEY, host TEXT, metric TEXT,
                    opened INTEGER, updated INTEGER, closed INTEGER,
                    initial TEXT, latest TEXT, samples INTEGER);
                CREATE UNIQUE INDEX IF NOT EXISTS one_incident
                    ON incidents(host,metric) WHERE closed IS NULL;
            """)

    @contextmanager
    def connect(self):
        """Commit or roll back like sqlite3 does, then close the connection too."""
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self, host, task, result, ticket=None):
        with self.connect() as db:
            now = int(time.time())
            entry = db.execute("INSERT INTO events VALUES(NULL,?,?,?,?,?)",
                               (now, host, task, str(result), ticket))
            if getattr(self, "actor_uid", None) is not None:
                db.execute("INSERT INTO event_actor VALUES(?,?)", (entry.lastrowid, self.actor_uid))
            if task not in ("service", "disk"):
                return
            # Missing evidence never resolves an existing incident.
            if result == "unavailable":
                db.execute("UPDATE incidents SET updated=?,latest=?,samples=samples+1 "
                           "WHERE host=? AND metric=? AND closed IS NULL",
                           (now, result, host, task))
                return
            if task == "service" and result not in ("active", "inactive", "failed"):
                return
            alert = result != "active" if task == "service" else int(result[:-1]) >= 90
            if alert:
                db.execute("""INSERT INTO incidents VALUES(NULL,?,?,?,?,NULL,?,?,1)
                    ON CONFLICT(host,metric) WHERE closed IS NULL DO UPDATE SET
                    updated=excluded.updated,latest=excluded.latest,samples=samples+1""",
                           (host, task, now, now, result, result))
            else:
                db.execute("UPDATE incidents SET closed=?,updated=?,latest=?,samples=samples+1 "
                           "WHERE host=? AND metric=? AND closed IS NULL",
                           (now, now, result, host, task))

    def incidents(self):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute("""SELECT * FROM incidents
                    ORDER BY closed IS NULL DESC, updated DESC, id DESC LIMIT 100""")]

    def snapshot(self):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            events = [dict(r) for r in db.execute("SELECT * FROM events ORDER BY id DESC LIMIT 200")]
            latest = {}
            for host in self.hosts:
                latest[host] = {}
                for metric in ("service", *PROBES, "deployment", "rollout", "cloud"):
                    row = db.execute("SELECT * FROM events WHERE host=? AND task=? "
                                     "ORDER BY id DESC LIMIT 1", (host, metric)).fetchone()
                    if row:
                        latest[host][metric] = dict(row)
            return dict(demo=self.demo, hosts=self.hosts, events=events, latest=latest,
                        incidents=[dict(r) for r in db.execute("""SELECT * FROM incidents
                        ORDER BY closed IS NULL DESC, updated DESC, id DESC LIMIT 100""")])

    def scan(self, containers=False, hosts=None):
        """Check the given hosts, or every configured host."""
        targets = list(dict.fromkeys(hosts or self.hosts))
        for host in targets:
            if host not in self.hosts:
                raise UserInputError(f"Unknown host: {host!r}")
        metrics = ["service", "disk", "load"]
        if containers:
            metrics.append("containers")

        def sample(host):
            result = {key: self.check(host, key) for key in metrics}
            if containers and "container" in self.hosts[host]:
                result["deployment"] = self.deployment(host)["status"]
            return result

        with ThreadPoolExecutor(max_workers=4) as pool:
            return dict(zip(targets, pool.map(sample, targets)))

    def monitor(self, interval, containers=False):
        if interval < 30:
            raise UserInputError("Minimum delay is 30 seconds")
        while True:
            print(json.dumps(self.scan(containers)), flush=True)
            time.sleep(interval)

    def history(self):
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("""SELECT events.*, actor_uid FROM events
                LEFT JOIN event_actor ON event_id=events.id ORDER BY events.id DESC LIMIT 200""")]

    def probe(self, host, task):
        service = self.hosts[host]["service"]
        if self.demo:
            if task == "service":
                if self.story == "disk":
                    return "active"
                with self.connect() as db:
                    fixed = db.execute("SELECT 1 FROM events WHERE host=? AND task='verified'", (host,)).fetchone()
                return "failed" if host == "checkout" and not fixed else "active"
            return {"disk": f"{STORIES[self.story][host]}%", "load": "0.42", "containers": "3"}[task]
        cmd = (f"systemctl show --property=ActiveState --value {service}"
               if task == "service" else PROBES[task])
        value = ssh(host, cmd)
        if task == "containers":
            lines = value.splitlines()
            if lines and lines[-1] == "END" and all(re.fullmatch("[a-f0-9]{12}", x) for x in lines[:-1]):
                return str(len(lines)-1)
        elif re.fullmatch({"disk": r"[0-9]{1,3}%", "load": r"[0-9]{1,6}\.[0-9]{2}",
                           "service": "active|inactive|failed|activating|deactivating|reloading"}[task], value):
            return value
        raise ValueError("Unexpected response")

    def check(self, host, task):
        if host not in self.hosts or task not in [*PROBES, "service"]:
            raise ValueError("Unknown host or diagnostic")
        self.record(host, "checking", task)
        try:
            result = self.probe(host, task)
        except (ValueError, OSError):
            result = "unavailable"
        self.record(host, task, result)
        return result

    def deployment(self, host):
        spec = self.hosts.get(host, {})
        if "container" not in spec:
            raise ValueError("Set container and expected_image before checking a deployment")
        name = spec["container"]
        expected = spec["expected_image"]
        self.record(host, "checking", "deployment")
        try:
            if self.demo:
                image = "sha256:" + "b"*64 if host == "checkout" and self.story == "checkout" else DEMO_IMAGE
                raw = f"/{name} {image} running"
            else:
                raw = ssh(host, "docker container inspect --format "
                          "'{{.Name}} {{.Image}} {{.State.Status}}' " + name)
            match = re.fullmatch(r"/" + re.escape(name) +
                                 r" (sha256:[a-f0-9]{64}) (created|restarting|running|removing|paused|exited|dead)", raw)
            if not match:
                raise ValueError("Unexpected deployment observation")
            image, state = match.groups()
            status = "match" if image == expected else "mismatch"
            if state != "running":
                status = "not running"
        except (ValueError, OSError):
            image, state, status = None, None, "unavailable"
        self.record(host, "deployment", status)
        return dict(container=name, expected=expected, observed=image, state=state, status=status)

    def rollout(self, host):
        target = self.hosts.get(host, {}).get("kubernetes")
        if not target or self.demo:
            raise ValueError("No Kubernetes target")
        fields = ("metadata.generation", "status.observedGeneration", "spec.replicas",
                  "status.updatedReplicas", "status.readyReplicas", "status.availableReplicas",
                  "status.replicas")
        template = "|".join("{." + field + "}" for field in fields)
        cmd = (f"kubectl --request-timeout=6s --context={target['context']} "
               f"--namespace={target['namespace']} get deployment {target['deployment']} "
               f"-o jsonpath='{template}'")
        self.record(host, "checking", "rollout")
        try:
            parts = ssh(host, cmd).split("|")
            if (len(parts) != 7 or not parts[0] or not parts[2]
                    or any(not re.fullmatch("[0-9]{0,18}", part) for part in parts)):
                raise ValueError("Invalid replica counts")
            generation, seen, desired, updated, ready, available, total = [
                int(n or 0) for n in parts]
            if seen != generation or not desired == updated == ready == available == total:
                status = "pending"
            else:
                status = "ready" if desired else "scaled to zero"
            result = dict(status=status, desired=desired, ready=ready, available=available,
                          updated=updated, total=total, observed=seen, generation=generation)
        except (OSError, ValueError):
            result = {"status": "unavailable"}
        self.record(host, "rollout", result["status"])
        return result

    def impact(self, host):
        """Follow configured edges in both directions without issuing SSH calls."""
        from collections import deque
        if host not in self.hosts:
            raise ValueError("Unknown host")
        forward = {h: spec.get("depends_on", []) for h, spec in self.hosts.items()}
        reverse = {h: [] for h in forward}
        for caller, targets in forward.items():
            for target in targets:
                reverse[target].append(caller)

        def traverse(edges):
            # Keep a shortest path as predecessor links even in cyclic topologies.
            seen = {host}
            queue = deque([(host, 0)])
            result = {}
            while queue:
                node, distance = queue.popleft()
                for other in sorted(edges[node]):
                    if other in seen:
                        continue
                    seen.add(other)
                    result[other] = dict(via=node, hops=distance + 1)
                    queue.append((other, distance + 1))
            return result

        dependencies = traverse(forward)
        consumers = traverse(reverse)
        snapshot = self.snapshot()
        now = int(time.time())
        evidence = {}
        candidates = []
        for name in sorted({host} | dependencies.keys() | consumers.keys()):
            observations = snapshot["latest"][name]
            service = observations.get("service")
            age = now - service["at"] if service else None
            fresh = age is not None and 0 <= age <= 180
            state = service["result"] if service else "unobserved"
            evidence[name] = dict(service=state, age_seconds=age, fresh=fresh,
                                  observations={k: [v["result"], v["at"]] for k, v in observations.items()})
            if name in dependencies and fresh and state in ("failed", "inactive"):
                candidates.append(name)
        candidates.sort(key=lambda name: (dependencies[name]["hops"], name))
        return dict(host=host, dependencies=dependencies, potential_consumers=consumers,
                    failed_dependencies=candidates, evidence=evidence,
                    guidance="Check failed dependencies first. Refresh stale or missing evidence. "
                             "Configured links alone cannot establish cause or actual impact.")

    def cloud_status(self, host):
        spec = self.hosts.get(host, {}).get("cloud")
        if self.demo or not spec:
            raise ValueError("Cloud check disabled")
        self.record(host, "checking", "cloud")
        state = cloud_vm.status(spec)
        self.record(host, "cloud", state)
        return {"provider": spec["provider"], "state": state}

    def investigate(self, host):
        readings = {key: self.check(host, key) for key in ("service", "disk", "load")}
        spec = self.hosts[host]
        if "container" in spec:
            readings["deployment"] = self.deployment(host)["status"]
        if "kubernetes" in spec:
            readings["rollout"] = self.rollout(host)["status"]
        findings = []
        if readings["service"] in ("failed", "inactive"):
            findings.append("Service down. Check the unit failure reason before recovery.")
        if readings["disk"] != "unavailable" and int(readings["disk"][:-1]) >= 90:
            findings.append("Root disk at least 90% used. Check storage pressure and write failures.")
        if readings.get("deployment") == "mismatch":
            findings.append("Image drift. Compare the running image with the approved release.")
        if readings.get("deployment") == "not running":
            findings.append("Container stopped. Check its exit reason and release identity.")
        if readings.get("rollout") == "pending":
            findings.append("Rollout incomplete. Review replica availability and generation.")
        missing = [key for key, value in readings.items() if value == "unavailable"]
        if missing:
            findings.append("Missing evidence: " + ", ".join(missing))
        impact = self.impact(host)
        return dict(**readings, findings=findings, impact=impact)

    def start_target(self, host):
        spec = self.hosts.get(host, {})
        if self.demo or not spec.get("allow_start"):
            raise ValueError("Starting containers is disabled")
        name = spec["container"]
        cmd = "docker container inspect --format '{{.Name}} {{.Id}} {{.Image}} {{.State.Status}}' " + name
        raw = ssh(host, cmd)
        match = re.fullmatch("/" + re.escape(name) + r" ([0-9a-f]{64}) "
                             + re.escape(spec["expected_image"]) + " (exited|running)", raw)
        if not match:
            raise ValueError("Unexpected container, image or status")
        return match.groups()

    def request_start(self, host):
        self.record(host if host in self.hosts else "unknown", "checking", "start eligibility")
        ident, state = self.start_target(host)
        if state != "exited":
            raise ValueError("Only exited containers qualify")
        ticket = secrets.token_hex(12)
        self.record(host, "start requested", ident, ticket)
        return dict(ticket=ticket, host=host, container=self.hosts[host]["container"],
                    container_id=ident, image=self.hosts[host]["expected_image"])

    def decide_start(self, ticket, host, ident, approve):
        with self.connect() as db:
            row = db.execute("SELECT at,host,result FROM events WHERE task='start requested' AND ticket=?",
                             (ticket,)).fetchone()
        if (not row or row[1:] != (host, ident) or not 0 <= time.time()-row[0] < 300
                or not self.hosts.get(host, {}).get("allow_start") or self.demo
                or not re.fullmatch("[a-f0-9]{64}", ident)):
            raise UserInputError("Invalid or expired start request")
        try:
            self.record(host, "approved" if approve else "denied", ident, ticket)
        except sqlite3.IntegrityError:
            raise UserInputError("Already decided") from None
        if not approve:
            return "denied"
        outcome = "cancelled"
        try:
            if self.start_target(host) == (ident, "exited"):
                outcome = "unknown"
                self.record(host, "starting", ident, ticket)
                ssh(host, "docker container start " + ident)
                outcome = "verified" if self.start_target(host) == (ident, "running") else "unverified"
        except (OSError, ValueError):
            # Failure after dispatch leaves the remote outcome unknown.
            pass
        self.record(host, outcome, ident, ticket)
        return outcome

    def request(self, host):
        if host not in self.hosts or not self.hosts[host].get("restart", False):
            raise ValueError("Restart disabled")
        if self.check(host, "service") not in ("failed", "inactive"):
            raise ValueError("Only failed or inactive units qualify")
        ticket = secrets.token_hex(12)
        self.record(host, "requested", self.hosts[host]["service"], ticket)
        return ticket

    def decide(self, ticket, host, service, approve):
        # The unique index consumes a ticket before any remote side effect.
        with self.connect() as db:
            row = db.execute("SELECT at,host,result FROM events WHERE task='requested' AND ticket=?",
                             (ticket,)).fetchone()
        if (not row or row[1:] != (host, service) or not 0 <= time.time()-row[0] < 300
                or self.hosts.get(host, {}).get("restart") is not True
                or service != self.hosts[host]["service"]):
            raise UserInputError("Invalid or expired request")
        try:
            self.record(host, "approved" if approve else "denied", service, ticket)
        except sqlite3.IntegrityError:
            raise UserInputError("Already decided") from None
        if not approve:
            return "denied"
        if self.check(host, "service") not in ("failed", "inactive"):
            self.record(host, "cancelled", service, ticket)
            return "cancelled"
        if not self.demo:
            try:
                ssh(host, f"systemctl --no-ask-password restart {service}")
            except (OSError, ValueError):
                self.record(host, "unknown", service, ticket)
                return "unknown"
        state = "active" if self.demo else self.check(host, "service")
        outcome = "verified" if state == "active" else "unverified"
        self.record(host, outcome, state, ticket)
        if self.demo:
            self.check(host, "service")
        return outcome


def dispatch(engine, operation, *args):
    """The same fixed set of operations backs both MCP transports."""
    operations = {
        "cloud_status": engine.cloud_status,
        "inventory": lambda: {"demo": engine.demo, "hosts": engine.hosts},
        "diagnose": engine.check, "investigate": engine.investigate,
        "analyze_impact": engine.impact, "check_rollout": engine.rollout,
        "request_container_start": engine.request_start,
        "verify_deployment": engine.deployment, "request_restart": engine.request,
        "timeline": engine.history, "incidents": engine.incidents,
        "request_rollback": lambda host: rollback.Rollback(engine, host, ssh).request(),
        "verify_rollback": lambda host, ticket: rollback.Rollback(engine, host, ssh).verify(ticket),
    }
    return operations[operation](*args)


def serve(engine=None, *, remote=None):
    from mcp.server.fastmcp import FastMCP
    from typing import Literal
    app = FastMCP("SSH AI Mirror")

    call = remote if remote is not None else lambda op, *args: dispatch(engine, op, *args)

    @app.tool()
    def inventory() -> dict:
        """List configured host aliases, units and policy."""
        return call("inventory")

    @app.tool()
    def diagnose(host: str, metric: Literal["disk", "load", "containers", "service"]) -> str:
        """Read root disk use, one-minute load, running Docker count or systemd state."""
        return call("diagnose", host, metric)

    @app.tool()
    def cloud_status(host: str) -> dict:
        """Read the configured VM power state using a local provider CLI."""
        return call("cloud_status", host)

    @app.tool()
    def investigate(host: str) -> dict:
        """Collect service and resource evidence for an incident."""
        return call("investigate", host)

    @app.tool()
    def analyze_impact(host: str) -> dict:
        """Trace dependencies and possible consumers using stored observations only."""
        return call("analyze_impact", host)

    @app.tool()
    def request_rollback(host: str) -> dict:
        """Queue a pinned Kubernetes image rollback for independent operator review."""
        return call("request_rollback", host)

    @app.tool()
    def verify_rollback(host: str, ticket: str) -> str:
        """Check rollout convergence for the exact acknowledged rollback generation."""
        return call("verify_rollback", host, ticket)

    @app.tool()
    def check_rollout(host: str) -> dict:
        """Read replica convergence for one configured Kubernetes deployment."""
        return call("check_rollout", host)

    @app.tool()
    def request_container_start(host: str) -> dict:
        """Queue an exited container for review. Does not start it."""
        return call("request_container_start", host)

    @app.tool()
    def verify_deployment(host: str) -> dict:
        """Compare an explicitly configured Docker container to its expected local image ID."""
        return call("verify_deployment", host)

    @app.tool()
    def request_restart(host: str) -> str:
        """Queue a five-minute request for operator review. Does not execute."""
        return call("request_restart", host)

    @app.tool()
    def timeline() -> list[dict]:
        """Return the most recent 200 audit events, newest first."""
        return call("timeline")

    @app.tool()
    def incidents() -> list[dict]:
        """List up to 100 incidents, unresolved first. Missing evidence is not recovery."""
        return call("incidents")

    app.run()


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="version", version="0.1.0")
    parser.add_argument("mode", choices=["sso-dashboard", "approve-rollback", "deny-rollback", "approve-start", "deny-start", "monitor", "scan", "incidents", "mcp", "dashboard", "approve", "deny"])
    parser.add_argument("decision", nargs="*")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--host", action="append", metavar="ALIAS",
                        help="scan: check only this host (can be repeated)")
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--containers", action="store_true")
    parser.add_argument("--sso-policy", type=Path)
    parser.add_argument("--open", action="store_true", help="incidents: leave out the resolved ones")
    parser.add_argument("--story", choices=tuple(STORIES),
                        help="simulation story: checkout (default) or disk")
    args = parser.parse_args(argv)
    if args.host and args.mode != "scan":
        parser.error("--host requires scan")
    if args.mode == "sso-dashboard" and (not args.config or not args.sso_policy):
        parser.error("sso-dashboard requires --config and --sso-policy")
    if args.sso_policy and args.mode != "sso-dashboard":
        parser.error("--sso-policy requires sso-dashboard")
    if args.open and args.mode != "incidents":
        parser.error("--open requires incidents")
    if args.story is not None:
        if args.mode not in ("dashboard", "mcp", "scan", "monitor"):
            parser.error("--story requires dashboard, mcp, scan or monitor")
        if args.config is not None:
            parser.error("--story cannot be used with --config")
    try:
        run_command(args, parser)
    except UserInputError as exc:
        parser.exit(1, f"error: {exc}\n")


def run_command(args, parser):
    engine = Mirror(args.config, story=args.story) if args.story else Mirror(args.config)
    if args.mode == "mcp":
        serve(engine)
    elif args.mode == "scan":
        print(json.dumps(engine.scan(args.containers, args.host)))
    elif args.mode == "monitor":
        try:
            engine.monitor(args.interval, args.containers)
        except KeyboardInterrupt:
            parser.exit(130, "Stopped.\n")
    elif args.mode == "incidents":
        for incident in engine.incidents():
            if incident["closed"] is None or not args.open:
                print(json.dumps(incident))
    elif args.mode in ("dashboard", "sso-dashboard"):
        if args.mode == "dashboard" and engine.demo and engine.story == "disk" and not engine.history():
            engine.scan()
        from web import PortInUseError, dashboard
        try:
            dashboard(engine, args.port, args.sso_policy)
        except PortInUseError as exc:
            parser.exit(1, f"error: {exc}\n")
        except KeyboardInterrupt:
            parser.exit(130, "Stopped.\n")
    else:
        if len(args.decision) != 3:
            parser.error("Expected TICKET HOST and UNIT, CONTAINER_ID or RESOURCE_VERSION")
        if args.mode.endswith("-rollback"):
            ticket, host, version = args.decision
            action = rollback.Rollback(engine, host, ssh)
            print(action.decide(ticket, version, args.mode == "approve-rollback"))
        elif args.mode.endswith("-start"):
            print(engine.decide_start(*args.decision, approve=args.mode == "approve-start"))
        else:
            print(engine.decide(*args.decision, approve=args.mode == "approve"))


if __name__ == "__main__":
    main()
