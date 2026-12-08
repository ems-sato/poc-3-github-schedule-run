#!/usr/bin/env python3
"""Turn extract reports (Renovate --report-type=file, or inventory_extract.py) into one Markdown inventory report.

Usage:
    python3 report_to_markdown.py my-app=my-app.json my-infra=my-infra.json -o dependency-inventory.md

    # one file per repo plus a README index, for the central repo:
    python3 report_to_markdown.py my-app=my-app.json --out-dir report/

Each argument is either a report path, or repo=path to set the repo name.

What it does:
- One table per repo: dependency, version, file, how it was found.
- Skips individual package managers (npm, poetry, pip_requirements, pipenv)
  except where they pin a runtime (e.g. the python constraint in pyproject.toml).
- Flags "Drift": the same dependency pinned to different versions in one repo.
- Flags "Unpinned": latest, *, or no version at all.
- Exits with an error if a report has no dependencies (fail loudly).
"""

import argparse
import json
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

# Managers that list individual packages (out of scope for the ticket)
PACKAGE_MANAGERS = {"npm", "poetry", "pip_requirements", "pipenv"}
# ...but keep these dependency names from them, because they pin a runtime
RUNTIME_NAMES = {"python", "node", "nodejs"}
UNPINNED_VALUES = {"", "*", "latest"}


def parse_arg(arg):
    if "=" in arg:
        repo, path = arg.split("=", 1)
    else:
        path = arg
        repo = Path(arg).stem.replace("-report", "")
    return repo, Path(path)


def load_deps(path):
    with path.open() as f:
        report = json.load(f)
    deps = []
    for repo_data in report.get("repositories", {}).values():
        for manager, files in (repo_data.get("packageFiles") or {}).items():
            for package_file in files or []:
                for dep in package_file.get("deps") or []:
                    name = dep.get("depName") or dep.get("packageName") or ""
                    if not name:
                        continue  # e.g. docker-compose services built locally, no image
                    if manager in PACKAGE_MANAGERS and name.lower() not in RUNTIME_NAMES:
                        continue
                    if manager == "terraform" and dep.get("depType") == "provider" and not dep.get("currentValue"):
                        continue  # provider {} blocks repeat required_providers
                    if str(dep.get("currentValue") or "").startswith("${"):
                        continue  # variable reference; the real value is found elsewhere
                    file_name = package_file.get("packageFile", "")
                    if dep.get("line"):  # PoC 2 extractor records line numbers
                        file_name += f"#L{dep['line']}"
                    deps.append({
                        "name": name,
                        "version": str(dep.get("currentValue") or ""),
                        "file": file_name,
                        "manager": manager,
                        "depType": dep.get("depType") or "",
                        "lastChanged": dep.get("lastChanged") or "",
                    })
    return deps


def is_unpinned(version):
    return version.strip().lower() in UNPINNED_VALUES


RANGE_CHARS = (">", "<", "~", "^", "=", "*", ",")
IMAGE_MANAGERS = {"dockerfile", "docker-compose"}


def is_range(version):
    return any(c in version for c in RANGE_CHARS)


def drift_key(d):
    # A Docker image called "python" is not the same thing as the Python runtime
    is_image = d["manager"] in IMAGE_MANAGERS and d["depType"] != "pip-install"
    return (d["name"], "image" if is_image else "pin")


def find_drift(deps):
    """Same dependency pinned to different exact versions. Ranges are ignored."""
    versions = defaultdict(set)
    for d in deps:
        v = d["version"]
        if not is_unpinned(v) and not is_range(v):
            versions[drift_key(d)].add(v)
    return {key for key, vs in versions.items() if len(vs) > 1}


def md_escape(text):
    return text.replace("|", "\\|")


