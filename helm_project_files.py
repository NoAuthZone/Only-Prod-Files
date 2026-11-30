#!/usr/bin/env python3
"""Copy Helm charts and the files they explicitly reference into a new folder.

Example:
    python helm_project_files.py --repo C:\\work\\projekt --output C:\\work\\auswahl \\
        --report C:\\work\\fundstellen.json

For every chart (a directory with Chart.yaml) the script reads Chart.yaml,
values*.yaml, values.schema.json and everything under templates/. It copies
these chart files plus every repository file they reference:

  * .Files.Get / GetBytes / Lines / Glob with a literal path
  * .Files.* with a .Values.x.y argument whose default in values.yaml is a path
  * literal file names or relative paths that exist in the chart or repository
  * local subcharts (charts/ directory, file:// dependencies)

It also reports, but does not copy:
  * absolute container paths (e.g. /opt/app/conf/x.properties)
  * .Files.* calls it cannot resolve statically
  * referenced files that do not exist (e.g. certificates the user must supply)
  * remote chart dependencies

With --prod-code the script additionally builds a folder of the production
code that actually runs:
  1. collect the images the chart deploys (values*.yaml, templates; plain
     Kubernetes manifests when there is no chart or with --manifests)
  1b. image names assembled in templates are resolved ({{ .Chart.Name }}, {{ .Values.x }},
     include "x.name", printf, default, tpl) and images set in CI files are read
     (helm --set image.repository=..., docker build -t/-f, kaniko --destination/--context,
     mvn/gradle jib -Djib.to.image=...)
  2. map each image to the module that builds it (skaffold incl. jib.project, CI build context,
     Maven artifactId / jib / docker image names, Gradle projects, folders with
     a Dockerfile or language build file, then fuzzy name matching)
  3. add internal module dependencies (Maven/Gradle, test scope excluded), parent/BOM
     poms (incl. dependencies and BOM imports of the parent) and the Gradle root build
     (settings, root build file, wrapper, version catalog, buildSrc)
  4. copy only production files: src/main etc. without src/test, src/it, ...;
     in other projects without tests/, __tests__/, test_*.py, *_test.go,
     *.spec.ts ...; chart test pods (templates/tests, helm test hooks) are dropped

    python helm_project_files.py --repo C:\\work\\projekt --output C:\\work\\prod \\
        --report C:\\work\\prod.json --prod-code

Static analysis only: Helm templates are not executed; third-party libraries
are not copied, only code from the repository.

Version 1.11 - https://github.com/NoAuthZone/Only-Prod-Files
"""
from __future__ import annotations

__version__ = "1.11"
PROJECT_URL = "https://github.com/NoAuthZone/Only-Prod-Files"

import argparse
import fnmatch
import json
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

try:
    import yaml  # optional, needed only to resolve .Values.x.y references
except ImportError:  # pragma: no cover
    yaml = None

FILES_FUNCS = r"Get|GetBytes|Glob|Lines"
FILES_LITERAL = re.compile(r"\.Files\.(" + FILES_FUNCS + r")\s+([\"'`])(.*?)\2")
FILES_VALUES = re.compile(r"\.Files\.(" + FILES_FUNCS + r")\s+\$?\.Values((?:\.[A-Za-z0-9_-]+)+)")
FILES_ANY = re.compile(r"\.Files\.(" + FILES_FUNCS + r")\b")
ACTION = re.compile(r"{{.*?}}", re.DOTALL)

# Literal file name or slash-separated path ending in an extension.
PATH_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_./-])/?(?:\.\.?/)*[A-Za-z0-9_.-]+"
    r"(?:/[A-Za-z0-9_.-]+)*\.[A-Za-z0-9_-]+(?![A-Za-z0-9_/])"
)
ABS_PATH = re.compile(r"(?<![A-Za-z0-9_.:/#$~-])(/(?:[A-Za-z0-9_.@-]+/)*[A-Za-z0-9_.@-]+)")

SKIP_DIRS = {".git", "node_modules", "target", "build", ".gradle", ".idea", "__pycache__", ".venv", "venv", "dist"}
SKIP_ROOT = None          # repository root; path entries of the skip list are relative to it
_SKIP = {"names": set(), "name_re": [], "path_re": []}


def _skip_glob_re(pat: str):
    """Same as skipGlobRe in only-prod-files.html: * and ? stay inside one folder, ** spans folders."""
    out, i = "", 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out += "(?:.*/)?"; i += 3
        elif pat.startswith("**", i):
            out += ".*"; i += 2
        elif pat[i] == "*":
            out += "[^/]*"; i += 1
        elif pat[i] == "?":
            out += "[^/]"; i += 1
        else:
            out += re.escape(pat[i]); i += 1
    return re.compile("^" + out + "$")


def compile_skip() -> None:
    """Skip entries: a name or name glob skips every folder with that name; an entry with '/' is a path glob from the root."""
    _SKIP["names"], _SKIP["name_re"], _SKIP["path_re"] = set(), [], []
    for e in SKIP_DIRS:
        e = e.replace("\\", "/")
        anchored = "/" in e
        e = re.sub(r"^\./", "", e)
        e = re.sub(r"/+$", "", re.sub(r"/\*$", "", e))
        if not e:
            continue
        if anchored:
            _SKIP["path_re"].append(_skip_glob_re(e))
        elif "*" in e or "?" in e:
            _SKIP["name_re"].append(_skip_glob_re(e))
        else:
            _SKIP["names"].add(e)


def skip_dir(rel_path: str) -> bool:
    name = rel_path.rsplit("/", 1)[-1]
    return (name in _SKIP["names"] or any(r.match(name) for r in _SKIP["name_re"])
            or any(r.match(rel_path) for r in _SKIP["path_re"]))


def skip_abs(p: Path) -> bool:
    if SKIP_ROOT is not None:
        try:
            return skip_dir(p.relative_to(SKIP_ROOT).as_posix())
        except ValueError:
            pass
    return skip_dir(p.name)


def skipped_ancestor(parts) -> str | None:
    parts = list(parts)
    for i in range(1, len(parts) + 1):
        d = "/".join(parts[:i])
        if skip_dir(d):
            return d
    return None


compile_skip()
BUILD_DIRS = {"target", "build"}  # searched only with --include-generated

# Build-time chart generators: (file name glob, regex, description)
GENERATORS = [
    ("pom.xml", r"<artifactId>quarkus-helm</artifactId>", "Quarkus Helm extension (quarkus-helm)"),
    ("pom.xml", r"<artifactId>jkube-kubernetes-maven-plugin|<artifactId>kubernetes-maven-plugin", "Eclipse JKube (k8s:helm)"),
    ("pom.xml", r"<artifactId>dekorate-helm|<artifactId>helm-annotations", "Dekorate Helm"),
    ("pom.xml", r"<artifactId>helm-maven-plugin", "helm-maven-plugin"),
    ("build.gradle*", r"quarkus-helm|org\.eclipse\.jkube|helm", "Gradle Helm plugin / quarkus-helm"),
    ("application.properties", r"^\s*quarkus\.helm\.", "quarkus.helm.* configuration"),
    ("*.sh", r"\bhelm\s+(package|create)\b|Chart\.yaml", "shell script that creates/packages a chart"),
]
QUOTE_OPENERS = set(" \t[{,:=(")
SYSTEM_PREFIXES = ("/dev/", "/proc/", "/sys/", "/bin/", "/usr/bin/", "/usr/sbin/")
FS_ROOTS = ("/opt", "/etc", "/var", "/tmp", "/home", "/usr", "/srv", "/data", "/mnt", "/app",
            "/config", "/run", "/root", "/secrets", "/certs", "/keys", "/tests", "/workspace", "/deployments")


def path_kind(p: str) -> str:
    """'filesystem' for typical container/host paths or names with an extension, else 'url'."""
    first = "/" + p.strip("/").split("/")[0]
    if first in FS_ROOTS or re.search(r"\.[A-Za-z0-9]{1,6}$", p):
        return "filesystem"
    return "url"


def inside(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


# --------------------------------------------------------------------------- #
# Text scanning
# --------------------------------------------------------------------------- #
def blank_actions(text: str) -> str:
    """Replace {{ ... }} with spaces but keep newlines so line numbers stay right."""
    return ACTION.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)


def split_line(line: str) -> tuple[list[str], str]:
    """Return (quoted strings, unquoted rest) for one YAML-ish line.

    A quote only opens a string at the line start or after whitespace or a
    YAML separator, so apostrophes in plain text ("don't") are left alone.
    '#' starts a comment only at line start or after whitespace.
    """
    quoted, rest = [], []
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        prev = line[i - 1] if i else " "
        if ch in "\"'" and prev in QUOTE_OPENERS:
            j, buf = i + 1, []
            while j < n:
                c = line[j]
                if ch == '"' and c == "\\" and j + 1 < n:
                    buf.append(line[j + 1]); j += 2; continue
                if ch == "'" and c == "'" and j + 1 < n and line[j + 1] == "'":
                    buf.append("'"); j += 2; continue
                if c == ch:
                    break
                buf.append(c); j += 1
            if j >= n:  # unterminated: treat as plain text
                rest.append(line[i:]); break
            quoted.append("".join(buf)); rest.append(" "); i = j + 1; continue
        if ch == "#" and prev in " \t":
            break
        rest.append(ch); i += 1
    return quoted, "".join(rest)


def candidates(text: str):
    """Yield (line_no, token) for literal path candidates outside Helm actions."""
    for no, line in enumerate(blank_actions(text).splitlines(), 1):
        quoted, rest = split_line(line)
        for q in quoted:
            q = q.strip()
            if PATH_TOKEN.fullmatch(q) or ABS_PATH.fullmatch(q):
                yield no, q
            else:  # e.g. "-Dconfig=/opt/app/conf.yaml" or "a.sh b.sh"
                for m in PATH_TOKEN.finditer(q):
                    yield no, m.group()
        for m in PATH_TOKEN.finditer(rest):
            yield no, m.group()


def safe_relative(token: str) -> Path | None:
    if not token or any(c in token for c in " \t\r\n{}$:*?\\|@<>\"'"):
        return None
    if token.startswith("/") or "://" in token:
        return None
    parts = token.split("/")
    if any(p == "" for p in parts):
        return None
    return Path(*parts)


# --------------------------------------------------------------------------- #
# Charts
# --------------------------------------------------------------------------- #
INCLUDE_GENERATED = False


def find_generators(repo: Path, skip: set[Path], limit: int = 20) -> list[tuple[str, int, str]]:
    hits = []
    for path in walk_files(repo, skip):
        for pattern, regex, desc in GENERATORS:
            if fnmatch.fnmatch(path.name, pattern):
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                m = re.search(regex, text, re.MULTILINE)
                if m:
                    hits.append((path.relative_to(repo).as_posix(), text.count("\n", 0, m.start()) + 1, desc))
                    break
        if len(hits) >= limit:
            break
    return hits


def walk_files(root: Path, skip: set[Path]):
    for dirpath, dirnames, filenames in os.walk(root):
        d = Path(dirpath)
        dirnames[:] = [x for x in dirnames
                       if (not skip_abs(d / x) or (INCLUDE_GENERATED and x in BUILD_DIRS))
                       and (d / x).resolve() not in skip]
        for f in filenames:
            yield d / f


def discover_charts(repo: Path, requested: list[str], skip: set[Path]) -> list[Path]:
    charts: list[Path] = []
    if requested:
        for name in requested:
            path = (repo / name).resolve()
            if path.name == "Chart.yaml":
                path = path.parent
            if not inside(path, repo):
                sys.exit(f"error: chart outside repository: {name}")
            if not (path / "Chart.yaml").is_file():
                sys.exit(f"error: no Chart.yaml in {path}")
            charts.append(path)
    else:
        charts = sorted({p.parent.resolve() for p in walk_files(repo, skip) if p.name == "Chart.yaml"})
    return charts


def chart_sources(chart: Path):
    for path in sorted(chart.iterdir()):
        if path.is_file() and (
            path.name in ("Chart.yaml", "values.schema.json", ".helmignore")
            or fnmatch.fnmatch(path.name, "values*.yaml")
            or fnmatch.fnmatch(path.name, "values*.yml")
        ):
            yield path
    templates = chart / "templates"
    if templates.is_dir():
        for path in sorted(templates.rglob("*")):
            if path.is_file():
                yield path


def load_yaml(path: Path):
    if yaml is None or not path.is_file():
        return None
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None


def lookup(values, dotted: str):
    node = values
    for key in dotted.strip(".").split("."):
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node if isinstance(node, str) else None


def dependencies(chart: Path):
    """Yield (name, repository) from Chart.yaml (apiVersion v2) or requirements.yaml (v1)."""
    for fname in ("Chart.yaml", "requirements.yaml"):
        data = load_yaml(chart / fname)
        if isinstance(data, dict):
            for dep in data.get("dependencies") or []:
                if isinstance(dep, dict):
                    yield str(dep.get("name", "?")), str(dep.get("repository", ""))


# --------------------------------------------------------------------------- #
# Main analysis
# --------------------------------------------------------------------------- #
class Result:
    def __init__(self):
        self.copy: dict[Path, set[str]] = defaultdict(set)  # file -> reasons
        self.missing: list[dict] = []
        self.container_paths: dict[str, set[str]] = defaultdict(set)
        self.dynamic: list[dict] = []
        self.remote_deps: list[dict] = []


def resolve_ref(token: str, chart: Path, repo: Path) -> list[Path]:
    rel = safe_relative(token)
    if rel is None:
        return []
    for base in (chart, repo):
        p = (base / rel).resolve()
        if inside(p, repo) and p.is_file():
            return [p]
    return []


def glob_ref(pattern: str, chart: Path, repo: Path) -> list[Path]:
    # Helm globs are relative to the chart root; '**' crosses directories.
    if pattern.startswith("/") or ".." in pattern.split("/"):
        return []
    hits = []
    for p in chart.glob(pattern):
        p = p.resolve()
        if p.is_file() and inside(p, repo):
            hits.append(p)
    return hits


def analyse_chart(chart: Path, repo: Path, res: Result, rel) -> list[Path]:
    """Analyse one chart, return local subcharts to analyse next."""
    values = load_yaml(chart / "values.yaml") or {}
    subcharts: list[Path] = []

    for src in chart_sources(chart):
        res.copy[src.resolve()].add(f"chart file of {rel(chart)}")
        try:
            text = src.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = text.splitlines()

        # .Files.* calls (inside Helm actions)
        for action in ACTION.finditer(text):
            body = action.group()
            if not FILES_ANY.search(body):
                continue
            line_no = text.count("\n", 0, action.start()) + 1
            where = f"{rel(src)}:{line_no}"
            handled = 0
            for m in FILES_LITERAL.finditer(body):
                handled += 1
                func, arg = m.group(1), m.group(3)
                hits = glob_ref(arg, chart, repo) if func == "Glob" else resolve_ref(arg, chart, repo)
                if hits:
                    for h in hits:
                        res.copy[h].add(f".Files.{func} \"{arg}\" @ {where}")
                else:
                    entry = {"reference": arg, "via": f".Files.{func}", "at": where}
                    rp = safe_relative(arg)
                    if rp and (chart / rp).exists():
                        entry["note"] = "exists but resolves outside the repository (symlink?) - not copied"
                    res.missing.append(entry)
            for m in FILES_VALUES.finditer(body):
                handled += 1
                func, key = m.group(1), m.group(2)
                arg = lookup(values, key)
                if arg is None:
                    res.dynamic.append({"at": where, "call": f".Files.{func} .Values{key}",
                                        "note": "no string default in values.yaml" if yaml else "PyYAML not installed"})
                    continue
                hits = glob_ref(arg, chart, repo) if func == "Glob" else resolve_ref(arg, chart, repo)
                if hits:
                    for h in hits:
                        res.copy[h].add(f".Files.{func} .Values{key}=\"{arg}\" @ {where}")
                else:
                    res.missing.append({"reference": arg, "via": f".Files.{func} .Values{key}", "at": where,
                                        "note": "default from values.yaml; must be supplied at install time"})
            if handled < len(FILES_ANY.findall(body)):
                res.dynamic.append({"at": where, "call": " ".join(body.split())[:160]})

        # Literal paths outside actions
        for line_no, token in candidates(text):
            where = f"{rel(src)}:{line_no}"
            if token.startswith("/"):
                if not token.startswith(SYSTEM_PREFIXES):
                    res.container_paths[token].add(where)
                continue
            for h in resolve_ref(token, chart, repo):
                if h != src.resolve():
                    res.copy[h].add(f"literal \"{token}\" @ {where}")
        # absolute paths also appear embedded in values like -Dx=/opt/a.conf
        for line_no, line in enumerate(blank_actions(text).splitlines(), 1):
            quoted, rest = split_line(line)
            for chunk in quoted + [rest]:
                for m in ABS_PATH.finditer(chunk):
                    p = m.group(1)
                    if "/" in p[1:] and not p.startswith(SYSTEM_PREFIXES):
                        res.container_paths[p].add(f"{rel(src)}:{line_no}")
        del lines

    # Dependencies
    for name, repository in dependencies(chart):
        if repository.startswith("file://"):
            target = (chart / repository[len("file://"):]).resolve()
            if inside(target, repo) and skipped_ancestor(target.relative_to(repo).parts) and not INCLUDE_GENERATED:
                pass                                # subchart lies in a skipped folder: not read (same as the browser)
            elif inside(target, repo) and (target / "Chart.yaml").is_file():
                subcharts.append(target)
            else:
                res.missing.append({"reference": repository, "via": f"dependency {name}", "at": rel(chart / "Chart.yaml")})
        elif repository:
            res.remote_deps.append({"chart": rel(chart), "name": name, "repository": repository})
    charts_dir = chart / "charts"
    if charts_dir.is_dir():
        for sub in sorted(charts_dir.iterdir()):
            if sub.is_dir() and inside(sub.resolve(), repo) and skipped_ancestor(sub.resolve().relative_to(repo).parts) and not INCLUDE_GENERATED:
                continue
            if (sub / "Chart.yaml").is_file():
                subcharts.append(sub.resolve())
            elif sub.suffix == ".tgz" and sub.is_file():
                res.copy[sub.resolve()].add(f"packaged subchart of {rel(chart)}")
    return subcharts


# --------------------------------------------------------------------------- #
# Hidden charts: packaged archives, deployment-tool references, skipped dirs
# --------------------------------------------------------------------------- #
import io as _io
import tarfile as _tarfile
import zipfile as _zipfile

ARCHIVE_RX = re.compile(r"\.(tgz|tar\.gz|zip)$", re.I)
ARCHIVE_MAX = 50 * 1048576       # archive size limit
MEMBER_MAX = 2 * 1048576         # per text member
ARCHIVE_TOTAL_MAX = 200 * 1048576


def archive_members(path: Path) -> dict[str, str] | None:
    """Text members of a .tgz/.tar.gz/.zip if it contains a Chart.yaml (read in memory, never extracted)."""
    try:
        if path.stat().st_size > ARCHIVE_MAX:
            return None
        out, total = {}, 0
        if path.name.lower().endswith(".zip"):
            with _zipfile.ZipFile(path) as z:
                infos = [i for i in z.infolist() if not i.is_dir()]
                if not any(i.filename.rsplit("/", 1)[-1] == "Chart.yaml" for i in infos):
                    return None
                for i in infos:
                    if i.file_size <= MEMBER_MAX and total + i.file_size <= ARCHIVE_TOTAL_MAX:
                        out[i.filename] = z.read(i).decode("utf-8", "replace"); total += i.file_size
        else:
            with _tarfile.open(path, "r:*") as t:
                mems = [m for m in t.getmembers() if m.isfile()]
                if not any(m.name.rsplit("/", 1)[-1] == "Chart.yaml" for m in mems):
                    return None
                for m in mems:
                    if m.size <= MEMBER_MAX and total + m.size <= ARCHIVE_TOTAL_MAX:
                        fh = t.extractfile(m)
                        if fh:
                            out[m.name] = fh.read().decode("utf-8", "replace"); total += m.size
        return out
    except (OSError, _tarfile.TarError, _zipfile.BadZipFile, EOFError):
        return None


def archive_charts(repo: Path, skip: set[Path], rel) -> list[dict]:
    found = []
    for f in walk_files(repo, skip):
        if not ARCHIVE_RX.search(f.name):
            continue
        mem = archive_members(f)
        if not mem:
            continue
        for root in sorted({n.rsplit("/", 1)[0] if "/" in n else "" for n in mem if n.rsplit("/", 1)[-1] == "Chart.yaml"}):
            pre = f"{root}/" if root else ""
            chart = {}
            if yaml is not None:
                try:
                    chart = yaml.safe_load(mem.get(pre + "Chart.yaml", "")) or {}
                except Exception:
                    chart = {}
            values = {n: t for n, t in mem.items() if "/" not in n[len(pre):] and n.startswith(pre)
                      and fnmatch.fnmatch(n[len(pre):], "values*.y*ml")}
            templates = {n: t for n, t in mem.items() if n.startswith(pre + "templates/") and re.search(r"\.ya?ml$", n)
                         and not {"tests", "test"} & set(n[len(pre):].split("/"))}
            helpers = {n: t for n, t in mem.items() if n.startswith(pre + "templates/")}
            found.append({"archive": rel(f), "root": root, "name": str(chart.get("name", "")) if isinstance(chart, dict) else "",
                          "version": str(chart.get("version", "")) if isinstance(chart, dict) else "",
                          "values": values, "templates": templates, "helpers": helpers,
                          "meta": chart if isinstance(chart, dict) else {}})
    return found


