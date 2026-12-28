"""#35: exercise the exact subset used by the merged definitions, without a profile."""
import json
import sys
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import factory_config as config
import runtime_surface as surface


class RuntimeSurfaceTest(unittest.TestCase):
    def test_literal_blocks_sequences_and_flow_strings(self):
        data = ("# outside\njob:\n  prompt: |\n    a # literal\n\n    # still literal\n"
                "  other: |-\n    b\n\n  skills:\n    - first\n    - second # trailing\n"
                "fallback_providers:\n- provider: local\n  model: small\n- provider: next\n"
                "  model: large\nkeep_labels: [\"first\", \"factory:done\"]\n")
        expected = {"job": {"prompt": "a # literal\n\n# still literal\n", "other": "b",
                            "skills": ["first", "second"]},
                    "fallback_providers": [{"provider": "local", "model": "small"},
                                           {"provider": "next", "model": "large"}],
                    "keep_labels": '["first", "factory:done"]'}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "config.yaml")
            for newline in ("\n", "\r\n"):
                path.write_bytes(data.replace("\n", newline).encode())
                self.assertEqual(config.parse_config(path), expected)

    def test_fragment_only_compares_dependencies_and_redacts_credentials(self):
        declared = config.parse_config(ROOT / surface.CONFIG)
        live = config.parse_config(ROOT / surface.CONFIG)
        live["model"] = {"default": "private"}
        live["skills"]["auto_load"] = "[other, strata-first]"
        live["fallback_providers"].insert(0, {"provider": "another"})
        live["fallback_providers"][1]["extra"] = "private"
        compare = lambda: surface.assert_config_fragment(declared, live)
        self.assertEqual(compare(), [f"ASSERT-DRIFT {surface.CONFIG} unsafe fallback for local stages"])
        live["fallback_providers"].pop(0)
        self.assertEqual(compare(), [])
        live["agent"]["reasoning_effort"] = "low"
        line = f"ASSERT-DRIFT {surface.CONFIG} agent.reasoning_effort expected=max live="
        self.assertEqual(compare(), [line + "low"])
        del live["agent"]
        self.assertEqual(compare(), [line + "absent"])
        live["fallback_providers"].pop()
        live["skills"]["auto_load"] = ["other"]
        live["providers"]["strata-local"]["base_url"] = "https://example:private@localhost/v1"
        self.assertEqual(len(compare()), 4)
        self.assertNotIn("private", str(compare()))

    def test_local_route_rejects_missing_model_remote_endpoint_and_unsafe_fallback(self):
        profile = config.parse_config(ROOT / surface.CONFIG)
        profile["model"] = {"provider": "openai-codex", "default": "gpt-6.3-astra"}
        with patch.object(surface, "_load_store", return_value=profile), \
                patch.object(surface.http.client, "HTTPConnection") as http:
            response = http.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"data":[{"id":"gyro-gyro-s"}]}'
            surface.check_strata("home")
            http.return_value.request.assert_called_once_with("GET", "/v1/models")
            response.read.return_value = b'{"data":[]}'
            with self.assertRaises(ValueError):
                surface.check_strata("home")
            http.reset_mock()
            for key, value in [("fallback_model", profile["model"]), ("fallback_providers", [profile["model"]]),
                               ("providers", {}), ("providers", {"strata-local": {"model": "gyro-gyro-s",
                                                                            "base_url": "https://example.org"}})]:
                with patch.dict(profile, {key: value}), self.assertRaises(ValueError):
                    surface.check_strata("home")
            http.assert_not_called()

    def test_cron_by_name_normalizes_paths_not_prompt_changes(self):
        job = config.parse_config(ROOT / surface.TICK)["job"]
        job["prompt"] = "See {repo_root}/state and https://example.org/a\n"
        live = dict(job, id="variable", enabled=True, script=None, workdir=r"C:\repo",
                    prompt=r"See C:\repo\\state and https://example.org/a   ")
        live["schedule"] = {k: live.pop("schedule_" + k) for k in ("kind", "minutes", "display")}
        jobs = [{"id": job["name"]}, {"name": "unrelated"}]
        compare = lambda: surface.assert_cron_job({"job": job}, {"jobs": jobs}, "C:/repo")
        prefix = f"ASSERT-DRIFT {surface.TICK} "
        self.assertEqual(compare(), [prefix + "job=absent"])
        jobs.extend([live, live])
        self.assertEqual(compare(), [prefix + "job=ambiguous"])
        jobs.pop()
        self.assertEqual(compare(), [])
        live["schedule"]["display"] = "every 9m"
        self.assertEqual(compare(), [prefix + "schedule_display expected=every 1m live=every 9m"])
        live["schedule"]["display"] = "every 1m"
        live["prompt"] = live["prompt"].replace("://", ":/")
        self.assertRegex(compare()[0], r"prompt expected=[a-f0-9]{12} live=[a-f0-9]{12}$")
        self.assertNotIn("example.org", str(compare()))
        self.assertEqual(surface.normalize_prompt(r"Go C:\\repo\\logs https://host/a"),
                         "Go C:/repo/logs https://host/a")
        # F6 negatives: only absolute path spelling is re-spelled, never arithmetic or URL paths.
        self.assertEqual(surface.normalize_prompt("divide x//2 by x/2"), "divide x//2 by x/2")
        self.assertNotEqual(surface.normalize_prompt("https://host/a//b"),
                            surface.normalize_prompt("https://host/a/b"))
        self.assertNotEqual(surface.assert_cron_job({"job": job}, {"jobs": [dict(
            job, prompt="divide x//2 by x/2")]}, "C:/repo"), [])

    def test_trailing_repo_separators_do_not_create_prompt_or_workdir_drift(self):
        job = {"name": "tick", "prompt": "Run in {repo_root}.", "workdir": "{repo_root}", "enabled": True}
        live = dict(job, prompt="Run in C:/repo.", workdir=r"C:\repo", enabled=False)
        for suffix in ("/", "\\"):
            result = surface.assert_cron_job(job, [live], "C:/repo" + suffix)
            self.assertEqual(result, [f"ASSERT-DRIFT {surface.TICK} enabled expected=true live=false"])
        live.update(enabled=True, workdir="C:/repo///")
        self.assertEqual(surface.assert_cron_job(job, [live], "C:/repo"), [])
        live.update(workdir="C:/other/")
        self.assertEqual(surface.assert_cron_job(job, [live], "C:/repo"),
                         [f"ASSERT-DRIFT {surface.TICK} workdir mismatch"])

    def _audit(self, tmp):
        targets = {key: str(Path(tmp, path)) for key, path in surface.LIVE_STORES.items()}
        targets.update(hermes_home=tmp, repo_root="/repo", assert_surface=[
            (surface.CONFIG, "live_config"), (surface.TICK, "live_jobs"), (surface.DAILY, "live_jobs")])
        return surface.audit(targets, {a: (ROOT / a).read_bytes() for a, _ in targets["assert_surface"]})

    def test_absent_unreadable_or_malformed_targets_never_raise(self):
        with tempfile.TemporaryDirectory() as tmp:
            for contents in (None, b"\xff", b"bad file", b"[]"):
                if contents is not None:
                    for rel in surface.LIVE_STORES.values():
                        path = Path(tmp, rel)
                        path.parent.mkdir(exist_ok=True)
                        path.write_bytes(contents)
                lines = self._audit(tmp)
                self.assertEqual(len(lines), 3)
                self.assertTrue(all(line.startswith("ASSERT-TARGET-MISSING ") for line in lines))
                if contents is None:
                    self.assertFalse(list(Path(tmp).iterdir()))
            bad = {"hermes_home": tmp, "live_config": str(Path(tmp, "other")),
                   "assert_surface": [(surface.CONFIG, "live_config")]}
            self.assertEqual(surface.audit(bad, {surface.CONFIG: b"agent:\n  reasoning_effort: low"}),
                             [f"ASSERT-TARGET-MISSING {surface.CONFIG} target={bad['live_config']}"])

    def test_audit_lines_are_sorted_and_byte_stable(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "cron").mkdir()
            Path(tmp, "cron/jobs.json").write_text(json.dumps({"jobs": []}))
            Path(tmp, "config.yaml").write_text("agent:\n  reasoning_effort: low\n")
            lines = self._audit(tmp)
            self.assertGreater(len(lines), 3)
            self.assertEqual(lines, sorted(lines))
            self.assertEqual("\n".join(lines).encode(), "\n".join(self._audit(tmp)).encode())
            self.assertNotRegex(str(lines), r"\d{4}-\d\d-\d\dT")
