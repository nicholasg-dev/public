"""Offline tests: run the tool end to end against tests/fake_kubectl.py (sample data, no real cluster)."""
import csv
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
TOOL = ROOT / "px_license_reconcile.py"
FAKE = f"{sys.executable} {HERE / 'fake_kubectl.py'}"
sys.path.insert(0, str(ROOT))
import px_license_reconcile as plr  # noqa: E402

SECRET_B64 = "c3VwZXItc2VjcmV0LXZhbHVl"

INVENTORY = {"defaults": {}, "clusters": [
    {"name": "alpha", "environment": "prod", "context": "ctx-a", "license_pool": "VM-POOL"},
    {"name": "alpha-alias", "environment": "prod", "context": "ctx-a-alias", "license_pool": "VM-POOL"},
    {"name": "bravo", "environment": "prod", "context": "ctx-b", "license_pool": "BM-POOL"},
    {"name": "charlie", "environment": "dr", "context": "ctx-c", "license_pool": "VM-POOL"},
    {"name": "delta", "environment": "dev", "context": "ctx-d", "license_pool": "NONPROD;GHOST"},
    {"name": "skipped", "context": "ctx-a", "enabled": False},
]}
LICENSES = """pool_id,product,unit,quantity,term_start,term_end,contract,cluster_match,notes
VM-POOL,Portworx Enterprise VM,vm_nodes,3,2026-01-01,2026-12-31,C-1,,active line
VM-POOL,Portworx Enterprise VM,vm_nodes,10,2025-01-01,2025-12-31,C-0,,expired line
BM-POOL,Portworx Enterprise Metal,bm_nodes,10,2026-01-01,2026-12-31,C-2,,
BACKUP,Portworx Backup,backup_nodes,20,2026-01-01,2026-12-31,C-3,bra*,
NONPROD,Portworx Enterprise VM,vm_nodes,2,2026-01-01,2026-12-31,C-4,,
SPARE,Portworx Enterprise VM,vm_nodes,5,2026-01-01,2026-12-31,C-5,nomatch-*,
"""


def run(args, cwd):
    return subprocess.run([sys.executable, str(TOOL)] + args, cwd=cwd, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True)


