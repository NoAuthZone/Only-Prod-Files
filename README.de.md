# Only Prod Files

**Findet den Produktionscode, der wirklich läuft – bestimmt durch die Helm-Charts – und übergibt ihn als bereinigte ZIP, ohne Testcode.**

Zwei Werkzeuge, eine Logik:

| Werkzeug | Was es ist |
|---|---|
| [`only-prod-files.html`](only-prod-files.html) | Eine einzige HTML-Datei. Im Browser öffnen, ZIP oder Ordner einlesen, prüfen und anpassen, bereinigte ZIP herunterladen. Nichts wird hochgeladen – alles läuft lokal. |
| [`helm_project_files.py`](helm_project_files.py) | Eine einzige Python-Datei (nur Standardbibliothek). Gleiches Ergebnis auf der Kommandozeile oder in CI/CD. |

Alles im Browser einstellen, **Copy as Python command** drücken und den Befehl in der Pipeline ausführen – das Ergebnis ist identisch zum Browser (Dateiliste und Baseline, getestet).

Die Oberfläche ist auf Englisch. [English version](README.md)

![Übersicht](img/01-overview.png)

---

## Inhalt

- [Wozu](#wozu)
- [Funktionen](#funktionen)
- [Schnellstart](#schnellstart)
- [Screenshots](#screenshots)
- [Wie „prod“ bestimmt wird](#wie-prod-bestimmt-wird)
- [Versteckte Charts](#versteckte-charts)
- [Regeln](#regeln)
- [Skip-Liste](#skip-liste)
- [Baseline-JSON](#baseline-json)
- [Copy as Python command / CI](#copy-as-python-command--ci)
- [CLI-Referenz](#cli-referenz)
- [Format der Regel-Konfiguration](#format-der-regel-konfiguration)
- [Sicherheit](#sicherheit)
- [Grenzen](#grenzen)
- [Voraussetzungen](#voraussetzungen)

---

## Wozu

Security-Reviews, SAST-Scans und Code-Übergaben sollen den Code abdecken, der **deployt** wird – nicht Testsuiten, Mocks, Lasttests, Doku, Altmodule oder Build-Ausgaben. In Kubernetes-Projekten weiß das Helm-Chart bereits, was deployt wird: welche Charts, welche values, welche Images. Only Prod Files folgt dieser Kette vom Chart bis zu den Quellmodulen und behält genau das.

## Funktionen

- **Helm-Filter** – behält Chart-Dateien, die Module, die die deployten Images bauen, und deren interne Abhängigkeiten, jeweils ohne Testcode (bei Maven/Gradle nur `src/main`; sonst ohne `tests/`, `__tests__/`, `*_test.go`, `*.spec.ts` …). Chart-Testpods entfallen.
- **Auswahlbaum** – Charts, Subcharts, values-Dateien/Umgebungen, Deploy-Releases, Images und Module an- und abwählen. Alle Detailtabellen (Images, Module, gepackte Charts, Releases, values, Inline-values) haben dieselben Checkboxen.
- **Code für ein Image nachladen** – einem Image ohne Quelle ein Modul zuordnen (oder eine unscharfe Zuordnung korrigieren); dessen Code samt Abhängigkeiten wird prod.
- **Versteckte Charts** – gepackte `.tgz`/`.tar.gz`/`.zip`-Charts (im Speicher entpackt), Charts in übersprungenen Ordnern, helmfile, Argo CD (Application/ApplicationSet), Flux HelmRelease, Kustomize `helmCharts`, externe und Inline-values.
- **Helm-Analyse** – Chart-Inhalt (Metadaten, Templates, values, Dateien), Befunde pro Chart (privileged, hostPath, root, RBAC-Wildcards, Klartext-Zugangsdaten, `latest`-Tags, JVM-Heap vs. Speicherlimit …), Pfade im Container, `.Files`-Referenzen.
- **Regel-Engine** (optional) – Word / Substring / Glob / Regex; Dateien, Ordner, beides oder Pfad; löschen, Ordner auflösen oder behalten; Bereich überall / nur in Helm-Charts / außerhalb. 37 Vorlagen.
- **Manuelle Entscheidungen** – auf ein Status-Badge klicken, um eine einzelne Datei zu behalten oder zu löschen; pro Projekt gespeichert.
- **Log** – jede Datei mit Status und Grund, Export als CSV/TXT.
- **Ausgabe** – bereinigte ZIP, Kopie in neuen Ordner, im Ordner anwenden (Chrome/Edge, nach Bestätigung), Änderungsliste (CSV/JSON), **Baseline-JSON**.
- **Copy as Python command** – alle Regeln und Einstellungen in einem shell-sicheren Befehl für CI/CD.
- **Light / Dark / Auto** im Tool und im HTML-Bericht des Python-Skripts.

## Schnellstart

### Browser

1. `only-prod-files.html` in Chrome, Edge, Firefox oder Safari öffnen.
2. **Choose ZIP file** (oder einen Ordner). Der Helm-Filter ist standardmäßig an.
3. Reiter **Helm charts** prüfen: was deployt wird, versteckte Charts, Befunde. Nicht Gewünschtes abwählen.
4. Optional: Regeln oder Vorlagen ergänzen, einzelne Dateien per Klick auf das Status-Badge korrigieren.
5. **Download cleaned ZIP** – bei Bedarf zusätzlich **Baseline (JSON)** oder **Copy as Python command**.

Ein Demoprojekt liegt bei: [`examples/shop-platform.zip`](examples/shop-platform.zip) (6 Charts, davon 2 gepackt, Verweise aus Argo CD/Flux/helmfile/Kustomize, Tests in vielen Varianten). Erwartetes Ergebnis: 50 von 76 Dateien sind prod.

### Kommandozeile

```bash
# Produktionscode von allem, was die Charts deployen, ohne Tests – als Ordner + ZIP + Baseline
python3 helm_project_files.py --repo ./mein-repo --output ./mein-repo-prod \
    --prod-code --zip --baseline mein-repo-baseline.json

# nur die Helm-Charts und die von ihnen referenzierten Dateien kopieren
python3 helm_project_files.py --repo ./mein-repo --output ./nur-charts --report charts.json
```

Neben dem Ausgabeordner entsteht ein HTML-Bericht (`<output>_report.html`), außer mit `--no-html`.

## Screenshots

| | |
|---|---|
| ![Helm-Übersicht](img/02-helm-overview.png) **Helm-Reiter** – Kennzahlen, Warnung bei Charts in übersprungenen Ordnern. | ![Auswahlbaum](img/03-helm-selection-tree.png) **Select what to take over** – Charts → Umgebungen & values → Images → Code-Module. |
| ![Modul-Zuordnung](img/04-images-module-mapping.png) **All images** – anhaken, was übernommen wird; Code für ein Image ohne Quelle nachladen (`manual`). | ![Versteckte Charts](img/05-hidden-charts.png) **Hidden and referenced charts** – gepackte Charts, Releases aus helmfile/Argo CD/Flux/Kustomize, values, Inline-values. |
| ![Änderungen](img/06-changes.png) **Changes** – was gelöscht, verschoben oder per Regel behalten wird; Status-Badges sind klickbar. | ![Log](img/07-log.png) **Log** – jede Datei mit Status und Grund, Filter, Export als CSV/TXT. |
| ![Python-Befehl](img/08-python-command.png) **Copy as Python command** – die ganze Konfiguration als ein Befehl. | ![Dark Mode](img/09-dark-mode.png) **Dark Mode** – Auto / Light / Dark, wird gespeichert. |

![HTML-Bericht des Python-Skripts](img/10-python-report.png)
*HTML-Bericht von `helm_project_files.py`.*

## Wie „prod“ bestimmt wird

```
Helm-Charts (inkl. gepackter Charts, helmfile, Argo CD, Flux, Kustomize)
   └─ values-Dateien / Umgebungen / Inline-values
        └─ deployte Images
             └─ Modul, das das Image baut
                  (skaffold inkl. jib.project, Maven-artifactId / jib-Image,
                   Gradle-Projekt, Ordner mit Dockerfile oder Build-Datei, unscharfer Namensabgleich ≥ 0,6,
                   oder deine manuelle Wahl)
                  └─ interne Abhängigkeiten (ohne test-Scope), Untermodule, Parent-/BOM-POMs
                       └─ Produktionsdateien jedes Moduls (ohne Testordner / Testdateien)
+ die Chart-Dateien und Deploy-Manifeste selbst (ohne Chart-Testpods)
```

Alles andere wird als **„Helm filter: not deployed“** markiert. Ohne Chart werden die Images aus einfachen Kubernetes-Manifesten gelesen.

Vorrang: **manuelle Entscheidung > Behalten-Regel > Helm-Filter (inkl. Auswahl) > Lösch-Regel.**

## Versteckte Charts

| Erkannt | Wie |
|---|---|
| `.tgz`, `.tar.gz`, `.zip` überall | im Speicher entpackt, wie normale Charts ausgewertet |
| Charts in übersprungenen Ordnern (`build/`, `target/` …) | gemeldet; *Include folders and reload* bzw. `--include-generated` |
| helmfile | Releases, Chart-Pfad, values |
| Argo CD Application / ApplicationSet | `path`, `helm.valueFiles`, `values`, `valuesObject` |
| Flux HelmRelease | `spec.chart.spec.chart`, `spec.values` |
| Kustomize `helmCharts` | `chartHome`, `valuesFile`, `valuesInline` |

Nicht abgedeckt: Archive in Archiven, per Script beim Build erzeugte Charts (es erscheint ein Hinweis), Charts, die nur in anderen Repositories liegen.

## Regeln

Regeln sind optional – das Tool startet ohne; dann entscheidet nur der Helm-Filter (Filter aus → nichts wird gelöscht).

| Feld | Werte |
|---|---|
| Match | **Word** (`test` trifft `FooTest`, `test_api.py`, `integration-tests`, nicht `latest`), **Substring**, **Glob** (`*.spec.*`, `**/src/test/**`), **Regex** |
| Applies to | Files, Folders, Files + folders, Path (file) |
| Action | delete, dissolve folder (Dateien wandern eine Ebene nach oben), keep |
| Area | everywhere, only in Helm charts (Ordner mit `Chart.yaml`), outside Helm charts |

*Keep* gewinnt immer gegen *delete*; ein behaltener Ordner schützt alles darunter.
Vorlagen u. a.: Standard-Regeln test/prod, Tests je Sprache (JVM, Android, JS/TS, Python, Go, .NET, PHP, Ruby, Rust, Swift, C/C++), E2E, Benchmarks, Doku, Build-Ausgaben, IDE-Dateien, CI-Dateien, Nicht-Prod-Profile, Schlüssel/Zertifikate, `.env`, VCS-Ordner, `src/main` schützen und **Skip list → delete rules** (erster Eintrag).

## Skip-Liste

Ordner aus der Skip-Liste werden gar nicht eingelesen (schneller, weniger Rauschen).

| Eintrag | Bedeutung |
|---|---|
| `node_modules` | jeder Ordner mit diesem Namen, in jeder Tiefe |
| `*.egg-info` | Namensmuster, in jeder Tiefe |
| `docs/*`, `docs/`, `./docs` | nur `docs` im Wurzelverzeichnis |
| `frontend/build/*` | genau dieser Pfad |
| `**/generated` | `generated` in jeder Tiefe (Pfadmuster) |

`*` und `?` bleiben innerhalb eines Ordners, `**` geht über Ordner hinweg. Standard: `.git, node_modules, target, build, .gradle, .idea, __pycache__, .venv, venv, dist`.
Übersprungene Ordner stehen in der Baseline mit Status `skipped`.

## Baseline-JSON

**Baseline (JSON)** im Browser oder `--baseline datei.json` auf der Kommandozeile. Browser und Python schreiben dieselbe Datei (bis auf Zeitstempel und Namen der Ausgabe-ZIP). Gedacht für Werkzeuge, die wissen müssen, ob ein Befund im Produktionscode liegt – z. B. zur Scan-Triage.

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

- `status` ist `keep` / `delete`; `prod` dasselbe als Boolean; `target` nur bei Dateien, die eine Regel verschoben hat.
- Ordnerzeilen (`ordner/*`): `keep` = alles darin behalten, `delete` = nichts, `partial` = gemischt, `skipped` = nicht eingelesen (Skip-Liste).
- `keep_globs` / `delete_globs`: die obersten Ordner, die komplett behalten bzw. komplett nicht behalten werden. Für eine Datei, die nicht aufgelistet ist (z. B. neu in einer späteren Version), gilt der tiefste passende Ordner; `partial` liefert keine Aussage.
- Pfade sind relativ zu `source.root`; den absoluten Präfix des Scanners vor dem Nachschlagen abschneiden.

## Copy as Python command / CI

Der Knopf unter **3 · Result** erzeugt einen Befehl mit **allen** Einstellungen: Regeln (inkl. deaktivierter und Bereich), manuelle Entscheidungen, Helm-Filter an/aus, abgewählte Helm-Einträge, manuelle Image→Modul-Zuordnungen, Skip-Liste.

```bash
python helm_project_files.py --repo . --output only-prod --prod-code \
  --skip-dirs ".git,node_modules,target,build,.gradle,.idea,__pycache__,.venv,venv,dist" \
  --rules-b64 eyJ2ZXJzaW9uIjoxLCJydWxlcyI6W... \
  --zip --report only-prod-report.json --baseline only-prod-baseline.json \
  --source-name shop-platform.zip --force
```

Die Konfiguration steckt base64-kodiert in `--rules-b64`, dadurch gibt es keine Quoting-Probleme in bash, PowerShell und cmd. Helm-Filter aus → `--all-files` statt `--prod-code`.

Beispiel für einen GitHub-Actions-Schritt:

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

## CLI-Referenz

| Option | Beschreibung |
|---|---|
| `--repo PFAD` | Wurzel des Repositorys (Pflicht) |
| `--output PFAD` | neuer Ausgabeordner, darf nicht in `--repo` liegen (Pflicht) |
| `--prod-code` | Helm-Filter: Produktionscode jedes deployten Images + interne Abhängigkeiten, ohne Tests |
| `--all-files` | kein Helm-Filter: alle Dateien als Start, Regeln entscheiden |
| `--manifests` | mit `--prod-code`: Images zusätzlich aus Kubernetes-Manifesten lesen (ohne Chart automatisch) |
| `--chart PFAD` | nur dieses Chart auswerten (mehrfach möglich) |
| `--include-generated` | auch Charts in Build-Ausgaben (`target/`, `build/`) auswerten |
| `--skip-dirs LISTE` | Skip-Liste, siehe [Skip-Liste](#skip-liste) |
| `--rules DATEI` / `--rules-inline JSON` / `--rules-b64 B64` | Regel-Konfiguration (Export aus dem Browser) |
| `--drop-test MODUS`, `--test-match`, `--keep-prod` | ältere Testnamen-Entfernung ohne Regeldatei |
| `--zip` | Ausgabeordner zusätzlich als `<output>.zip` packen |
| `--baseline DATEI` | Baseline-JSON schreiben |
| `--source-name NAME` | Name, der in der Baseline als `zip` steht (Standard: Ordnername des Repositorys) |
| `--report DATEI` | JSON-Bericht |
| `--html DATEI` / `--no-html` | Pfad des HTML-Berichts / kein HTML-Bericht |
| `--dry-run` | nur analysieren, nichts kopieren |
| `--force` | nicht leeren Ausgabeordner erlauben |

Exit-Code `2` mit `--prod-code`, wenn das Repository kein Chart hat und keines der Images aus seinen Kubernetes-Manifesten dort gebaut wird.

## Format der Regel-Konfiguration

Export über **Export rules**, Einlesen mit `--rules` (oder eingebettet über *Copy as Python command*):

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

`helmSelection` enthält die abgewählten Einträge; `imageMap` ordnet einem Image-Namen einen Modulpfad zu (`"-"` = keine Quelle).

## Sicherheit

- Das Browser-Tool läuft komplett offline; Dateien verlassen den Rechner nicht.
- Änderungen im Ordner selbst (Chrome/Edge) nur nach Bestätigungsdialog und nur im eingelesenen Ordner; der Python-Ausgabeordner darf nicht im Repository liegen.
- ZIP-Einträge mit `..`, absoluten oder Laufwerkspfaden werden verworfen (Zip-Slip); verschlüsselte Einträge werden gemeldet, nicht gelesen.
- Geheime Werte in der values-Ansicht sind maskiert, solange du sie nicht einblendest.
- Rein statische Analyse: Helm-Templates werden nicht gerendert, nichts wird ausgeführt, Fremdbibliotheken sind nicht enthalten.

## Grenzen

- Templates werden mit den Standardwerten aus `values.yaml` und einfachen Lookups aufgelöst, nicht mit `helm template`.
- Die Zuordnung Image → Modul ist heuristisch, wo es keinen skaffold-/jib-/Maven-/Gradle-Hinweis gibt; `fuzzy`-Zuordnungen prüfen und über die Modulliste korrigieren.
- Sehr große Repositories: Der Browser hält die Dateiliste im Speicher; für Monorepos mit Hunderttausenden Dateien die CLI verwenden.

## Voraussetzungen

- **Browser:** aktuelles Chrome, Edge, Firefox oder Safari (ZIP-Lesen über `DecompressionStream`). Schreiben in Ordner (*Write cleaned copy*, *Apply to the loaded folder*) braucht Chrome oder Edge.
- **Python:** 3.11 oder neuer (getestet mit 3.11–3.13), nur Standardbibliothek. `PyYAML` wird genutzt, wenn installiert (bessere `.Values`-Auflösung), ist aber nicht nötig.
