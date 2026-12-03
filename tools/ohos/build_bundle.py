#!/usr/bin/env python3
# Copyright (c) 2026 Huawei Device Co., Ltd.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Build the OpenHarmony idlize npm bundle without modifying the source tree."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile


NPM_REGISTRY = "https://repo.huaweicloud.com/repository/npm/"
# Full-tree lockfile for the bundle install. It pins every registry package
# (direct and transitive) to the versions of the last known-good build so a
# new community release can never be picked up silently. Generate it by
# running this script once without the reference lockfile, then copy
# <work-dir>/package-lock.json to <source-root>/bundle-lock.json and commit.
# Any intentional dependency change must regenerate it the same way.
BUNDLE_LOCK_NAME = "bundle-lock.json"
# Rollup toolchain versions resolved by the last known-good bundle build.
# Pinned exactly to prevent floating resolution from silently upgrading to a
# new release that breaks the bundle compile. Keep in sync with the
# "overrides" block in the root package.json.
PINNED_BUILD_DEPENDENCIES = {
    "rollup": "4.68.9",
    "@rollup/plugin-commonjs": "26.0.3",
    "@rollup/plugin-node-resolve": "15.3.1",
    "@rollup/plugin-terser": "0.4.4",
    "@rollup/plugin-typescript": "11.1.6",
    "@rollup/plugin-replace": "5.0.7",
}
IDLIZER_PACKAGES = {
    "@idlizer/arkgen",
    "@idlizer/core",
    "@idlizer/etsgen",
    "@idlizer/interfaces",
    "@idlizer/libohos",
    "@idlizer/runner",
}
KOALA_PACKAGES = {
    "@koalaui/common",
    "@koalaui/compat",
    "@koalaui/interop",
    "@koalaui/libarkts",
}
DEPENDENCY_FIELDS = (
    "dependencies",
    "devDependencies",
    "optionalDependencies",
    "peerDependencies",
)
BUNDLE_WORKSPACES = (
    "core",
    "interfaces",
    "libohos",
    "etsgen",
    "arkgen",
    "runner",
)
EXCLUDED_DIRECTORIES = {
    ".agents",
    ".codex",
    ".git",
    ".idea",
    ".rollup.cache",
    ".vscode",
    "absolute-sdk-patched-arkts",
    "build",
    "bundled",
    "external",
    "interface_sdk-js",
    "lib",
    "node_modules",
    "out",
    "sdk-patched",
    "sdk-patched-arkts",
}


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", required=True)
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--bundle-out", required=True)
    parser.add_argument("--libarkts", required=True)
    parser.add_argument("--panda-sdk", required=True)
    parser.add_argument("--node-bin", required=True)
    parser.add_argument("--stamp", required=True)
    parser.add_argument("--depfile", required=True)
    parser.add_argument("--bundle-version", required=True)
    parser.add_argument("--koalaui-version", required=True)
    return parser.parse_args()


def ignored_files(directory, names):
    ignored = set()
    for name in names:
        path = Path(directory, name)
        if name in EXCLUDED_DIRECTORIES and path.is_dir():
            ignored.add(name)
        elif name == "package-lock.json" or name.endswith(".tgz"):
            ignored.add(name)
    return ignored


def source_files(source_root):
    files = []
    for current_root, directories, filenames in os.walk(source_root):
        directories[:] = sorted(
            name for name in directories if name not in EXCLUDED_DIRECTORIES
        )
        for filename in sorted(filenames):
            if filename == "package-lock.json" or filename.endswith(".tgz"):
                continue
            files.append(Path(current_root, filename).resolve())
    return files


def safe_extract(archive_path, destination):
    destination = destination.resolve()
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in archive.getmembers():
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise RuntimeError(f"Unsafe archive member: {member.name}")
            if member.issym() or member.islnk():
                raise RuntimeError(f"Archive links are not allowed: {member.name}")
            extracted_path = (destination / member_path).resolve()
            if destination != extracted_path and destination not in extracted_path.parents:
                raise RuntimeError(f"Archive member escapes destination: {member.name}")
        archive.extractall(destination)


def archive_package_json(archive_path):
    with tarfile.open(archive_path, "r:gz") as archive:
        package_file = archive.extractfile("package/package.json")
        if package_file is None:
            raise RuntimeError(f"package/package.json is missing from {archive_path}")
        return json.load(package_file)


