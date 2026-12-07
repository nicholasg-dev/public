#!/usr/bin/env python3
"""
px_license_reconcile.py: Portworx License Reconciliation Tool.

Read-only Portworx inventory and license reconciliation across your Kubernetes clusters.
See README.md for setup and usage.

What it does
  1. Connects to each cluster through kubectl (or oc) using an inventory file,
     a list of contexts, or every context in a kubeconfig.
  2. Collects Portworx resources: every API resource in a Portworx API group
     (StorageCluster, StorageNode, Stork, Autopilot, and so on), Portworx pods,
     StorageClasses, PersistentVolumes, and Portworx ConfigMaps and Secrets.
  3. Writes one consolidated report (JSON plus CSV files) per run.
  4. Reconciles measured Portworx nodes against purchased license pools and
     lists every discrepancy with a severity.

Safety
  Read-only. The only kubectl commands it can run are: version, api-resources,
  config get-contexts, get, and (only with --pxctl) one
  `kubectl exec <portworx pod> -- pxctl license list -j` per cluster, which
  reads license state. Commands are checked against this allow-list before
  they run. Nothing is created, changed, or deleted.
  Secrets are not listed unless you pass --include-secrets. Even then, secret values are never stored or
  printed: only names, types, and key names.

Trust and audit
  A cluster whose critical reads fail (node list, StorageNode list, Portworx pods, API discovery) is reported as
  incomplete and its pools are flagged, so missing access can never look like low usage. Every run writes a
  manifest.json with SHA-256 hashes of its outputs and inputs (it detects accidental changes; it is not signed).
  --redact hashes names and masks hosts and addresses on a best-effort basis: review before sharing.

Exit codes
  0 ok, 1 no cluster collected, 2 finding at or above --fail-on, 3 incomplete or unreachable cluster,
  4 usage error, bad input file, or unexpected failure.

Requirements
  Python 3.8 or later and kubectl (or oc) on PATH. No third-party packages.
"""

import argparse
import copy
import csv
import datetime as dt
import fnmatch
import getpass
import hashlib
import json
import math
import os
import platform
import re
import shlex
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

TOOL_VERSION = "1.1.2"

# API groups treated as Portworx: *.libopenstorage.org (operator, Stork, Autopilot)
# and portworx.io / *.portworx.io / *.portworx.com (for example kdmp.portworx.com).
DEFAULT_GROUP_REGEX = r"(libopenstorage\.org|(^|\.)portworx\.(io|com))$"
PX_PROVISIONERS = {"pxd.portworx.com", "kubernetes.io/portworx-volume"}
PX_CSI_DRIVER = "pxd.portworx.com"
PX_NAME_HINT = re.compile(r"(?i)(^px[-_.]|portworx|stork|autopilot|^pxc[-_.]|kvdb)")
FULL_DETAIL_KINDS = {
    "storageclusters.core.libopenstorage.org",
    "storagenodes.core.libopenstorage.org",
}
STORAGENODES = "storagenodes.core.libopenstorage.org"
STORAGECLUSTERS = "storageclusters.core.libopenstorage.org"

# Hardware classification (heuristic; Portworx makes its own determination on each node).
# Default label keys. Use --vm-label / --bm-label to match the labels used in your clusters.
DEFAULT_VM_LABELS = ["portworx.io/hw-type-vm"]
DEFAULT_BM_LABELS = ["portworx.io/hw-type-bm", "node-role.kubernetes.io/bare-metal"]
VM_PROVIDER_PREFIXES = ("vsphere://", "azure://", "gce://", "openstack://", "kubevirt://",
                        "ovirt://", "nutanix://")
BM_PROVIDER_PREFIXES = ("metal3://", "baremetalhost://", "equinixmetal://", "packet://")
BACKUP_EXCLUDE_LABEL = "portworx.io/nobackup"
# Heuristic signals that Portworx Backup components are present on a cluster.
BACKUP_NAMESPACE_HINT = re.compile(r"(?i)(px-?backup|pxcentral)")
BACKUP_API_HINT = "kdmp.portworx.com"

UNITS = {"vm_nodes", "bm_nodes", "nodes", "backup_nodes"}
NODE_UNIT_FAMILY = {"vm_nodes", "bm_nodes", "nodes"}
SEVERITY_RANK = {"high": 3, "medium": 2, "low": 1, "info": 0}
COUNT_KEYS = ["all_vm", "all_bm", "all_unknown", "online_vm", "online_bm", "online_unknown",
              "backup_all", "backup_ready"]

STATUS_LABELS = {
    "WITHIN_ENTITLEMENT": "Within entitlement",
    "OVER_ENTITLEMENT": "Over entitlement",
    "UNDER_THRESHOLD": "Under threshold",
    "NO_CLUSTERS": "No clusters assigned",
    "NOT_ACTIVE": "No active license line",
    "INCOMPLETE_DATA": "Incomplete data",
}

READ_ONLY_VERBS = {"version", "api-resources", "get", "config", "exec"}

_print_lock = threading.Lock()


def log(msg, quiet=False):
    if not quiet:
        with _print_lock:
            print(msg, file=sys.stderr, flush=True)


def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def iso(ts):
    return ts.isoformat().replace("+00:00", "Z")


def g(obj, *path, default=None):
    """Safe nested lookup."""
    cur = obj
    for key in path:
        if isinstance(cur, dict) and key in cur:
            cur = cur[key]
        else:
            return default
    return cur


def as_list(value):
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v)]
    return [v.strip() for v in str(value).split(";") if v.strip()]


_QTY_SUFFIX = {"Ki": 2 ** 10, "Mi": 2 ** 20, "Gi": 2 ** 30, "Ti": 2 ** 40, "Pi": 2 ** 50, "Ei": 2 ** 60,
               "n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9,
               "T": 1e12, "P": 1e15, "E": 1e18}


def parse_quantity(q):
    """Parse a Kubernetes resource quantity ("100Gi", "1.5T", "1073741824") into a float."""
    if q is None:
        return None
    if isinstance(q, (int, float)):
        return float(q)
    m = re.fullmatch(r"\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*([KMGTPE]i|[numkKMGTPE]?)\s*", str(q))
    if not m:
        return None
    return float(m.group(1)) * _QTY_SUFFIX[m.group(2)]


def tib(nbytes):
    return round(nbytes / 2 ** 40, 3) if nbytes else 0


def parse_date(value):
    if not value:
        return None
    value = str(value).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unrecognized date {value!r} (use YYYY-MM-DD)")


def parse_timestamp(value):
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


# --------------------------------------------------------------------------------------
# kubectl wrapper (allow-listed, read-only)
# --------------------------------------------------------------------------------------
class KubectlError(Exception):
    pass


class Kubectl:
    def __init__(self, kubectl_cmd, kubeconfig=None, context=None, timeout=60, pxctl_path=None):
        self.base = list(kubectl_cmd)
        if kubeconfig:
            self.base += ["--kubeconfig", str(Path(kubeconfig).expanduser())]
        if context:
            self.base += ["--context", context]
        self.timeout = timeout
        self.pxctl_path = pxctl_path
        self.log = []

    def _check_read_only(self, args):
        verb = args[0]
        if verb not in READ_ONLY_VERBS:
            raise ValueError(f"refusing non read-only kubectl verb: {verb}")
        if verb == "config" and args[1:2] != ["get-contexts"]:
            raise ValueError("only 'kubectl config get-contexts' is allowed")
        if verb == "exec":
            cmd = args[args.index("--") + 1:] if "--" in args else []
            if not cmd or cmd[0] != self.pxctl_path or cmd[1:] != ["license", "list", "-j"] \
                    or Path(cmd[0]).name != "pxctl":
                raise ValueError("only 'pxctl license list -j' may be run through kubectl exec")
            pre = args[1:args.index("--")]
            # kubectl exec <pod> [-n <ns>] [-c <container>] -- cmd ; no stdin/tty or other flags
            allowed_flags = {"-n", "--namespace", "-c", "--container"}
            i = 0
            positional = 0
            while i < len(pre):
                if pre[i] in allowed_flags:
                    i += 2
                elif pre[i].startswith("-"):
                    raise ValueError(f"refusing kubectl exec flag: {pre[i]}")
                else:
                    positional += 1
                    i += 1
            if positional != 1:
                raise ValueError("kubectl exec must name exactly one pod")

    def run(self, args, allow_partial=False):
        self._check_read_only(args)
        cmd = self.base + [f"--request-timeout={self.timeout}s"] + list(args)
        started = time.time()
        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True, timeout=self.timeout + 30)
        except subprocess.TimeoutExpired:
            self.log.append({"args": list(args), "rc": "timeout", "seconds": round(time.time() - started, 1)})
            raise KubectlError(f"{' '.join(args)}: timed out after {self.timeout + 30}s")
        except FileNotFoundError:
            raise KubectlError(f"kubectl binary not found: {self.base[0]}")
        self.log.append({"args": list(args), "rc": proc.returncode, "seconds": round(time.time() - started, 1)})
        if proc.returncode != 0 and not (allow_partial and proc.stdout.strip()):
            err = (proc.stderr.strip().splitlines() or ["no error output"])[-1]
            raise KubectlError(f"{' '.join(args)}: {err}")
        return proc.stdout

    def json(self, args, **kw):
        out = self.run(args, **kw)
        try:
            return json.loads(out)
        except ValueError as exc:
            raise KubectlError(f"{' '.join(args)}: output was not JSON ({exc})")


