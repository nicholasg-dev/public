#!/usr/bin/env python3
"""Fake kubectl for offline tests. Sample data only; mimics kubectl's JSON output shapes."""
import json
import sys

SECRET_B64 = "c3VwZXItc2VjcmV0LXZhbHVl"  # tests assert this never appears in any output file


def node(name, provider="", labels=None, ready=True, role=None):
    lab = {"kubernetes.io/hostname": name, "kubernetes.io/os": "linux"}
    if role:
        lab["node-role.kubernetes.io/" + role] = ""
    lab.update(labels or {})
    return {"metadata": {"name": name, "labels": lab}, "spec": {"providerID": provider} if provider else {},
            "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                       "nodeInfo": {"kubeletVersion": "v1.30.4", "osImage": "RHEL 9.4", "kernelVersion": "5.14",
                                    "containerRuntimeVersion": "containerd://2.0.5"},
                       "capacity": {"cpu": "16", "memory": "64Gi"}}}


def snode(name, phase="Online", storage=True, total="1Ti", used="200Gi"):
    st = {"totalSize": total, "usedSize": used} if storage else {"totalSize": "0", "usedSize": "0"}
    return {"apiVersion": "core.libopenstorage.org/v1", "kind": "StorageNode",
            "metadata": {"name": name, "namespace": "portworx", "managedFields": [{"x": 1}]},
            "status": {"phase": phase, "nodeAttributes": {"storage": storage, "kvdb": storage}, "storage": st}}


def pxpod(node_name, ready=True):
    return {"metadata": {"name": "px-cluster-" + node_name, "namespace": "portworx", "labels": {"name": "portworx"}},
            "spec": {"nodeName": node_name, "containers": [{"name": "portworx"}, {"name": "csi-node-driver-registrar"}]},
            "status": {"phase": "Running", "containerStatuses": [{"ready": ready}, {"ready": True}]}}


def stc(uid, version="3.7.1"):
    return {"apiVersion": "core.libopenstorage.org/v1", "kind": "StorageCluster",
            "metadata": {"name": "px-cluster", "namespace": "portworx"},
            "spec": {"image": "registry.acme-corp.internal/portworx/oci-monitor:" + version,
                     "env": [{"name": "AWS_SECRET_ACCESS_KEY", "value": "AKIAFAKESECRETVALUE"},
                             {"name": "PURE_HTTPS_PROXY", "value": "http://proxy.acme-corp.internal:3128"}]},
            "status": {"clusterName": "px-cluster", "clusterUid": uid, "phase": "Running", "version": version}}


PX_KINDS = ["storageclusters.core.libopenstorage.org", "storagenodes.core.libopenstorage.org",
            "clusterpairs.stork.libopenstorage.org", "schedulepolicies.stork.libopenstorage.org",
            "autopilotrules.autopilot.libopenstorage.org", "volumeplacementstrategies.portworx.io"]
OTHER_KINDS = ["pods", "nodes", "configmaps", "secrets", "deployments.apps", "storageclasses.storage.k8s.io",
               "volumesnapshots.snapshot.storage.k8s.io"]

a_nodes = [node("a-cp-1", "vsphere://42a", role="control-plane")] + \
          [node(f"a-w{i}", f"vsphere://42{i}") for i in range(1, 5)]
b_nodes = [node(f"b-m{i}", "", {"portworx.io/hw-type-bm": "true"}) for i in range(1, 4)] + \
          [node("b-x1", "", {}, ready=True), node("b-nb1", "", {"portworx.io/hw-type-bm": "true", "portworx.io/nobackup": "true"})]

CLUSTERS = {
    "ctx-a": {"uid": "ks-uid-a", "nodes": a_nodes,
              "snodes": [snode("a-w1"), snode("a-w2"), snode("a-w3"), snode("a-w4", storage=False)],
              "pods": [pxpod("a-w1"), pxpod("a-w2"), pxpod("a-w3"), pxpod("a-w4"),
                       dict(pxpod("a-cp-1"), status={"phase": "Failed", "containerStatuses": []})],   # evicted pod
              "stc": [stc("px-uid-a")],
              "license": {"result": [{"Name": "Nodes", "Type": "PX-Enterprise VM Limited", "Enablement": "3",
                                      "Description": "Number of nodes maximum", "Notice": "", "Hidden": False,
                                      "Expiry": "2027-01-15T23:59:59Z"},
                                     {"Name": "Volumes", "Type": "PX-Enterprise default", "Enablement": "100000",
                                      "Description": "Number of volumes per cluster maximum", "Expiry": None}]}},
    "ctx-b": {"uid": "ks-uid-b", "nodes": b_nodes,
              "snodes": [snode("b-m1"), snode("b-m2"), snode("b-m3", phase="Offline"), snode("b-x1", storage=False),
                         snode("b-gone")],
              "pods": [pxpod("b-m1"), pxpod("b-m2"), pxpod("b-m3", ready=False), pxpod("b-x1")],
              "stc": [stc("px-uid-b", "3.6.2")], "license": None},
    "ctx-d": {"uid": "ks-uid-d", "nodes": [node("d-w1", "aws:///us-east-1a/i-1")], "snodes": [], "pods": [],
              "stc": [], "license": None, "no_px_groups": True},
}
CLUSTERS["ctx-a-alias"] = CLUSTERS["ctx-a"]
# Same Kubernetes cluster as ctx-a, but this identity cannot list nodes (limited access).
CLUSTERS["ctx-a-limited"] = dict(CLUSTERS["ctx-a"], fail_nodes=True)
# ctx-e: cannot list Kubernetes nodes (RBAC), but Portworx objects are readable. Used to test incomplete reads.
CLUSTERS["ctx-e"] = {"uid": "ks-uid-e", "nodes": [], "fail_nodes": True,
                     "snodes": [snode("e-w1"), snode("e-w2")], "pods": [pxpod("e-w1"), pxpod("e-w2")],
                     "stc": [stc("px-uid-e")], "license": None}


