"""Read-only comparisons of merged factory definitions with two Hermes stores (#35)."""
import hashlib
import http.client
import json
import os
import re
import stat

import factory_config

CONFIG = "runtime/hermes-config.fragment.yaml"
TICK = "runtime/cron-tick.yaml"
DAILY = "runtime/cron-daily-review.yaml"
LIVE_STORES = {"live_config": "config.yaml", "live_jobs": "cron/jobs.json"}
CONFIG_FIELDS = ("providers.strata-local.base_url", "providers.strata-local.model",
                 "agent.reasoning_effort")
JOB_FIELDS = ("schedule_kind", "schedule_minutes", "schedule_expr", "schedule_display",
              "skills", "model", "provider", "script", "monitor_script", "workdir",
              "deliver", "enabled", "prompt")


def normalize_prompt(text, repo_root=""):
    """Normalize ABSOLUTE filesystem path spelling only (#35 F6).

    Collapsing separators used to run over the whole prompt, so arithmetic like `x//2` hashed
    the same as `x/2`, and two URL paths differing only by a doubled slash looked identical.
    Only drive-letter spans (and spans rooted at the resolved repo root) are re-spelled; words,
    schemes and URL paths keep their own bytes. Braces are never expanded arbitrarily.
    """
    text = text.replace("{repo_root}", str(repo_root))
    patterns = [r"(?<![\w:/.-])[A-Za-z]:[\\/][^\s]*"]
    if repo_root:
        patterns.append(re.escape(str(repo_root)) + r"[^\s]*")
    text = re.sub("|".join(patterns),
                  lambda m: re.sub(r"/{2,}", "/", m.group(0).replace("\\", "/")), text)
    return "\n".join(line.rstrip() for line in text.splitlines()).rstrip()


def _get(obj, key):
    for field in key.split("."):
        obj = obj.get(field) if isinstance(obj, dict) else None
    return obj


def _safe(value):
    """Never serialize mappings, prompts, arbitrary URLs or credential-bearing fields."""
    if value is None:
        return "absent"
    if isinstance(value, (str, bool, int)):
        text = str(value)
        if re.fullmatch(r"[\w. /:*+-]{0,100}", text, re.ASCII) and "://" not in text:
            return text or '""'
        if re.fullmatch(r"https?://[A-Za-z0-9.:-]+(?:/v\d+)?/?", text):
            return text
    return "redacted"


def _difference(artifact, field, expected, actual):
    return (f"ASSERT-DRIFT {artifact} {field} expected={_safe(expected)} "
            f"live={_safe(actual)}")


def _list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.startswith("[") and value.endswith("]"):
        try:
            return json.loads(value)
        except ValueError:
            return [s.strip().strip("'\"") for s in value[1:-1].split(",") if s.strip()]
    return []


STRATA_PROVIDER = "strata-local"
STRATA_MODEL = "gyro-gyro-s"
STRATA_ENDPOINT = "http://127.0.0.1:47831/v1"


def _is_local(row):
    return (isinstance(row, dict) and row.get("provider") == STRATA_PROVIDER
            and row.get("model") == STRATA_MODEL and row.get("base_url", STRATA_ENDPOINT) == STRATA_ENDPOINT)


def _safe_rows(rows):
    if not rows or rows in ("[]", "null"):
        return True
    if isinstance(rows, dict):
        return _is_local(rows)
    return isinstance(rows, list) and all(map(_is_local, rows))


def safe_fallbacks(profile):
    """Hermes appends legacy fallback_model entries after fallback_providers."""
    return _safe_rows(profile.get("fallback_providers")) and _safe_rows(profile.get("fallback_model"))


def check_strata(home):
    """Fail before launch if the local-only route could escape to a profile fallback."""
    profile = _load_store(home, "live_config")
    route = _get(profile, "providers.strata-local")
    if (not isinstance(route, dict) or route.get("model") != STRATA_MODEL
            or route.get("base_url") != STRATA_ENDPOINT or not safe_fallbacks(profile)):
        raise ValueError("unverified strata-local route or fallback")
    connection = http.client.HTTPConnection("127.0.0.1", 47831, timeout=5)
    try:
        connection.request("GET", "/v1/models")
        response = connection.getresponse()
        data = json.load(response) if response.status == 200 else {}
        if not any(row.get("id") == STRATA_MODEL for row in data.get("data", [])):
            raise ValueError("strata-local model unavailable")
    finally:
        connection.close()


def assert_config_fragment(declared, live_cfg, artifact=CONFIG):
    """Only dependency keys are public. Extra providers, skills and model choices are private."""
    lines = []
    if "fallback_providers" in declared and not safe_fallbacks(live_cfg):
        lines.append(f"ASSERT-DRIFT {artifact} unsafe fallback for local stages")
    for key in CONFIG_FIELDS:
        expected, actual = _get(declared, key), _get(live_cfg, key)
        if expected is not None and actual != expected:
            lines.append(_difference(artifact, key, expected, actual))
    for key in ("skills.auto_load", "fallback_providers"):
        lines.extend(_required_items(key, declared, live_cfg, artifact))
    return sorted(lines)


