# podracer

[![CI](https://github.com/jjmalina/podracer/actions/workflows/ci.yml/badge.svg)](https://github.com/jjmalina/podracer/actions/workflows/ci.yml)

Local-first podcast knowledge platform. Subscribes to RSS feeds, downloads
episodes, transcribes them with speaker diarization, and summarizes them
with an LLM. Browse the result in a local web UI or query the SQLite
database directly.

For the longer "why" and target architecture, see
[docs/README.md](docs/README.md).

## Requirements

- Python 3.10–3.13
- [uv](https://docs.astral.sh/uv/) for dependency management
- One transcription backend:
  - **Deepgram** (cloud, default) — no GPU needed, ~$0.0043/min
  - **whisperx-http** (self-hosted) — needs an NVIDIA GPU and the `whisper`
    extra; see [docs/whisper-service.md](docs/whisper-service.md)
- One summarization backend:
  - **OpenRouter** (cloud, default) — pay-per-use
  - Or a local Ollama / vLLM running an OpenAI-compatible endpoint

## Install

Debian/Ubuntu:

```bash
git clone https://github.com/jjmalina/podracer.git
cd podracer

# Foundational install: apt packages, uv, venv, symlinks into ~/.local/bin.
# Slim by default — no torch/whisperx.
bash scripts/setup.sh

# To also pull torch + whisperx for the local whisper service (~3 GB, GPU):
bash scripts/setup.sh --with-whisper
```

The script is idempotent — safe to re-run after `git pull` or to add the
whisper extra later.

### Manual install (other distros, or if you don't want the script)

```bash
# Install uv however you prefer: https://docs.astral.sh/uv/getting-started/installation/

uv sync                  # slim
# OR: uv sync --extra whisper

# Put the entry-point scripts on PATH (shebang hard-codes the venv's Python)
mkdir -p ~/.local/bin
ln -sf "$PWD/.venv/bin/podracer"         ~/.local/bin/podracer
ln -sf "$PWD/.venv/bin/podracer-whisper" ~/.local/bin/podracer-whisper
```

### Credentials

Drop API tokens in `.credentials/` (gitignored) or set env vars:

```bash
mkdir -p .credentials
echo "<deepgram-key>" > .credentials/deepgram_token
echo "<openrouter-key>" > .credentials/openrouter_token
echo "<anthropic-key>" > .credentials/anthropic_token   # for --backend anthropic
# For whisperx diarization only:
echo "<huggingface-token>" > .credentials/hf_token
```

See [docs/configuration.md](docs/configuration.md) for the full layered
config (TOML → credentials files → env vars → CLI flags).

## Quick start

```bash
# Discover a podcast
podracer search "Huberman Lab"

# Subscribe by RSS feed URL
podracer subscribe https://feeds.megaphone.fm/hubermanlab

# Browse episodes
podracer episodes <podcast_id>

# One-shot pipeline: download → transcribe → summarize
podracer process <episode_id>

# Or run the web UI and read in a browser
podracer serve --host 0.0.0.0 --port 8080
# → http://localhost:8080
```

> **Note on database location.** `podracer` defaults to `./data/podracer.db`
> (relative to your current directory). If you want one DB regardless of
> where you invoke from, set `PODRACER_DB=/abs/path/podracer.db` in your
> environment, or set an absolute `db_path` in `config.toml`.

## Run as a daemon

For unattended operation (auto-sync feeds + process new episodes):

```bash
# One-shot dry run from the repo — sync feeds, enqueue new episodes, drain
podracer worker --once
podracer status

# Install as systemctl --user services (web + worker, restart on failure,
# starts at boot via loginctl enable-linger). Sets up XDG config + data so
# the daemons don't share state with your dev checkout.
bash scripts/install-systemd-user.sh

# Tail the logs
journalctl --user -u podracer-worker -f
journalctl --user -u podracer-web -f
```

The install script creates:
- `~/.config/podracer/config.toml` (seeded from `deploy/config.toml.template`)
- `~/.local/share/podracer/podracer.db` + `media/`
- `~/.config/podracer/.credentials/` (copied from the repo's `.credentials/`
  on first install)

**Dev vs daemon isolation.** Running `podracer` from `~/code/podracer/`
uses the in-repo `config.toml` and `data/`. Running it from anywhere else
(or via the systemd units, which have `WorkingDirectory=%h`) uses the XDG
config and data. Same binary, different state.

### Logging

Logs go to stderr. The format is set in `config.toml` under `[logging]`, or
overridden by the `PODRACER_LOG_FORMAT` env var (env wins, matching the rest of
the config layering):

```toml
[logging]
format = "auto"   # auto | console | json
```

| Value | Behavior |
|-------|----------|
| `auto` (default) | Human-readable when stderr is a TTY; JSON (one object per line) otherwise. |
| `console` | Force human-readable. |
| `json` | Force JSON — handy for log shippers / aggregation. |

So an interactive `podracer <cmd>` is readable, and the systemd services emit
JSON automatically — no config needed either way. Operational events carry typed
fields (e.g. `llm_call` logs `backend`, `model`, `input_tokens`, `output_tokens`,
`total_tokens`; worker jobs carry `episode_id`/`job_id`), so a JSON-aware backend
can aggregate them (e.g. tokens-by-model).

### Error reporting (Sentry / GlitchTip)

Set a DSN to report exceptions to a Sentry-compatible backend (e.g. GlitchTip).
Configure it in `config.toml`, or override with the `SENTRY_DSN` env var (env
wins, same layering as everything else):

```toml
[sentry]
dsn = "https://<key>@errors.example.com/<project-id>"
```

Unset = off, so local dev and the CLI are unaffected. Web request exceptions are
captured via the FastAPI integration; worker job failures are captured explicitly
(tagged with `episode_id`/`job_kind`). Optional `PODRACER_ENV` sets the Sentry
environment (default `production`).

Auto-processing is governed per podcast by its subscription date: on each
sync the worker queues episodes **published after you subscribed** that have
no summary yet. Older episodes are never auto-processed. Syncing — the
worker's scheduled sync, the podcast page's "Sync latest N episodes" button,
"Sync All", and the `subscribe`/`sync` CLI defaults — fetches only the newest
N entries of a feed (`SYNC_EPISODE_LIMIT`, 10) into the episode list; it does
not transcribe anything by itself. To process older episodes, queue them from
the episode page, or pull more of the back catalogue with an explicit CLI
`podracer sync <id> --limit <n>` and queue what you want (a deliberate
command, not a button: on 2026-09-17 an unbounded sync auto-queued 274
episodes and ~13k minutes of paid transcription).

When a show changes host and its old feed stops working, use `podracer
move-feed <id> <new_feed_url>` rather than subscribing again. The new feed
usually gives every episode a new GUID, so a fresh subscription (or a bare URL
change) would list and transcribe recent episodes a second time. `move-feed`
matches stored episodes by title and keeps their transcripts and summaries.

## CLI reference

```
podracer search <query>            # find podcasts
podracer subscribe <feed_url>      # add a subscription
podracer unsubscribe <podcast_id>
podracer move-feed <podcast_id> <feed_url>  # show changed host; try --dry-run first
podracer list                      # show subscriptions
podracer episodes <podcast_id>     # list episodes
podracer sync [podcast_id]         # pull new episodes from feed(s)
podracer download <episode_id>     # download audio only
podracer transcribe <episode_id>   # transcribe (Deepgram or whisperx-http)
podracer summarize <episode_id>    # summarize via LLM
podracer process <episode_id>      # all of the above end-to-end
podracer serve                     # start web UI
podracer worker [--once]           # daemon loop
podracer status [--json]           # queue + watermark state
```

All commands accept `--json` and `-v/--verbose` flags.

## Architecture quick reference

```
                    SQLite (WAL)
                   ┌────────────────────────────┐
                   │ podcasts │ episodes │ jobs │
                   └─────▲──────▲──────────▲────┘
                         │      │          │
                ┌────────┴┐  ┌──┴──┐   ┌───┴───┐
                │   web   │  │ CLI │   │worker │
                │  :8080  │  │     │   │       │
                └─────────┘  └─────┘   └───┬───┘
                                           │
                  ┌────────────────────────┼───────────────────────┐
                  ▼                        ▼                       ▼
            Deepgram /            podracer-whisper                OpenRouter /
            whisperx-http         (separate process,              vLLM / Ollama
                                  optional GPU host)
```

See [docs/](docs/) for the planning documents and per-feature notes.

## Development

```bash
# Lint
.venv/bin/ruff check podracer/

# Type-check
.venv/bin/ty check podracer/

# Run the web UI with auto-reload
podracer serve --reload

# Run the whisper service (requires the `whisper` extra)
python -m podracer.whisper_service
```

See [CLAUDE.md](CLAUDE.md) for repo-specific coding rules.
