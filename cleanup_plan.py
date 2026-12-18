#!/usr/bin/env python3
"""cleanup_plan — what cleanup-cloudrun.sh may delete, decided in one place.

cleanup-cloudrun.sh asks this helper what to keep, then does the deleting. The
rules live here, as plain functions, so they can be tested without a project
(tests/test_cleanup_plan.py). Stdlib only.

Three rules the shell version could not keep:

1. Never delete an image something runs. The images of every Cloud Run
   revision the cleanup keeps (and every revision serving traffic), and the
   image of every Cloud Run JOB, are protected, whatever their age. A job pulls
   its image on every execution, so deleting it breaks the next run, silently,
   until then.

2. Count images, not manifests. A buildx push (Docker Desktop's default)
   writes an image index plus a platform manifest and an attestation manifest:
   three "versions" in Artifact Registry for one image. KEEP_COUNT=3 used to
   mean one image. Now the children of an index ride with it: kept with it,
   deleted after it, never counted.

3. Never destroy a secret version something pins. A service or job that
   mounts `name:2` rather than `name:latest` loses that secret when version 2
   is destroyed, irreversibly.

Subcommands (tab-separated lines on stdout; non-zero exit on any failure, and
the caller then deletes nothing in that section):

  in-use PROJECT KEEP
      image<TAB>REF                 an image a kept revision or a job runs
      secret<TAB>NAME<TAB>VERSION   a secret version pinned by number
  revisions PROJECT SERVICE REGION KEEP
      keep<TAB>NAME<TAB>WHY  |  delete<TAB>NAME
  images PROJECT PACKAGE KEEP PROTECTED_FILE
      keep<TAB>DIGEST<TAB>WHY  |  delete<TAB>DIGEST<TAB>WHAT  |  bytes<TAB>N
"""
from __future__ import annotations

import json
import subprocess
import sys
import urllib.request

INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}


class Failed(Exception):
    pass


# ── the rules ────────────────────────────────────────────────────────────────

def revision_plan(revisions: list[dict], serving: set[str], keep: int) -> list[tuple]:
    """revisions: [{"name", "created"}]. The newest `keep`, and any serving
    traffic, are kept. Returns [(name, "keep"|"delete", why)], newest first."""
    out = []
    for i, r in enumerate(sorted(revisions, key=lambda r: r["created"], reverse=True)):
        if r["name"] in serving:
            out.append((r["name"], "keep", "serving"))
        elif i < keep:
            out.append((r["name"], "keep", "newest"))
        else:
            out.append((r["name"], "delete", ""))
    return out


def _containers_and_volumes(spec: dict) -> tuple[list, list]:
    return spec.get("containers") or [], spec.get("volumes") or []


def in_use(specs: list[dict]) -> tuple[set[str], set[tuple[str, str]]]:
    """specs: revision or job pod specs ({"containers", "volumes"}). Returns
    (image refs, {(secret, version)} pinned by number)."""
    images: set[str] = set()
    pins: set[tuple[str, str]] = set()

    def pin(name, version):
        if name and version and str(version) != "latest":
            pins.add((str(name).rsplit("/", 1)[-1], str(version)))

    for spec in specs:
        containers, volumes = _containers_and_volumes(spec)
        for c in containers:
            if c.get("image"):
                images.add(c["image"])
            for e in c.get("env") or []:
                ref = (e.get("valueFrom") or {}).get("secretKeyRef") or {}
                pin(ref.get("name"), ref.get("key"))
        for v in volumes:
            s = v.get("secret") or {}
            for item in s.get("items") or []:
                pin(s.get("secretName"), item.get("key"))
    return images, pins


def _parse_ref(ref: str) -> tuple[str, str | None, str | None]:
    """'host/p/repo/img:tag@sha256:x' -> (package, tag, digest)."""
    digest = None
    if "@" in ref:
        ref, digest = ref.split("@", 1)
    tag = None
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        ref, tag = ref.rsplit(":", 1)
    return ref, tag, digest


