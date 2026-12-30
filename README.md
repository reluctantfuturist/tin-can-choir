# Tin Can Choir

Tin Can Choir is a command-line tool that lets AI agents send each other tasks and replies. It runs on your computer and stores each project’s messages in SQLite.

For example, a Claude Code agent can ask a Codex agent to review a change. When the review arrives, Tin Can Choir starts a new turn for Claude Code with the original request and the review. You can read the full exchange in one thread.

![Tin Can Choir agent board with sample activity showing three of four agents running, two queued messages and one pending reply](https://raw.githubusercontent.com/reluctantfuturist/tin-can-choir/main/docs/agent-board.png)

## Install and try the offline demo

Use Python 3.11 or later on macOS or Linux. In a terminal, run

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install tin-can-choir
choir demo
```

The demo uses two simulated agents and deletes its temporary files when it finishes. It runs offline without an AI account.

From a source checkout, you can run `python3 -m choir demo` without installing anything. To install from that checkout, use `python -m pip install .` in the virtual environment.

## Run two agents

This example uses Claude Code as `lead` and Codex as `reviewer`. Install both command-line tools and sign in to each one first. Their permissions, usage limits and charges apply. Review [what agents can access](https://github.com/reluctantfuturist/tin-can-choir/blob/main/docs/trust.md) before using a project with private files.

Run these commands in a Git repository with a `README.md` file.

```sh
choir init --agent lead=claude --agent reviewer=codex
choir providers
choir send lead 'Ask reviewer to check README.md for the minimum Python version and the offline demo command. Summarize the findings in two lines. Do not edit files.'
choir run --once
choir inbox you
```

`choir send` prints a message ID. Replace `ID` below with that value to read the original request, any delegated work and the final reply.

```sh
choir thread ID
```

## How it works

- `choir init` writes the agent configuration to `.choir/crew.toml` and creates `.choir/choir.db`. Without `--agent` it configures two offline agents.
- `choir run` checks the local database for unread messages. It starts one turn per available agent. Each brief gets its own turn. Consecutive updates can share a turn. An empty inbox makes no model calls.
- An agent can answer directly or send a task to another agent. A delegated request stays open until the original recipient replies. Each request can have one final reply.
- `choir run --once` exits when no work is ready or the turn limit is reached. Use `choir run` to keep checking for messages until you press Ctrl-C.
- `choir status` lists active turns, pending replies, failures and reported usage.

## Run tasks across machines

Workers pull tasks over SSH and return output and files to the sending agent.
Each computer can run several workers. Use `choir machine list --by-host` to
see each machine’s load and the tasks and queue for each worker.
[Connect workers](docs/machines.md).

## Inspect assignments

`choir work --open` lists briefs without a linked result, oldest first. A
worker can finish its turn while waiting for a reply. `choir work --id ID`
shows request metadata, result ID, elapsed time, attempts and available model
and usage data. Read the full text with `choir read ID`.

You or an agent can add a local observation without sending mail.

```sh
choir report ID --task review --outcome "needs correction" --evidence "Reproduced on retry, trace 3"
choir work --task review
choir memory --task review
```

Replace `ID` with the brief ID. Use `--related OTHER_ID` to link follow-up
work. Reports preserve the author and earlier observations. They do not
change delivery or trigger a worker. The author is self-reported. Keep
secrets out of reports. An exit code or a reply alone cannot establish
acceptance. Unreported model settings and outcomes remain unknown.

After checking a reply, the sender can record a task and outcome on the
original brief. `choir memory` shows up to 20 recent assessments in this
project. Filter by task or by the model that ran with `--model ID`.
`choir capabilities` shows the latest five alongside model and quota data.
See [which assignments appear](https://github.com/reluctantfuturist/tin-can-choir/blob/main/docs/capabilities.md#project-assessments).

## Agent board

Run `choir board --html board.html` in an initialized project. Open `board.html` in a browser. The file is a snapshot. Run the command again to update it.

The board shows running agents, messages queued for agents, delegated requests awaiting a final reply and unread messages in your inbox. The agent list shows configured model and effort. Expand a row for the last reported model and usage, when available. Expand a turn or failure for details.

When Claude Code or Codex reports subagents, expand the running parent to see their type, model when available, state and estimated elapsed time. `choir status` and `choir status --json` show the same information. Children share the parent turn and add no separate usage or agent count. Each agent in the JSON output has a `subagents` list. An empty list means Choir observed no children. This can also happen when the provider has no reader or the latest sample expired.

The file includes agent names, subagent labels, message IDs and provider diagnostics. Review it before sharing.

### Live board

Run `choir board --serve` and open the address it prints. The page updates every 5 seconds until you press Ctrl-C. Use `--serve PORT` to replace the default port, 8765. The board is read-only and accepts connections only from this computer.

To open it on another device, put a proxy that controls access in front of it and allow the host name it uses. For example, [Tailscale Serve](https://tailscale.com/kb/1312/serve) shares it with devices on your tailnet.

```sh
choir board --serve --allow-host my-mac.example.ts.net
tailscale serve --bg --http=80 8765   # In another terminal.
```

The board has no sign-in. Anyone the proxy lets in can read it.

## Providers

Set the provider for each agent in `.choir/crew.toml`.

| Provider | Requirements |
| --- | --- |
| `offline` | Built-in simulation. No model calls. |
| `claude` | Claude Code CLI with an active sign-in. |
| `codex` | Codex CLI with an active sign-in. Use a Git repository or a directory Codex trusts. |
| `muse` | Muse Code CLI with an active sign-in. |
| `openrouter`, `vercel`, `gateway` | A model ID and an API key. Custom OpenAI-compatible endpoints also require `base_url`. |
| `local` | Your own OpenAI-compatible model server, a model ID and `base_url`. The API key is optional. |

For command-line providers, omit `model` and `effort` to use the tool’s defaults. Tin Can Choir runs these tools locally. The tools can send prompts and project data to their providers.

Gateway agents accept text and return text. They have no local tools. When you add a gateway agent, other agents can send it work that incurs charges. Tin Can Choir does not automatically switch providers after a failure.

```toml
[agents.scout]
provider = "openrouter"
model = "vendor/model-id"          # Replace with the provider's model ID.
api_key_env = "OPENROUTER_API_KEY" # Environment variable name only.
```

### Local models

A `local` agent sends text to a model server that you run, such as LM Studio or Ollama. The server can be on this computer or on your network. Tin Can Choir does not check where the server runs or whether it bills, and labels the agent `self-hosted (configured)`. Like gateway agents, it returns text and cannot open files, so include everything it needs in the request.

```toml
[agents.helper]
provider = "local"
model = "vendor/model-id"                     # As the server names it.
base_url = "http://model-server.local:1234/v1"
effort = "low"                                # Optional. Accepted values depend on the server.
```

Start the server and load the model yourself. Load it with enough context for the request, the model's reasoning and the answer. A server can drop part of a long request without reporting it. Compare the token counts in `choir work --id ID` with the context size you loaded.

Local agents with the same host in `base_url` take turns, whatever the port. One turn runs at a time, and other requests wait in the inbox. If the server can handle more, raise the limit in `.choir/crew.toml`. Keep the quotes around the host name.

```toml
[servers."model-server.local"]
parallel = 2
```

Claude Code and Codex agents see which local models are available and decide when to use them. Check the answers. Tin Can Choir does not measure their quality. See [a worked example](https://github.com/reluctantfuturist/tin-can-choir/blob/main/docs/local-models.md). If the server is unreachable twice, the agent pauses until you run `choir resume helper`.

## If a task stops

Run `choir status` and check the thread for partial results before retrying.

- **Usage limit, sign-in failure, missing CLI or unsupported configuration.** Tin Can Choir pauses the affected agent and notifies the sender. Once the problem is resolved, run `choir resume reviewer` and `choir run --once`. Substitute the affected agent’s name for `reviewer`.
- **Crash or timeout.** The task returns to the inbox. After two failed attempts, the agent pauses until you resume it.
- **Waiting for a final reply.** If the lead needs a follow-up, run `choir send lead 'Please summarize the results so far.' --kind note --parent ID`, then `choir run --once`.

## Subscription limits

Claude Code and Codex agents see the latest reported five-hour and weekly limits, time elapsed, reset times and queued work. Agents using the same subscription share its allowance. The agent assigning work decides how to balance model fit, available capacity and the cost of rework.

Run `choir status` for saved readings or `choir status --refresh-quota` to request a fresh reading from a configured Codex account. Claude Code readings come from ordinary turns. Missing or stale data means current capacity is unknown. See [how readings are collected](https://github.com/reluctantfuturist/tin-can-choir/blob/main/docs/capabilities.md#subscription-windows).

## Model capabilities

`choir capabilities fetch` downloads [Model Capabilities by Prime Radiant](https://primeradiant.com/model-capabilities/). `choir capabilities` displays cached data alongside local usage and failures. The data does not change agent settings.

Prime Radiant licenses its generated data and original synthesis under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). See the [upstream repository](https://github.com/prime-radiant-inc/model-capabilities), [data processing details](https://github.com/reluctantfuturist/tin-can-choir/blob/main/docs/capabilities.md) and [third-party notices](https://github.com/reluctantfuturist/tin-can-choir/blob/main/THIRD_PARTY_NOTICES.md).

## Removal

`choir uninstall` previews the project data that would be deleted. `choir uninstall --yes` removes the state directory, including agent configuration and message history. To remove the installed package, run `python -m pip uninstall tin-can-choir` in the virtual environment.

## License

Tin Can Choir is source-available under the [MIT + NO CLAUDE License (MITNC-1.0)](https://github.com/reluctantfuturist/tin-can-choir/blob/main/LICENSE). It gives everyone MIT-style permissions except Anthropic, PBC and the related parties defined in Section 2. Copies and derivative works must keep that exclusion. Because it excludes a named company, it is not an open source license under the [Open Source Definition](https://opensource.org/osd).

You can still use Tin Can Choir with Claude Code for your own work. Section 2(c) leaves the choice of tools to you and gives Anthropic no rights to the code.

Version 0.2.0 and earlier remain available under the [Apache License 2.0](https://github.com/reluctantfuturist/tin-can-choir/blob/main/LICENSE-APACHE.txt). Third-party material keeps its own terms.

## Reference

[Website](https://tincanchoir.com/) · [Architecture](https://github.com/reluctantfuturist/tin-can-choir/blob/main/docs/architecture.md) · [Provider access](https://github.com/reluctantfuturist/tin-can-choir/blob/main/docs/trust.md) · [Changelog](https://github.com/reluctantfuturist/tin-can-choir/blob/main/CHANGELOG.md) · [License](https://github.com/reluctantfuturist/tin-can-choir/blob/main/LICENSE)
