# OPSWAT Docs Markdown exporter

Download [OPSWAT Docs](https://www.opswat.com/docs) as one Markdown file per page, organised by product, version and section. The exporter reads DeveloperHub's page index and preserves nested navigation folders. Images and attachments stay linked in the Markdown.

**Public downloads need no account or API key.** The script requires Python 3.10 or newer and uses only the standard library.

## Try it with three pages

Run these commands in a terminal. On Windows, use `py -3` in place of `python3` if needed.

```bash
git clone https://github.com/lewOc/docs_opswat_scrape.git
cd docs_opswat_scrape
python3 --version
python3 developerhub_export.py --public-only --project-path /docs/mdcore --limit-pages 3 --output ./opswat-docs
```

Open `opswat-docs` inside the repository. A successful first run in an empty folder reports `3 downloaded, 0 skipped, 0 failed`. Run the same command again to check that it skips all three files.

## Where the files go

The path pattern is `<output>/<product>/<version>/<section>/<optional parent folders>/<page>.md`. The example above produced this tree for MetaDefender Core v5.25.1. The version and first three pages can change as OPSWAT updates its documentation.

```text
opswat-docs/
├── export-summary.json
├── manifest.jsonl
└── metadefender-core/
    └── v5.25.1/
        └── cloud-deployment/
            └── AWS/
                ├── aws-database-services.md
                ├── aws-deployments.md
                └── aws-deployments/
                    └── autoscaling-ec2-deployment.md
```

A page with children can have both a Markdown file and a folder with the same name. Each additional product gets its own folder under the output directory. Without `--output`, the exporter writes to `./developerhub-export/` relative to your current directory.

| File | What to check |
| --- | --- |
| `export-summary.json` | Selected projects and versions, progress, download totals and `discovery_errors`. Check for `"status": "finished"`, zero failures and an empty discovery error list. |
| `manifest.jsonl` | One JSON record per downloaded or skipped page with its ID, title, relative path, source URL, size and SHA-256 hash. |
| `errors.jsonl` | Failed pages and error messages. A successful run clears this file. |

## Choose what to download

**Preview the public catalogue** without writing files. A dry run still fetches project metadata.

```bash
python3 developerhub_export.py --public-only --dry-run
```

**Download the public catalogue** with the first published version in each project's display order. This can take thousands of requests. The exporter discovers products linked from the OPSWAT Docs landing page.

```bash
python3 developerhub_export.py --public-only --output ./opswat-docs
```

**Select products** by copying the product part of the URL. For example, use `/docs/mdcore` from `https://www.opswat.com/docs/mdcore`. Repeat `--project-path` to include multiple products and skip landing page discovery.

```bash
python3 developerhub_export.py --public-only --project-path /docs/mdcore --project-path /docs/mdcloud --output ./opswat-docs-selected
```

**Select a release** using its version slug. For multiple releases, use a quoted pattern such as `--version 'v5.23.*'` or replace `--version v5.23.0` with `--all-versions`. Preview large selections with `--dry-run` first.

```bash
python3 developerhub_export.py --public-only --project-path /docs/mdcore --version v5.23.0 --output ./opswat-docs-core
```

## Authentication for private or unlinked projects

Skip this section for public downloads. The `--public-only` flag ignores any existing `DEVELOPERHUB_TOKEN` in your environment.

For account access, the exporter uses a **DeveloperHub editor bearer token**. DeveloperHub's [project API keys](https://docs.developerhub.io/support-center/api-key) under **Project Settings → API Keys** use the [v1 API's `X-Api-Key` header](https://docs.developerhub.io/api). They cannot be used as `DEVELOPERHUB_TOKEN`.

1. Ask your DeveloperHub project admin to [invite your account under Project Settings → Team](https://docs.developerhub.io/support-center/collaboration). Sign in and confirm you can open the intended project in the editor.
2. Request a bearer token for your own account through your organisation's approved credential process. If your team only issues project API keys, ask your admin or [DeveloperHub support](https://docs.developerhub.io/support-center) whether editor API access is available. The public API key guide does not describe issuing editor tokens.
3. Run the following in Bash or Zsh. At the hidden prompt, paste only the token value, without the `Bearer ` prefix. The subshell keeps the new token out of your shell history and drops it on exit.

```bash
(
  printf 'DeveloperHub editor token (input hidden): '
  read -r -s DEVELOPERHUB_TOKEN
  printf '\n'
  [ -n "$DEVELOPERHUB_TOKEN" ] || exit 1
  export DEVELOPERHUB_TOKEN
  python3 developerhub_export.py --project 'metadefender-core' --dry-run
)
```

Replace `metadefender-core` with the exact project slug or title you have permission to export. After checking the preview, repeat the block with `--output "$HOME/opswat-docs-private"` in place of `--dry-run`.

With a token and no project filter, the script queries **every project your account can access**, which can include projects outside OPSWAT. It tries the editor export first and retries individual pages through the public endpoint on HTTP 401, 403 or 404. Use `--include-unpublished` only if you intend to include unpublished versions you can access.

Keep tokens, private documents and manifests out of Git. The script reads the environment directly and does not load a `.env` file.

## Resume, refresh and troubleshoot

- **Interrupted download** — Repeat the same command with the same output folder. Existing non-empty files are skipped. Add `--overwrite` to fetch fresh copies of the selected pages.
- **Changed selection** — Each run replaces the summary and manifest for that folder. Previously downloaded Markdown stays on disk. Use a new output folder for a separate snapshot.
- **HTTP 429** — The exporter waits for the server's retry interval and prints progress while waiting. Use `--workers 1 --delay 1` to slow future runs.
- **HTTP 401 or 403 during account discovery** — Confirm your project access and request a fresh editor token. For public material, use `--public-only`.
- **No matching pages** — Check the product path and exact version slug. Try `--project-path /docs/mdcore --dry-run` without a version filter.

Run `python3 developerhub_export.py --help` for all options or `python3 -m unittest -v` to run the offline tests.