def _docs(text: str):
    if yaml is None:
        return []
    try:
        return [d for d in yaml.safe_load_all(blank_actions(text)) if isinstance(d, dict)]
    except Exception:
        return []


def _norm_rel(*parts: str) -> str | None:
    out = []
    for seg in "/".join(p for p in parts if p).split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if not out:
                return None
            out.pop()
        else:
            out.append(seg)
    return "/".join(out)


def deploy_refs(repo: Path, rel) -> dict:
    """Charts and values referenced by helmfile, Argo CD, Flux and Kustomize (skipped dirs included)."""
    res = {"releases": [], "values_files": [], "inline": [], "ref_files": [], "local_charts": []}

    def chart_dir(p):
        return p is not None and (repo / p / "Chart.yaml").is_file()

    def add_values(path, owner):
        if path and (repo / path).is_file() and path not in res["values_files"]:
            res["values_files"].append(path)

    for f in sorted(walk_files(repo, set())):
        name = f.name
        if not re.search(r"\.(ya?ml|gotmpl)$", name) or testlike_path(f.relative_to(repo).parts[:-1]):
            continue
        r = rel(f); d = r.rsplit("/", 1)[0] if "/" in r else ""
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not re.search(r"releases:|argoproj\.io|helm\.toolkit\.fluxcd\.io|helmCharts:", text):
            continue
        used = False
        for doc in _docs(text):
            if re.match(r"helmfile", name) and isinstance(doc.get("releases"), list):
                for rl in doc["releases"]:
                    if not isinstance(rl, dict) or not rl.get("chart"):
                        continue
                    ch = str(rl["chart"]); local = _norm_rel(d, ch) if ch.startswith((".", "/")) else None
                    vals = [_norm_rel(d, str(v)) for v in rl.get("values") or [] if isinstance(v, str)]
                    res["releases"].append({"tool": "helmfile", "file": r, "name": str(rl.get("name", "")), "chart": ch,
                                            "local": local if chart_dir(local) else None, "values": [v for v in vals if v]})
                    for v in vals:
                        add_values(v, r)
                    for v in rl.get("values") or []:
                        if isinstance(v, dict):
                            res["inline"].append((f"{r}:releases.{rl.get('name', '')}.values", v))
                    used = True
            kind, api = str(doc.get("kind", "")), str(doc.get("apiVersion", ""))
            spec = doc.get("spec") if isinstance(doc.get("spec"), dict) else {}
            if kind in ("Application", "ApplicationSet") and "argoproj.io" in api:
                srcs = [spec.get("source")] + list(spec.get("sources") or [])
                if kind == "ApplicationSet" and isinstance(spec.get("template"), dict):
                    ts = spec["template"].get("spec") or {}
                    srcs += [ts.get("source")] + list(ts.get("sources") or [])
                for src in srcs:
                    if not isinstance(src, dict):
                        continue
                    helm = src.get("helm") if isinstance(src.get("helm"), dict) else {}
                    if src.get("path"):
                        local = _norm_rel(str(src["path"]))
                        vals = [_norm_rel(local or "", str(v)) for v in helm.get("valueFiles") or []]
                        res["releases"].append({"tool": "Argo CD", "file": r, "name": str((doc.get("metadata") or {}).get("name", "")),
                                                "chart": str(src["path"]), "local": local if chart_dir(local) else None, "values": [v for v in vals if v]})
                        for v in vals:
                            add_values(v, r)
                    elif src.get("chart"):
                        res["releases"].append({"tool": "Argo CD", "file": r, "name": str((doc.get("metadata") or {}).get("name", "")),
                                                "chart": f"{src.get('repoURL', '')} {src['chart']}".strip(), "local": None, "values": []})
                    if isinstance(helm.get("valuesObject"), dict):
                        res["inline"].append((f"{r}:spec.source.helm.valuesObject", helm["valuesObject"]))
                    if isinstance(helm.get("values"), str) and yaml is not None:
                        try:
                            v = yaml.safe_load(helm["values"])
                            if isinstance(v, dict):
                                res["inline"].append((f"{r}:spec.source.helm.values", v))
                        except Exception:
                            pass
                    used = True
            if kind == "HelmRelease" and "fluxcd.io" in api:
                cs = ((spec.get("chart") or {}).get("spec") or {}) if isinstance(spec.get("chart"), dict) else {}
                ch = str(cs.get("chart", ""))
                local = _norm_rel(ch) if ch.startswith((".", "/")) or "/" in ch else None
                vals = [_norm_rel(str(v)) for v in cs.get("valuesFiles") or []]
                res["releases"].append({"tool": "Flux", "file": r, "name": str((doc.get("metadata") or {}).get("name", "")),
                                        "chart": ch, "local": local if chart_dir(local) else None, "values": [v for v in vals if v]})
                for v in vals:
                    add_values(v, r)
                if isinstance(spec.get("values"), dict):
                    res["inline"].append((f"{r}:spec.values", spec["values"]))
                used = True
            if isinstance(doc.get("helmCharts"), list):
                home = str((doc.get("helmGlobals") or {}).get("chartHome", "charts")) if isinstance(doc.get("helmGlobals"), dict) else "charts"
                for hc in doc["helmCharts"]:
                    if not isinstance(hc, dict) or not hc.get("name"):
                        continue
                    local = _norm_rel(d, home, str(hc["name"]))
                    vf = _norm_rel(d, str(hc["valuesFile"])) if hc.get("valuesFile") else None
                    res["releases"].append({"tool": "Kustomize", "file": r, "name": str(hc.get("releaseName", hc["name"])),
                                            "chart": f"{hc.get('repo', '')} {hc['name']}".strip(), "local": local if chart_dir(local) else None,
                                            "values": [vf] if vf else []})
                    add_values(vf, r)
                    if isinstance(hc.get("valuesInline"), dict):
                        res["inline"].append((f"{r}:helmCharts.{hc['name']}.valuesInline", hc["valuesInline"]))
                    used = True
        if used:
            res["ref_files"].append(r)
    res["local_charts"] = sorted({x["local"] for x in res["releases"] if x["local"]})
    return res


def skipped_charts(repo: Path, rel) -> list[str]:
    """Chart.yaml files inside directories that the normal scan skips (build/, target/ ...)."""
    out = []
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [x for x in dirnames if x not in (".git", "node_modules")]
        if "Chart.yaml" in filenames:
            parts = Path(dirpath).relative_to(repo).parts
            if skipped_ancestor(parts):
                out.append(rel(Path(dirpath) / "Chart.yaml"))
    return sorted(out)


def extra_images(arch: list[dict], refs: dict, repo: Path, rel) -> dict:
    """Images from packaged charts, external values files and inline values."""
    acc: dict[str, set[str]] = {}
    for a in arch:
        main_values, overlays = {}, []
        for n, t in sorted(a["values"].items()):
            if yaml is not None:
                try:
                    data = yaml.safe_load(t)
                except Exception:
                    data = None
                if isinstance(data, dict):
                    images_from_values(data, f"{a['archive']}!/{n}", acc)
                    if re.fullmatch(r"(?i)values\.ya?ml", n.rsplit("/", 1)[-1]):
                        main_values = data
                    else:
                        overlays.append(data)
        ctx = tpl_context(main_values, a.get("meta"), [t for _, t in sorted(a.get("helpers", {}).items())], overlays)
        for n, t in sorted(a["templates"].items()):
            bt = blank_actions(t)
            for m in IMAGE_LINE.finditer(bt):
                acc.setdefault(m.group(1), set()).add(f"{a['archive']}!/{n}:{bt.count(chr(10), 0, m.start()) + 1}")
            tpl_images_from(t, f"{a['archive']}!/{n}", ctx)
    for vf in refs["values_files"]:
        data = load_yaml(repo / vf)
        if isinstance(data, dict):
            images_from_values(data, vf, acc)
    for where, data in refs["inline"]:
        images_from_values(data, where, acc)
    return acc


# --------------------------------------------------------------------------- #
# Browser settings: rule config (file / inline / base64) and Helm selection
# --------------------------------------------------------------------------- #
import base64 as _b64


def load_rule_config(args) -> dict | None:
    """Rule configuration as exported by only-prod-files.html: {rules, overrides, helmFilter, helmSelection}."""
    raw = None
    if args.rules:
        raw = Path(args.rules).read_text(encoding="utf-8")
    elif args.rules_inline:
        raw = args.rules_inline
    elif args.rules_b64:
        try:
            raw = _b64.b64decode(args.rules_b64.encode("ascii")).decode("utf-8")
        except Exception as e:
            raise SystemExit(f"error: --rules-b64 is not valid base64: {e}")
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise SystemExit(f"error: rule configuration is not valid JSON: {e}")
    if isinstance(data, list):
        data = {"rules": data}
    rules = data.get("rules") or []
    for r in rules:
        if r.get("scope") not in RULE_SCOPE_DE or r.get("action") not in RULE_ACTION_DE or r.get("match") not in RULE_MATCH_DE \
                or (r.get("area") or "all") not in RULE_AREA_DE:
            raise SystemExit(f"error: invalid rule: {r}")
    return {"rules": rules,
            "overrides": {k: v for k, v in (data.get("overrides") or {}).items() if v in ("keep", "delete")},
            "helmFilter": data.get("helmFilter"),
            "mavenGradle": data.get("mavenGradle"),
            "helmSelection": set(str(x) for x in data.get("helmSelection") or []),
            "imageMap": {str(k): str(v) for k, v in (data.get("imageMap") or {}).items()}}


class HelmSelection:
    """Same semantics as the selection tree in only-prod-files.html (keys c:, v:, r:, i:, img:, m:)."""

    def __init__(self, off: set, charts: list[str], releases: list[dict], inline: list[tuple], ext_values: list[str]):
        self.off, self.charts, self.releases, self.ext_values = off, charts, releases, ext_values
        self.inline = [(w, w.split(":", 1)[0]) for w, _ in inline]

    def on(self, key):
        return key not in self.off

    @staticmethod
    def dkey(c):
        return "" if c == "." else c

    def parent(self, c):
        k, best = self.dkey(c), None
        for x in self.charts:
            d = self.dkey(x)
            if d != k and (k != "" if d == "" else k.startswith(d + "/")) and (best is None or len(d) > len(self.dkey(best))):
                best = x
        return best

    def chart_active(self, c):
        if c is None:
            return True
        if not self.on("c:" + c):
            return False
        p = self.parent(c)
        return True if p is None else self.chart_active(p)

    def chart_of(self, f):
        best = None
        for x in self.charts:
            d = self.dkey(x)
            if (d == "" or f.startswith(d + "/")) and (best is None or len(d) > len(self.dkey(best))):
                best = x
        return best

    def is_chart_values(self, f):
        c = self.chart_of(f)
        d = f.rsplit("/", 1)[0] if "/" in f else ""
        return c is not None and d == self.dkey(c) and re.match(r"(?i)^values.*\.(yaml|yml)$", f.rsplit("/", 1)[-1]) is not None

    @staticmethod
    def release_key(r):
        return f"r:{r['file']}#{r['name']}#{r['chart']}"

    def release_active(self, r):
        if not self.on(self.release_key(r)):
            return False
        if r.get("local"):
            c = next((x for x in self.charts if self.dkey(x) == r["local"]), None)
            return self.chart_active(c) if c is not None else self.on("c:" + r["local"])
        return True

    def _rels_active(self, rels):
        return any(self.release_active(r) for r in rels) if rels else True

    def source_active(self, loc: str):
        for where, file in self.inline:
            if loc.startswith(where + ":"):
                return self.on("i:" + where) and self._rels_active([r for r in self.releases if r["file"] == file])
        f = loc.split(":", 1)[0]
        if f in self.ext_values:
            return self.on("v:" + f) and self._rels_active([r for r in self.releases if f in r["values"]])
        c = self.chart_of(f)
        if c is None:
            return self.on("c:" + f)
        if self.is_chart_values(f) and not self.on("v:" + f):
            return False
        return self.chart_active(c)

    def origin_active(self, f: str, reasons) -> bool:
        def one(reason):
            if reason.startswith("chart file of "):
                c = reason[len("chart file of "):]
                return self.chart_active(c) and not (self.is_chart_values(f) and not self.on("v:" + f))
            if reason.startswith("packaged subchart of "):
                return self.chart_active(reason[len("packaged subchart of "):])
            if reason.startswith("packaged chart"):
                inside_ = [c for c in self.charts if c.startswith(f + "!")]
                return any(self.chart_active(c) for c in inside_) if inside_ else True
            if reason.startswith("values file referenced"):
                return self.on("v:" + f) and self._rels_active([r for r in self.releases if f in r["values"]])
            if reason.startswith("deployment reference"):
                return self._rels_active([r for r in self.releases if r["file"] == f])
            if " @ " in reason:            # .Files / literal reference: belongs to the chart of the referencing file
                src = reason.rsplit(" @ ", 1)[1].rsplit(":", 1)[0]
                return self.chart_active(self.chart_of(src))
            return True
        return any(one(r) for r in reasons)


# --------------------------------------------------------------------------- #
# --prod-code: deployed images -> build modules -> production sources only
# --------------------------------------------------------------------------- #
WORKLOAD_KINDS = re.compile(r"^kind:\s*(Deployment|StatefulSet|DaemonSet|Job|CronJob|Pod|ReplicaSet)\s*$", re.M)
IMAGE_LINE = re.compile(r"^[ \t]*-?[ \t]*image:[ \t]*[\"']?((?:\$\{[^}\s]*\}|[^\s\"'{}#$])+)", re.M)
TEST_TOKENS = {"test", "tests", "testing", "e2e", "it", "testsupport", "testdata", "fixtures", "examples", "example", "samples", "sample"}


def testlike_path(parts) -> bool:
    """True if any directory name looks like test/example code (e.g. foo-test-support, integration-tests)."""
    for part in parts:
        if TEST_DIR.match(part) or tokens(part) & TEST_TOKENS:
            return True
    return False
IMAGE_META_KEYS = {"registry", "tag", "digest", "pullpolicy", "pullsecret", "pullsecrets",
                   "imagepullpolicy", "imagepullsecrets", "sha", "version"}

# Source directories directly under src/ that hold test code
TEST_SRC_DIR = re.compile(r"(?i)^(test|tests|it|e2e|jmh|testfixtures|test[-_]?fixtures|"
                          r"integration[-_]?tests?|integrationtest|functional[-_]?tests?|.*test)$")
# Directories anywhere that hold test code (generic projects, also inside src/main)
TEST_DIR = re.compile(r"(?i)^(test|tests|__tests__|__mocks__|testdata|test[-_]?data|testing|"
                      r"spec|specs|e2e|it|cypress|playwright|integration[-_]?tests?)$")
JVM_TEST_FILE = re.compile(r".*(Test|Tests|IT|TestCase)\.(java|kt|groovy|scala)$")
TEST_FILE = re.compile(
    r"(?i)(^test_.*\.py$|.*_tests?\.py$|^conftest\.py$|.*_test\.go$|"
    r".*\.(test|spec)\.[cm]?[jt]sx?$|"
    r"^(pytest\.ini|tox\.ini|jest\.config\..*|karma\.conf\..*|\.mocharc.*|vitest\.config\..*|"
    r"cypress\.config\..*|playwright\.config\..*|\.coveragerc)$)"
)
NOISE_DIRS = SKIP_DIRS | {"dist", "__pycache__", ".pytest_cache", ".mypy_cache", ".tox", "coverage", ".nyc_output"}
TESTLIKE_NAME = re.compile(r"(?i)(loadgen|load-?test|e2e|mock|test|benchmark|bench)")
BUILD_FILES = {"pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts",
               "package.json", "go.mod", "go.sum", "pyproject.toml", "setup.py", "setup.cfg",
               "requirements.txt", "Pipfile", "poetry.lock", "package-lock.json", "yarn.lock",
               "pnpm-lock.yaml", "Cargo.toml", "Cargo.lock", "Gemfile", "composer.json", "*.csproj"}


def image_basename(ref: str) -> str:
    ref = re.sub(r"\$\{[^}]*\}/?|\$\([^)]*\)/?", "", ref).split("@")[0]
    last = ref.rstrip("/").split("/")[-1]
    return last.split(":")[0].lower()


# --------------------------------------------------------------------------- #
# Image names assembled in templates (same logic as only-prod-files.html)
#   image: "{{ .Values.global.registry }}/{{ .Chart.Name }}:{{ .Chart.AppVersion }}", include "x.name", printf ...
# --------------------------------------------------------------------------- #
TPL_IMAGE_RAW = re.compile(r"^[ \t]*-?[ \t]*image:[ \t]*(.*\{\{.*)$", re.M)
TPL_CTRL = {"if", "else", "end", "with", "range", "define", "block", "break", "continue"}
TPL_DEFINE = re.compile(r"\{\{-?\s*(define|if|range|with|block|end)\b([\s\S]*?)-?\}\}")
TPL_CANDIDATES: dict[str, set[str]] = {}


def _tpl_split(src: str, pipe: bool) -> list[str]:
    out, cur, q, depth = [], "", None, 0
    for ch in src:
        if q:
            cur += ch
            if ch == q:
                q = None
            continue
        if ch in "\"'`":
            q = ch; cur += ch; continue
        if ch == "(":
            depth += 1; cur += ch; continue
        if ch == ")":
            depth -= 1; cur += ch; continue
        if depth == 0 and (ch == "|" if pipe else ch.isspace()):
            if pipe or cur:
                out.append(cur.strip())
            cur = ""
            continue
        cur += ch
    if pipe or cur:
        out.append(cur.strip())
    return [x for x in out if x != "" or pipe]


_MISSING = object()


def _tpl_lookup_raw(values, key: str):
    n = values
    if key == "":
        return n
    for k in key.split("."):
        if not isinstance(n, dict) or k not in n:
            return _MISSING
        n = n[k]
    return n


def _tpl_scalar(n) -> str:
    if isinstance(n, bool):
        return "true" if n else "false"
    if isinstance(n, float) and n.is_integer():
        return str(int(n))
    return str(n)


def _tpl_compose(o) -> str:
    """Image map {registry, repository|repo|name|image, tag} -> 'registry/repository:tag'."""
    if not isinstance(o, dict):
        return ""
    repo = next((o[k] for k in ("repository", "repo", "name", "image") if isinstance(o.get(k), str) and o.get(k)), "")
    if not repo:
        return ""
    reg = o["registry"] if isinstance(o.get("registry"), str) else ""
    t = o.get("tag")
    tag = _tpl_scalar(t) if isinstance(t, (str, int, float)) and not isinstance(t, bool) else ""
    return (reg + "/" if reg else "") + repo + (":" + tag if tag else "")


def _tpl_lookup(values, key: str) -> str:
    n = _tpl_lookup_raw(values, key)
    if n is _MISSING or n is None:
        return ""
    if isinstance(n, dict):
        return _tpl_compose(n)
    if isinstance(n, list):
        return ""
    return _tpl_scalar(n)


def _tpl_join(a, b):
    return a + "." + b if a and b else (a or b)


def _tpl_path_of(tok, ctx):
    """Values path a token stands for (.Values.x, $.Values.x, .x inside with, $var.x), else None."""
    if not tok:
        return None
    v = re.fullmatch(r"\$([A-Za-z_]\w*)((?:\.[\w-]+)*)", tok)
    if v:
        x = (ctx.get("vars") or {}).get(v.group(1))
        return _tpl_join(x["path"], v.group(2)[1:]) if x and x["path"] is not None else None
    if tok[0] == "(" and tok[-1] == ")":
        t = _tpl_split(tok[1:-1].strip(), False)
        return _tpl_path_of(t[0], ctx) if len(t) == 1 else None
    t = re.sub(r"^\$(?=\.)", "", tok)
    if t == ".Values":
        return ""
    if t.startswith(".Values."):
        return t[8:]
    dot = ctx.get("dot")
    if t == ".":
        return dot
    if re.match(r"\.[A-Za-z_]", t) and not re.match(r"\.(Values|Chart|Release|Capabilities|Files|Template)\b", t) and dot is not None:
        return _tpl_join(dot, t[1:])
    return None


def _tpl_image_arg(arg, ctx) -> str:
    cands = []
    if arg[0] == "(" and arg[-1] == ")":
        t = _tpl_split(arg[1:-1].strip(), False)
        if t and t[0] == "dict":
            cands += t[2::2]
        elif len(t) == 1:
            cands.append(t[0])
    else:
        cands.append(arg)
    for c in cands:
        p_ = _tpl_path_of(c, ctx)
        if p_ is not None:
            raw = _tpl_lookup_raw(ctx["values"], p_)
            r = _tpl_compose(raw) if raw is not _MISSING else ""
            if r:
                return r
    return ""