def summarise(deps):
    """(drift, unpinned count, oldest pin, table lines) for one repo."""
    drift = find_drift(deps)
    unpinned = [d for d in deps if is_unpinned(d["version"])]
    dated = [d["lastChanged"] for d in deps if d["lastChanged"]]
    oldest = min(dated) if dated else ""
    has_dates = bool(dated)

    table = []
    if drift:
        table += ["**Drift:** " + ", ".join(sorted({name for name, _ in drift})), ""]
    if has_dates:
        table += ["| Dependency | Version | File | Last changed | Found by | Flag |",
                  "|---|---|---|---|---|---|"]
    else:
        table += ["| Dependency | Version | File | Found by | Flag |", "|---|---|---|---|---|"]
    for d in sorted(deps, key=lambda d: (d["name"].lower(), d["file"])):
        v = d["version"]
        if is_unpinned(v):
            flag = "Unpinned"
        elif drift_key(d) in drift and not is_range(v):
            flag = "Drift"
        else:
            flag = ""
        changed = f" {d['lastChanged']} |" if has_dates else ""
        table.append(
            f"| {md_escape(d['name'])} | {md_escape(d['version']) or '(none)'} "
            f"| {md_escape(d['file'])} |{changed} {d['manager']} | {flag} |"
        )
    return drift, len(unpinned), oldest, table


def render(repos):
    """One Markdown file with every repo (the -o option)."""
    lines = [
        "# Dependency inventory",
        "",
        f"Generated {date.today().isoformat()} from extract reports (Renovate or inventory_extract.py).",
        "",
        "| Repo | Dependencies | Drift | Unpinned | Oldest pin |",
        "|---|---|---|---|---|",
    ]
    sections = []
    for repo, deps in repos.items():
        drift, unpinned, oldest, table = summarise(deps)
        lines.append(f"| {repo} | {len(deps)} | {len(drift)} | {unpinned} | {oldest} |")
        sections += ["", f"## {repo}", ""] + table
    return "\n".join(lines + sections) + "\n"


def render_dir(repos):
    """{file name: Markdown} for the --out-dir option: one file per repo plus a README index.

    No run date in any file: it would change every month and make every PR look
    like a change. The PR and commit history record when each run happened.
    """
    index = [
        "# Dependency inventory",
        "",
        "One file per monitored repo. Updated by the monthly job; see the commit history for each run.",
        "",
        "| Repo | Dependencies | Drift | Unpinned | Oldest pin |",
        "|---|---|---|---|---|",
    ]
    files = {}
    for repo, deps in repos.items():
        drift, unpinned, oldest, table = summarise(deps)
        index.append(f"| [{repo}]({repo}.md) | {len(deps)} | {len(drift)} | {unpinned} | {oldest} |")
        body = [f"# {repo}", "", "Do not edit by hand: this file is overwritten by the monthly job.", ""]
        files[f"{repo}.md"] = "\n".join(body + table) + "\n"
    files["README.md"] = "\n".join(index) + "\n"
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("reports", nargs="+", help="report.json or repo=report.json")
    out = parser.add_mutually_exclusive_group()
    out.add_argument("-o", "--output", help="one Markdown file to write (default: print to screen)")
    out.add_argument("--out-dir", help="folder for one <repo>.md per repo plus a README.md index (no run date)")
    args = parser.parse_args()

    repos = {}
    for arg in args.reports:
        repo, path = parse_arg(arg)
        if not path.exists():
            sys.exit(f"File not found: {path}")
        deps = load_deps(path)
        if not deps:
            sys.exit(f"No dependencies found in {path}: check the Renovate run")
        repos[repo] = deps

    total = sum(len(d) for d in repos.values())
    if args.out_dir:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        for name, text in render_dir(repos).items():
            (out_dir / name).write_text(text)
        print(f"Wrote {total} dependencies across {len(repos)} repos to {out_dir}/", file=sys.stderr)
        return

    markdown = render(repos)
    if args.output:
        Path(args.output).write_text(markdown)
        print(f"Wrote {total} dependencies across {len(repos)} repos to {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(markdown)


if __name__ == "__main__":
    main()