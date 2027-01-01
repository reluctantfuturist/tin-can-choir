# Provider access and data storage

## Local storage

By default, Tin Can Choir stores messages, replies, turn records, failures and reported usage in `.choir/choir.db`. Agent settings are in `.choir/crew.toml`. Set `CHOIR_HOME` to use a different directory. All agents with access to the project database can read its threads.

`choir board --serve` listens on `127.0.0.1` and has no sign-in. Other programs and users on this computer can open the page. It answers only to `localhost`, `127.0.0.1` and names given with `--allow-host`, so that other websites cannot read it through your browser. The page shows agent names, message IDs, usage and failure details, but no message text. It cannot send messages or change settings.

For a live Claude Code turn, Choir matches the launched process with Claude’s session record by PID, user and process start time. It reads child metadata in the matching profile. Local readers need the same Claude profile as the running agent. A paired worker uses its own default profile. Missing or ambiguous metadata can leave the child list empty.

For a live Codex turn, Choir reads Codex’s thread database (`state_5.sqlite` in `$CODEX_HOME`, by default `~/.codex`), read-only. It looks for the one `codex exec` thread in the agent’s working folder that started after the process. This is a heuristic. If several threads match a turn, Choir omits its children. Use separate working folders for concurrent turns. It reads each child’s role, model, status, start time and last activity, and never titles, prompts or file paths. Codex leaves a child open after it finishes until something closes it, so Choir counts an open child as running only while it has written to its thread in the last minute. A finished child can show as running for up to a minute, and a long tool call can show as unknown.

For a live Antigravity turn, Choir reads `agy`’s conversation summary database (`conversation_summaries.db` in `~/.gemini/antigravity-cli`), read-only, and the `brain` folder next to it. It looks for the one top-level conversation in the agent’s working folder whose last input came after the process started. This is a heuristic, like the Codex one: use separate working folders for concurrent turns. A child is a conversation whose first message came from that parent. Depending on the `agy` version, a child’s summary row appears while it runs or only when it stops, so until then its type shows as "Agent". Choir counts a child as running while its transcript has changed in the last minute and its row, if any, says it is busy. It reads the child’s type, status, model, start time and last activity, and never titles, previews, prompts or message text.

None of these CLIs documents these files. Codex numbers its database file and changes the number when the layout changes. Choir opens the highest-numbered file and checks the tables and columns it needs every time it reads. If they have changed, it shows no children and the turn runs as usual. `choir providers` reports which file it found and whether the layout matches. The summary database records its own layout version, which `choir providers` compares with the tested one. The readers were checked against Claude Code 2.1, codex-cli 0.167, the Codex 0.180 source and Antigravity CLI 1.5.5 and 1.6.7 (summary schema 4).

Each snapshot includes up to 64 children, running first. It contains short identifiers derived from filenames, type and model labels, state and an elapsed time estimate based on file modification time. Custom labels can identify a project. The observer skips transcripts and omits prompts, descriptions, file paths and native session IDs. Worker heartbeats carry these fields to the coordinator in addition to the usual machine observations.

The HTML board is a separate file. Deleting the state directory does not delete exported reports, provider records or files an agent created.

## Command-line tools

Claude Code, Codex, Muse Code and the Antigravity CLI run under your user account. Each tool applies its own permissions and sandbox settings. Depending on those settings, it can read files, run commands and send context to its provider. The Claude Code adapter allows the `choir` command for messaging.

Tin Can Choir removes the following environment variables from local tool processes, including version and help checks.

- `OPENROUTER_API_KEY`, `AI_GATEWAY_API_KEY` and all variable names configured through `api_key_env`
- `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY`, `CODEX_API_KEY`, `META_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY` and `AGY_LLM_GATEWAY_API_KEY`

Other environment variables and credentials in files may still be accessible. Check the working directory and permissions before starting an agent.

Claude Code and Codex receive the project's shared subscription readings and queue counts in their assignment context. The Codex account check contacts the provider through its CLI. It sends no task text. See [subscription windows](capabilities.md#subscription-windows).

## Gateways

A gateway agent sends the prompt to the configured endpoint. This can include message text, related requests and previous replies. The gateway receives no direct access to local tools or files.

Store the key in an environment variable and put its name in `api_key_env`. The adapter includes the key in the authorization header and rejects redirects. Check the configured URL before sending work. Both user and agent requests can incur charges.

## Local models

A `local` agent sends the same content to the model server in `base_url`. The server can be another computer on your network. Plain `http` is accepted for private addresses and `.local` names, so prompts, answers and any API key can travel unencrypted. Model servers can also log requests, and one that listens on the network without a key accepts requests from other devices. Use `https` or a server on this computer if that matters for the project.

## Optional model data

`choir capabilities fetch` downloads a public file from Prime Radiant. It does not send project messages or credentials. See [Model capabilities](capabilities.md).
