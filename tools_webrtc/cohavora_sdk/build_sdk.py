"""Build the pinned WebRTC SDK from an existing native Windows or WSL checkout."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

INPUTS = Path(__file__).resolve().parent
HEADER_EXTENSIONS = {".h", ".hpp", ".inc", ".inl"}
SOURCE_EXCLUDES = {".git", ".cipd", "out", "node_modules", "resources"}
TOOLCHAIN_EXCLUDES = {"android_toolchain", "android_sdk", "jdk", "llvm-build"}
PREFIX_HEADERS = (
    "boringssl_prefix_symbols.h",
    "boringssl_prefix_symbols_asm.h",
    "boringssl_prefix_symbols_nasm.inc",
)
SDK_HEADERS = (
    "api/peer_connection_interface.h",
    "api/video/i420_buffer.h",
    "third_party/libyuv/include/libyuv.h",
    "third_party/boringssl/src/include/openssl/ssl.h",
)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def file_hash(path):
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def command(argv, cwd, environment):
    arguments = [str(value) for value in argv]
    print(subprocess.list2cmdline(arguments), flush=True)
    subprocess.run(arguments, cwd=cwd, env=environment, check=True)


def git_revision(path):
    return subprocess.check_output(["git", "-C", path, "rev-parse", "HEAD"], text=True).strip()


def gn_path(path):
    return str(path).replace("\\", "/").replace("$", "\\$").replace('"', '\\"')


def tracked_diff(repo):
    return subprocess.check_output(
        ["git", "-C", repo, "diff", "--no-ext-diff", "--no-renames", "--full-index",
         "--binary", "HEAD"], stderr=subprocess.DEVNULL
    )


def check_checkout(source, manifest, platform, environment, apply_patches):
    patches_to_apply = []
    patch_hashes = {}
    for relative, revision in {".": manifest["revision"], **manifest["dependencies"]}.items():
        repo = source / relative
        if not (repo / ".git").exists() or git_revision(repo) != revision:
            raise ValueError(f"Expected Git checkout {repo} at {revision}")
        actual = tracked_diff(repo)
        name = platform["patches"].get(relative)
        expected = (INPUTS / name).read_bytes().replace(b"\r\n", b"\n") if name else b""
        if name:
            patch_hashes[relative] = {"file": name, "sha256": hashlib.sha256(expected).hexdigest()}
        if actual == expected:
            continue
        if name and not actual and apply_patches:
            patch = INPUTS / name
            command(["git", "apply", "--check", patch], repo, environment)
            patches_to_apply.append((repo, patch, expected))
        else:
            raise ValueError(f"Tracked changes in {repo} differ from the pinned patch set")
    for repo, patch, expected in patches_to_apply:
        command(["git", "apply", patch], repo, environment)
        if tracked_diff(repo) != expected:
            raise ValueError(f"Patch verification failed in {repo}")
    return patch_hashes


def copy_headers(source, destination, excluded=()):
    for directory, names, files in os.walk(source):
        folder = Path(directory)
        names[:] = [name for name in names if name not in excluded and
                    (folder != source / "third_party" or name not in TOOLCHAIN_EXCLUDES)]
        for name in files:
            header = folder / name
            if header.suffix.lower() in HEADER_EXTENSIONS and header.is_file():
                target = destination / header.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(header, target)


def required_file(path):
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError(f"Missing or empty build input: {path}")
    return path


def build_configuration(args, source, manifest, platform, config, environment):
    spec = platform["configurations"][config]
    windows = args.platform == "win-x64"
    text = (INPUTS / spec["args"]).read_text(encoding="utf-8")
    if windows:
        text = text.replace("@SOURCE@", gn_path(source)).replace(
            "@ENCODER_INCLUDE@", gn_path(args.windows_encoder_include.resolve())
        ).replace("@BSSL_PREFIX@", manifest["boringssl_prefix"])
    text = text.replace("@IS_DEBUG@", str(config == "Debug").lower())
    output = source / "out" / spec["out"]
    prefix = source / spec["prefix"]
    prefix_files = [required_file(prefix / name) for name in PREFIX_HEADERS]
    archive = output / "obj" / platform["archive"]
    libraries = [archive]
    if windows:
        libraries.append(required_file(source / spec["onevpl"]))

    output.mkdir(parents=True, exist_ok=True)
    args_file = output / "args.gn"
    if not args_file.is_file() or args_file.read_text(encoding="utf-8") != text:
        args_file.write_text(text, encoding="utf-8", newline="\n")
        regenerate = True
    else:
        regenerate = not (output / "build.ninja").is_file()
    if regenerate:
        command([source / platform["gn"], "gen", output], source, environment)
    command([args.ninja, "-C", output, "-j", args.jobs, "webrtc"], source, environment)
    with required_file(archive).open("rb") as stream:
        if stream.read(8) != b"!<arch>\n":
            raise ValueError(f"Expected a self-contained static archive: {archive}")
    required_file(output / "gen/build/chromeos_buildflags.h")

    files = {
        **{f"lib/{config}/{path.name}": path for path in libraries},
        f"metadata/build/{config}/args.gn": args_file,
    }
    prefix_target = "include/boringssl-prefix" if windows else "prefix"
    files.update({f"{prefix_target}/{config}/{path.name}": path for path in prefix_files})
    notices = output / "LICENSE.md"
    if notices.is_file():
        files[f"licenses/{config}/LICENSE.md"] = notices
    result = {
        "library_sha256": file_hash(archive),
        "args_gn_sha256": file_hash(args_file),
        "prefix_headers": {path.name: file_hash(path) for path in prefix_files},
    }
    if windows:
        vpl_path = libraries[1]
        result["runtime_library"] = "MTd_StaticDebug" if config == "Debug" else "MT_StaticRelease"
        result["iterator_debug_level"] = 2 if config == "Debug" else 0
        result["external_static_libraries"] = {
            "vpl": {"relative_path": f"lib/{config}/{vpl_path.name}", "sha256": file_hash(vpl_path)}
        }
    generated = f"include/out-x64-{config.lower()}/gen" if windows else f"generated/{config}"
    return result, files, (generated, output / "gen")


def verify_sdk(sdk, receipt, generated):
    if read_json(sdk / "metadata/package.json") != receipt:
        raise ValueError(f"SDK receipt mismatch: {sdk}")
    for relative, expected in receipt["files"].items():
        if file_hash(required_file(sdk / relative)) != expected:
            raise ValueError(f"SDK checksum mismatch: {sdk / relative}")
    for header in SDK_HEADERS:
        required_file(sdk / "include" / header)
    for relative in generated:
        required_file(sdk / relative / "build/chromeos_buildflags.h")


def assemble_sdk(source, root, receipt, files, generated):
    fingerprint = hashlib.sha256(json.dumps(receipt, sort_keys=True).encode()).hexdigest()
    revision = receipt["source"]["webrtc"][:10]
    destination = root / receipt["platform"] / f"{revision}-{fingerprint[:16]}"
    receipt["package_id"] = f"webrtc-{destination.name}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        verify_sdk(destination, receipt, generated)
    else:
        with TemporaryDirectory(prefix=".sdk-", dir=destination.parent) as temporary:
            sdk = Path(temporary) / "sdk"
            copy_headers(source, sdk / "include", SOURCE_EXCLUDES)
            for relative, directory in generated.items():
                copy_headers(directory, sdk / relative)
            for relative, original in files.items():
                target = sdk / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original, target)
            write_json(sdk / "metadata/package.json", receipt)
            verify_sdk(sdk, receipt, generated)
            try:
                sdk.rename(destination)
            except OSError:
                if not destination.exists():
                    raise
                verify_sdk(destination, receipt, generated)
    print(f"WEBRTC_SDK={destination}", flush=True)


def build_workspace(args, source, manifest, platform, root, environment):
    patch_hashes = check_checkout(source, manifest, platform, environment, args.execute)
    if not args.execute:
        print(f"PIN_VERIFIED {args.platform} {manifest['revision']} {source}")
        return
    required_file(source / platform["gn"])
    if args.platform == "android-arm64":
        wrapper = required_file(source / "out/cohavora-clang/bin/clang")
        required_file(wrapper.with_name("clang++"))
        if "-DBORINGSSL_PREFIX=" + manifest["boringssl_prefix"] not in wrapper.read_text():
            raise ValueError(f"Android Clang wrapper uses a different BoringSSL prefix: {wrapper}")
    configurations, generated = {}, {}
    files = {"licenses/webrtc/LICENSE": required_file(source / "LICENSE")}
    if args.platform == "win-x64":
        files["licenses/onevpl/LICENSE"] = required_file(source / "out/qsv-onevpl-src/LICENSE")
    for config in dict.fromkeys(args.configurations):
        result, config_files, (relative, directory) = build_configuration(
            args, source, manifest, platform, config, environment
        )
        configurations[config] = result
        files.update(config_files)
        generated[relative] = directory
    check_checkout(source, manifest, platform, environment, False)
    receipt = {
        "schema_version": 1,
        "platform": args.platform,
        "source": {"repository": manifest["repository"], "webrtc": manifest["revision"],
                   "dependencies": manifest["dependencies"], "patches": patch_hashes},
        "boringssl_prefix": manifest["boringssl_prefix"],
        "compile_definitions": ["RTC_ENABLE_H265"] if args.platform == "win-x64" else [],
        "configurations": configurations,
        "files": {relative: file_hash(path) for relative, path in files.items()},
        "scope": "Build and SDK assembly only; runtime validation NOT_RUN",
    }
    assemble_sdk(source, root, receipt, files, generated)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", required=True, choices=("win-x64", "android-arm64"))
    parser.add_argument("--workspace", type=Path, required=True, help="Parent of the existing src checkout")
    parser.add_argument("--sdk-root", type=Path, help="Defaults to <workspace>/sdk")
    parser.add_argument("--windows-encoder-include", type=Path, help="Directory with AMF and ffnvcodec headers")
    parser.add_argument("--configurations", nargs="+", choices=("Debug", "Release"), default=["Debug", "Release"])
    parser.add_argument("--ninja", default="ninja")
    parser.add_argument("--jobs", type=int, default=len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity")
                        else (os.cpu_count() or 1))
    parser.add_argument("--execute", action="store_true", help="Apply missing pinned patches, build and package")
    args = parser.parse_args()
    workspace = args.workspace.resolve()
    source = (workspace / "src").resolve()
    root = (args.sdk_root or workspace / "sdk").resolve()
    if root == source or source in root.parents or root in source.parents:
        parser.error("SDK root and source checkout must be independent directories")
    if args.jobs < 1 or (os.name == "nt") != (args.platform == "win-x64"):
        parser.error("Use positive jobs and run win-x64 on Windows or android-arm64 inside WSL")
    if args.execute and args.platform == "win-x64" and not (
        args.windows_encoder_include and args.windows_encoder_include.is_dir()
    ):
        parser.error("--windows-encoder-include is required for Windows builds")
    manifest = read_json(INPUTS / "source.json")
    platform = manifest["platforms"][args.platform]
    environment = os.environ.copy()
    environment.update(DEPOT_TOOLS_WIN_TOOLCHAIN="0", CMAKE_BUILD_PARALLEL_LEVEL=str(args.jobs))
    if not args.execute:
        build_workspace(args, source, manifest, platform, root, environment)
        return
    git_dir = subprocess.check_output(
        ["git", "-C", source, "rev-parse", "--absolute-git-dir"], text=True
    ).strip()
    lock = Path(git_dir) / "cohavora-sdk-build.lock"
    with lock.open("x", encoding="utf-8") as stream:
        stream.write(f"{os.getpid()}\n")
    try:
        build_workspace(args, source, manifest, platform, root, environment)
    finally:
        lock.unlink()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        sys.exit(1)
