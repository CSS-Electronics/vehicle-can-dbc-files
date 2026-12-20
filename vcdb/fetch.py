"""Fetch upstream sources at pinned commits into vendor/ (gitignored).

    python -m vcdb.fetch            # fetch what sources.lock.json pins (resolves + pins missing repos)
    python -m vcdb.fetch --update   # re-resolve every repo to its current default-branch HEAD, then fetch
    python -m vcdb.fetch --obdb all # fetch every OBDb vehicle repo instead of the pilot list

Downloaded repos are data only: nothing in vendor/ is ever executed.
"""
from __future__ import annotations

import argparse
import io
import shutil
import tarfile
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

from .common import VENDOR, load_catalog, load_lock, load_sources, save_lock, slug, vendor_dir


def git(*args: str, cwd=None) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"git {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def remote_head(owner_repo: str, branch: str | None = None) -> str:
    out = git("ls-remote", f"https://github.com/{owner_repo}.git", f"refs/heads/{branch}" if branch else "HEAD")
    if not out:
        raise RuntimeError(f"{owner_repo}: branch {branch} not found")
    return out.split()[0]


WIN_BAD = '<>:"|?*'


def safe_name(rel: str) -> str:
    """Percent-encode characters Windows does not allow in file names (OBDb test files use '|')."""
    return "".join(f"%{ord(c):02X}" if c in WIN_BAD or c == "%" else c for c in rel)


def fetch_repo(owner_repo: str, sha: str) -> str:
    """Shallow-fetch exactly `sha` and extract its tree into vendor/<owner>__<repo>/ (no git checkout,
    so file names that are invalid on Windows can be renamed). Skips if that sha is already extracted."""
    d = vendor_dir(owner_repo)
    marker = d / ".vcdb-sha"
    if marker.exists() and marker.read_text().strip() == sha:
        return "cached"
    gitdir = VENDOR / ".git-cache" / owner_repo.replace("/", "__")
    if not gitdir.exists():
        gitdir.mkdir(parents=True)
        git("init", "-q", "--bare", cwd=gitdir)
        git("remote", "add", "origin", f"https://github.com/{owner_repo}.git", cwd=gitdir)
    git("-c", "protocol.version=2", "fetch", "-q", "--depth", "1", "origin", sha, cwd=gitdir)
    tar_bytes = subprocess.run(["git", "-c", "core.protectNTFS=false", "archive", "--format=tar", sha], cwd=gitdir,
                               capture_output=True, check=True).stdout
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    root = d.resolve()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tf:
        for m in tf.getmembers():
            if not m.isfile():  # skip dirs (created on demand), symlinks, devices
                continue
            target = (d / safe_name(m.name)).resolve()
            if root not in target.parents:  # path traversal guard
                raise RuntimeError(f"unsafe path in archive: {m.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(tf.extractfile(m).read())
    marker.write_text(sha + "\n")
    return "fetched"


def obdb_org_repos(org: str) -> list[str]:
    """CC-BY-SA vehicle repos of the org (Make-Model), via the GitHub API."""
    out = subprocess.run(
        ["gh", "api", "--paginate", f"orgs/{org}/repos?per_page=100",
         "--jq", ".[] | select(.archived|not) | [.name, (.license.spdx_id // \"-\")] | @tsv"],
        capture_output=True, text=True, check=True).stdout
    repos = []
    for line in out.splitlines():
        name, lic = line.split("\t")
        # vehicle repos are Make-Model; skip dot-repos, tooling and non CC-BY-SA repos
        if name.startswith(".") or "-" not in name or lic != "CC-BY-SA-4.0":
            continue
        if name.endswith(".obdb.community") or name.startswith("vscode-"):
            continue
        repos.append(name)
    return repos


def obdb_repo_list(src: dict, mode: str) -> list[str]:
    repos = list(src.get("meta_repos", []))
    org_repos = obdb_org_repos(src["org"])
    if mode == "all":
        return sorted(set(repos + org_repos))
    cat = load_catalog()
    pilot = set(cat.get("pilot", []))
    for v in cat["vehicles"]:
        if v["key"] in pilot:
            repos += v.get("aliases", {}).get("obdb", [])
    repos += [r for r in org_repos if slug(r) in pilot]
    return sorted(set(repos))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--update", action="store_true", help="re-pin every repo to its current HEAD")
    ap.add_argument("--obdb", choices=["pilot", "all"], help="override sources.yaml obdb.repos")
    ap.add_argument("--only", nargs="*", help="source names to fetch (default: all)")
    ap.add_argument("--jobs", type=int, default=8)
    a = ap.parse_args(argv)

    sources = load_sources()
    lock = load_lock()
    wanted: list[tuple[str, str]] = []  # (source name, owner/repo)
    branches = {s["repo"]: s["branch"] for s in sources.values() if s.get("repo") and s.get("branch")}
    for name, src in sources.items():
        if (a.only and name not in a.only) or src["role"] == "disabled" or src.get("local"):
            continue
        if "org" in src:
            mode = a.obdb or src.get("repos", "pilot")
            wanted += [(name, f"{src['org']}/{r}") for r in obdb_repo_list(src, mode)]
        else:
            wanted.append((name, src["repo"]))

    def job(item):
        name, owner_repo = item
        sha = lock.get(owner_repo)
        if a.update or not sha:
            sha = remote_head(owner_repo, branches.get(owner_repo))
        status = fetch_repo(owner_repo, sha)
        return owner_repo, sha, status

    VENDOR.mkdir(exist_ok=True)
    errors = 0
    with ThreadPoolExecutor(a.jobs) as ex:
        futs = {ex.submit(job, w): w for w in wanted}
        for f in as_completed(futs):
            try:
                owner_repo, sha, status = f.result()
                lock[owner_repo] = sha
                print(f"{status:8} {owner_repo} @ {sha[:10]}")
            except Exception as e:  # keep going; report at the end
                errors += 1
                print(f"ERROR    {futs[f][1]}: {e}", file=sys.stderr)
    save_lock(lock)
    print(f"{len(wanted) - errors} repos ready, {errors} errors")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
