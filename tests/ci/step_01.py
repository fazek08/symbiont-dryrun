import ast, json, pathlib, py_compile, re, shutil, subprocess, sys, textwrap, xml.etree.ElementTree as ET

errors = []

# 1. GitHub Actions workflow YAML + jobs/needs gráf + beágyazott Python AST ellenőrzés
wf_files = sorted(list(pathlib.Path(".github/workflows").glob("*.yml")) + list(pathlib.Path(".github/workflows").glob("*.yaml")))
assert wf_files, "Nem található workflow fájl a .github/workflows mappában!"
for wf in wf_files:
    raw_b = wf.read_bytes()
    if b"\r\n" in raw_b:
        errors.append(f"{wf}: CRLF sortörés található!")
    txt = raw_b.decode("utf-8")
    if "\t" in txt:
        errors.append(f"{wf}: TAB karakter tiltott YAML-ben!")

    doc = None
    try:
        import yaml
        doc = yaml.safe_load(txt)
    except ImportError:
        if shutil.which("ruby"):
            r = subprocess.run(
                ["ruby", "-rdate", "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.safe_load(File.read(ARGV[0]), permitted_classes: [Symbol, Date, Time], aliases: true))", str(wf)],
                capture_output=True, text=True,
            )
            if r.returncode != 0:
                errors.append(f"{wf}: YAML parse hiba (ruby): {r.stderr.strip()}")
            else:
                doc = json.loads(r.stdout)
        else:
            errors.append(f"{wf}: sem PyYAML, sem ruby nem elérhető a YAML ellenőrzéshez!")
    except Exception as exc:
        errors.append(f"{wf}: YAML parse hiba: {exc}")

    if isinstance(doc, dict):
        jobs = doc.get("jobs")
        if not isinstance(jobs, dict) or not jobs:
            errors.append(f"{wf}: hiányzó vagy üres 'jobs' szekció!")
        else:
            graph = {}
            for jname, jdef in jobs.items():
                if not isinstance(jdef, dict) or "runs-on" not in jdef or not jdef.get("steps"):
                    errors.append(f"{wf}: hibás job definíció ({jname}): runs-on/steps kötelező!")
                needs = jdef.get("needs", []) if isinstance(jdef, dict) else []
                needs_list = [needs] if isinstance(needs, str) else list(needs or [])
                graph[jname] = needs_list
                for dep in needs_list:
                    if dep not in jobs:
                        errors.append(f"{wf}: job '{jname}' nem létező needs hivatkozás: '{dep}'")
            visiting, visited = set(), set()
            def _dfs(node):
                if node in visiting:
                    errors.append(f"{wf}: körkörös needs függőség: {node}")
                    return
                if node in visited:
                    return
                visiting.add(node)
                for dep in graph.get(node, []):
                    if dep in graph:
                        _dfs(dep)
                visiting.remove(node)
                visited.add(node)
            for jn in graph:
                _dfs(jn)

    # Beágyazott Python heredoc-ok (Linux <<'PY' / <<'EOF' + Windows @' ... '@) AST-ellenőrzése
    py_blocks = list(re.finditer(
        r"(?:python3(?:\s+-u)?\s+-\s+<<'(?P<t1>PY|EOF)'|cat\s+<<'(?P<t2>PY)'\s+>\s+/tmp/cachy_audit\.py)\n(.*?)\n\s+(?:PY|EOF)\b",
        txt, re.S,
    ))
    for idx, bm in enumerate(py_blocks, 1):
        try:
            ast.parse(textwrap.dedent(bm.group(3)))
        except SyntaxError as exc:
            errors.append(f"{wf}: beágyazott Python blokk #{idx} SyntaxError (sor {exc.lineno}): {exc.msg}")

    # GitHub Actions kifejezés-őr (védelem nem-Actions sablon-ütközések ellen)
    _gha_roots = ("github.", "inputs.", "runner.", "env.", "secrets.", "vars.", "matrix.", "needs.", "steps.", "jobs.", "strategy.", "hashFiles(", "format(", "toJSON(", "fromJSON(", "contains(", "startsWith(", "endsWith(", "join(", "always(", "success(", "failure(", "cancelled(")
    _gha_re = re.compile(r"\$" + r"\{\{(.*?)\}\}", re.S)
    for _em in _gha_re.finditer(txt):
        _expr = _em.group(1).strip()
        if not any(_expr.startswith(_r) for _r in _gha_roots):
            _eln = txt.count("\n", 0, _em.start()) + 1
            errors.append(f"{wf}:{_eln}: érvénytelen/nem-Actions GHA-kifejezés: {_expr!r}")

    _wpy_matches = list(re.finditer(
        r"(?m)^\s+- name: Live Cross-OS Python daemon[^\n]*\n\s+shell: pwsh\n\s+run: \|\n\s+\$ErrorActionPreference = [^\n]+\n\s+@'\n(.*?)\n\s+'@\s*\|\s*Set-Content -Path _win_cross_e2e\.py",
        txt, re.S,
    ))
    if "Set-Content -Path _win_cross_e2e.py" in txt and not _wpy_matches:
        errors.append(f"{wf}: Live Cross-OS Python daemon blokk jelen van, de az AST regex nem illett rá!")
    for m_wpy in _wpy_matches:
        try:
            ast.parse(textwrap.dedent(m_wpy.group(1)))
        except SyntaxError as exc:
            errors.append(f"{wf}: Windows Cross-OS Python blokk SyntaxError (sor {exc.lineno}): {exc.msg}")

