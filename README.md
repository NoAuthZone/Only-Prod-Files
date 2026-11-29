# Only Prod Files

**Find the production code that actually runs – determined by your Helm charts – and hand it over as a clean ZIP, without test code.**

Two tools, one logic:

| Tool | What it is |
|---|---|
| [`only-prod-files.html`](only-prod-files.html) | Single HTML file. Open it in the browser, load a ZIP or folder, review and adjust, download the cleaned ZIP. Nothing is uploaded – everything runs locally. |
| [`helm_project_files.py`](helm_project_files.py) | Single Python file (standard library only). Same result on the command line or in CI/CD. |

Configure everything in the browser, press **Copy as Python command**, and run that command in your pipeline – the output is identical to the browser result (file list and baseline, tested).

[Deutsche Version](README.de.md)

![Overview](img/01-overview.png)

---

## Contents

- [Why](#why)
- [Features](#features)
- [Quick start](#quick-start)
- [Screenshots](#screenshots)
- [How "prod" is determined](#how-prod-is-determined)
- [Hidden charts](#hidden-charts)
- [Rules](#rules)
- [Skip list](#skip-list)
- [Baseline JSON](#baseline-json)
- [Copy as Python command / CI](#copy-as-python-command--ci)
- [CLI reference](#cli-reference)
- [Rule configuration format](#rule-configuration-format)
- [Safety](#safety)
- [Limitations](#limitations)
- [Requirements](#requirements)

---

## Why

Security reviews, SAST scans and code hand-overs should cover the code that is **deployed** – not test suites, mocks, load tests, docs, old modules or build output. In Kubernetes projects the Helm chart already knows what is deployed: which charts, which values, which images. Only Prod Files follows that chain from the chart down to the source modules and keeps exactly that.

## Features

- **Helm filter** – keeps chart files, the modules that build the deployed images and their internal dependencies, each without test code (`src/main` only for Maven/Gradle; no `tests/`, `__tests__/`, `*_test.go`, `*.spec.ts` … elsewhere). Chart test pods are dropped.
- **Selection tree** – choose charts, subcharts, values files/environments, deployment releases, images and modules. Every detail table (images, modules, packaged charts, releases, values, inline values) has the same checkboxes.
- **Load code for an image** – assign a module to an image that has no source (or correct a fuzzy mapping); its code and dependencies become prod.
- **Hidden charts** – packaged `.tgz`/`.tar.gz`/`.zip` charts (unpacked in memory), charts in skipped folders, helmfile, Argo CD (Application/ApplicationSet), Flux HelmRelease, Kustomize `helmCharts`, external and inline values.
- **Helm analysis** – chart content (metadata, templates, values, files), findings per chart (privileged, hostPath, root, RBAC wildcards, plain-text credentials, `latest` tags, JVM heap vs. memory limit …), paths in the container, `.Files` references.
- **Rule engine** (optional) – word / substring / glob / regex; files, folders, both or path; delete, dissolve folder or keep; area everywhere / only in Helm charts / outside Helm charts. 37 templates.
- **Manual decisions** – click any status badge to keep or delete a single file; saved per project.
- **Log** – every file with status and reason, export as CSV/TXT.
- **Output** – cleaned ZIP, copy into a new folder, apply in place (Chrome/Edge, after confirmation), change list (CSV/JSON), **baseline JSON**.
- **Copy as Python command** – all rules and settings in one shell-safe command for CI/CD.
- **Light / Dark / Auto** theme in the tool and in the Python HTML report.

## Quick start

### Browser

1. Open `only-prod-files.html` in Chrome, Edge, Firefox or Safari.
2. **Choose ZIP file** (or a folder). The Helm filter is on by default.
3. Check the **Helm charts** tab: what is deployed, hidden charts, findings. Untick what you do not want.
4. Optional: add rules or templates, click status badges to correct single files.
5. **Download cleaned ZIP** – and, if needed, **Baseline (JSON)** or **Copy as Python command**.

A demo project is included: [`examples/shop-platform.zip`](examples/shop-platform.zip) (6 charts, 2 of them packaged, Argo CD/Flux/helmfile/Kustomize references, tests in many flavours). Expected result: 50 of 76 files are prod.

### Command line

```bash
# production code of everything the charts deploy, without tests, as folder + ZIP + baseline
python3 helm_project_files.py --repo ./my-repo --output ./my-repo-prod \
    --prod-code --zip --baseline my-repo-baseline.json

# only copy the Helm charts and the files they reference
python3 helm_project_files.py --repo ./my-repo --output ./charts-only --report charts.json
```

An HTML report is written next to the output folder (`<output>_report.html`) unless `--no-html` is given.

## Screenshots

| | |
|---|---|
| ![Helm overview](img/02-helm-overview.png) **Helm tab** – key figures, warning for charts in skipped folders. | ![Selection tree](img/03-helm-selection-tree.png) **Select what to take over** – charts → environments & values → images → code modules. |
| ![Module mapping](img/04-images-module-mapping.png) **All images** – tick what is taken over, load code for an image without a source (`manual`). | ![Hidden charts](img/05-hidden-charts.png) **Hidden and referenced charts** – packaged charts, helmfile/Argo CD/Flux/Kustomize releases, values, inline values. |
| ![Changes](img/06-changes.png) **Changes** – what is deleted, moved or kept by a rule; status badges are clickable. | ![Log](img/07-log.png) **Log** – every file with status and reason, filter chips, CSV/TXT export. |
| ![Python command](img/08-python-command.png) **Copy as Python command** – the whole configuration as one command. | ![Dark mode](img/09-dark-mode.png) **Dark mode** – Auto / Light / Dark, remembered. |

![Python HTML report](img/10-python-report.png)
*HTML report of `helm_project_files.py`.*

## How "prod" is determined

```
Helm charts (incl. packaged charts, helmfile, Argo CD, Flux, Kustomize)
   └─ values files / environments / inline values
        └─ images that are deployed
             └─ module that builds the image
                  (skaffold incl. jib.project, Maven artifactId / jib image,
                   Gradle project, folder with Dockerfile or build file, fuzzy name match ≥ 0.6,
                   or your manual choice)
                  └─ internal dependencies (test scope excluded), submodules, parent/BOM POMs
                       └─ production files of each module (no test folders / test files)
+ chart files and deployment manifests themselves (chart test pods excluded)
```

Everything else is marked **"Helm filter: not deployed"**. Without any chart, images are read from plain Kubernetes manifests.

Priority: **manual decision > keep rule > Helm filter (incl. your selection) > delete rule.**

## Hidden charts

| Detected | How |
|---|---|
| `.tgz`, `.tar.gz`, `.zip` anywhere | unpacked in memory, analysed like normal charts |
| Charts in skipped folders (`build/`, `target/` …) | reported; *Include folders and reload* / `--include-generated` |
| helmfile | releases, chart path, values |
| Argo CD Application / ApplicationSet | `path`, `helm.valueFiles`, `values`, `valuesObject` |
| Flux HelmRelease | `spec.chart.spec.chart`, `spec.values` |
| Kustomize `helmCharts` | `chartHome`, `valuesFile`, `valuesInline` |

Not covered: archives inside archives, charts generated by scripts at build time (a hint is shown), charts that live only in other repositories.

## Rules

Rules are optional – the tool starts without any; then only the Helm filter decides (filter off → nothing is deleted).

| Field | Values |
|---|---|
| Match | **Word** (`test` matches `FooTest`, `test_api.py`, `integration-tests`, not `latest`), **Substring**, **Glob** (`*.spec.*`, `**/src/test/**`), **Regex** |
| Applies to | Files, Folders, Files + folders, Path (file) |
| Action | delete, dissolve folder (files move one level up), keep |
| Area | everywhere, only in Helm charts (folders with `Chart.yaml`), outside Helm charts |

*Keep* always wins over *delete*; a kept folder protects everything below it.
Templates include: standard test/prod rules, tests per language (JVM, Android, JS/TS, Python, Go, .NET, PHP, Ruby, Rust, Swift, C/C++), E2E, benchmarks, docs, build output, IDE files, CI files, non-prod profiles, keys/certificates, `.env`, VCS folders, protect `src/main`, and **Skip list → delete rules** (first entry).

## Skip list

Folders in the skip list are not read at all (faster, no noise).

| Entry | Meaning |
|---|---|
| `node_modules` | every folder with this name, at any depth |
| `*.egg-info` | name glob, at any depth |
| `docs/*`, `docs/`, `./docs` | only `docs` in the root |
| `frontend/build/*` | exactly this path |
| `**/generated` | `generated` at any depth (path glob) |

`*` and `?` stay inside one folder, `**` spans folders. Default: `.git, node_modules, target, build, .gradle, .idea, __pycache__, .venv, venv, dist`.
Skipped folders appear in the baseline with status `skipped`.

## Baseline JSON

**Baseline (JSON)** in the browser or `--baseline file.json` on the command line. Browser and Python write the same file (apart from timestamp and output ZIP name). Made for tools that need to know whether a finding is in production code – e.g. scan triage.

```json
{
  "format": "only-prod-files/baseline", "version": 1,
  "source": {"zip": "shop-platform.zip", "root": "shop-platform"},
  "summary": {"files": 76, "keep": 50, "delete": 26, "folders": 107, "skipped_folders": 1},
  "keep_globs":    [".ops/*", "argocd/*", "deploy/helm/generic-service/*", "..."],
  "delete_globs":  ["build/*", "docs/*", "libs/test-utils/*", "frontend/cypress/*", "..."],
  "skipped_globs": ["build/*"],
  "files": [
    {"zip": "shop-platform.zip", "path": "tools/loadtest/k6-checkout.js", "folder": "tools/loadtest",
     "filename": "k6-checkout.js", "extension": "js", "status": "delete", "prod": false,
     "reason": "Helm filter: not deployed · not part of any deployed module"}
  ],
  "folders": [
    {"zip": "shop-platform.zip", "path": "deploy/*", "folder": "deploy", "name": "deploy",
     "status": "partial", "keep": 20, "delete": 2}
  ]
}
```

- `status` is `keep` / `delete`; `prod` is the same as a boolean; `target` appears only for files moved by a rule.
- Folder rows (`dir/*`): `keep` = everything inside is kept, `delete` = nothing, `partial` = mixed, `skipped` = not read (skip list).
- `keep_globs` / `delete_globs`: top-most folders that are completely kept / not kept. For a file that is not listed (e.g. new in a later version) use the deepest matching folder; `partial` gives no answer.
- Paths are relative to `source.root`; strip your scanner's absolute prefix before looking them up.

## Copy as Python command / CI

The button in **3 · Result** builds one command with **all** settings: rules (incl. disabled ones and area), manual decisions, Helm filter on/off, deselected Helm entries, manual image→module mappings, skip list.

```bash
python helm_project_files.py --repo . --output only-prod --prod-code \
  --skip-dirs ".git,node_modules,target,build,.gradle,.idea,__pycache__,.venv,venv,dist" \
  --rules-b64 eyJ2ZXJzaW9uIjoxLCJydWxlcyI6W... \
  --zip --report only-prod-report.json --baseline only-prod-baseline.json \
  --source-name shop-platform.zip --force
```

The configuration is base64-encoded in `--rules-b64`, so quoting works in bash, PowerShell and cmd. Helm filter off → `--all-files` instead of `--prod-code`.

Example GitHub Actions step:

```yaml
- name: Production code only
  run: |
    python3 helm_project_files.py --repo . --output only-prod --prod-code \
      --rules-b64 "${{ vars.ONLY_PROD_RULES }}" \
      --zip --baseline only-prod-baseline.json --no-html --force
- uses: actions/upload-artifact@v4
  with:
    name: only-prod
    path: |
      only-prod.zip
      only-prod-baseline.json
```

## CLI reference

| Option | Description |
|---|---|
| `--repo PATH` | repository root (required) |
| `--output PATH` | new output folder, must not be inside `--repo` (required) |
| `--prod-code` | Helm filter: production code of every deployed image + internal dependencies, without tests |
| `--all-files` | no Helm filter: start from every file, rules decide |
| `--manifests` | with `--prod-code`: also read images from plain Kubernetes manifests (automatic without chart) |
| `--chart PATH` | analyse only this chart (repeatable) |
| `--include-generated` | also analyse charts in build output (`target/`, `build/`) |
| `--skip-dirs LIST` | skip list, see [Skip list](#skip-list) |
| `--rules FILE` / `--rules-inline JSON` / `--rules-b64 B64` | rule configuration (export from the browser) |
| `--drop-test MODE`, `--test-match`, `--keep-prod` | legacy test-name removal without a rule file |
| `--zip` | also pack the output folder into `<output>.zip` |
| `--baseline FILE` | write the baseline JSON |
| `--source-name NAME` | name written as `zip` in the baseline (default: repository folder name) |
| `--report FILE` | JSON report |
| `--html FILE` / `--no-html` | HTML report path / no HTML report |
| `--dry-run` | analyse only, copy nothing |
| `--force` | allow a non-empty output folder |

Exit code `2` with `--prod-code` when the repository has no chart and none of the images in its Kubernetes manifests is built there.

## Rule configuration format

Exported with **Export rules**, read with `--rules` (or embedded by *Copy as Python command*):

```json
{
  "version": 1,
  "rules": [
    {"enabled": true, "term": "test", "match": "word", "scope": "dirs", "action": "delete", "area": "charts"},
    {"enabled": true, "term": "prod", "match": "word", "scope": "files", "action": "keep", "area": "all"}
  ],
  "overrides": {"services/legacy-batch/README.md": "keep", "docs/": "keep"},
  "helmFilter": true,
  "helmSelection": ["v:deploy/helm/order/values-dev.yaml"],
  "imageMap": {"admin-ui": "services/legacy-batch", "metrics-exporter": "-"}
}
```

`helmSelection` lists deselected entries; `imageMap` maps an image name to a module path (`"-"` = no source).

## Safety

- The browser tool runs fully offline; files never leave your machine.
- In-place changes (Chrome/Edge folder mode) only after a confirmation dialog and only inside the loaded folder; the Python output folder must not be inside the repository.
- ZIP entries with `..`, absolute or drive paths are rejected (zip-slip); encrypted entries are reported, not read.
- Secret values in the values view are masked unless you choose to show them.
- Static analysis only: Helm templates are not rendered, nothing is executed, third-party libraries are not included.

## Limitations

- Templates are resolved with `values.yaml` defaults and simple lookups, not with `helm template`.
- Image → module mapping is heuristic where no skaffold/jib/Maven/Gradle hint exists; check `fuzzy` mappings and use the module list to correct them.
- Very large repositories: the browser keeps file lists in memory; use the CLI for monorepos with hundreds of thousands of files.

## Requirements

- **Browser:** current Chrome, Edge, Firefox or Safari (ZIP reading uses `DecompressionStream`). Writing to folders (*Write cleaned copy*, *Apply to the loaded folder*) needs Chrome or Edge.
- **Python:** 3.11 or newer (tested with 3.11–3.13), standard library only. `PyYAML` is used when installed (better `.Values` resolution) but not required.
