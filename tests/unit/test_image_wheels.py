import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[2]
PURE_SDISTS = {"pyaes"}
ARCHES = ("x86_64", "aarch64")


def image_python() -> str:
    found = re.search(
        r"^FROM python:(\d+)\.(\d+)-slim", (ROOT / "Dockerfile").read_text()
    )
    assert found
    return "".join(found.groups())


def fits(wheel: str, python: str, arch: str) -> bool:
    _, _, tags = wheel.removesuffix(".whl").partition("-")
    pythons, abi, platform = tags.rsplit("-", 3)[-3:]
    if platform == "any":
        return "py3" in pythons.split(".") or f"cp{python}" in pythons.split(".")
    if arch not in platform or "linux" not in platform or "musllinux" in platform:
        return False
    if abi == "abi3":
        return int(pythons.split(".")[0].removeprefix("cp")) <= int(python)
    return f"cp{python}" in pythons.split(".") and abi in (f"cp{python}", "none")


def linux_package(package: dict) -> bool:
    wheels = [wheel["url"] for wheel in package.get("wheels", [])]
    return "sdist" in package or any(
        "linux" in url or url.endswith("-any.whl") for url in wheels
    )


def test_image_python_matches_ci():
    workflow = (ROOT / ".github/workflows/ci.yml").read_text()
    version = image_python()
    assert f'python-version: "{version[0]}.{version[1:]}"' in workflow


def test_every_locked_package_installs_from_a_wheel_in_the_image():
    python = image_python()
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    missing = [
        f"{package['name']} on {arch}"
        for package in lock["package"]
        if "registry" in package.get("source", {})
        and package["name"] not in PURE_SDISTS
        and linux_package(package)
        for arch in ARCHES
        if not any(
            fits(wheel["url"].rpartition("/")[2], python, arch)
            for wheel in package.get("wheels", [])
        )
    ]
    assert not missing, f"no prebuilt wheel for cp{python}: {missing}"