if shutil.which("actionlint"):
    al = subprocess.run(["actionlint"], capture_output=True, text=True)
    if al.returncode != 0:
        errors.append(f"actionlint hiba:\n{al.stdout}{al.stderr}")

# 2. Gyors repo-szintaxis (scripts/*.sh, daemon/*.py, scripts/*.py, XML, PowerShell BOM) — 0 apt-get!
for sh in sorted(pathlib.Path("scripts").glob("*.sh")):
    if not (sh.stat().st_mode & 0o111):
        errors.append(f"{sh}: +x jogosultság hiányzik!")
    if b"\r\n" in sh.read_bytes():
        errors.append(f"{sh}: CRLF sortörés!")
    first = sh.read_text(encoding="utf-8", errors="ignore").splitlines()[:1]
    if first and "python" in first[0]:
        try:
            py_compile.compile(str(sh), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"{sh}: Python szintaxis hiba: {exc}")
    else:
        r = subprocess.run(["bash", "-n", str(sh)], capture_output=True, text=True)
        if r.returncode != 0:
            errors.append(f"{sh}: bash -n hiba: {r.stderr.strip()}")

for pyf in [pathlib.Path("daemon/symbiont-host-daemon.py"), pathlib.Path("scripts/qemu-launch.py"), *sorted(pathlib.Path("tests/ci").glob("*.py"))]:
    if pyf.is_file():
        try:
            py_compile.compile(str(pyf), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"{pyf}: Python szintaxis hiba: {exc}")

for xf in ("guest/autounattend.xml", "configs/symbiont-archived.xml"):
    p = pathlib.Path(xf)
    if p.is_file():
        try:
            ET.parse(p)
        except ET.ParseError as exc:
            errors.append(f"{xf}: XML parse hiba: {exc}")

ps1 = pathlib.Path("guest/guest-setup.ps1")
if ps1.is_file():
    b = ps1.read_bytes()
    if not b.startswith(b"\xef\xbb\xbf"):
        errors.append("guest/guest-setup.ps1: hiányzó UTF-8 BOM!")
    if shutil.which("pwsh"):
        r = subprocess.run(
            ["pwsh", "-NoProfile", "-Command", "$e=$null;[System.Management.Automation.Language.Parser]::ParseFile((Resolve-Path 'guest/guest-setup.ps1'),[ref]$null,[ref]$e)|Out-Null;if($e.Count -gt 0){$e|ForEach-Object{Write-Error $_};exit 1}"],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            errors.append(f"guest/guest-setup.ps1: PowerShell AST hiba: {r.stderr.strip()}")

if errors:
    for e in errors:
        print(f"::error::{e}")
    sys.exit(1)
print(f"OK [workflow-lint] {len(wf_files)} workflow YAML + beágyazott Python AST + repo szintaxis kapu zöld!")