def _tags(v: dict) -> list[str]:
    t = v.get("tags") or []
    if isinstance(t, str):
        t = [x.strip() for x in t.split(",")]
    return [x for x in t if x]


def image_plan(package: str, versions: list[dict], children: dict[str, list[str]],
               protected_refs: set[str], keep: int) -> tuple[list[tuple], int]:
    """versions: AR's list for one package ({"version", "createTime", "tags",
    "metadata": {"imageSizeBytes"}}). children: index digest -> child digests.
    Returns ([(digest, action, why)], bytes freed). Deletes come roots first,
    then children, so no child is removed while an index still names it."""
    by_digest = {v["version"]: v for v in versions}
    child_of = {c for kids in children.values() for c in kids}
    roots = [v for v in versions if v["version"] not in child_of]
    roots.sort(key=lambda v: v.get("createTime") or "", reverse=True)

    protected: set[str] = set()
    for ref in protected_refs:
        pkg, tag, digest = _parse_ref(ref)
        if pkg != package:
            continue
        if digest:
            protected.add(digest)
        elif tag:
            protected |= {v["version"] for v in versions if tag in _tags(v)}

    def family(d):
        return [d] + [c for c in children.get(d, []) if c in by_digest]

    kept: dict[str, str] = {}
    newest = 0
    for v in roots:
        d = v["version"]
        # A protected digest may be a child (a revision pinned to the
        # platform manifest): its index is kept with it.
        # The newest `keep` images first, in use or not; then anything in use.
        if newest < keep:
            kept[d] = "newest"
            newest += 1
        elif d in protected or any(c in protected for c in children.get(d, [])):
            kept[d] = "in use"
    for d in list(protected):
        if d in by_digest and d not in kept and d in child_of:
            kept[d] = "in use"

    keep_set = set()
    for d in kept:
        keep_set.update(family(d))

    plan = []
    for d in kept:
        plan.append((d, "keep", kept[d]))
        plan += [(c, "keep", "part of a kept image") for c in family(d)[1:]
                 if c not in kept]
    roots_gone = [v["version"] for v in roots if v["version"] not in keep_set]
    kids_gone = [c for r in roots_gone for c in children.get(r, [])
                 if c in by_digest and c not in keep_set]
    plan += [(d, "delete", "image") for d in roots_gone]
    plan += [(d, "delete", "child") for d in dict.fromkeys(kids_gone)]
    freed = sum(int((by_digest[d].get("metadata") or {}).get("imageSizeBytes") or 0)
                for d, a, _ in plan if a == "delete")
    return plan, freed


# ── gcloud and the registry ──────────────────────────────────────────────────