def _required_items(key, declared, live_cfg, artifact):
    have = _list(_get(live_cfg, key))
    for required in _list(_get(declared, key)):
        if key == "fallback_providers" and isinstance(required, dict):
            fields = {k: required[k] for k in ("provider", "model") if k in required}
            if any(isinstance(v, dict) and all(v.get(k) == val for k, val in fields.items())
                   for v in have):
                continue
            required = "/".join(str(v) for v in fields.values())
        elif required in have:
            continue
        yield _difference(artifact, key, required, None)


def _job_value(key, value, repo_root):
    if key in ("script", "monitor_script") and value is None:
        return ""
    if key == "enabled" and value is not None:
        return str(value).lower()
    if key == "skills" and value is not None:
        return _list(value)
    if key in ("prompt", "workdir") and isinstance(value, str):
        value = normalize_prompt(value, repo_root)
        if key == "prompt":
            return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        return factory_config.directory_path(value)
    return value


def _live_value(live, key, expected):
    value = live.get(key)
    if not key.startswith("schedule_"):
        return value
    nested = _get(live, key.replace("schedule_", "schedule."))
    if value is None or (nested is not None and nested != expected):
        return nested
    return value


def _job_difference(artifact, key, expected, actual):
    # Never include paths, delivery addresses, skill lists or untrusted prompt text.
    if key in ("schedule_kind", "schedule_minutes", "schedule_expr", "schedule_display",
               "model", "provider", "enabled", "prompt"):
        return _difference(artifact, key, expected, actual)
    return f"ASSERT-DRIFT {artifact} {key} mismatch"


def assert_cron_job(declared, jobs_json, repo_root="", artifact=None):
    repo_root = factory_config.directory_path(repo_root)
    job = declared.get("job", declared)
    name = job.get("name")
    artifact = artifact or (DAILY if name == "software-factory-daily-review" else TICK)
    jobs = jobs_json.get("jobs") if isinstance(jobs_json, dict) else jobs_json
    if not isinstance(jobs, list):
        raise ValueError("missing job list")
    found = [j for j in jobs if isinstance(j, dict) and name and j.get("name") == name]
    if len(found) != 1:
        return [f"ASSERT-DRIFT {artifact} job=" + ("ambiguous" if found else "absent")]
    live = found[0]
    lines = []
    for key in JOB_FIELDS:
        if key not in job:
            continue
        actual = _live_value(live, key, job[key])
        expected = _job_value(key, job[key], repo_root)
        actual = _job_value(key, actual, repo_root)
        if actual != expected:
            lines.append(_job_difference(artifact, key, expected, actual))
    return sorted(lines)


def redirected(path):
    """Reject symlinks, reparse points (including junctions), and hard-linked files."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    return (stat.S_ISLNK(info.st_mode) or
            bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT) or
            (not stat.S_ISDIR(info.st_mode) and info.st_nlink > 1))


def _load_store(home, key):
    if redirected(home):
        raise ValueError("redirected profile")
    path = home
    for part in LIVE_STORES[key].split("/"):
        path = os.path.join(path, part)
        if redirected(path):
            raise ValueError("redirected live store")
    if not os.path.isfile(path):
        raise ValueError("missing live store")
    if key == "live_config":
        cfg = factory_config.parse_config(path)
        if not cfg:
            raise ValueError("empty live config")
        return cfg
    with open(path, encoding="utf-8") as fh:
        document = json.load(fh)
    if not isinstance(document, dict) or not isinstance(document.get("jobs"), list):
        raise ValueError("malformed job store")
    return document


def _read_once(home, target, key, stores):
    if key not in LIVE_STORES or os.path.normcase(os.path.abspath(target)) != os.path.normcase(
            os.path.abspath(os.path.join(home, LIVE_STORES[key]))):
        raise ValueError("not an allowed live store")
    if key not in stores:
        try:
            stores[key] = _load_store(home, key)
        except (ValueError, OSError, TypeError, RecursionError):
            stores[key] = None  # cache failed reads for the remaining assertions
    if stores[key] is None:
        raise ValueError("unreadable store")
    return stores[key]


def audit(paths, definitions):
    """Read only the two fixed stores, once each. Missing definitions need no live read."""
    home = paths["hermes_home"]
    stores, lines = {}, []
    for artifact, key in paths["assert_surface"]:
        blob = definitions.get(artifact)
        if blob is None:
            lines.append(f"ASSERT-MISSING {artifact}")
            continue
        try:
            declared = factory_config.parse_config_text(blob.decode("utf-8"))
            if not declared or (key == "live_jobs" and not _get(declared, "job.name")):
                raise ValueError("invalid definition")
        except (ValueError, TypeError):
            lines.append(f"ASSERT-MISSING {artifact}")
            continue
        target = paths.get(key, "")
        try:
            store = _read_once(home, target, key, stores)
            if key == "live_config":
                lines.extend(assert_config_fragment(declared, store, artifact))
            else:
                lines.extend(assert_cron_job(declared, store, paths["repo_root"], artifact))
        except (ValueError, OSError, TypeError, RecursionError):
            lines.append(f"ASSERT-TARGET-MISSING {artifact} target={target}")
    return sorted(lines)
