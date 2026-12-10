"""Build and assemble dual-arch (ohos-x86_64 and ohos-arm64) Debug & Release WebRTC SDKs."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

BORINGSSL_PREFIX = "cohavora_bssl"
SDK_VERSION_DIR = "7f7e8b66d8-ohos"
UPSTREAM_REPO = "https://github.com/a980374208/webrtc_hardEncoder"
UPSTREAM_BRANCH = "m_144_hard_encoder"
DEFAULT_WSL_DISTRO = "Cohavora-Android"
DEFAULT_WSL_WORK_ROOT = "/work/cohavora"
DEFAULT_OHOS_NDK = Path(os.environ.get(
    "OHOS_SDK_NATIVE",
    r"C:\Program Files\Huawei\DevEco Studio\sdk\default\openharmony\native"))
DEFAULT_SDK_BASE = Path(os.environ.get("COHAVORA_WEBRTC_SDK_BASE", "sdk"))
HEADER_EXTENSIONS = (".h", ".hpp", ".inc", ".inl")
GEN_HEADER_EXTENSIONS = (".h", ".hpp", ".inc")

ARCH_SPECS = {
    "x86_64": {
        "platform": "ohos-x86_64",
        "gn_cpu": "x64",
        "abi_arch": "x86_64",
        "triple": "x86_64-linux-ohos",
        "package_id": "webrtc-7f7e8b66d8-ohos-x86_64",
    },
    "arm64": {
        "platform": "ohos-arm64",
        "gn_cpu": "arm64",
        "abi_arch": "arm64",
        "triple": "aarch64-linux-ohos",
        "package_id": "webrtc-7f7e8b66d8-ohos-arm64",
    },
}

CLANG_WRAPPER_TEMPLATE = """#!/usr/bin/env bash
set -euo pipefail
real="{src_root}/third_party/llvm-build/Release+Asserts/bin"
tool="${{0##*/}}"
if [[ "$tool" != "clang" && "$tool" != "clang++" ]]; then
  exec "$real/$tool" "$@"
fi

ohos_sysroot="{ndk_root}/sysroot"
ohos_libcxx="{ndk_root}/libcxx/include/c++/v1"
prefix_inc="${{COHAVORA_BSSL_PREFIX_DIR:-{src_root}/out/cohavora-prefix-ohos}}"

is_ohos=0
ohos_arch=""
has_cxx_input=0
has_asm_input=0

for arg in "$@"; do
  case "$arg" in
    *ohos-ndk/sysroot*) is_ohos=1 ;;
    --target=x86_64-linux-ohos|x86_64-linux-ohos) is_ohos=1; ohos_arch="x86_64" ;;
    --target=aarch64-linux-ohos|aarch64-linux-ohos) is_ohos=1; ohos_arch="aarch64" ;;
    --target=aarch64-linux-gnu|--target=aarch64-unknown-linux-gnu) ohos_arch="aarch64" ;;
    --target=x86_64-unknown-linux-gnu) ohos_arch="x86_64" ;;
    -xc++|-std=c++*|-std=gnu++*|*.cc|*.cpp|*.cxx) has_cxx_input=1 ;;
    -xassembler|-xassembler-with-cpp|*.S|*.s) has_asm_input=1 ;;
  esac
done

if [[ "$0" == *"/x86_64/"* ]]; then
  is_ohos=1
  ohos_arch="x86_64"
fi

if [[ $is_ohos -eq 0 ]]; then
  exec "$real/$tool" "$@"
fi

if [[ -z "$ohos_arch" ]]; then
  ohos_arch="x86_64"
fi
triple="${{ohos_arch}}-linux-ohos"

filtered=()
skip_next=0
for arg in "$@"; do
  if [[ $skip_next -eq 1 ]]; then
    skip_next=0
    continue
  fi
  case "$arg" in
    --target=x86_64-unknown-linux-gnu|--target=aarch64-linux-gnu|--target=aarch64-unknown-linux-gnu)
      ;;
    --sysroot=*)
      ;;
    -sysroot)
      skip_next=1
      ;;
    -Wa,--crel,--allow-experimental-crel|-Wa,--crel|-faddrsig)
      ;;
    *)
      filtered+=("$arg")
      ;;
  esac