# --------------------------------------------------------------------------------------
# Inventory and license loading
# --------------------------------------------------------------------------------------
def load_cluster_specs(opts):
    specs = []
    if opts.inventory:
        with open(opts.inventory, encoding="utf-8") as fh:
            data = json.load(fh)
        defaults = data.get("defaults", {})
        for entry in data.get("clusters", []):
            spec = dict(defaults)
            spec.update(entry)
            if spec.get("enabled", True) is False:
                continue
            if not spec.get("name"):
                spec["name"] = spec.get("context") or "default"
            nt = str(spec.get("node_type") or "auto").lower()
            if nt not in ("auto", "vm", "bm"):
                raise SystemExit(f"error: cluster '{spec['name']}': node_type must be auto, vm, or bm (got '{nt}')")
            specs.append(spec)
    if opts.contexts:
        for ctx in [c.strip() for c in opts.contexts.split(",") if c.strip()]:
            specs.append({"name": ctx, "context": ctx, "kubeconfig": opts.kubeconfig})
    if opts.all_contexts:
        k = Kubectl(opts.kubectl_cmd, opts.kubeconfig, None, opts.timeout)
        out = k.run(["config", "get-contexts", "-o", "name"])
        for ctx in [c.strip() for c in out.splitlines() if c.strip()]:
            specs.append({"name": ctx, "context": ctx, "kubeconfig": opts.kubeconfig})
    seen, unique = set(), []
    for spec in specs:
        key = (str(spec.get("kubeconfig") or ""), spec.get("context") or "", spec["name"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(spec)
    names = [s["name"] for s in unique]
    dupes = sorted({n for n in names if names.count(n) > 1})
    if dupes:
        raise SystemExit(f"error: cluster names must be unique; duplicated: {', '.join(dupes)}")
    return unique


def load_licenses(path):
    """Purchased licenses CSV. Rows sharing a pool_id are summed (one row per contract line)."""
    pools = {}
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        missing = {"pool_id", "unit", "quantity"} - set(reader.fieldnames or [])
        if missing:
            raise SystemExit(f"error: {path} is missing columns: {', '.join(sorted(missing))}")
        for lineno, row in enumerate(reader, start=2):
            pool_id = (row.get("pool_id") or "").strip()
            if not pool_id or pool_id.startswith("#"):
                continue
            unit = (row.get("unit") or "").strip().lower()
            if unit not in UNITS:
                raise SystemExit(f"error: {path}:{lineno}: unit must be one of {sorted(UNITS)}")
            try:
                qty = float(row.get("quantity") or 0)
                start = parse_date(row.get("term_start"))
                end = parse_date(row.get("term_end"))
            except ValueError as exc:
                raise SystemExit(f"error: {path}:{lineno}: {exc}")
            if qty < 0:
                raise SystemExit(f"error: {path}:{lineno}: quantity must not be negative")
            if start and end and end < start:
                raise SystemExit(f"error: {path}:{lineno}: term_end {end} is before term_start {start}")
            pool = pools.setdefault(pool_id, {"pool_id": pool_id, "product": "", "unit": unit, "lines": [],
                                               "cluster_match": [], "contracts": [], "warnings": []})
            if pool["unit"] != unit:
                raise SystemExit(f"error: {path}:{lineno}: pool {pool_id} mixes units "
                                 f"({pool['unit']} and {unit}); use separate pools")
            pool["product"] = pool["product"] or (row.get("product") or "").strip()
            line = {"quantity": qty, "term_start": start, "term_end": end,
                    "contract": (row.get("contract") or "").strip(),
                    "notes": (row.get("notes") or "").strip()}
            if qty == 0:
                pool["warnings"].append(f"line {lineno} has quantity 0 and adds no entitlement.")
            if any(l["quantity"] == qty and l["term_start"] == start and l["term_end"] == end
                   and l["contract"] == line["contract"] for l in pool["lines"]):
                pool["warnings"].append(f"line {lineno} duplicates an earlier line (same quantity, term, and "
                                        "contract); entitlement is counted twice. Remove it if it is a double entry.")
            pool["lines"].append(line)
            for pattern in as_list(row.get("cluster_match")):
                if pattern not in pool["cluster_match"]:
                    pool["cluster_match"].append(pattern)
            contract = (row.get("contract") or "").strip()
            if contract and contract not in pool["contracts"]:
                pool["contracts"].append(contract)
    for pool in pools.values():
        product = pool["product"].lower()
        if product and "backup" in product and pool["unit"] != "backup_nodes":
            pool["warnings"].append(f"product '{pool['product']}' looks like Portworx Backup but the unit is "
                                    f"'{pool['unit']}'. Backup pools normally use backup_nodes.")
        if product and "backup" not in product and pool["unit"] == "backup_nodes":
            pool["warnings"].append(f"unit is backup_nodes but product '{pool['product']}' does not mention Backup.")
    return pools


# --------------------------------------------------------------------------------------
# Collection
# --------------------------------------------------------------------------------------
# Field names that can carry credentials (Stork ClusterPair config and tokens, BackupLocation keys, inline
# StorageCluster env values, and so on). Licensing does not need any of them, so they are never stored.
_SENSITIVE_KEY = re.compile(r"(?i)(secret|token|passw|credential|api[-_]?key|access[-_]?key|private[-_]?key|"
                            r"kubeconfig|certificate|^config$|^data$|^stringdata$|.key$|^keys$|^auth)")


def scrub_sensitive(value):
    """Return a copy with env var values, valueFrom, and credential-looking fields replaced."""
    if isinstance(value, list):
        return [scrub_sensitive(v) for v in value]
    if isinstance(value, dict):
        out = {}
        env_like = "name" in value and ("value" in value or "valueFrom" in value)
        for key, val in value.items():
            if env_like and key in ("value", "valueFrom"):
                out[key] = "[removed]"
            elif _SENSITIVE_KEY.search(str(key)) and key not in ("secretKeyRef",):
                out[key] = "[removed]"
            else:
                out[key] = scrub_sensitive(val)
        return out
    return value


def slim(obj):
    obj = json.loads(json.dumps(obj))
    meta = obj.get("metadata", {})
    meta.pop("managedFields", None)
    ann = meta.get("annotations") or {}
    ann.pop("kubectl.kubernetes.io/last-applied-configuration", None)
    return scrub_sensitive(obj)


def summary_item(obj):
    status = obj.get("status") if isinstance(obj.get("status"), dict) else {}
    phase = next((status.get(k) for k in ("phase", "status", "state") if isinstance(status.get(k), str)), "")
    return {"namespace": g(obj, "metadata", "namespace", default=""),
            "name": g(obj, "metadata", "name", default=""),
            "created": g(obj, "metadata", "creationTimestamp", default=""),
            "phase": phase}


def is_px_related(obj):
    name = g(obj, "metadata", "name", default="")
    if PX_NAME_HINT.search(name):
        return True
    labels = g(obj, "metadata", "labels", default={}) or {}
    for key, val in labels.items():
        if re.search(r"(?i)portworx|stork|autopilot", f"{key}={val}"):
            return True
    for ref in g(obj, "metadata", "ownerReferences", default=[]) or []:
        if ref.get("kind") == "StorageCluster" or "libopenstorage" in (ref.get("apiVersion") or ""):
            return True
    return False


def classify_node(node, override, vm_labels, bm_labels):
    """Return (node_type, source). VM labels win over BM labels, matching the Portworx override rule."""
    if override in ("vm", "bm"):
        return override, "inventory override"
    labels = g(node, "metadata", "labels", default={}) or {}
    truthy = ("", "true", "1", "yes")
    for key in vm_labels:
        if key in labels and str(labels[key]).lower() in truthy:
            return "vm", f"label {key}"
    for key in bm_labels:
        if key in labels and str(labels[key]).lower() in truthy:
            return "bm", f"label {key}"
    itype = labels.get("node.kubernetes.io/instance-type") or labels.get("beta.kubernetes.io/instance-type") or ""
    if itype.endswith(".metal") or ".metal-" in itype:
        return "bm", "instance-type"
    provider = g(node, "spec", "providerID", default="") or ""
    if provider.startswith(BM_PROVIDER_PREFIXES):
        return "bm", "providerID"
    if provider.startswith(VM_PROVIDER_PREFIXES) or provider.startswith("aws://"):
        return "vm", "providerID"
    return "unknown", "undetermined"


def node_summary(node, override, vm_labels, bm_labels):
    labels = g(node, "metadata", "labels", default={}) or {}
    keep = {k: v for k, v in labels.items()
            if k.startswith(("portworx.io/", "px/", "node-role.kubernetes.io/", "topology.kubernetes.io/"))
            or k in ("node.kubernetes.io/instance-type", "kubernetes.io/arch", "kubernetes.io/os")}
    ready = any(c.get("type") == "Ready" and c.get("status") == "True"
                for c in g(node, "status", "conditions", default=[]) or [])
    node_type, source = classify_node(node, override, vm_labels, bm_labels)
    return {
        "name": g(node, "metadata", "name", default=""),
        "ready": ready,
        "unschedulable": bool(g(node, "spec", "unschedulable", default=False)),
        "control_plane": any(k in labels for k in ("node-role.kubernetes.io/control-plane",
                                                    "node-role.kubernetes.io/master")),
        "provider_id": g(node, "spec", "providerID", default="") or "",
        "instance_type": labels.get("node.kubernetes.io/instance-type", ""),
        "node_type": node_type,
        "node_type_source": source,
        "nobackup": str(labels.get(BACKUP_EXCLUDE_LABEL, "")).lower() == "true",
        "kubelet_version": g(node, "status", "nodeInfo", "kubeletVersion", default=""),
        "os_image": g(node, "status", "nodeInfo", "osImage", default=""),
        "kernel": g(node, "status", "nodeInfo", "kernelVersion", default=""),
        "container_runtime": g(node, "status", "nodeInfo", "containerRuntimeVersion", default=""),
        "cpu": g(node, "status", "capacity", "cpu", default=""),
        "memory": g(node, "status", "capacity", "memory", default=""),
        "labels": keep,
    }


def parse_pxctl_license(doc, pod_ref):
    rows = doc.get("result", []) if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
    rows = [r for r in rows if isinstance(r, dict)]

    def find(pred):
        return next((r for r in rows if pred(r)), None)

    nodes_row = find(lambda r: r.get("Name") == "Nodes" or
                     str(r.get("Description", "")).lower().startswith("number of nodes"))
    sku_row = find(lambda r: "product sku" in f"{r.get('Name', '')} {r.get('Description', '')}".lower())
    nodes_max = None
    if nodes_row and str(nodes_row.get("Enablement", "")).strip().isdigit():
        nodes_max = int(str(nodes_row["Enablement"]).strip())
    return {
        "pod": pod_ref,
        "nodes_max": nodes_max,
        "license_type": (nodes_row or {}).get("Type", ""),
        "expiry": (nodes_row or {}).get("Expiry") or "",
        "product_sku": ((sku_row or {}).get("Enablement") or (sku_row or {}).get("Type") or ""),
        "notices": sorted({r.get("Notice") for r in rows if r.get("Notice")}),
        "rows": rows,
    }


def storage_role(sn):
    if not sn:
        return "unknown"
    attrs = g(sn, "status", "nodeAttributes", default={}) or {}
    if isinstance(attrs.get("storage"), bool):
        return "storage" if attrs["storage"] else "storageless"
    total = parse_quantity(g(sn, "status", "storage", "totalSize"))
    if total is not None:
        return "storage" if total > 0 else "storageless"
    return "unknown"


def collect_cluster(spec, opts):
    k = Kubectl(opts.kubectl_cmd, spec.get("kubeconfig"), spec.get("context"), opts.timeout, opts.pxctl_path)
    override = str(spec.get("node_type") or "auto").lower()
    rec = {
        "name": spec["name"],
        "environment": spec.get("environment", ""),
        "context": spec.get("context") or "",
        "kubeconfig": str(spec.get("kubeconfig") or ""),
        "license_pools": as_list(spec.get("license_pool")),
        "node_type_override": override,
        "notes": spec.get("notes", ""),
        "collected_at": iso(utcnow()),
        "status": "ok",
        "errors": [],
        "warnings": [],
        # Reads that must succeed for the counts to be trustworthy. A failure marks the cluster incomplete.
        "incomplete_reasons": [],
    }

    def attempt(label, fn, default=None, critical=False):
        try:
            return fn()
        except KubectlError as exc:
            rec["errors"].append(f"{label}: {exc}")
            if critical:
                rec["incomplete_reasons"].append(f"{label} failed")
            return default

    try:
        version = k.json(["version", "-o", "json"])
    except KubectlError as exc:
        rec["status"] = "unreachable"
        rec["errors"].append(str(exc))
        rec["commands"] = k.log
        return finalize_record(rec)
    rec["kubernetes_version"] = g(version, "serverVersion", "gitVersion", default="")
    rec["kube_system_uid"] = g(attempt("kube-system namespace",
                                       lambda: k.json(["get", "namespace", "kube-system", "-o", "json"]), {}),
                               "metadata", "uid", default="")

    # Discover every listable API resource in a Portworx API group.
    discovery = attempt("API discovery",
                        lambda: k.run(["api-resources", "--verbs=list", "-o", "name"], allow_partial=True), "",
                        critical=True)
    group_re = re.compile(opts.group_regex)
    px_kinds = sorted({n for n in discovery.split() if "." in n and group_re.search(n.split(".", 1)[1])})
    rec["px_api_resources"] = px_kinds
    resources = {}
    for kind in px_kinds:
        critical_kind = kind in (STORAGENODES, STORAGECLUSTERS)
        try:
            data = k.json(["get", kind, "--all-namespaces", "-o", "json"])
        except KubectlError as exc:
            if not critical_kind and "forbidden" in str(exc).lower():
                # The default RBAC only covers what licensing needs. The extra resource inventory is optional.
                rec["warnings"].append(f"no access to {kind}; skipped (optional resource inventory)")
            else:
                rec["errors"].append(f"list {kind}: {exc}")
                if critical_kind:
                    rec["incomplete_reasons"].append(f"list {kind} failed")
            data = None
        if data is None:
            resources[kind] = {"count": None, "items": []}
            continue
        items = data.get("items", []) or []
        full = opts.full_resources or kind in FULL_DETAIL_KINDS
        resources[kind] = {"count": len(items), "items": [slim(i) if full else summary_item(i) for i in items]}
    rec["resources"] = resources

    vm_labels = opts.vm_label or DEFAULT_VM_LABELS
    bm_labels = opts.bm_label or DEFAULT_BM_LABELS
    nodes_doc = attempt("list nodes", lambda: k.json(["get", "nodes", "-o", "json"]), None, critical=True)
    rec["nodes_list_failed"] = nodes_doc is None
    nodes = (nodes_doc or {}).get("items", [])
    rec["kubernetes_nodes"] = [node_summary(n, override, vm_labels, bm_labels) for n in nodes]

    pods_doc = attempt("list Portworx pods", lambda: k.json(
        ["get", "pods", "--all-namespaces", "-l", opts.px_pod_selector, "-o", "json"]), None, critical=True)
    pods = (pods_doc or {}).get("items", [])

    # Heuristic signals that Portworx Backup is deployed (used only to flag clusters in a Backup pool).
    ns_doc = attempt("list namespaces", lambda: k.json(["get", "namespaces", "-o", "json"]), {})
    backup_ns = sorted(g(n, "metadata", "name", default="") for n in (ns_doc or {}).get("items", []) or []
                       if BACKUP_NAMESPACE_HINT.search(g(n, "metadata", "name", default="")))
    rec["backup_signals"] = {"kdmp_api": any(BACKUP_API_HINT in kind for kind in px_kinds),
                             "namespaces": backup_ns}
    rec["portworx_pods"] = [{
        "namespace": g(p, "metadata", "namespace", default=""),
        "name": g(p, "metadata", "name", default=""),
        "node": g(p, "spec", "nodeName", default="") or "",
        "phase": g(p, "status", "phase", default=""),
        "ready": bool(g(p, "status", "containerStatuses", default=[])) and all(
            c.get("ready") for c in g(p, "status", "containerStatuses", default=[])),
        "containers": [c.get("name") for c in g(p, "spec", "containers", default=[]) or []],
    } for p in pods if g(p, "status", "phase", default="") not in ("Succeeded", "Failed")]

    scs = attempt("list StorageClasses", lambda: k.json(["get", "storageclass", "-o", "json"]), {}).get("items", [])
    px_scs = [s for s in scs if s.get("provisioner") in PX_PROVISIONERS]
    px_sc_names = {g(s, "metadata", "name") for s in px_scs}
    rec["px_storageclasses"] = [{
        "name": g(s, "metadata", "name", default=""),
        "provisioner": s.get("provisioner", ""),
        "default": g(s, "metadata", "annotations", "storageclass.kubernetes.io/is-default-class") == "true",
        "parameters": s.get("parameters", {}) or {},
        "reclaim_policy": s.get("reclaimPolicy", ""),
        "allow_expansion": bool(s.get("allowVolumeExpansion")),
    } for s in px_scs]

    pvs = attempt("list PersistentVolumes", lambda: k.json(["get", "pv", "-o", "json"]), {}).get("items", [])
    pv_summary = {"count": 0, "bytes": 0.0, "by_storageclass": {}, "by_phase": {}}
    for pv in pvs:
        spec_pv = pv.get("spec", {}) or {}
        if not (g(spec_pv, "csi", "driver") == PX_CSI_DRIVER or "portworxVolume" in spec_pv
                or spec_pv.get("storageClassName") in px_sc_names):
            continue
        size = parse_quantity(g(spec_pv, "capacity", "storage")) or 0
        sc_name = spec_pv.get("storageClassName", "") or "(none)"
        phase = g(pv, "status", "phase", default="") or "(unknown)"
        pv_summary["count"] += 1
        pv_summary["bytes"] += size
        bucket = pv_summary["by_storageclass"].setdefault(sc_name, {"count": 0, "bytes": 0.0})
        bucket["count"] += 1
        bucket["bytes"] += size
        pv_summary["by_phase"][phase] = pv_summary["by_phase"].get(phase, 0) + 1
    rec["px_persistent_volumes"] = pv_summary

    sc_items = resources.get(STORAGECLUSTERS, {}).get("items", [])
    rec["px_clusters"] = [{
        "name": g(s, "metadata", "name", default=""),
        "namespace": g(s, "metadata", "namespace", default=""),
        "cluster_name": g(s, "status", "clusterName", default=""),
        "cluster_uid": g(s, "status", "clusterUid", default=""),
        "phase": g(s, "status", "phase", default=""),
        "version": g(s, "status", "version", default=""),
        "image": g(s, "spec", "image", default=""),
    } for s in sc_items]

    px_ns = {c["namespace"] for c in rec["px_clusters"] if c["namespace"]}
    px_ns |= {p["namespace"] for p in rec["portworx_pods"] if p["namespace"]}
    px_ns |= set(as_list(spec.get("px_namespace"))) | set(opts.px_namespace or [])
    rec["px_namespaces"] = sorted(px_ns)

    configmaps, secrets = [], []
    for ns in rec["px_namespaces"]:
        data = attempt(f"list ConfigMaps in {ns}",
                       lambda ns=ns: k.json(["get", "configmaps", "-n", ns, "-o", "json"]), {})
        for cm in data.get("items", []) or []:
            if not is_px_related(cm):
                continue
            values = dict(cm.get("data") or {})
            entry = {"namespace": ns, "name": g(cm, "metadata", "name", default=""),
                     "created": g(cm, "metadata", "creationTimestamp", default=""),
                     "keys": sorted(list(values) + list((cm.get("binaryData") or {}).keys())),
                     "bytes": sum(len(str(v)) for v in values.values())}
            if opts.include_configmap_data:
                entry["data"] = {key: (v if len(str(v)) <= 4096 else str(v)[:4096] + "...[truncated]")
                                 for key, v in values.items()}
            configmaps.append(entry)
        if opts.skip_secrets:
            continue
        data = attempt(f"list Secrets in {ns}", lambda ns=ns: k.json(["get", "secrets", "-n", ns, "-o", "json"]), {})
        for sec in data.get("items", []) or []:
            if not is_px_related(sec):
                continue
            # Record metadata only. Values are discarded here and never written anywhere.
            secrets.append({"namespace": ns, "name": g(sec, "metadata", "name", default=""),
                            "type": sec.get("type", ""),
                            "created": g(sec, "metadata", "creationTimestamp", default=""),
                            "keys": sorted(set((sec.get("data") or {}).keys()) |
                                           set((sec.get("stringData") or {}).keys())),
                            "values_recorded": False})
        data = None
    rec["px_configmaps"] = configmaps
    rec["px_secrets"] = secrets if not opts.skip_secrets else "skipped"

    rec["pxctl_license"] = None
    if opts.pxctl:
        candidates = sorted(rec["portworx_pods"], key=lambda p: (not p["ready"], p["phase"] != "Running"))
        candidates = [p for p in candidates if p["phase"] == "Running"]
        if not candidates:
            rec["warnings"].append("pxctl: no running Portworx pod found")
        else:
            pod = candidates[0]
            cmd_tail = ["--", opts.pxctl_path, "license", "list", "-j"]
            container = ["-c", "portworx"] if "portworx" in pod["containers"] else []
            try:
                doc = k.json(["exec", "-n", pod["namespace"], pod["name"]] + container + cmd_tail)
                rec["pxctl_license"] = parse_pxctl_license(doc, f"{pod['namespace']}/{pod['name']}")
            except KubectlError as exc:
                rec["warnings"].append(f"pxctl license list: {exc}")

    rec["commands"] = k.log
    return finalize_record(rec)


def finalize_record(rec):
    """Derive Portworx node rows and per-cluster summary figures from collected data."""
    knodes = {n["name"]: n for n in rec.get("kubernetes_nodes", [])}
    sn_items = g(rec, "resources", STORAGENODES, "items", default=[]) or []
    sn_by = {g(s, "metadata", "name", default=""): s for s in sn_items}
    pod_by = {}
    for p in rec.get("portworx_pods", []):
        if p["node"] and (p["node"] not in pod_by or (p["ready"] and not pod_by[p["node"]]["ready"])):
            pod_by[p["node"]] = p
    rows = []
    cap_total = cap_used = 0.0
    for name in sorted(set(sn_by) | set(pod_by)):
        kn, sn, pod = knodes.get(name), sn_by.get(name), pod_by.get(name)
        phase = g(sn, "status", "phase", default="") if sn else ""
        online = (phase == "Online") if sn else bool(pod and pod["ready"])
        total = parse_quantity(g(sn, "status", "storage", "totalSize")) or 0
        used = parse_quantity(g(sn, "status", "storage", "usedSize")) or 0
        if kn is not None:
            cap_total += total
            cap_used += used
        rows.append({
            "cluster": rec["name"], "node": name, "in_kubernetes": kn is not None,
            "storagenode_phase": phase, "px_pod_ready": bool(pod and pod["ready"]), "online": online,
            "storage_role": storage_role(sn),
            "node_type": kn["node_type"] if kn else "unknown",
            "node_type_source": kn["node_type_source"] if kn else "no Kubernetes node",
            "provider_id": kn["provider_id"] if kn else "", "instance_type": kn["instance_type"] if kn else "",
            "excluded_from_backup_count": bool(kn and kn["nobackup"]),
            "capacity_tib": tib(total), "used_tib": tib(used),
        })
    rec["px_nodes"] = rows
    # If the Kubernetes node list could not be read, StorageNodes cannot be matched to nodes. Count them
    # as seen (rather than dropping every Portworx node) and mark the cluster incomplete.
    nodes_known = not rec.get("nodes_list_failed")
    rec["nodes_known"] = nodes_known
    counted = [r for r in rows if r["in_kubernetes"] or not nodes_known]
    rec["incomplete"] = bool(rec.get("incomplete_reasons"))
    kn_list = rec.get("kubernetes_nodes", [])
    counted_bk = [n for n in kn_list if not n.get("nobackup")]
    signals = rec.get("backup_signals") or {}
    backup = {
        "k8s_nodes": len(kn_list),
        "counted": len(counted_bk),
        "counted_ready": sum(1 for n in counted_bk if n.get("ready")),
        "excluded_nobackup": len(kn_list) - len(counted_bk),
        "control_plane_counted": sum(1 for n in counted_bk if n.get("control_plane")),
        "unschedulable_counted": sum(1 for n in counted_bk if n.get("unschedulable")),
        "not_ready_counted": sum(1 for n in counted_bk if not n.get("ready")),
        "detected": bool(signals.get("kdmp_api") or signals.get("namespaces")),
    }
    lic = rec.get("pxctl_license") or {}
    rec["summary"] = {
        "px_present": bool(rec.get("px_clusters") or rows),
        "k8s_nodes": len(rec.get("kubernetes_nodes", [])),
        "px_nodes_total": len(counted),
        "px_nodes_online": sum(1 for r in counted if r["online"]),
        "px_vm": sum(1 for r in counted if r["node_type"] == "vm"),
        "px_bm": sum(1 for r in counted if r["node_type"] == "bm"),
        "px_unknown_type": sum(1 for r in counted if r["node_type"] not in ("vm", "bm")),
        "px_storage": sum(1 for r in counted if r["storage_role"] == "storage"),
        "px_storageless": sum(1 for r in counted if r["storage_role"] == "storageless"),
        "stale_storagenodes": sorted(r["node"] for r in rows if not r["in_kubernetes"]) if nodes_known else [],
        "backup": backup,
        "px_capacity_tib": tib(cap_total), "px_used_tib": tib(cap_used),
        "px_pv_count": g(rec, "px_persistent_volumes", "count", default=0),
        "px_pv_tib": tib(g(rec, "px_persistent_volumes", "bytes", default=0)),
        "px_versions": sorted({c["version"] for c in rec.get("px_clusters", []) if c["version"]}),
        "pxctl_nodes_max": lic.get("nodes_max"),
        "pxctl_license_type": lic.get("license_type", ""),
        "pxctl_expiry": lic.get("expiry", ""),
    }
    rec["counts"] = cluster_counts(rec)
    return rec


def cluster_counts(rec):
    counts = {key: 0 for key in COUNT_KEYS}
    nodes_known = rec.get("nodes_known", not rec.get("nodes_list_failed"))
    for r in rec.get("px_nodes", []):
        if not r["in_kubernetes"] and nodes_known:
            continue
        t = r["node_type"] if r["node_type"] in ("vm", "bm") else "unknown"
        counts["all_" + t] += 1
        if r["online"]:
            counts["online_" + t] += 1
    for n in rec.get("kubernetes_nodes", []):
        if n.get("nobackup"):
            continue
        counts["backup_all"] += 1
        if n.get("ready"):
            counts["backup_ready"] += 1
    return counts


def collect_all(specs, opts):
    results = {}
    with ThreadPoolExecutor(max_workers=max(1, opts.workers)) as pool:
        futures = {pool.submit(collect_cluster, spec, opts): spec for spec in specs}
        for fut in as_completed(futures):
            spec = futures[fut]
            try:
                rec = fut.result()
            except Exception as exc:  # keep one broken cluster from stopping the run
                rec = finalize_record({"name": spec["name"], "environment": spec.get("environment", ""),
                                       "context": spec.get("context") or "", "kubeconfig": str(spec.get("kubeconfig") or ""),
                                       "license_pools": as_list(spec.get("license_pool")), "status": "error",
                                       "errors": [f"collector crashed: {exc!r}"], "warnings": [],
                                       "collected_at": iso(utcnow())})
            s = rec["summary"]
            log(f"  {rec['name']}: {rec['status']}"
                + (f", Portworx on {s['px_nodes_total']} nodes ({s['px_nodes_online']} online)" if s["px_present"] else
                   (", Portworx not found" if rec["status"] == "ok" else ""))
                + (f", {len(rec['errors'])} error(s)" if rec["errors"] else ""), opts.quiet)
            results[spec["name"]] = rec
    return [results[s["name"]] for s in specs]


def mark_duplicates(recs):
    """Contexts pointing at the same Kubernetes cluster (same kube-system UID) are counted once."""
    groups = {}
    for idx, rec in enumerate(recs):
        uid = rec.get("kube_system_uid")
        if rec["status"] != "ok" or not uid:
            continue
        groups.setdefault(uid, []).append((idx, rec))
    for members in groups.values():
        # Keep the most complete read (complete first, then most Kubernetes nodes seen, then listed first).
        keep = min(members, key=lambda m: (bool(m[1].get("incomplete")),
                                           -len(m[1].get("kubernetes_nodes", [])), m[0]))[1]
        for _, rec in members:
            if rec is not keep:
                rec["duplicate_of"] = keep["name"]


# --------------------------------------------------------------------------------------
# History (for averages over time)
# --------------------------------------------------------------------------------------
HISTORY_FIELDS = ["run_id", "collected_at", "cluster", "environment", "kube_system_uid",
                  "px_cluster_uids"] + COUNT_KEYS


def _migrate_history(path):
    """Rewrite an older history.csv (no run_id column) with the current header so appended rows line up."""
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        header = reader.fieldnames or []
        if header == HISTORY_FIELDS:
            return
        rows = list(reader)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=HISTORY_FIELDS, extrasaction="ignore", restval="")
        writer.writeheader()
        writer.writerows(rows)


def append_history(path, recs, run_id, name_fn=lambda v: v):
    """One row per fully collected cluster per run. Unreachable, duplicate, and incomplete clusters are skipped
    so a partial read cannot pull an average down. name_fn hashes names when --redact is used."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        _migrate_history(path)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=HISTORY_FIELDS)
        if new:
            writer.writeheader()
        for rec in recs:
            if rec["status"] != "ok" or rec.get("duplicate_of") or rec.get("incomplete"):
                continue
            row = {"run_id": run_id, "collected_at": rec["collected_at"], "cluster": name_fn(rec["name"]),
                   "environment": name_fn(rec.get("environment", "")),
                   "kube_system_uid": name_fn(rec.get("kube_system_uid", "")),
                   "px_cluster_uids": ";".join(name_fn(c["cluster_uid"]) for c in rec.get("px_clusters", [])
                                               if c["cluster_uid"])}
            row.update(rec["counts"])
            writer.writerow(row)


def load_history(path, days, now, translate=None):
    """History rows inside the window. translate maps stored (possibly hashed) cluster names to real names."""
    if not days or not path.exists():
        return []
    cutoff = now - dt.timedelta(days=days)
    translate = translate or {}
    rows = []
    with open(path, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            ts = parse_timestamp(row.get("collected_at"))
            if ts is None or ts < cutoff or ts > now + dt.timedelta(minutes=5):
                continue
            row["_ts"] = ts
            row["cluster"] = translate.get(row["cluster"], row["cluster"])
            # Rows written before run_id existed are grouped by the minute they were collected.
            row["run_id"] = row.get("run_id") or row["collected_at"][:16]
            rows.append(row)
    return rows


def averages_from_rows(rows):
    samples = {}
    for row in rows:
        samples.setdefault(row["cluster"], []).append(row)
    averages = {}
    for cluster, items in samples.items():
        averages[cluster] = {
            "samples": len(items),
            "first": min(r["collected_at"] for r in items),
            "last": max(r["collected_at"] for r in items),
            "counts": {key: sum(float(r.get(key) or 0) for r in items) / len(items) for key in COUNT_KEYS},
        }
    return averages


def runs_from_rows(rows):
    """Group history rows by run: {run_id: {"ts": datetime, "clusters": {name: counts}}}."""
    runs = {}
    for row in rows:
        run = runs.setdefault(row["run_id"], {"ts": row["_ts"], "clusters": {}})
        run["ts"] = min(run["ts"], row["_ts"])
        run["clusters"][row["cluster"]] = {key: float(row.get(key) or 0) for key in COUNT_KEYS}
    return runs


def percentile(values, pct):
    """Nearest-rank percentile of a non-empty list."""
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


# --------------------------------------------------------------------------------------
# Reconciliation
# --------------------------------------------------------------------------------------
def usage_from_counts(counts, unit, opts, basis=None):
    basis = basis or opts.count_basis
    vm, bm, unk = counts[basis + "_vm"], counts[basis + "_bm"], counts[basis + "_unknown"]
    if unit == "nodes":
        return vm + bm + unk
    if unit == "vm_nodes":
        return vm + (unk if opts.unknown_node_type == "vm" else 0)
    if unit == "bm_nodes":
        return bm + (unk if opts.unknown_node_type == "bm" else 0)
    if unit == "backup_nodes":
        return counts["backup_all" if basis == "all" else "backup_ready"]
    raise ValueError(unit)


def usage_range(counts, unit, basis):
    """(low, high): usage with unclassified-hardware nodes left out, and with all of them in this pool's type."""
    vm, bm, unk = counts[basis + "_vm"], counts[basis + "_bm"], counts[basis + "_unknown"]
    if unit == "nodes":
        return vm + bm + unk, vm + bm + unk
    if unit == "vm_nodes":
        return vm, vm + unk
    if unit == "bm_nodes":
        return bm, bm + unk
    value = counts["backup_all" if basis == "all" else "backup_ready"]
    return value, value


def storageless_in_use(rec, unit, opts):
    """Nodes already included in this pool's usage that are storageless (for the 'if storageless excluded' figure)."""
    if unit == "backup_nodes":
        return 0
    nodes_known = rec.get("nodes_known", True)
    total = 0
    for r in rec.get("px_nodes", []):
        if not r["in_kubernetes"] and nodes_known:
            continue
        if opts.count_basis == "online" and not r["online"]:
            continue
        if r.get("storage_role") != "storageless":
            continue
        t = r["node_type"] if r["node_type"] in ("vm", "bm") else "unknown"
        if unit == "nodes" or (unit == "vm_nodes" and (t == "vm" or (t == "unknown" and opts.unknown_node_type == "vm"))) \
                or (unit == "bm_nodes" and (t == "bm" or (t == "unknown" and opts.unknown_node_type == "bm"))):
            total += 1
    return total


def line_active(line, as_of):
    return (line["term_start"] is None or line["term_start"] <= as_of) and \
           (line["term_end"] is None or as_of <= line["term_end"])


def fmt_num(x):
    if x is None:
        return ""
    return str(int(x)) if float(x).is_integer() else f"{x:.1f}"


def reconcile(recs, pools, opts, as_of, averages, runs=None):
    findings = []
    runs = runs or {}

    def add(sev, code, detail, cluster="", pool=""):
        findings.append({"severity": sev, "code": code, "cluster": cluster, "pool": pool, "detail": detail})

    # Assign clusters to pools: explicit license_pool in the inventory plus cluster_match globs.
    by_name = {r["name"]: r for r in recs}
    for rec in recs:
        assigned = list(rec.get("license_pools", []))
        if not getattr(opts, "skip_cluster_match", False):
            for pid, pool in pools.items():
                if pid not in assigned and any(fnmatch.fnmatchcase(rec["name"], pat) for pat in pool["cluster_match"]):
                    assigned.append(pid)
        for pid in assigned:
            if pools and pid not in pools:
                add("medium", "UNKNOWN_POOL", f"Inventory assigns pool '{pid}', which is not in the licenses file.",
                    rec["name"], pid)
        rec["assigned_pools"] = [p for p in assigned if p in pools] if pools else assigned
    # A second context for the same cluster must not take its pool assignment with it.
    for rec in recs:
        kept = by_name.get(rec.get("duplicate_of"))
        if kept is not None:
            for pid in rec["assigned_pools"]:
                if pid not in kept["assigned_pools"]:
                    kept["assigned_pools"].append(pid)

    uid_owners = {}
    for rec in recs:
        s = rec["summary"]
        name = rec["name"]
        mapped = bool(rec["assigned_pools"])
        if rec["status"] != "ok":
            add("high" if mapped else "medium", "CLUSTER_UNREACHABLE",
                f"Could not collect: {(rec['errors'] or ['unknown error'])[0]}", name)
            continue
        if rec.get("duplicate_of"):
            add("info", "DUPLICATE_CONTEXT",
                f"Same Kubernetes cluster as '{rec['duplicate_of']}' (kube-system UID match); counted once.", name)
            continue
        if not rec.get("kube_system_uid"):
            add("low", "NO_CLUSTER_UID",
                "The kube-system namespace UID could not be read, so duplicate contexts for this cluster "
                "cannot be detected and its nodes could be counted twice.", name)
        if rec.get("incomplete"):
            add("high" if mapped else "medium", "CLUSTER_INCOMPLETE",
                "Critical read(s) failed, so Portworx usage may be understated: "
                f"{'; '.join(rec.get('incomplete_reasons', [])[:4])}. Fix access (see rbac/) and re-run.", name)
        if rec["errors"]:
            add("low", "PARTIAL_COLLECTION", f"{len(rec['errors'])} read(s) failed, first: {rec['errors'][0]}", name)
        for c in rec.get("px_clusters", []):
            if c["cluster_uid"]:
                uid_owners.setdefault(c["cluster_uid"], set()).add(name)
        if s["px_present"] and pools and not mapped:
            add("medium", "CLUSTER_UNMAPPED",
                f"Portworx runs on {s['px_nodes_total']} node(s) but the cluster is not assigned to any license pool.",
                name)
        if mapped and not s["px_present"] and not rec.get("incomplete"):
            add("medium", "PX_NOT_FOUND", "Cluster is assigned to a license pool but no Portworx was found.", name)
        backup_pools = [p for p in rec["assigned_pools"] if pools.get(p, {}).get("unit") == "backup_nodes"]
        if backup_pools and not rec.get("incomplete") and not s.get("backup", {}).get("detected", True):
            add("low", "BACKUP_NOT_DETECTED",
                f"Cluster is in Portworx Backup pool(s) {', '.join(backup_pools)} but no Backup components were "
                "detected (heuristic: kdmp API group or a px-backup/pxcentral namespace). It is still counted; "
                "confirm Backup is deployed here.", name)
        if s["stale_storagenodes"]:
            add("medium", "STALE_STORAGENODE",
                f"StorageNode object(s) with no matching Kubernetes node: {', '.join(s['stale_storagenodes'])}. "
                "Not counted; confirm they are decommissioned.", name)
        if s["px_unknown_type"]:
            how = {"vm": "counted as VM (Portworx's own default when hardware is not recognized)",
                   "bm": "counted as bare metal", "exclude": "not counted in VM or bare-metal pools"}[opts.unknown_node_type]
            add("medium", "NODE_TYPE_UNKNOWN",
                f"{s['px_unknown_type']} Portworx node(s) could not be classified VM or bare metal; {how}. "
                "Pool results show the range if they belong to the other type. "
                "Set node_type in the inventory or label the nodes.", name)
        families = [p for p in rec["assigned_pools"] if pools.get(p, {}).get("unit") in NODE_UNIT_FAMILY]
        units = [pools[p]["unit"] for p in families]
        overlap = len(units) != len(set(units)) or ("nodes" in units and len(units) > 1)
        if overlap:
            add("medium", "CLUSTER_IN_MULTIPLE_POOLS",
                f"Counted in {len(families)} node pools ({', '.join(families)}); usage may be double counted.", name)
        lic = rec.get("pxctl_license")
        if lic:
            ltype = (lic.get("license_type") or "") + " " + (lic.get("product_sku") or "")
            if lic.get("nodes_max") is not None and s["px_nodes_total"] > lic["nodes_max"]:
                add("high", "PX_LICENSE_NODE_LIMIT",
                    f"{s['px_nodes_total']} Portworx nodes exceed the cluster license maximum of {lic['nodes_max']} "
                    "(pxctl license list).", name)
            if re.search(r"(?i)trial", ltype):
                add("high", "PX_TRIAL_LICENSE", f"Cluster is running a trial license ({ltype.strip()}).", name)
            exp = parse_timestamp(lic.get("expiry"))
            if exp:
                days_left = (exp.date() - as_of).days
                if days_left < 0:
                    add("high", "PX_LICENSE_EXPIRED", f"pxctl reports the node license expired {exp.date()}.", name)
                elif days_left <= opts.expiry_warning_days:
                    add("medium", "PX_LICENSE_EXPIRING",
                        f"pxctl reports the node license expires {exp.date()} ({days_left} days).", name)
            if re.search(r"(?i)\bVM\b", ltype) and s["px_bm"]:
                add("medium", "PX_LICENSE_TYPE_MISMATCH",
                    f"License type '{ltype.strip()}' is VM, but {s['px_bm']} node(s) look like bare metal "
                    "(heuristic; confirm hardware type).", name)
            if re.search(r"(?i)metal|bare", ltype) and s["px_vm"]:
                add("medium", "PX_LICENSE_TYPE_MISMATCH",
                    f"License type '{ltype.strip()}' is bare metal, but {s['px_vm']} node(s) look like VMs "
                    "(heuristic; confirm hardware type).", name)
    for uid, owners in uid_owners.items():
        if len(owners) > 1:
            add("low", "SHARED_PX_CLUSTER",
                f"Portworx cluster UID {uid} appears in {', '.join(sorted(owners))} (for example a Metro DR "
                "stretched cluster). Confirm nodes are not counted twice.", ",".join(sorted(owners)))

    # Gaps in the history make averages less reliable (for example a scheduled job that stopped running).
    run_times = sorted(r["ts"] for r in runs.values())
    if len(run_times) >= 2:
        gaps = [(b - a).total_seconds() / 3600 for a, b in zip(run_times, run_times[1:])]
        if max(gaps) > opts.history_gap_hours:
            add("low", "HISTORY_GAPS",
                f"The largest gap between collections in the last {opts.average_days} days is {max(gaps):.0f} hours "
                f"(threshold {opts.history_gap_hours:g}). Averages and peaks may miss usage during the gap.")

    rows = []
    for pid, pool in pools.items():
        for warning in pool.get("warnings", []):
            add("low", "LICENSE_FILE_WARNING", warning, pool=pid)
        active = [l for l in pool["lines"] if line_active(l, as_of)]
        entitled = sum(l["quantity"] for l in active)
        ends = sorted(l["term_end"] for l in active if l["term_end"])
        members = [r for r in recs if pid in r.get("assigned_pools", [])]
        counted = [r for r in members if r["status"] == "ok" and not r.get("duplicate_of")]
        unreachable = [r for r in members if r["status"] != "ok"]
        incomplete = [r for r in counted if r.get("incomplete")]
        unit = pool["unit"]
        per_cluster = {r["name"]: usage_from_counts(r["counts"], unit, opts) for r in counted}
        used = sum(per_cluster.values())
        used_all = sum(usage_from_counts(r["counts"], unit, opts, "all") for r in counted)
        used_online = sum(usage_from_counts(r["counts"], unit, opts, "online") for r in counted)
        ranges = [usage_range(r["counts"], unit, opts.count_basis) for r in counted]
        used_min, used_max = sum(a for a, _ in ranges), sum(b for _, b in ranges)
        storageless = sum(storageless_in_use(r, unit, opts) for r in counted)
        avg_used, avg_samples = None, ""
        if averages:
            vals, samples = [], []
            for r in counted:
                a = averages.get(r["name"])
                if a:
                    vals.append(usage_from_counts(a["counts"], unit, opts))
                    samples.append(str(a["samples"]))
            avg_used = round(sum(vals), 1) if vals else None
            avg_samples = "/".join(samples)
        # Peak and 95th percentile across complete runs in the history window (every counted cluster present).
        peak = p95 = peak_at = None
        run_totals = []
        if runs and counted:
            for run in runs.values():
                if all(r["name"] in run["clusters"] for r in counted):
                    run_totals.append((sum(usage_from_counts(run["clusters"][r["name"]], unit, opts)
                                           for r in counted), run["ts"]))
        if run_totals:
            peak, peak_ts = max(run_totals, key=lambda t: (t[0], t[1]))
            p95 = percentile([t[0] for t in run_totals], 95)
            peak_at = iso(peak_ts.astimezone(dt.timezone.utc).replace(microsecond=0))
        # Judge on the higher of today's count and the average, so a current overage is never hidden by history.
        basis_used = max(used, avg_used) if avg_used is not None else used
        util = (basis_used / entitled) if entitled else None
        data_gap = bool(unreachable or incomplete)
        if not members:
            status = "NO_CLUSTERS"
            add("medium", "POOL_NO_CLUSTERS", f"No cluster is assigned to this pool ({fmt_num(entitled)} entitled).",
                pool=pid)
        elif not active:
            status = "NOT_ACTIVE"
            add("high" if basis_used else "low", "POOL_NOT_ACTIVE",
                f"No license line is active on {as_of}, but {fmt_num(basis_used)} unit(s) are in use.", pool=pid)
        elif basis_used > entitled:
            status = "OVER_ENTITLEMENT"
            add("high", "POOL_OVER_ENTITLEMENT",
                f"{fmt_num(basis_used)} in use vs {fmt_num(entitled)} entitled "
                f"({fmt_num(basis_used - entitled)} over, {util * 100:.1f}%)."
                + (" This is a lower bound because some data is missing." if data_gap else ""), pool=pid)
        elif data_gap:
            status = "INCOMPLETE_DATA"
        elif util is not None and util < opts.under_threshold:
            status = "UNDER_THRESHOLD"
            add("medium", "POOL_UNDERUTILIZED",
                f"{fmt_num(basis_used)} in use vs {fmt_num(entitled)} entitled ({util * 100:.1f}%, below "
                f"{opts.under_threshold * 100:.0f}%).", pool=pid)
        else:
            status = "WITHIN_ENTITLEMENT"
        if data_gap:
            parts = []
            if unreachable:
                parts.append(f"{len(unreachable)} could not be collected ({', '.join(r['name'] for r in unreachable)})")
            if incomplete:
                parts.append(f"{len(incomplete)} were only partly collected ({', '.join(r['name'] for r in incomplete)})")
            add("high", "POOL_INCOMPLETE", "Usage is understated: assigned cluster(s) " + "; ".join(parts) + ".",
                pool=pid)
        if active and entitled and status in ("WITHIN_ENTITLEMENT", "UNDER_THRESHOLD", "INCOMPLETE_DATA") \
                and used_max > entitled >= used:
            add("medium", "POOL_POSSIBLY_OVER",
                f"{fmt_num(used)} in use is within the {fmt_num(entitled)} entitled, but it could reach "
                f"{fmt_num(used_max)} if the unclassified-hardware nodes belong to this pool's type. "
                "Classify them (inventory node_type or node labels).", pool=pid)
        if active and entitled and peak is not None and peak > entitled and status != "OVER_ENTITLEMENT":
            add("medium", "POOL_PEAK_OVER",
                f"Peak usage of {fmt_num(peak)} on {peak_at} exceeded the {fmt_num(entitled)} entitled within the last "
                f"{opts.average_days} days (average {fmt_num(avg_used)}). Check whether your agreement is based on "
                "peak or average usage.", pool=pid)
        if ends and 0 <= (ends[0] - as_of).days <= opts.expiry_warning_days:
            add("medium", "POOL_TERM_ENDING", f"A license line ends {ends[0]} ({(ends[0] - as_of).days} days).",
                pool=pid)
        rows.append({
            "pool_id": pid, "product": pool["product"], "unit": unit,
            "contracts": "; ".join(pool["contracts"]),
            "entitled_active": fmt_num(entitled),
            "entitled_all_lines": fmt_num(sum(l["quantity"] for l in pool["lines"])),
            "next_term_end": str(ends[0]) if ends else "",
            "clusters_assigned": len(members), "clusters_counted": len(counted),
            "clusters_unreachable": len(unreachable), "clusters_incomplete": len(incomplete),
            "used_now": fmt_num(used),
            "used_min": fmt_num(used_min), "used_max": fmt_num(used_max),
            "used_all": fmt_num(used_all), "used_online": fmt_num(used_online),
            "used_excl_storageless": fmt_num(max(used - storageless, 0)),
            "utilization_now_pct": f"{used / entitled * 100:.1f}" if entitled else "",
            "avg_used": fmt_num(avg_used) if avg_used is not None else "",
            "avg_samples_per_cluster": avg_samples,
            "utilization_avg_pct": f"{avg_used / entitled * 100:.1f}" if (entitled and avg_used is not None) else "",
            "peak_used": fmt_num(peak) if peak is not None else "",
            "p95_used": fmt_num(p95) if p95 is not None else "",
            "peak_at": peak_at or "", "history_runs": len(run_totals) if run_totals else "",
            "headroom": fmt_num(entitled - basis_used) if active else "",
            "status": status, "complete": "no" if data_gap else "yes",
            "status_basis": "average" if (avg_used is not None and avg_used >= used) else "point-in-time",
            "cluster_breakdown": "; ".join(f"{n}={fmt_num(v)}" for n, v in per_cluster.items()),
        })
    findings.sort(key=lambda f: (-SEVERITY_RANK[f["severity"]], f["pool"], f["cluster"], f["code"]))
    return rows, findings


# --------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------
def write_csv(path, rows, fields):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: (";".join(map(str, v)) if isinstance(v, (list, tuple)) else v) for k, v in row.items()})


