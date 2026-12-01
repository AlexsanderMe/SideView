from __future__ import annotations

import argparse
import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

from packaging.requirements import Requirement
from packaging.utils import parse_sdist_filename, parse_wheel_filename

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

with (Path(__file__).resolve().parents[1] / "pyproject.toml").open("rb") as config_file:
    CONFIG = tomllib.load(config_file)

PACKAGE = "sideview"
SDIST_FILES = {
    "LICENSE",
    "README.md",
    "pyproject.toml",
    *CONFIG["tool"]["scikit-build"]["sdist"]["include"],
}
PACKAGE_FILES = {
    name.removeprefix("src/") for name in SDIST_FILES if name.startswith(f"src/{PACKAGE}/")
}
NATIVE_FILES = {
    "windows": "sideview/sideview_native.dll",
    "macos": "sideview/libsideview_native.dylib",
}


def _validate_metadata(path: Path, version: str, data: bytes) -> None:
    metadata = BytesParser().parsebytes(data, headersonly=True)
    if metadata["Name"] != PACKAGE or metadata["Version"] != version:
        raise ValueError(
            f"{path.name}: metadata mismatch ({metadata['Name']!r}, {metadata['Version']!r})"
        )

    if "quick" not in metadata.get_all("Provides-Extra", []):
        raise ValueError(f"{path.name}: missing Quick extra in metadata")
    project = CONFIG["project"]
    expected = {
        *(Requirement(entry) for entry in project["dependencies"]),
        *(
            Requirement(f"{entry}; extra == 'quick'")
            for entry in project["optional-dependencies"]["quick"]
        ),
    }
    requirements = {Requirement(entry) for entry in metadata.get_all("Requires-Dist", [])}
    if missing := expected - requirements:
        raise ValueError(
            f"{path.name}: missing dependencies in metadata: {sorted(map(str, missing))}"
        )


def _is_native_binary(name: str) -> bool:
    filename = PurePosixPath(name).name.lower()
    return filename.endswith((".dll", ".dylib", ".pyd", ".so")) or ".so." in filename


def _without_archive_root(name: str) -> str:
    parts = PurePosixPath(name).parts
    return PurePosixPath(*parts[1:]).as_posix() if len(parts) > 1 else name


def validate_wheel(path: Path) -> None:
    name, version, _build, tags = parse_wheel_filename(path.name)
    if name != PACKAGE:
        raise ValueError(f"{path.name}: expected distribution name {PACKAGE!r}, got {name!r}")
    if not all(tag.interpreter == "py3" and tag.abi == "none" for tag in tags):
        raise ValueError(f"{path.name}: expected a py3-none platform wheel")

    platforms = {tag.platform for tag in tags}
    if all(platform == "win_amd64" for platform in platforms):
        native_file = NATIVE_FILES["windows"]
    elif all(platform.endswith("_universal2") for platform in platforms):
        native_file = NATIVE_FILES["macos"]
    else:
        raise ValueError(f"{path.name}: unsupported wheel platform tags: {sorted(platforms)}")

    with zipfile.ZipFile(path) as archive:
        entries = [entry.filename for entry in archive.infolist() if not entry.is_dir()]
        names = set(entries)
        if len(names) != len(entries):
            raise ValueError(f"{path.name}: contains duplicate wheel entries")
        missing = (PACKAGE_FILES | {native_file}) - names
        if missing:
            raise ValueError(f"{path.name}: missing wheel files: {sorted(missing)}")
        unexpected = {name for name in names if _is_native_binary(name)} - {native_file}
        if unexpected:
            raise ValueError(f"{path.name}: unexpected native binaries: {sorted(unexpected)}")
        if any("native_webview_widget" in name for name in names):
            raise ValueError(f"{path.name}: contains a legacy package or binary name")

        metadata_paths = [name for name in names if name.endswith(".dist-info/METADATA")]
        if len(metadata_paths) != 1:
            raise ValueError(f"{path.name}: expected exactly one METADATA file")
        _validate_metadata(path, str(version), archive.read(metadata_paths[0]))


def validate_sdist(path: Path) -> None:
    name, version = parse_sdist_filename(path.name)
    if name != PACKAGE:
        raise ValueError(f"{path.name}: expected distribution name {PACKAGE!r}, got {name!r}")

    with tarfile.open(path, mode="r:gz") as archive:
        members = {member.name for member in archive.getmembers() if not member.isdir()}
        names = {_without_archive_root(member) for member in members}
        missing = SDIST_FILES - names
        if missing:
            raise ValueError(f"{path.name}: missing sdist files: {sorted(missing)}")
        if any("native_webview_widget" in name for name in names):
            raise ValueError(f"{path.name}: contains a legacy package path")
        if any("__pycache__" in PurePosixPath(name).parts for name in names):
            raise ValueError(f"{path.name}: source distribution contains Python cache files")
        if any(name.endswith((".pyc", ".pyo")) for name in names):
            raise ValueError(f"{path.name}: source distribution contains compiled Python files")
        if binaries := sorted(name for name in names if _is_native_binary(name)):
            raise ValueError(
                f"{path.name}: source distribution contains native binaries: {binaries}"
            )

        metadata_paths = [name for name in members if name.endswith("/PKG-INFO")]
        if len(metadata_paths) != 1:
            raise ValueError(f"{path.name}: expected exactly one PKG-INFO file")
        extracted = archive.extractfile(metadata_paths[0])
        if extracted is None:
            raise ValueError(f"{path.name}: could not read PKG-INFO")
        _validate_metadata(path, str(version), extracted.read())


def discover_distributions(path: Path) -> list[Path]:
    if path.is_file():
        return [path]
    if not path.is_dir():
        raise ValueError(f"Distribution path does not exist: {path}")
    return sorted((*path.glob("*.whl"), *path.glob("*.tar.gz")))


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate SideView release distributions.")
    parser.add_argument("path", type=Path, help="Distribution file or directory.")
    args = parser.parse_args()

    distributions = discover_distributions(args.path)
    if not distributions:
        raise ValueError(f"No wheel or sdist found under {args.path}")

    for distribution in distributions:
        if distribution.suffix == ".whl":
            validate_wheel(distribution)
        elif distribution.name.endswith(".tar.gz"):
            validate_sdist(distribution)
        else:
            raise ValueError(f"Unsupported distribution: {distribution}")
        print(f"Validated {distribution}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