done

pre_flags=(
  "--target=${{triple}}"
  "--sysroot=${{ohos_sysroot}}"
  -D__OHOS__
  -D__MUSL__
  -DWEBRTC_OHOS
  -fno-addrsig
  -Qunused-arguments
)

if [[ "${{COHAVORA_NO_BSSL_PREFIX:-0}}" != "1" ]]; then
  pre_flags+=(
    -DBORINGSSL_PREFIX=cohavora_bssl
    "-I${{prefix_inc}}"
  )
fi

if [[ ("$tool" == "clang++" || $has_cxx_input -eq 1) && $has_asm_input -eq 0 ]]; then
  pre_flags+=(
    -nostdinc++
    -isystem
    "${{ohos_libcxx}}"
  )
fi

exec "$real/$tool" "${{pre_flags[@]}}" "${{filtered[@]}}"
"""


def file_sha256(path: Path) -> str:
    """Return lowercase hex SHA-256 of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: Path, data) -> None:
    """Write formatted JSON with trailing newline."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def wsl_run(distro: str, script: str, capture: bool = False) -> str:
    """Execute a bash script in the target WSL2 distro without PATH CRLF issues."""
    preamble = (
        'set -euo pipefail\n'
        'export PATH="/work/cohavora/src/third_party/depot_tools:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"\n'
    )
    res = subprocess.run(
        ["wsl.exe", "-d", distro, "--", "bash", "-s"],
        input=(preamble + script).encode("utf-8"),
        stdout=subprocess.PIPE if capture else None,
        check=True,
    )
    return res.stdout.decode("utf-8") if capture else ""


def to_wsl_path(path: Path) -> str:
    """Convert an absolute Windows path to a WSL /mnt/<drive>/... path."""
    resolved = path.resolve().as_posix()
    if len(resolved) >= 2 and resolved[1] == ":":
        return f"/mnt/{resolved[0].lower()}{resolved[2:]}"
    return resolved


def stage_ohos_ndk(distro: str, ndk_root: Path, wsl_ndk_dir: str) -> None:
    """Stream OHOS sysroot, libcxx headers, and runtime libraries into WSL2 ext4."""
    mapping = [
        (ndk_root / "sysroot", "sysroot"),
        (ndk_root / "llvm/include/libcxx-ohos/include/c++/v1", "libcxx/include/c++/v1"),
        (ndk_root / "llvm/lib/x86_64-linux-ohos", "lib/x86_64-linux-ohos"),
        (ndk_root / "llvm/lib/aarch64-linux-ohos", "lib/aarch64-linux-ohos"),
        (ndk_root / "llvm/lib/clang/15.0.4/lib/x86_64-linux-ohos", "clang-rt/x86_64-linux-ohos"),
        (ndk_root / "llvm/lib/clang/15.0.4/lib/aarch64-linux-ohos", "clang-rt/aarch64-linux-ohos"),
    ]
    for src, _ in mapping:
        if not src.is_dir():
            raise FileNotFoundError(f"Missing OHOS NDK directory: {src}")

    proc = subprocess.Popen(
        [
            "wsl.exe", "-d", distro, "--", "bash", "-lc",
            f"rm -rf '{wsl_ndk_dir}' && mkdir -p '{wsl_ndk_dir}' && tar -xf - -C '{wsl_ndk_dir}' && chmod -R u+rwX,go+rX '{wsl_ndk_dir}'",
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    count = 0
    with tarfile.open(fileobj=proc.stdin, mode="w|") as tf:
        for src, dst in mapping:
            for root, _, files in os.walk(src, followlinks=False):
                root_path = Path(root)
                rel = root_path.relative_to(src).as_posix()
                for name in files:
                    arc = f"{dst}/{name}" if rel == "." else f"{dst}/{rel}/{name}"
                    tf.add(root_path / name, arcname=arc, recursive=False)
                    count += 1
    proc.stdin.close()
    if proc.wait() != 0:
        raise RuntimeError("Failed to stage OHOS NDK into WSL2")
    print(f"[NDK] Staged {count} files into {wsl_ndk_dir}", flush=True)


def install_clang_wrapper(distro: str, src_root: str, ndk_root: str) -> None:
    """Create /work/cohavora/src/out/cohavora-clang-ohos wrapper and symlinks."""
    wrapper = CLANG_WRAPPER_TEMPLATE.format(src_root=src_root, ndk_root=ndk_root)
    script = f"""