CLUSTER_FIELDS = ["cluster", "environment", "context", "status", "duplicate_of", "kubernetes_version",
                  "kube_system_uid", "px_present", "px_cluster_names", "px_cluster_uids", "px_versions",
                  "px_namespaces", "assigned_pools", "k8s_nodes", "px_nodes_total", "px_nodes_online", "px_vm",
                  "px_bm", "px_unknown_type", "px_storage", "px_storageless", "stale_storagenodes",
                  "px_capacity_tib", "px_used_tib", "px_pv_count", "px_pv_tib", "pxctl_license_type",
                  "pxctl_nodes_max", "pxctl_expiry", "px_resource_kinds", "px_resource_objects",
                  "px_configmaps", "px_secrets", "complete", "incomplete_reasons", "backup_nodes_counted",
                  "backup_control_plane_counted", "backup_unschedulable_counted", "backup_excluded_nobackup",
                  "backup_detected", "errors"]
NODE_FIELDS = ["cluster", "node", "in_kubernetes", "online", "storagenode_phase", "px_pod_ready", "storage_role",
               "node_type", "node_type_source", "provider_id", "instance_type", "excluded_from_backup_count",
               "capacity_tib", "used_tib"]
POOL_FIELDS = ["pool_id", "product", "unit", "contracts", "entitled_active", "entitled_all_lines", "next_term_end",
               "clusters_assigned", "clusters_counted", "clusters_unreachable", "clusters_incomplete", "used_now",
               "used_min", "used_max", "used_all", "used_online", "used_excl_storageless", "utilization_now_pct",
               "avg_used", "avg_samples_per_cluster", "utilization_avg_pct", "peak_used", "p95_used", "peak_at",
               "history_runs", "headroom", "status", "complete", "status_basis", "cluster_breakdown"]
