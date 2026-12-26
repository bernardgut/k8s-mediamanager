"""Tests of the rendered chart that need more than one template at a time; skipped without helm and PyYAML.

Run from the repository root: python3 -B -m unittest discover -s tests/arr_sync
"""
import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest

try:
    import yaml
except ImportError:
    yaml = None

REPO = pathlib.Path(__file__).resolve().parents[2]
CHART = REPO / "charts" / "k8s-mediamanager"
SCRIPT = CHART / "files" / "arr-sync" / "arr_sync.py"
DESIRED = json.loads((REPO / "tests/arr_sync/contract/desired.json").read_text(encoding="utf-8"))
CLIENT = {"config": {"auth": {"username": "admin", "existingSecret": "my-qbittorrent"}}}


def music_values():
    """Return values that switch the whole music part on, with the settings of the contract test."""
    apps = {name: {key: value for key, value in DESIRED[name].items() if key != "url"}
            for name in ("lidarr", "prowlarr", "plex")}
    apps["lidarr"].pop("apiKey")
    return {
        "global": {"prometheusRule": {"enabled": True}}, "qbittorrent": CLIENT,
        "lidarr": {"enabled": True, "auth": {"existingSecret": "my-lidarr"}, "appSelector": True,
                   "image": {"tag": f"{DESIRED['lidarr']['version']}@sha256:0"}},
        "cleanuparr": {"enabled": True, "config": {"enabled": True, "arr": {
            "lidarr": {"instances": [{"name": "lidarr", "fromChart": True}]}}}},
        "arrSync": {"enabled": True, "mode": "apply", "apps": apps}}


def render(values):
    """Return the rendered objects as (kind, name) -> object."""
    with tempfile.NamedTemporaryFile("w", suffix=".json") as handle:
        json.dump(values, handle)
        handle.flush()
        text = subprocess.run(["helm", "template", "kmm", str(CHART), "-n", "media", "-f", handle.name],
                              check=True, capture_output=True, text=True).stdout
    return {(item["kind"], item["metadata"]["name"]): item for item in yaml.safe_load_all(text) if item}


def pod_specs(objects):
    """Yield (object name, pod spec) of every workload."""
    for (kind, name), item in objects.items():
        if kind in ("Deployment", "Job", "StatefulSet"):
            yield f"{kind}/{name}", item["spec"]["template"]["spec"]
        elif kind == "CronJob":
            yield f"{kind}/{name}", item["spec"]["jobTemplate"]["spec"]["template"]["spec"]


def references(spec):
    """Yield (kind, name) of every ConfigMap, Secret and claim a pod needs to start."""
    for volume in spec.get("volumes") or []:
        for key, field, kind in (("configMap", "name", "ConfigMap"), ("secret", "secretName", "Secret"),
                                 ("persistentVolumeClaim", "claimName", "PersistentVolumeClaim")):
            if key in volume and not volume[key].get("optional"):
                yield kind, volume[key][field]
    for container in [*(spec.get("initContainers") or []), *spec["containers"]]:
        for entry in container.get("env") or []:
            for key, kind in (("configMapKeyRef", "ConfigMap"), ("secretKeyRef", "Secret")):
                if key in (entry.get("valueFrom") or {}):
                    yield kind, entry["valueFrom"][key]["name"]


@unittest.skipUnless(yaml and shutil.which("helm"), "needs helm and PyYAML")
class RenderTest(unittest.TestCase):
    """What the templates promise each other."""

    @classmethod
    def setUpClass(cls):
        cls.music = render(music_values())
        cls.plain = render({"qbittorrent": CLIENT})

    def test_every_reference_exists(self):
        """A pod that names a missing ConfigMap or Secret would never start."""
        outside = {("Secret", name) for name in ("my-lidarr", "my-prowlarr", "my-plex", "my-qbittorrent")}
        outside.add(("PersistentVolumeClaim", "media-pvc"))
        for objects in (self.music, self.plain):
            for name, spec in pod_specs(objects):
                missing = set(references(spec)) - set(objects) - outside
                self.assertEqual(missing, set(), name)

    def test_job_gets_the_tested_script_and_settings(self):
        """The ConfigMap carries the script byte for byte and settings the script accepts."""
        data = self.music["ConfigMap", "kmm-k8s-mediamanager-arr-sync"]["data"]
        self.assertEqual(data["arr_sync.py"], SCRIPT.read_text(encoding="utf-8"))
        desired = json.loads(data["desired.json"])
        self.assertEqual(desired["lidarr"]["config"], DESIRED["lidarr"]["config"])
        self.assertEqual(desired["lidarr"]["customformat"], DESIRED["lidarr"]["customformat"])
        with tempfile.TemporaryDirectory() as root:
            for secret in ("my-lidarr/api_key", "my-lidarr/ui_password", "my-prowlarr/api_key",
                           "my-qbittorrent/api_key", "my-plex/token"):
                path = pathlib.Path(root, secret)
                path.parent.mkdir(exist_ok=True)
                path.write_text("dummy-value")
            state = pathlib.Path(root, "desired.json")
            state.write_text(data["desired.json"])
            check = ("import runpy, sys; "
                     "runpy.run_path(sys.argv[1])['load_desired'](sys.argv[2], sys.argv[3])")
            subprocess.run(["python3", "-I", "-B", "-c", check, str(SCRIPT), str(state), root], check=True,
                           capture_output=True)

    def test_no_key_is_rendered(self):
        """With Secrets for all keys, no object holds Lidarr's or qBittorrent's credential."""
        text = json.dumps([item for (kind, name), item in self.music.items() if "lidarr" in name or "arr-sync" in name])
        self.assertNotIn("CHANGEME", text)
        self.assertNotIn(("ConfigMap", "kmm-k8s-mediamanager-init-lidarr"), self.music)

    def test_one_monitor_per_service(self):
        """Every ServiceMonitor selects exactly one Service."""
        services = [item["metadata"]["labels"] for (kind, _), item in self.music.items() if kind == "Service"]
        monitors = {name: item["spec"]["selector"]["matchLabels"]
                    for (kind, name), item in self.music.items() if kind == "ServiceMonitor"}
        self.assertTrue(monitors)
        for name, wanted in monitors.items():
            hits = sum(wanted.items() <= labels.items() for labels in services)
            self.assertEqual(hits, 1, name)

    def test_containers_are_restricted(self):
        """The new job and Lidarr fit the restricted Pod Security profile and have limits."""
        for name, spec in pod_specs(self.music):
            if "lidarr" not in name and "arr-sync" not in name:
                continue
            self.assertTrue(spec["securityContext"]["runAsNonRoot"], name)
            self.assertEqual(spec["securityContext"]["seccompProfile"], {"type": "RuntimeDefault"}, name)
            for container in spec["containers"]:
                context = container["securityContext"]
                self.assertEqual((context["allowPrivilegeEscalation"], context["readOnlyRootFilesystem"],
                                  context["capabilities"]), (False, True, {"drop": ["ALL"]}), name)
                self.assertIn("memory", container["resources"]["limits"], name)


if __name__ == "__main__":
    unittest.main()