REAL="{src_root}/third_party/llvm-build/Release+Asserts"
OUT="{src_root}/out/cohavora-clang-ohos"
rm -rf "$OUT"
mkdir -p "$OUT/bin" "$OUT/x86_64"
ln -s "$REAL/lib" "$OUT/lib"
ln -s "$REAL/cr_build_revision" "$OUT/cr_build_revision"
ln -s "$REAL/llvmobjdump_build_revision" "$OUT/llvmobjdump_build_revision"
for f in "$REAL/bin/"*; do
  b=$(basename "$f")
  if [[ "$b" == "clang" || "$b" == "clang++" ]]; then
    continue
  fi
  ln -s "$f" "$OUT/bin/$b"
done
cat > "$OUT/bin/clang" << 'WRAPPER_EOF'
{wrapper.strip()}
WRAPPER_EOF
chmod +x "$OUT/bin/clang"
ln -s clang "$OUT/bin/clang++"
ln -s "$OUT/bin" "$OUT/x86_64/bin"
ln -s "$OUT/lib" "$OUT/x86_64/lib"
ln -s "$OUT/cr_build_revision" "$OUT/x86_64/cr_build_revision"
ln -s "$OUT/llvmobjdump_build_revision" "$OUT/x86_64/llvmobjdump_build_revision"
"""
    wsl_run(distro, script)
    print(f"[WRAPPER] Installed Clang wrapper at {src_root}/out/cohavora-clang-ohos", flush=True)


def apply_musl_patches(distro: str, src_root: str, patches_dir: Path) -> None:
    """Idempotently apply OHOS musl patches from build/prepare/webrtc-patches/."""
    p_rtc = to_wsl_path(patches_dir / "0002-ohos-musl-platform-thread-types.patch")
    p_dav1d = to_wsl_path(patches_dir / "0003-ohos-musl-dav1d-cpu.patch")
    script = f"""
cd "{src_root}"
if git apply --check "{p_rtc}" 2>/dev/null; then
  git apply "{p_rtc}"
fi
if git -C third_party/dav1d/libdav1d apply --check "{p_dav1d}" 2>/dev/null; then
  git -C third_party/dav1d/libdav1d apply "{p_dav1d}"
fi
"""
    wsl_run(distro, script)
    print("[PATCH] Applied/verified OHOS musl patches", flush=True)


def format_gn_args(arch: str, config: str, ndk_root: str) -> str:
    """Return GN args.gn content for the requested architecture and configuration."""
    spec = ARCH_SPECS[arch]
    is_debug = "true" if config == "Debug" else "false"
    lines = [
        'target_os = "linux"',
        f'target_cpu = "{spec["gn_cpu"]}"',
        f"is_debug = {is_debug}",
        "is_clang = true",
        "is_component_build = false",
        "use_custom_libcxx = false",
        "use_custom_libcxx_for_host = false",
        "use_custom_libunwind = false",
        "use_clang_modules = false",
        "use_llvm_libatomic = false",
        "use_safe_libstdcxx = false",
        "use_rtti = true",
        "symbol_level = 0",
        "rtc_include_tests = false",
        "rtc_build_examples = false",
        "rtc_build_tools = false",
        "rtc_enable_protobuf = false",
        "rtc_use_h264 = true",
        "rtc_use_h265 = true",
        "rtc_libvpx_build_vp9 = true",
        "enable_libaom = true",
        "rtc_include_pulse_audio = false",
        "rtc_use_pipewire = false",
        "rtc_use_x11 = false",
        "rtc_use_x11_extensions = false",
        "use_ozone = false",
        "use_glib = false",
        "use_dbus = false",
        "use_udev = false",
        "rtc_include_internal_audio_device = false",
        "treat_warnings_as_errors = false",
        "use_remoteexec = false",
        "use_siso = false",
    ]
    if arch == "x86_64":
        lines.extend([
            "use_sysroot = false",
            'host_toolchain = "//build/toolchain/linux:x64"',
            'clang_base_path = "//out/cohavora-clang-ohos/x86_64"',
        ])
    else:
        lines.extend([
            'arm_control_flow_integrity = "none"',
            "libyuv_use_sme = false",
            'clang_base_path = "//out/cohavora-clang-ohos"',
            f'target_sysroot = "{ndk_root}/sysroot"',
        ])
    return "\n".join(lines) + "\n"


def generate_prefix_headers(distro: str, src_root: str, ndk_root: str) -> None:
    """Build unprefixed BoringSSL for x86_64+arm64 and generate union cohavora_bssl prefix headers."""
    args_x64 = format_gn_args("x86_64", "Release", ndk_root)
    args_arm64 = format_gn_args("arm64", "Release", ndk_root)
    with tempfile.TemporaryDirectory(prefix="cohavora-ohos-prefix-") as tmp:
        tmp_path = Path(tmp)
        wsl_tmp = to_wsl_path(tmp_path)
        script = f"""
