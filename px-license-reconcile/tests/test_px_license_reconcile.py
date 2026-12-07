"""Offline tests: run the tool end to end against tests/fake_kubectl.py (sample data, no real cluster)."""
import csv
import json
import os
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
                    "--as-of", "2026-12-07", "--out", "out", "--quiet", "--allow-incomplete"]
        cls.proc, cls.run_dir = run_new(cls.base + ["--pxctl", "--include-secrets", "--fail-on", "high"], cls.dir)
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
        self.assertEqual(b["errors"], "")                                  # forbidden optional kind is not an error
        bravo = next(r for r in self.report["clusters"] if r["name"] == "bravo")
        self.assertTrue(any("no access to autopilotrules" in w for w in bravo["warnings"]))

    def test_duplicate_and_unreachable(self):
        self.assertEqual(self.clusters["alpha-alias"]["duplicate_of"], "alpha")
        self.assertEqual(self.clusters["charlie"]["status"], "unreachable")
        self.assertTrue(self.has("DUPLICATE_CONTEXT", "alpha-alias"))
        self.assertTrue(self.has("CLUSTER_UNREACHABLE", "charlie"))

    def test_pool_reconciliation(self):
        vm = self.pools["VM-POOL"]
        self.assertEqual((vm["entitled_active"], vm["entitled_all_lines"], vm["used_now"], vm["status"]), ("3", "13", "4", "OVER_ENTITLEMENT"))
        self.assertEqual((vm["clusters_assigned"], vm["clusters_counted"], vm["clusters_unreachable"], vm["complete"]), ("3", "1", "1", "no"))
        self.assertEqual((self.pools["BM-POOL"]["used_now"], self.pools["BM-POOL"]["status"]), ("3", "UNDER_THRESHOLD"))
        self.assertEqual(self.pools["BACKUP"]["used_now"], "4")      # b-nb1 carries portworx.io/nobackup=true
        self.assertEqual(self.pools["NONPROD"]["used_now"], "0")
        self.assertEqual(self.pools["SPARE"]["status"], "NO_CLUSTERS")

    def test_discrepancy_codes(self):
        for code, cluster, pool in [
                ("POOL_OVER_ENTITLEMENT", "", "VM-POOL"), ("POOL_INCOMPLETE", "", "VM-POOL"),
                ("POOL_UNDERUTILIZED", "", "BM-POOL"), ("POOL_NO_CLUSTERS", "", "SPARE"),
                ("POOL_TERM_ENDING", "", "VM-POOL"), ("PX_LICENSE_NODE_LIMIT", "alpha", ""),
                ("PX_LICENSE_EXPIRING", "alpha", ""), ("STALE_STORAGENODE", "bravo", ""),
                ("NODE_TYPE_UNKNOWN", "bravo", ""),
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
                                "--as-of", "2026-12-07", "--count-basis", "online", "--out", "out", "--quiet",
                                "--allow-incomplete"], self.dir)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        pools = {r["pool_id"]: r for r in read_csv(latest / "reconciliation.csv")}
        self.assertEqual(pools["BM-POOL"]["used_now"], "2")          # b-m3 is Offline
        self.assertEqual(pools["VM-POOL"]["used_now"], "4")

    def test_unknown_type_as_bm(self):
        proc, latest = run_new(["--from-report", str(self.run_dir / "report.json"), "--licenses", "licenses.csv",
                                "--as-of", "2026-12-07", "--unknown-node-type", "bm", "--out", "out", "--quiet",
                                "--allow-incomplete"], self.dir)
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
                        "--out", "out", "--quiet", "--skip-secrets", "--allow-incomplete"], tmp)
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


def tool_run(tmp, inventory, licenses, extra=()):
    """Write inventory and licenses into tmp, run the tool, return (process, report folder)."""
    Path(tmp, "inventory.json").write_text(json.dumps(inventory))
    Path(tmp, "licenses.csv").write_text(licenses)
    args = ["--inventory", "inventory.json", "--licenses", "licenses.csv", "--kubectl", FAKE,
            "--as-of", "2026-12-07", "--out", "out", "--quiet"] + list(extra)
    return run_new(args, tmp)