def run_new(args, cwd):
    """Run the tool and return (process, the report folder this run created)."""
    out = Path(cwd) / "out"
    before = set(out.iterdir()) if out.exists() else set()
    proc = run(args, cwd)
    created = [d for d in out.iterdir() if d.is_dir() and d not in before] if out.exists() else []
    return proc, (created[0] if len(created) == 1 else None)


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        (cls.dir / "inventory.json").write_text(json.dumps(INVENTORY))
        (cls.dir / "licenses.csv").write_text(LICENSES)
        cls.base = ["--inventory", "inventory.json", "--licenses", "licenses.csv", "--kubectl", FAKE,
                    "--as-of", "2026-12-07", "--out", "out", "--quiet"]
        cls.proc, cls.run_dir = run_new(cls.base + ["--pxctl", "--fail-on", "high"], cls.dir)
        cls.report = json.loads((cls.run_dir / "report.json").read_text())
        cls.clusters = {r["cluster"]: r for r in read_csv(cls.run_dir / "clusters.csv")}
        cls.pools = {r["pool_id"]: r for r in read_csv(cls.run_dir / "reconciliation.csv")}
        cls.codes = {(f["code"], f["cluster"], f["pool"]) for f in read_csv(cls.run_dir / "discrepancies.csv")}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def has(self, code, cluster="", pool=""):
        return (code, cluster, pool) in self.codes

    def test_exit_code_and_outputs(self):
        self.assertEqual(self.proc.returncode, 2, self.proc.stderr)
        for name in ("report.json", "clusters.csv", "nodes.csv", "resources.csv", "reconciliation.csv",
                     "discrepancies.csv", "summary.md"):
            self.assertTrue((self.run_dir / name).exists(), name)
        self.assertNotIn("skipped", self.clusters)
        self.assertEqual(set(self.clusters), {"alpha", "alpha-alias", "bravo", "charlie", "delta"})

    def test_vm_cluster_counts(self):
        a = self.clusters["alpha"]
        self.assertEqual((a["status"], a["k8s_nodes"], a["px_nodes_total"], a["px_nodes_online"]), ("ok", "5", "4", "4"))
        self.assertEqual((a["px_vm"], a["px_bm"], a["px_storage"], a["px_storageless"]), ("4", "0", "3", "1"))
        self.assertEqual((a["px_pv_count"], a["px_pv_tib"]), ("2", "0.146"))
        self.assertEqual((a["pxctl_nodes_max"], a["pxctl_license_type"]), ("3", "PX-Enterprise VM Limited"))
        self.assertEqual(a["px_versions"], "3.7.1")
        self.assertEqual(a["px_resource_kinds"], "6")

    def test_bm_cluster_counts(self):
        b = self.clusters["bravo"]
        self.assertEqual((b["px_nodes_total"], b["px_nodes_online"], b["px_bm"], b["px_unknown_type"]), ("4", "3", "3", "1"))
        self.assertEqual(b["stale_storagenodes"], "b-gone")
        self.assertIn("autopilotrules", b["errors"])

    def test_duplicate_and_unreachable(self):
        self.assertEqual(self.clusters["alpha-alias"]["duplicate_of"], "alpha")
        self.assertEqual(self.clusters["charlie"]["status"], "unreachable")
        self.assertTrue(self.has("DUPLICATE_CONTEXT", "alpha-alias"))
        self.assertTrue(self.has("CLUSTER_UNREACHABLE", "charlie"))

    def test_pool_reconciliation(self):
        vm = self.pools["VM-POOL"]
        self.assertEqual((vm["entitled_active"], vm["entitled_all_lines"], vm["used_now"], vm["status"]), ("3", "13", "4", "OVER"))
        self.assertEqual((vm["clusters_assigned"], vm["clusters_counted"], vm["clusters_unreachable"], vm["complete"]), ("3", "1", "1", "no"))
        self.assertEqual((self.pools["BM-POOL"]["used_now"], self.pools["BM-POOL"]["status"]), ("3", "UNDER"))
        self.assertEqual(self.pools["BACKUP"]["used_now"], "4")      # b-nb1 carries portworx.io/nobackup=true
        self.assertEqual(self.pools["NONPROD"]["used_now"], "0")
        self.assertEqual(self.pools["SPARE"]["status"], "NO_CLUSTERS")

    def test_discrepancy_codes(self):
        for code, cluster, pool in [
                ("POOL_OVER_ENTITLEMENT", "", "VM-POOL"), ("POOL_INCOMPLETE", "", "VM-POOL"),
                ("POOL_UNDERUTILIZED", "", "BM-POOL"), ("POOL_NO_CLUSTERS", "", "SPARE"),
                ("POOL_TERM_ENDING", "", "VM-POOL"), ("PX_LICENSE_NODE_LIMIT", "alpha", ""),
                ("PX_LICENSE_EXPIRING", "alpha", ""), ("STALE_STORAGENODE", "bravo", ""),
                ("NODE_TYPE_UNKNOWN", "bravo", ""), ("PARTIAL_COLLECTION", "bravo", ""),
                ("PX_NOT_FOUND", "delta", ""), ("UNKNOWN_POOL", "delta", "GHOST")]:
            self.assertTrue(self.has(code, cluster, pool), (code, cluster, pool))

    def test_secret_values_never_written(self):
        for path in self.run_dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET_B64, path.read_text(), path.name)
        alpha = next(c for c in self.report["clusters"] if c["name"] == "alpha")
        self.assertEqual([s["name"] for s in alpha["px_secrets"]], ["px-essential"])
        self.assertEqual(alpha["px_secrets"][0]["keys"], ["px-essen-user-id", "px-osb-endpoint"])
        self.assertEqual([c["name"] for c in alpha["px_configmaps"]], ["px-versions"])
        self.assertNotIn("data", alpha["px_configmaps"][0])

    def test_only_read_only_commands_ran(self):
        for c in self.report["clusters"]:
            for cmd in c.get("commands", []):
                self.assertIn(cmd["args"][0], {"version", "get", "api-resources", "exec"})
                if cmd["args"][0] == "exec":
                    self.assertEqual(cmd["args"][-3:], ["license", "list", "-j"])

    def test_managed_fields_stripped(self):
        alpha = next(c for c in self.report["clusters"] if c["name"] == "alpha")
        sn = alpha["resources"]["storagenodes.core.libopenstorage.org"]["items"][0]
        self.assertNotIn("managedFields", sn["metadata"])

    def test_rereconcile_online_basis(self):
        proc, latest = run_new(["--from-report", str(self.run_dir / "report.json"), "--licenses", "licenses.csv",
                                "--as-of", "2026-12-07", "--count-basis", "online", "--out", "out", "--quiet"], self.dir)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        pools = {r["pool_id"]: r for r in read_csv(latest / "reconciliation.csv")}
        self.assertEqual(pools["BM-POOL"]["used_now"], "2")          # b-m3 is Offline
        self.assertEqual(pools["VM-POOL"]["used_now"], "4")

    def test_unknown_type_as_bm(self):
        proc, latest = run_new(["--from-report", str(self.run_dir / "report.json"), "--licenses", "licenses.csv",
                                "--as-of", "2026-12-07", "--unknown-node-type", "bm", "--out", "out", "--quiet"], self.dir)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        pools = {r["pool_id"]: r for r in read_csv(latest / "reconciliation.csv")}
        self.assertEqual(pools["BM-POOL"]["used_now"], "4")

    def test_history_average(self):
        proc, latest = run_new(self.base + ["--average-days", "30"], self.dir)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        vm = {r["pool_id"]: r for r in read_csv(latest / "reconciliation.csv")}["VM-POOL"]
        self.assertEqual((vm["avg_used"], vm["status_basis"]), ("4", "average"))
        self.assertGreaterEqual(int(vm["avg_samples_per_cluster"]), 2)
        hist = read_csv(self.dir / "out" / "history.csv")
        self.assertNotIn("alpha-alias", {r["cluster"] for r in hist})
        self.assertNotIn("charlie", {r["cluster"] for r in hist})


