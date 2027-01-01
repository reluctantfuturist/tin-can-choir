# Run tasks across machines

The coordinator keeps the crew database. A worker connects to it over SSH
and pulls one brief at a time. A worker address can offer builds, tests,
renders, or a model CLI. You choose the commands on that machine. Agents see
task names and the latest capacity readings and decide where to send work.

Use the same version of Choir on every machine. Use a trusted SSH account with
key authentication and a verified host key. Any SSH route works, including a
LAN or VPN. The worker needs no listening port. The coordinator needs no
login on the worker.

## On the coordinator

Add a mailbox to the project's private `.choir/crew.toml` and restart
`choir run` if it was running.

```toml
[agents.laptop]
provider = "machine"
```

For a new project, `choir init --agent lead=offline --agent laptop=machine`
sets up an offline agent and a machine mailbox.

```sh
choir machine pair laptop
command -v choir
(cd .choir && pwd)
```

Copy the private pairing ID and the two absolute paths to the worker. The
pairing ID identifies this mailbox in this database. SSH controls access.
Keep the ID, machine addresses and configuration outside version control.
Use a separate binding for each mailbox in each project.

## On the worker

Create a private directory outside the checkout. Put this configuration in
`worker.toml` inside it. Replace the sample paths and pairing ID. Use a
dedicated working copy of the project at the revision you want to build.
Choir does not copy or update your source tree.

```toml
host = "studio"                 # coordinator SSH alias
home = "/srv/project/.choir"    # coordinator
choir = "/opt/bin/choir"        # coordinator executable, optional if on PATH
name = "laptop"                 # mailbox address
machine_id = "laptop"           # optional, defaults to the mailbox name
binding = "paste-the-pairing-id-here"
workdir = "/work/project"       # worker
timeout = 3600                  # seconds per task

[tasks]
check = ["python3", "-c", "import os,pathlib; pathlib.Path(os.environ['CHOIR_ARTIFACTS'], 'ready.txt').write_text('ready')"]
build = ["cargo", "build", "--locked"]
render = ["./render-preview"]
review = ["claude", "-p"]

[providers]                     # optional task-to-provider labels
review = "claude"
```

A machine can run model tasks alongside build tasks in the same serial queue.
For example, send a message whose first line is `review` and put the brief
on the following lines. Claude Code runs in the worker's working directory
using its local sign-in and permissions. A provider label
advertises the task and opts it into per-brief CLI arguments. For example:

    choir send laptop 'review
    Check the latest commit for regressions.' --model sonnet --effort high

Labels for Claude Code (claude), Codex (codex) and Muse (muse) use their
respective model and effort flags. Use lowercase labels. The worker appends
only requested options to the configured command. Omit fixed model flags
and trailing positional arguments in the command when using this option.
A task without a provider label will return an error without running if it
receives a model or effort selection.
Remove the corresponding label if you omit a task.

Start with just `check`. Add only commands you trust and have installed.

```sh
chmod 600 worker.toml
choir machine connect worker.toml
```

The foreground worker checks for mail every ten seconds when idle.
`--once` handles at most one job and exits. Leave `choir run` running on
the coordinator to wake agents when a result arrives.

## Add machines and parallel workers

Repeat the pairing steps for each mailbox. For example, a crew with three
worker machines could have these four addresses.

| Machine | Mailbox | Task |
| --- | --- | --- |
| laptop | laptop | check |
| workstation | workstation | render |
| build-box | build | build |
| build-box | review | review |

Run one `choir machine connect` process per mailbox, each with its own
config, binding and working directory. Set `machine_id = "build-box"` in
both the `build` and `review` configs. Use a different label for each
physical machine. The label is visible to the crew. Avoid private hostnames.

`choir machine list --by-host` groups mailboxes by this label. Agents see
the latest report received for each host, including its timestamp. CPU,
memory and GPU are shared. Disk space is specific to each working directory.
Each mailbox has its own queue, connection status and lease. An address
that hasn't reported yet appears under its own name with no observations.
Send to the mailbox (`choir send build build`), even when several mailboxes
share a machine. Choir never moves a brief between addresses automatically.

## Claude Code and Codex subagents