FINDING_FIELDS = ["severity", "code", "pool", "cluster", "detail"]


def cluster_row(rec):
    s = rec["summary"]
    res = rec.get("resources", {}) or {}
    secrets = rec.get("px_secrets", [])
    return {
        "cluster": rec["name"], "environment": rec.get("environment", ""), "context": rec.get("context", ""),
        "status": rec["status"], "duplicate_of": rec.get("duplicate_of", ""),
        "kubernetes_version": rec.get("kubernetes_version", ""), "kube_system_uid": rec.get("kube_system_uid", ""),
        "px_present": s["px_present"],
        "px_cluster_names": [c["cluster_name"] or c["name"] for c in rec.get("px_clusters", [])],
        "px_cluster_uids": [c["cluster_uid"] for c in rec.get("px_clusters", []) if c["cluster_uid"]],
        "px_versions": s["px_versions"], "px_namespaces": rec.get("px_namespaces", []),
        "assigned_pools": rec.get("assigned_pools", []),
        **{k: s[k] for k in ("k8s_nodes", "px_nodes_total", "px_nodes_online", "px_vm", "px_bm", "px_unknown_type",
                              "px_storage", "px_storageless", "stale_storagenodes", "px_capacity_tib", "px_used_tib",
                              "px_pv_count", "px_pv_tib", "pxctl_license_type", "pxctl_nodes_max", "pxctl_expiry")},
        "px_resource_kinds": sum(1 for v in res.values() if v.get("count")),
        "px_resource_objects": sum(v.get("count") or 0 for v in res.values()),
        "px_configmaps": len(rec.get("px_configmaps", [])),
        "px_secrets": len(secrets) if isinstance(secrets, list) else secrets,
        "complete": "no" if (rec["status"] != "ok" or rec.get("incomplete")) else "yes",
        "incomplete_reasons": " | ".join(rec.get("incomplete_reasons", [])),
        "backup_nodes_counted": (s.get("backup") or {}).get("counted", ""),
        "backup_control_plane_counted": (s.get("backup") or {}).get("control_plane_counted", ""),
        "backup_unschedulable_counted": (s.get("backup") or {}).get("unschedulable_counted", ""),
        "backup_excluded_nobackup": (s.get("backup") or {}).get("excluded_nobackup", ""),
        "backup_detected": (s.get("backup") or {}).get("detected", ""),
        "errors": " | ".join(rec.get("errors", [])),
    }


