# Contributing

Tin Can Choir is a command-line tool for sending tasks and replies between AI agents. It runs locally and stores exchanges in a local SQLite database.

## Setup

Tin Can Choir requires Python 3.11 or later. There are no runtime dependencies.

```sh
git clone https://github.com/reluctantfuturist/tin-can-choir.git
cd tin-can-choir
python3 -m pip install -e .
```

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Run the tests before opening a pull request. Add or update tests for behavior you change.

## Pull requests

- Keep each pull request to one change.
- Say what changed and why, in plain language.
- Do not include credentials, private transcripts, or `.choir/` databases in commits, issues, or pull requests. Exchanges can contain whatever the agents were working on; treat them as private.
- Documentation should say plainly what the tool does. Avoid marketing language.

## License

Contributions are licensed under the MIT + NO CLAUDE License (MITNC-1.0), the same license as the project. See `LICENSE`. Contributions included in version 0.2.0 and earlier were made under the Apache License 2.0. See `LICENSE-APACHE.txt`.
