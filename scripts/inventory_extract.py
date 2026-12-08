#!/usr/bin/env python3
"""Build a dependency inventory of pinned versions by reading a repo directly.

Reads a cloned repo directly and lists every pinned version it can find.
Writes JSON in the same shape as a Renovate extract report, so
report_to_markdown.py works on either. Each dependency also carries its line number.

Usage:
    python3 inventory_extract.py ../my-app -o my-app.json

Standard library only (no PyYAML / HCL parser), Python 3.9+.
Each dependency also gets lastChanged / lastCommit from git blame: the date
and commit that last touched that line, i.e. when it was last bumped. Needs
full git history (not a --depth 1 clone). Use --no-dates to skip it.

Exits with an error if nothing is found (fail loudly).
"""

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from collections import defaultdict
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", ".terraform", ".venv", "venv", "__pycache__"}
SHA = re.compile(r"^[0-9a-f]{40}$")

# ---------------------------------------------------------------- helpers


def dep(name, value, line, dep_type="", digest=""):
    return {"depName": name, "currentValue": value, "currentDigest": digest,
            "depType": dep_type, "line": line}


def split_image(ref):
    """python:3.14-slim@sha256:abc -> (python, 3.14-slim, sha256:abc)."""
    digest = ""
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    name, tag = ref, ""
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:  # a ':' before the last '/' is a registry port, not a tag
        name, tag = ref.rsplit(":", 1)
    return name, tag, digest


PIP_TOOL = re.compile(r"pip install\s+(?:(?:-U|--upgrade)\s+)?[\"']?(poetry|pipenv)(?:==([\w.]+))?")


def pip_tools(lines):
    """pip install poetry==2.4.2 / pip install -U pipenv (unpinned)."""
    for n, text in lines:
        for m in PIP_TOOL.finditer(text):
            yield dep(m.group(1), m.group(2) or "", n, "pip-install")


# ---------------------------------------------------------------- extractors
# Each takes the file's lines as (line_number, text) and yields deps.


def version_file(name):
    def extract(lines):
        for n, text in lines:
            if text.strip():
                yield dep(name, text.strip(), n)
                return
    return extract


