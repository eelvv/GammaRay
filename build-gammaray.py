#!/usr/bin/env python3
r"""Build, install and deploy GammaRay on Windows (MinGW or MSVC).

The source tree is the directory containing this file. Nothing is downloaded.
Toolchain, Qt, CMake and Ninja are auto-detected; missing requirements are
reported together. Tests are not built unless --test is given.

Examples:
    python build-gammaray.py
    python build-gammaray.py --debug --test
    python build-gammaray.py --deploy --run
    python build-gammaray.py --qt-dir <qt-kit>
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent
BUILD_TYPES = ("Release", "Debug", "RelWithDebInfo", "MinSizeRel")


class BuildError(RuntimeError):
    pass


def log(message: str = "") -> None:
    print(message, flush=True)


def run(command: list[str], env: dict[str, str], dry_run: bool) -> None:
    log(">> " + subprocess.list2cmdline(command))
    if dry_run:
        return
    result = subprocess.run(command, env=env, text=True)
    if result.returncode != 0:
        raise BuildError(f"command failed ({result.returncode}): {command[0]}")


def which(name: str) -> Path | None:
    found = shutil.which(name)
    return Path(found) if found else None


def qt_tools_dir(qt_dir: Path | None) -> Path | None:
    if qt_dir is None:
        return None
    tools = qt_dir.parent.parent / "Tools"
    return tools if tools.is_dir() else None


def qmake_in(qt_dir: Path) -> Path | None:
    for name in ("qmake.exe", "qmake6.exe"):
        candidate = qt_dir / "bin" / name
        if candidate.is_file():
            return candidate
    return None


def qt_query(qmake: Path, key: str) -> str:
    result = subprocess.run([str(qmake), "-query", key], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ""


def detect_qt(explicit: Path | None) -> tuple[Path | None, Path | None, str]:
    if explicit is not None:
        path = explicit.expanduser()
        return (path if path.is_dir() else None), (qmake_in(path) if path.is_dir() else None), "option"

    for variable in ("QTDIR", "CMAKE_PREFIX_PATH"):
        value = os.environ.get(variable)
        if not value:
            continue
        entries = value.split(os.pathsep) if variable == "CMAKE_PREFIX_PATH" else [value]
        for entry in entries:
            path = Path(entry)
            qmake = qmake_in(path)
            if qmake is not None:
                return path, qmake, variable

    qmake = which("qmake") or which("qmake6")
    if qmake is not None:
        prefix = qt_query(qmake, "QT_INSTALL_PREFIX")
        return (Path(prefix) if prefix else qmake.parent.parent), qmake, "PATH"
    return None, None, ""


def toolchain_from_qmake(qmake: Path | None) -> str | None:
    if qmake is None:
        return None
    xspec = qt_query(qmake, "QMAKE_XSPEC").lower()
    if "msvc" in xspec:
        return "msvc"
    if "g++" in xspec or "mingw" in xspec:
        return "mingw"
    return None


def toolchain_from_path() -> str | None:
    found: set[str] = set()
    if which("cl") is not None:
        found.add("msvc")
    if which("g++") is not None or which("x86_64-w64-mingw32-g++") is not None:
        found.add("mingw")
    return found.pop() if len(found) == 1 else None


def find_mingw_bin(qt_dir: Path | None) -> Path | None:
    for name in ("g++.exe", "x86_64-w64-mingw32-g++.exe"):
        found = which(name)
        if found is not None:
            return found.parent
    tools = qt_tools_dir(qt_dir)
    matches = sorted(tools.glob("mingw*/bin/g++.exe")) if tools is not None else []
    return matches[-1].parent if matches else None


def find_mingw32_make(mingw_bin: Path | None) -> Path | None:
    found = which("mingw32-make")
    if found is not None:
        return found
    candidate = mingw_bin / "mingw32-make.exe" if mingw_bin is not None else None
    return candidate if candidate is not None and candidate.is_file() else None


def find_cmake(explicit: Path | None, qt_dir: Path | None) -> Path | None:
    if explicit is not None:
        candidate = explicit.expanduser()
        if candidate.is_dir():
            candidate = candidate / "cmake.exe"
        return candidate if candidate.is_file() else None
    found = which("cmake")
    if found is not None:
        return found
    tools = qt_tools_dir(qt_dir)
    matches = sorted(tools.glob("CMake_*/bin/cmake.exe")) if tools is not None else []
    return matches[-1] if matches else None


def find_ninja(qt_dir: Path | None) -> Path | None:
    found = which("ninja")
    if found is not None:
        return found
    tools = qt_tools_dir(qt_dir)
    candidate = tools / "Ninja" / "ninja.exe" if tools is not None else None
    return candidate if candidate is not None and candidate.is_file() else None


def find_vcvars() -> Path | None:
    vs_dir = os.environ.get("VSINSTALLDIR")
    if vs_dir:
        candidate = Path(vs_dir) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
        if candidate.is_file():
            return candidate

    program_files = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    vswhere = program_files / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if not vswhere.is_file():
        return None
    result = subprocess.run(
        [
            str(vswhere),
            "-latest",
            "-products",
            "*",
            "-requires",
            "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
            "-property",
            "installationPath",
        ],
        capture_output=True,
        text=True,
    )
    for line in result.stdout.splitlines():
        line = line.strip()
        if line:
            candidate = Path(line) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
            if candidate.is_file():
                return candidate
    return None


def load_vcvars(base_env: dict[str, str], vcvars: Path) -> dict[str, str]:
    result = subprocess.run(
        f'call "{vcvars}" >nul && set',
        shell=True,
        capture_output=True,
        text=True,
        errors="replace",
        env=base_env,
    )
    if result.returncode != 0:
        raise BuildError(f"failed to initialize MSVC environment: {vcvars}")
    env = dict(base_env)
    for line in result.stdout.splitlines():
        if "=" in line and not line.startswith("="):
            key, value = line.split("=", 1)
            env[key] = value
    return env


def make_env(env: dict[str, str], extra_paths: list[Path]) -> dict[str, str]:
    result = dict(env)
    prefix = os.pathsep.join(str(path) for path in extra_paths)
    result["PATH"] = prefix + os.pathsep + result.get("PATH", "")
    return result


def copy_contents(src: Path, dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.is_dir():
            shutil.copytree(item, dst / item.name, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dst / item.name)


def source_version() -> str:
    version_file = ROOT / "version.txt"
    return version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else "unknown"


def is_multi_config(generator: str | None) -> bool:
    text = (generator or "").lower()
    return "visual studio" in text or "multi-config" in text


def resolve_jobs(value: int | None) -> int:
    if value is None:
        raw = os.environ.get("CMAKE_BUILD_PARALLEL_LEVEL")
        try:
            value = int(raw) if raw else 0
        except ValueError:
            value = 0
    return value if value > 0 else (os.cpu_count() or 1)


def configure(args: argparse.Namespace, env: dict[str, str]) -> None:
    command = [
        str(args.cmake),
        "-S",
        str(ROOT),
        "-B",
        str(args.build_dir),
        f"-DCMAKE_PREFIX_PATH={args.qt_dir}",
        f"-DCMAKE_INSTALL_PREFIX={args.install_dir}",
        f"-DBUILD_TESTING={'ON' if args.test else 'OFF'}",
        "-DGAMMARAY_MULTI_BUILD=OFF",
        "-DGAMMARAY_BUILD_DOCS=OFF",
    ]
    if args.generator:
        command += ["-G", args.generator]
    if not is_multi_config(args.generator):
        command.append(f"-DCMAKE_BUILD_TYPE={args.build_type}")
    if args.toolchain == "mingw" and args.mingw_bin is not None:
        command += [
            f"-DCMAKE_C_COMPILER={args.mingw_bin / 'gcc.exe'}",
            f"-DCMAKE_CXX_COMPILER={args.mingw_bin / 'g++.exe'}",
        ]
    command += args.cmake_arg or []
    run(command, env, args.dry_run)


def build_and_install(args: argparse.Namespace, env: dict[str, str]) -> None:
    run(
        [
            str(args.cmake),
            "--build",
            str(args.build_dir),
            "--config",
            args.build_type,
            "--parallel",
            str(args.jobs),
        ],
        env,
        args.dry_run,
    )
    run(
        [str(args.cmake), "--install", str(args.build_dir), "--config", args.build_type],
        env,
        args.dry_run,
    )


def run_tests(args: argparse.Namespace, env: dict[str, str]) -> None:
    ctest = args.cmake.with_name("ctest.exe")
    if not ctest.is_file():
        ctest = which("ctest")
    if ctest is None:
        raise BuildError("ctest.exe not found; reinstall CMake or add it to PATH")
    run(
        [
            str(ctest),
            "--test-dir",
            str(args.build_dir),
            "-C",
            args.build_type,
            "--output-on-failure",
            "-j",
            str(args.jobs),
        ],
        env,
        args.dry_run,
    )


def deploy(args: argparse.Namespace, env: dict[str, str], qmake: Path) -> Path:
    install_bin = args.install_dir / "bin"
    if not install_bin.is_dir():
        raise BuildError(f"install directory not found: {args.install_dir}")

    qt_version = ".".join(qt_query(qmake, "QT_VERSION").split(".")[:2]) or "unknown"
    label = "MinGW64" if args.toolchain == "mingw" else "MSVC64"
    suffix = "-Debug" if args.build_type == "Debug" else ""
    name = f"GammaRay-{source_version()}-Qt{qt_version}-{label}{suffix}"
    deploy_dir = args.build_dir / "dist" / name
    dist_root = (args.build_dir / "dist").resolve()
    if deploy_dir.exists():
        if not deploy_dir.resolve().is_relative_to(dist_root):
            raise BuildError(f"refusing to remove unexpected path: {deploy_dir}")
        shutil.rmtree(deploy_dir)

    bin_dir = deploy_dir / "bin"
    bin_dir.mkdir(parents=True)
    for item in install_bin.iterdir():
        if item.is_file() and item.suffix.lower() in (".exe", ".dll"):
            shutil.copy2(item, bin_dir / item.name)

    for name in ("plugins", "translations"):
        source = args.install_dir / name
        if source.is_dir():
            copy_contents(source, deploy_dir / name)
    for stale in (deploy_dir / "plugins").rglob("*.a"):
        stale.unlink()

    for name in ("LICENSE.txt", "LICENSES"):
        source = args.install_dir / name
        if source.is_file():
            shutil.copy2(source, deploy_dir / name)
        elif source.is_dir():
            shutil.copytree(source, deploy_dir / name, dirs_exist_ok=True)

    windeployqt = args.qt_dir / "bin" / "windeployqt.exe"
    if not windeployqt.is_file():
        raise BuildError(f"windeployqt.exe not found: {windeployqt}")
    target = bin_dir / "gammaray-client.exe"
    if not target.is_file():
        target = bin_dir / "gammaray.exe"
    run(
        [
            str(windeployqt),
            "--debug" if args.build_type == "Debug" else "--release",
            "--no-compiler-runtime" if args.toolchain == "mingw" else "--compiler-runtime",
            "--no-opengl-sw",
            "--no-system-d3d-compiler",
            "--dir",
            str(bin_dir),
            str(target),
        ],
        env,
        args.dry_run,
    )

    if args.toolchain == "mingw" and args.mingw_bin is not None:
        for pattern in ("libgcc_s_*.dll", "libstdc++-6.dll", "libwinpthread-1.dll"):
            for dll in args.mingw_bin.glob(pattern):
                shutil.copy2(dll, bin_dir / dll.name)

    (bin_dir / "qt.conf").write_text(
        "[Paths]\nPrefix=.\nPlugins=plugins\nTranslations=translations\n",
        encoding="utf-8",
    )
    (deploy_dir / "Start-GammaRay.cmd").write_text(
        '@echo off\r\nsetlocal\r\nset "PATH=%~dp0bin;%PATH%"\r\n'
        'start "" "%~dp0bin\\gammaray-launcher.exe"\r\n',
        encoding="ascii",
    )
    log(f"Deployed: {deploy_dir}")
    return deploy_dir


def launch(args: argparse.Namespace, deploy_dir: Path | None, env: dict[str, str]) -> None:
    if deploy_dir is not None:
        exe = deploy_dir / "bin" / "gammaray-launcher.exe"
        extra_paths = [deploy_dir / "bin"]
    else:
        exe = args.install_dir / "bin" / "gammaray-launcher.exe"
        extra_paths = [args.install_dir / "bin", args.qt_dir / "bin"]
        if args.mingw_bin is not None:
            extra_paths.append(args.mingw_bin)
    if not exe.is_file():
        raise BuildError(f"GammaRay launcher not found: {exe}")
    log(f"Launching: {exe}")
    subprocess.Popen([str(exe)], env=make_env(env, extra_paths))


def build_type_arg(value: str) -> str:
    for known in BUILD_TYPES:
        if value.lower() == known.lower():
            return known
    raise argparse.ArgumentTypeError(
        f"invalid build type {value!r} (choose from {', '.join(BUILD_TYPES)})"
    )


def jobs_arg(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if number < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return number


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build, install and optionally test/deploy GammaRay on Windows.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python build-gammaray.py\n"
            "  python build-gammaray.py --debug --test\n"
            "  python build-gammaray.py --deploy --run\n"
            "  python build-gammaray.py --qt-dir <qt-kit>\n"
        ),
    )

    build = parser.add_argument_group("build options (defaults shown)")
    build.add_argument(
        "--build-dir", type=Path, metavar="PATH",
        help="build tree (default: <source>/build)",
    )
    build.add_argument(
        "--install-dir", type=Path, metavar="PATH",
        help="install prefix (default: <build>/install)",
    )
    build.add_argument(
        "--build-type", type=build_type_arg, choices=BUILD_TYPES, metavar="TYPE",
        help="Release, Debug, RelWithDebInfo or MinSizeRel "
        "(default: CMAKE_BUILD_TYPE or Release)",
    )
    build.add_argument(
        "--debug", dest="build_type", action="store_const", const="Debug",
        default=argparse.SUPPRESS, help="same as --build-type Debug",
    )
    build.add_argument(
        "--jobs", type=jobs_arg, metavar="N",
        help="parallel jobs, 0 = auto "
        "(default: CMAKE_BUILD_PARALLEL_LEVEL or CPU count)",
    )
    build.add_argument("--clean", action="store_true", help="remove the build directory first")

    toolchain = parser.add_argument_group("toolchain (auto-detected)")
    toolchain.add_argument(
        "--qt-dir", type=Path, metavar="PATH",
        help="Qt kit (auto: QTDIR, CMAKE_PREFIX_PATH or qmake in PATH)",
    )
    toolchain.add_argument(
        "--toolchain", choices=("mingw", "msvc"),
        help="auto: qmake QMAKE_XSPEC or cl/g++ in PATH",
    )
    toolchain.add_argument(
        "--cmake", type=Path, metavar="PATH",
        help="cmake.exe (auto: PATH, then Qt Tools/CMake_*/bin)",
    )

    actions = parser.add_argument_group("actions")
    actions.add_argument("--test", action="store_true", help="build and run tests (default: off)")
    actions.add_argument(
        "--deploy", action="store_true",
        help="create a portable folder under <build>/dist",
    )
    actions.add_argument("--run", action="store_true", help="launch GammaRay when done")
    actions.add_argument(
        "--skip-build", action="store_true",
        help="skip configure/build/install (with --test: run existing tests)",
    )
    actions.add_argument("--dry-run", action="store_true", help="print commands without running them")

    extra = parser.add_argument_group("extra CMake arguments")
    extra.add_argument(
        "--cmake-arg", action="append", metavar="ARG",
        help="repeatable, e.g. --cmake-arg=-DFOO=ON",
    )
    return parser.parse_args(argv)


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    errors: list[str] = []

    qt_dir, qmake, qt_source = detect_qt(args.qt_dir)
    if qmake is None:
        if args.qt_dir is not None:
            errors.append(f"Qt: no qmake under {args.qt_dir}")
        else:
            errors.append(
                "Qt: qmake not found; set QTDIR/CMAKE_PREFIX_PATH, "
                "add Qt to PATH, or pass --qt-dir"
            )
        qt_dir = None

    qt_toolchain = toolchain_from_qmake(qmake)
    if args.toolchain is not None and qt_toolchain is not None and args.toolchain != qt_toolchain:
        errors.append(
            f"toolchain: --toolchain {args.toolchain} does not match the Qt kit ({qt_toolchain})"
        )
    toolchain = args.toolchain or qt_toolchain or toolchain_from_path()
    if toolchain is None:
        errors.append("toolchain: cannot detect; pass --toolchain mingw|msvc")

    cmake = find_cmake(args.cmake, qt_dir)
    if cmake is None:
        errors.append(
            f"CMake: executable not found: {args.cmake}"
            if args.cmake is not None
            else "CMake: cmake.exe not found in PATH or Qt Tools; pass --cmake"
        )

    mingw_bin: Path | None = None
    if toolchain == "mingw":
        mingw_bin = find_mingw_bin(qt_dir)
        if mingw_bin is None and (not args.skip_build or args.deploy):
            errors.append("MinGW: g++ not found in PATH or Qt Tools/mingw*")

    ninja = find_ninja(qt_dir)
    generator = os.environ.get("CMAKE_GENERATOR")
    if not generator and not args.skip_build:
        if ninja is not None:
            generator = "Ninja"
        elif toolchain == "mingw" and find_mingw32_make(mingw_bin) is not None:
            generator = "MinGW Makefiles"
    if not args.skip_build:
        if generator is not None and "ninja" in generator.lower() and ninja is None:
            errors.append("Ninja: ninja.exe not found; add it to PATH")
        if toolchain == "mingw" and generator is None:
            errors.append("generator: install Ninja, or make mingw32-make available")

    raw_type = args.build_type or os.environ.get("CMAKE_BUILD_TYPE") or "Release"
    build_type = next(
        (known for known in BUILD_TYPES if known.lower() == str(raw_type).lower()), None
    )
    if build_type is None:
        errors.append(f"build type: invalid value {raw_type!r}")
        build_type = "Release"

    jobs = resolve_jobs(args.jobs)
    build_dir = (args.build_dir or ROOT / "build").resolve()
    install_dir = (args.install_dir or build_dir / "install").resolve()

    base_env = os.environ.copy()
    if toolchain == "msvc" and not args.skip_build:
        visual_studio = generator is not None and "visual studio" in generator.lower()
        if not visual_studio and which("cl") is None:
            vcvars = find_vcvars()
            if vcvars is None:
                errors.append(
                    "MSVC: cl.exe not found; run a VS developer prompt "
                    "or install Visual Studio Build Tools"
                )
            else:
                try:
                    base_env = load_vcvars(base_env, vcvars)
                except BuildError as error:
                    errors.append(str(error))

    if errors:
        raise BuildError("missing or invalid configuration:\n  - " + "\n  - ".join(errors))

    assert qt_dir is not None and qmake is not None
    assert cmake is not None and toolchain is not None

    args.qt_dir = qt_dir
    args.cmake = cmake
    args.toolchain = toolchain
    args.mingw_bin = mingw_bin
    args.generator = generator
    args.build_type = build_type
    args.jobs = jobs
    args.build_dir = build_dir
    args.install_dir = install_dir

    env = make_env(
        base_env,
        [
            path
            for path in (
                mingw_bin,
                qt_dir / "bin",
                cmake.parent,
                ninja.parent if ninja is not None else None,
            )
            if path is not None
        ],
    )

    log(f"Qt        : {qt_query(qmake, 'QT_VERSION') or '?'} ({qt_dir}, {qt_source})")
    log(f"Toolchain : {toolchain}" + (f" ({mingw_bin})" if mingw_bin else ""))
    log(f"CMake     : {cmake}")
    log(f"Generator : {generator or 'CMake default'}")
    log(f"Build type: {build_type}")
    log(f"Jobs      : {jobs}")
    log(f"Build dir : {build_dir}")
    log(f"Install   : {install_dir}")

    if args.clean and build_dir.exists():
        if (
            build_dir == Path(build_dir.anchor)
            or build_dir == Path.home().resolve()
            or build_dir == ROOT
            or ROOT.is_relative_to(build_dir)
        ):
            raise BuildError(f"refusing to remove unsafe path: {build_dir}")
        log(f"Removing build directory: {build_dir}")
        if not args.dry_run:
            shutil.rmtree(build_dir)

    if not args.skip_build:
        configure(args, env)
        build_and_install(args, env)
    if args.test:
        run_tests(args, env)

    deploy_dir = None
    if args.deploy:
        if args.dry_run:
            log("dry-run: skip deploy")
        else:
            deploy_dir = deploy(args, env, qmake)
    if args.run:
        if args.dry_run:
            log("dry-run: skip run")
        else:
            launch(args, deploy_dir, env)

    log("Done.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except BuildError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
