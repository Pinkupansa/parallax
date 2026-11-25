#!/usr/bin/env python3
"""Parallax: a high-altitude overview of a research project, built from a YAML registry of leads.

Usage:
    python3 parallax.py serve [leads.yaml]              # open Parallax in the browser, editable (any browser)
    python3 parallax.py build [leads.yaml] [-o f.html]  # write a self-contained, read-only page
    python3 parallax.py check [leads.yaml] [--git] [--strict]   # validate; --git: guardrails vs. last commit

Registries written with the French schema (projet / pistes / statut …) are read transparently
and written back in French.

Dependency: PyYAML (python3 -m pip install --user pyyaml).
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import sys
import unicodedata
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover
    sys.exit("PyYAML is missing: python3 -m pip install --user pyyaml")

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / "template.html"
INIT_PAGE = HERE / "init.html"
HOME_PAGE = HERE / "home.html"
VERSION = "3.1"
NAME = "Parallax"
MD_EXT = (".md", ".markdown")

# ----------------------------------------------------------------------------- schema
# Canonical schema is English. French registries (schema 2.x) are translated on read
# and written back in French by the browser editor (same table, injected into the page).
SCHEMA_FR = {
    "keys": {
        "top": {"projet": "project", "statuts": "statuses", "pistes": "leads", "journal": "journal"},
        "project": {"titre": "title", "sortie": "output", "vues": "views", "echelles": "scales",
                    "responsable": "owner"},
        "status": {"libelle": "label", "couleur": "color", "actif": "active", "anneau": "ring"},
        "lead": {"titre": "title", "court": "short", "statut": "status", "valide": "validated",
                 "pourquoi": "why", "resume": "summary", "acquis": "established", "prochaine": "next",
                 "arret": "stop", "maj": "updated", "cree": "created", "assigne": "assignee",
                 "epingle": "pinned"},
        "todo": {"texte": "text", "fait": "done", "qui": "who"},
        "journal": {"piste": "lead", "texte": "text", "auteur": "author"},
    },
    "values": {
        "status": {"idee": "idea", "en-cours": "ongoing", "reussie": "done", "arretee": "stopped"},
        "type": {"piste": "lead"},
        "journal": {"resultat": "result", "abandon": "stop", "suppression": "deletion", "idee": "idea"},
        "views": {"apercu": "overview", "matrice": "matrix", "arbre": "tree", "todo": "tasks", "liste": "list"},
    },
}


def _ren(d, table):
    return {table.get(k, k): v for k, v in d.items()} if isinstance(d, dict) else d


def detect_lang(raw: dict) -> str:
    return "fr" if isinstance(raw, dict) and ("pistes" in raw or "projet" in raw) else "en"


def to_english(raw: dict) -> tuple[dict, str]:
    """Translate a registry (either schema) into the canonical English schema."""
    lang = detect_lang(raw)
    if lang == "en":
        return raw, lang
    K, V = SCHEMA_FR["keys"], SCHEMA_FR["values"]
    reg = _ren(raw, K["top"])
    if isinstance(reg.get("project"), dict):
        pr = _ren(reg["project"], K["project"])
        if isinstance(pr.get("views"), list):
            pr["views"] = [V["views"].get(v, v) for v in pr["views"]]
        reg["project"] = pr
    if isinstance(reg.get("statuses"), dict):
        reg["statuses"] = {V["status"].get(k, k): _ren(v, K["status"]) for k, v in reg["statuses"].items()}
    leads = []
    for p in reg.get("leads") or []:
        q = _ren(p, K["lead"])
        if isinstance(q, dict):
            if "status" in q:
                q["status"] = V["status"].get(q["status"], q["status"])
            if "type" in q:
                q["type"] = V["type"].get(q["type"], q["type"])
            if isinstance(q.get("todo"), list):
                q["todo"] = [_ren(t, K["todo"]) for t in q["todo"]]
        leads.append(q)
    if "leads" in reg:
        reg["leads"] = leads
    if isinstance(reg.get("journal"), list):
        js = []
        for e in reg["journal"]:
            f = _ren(e, K["journal"])
            if isinstance(f, dict) and "type" in f:
                f["type"] = V["journal"].get(f["type"], f["type"])
            js.append(f)
        reg["journal"] = js
    return reg, lang


def anchor_norm(s) -> str:
    """Canonical form of an anchor or heading (no accents, lower case, punctuation collapsed).
    Same rule as Reader.norm in template.html."""
    s = unicodedata.normalize("NFD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"[\W_]+", " ", s).strip()


def md_headings(text: str) -> list[str]:
    """Markdown headings (#, ##, …) outside code blocks."""
    out, code = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            code = not code
        elif not code:
            m = re.match(r"\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$", line)
            if m:
                out.append(m.group(1))
    return out


def split_doc(d: str) -> tuple[str, str]:
    """'path#anchor' -> (path, anchor). Anchor: heading text (.md) or page=N (PDF)."""
    path, _, anchor = d.partition("#")
    return path, anchor


DEFAULT_STATUSES = {  # four statuses: plum idea, ink-blue ongoing, green done, grey stopped
    "idea":    {"label": "Idea",    "color": "#8C5A8F", "active": True, "ring": True},
    "ongoing": {"label": "Ongoing", "color": "#2F4F8F", "active": True},
    "done":    {"label": "Done",    "color": "#4E7A3A", "active": False},
    "stopped": {"label": "Stopped", "color": "#C4C6CA", "active": False},
}
DEFAULT_SCALES = {
    "importance": {1: "Useful", 2: "Important", 3: "Decisive"},
    "chance": {1: "Low", 2: "Medium", 3: "High"},
    "effort": {"S": "A few hours", "M": "A few days", "L": "Weeks"},
}
JOURNAL_TYPES = {"result", "decision", "stop", "deletion", "idea", "note", "attempt"}
STAGES = ("active", "paused", "finished")
# Kind of support behind an 'established' item, written as a prefix: "[proof, AI-checked] The bound holds…"
EVIDENCE = ("proof", "proof, AI-checked", "proof, unchecked", "computer check", "numerical", "literature")
RE_EVIDENCE = re.compile(r"^\[(%s)\]\s*" % "|".join(re.escape(e) for e in sorted(EVIDENCE, key=len, reverse=True)))
KNOWN_FIELDS = {
    "id", "title", "short", "type", "parent", "status", "importance", "chance",
    "effort", "validated", "why", "summary", "established", "obstacle", "next",
    "stop", "docs", "tags", "updated", "created", "assignee", "todo", "pinned", "aliases",
}
RE_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")
RE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
RE_BULLET = re.compile(r"^- (?:\[(\d{4}-\d{2}-\d{2})\]\s*|(\d{4}-\d{2}-\d{2})\s*:\s*)?(.*)$")


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def err(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


def as_date(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()[:10]
    return str(v)


def read_inbox(path: Path) -> list[dict]:
    """Top-level bullets of INBOX.md; indented lines continue the bullet."""
    items: list[dict] = []
    if not path.exists():
        return items
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("- "):
            m = RE_BULLET.match(line)
            date = (m.group(1) or m.group(2)) if m else None
            items.append({"date": date, "text": (m.group(3) if m else line[2:]).strip()})
        elif items and line.startswith((" ", "\t")) and line.strip():
            items[-1]["text"] += "\n" + line.strip()
    return items


def validate(reg: dict, r: Report, base: Path | None = None) -> None:
    project = reg.get("project")
    if not isinstance(project, dict) or not project.get("title"):
        r.err("project.title is required")
    project = project if isinstance(project, dict) else {}
    if project.get("stage") is not None and project["stage"] not in STAGES:
        r.err(f"project.stage must be one of {' | '.join(STAGES)} (got {project['stage']!r})")
    labelled = bool(project.get("evidence"))
    leads = reg.get("leads")
    if leads is None:
        leads = []
    if not isinstance(leads, list):
        r.err("'leads' must be a list")
        return
    statuses = reg["_statuses"]
    ids: dict[str, dict] = {}
    for i, p in enumerate(leads):
        where = f"leads[{i}]"
        if not isinstance(p, dict):
            r.err(f"{where} is not a mapping")
            continue
        pid = p.get("id")
        if not pid or not isinstance(pid, str) or not RE_ID.match(pid):
            r.err(f"{where}: missing or invalid id (lower case, digits, dashes): {pid!r}")
            continue
        where = f"lead '{pid}'"
        if pid in ids:
            r.err(f"{where}: duplicate id")
        ids[pid] = p
        if not p.get("title"):
            r.err(f"{where}: missing title")
        kind = p.get("type", "lead")
        if kind not in ("lead", "theme"):
            r.err(f"{where}: unknown type {kind!r} (lead | theme)")
        if kind == "theme":
            continue
        st = p.get("status")
        if st not in statuses:
            r.err(f"{where}: unknown status {st!r} ({' | '.join(statuses)})")
        for field in ("importance", "chance"):  # optional priority ratings
            v = p.get(field)
            if v is not None and not (isinstance(v, int) and 1 <= v <= 3):
                r.err(f"{where}: {field} must be an integer 1..3 (got {v!r})")
        eff = p.get("effort")
        if eff is not None and eff not in ("S", "M", "L"):
            r.err(f"{where}: effort must be S, M or L (got {eff!r})")
        if st in ("idea", "ongoing") and not p.get("next"):
            r.warn(f"{where}: active lead without a 'next' action")
        if st in ("idea", "ongoing") and not p.get("stop"):
            r.warn(f"{where}: no stopping criterion ('stop')")
        if st == "stopped" and not (p.get("summary") or p.get("obstacle")):
            r.warn(f"{where}: stopped without a reason ('obstacle' or 'summary')")
        for field in ("established", "docs", "tags", "todo", "aliases"):
            if field in p and not isinstance(p[field], list):
                r.err(f"{where}: {field} must be a list")
        if labelled and isinstance(p.get("established"), list):
            for k, x in enumerate(p["established"]):
                if not (isinstance(x, str) and RE_EVIDENCE.match(x)):
                    r.warn(f"{where}: established[{k}] has no evidence label ([{'] ['.join(EVIDENCE)}])")
        for k, t in enumerate(p.get("todo") or [] if isinstance(p.get("todo"), list) else []):
            if not (isinstance(t, dict) and t.get("text")):
                r.err(f"{where}: todo[{k}] must be {{text: …, done: false}}")
            elif "who" in t and not isinstance(t["who"], str):
                r.err(f"{where}: todo[{k}].who must be a name (string)")
        if "pinned" in p and not isinstance(p["pinned"], bool):
            r.err(f"{where}: pinned must be true or false")
        if base is not None and isinstance(p.get("docs"), list):
            for d in p["docs"]:
                if not isinstance(d, str) or "://" in d:
                    continue
                path, anchor = split_doc(d)
                f = base / path
                if not f.exists():
                    r.warn(f"{where}: document not found {path!r}")
                elif anchor and path.lower().endswith(MD_EXT):
                    a = anchor_norm(anchor)
                    try:
                        heads = md_headings(f.read_text(encoding="utf-8"))
                    except (OSError, UnicodeDecodeError):
                        heads = []
                    if not any(a in anchor_norm(h) for h in heads):
                        r.warn(f"{where}: no heading of {path!r} contains '{anchor}'")
                elif anchor and path.lower().endswith(".pdf") and not re.fullmatch(r"page=\d+", anchor):
                    r.warn(f"{where}: PDF anchor must be page=N (got '{anchor}')")
        m = as_date(p.get("updated"))
        if m and not RE_DATE.match(m):
            r.err(f"{where}: updated must be YYYY-MM-DD (got {m!r})")
    for pid, p in ids.items():
        par = p.get("parent")
        if par is not None and par not in ids:
            r.err(f"lead '{pid}': unknown parent {par!r}")
    for pid in ids:  # cycles
        seen, cur = set(), pid
        while cur is not None and cur in ids:
            if cur in seen:
                r.err(f"parent cycle through '{pid}'")
                break
            seen.add(cur)
            cur = ids[cur].get("parent")
    deleted = {e.get("lead") for e in (reg.get("journal") or [])
               if isinstance(e, dict) and e.get("type") == "deletion"}
    for i, e in enumerate(reg.get("journal") or []):
        where = f"journal[{i}]"
        if not isinstance(e, dict):
            r.err(f"{where} is not a mapping")
            continue
        d = as_date(e.get("date"))
        if not d or not RE_DATE.match(d):
            r.err(f"{where}: date YYYY-MM-DD is required")
        if not e.get("text"):
            r.err(f"{where}: missing text")
        if e.get("lead") is not None and e["lead"] not in ids and e["lead"] not in deleted:
            r.err(f"{where}: unknown lead {e['lead']!r}")
        if e.get("type") is not None and e["type"] not in JOURNAL_TYPES:
            r.warn(f"{where}: type {e['type']!r} not in {sorted(JOURNAL_TYPES)}")


def normalize(reg: dict, base: Path, r: Report) -> dict:
    """reg: canonical (English) registry. Returns the data injected into the page."""
    project = dict(reg.get("project") or {})
    statuses = {k: dict(v) for k, v in DEFAULT_STATUSES.items()}
    for k, v in (reg.get("statuses") or {}).items():
        statuses.setdefault(k, {"label": k, "color": "#888888", "active": False}).update(v or {})
    scales = {k: dict(v) for k, v in DEFAULT_SCALES.items()}
    for k, v in (project.get("scales") or {}).items():
        scales.setdefault(k, {}).update(v or {})
    reg["_statuses"] = statuses

    validate(reg, r, base)

    leads = []
    for p in reg.get("leads") or []:
        if not isinstance(p, dict) or "id" not in p:
            continue
        q = {k: (as_date(v) if k in ("updated", "created") else v) for k, v in p.items()}
        q.setdefault("type", "lead")
        q.setdefault("validated", True)
        q["_extra"] = sorted(k for k in p if k not in KNOWN_FIELDS)
        leads.append(q)

    journal = []
    for e in reg.get("journal") or []:
        if isinstance(e, dict):
            e = dict(e)
            e["date"] = as_date(e.get("date"))
            journal.append(e)
    journal.sort(key=lambda e: e.get("date") or "", reverse=True)

    inbox = read_inbox(base / project.get("inbox", "INBOX.md"))

    return {
        "version": VERSION,
        "generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "project": {k: v for k, v in project.items() if k != "scales"},
        "statuses": statuses,
        "scales": {k: {str(kk): vv for kk, vv in v.items()} for k, v in scales.items()},
        "leads": leads,
        "journal": journal,
        "inbox": inbox,
        "warnings": r.warnings,
        "evidence": list(EVIDENCE),
        "_fields": sorted(KNOWN_FIELDS),
    }


def git_guardrails(source: Path, reg: dict, r: Report) -> None:
    """Compare with the last commit: no lead and no journal entry may disappear."""
    owner = (reg.get("project") or {}).get("owner") or "the human owner of the project"
    import subprocess
    try:
        top = subprocess.run(["git", "-C", str(source.parent), "rev-parse", "--show-toplevel"],
                             capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        r.warn("--git: not a git repository, guardrails skipped")
        return
    rel = source.resolve().relative_to(Path(top).resolve()).as_posix()
    res = subprocess.run(["git", "-C", top, "show", f"HEAD:{rel}"], capture_output=True, text=True)
    if res.returncode != 0:
        return  # registry not committed yet
    try:
        old = to_english(yaml.safe_load(res.stdout) or {})[0]
    except yaml.YAMLError:
        return
    def leads(x):
        return {p["id"]: p for p in (x.get("leads") or []) if isinstance(p, dict) and "id" in p}
    def entries(x):
        return {(as_date(e.get("date")), str(e.get("text"))) for e in (x.get("journal") or []) if isinstance(e, dict)}
    before, after = leads(old), leads(reg)
    traced = {e.get("lead") for e in (reg.get("journal") or [])
              if isinstance(e, dict) and e.get("type") == "deletion"}
    for pid in sorted(set(before) - set(after)):
        if pid in traced:
            r.warn(f"lead '{pid}' deleted (traced in the journal)")
        else:
            r.err(f"lead '{pid}' deleted: set its status to 'stopped' instead; a real deletion "
                  f"(duplicate, mistake) is done by {owner} with a journal entry of type 'deletion'")
    for d, t in sorted(entries(old) - entries(reg), key=lambda e: e[0] or ""):
        r.err(f"journal entry of {d} deleted or modified: the journal is append-only ({t[:60]!r})")
    for pid in sorted(set(before) & set(after)):
        if before[pid].get("validated") is False and after[pid].get("validated", True) is not False:
            r.warn(f"lead '{pid}': ratings validated — fine if done by {owner}; an agent never validates")


def analyse(source: Path, git: bool = False):
    """Read, translate, validate and normalize. Returns (registry, data, report); registry is None if unreadable."""
    r = Report()
    try:
        raw = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        r.err(f"unreadable YAML: {exc}")
        return None, None, r
    if not isinstance(raw, dict):
        r.err("the registry must be a YAML mapping")
        return None, None, r
    reg, lang = to_english(raw)
    data = normalize(reg, source.parent, r)
    data["registry"] = source.name
    data["lang"] = lang
    if git:
        git_guardrails(source, reg, r)
    return reg, data, r


def render_page(source: Path, reg: dict, data: dict, server: dict | None = None) -> str:
    base = source.parent
    exts = []
    for path in (reg.get("project") or {}).get("extensions") or []:
        f = base / path
        if f.exists():
            code = f.read_text(encoding="utf-8").replace("</script", "<\\/script")
            exts.append(f"<script>/* extension: {path} */\n{code}\n</script>")
        else:
            data.setdefault("warnings", []).append(f"extension not found: {path}")
    template = TEMPLATE.read_text(encoding="utf-8")
    # Markdown documents cited in 'docs': the built-in reader uses these copies when the page
    # is opened as a file (no server); with the server it reads the current file instead.
    texts, root = {}, base.resolve()
    for p in data.get("leads", []):
        for d in p.get("docs") or []:
            if not isinstance(d, str) or "://" in d:
                continue
            path = split_doc(d)[0]
            if path in texts or not path.lower().endswith(MD_EXT):
                continue
            f = (base / path).resolve()
            try:
                f.relative_to(root)
                texts[path] = f.read_text(encoding="utf-8")
            except (ValueError, OSError, UnicodeDecodeError):
                pass
    data["texts"] = texts
    data["schema"] = SCHEMA_FR
    def vendor(name):
        f = HERE / "vendor" / name
        return f.read_text(encoding="utf-8").replace("</script", "<\\/script") if f.exists() else ""
    jsyaml, marked = vendor("js-yaml.min.js"), vendor("marked.min.js")
    js = json.dumps(data, ensure_ascii=False, default=str).replace("</", "<\\/")
    srv = json.dumps(server or None).replace("</", "<\\/")
    title = str(data["project"].get("title", "Project")).replace("&", "&amp;").replace("<", "&lt;")
    return (template
            .replace("/*BEGIN_DATA*/null/*END_DATA*/", "/*BEGIN_DATA*/" + js + "/*END_DATA*/")
            .replace("/*__SERVER__*/null", srv)
            .replace("/*__JSYAML__*/", jsyaml)
            .replace("/*__MARKED__*/", marked)
            .replace("/*__FONTS__*/", font_faces())
            .replace("<!--__EXTENSIONS__-->", "\n".join(exts))
            .replace("__TITLE__", f"{title} — {NAME}"))


FONTS = [  # Mona Sans (SIL OFL 1.1), latin subset, embedded so every machine renders the same
    ("mona-sans-latin-400-normal.woff2", "400", "normal"),
    ("mona-sans-latin-400-italic.woff2", "400", "italic"),
    ("mona-sans-latin-600-normal.woff2", "600", "normal"),
    ("mona-sans-latin-700-normal.woff2", "700", "normal"),
]


def font_faces() -> str:
    out = []
    for name, weight, style in FONTS:
        f = HERE / "vendor" / "fonts" / name
        if f.exists():
            b64 = base64.b64encode(f.read_bytes()).decode("ascii")
            out.append('@font-face{font-family:"Mona Sans";font-style:%s;font-weight:%s;font-display:swap;'
                       'src:url(data:font/woff2;base64,%s) format("woff2")}' % (style, weight, b64))
    return "\n".join(out)


def show(r: Report) -> None:
    for w in r.warnings:
        print(f"warning: {w}", file=sys.stderr)
    for e in r.errors:
        print(f"ERROR: {e}", file=sys.stderr)


def build(source: Path, output: Path | None, check_only: bool, strict: bool, git: bool = False, quiet: bool = False) -> int:
    reg, data, r = analyse(source, git)
    if not quiet:
        show(r)
    if r.errors or (strict and r.warnings):
        if not quiet:
            print(f"{len(r.errors)} error(s), {len(r.warnings)} warning(s): nothing written.", file=sys.stderr)
        return 1
    n = sum(1 for p in data["leads"] if p["type"] == "lead")
    if check_only:
        if not quiet:
            print(f"OK: {n} leads, {len(data['journal'])} journal entries, "
                  f"{len(data['inbox'])} ideas to triage, {len(r.warnings)} warning(s).")
        return 0
    page = render_page(source, reg, data)
    output = output or source.parent / data["project"].get("output", "parallax.html")
    output.write_text(page, encoding="utf-8")
    if not quiet:
        print(f"Wrote {output}: {n} leads, {len(data['inbox'])} ideas to triage, {len(r.warnings)} warning(s).")
    return 0


# ============================================================================ project creation
AGENTS_SECTION = """
## Research registry (Parallax)

The research leads of this project are kept in `{registry}`, raw ideas in `INBOX.md`.
Follow `{skill}`: schema, rules and rituals (`open`, `idea`, `triage`, `close`, `review`).
Record what you try in the journal as you work (entries of type `attempt`).
After every change to the registry, run `{check}`.
"""

HOOK = """#!/bin/sh
# Parallax guardrail: the registry must stay valid; no lead or journal entry may disappear.
top=$(git rev-parse --show-toplevel) || exit 1
cd "$top" || exit 1
if git diff --cached --name-only | grep -Eq '^({registry_re}|INBOX\\.md)$'; then
  PY=$(command -v python3 || command -v python)
  "$PY" {module}/parallax.py check {registry} --git || {{ echo "Commit refused: fix {registry} (see above)."; exit 1; }}
fi
exit 0
"""


def _git(base: Path, *args):
    import subprocess
    try:
        return subprocess.run(["git", "-C", str(base), *args], capture_output=True, text=True)
    except OSError:
        return None


def module_location(base: Path):
    """Path of this module relative to the project, or None if Parallax lives outside it."""
    try:
        return HERE.relative_to(base.resolve()).as_posix()
    except ValueError:
        return None


def project_context(base: Path, registry: str) -> dict:
    g = _git(base, "rev-parse", "--is-inside-work-tree")
    name = _git(base, "config", "user.name")
    name = name.stdout.strip() if name and name.returncode == 0 else ""
    return {"folder": str(base.resolve()), "registry": registry,
            "git": bool(g and g.returncode == 0), "inside": module_location(base) is not None,
            "owner": name}


def slugify(t: str) -> str:
    t = unicodedata.normalize("NFD", t)
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")[:40] or "theme"


def install_agents(base: Path, registry: str = "leads.yaml") -> list[str]:
    """Tell the project's agents about Parallax: a section in AGENTS.md, imported by CLAUDE.md.
    Nothing existing is rewritten; text is only appended. Safe to run again (it refreshes the copied guide)."""
    base = base.resolve()
    done = []
    rel = module_location(base)
    if rel is not None:
        skill, check = f"{rel}/SKILL.md", f"python3 {rel}/parallax.py check {registry} --git"
    else:
        (base / ".parallax").mkdir(exist_ok=True)
        copy, src = base / ".parallax" / "SKILL.md", (HERE / "SKILL.md").read_text(encoding="utf-8")
        if not copy.exists() or copy.read_text(encoding="utf-8") != src:
            done.append("copied SKILL.md to .parallax/" if not copy.exists() else "refreshed .parallax/SKILL.md")
            copy.write_text(src, encoding="utf-8")
        skill, check = ".parallax/SKILL.md", f"python3 {HERE}/parallax.py check {registry} --git"
    agents_md = base / "AGENTS.md"
    section = AGENTS_SECTION.format(registry=registry, skill=skill, check=check)
    if agents_md.exists():
        if "Research registry (Parallax)" in agents_md.read_text(encoding="utf-8"):
            done.append("AGENTS.md already has a Parallax section (left as it is)")
        else:
            agents_md.write_text(agents_md.read_text(encoding="utf-8").rstrip("\n") + "\n" + section, encoding="utf-8")
            done.append("added a Parallax section to AGENTS.md")
    else:
        agents_md.write_text("# Instructions for agents\n" + section, encoding="utf-8")
        done.append("created AGENTS.md")
    claude_md = base / "CLAUDE.md"
    if not claude_md.exists():
        claude_md.write_text("@AGENTS.md\n", encoding="utf-8")
        done.append("created CLAUDE.md (imports AGENTS.md)")
    elif "AGENTS.md" not in claude_md.read_text(encoding="utf-8"):
        claude_md.write_text(claude_md.read_text(encoding="utf-8").rstrip("\n") + "\n\n@AGENTS.md\n", encoding="utf-8")
        done.append("CLAUDE.md now imports AGENTS.md")
    return done


def create_project(base: Path, registry: str = "leads.yaml", title: str = "", description: str = "",
                   owner: str = "", theme: str = "", agents: bool = False, hook: bool = False,
                   launcher: bool = False) -> list[str]:
    """Create the registry (+ INBOX.md, optional agent instructions, hook, launcher). Returns what was done."""
    base = base.resolve()
    reg_path = base / registry
    if reg_path.exists():
        raise FileExistsError(f"{registry} already exists")
    title, owner = title.strip(), owner.strip()
    if not title:
        raise ValueError("a project title is required")
    done = []
    today = dt.date.today().isoformat()
    project = {"title": title}
    if description.strip():
        project["description"] = description.strip()
    if owner:
        project["owner"] = owner
    doc = {"project": project, "leads": []}
    if theme.strip():
        doc["leads"].append({"id": slugify(theme), "type": "theme", "title": theme.strip()})
    doc["journal"] = [{"date": today, "type": "decision", "author": owner or "human", "text": "Project created with Parallax."}]
    reg_path.write_text("# Research leads — edited by hand, by agents, or from Parallax.\n"
                        + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=1000), encoding="utf-8")
    done.append(f"created {registry}")
    inbox = base / "INBOX.md"
    if not inbox.exists():
        inbox.write_text("# Inbox — ideas to triage\n\nOne idea per \"- \" bullet; they are triaged into leads later.\n\n", encoding="utf-8")
        done.append("created INBOX.md")

    rel = module_location(base)
    if agents:
        done += install_agents(base, registry)

    if hook:
        g = _git(base, "rev-parse", "--is-inside-work-tree")
        hook_path = base / ".githooks" / "pre-commit"
        if not (g and g.returncode == 0):
            done.append("hook skipped: not a git repository")
        elif rel is None:
            done.append("hook skipped: Parallax is not inside the project (collaborators could not run it)")
        elif hook_path.exists():
            done.append("hook skipped: .githooks/pre-commit already exists")
        else:
            hook_path.parent.mkdir(exist_ok=True)
            hook_path.write_text(HOOK.format(module=rel, registry=registry, registry_re=re.escape(registry)), encoding="utf-8")
            hook_path.chmod(0o755)
            cur = _git(base, "config", "core.hooksPath")
            cur = cur.stdout.strip() if cur and cur.returncode == 0 else ""
            if cur in ("", ".githooks"):
                _git(base, "config", "core.hooksPath", ".githooks")
                done.append("added .githooks/pre-commit (enabled)")
            else:
                done.append(f"added .githooks/pre-commit (not enabled: core.hooksPath is {cur})")

    if launcher:
        cmd = base / "Parallax.command"
        if cmd.exists():
            done.append("launcher skipped: Parallax.command already exists")
        else:
            target = f"{rel}/parallax.py" if rel is not None else str(HERE / "parallax.py")
            cmd.write_text(f'#!/bin/sh\n# Double-click (macOS): opens Parallax. Closing this window stops it.\n'
                           f'cd "$(dirname "$0")" || exit 1\nexec python3 "{target}" serve {registry}\n', encoding="utf-8")
            cmd.chmod(0o755)
            done.append("created Parallax.command")
    return done


# ============================================================================ project list
def hub_dir() -> Path:
    return Path(os.environ.get("PARALLAX_HOME") or (Path.home() / ".parallax"))


def hub_file() -> Path:
    return hub_dir() / "projects.yaml"


def hub_read() -> list[Path]:
    try:
        d = yaml.safe_load(hub_file().read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return []
    out = []
    for x in (d.get("projects") if isinstance(d, dict) else None) or []:
        p = x.get("path") if isinstance(x, dict) else x
        if isinstance(p, str) and p.strip():
            out.append(Path(p).expanduser())
    return out


def hub_write(paths: list[Path]) -> None:
    hub_dir().mkdir(parents=True, exist_ok=True)
    text = ("# Projects shown by `parallax.py serve --all`. One folder (or registry file) per line.\n"
            + yaml.safe_dump({"projects": [str(p) for p in paths]}, sort_keys=False, allow_unicode=True, width=1000))
    tmp = hub_file().with_name(".projects.yaml.tmp")
    try:
        tmp.unlink(missing_ok=True)
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, hub_file())
    except PermissionError:  # some sandboxes allow creating a file but not renaming or deleting one
        for f in (tmp, hub_file()):
            try:
                f.unlink(missing_ok=True)
            except PermissionError:
                pass
        hub_file().write_text(text, encoding="utf-8")


def registry_of(p: Path) -> Path:
    """A list entry is a folder (its leads.yaml / pistes.yaml) or a registry file."""
    p = p.expanduser()
    if p.suffix in (".yaml", ".yml") and not p.is_dir():
        return p.resolve()
    for name in ("leads.yaml", "pistes.yaml"):
        if (p / name).exists():
            return (p / name).resolve()
    return (p / "leads.yaml").resolve()


def hub_add(folder: Path) -> str:
    folder = folder.expanduser().resolve()
    if not (folder.is_dir() or folder.is_file()):
        raise ValueError(f"not found: {folder}")
    cur = hub_read()
    if registry_of(folder) in [registry_of(p) for p in cur]:
        return f"already listed: {folder}"
    hub_write(cur + [folder])
    return f"added {folder}"


def hub_remove(folder: Path) -> str:
    target = registry_of(folder)
    cur = hub_read()
    keep = [p for p in cur if registry_of(p) != target]
    if len(keep) == len(cur):
        return f"not listed: {folder}"
    hub_write(keep)
    return f"removed {folder} (its files are untouched)"


# ============================================================================ local server
class Proj:
    def __init__(self, slug: str, source: Path):
        self.slug, self.source, self.base = slug, source, source.parent

    def reg(self) -> dict:
        try:
            return to_english(yaml.safe_load(self.source.read_text(encoding="utf-8")) or {})[0]
        except Exception:
            return {}

    def writable(self) -> dict:
        reg = self.reg()
        inbox = str((reg.get("project") or {}).get("inbox", "INBOX.md"))
        return {self.source.name: self.source, inbox: self.base / inbox}

    def git(self, *args):
        import subprocess
        return subprocess.run(["git", "-C", str(self.base), *args], capture_output=True, text=True)

    def git_state(self) -> dict:
        try:
            if self.git("rev-parse", "--is-inside-work-tree").returncode != 0:
                return {"git": False}
        except OSError:
            return {"git": False}
        names = list(self.writable())
        st = self.git("status", "--porcelain", "--", *names).stdout.splitlines()
        other = [l for l in self.git("status", "--porcelain").stdout.splitlines() if l[3:] not in names]
        br = self.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        last = self.git("log", "-1", "--format=%h %s (%cr)").stdout.strip()
        return {"git": True, "branch": br, "modified": [l[3:] for l in st], "other": len(other), "last": last}


def mtime_of(p: Path):
    return str(p.stat().st_mtime_ns) if p.exists() else None


def project_summary(pr: Proj) -> dict:
    """What the home page shows for one project."""
    out = {"slug": pr.slug, "folder": str(pr.base), "registry": pr.source.name}
    if not pr.base.is_dir():
        return dict(out, state="missing", title=pr.base.name, message="This folder does not exist any more.")
    if not pr.source.exists():
        return dict(out, state="empty", title=pr.base.name, message=f"No {pr.source.name} here yet.")
    reg, data, r = analyse(pr.source)
    if reg is None:
        return dict(out, state="error", title=pr.base.name, message="; ".join(r.errors))
    p = data["project"]
    owner = str(p.get("owner") or "")
    leads = [x for x in data["leads"] if x["type"] == "lead"]
    counts = {k: sum(1 for x in leads if x.get("status") == k) for k in data["statuses"]}
    todo_me = todo_agents = 0
    for x in leads:
        for t in x.get("todo") or []:
            if isinstance(t, dict) and not t.get("done"):
                if owner and str(t.get("who") or "") == owner:
                    todo_me += 1
                else:
                    todo_agents += 1
    dates = [e.get("date") for e in data["journal"] if e.get("date")] + [x.get("updated") for x in leads if x.get("updated")]
    titles = {x["id"]: x.get("short") or x.get("title") for x in data["leads"]}
    return dict(out, state="ok", title=p.get("title"), description=p.get("description"), question=p.get("question"),
                stage=p.get("stage"), frontier=p.get("frontier"), owner=owner,
                statuses={k: {"label": v.get("label"), "color": v.get("color"), "active": bool(v.get("active")), "n": counts[k]}
                          for k, v in data["statuses"].items()},
                leads=len(leads), todo_me=todo_me, todo_agents=todo_agents,
                inbox=len(data["inbox"]),
                last=max(dates) if dates else None,
                recent=[{"date": e.get("date"), "type": e.get("type"), "text": e.get("text"),
                         "lead": titles.get(e.get("lead"))} for e in data["journal"][:3]],
                errors=len(r.errors), warnings=len(r.warnings))


def serve(sources: list[Path], port: int, open_browser: bool, hub: bool = False) -> int:
    import http.server
    import mimetypes
    import secrets
    import threading
    import urllib.parse
    import webbrowser

    token = secrets.token_urlsafe(24)
    lock = threading.Lock()
    fixed = [s.resolve() for s in sources]
    cache: dict[str, tuple] = {}

    def projects() -> dict:
        """slug -> Proj. In hub mode the list is re-read from disk, so `add` shows up without a restart."""
        srcs = [registry_of(p) for p in hub_read()] if hub else fixed
        out: dict[str, Proj] = {}
        for s in srcs:
            base = slugify(s.parent.name) or "project"
            slug, k = base, 2
            while slug in out:
                slug, k = f"{base}-{k}", k + 1
            out[slug] = Proj(slug, s)
        return out

    def summary(pr: Proj) -> dict:
        key = tuple(mtime_of(f) for f in pr.writable().values()) + (str(pr.source),)
        hit = cache.get(pr.slug)
        if hit and hit[0] == key:
            s = dict(hit[1])
        else:
            try:
                s = project_summary(pr)
            except Exception as exc:  # a broken project must not break the home page
                s = {"slug": pr.slug, "folder": str(pr.base), "state": "error", "title": pr.base.name, "message": str(exc)}
            cache[pr.slug] = (key, s)
            s = dict(s)
        return s

    class H(http.server.BaseHTTPRequestHandler):
        server_version = "Parallax"

        def log_message(self, fmt, *args):  # quiet
            pass

        def _host_ok(self) -> bool:
            h = self.headers.get("Host", "")
            return h in (f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}")

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8")

        def _html(self, code: int, page: str):
            self._send(code, page.encode("utf-8"), "text/html; charset=utf-8")

        def _redirect(self, to: str):
            self.send_response(302)
            self.send_header("Location", to)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _guard(self, api: bool) -> bool:
            if not self._host_ok():
                self._json(403, {"error": "host refused"})
                return False
            if api and self.headers.get("X-Parallax-Token") != token:
                self._json(403, {"error": "missing or invalid token"})
                return False
            return True

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 5_000_000:
                raise ValueError("request too large")
            d = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            if not isinstance(d, dict):
                raise ValueError("a JSON object is expected")
            return d

        def _route(self):
            """-> (project or None, path inside the project or the top-level path, query)."""
            u = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(u.path)
            if path.startswith("/p/"):
                slug, _, rest = path[3:].partition("/")
                return projects().get(slug), slug, "/" + rest, u, ("/" in path[3:])
            return None, None, path, u, True

        # ------------------------------------------------------------------ GET
        def do_GET(self):
            pr, slug, path, u, slash = self._route()
            if slug is None:
                return self._get_top(path)
            if pr is None:
                if self._guard(False):
                    self._html(404, "<h1>Parallax</h1><p>Unknown project. <a href='/'>All projects</a></p>")
                return
            if not slash:
                return self._redirect(f"/p/{slug}/") if self._guard(False) else None
            source, base = pr.source, pr.base
            if path in ("/", "/index.html"):
                if not self._guard(False):
                    return
                if not source.exists():  # no registry yet: project creation page
                    ctx = project_context(base, source.name)
                    ctx.update(token=token, home=hub or len(projects()) > 1)
                    page = INIT_PAGE.read_text(encoding="utf-8").replace(
                        "/*__CONTEXT__*/null", json.dumps(ctx, ensure_ascii=False).replace("</", "<\\/")).replace(
                        "/*__FONTS__*/", font_faces())
                    return self._html(200, page)
                reg, data, r = analyse(source)
                if reg is None:
                    return self._html(500, "<h1>Parallax</h1><p>Unreadable registry:</p><pre>"
                                      + "\n".join(r.errors).replace("<", "&lt;") + "</pre>")
                data["warnings"] = r.warnings + [f"ERROR: {e}" for e in r.errors]
                others = [{"slug": q.slug, "title": (summary(q).get("title") or q.slug)} for q in projects().values()]
                page = render_page(source, reg, data, {"token": token, "base": f"/p/{slug}", "slug": slug,
                                                       "home": hub or len(others) > 1, "projects": others})
                return self._html(200, page)
            if path == "/api/file":
                if not self._guard(True):
                    return
                name = urllib.parse.parse_qs(u.query).get("name", [""])[0]
                f = pr.writable().get(name)
                if f is None:
                    return self._json(403, {"error": f"file not writable: {name}"})
                if not f.exists():
                    return self._json(200, {"missing": True})
                return self._json(200, {"text": f.read_text(encoding="utf-8"), "mtime": mtime_of(f)})
            if path == "/api/status":
                return self._json(200, pr.git_state()) if self._guard(True) else None
            if path == "/api/version":
                if not self._guard(True):
                    return
                return self._json(200, {"files": {n: mtime_of(f) for n, f in pr.writable().items()}})
            if path.startswith("/api/"):
                return self._json(404, {"error": "not found"}) if self._guard(True) else None
            # project files (read-only): notes, PDFs, code…
            if not self._guard(False):
                return
            f = (base / path.lstrip("/")).resolve()
            root = base.resolve()
            if root not in f.parents or ".git" in f.relative_to(root).parts or not f.is_file():
                return self._json(404, {"error": "not found"})
            ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            if f.suffix in (".md", ".yaml", ".yml", ".py", ".cpp", ".txt", ".js", ".tex", ".json", ".jsonl", ".log", ".csv", ".sh"):
                ctype = "text/plain; charset=utf-8"
            return self._send(200, f.read_bytes(), ctype)

        def _get_top(self, path: str):
            if path in ("/", "/index.html"):
                if not self._guard(False):
                    return
                ps = projects()
                if not hub and len(ps) == 1:
                    return self._redirect(f"/p/{next(iter(ps))}/")
                page = (HOME_PAGE.read_text(encoding="utf-8")
                        .replace("/*__CONTEXT__*/null", json.dumps({"token": token, "hub": hub, "list": str(hub_file())}).replace("</", "<\\/"))
                        .replace("/*__FONTS__*/", font_faces()))
                return self._html(200, page)
            if path == "/api/projects":
                if not self._guard(True):
                    return
                return self._json(200, {"projects": [summary(p) for p in projects().values()], "hub": hub})
            return self._json(404, {"error": "not found"}) if self._guard(False) else None

        # ------------------------------------------------------------------ PUT
        def do_PUT(self):
            pr, slug, path, u, _ = self._route()
            if pr is None or path != "/api/file":
                return self._json(404, {"error": "not found"}) if self._guard(True) else None
            if not self._guard(True):
                return
            try:
                d = self._body()
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            source, base = pr.source, pr.base
            name, text = d.get("name"), d.get("text")
            f = pr.writable().get(name)
            if f is None or not isinstance(text, str):
                return self._json(403, {"error": f"file not writable: {name}"})
            with lock:
                if d.get("mtime") != mtime_of(f):
                    return self._json(409, {"error": "changed on disk since it was loaded", "mtime": mtime_of(f)})
                r = Report()
                if f == source:
                    try:
                        reg = to_english(yaml.safe_load(text) or {})[0]
                        normalize(reg, base, r)
                        git_guardrails(source, reg, r)
                    except yaml.YAMLError as exc:
                        r.err(f"unreadable YAML: {exc}")
                if r.errors:
                    return self._json(422, {"errors": r.errors})
                tmp = f.with_name(f".{f.name}.parallax-tmp")
                tmp.write_text(text, encoding="utf-8")
                os.replace(tmp, f)
                new = mtime_of(f)
            try:  # static snapshot, for reading without the server
                build(source, None, False, False, quiet=True)
            except Exception:
                pass
            return self._json(200, {"mtime": new})

        # ------------------------------------------------------------------ POST
        def do_POST(self):
            pr, slug, path, u, _ = self._route()
            if not self._guard(True):
                return
            try:
                d = self._body()
            except ValueError as exc:
                return self._json(400, {"error": str(exc)})
            if slug is None:
                if not hub or path not in ("/api/projects", "/api/projects/remove"):
                    return self._json(404, {"error": "not found"})
                try:
                    if path == "/api/projects":
                        folder = Path(str(d.get("path") or "").strip()).expanduser()
                        if not str(d.get("path") or "").strip() or not folder.is_dir():
                            return self._json(422, {"error": "this folder does not exist"})
                        msg = hub_add(folder)
                    else:
                        target = projects().get(str(d.get("slug") or ""))
                        if target is None:
                            return self._json(404, {"error": "unknown project"})
                        msg = hub_remove(target.source)
                except (OSError, ValueError) as exc:
                    return self._json(422, {"error": str(exc)})
                return self._json(200, {"ok": True, "message": msg})
            if pr is None:
                return self._json(404, {"error": "unknown project"})
            source, base = pr.source, pr.base
            if path == "/api/init":
                try:
                    with lock:
                        done = create_project(base, source.name, str(d.get("title") or ""), str(d.get("description") or ""),
                                              str(d.get("owner") or ""), str(d.get("theme") or ""),
                                              bool(d.get("agents")), bool(d.get("hook")), bool(d.get("launcher")))
                except FileExistsError as exc:
                    return self._json(409, {"error": str(exc)})
                except ValueError as exc:
                    return self._json(422, {"error": str(exc)})
                return self._json(200, {"ok": True, "done": done})
            if path != "/api/commit":
                return self._json(404, {"error": "not found"})
            msg = str(d.get("message") or "").strip() or "Changes from Parallax"
            names = [n for n, f in pr.writable().items() if f.exists()]
            with lock:
                a = pr.git("add", "--", *names)
                if a.returncode != 0:
                    return self._json(500, {"ok": False, "output": a.stderr})
                if pr.git("diff", "--cached", "--quiet").returncode == 0:
                    return self._json(200, {"ok": True, "nothing": True, "state": pr.git_state()})
                c = pr.git("commit", "-m", msg, "-m", "Agent: human (Parallax)")
            return self._json(200 if c.returncode == 0 else 422,
                              {"ok": c.returncode == 0, "output": (c.stdout + c.stderr).strip(), "state": pr.git_state()})

    srv = None
    for p in range(port, port + 20):
        try:
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", p), H)
            break
        except OSError:
            continue
    if srv is None:
        print(f"No free port between {port} and {port + 19}.", file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{srv.server_port}/"
    ps = projects()
    if hub:
        print(f"{NAME} — {len(ps)} project(s) from {hub_file()} — {url}")
    else:
        print(f"{NAME} — {', '.join(str(p.source.name) for p in ps.values())} — {url}")
        for p in ps.values():
            if not p.source.exists():
                print(f"No {p.source.name} in {p.base} yet: the page offers to create the project.")
    print("Close this window (or press Ctrl-C) to stop Parallax.")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nParallax stopped.")
    return 0


def default_registry() -> Path:
    for name in ("leads.yaml", "pistes.yaml"):
        if Path(name).exists():
            return Path(name)
    return Path("leads.yaml")


def main() -> None:
    argv = sys.argv[1:]
    if argv and argv[0].endswith((".yaml", ".yml")):  # legacy form: parallax.py leads.yaml [--check]
        argv = ["check" if "--check" in argv else "build"] + [a for a in argv if a != "--check"]
    ap = argparse.ArgumentParser(prog="parallax", description="Parallax: a high-altitude overview of research projects.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="open Parallax in the browser (editable)")
    s.add_argument("registry", type=Path, nargs="*", help="registry files or project folders (default: the current folder)")
    s.add_argument("--all", action="store_true", help="every project of the list (see: add, list)")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--no-open", action="store_true", help="do not open the browser")
    b = sub.add_parser("build", help="write a self-contained, read-only page")
    b.add_argument("registry", type=Path, nargs="?")
    b.add_argument("-o", "--output", type=Path)
    b.add_argument("--git", action="store_true")
    b.add_argument("--strict", action="store_true")
    i = sub.add_parser("init", help="create a new project (registry and inbox) in a folder")
    i.add_argument("folder", type=Path, nargs="?", default=Path("."))
    i.add_argument("--title", required=True)
    i.add_argument("--description", default="")
    i.add_argument("--owner", default="", help="initials of the human in charge")
    i.add_argument("--theme", default="", help="a first theme (optional)")
    i.add_argument("--registry", default="leads.yaml")
    i.add_argument("--agents", action="store_true", help="add agent instructions (AGENTS.md, CLAUDE.md)")
    i.add_argument("--hook", action="store_true", help="add a git pre-commit guardrail")
    i.add_argument("--launcher", action="store_true", help="add a macOS double-click launcher")
    c = sub.add_parser("check", help="validate the registry")
    c.add_argument("registry", type=Path, nargs="?")
    c.add_argument("--git", action="store_true", help="guardrails against the last commit")
    c.add_argument("--strict", action="store_true")
    ad = sub.add_parser("add", help="add a project folder to the list shown by `serve --all`")
    ad.add_argument("folder", type=Path, nargs="+")
    ad.add_argument("--agents", action="store_true", help="also add the agent instructions (AGENTS.md, CLAUDE.md)")
    rm = sub.add_parser("remove", help="remove a project from the list (its files are untouched)")
    rm.add_argument("folder", type=Path, nargs="+")
    sub.add_parser("list", help="show the list of projects")
    ag = sub.add_parser("agents", help="add or refresh the agent instructions of an existing project")
    ag.add_argument("folder", type=Path, nargs="?", default=Path("."))
    a = ap.parse_args(argv)
    if a.cmd == "init":
        try:
            done = create_project(a.folder, a.registry, a.title, a.description, a.owner, a.theme, a.agents, a.hook, a.launcher)
        except (FileExistsError, ValueError) as exc:
            sys.exit(f"init: {exc}")
        print("\n".join(f"- {x}" for x in done))
        print(f"Next: python3 {Path(sys.argv[0]).as_posix()} serve {(a.folder / a.registry).as_posix()}")
        sys.exit(0)
    if a.cmd in ("add", "remove"):
        for f in a.folder:
            try:
                print(hub_add(f) if a.cmd == "add" else hub_remove(f))
                if a.cmd == "add" and a.agents:
                    print("\n".join(f"- {x}" for x in install_agents(registry_of(f).parent, registry_of(f).name)))
            except ValueError as exc:
                sys.exit(f"{a.cmd}: {exc}")
        sys.exit(0)
    if a.cmd == "list":
        ps = hub_read()
        print(f"{hub_file()}: {len(ps)} project(s)")
        for p in ps:
            r = registry_of(p)
            print(f"- {r.parent}  ({r.name}{'' if r.exists() else ', not created yet'})")
        sys.exit(0)
    if a.cmd == "agents":
        r = registry_of(a.folder)
        print("\n".join(f"- {x}" for x in install_agents(r.parent, r.name)))
        sys.exit(0)
    if a.cmd == "serve":
        hub = a.all or (not a.registry and not default_registry().exists() and bool(hub_read()))
        srcs = [] if hub else ([registry_of(p) for p in a.registry] or [default_registry()])
        sys.exit(serve(srcs, a.port, not a.no_open, hub))
    reg = a.registry or default_registry()
    if a.cmd == "build":
        sys.exit(build(reg, a.output, False, a.strict, a.git))
    sys.exit(build(reg, None, True, a.strict, a.git))


if __name__ == "__main__":
    main()