def _tpl_merge(a, b):
    if not isinstance(a, dict) or not isinstance(b, dict):
        return b
    out = dict(a)
    for k, v in b.items():
        out[k] = _tpl_merge(out[k], v) if k in out else v
    return out


def tpl_defines(text: str, out: dict) -> None:
    depth, name, start = 0, None, 0
    for m in TPL_DEFINE.finditer(text):
        if m.group(1) == "end":
            depth -= 1
            if depth == 0 and name is not None:
                out.setdefault(name, text[start:m.start()])
                name = None
            if depth < 0:
                depth = 0
        else:
            if m.group(1) == "define" and depth == 0:
                nm = re.match(r'\s*"([^"]+)"', m.group(2))
                name = nm.group(1) if nm else None
                start = m.end()
            depth += 1


def _tpl_term(tok, ctx, d) -> str:
    if not tok:
        return ""
    if len(tok) >= 2 and tok[0] in "\"'`" and tok[-1] == tok[0]:
        return tok[1:-1]
    if re.fullmatch(r"-?\d+(\.\d+)?", tok):
        return tok
    if tok[0] == "(" and tok[-1] == ")":
        return _tpl_action(tok[1:-1], ctx, d)
    vm = re.fullmatch(r"\$([A-Za-z_]\w*)((?:\.[\w-]+)*)", tok)
    if vm:
        x = (ctx.get("vars") or {}).get(vm.group(1))
        if not x:
            return ""
        if not vm.group(2):
            return x["val"]
        return _tpl_lookup(ctx["values"], _tpl_join(x["path"], vm.group(2)[1:])) if x["path"] is not None else ""
    p_ = _tpl_path_of(tok, ctx)
    if p_ is not None:
        return "" if p_ == "" and not re.sub(r"^\$", "", tok).startswith(".Values") else _tpl_lookup(ctx["values"], p_)
    t = tok[1:] if tok.startswith("$") else tok
    return {".Chart.Name": ctx["name"], ".Chart.AppVersion": ctx["appVersion"], ".Chart.Version": ctx["version"]}.get(t, "")


def _tpl_include(name, ctx, d, arg_path=None) -> str:
    if name.endswith(".fullname"):
        return _tpl_lookup(ctx["values"], "fullnameOverride") or _tpl_lookup(ctx["values"], "nameOverride") or ctx["name"]
    if name.endswith(".name"):
        return _tpl_lookup(ctx["values"], "nameOverride") or ctx["name"]
    if name in ctx["helpers"] and d < 4:
        return _tpl_text(ctx["helpers"][name], dict(ctx, dot=arg_path, vars={}), d + 1)
    return ""


def _tpl_call(toks, ctx, d) -> str:
    if not toks:
        return ""
    h, a = toks[0], toks[1:]
    g = lambda i: a[i] if i < len(a) else ""
    if h == "default":
        return _tpl_call(a[1:], ctx, d) or _tpl_term(g(0), ctx, d)
    if h == "printf":
        fmt, args = _tpl_term(g(0), ctx, d), [_tpl_term(x, ctx, d) for x in a[1:]]
        it = iter(args)
        return re.sub(r"%%|%[-+# 0-9.]*[svdqf]", lambda m: "%" if m.group() == "%%" else next(it, ""), fmt)
    if h in ("include", "template"):
        name, arg = _tpl_term(g(0), ctx, d), g(1)
        if arg and re.search(r"(?i)image", name):
            img = _tpl_image_arg(arg, ctx)
            if img:
                return img
        return _tpl_include(name, ctx, d, _tpl_path_of(arg, ctx) if arg else None)
    if h == "tpl":
        return _tpl_text(_tpl_term(g(0), ctx, d), ctx, d + 1) if d < 4 else ""
    if h == "required":
        return _tpl_term(g(1), ctx, d)
    if h == "coalesce":
        for x in a:
            v = _tpl_term(x, ctx, d)
            if v:
                return v
        return ""
    if h in ("quote", "squote", "toString", "trim"):
        return _tpl_term(g(0), ctx, d).strip()
    if h == "lower":
        return _tpl_term(g(0), ctx, d).lower()
    if h == "upper":
        return _tpl_term(g(0), ctx, d).upper()
    return _tpl_term(h, ctx, d)


def _tpl_action(inner: str, ctx, d) -> str:
    inner = inner.strip()
    asg = re.fullmatch(r"\$([A-Za-z_]\w*)\s*:?=\s*([\s\S]+)", inner)
    if asg:
        if ctx.get("vars") is not None:
            rhs = asg.group(2).strip()
            pt = _tpl_split(rhs, True)
            one = _tpl_split(pt[0], False) if len(pt) == 1 else []
            ctx["vars"][asg.group(1)] = {"val": _tpl_action(rhs, ctx, d), "path": _tpl_path_of(one[0], ctx) if len(one) == 1 else None}
        return ""
    if not inner or inner.startswith("/*") or ":=" in inner:
        return ""
    if inner.split()[0] in TPL_CTRL:
        return ""
    parts = _tpl_split(inner, True)
    v = _tpl_call(_tpl_split(parts[0], False), ctx, d)
    for p_ in parts[1:]:
        t = _tpl_split(p_, False)
        f = t[0] if t else ""
        a1 = t[1] if len(t) > 1 else ""
        if f == "default":
            if not v:
                v = _tpl_term(a1, ctx, d)
        elif f == "lower":
            v = v.lower()
        elif f == "upper":
            v = v.upper()
        elif f == "trim":
            v = v.strip()
        elif f == "trimSuffix":
            x = _tpl_term(a1, ctx, d)
            if x and v.endswith(x):
                v = v[:-len(x)]
        elif f == "trimPrefix":
            x = _tpl_term(a1, ctx, d)
            if x and v.startswith(x):
                v = v[len(x):]
        elif f == "trunc":
            m = re.match(r"-?\d+", _tpl_term(a1, ctx, d))
            if m and int(m.group()) >= 0:
                v = v[:int(m.group())]
        elif f == "replace":
            x, y = _tpl_term(a1, ctx, d), _tpl_term(t[2] if len(t) > 2 else "", ctx, d)
            if x:
                v = v.replace(x, y)
    return v


def _tpl_first_branch(text: str) -> str:
    """Keep only the first branch of if/else (and with/range ... else)."""
    out, pos, stack = [], 0, []
    for m in re.finditer(r"\{\{-?([\s\S]*?)-?\}\}", text):
        skipping = any(stack)
        words = m.group(1).split()
        word = words[0] if words else ""
        if not skipping:
            out.append(text[pos:m.start()])
        if word in ("if", "with", "range", "block", "define"):
            stack.append(False)
        elif word == "else":
            if stack:
                stack[-1] = True
        elif word == "end":
            if stack:
                stack.pop()
        elif not skipping:
            out.append(m.group())
        pos = m.end()
    if not any(stack):
        out.append(text[pos:])
    return "".join(out)


def _tpl_text(text: str, ctx, d, mark: bool = False) -> str:
    def one(m):
        v = _tpl_action(m.group(1), ctx, d)
        return "\x00" if v == "" and mark else v
    return re.sub(r"\s+", "", re.sub(r"\{\{-?([\s\S]*?)-?\}\}", one, _tpl_first_branch(text)))


def clean_image_ref(r: str) -> str:
    r = re.sub(r"/+$", "", re.sub(r":+$", "", re.sub(r"^/+", "", re.sub(r"/{2,}", "/", re.sub(r"[\"']", "", r)))))
    return r if re.fullmatch(r"[A-Za-z0-9._/:@-]+", r) and re.search(r"[A-Za-z]", image_basename(r)) else ""


def tpl_image(raw: str, ctx) -> str:
    v = raw.strip()
    if len(v) >= 2 and v[0] in "\"'" and v[-1] == v[0]:
        v = v[1:-1]
    r = _tpl_text(v, ctx, 0, True)
    last = r.split("/")[-1].split("@")[0].split(":")[0]
    if not last or "\x00" in last:          # the image name itself is unknown - do not guess (registry only ...)
        return ""
    return clean_image_ref(r.replace("\x00", ""))


def tpl_context(values, chart_meta, helper_texts, overlays=None) -> dict:
    helpers: dict = {}
    for t in helper_texts:
        tpl_defines(t, helpers)
    meta = chart_meta if isinstance(chart_meta, dict) else {}
    s_ = lambda x: "" if x is None else ("true" if x is True else "false" if x is False else str(x))
    return {"values": values if isinstance(values, dict) else {}, "name": s_(meta.get("name")),
            "appVersion": s_(meta.get("appVersion")), "version": s_(meta.get("version")), "helpers": helpers,
            "overlays": [o for o in (overlays or [])]}


def _tpl_dot(text: str, idx: int):
    """Values path of '.' at idx (inside {{ with .Values.x }} blocks), like tplDot in only-prod-files.html."""
    st: list = []
    for m in re.finditer(r"\{\{-?([\s\S]*?)-?\}\}", text[:idx]):
        w = m.group(1).split()
        k = w[0] if w else ""
        outer = st[-1] if st else None
        if k == "with":
            a = re.sub(r"^\$(?=\.)", "", w[1] if len(w) > 1 else "")
            path = None
            if a == ".Values":
                path = ""
            elif a.startswith(".Values."):
                path = a[8:]
            elif re.match(r"\.[A-Za-z_]", a) and not re.match(r"\.(Chart|Release|Capabilities|Files|Template)\b", a) and outer is not None:
                path = (outer + "." if outer else "") + a[1:]
            st.append(path)
        elif k in ("range", "define"):
            st.append(None)
        elif k in ("if", "block"):
            st.append(outer)
        elif k == "end":
            if st:
                st.pop()
    return st[-1] if st else None


def _tpl_vars_before(text: str, idx: int, ctx) -> dict:
    """{{ $x := ... }} assignments above the image line."""
    vars_: dict = {}
    for m in re.finditer(r"\{\{-?([\s\S]*?)-?\}\}", text[:idx]):
        inner = m.group(1).strip()
        if re.match(r"\$[A-Za-z_]\w*\s*:?=", inner):
            c = dict(ctx, dot=_tpl_dot(text, m.start()))
            c["vars"] = vars_
            _tpl_action(inner, c, 0)
    return vars_


def tpl_image_at(raw: str, text: str, idx: int, ctx) -> str:
    """values.yaml first, then values.yaml + each environment values file."""
    dot = _tpl_dot(text, idx)

    def attempt(values):
        c = dict(ctx, values=values)
        return tpl_image(raw, dict(c, dot=dot, vars=_tpl_vars_before(text, idx, c)))
    r = attempt(ctx["values"])
    if r:
        return r
    for o in ctx.get("overlays") or []:
        r = attempt(_tpl_merge(ctx["values"], o))
        if r:
            return r
    return ""


def tpl_images_from(text: str, where: str, ctx) -> None:
    bt = blank_actions(text)
    plain_ok = {bt.count("\n", 0, m.start()) + 1 for m in IMAGE_LINE.finditer(bt)
                if image_basename(m.group(1)) and image_basename(m.group(1)) not in PLACEHOLDER_IMAGES}
    for m in TPL_IMAGE_RAW.finditer(text):
        img = tpl_image_at(m.group(1), text, m.start(), ctx)
        line_no = text.count("\n", 0, m.start()) + 1
        if (not img or image_basename(img) in PLACEHOLDER_IMAGES) and line_no not in plain_ok:
            cn = container_name(text, m.start())
            if "{{" in cn:
                c2 = dict(ctx, dot=_tpl_dot(text, m.start()))
                c2["vars"] = _tpl_vars_before(text, m.start(), c2)
                cn = _tpl_text(re.sub(r"""^["']|["']$""", "", cn), c2, 0)
            cn = re.sub(r"""^["']|["']$""", "", cn)
            cands = list(dict.fromkeys(x for x in (cn, ctx["name"]) if x and re.fullmatch(r"[A-Za-z0-9._-]+", x)))
            if cands:
                PIPELINE_LINES.append({"file": where, "line": line_no, "cands": cands})
        if img:
            TPL_CANDIDATES.setdefault(img, set()).add(f"{where}:{text.count(chr(10), 0, m.start()) + 1}")


# --------------------------------------------------------------------------- #
# CI files: helm --set image..., docker/kaniko/jib builds (same logic as only-prod-files.html)
# --------------------------------------------------------------------------- #
CI_NAMES = {"Jenkinsfile", "Makefile", "makefile", "GNUmakefile", ".gitlab-ci.yml", ".gitlab-ci.yaml", "bitbucket-pipelines.yml",
            ".drone.yml", "cloudbuild.yaml", "cloudbuild.yml", "buildspec.yml", "Taskfile.yml", "justfile"}
CI_VAR = re.compile(r"""^\s*(?:-\s*)?(?:export\s+|def\s+|env\.|ENV\s+|ARG\s+|set\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*(?::=|\?=|=|:)\s*["']?([^"'\s#]+)["']?\s*$""")
CI_VALUE_OPTS = {"--build-arg", "--target", "--platform", "--label", "--cache-from", "--cache-to", "--secret", "--progress",
                 "--network", "--ssh", "-o", "--output", "--iidfile", "--add-host", "--build-context"}


def is_ci_file(p: str) -> bool:
    parts = p.split("/")
    b = parts[-1]
    if testlike_path(parts[:-1]):
        return False
    if re.search(r"\.(sh|groovy)$", b):
        return "src" not in parts[:-1]
    if b in CI_NAMES or b.startswith("Jenkinsfile") or re.match(r"azure-pipelines.*\.ya?ml$", b) \
            or re.search(r"\.gitlab-ci\.ya?ml$", b) or b.endswith(".mk"):
        return True
    return bool(re.match(r"(\.github/workflows|\.gitlab|\.circleci|\.tekton|ci|\.ci|pipelines?)/", p)) and bool(re.search(r"\.ya?ml$", b))


def ci_subst(s: str, vars_: dict) -> str:
    rx = re.compile(r"\$\{\{\s*(?:env\.|vars\.)?(\w+)\s*\}\}|\$\{(?:env\.)?(\w+)\}|\$\((\w+)\)|\$(\w+)")
    for _ in range(3):
        s = rx.sub(lambda m: vars_.get(next(g for g in m.groups() if g is not None), m.group()), s)
    s = re.sub(r"\$\{\{[^}]*\}\}|\$\{[^}]*\}|\$\([^)]*\)|\$\w+", "", s)
    return re.sub(r"""^["']+|["']+$""", "", s)


def ci_tokens(s: str) -> list[str]:
    out, cur, q, has = [], "", None, False
    for ch in s:
        if q:
            if ch == q:
                q = None
            else:
                cur += ch
            continue
        if ch in "\"'":
            q = ch; has = True; continue
        if ch.isspace():
            if cur or has:
                out.append(cur)
            cur, has = "", False
            continue
        cur += ch
    if cur or has:
        out.append(cur)
    return out


class CiScan:
    def __init__(self, repo: Path, skip: set[Path]):
        self.repo = repo
        self.files = sorted(f.relative_to(repo).as_posix() for f in walk_files(repo, skip) if f.is_file())
        self.file_set = set(self.files)
        self.dirs = set()
        for dirpath, dirnames, _ in os.walk(repo):
            dp = Path(dirpath)
            dirnames[:] = [x for x in dirnames if (not skip_abs(dp / x) or (INCLUDE_GENERATED and x in BUILD_DIRS))
                           and (dp / x).resolve() not in skip]
            for x in dirnames:
                self.dirs.add((dp / x).relative_to(repo).as_posix())
        for f in self.files:
            d = _dir_name(f)
            while d:
                self.dirs.add(d)
                d = _dir_name(d)

    def read(self, rel_path: str, limit: int) -> str:
        try:
            return (self.repo / rel_path).read_bytes()[:limit].decode("utf-8", errors="replace")
        except OSError:
            return ""

    @staticmethod
    def base(file: str) -> str:
        b = _base_name(file)
        return _dir_name(file) if b in ("Makefile", "makefile", "GNUmakefile") or b.endswith(".mk") else ""

    def ci_dir(self, path: str, file: str, vars_: dict, extra=None):
        c = re.sub(r"^dir://", "", ci_subst(path, vars_))
        bases = list(dict.fromkeys([self.base(file)] + ([extra] if extra is not None else []) + [_dir_name(file), ""]))
        for b in bases:
            r = _norm_rel(b, c)
            if r is not None and (r == "" or r in self.dirs):
                return r
        return None

    def ci_file(self, path: str, file: str, vars_: dict, ctx_dir):
        c = ci_subst(path, vars_)
        bases = list(dict.fromkeys([self.base(file)] + ([ctx_dir] if ctx_dir is not None else []) + [_dir_name(file), ""]))
        for b in bases:
            r = _norm_rel(b, c)
            if r is not None and r in self.file_set:
                return r
        return None

    def docker_target(self, dockerfile, ctx, file, vars_):
        ctx_dir = "" if ctx is None else self.ci_dir(ctx, file, vars_)
        df = self.ci_file(dockerfile, file, vars_, ctx_dir) if dockerfile else None
        if not df and ctx_dir is not None:
            cand = _norm_rel(ctx_dir, "Dockerfile")
            if cand in self.file_set:
                df = cand
        if df:
            for ln in self.read(df, 4 * 1048576).split("\n"):
                m = re.match(r"^\s*(?:COPY|ADD)\s+(.*)$", ln, re.I)
                if not m:
                    continue
                toks = ci_tokens(m.group(1))
                if any(t.startswith("--from") for t in toks):
                    continue
                for src in [t for t in toks if not t.startswith("--")][:-1]:
                    k = re.search(r"(^|/)(target|build/libs)/", src)
                    if not k:
                        continue
                    prefix = re.sub(r"^\./", "", src[:k.start()])
                    md = _norm_rel(ctx_dir or "", prefix)
                    if md is not None and (md == "" or md in self.dirs):
                        return md
            return _dir_name(df)
        return ctx_dir

    def scan(self):
        images: dict[str, set[str]] = {}
        hints: dict[str, str] = {}

        def hint(ref, target):
            base = image_basename(clean_image_ref(ref))
            if base and target is not None and base not in hints:
                hints[base] = target
        for file in [f for f in self.files if is_ci_file(f)]:
            text = self.read(file, 2 * 1048576)
            raw = text.split("\n")
            vars_: dict[str, str] = {}
            for ln in raw:
                m = CI_VAR.match(ln)
                if m and m.group(1) not in vars_:
                    vars_[m.group(1)] = m.group(2)
            logical, i = [], 0
            while i < len(raw):
                ln, start = raw[i], i + 1
                while re.search(r"\\\s*$", ln) and i + 1 < len(raw):
                    i += 1
                    ln = re.sub(r"\\\s*$", " ", ln) + raw[i]
                logical.append((ln, start))
                i += 1
            for ln, line_no in [(re.sub(r"\$\{\{([^}]*)\}\}", lambda m: "${{" + re.sub(r"\s+", "", m.group(1)) + "}}", x), n_)
                                for x, n_ in logical]:
                for m in re.finditer(r"""--set(?:-string)?(?:=|\s+)(?:"([^"]*)"|'([^']*)'|(\S+))""", ln):
                    val = next(g for g in m.groups() if g is not None)
                    for kv in val.split(","):
                        k = kv.find("=")
                        if k <= 0:
                            continue
                        key = kv[:k].strip().lower()
                        segs = key.split(".")
                        if not (key == "image" or (segs[-1] in ("repository", "image", "name", "repo") and any("image" in x for x in segs))):
                            continue
                        img = clean_image_ref(ci_subst(kv[k + 1:].strip(), vars_))
                        if img:
                            images.setdefault(img, set()).add(f"{file}:{line_no}")
                db = re.search(r"\b(?:docker|podman|nerdctl|buildah)\s+(?:buildx\s+)?(?:build|bud)\b(.*)$", ln)
                if db:
                    toks, tags, dfile, ctx = ci_tokens(db.group(1)), [], None, None
                    j = 0
                    while j < len(toks):
                        t = toks[j]
                        if t in ("&&", "||", ";", "|"):
                            break
                        if t in ("-t", "--tag"):
                            j += 1; tags.append(toks[j] if j < len(toks) else "")
                        elif t.startswith("--tag="):
                            tags.append(t[6:])
                        elif t in ("-f", "--file"):
                            j += 1; dfile = toks[j] if j < len(toks) else None
                        elif t.startswith("--file="):
                            dfile = t[7:]
                        elif t in CI_VALUE_OPTS:
                            j += 1
                        elif t.startswith("-"):
                            pass
                        else:
                            ctx = re.sub(r";+$", "", t)
                        j += 1
                    if tags:
                        target = self.docker_target(dfile or None, ctx, file, vars_)
                        for t in tags:
                            hint(ci_subst(t, vars_), target)
                if re.search(r"--destination\b", ln):
                    def val(rx):
                        m = re.search(rx, ln)
                        if not m:
                            return None
                        tk = ci_tokens(m.group(1))
                        return tk[0] if tk and tk[0] else None
                    ctx, df = val(r"--context(?:=|\s+)(\S+)"), val(r"--dockerfile(?:=|\s+)(\S+)")
                    target = self.docker_target(df, "." if ctx is None else ctx, file, vars_)
                    for m in re.finditer(r"--destination(?:=|\s+)(\S+)", ln):
                        tk = ci_tokens(m.group(1))
                        hint(ci_subst(tk[0] if tk else "", vars_), target)
                jm = re.search(r"-D(?:jib\.to\.image|image|spring-boot\.build-image\.imageName)=(\S+)", ln)
                if jm:
                    target = ""
                    pl = re.search(r"(?:\s-pl|--projects)(?:=|\s+)(\S+)", ln)
                    pf = re.search(r"\s-f(?:=|\s+)(\S+)", ln)
                    gt = re.search(r"(?:^|\s):?([\w-]+(?::[\w-]+)*):(?:jib|jibDockerBuild|jibBuildTar|bootBuildImage)\b", ln)
                    if pl:
                        first = (ci_tokens(pl.group(1)) or [""])[0].split(",")[0]
                        if first.startswith(":"):
                            target = "name:" + first[1:]
                        else:
                            d_ = self.ci_dir(first, file, vars_)
                            target = d_ if d_ is not None else "name:" + first
                    elif pf:
                        fp = (ci_tokens(pf.group(1)) or [""])[0]
                        d_ = self.ci_dir((_dir_name(fp) or ".") if fp.endswith(".xml") else fp, file, vars_)
                        if d_ is not None:
                            target = d_
                    elif gt:
                        d_ = self.ci_dir(gt.group(1).replace(":", "/"), file, vars_)
                        if d_ is not None:
                            target = d_
                    tk = ci_tokens(jm.group(1))
                    hint(ci_subst(tk[0] if tk else "", vars_), target)
        return images, hints


