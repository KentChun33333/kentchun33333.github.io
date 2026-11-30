"""Build a portable Linux ARM64 distribution (full app or compiled CLI)."""

import argparse
import os
import platform
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
FILES = ("README.md", "scripts/bootstrap_server.py", "scripts/bootstrap_ui.html")
ASSETS = (
    "src", "config", "web", "skills", "personas", "queries",
    "examples/ter-case", "examples/rm-case",
)


def _run(*command: str | Path) -> None:
    subprocess.run(command, cwd=ROOT, check=True)


def _install(python: Path, constraints: Path, project: str) -> None:
    _run(python, "-m", "pip", "install", "--constraint", constraints,
         "--only-binary=:all:", "--no-binary=red-black-tree-mod", project)
    _run(python, "-m", "pip", "check")


def _compile_cli(stage: Path, constraints: Path, jobs: int) -> Path:
    prefix = stage / "env"
    python = prefix / "bin/python"
    _run(sys.executable, "-m", "venv", prefix)
    _install(python, constraints, ".")
    _run(python, "-m", "pip", "install", "Nuitka==4.3.5")
    _run(python, "-c", """
import yaml
from pathlib import Path
config = yaml.safe_load(Path('config/qwen38.yaml').read_text())
if any(backend.get('api_key') for backend in config.values()):
    raise SystemExit('Refusing to bundle credentials in config/qwen38.yaml')
""")
    entry = stage / "kentc_agent_entry.py"
    entry.write_text("from kentc_agent.cli import main\nraise SystemExit(main())\n")
    _run(
        python, "-m", "nuitka", "--mode=standalone",
        "--python-flag=isolated", "--output-filename=kentc-agent",
        f"--output-dir={stage}", f"--jobs={jobs}",
        "--include-package=ddgs",  # lazily imports its search engines
        "--include-data-dir=config/cli/workflows=kentc_agent/assets/config/cli/workflows",
        "--include-data-dir=skills=kentc_agent/assets/skills",
        "--include-data-files=config/qwen38.yaml=kentc_agent/deployment_config/qwen38.yaml",
        "--include-data-files=src/kentc_agent/adapters/codex_bridge.mjs=kentc_agent/adapters/codex_bridge.mjs",
        "--noinclude-data-files=*/.DS_Store",
        entry,
    )
    distribution, = stage.glob("*.dist")
    if not (distribution / "kentc-agent").is_file():
        raise RuntimeError("Nuitka did not produce the kentc-agent executable")
    return distribution


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--compiled-cli", action="store_true", help="build only the CLI with Nuitka")
    parser.add_argument("--jobs", type=int, default=4, help="parallel C compiler jobs (compiled CLI only)")
    args = parser.parse_args()
    if (platform.system(), platform.machine()) != ("Linux", "aarch64") or platform.libc_ver()[0] != "glibc":
        parser.exit(1, "Build on glibc-based Linux ARM64 (aarch64).\n")

    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    name = f"kentc-agent-{version}-linux-arm64"
    if args.compiled_cli:
        name += "-compiled"
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="kentc-build-") as staging:
        stage = Path(staging)
        constraints = stage / "constraints.txt"
        lock = tomllib.loads((ROOT / "uv.lock").read_text())
        with constraints.open("w") as out:
            for package in lock["package"]:
                if "registry" not in package["source"]:
                    continue
                markers = package.get("resolution-markers", [])
                marker = "; " + " or ".join(f"({m})" for m in markers) if markers else ""
                print(f"{package['name']}=={package['version']}{marker}", file=out)

        if args.compiled_cli:
            distribution = _compile_cli(stage, constraints, args.jobs)
        else:
            prefix = stage / "env"
            _run("conda", "create", "--yes", "--override-channels", "-c", "conda-forge", "-p", prefix,
                 "python=3.13", "pip", "libstdcxx")
            _install(prefix / "bin/python", constraints, ".[dev]")
            runtime = stage / "runtime.tar.gz"
            _run("conda-pack", "-p", prefix, "-o", runtime)

        with tempfile.TemporaryDirectory(dir=output) as publishing:
            zip_path = Path(publishing) / f"{name}.zip"
            with ZipFile(zip_path, "w", ZIP_DEFLATED) as bundle:
                if args.compiled_cli:
                    for path in sorted(distribution.rglob("*")):
                        if path.is_file():
                            bundle.write(path, f"{name}/{path.relative_to(distribution)}")
                else:
                    bundle.write(runtime, f"{name}/runtime.tar.gz", ZIP_STORED)
                    bundle.write(ROOT / "scripts/run_bundle.sh", f"{name}/run.sh")
                    for entry in FILES:
                        bundle.write(ROOT / entry, f"{name}/{entry}")
                    for asset in ASSETS:
                        for directory, dirs, files in os.walk(ROOT / asset):
                            dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
                            for file in sorted(files):
                                path = Path(directory) / file
                                if not file.startswith(".") and not path.is_symlink():
                                    bundle.write(path, f"{name}/{path.relative_to(ROOT)}")
            zip_path.replace(output / zip_path.name)
    print(output / zip_path.name)


if __name__ == "__main__":
    main()
