# Linux installation and troubleshooting

Supported baseline: Arch Linux and derivatives. Debian/Ubuntu and Fedora are supported by Playwright's `install-deps`; they are not archived as clean-platform-verified for this release.

## Clean install

```bash
git clone https://github.com/krm1Dre4m/uit-mcp.git
cd uit-mcp
./setup.sh
codex mcp list
```

The installer asks before installing uv or system packages. If `~/.local/bin` or `~/.cargo/bin` is not on `PATH`, setup finds those binaries itself, but Codex sessions started from a login shell also need the directory on `PATH`.

## Installation problems

**`uv` not found after installation**

```bash
export PATH="$HOME/.local/bin:$PATH"
uv --version
./setup.sh
```

Add that `export` to your shell profile if needed. The installer deliberately does not modify shell profiles.

**Python or dependencies fail**

```bash
uv sync --frozen
./setup.sh
```

`.python-version` is authoritative. Do not replace it with a system Python or add a `requirements.txt`.

**Playwright Chromium download fails**

```bash
uv run --no-sync playwright install chromium
```

Check free space, proxy settings, and access to `cdn.playwright.dev`. Then rerun `./setup.sh`.

**Playwright starts but reports missing libraries**

On Arch:

```bash
sudo pacman -S --needed nss nspr atk at-spi2-atk at-spi2-core libcups libdrm dbus \
  libxkbcommon libxcomposite libxdamage libxfixes libxrandr mesa pango cairo \
  alsa-lib libx11 libxcb libxext libxrender libxi libxtst libxshmfence gtk3
```

Playwright's bundled `install-deps` assumes Debian/Ubuntu package names and fails on Arch, so setup installs the mapping above after consent. On Debian/Ubuntu:

```bash
sudo npx --yes playwright install-deps chromium
```

**`libgbm` or `cups` “not found” checks**

Use the distro package that provides GBM (`mesa` on Arch, `libgbm1` on Debian/Ubuntu) and CUPS (`libcups` on Arch, `libcups2` on Debian/Ubuntu). Do not force-remove a package solely because its name differs.

## Authentication

Reuse is automatic: a valid saved session is left untouched. If you see `expired` or `disconnected`:

```bash
uv run --no-sync uit-mcp-login
./setup.sh
```

Complete UIT SSO/MFA in the browser, return to the terminal, and press Enter. The session file lives at `${XDG_DATA_HOME:-$HOME/.local/share}/uit-mcp/auth-state.json` with mode `0600`. Never copy it into the repository or a prompt.

## Codex, PATH, and sandbox

The installer registers absolute paths:

```bash
codex mcp get uit-courses --json
```

`command` must be the resolved uv path and `args` must include `--directory /absolute/path/to/uit-mcp`. This is what lets Codex start the server outside the repository. If you move the checkout, rerun `./setup.sh`.

Codex's sandbox can block filesystem writes or network access independently of the MCP server. Do not disable sandboxing globally. Approve the specific command or add the intended output directory through Codex's normal permission/approval flow. Read-only course access needs no additional grant; downloading into a directory outside Codex's writable roots does.

Chromium can also fail at startup inside Codex's own sandbox with `sandbox_host_linux` or `shutdown: Operation not permitted`, while the same browser starts normally in a terminal. This is a Codex sandbox restriction, not a missing Arch package. Run `./setup.sh` from a normal terminal (or approve that setup command outside the sandbox); do not use `--dangerously-bypass-approvals-and-sandbox`.

On this environment, the subprocess MCP stdio handshake can also hang inside Codex's sandbox even though a direct handshake and Codex-invoked `tools/list` succeed outside it. Verify MCP startup outside the sandbox before treating it as a project failure:

```bash
./setup.sh --skip-login
uv run --no-sync uit-mcp-doctor
```

If a tool starts but cannot write, check:

```bash
codex mcp get uit-courses --json
ls -ld "${XDG_DATA_HOME:-$HOME/.local/share}/uit-mcp"
```

The data directory must be writable by your user. If a sandbox denial is reported, approve the exact filesystem request or relaunch Codex with the approved workspace/`--add-dir` configuration rather than using `--dangerously-bypass-approvals-and-sandbox`.

## Updating and repair

```bash
git pull --ff-only
./setup.sh
```

Running setup again is the repair path. It reuses a valid session, preserves already-downloaded files, leaves unrelated Codex entries untouched, and replaces only the `uit-courses` registration when its paths are stale.

If setup is interrupted:

- interruption during `uv sync`: rerun `./setup.sh`;
- interruption during Playwright download: rerun setup; Playwright resumes or reuses complete files;
- interruption after registration but before login: run `uit-mcp-login`, then setup again;
- stale Codex entry: `codex mcp remove uit-courses`, then `./setup.sh`.

## Verification

```bash
uv run --no-sync uit-mcp-doctor
codex mcp list --json
```

Start a new Codex session from `/tmp` or your home directory and ask for `get_auth_status`. A `connected` state confirms authentication; a successful tool call confirms the MCP process started outside the repository.

### Optional automatic reauthentication

To enroll credentials, run `uv run --no-sync python -m uit_mcp.setup --save-credentials` and complete the visible UIT login. This requires a working, unlocked desktop keyring (for example, Secret Service). If keyring support is unavailable, enrollment and recovery stop without writing credentials to a file. Status and removal are available with `uv run --no-sync uit-mcp-login --credential-status` and `uv run --no-sync uit-mcp-login --disable-saved-credentials`. See [authentication setup](AUTHENTICATION.md) for the local-storage and confirmed-origin behavior.