class Hardening(unittest.TestCase):
    """Behavior added in 1.1.0: incomplete reads, ranges, history, redaction, manifest, secrets default."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    # --- incomplete reads -------------------------------------------------------------------
    def test_failed_node_list_is_incomplete_not_zero(self):
        inv = {"clusters": [{"name": "echo", "context": "ctx-e", "license_pool": "E-VM;E-BK"}]}
        lic = ("pool_id,product,unit,quantity,term_start,term_end\n"
               "E-VM,Portworx Enterprise VM,vm_nodes,5,2026-01-01,2026-12-31\n"
               "E-BK,Portworx Backup,backup_nodes,10,2026-01-01,2026-12-31\n")
        proc, run_dir = tool_run(self.tmp, inv, lic)
        self.assertEqual(proc.returncode, 3, proc.stderr)               # incomplete data fails by default
        proc2, _ = tool_run(self.tmp, inv, lic, ["--allow-incomplete"])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        cluster = read_csv(run_dir / "clusters.csv")[0]
        self.assertEqual(cluster["px_nodes_total"], "2")                  # Portworx nodes are not dropped
        self.assertEqual(cluster["stale_storagenodes"], "")               # and are not called stale
        self.assertEqual(cluster["complete"], "no")
        self.assertIn("list nodes failed", cluster["incomplete_reasons"])
        codes = {(f["code"], f["pool"]): f["severity"] for f in read_csv(run_dir / "discrepancies.csv")}
        self.assertEqual(codes[("CLUSTER_INCOMPLETE", "")], "high")
        self.assertEqual(codes[("POOL_INCOMPLETE", "E-VM")], "high")
        self.assertNotIn(("POOL_UNDERUTILIZED", "E-VM"), codes)           # no misleading under-use verdict
        pools = {r["pool_id"]: r for r in read_csv(run_dir / "reconciliation.csv")}
        self.assertEqual((pools["E-VM"]["status"], pools["E-VM"]["complete"]), ("INCOMPLETE_DATA", "no"))
        self.assertEqual(pools["E-BK"]["status"], "INCOMPLETE_DATA")
        first_lines = (run_dir / "summary.md").read_text().splitlines()[:5]
        self.assertTrue(any("0 of 1 clusters fully collected" in l for l in first_lines), first_lines)
        self.assertIn("Warning", (run_dir / "summary.md").read_text())
        hist = read_csv(Path(self.tmp, "out", "history.csv"))
        self.assertEqual(hist, [])                                        # partial reads never enter history

    # --- hardware ranges, bases, storageless, backup ---------------------------------------
    def test_unknown_hardware_range_and_side_by_side_figures(self):
        inv = {"clusters": [{"name": "alpha", "context": "ctx-a", "license_pool": "VM3;BK-A"},
                            {"name": "bravo", "context": "ctx-b", "license_pool": "BM3;BK-B"}]}
        lic = ("pool_id,product,unit,quantity,term_start,term_end\n"
               "VM3,Portworx Enterprise VM,vm_nodes,3,2026-01-01,2026-12-31\n"
               "BM3,Portworx Enterprise Metal,bm_nodes,3,2026-01-01,2026-12-31\n"
               "BK-A,Portworx Backup,backup_nodes,50,2026-01-01,2026-12-31\n"
               "BK-B,Portworx Backup,backup_nodes,50,2026-01-01,2026-12-31\n")
        proc, run_dir = tool_run(self.tmp, inv, lic, ["--allow-incomplete"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        pools = {r["pool_id"]: r for r in read_csv(run_dir / "reconciliation.csv")}
        bm = pools["BM3"]                       # b-x1 has no hardware signal, counted as VM by default
        self.assertEqual((bm["used_now"], bm["used_min"], bm["used_max"]), ("3", "3", "4"))
        self.assertEqual((bm["used_all"], bm["used_online"]), ("3", "2"))   # b-m3 is Offline
        self.assertEqual(pools["VM3"]["used_excl_storageless"], "3")       # a-w4 is storageless
        codes = {(f["code"], f["pool"], f["cluster"]): f for f in read_csv(run_dir / "discrepancies.csv")}
        self.assertIn(("POOL_POSSIBLY_OVER", "BM3", ""), codes)
        self.assertEqual(codes[("NODE_TYPE_UNKNOWN", "", "bravo")]["severity"], "medium")
        # Backup breakdown: alpha has one control-plane node that is counted.
        alpha = {r["cluster"]: r for r in read_csv(run_dir / "clusters.csv")}["alpha"]
        self.assertEqual((alpha["backup_nodes_counted"], alpha["backup_control_plane_counted"]), ("5", "1"))
        # alpha has no Backup components (heuristic), bravo has a px-backup namespace.
        self.assertIn(("BACKUP_NOT_DETECTED", "", "alpha"), codes)
        self.assertNotIn(("BACKUP_NOT_DETECTED", "", "bravo"), codes)
        self.assertIn("Includes 1 control-plane", (run_dir / "summary.md").read_text())

    # --- history: migration, peak, p95, gaps -----------------------------------------------
    def test_history_peak_p95_gaps_and_migration(self):
        now = dt_now()
        out = Path(self.tmp, "out")
        out.mkdir()
        header = ["collected_at", "cluster", "environment", "kube_system_uid", "px_cluster_uids"] + plr.COUNT_KEYS
        with open(out / "history.csv", "w", newline="") as fh:       # 1.0.0 format: no run_id column
            w = csv.DictWriter(fh, fieldnames=header)
            w.writeheader()
            for days, vm in ((3, 2), (2, 6), (1, 3)):
                row = {k: 0 for k in plr.COUNT_KEYS}
                row.update({"all_vm": vm, "online_vm": vm, "collected_at": stamp(now, days), "cluster": "alpha"})
                w.writerow(row)
        inv = {"clusters": [{"name": "alpha", "context": "ctx-a", "license_pool": "VM5"}]}
        lic = "pool_id,product,unit,quantity,term_start,term_end\nVM5,Portworx Enterprise VM,vm_nodes,5,2026-01-01,2026-12-31\n"
        proc, run_dir = tool_run(self.tmp, inv, lic, ["--average-days", "30", "--history-gap-hours", "12"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        pool = read_csv(run_dir / "reconciliation.csv")[0]
        self.assertEqual((pool["peak_used"], pool["p95_used"], pool["history_runs"]), ("6", "6", "4"))
        self.assertEqual(pool["avg_used"], "3.8")                         # (2 + 6 + 3 + 4) / 4 = 3.75
        codes = {f["code"] for f in read_csv(run_dir / "discrepancies.csv")}
        self.assertIn("POOL_PEAK_OVER", codes)
        self.assertIn("HISTORY_GAPS", codes)
        hist = read_csv(out / "history.csv")
        self.assertEqual(list(hist[0].keys()), plr.HISTORY_FIELDS)          # old file was migrated in place
        self.assertEqual(len(hist), 4)

    # --- review fixes (peer review of 1.1.0) -------------------------------------------------
    def _history(self, rows):
        out = Path(self.tmp, "out")
        out.mkdir(exist_ok=True)
        header = ["collected_at", "cluster", "environment", "kube_system_uid", "px_cluster_uids"] + plr.COUNT_KEYS
        with open(out / "history.csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=header)
            w.writeheader()
            for days, vm in rows:
                row = {k: 0 for k in plr.COUNT_KEYS}
                row.update({"all_vm": vm, "online_vm": vm, "collected_at": stamp(dt_now(), days), "cluster": "alpha"})
                w.writerow(row)

    def test_current_overage_is_not_hidden_by_a_low_average(self):
        self._history([(d, 1) for d in range(1, 8)])
        inv = {"clusters": [{"name": "alpha", "context": "ctx-a", "license_pool": "VM3"}]}
        lic = "pool_id,product,unit,quantity,term_start,term_end\nVM3,Portworx Enterprise VM,vm_nodes,3,2026-01-01,2026-12-31\n"
        proc, run_dir = tool_run(self.tmp, inv, lic, ["--average-days", "30", "--fail-on", "high"])
        pool = read_csv(run_dir / "reconciliation.csv")[0]
        self.assertEqual(pool["status"], "OVER_ENTITLEMENT")          # 4 nodes now vs 3 entitled
        self.assertEqual(proc.returncode, 2)
        codes = {f["code"] for f in read_csv(run_dir / "discrepancies.csv")}
        self.assertIn("POOL_OVER_ENTITLEMENT", codes)
        self.assertNotIn("POOL_UNDERUTILIZED", codes)
        self.assertLess(float(pool["headroom"]), 0)

    def test_credentials_are_never_stored(self):
        inv = {"clusters": [{"name": "alpha", "context": "ctx-a"}]}
        proc, run_dir = tool_run(self.tmp, inv, "pool_id,unit,quantity\n", ["--full-resources"])
        text = (run_dir / "report.json").read_text()
        for secret in ("AKIAFAKESECRETVALUE", "PAIRINGTOKEN123", "k8s.remote.acme-corp.internal"):
            self.assertNotIn(secret, text)
        self.assertIn("AWS_SECRET_ACCESS_KEY", text)                   # the variable name stays, the value does not
        self.assertEqual(plr.scrub_sensitive({"spec": {"env": [{"name": "A", "value": "x"}]}})["spec"]["env"][0]["value"],
                         "[removed]")

    def test_redaction_covers_hosts_keys_and_does_not_corrupt(self):
        inv = {"clusters": [{"name": "portworx", "context": "ctx-a", "environment": "acme-prod", "notes": "ACME corp",
                             "license_pool": "VM-POOL"}]}
        lic = "pool_id,product,unit,quantity\nVM-POOL,Portworx Enterprise VM,vm_nodes,10\n"
        proc, run_dir = tool_run(self.tmp, inv, lic, ["--redact", "--redact-salt", "s", "--full-resources"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for path in run_dir.iterdir():
            text = path.read_text()
            for leak in ("acme-corp", "acme-prod", "registry.", "proxy.", "px-csi-db", "ACME corp", "AKIAFAKE"):
                self.assertNotIn(leak, text, f"{leak} leaked into {path.name}")
        report = json.loads((run_dir / "report.json").read_text())
        rec = report["clusters"][0]
        self.assertEqual(rec["px_storageclasses"][0]["provisioner"], "pxd.portworx.com")   # not corrupted by the name
        self.assertNotEqual(rec["px_namespaces"][0], "portworx")                            # namespace is hashed
        self.assertTrue(all(v["items"] == [] for v in rec["resources"].values()))

    def test_redaction_review_round_two(self):
        inv = {"clusters": [{"name": "alpha", "context": "ctx-a", "environment": "prod", "license_pool": "P"},
                            {"name": "e1", "context": "ctx-e", "license_pool": "P"},
                            {"name": "charlie", "context": "ctx-c", "license_pool": "P"}]}
        lic = "pool_id,product,unit,quantity\nP,Portworx Enterprise VM,vm_nodes,10\n"
        proc, run_dir = tool_run(self.tmp, inv, lic, ["--redact", "--redact-salt", "s", "--pxctl", "--allow-incomplete"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        files = list(run_dir.iterdir()) + [Path(self.tmp, "out", "history.csv")]
        for path in files:
            text = path.read_text()
            for leak in ("Forbidden", "i/o timeout", "alpha", "px-cluster-a-w1", "e1=", "(e1)", ",prod,", "\nprod,"):
                self.assertNotIn(leak, text, f"{leak!r} leaked into {path.name}")
        report = json.loads((run_dir / "report.json").read_text())
        self.assertTrue(report["options"]["redact"])
        self.assertEqual(report["clusters"][0]["kubernetes_version"], "v1.30.4")       # versions are not hosts
        proc2, run2 = run_new(["--from-report", str(run_dir / "report.json"), "--licenses", "licenses.csv",
                               "--as-of", "2026-12-07", "--out", "out", "--quiet", "--allow-incomplete"], self.tmp)
        self.assertTrue(json.loads((run2 / "manifest.json").read_text())["redacted"])

    def test_scrub_misses_nothing_obvious(self):
        out = plr.scrub_sensitive({"location": {"azureConfig": {"storageAccountKey": "K"},
                                                 "googleConfig": {"accountKey": "K2"}, "encryptionKey": "E",
                                                 "encryptionV2Key": "E2", "path": "bucket"}})
        self.assertEqual(out["location"]["path"], "bucket")
        self.assertNotIn("K", json.dumps(out["location"]["azureConfig"]).replace("[removed]", "").replace("Key", ""))
        self.assertEqual(out["location"]["encryptionKey"], "[removed]")
        self.assertEqual(out["location"]["encryptionV2Key"], "[removed]")
        self.assertEqual(out["location"]["googleConfig"]["accountKey"], "[removed]")

    def test_empty_salt_is_an_error(self):
        Path(self.tmp, "out").mkdir()
        Path(self.tmp, "out", ".redact-salt").write_text("")
        proc, _ = tool_run(self.tmp, {"clusters": [{"name": "alpha", "context": "ctx-a"}]}, "pool_id,unit,quantity\n",
                           ["--redact"])
        self.assertEqual(proc.returncode, 4)
        self.assertIn("empty", proc.stderr)

    def test_salt_file_is_private(self):
        tool_run(self.tmp, {"clusters": [{"name": "alpha", "context": "ctx-a"}]}, "pool_id,unit,quantity\n", ["--redact"])
        salt = Path(self.tmp, "out", ".redact-salt")
        self.assertTrue(salt.exists())
        if os.name == "posix":
            self.assertEqual(salt.stat().st_mode & 0o077, 0)

    def test_redacted_report_keeps_pool_assignment_from_cluster_match(self):
        inv = {"clusters": [{"name": "alpha", "context": "ctx-a"}]}
        lic = "pool_id,product,unit,quantity,cluster_match\nVM,Portworx Enterprise VM,vm_nodes,10,alp*\n"
        proc, run_dir = tool_run(self.tmp, inv, lic, ["--redact", "--redact-salt", "s"])
        proc2, run2 = run_new(["--from-report", str(run_dir / "report.json"), "--licenses", "licenses.csv",
                               "--as-of", "2026-12-07", "--out", "out", "--quiet"], self.tmp)
        pool = read_csv(run2 / "reconciliation.csv")[0]
        self.assertEqual(pool["used_now"], "4")                          # not NO_CLUSTERS / 0

    def test_duplicate_context_keeps_the_most_complete_read(self):
        inv = {"clusters": [{"name": "limited", "context": "ctx-a-limited", "license_pool": "VM-POOL"},
                            {"name": "alpha", "context": "ctx-a"}]}
        lic = "pool_id,product,unit,quantity\nVM-POOL,Portworx Enterprise VM,vm_nodes,10\n"
        proc, run_dir = tool_run(self.tmp, inv, lic)
        self.assertEqual(proc.returncode, 0, proc.stderr)               # no exit 3: the complete read was kept
        clusters = {r["cluster"]: r for r in read_csv(run_dir / "clusters.csv")}
        self.assertEqual(clusters["limited"]["duplicate_of"], "alpha")
        self.assertEqual(clusters["alpha"]["assigned_pools"], "VM-POOL")  # assignment carried over
        pool = read_csv(run_dir / "reconciliation.csv")[0]
        self.assertEqual((pool["used_now"], pool["complete"]), ("4", "yes"))

    def test_failed_pod_is_not_counted(self):
        inv = {"clusters": [{"name": "alpha", "context": "ctx-a"}]}
        proc, run_dir = tool_run(self.tmp, inv, "pool_id,unit,quantity\n")
        alpha = read_csv(run_dir / "clusters.csv")[0]
        self.assertEqual(alpha["px_nodes_total"], "4")                    # evicted pod on the control plane ignored

    def test_exit_4_for_usage_and_input_errors(self):
        self.assertEqual(run(["--bogus"], self.tmp).returncode, 4)
        Path(self.tmp, "inventory.json").write_text(json.dumps({"clusters": [{"name": "a", "context": "c",
                                                                               "node_type": "baremetal"}]}))
        proc = run(["--inventory", "inventory.json", "--kubectl", FAKE, "--out", "out", "--quiet"], self.tmp)
        self.assertEqual(proc.returncode, 4)
        self.assertIn("node_type", proc.stderr)
        self.assertEqual(run(["--inventory", "x", "--under-threshold", "5"], self.tmp).returncode, 4)

    def test_exec_guard_is_strict(self):
        k = plr.Kubectl(["kubectl"], pxctl_path="/opt/pwx/bin/pxctl")
        for bad in (["exec", "-i", "p", "--", "/opt/pwx/bin/pxctl", "license", "list", "-j"],
                    ["exec", "--stdin", "p", "--", "/opt/pwx/bin/pxctl", "license", "list", "-j"],
                    ["exec", "p", "q", "--", "/opt/pwx/bin/pxctl", "license", "list", "-j"]):
            with self.assertRaises(ValueError, msg=bad):
                k._check_read_only(bad)
        sh = plr.Kubectl(["kubectl"], pxctl_path="/bin/sh")
        with self.assertRaises(ValueError):
            sh._check_read_only(["exec", "p", "--", "/bin/sh", "license", "list", "-j"])

    def test_vm_plus_bm_pools_are_not_flagged_as_double_counting(self):
        inv = {"clusters": [{"name": "alpha", "context": "ctx-a", "license_pool": "VM;BM"}]}
        lic = ("pool_id,product,unit,quantity\nVM,Portworx Enterprise VM,vm_nodes,10\n"
               "BM,Portworx Enterprise Metal,bm_nodes,10\n")
        _, run_dir = tool_run(self.tmp, inv, lic, ["--allow-incomplete"])
        codes = {f["code"] for f in read_csv(run_dir / "discrepancies.csv")}
        self.assertNotIn("CLUSTER_IN_MULTIPLE_POOLS", codes)

    # --- secrets ----------------------------------------------------------------------------
    def test_secrets_not_listed_by_default(self):
        inv = {"clusters": [{"name": "alpha", "context": "ctx-a"}]}
        proc, run_dir = tool_run(self.tmp, inv, "pool_id,unit,quantity\n")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads((run_dir / "report.json").read_text())
        alpha = report["clusters"][0]
        self.assertEqual(alpha["px_secrets"], "skipped")
        for cmd in alpha["commands"]:
            self.assertNotIn("secrets", cmd["args"])                      # the read is never even attempted
        self.assertNotIn(SECRET_B64, (run_dir / "report.json").read_text())
        self.assertTrue(plr.parse_args(["--inventory", "x", "--skip-secrets"]).skip_secrets)   # old flag still works
        self.assertFalse(plr.parse_args(["--inventory", "x", "--include-secrets"]).skip_secrets)

    # --- redaction --------------------------------------------------------------------------
    def test_redaction_hashes_names_and_keeps_numbers(self):
        extra = ["--allow-incomplete", "--average-days", "30"]
        _, plain_dir = tool_run(self.tmp, INVENTORY, LICENSES, extra)
        plain_pools = {r["pool_id"]: r["used_now"] for r in read_csv(plain_dir / "reconciliation.csv")}
        with tempfile.TemporaryDirectory() as tmp2:
            red = ["--redact", "--redact-salt", "test-salt"] + extra
            tool_run(tmp2, INVENTORY, LICENSES, red)
            proc, run_dir = tool_run(tmp2, INVENTORY, LICENSES, red)       # second run: history lines up
            self.assertEqual(proc.returncode, 0, proc.stderr)
            files = [p for p in Path(tmp2, "out").rglob("*") if p.is_file()]
            for path in files:
                text = path.read_text()
                for secret in ("alpha", "bravo", "charlie", "delta", "a-w1", "b-m1", "b-gone", "ctx-a", "ctx-b",
                               "10.0.0.9", "ks-uid-a", "px-uid-a", "vsphere://"):
                    self.assertNotIn(secret, text, f"{secret} leaked into {path.name}")
            self.assertIn("cluster-", (run_dir / "clusters.csv").read_text())
            pools = {r["pool_id"]: r for r in read_csv(run_dir / "reconciliation.csv")}
            self.assertEqual({k: v["used_now"] for k, v in pools.items()}, plain_pools)
            self.assertGreaterEqual(int(pools["VM-POOL"]["avg_samples_per_cluster"].split("/")[0]), 2)
            manifest = json.loads((run_dir / "manifest.json").read_text())
            self.assertTrue(manifest["redacted"])
            self.assertEqual((manifest["command_line"], manifest["run_on"]), ("redacted", "redacted"))
            self.assertIn("hashed", (run_dir / "summary.md").read_text())

    # --- manifest ---------------------------------------------------------------------------
    def test_manifest_hashes_match_files(self):
        proc, run_dir = tool_run(self.tmp, INVENTORY, LICENSES, ["--allow-incomplete"])
        manifest = json.loads((run_dir / "manifest.json").read_text())
        self.assertEqual(manifest["version"], plr.TOOL_VERSION)
        self.assertEqual(manifest["inputs"]["licenses"]["sha256"], plr.sha256_file(Path(self.tmp, "licenses.csv")))
        self.assertEqual(manifest["inputs"]["inventory"]["sha256"], plr.sha256_file(Path(self.tmp, "inventory.json")))
        names = {o["file"] for o in manifest["outputs"]}
        self.assertTrue({"report.json", "summary.md", "reconciliation.csv", "discrepancies.csv"} <= names)
        for o in manifest["outputs"]:
            self.assertEqual(o["sha256"], plr.sha256_file(run_dir / o["file"]), o["file"])
        self.assertNotIn("manifest.json", names)
        self.assertEqual(manifest["kubectl_client"], "v1.30.0")
        (run_dir / "clusters.csv").write_text("tampered")                 # any change is detectable
        self.assertNotEqual(plr.sha256_file(run_dir / "clusters.csv"),
                            next(o["sha256"] for o in manifest["outputs"] if o["file"] == "clusters.csv"))

    # --- exit codes and summary -------------------------------------------------------------
    def test_exit_3_when_a_cluster_is_unreachable(self):
        proc, run_dir = tool_run(self.tmp, INVENTORY, LICENSES)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        text = (run_dir / "summary.md").read_text()
        self.assertTrue(text.splitlines()[2].startswith("**Collection:"), text.splitlines()[:4])
        self.assertIn("## Sizing notes", text)
        self.assertIn("Over entitlement", text)

    # --- license file validation ------------------------------------------------------------
    def test_license_file_validation(self):
        p = Path(self.tmp, "l.csv")
        p.write_text("pool_id,unit,quantity,term_start,term_end\nX,vm_nodes,-1,,\n")
        with self.assertRaises(SystemExit):
            plr.load_licenses(p)
        p.write_text("pool_id,unit,quantity,term_start,term_end\nX,vm_nodes,5,2026-12-31,2026-01-01\n")
        with self.assertRaises(SystemExit):
            plr.load_licenses(p)
        p.write_text("pool_id,product,unit,quantity,term_start,term_end,contract\n"
                     "X,Portworx Enterprise VM,vm_nodes,5,2026-01-01,2026-12-31,C1\n"
                     "X,Portworx Enterprise VM,vm_nodes,5,2026-01-01,2026-12-31,C1\n"
                     "X,Portworx Enterprise VM,vm_nodes,0,2026-01-01,2026-12-31,C2\n"
                     "B,Portworx Backup,vm_nodes,5,2026-01-01,2026-12-31,C3\n"
                     "N,Portworx Enterprise VM,backup_nodes,5,2026-01-01,2026-12-31,C4\n")
        pools = plr.load_licenses(p)
        self.assertTrue(any("duplicates an earlier line" in w for w in pools["X"]["warnings"]))
        self.assertTrue(any("quantity 0" in w for w in pools["X"]["warnings"]))
        self.assertTrue(any("looks like Portworx Backup" in w for w in pools["B"]["warnings"]))
        self.assertTrue(any("does not mention Backup" in w for w in pools["N"]["warnings"]))

    def test_license_warnings_become_findings(self):
        inv = {"clusters": [{"name": "alpha", "context": "ctx-a", "license_pool": "X"}]}
        lic = ("pool_id,product,unit,quantity,term_start,term_end,contract\n"
               "X,Portworx Enterprise VM,vm_nodes,5,2026-01-01,2026-12-31,C1\n"
               "X,Portworx Enterprise VM,vm_nodes,5,2026-01-01,2026-12-31,C1\n")
        proc, run_dir = tool_run(self.tmp, inv, lic)
        findings = read_csv(run_dir / "discrepancies.csv")
        self.assertTrue(any(f["code"] == "LICENSE_FILE_WARNING" and f["pool"] == "X" for f in findings))


def dt_now():
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


def stamp(now, days_ago):
    import datetime
    return (now - datetime.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


if __name__ == "__main__":
    unittest.main(verbosity=2)