def pool_sentence(p, as_of, recs):
    """One plain-language sizing line for a pool."""
    label = p["product"] or p["unit"]
    if p["status"] == "NO_CLUSTERS":
        return f"- **{p['pool_id']}** ({label}): {p['entitled_active']} entitled, but no cluster is assigned to it."
    if p["status"] == "NOT_ACTIVE":
        return f"- **{p['pool_id']}** ({label}): no license line is active on {as_of}."
    use = p["avg_used"] or p["used_now"]
    pct = p["utilization_avg_pct"] or p["utilization_now_pct"]
    basis = "on average" if p["avg_used"] else "now"
    headroom = float(p["headroom"] or 0)
    room = f"headroom {p['headroom']}" if headroom >= 0 else f"over by {fmt_num(-headroom)}"
    text = (f"- **{p['pool_id']}** ({label}): {use} of {p['entitled_active']} {p['unit']} in use {basis}"
            f"{f' ({pct}%)' if pct else ''}, {room}.")
    if p["used_min"] != p["used_max"]:
        text += f" Range {p['used_min']} to {p['used_max']} depending on how unclassified hardware is counted."
    if p["peak_used"]:
        text += f" Peak {p['peak_used']} (95th percentile {p['p95_used']}) over {p['history_runs']} collections."
    if p["used_all"] != p["used_online"]:
        text += f" {p['used_online']} if only online nodes are counted."
    if p["used_excl_storageless"] != p["used_now"]:
        text += f" {p['used_excl_storageless']} if storageless nodes are excluded."
    if p["unit"] == "backup_nodes":
        members = [r for r in recs if p["pool_id"] in r.get("assigned_pools", []) and r["status"] == "ok"
                   and not r.get("duplicate_of")]
        cp = sum((r["summary"].get("backup") or {}).get("control_plane_counted", 0) for r in members)
        us = sum((r["summary"].get("backup") or {}).get("unschedulable_counted", 0) for r in members)
        text += f" Includes {cp} control-plane and {us} unschedulable node(s)."
    if p["next_term_end"]:
        days = (parse_date(p["next_term_end"]) - as_of).days
        text += f" Next term ends {p['next_term_end']} ({days} days)."
    if p["complete"] == "no":
        text += " **Data is incomplete, so usage is understated.**"
    return text


