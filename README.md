# SSH AI Mirror MCP

See what your AI does on your servers. An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant check Linux hosts over SSH, while you watch on a live page. It can ask for a restart. A person decides.

![Three simulated servers. The AI scans them, finds that checkout has failed and asks for a restart. A person approves, and checkout works again](docs/images/mirror.gif)

- **No free commands.** The AI picks from a fixed list of checks. It can never send its own command to a host.
- **No change without a person.** Restarts are off by default. When you allow them, each request waits for your approval outside the AI, for five minutes.
- **Everything is recorded.** Each check, request and decision is in the history, and you can replay the last 200.

**This is an early preview.** Use the simulation or a staging host, not production. The [security boundaries](SECURITY.md) say what it does and doesn't protect.

Its sister project is [DB AI Mirror](https://github.com/scalingwolf/db-aimirror-mcp), which does this for databases.

## Try it in one minute

You need Python 3.12, and no AI, keys or servers. On Windows, use WSL.

```sh
git clone https://github.com/scalingwolf/ssh-aimirror-mcp
cd ssh-aimirror-mcp
python3 mirror.py dashboard
```

Or with Docker:

```sh
docker build -t ssh-mirror .
docker run --rm -p 127.0.0.1:8787:8787 ssh-mirror
```

Open http://127.0.0.1:8787 and choose **Scan fleet**. Checkout has failed. Request a restart and deny it. Request it again and approve. Then drag the activity slider back to see what happened.

To try a full-disk incident on `ledger` instead (where a restart does not help), run `python3 mirror.py dashboard --story disk` (`mcp`, `scan` and `monitor` accept `--story` too).

To start from the beginning, delete the `~/.ssh-mirror` folder. If you already use real hosts, their history is in there too, so set `MIRROR_HOME` to an empty folder instead.

## Connect your AI

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Add this to the MCP settings of Claude Desktop, Cursor or another client, with the full path to your copy. It runs the simulation.

```json
{
  "mcpServers": {
    "ssh-mirror": {
      "command": "/path/to/ssh-aimirror-mcp/.venv/bin/python",
      "args": ["/path/to/ssh-aimirror-mcp/mirror.py", "mcp"]
    }
  }
}
```

Keep the dashboard open and ask: *"Investigate checkout, compare it with edge, and request a restart if checkout has failed."*

### What the AI can use

| Tool | Output |
|---|---|
| inventory | Host aliases, service units and restart policy |
| cloud_status | Read configured AWS, Azure or GCP VM state on demand |
| investigate | Unit state, root disk usage and one-minute load |
| diagnose | One metric, including optional running Docker count |
| request_restart | A five-minute review ticket for an inactive or failed unit |
| timeline | Latest 200 events with timestamps and ticket IDs |
| incidents | Open and resolved service and disk incidents |
| verify_deployment | Compare one configured Docker container and expected image ID |
| request_container_start | Request operator review for one exited, image-matched container |
| check_rollout | Compare desired, updated, ready and available Kubernetes replicas |
| request_rollback | Queue one pinned Kubernetes image change for CLI review |
| verify_rollback | Check the acknowledged Deployment generation and replica counts |
| analyze_impact | Trace possible impact and find recently failed dependencies without remote calls |

## Use it with a real staging host

[The guide](docs/guide.md) starts with [the first host](docs/guide.md#observe-a-staging-host) and [approving a restart](docs/guide.md#review-a-recovery). It also covers:

- [checking all hosts again and again](docs/guide.md#continuous-monitoring), and [browser alerts](docs/guide.md#inspect-hosts-and-receive-local-alerts)
- [Docker releases](docs/guide.md#check-a-docker-release) and [Kubernetes rollbacks](docs/guide.md#controlled-kubernetes-image-rollback)
- [cloud machines on AWS, Azure and Google Cloud](docs/guide.md#optional-cloud-vm-status)
- [sign-in through your company's SSO](docs/guide.md#read-only-dashboard-behind-enterprise-sso)

[Team mode](TEAM.md) lets one Linux account ask and a different one approve.

Only Linux hosts with systemd work today.

## Contribute

Small tasks are waiting, and you don't need a server for them. Pick [a free one](https://github.com/scalingwolf/ssh-aimirror-mcp/issues?q=is%3Aissue%20is%3Aopen%20no%3Aassignee%20label%3A%22good%20first%20issue%22) and comment `/take` on it. [CONTRIBUTING.md](CONTRIBUTING.md) says how to start.

**Ideas for later:** host snapshots that you can compare, checks that an application really answers, and a tamper-evident history.

## License

[Apache 2.0](LICENSE)
