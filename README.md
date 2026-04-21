# Action Pinning by SHA - Stay safe against supply chain attacks

This script ensures that all `uses:` in workflows point to an **exact commit SHA** instead of mutable tags (e.g., `@v6`). This protects the CI supply chain: a tag can be rewritten by a third party, but a SHA never changes.

## What the script does

For each `uses:` line in the workflow files:

- **Semver tags** (`@v6`, `@0.35.0`) → resolves to the SHA of the latest tag within the same major (or major+minor) series.
- **Already pinned SHAs** (`@abc123… #v6.0.0`) → checks if there is a newer patch in the same series and updates if necessary.
- **Branch refs** (`@main`, `@master`, `@releases/v1`) → ignores with a warning.
- **Reusable workflows** (`owner/repo/.github/workflows/foo.yaml@ref`) → ignores with a warning.
- **Newer major available** → when a version in a higher major than the current series exists, the script notifies the user without applying it automatically (unless `--update-latest` is used).

## Output format after pinning

```yaml
# Before
uses: actions/checkout@v6

# After
uses: actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd #v6.0.2
```

## Prerequisites

- [Devbox](https://www.jetify.com/devbox) installed, or `uv` available in the PATH.
- GitHub Token with read permissions for public repositories:

```bash
export GITHUB_TOKEN=ghp_xxxxxxxxxxxx
```

## Execution modes

### Using Devbox

If you have [Devbox](https://www.jetify.com/devbox) installed, you can use the predefined scripts:

```bash
devbox run pin_actions          # Apply (series)
devbox run pin_actions_check    # Check (series)
devbox run pin_actions_latest   # Apply (global)
devbox run pin_actions_latest_check  # Check (global)
```

Devbox automatically provides Python 3.14 and `uv` in an isolated development environment.

### Using uv directly

If you prefer to run directly with `uv`:

| Mode | Command | What it does |
|---|---|---|
| **Apply (series)** | `uv run pin-actions` | Pins each action to the latest SHA within the same major series. Modifies files. |
| **Check (series)** | `uv run pin-actions --check` | Reports what would be changed, **without modifying files**. Returns exit 1 if there are pending updates — useful as a CI gate. |
| **Apply (global)** | `uv run pin-actions --update-latest` | Pins each action to the latest SHA **globally**, crossing major versions (e.g., `@v5` → SHA of `v7.0.1`). Modifies files. |
| **Check (global)** | `uv run pin-actions --check --update-latest` | Reports what would be changed by the global mode, **without modifying files**. Returns exit 1 if there are pending updates. |

## Output examples

**Update within the series (`--update-series`, default):**

```console
📄 build.yaml  .github/workflows/build.yaml
  ↑  docker/build-push-action  v6  →  10e90e364522…  #v6.19.2
         ↳ newer major available: v7.0.1  [use --update-latest to apply]
  ·  Co-qn/google-chat-notification@releases/v1  — branch ref
```

**Action already at the top of the series, but with a higher major available:**

```console
    ✓  actions/checkout  de0fac2e… #v6.0.2  — already at series latest v6.0.2
         ↳ newer major available: v7.0.0  (abc123def456…)
            choose one and set it in the code, or run --update-latest to apply automatically
```

**Summary:**

```console
  17 updated in 8 file(s)  ·  3 skipped  ·  2 newer major(s) available
```

## Series logic

| Current pin | Searched series | Result example |
|---|---|---|
| `@v6` | `v6.*.*` | `v6.19.2` |
| `@v4.2` | `v4.2.*` | `v4.2.9` |
| `@v6.0.0` | `v6.0.*` (major+minor) | `v6.0.9` |
| `@0.35.0` | `0.35.*` (no `v` prefix) | `0.35.4` |

## Usage as CI gate

Add to your workflow to ensure no outdated SHA is merged:

```yaml
jobs:
  pin-check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd #v6.0.2
      - uses: astral-sh/setup-uv@f0ec1fc3b38f5e7cd731bb6ce540c5af426746c0 #v6.1.0
      - run: uv run pin-actions --check
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
```