FROM = re.compile(r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", re.I)


def dockerfile(lines):
    stages = set()
    for n, text in lines:
        m = FROM.match(text)
        if m:
            image, stage = m.group(1), m.group(2)
            if image.lower() != "scratch" and image not in stages:
                name, tag, digest = split_image(image)
                yield dep(name, tag, n, "stage" if stage else "final", digest)
            if stage:
                stages.add(stage)
    yield from pip_tools(lines)


USES = re.compile(r"uses:\s*([^@\s'\"]+)@([^\s'\"]+)(?:\s*#\s*(\S+))?")
RUNS_ON = re.compile(r"runs-on:")
UBUNTU = re.compile(r"ubuntu-([\w.]+)")
WITH_VERSION = re.compile(r"^\s*version:\s*[\"']?([\w.]+)")


def workflow(lines):
    for i, (n, text) in enumerate(lines):
        if RUNS_ON.search(text):
            # also matches expressions such as
            # ${{ (matrix.language == 'swift' && 'macos-latest') || 'ubuntu-24.04' }}
            for u in UBUNTU.finditer(text):
                yield dep("ubuntu", u.group(1), n, "github-runner")
        m = USES.search(text)
        if m and not m.group(1).startswith("."):
            action, ref, comment = m.groups()
            if SHA.match(ref):
                yield dep(action, comment or "", n, "action", digest=ref)
            else:
                yield dep(action, ref, n, "action")
            if action == "snok/install-poetry":  # Poetry version sits in its with: block
                for n2, nxt in lines[i + 1:i + 6]:
                    v = WITH_VERSION.match(nxt)
                    if v:
                        yield dep("poetry", v.group(1), n2, "action-input")
                        break
    yield from pip_tools(lines)


CONDA = re.compile(r"^\s*-\s*(python|nodejs|poetry)\s*=\s*([\w.]+)")


def conda_env(lines):
    for n, text in lines:
        m = CONDA.match(text)
        if m:
            yield dep(m.group(1), m.group(2), n, "conda")


IMAGE = re.compile(r"^\s*image:\s*[\"']?([^\s\"']+)")


def docker_compose(lines):
    for n, text in lines:
        m = IMAGE.match(text)
        if m:
            name, tag, digest = split_image(m.group(1))
            yield dep(name, tag or "latest", n, "image", digest)


TF_STR = r"\s*=\s*\"([^\"]+)\""
REQUIRED_VERSION = re.compile(r"^\s*required_version" + TF_STR)
PROVIDER_START = re.compile(r"^\s*([\w-]+)\s*=\s*\{")
TF_VERSION = re.compile(r"^\s*version" + TF_STR)
TF_SOURCE = re.compile(r"^\s*source" + TF_STR)
MODULE_START = re.compile(r"^\s*module\s+\"[^\"]+\"\s*\{")
RUNTIME = re.compile(r"^\s*runtime" + r"\s*=\s*\"(python|nodejs)(\d+)\"")
REDIS = re.compile(r"^\s*redis_version\s*=\s*\"REDIS_(\w+)\"")


def terraform(lines):
    """versions.tf and other .tf files. Line-based, tracks braces."""
    in_providers = in_module = False
    depth = 0
    provider = module_source = None
    for n, text in lines:
        code = text.split("#", 1)[0]
        if m := REQUIRED_VERSION.match(code):
            yield dep("hashicorp/terraform", m.group(1), n, "required_version")
        if m := RUNTIME.match(code):
            yield dep(f"gcp-cloudfunctions-{m.group(1)}-runtime", m.group(2), n, "runtime")
        if m := REDIS.match(code):
            yield dep("gcp-memorystore-redis", m.group(1), n, "redis_version")

        if "required_providers" in code:
            in_providers, depth = True, 0
        elif MODULE_START.match(code):
            in_module, depth, module_source = True, 0, None

        if in_providers:
            if (m := PROVIDER_START.match(code)) and depth == 1:
                provider = m.group(1)
            if (m := TF_VERSION.match(code)) and provider:
                yield dep(provider, m.group(1), n, "required_provider")
                provider = None
        if in_module:
            if m := TF_SOURCE.match(code):
                module_source = m.group(1)
            if (m := TF_VERSION.match(code)) and module_source:
                yield dep(module_source, m.group(1), n, "module")

        if in_providers or in_module:
            depth += code.count("{") - code.count("}")
            if depth <= 0 and "}" in code:
                in_providers = in_module = False


TFVARS = re.compile(r"^\s*(\w+_version)\s*=\s*\"([^\"]+)\"")


def tfvars(lines):
    for n, text in lines:
        m = TFVARS.match(text)
        if m:
            yield dep(m.group(1), m.group(2), n, "tfvars")


def pyproject(lines):
    section = ""
    for n, text in lines:
        s = text.strip()
        if s.startswith("["):
            section = s
        elif section == "[tool.poetry.dependencies]" and (m := re.match(r"python\s*=\s*\"([^\"]+)\"", s)):
            yield dep("python", m.group(1), n, "requires-python")
        elif section == "[project]" and (m := re.match(r"requires-python\s*=\s*\"([^\"]+)\"", s)):
            yield dep("python", m.group(1), n, "requires-python")


# ---------------------------------------------------------------- routing
# (manager name, extractor). Manager names match Renovate's where they mean
# the same thing, so the report scripts treat both outputs alike.


def route(rel):
    name = rel.name
    if name == ".python-version":
        return "pyenv", version_file("python")
    if name == ".nvmrc":
        return "nvm", version_file("node")
    if name == ".terraform-version":
        return "terraform-version", version_file("hashicorp/terraform")
    if name == ".design-system-version":
        return "design-system", version_file("design-system")
    if name.startswith("Dockerfile"):
        return "dockerfile", dockerfile
    if rel.parts[:2] == (".github", "workflows") and rel.suffix in (".yml", ".yaml"):
        return "github-actions", workflow
    if name in ("environment.yml", "environment.yaml"):
        return "conda", conda_env
    if name.startswith("docker-compose") and rel.suffix in (".yml", ".yaml"):
        return "docker-compose", docker_compose
    if rel.suffix == ".tf":
        return "terraform", terraform
    if rel.suffix == ".tfvars":
        return "tfvars", tfvars
    if name == "pyproject.toml":
        return "pyproject", pyproject
    return None


# ---------------------------------------------------------------- last changed
# git blame tells us when each pinned line was last changed, which answers
# "when was this dependency last bumped?" without anyone recording it.


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)