class AllContexts(unittest.TestCase):
    def test_unmapped_and_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "licenses.csv").write_text(LICENSES)
            dry = run(["--all-contexts", "--kubectl", FAKE, "--dry-run"], tmp)
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertEqual(len(dry.stdout.strip().splitlines()), 6)    # header plus 5 contexts
            proc = run(["--all-contexts", "--kubectl", FAKE, "--licenses", "licenses.csv", "--as-of", "2026-12-07",
                        "--out", "out", "--quiet", "--skip-secrets"], tmp)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run_dir = next(p for p in Path(tmp, "out").iterdir() if p.is_dir())
            codes = {(f["code"], f["cluster"]) for f in read_csv(run_dir / "discrepancies.csv")}
            self.assertIn(("CLUSTER_UNMAPPED", "ctx-a"), codes)
            self.assertIn(("CLUSTER_UNMAPPED", "ctx-b"), codes)
            self.assertIn(("CLUSTER_UNREACHABLE", "ctx-c"), codes)
            report = json.loads((run_dir / "report.json").read_text())
            self.assertTrue(all(c.get("px_secrets") in ("skipped", None) for c in report["clusters"]))


class Units(unittest.TestCase):
    def test_read_only_guard(self):
        k = plr.Kubectl(["kubectl"], pxctl_path="/opt/pwx/bin/pxctl")
        for bad in (["delete", "pod", "x"], ["apply", "-f", "x"], ["patch", "node", "x"], ["label", "node", "x", "a=b"],
                    ["config", "use-context", "x"], ["exec", "p", "--", "/opt/pwx/bin/pxctl", "license", "activate", "id"],
                    ["exec", "p", "--", "sh", "-c", "rm -rf /"], ["exec", "p"]):
            with self.assertRaises(ValueError, msg=bad):
                k._check_read_only(bad)
        k._check_read_only(["exec", "-n", "portworx", "p", "--", "/opt/pwx/bin/pxctl", "license", "list", "-j"])
        k._check_read_only(["get", "nodes", "-o", "json"])

    def test_parse_quantity(self):
        self.assertEqual(plr.parse_quantity("100Gi"), 100 * 2 ** 30)
        self.assertEqual(plr.parse_quantity("1.5T"), 1.5e12)
        self.assertEqual(plr.parse_quantity("1073741824"), 2 ** 30)
        self.assertEqual(plr.parse_quantity(512), 512.0)
        self.assertIsNone(plr.parse_quantity("lots"))

    def test_classify_node(self):
        def node(labels=None, provider=""):
            return {"metadata": {"labels": labels or {}}, "spec": {"providerID": provider}}
        c = plr.classify_node
        vm, bm = plr.DEFAULT_VM_LABELS, plr.DEFAULT_BM_LABELS
        self.assertEqual(c(node({}, "vsphere://1"), "auto", vm, bm)[0], "vm")
        self.assertEqual(c(node({"node.kubernetes.io/instance-type": "m5.metal"}, "aws:///x"), "auto", vm, bm)[0], "bm")
        self.assertEqual(c(node({}, "aws:///x"), "auto", vm, bm)[0], "vm")
        self.assertEqual(c(node({"portworx.io/hw-type-vm": "true", "portworx.io/hw-type-bm": "true"}), "auto", vm, bm)[0], "vm")
        self.assertEqual(c(node({}), "auto", vm, bm)[0], "unknown")
        self.assertEqual(c(node({}, "vsphere://1"), "bm", vm, bm), ("bm", "inventory override"))

    def test_pxctl_license_parse(self):
        doc = {"result": [{"Name": "Nodes", "Type": "PX-Enterprise VM Limited", "Enablement": "6",
                           "Description": "Number of nodes maximum", "Notice": "reduces by 3 on 2029-01-01",
                           "Expiry": "2029-01-01T23:59:59Z"}]}
        lic = plr.parse_pxctl_license(doc, "ns/pod")
        self.assertEqual((lic["nodes_max"], lic["license_type"], lic["expiry"]), (6, "PX-Enterprise VM Limited", "2029-01-01T23:59:59Z"))
        self.assertEqual(lic["notices"], ["reduces by 3 on 2029-01-01"])

    def test_license_csv_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp, "bad.csv")
            p.write_text("pool_id,unit,quantity\nX,cores,5\n")
            with self.assertRaises(SystemExit):
                plr.load_licenses(p)
            p.write_text("pool_id,unit,quantity\nX,vm_nodes,5\nX,bm_nodes,5\n")
            with self.assertRaises(SystemExit):
                plr.load_licenses(p)


if __name__ == "__main__":
    unittest.main(verbosity=2)