def ci_unit(target: str, units: dict, repo: Path):
    if target.startswith("name:"):
        n = target[5:]
        rank = {"maven": 0, "gradle": 1, "generic": 2}
        cands = sorted([u for u in units.values() if u.name == n or n.lower() in u.aliases],
                       key=lambda u: (rank[u.kind], u.path.relative_to(repo).as_posix() if inside(u.path, repo) else str(u.path)))
        return cands[0] if cands else None
    first = None
    d = target
    while True:
        u = units.get((repo / d).resolve() if d else repo.resolve())
        if u:
            if u.kind != "generic" and u.packaging != "pom":
                return u
            if first is None and u.kind == "generic":
                first = u
        if d == "":
            break
        d = _dir_name(d)
    if first:
        return first
    path = (repo / target).resolve() if target else repo.resolve()
    return Unit(_base_name(target) or repo.name, path, "generic")


def images_from_values(values, where: str, acc: dict):
    """Find image names in a values tree: image: x, image: {repository: x}, image.master: x ..."""
    def walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, path + [str(k)])
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, path + [str(i)])
        elif isinstance(node, str) and path:
            key = path[-1].lower()
            if any(p.lower() in ("test", "tests") for p in path):
                return
            in_image = any("image" in p.lower() for p in path)
            if key in IMAGE_META_KEYS or not in_image or not node.strip():
                return
            if key not in ("repository", "image", "name") and not any(p.lower() == "image" or p.lower().endswith("image") for p in path[-2:]):
                return
            if re.fullmatch(r"[A-Za-z0-9._/${}:@-]+", node) and not re.fullmatch(r"[0-9.]+|latest|always|ifnotpresent|never", node, re.I):
                acc.setdefault(node, set()).add(f"{where}:{'.'.join(path)}")
    walk(values, [])


def collect_images(charts: list[Path], repo: Path, rel, use_manifests: bool, skip: set[Path]) -> dict:
    acc: dict[str, set[str]] = {}
    for chart in charts:
        main_values, overlays = {}, []
        for vf in sorted(chart.glob("values*.y*ml")):
            data = load_yaml(vf)
            if isinstance(data, dict):
                images_from_values(data, rel(vf), acc)
                if re.fullmatch(r"(?i)values\.ya?ml", vf.name):
                    main_values = data
                else:
                    overlays.append(data)
        tdir = chart / "templates"
        all_t = sorted((p_ for p_ in tdir.rglob("*") if p_.is_file()), key=lambda x: rel(x)) if tdir.is_dir() else []
        ctx = tpl_context(main_values, load_yaml(chart / "Chart.yaml"),
                          [x.read_text(encoding="utf-8", errors="replace") for x in all_t], overlays)
        for t in sorted(tdir.rglob("*.y*ml")) if tdir.is_dir() else []:
            if {"tests", "test"} & set(t.relative_to(chart).parts):
                continue
            raw_t = t.read_text(encoding="utf-8", errors="replace")
            text = blank_actions(raw_t)
            for m in IMAGE_LINE.finditer(text):
                acc.setdefault(m.group(1), set()).add(f"{rel(t)}:{text.count(chr(10), 0, m.start()) + 1}")
            tpl_images_from(raw_t, rel(t), ctx)
    if use_manifests:
        chart_dirs = set(charts)
        for f in walk_files(repo, skip):
            if f.suffix not in (".yaml", ".yml") or testlike_path(f.relative_to(repo).parts[:-1]):
                continue
            if any(inside(f.resolve(), c) for c in chart_dirs):
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if not WORKLOAD_KINDS.search(text):
                continue
            for m in IMAGE_LINE.finditer(text):
                acc.setdefault(m.group(1), set()).add(f"{rel(f)}:{text.count(chr(10), 0, m.start()) + 1}")
    return acc


class Unit:
    def __init__(self, name: str, path: Path, kind: str):
        self.name, self.path, self.kind = name, path, kind
        self.group = ""
        self.packaging = "jar"
        self.modules: list[Path] = []
        self.deps: list[tuple[str, str]] = []  # (group, artifact) or ("", gradle-path)
        self.parent: tuple[str, str] | None = None
        self.groot: Path | None = None   # Gradle: directory of settings.gradle
        self.app = False                 # builds a runnable application (Dockerfile, jib, Spring Boot, Quarkus, application/war)
        self.main = False                # has a main class / @SpringBootApplication in src/main
        self.fw = False                  # ... with a framework start class (@SpringBootApplication, @QuarkusMain, @MicronautApplication)
        self.aliases: set[str] = {name.lower()}
        self.src_dirs: list[str] = []      # extra source/resource folders declared in pom.xml / build.gradle


def _xml_child(el, tag):
    for c in el:
        if c.tag.split("}")[-1] == tag:
            return c
    return None


def _xml_text(el, tag):
    c = _xml_child(el, tag) if el is not None else None
    return (c.text or "").strip() if c is not None and c.text else ""


def index_units(repo: Path, skip: set[Path]) -> dict[Path, Unit]:
    units: dict[Path, Unit] = {}
    gradle_settings = []
    for f in walk_files(repo, skip):
        if any(TEST_DIR.match(p) for p in f.relative_to(repo).parts[:-1]):
            continue
        d = f.parent.resolve()
        if f.name == "pom.xml":
            try:
                root = ET.parse(f).getroot()
            except ET.ParseError:
                continue
            aid = _xml_text(root, "artifactId")
            if not aid:
                continue
            u = Unit(aid, d, "maven")
            par = _xml_child(root, "parent")
            u.group = _xml_text(root, "groupId") or _xml_text(par, "groupId")
            u.packaging = _xml_text(root, "packaging") or "jar"
            if par is not None:
                u.parent = (_xml_text(par, "groupId"), _xml_text(par, "artifactId"))
            mods = _xml_child(root, "modules")
            for m in (mods if mods is not None else []):
                if m.text:
                    u.modules.append((d / m.text.strip()).resolve())
            for section in ("dependencies", "dependencyManagement"):
                sec = _xml_child(root, section)
                if section == "dependencyManagement" and sec is not None:
                    sec = _xml_child(sec, "dependencies")
                for dep in (sec if sec is not None else []):
                    scope = _xml_text(dep, "scope") or "compile"
                    if scope == "test" or _xml_text(dep, "classifier") in ("tests", "test-jar") \
                            or _xml_text(dep, "type") == "test-jar":
                        continue
                    if section == "dependencyManagement" and scope != "import":
                        continue
                    u.deps.append((_xml_text(dep, "groupId"), _xml_text(dep, "artifactId")))
            # image names declared in the pom (jib / docker plugins)
            raw = f.read_text(encoding="utf-8", errors="replace")
            for m in re.finditer(r"<(?:image|imageName|name)>([^<]+)</(?:image|imageName|name)>", raw):
                val = m.group(1).replace("${project.artifactId}", aid)
                if "/" in val or ":" in val or "${" in m.group(1):
                    u.aliases.add(image_basename(val))
            units[d] = u
        elif f.name in ("settings.gradle", "settings.gradle.kts"):
            gradle_settings.append(f)
    # Gradle projects
    for s in gradle_settings:
        base = s.parent.resolve()
        text = s.read_text(encoding="utf-8", errors="replace")
        for inc in re.findall(r"include\s*\(?\s*((?:[\"'][^\"']+[\"']\s*,?\s*)+)", text):
            for p in re.findall(r"[\"']:?([^\"']+)[\"']", inc):
                d = (base / p.replace(":", "/")).resolve()
                if d.is_dir() and d not in units:
                    units[d] = Unit(p.split(":")[-1], d, "gradle")
                    units[d].groot = base
        if base not in units:
            units[base] = Unit(base.name, base, "gradle")
            units[base].groot = base
    for d, u in units.items():
        if u.kind != "gradle":
            continue
        for bf in ("build.gradle", "build.gradle.kts"):
            if (d / bf).is_file():
                t = (d / bf).read_text(encoding="utf-8", errors="replace")
                for conf, p in re.findall(r"(\w+)\s*\(?\s*project\(\s*(?:path\s*:\s*)?[\"']:?([^\"']+)[\"']", t):
                    if "test" not in conf.lower():
                        u.deps.append(("", p))
    # Generic units: Dockerfile / language build file without Maven/Gradle
    for f in walk_files(repo, skip):
        d = f.parent.resolve()
        if d in units or any(TEST_DIR.match(p) for p in f.relative_to(repo).parts[:-1]):
            continue
        if f.name.lower().startswith("dockerfile") or f.name in ("package.json", "go.mod", "pyproject.toml",
                                                                 "setup.py", "requirements.txt", "Cargo.toml"):
            units[d] = Unit(d.name, d, "generic")
    docker_dirs = {f.parent.resolve() for f in walk_files(repo, skip) if f.name.lower().startswith("dockerfile")}
    for u in units.values():
        app = u.path in docker_dirs
        if not app and u.kind == "maven" and u.packaging != "pom" and (u.path / "pom.xml").is_file():
            app = bool(APP_POM.search((u.path / "pom.xml").read_text(encoding="utf-8", errors="replace")))
        if not app and u.kind == "gradle":
            app = any((u.path / bf).is_file() and APP_GRADLE.search((u.path / bf).read_text(encoding="utf-8", errors="replace"))
                      for bf in ("build.gradle", "build.gradle.kts"))
        u.app = app
        if u.kind == "maven" and (u.path / "pom.xml").is_file():
            u.src_dirs = declared_src_dirs((u.path / "pom.xml").read_text(encoding="utf-8", errors="replace"), "maven")
        if u.kind == "gradle":
            for bf in ("build.gradle", "build.gradle.kts"):
                if (u.path / bf).is_file():
                    u.src_dirs = sorted(set(u.src_dirs) | set(declared_src_dirs((u.path / bf).read_text(encoding="utf-8", errors="replace"), "gradle")))
    # Spring Boot / jib / Quarkus plugin declared in a parent pom (<build><plugins>, not pluginManagement) is inherited
    relu = lambda u: "" if u.path == repo.resolve() else (u.path.relative_to(repo.resolve()).as_posix() if inside(u.path, repo) else str(u.path))
    ordered = sorted(units.values(), key=relu)
    by_a: dict = {}
    for u in ordered:
        if u.kind == "maven" and u.name not in by_a:
            by_a[u.name] = u
    for u in ordered:
        if u.kind != "maven" or u.app or u.packaging == "pom":
            continue
        p_, n = u.parent, 0
        while p_ and n < 6:
            n += 1
            pu = by_a.get(p_[1])
            if not pu or pu is u:
                break
            try:
                raw = (pu.path / "pom.xml").read_text(encoding="utf-8", errors="replace")
            except OSError:
                break
            raw = re.sub(r"<pluginManagement>[\s\S]*?</pluginManagement>", "", raw)
            if APP_PLUGIN.search(raw):
                u.app = True
                break
            p_ = pu.parent
    return units


SRC_DIR_PREFIX = re.compile(r"^(?:\$\{(?:project\.)?basedir\}|\$\{project\.projectDir\}|\$\{projectDir\}|\$projectDir|\.)/")


def norm_src_dir(p: str):
    p = p.strip().replace("\\", "/")
    while True:
        q = SRC_DIR_PREFIX.sub("", p, count=1)
        if q == p:
            break
        p = q
    p = re.sub(r"/+$", "", p)
    if not p or "$" in p or p.startswith("/") or re.match(r"^[A-Za-z]:", p):
        return None
    if any(x in ("..", ".", "") or TEST_SRC_DIR.match(x) or TEST_DIR.match(x) for x in p.split("/")):
        return None
    return p


def declared_src_dirs(text: str, kind: str) -> list[str]:
    """Extra source/resource folders from pom.xml / build.gradle (same as the browser)."""
    raw = []
    if kind == "maven":
        t = re.sub(r"<!--[\s\S]*?-->", "", text)
        raw += [m.group(2) for m in re.finditer(r"<(sourceDirectory|warSourceDirectory)>\s*([^<]+?)\s*<", t)]
        for b in re.finditer(r"<resources>([\s\S]*?)</resources>", t):
            raw += re.findall(r"<directory>\s*([^<]+?)\s*<", b.group(1))
        for b in re.finditer(r"<sources>([\s\S]*?)</sources>", t):
            raw += re.findall(r"<source>\s*([^<]+?)\s*<", b.group(1))
    else:
        for line in text.split("\n"):
            if re.search(r"\bsrcDirs?\b", line):
                raw += re.findall(r"[\"']([^\"']+)[\"']", line)
    out = set()
    for r in raw:
        p = norm_src_dir(r)
        if p and p != "src/main" and not p.startswith("src/main/"):
            out.add(p)
    return sorted(out)


APP_POM = re.compile(r"jib-maven-plugin|spring-boot-maven-plugin|quarkus-maven-plugin|<packaging>\s*war\s*<")
APP_GRADLE = re.compile(r"""org\.springframework\.boot|com\.google\.cloud\.tools\.jib|io\.quarkus|["']application["']|^\s*application\s*$|\bapplication\s*\{|["']war["']|^\s*war\s*$""", re.M)
PIPELINE_LINES: list = []
PLACEHOLDER_IMAGES = {"nginx"}
APP_PLUGIN = re.compile(r"jib-maven-plugin|spring-boot-maven-plugin|quarkus-maven-plugin")
MAIN_RX = re.compile(r"@SpringBootApplication|@QuarkusMain|@MicronautApplication|\bstatic\s+void\s+main\s*\(|^\s*fun\s+main\s*\(", re.M)
FW_MAIN_RX = re.compile(r"@SpringBootApplication|@QuarkusMain|@MicronautApplication")


def _unit_rel(u, repo: Path) -> str:
    r = repo.resolve()
    if u.path == r:
        return ""
    return u.path.relative_to(r).as_posix() if inside(u.path, repo) else str(u.path)


def mark_main_classes(units: dict, repo: Path, skip: set) -> None:
    """Module has a main class / @SpringBootApplication in src/main (same as markMainClasses in the browser)."""
    files = sorted(f.relative_to(repo).as_posix() for f in walk_files(repo, skip) if f.is_file())
    dirs = [_unit_rel(u, repo) for u in units.values()]
    for u in sorted(units.values(), key=lambda x: _unit_rel(x, repo)):
        u.main = False
        u.fw = False
        if u.kind not in ("maven", "gradle") or u.packaging == "pom":
            continue
        up = _unit_rel(u, repo)
        pre = (up + "/" if up else "") + "src/main/"
        children = [d for d in dirs if d != up and (d != "" if up == "" else d.startswith(up + "/"))]
        srcs = [f for f in files if f.startswith(pre) and re.search(r"\.(java|kt|groovy|scala)$", f)
                and not any(f.startswith(c + "/") for c in children)][:400]
        for f in srcs:
            try:
                t = (repo / f).read_bytes()[:1048576].decode("utf-8", errors="replace")
            except OSError:
                continue
            if MAIN_RX.search(t):
                u.main = True
                if FW_MAIN_RX.search(t):
                    u.fw = True
                    break


def _app_ok(u, repo) -> bool:
    return not TESTLIKE_NAME.search(u.name) and not testlike_path([x for x in _unit_rel(u, repo).split("/") if x]) and u.packaging != "pom"


def pick_app(units: dict, repo: Path):
    cands = sorted([u for u in units.values() if _app_ok(u, repo) and (u.app or u.main)], key=lambda x: _unit_rel(x, repo))
    strong = [u for u in cands if u.app]
    pool = strong or cands
    if len(pool) > 1 and any(u.fw for u in pool):   # framework start class wins over a plain main()
        pool = [u for u in pool if u.fw]
    if len(pool) > 1:   # a module other (non-test) modules depend on is a library
        ref = {str(d[1]).split(":")[-1] for u in units.values() if _app_ok(u, repo) or u.packaging == "pom" for d in u.deps}
        leaves = [u for u in pool if u.name not in ref]
        if leaves:
            pool = leaves
    return pool[0] if len(pool) == 1 else None


def contains_unit(base: str, units: dict, repo: Path):
    if len(base) < 4:
        return None
    hits = [u for u in units.values() if u.kind in ("maven", "gradle") and _app_ok(u, repo)
            and any(len(n) >= 4 and (base in n or n in base) for n in (u.name.lower(), _unit_rel(u, repo).split("/")[-1].lower()))]
    if len(hits) > 1:
        fw = [u for u in hits if u.fw]
        if len(fw) == 1:
            return fw[0]
    return hits[0] if len(hits) == 1 else None   # "helm create" default - the pipeline sets the real image   # unresolved image lines: {"file", "line", "cands"}


def container_name(text: str, idx: int) -> str:
    """'- name: x' of the container whose image: line starts at idx (same as containerName in the browser)."""
    before = text[:idx].split("\n")
    rest = text[idx:].split("\n")
    img_line = rest[0]
    m0 = re.search(r"\S", img_line)
    ind = m0.start() if m0 else -1
    if re.match(r"^\s*-\s*image:", img_line):
        for ln in rest[1:8]:
            m = re.match(r"^(\s*)name:\s*(.+?)\s*$", ln)
            if m and len(m.group(1)) == ind + 2:
                return m.group(2)
            if ln.strip() and re.search(r"\S", ln).start() <= ind:
                break
        return ""
    for ln in reversed(before[-13:-1]):
        m = re.match(r"^(\s*)-\s*name:\s*(.+?)\s*$", ln)
        if m and len(m.group(1)) + 2 == ind:
            return m.group(2)
        if ln.strip() and re.search(r"\S", ln).start() < ind - 2:
            break
    return ""


def pipeline_plan(images: dict, units: dict, skaf: dict, ci_hints: dict, repo: Path):
    """Images only the pipeline knows: unresolved image line -> container/chart name -> module; or the only application."""
    extra: dict[str, set] = {}
    forced: dict[str, Unit] = {}
    lines = sorted(PIPELINE_LINES, key=lambda x: (x["file"], x["line"]))
    if not lines:
        return extra, forced
    known = {image_basename(r) for r in images if image_basename(r)}
    known0 = set(known)
    covered = {u.path for u in (match_image(b_, units, skaf, ci_hints, repo)[0] for b_ in known) if u}
    done = set()
    for i, pl in enumerate(lines):
        for c in pl["cands"]:
            base = image_basename(c)
            if not base:
                continue
            if base in known:
                done.add(i)
                break
            u = match_image(base, units, skaf, ci_hints, repo)[0]
            how = None
            if not u:
                u = contains_unit(base, units, repo)
                how = "pipeline · name contains" if u else None
            if u:
                if u.path not in covered:
                    extra.setdefault(c, set()).add(f"{pl['file']}:{pl['line']}")
                    if how:
                        forced[base] = (u, how)
                    known.add(base)
                    covered.add(u.path)
                done.add(i)
                break
    own = bool(forced) or any(image_basename(r) and match_image(image_basename(r), units, skaf, ci_hints, repo)[0] for r in list(images) + list(extra))
    if not own:
        app = pick_app(units, repo)
        pick = next(((i, pl, c) for i, pl in enumerate(lines) for c in pl["cands"] if image_basename(c) and image_basename(c) not in known0), None)
        if app and pick:
            i, pl, c = pick
            extra.setdefault(c, set()).add(f"{pl['file']}:{pl['line']}")
            forced[image_basename(c)] = (app, "pipeline (only app)")
            known.add(image_basename(c))
            done.add(i)
    # every remaining pipeline line still gets an entry (without module) so the module can be chosen by hand
    for i, pl in enumerate(lines):
        if i in done:
            continue
        c = next((x for x in pl["cands"] if image_basename(x) and image_basename(x) not in known), None)
        if c:
            extra.setdefault(c, set()).add(f"{pl['file']}:{pl['line']}")
            known.add(image_basename(c))
    return extra, forced


