"""Publish protected GitHub release tags from a fixed inventory of main SHAs."""
import datetime
import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

ORGS = ("shipyard-kit", "shipyard-platform", "shipyard-products")
owner = os.environ.get("SNAPSHOT_OWNER")
if owner and owner not in ORGS:
    raise SystemExit("Unsupported snapshot organization")
verify_only = os.environ.get("VERIFY_ONLY") == "true"
version = os.environ["RELEASE_VERSION"]
if not re.fullmatch(r"v[0-9]{4}-[0-9]{2}-[0-9]{2}", version):
    raise SystemExit("Expected vYYYY-MM-DD")
datetime.date.fromisoformat(version[1:])
ref = f"refs/tags/{version}"
rules = [{"type": "update"}, {"type": "deletion"}]


def api(path, method="GET", payload=None, *, missing=False, paginate=False):
    if verify_only and method != "GET":
        raise RuntimeError("Verification allows only read requests")
    args = ["gh", "api", "-X", method, path]
    if paginate:
        args += ["--paginate", "--slurp"]
    if payload is not None:
        args += ["--input", "-"]
    for attempt in range(4):
        result = subprocess.run(
            args, input=json.dumps(payload), text=True, capture_output=True
        )
        transient = any(reason in result.stderr for reason in (
            "timeout", "connection reset", "(HTTP 502)", "(HTTP 503)", "(HTTP 504)"
        ))
        if method != "GET" or not result.returncode or not transient or attempt == 3:
            break
        time.sleep(2 ** attempt)
    if result.returncode:
        if missing and any(reason in result.stderr for reason in (
            "(HTTP 404)", "Git Repository is empty. (HTTP 409)"
        )):
            return None
        raise RuntimeError(f"{method} {path}: {result.stderr.strip()}")
    return json.loads(result.stdout)


def snapshot(repo):
    name = repo["full_name"]
    branch = api(f"repos/{name}/git/ref/heads/main", missing=True)
    status = "no main" if branch is None else "archived" if repo["archived"] else "ready"
    return name, status, branch["object"]["sha"] if branch else None


def publish(item):
    name, status, sha = item
    if status != "ready":
        return f"{name} {status} {sha or ''}", False
    repo = f"repos/{name}"
    tag_path = f"{repo}/git/ref/tags/{version}"
    release_path = f"{repo}/releases/tags/{version}"

    def verify_tag(tag):
        obj = tag["object"]
        while obj["type"] == "tag":
            obj = api(f"{repo}/git/tags/{obj['sha']}")["object"]
        if obj["type"] != "commit" or (not verify_only and obj["sha"] != sha):
            raise RuntimeError("tag does not resolve to the expected commit")
        return obj["sha"]

    try:
        tag = api(tag_path, missing=True)
        if not tag and verify_only:
            raise RuntimeError("release tag is missing")
        if tag:
            verify_tag(tag)
        policy = {
            "name": f"Immutable {version}",
            "target": "tag",
            "enforcement": "active",
            "conditions": {"ref_name": {"include": [ref], "exclude": []}},
            "bypass_actors": [],
            "rules": rules,
        }
        policies = api(f"{repo}/rulesets", paginate=True)
        existing = next((p for page in policies for p in page if
                         p["name"] == policy["name"] and p["source_type"] == "Repository"), None)
        if existing:
            actual = api(f"{repo}/rulesets/{existing['id']}")
        elif verify_only:
            raise RuntimeError("release tag protection is missing")
        else:
            actual = api(f"{repo}/rulesets", "POST", policy)
        actual_rules = actual.pop("rules", [])
        expected_types = {rule["type"] for rule in rules}
        actual_types = {rule["type"] for rule in actual_rules}
        allows_updates = any(
            rule.get("parameters", {}).get("update_allows_fetch_and_merge", False)
            for rule in actual_rules
        )
        if (actual_types != expected_types or allows_updates or any(
            actual.get(key) != value for key, value in policy.items() if key != "rules"
        )):
            raise RuntimeError("tag ruleset does not match the requested protection")
        if not tag:
            api(f"{repo}/git/refs", "POST", {"ref": ref, "sha": sha})
        tagged_sha = verify_tag(api(tag_path))
        release = api(release_path, missing=True)
        if not release and verify_only:
            raise RuntimeError("published release is missing")
        if not release:
            release = api(f"{repo}/releases", "POST", {
                "tag_name": version, "name": version, "draft": False,
                "prerelease": False, "make_latest": "false",
                "body": f"PROD source snapshot. main commit: {sha}",
            })
        if release["draft"] or release["prerelease"]:
            raise RuntimeError("existing release is not a published production release")
        outcome = "verified" if verify_only else "published"
        return f"{name} {outcome} {tagged_sha} {release['html_url']}", False
    except RuntimeError as error:
        return f"{name} FAILED {sha}: {error}", True


with ThreadPoolExecutor(max_workers=8) as pool:
    inventory = [
        repo for org in ((owner,) if owner else ORGS)
        for page in api(f"orgs/{org}/repos?per_page=100&type=all", paginate=True)
        for repo in page
    ]
    if owner:
        # The app-token inventory provides an independent coverage check.
        installed = {
            repo["full_name"] for page in api("installation/repositories?per_page=100", paginate=True)
            for repo in page["repositories"]
        }
        expected = {repo["full_name"] for repo in inventory}
        if not expected or expected != installed:
            raise SystemExit(f"Incomplete installation inventory for {owner}")
    manifest = list(pool.map(snapshot, inventory))
    for name, status, sha in manifest:
        print(f"{name} {status} {sha or ''}", flush=True)

with ThreadPoolExecutor(max_workers=3) as pool:
    results = []
    for result in pool.map(publish, manifest):
        print(result[0], flush=True)
        results.append(result)
    summary = "\n".join(line for line, _ in results)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as output:
            output.write(f"### {version}\n\n```text\n{summary}\n```\n")
    raise SystemExit(any(failed for _, failed in results))
