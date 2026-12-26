"""The baseline overlay of the offline router-version check (B67 item 6).

`--baseline-candidate FILE` compares a candidate with a second candidate
instead of with the routing config as loaded. The second file is laid over
the loaded config in a SCRATCH config directory -- written, loaded with
`load_settings` and put through the boot's own config lint, exactly as a
deployment's config would be -- and the directory is deleted before the
function returns or raises. The real `config/` is only read.

This is the one module of the check that writes a file, and it writes only
inside the temporary directory it creates
(`tests/eval/test_baseline_overlay.py` holds that). Nothing here is read by
serving code (`tests/eval/test_isolation.py`).
"""
from __future__ import annotations

import contextlib
import os
import tempfile
from pathlib import Path

import yaml

from app.config.lint import ConfigLintError, enforce, lint_settings
from app.config.loader import load_settings, read_config_file
from app.config.schema import Settings
from app.eval.candidate import Candidate, CandidateError, lay_over
from app.eval.strategies import _REQUIRED_WEIGHT_KEYS

#: The four config files a scratch config directory holds (CLAUDE.md,
#: "Configuration").
CONFIG_FILES = ("serving.yaml", "routing.yaml", "policy.yaml", "pricing.yaml")
#: The prefix of a scratch config directory's name, under the system temp dir.
SCRATCH_PREFIX = "routeforge-baseline-"


@contextlib.contextmanager
def _without_config_overlay_env():
    """`SP_CONFIG_OVERLAY_DIR` unset for the duration, restored after. The
    scratch directory already holds the overlay merged in; applying it again
    on load would put it back OVER the candidate's keys."""
    saved = os.environ.pop("SP_CONFIG_OVERLAY_DIR", None)
    try:
        yield
    finally:
        if saved is not None:
            os.environ["SP_CONFIG_OVERLAY_DIR"] = saved


def baseline_overlay_settings(candidate: Candidate, config_dir: str = "config") -> Settings:
    """B67 item 6: the deployment `Settings` with `candidate`'s routing keys
    laid over them, loaded from a SCRATCH config directory -- the baseline of
    a check that compares two candidates with each other.

    The config as loaded (`config_dir`, with `SP_CONFIG_OVERLAY_DIR` merged
    over it exactly as a boot merges it) is written to a new temporary
    directory with the candidate laid over `routing.yaml` (`lay_over`, the
    same rule as `candidate_settings`). That directory is then loaded with
    `load_settings` and must pass the boot's own config lint: every
    `lint_settings` error, then `enforce`. The directory is removed before
    this returns or raises. `config_dir` itself is only read.

    Unlike `candidate_settings`, which judges only what an overlay adds, this
    is a boot: a lint error anywhere in the scratch config refuses it.

    Raises `CandidateError` naming the violation."""
    with tempfile.TemporaryDirectory(prefix=SCRATCH_PREFIX) as scratch:
        for name in CONFIG_FILES:
            raw = read_config_file(config_dir, name)
            if name == "routing.yaml":
                raw = lay_over(raw, candidate.routing)
            Path(scratch, name).write_text(
                yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        with _without_config_overlay_env():
            try:
                settings = load_settings(scratch)
            # AttributeError: a block that is not a mapping (`.get` on a str);
            # YAMLError: a value safe_dump wrote that does not read back.
            except (ValueError, KeyError, TypeError, AttributeError,
                    yaml.YAMLError) as exc:
                raise CandidateError("routing", f"the scratch config does not load: "
                                                f"{exc}") from exc
    errors = lint_settings(settings)
    if errors:
        raise CandidateError("routing", "config lint (scratch config directory): "
                                        + "; ".join(errors))
    try:
        enforce(settings)
    except ConfigLintError as exc:
        raise CandidateError("routing", f"config lint (scratch config directory): "
                                        f"{exc}") from exc
    missing = [k for k in _REQUIRED_WEIGHT_KEYS if k not in settings.routing.weights]
    if missing:
        raise CandidateError("routing.weights", f"is missing required key(s) {missing}")
    return settings
