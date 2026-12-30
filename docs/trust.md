# Provider access and data storage

## Local storage

By default, Tin Can Choir stores messages, replies, turn records, failures and reported usage in `.choir/choir.db`. Agent settings are in `.choir/crew.toml`. Set `CHOIR_HOME` to use a different directory. All agents with access to the project database can read its threads.

`choir board --serve` listens on `127.0.0.1` and has no sign-in. Other programs and users on this computer can open the page. It answers only to `localhost`, `127.0.0.1` and names given with `--allow-host`, so that other websites cannot read it through your browser. The page shows agent names, message IDs, usage and failure details, but no message text. It cannot send messages or change settings.

For a live Claude Code turn, Choir matches the launched process with Claude’s session record by PID, user and process start time. It reads child metadata in the matching profile. Local readers need the same Claude profile as the running agent. A paired worker uses its own default profile. Missing or ambiguous metadata can leave the child list empty.

For a live Codex turn, Choir reads Codex’s thread database (`state_5.sqlite` in `$CODEX_HOME`, by default `~/.codex`), read-only. It looks for the one `codex exec` thread in the agent’s working folder that started after the process. This is a heuristic. If several threads match a turn, Choir omits its children. Use separate working folders for concurrent turns. It reads each child’s role, model, status, start time and last activity, and never titles, prompts or file paths. Codex leaves a child open after it finishes until something closes it, so Choir counts an open child as running only while it has written to its thread in the last minute. A finished child can show as running for up to a minute, and a long tool call can show as unknown.

For Muse Code, Choir looks for one parent session lock open in the launched process under `~/.local/share/muse/sessions`. It uses `lsof` on macOS and `/proc` on Linux. For direct children it reads up to 16 KiB from the start and 4 KiB from the end of each `session.jsonl`. These bytes can include message text. Choir extracts the model, start time and completion state. A terminal event means finished. An open child lock without a terminal event means running. Otherwise the state is unknown. Missing metadata or a blocked process lookup can leave the list empty.

The CLIs do not document these file formats. Codex numbers its database file and changes the number when the layout changes. Choir opens the highest-numbered file and checks the tables and columns it needs every time it reads. If they have changed, it shows no children and the turn runs as usual. `choir providers` reports which file it found and whether the layout matches. The readers were checked against Claude Code 2.1, codex-cli 0.167 the Codex 0.180 source and Muse Code 1.5.1.

Each snapshot includes up to 64 children, running first. It contains short hashed identifiers, type and model labels, state and an elapsed time estimate. Custom labels can identify a project. Choir omits prompts, descriptions, file paths and native session IDs from child reports. Worker heartbeats carry these fields to the coordinator in addition to the usual machine observations.

The HTML board is a separate file. Deleting the state directory does not delete exported reports, provider records or files an agent created.

## Command-line tools

Claude Code, Codex and Muse Code run under your user account. Each tool applies its own permissions and sandbox settings. Depending on those settings, it can read files, run commands and send context to its provider. The Claude Code adapter allows the `choir` command for messaging.

Tin Can Choir removes the following environment variables from local tool processes, including version and help checks.

- `OPENROUTER_API_KEY`, `AI_GATEWAY_API_KEY` and all variable names configured through `api_key_env`
- `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY`, `CODEX_API_KEY` and `META_API_KEY`

Other environment variables and credentials in files may still be accessible. Check the working directory and permissions before starting an agent.

Claude Code and Codex receive the project's shared subscription readings and queue counts in their assignment context. The Codex account check contacts the provider through its CLI. It sends no task text. See [subscription windows](capabilities.md#subscription-windows).

## Gateways

A gateway agent sends the prompt to the configured endpoint. This can include message text, related requests and previous replies. The gateway receives no direct access to local tools or files.

Store the key in an environment variable and put its name in `api_key_env`. The adapter includes the key in the authorization header and rejects redirects. Check the configured URL before sending work. Both user and agent requests can incur charges.

## Local models

A `local` agent sends the same content to the model server in `base_url`. The server can be another computer on your network. Plain `http` is accepted for private addresses and `.local` names, so prompts, answers and any API key can travel unencrypted. Model servers can also log requests, and one that listens on the network without a key accepts requests from other devices. Use `https` or a server on this computer if that matters for the project.

## Optional model data

`choir capabilities fetch` downloads a public file from Prime Radiant. It does not send project messages or credentials. See [Model capabilities](capabilities.md).