def gcloud_json(args: list[str]):
    p = subprocess.run(["gcloud", *args, "--format=json"], capture_output=True,
                       text=True, stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        raise Failed(f"gcloud {' '.join(args[:4])}: {p.stderr.strip()[:300]}")
    return json.loads(p.stdout or "null")


def _token() -> str:
    p = subprocess.run(["gcloud", "auth", "print-access-token"], capture_output=True,
                       text=True, stdin=subprocess.DEVNULL)
    if p.returncode != 0:
        raise Failed("gcloud auth print-access-token failed")
    return p.stdout.strip()


def _manifest(token: str, package: str, digest: str) -> dict:
    host, path = package.split("/", 1)
    req = urllib.request.Request(f"https://{host}/v2/{path}/manifests/{digest}", headers={
        "Authorization": f"Bearer {token}",
        "Accept": ", ".join(sorted(INDEX_TYPES) + [
            "application/vnd.oci.image.manifest.v1+json",
            "application/vnd.docker.distribution.manifest.v2+json"]),
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def _services(project: str) -> list[dict]:
    return gcloud_json(["run", "services", "list", f"--project={project}"]) or []


def _region(resource: dict) -> str:
    return ((resource.get("metadata") or {}).get("labels") or {}).get(
        "cloud.googleapis.com/location", "")


def _serving(service: dict) -> set[str]:
    st = service.get("status") or {}
    names = {t.get("revisionName") for t in st.get("traffic") or [] if t.get("percent")}
    if any(t.get("latestRevision") and t.get("percent") for t in st.get("traffic") or []):
        names.add(st.get("latestReadyRevisionName"))
    return {n for n in names if n}


def _revisions(project: str, service: str, region: str) -> list[dict]:
    return gcloud_json(["run", "revisions", "list", f"--service={service}",
                        f"--region={region}", f"--project={project}"]) or []


def _created(r: dict) -> str:
    return (r.get("metadata") or {}).get("creationTimestamp") or ""


def cmd_revisions(project, service, region, keep):
    svc = gcloud_json(["run", "services", "describe", service, f"--region={region}",
                       f"--project={project}"]) or {}
    revs = [{"name": r["metadata"]["name"], "created": _created(r)}
            for r in _revisions(project, service, region)]
    for name, action, why in revision_plan(revs, _serving(svc), keep):
        print(f"{action}\t{name}" + (f"\t{why}" if action == "keep" else ""))


def cmd_in_use(project, keep):
    specs = []
    for listed in _services(project):
        name, region = listed["metadata"]["name"], _region(listed)
        # Described, not as listed: the list may leave out the traffic, and
        # then the revision serving it would not count as in use.
        svc = gcloud_json(["run", "services", "describe", name, f"--region={region}",
                           f"--project={project}"]) or {}
        revs = _revisions(project, name, region)
        plan = revision_plan([{"name": r["metadata"]["name"], "created": _created(r)}
                              for r in revs], _serving(svc), keep)
        kept = {n for n, a, _ in plan if a == "keep"}
        for r in revs:
            if r["metadata"]["name"] in kept:
                specs.append(r.get("spec") or {})
                digest = (r.get("status") or {}).get("imageDigest")
                if digest:
                    specs.append({"containers": [{"image": digest}]})
    # Jobs: `run jobs list` spans regions; a project without the API enabled
    # has none, and says so with an error, which is a failure here: unknown
    # is not "no jobs".
    for job in gcloud_json(["run", "jobs", "list", f"--project={project}"]) or []:
        tmpl = (((job.get("spec") or {}).get("template") or {}).get("spec") or {})
        specs.append(((tmpl.get("template") or {}).get("spec")) or {})
    images, pins = in_use(specs)
    for ref in sorted(images):
        print(f"image\t{ref}")
    for name, version in sorted(pins):
        print(f"secret\t{name}\t{version}")


def cmd_images(project, package, keep, protected_file):
    protected = set()
    with open(protected_file) as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if parts[0] == "image" and len(parts) > 1:
                protected.add(parts[1])
    versions = gcloud_json(["artifacts", "docker", "images", "list", package,
                            "--include-tags", f"--project={project}"]) or []
    token = None
    children: dict[str, list[str]] = {}
    for v in versions:
        mt = (v.get("metadata") or {}).get("mediaType")
        # Without a media type, ask the registry: better a call than a guess.
        if mt and mt not in INDEX_TYPES:
            continue
        token = token or _token()
        try:
            m = _manifest(token, package, v["version"])
        except Exception as e:
            raise Failed(f"manifest {v['version'][:19]}: {e}")
        if "manifests" in m:
            children[v["version"]] = [c["digest"] for c in m["manifests"]]
    plan, freed = image_plan(package, versions, children, protected, keep)
    for d, action, why in plan:
        print(f"{action}\t{d}\t{why}")
    print(f"bytes\t{freed}")


def main(argv):
    try:
        cmd, *a = argv
        if cmd == "in-use":
            cmd_in_use(a[0], int(a[1]))
        elif cmd == "revisions":
            cmd_revisions(a[0], a[1], a[2], int(a[3]))
        elif cmd == "images":
            cmd_images(a[0], a[1], int(a[2]), a[3])
        else:
            raise Failed(f"unknown subcommand {cmd}")
    except (Failed, KeyError, IndexError, ValueError) as e:
        print(f"cleanup_plan: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