cd "{src_root}"
export COHAVORA_NO_BSSL_PREFIX=1
for pair in x86_64 arm64; do
  d="out/tmp-bssl-$pair"
  rm -rf "$d"
  mkdir -p "$d"
done
cat > out/tmp-bssl-x86_64/args.gn << 'EOF'
{args_x64.strip()}
EOF
cat > out/tmp-bssl-arm64/args.gn << 'EOF'
{args_arm64.strip()}
EOF
mkdir -p "{wsl_tmp}/util"
cp third_party/boringssl/src/util/read_symbols.go third_party/boringssl/src/util/make_prefix_headers.go "{wsl_tmp}/util/"
cp -r third_party/boringssl/src/util/ar "{wsl_tmp}/util/"
for arch in x86_64 arm64; do
  d="out/tmp-bssl-$arch"
  buildtools/linux64/gn gen "$d"
  third_party/ninja/ninja -j 28 -C "$d" third_party/boringssl:boringssl
  third_party/llvm-build/Release+Asserts/bin/llvm-ar rcsD "{wsl_tmp}/bssl_$arch.a" "$d/obj/third_party/boringssl/boringssl/"*.o "$d/obj/third_party/boringssl/boringssl_asm/"*.o
  rm -rf "$d"
done
"""
        wsl_run(distro, script)
        (tmp_path / "go.mod").write_text("module boringssl.googlesource.com/boringssl.git\n\ngo 1.21\n", encoding="utf-8")
        syms = set()
        for arch in ("x86_64", "arm64"):
            sym_file = tmp_path / f"syms_{arch}.txt"
            subprocess.run(
                ["go", "run", str(tmp_path / "util/read_symbols.go"), "-obj-file-format", "elf", "-out", str(sym_file), str(tmp_path / f"bssl_{arch}.a")],
                cwd=tmp_path,
                check=True,
            )
            syms |= {line.strip() for line in sym_file.read_text(encoding="utf-8").splitlines() if line.strip()}
        union_file = tmp_path / "syms_union.txt"
        union_file.write_text("\n".join(sorted(syms)) + "\n", encoding="utf-8")
        hdr_dir = tmp_path / "headers"
        hdr_dir.mkdir()
        subprocess.run(
            ["go", "run", str(tmp_path / "util/make_prefix_headers.go"), "-out", str(hdr_dir), str(union_file)],
            cwd=tmp_path,
            check=True,
        )
        install_script = f"""
