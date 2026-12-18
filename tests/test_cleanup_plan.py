"""The rules cleanup-cloudrun.sh deletes by (cleanup_plan.py), without a
project: python3 -m unittest discover tests"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import cleanup_plan as cp  # noqa: E402

PKG = "us-central1-docker.pkg.dev/proj/repo/app"


def v(digest, created, tags=(), size=100):
    return {"version": digest, "createTime": created, "tags": list(tags),
            "metadata": {"imageSizeBytes": str(size)}}


def actions(plan):
    return {d: a for d, a, _ in plan}


class Revisions(unittest.TestCase):
    def test_newest_kept_and_a_serving_one_whatever_its_age(self):
        revs = [{"name": f"r{i}", "created": f"2026-01-0{i}"} for i in range(1, 6)]
        plan = cp.revision_plan(revs, serving={"r1"}, keep=2)
        self.assertEqual({n: a for n, a, _ in plan},
                         {"r5": "keep", "r4": "keep", "r3": "delete", "r2": "delete",
                          "r1": "keep"})


class Images(unittest.TestCase):
    def test_buildx_children_ride_with_their_index_and_do_not_count(self):
        # Three pushes, each an index with an amd64 and an attestation child.
        versions, children = [], {}
        for i in range(1, 4):
            idx, img, att = f"sha256:i{i}", f"sha256:m{i}", f"sha256:a{i}"
            versions += [v(idx, f"2026-01-0{i}T00:00:01", [f"t{i}"]),
                         v(img, f"2026-01-0{i}T00:00:00", size=1000),
                         v(att, f"2026-01-0{i}T00:00:00", size=1)]
            children[idx] = [img, att]
        plan, freed = cp.image_plan(PKG, versions, children, set(), keep=2)
        a = actions(plan)
        for i in (2, 3):     # the two newest IMAGES, children and all
            self.assertEqual({a[f"sha256:{x}{i}"] for x in "ima"}, {"keep"})
        self.assertEqual({a[f"sha256:{x}1"] for x in "ima"}, {"delete"})
        self.assertEqual(freed, 100 + 1000 + 1)
        # The index goes before its children.
        order = [d for d, act, _ in plan if act == "delete"]
        self.assertLess(order.index("sha256:i1"), order.index("sha256:m1"))

    def test_an_image_a_job_runs_is_kept_by_tag_or_digest(self):
        versions = [v(f"sha256:d{i}", f"2026-01-0{i}", [f"t{i}"]) for i in range(1, 6)]
        refs = {f"{PKG}:t1", f"{PKG}@sha256:d2", "other.pkg.dev/x/y/z:t3"}
        plan, _ = cp.image_plan(PKG, versions, {}, refs, keep=1)
        a = actions(plan)
        self.assertEqual(a["sha256:d5"], "keep")          # newest
        self.assertEqual(a["sha256:d1"], "keep")          # job, by tag
        self.assertEqual(a["sha256:d2"], "keep")          # revision, by digest
        self.assertEqual(a["sha256:d3"], "delete")        # another package's tag
        self.assertEqual(a["sha256:d4"], "delete")
        kept = [why for d, act, why in plan if act == "keep" and d in ("sha256:d1", "sha256:d2")]
        self.assertEqual(kept, ["in use", "in use"])

    def test_a_revision_pinned_to_a_platform_manifest_keeps_its_index(self):
        versions = [v("sha256:i1", "2026-01-01", ["old"]), v("sha256:m1", "2026-01-01"),
                    v("sha256:i2", "2026-01-02", ["new"]), v("sha256:m2", "2026-01-02")]
        children = {"sha256:i1": ["sha256:m1"], "sha256:i2": ["sha256:m2"]}
        plan, _ = cp.image_plan(PKG, versions, children, {f"{PKG}@sha256:m1"}, keep=1)
        self.assertEqual(actions(plan), {d: "keep" for d in
                                         ("sha256:i1", "sha256:m1", "sha256:i2", "sha256:m2")})

    def test_plain_docker_pushes_count_as_before(self):
        versions = [v(f"sha256:d{i}", f"2026-01-0{i}") for i in range(1, 6)]
        plan, _ = cp.image_plan(PKG, versions, {}, set(), keep=3)
        self.assertEqual(sorted(d for d, a, _ in plan if a == "keep"),
                         ["sha256:d3", "sha256:d4", "sha256:d5"])

    def test_tags_as_one_string(self):
        versions = [v("sha256:d1", "2026-01-01"), v("sha256:d2", "2026-01-02")]
        versions[0]["tags"] = "a, prod"
        plan, _ = cp.image_plan(PKG, versions, {}, {f"{PKG}:prod"}, keep=1)
        self.assertEqual(actions(plan), {"sha256:d1": "keep", "sha256:d2": "keep"})


class InUse(unittest.TestCase):
    def test_images_and_numbered_secret_pins_not_latest(self):
        spec = {"containers": [{"image": f"{PKG}:t1", "env": [
                    {"name": "A", "valueFrom": {"secretKeyRef": {"name": "hook", "key": "latest"}}},
                    {"name": "B", "valueFrom": {"secretKeyRef": {"name": "projects/1/secrets/db", "key": "4"}}}]}],
                "volumes": [{"name": "cfg", "secret": {"secretName": "config",
                                                        "items": [{"key": "2", "path": "c.yml"}]}}]}
        images, pins = cp.in_use([spec])
        self.assertEqual(images, {f"{PKG}:t1"})
        self.assertEqual(pins, {("db", "4"), ("config", "2")})


if __name__ == "__main__":
    unittest.main()
