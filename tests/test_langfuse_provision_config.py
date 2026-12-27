"""B15(c): the opt-in provisioning switches in serving.yaml observability.langfuse
and the boot lint that guards them. The org key itself never appears in config;
only the NAMES of the env vars that hold it."""
import copy
from pathlib import Path
import shutil

import pytest
import yaml

from app.config.lint import lint_settings
from app.config.loader import load_settings

REPO = Path(__file__).resolve().parent.parent


def _lf(s):
    return s.serving.observability.langfuse


def test_defaults_are_off_and_name_the_env_vars():
    lf = _lf(load_settings())
    assert lf.provision_projects is False
    assert lf.provision_on_create is False
    assert lf.org_public_key_env == "LANGFUSE_ORG_PUBLIC_KEY"
    assert lf.org_secret_key_env == "LANGFUSE_ORG_SECRET_KEY"


def test_loader_reads_the_switches_from_serving_yaml(tmp_path):
    cfg = tmp_path / "config"
    shutil.copytree(REPO / "config", cfg)
    raw = yaml.safe_load((cfg / "serving.yaml").read_text())
    raw["observability"]["langfuse"].update({
        "provision_projects": True, "provision_on_create": True,
        "org_public_key_env": "MY_ORG_PK", "org_secret_key_env": "MY_ORG_SK"})
    (cfg / "serving.yaml").write_text(yaml.safe_dump(raw))
    s = load_settings(str(cfg))
    lf = _lf(s)
    assert (lf.provision_projects, lf.provision_on_create) == (True, True)
    assert (lf.org_public_key_env, lf.org_secret_key_env) == ("MY_ORG_PK", "MY_ORG_SK")
    # nested under `observability`, which serving.yaml owns: no concern violation
    assert not [e for e in lint_settings(s) if "CONCERN_IN_WRONG_FILE" in e]
    assert not [e for e in lint_settings(s) if "LANGFUSE_" in e]


def test_on_create_without_provision_projects_is_a_named_violation():
    s = copy.deepcopy(load_settings())
    _lf(s).provision_on_create = True
    errs = lint_settings(s)
    assert any(e.startswith("LANGFUSE_PROVISION_ON_CREATE_WITHOUT_PROVISION") for e in errs)


@pytest.mark.parametrize("field", ["org_public_key_env", "org_secret_key_env"])
@pytest.mark.parametrize("bad", ["", "has space", "sk-lf-0123456789", "pk-lf-abc", "1ABC"])
def test_org_key_env_must_be_an_env_var_name(field, bad):
    s = copy.deepcopy(load_settings())
    setattr(_lf(s), field, bad)
    errs = lint_settings(s)
    hits = [e for e in errs if e.startswith("LANGFUSE_ORG_KEY_ENV_INVALID")]
    assert hits
    # a pasted key must not be echoed back into the boot log
    if bad.startswith(("sk-", "pk-")):
        assert all(bad not in e for e in hits)


def test_provisioning_on_without_langfuse_is_a_named_violation():
    s = copy.deepcopy(load_settings())
    _lf(s).provision_projects = True
    _lf(s).enabled = False
    assert any(e.startswith("LANGFUSE_PROVISION_WITHOUT_LANGFUSE")
               for e in lint_settings(s))