def skaffold_map(repo: Path, skip: set[Path]) -> dict[str, Path]:
    out = {}
    if yaml is None:
        return out
    for f in walk_files(repo, skip):
        if not fnmatch.fnmatch(f.name, "skaffold*.y*ml"):
            continue
        try:
            docs = list(yaml.safe_load_all(f.read_text(encoding="utf-8", errors="replace")))
        except Exception:
            continue
        for doc in docs:
            build = (doc or {}).get("build") if isinstance(doc, dict) else None
            for art in (build or {}).get("artifacts") or []:
                if isinstance(art, dict) and art.get("image"):
                    ctx = (f.parent / str(art.get("context", "."))).resolve()
                    jib = art.get("jib") if isinstance(art.get("jib"), dict) else {}
                    if jib.get("project"):
                        proj = str(jib["project"]).lstrip(":").replace(":", "/")
                        if (ctx / proj).is_dir():
                            ctx = (ctx / proj).resolve()
                    if inside(ctx, repo):
                        out[image_basename(str(art["image"]))] = ctx
    return out


def tokens(name: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", name.lower()) if t}


def match_image(base: str, units: dict[Path, Unit], skaffold: dict[str, Path], ci: dict | None = None, repo: Path | None = None):
    if base in skaffold:
        ctx = skaffold[base]
        return (units.get(ctx) or Unit(ctx.name, ctx, "generic")), "skaffold"
    if ci and repo is not None and base in ci:
        u = ci_unit(ci[base], units, repo)
        if u:
            return u, "ci"
    exact = [u for u in units.values() if base in u.aliases]
    if exact:
        rank = {"maven": 0, "gradle": 1, "generic": 2}
        return sorted(exact, key=lambda u: (rank[u.kind], len(u.path.parts)))[0], "name"
    strip = re.compile(r"-(server|service|svc|app)$")
    for u in units.values():
        if any(strip.sub("", a) == strip.sub("", base) for a in u.aliases):
            return u, "name (suffix)"
    bt = tokens(base)
    scored = []
    for u in units.values():
        if u.packaging == "pom":
            continue
        ut = tokens(u.name)
        if ut and bt:
            j = len(bt & ut) / len(bt | ut)
            scored.append((j, u))
    scored.sort(key=lambda x: -x[0])
    if scored and scored[0][0] >= 0.6 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
        return scored[0][1], f"fuzzy ({scored[0][0]:.2f})"
    return None, None


def unit_closure(start: list[Unit], units: dict[Path, Unit], excluded: set | None = None) -> tuple[dict[Path, str], set[Path]]:
    """Return (units with reason, parent-pom-only dirs)."""
    excluded = excluded or set()
    by_ga = {}
    by_gradle = {}
    for u in units.values():
        if u.kind == "maven":
            by_ga[(u.group, u.name)] = u
            by_ga.setdefault(("", u.name), u)
        elif u.kind == "gradle":
            by_gradle[u.name] = u
            by_gradle[u.path.name] = u
    chosen: dict[Path, str] = {}
    parents: set[Path] = set()
    queue = [(u, "deployed image") for u in start]
    while queue:
        u, why = queue.pop(0)
        if u.path in chosen or u.path in excluded:
            continue
        chosen[u.path] = why
        if u.kind == "maven":
            if u.packaging == "pom":
                for m in u.modules:
                    if m in units:
                        queue.append((units[m], f"module of {u.name}"))
            for g, a in u.deps:
                dep = by_ga.get((g, a)) or by_ga.get(("", a))
                if dep:
                    if dep.packaging == "pom" and not dep.modules:
                        parents.add(dep.path)   # BOM: pom only
                    else:
                        queue.append((dep, f"dependency of {u.name}"))
            p = u.parent
            while p:
                pu = by_ga.get(p) or by_ga.get(("", p[1]))
                if not pu or pu.path in parents:
                    break
                parents.add(pu.path)
                for g, a in pu.deps:            # inherited dependencies and imported BOMs of the parent
                    dep = by_ga.get((g, a)) or by_ga.get(("", a))
                    if dep:
                        if dep.packaging == "pom" and not dep.modules:
                            parents.add(dep.path)
                        else:
                            queue.append((dep, f"dependency of {pu.name}"))
                p = pu.parent
        elif u.kind == "gradle":
            if u.groot is not None:      # settings, root build, wrapper, version catalog, buildSrc
                parents.add(u.groot)
            for _, gp in u.deps:
                dep = by_gradle.get(gp.split(":")[-1])
                if dep:
                    queue.append((dep, f"dependency of {u.name}"))
    parents -= set(chosen)
    return chosen, parents


GRADLE_ROOT_FILES = ["settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts", "gradle.properties", "gradlew",
                     "gradlew.bat", "gradle/wrapper/gradle-wrapper.properties", "gradle/wrapper/gradle-wrapper.jar", "gradle/libs.versions.toml"]


def gradle_root_files(root: Path, repo: Path, skip: set[Path]) -> list[Path]:
    """Files a Gradle build needs from its root: settings, root build, wrapper, version catalog, buildSrc."""
    if not ((root / "settings.gradle").is_file() or (root / "settings.gradle.kts").is_file()):
        return []
    out = [root / f for f in GRADLE_ROOT_FILES
           if (root / f).is_file() and not skipped_ancestor((root / f).resolve().relative_to(repo.resolve()).parts[:-1])]
    bs = root / "buildSrc"
    if bs.is_dir() and not skip_abs(bs):
        for f in sorted(walk_files(bs, skip)):
            parts = f.relative_to(root).parts
            if not testlike_path(parts[:-1]) and not TEST_FILE.match(f.name):
                out.append(f)
    return out


def prod_files(unit: Unit, units: dict[Path, Unit], stats: dict, strict: bool = False) -> list[Path]:
    """Production files of one unit; child units are not entered."""
    files = []
    d = unit.path
    child_units = {p for p in units if p != d and inside(p, d)}

    def is_build_or_docker(name):
        return name.lower().startswith("dockerfile") or name.endswith(".dockerfile") or \
            any(fnmatch.fnmatch(name, b) for b in BUILD_FILES)

    # like the browser: a skipped src/ or src/main/ is not there
    standard = (d / "src" / "main").is_dir() and not skip_abs(d / "src") and not skip_abs(d / "src" / "main")
    # Maven/Gradle: only what the build packages - src/main plus source/resource folders declared in pom.xml / build.gradle
    roots = ["src/main"] + list(unit.src_dirs)
    if unit.kind in ("maven", "gradle") and (standard or len(roots) > 1):
        for f in sorted(d.iterdir()):
            if f.is_file() and (is_build_or_docker(f.name) or f.name in ("lombok.config",)):
                files.append(f)
        src = d / "src"
        if src.is_dir() and not skip_abs(src):
            for sub in sorted(src.iterdir()):
                if sub.is_dir() and not skip_abs(sub) and TEST_SRC_DIR.match(sub.name):
                    stats["test_dirs"].append(sub)
        seen = set()
        for r in roots:
            rd = d / r
            chain = [d / "/".join(r.split("/")[:k + 1]) for k in range(len(r.split("/")))]
            if not rd.is_dir() or any(skip_abs(c) or c.resolve() in child_units for c in chain):
                continue
            for dirpath, dirnames, filenames in os.walk(rd):
                dp = Path(dirpath)
                keep = []
                for x in dirnames:
                    if x in NOISE_DIRS or skip_abs(dp / x) or (dp / x).resolve() in child_units:
                        continue
                    keep.append(x)
                dirnames[:] = keep
                for fn in filenames:
                    if TEST_FILE.match(fn):
                        stats["test_files"] += 1
                        continue
                    if (dp / fn) not in seen:
                        seen.add(dp / fn)
                        files.append(dp / fn)
        return files
    if strict and unit.kind in ("maven", "gradle"):   # Maven/Gradle filter: no packaged sources -> build file and Dockerfile only
        return [f for f in sorted(d.iterdir()) if f.is_file() and (is_build_or_docker(f.name) or f.name in ("lombok.config",))]
    # generic
    for dirpath, dirnames, filenames in os.walk(d):
        dp = Path(dirpath)
        keep = []
        for x in dirnames:
            if x in NOISE_DIRS or x.startswith(".") or skip_abs(dp / x) or (dp / x).resolve() in child_units:
                continue
            if TEST_DIR.match(x):
                stats["test_dirs"].append(dp / x)
                continue
            keep.append(x)
        dirnames[:] = keep
        for fn in filenames:
            # JVM *Test.java names only count as tests outside a src/main layout
            if TEST_FILE.match(fn) or (unit.kind == "generic" and JVM_TEST_FILE.match(fn)):
                stats["test_files"] += 1
                continue
            files.append(dp / fn)
    return files


def is_chart_test(path: Path) -> bool:
    if ("tests" in path.parts or "test" in path.parts) and "templates" in path.parts:
        return True
    if path.suffix in (".yaml", ".yml", ".tpl"):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        return bool(re.search(r"helm\.sh/hook[\"']?\s*:\s*[\"']?[^\n]*\btest\b", text))
    return False


def run_prod_code(repo: Path, out: Path, charts: list[Path], rel, args, skip: set[Path], extra: dict | None = None,
                  sel: "HelmSelection | None" = None, image_map: dict | None = None, mg: bool = False) -> dict:
    use_manifests = args.manifests or not charts
    images = collect_images(charts, repo, rel, use_manifests, skip)
    for ref, locs in (extra or {}).items():
        images.setdefault(ref, set()).update(locs)
    ci_images, ci_hints = CiScan(repo, skip).scan()          # helm --set image..., docker/kaniko/jib builds
    for ref, locs in ci_images.items():
        images.setdefault(ref, set()).update(locs)
    known_bases = {image_basename(r) for r in images}         # template-resolved names only if not found otherwise
    for ref in sorted(TPL_CANDIDATES):
        if image_basename(ref) not in known_bases:
            images.setdefault(ref, set()).update(TPL_CANDIDATES[ref])
    units = index_units(repo, skip)
    skaf = skaffold_map(repo, skip)
    if PIPELINE_LINES:
        mark_main_classes(units, repo, skip)

    matched, external, start = [], [], []
    seen_pairs = {}
    image_map = image_map or {}
    pipe_extra, pipe_forced = pipeline_plan(images, units, skaf, ci_hints, repo)
    for ref, locs_ in pipe_extra.items():
        images.setdefault(ref, set()).update(locs_)
    for ref in sorted(images):
        base = image_basename(ref)
        if not base:
            continue
        unit, how = match_image(base, units, skaf, ci_hints, repo)
        if base in pipe_forced:
            unit, how = pipe_forced[base]
        elif ref in pipe_extra and unit:
            how = "pipeline · " + how
        if unit:
            units.setdefault(unit.path, unit)
        if base in image_map:                       # manual mapping from the browser ("Module (code to load)")
            target = image_map[base]
            if target == "-":
                unit, how = None, None
            else:
                by_rel = {("" if rel(u.path) == "." else rel(u.path)): u for u in units.values()}
                if target in by_rel:
                    unit, how = by_rel[target], "manual"
        if unit:
            if (base, unit.path) in seen_pairs:
                seen_pairs[(base, unit.path)]["variants"].append(ref)
                continue
            entry = {"image": ref, "unit": rel(unit.path), "kind": unit.kind, "match": how,
                            "found_at": sorted(images[ref])[:3],
                            "testlike": bool(TESTLIKE_NAME.search(base)), "variants": []}
            seen_pairs[(base, unit.path)] = entry
            matched.append(entry)
            if unit not in start:
                start.append(unit)
        else:
            external.append({"image": ref, "found_at": sorted(images[ref])[:3]})

    if sel is not None:
        relp = lambda u: "" if rel(u.path) == "." else rel(u.path)
        excluded = {p for p, u in units.items() if not sel.on("m:" + relp(u))}
        active_start = []
        for m in matched:
            u = next(x for x in units.values() if rel(x.path) == m["unit"]) if m["unit"] else None
            if u is None:
                continue
            key = f"img:{image_basename(m['image'])}|{relp(u)}"
            locs = set()
            for r_ in [m["image"]] + m["variants"]:
                locs |= images.get(r_, set())
            m["active"] = sel.on(key) and any(sel.source_active(l) for l in locs)
            if m["active"] and u.path not in excluded and u not in active_start and (not mg or u.kind in MG_KINDS):
                active_start.append(u)
        start = active_start
        chosen, parents = unit_closure(start, units, excluded)
        parents -= excluded
    else:
        if mg:
            start = [u for u in start if u.kind in MG_KINDS]
        chosen, parents = unit_closure(start, units)
    if mg:                                   # Maven/Gradle filter: other module kinds are not taken over
        chosen = {p: w for p, w in chosen.items() if units[p].kind in MG_KINDS}
    stats = {"test_dirs": [], "test_files": 0}
    to_copy: dict[Path, str] = {}
    for path, why in chosen.items():
        for f in prod_files(units[path], units, stats, mg):
            to_copy.setdefault(f, f"{rel(path)} ({why})")
    for p in parents:
        for bf in ("pom.xml",):
            if (p / bf).is_file():
                to_copy.setdefault(p / bf, f"{rel(p)} (parent/BOM pom)")
    for p in sorted(set(parents) | set(chosen), key=lambda x: "" if rel(x) == "." else rel(x)):   # a chosen Gradle root too
        for f in gradle_root_files(p, repo, skip):
            to_copy.setdefault(f, f"{rel(p)} (Gradle root build)")
    # reasons in the browser's wording (used by --baseline)
    PROD_REASONS.clear()
    rp = lambda x: "(root)" if rel(x) == "." else rel(x)
    for path, why in chosen.items():
        w = "deployed" if why == "deployed image" else ("sub" + why if why.startswith("module of ") else why)
        for f in prod_files(units[path], units, {"test_dirs": [], "test_files": 0}, mg):
            PROD_REASONS.setdefault(rel(f), f"{rp(path)} – {w}")
    for p in parents:
        if (p / "pom.xml").is_file():
            PROD_REASONS.setdefault(rel(p / "pom.xml"), f"{rp(p)} – parent/BOM POM")
    for p in sorted(set(parents) | set(chosen), key=lambda x: "" if rel(x) == "." else rel(x)):   # a chosen Gradle root too
        for f in gradle_root_files(p, repo, skip):
            PROD_REASONS.setdefault(rel(f), f"{rp(p)} – Gradle root build")

    n = 0
    for f in sorted(to_copy, key=rel):
        rf = f.resolve()
        if not rf.is_file() or not inside(rf, repo):
            continue
        dest = (out / rel(f)).resolve()
        if not inside(dest, out):
            continue
        if not args.dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(rf, dest)
        n += 1

    print(f"\n=== Production code ({'dry run' if args.dry_run else 'copied'}) ===")
    print(f"Images: {len(images)} references  ->  {len(matched)} built from this repository, {len(external)} external")
    for m in matched:
        flag = "  [test-like name, check]" if m["testlike"] else ""
        more = f" (+{len(m['variants'])} tag/digest variants)" if m["variants"] else ""
        print(f"  = {image_basename(m['image'])} -> {m['unit']} [{m['kind']}, {m['match']}]{more}{flag}")
    for e in external:
        print(f"  ~ {e['image']}  (no source in repository)")
    print(f"Modules: {len(chosen)} ({len(start)} deployed + {len(chosen) - len(start)} internal dependencies), "
          f"{len(parents)} parent/BOM poms")
    print(f"Files: {n}  |  excluded test dirs: {len(stats['test_dirs'])}, test files: {stats['test_files']}")
    if not matched:
        print("Hint: no deployed image could be mapped to a module; use --report to see the image list.")
    return {
        "images_built_here": matched,
        "images_external": external,
        "modules": {rel(p): w for p, w in sorted(chosen.items(), key=lambda x: rel(x[0]))},
        "parent_poms": sorted(rel(p) for p in parents),
        "files": n,
        "excluded_test_dirs": sorted(rel(p) for p in stats["test_dirs"]),
        "excluded_test_files": stats["test_files"],
        "_files": sorted(rel(f) for f in to_copy if f.resolve().is_file() and inside(f.resolve(), repo)),
        "_ctx": {"units": sorted("" if rel(u) == "." else rel(u) for u in units if inside(u, repo)),
                 "chosen": sorted("" if rel(u) == "." else rel(u) for u in chosen),
                 "chart_tests": sorted(rel(f) for c in charts if (c / "templates").is_dir()
                                       for f in (c / "templates").rglob("*") if f.is_file() and is_chart_test(f)),
                 "mg_units": sorted("" if rel(u) == "." else rel(u) for u, x in units.items() if inside(u, repo) and x.kind in MG_KINDS) if mg else None,
                 "only_mg": False},
    }


MG_KINDS = ("maven", "gradle")


def mg_prod_code(repo: Path, out: Path, rel, args, skip: set[Path], sel: "HelmSelection | None" = None) -> dict:
    """Maven/Gradle filter without Helm: production code of every Maven/Gradle module that is not a test module."""
    units = index_units(repo, skip)
    relp = lambda u: "" if rel(u.path) == "." else rel(u.path)
    excluded = {p for p, u in units.items() if sel is not None and not sel.on("m:" + relp(u))}
    start = sorted([u for u in units.values() if u.kind in MG_KINDS and _app_ok(u, repo) and u.path not in excluded], key=relp)
    chosen, parents = unit_closure(start, units, excluded)
    parents -= excluded
    chosen = {p: w for p, w in chosen.items() if units[p].kind in MG_KINDS}
    stats = {"test_dirs": [], "test_files": 0}
    to_copy: dict[Path, str] = {}
    PROD_REASONS.clear()
    rp = lambda x: "(root)" if rel(x) == "." else rel(x)
    for path, why in chosen.items():
        w = "Maven/Gradle module" if why == "deployed image" else ("sub" + why if why.startswith("module of ") else why)
        for f in prod_files(units[path], units, stats, True):
            to_copy.setdefault(f, w)
            PROD_REASONS.setdefault(rel(f), f"{rp(path)} – {w}")
    for p in parents:
        if (p / "pom.xml").is_file():
            to_copy.setdefault(p / "pom.xml", "parent/BOM pom")
            PROD_REASONS.setdefault(rel(p / "pom.xml"), f"{rp(p)} – parent/BOM POM")
    for p in sorted(set(parents) | set(chosen), key=lambda x: "" if rel(x) == "." else rel(x)):   # a chosen Gradle root too
        for f in gradle_root_files(p, repo, skip):
            to_copy.setdefault(f, "Gradle root build")
            PROD_REASONS.setdefault(rel(f), f"{rp(p)} – Gradle root build")
    n = 0
    for f in sorted(to_copy, key=rel):
        rf = f.resolve()
        if not rf.is_file() or not inside(rf, repo):
            continue
        dest = (out / rel(f)).resolve()
        if not inside(dest, out):
            continue
        if not args.dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(rf, dest)
        n += 1
    print(f"\n=== Maven/Gradle production code ({'dry run' if args.dry_run else 'copied'}) ===")
    print(f"Modules: {len(chosen)} ({len(start)} Maven/Gradle modules + {len(chosen) - len([u for u in start if u.path in chosen])} "
          f"internal dependencies), {len(parents)} parent/BOM poms")
    for p, w in sorted(chosen.items(), key=lambda x: rel(x[0])):
        print(f"  = {rp(p)} [{units[p].kind}] {w}")
    print(f"Files: {n}  |  excluded test dirs: {len(stats['test_dirs'])}, test files: {stats['test_files']}")
    if not chosen:
        print("Hint: no Maven/Gradle module found (pom.xml / build.gradle with src/main).")
    return {
        "images_built_here": [], "images_external": [],
        "modules": {rel(p): w for p, w in sorted(chosen.items(), key=lambda x: rel(x[0]))},
        "parent_poms": sorted(rel(p) for p in parents),
        "files": n,
        "excluded_test_dirs": sorted(rel(p) for p in stats["test_dirs"]),
        "excluded_test_files": stats["test_files"],
        "_files": sorted(rel(f) for f in to_copy if f.resolve().is_file() and inside(f.resolve(), repo)),
        "_ctx": {"units": sorted("" if rel(u) == "." else rel(u) for u in units if inside(u, repo)),
                 "chosen": sorted("" if rel(u) == "." else rel(u) for u in chosen),
                 "chart_tests": [],
                 "mg_units": sorted("" if rel(u) == "." else rel(u) for u, x in units.items() if inside(u, repo) and x.kind in MG_KINDS),
                 "only_mg": True},
    }


# --------------------------------------------------------------------------- #
# --drop-test: remove *test* files / folders from the OUTPUT folder only
# --------------------------------------------------------------------------- #
TEST_TOKEN_WORDS = {"test", "tests", "testing", "testcase", "testcases", "testdata", "testsuite", "testsuites",
                    "testutil", "testutils", "testfixture", "testfixtures", "testhelper", "testhelpers",
                    "testsupport", "unittest", "unittests", "pytest", "itest", "itests"}
PROD_TOKEN_WORDS = {"prod", "production"}


def name_tokens(name: str) -> list[str]:
    """Split a file/folder name into lower-case words: camelCase, snake_case, kebab-case, dots."""
    return [t.lower() for t in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+", name)]


def name_is_test(name: str, match: str, term: str = "test") -> bool:
    if match == "substring":
        return term.lower() in name.lower()
    words = TEST_TOKEN_WORDS if term.lower() == "test" else {term.lower()}
    return any(t in words for t in name_tokens(name))


def name_is_prod(name: str) -> bool:
    return any(t in PROD_TOKEN_WORDS for t in name_tokens(name))


# ---- rule engine (identical in only-prod-files.html) ------------------------
RULE_MATCH_DE = {"word": "Word", "substring": "Substring", "glob": "Glob", "regex": "Regex"}
RULE_SCOPE_DE = {"files": "Files", "dirs": "Folders", "both": "Files + folders", "path": "Path (file)"}
RULE_ACTION_DE = {"delete": "delete", "flatten": "dissolve folder", "keep": "keep"}
RULE_AREA_DE = {"all": "everywhere", "charts": "only in Helm charts", "outside": "outside Helm charts"}
HELM_RULE = "Helm filter: not deployed"
HELM_LABEL = {"rule": HELM_RULE, "prefix": "Helm: ", "exception": "exception to the Helm filter", "none": "not part of any deployed module"}
MG_LABEL = {"rule": "Maven/Gradle filter: not production code", "prefix": "Maven/Gradle: ",
            "exception": "exception to the Maven/Gradle filter", "none": "not part of any Maven/Gradle module"}
SPECIAL_WORDS = {"test": TEST_TOKEN_WORDS, "prod": PROD_TOKEN_WORDS}


def rule_label(i: int, r: dict) -> str:
    area = r.get("area") or "all"
    return (f'#{i + 1} "{r.get("term", "")}" · {RULE_MATCH_DE.get(r.get("match"), r.get("match"))} · '
            f'{RULE_SCOPE_DE.get(r.get("scope"), r.get("scope"))} · {RULE_ACTION_DE.get(r.get("action"), r.get("action"))}'
            + ("" if area == "all" else f' · {RULE_AREA_DE.get(area, area)}'))


def glob_regex(pat: str):
    out, i = [], 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:.*/)?"); i += 3
        elif pat.startswith("**", i):
            out.append(".*"); i += 2
        elif pat[i] == "*":
            out.append("[^/]*"); i += 1
        elif pat[i] == "?":
            out.append("[^/]"); i += 1
        else:
            out.append(re.escape(pat[i])); i += 1
    return re.compile("^" + "".join(out) + "$", re.I)


def compile_rule(r: dict):
    """Return a match function or raise ValueError."""
    term = str(r.get("term", "")).strip()
    if not term:
        raise ValueError("empty search term")
    m = r.get("match", "word")
    if m == "word":
        tt = name_tokens(term)
        if not tt:
            raise ValueError("term contains no word")
        if len(tt) == 1:
            words = SPECIAL_WORDS.get(tt[0], {tt[0], tt[0] + "s"})
            return lambda s: any(t in words for t in name_tokens(s))
        n = len(tt)
        return lambda s: (lambda toks: any(toks[k:k + n] == tt for k in range(len(toks) - n + 1)))(name_tokens(s))
    if m == "substring":
        low = term.lower()
        return lambda s: low in s.lower()
    if m == "glob":
        rx = glob_regex(term)
        return lambda s: bool(rx.match(s))
    if m == "regex":
        try:
            rx = re.compile(term, re.I)
        except re.error as e:
            raise ValueError(f"Regex: {e}")
        return lambda s: bool(rx.search(s))
    raise ValueError(f"unknown match type {m}")


def rules_plan(files: list[str], dirs: list[str], rules: list[dict], overrides: dict | None = None,
               prod_map: set | None = None, note_fn=None, label: dict | None = None) -> dict:
    """Decide for every file: keep | delete | move | rule-keep. Paths are relative, '/'-separated.
    overrides: manual decisions with top priority - {"a/b.txt": "keep"|"delete", "a/dir/": "keep"}."""
    overrides = overrides or {}
    label = label or HELM_LABEL
    compiled, errors = [], []
    for i, r in enumerate(rules):
        if not r.get("enabled", True):
            continue
        try:
            compiled.append({"i": i, "fn": compile_rule(r), "scope": r.get("scope", "files"),
                             "action": r.get("action", "delete"), "label": rule_label(i, r), "area": r.get("area") or "all"})
        except ValueError as e:
            errors.append({"rule": rule_label(i, r), "error": str(e)})
    dir_rules = [c for c in compiled if c["scope"] in ("dirs", "both")]
    file_rules = [c for c in compiled if c["scope"] in ("files", "both", "path") and c["action"] in ("delete", "keep")]

    def base(p): return p.rsplit("/", 1)[-1]
    def parent(p): return p.rsplit("/", 1)[0] if "/" in p else ""
    def join(a, b): return f"{a}/{b}" if a else b

    chart_dirs = sorted({parent(f) for f in files if base(f) == "Chart.yaml"})

    def in_chart(p):
        return any(d == "" or p.startswith(d + "/") for d in chart_dirs)

    def area_ok(c, p):
        return c["area"] == "all" or (c["area"] == "charts") == in_chart(p)

    def dir_decision(name, path):
        dele = None
        for c in dir_rules:
            if area_ok(c, path) and c["fn"](name):
                if c["action"] == "keep":
                    return ("protect", c)
                if dele is None:
                    dele = (c["action"], c)
        return dele

    memo: dict[str, dict | None] = {}

    def anc(d):
        if not d:
            return None
        if d in memo:
            return memo[d]
        info = anc(parent(d))
        if info is None:
            dd = dir_decision(base(d), d)
            info = {"kind": dd[0], "dir": d, "rule": dd[1]["label"]} if dd else None
        memo[d] = info
        return info

    def file_match(name, path):
        keep = dele = None
        for c in file_rules:
            if area_ok(c, path) and c["fn"](path if c["scope"] == "path" else name):
                if c["action"] == "keep" and keep is None:
                    keep = c["label"]
                elif c["action"] == "delete" and dele is None:
                    dele = c["label"]
        return keep, dele

    all_dirs = set(dirs)
    for f in files:
        d = parent(f)
        while d:
            all_dirs.add(d); d = parent(d)
    deleted = {}
    for d in sorted(all_dirs):
        info = anc(d)
        if info and info["kind"] in ("delete", "flatten"):
            deleted[info["dir"]] = info
    def manual_of(f):
        if overrides.get(f) in ("keep", "delete"):
            return overrides[f]
        d = parent(f)
        while d:
            if overrides.get(d + "/") == "keep":
                return "keep"
            d = parent(d)
        return None

    taken = {f for f in files if manual_of(f) == "keep" or not ((anc(parent(f)) or {}).get("kind") in ("delete", "flatten"))}
    partial = set()

    def free(p):
        if p not in taken:
            taken.add(p); return p
        b, d = base(p), parent(p)
        dot = b.rfind(".")
        stem, ext = (b[:dot], b[dot:]) if dot > 0 else (b, "")
        k = 1
        while True:
            c = join(d, f"{stem}~{k}{ext}")
            if c not in taken:
                taken.add(c); return c
            k += 1

    entries, counts = [], {d: 0 for d in deleted}
    for f in sorted(files):
        name, info = base(f), anc(parent(f))
        keep, dele = file_match(name, f)
        kind = info["kind"] if info else None
        man = manual_of(f)
        if man == "delete":
            entries.append({"path": f, "action": "delete", "rule": "manual", "manual": True, "note": ""})
            if kind in ("delete", "flatten"):
                counts[info["dir"]] += 1
            continue
        if man == "keep":
            entries.append({"path": f, "action": "keep", "rule": "manual", "manual": True,
                            "note": "" if overrides.get(f) else "folder kept manually"})
            if kind in ("delete", "flatten"):
                partial.add(info["dir"])
            continue
        if prod_map is not None and f not in prod_map and kind != "protect":
            if not keep:
                entries.append({"path": f, "action": "delete", "rule": label["rule"], "helm": True,
                                "note": note_fn(f) if note_fn else label["none"]})
                if kind in ("delete", "flatten"):
                    counts[info["dir"]] += 1
                continue
            if not kind:
                entries.append({"path": f, "action": "rule-keep", "rule": keep, "note": label["exception"]})
                continue
        if kind == "protect":
            entries.append({"path": f, "action": "keep", "rule": info["rule"], "note": f"folder {info['dir']}/ protected"})
        elif kind == "delete":
            if keep:
                entries.append({"path": f, "action": "rule-keep", "to": free(join(parent(info["dir"]), name)),
                                "rule": keep, "note": f"rescued from deleted folder {info['dir']}/"})
            else:
                entries.append({"path": f, "action": "delete", "rule": info["rule"], "note": f"in folder {info['dir']}/"})
                counts[info["dir"]] += 1
        elif kind == "flatten":
            to = free(join(parent(info["dir"]), name))
            if keep:
                entries.append({"path": f, "action": "rule-keep", "to": to, "rule": keep, "note": f"from {info['dir']}/"})
            elif dele:
                entries.append({"path": f, "action": "delete", "rule": dele, "note": f"after dissolving {info['dir']}/"})
                counts[info["dir"]] += 1
            else:
                entries.append({"path": f, "action": "move", "to": to, "rule": info["rule"], "note": f"from {info['dir']}/"})
        elif keep and dele:
            entries.append({"path": f, "action": "rule-keep", "rule": keep, "note": f"exception to {dele}"})
        elif dele:
            entries.append({"path": f, "action": "delete", "rule": dele, "note": ""})
        else:
            entries.append({"path": f, "action": "keep", "rule": None, "note": ""})
    deleted_dirs = [{"dir": d, "files": counts[d], "rule": deleted[d]["rule"], "kind": deleted[d]["kind"]}
                    for d in sorted(deleted) if d not in partial]
    remaining = [{"from": e["path"], "to": e.get("to") or e["path"]} for e in entries if e["action"] != "delete"]
    src_main = [e["path"] for e in entries if e["action"] == "delete" and not e.get("manual") and not e.get("helm")
                and "/src/main/" in "/" + e["path"]]
    return {"entries": entries, "deleted_dirs": deleted_dirs, "remaining": remaining, "src_main": src_main, "errors": errors,
            "partial_dirs": sorted(partial)}


def legacy_rules(modes: set[str], match: str, keep_prod: bool) -> list[dict]:
    """Translate --drop-test / --test-match / --keep-prod into rules."""
    m = "word" if match == "token" else "substring"
    rules = []
    if "dirs" in modes:
        rules.append({"enabled": True, "term": "test", "match": m, "scope": "dirs", "action": "delete"})
    if "dirs-keep-files" in modes:
        rules.append({"enabled": True, "term": "test", "match": m, "scope": "dirs", "action": "flatten"})
    if "files" in modes:
        rules.append({"enabled": True, "term": "test", "match": m, "scope": "files", "action": "delete"})
    if keep_prod:
        rules.append({"enabled": True, "term": "prod", "match": "word", "scope": "files", "action": "keep"})
    return rules


def load_overrides(path: str) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    ov = data.get("overrides", {}) if isinstance(data, dict) else {}
    return {k: v for k, v in ov.items() if v in ("keep", "delete")}


def load_rules(path: str) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    rules = data.get("rules", data) if isinstance(data, dict) else data
    if not isinstance(rules, list):
        raise SystemExit(f"error: {path} contains no rule list")
    for r in rules:
        if r.get("scope") not in RULE_SCOPE_DE or r.get("action") not in RULE_ACTION_DE or r.get("match") not in RULE_MATCH_DE \
                or (r.get("area") or "all") not in RULE_AREA_DE:
            raise SystemExit(f"error: invalid rule in {path}: {r}")
    return rules


def apply_rules(out: Path, rules: list[dict], dry_run: bool, overrides: dict | None = None) -> dict:
    """Apply rules (and manual overrides) inside `out` only."""
    out = out.resolve()
    files, dirs = [], []
    if out.is_dir():
        for dirpath, dirnames, filenames in os.walk(out):
            dp = Path(dirpath)
            dirnames[:] = [d for d in dirnames if not (dp / d).is_symlink()]
            for d in dirnames:
                dirs.append((dp / d).relative_to(out).as_posix())
            for fn in filenames:
                files.append((dp / fn).relative_to(out).as_posix())
    pl = rules_plan(files, dirs, rules, overrides)
    if not dry_run:
        for e in pl["entries"]:
            if e.get("to") and e["to"] != e["path"]:
                dst = out / e["to"]
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(out / e["path"]), str(dst))
        for d in pl["deleted_dirs"]:
            if (out / d["dir"]).is_dir():
                shutil.rmtree(out / d["dir"])
        for e in pl["entries"]:
            if e["action"] == "delete" and (out / e["path"]).exists():
                (out / e["path"]).unlink()
        touched = set(pl["partial_dirs"])     # remove folders left empty by deletions / moves
        for e in pl["entries"]:
            if e["action"] == "delete" or (e.get("to") and e["to"] != e["path"]):
                if "/" in e["path"]:
                    touched.add(e["path"].rsplit("/", 1)[0])
        for d in sorted(touched, key=lambda x: -x.count("/")):
            for dirpath, _, _ in sorted(os.walk(out / d), key=lambda x: -len(x[0])):
                try:
                    os.rmdir(dirpath)
                except OSError:
                    pass
            cur = d
            while "/" in cur:
                cur = cur.rsplit("/", 1)[0]
                try:
                    os.rmdir(out / cur)
                except OSError:
                    break
    in_deleted = lambda p: any(p.startswith(d["dir"] + "/") for d in pl["deleted_dirs"])
    return {
        "rules": [rule_label(i, r) + ("" if r.get("enabled", True) else " (aus)") for i, r in enumerate(rules)],
        "rule_errors": pl["errors"], "dry_run": dry_run,
        "deleted_dirs": pl["deleted_dirs"],
        "deleted_files": [e["path"] for e in pl["entries"] if e["action"] == "delete" and not in_deleted(e["path"])],
        "moved_files": [{"from": e["path"], "to": e["to"], "rule": e["rule"]} for e in pl["entries"]
                        if e.get("to") and e["to"] != e["path"]],
        "kept_by_rule": [{"path": e["path"], "rule": e["rule"]} for e in pl["entries"] if e["action"] == "rule-keep"],
        "in_src_main": pl["src_main"],
        "manual": {k: v for k, v in (overrides or {}).items()},
        "log": pl["entries"],
    }