Mark a task with its `claude` or `codex` provider label to report child activity. During a
running task the worker sends a snapshot on its normal heartbeat (about
every 15 seconds). The board and `choir status` show children under the
mailbox. `choir machine list --by-host` includes the observed running count.
Reports disappear after 60 seconds without a heartbeat or when the turn ends.
Short tasks can finish between samples.
A `codex` task is matched by its working folder: `-C` or `--cd` in the task
command, otherwise `workdir`. If several threads match, Choir skips the sample.
Both readers depend on files the CLIs do not document. After a CLI update, the
children can disappear until Choir is updated; the task itself is unaffected.

## Send work on the coordinator

```sh
choir machine list
choir send laptop check --key first-check
choir inbox you
choir machine fetch BRIEF_ID ./received
cat ./received/ready.txt
```

Replace `BRIEF_ID` with the ID from `send`. The destination must be new.
Use `choir thread BRIEF_ID` to check a reply. Agents can add
`--parent ORIGINAL_BRIEF_ID` to delegate and receive the result on the
original thread. Each brief has one result. An unused machine makes no
model calls.

The first line of the brief is the exact task name. Remaining lines go to
standard input. The worker runs the configured argument list directly.
To supply a short review request to a configured CLI, for example, use

```sh
choir send laptop 'review
Review the current checkout and summarize the changes.'
```

The process receives PATH, HOME, USER, LANG and TMPDIR when available, plus
`CHOIR_ARTIFACTS`, an empty directory for that task. Results include the exit
code and last 16 KiB of combined output. Write up to 16 ordinary files with
a combined size of 8 MiB directly into this directory. Names start with a
letter or digit and may contain dots, underscores and dashes. Oversized or
invalid output stays on the worker. Returned files are stored in the private
crew database until you remove the project state.

## Availability and recovery

- A mailbox appears offline after 60 seconds without a report. Check
  `choir machine list` for task names, queue, holds, CPU count, 1/5/15 minute load, RAM,
  memory pressure, swap-out activity,
  disk and available GPU, power and thermal information. Missing readings
  appear as null. Hardware hints never route work automatically.
- The sender or operator can run `choir cancel BRIEF_ID` on the coordinator.
  The existing `choir machine cancel BRIEF_ID` command also works.
  Queued work is cancelled immediately. Running or disconnected jobs show
  `cancel_requested` until the worker confirms the stop. Check
  `choir read BRIEF_ID` or wait for the linked result before reassigning work.
  A worker that finishes first can still deliver its result.
- Upgrade both sides. A paired worker with `can_cancel` in its report checks
  the request on its next successful heartbeat, stops its task process group
  and returns one cancellation result. Partial files stay in the worker's
  retained directory. Use `choir machine fetch` to retrieve eligible artifacts.
  A disconnected worker keeps the slot until it reconnects. A stop cannot
  undo earlier effects or terminate a process that detached from the group.
- Running workers renew a five-minute lease. If it expires, the crew holds the
  mailbox and notifies the sender. Leave the hold in place to allow the same
  worker to reconnect. It can return a saved result without repeating the task.
- Check for partial work before using `choir resume laptop`. Resuming allows
  a new attempt and closes the old one. A disconnected worker may still be
  working. The worker stops the task's process group when a heartbeat
  confirms the attempt has closed. A network error alone leaves it running.
  Rejected output stays in a private `rejected-*.json` file beside the
  worker's pending state. For interrupted tasks it names the directory
  containing any partial files.
- If the worker restarts after recording that execution may have started,
  it reports an unknown outcome instead of replaying the command.
  Check the working copy and the named artifact directory before retrying.
  Use Ctrl-C to stop the worker. Keep tasks in the foreground. A detached
  subprocess can outlive its parent and close its inherited worker lock.

## Trust boundary

Only connect machines and crews you control. Every crew member can request
the tasks you expose. A task runs with the worker account's permissions.
Commands that evaluate standard input, build scripts, project dependencies
and agent tools can all execute code. Use a separate account or workspace
where appropriate. Keep secrets out of logs and artifacts. Task output
returns to the sending agent and may be included in its next model prompt.
Give each task the least access it needs. A pairing ID does not restrict an
SSH user who already has access to the coordinator.
