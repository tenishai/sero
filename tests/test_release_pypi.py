"""release.yml's PyPI jobs: a tag publishes, and the job that can mint the upload token runs
nothing fetched from PyPI (pypa/gh-action-pypi-publish's README asks for the split)."""

from pathlib import Path

import yaml

RELEASE = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml"
TAG = "github.ref_type == 'tag'"


def test_pypi_publishes_only_a_tag_from_a_job_that_runs_nothing_beside_the_token():
    doc = yaml.safe_load(RELEASE.read_text())
    assert set(doc[True]) == {"push", "workflow_dispatch"}, "a merge to main publishes nothing"
    assert set(doc[True]["push"]) == {"tags"}
    jobs = doc["jobs"]
    oidc = [name for name, job in jobs.items() if (job.get("permissions") or {}).get("id-token")]
    assert oidc == ["pypi"], f"only the pypi job may mint an OIDC token, not {oidc}"
    build, pypi = jobs["pypi-build"], jobs["pypi"]
    assert {"checks", "release"} <= set(build["needs"]), "PyPI goes after the tests and the release"
    assert build["permissions"] == {"contents": "read"}, "the build runs unpinned code: no token"
    assert pypi["needs"] == ["pypi-build"]
    assert pypi["permissions"] == {"id-token": "write"}, "the token, and nothing beside it"
    assert pypi.get("if") == TAG, "a dry run never asks for the token"
    assert pypi["environment"]["name"] == "pypi", "the trusted publisher names this environment"
    assert [s for s in pypi["steps"] if "run" in s] == [], "no script beside the token"
    used = [s.get("uses", "").split("@")[0] for s in pypi["steps"]]
    assert used == ["actions/download-artifact", "pypa/gh-action-pypi-publish"], (
        f"the token job fetches the built files and publishes them, nothing else: {used}"
    )
    publish = pypi["steps"][-1]
    assert publish["uses"].startswith("pypa/gh-action-pypi-publish@")
    assert publish.get("if") == TAG, "a dry run never uploads"
    assert not {"password", "user"} & set(publish.get("with", {})), "no token is passed"