def out(obj):
    print(json.dumps(obj))
    sys.exit(0)


def fail(msg, rc=1):
    print(msg, file=sys.stderr)
    sys.exit(rc)


def main(argv):
    ctx, args, i = None, [], 0
    while i < len(argv):
        a = argv[i]
        if a in ("--context", "--kubeconfig"):
            if a == "--context":
                ctx = argv[i + 1]
            i += 2
            continue
        if a.startswith("--request-timeout"):
            i += 1
            continue
        args.append(a)
        i += 1
    if args[:2] == ["config", "get-contexts"]:
        print("\n".join(["ctx-a", "ctx-a-alias", "ctx-b", "ctx-c", "ctx-d"]))
        return
    if args[:1] == ["version"] and "--client" in args:
        out({"clientVersion": {"gitVersion": "v1.30.0"}})
    if ctx == "ctx-c":
        fail("Unable to connect to the server: dial tcp 10.0.0.9:6443: i/o timeout")
    c = CLUSTERS.get(ctx)
    if c is None:
        fail(f"error: context \"{ctx}\" does not exist")
    verb = args[0]
    if verb == "version":
        out({"clientVersion": {"gitVersion": "v1.30.0"}, "serverVersion": {"gitVersion": "v1.30.4"}})
    if verb == "api-resources":
        kinds = OTHER_KINDS + ([] if c.get("no_px_groups") else PX_KINDS)
        print("\n".join(kinds))
        return
    if verb == "exec":
        if c["license"] is None:
            fail("error: command terminated with exit code 1")
        out(c["license"])
    if verb != "get":
        fail(f"fake kubectl: unsupported verb {verb}", 3)
    kind = args[1]
    if kind == "namespace":
        out({"metadata": {"name": "kube-system", "uid": c["uid"]}})
    if kind == "namespaces":
        out({"items": [{"metadata": {"name": "kube-system"}}, {"metadata": {"name": "portworx"}}] +
                      ([{"metadata": {"name": "px-backup"}}] if ctx == "ctx-b" else [])})
    # Failure injection for tests: contexts listed here fail the matching read.
    if kind == "nodes" and c.get("fail_nodes"):
        fail("Error from server (Forbidden): nodes is forbidden: User cannot list resource \"nodes\"")
    if kind == "nodes":
        out({"items": c["nodes"]})
    if kind == "pods":
        out({"items": c["pods"]})
    if kind == "storageclass":
        out({"items": [] if c.get("no_px_groups") else [
            {"metadata": {"name": "px-csi-db", "annotations": {"storageclass.kubernetes.io/is-default-class": "true"}},
             "provisioner": "pxd.portworx.com", "parameters": {"repl": "3"}, "reclaimPolicy": "Delete",
             "allowVolumeExpansion": True},
            {"metadata": {"name": "gp3"}, "provisioner": "ebs.csi.aws.com"}]})
    if kind == "pv":
        out({"items": [] if c.get("no_px_groups") else [
            {"spec": {"csi": {"driver": "pxd.portworx.com"}, "capacity": {"storage": "100Gi"},
                      "storageClassName": "px-csi-db"}, "status": {"phase": "Bound"}},
            {"spec": {"csi": {"driver": "pxd.portworx.com"}, "capacity": {"storage": "50Gi"},
                      "storageClassName": "px-csi-db"}, "status": {"phase": "Released"}},
            {"spec": {"csi": {"driver": "ebs.csi.aws.com"}, "capacity": {"storage": "1Ti"},
                      "storageClassName": "gp3"}, "status": {"phase": "Bound"}}]})
    if kind == "configmaps":
        out({"items": [{"metadata": {"name": "px-versions", "namespace": "portworx"}, "data": {"versions": "x" * 10}},
                       {"metadata": {"name": "unrelated-app-config", "namespace": "portworx"}, "data": {"a": "b"}}]})
    if kind == "secrets":
        out({"items": [{"metadata": {"name": "px-essential", "namespace": "portworx"}, "type": "Opaque",
                        "data": {"px-essen-user-id": SECRET_B64, "px-osb-endpoint": SECRET_B64}},
                       {"metadata": {"name": "app-db-password", "namespace": "portworx"}, "type": "Opaque",
                        "data": {"password": SECRET_B64}}]})
    if kind == "storageclusters.core.libopenstorage.org":
        out({"items": c["stc"]})
    if kind == "storagenodes.core.libopenstorage.org":
        out({"items": c["snodes"]})
    if kind == "autopilotrules.autopilot.libopenstorage.org" and ctx == "ctx-b":
        fail('Error from server (Forbidden): autopilotrules.autopilot.libopenstorage.org is forbidden')
    if kind in PX_KINDS:
        item = {"metadata": {"name": kind.split(".")[0] + "-1", "namespace": "app"}, "status": {"status": "Ready"}}
        if kind.startswith("clusterpairs"):
            item["spec"] = {"config": {"clusters": {"remote": {"server": "https://k8s.remote.acme-corp.internal"}}},
                            "options": {"token": "PAIRINGTOKEN123", "ip": "10.1.2.3"}}
        out({"items": [item]})
    fail(f"fake kubectl: unknown kind {kind}", 3)


if __name__ == "__main__":
    main(sys.argv[1:])