def prepare_install_manifests(work_dir, local_archive):
    manifest_paths = [work_dir / "package.json"] + [
        work_dir / workspace / "package.json" for workspace in BUNDLE_WORKSPACES
    ]
    snapshots = {
        manifest: manifest.read_text(encoding="utf-8") for manifest in manifest_paths
    }

    root_package = json.loads(snapshots[work_dir / "package.json"])
    root_package["workspaces"] = list(BUNDLE_WORKSPACES)
    (work_dir / "package.json").write_text(
        json.dumps(root_package, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # Koala-only development helpers are not needed to compile the six idlizer
    # packages and older pinned versions are not available from the OHOS npm
    # mirror. Keep them in the package metadata, but omit them during install.
    for workspace in BUNDLE_WORKSPACES:
        manifest = work_dir / workspace / "package.json"
        package = json.loads(manifest.read_text(encoding="utf-8"))
        dev_dependencies = package.get("devDependencies", {})
        package["devDependencies"] = {
            name: version
            for name, version in dev_dependencies.items()
            if not name.startswith("@koalaui/")
        }
        if workspace == "etsgen":
            package["dependencies"]["@koalaui/libarkts"] = (
                f"file:../{local_archive.relative_to(work_dir).as_posix()}"
            )
        manifest.write_text(
            json.dumps(package, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    return snapshots


def restore_manifests(snapshots):
    for manifest, contents in snapshots.items():
        manifest.write_text(contents, encoding="utf-8")


def run(command, cwd, env):
    print("Running:", " ".join(str(item) for item in command), flush=True)
    subprocess.run(command, cwd=cwd, env=env, check=True)


def find_installed_libarkts(work_dir):
    candidates = (
        work_dir / "node_modules" / "@koalaui" / "libarkts" / "package.json",
        work_dir / "etsgen" / "node_modules" / "@koalaui" / "libarkts" / "package.json",
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise RuntimeError("The local @koalaui/libarkts package was not installed")


def contains_external_file_reference(value):
    if isinstance(value, str):
        normalized = value.replace("\\", "/")
        return normalized.startswith("file:") and "/external/" in f"/{normalized}"
    if isinstance(value, dict):
        return any(contains_external_file_reference(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_external_file_reference(item) for item in value)
    return False


def validate_dependency_version(
    archive_name, name, version, bundle_version, koalaui_version
):
    if name in IDLIZER_PACKAGES and version != bundle_version:
        raise RuntimeError(
            f"{archive_name}: {name} is {version}, expected {bundle_version}"
        )
    if name in KOALA_PACKAGES and version != koalaui_version:
        raise RuntimeError(
            f"{archive_name}: {name} is {version}, expected {koalaui_version}"
        )


def validate_package(archive, bundle_version, koalaui_version):
    package = archive_package_json(archive)
    if package.get("version") != bundle_version:
        raise RuntimeError(
            f"{archive.name} has version {package.get('version')}, expected {bundle_version}"
        )
    if contains_external_file_reference(package):
        raise RuntimeError(f"{archive.name} contains an external file dependency")
    for field in DEPENDENCY_FIELDS:
        for name, version in package.get(field, {}).items():
            validate_dependency_version(
                archive.name, name, version, bundle_version, koalaui_version
            )
    return package.get("name")


def validate_bundle(bundle_out, bundle_version, koalaui_version):
    entries = sorted(bundle_out.iterdir(), key=lambda path: path.name)
    archives = [path for path in entries if path.suffix == ".tgz"]
    if len(entries) != 6 or len(archives) != 6:
        raise RuntimeError(
            f"Unexpected bundle contents: {', '.join(path.name for path in entries)}"
        )

    package_names = {
        validate_package(archive, bundle_version, koalaui_version)
        for archive in archives
    }
    if package_names != IDLIZER_PACKAGES:
        raise RuntimeError(f"Unexpected package set: {sorted(package_names)}")


def ninja_escape(path):
    return str(path).replace("$", "$$").replace(" ", "$ ").replace(":", "$:")


def write_depfile(depfile, stamp, inputs):
    # GN and ninja interpret depfile entries relative to the root_build_dir,
    # which is the current directory of GN action scripts. Absolute
    # paths would tie the depfile to one machine and break relocatable or
    # shared build output directories, so rebase every path accordingly.
    depfile.parent.mkdir(parents=True, exist_ok=True)
    dependencies = " ".join(
        ninja_escape(os.path.relpath(path)) for path in sorted(set(inputs))
    )
    depfile.write_text(
        f"{ninja_escape(os.path.relpath(stamp))}: {dependencies}\n", encoding="utf-8"
    )


def validate_mutable_paths(source_root, paths):
    for path in paths:
        if path == Path(path.anchor) or path == source_root or source_root in path.parents:
            raise RuntimeError(f"Refusing to modify unsafe path: {path}")
    for index, path in enumerate(paths):
        for other in paths[index + 1:]:
            if path == other or path in other.parents or other in path.parents:
                raise RuntimeError(f"Mutable paths overlap: {path} and {other}")


def validate_required_inputs(source_root, libarkts, panda_sdk, node_bin):
    for required in (source_root / "package.json", libarkts, panda_sdk, node_bin / "npm"):
        if not required.exists():
            raise FileNotFoundError(required)


def prepare_workspace(source_root, work_dir, bundle_out, stamp, libarkts):
    tracked_sources = source_files(source_root)
    shutil.rmtree(work_dir, ignore_errors=True)
    shutil.rmtree(bundle_out, ignore_errors=True)
    stamp.unlink(missing_ok=True)
    work_dir.parent.mkdir(parents=True, exist_ok=True)
    bundle_out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source_root, work_dir, ignore=ignored_files)

    dependency_dir = work_dir / ".ohos-deps"
    dependency_dir.mkdir()
    local_libarkts = dependency_dir / "libarkts.tgz"
    shutil.copy2(libarkts, local_libarkts)
    manifest_snapshots = prepare_install_manifests(work_dir, local_libarkts)
    return tracked_sources, dependency_dir, local_libarkts, manifest_snapshots


def prepare_panda_sdk(dependency_dir, panda_sdk):
    panda_dir = dependency_dir / "panda-sdk"
    panda_dir.mkdir()
    safe_extract(panda_sdk, panda_dir)
    panda_sdk_path = panda_dir / "sdk"
    if not (panda_sdk_path / "package.json").is_file():
        raise RuntimeError(f"Invalid Panda SDK archive: {panda_sdk}")
    return panda_sdk_path


def build_environment(node_bin, panda_sdk_path, bundle_out):
    env = os.environ.copy()
    env["PATH"] = str(node_bin) + os.pathsep + env.get("PATH", "")
    env["PANDA_SDK_PATH"] = str(panda_sdk_path)
    env["IDLIZE_BUNDLE_OUT"] = str(bundle_out)
    env["npm_config_registry"] = NPM_REGISTRY
    return env


def install_dependencies(work_dir, node_bin, env, locked):
    npm = node_bin / "npm"
    # With a reference lockfile present, `npm ci` installs exactly the locked
    # tree and fails hard if the lockfile and manifests disagree. Without one
    # (first generation), `npm install` produces the lockfile to commit.
    command = "ci" if locked else "install"
    run(
        [
            npm,
            command,
            "--registry",
            NPM_REGISTRY,
            "--no-audit",
            "--no-fund",
        ],
        work_dir,
        env,
    )
    return npm


def validate_pinned_dependencies(work_dir):
    for name, expected in PINNED_BUILD_DEPENDENCIES.items():
        installed_file = work_dir / "node_modules" / name / "package.json"
        if not installed_file.is_file():
            raise RuntimeError(
                f"Pinned dependency {name} was not installed; expected version "
                f"{expected}. Check the workspace manifests and the overrides "
                f"block in the root package.json."
            )
        installed = json.loads(installed_file.read_text(encoding="utf-8")).get("version")
        if installed != expected:
            raise RuntimeError(
                f"Pinned dependency {name} resolved to {installed}, expected "
                f"{expected}. Floating resolution picked up an untested release; "
                f"update PINNED_BUILD_DEPENDENCIES in build_bundle.py, the "
                f'"overrides" block in the root package.json and any package.json '
                f"range after verifying the new version against the mirror."
            )


def sha512_b64(path):
    digest = hashlib.sha512()
    with open(path, "rb") as archive:
        for chunk in iter(lambda: archive.read(1 << 20), b""):
            digest.update(chunk)
    return "sha512-" + base64.b64encode(digest.digest()).decode("ascii")


def materialize_bundle_lock(source_root, work_dir, local_libarkts):
    reference = source_root / BUNDLE_LOCK_NAME
    if not reference.is_file():
        # First generation: npm install below creates the lockfile inside the
        # work dir; copy it to the source root and commit it as the reference.
        return
    lock_file = work_dir / "package-lock.json"
    shutil.copy2(reference, lock_file)
    lock = json.loads(lock_file.read_text(encoding="utf-8"))
    # The @koalaui/libarkts archive is supplied by ace_ets2bundle and its
    # content may change between SDK builds, so refresh its version and
    # integrity in the lockfile to match the archive actually used.
    libarkts_entry = lock.get("packages", {}).get("node_modules/@koalaui/libarkts")
    if libarkts_entry is not None:
        libarkts_entry["version"] = archive_package_json(local_libarkts).get("version")
        libarkts_entry["integrity"] = sha512_b64(local_libarkts)
    lock_file.write_text(
        json.dumps(lock, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def validate_locked_dependencies(work_dir, source_root):
    reference = source_root / BUNDLE_LOCK_NAME
    if not reference.is_file():
        raise RuntimeError(
            f"{BUNDLE_LOCK_NAME} is missing from the source root. Regenerate it "
            f"by running this script once and copying the generated "
            f"<work-dir>/package-lock.json to the source root."
        )
    lock = json.loads(reference.read_text(encoding="utf-8"))
    for name, entry in lock.get("packages", {}).items():
        if not name.startswith("node_modules/") or not entry.get("version"):
            continue
        if entry.get("link") or entry.get("resolved", "").startswith("file:"):
            continue
        package = name[len("node_modules/"):]
        installed_file = work_dir / "node_modules" / package / "package.json"
        if not installed_file.is_file():
            if entry.get("optional") or "os" in entry or "cpu" in entry:
                continue
            raise RuntimeError(
                f"Locked dependency {package} ({entry.get('version')}) was not "
                f"installed; check the npm install log."
            )
        installed = json.loads(installed_file.read_text(encoding="utf-8")).get("version")
        if installed != entry.get("version"):
            raise RuntimeError(
                f"Locked dependency {package} resolved to {installed}, expected "
                f"{entry.get('version')} per {BUNDLE_LOCK_NAME}. A community "
                f"release was picked up; regenerate {BUNDLE_LOCK_NAME} after "
                f"verifying the new version against the mirror."
            )


def validate_libarkts_installation(work_dir, local_libarkts):
    archive_libarkts_version = archive_package_json(local_libarkts).get("version")
    installed_libarkts = json.loads(
        find_installed_libarkts(work_dir).read_text(encoding="utf-8")
    )
    if installed_libarkts.get("version") != archive_libarkts_version:
        raise RuntimeError(
            "npm did not install the libarkts archive supplied by ace_ets2bundle"
        )


def resolve_paths(args):
    return tuple(
        Path(value).resolve()
        for value in (
            args.source_root,
            args.work_dir,
            args.bundle_out,
            args.libarkts,
            args.panda_sdk,
            args.node_bin,
            args.stamp,
            args.depfile,
        )
    )


def main():
    args = parse_args()
    (
        source_root,
        work_dir,
        bundle_out,
        libarkts,
        panda_sdk,
        node_bin,
        stamp,
        depfile,
    ) = resolve_paths(args)
    validate_mutable_paths(source_root, (work_dir, bundle_out, stamp, depfile))
    validate_required_inputs(source_root, libarkts, panda_sdk, node_bin)

    tracked_sources, dependency_dir, local_libarkts, manifest_snapshots = (
        prepare_workspace(source_root, work_dir, bundle_out, stamp, libarkts)
    )
    materialize_bundle_lock(source_root, work_dir, local_libarkts)
    panda_sdk_path = prepare_panda_sdk(dependency_dir, panda_sdk)
    env = build_environment(node_bin, panda_sdk_path, bundle_out)
    npm = install_dependencies(
        work_dir, node_bin, env, (source_root / BUNDLE_LOCK_NAME).is_file()
    )
    restore_manifests(manifest_snapshots)
    validate_pinned_dependencies(work_dir)
    validate_locked_dependencies(work_dir, source_root)
    validate_libarkts_installation(work_dir, local_libarkts)
    run([npm, "run", "bundle"], work_dir, env)
    validate_bundle(bundle_out, args.bundle_version, args.koalaui_version)

    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text("idlize bundle complete\n", encoding="utf-8")
    write_depfile(depfile, stamp, [*tracked_sources, libarkts, panda_sdk])


if __name__ == "__main__":
    main()
