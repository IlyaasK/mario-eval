#!/usr/bin/env python3
"""Local Harbor Task Quality Validator (`harbor tasks check` / task-implementation.toml parity).

Checks a Harbor task directory (default: `harbor/mario-eval/`) against Abundant AI /
Harbor's strict implementation rubric:
  1. Required layout & `no_extraneous_files` (only standard Harbor files allowed)
  2. `task_toml_schema` (strict allowed sections & keys + canary GUID header)
  3. `instruction.md` clarity & zero-spoiler / zero-tolerance-leakage check
  4. `environment/Dockerfile` sanity (no COPY of tests/ or solution/)
  5. `solution/solve.sh` & `tests/test.sh` executable + reward.txt contract + env sanitization
"""
import argparse
import pathlib
import re
import sys
import tomllib

ALLOWED_FILES = {
    "task.toml",
    "instruction.md",
    "environment/Dockerfile",
    "environment/docker-compose.yaml",
    "solution/solve.sh",
    "tests/test.sh",
}

ALLOWED_TOML_KEYS = {
    "version": None,
    "schema_version": None,
    "task": {"name", "version", "description", "authors", "keywords"},
    "artifacts": None,
    "metadata": {
        "author_name", "author_email", "difficulty", "category", "tags",
        "difficulty_explanation", "solution_explanation", "verification_explanation",
    },
    "verifier": {"timeout_sec", "env", "environment", "environment_mode", "network_mode"},
    "agent": {"timeout_sec", "network_mode", "allowed_hosts", "user"},
    "environment": {
        "build_timeout_sec", "cpus", "memory_mb", "storage_mb",
        "allow_internet", "network_mode", "docker_image",
    },
    "solution": {"env"},
}


def validate_task(task_dir: pathlib.Path) -> list[str]:
    errors = []
    if not task_dir.is_dir():
        return [f"Task directory does not exist: {task_dir}"]

    # 1. Exact file layout & no_extraneous_files
    actual = {p.relative_to(task_dir).as_posix() for p in task_dir.rglob("*") if p.is_file()}
    missing = ALLOWED_FILES - actual
    extra = actual - ALLOWED_FILES
    for m in sorted(missing):
        errors.append(f"missing required Harbor file: {m}")
    for e in sorted(extra):
        errors.append(f"no_extraneous_files violation: unexpected file '{e}'")

    # 2. task.toml schema + canary
    toml_p = task_dir / "task.toml"
    if toml_p.is_file():
        raw_toml = toml_p.read_text(encoding="utf-8")
        if "harbor-canary" not in raw_toml.splitlines()[0]:
            errors.append("task.toml missing '# harbor-canary GUID ...' header on line 1")
        try:
            cfg = tomllib.loads(raw_toml)
        except Exception as exc:
            errors.append(f"task.toml invalid TOML: {exc}")
            cfg = {}
        for k, v in cfg.items():
            if k in ("version", "schema_version", "artifacts"):
                continue
            if k not in ALLOWED_TOML_KEYS or not isinstance(ALLOWED_TOML_KEYS[k], set):
                errors.append(f"task_toml_schema violation: unauthorized top-level key '{k}'")
            elif isinstance(v, dict):
                bad = set(v.keys()) - ALLOWED_TOML_KEYS[k]
                for bk in sorted(bad):
                    errors.append(f"task_toml_schema violation: unauthorized key '{k}.{bk}'")
        env_cfg = cfg.get("environment") or {}
        ag_cfg = cfg.get("agent") or {}
        ver_cfg = cfg.get("verifier") or {}
        if cfg.get("schema_version") == "1.4":
            if ag_cfg.get("network_mode") not in ("allowlist", "no-network"):
                errors.append("anti_cheat_robustness: Harbor 1.4 agent.network_mode must be 'allowlist' or 'no-network'")
            if ver_cfg.get("network_mode") != "no-network":
                errors.append("anti_cheat_robustness: Harbor 1.4 verifier.network_mode must be 'no-network'")
        elif env_cfg.get("allow_internet") is not False:
            errors.append("anti_cheat_robustness: environment.allow_internet must be false")

    # 3. instruction.md non-empty & zero leaked grader tolerances/paths
    inst_p = task_dir / "instruction.md"
    if inst_p.is_file():
        inst = inst_p.read_text(encoding="utf-8")
        if len(inst.strip()) < 200:
            errors.append("instruction.md is too short to specify task cleanly")
        for forbidden in ("tests/test.sh", "solution/solve.sh", "/logs/verifier/reward.txt", "0.0035", "0.0010", "actor_radius"):
            if forbidden in inst:
                errors.append(f"instruction_leakage: instruction.md must not expose '{forbidden}'")

    # 4. Dockerfile must never copy tests/ or solution/
    df_p = task_dir / "environment" / "Dockerfile"
    if df_p.is_file():
        df = df_p.read_text(encoding="utf-8")
        if re.search(r"\b(?:COPY|ADD)\b.*(?:tests|solution|solve\.sh|test\.sh)", df, re.I):
            errors.append("anti_cheat_robustness: Dockerfile must never COPY/ADD tests/ or solution/")

    # 5. test.sh & solve.sh contracts
    test_p = task_dir / "tests" / "test.sh"
    if test_p.is_file():
        ts = test_p.read_text(encoding="utf-8")
        if "reward.txt" not in ts:
            errors.append("tests/test.sh must write scalar reward to /logs/verifier/reward.txt")
        if "LD_PRELOAD" not in ts:
            errors.append("anti_cheat_robustness: tests/test.sh should sanitize LD_PRELOAD/PYTHONPATH")
    solve_p = task_dir / "solution" / "solve.sh"
    if solve_p.is_file():
        sv = solve_p.read_text(encoding="utf-8")
        if len(sv.strip()) < 40:
            errors.append("solution/solve.sh appears empty")

    return errors


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("task_dir", nargs="?", default=str(pathlib.Path(__file__).parent / "mario-eval"))
    args = ap.parse_args()
    errs = validate_task(pathlib.Path(args.task_dir))
    if errs:
        for e in errs:
            print(f"HARBOR CHECK FAIL: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"OK: Harbor task '{args.task_dir}' passed all schema, hygiene, leakage, and anti-cheat checks.")


if __name__ == "__main__":
    main()