def blame_ready(root):
    """True if the repo has full history. Shallow clones give wrong dates."""
    if git(root, "rev-parse", "--is-inside-work-tree").stdout.strip() != "true":
        print(f"note: {root.name} is not a git repo, skipping last-changed dates", file=sys.stderr)
        return False
    if git(root, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
        print(f"warning: {root.name} is a shallow clone, so last-changed dates would be wrong. "
              f"Run 'git -C {root} fetch --unshallow' first.", file=sys.stderr)
        return False
    return True


def blame_file(root, rel):
    """{line number: (date, short sha)} for every committed line of the file."""
    result = git(root, "blame", "--line-porcelain", "--", rel)
    if result.returncode != 0:
        return {}
    lines, sha, line_no = {}, None, None
    for text in result.stdout.splitlines():
        parts = text.split(" ")
        if len(parts) >= 3 and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
            sha, line_no = parts[0], int(parts[2])
        elif text.startswith("committer-time ") and sha and not sha.startswith("0000000"):
            when = datetime.fromtimestamp(int(text.split()[1]), tz=timezone.utc)
            lines[line_no] = (when.date().isoformat(), sha[:7])
    return lines


def add_last_changed(root, package_files):
    for files in package_files.values():
        for pf in files:
            blame = blame_file(root, pf["packageFile"])
            for d in pf["deps"]:
                date, sha = blame.get(d["line"], ("", ""))
                d["lastChanged"], d["lastCommit"] = date, sha


def extract_repo(root, last_changed=False):
    package_files = defaultdict(list)
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if not path.is_file() or SKIP_DIRS.intersection(rel.parts[:-1]):
            continue
        routed = route(rel)
        if not routed:
            continue
        manager, extractor = routed
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as e:
            print(f"warning: could not read {rel}: {e}", file=sys.stderr)
            continue
        lines = list(enumerate(text.splitlines(), start=1))
        deps = list(extractor(lines))
        if deps:
            package_files[manager].append({"packageFile": rel.as_posix(), "deps": deps})
    if last_changed and blame_ready(root):
        add_last_changed(root, package_files)
    return package_files


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("repo", help="path to a cloned repo")
    parser.add_argument("-o", "--output", help="JSON file to write (default: print to screen)")
    parser.add_argument("--no-dates", action="store_true",
                        help="skip the last-changed date for each pin (faster)")
    args = parser.parse_args()

    root = Path(args.repo).resolve()
    if not root.is_dir():
        sys.exit(f"Not a directory: {root}")
    package_files = extract_repo(root, last_changed=not args.no_dates)
    total = sum(len(f["deps"]) for files in package_files.values() for f in files)
    if total == 0:
        sys.exit(f"No dependencies found in {root}: check the path")

    report = {"extractor": "inventory_extract.py",
              "repositories": {root.name: {"packageFiles": package_files}}}
    out = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(out + "\n")
        print(f"Found {total} dependencies in {root.name}, wrote {args.output}", file=sys.stderr)
    else:
        print(out)


if __name__ == "__main__":
    main()