mkdir -p "{src_root}/out/cohavora-prefix-ohos"
cp "{wsl_tmp}/headers/boringssl_prefix_symbols"* "{src_root}/out/cohavora-prefix-ohos/"
chmod 644 "{src_root}/out/cohavora-prefix-ohos/"*
"""
        wsl_run(distro, install_script)
        print(f"[PREFIX] Generated {len(syms)} union BoringSSL symbols into {src_root}/out/cohavora-prefix-ohos", flush=True)


def gn_out_name(arch: str, config: str) -> str:
    return f"cohavora-ohos-{arch}-{config.lower()}"


def build_config(distro: str, src_root: str, ndk_root: str, arch: str, config: str, jobs: int, clean: bool = False) -> None:
    """Run GN gen + Ninja build + license generation for one arch/config."""
    out_name = gn_out_name(arch, config)
    args_content = format_gn_args(arch, config, ndk_root)
    clean_cmd = f'rm -rf "out/{out_name}"\n' if clean else ""
    script = f"""
cd "{src_root}"
{clean_cmd}mkdir -p "out/{out_name}"
cat > "out/{out_name}/args.gn" << 'EOF'
{args_content.strip()}
EOF
buildtools/linux64/gn gen "out/{out_name}"
third_party/ninja/ninja -j {jobs} -C "out/{out_name}" webrtc build:chromeos_buildflags
vpython3 tools_webrtc/libs/generate_licenses.py --target //:webrtc "out/{out_name}" "out/{out_name}"
file "out/{out_name}/obj/libwebrtc.a"
"""
    wsl_run(distro, script)
    print(f"[BUILD] Completed {out_name}", flush=True)


def stream_wsl_files_to_windows(distro: str, wsl_dir: str, dest_dir: Path, find_expr: str) -> int:
    """Stream selected files from a WSL2 directory to a Windows directory via tar."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            "wsl.exe", "-d", distro, "--", "bash", "-lc",
            f"cd '{wsl_dir}' && {find_expr} | LC_ALL=C sort -z | tar --null -T - -cf -",
        ],
        stdout=subprocess.PIPE,
    )
    assert proc.stdout is not None
    count = 0
    with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
        for member in tf:
            if not member.isfile():
                continue
            rel = member.name.lstrip("./")
            target = dest_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            src_stream = tf.extractfile(member)
            assert src_stream is not None
            with target.open("wb") as out_f:
                shutil.copyfileobj(src_stream, out_f, 1024 * 1024)
            count += 1
    proc.stdout.close()
    if proc.wait() != 0:
        raise RuntimeError(f"Failed streaming files from {wsl_dir}")
    return count


def copy_wsl_file(distro: str, wsl_path: str, dest_path: Path) -> None:
    """Copy a single file from WSL2 to Windows."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["wsl.exe", "-d", distro, "--", "cat", wsl_path],
        stdout=subprocess.PIPE,
        check=True,
    )
    dest_path.write_bytes(res.stdout)


def get_source_revisions(distro: str, src_root: str) -> dict:
    """Read pinned git revisions from the WSL2 WebRTC checkout."""
    out = wsl_run(
        distro,
        f"""