def write_summary(path, recs, pools_rows, findings, as_of, opts, run_ts, redacted=False):
    ok = [r for r in recs if r["status"] == "ok"]
    scope = [r for r in recs if not r.get("duplicate_of")]
    counted = [r for r in ok if not r.get("duplicate_of")]
    full = [r for r in counted if not r.get("incomplete")]
    partial = [r for r in counted if r.get("incomplete")]
    unreachable = [r for r in scope if r["status"] != "ok"]
    px = [r for r in counted if r["summary"]["px_present"]]
    lines = [f"# Portworx license reconciliation, {as_of}", "",
             f"**Collection: {len(full)} of {len(scope)} clusters fully collected**"
             f" ({len(partial)} partial, {len(unreachable)} unreachable, {len(recs) - len(scope)} duplicate "
             f"context(s) ignored).", ""]
    if partial or unreachable:
        lines += ["> **Warning:** usage is understated for the clusters that were not fully collected. "
                  "Fix access (see the rbac folder) and re-run before relying on these numbers.", ""]
    lines += [f"Generated {iso(run_ts)} by px_license_reconcile {TOOL_VERSION}. Counting basis: "
              f"{opts.count_basis} Portworx nodes; unclassified hardware counted as: {opts.unknown_node_type}.", "",
              f"- Clusters running Portworx: {len(px)}",
              f"- Portworx nodes: {sum(r['summary']['px_nodes_total'] for r in px)} "
              f"({sum(r['summary']['px_nodes_online'] for r in px)} online; "
              f"VM {sum(r['summary']['px_vm'] for r in px)}, bare metal {sum(r['summary']['px_bm'] for r in px)}, "
              f"unclassified {sum(r['summary']['px_unknown_type'] for r in px)})", ""]
    if pools_rows:
        lines += ["## License pools", "",
                  "| Pool | Unit | Entitled | In use | Range | Utilization | Peak | Status | Complete |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for p in pools_rows:
            use = p["avg_used"] or p["used_now"]
            pct = p["utilization_avg_pct"] or p["utilization_now_pct"]
            rng = p["used_min"] if p["used_min"] == p["used_max"] else f"{p['used_min']} to {p['used_max']}"
            lines.append(f"| {p['pool_id']} | {p['unit']} | {p['entitled_active']} | {use} | {rng} | "
                         f"{pct + '%' if pct else ''} | {p['peak_used']} | "
                         f"{STATUS_LABELS.get(p['status'], p['status'])} | {p['complete']} |")
        lines += ["", "## Sizing notes", ""]
        lines += [pool_sentence(p, as_of, recs) for p in pools_rows]
        lines.append("")
    by_sev = {}
    for f in findings:
        by_sev.setdefault(f["severity"], []).append(f)
    lines += ["## Discrepancies", ""]
    if not findings:
        lines.append("None.")
    for sev in ("high", "medium", "low", "info"):
        for f in by_sev.get(sev, []):
            where = " / ".join(x for x in (f["pool"], f["cluster"]) if x)
            lines.append(f"- **{sev.upper()}** {f['code']} ({where}): {f['detail']}")
    lines += ["", "## Notes", "",
              "- Node counts are a point-in-time snapshot unless an average is shown. Usage-metered (SaaS) "
              "subscriptions are billed on node hours, so schedule this tool and use --average-days for a "
              "comparable figure.",
              "- VM or bare-metal classification is a heuristic from node labels, providerID, and instance type. "
              "Portworx makes its own determination on each node. 'Range' shows usage if unclassified nodes belong "
              "to the other type.",
              "- Portworx Backup usage counts every Kubernetes node except those labeled portworx.io/nobackup=true. "
              "Confirm the counting rule against your agreement.",
              "- Read-only collection. Secret values were not recorded"
              + (" and Secrets were not listed (use --include-secrets to list names only)." if opts.skip_secrets
                 else " (names and key names only).")]
    if redacted:
        lines.append("- Cluster, node, context, and identifier names in this report are hashed (--redact). "
                     "Review the files before sharing them: redaction is best effort.")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return "\n".join(lines)


def safe_options(opts):
    keep = ("count_basis", "unknown_node_type", "under_threshold", "expiry_warning_days", "average_days",
            "pxctl", "skip_secrets", "include_configmap_data", "full_resources", "group_regex", "px_pod_selector",
            "allow_incomplete", "history_gap_hours", "redact")
    return {k: getattr(opts, k) for k in keep}


# --------------------------------------------------------------------------------------
# Redaction (--redact) and run manifest
# --------------------------------------------------------------------------------------
class Redactor:
    """Replaces names with stable salted hashes so reports can be shared and history still lines up."""

    def __init__(self, enabled=False, salt=""):
        self.enabled = enabled
        self.salt = salt

    def hash(self, kind, value):
        digest = hashlib.sha256(f"{self.salt}|{value}".encode("utf-8")).hexdigest()[:10]
        return f"{kind}-{digest}"

    def name(self, value):
        return self.hash("cluster", value) if (self.enabled and value) else value

    def uid(self, value):
        return self.hash("id", value) if (self.enabled and value) else value


_URL_RE = re.compile(r"https?://[^\s\"'<>]+")
_IPV4_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")
_IPV6_RE = re.compile(r"(?<![A-Za-z0-9:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![A-Za-z0-9:])")
_FQDN_RE = re.compile(r"\b[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?){2,}\b")
_KEEP_DOMAINS = ("libopenstorage.org", "portworx.io", "portworx.com", "k8s.io", "kubernetes.io")


def _mask_host(match):
    host = match.group(0)
    last = host.rsplit(".", 1)[-1]
    if host.lower().endswith(_KEEP_DOMAINS) or not last[:1].isalpha():
        return host  # a version string such as 1.30.4 or 5.15.0-1052-aws, or an allowed Portworx/Kubernetes domain
    return "<host-redacted>"


def _mask_ipv6(match):
    text = match.group(0)
    return "<ip-redacted>" if ("::" in text or text.count(":") >= 3) else text


def _error_label(text):
    """Keep what failed (the part before the first colon) and drop kubectl's message, which names hosts."""
    head = str(text).split(":", 1)[0]
    return f"{head}: (details removed)"


def build_redaction_map(recs, red):
    mapping = {}

    def add(kind, value):
        if value and str(value) not in mapping:
            mapping[str(value)] = red.hash(kind, str(value))

    for rec in recs:
        add("cluster", rec.get("name"))
        add("context", rec.get("context"))
        add("path", rec.get("kubeconfig"))
        add("id", rec.get("kube_system_uid"))
        add("env", rec.get("environment"))
        add("notes", rec.get("notes"))
        for c in rec.get("px_clusters", []) or []:
            add("pxcluster", c.get("cluster_name"))
            add("pxcluster", c.get("name"))
            add("id", c.get("cluster_uid"))
            add("ns", c.get("namespace"))
            add("image", c.get("image"))
        for ns in rec.get("px_namespaces", []) or []:
            add("ns", ns)
        for n in rec.get("kubernetes_nodes", []) or []:
            add("node", n.get("name"))
            add("provider", n.get("provider_id"))
        for n in rec.get("px_nodes", []) or []:
            add("node", n.get("node"))
            add("provider", n.get("provider_id"))
        for p in rec.get("portworx_pods", []) or []:
            add("pod", p.get("name"))
            add("ns", p.get("namespace"))
        for sc in rec.get("px_storageclasses", []) or []:
            add("sc", sc.get("name"))
        for key in ("px_configmaps", "px_secrets"):
            items = rec.get(key)
            for item in items if isinstance(items, list) else []:
                add("obj", item.get("name"))
                add("ns", item.get("namespace"))
        for name in ((rec.get("px_persistent_volumes") or {}).get("by_storageclass") or {}):
            add("sc", name)
        for bn in (rec.get("backup_signals") or {}).get("namespaces", []) or []:
            add("ns", bn)
    return mapping


def redact_records(recs, red):
    """Remove the free-form blobs that can carry names or credentials, before the text pass."""
    out = copy.deepcopy(recs)
    for rec in out:
        for kind, v in (rec.get("resources") or {}).items():
            v["items"] = []  # counts stay, object bodies (image names, env, labels) do not
        rec["commands"] = []
        rec["errors"] = [_error_label(e) for e in rec.get("errors", [])]
        rec["warnings"] = [_error_label(e) for e in rec.get("warnings", [])]
        for sc in rec.get("px_storageclasses", []) or []:
            sc["parameters"] = {}
        for key in ("px_configmaps", "px_secrets"):
            items = rec.get(key)
            for item in items if isinstance(items, list) else []:
                item.pop("data", None)
                item["keys"] = []
    return out


def redact_object(obj, mapping):
    """Replace known names with salted hashes (whole tokens only) and mask hosts, URLs, and IP addresses."""
    long_names = sorted((n for n in mapping if len(n) >= 3), key=len, reverse=True)
    short_names = sorted((n for n in mapping if 0 < len(n) < 3), key=len, reverse=True)
    pattern = short_pattern = None
    if long_names:
        pattern = re.compile(r"(?<![A-Za-z0-9_.\-])(?:" + "|".join(re.escape(n) for n in long_names) +
                             r")(?![A-Za-z0-9_\-]|\.[A-Za-z0-9])")
    if short_names:
        # Very short names are only replaced where a name is listed (after "(", ", ", "; " or at the start
        # and before "=", ")", ",", ";" or the end), so ordinary words are not rewritten.
        short_pattern = re.compile(r"(?:(?<=\()|(?<=; )|(?<=, )|^)(?:" + "|".join(re.escape(n) for n in short_names) +
                                   r")(?=[=),;]|$)")

    def scrub(text):
        if text in mapping:
            return mapping[text]
        text = _URL_RE.sub("<url-redacted>", text)
        if pattern is not None:
            text = pattern.sub(lambda m: mapping[m.group(0)], text)
        if short_pattern is not None:
            text = short_pattern.sub(lambda m: mapping[m.group(0)], text)
        text = _IPV4_RE.sub("<ip-redacted>", text)
        text = _IPV6_RE.sub(_mask_ipv6, text)
        return _FQDN_RE.sub(_mask_host, text)

    def key_of(k):
        k = str(k)
        return mapping.get(k, k)

    def walk(value):
        if isinstance(value, str):
            return scrub(value)
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return {key_of(k): walk(v) for k, v in value.items()}
        return value

    return walk(obj)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_manifest(run_dir, opts, as_of, run_ts, argv, redacted):
    """manifest.json: what produced this report and a SHA-256 of every output file, so changes are detectable."""
    inputs = {}
    for label, path in (("licenses", opts.licenses), ("inventory", opts.inventory), ("source_report", opts.from_report)):
        if path and Path(path).exists():
            inputs[label] = {"file": Path(path).name, "sha256": sha256_file(path)}
    client = ""
    if not opts.from_report:
        try:
            doc = Kubectl(opts.kubectl_cmd, timeout=opts.timeout).json(["version", "--client", "-o", "json"])
            client = g(doc, "clientVersion", "gitVersion", default="")
        except (KubectlError, ValueError):
            client = ""
    outputs = [{"file": p.name, "bytes": p.stat().st_size, "sha256": sha256_file(p)}
               for p in sorted(run_dir.iterdir()) if p.is_file() and p.name != "manifest.json"]
    history = run_dir.parent / "history.csv"
    if history.exists():
        # Averages, peak and p95 come from this file, so record its state at the time of the run.
        inputs["history"] = {"file": "history.csv", "sha256": sha256_file(history)}
    try:
        user = getpass.getuser()
    except Exception:  # no user database entry (some containers)
        user = ""
    manifest = {
        "tool": "px_license_reconcile", "version": TOOL_VERSION, "generated_at": iso(run_ts), "as_of": str(as_of),
        "run_folder": run_dir.name, "redacted": redacted,
        "command_line": "redacted" if redacted else " ".join(shlex.quote(a) for a in argv),
        "run_by": "redacted" if redacted else user,
        "run_on": "redacted" if redacted else platform.node(),
        "python": platform.python_version(), "kubectl_client": client,
        "inputs": inputs, "outputs": outputs,
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------
EXAMPLES = """examples:
  # every cluster in an inventory file, reconciled against a license CSV
  python3 px_license_reconcile.py --inventory inventory.json --licenses licenses.csv

  # every context in a kubeconfig, collection only
  python3 px_license_reconcile.py --all-contexts --kubeconfig ~/.kube/config

  # OpenShift, with per-cluster license readout from pxctl
  python3 px_license_reconcile.py --inventory inventory.json --licenses licenses.csv --kubectl oc --pxctl

  # re-run reconciliation on a saved report with a different license file or basis
  python3 px_license_reconcile.py --from-report px-license-reports/20261207T180000Z/report.json \\
      --licenses licenses.csv --count-basis online
"""


def parse_args(argv):
    p = argparse.ArgumentParser(
        description="Read-only Portworx inventory across Kubernetes clusters, reconciled against license counts.",
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=EXAMPLES)
    src = p.add_argument_group("clusters")
    src.add_argument("--inventory", help="JSON file listing clusters (see inventory.example.json)")
    src.add_argument("--contexts", help="comma-separated kubeconfig contexts")
    src.add_argument("--all-contexts", action="store_true", help="use every context in the kubeconfig")
    src.add_argument("--kubeconfig", help="kubeconfig for --contexts / --all-contexts (default: kubectl's own)")
    src.add_argument("--from-report", help="skip collection and reconcile an existing report.json")
    lic = p.add_argument_group("licenses")
    lic.add_argument("--licenses", help="CSV of purchased licenses (see licenses.example.csv)")
    lic.add_argument("--as-of", help="date used to decide which license lines are active (default: today)")
    lic.add_argument("--count-basis", choices=["all", "online"], default="all",
                     help="count every Portworx node, or only online ones (default: all)")
    lic.add_argument("--unknown-node-type", choices=["vm", "bm", "exclude"], default="vm",
                     help="how to count nodes whose hardware type is unclear (default: vm, Portworx's own default)")
    lic.add_argument("--under-threshold", type=float, default=0.5,
                     help="flag pools below this utilization (default: 0.5)")
    lic.add_argument("--expiry-warning-days", type=int, default=90)
    lic.add_argument("--average-days", type=int, default=0,
                     help="also report average, peak, and 95th percentile usage over the last N days from "
                          "history.csv")
    lic.add_argument("--history-gap-hours", type=float, default=36.0,
                     help="flag HISTORY_GAPS if collections in the --average-days window are further apart "
                          "than this (default: 36)")
    col = p.add_argument_group("collection")
    col.add_argument("--kubectl", default="kubectl", help="kubectl command, for example 'oc' (default: kubectl)")
    col.add_argument("--workers", type=int, default=4, help="clusters collected in parallel (default: 4)")
    col.add_argument("--timeout", type=int, default=60, help="per-request timeout in seconds (default: 60)")
    col.add_argument("--pxctl", action="store_true",
                     help="also run 'pxctl license list -j' in one Portworx pod per cluster (needs pods/exec)")
    col.add_argument("--pxctl-path", default="/opt/pwx/bin/pxctl")
    col.add_argument("--px-pod-selector", default="name=portworx")
    col.add_argument("--px-namespace", action="append", default=[],
                     help="extra namespace to scan for Portworx ConfigMaps and Secrets (repeatable)")
    col.add_argument("--group-regex", default=DEFAULT_GROUP_REGEX, help="regex for Portworx API groups")
    col.add_argument("--include-secrets", action="store_true",
                     help="also list Portworx Secrets (names, types, key names only; needs the optional "
                          "px-license-reader-secrets.yaml RBAC). Secrets are NOT listed by default.")
    col.add_argument("--skip-secrets", action="store_true", help=argparse.SUPPRESS)  # kept for old command lines
    col.add_argument("--include-configmap-data", action="store_true",
                     help="store ConfigMap values (truncated to 4 KB each); default is key names only")
    col.add_argument("--full-resources", action="store_true",
                     help="store full objects for every Portworx resource, not just StorageCluster/StorageNode")
    col.add_argument("--vm-label", action="append", help="node label key that marks a VM (repeatable)")
    col.add_argument("--bm-label", action="append", help="node label key that marks bare metal (repeatable)")
    out = p.add_argument_group("output")
    out.add_argument("--out", default="px-license-reports", help="output directory (default: px-license-reports)")
    out.add_argument("--fail-on", choices=["none", "high", "medium", "low"], default="none",
                     help="exit 2 if any discrepancy at or above this severity (for CI)")
    out.add_argument("--allow-incomplete", action="store_true",
                     help="exit 0 even if a cluster was unreachable or only partly collected (default: exit 3)")
    out.add_argument("--redact", action="store_true",
                     help="best-effort sharing mode: hash names, drop object bodies and error details, mask hosts, IPs and URLs")
    out.add_argument("--redact-salt", help="salt for --redact hashes (default: a random salt kept in "
                                           "<out>/.redact-salt so names stay stable between runs)")
    out.add_argument("--dry-run", action="store_true", help="list the clusters that would be collected, then exit")
    out.add_argument("--quiet", action="store_true")
    opts = p.parse_args(argv)
    if not (opts.inventory or opts.contexts or opts.all_contexts or opts.from_report):
        p.error("give --inventory, --contexts, --all-contexts, or --from-report")
    if opts.include_secrets and opts.skip_secrets:
        p.error("--include-secrets and --skip-secrets cannot be used together")
    if not 0 <= opts.under_threshold <= 1:
        p.error("--under-threshold must be between 0 and 1")
    opts.skip_secrets = not opts.include_secrets
    opts.kubectl_cmd = shlex.split(opts.kubectl)
    return opts


def load_redaction_salt(opts, out_root):
    if opts.redact_salt:
        return opts.redact_salt
    salt_file = out_root / ".redact-salt"
    import secrets
    out_root.mkdir(parents=True, exist_ok=True)
    for _ in range(3):
        if not salt_file.exists():
            try:
                fd = os.open(str(salt_file), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue  # another run created it first: read theirs
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(secrets.token_hex(16) + "\n")
                fh.flush()
        try:
            os.chmod(str(salt_file), 0o600)  # also tightens a file left by an earlier version
        except OSError:
            pass
        salt = salt_file.read_text(encoding="utf-8").strip()
        if salt:
            return salt
        time.sleep(0.2)  # another run may still be writing it
    raise SystemExit(f"error: {salt_file} is empty; delete it or pass --redact-salt")


def main(argv=None):
    opts = parse_args(argv)
    as_of = parse_date(opts.as_of) if opts.as_of else dt.date.today()
    pools = load_licenses(opts.licenses) if opts.licenses else {}
    run_ts = utcnow()
    out_root = Path(opts.out)
    already_redacted = False

    if opts.from_report:
        with open(opts.from_report, encoding="utf-8") as fh:
            prior = json.load(fh)
        already_redacted = bool((prior.get("options") or {}).get("redact"))
        recs = prior["clusters"]
        for rec in recs:
            rec.setdefault("counts", cluster_counts(rec))
        if already_redacted:
            # Cluster names in a redacted report are hashes, so cluster_match patterns cannot be re-applied.
            # Reuse the pool assignment that was resolved when the report was made.
            opts.skip_cluster_match = True
            for rec in recs:
                rec["license_pools"] = list(dict.fromkeys(
                    list(rec.get("license_pools", [])) + list(rec.get("assigned_pools", []))))
            log("Source report is redacted: reusing its saved pool assignments (cluster_match is not re-applied).",
                opts.quiet)
        run_name = run_ts.strftime("%Y%m%dT%H%M%SZ") + "-reconcile"
        log(f"Reconciling saved report {opts.from_report} ({len(recs)} clusters)", opts.quiet)
    else:
        specs = load_cluster_specs(opts)
        if not specs:
            raise SystemExit("error: no clusters to collect")
        if opts.dry_run:
            print(f"{'cluster':30} {'environment':12} {'context':30} pools")
            for s in specs:
                print(f"{s['name']:30} {str(s.get('environment', '')):12} {str(s.get('context') or ''):30} "
                      f"{';'.join(as_list(s.get('license_pool')))}")
            return 0
        log(f"Collecting from {len(specs)} cluster(s), {opts.workers} at a time (read-only)", opts.quiet)
        recs = collect_all(specs, opts)
        mark_duplicates(recs)
        run_name = run_ts.strftime("%Y%m%dT%H%M%SZ")

    run_dir = out_root / run_name
    suffix = 1
    while run_dir.exists():
        run_dir = out_root / f"{run_name}-{suffix}"
        suffix += 1
    run_dir.mkdir(parents=True)
    history = out_root / "history.csv"
    # --redact hashes names in every output, including history.csv, with a salt that stays on this machine.
    red = Redactor(opts.redact and not already_redacted,
                   load_redaction_salt(opts, out_root) if (opts.redact and not already_redacted) else "")
    redacted = opts.redact or already_redacted
    if not opts.from_report:
        append_history(history, recs, run_dir.name, red.name)
    translate = {red.name(r["name"]): r["name"] for r in recs} if red.enabled else {}
    rows = load_history(history, opts.average_days, run_ts, translate)
    averages, runs = averages_from_rows(rows), runs_from_rows(rows)
    pool_rows, findings = reconcile(recs, pools, opts, as_of, averages, runs)

    out_recs, out_pools, out_findings = recs, pool_rows, findings
    if red.enabled:
        for f in findings:
            if f["code"] == "CLUSTER_UNREACHABLE":
                f["detail"] = "Could not collect (details removed)."
            elif f["code"] == "PARTIAL_COLLECTION":
                f["detail"] = f["detail"].split(", first:", 1)[0] + " (details removed)"
        mapping = build_redaction_map(recs, red)
        out_recs = redact_object(redact_records(recs, red), mapping)
        out_pools = redact_object(pool_rows, mapping)
        out_findings = redact_object(findings, mapping)
    report = {"tool": "px_license_reconcile", "version": TOOL_VERSION, "generated_at": iso(run_ts),
              "as_of": str(as_of), "options": dict(safe_options(opts), redact=redacted),
              "licenses_file": Path(opts.licenses).name if opts.licenses else "",
              "source_report": Path(opts.from_report).name if opts.from_report else "",
              "clusters": out_recs, "reconciliation": out_pools, "discrepancies": out_findings}
    (run_dir / "report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    write_csv(run_dir / "clusters.csv", [cluster_row(r) for r in out_recs], CLUSTER_FIELDS)
    write_csv(run_dir / "nodes.csv", [row for r in out_recs for row in r.get("px_nodes", [])], NODE_FIELDS)
    write_csv(run_dir / "resources.csv",
              [{"cluster": r["name"], "resource": kind, "count": v.get("count")}
               for r in out_recs for kind, v in sorted((r.get("resources") or {}).items())],
              ["cluster", "resource", "count"])
    write_csv(run_dir / "reconciliation.csv", out_pools, POOL_FIELDS)
    write_csv(run_dir / "discrepancies.csv", out_findings, FINDING_FIELDS)
    summary = write_summary(run_dir / "summary.md", out_recs, out_pools, out_findings, as_of, opts, run_ts, redacted)
    write_manifest(run_dir, opts, as_of, run_ts, argv if argv is not None else sys.argv[1:], redacted)
    if not opts.quiet:
        print(summary)
    log(f"\nReport written to {run_dir}", opts.quiet)

    if recs and all(r["status"] != "ok" for r in recs) and not opts.from_report:
        return 1
    if opts.fail_on != "none" and any(SEVERITY_RANK[f["severity"]] >= SEVERITY_RANK[opts.fail_on] for f in findings):
        return 2
    if not opts.allow_incomplete and any(
            (r["status"] != "ok" or r.get("incomplete")) for r in recs if not r.get("duplicate_of")):
        log("Exit 3: at least one cluster was unreachable or only partly collected "
            "(use --allow-incomplete to accept this).", opts.quiet)
        return 3
    return 0


EXIT_USAGE = 4  # bad command line, bad input file, or an unexpected crash (distinct from codes 1 to 3)


def run(argv=None):
    """Entry point: keeps exit codes 1 to 3 for results, and uses 4 for usage, input, and unexpected errors."""
    try:
        return main(argv)
    except SystemExit as exc:
        if exc.code in (0, None):
            return 0
        if isinstance(exc.code, str):
            print(exc.code, file=sys.stderr)
        return EXIT_USAGE
    except Exception:
        import traceback
        traceback.print_exc()
        print("error: unexpected failure (exit 4); no report was completed.", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(run())