def drop_test_names(out: Path, modes: set[str], match: str, keep_prod: bool, dry_run: bool) -> dict:
    """Backward-compatible wrapper around the rule engine."""
    return apply_rules(out, legacy_rules(modes, match, keep_prod), dry_run)


def print_drop(res: dict) -> None:
    verb = "would be" if res["dry_run"] else "were"
    print("\n=== Rules applied to output ===")
    for r in res["rules"]:
        print(f"  {r}")
    for e in res.get("rule_errors", []):
        print(f"  ! {e['rule']}: {e['error']}")
    n_del = sum(1 for e in res["log"] if e["action"] == "delete")
    print(f"Folders: {len(res['deleted_dirs'])} {verb} removed  |  files deleted: {n_del}"
          f"  |  moved: {len(res['moved_files'])}  |  kept by rule: {len(res['kept_by_rule'])}")
    for d in res["deleted_dirs"][:15]:
        print(f"  - {d['dir']}/  ({d['files']} files, {d['rule']})")
    for f in res["deleted_files"][:25]:
        print(f"  - {f}")
    more = len(res["deleted_dirs"]) - 15 + len(res["deleted_files"]) - 25
    if more > 0:
        print(f"  ... {more} more (see report)")
    if res.get("manual"):
        print(f"  manual decisions: {len(res['manual'])} (from rule file)")
    if res.get("in_src_main"):
        print(f"  WARNING: {len(res['in_src_main'])} deleted files are under src/main and are probably "
              f"production code (e.g. {res['in_src_main'][0]}). The build may break.")


# --------------------------------------------------------------------------- #
# HTML report (written by default)
# --------------------------------------------------------------------------- #
import html as _html
from datetime import datetime, timezone

SENSITIVE_PATH = re.compile(r"(?i)\.(keytab|jks|p12|pfx|pem|key|crt|cer|kdb|keystore|truststore)$|krb5\.conf$|"
                            r"(secret|password|passwd|credential|token|private)")


def _de_match(how: str) -> str:
    how = str(how)
    m = re.match(r"pipeline · (.*)$", how)
    if m:
        return "pipeline · " + ("name contains" if m.group(1) == "name contains" else _de_match(m.group(1)))
    return {"name": "Name", "name (suffix)": "Name (without suffix)", "skaffold": "Skaffold", "ci": "CI"}.get(how, how)


def _de(text: str) -> str:
    """Analysis texts are shown as they are (English)."""
    return str(text)


def _e(v) -> str:
    return _html.escape(str(v), quote=True)


def _table(headers, rows, cls="", searchable=False, empty="No entries.") -> str:
    if not rows:
        return f'<p class="muted">{_e(empty)}</p>'
    tid = f"t{abs(hash(tuple(headers))) % 10**8}{len(rows)}"
    search = (f'<input class="filter" type="search" placeholder="Filter …" '
              f'oninput="filterTable(this, \'{tid}\')">') if searchable else ""
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'{search}<div class="tw"><table id="{tid}" class="{cls}"><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _badge(text, kind="neutral") -> str:
    return f'<span class="badge {kind}">{_e(text)}</span>'


def _code(v) -> str:
    return f"<code>{_e(v)}</code>"


def _locs(locs, n=3) -> str:
    locs = list(locs)
    more = f' <span class="muted">+{len(locs) - n}</span>' if len(locs) > n else ""
    return "<br>".join(_code(x) for x in locs[:n]) + more