cd "{src_root}"
echo "webrtc=$(git rev-parse HEAD)"
echo "build=$(git -C build rev-parse HEAD)"
echo "buildtools=$(git -C buildtools rev-parse HEAD)"
echo "third_party=$(git -C third_party rev-parse HEAD)"
echo "boringssl=$(git -C third_party/boringssl/src rev-parse HEAD)"
""",
        capture=True,
    )
    revs = {}
    for line in out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            revs[k.strip()] = v.strip()
    return revs


def package_arch(distro: str, src_root: str, sdk_base: Path, profile_out, arch: str) -> None:
    """Assemble SDK tree for one OHOS arch and write metadata/package.json + reviewed profile."""
    spec = ARCH_SPECS[arch]
    sdk_root = sdk_base / spec["platform"] / SDK_VERSION_DIR
    if sdk_root.exists():
        shutil.rmtree(sdk_root)
    sdk_root.mkdir(parents=True, exist_ok=True)

    include_find = (
        r"find . "
        r"\( -path './.git' -o -path './out' -o -path './.cipd' -o -path './node_modules' "
        r"-o -path './build/linux/debian_bullseye_amd64-sysroot' "
        r"-o -path './build/linux/debian_bullseye_i386-sysroot' "
        r"-o -path './third_party/jdk' -o -path './third_party/llvm-build' "
        r"-o -path './third_party/rust-toolchain' -o -path './third_party/depot_tools' "
        r"-o -path './third_party/android_sdk' -o -path './third_party/android_toolchain' \) -prune -o "
        r"-type f \( -name '*.h' -o -name '*.hpp' -o -name '*.inc' -o -name '*.inl' \) -print0"
    )
    inc_count = stream_wsl_files_to_windows(distro, src_root, sdk_root / "include", include_find)
    copy_wsl_file(distro, f"{src_root}/LICENSE", sdk_root / "licenses/webrtc/LICENSE")

    revs = get_source_revisions(distro, src_root)
    configurations = {}
    profile_configs = {}
    for config in ("Debug", "Release"):
        out_name = gn_out_name(arch, config)
        out_dir = f"{src_root}/out/{out_name}"
        gen_find = (
            r"find . \( -path './x64' -o -path './clang_x64' \) -prune -o "
            r"-type f \( -name '*.h' -o -name '*.hpp' -o -name '*.inc' \) -print0"
        )
        gen_count = stream_wsl_files_to_windows(distro, f"{out_dir}/gen", sdk_root / "generated" / config, gen_find)
        lib_dst = sdk_root / "lib" / config / "libwebrtc.a"
        copy_wsl_file(distro, f"{out_dir}/obj/libwebrtc.a", lib_dst)
        header = lib_dst.read_bytes()[:8]
        if header != b"!<arch>\n":
            raise RuntimeError(f"Archive is not a standard non-thin static archive: {lib_dst} ({header!r})")

        prefix_hashes = {}
        for hdr in (
            "boringssl_prefix_symbols.h",
            "boringssl_prefix_symbols_asm.h",
            "boringssl_prefix_symbols_nasm.inc",
        ):
            dst = sdk_root / "prefix" / config / hdr
            copy_wsl_file(distro, f"{src_root}/out/cohavora-prefix-ohos/{hdr}", dst)
            prefix_hashes[hdr] = file_sha256(dst)

        args_dst = sdk_root / "metadata/build" / config / "args.gn"
        copy_wsl_file(distro, f"{out_dir}/args.gn", args_dst)
        copy_wsl_file(distro, f"{out_dir}/LICENSE.md", sdk_root / "licenses" / config / "LICENSE.md")

        lib_hash = file_sha256(lib_dst)
        args_hash = file_sha256(args_dst)
        abi = {"stdlib": "libc++", "arch": spec["abi_arch"], "rtti": True, "pic": True}
        configurations[config] = {
            "library_sha256": lib_hash,
            "library_size": lib_dst.stat().st_size,
            "args_gn_sha256": args_hash,
            "is_debug": config == "Debug",
            "symbol_level": 0,
            "abi": abi,
            "external_static_libraries": {},
            "prefix_headers": prefix_hashes,
        }
        profile_configs[config] = {
            "library_sha256": lib_hash,
            "library_size": lib_dst.stat().st_size,
            "args_gn_sha256": args_hash,
            "abi": abi,
            "external_static_libraries": {},
        }
        print(f"[SDK] {spec['platform']} {config}: gen={gen_count}, lib_sha256={lib_hash}", flush=True)

    source_meta = {
        "repository": UPSTREAM_REPO,
        "branch": UPSTREAM_BRANCH,
        "webrtc": revs["webrtc"],
        "dependencies": {
            "build": revs["build"],
            "buildtools": revs["buildtools"],
            "third_party": revs["third_party"],
            "third_party/boringssl/src": revs["boringssl"],
        },
    }
    package_meta = {
        "schema_version": 1,
        "package_id": spec["package_id"],
        "platform": spec["platform"],
        "boringssl_prefix": BORINGSSL_PREFIX,
        "compile_definitions": ["RTC_ENABLE_H265"],
        "source": source_meta,
        "configurations": configurations,
        "scope": "Build and SDK assembly only; device runtime validation NOT_RUN",
    }
    write_json(sdk_root / "metadata/package.json", package_meta)

    reviewed_profile = {
        "schema_version": 1,
        "package_id": spec["package_id"],
        "platform": spec["platform"],
        "boringssl_prefix": BORINGSSL_PREFIX,
        "compile_definitions": ["RTC_ENABLE_H265"],
        "source": {
            "webrtc": revs["webrtc"],
            "repository": UPSTREAM_REPO,
            "branch": UPSTREAM_BRANCH,
        },
        "configurations": profile_configs,
    }
    if profile_out is not None:
        write_json(profile_out, reviewed_profile)
    else:
        write_json(sdk_root / "metadata/profile.json", reviewed_profile)
        profile_out = sdk_root / "metadata/profile.json"
    print(f"[SDK] Assembled {sdk_root} (include={inc_count}) and wrote {profile_out}", flush=True)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wsl-distro", default=DEFAULT_WSL_DISTRO)
    parser.add_argument("--wsl-work-root", default=DEFAULT_WSL_WORK_ROOT)
    parser.add_argument("--ohos-ndk", type=Path, default=DEFAULT_OHOS_NDK)
    parser.add_argument("--sdk-base", type=Path, default=DEFAULT_SDK_BASE)
    parser.add_argument("--arch", choices=("x86_64", "arm64", "all"), default="all")
    parser.add_argument("--config", choices=("Debug", "Release", "all"), default="all")
    parser.add_argument("--step", choices=("prepare", "build", "package", "all"), default="all")
    parser.add_argument("--skip-stage-ndk", action="store_true")
    parser.add_argument("--skip-prefix-gen", action="store_true")
    parser.add_argument("--clean", action="store_true")
    parser.add_argument("--jobs", type=int, default=(os.cpu_count() or 28))
    parser.add_argument("--patches-dir", type=Path,
                        help="Directory with the OHOS musl patches (default: webrtc-patches or patches next to this script)")
    parser.add_argument("--profile-out-dir", type=Path,
                        help="Where to write reviewed webrtc-ohos-<arch>-profile.json (default: next to this script when present, else <sdk>/metadata/profile.json)")
    parser.add_argument("--execute", action="store_true")
    return parser.parse_args()


def main():
    args = parse_args()
    src_root = f"{args.wsl_work_root}/src"
    ndk_root = f"{args.wsl_work_root}/ohos-ndk"
    script_dir = Path(__file__).resolve().parent
    patches_dir = args.patches_dir
    if patches_dir is None:
        patches_dir = next((script_dir / name for name in ("webrtc-patches", "patches")
                            if (script_dir / name / "0002-ohos-musl-platform-thread-types.patch").is_file()),
                           script_dir / "webrtc-patches")
    arches = ["x86_64", "arm64"] if args.arch == "all" else [args.arch]
    configs = ["Debug", "Release"] if args.config == "all" else [args.config]

    plan = {
        "wsl_distro": args.wsl_distro,
        "src_root": src_root,
        "ndk_root": ndk_root,
        "ohos_ndk_windows": str(args.ohos_ndk),
        "sdk_base": str(args.sdk_base),
        "arches": arches,
        "configs": configs,
        "step": args.step,
        "execute": args.execute,
    }
    print(json.dumps(plan, indent=2), flush=True)
    if not args.execute:
        return

    if args.step in ("prepare", "all"):
        if not args.skip_stage_ndk:
            stage_ohos_ndk(args.wsl_distro, args.ohos_ndk, ndk_root)
        install_clang_wrapper(args.wsl_distro, src_root, ndk_root)
        apply_musl_patches(args.wsl_distro, src_root, patches_dir)
        if not args.skip_prefix_gen:
            generate_prefix_headers(args.wsl_distro, src_root, ndk_root)

    if args.step in ("build", "all"):
        for arch in arches:
            for cfg in configs:
                build_config(args.wsl_distro, src_root, ndk_root, arch, cfg, args.jobs, clean=args.clean)

    if args.step in ("package", "all"):
        for arch in arches:
            name = f"webrtc-ohos-{arch}-profile.json"
            if args.profile_out_dir is not None:
                profile_out = args.profile_out_dir / name
            elif (script_dir / name).is_file():
                profile_out = script_dir / name
            else:
                profile_out = None
            package_arch(args.wsl_distro, src_root, args.sdk_base, profile_out, arch)


if __name__ == "__main__":
    main()
