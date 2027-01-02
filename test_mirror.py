import asyncio
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import mirror
from mirror import DEMO_IMAGE, Mirror


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.m = Mirror(root=self.root)

    def live(self, restart=False, unit="shop.service"):
        path = self.root / "hosts.json"
        path.write_text(json.dumps({"shop": {"service": unit, "restart": restart}}))
        return Mirror(path, self.root)

    def test_version_does_not_require_config_or_create_state(self):
        state = self.root / "unused-state"
        result = subprocess.run(
            [sys.executable, str(Path(__file__).with_name("mirror.py")),
             "--version", "--config", str(self.root / "missing.json")],
            env={**os.environ, "MIRROR_HOME": str(state)},
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "0.1.0\n")
        self.assertEqual(result.stderr, "")
        self.assertFalse(state.exists())

    def test_cli_user_errors_are_short(self):
        config = self.root / "invalid.json"
        config.write_text("{")
        cases = [
            (["monitor", "--interval", "5"], "Minimum delay is 30 seconds"),
            (["approve", "abc", "checkout", "shop.service"], "Invalid or expired request"),
            (["scan", "--config", str(self.root / "missing.json")], "Cannot read host configuration"),
            (["scan", "--config", str(config)], "Invalid host configuration JSON"),
        ]
        for args, message in cases:
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, str(Path(__file__).with_name("mirror.py")), *args],
                    env={**os.environ, "MIRROR_HOME": str(self.root / "cli-state")},
                    capture_output=True, text=True, check=False,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
                self.assertIn(message, result.stderr)

    def test_cli_does_not_swallow_programming_value_errors(self):
        with patch("mirror.Mirror") as engine:
            engine.return_value.monitor.side_effect = ValueError("unexpected")
            with self.assertRaisesRegex(ValueError, "unexpected"):
                mirror.main(["monitor"])

    def test_long_running_modes_stop_cleanly_on_interrupt(self):
        for args, mode in [
            (["monitor"], "monitor"),
            (["dashboard"], "dashboard"),
            (["sso-dashboard", "--config", "hosts.json", "--sso-policy", "sso.json"], "dashboard"),
        ]:
            with self.subTest(args=args), patch("mirror.Mirror") as engine, patch("web.dashboard") as dashboard:
                action = engine.return_value.monitor if mode == "monitor" else dashboard
                action.side_effect = KeyboardInterrupt
                stderr = io.StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as stopped:
                    mirror.main(args)
                self.assertEqual(stopped.exception.code, 130)
                self.assertEqual(stderr.getvalue(), "Stopped.\n")
                action.assert_called_once()

    def test_long_running_modes_do_not_swallow_unexpected_errors(self):
        for mode in ("monitor", "dashboard"):
            with self.subTest(mode=mode), patch("mirror.Mirror") as engine, patch("web.dashboard") as dashboard:
                action = engine.return_value.monitor if mode == "monitor" else dashboard
                action.side_effect = RuntimeError("unexpected")
                with self.assertRaisesRegex(RuntimeError, "unexpected"):
                    mirror.main([mode])

    def test_invalid_host_policy_identifies_field_without_values(self):
        private = "private-value-that-must-not-appear"
        valid = {"service": "shop.service"}
        cases = [
            ({"service": private}, "service"),
            ({"service": None}, "service"),
            ({**valid, "restart": private}, "restart"),
            ({**valid, "allow_start": True}, "allow_start"),
            ({**valid, "container": private}, "expected_image"),
            ({**valid, "expected_image": private}, "container"),
            ({**valid, "container": [], "expected_image": DEMO_IMAGE}, "container"),
            ({**valid, "container": "shop", "expected_image": private}, "expected_image"),
            ({**valid, "cloud": {"provider": private}}, "cloud"),
            ({**valid, "rollback": private}, "rollback"),
            ({**valid, "kubernetes": private}, "kubernetes"),
            ({**valid, "depends_on": [private]}, "depends_on"),
            ({**valid, "unknown": private}, "unknown field"),
            (private, "policy"),
        ]
        config = self.root / "hosts.json"
        for spec, field in cases:
            with self.subTest(field=field, spec=spec):
                config.write_text(json.dumps({"web": valid, "db": spec}))
                with self.assertRaises(ValueError) as error:
                    Mirror(config, self.root)
                message = str(error.exception)
                self.assertIn("db", message)
                self.assertIn(field, message)
                self.assertNotIn(private, message)

        config.write_text(json.dumps({"invalid alias " + private: valid}))
        with self.assertRaises(ValueError) as error:
            Mirror(config, self.root)
        self.assertIn("alias", str(error.exception))
        self.assertNotIn(private, str(error.exception))

    def test_policy(self):
        with self.assertRaises(ValueError):
            self.live().request("shop")
        for unit in ["a;id.service", "-x.service", "bad name.service"]:
            with self.assertRaises(ValueError):
                self.live(unit=unit)
        for args in [("edge", "exec"), ("other", "load")]:
            with self.assertRaises(ValueError):
                self.m.check(*args)

    def test_recovery(self):
        ticket = self.m.request("checkout")
        for host, unit in [("edge", "shop.service"), ("checkout", "other.service")]:
            with self.assertRaises(ValueError):
                self.m.decide(ticket, host, unit, True)
        self.assertEqual(self.m.decide(ticket, "checkout", "shop.service", True), "verified")
        with self.assertRaises(ValueError):
            self.m.decide(ticket, "checkout", "shop.service", True)
        self.assertEqual(self.m.check("checkout", "service"), "active")

    def test_expired(self):
        with patch("mirror.time.time", return_value=100):
            ticket = self.m.request("checkout")
        with self.assertRaises(ValueError):
            self.m.decide(ticket, "checkout", "shop.service", True)

    def test_denied(self):
        ticket = self.m.request("checkout")
        self.m.decide(ticket, "checkout", "shop.service", False)
        with self.assertRaises(ValueError):
            self.m.decide(ticket, "checkout", "shop.service", True)

    @patch("mirror.ssh", side_effect=["failed", "active"])
    def test_recovered_before_approval(self, ssh):
        m = self.live(True)
        self.assertEqual(m.decide(m.request("shop"), "shop", "shop.service", True), "cancelled")
        self.assertEqual(ssh.call_count, 2)

    @patch("mirror.ssh", side_effect=["failed", "failed", "", "failed"])
    def test_failed_verification(self, ssh):
        m = self.live(True)
        self.assertEqual(m.decide(m.request("shop"), "shop", "shop.service", True), "unverified")
        ssh.assert_any_call("shop", "systemctl --no-ask-password restart shop.service")

    @patch("mirror.ssh", side_effect=["password=private", OSError(), "123456abcdef\nEND", "65%"])
    def test_output(self, ssh):
        m = self.live()
        self.assertEqual([m.check("shop", k) for k in ("service", "load", "containers", "disk")],
                         ["unavailable", "unavailable", "1", "65%"])
        self.assertNotIn("private", str(m.history()))

    def test_monitor(self):
        with self.assertRaises(ValueError):
            self.m.monitor(1)
        with patch("mirror.time.sleep", side_effect=KeyboardInterrupt), patch("builtins.print"):
            with self.assertRaises(KeyboardInterrupt):
                self.m.monitor(60)
        self.assertEqual(len(self.m.incidents()), 1)
        self.assertNotIn("containers", self.m.snapshot()["latest"]["edge"])
        self.assertEqual(self.m.scan(True)["edge"]["containers"], "3")
        self.assertEqual(self.m.incidents()[0]["samples"], 2)

    def test_scan_selected_hosts(self):
        self.assertEqual(list(self.m.scan(hosts=["ledger", "edge", "ledger"])), ["ledger", "edge"])
        self.assertEqual({event["host"] for event in self.m.history()}, {"ledger", "edge"})
        self.assertEqual(list(self.m.scan()), list(self.m.hosts))

    def test_scan_unknown_host_contacts_no_host(self):
        with patch.object(self.m, "check") as check:
            with self.assertRaisesRegex(mirror.UserInputError, "Unknown host: 'nope'"):
                self.m.scan(hosts=["edge", "nope"])
        check.assert_not_called()

    def test_scan_host_option(self):
        def run(*args):
            return subprocess.run(
                [sys.executable, str(Path(__file__).with_name("mirror.py")), *args],
                env={**os.environ, "MIRROR_HOME": str(self.root / "cli-state")},
                capture_output=True, text=True, check=False,
            )

        result = run("scan", "--host", "checkout", "--host", "edge")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(json.loads(result.stdout)), ["checkout", "edge"])
        result = run("scan", "--host", "checkout", "--host", "nope")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(result.stderr, "error: Unknown host: 'nope'\n")
        result = run("monitor", "--host", "checkout")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--host requires scan", result.stderr)

    def test_incident_lifecycle(self):
        for value in ["89%", "90%", "94%", "unavailable"]:
            self.m.record("edge", "disk", value)
        incident, = self.m.incidents()
        self.assertIsNone(incident["closed"])
        self.assertEqual(incident["initial"], "90%")
        self.assertEqual(incident["samples"], 3)
        self.m.record("edge", "disk", "85%")
        self.assertIsNotNone(self.m.incidents()[0]["closed"])
        self.m.record("edge", "disk", "98%")
        self.assertEqual(len(self.m.incidents()), 2)

    def test_incidents_command_only_reads(self):
        live = self.live()
        live.record("shop", "disk", "95%")
        live.record("shop", "service", "failed")
        live.record("shop", "disk", "40%")
        history = live.history()

        def incidents(*options):
            out = io.StringIO()
            with (patch.object(mirror.Mirror.__init__, "__defaults__", (None, self.root)),
                  patch("mirror.ssh") as ssh, redirect_stdout(out)):
                mirror.main(["incidents", "--config", str(self.root / "hosts.json"), *options])
            ssh.assert_not_called()
            return [json.loads(line) for line in out.getvalue().splitlines()]

        # The resolved disk incident is the newer update, but the open one comes first.
        self.assertEqual([(i["metric"], i["closed"] is None) for i in incidents()],
                         [("service", True), ("disk", False)])
        self.assertEqual([i["metric"] for i in incidents("--open")], ["service"])
        self.assertEqual(live.history(), history)

    def test_open_option_requires_incidents(self):
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as stopped:
            mirror.main(["scan", "--open"])
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("--open requires incidents", stderr.getvalue())

    def test_connections_commit_or_roll_back_and_close(self):
        with self.m.connect() as db:
            db.execute("INSERT INTO events VALUES(NULL,1,'edge','load','0.1',NULL)")
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")
        with self.assertRaisesRegex(RuntimeError, "stop"), self.m.connect() as failed:
            failed.execute("INSERT INTO events VALUES(NULL,2,'edge','load','0.2',NULL)")
            raise RuntimeError("stop")
        with self.assertRaises(sqlite3.ProgrammingError):
            failed.execute("SELECT 1")
        self.assertEqual([e["result"] for e in self.m.history()], ["0.1"])

    def test_disk_story_opens_ledger_incident_and_isolates_state(self):
        self.assertEqual(list(mirror.STORIES), ["checkout", "disk"])
        default_expected = hashlib.sha256(
            json.dumps([True, self.m.hosts], sort_keys=True).encode()
        ).hexdigest() + ".db"
        self.assertEqual(self.m.path.name, default_expected)

        disk = Mirror(root=self.root, story="disk")
        self.assertNotEqual(disk.path, self.m.path)
        result = disk.scan()
        self.assertGreater(int(result["ledger"]["disk"][:-1]), 90)
        self.assertEqual({h: r["service"] for h, r in result.items()},
                         {"edge": "active", "checkout": "active", "ledger": "active"})
        self.assertEqual(disk.deployment("checkout")["status"], "match")
        incident, = disk.incidents()
        self.assertEqual((incident["host"], incident["metric"], incident["closed"] is None),
                         ("ledger", "disk", True))
        for host in ("edge", "checkout", "ledger"):
            with self.assertRaisesRegex(ValueError, "Only failed or inactive units qualify"):
                disk.request(host)

        # Default checkout story remains untouched and isolated.
        self.assertEqual(self.m.history(), [])
        self.assertEqual(self.m.incidents(), [])
        default_scan = self.m.scan()
        self.assertEqual(default_scan["checkout"]["service"], "failed")
        self.assertEqual(default_scan["ledger"]["disk"], "49%")
        self.assertEqual(self.m.deployment("checkout")["status"], "mismatch")

        with self.assertRaises(mirror.UserInputError):
            Mirror(root=self.root, story="unknown")
        hosts = self.root / "live.json"
        hosts.write_text(json.dumps({"shop": {"service": "shop.service"}}))
        with self.assertRaises(mirror.UserInputError):
            Mirror(hosts, self.root, story="disk")

    def test_story_option_cli(self):
        def run(*args):
            return subprocess.run(
                [sys.executable, str(Path(__file__).with_name("mirror.py")), *args],
                env={**os.environ, "MIRROR_HOME": str(self.root / "story-state")},
                capture_output=True, text=True, check=False,
            )

        disk = run("scan", "--story", "disk")
        self.assertEqual(disk.returncode, 0, disk.stderr)
        disk_data = json.loads(disk.stdout)
        self.assertGreater(int(disk_data["ledger"]["disk"][:-1]), 90)
        self.assertEqual(disk_data["checkout"]["service"], "active")

        default = run("scan", "--story", "checkout")
        self.assertEqual(default.returncode, 0, default.stderr)
        default_data = json.loads(default.stdout)
        self.assertEqual(default_data["checkout"]["service"], "failed")
        self.assertEqual(default_data["ledger"]["disk"], "49%")

        seen = {}
        with (patch.object(mirror.Mirror.__init__, "__defaults__", (None, self.root / "cli-root")),
              patch("web.dashboard", side_effect=lambda eng, port, sso: seen.setdefault("dash", eng)),
              patch("mirror.serve", side_effect=lambda eng: seen.setdefault("mcp", eng)),
              patch.object(mirror.Mirror, "monitor", lambda self_eng, interval, containers=False: seen.setdefault("monitor", self_eng))):
            mirror.main(["dashboard", "--story", "disk"])
            mirror.main(["mcp", "--story", "disk"])
            mirror.main(["monitor", "--story", "disk"])
        for mode in ("dash", "mcp", "monitor"):
            self.assertEqual(seen[mode].story, "disk")
        incident, = seen["dash"].incidents()
        self.assertEqual((incident["host"], incident["metric"], incident["closed"] is None),
                         ("ledger", "disk", True))

        hosts = self.root / "hosts.json"
        hosts.write_text(json.dumps({"shop": {"service": "shop.service"}}))
        for bad in (["incidents", "--story", "disk"],
                    ["scan", "--config", str(hosts), "--story", "disk"],
                    ["scan", "--story", "nope"]):
            result = run(*bad)
            self.assertEqual(result.returncode, 2, (bad, result.stderr))

    def test_snapshot_outlives_replay(self):
        self.m.check("checkout", "service")
        for _ in range(201):
            self.m.record("edge", "load", "0.30")
        snapshot = Mirror(root=self.root).snapshot()
        self.assertEqual(len(snapshot["events"]), 200)
        self.assertEqual(snapshot["latest"]["checkout"]["service"]["result"], "failed")
        self.assertEqual(snapshot["incidents"][0]["host"], "checkout")

    def test_deployment(self):
        image = "sha256:" + "a" * 64
        self.assertEqual(self.m.deployment("checkout")["status"], "mismatch")
        m = self.live()
        with self.assertRaises(ValueError):
            m.deployment("shop")
        m.hosts["shop"].update(container="shop", expected_image=image)
        for raw, verdict in [(f"/shop {image} running", "match"),
                             (f"/shop {image} exited", "not running"),
                             (f"/other {image} running", "unavailable"),
                             ("secret=private", "unavailable")]:
            with patch("mirror.ssh", return_value=raw):
                self.assertEqual(m.deployment("shop")["status"], verdict)
        self.assertNotIn("private", str(m.history()))

    def test_container_policy(self):
        path = self.root / "spec.json"
        for name in ["--all", "bad name", "one;two"]:
            path.write_text(json.dumps({"shop": dict(service="shop.service", container=name,
                                                     expected_image="sha256:" + "b"*64)}))
            with self.assertRaises(ValueError):
                Mirror(path, self.root)

    def test_protocol(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def run():
            params = StdioServerParameters(command=sys.executable, args=["mirror.py", "mcp"],
                                           env={"MIRROR_HOME": str(self.root)})
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                names = {t.name for t in (await client.list_tools()).tools}
                self.assertEqual(names, {"inventory", "cloud_status", "request_rollback", "verify_rollback", "analyze_impact", "check_rollout", "request_container_start", "verify_deployment", "incidents", "diagnose", "request_restart", "timeline", "investigate"})
                result = await client.call_tool("investigate", {"host": "checkout"})
                self.assertFalse(result.isError)
                analysis = await client.call_tool("analyze_impact", {"host": "edge"})
                self.assertFalse(analysis.isError)
                self.assertIn("checkout", str(analysis))
                self.assertIn("failed", str(result))
        asyncio.run(run())