def render_html(r: dict) -> str:
    prod = r.get("prod_code") or {}
    fs = r.get("filesystem_paths", {})
    urls = r.get("url_paths", {})
    copied = r.get("copied", [])
    referenced = [c for c in copied if not any(x.startswith(("chart file", "packaged")) for x in c["reasons"])]
    built = prod.get("images_built_here", [])
    ext = prod.get("images_external", [])

    # findings that need attention
    notes = []
    for m in r.get("missing", []):
        notes.append(("warn", "Referenced file missing in the repository",
                      f"{_code(m['reference'])} via {_code(_de(m['via']))} in {_code(m['at'])}"
                      + (f"<br><span class='muted'>{_e(_de(m['note']))}</span>" if m.get("note") else "")))
    for d in r.get("dynamic", []):
        notes.append(("warn", "Dynamic .Files reference, check manually", f"{_code(d['at'])}: {_code(d['call'])}"
                      + (f"<br><span class='muted'>{_e(_de(d['note']))}</span>" if d.get("note") else "")))
    for m in built:
        if str(m.get("match", "")).startswith("fuzzy"):
            notes.append(("warn", "Fuzzy image mapping, please confirm",
                          f"{_code(m['image'])} → {_code(m['unit'])} ({_e(_de_match(m['match']))})"))
        if m.get("testlike"):
            notes.append(("info", "Deployed image with a test-like name",
                          f"{_code(m['image'])} → {_code(m['unit'])}"))
    for p, locs in fs.items():
        if SENSITIVE_PATH.search(p):
            notes.append(("crit", "Sensitive path in the container (key/certificate/Kerberos)",
                          f"{_code(p)} in {_code(locs[0])}"))
    for x in (r.get("test_names_removed") or {}).get("in_src_main", []):
        notes.append(("crit", "Deleted because of 'test' in the name, but located under src/main (probably production code)", _code(x)))
    for g in r.get("generators", []):
        notes.append(("info", "Chart is generated during the build", f"{_e(g['type'])}: {_code(g['file'])}"))
    order = {"crit": 0, "warn": 1, "info": 2}
    notes.sort(key=lambda n: order[n[0]])
    label = {"crit": "High", "warn": "Review", "info": "Info"}
    notes_html = _table(["Level", "Note", "Details"],
                        [[_badge(label[k], k), _e(t), d] for k, t, d in notes],
                        empty="No findings.")

    tiles = [
        ("Charts", len(r.get("charts", []))),
        ("Chart/reference files", len(copied)),
        ("Filesystem paths", len(fs)),
        ("URL paths", len(urls)),
    ]
    if prod:
        tiles += [
            ("Own images", len(built)),
            ("External images", len(ext)),
            ("Modules (prod code)", len(prod.get("modules", {}))),
            ("Prod files", prod.get("files", 0)),
            ("Excluded test folders", len(prod.get("excluded_test_dirs", []))),
        ]
    tiles_html = "".join(f'<div class="tile"><div class="num">{_e(v)}</div><div class="lbl">{_e(k)}</div></div>'
                         for k, v in tiles)

    sections = []

    def sec(title, body, count=None, open_=True, sid=""):
        c = f' <span class="count">{count}</span>' if count is not None else ""
        sections.append(f'<details id="{sid}" {"open" if open_ else ""}><summary><h2>{_e(title)}{c}</h2></summary>{body}</details>')

    sec("Notes", notes_html, len(notes), sid="notes")
    if prod:
        img_rows = [[_code(m["image"]), _code(m["unit"]), _badge(m["kind"]),
                     _badge(_de_match(m["match"]), "warn" if str(m["match"]).startswith("fuzzy") else "ok"),
                     _locs(m.get("found_at", []), 2)] for m in built]
        img_rows += [[_code(e["image"]), '<span class="muted">—</span>', _badge("external"), _badge("no source"),
                      _locs(e.get("found_at", []), 2)] for e in ext]
        sec("Deployed images", _table(["Image", "Module", "Type", "Mapping", "Found in"], img_rows),
            len(built) + len(ext), sid="images")
        mods = prod.get("modules", {})
        mod_rows = [[_code(k), _badge("deployed", "ok") if v == "deployed image" else _e(_de(v))] for k, v in mods.items()]
        sec("Modules in the prod code folder", _table(["Module", "Reason"], mod_rows, searchable=True),
            len(mods), open_=len(mods) <= 30, sid="module")
        if prod.get("parent_poms"):
            sec("Parent/BOM POMs (pom.xml only)", "<ul>" + "".join(f"<li>{_code(x)}</li>" for x in prod["parent_poms"]) + "</ul>",
                len(prod["parent_poms"]), open_=False)
        excl = prod.get("excluded_test_dirs", [])
        ct = r.get("chart_tests_dropped", [])
        body = _table(["Excluded test folder"], [[_code(x)] for x in excl], searchable=True)
        if ct:
            body += "<h3>Chart test files (not copied)</h3><ul>" + "".join(f"<li>{_code(x)}</li>" for x in ct) + "</ul>"
        body += f'<p class="muted">Additionally excluded single files: {_e(prod.get("excluded_test_files", 0))}</p>'
        sec("Excluded test code", body, len(excl) + len(ct), open_=False, sid="tests")

    fs_rows = [[_code(p) + (" " + _badge("sensitive", "crit") if SENSITIVE_PATH.search(p) else ""), _locs(l)]
               for p, l in fs.items()]
    sec("Filesystem paths in the container", _table(["Path", "Location"], fs_rows, searchable=True), len(fs), sid="paths")
    sec("URL / endpoint paths", _table(["Path", "Location"], [[_code(p), _locs(l)] for p, l in urls.items()]),
        len(urls), sid="urls")
    if r.get("remote_dependencies"):
        sec("External chart dependencies (not copied)",
            _table(["Chart", "Name", "Repository"], [[_code(d["chart"]), _e(d["name"]), _code(d["repository"])]
                                                     for d in r["remote_dependencies"]]),
            len(r["remote_dependencies"]))
    if referenced:
        sec("Files referenced by the chart",
            _table(["File", "Reference"], [[_code(c["file"]), "<br>".join(_e(_de(x)) for x in c["reasons"] if not x.startswith("chart file"))]
                                          for c in referenced]), len(referenced))
    hc = r.get("hidden_charts") or {}
    if any(hc.get(k) for k in ("archives", "releases", "inline_values", "skipped_dirs")):
        body = ""
        if hc.get("skipped_dirs"):
            body += f'<p>{_badge("not analysed", "crit")} Charts in skipped folders: ' + ", ".join(_code(x) for x in hc["skipped_dirs"]) + " – include them with <code>--include-generated</code> or <code>--skip-dirs</code>.</p>"
        body += "<h3>Packaged charts (.tgz / .zip)</h3>" + _table(["Archive", "Chart", "Version", "Path in archive"],
            [[_code(a["archive"]), _e(a["name"]), _e(a["version"]), _code(a["root"] or ".")] for a in hc.get("archives", [])], empty="None.")
        body += "<h3>References from deployment tools</h3>" + _table(["Tool", "File", "Release", "Chart", "Kind", "values files"],
            [[_badge(x["tool"], "info"), _code(x["file"]), _e(x["name"]), _code(x["chart"]), _badge("local", "ok") if x["local"] else _badge("external"),
              "<br>".join(_code(v) for v in x["values"]) or "—"] for x in hc.get("releases", [])], empty="None.")
        if hc.get("inline_values"):
            body += "<h3>Inline values</h3><ul>" + "".join(f"<li>{_code(w)}</li>" for w in hc["inline_values"]) + "</ul>"
        n = len(hc.get("archives", [])) + len(hc.get("releases", [])) + len(hc.get("skipped_dirs", []))
        sec("Hidden and referenced charts", body, n, sid="hidden")
    tn = r.get("test_names_removed")
    if tn:
        act_de = {"keep": ("kept", "neutral"), "delete": ("deleted", "crit"), "move": ("moved", "warn"),
                  "rule-keep": ("kept (rule)", "ok")}
        if tn.get("manual"):
            body_manual = "<p>" + _badge(f"{len(tn['manual'])} manual decisions from the rule configuration", "info") + "</p>"
        else:
            body_manual = ""
        body = "<h3>Rules</h3><ol>" + "".join(f"<li>{_e(x)}</li>" for x in tn["rules"]) + "</ol>" + body_manual
        for er in tn.get("rule_errors", []):
            body += f'<p>{_badge("invalid rule", "crit")} {_e(er["rule"])}: {_e(er["error"])}</p>'
        if tn.get("in_src_main"):
            body += (f'<p>{_badge("Warning", "crit")} {len(tn["in_src_main"])} deleted files are under '
                     f'<code>src/main</code> and are probably production code – the build may break.</p>')
        body += "<h3>Deleted / dissolved folders</h3>" + _table(
            ["Folder", "Kind", "deleted files", "Rule"],
            [[_code(d["dir"] + "/"), _e("dissolved" if d.get("kind") == "flatten" else "deleted"), _e(d["files"]), _e(d["rule"])]
             for d in tn["deleted_dirs"]], searchable=len(tn["deleted_dirs"]) > 10)
        log = tn.get("log", [])
        cnt = {k: sum(1 for e in log if e["action"] == k) for k in act_de}
        body += (f"<h3>Log – all files</h3><p>" + " ".join(_badge(f"{act_de[k][0]}: {v}", act_de[k][1]) for k, v in cnt.items()) + "</p>")
        body += _table(["Status", "File", "Target", "Rule / reason"],
                       [[_badge(*act_de[e["action"]]), _code(e["path"]), _code(e["to"]) if e.get("to") and e["to"] != e["path"] else "",
                         _e(" · ".join(x for x in [e.get("rule") or ("no rule applies" if e["action"] == "keep" else ""), e.get("note", "")] if x))]
                        for e in log], searchable=True)
        n = len(tn["deleted_dirs"]) + cnt["delete"]
        sec("Rules & log", body, n, open_=n <= 40, sid="rules")
    sec("Copied chart files", _table(["File"], [[_code(c["file"])] for c in copied], searchable=True),
        len(copied), open_=False)

    opts = r.get("options", {})
    meta = "".join(f"<tr><th>{_e(k)}</th><td>{v}</td></tr>" for k, v in [
        ("Repository", _code(r.get("repository", ""))),
        ("Output folder", _code(r.get("output", ""))),
        ("Charts", ", ".join(_code(c) for c in r.get("charts", [])) or "—"),
        ("Options", " ".join(_code(o) for o in opts) or "—"),
        ("Created", _e(r.get("generated_at", ""))),
        ("Mode", "dry run (nothing copied)" if r.get("dry_run") else "files copied"),
        ("ZIP", _code(r["zip"]) if r.get("zip") else "—"),
    ])
    title = f"Helm analysis – {Path(str(r.get('repository', ''))).name}"
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(title)}</title>
<style>
:root{{--bg:#f7f7f5;--fg:#1d1d1b;--muted:#6b6b66;--card:#fff;--line:#e3e2dc;--accent:#2f5d8a;
--ok:#2e7d4f;--okbg:#e6f3ea;--warn:#9a6200;--warnbg:#fbf0dc;--crit:#b3261e;--critbg:#fbe4e2;--info:#2f5d8a;--infobg:#e4edf6}}
@media (prefers-color-scheme:dark){{:root:not([data-theme=light]){{--bg:#161615;--fg:#ecebe6;--muted:#9c9b94;--card:#1f1f1d;--line:#33332f;
--accent:#8db4dc;--ok:#7cc79a;--okbg:#1d2e23;--warn:#e0b25e;--warnbg:#33291a;--crit:#f08a82;--critbg:#3a1f1d;--info:#8db4dc;--infobg:#1c2836}}}}
:root[data-theme=dark]{{--bg:#161615;--fg:#ecebe6;--muted:#9c9b94;--card:#1f1f1d;--line:#33332f;
--accent:#8db4dc;--ok:#7cc79a;--okbg:#1d2e23;--warn:#e0b25e;--warnbg:#33291a;--crit:#f08a82;--critbg:#3a1f1d;--info:#8db4dc;--infobg:#1c2836}}
.theme{{position:absolute;top:12px;right:14px;display:flex;border:1px solid var(--line);border-radius:7px;overflow:hidden;background:var(--card);z-index:50;font-size:12px}}
.theme button{{border:0;background:none;color:var(--muted);padding:5px 10px;cursor:pointer;font:inherit;margin:0;border-radius:0}}
.theme button[aria-pressed=true]{{background:var(--accent);color:var(--bg)}}
@media print{{.theme{{display:none}}}}
*{{box-sizing:border-box}}body{{margin:0;font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--bg);color:var(--fg)}}
main{{max-width:1200px;margin:0 auto;padding:32px 24px 64px}}
h1{{font-size:24px;margin:0 0 4px}}h2{{font-size:17px;margin:0;display:inline}}h3{{font-size:14px;margin:18px 0 6px}}
.sub{{color:var(--muted);margin:0 0 20px}}
.meta{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:4px 14px;margin-bottom:20px}}
.meta th{{text-align:left;color:var(--muted);font-weight:500;width:140px;padding:6px 8px 6px 0;vertical-align:top}}.meta td{{padding:6px 0}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin-bottom:24px}}
.tile{{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 14px}}
.num{{font-size:24px;font-weight:600;font-variant-numeric:tabular-nums}}.lbl{{color:var(--muted);font-size:12px}}
details{{background:var(--card);border:1px solid var(--line);border-radius:8px;margin-bottom:14px;padding:0 16px}}
summary{{cursor:pointer;padding:14px 0;list-style:none}}summary::-webkit-details-marker{{display:none}}
summary::before{{content:"▸";display:inline-block;width:16px;color:var(--muted);transition:transform .15s}}
details[open]>summary::before{{transform:rotate(90deg)}}details[open]>summary{{border-bottom:1px solid var(--line);margin-bottom:12px}}
details>*:last-child{{margin-bottom:16px}}
.count{{font-size:12px;font-weight:500;color:var(--muted);background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:1px 8px;margin-left:6px;vertical-align:middle}}
.tw{{overflow-x:auto}}table{{border-collapse:collapse;width:100%}}
th,td{{text-align:left;padding:7px 10px;border-bottom:1px solid var(--line);vertical-align:top}}
thead th{{font-size:12px;color:var(--muted);font-weight:600;position:sticky;top:0;background:var(--card)}}
code{{font:12.5px ui-monospace,SFMono-Regular,Consolas,monospace;overflow-wrap:anywhere}}
.muted{{color:var(--muted)}}
.badge{{display:inline-block;font-size:11.5px;font-weight:600;border-radius:4px;padding:1px 7px;white-space:nowrap;background:var(--bg);border:1px solid var(--line)}}
.badge.ok{{color:var(--ok);background:var(--okbg);border-color:transparent}}
.badge.warn{{color:var(--warn);background:var(--warnbg);border-color:transparent}}
.badge.crit{{color:var(--crit);background:var(--critbg);border-color:transparent}}
.badge.info{{color:var(--info);background:var(--infobg);border-color:transparent}}
.filter{{width:100%;max-width:320px;padding:6px 10px;margin:0 0 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);font:inherit}}
footer{{color:var(--muted);font-size:12px;margin-top:28px}}footer a{{color:var(--accent)}}
@media print{{details{{break-inside:avoid}}.filter{{display:none}}details:not([open])>*:not(summary){{display:block}}}}
</style><script>(function(){{try{{var t=localStorage.getItem('opf.theme');if(t==='light'||t==='dark')document.documentElement.setAttribute('data-theme',t);}}catch(e){{}}}})();</script></head><body><div class="theme" role="group" aria-label="Theme"><button type="button" data-theme-set="auto" title="Follow system setting">Auto</button><button type="button" data-theme-set="light">Light</button><button type="button" data-theme-set="dark">Dark</button></div><main>
<h1>{_e(title)}</h1>
<p class="sub">Helm charts, referenced files, production paths{" and production code without tests" if prod else ""}</p>
<table class="meta">{meta}</table>
<div class="tiles">{tiles_html}</div>
{"".join(sections)}
<footer>Static analysis with helm_project_files.py {_e(__version__)} · <a href="{_e(PROJECT_URL)}" target="_blank" rel="noopener noreferrer">{_e(PROJECT_URL.replace("https://", ""))}</a>. Helm templates were not executed; third-party libraries are not included.</footer>
</main>
<script>
function filterTable(inp,id){{var q=inp.value.toLowerCase();document.querySelectorAll('#'+id+' tbody tr').forEach(function(tr){{tr.style.display=tr.textContent.toLowerCase().indexOf(q)>-1?'':'none';}});}}
window.addEventListener('beforeprint',function(){{document.querySelectorAll('details').forEach(function(d){{d.setAttribute('open','');}});}});
</script><script>(function(){{function cur(){{return document.documentElement.getAttribute('data-theme')||'auto';}}function mark(){{document.querySelectorAll('[data-theme-set]').forEach(function(b){{b.setAttribute('aria-pressed',b.getAttribute('data-theme-set')===cur()?'true':'false');}});}}document.querySelectorAll('[data-theme-set]').forEach(function(b){{b.addEventListener('click',function(){{var t=b.getAttribute('data-theme-set');if(t==='auto')document.documentElement.removeAttribute('data-theme');else document.documentElement.setAttribute('data-theme',t);try{{if(t==='auto')localStorage.removeItem('opf.theme');else localStorage.setItem('opf.theme',t);}}catch(e){{}}mark();}});}});mark();}})();</script></body></html>"""


def make_zip(out: Path) -> Path | None:
    """Pack the output folder into <output>.zip (top-level folder = output folder name)."""
    if not out.is_dir() or not any(out.iterdir()):
        return None
    target = out.parent / f"{out.name}.zip"
    import zipfile
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        for f in sorted(out.rglob("*")):
            if f.is_file() and not f.is_symlink():
                z.write(f, (Path(out.name) / f.relative_to(out)).as_posix())
    return target


def write_reports(report: dict, args, out: Path) -> None:
    if getattr(args, "zip", False) and not args.dry_run:
        z = make_zip(out)
        if z:
            report["zip"] = str(z)
            print(f"\nZIP: {z}  ({z.stat().st_size / 1048576:.1f} MB)")
    report.setdefault("generated_at", datetime.now().strftime("%Y-%m-%d %H:%M"))
    report.setdefault("tool", {"name": "helm_project_files.py", "version": __version__, "url": PROJECT_URL})
    report.setdefault("options", [a for a in sys.argv[1:] if a.startswith("--") and a not in ("--repo", "--output", "--report", "--html")])
    if args.report:
        Path(args.report).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\nReport: {args.report}")
    if getattr(args, "baseline", None):
        write_baseline(args, out, report)
    if not args.no_html:
        target = Path(args.html) if args.html else out.parent / f"{out.name}_report.html"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(render_html(report), encoding="utf-8")
        print(f"HTML report: {target}")


LAST_PLAN: dict = {}
PROD_REASONS: dict = {}


def _dir_name(p: str) -> str:
    return p.rsplit("/", 1)[0] if "/" in p else ""


def _base_name(p: str) -> str:
    return p.rsplit("/", 1)[-1]


def file_ext(name: str) -> str:
    i = name.rfind(".")
    return name[i + 1:].lower() if i > 0 else ""


def baseline_doc(entries: list[dict], source: str, root: str, output_zip: str | None, helm: bool, rules: list[str],
                 skipped: list[str] | None = None, skip_list: list[str] | None = None, mg: bool = False) -> dict:
    """Every file and folder with status keep/delete - same format as 'Baseline (JSON)' in only-prod-files.html."""
    files, folders = [], {}
    for e in sorted(entries, key=lambda x: x["path"]):
        path, keep = e["path"], bool(e["keep"])
        name, folder = _base_name(path), _dir_name(path)
        row = {"zip": source, "path": path, "folder": folder, "filename": name, "extension": file_ext(name),
               "status": "keep" if keep else "delete", "prod": keep}
        if keep and e.get("target") and e["target"] != path:
            row["target"] = e["target"]
        row["reason"] = e.get("reason") or ""
        files.append(row)
        d = folder
        while d:
            folders.setdefault(d, [0, 0])[0 if keep else 1] += 1
            d = _dir_name(d)
    status = lambda kd: "keep" if kd[1] == 0 else "delete" if kd[0] == 0 else "partial"
    folder_rows = [{"zip": source, "path": d + "/*", "folder": d, "name": _base_name(d), "status": status(folders[d]),
                    "keep": folders[d][0], "delete": folders[d][1]} for d in sorted(folders)]

    def top(st):
        return [f["path"] for f in folder_rows if f["status"] == st
                and not (_dir_name(f["folder"]) and _dir_name(f["folder"]) in folders and status(folders[_dir_name(f["folder"])]) == st)]
    skipped_rows = [{"zip": source, "path": d + "/*", "folder": d, "name": _base_name(d), "status": "skipped", "keep": 0, "delete": 0}
                    for d in sorted(set(skipped or []))]
    all_folders = sorted(folder_rows + skipped_rows, key=lambda f: f["path"])

    def under_delete(d):
        x = _dir_name(d)
        while x:
            if x in folders and status(folders[x]) == "delete":
                return True
            x = _dir_name(x)
        return False
    keep_n = sum(1 for f in files if f["prod"])
    return {"format": "only-prod-files/baseline", "version": 1, "tool_version": __version__, "tool_url": PROJECT_URL,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": {"zip": source, "root": root}, "output_zip": output_zip, "helm_filter": bool(helm),
            "maven_gradle_filter": bool(mg), "rules": rules,
            "skip_list": list(skip_list or []),
            "summary": {"files": len(files), "keep": keep_n, "delete": len(files) - keep_n, "folders": len(folder_rows),
                        "skipped_folders": len(skipped_rows)},
            "matching": "Paths are relative to source.root. A file not listed is decided by its deepest folder in keep_globs/delete_globs; "
                        "folders with status 'partial' contain both. Folders with status 'skipped' (skip list) were not read and are not prod.",
            "keep_globs": top("keep"),
            "delete_globs": sorted(top("delete") + [r["path"] for r in skipped_rows if not under_delete(r["folder"])]),
            "skipped_globs": [r["path"] for r in skipped_rows], "files": files, "folders": all_folders}


def write_baseline(args, out: Path, report: dict) -> None:
    repo = Path(report["repository"])
    if LAST_PLAN:
        def reason(e):
            if LAST_PLAN["helm"] and e["action"] == "keep" and not e.get("rule") and not e.get("note"):
                return LAST_PLAN.get("prefix", "Helm: ") + PROD_REASONS.get(e["path"], "Helm chart file")
            return " · ".join(x for x in (e.get("rule"), e.get("note")) if x)
        entries = [{"path": e["path"], "keep": e["action"] != "delete", "target": e.get("to"), "reason": reason(e)}
                   for e in LAST_PLAN["entries"]]
        rules, helm = LAST_PLAN["rules"], LAST_PLAN["helm"] and bool(args.prod_code)
    else:                                   # no rule step: kept = copied 1:1 into the output folder
        entries = []
        outr = out.resolve()
        for dirpath, dirnames, filenames in os.walk(repo):
            dp = Path(dirpath)
            dirnames[:] = sorted(x for x in dirnames if not skip_abs(dp / x) and (dp / x).resolve() != outr and not (dp / x).is_symlink())
            for fn in filenames:
                r_ = (dp / fn).relative_to(repo).as_posix()
                kept = (out / r_).is_file()
                entries.append({"path": r_, "keep": kept, "reason": "copied" if kept else "not copied"})
        rules, helm = [], bool(args.prod_code)
    skipped, outr = [], out.resolve()
    for dirpath, dirnames, _ in os.walk(repo):
        dp = Path(dirpath)
        keep_d = []
        for x in sorted(dirnames):
            if (dp / x).is_symlink() or (dp / x).resolve() == outr:
                continue
            if skip_abs(dp / x):
                skipped.append((dp / x).relative_to(repo).as_posix())
            else:
                keep_d.append(x)
        dirnames[:] = keep_d
    skip_list = [x.strip() for x in args.skip_dirs.split(",") if x.strip()] if args.skip_dirs is not None else sorted(SKIP_DIRS)
    doc = baseline_doc(entries, args.source_name or repo.name, repo.name,
                       Path(report["zip"]).name if report.get("zip") else None, helm, rules, skipped, skip_list,
                       bool(getattr(args, "maven_gradle", False)))
    Path(args.baseline).parent.mkdir(parents=True, exist_ok=True)
    Path(args.baseline).write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    s_ = doc["summary"]
    print(f"Baseline: {args.baseline}  ({s_['files']} files: {s_['keep']} keep, {s_['delete']} delete; {s_['folders']} folders, "
          f"{s_['skipped_folders']} skipped)")


def non_prod_note(path: str, unit_dirs: list[str], chosen: set, chart_tests: set, mg_units: set | None = None,
                  only_mg: bool = False) -> str:
    """Why a file is not prod (same wording as only-prod-files.html)."""
    if path in chart_tests:
        return "Helm test pod"
    u = next((d for d in unit_dirs if d == "" or path.startswith(d + "/")), None)
    if u is not None and u not in chosen and mg_units is not None:
        lab = u or "(root)"
        if u not in mg_units:
            return f"not a Maven/Gradle module ({lab})"
        if only_mg:
            segs = [x for x in u.split("/") if x]
            if segs and (TESTLIKE_NAME.search(segs[-1]) or testlike_path(segs)):
                return f"test module ({lab})"
            if not (path[len(u) + 1:] if u else path).startswith("src/"):
                return f"not production code of {lab}"
    if u is None or u not in chosen:
        return "not part of any Maven/Gradle module" if only_mg else "not part of any deployed module"
    parts = (path[len(u) + 1:] if u else path).split("/")
    name, label = parts[-1], u or "(root)"
    test = (parts[0] == "src" and len(parts) > 2 and bool(TEST_SRC_DIR.match(parts[1]))) or testlike_path(parts[:-1]) \
        or bool(TEST_FILE.match(name)) or bool(JVM_TEST_FILE.match(name))
    if test:
        return f"test code of {label}"
    if parts[0] == "src" and len(parts) > 1 and not (len(parts) > 2 and parts[1] == "main"):
        return f"not packaged by Maven/Gradle ({label})"
    return f"not production code of {label}"


def note_fn_from(prod: dict | None):
    ctx = (prod or {}).get("_ctx")
    if not ctx:
        return None
    dirs = sorted(ctx["units"], key=lambda d: (-len(d), d))
    chosen, tests = set(ctx["chosen"]), set(ctx["chart_tests"])
    mgu = set(ctx["mg_units"]) if ctx.get("mg_units") is not None else None
    only = bool(ctx.get("only_mg"))
    return lambda f: non_prod_note(f, dirs, chosen, tests, mgu, only)


def plan_step(repo: Path, out: Path, rel, rules: list[dict], overrides: dict, prod_set: set | None,
              copied_now: set[str], dry_run: bool, note_fn=None, label: dict | None = None) -> dict:
    """Apply browser rules like only-prod-files.html: plan over all repository files, prod_set = Helm filter."""
    files, dirs = [], []
    for dirpath, dirnames, filenames in os.walk(repo):
        dp = Path(dirpath)
        dirnames[:] = sorted(x for x in dirnames if not skip_abs(dp / x) and (dp / x).resolve() != out and not (dp / x).is_symlink())
        for d in dirnames:
            dirs.append((dp / d).relative_to(repo).as_posix())
        for fn in filenames:
            files.append((dp / fn).relative_to(repo).as_posix())
    pl = rules_plan(files, dirs, rules, overrides, prod_set, note_fn if prod_set is not None else None, label)
    LAST_PLAN.clear()
    LAST_PLAN.update(entries=pl["entries"], rules=[rule_label(i, r) + ("" if r.get("enabled", True) else " (off)") for i, r in enumerate(rules)],
                     helm=prod_set is not None, prefix=(label or HELM_LABEL)["prefix"])
    desired = {r["to"]: r["from"] for r in pl["remaining"]}
    if not dry_run:
        for f in copied_now - set(desired):
            t = out / f
            if t.is_file():
                t.unlink()
        for to, src in desired.items():
            dst = out / to
            if not dst.is_file() or to != src:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(repo / src, dst)
        for dirpath, _, _ in sorted(os.walk(out), key=lambda x: -len(x[0])):
            if Path(dirpath) != out:
                try:
                    os.rmdir(dirpath)
                except OSError:
                    pass
    in_deleted = lambda p: any(p.startswith(d["dir"] + "/") for d in pl["deleted_dirs"])
    return {
        "rules": [rule_label(i, r) + ("" if r.get("enabled", True) else " (off)") for i, r in enumerate(rules)],
        "rule_errors": pl["errors"], "dry_run": dry_run, "helm_filter": prod_set is not None,
        "deleted_dirs": pl["deleted_dirs"],
        "deleted_files": [e["path"] for e in pl["entries"] if e["action"] == "delete" and not in_deleted(e["path"])],
        "moved_files": [{"from": e["path"], "to": e["to"], "rule": e["rule"]} for e in pl["entries"] if e.get("to") and e["to"] != e["path"]],
        "kept_by_rule": [{"path": e["path"], "rule": e["rule"]} for e in pl["entries"] if e["action"] == "rule-keep"],
        "in_src_main": pl["src_main"], "manual": overrides, "log": pl["entries"], "remaining": sorted(desired),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] + f" (Only Prod Files {__version__}, {PROJECT_URL})")
    ap.add_argument("--version", action="version", version=f"helm_project_files.py {__version__} - {PROJECT_URL}")
    ap.add_argument("--repo", required=True, help="local repository root")
    ap.add_argument("--output", required=True, help="new folder for the copies (must not be inside --repo)")
    ap.add_argument("--report", help="write JSON report to this file")
    ap.add_argument("--chart", action="append", default=[], help="chart dir or Chart.yaml relative to --repo (repeatable)")
    ap.add_argument("--dry-run", action="store_true", help="analyse only, copy nothing")
    ap.add_argument("--force", action="store_true", help="allow a non-empty --output folder")
    ap.add_argument("--include-generated", action="store_true",
                    help="also search build output (target/, build/) for charts generated at build time")
    ap.add_argument("--prod-code", action="store_true",
                    help="also copy the production source of every image the chart deploys "
                         "(plus internal module dependencies), without test code; chart test pods are dropped")
    ap.add_argument("--manifests", action="store_true",
                    help="with --prod-code: also read images from plain Kubernetes manifests "
                         "(automatic when no chart exists)")
    ap.add_argument("--html", help="HTML report path (default: <output>_report.html next to the output folder)")
    ap.add_argument("--no-html", action="store_true", help="do not write the HTML report")
    ap.add_argument("--drop-test", action="append", default=[],
                    choices=["files", "dirs", "dirs-keep-files", "all"],
                    help="after copying, remove test-named entries from the OUTPUT folder: "
                         "files = files only; dirs = folders incl. their files; "
                         "dirs-keep-files = remove folders but move their files up one level; "
                         "all = dirs + files (repeatable, e.g. --drop-test dirs-keep-files --drop-test files)")
    ap.add_argument("--test-match", choices=["token", "substring"], default="token",
                    help="token (default): 'test' as a word (FooTest, test_foo, foo-tests) - "
                         "ExecuteStatusCount is NOT a match; substring: literal *test* anywhere in the name")
    ap.add_argument("--rules", help="JSON rule configuration (export from only-prod-files.html)")
    ap.add_argument("--baseline", help="write a baseline JSON: every file and folder (dir/*) with ZIP name, path, file name, "
                                       "extension and status keep/delete (e.g. for Refindings)")
    ap.add_argument("--source-name", help="name written as 'zip' in the baseline (default: repository folder name)")
    ap.add_argument("--rules-inline", help="rule configuration as a JSON string (same format as --rules)")
    ap.add_argument("--rules-b64", help="rule configuration as base64-encoded JSON (shell-safe, used by 'Copy as Python command')")
    ap.add_argument("--skip-dirs", help="comma-separated skip list: a name or name glob (node_modules, *.egg-info) skips that folder "
                                         "everywhere; an entry with / is a path from the repository root (docs/*, frontend/build/*, "
                                         "**/generated) (default: .git,node_modules,target,build,.gradle,.idea,__pycache__,.venv,venv,dist)")
    ap.add_argument("--maven-gradle", action="store_true",
                    help="Maven/Gradle filter: keep only the production code of Maven/Gradle modules (what the build packages, "
                         "plus parent/BOM poms and the Gradle root build). With --prod-code: only the Maven/Gradle modules of "
                         "deployed images; alone: every Maven/Gradle module that is not a test module")
    ap.add_argument("--all-files", action="store_true",
                    help="no Helm filter: start from every file of the repository (rules decide what is removed)")
    ap.add_argument("--zip", action="store_true",
                    help="also pack the finished output folder into <output>.zip for hand-over")
    ap.add_argument("--keep-prod", action="store_true",
                    help="never delete files with 'prod'/'production' as a word in the name")
    args = ap.parse_args()
    drop_modes = set(args.drop_test)
    if "all" in drop_modes:
        drop_modes = (drop_modes - {"all"}) | {"files", "dirs"}
    if {"dirs", "dirs-keep-files"} <= drop_modes:
        ap.error("--drop-test dirs and dirs-keep-files exclude each other")

    rules = legacy_rules(drop_modes, args.test_match, args.keep_prod)
    overrides = {}
    cfg = load_rule_config(args)
    if cfg is not None:
        rules += cfg["rules"]
        overrides = cfg["overrides"]
        if cfg["helmFilter"] and not args.prod_code:
            print("note: the rule configuration has the Helm filter switched on - add --prod-code to keep only deployed code")
    if args.all_files and args.prod_code:
        ap.error("--all-files and --prod-code exclude each other")
    if args.all_files and args.maven_gradle:
        ap.error("--all-files and --maven-gradle exclude each other")
    if cfg is not None and cfg["mavenGradle"] and not args.maven_gradle:
        print("note: the rule configuration has the Maven/Gradle filter switched on - add --maven-gradle")
    global SKIP_DIRS
    if args.skip_dirs is not None:
        SKIP_DIRS = {x.strip() for x in args.skip_dirs.split(",") if x.strip()}
    compile_skip()

    def drop_step() -> dict | None:
        if cfg is not None:
            return None                  # handled by plan_step (whole repository, like the browser)
        if not rules or not drop_modes:
            return None
        if args.dry_run:
            print("\n(rules skipped in --dry-run: nothing was copied)")
            return None
        res = apply_rules(out, rules, False, overrides)
        print_drop(res)
        return res

    repo = Path(args.repo).resolve()
    out = Path(args.output).resolve()
    if not repo.is_dir():
        sys.exit(f"error: repository not found: {repo}")
    if inside(out, repo) or inside(repo, out):
        sys.exit("error: --output must be outside --repo (and must not contain it)")
    if out.exists() and any(out.iterdir()) and not args.force and not args.dry_run:
        sys.exit(f"error: {out} is not empty (use --force)")

    def rel(p: Path) -> str:
        try:
            return p.resolve().relative_to(repo).as_posix()
        except ValueError:
            return str(p)

    global INCLUDE_GENERATED, SKIP_ROOT
    INCLUDE_GENERATED = args.include_generated
    SKIP_ROOT = repo
    if args.maven_gradle and not args.prod_code:          # Maven/Gradle filter without Helm
        sel0 = HelmSelection(cfg["helmSelection"], [], [], [], []) if cfg is not None and cfg["helmSelection"] else None
        prod = mg_prod_code(repo, out, rel, args, {out}, sel0)
        rep = {"repository": str(repo), "output": str(out), "dry_run": args.dry_run, "charts": [], "prod_code": prod}
        dropped = drop_step()
        if cfg is not None:
            dropped = plan_step(repo, out, rel, rules, overrides, set(prod["_files"]), set(prod["_files"]), args.dry_run,
                                note_fn_from(prod), MG_LABEL)
            print_drop(dropped)
        if dropped:
            rep["test_names_removed"] = dropped
        write_reports(rep, args, out)
        return 0 if prod["modules"] else 2
    charts = discover_charts(repo, args.chart, {out})
    if not charts and args.prod_code:
        print(f"No Helm chart found in {repo}; reading images from Kubernetes manifests instead.")
        sel0 = HelmSelection(cfg["helmSelection"], [], [], [], []) if cfg is not None and cfg["helmSelection"] else None
        prod = run_prod_code(repo, out, [], rel, args, {out}, None, sel0, cfg["imageMap"] if cfg else None, args.maven_gradle)
        rep = {"repository": str(repo), "output": str(out), "dry_run": args.dry_run, "charts": [], "prod_code": prod}
        dropped = drop_step()
        if cfg is not None:
            dropped = plan_step(repo, out, rel, rules, overrides, set(prod["_files"]), set(prod["_files"]), args.dry_run, note_fn_from(prod))
            print_drop(dropped)
        if dropped:
            rep["test_names_removed"] = dropped
        write_reports(rep, args, out)
        return 0 if prod["images_built_here"] else 2
    if not charts and args.all_files:
        rep = {"repository": str(repo), "output": str(out), "dry_run": args.dry_run, "charts": []}
        if cfg is not None or rules:
            rep["test_names_removed"] = plan_step(repo, out, rel, rules, overrides, None, set(), args.dry_run)
            print_drop(rep["test_names_removed"])
        else:
            plan_step(repo, out, rel, [], {}, None, set(), args.dry_run)
        write_reports(rep, args, out)
        return 0
    if not charts:
        print(f"No Helm chart (Chart.yaml) found in {repo}"
              + (" (including target/, build/)." if INCLUDE_GENERATED else "."))
        gens = find_generators(repo, {out})
        if gens:
            print("\nThe chart is probably generated at build time:")
            for f, line, desc in gens:
                print(f"  * {desc}: {f}:{line}")
            print("Build the project first (e.g. mvn -DskipTests package) and rerun with --include-generated.")
        else:
            print("Hint: plain Kubernetes manifests / Kustomize are not covered by this script.")
        write_reports({"repository": str(repo), "output": str(out), "dry_run": args.dry_run, "charts": [],
                       "generators": [{"file": f"{f}:{line}", "type": desc} for f, line, desc in gens]}, args, out)
        return 2

    res = Result()
    queue, seen = list(charts), set()
    while queue:
        chart = queue.pop(0)
        if chart in seen:
            continue
        seen.add(chart)
        queue.extend(analyse_chart(chart, repo, res, rel))

    # hidden charts: packaged archives, deployment-tool references, charts in skipped folders
    arch = archive_charts(repo, {out}, rel)
    refs = deploy_refs(repo, rel)
    hidden_skipped = [] if INCLUDE_GENERATED else skipped_charts(repo, rel)
    for lc in refs["local_charts"]:
        cd = (repo / lc).resolve()
        if cd not in seen and not (skipped_ancestor(Path(lc).parts) and not INCLUDE_GENERATED):
            queue = [cd]
            while queue:
                c = queue.pop(0)
                if c in seen:
                    continue
                seen.add(c)
                queue.extend(analyse_chart(c, repo, res, rel))
    for a in arch:
        res.copy[(repo / a["archive"]).resolve()].add(f"packaged chart {a['name'] or a['root']}")
    for vf in refs["values_files"]:
        if not (skipped_ancestor(Path(vf).parts[:-1]) and not INCLUDE_GENERATED):
            res.copy[(repo / vf).resolve()].add("values file referenced by a deployment tool")
    for rf in refs["ref_files"]:
        res.copy[(repo / rf).resolve()].add("deployment reference (helmfile/Argo CD/Flux/Kustomize)")
    hidden_imgs = extra_images(arch, refs, repo, rel)

    sel = None
    if args.prod_code and cfg is not None and cfg["helmSelection"]:
        sel_charts = [rel(c) for c in sorted(seen)] + [f"{a['archive']}!/{a['root']}" if a["root"] else f"{a['archive']}!" for a in arch]
        sel = HelmSelection(cfg["helmSelection"], sel_charts, refs["releases"], refs["inline"], refs["values_files"])
        for src in list(res.copy):
            if not sel.origin_active(rel(src), res.copy[src]):
                del res.copy[src]

    dropped_tests = []
    if args.prod_code:
        for src in list(res.copy):
            if is_chart_test(src):
                dropped_tests.append(rel(src))
                del res.copy[src]

    copied = []
    for src in sorted(res.copy, key=rel):
        dest = (out / rel(src)).resolve()
        if not inside(dest, out):
            continue
        if not args.dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
        copied.append({"file": rel(src), "reasons": sorted(res.copy[src])})

    extra = [c for c in copied if not any(r.startswith(("chart file", "packaged")) for r in c["reasons"])]
    print(f"Charts: {len(seen)}  ({', '.join(rel(c) for c in sorted(seen))})")
    print(f"{'Would copy' if args.dry_run else 'Copied'}: {len(copied)} files "
          f"({len(copied) - len(extra)} chart files, {len(extra)} referenced files) -> {out}")
    for c in extra:
        print(f"  + {c['file']}  <- {c['reasons'][0]}")
    if res.missing:
        print(f"\nReferenced but not in repository ({len(res.missing)}):")
        for m in res.missing:
            print(f"  ! {m['reference']}  ({m['via']} @ {m['at']})")
    if res.dynamic:
        print(f"\nDynamic .Files references, check manually ({len(res.dynamic)}):")
        for d in res.dynamic:
            print(f"  ? {d['at']}: {d['call']}")
    if res.remote_deps:
        print(f"\nRemote dependencies, not copied ({len(res.remote_deps)}):")
        for d in res.remote_deps:
            print(f"  ~ {d['name']} from {d['repository']}")
    if res.container_paths:
        kinds = defaultdict(list)
        for p_ in sorted(res.container_paths):
            kinds[path_kind(p_)].append(p_)
        print(f"\nAbsolute filesystem paths ({len(kinds['filesystem'])}):")
        for p_ in kinds["filesystem"]:
            print(f"  / {p_}  @ {sorted(res.container_paths[p_])[0]}")
        if kinds["url"]:
            print(f"\nURL/endpoint paths ({len(kinds['url'])}): {', '.join(kinds['url'])}")
    if dropped_tests:
        print(f"\nChart test files not copied ({len(dropped_tests)}): {', '.join(dropped_tests)}")

    if arch or refs["releases"] or hidden_skipped:
        print("\nHidden / referenced charts:")
        for a in arch:
            print(f"  [archive]   {a['archive']}!/{a['root'] or '.'}  ({a['name']} {a['version']})")
        for r_ in refs["releases"]:
            print(f"  [{r_['tool']}] {r_['file']}: {r_['name']} -> {r_['chart']}{'  (local)' if r_['local'] else ''}"
                  + (f"  values: {', '.join(r_['values'])}" if r_['values'] else ""))
        for w, _ in refs["inline"]:
            print(f"  [inline values] {w}")
        for h_ in hidden_skipped:
            print(f"  [skipped dir] {h_}  -> not analysed; use --include-generated")
    prod = run_prod_code(repo, out, sorted(seen), rel, args, {out}, hidden_imgs, sel, cfg["imageMap"] if cfg else None,
                         args.maven_gradle) if args.prod_code else None
    dropped = drop_step()
    if cfg is not None or args.all_files:
        copied_now = {c["file"] for c in copied} | set(prod["_files"] if prod else [])
        prod_set = None if args.all_files else copied_now
        dropped = plan_step(repo, out, rel, rules, overrides, prod_set, copied_now, args.dry_run, note_fn_from(prod))
        if cfg is not None or rules:
            print_drop(dropped)
        else:
            dropped = None

    if True:
        report = {
            "repository": str(repo),
            "output": str(out),
            "dry_run": args.dry_run,
            "charts": [rel(c) for c in sorted(seen)],
            "copied": copied,
            "missing": res.missing,
            "dynamic": res.dynamic,
            "remote_dependencies": res.remote_deps,
            "filesystem_paths": {k: sorted(v) for k, v in sorted(res.container_paths.items()) if path_kind(k) == "filesystem"},
            "url_paths": {k: sorted(v) for k, v in sorted(res.container_paths.items()) if path_kind(k) == "url"},
            "hidden_charts": {"archives": [{k: v for k, v in a.items() if k not in ("values", "templates")} for a in arch],
                              "releases": refs["releases"], "inline_values": [w for w, _ in refs["inline"]],
                              "values_files": refs["values_files"], "skipped_dirs": hidden_skipped},
        }
        if prod is not None:
            report["chart_tests_dropped"] = dropped_tests
            report["prod_code"] = {k: v for k, v in prod.items() if k not in ("_files", "_ctx")}
        if dropped:
            report["test_names_removed"] = dropped
        write_reports(report, args, out)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:  # e.g. output piped into head
        sys.stderr.close()
        sys.exit(0)
