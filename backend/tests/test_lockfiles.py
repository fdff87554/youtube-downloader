"""The lockfiles have to satisfy pyproject.toml.

CI and the image install only what the lockfiles pin. A pull request that
bumps pyproject.toml alone therefore passes while testing the old version,
which is what Dependabot's yt-dlp updates did.
"""

import re
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

BACKEND = Path(__file__).parent.parent
PROJECT = tomllib.loads((BACKEND / "pyproject.toml").read_text())["project"]
RUNTIME = PROJECT["dependencies"]
DEV = PROJECT["optional-dependencies"]["dev"]


def _pins(lockfile: str) -> dict[str, str]:
    pin = re.compile(r"^([\w.-]+)(?:\[.*\])?==(\S+)", re.MULTILINE)
    return {
        canonicalize_name(name): version
        for name, version in pin.findall((BACKEND / lockfile).read_text())
    }


@pytest.mark.parametrize(
    ("lockfile", "requirements"),
    [("requirements.lock", RUNTIME), ("requirements-dev.lock", RUNTIME + DEV)],
)
def test_every_requirement_is_met_by_its_pin(
    lockfile: str, requirements: list[str]
) -> None:
    pins = _pins(lockfile)

    for requirement in map(Requirement, requirements):
        pinned = pins.get(canonicalize_name(requirement.name))
        assert pinned and requirement.specifier.contains(pinned), (
            f"{lockfile} pins {requirement.name} {pinned}, but pyproject.toml asks "
            f"for {requirement.specifier}. Regenerate both lockfiles (see README)."
        )


def test_the_tests_run_the_versions_the_image_ships() -> None:
    shipped, tested = _pins("requirements.lock"), _pins("requirements-dev.lock")

    assert {name: tested.get(name) for name in shipped} == shipped
