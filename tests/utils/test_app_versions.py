from importlib.metadata import packages_distributions

import pytest

from NanoVNASaver.utils import (
    get_app_version,
    get_host_platform,
    get_lib_versions,
    get_runtime_information,
)


def test_get_app_version() -> None:
    # Look up by import package, not by the distribution name that
    # get_app_version() uses: a wrong name there must fail, not skip.
    if "NanoVNASaver" not in packages_distributions():
        pytest.skip("NanoVNASaver is not installed (run from the source tree)")

    result = get_app_version()

    assert result
    assert result != "unknown"


def test_get_lib_versions() -> None:
    result = get_lib_versions()

    # at least 2xQt, numpy, scipy and NanoVNASaver itself
    assert len(result) > 6


def test_get_host_platform() -> None:
    result = get_host_platform()

    assert len(result) == 2


def test_get_runtime_information() -> None:
    result = get_runtime_information()

    assert len(result) > 8
    assert result[0].startswith("Platform: ")
    assert result[1].startswith("CPU: ")
