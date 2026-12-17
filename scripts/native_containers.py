"""Build native OCI cells, bind their smoke evidence, then assemble offline."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import time
from contextlib import ExitStack
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

import merge_oci_archives as oci
import package_release as package
import release_version_adapter
import version_plan
import version_state

PRODUCTS = {
    "rag": "energy-data-rag-pipeline-container.oci.tar",
    "fcc": "energy-rag-fcc-container.oci.tar",
}
ARCHITECTURES = {"amd64": ("x86_64", "X64"), "arm64": ("aarch64", "ARM64")}
ATTEMPT = r"-attempt-(?P<attempt>[1-9][0-9]*)"
RUN_ATTEMPT = r"(?:-run-(?P<run>[1-9][0-9]*)" + r"-attempt-(?P<run_attempt>[1-9][0-9]*))?"
CELL_UPLOAD = re.compile(
    r"native-cell-(?P<cell>(?:"
    + "|".join(PRODUCTS)
    + r")-(?:"
    + "|".join(ARCHITECTURES)
    + r"))"
    + ATTEMPT
    + RUN_ATTEMPT
    + r"\Z",
    re.ASCII,
)
SBOM = "https://spdx.dev/Document"
SMOKE_SCOPE = {"rag": "offline-http-lifespan-disabled", "fcc": "offline-default-server"}


def command(args, **kwargs):
    """Use bounded checked subprocesses; never shell-expand build inputs."""
    return subprocess.check_output(
        args, text=True, timeout=kwargs.pop("timeout", 300), **kwargs
    ).strip()


def file_identity(path):
    """Hash streamed bytes without loading container layers into memory."""
    with path.open("rb") as stream:
        return {
            "sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
            "size": path.stat().st_size,
        }


def fingerprint(source, names):
    """Bind every tracked snapshot byte and executable bit, not timestamps."""
    entries = [
        {
            "name": name,
            "executable": bool((source / name).stat().st_mode & 0o111),
            **file_identity(source / name),
        }
        for name in names
    ]
    return hashlib.sha256(oci.canonical({"files": entries})).hexdigest()


def verify_state_checkout(root, policy, plan):
    """Bind a single-source checkout to placeholders plus the planned stamp."""
    root = Path(root).resolve(strict=True)
    head = subprocess.check_output(  # nosec B603, B607
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    oci.require(head == plan["source_sha"], "Checkout HEAD differs from release plan source SHA")
    authored = version_state.state_file(policy)

    def committed(name):
        return subprocess.check_output(  # nosec B603, B607
            [
                "git",
                "-C",
                str(root),
                "cat-file",
                "--filters",
                f"--path={name}",
                f"{head}:{name}",
            ]
        )

    def require_authored(base, name):
        match = re.fullmatch(r"(\s*)(\S+)(\s*)", base.decode())
        oci.require(
            match is not None and match.group(2) == plan["base_version"],
            f"Committed version input differs from planned base: {name}",
        )

    grouped = {}
    for item in policy["versioning"]["files"]:
        grouped.setdefault(item["path"], []).append(item)
    if authored not in grouped:
        require_authored(committed(authored), authored)
    for name, declarations in grouped.items():
        original = committed(name)
        if name == authored:
            require_authored(original, name)
        else:
            for item in declarations:
                if item.get("value", "package") in {"build", "apple-build"}:
                    continue
                placeholder = version_state.placeholder(item)
                checked, _ = version_plan._edit(original, item, placeholder)
                oci.require(
                    checked == original,
                    f"Committed version input must carry the placeholder {placeholder}: {name}",
                )
        expected = original
        for item in declarations:
            expected, _ = version_plan._edit(
                expected, item, version_plan.projected_value(plan, item)
            )
        current = version_plan._path(root, name).read_bytes()
        oci.require(current in (original, expected), f"Undeclared changes in version input: {name}")


def binding(root, version, channel):
    """Require the committed checkout and exact current Actions attempt."""
    policy = json.loads((root / ".release-policy.json").read_text())
    oci.require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version), "Invalid base version")
    package_version = version
    plan = None
    if policy.get("versioning"):
        package_version = release_version_adapter.checked_version(root, version, channel)
        plan_path = release_version_adapter.resolve_plan_path(root)
        if plan_path.exists():
            plan = json.loads(plan_path.read_text())
            # Validates the exact checkout plus only its declared version overlay.
            if version_state.state_file(policy) is not None:
                verify_state_checkout(root, policy, plan)
            else:
                version_plan.verify_checkout(root, policy, plan)
            changed = set(
                command(["git", "diff", "--name-only", "-z", "HEAD"], cwd=root).split("\0")
            ) - {""}
            owned = {entry["path"] for entry in policy["versioning"]["files"]}
            oci.require(changed <= owned, "Tracked inputs changed outside the version overlay")
    else:
        oci.require(
            package.read_version(root, policy) == version, "Version differs from committed metadata"
        )
    oci.require(channel in {"nightly", "beta", "rc"}, "Stable must promote RC bytes")
    revision = command(["git", "rev-parse", "HEAD"], cwd=root)
    oci.require(re.fullmatch(r"[0-9a-f]{40}", revision), "Invalid source SHA")
    oci.require(revision == os.environ.get("GITHUB_SHA"), "Checkout differs from Actions SHA")
    if plan is None:
        oci.require(
            not command(["git", "status", "--porcelain", "--untracked-files=no"], cwd=root),
            "Tracked inputs changed",
        )
    result = {"schema": 1, "version": package_version, "channel": channel, "revision": revision}
    if plan is not None:
        result.update(
            base_version=version,
            plan_sha256=version_plan.plan_digest(plan),
            python_version=version_plan.projections(plan, "pep440")["package"],
        )
    for key, variable in (("run_id", "GITHUB_RUN_ID"), ("run_attempt", "GITHUB_RUN_ATTEMPT")):
        value = os.environ.get(variable, "")
        oci.require(re.fullmatch(r"[1-9][0-9]*", value), f"Invalid {variable}")
        result[key] = value
    return result


def configuration(root):
    """Keep the existing asset names, platforms and promotion mapping exact."""
    config = json.loads((root / ".release-package.json").read_text())["containers"]
    policy = json.loads((root / ".release-policy.json").read_text())["container_assets"]
    oci.require(
        set(config) == set(policy) == set(PRODUCTS.values()), "Container asset inventory changed"
    )
    for asset, value in config.items():
        oci.require(
            value["platforms"] == "linux/amd64,linux/arm64", f"Unsupported platforms: {asset}"
        )
    return config


def report_metadata_failure(path, error):
    """Log only bounded tar-header metadata while preserving the verifier failure."""
    prefix = "Missing or oversized OCI metadata: "
    if not str(error).startswith(prefix):
        return
    name = str(error).removeprefix(prefix)
    if not re.fullmatch(r"blobs/sha256/[0-9a-f]{64}", name):
        return
    with tarfile.open(path, "r:*") as stream:
        entry = next((item for item in islice(stream, 100_000) if item.name == name), None)
    print(
        json.dumps(
            {
                "oci_metadata_failure": name,
                "present": entry is not None,
                "size": entry.size if entry is not None else None,
                "max_structural_json_bytes": oci.MAX_JSON,
                "max_attestation_json_bytes": oci.MAX_ATTESTATION_JSON,
            },
            sort_keys=True,
        ),
        file=sys.stderr,
    )


def inspect_archive(path, arch, expected):
    """Verify content closure, native config, SBOM and provenance subjects."""
    with ExitStack() as stack:
        try:
            archive = oci.Archive(
                path, f"linux/{arch}", expected["version"], expected["revision"], stack
            )
        except ValueError as error:
            report_metadata_failure(path, error)
            raise
        predicates = {kind for item in archive.attestations for kind in item["predicate_types"]}
        oci.require(bool(predicates & oci.PROVENANCE_TYPES), "Native archive lacks provenance")
        oci.require(SBOM in predicates, "Native archive lacks SBOM")
        image = archive.images[0]
        config = archive.read_json(oci.BLOB_PREFIX + image["config_sha256"])
        oci.require(
            config["config"].get("User") in {"1000", "1000:1000", "appuser", "fcc"},
            "Image must default to non-root",
        )
        archive.unchanged()
        return {
            "archive": archive.archive_identity,
            "config_digest": "sha256:" + image["config_sha256"],
            "manifest_digest": image["descriptor"]["digest"],
            "diff_ids": config["rootfs"]["diff_ids"],
            "attestations": archive.attestations,
        }


def validate_loaded(loaded, checked, arch):
    """A Docker image ID is the config digest, not the OCI manifest digest."""
    oci.require(
        loaded["Id"] == checked["config_digest"], "Loaded config differs from archived image"
    )
    oci.require(
        loaded["Os"] == "linux" and loaded["Architecture"] == arch, "Loaded image platform differs"
    )
    oci.require(
        loaded["RootFS"]["Type"] == "layers" and loaded["RootFS"]["Layers"] == checked["diff_ids"],
        "Loaded rootfs differs from archive",
    )


def smoke(root, archive, product, arch, expected, checked, endpoint):
    """Materialize only the checked host image; retain full OCI attestations."""
    tag = f"native-{product}:run-{expected['run_id']}-attempt-{expected['run_attempt']}-{arch}"
    command(
        [
            "skopeo",
            "--override-os",
            "linux",
            "--override-arch",
            arch,
            "copy",
            "--dest-daemon-host",
            endpoint,
            f"oci-archive:{archive}",
            f"docker-daemon:{tag}",
        ],
        timeout=900,
    )
    docker = ["docker", "--host", endpoint]
    loaded = json.loads(command([*docker, "image", "inspect", tag]))
    oci.require(len(loaded) == 1, "Expected one loaded image")
    validate_loaded(loaded[0], checked, arch)
    # FCC uses its real default CMD/lifespan. RAG starts the real HTTP app
    # with lifespan disabled because offline smoke has no database or models.
    expected_cmd = {"rag": ["energy-rag-api"], "fcc": ["fcc-server"]}[product]
    oci.require(
        loaded[0]["Config"].get("Cmd") == expected_cmd
        and not loaded[0]["Config"].get("Entrypoint"),
        "Image startup command differs",
    )
    name = tag.replace(":", "-")
    launch = [
        *docker,
        "run",
        "--detach",
        "--name",
        name,
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--mount",
        f"type=bind,src={root / 'scripts/native_container_smoke.py'},dst=/tmp/native-smoke.py,readonly",
    ]
    if product == "rag":
        launch += [
            "--read-only",
            "--tmpfs=/tmp:rw,noexec,nosuid,size=32m",
            "--entrypoint=python",
            tag,
            "-m",
            "uvicorn",
            "energy_rag.api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8000",
            "--lifespan",
            "off",
        ]
    else:
        launch += ["--env=VOICE_NOTE_ENABLED=false", tag]
    try:
        command(launch)
        raw = command(
            [
                *docker,
                "exec",
                name,
                "python",
                "/tmp/native-smoke.py",
                product,
                arch,
                expected.get("python_version", expected["version"]),
            ],
            timeout=180,
        )
        result = json.loads(raw.splitlines()[-1])
        oci.require(
            result
            == {
                "product": product,
                "architecture": arch,
                "uid": 1000,
                "scope": SMOKE_SCOPE[product],
                "status": "passed",
            },
            "Native runtime smoke did not pass",
        )
    except (ValueError, subprocess.SubprocessError):
        subprocess.run([*docker, "logs", name], check=False, timeout=30, stdout=sys.stderr)
        raise
    finally:
        subprocess.run(
            [*docker, "rm", "--force", "--volumes", name],
            check=False,
            timeout=30,
            stdout=sys.stderr,
        )
        command([*docker, "image", "rm", tag])
    return result


def materialize_validation_source(root, source, policy):
    """Write the authored base over placeholders when a build has no frozen plan.

    PR validation builds the committed tree, whose declared inputs carry
    placeholders under version_state. The disposable snapshot receives the
    authored number so the installed metadata and smoke identity are real.
    A frozen plan has already stamped the checkout before the snapshot.
    """
    authored = version_state.state_file(policy)
    if authored is None or release_version_adapter.resolve_plan_path(Path(root)).exists():
        return
    # The authored file is also a declared input; it already carries the base.
    filtered = {
        **policy,
        "versioning": {
            **policy["versioning"],
            "files": [item for item in policy["versioning"]["files"] if item["path"] != authored],
        },
    }
    updates = version_state.materialized_inputs(
        source, filtered, version_state.read_authored(source, policy)
    )
    for name, updated in updates.items():
        version_plan._path(source, name).write_bytes(updated)


def build(root, output, product, arch, version, channel):
    """Build one image on matching hosted hardware, without QEMU or registry pushes."""
    expected = binding(root, version, channel)
    config = configuration(root)[PRODUCTS[product]]
    machine, runner_arch = ARCHITECTURES[arch]
    oci.require(
        platform.system() == "Linux" and platform.machine() == machine,
        "Host is not the requested native Linux architecture",
    )
    oci.require(
        os.environ.get("RUNNER_ARCH") == runner_arch and os.environ.get("RUNNER_OS") == "Linux",
        "Runner architecture differs",
    )
    endpoint = os.environ.get("DOCKER_HOST") or command(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
    )
    oci.require(
        endpoint.startswith("unix:///"), "Native builds require a local UNIX Docker endpoint"
    )
    output.mkdir(parents=True, exist_ok=True)
    oci.require(not any(output.iterdir()), "Native output must be empty")
    target = output / "image.oci.tar"
    with TemporaryDirectory(prefix="native-source-") as directory:
        source = Path(directory).resolve()
        names = package.snapshot(root, source)
        if names:
            policy = json.loads((Path(root) / ".release-policy.json").read_text())
            materialize_validation_source(root, source, policy)
        inputs_digest = fingerprint(source, names)
        context, dockerfile = (
            (source / config["context"]).resolve(),
            (source / config["dockerfile"]).resolve(),
        )
        context.relative_to(source)
        dockerfile.relative_to(source)
        started = time.monotonic()
        subprocess.run(
            [
                "docker",
                "--host",
                endpoint,
                "buildx",
                "build",
                "--platform",
                f"linux/{arch}",
                "--provenance=true",
                "--sbom=true",
                # BuildKit derives in-toto subjects from ImageName. This names
                # the local OCI export only; neither --push nor registry output is used.
                "--tag",
                f"energy-native-{product}:{expected['version']}-{expected['revision']}",
                "--label",
                f"org.opencontainers.image.version={expected['version']}",
                "--label",
                f"org.opencontainers.image.revision={expected['revision']}",
                "--file",
                str(dockerfile),
                "--output",
                f"type=oci,dest={target}",
                str(context),
            ],
            check=True,
            timeout=1800,
        )
        build_seconds = time.monotonic() - started
    checked = inspect_archive(target, arch, expected)
    started = time.monotonic()
    runtime = smoke(root, target, product, arch, expected, checked, endpoint)
    oci.require(file_identity(target) == checked["archive"], "Archive changed during smoke")
    receipt = {
        **expected,
        "product": product,
        "architecture": arch,
        "platform": f"linux/{arch}",
        "inputs_sha256": inputs_digest,
        **checked,
        "smoke": runtime,
        "runner": {"os": "Linux", "machine": machine, "arch": runner_arch},
        "tools": {
            "docker": command(["docker", "--version"]),
            "buildx": command(["docker", "buildx", "version"]),
            "skopeo": command(["skopeo", "--version"]),
        },
        "timings": {
            "build_seconds": round(build_seconds, 3),
            "smoke_seconds": round(time.monotonic() - started, 3),
        },
    }
    (output / "receipt.json").write_bytes(oci.canonical(receipt) + b"\n")


def validate_receipt(receipt, expected, product, arch, inputs_digest, checked):
    """Reject stale runs, wrong products, untested inputs or rewritten bytes.

    A failed-only rerun rebuilds only the failed cells, so a surviving cell
    keeps the attempt that produced it. The receipt must belong to this run at
    or before the current attempt; another run or a later attempt cannot match.
    """
    required = {
        **expected,
        "product": product,
        "architecture": arch,
        "platform": f"linux/{arch}",
        "inputs_sha256": inputs_digest,
        **checked,
    }
    produced = receipt.get("run_attempt")
    oci.require(
        all(receipt.get(key) == value for key, value in required.items() if key != "run_attempt"),
        "Native receipt binding differs",
    )
    oci.require(
        isinstance(produced, str)
        and re.fullmatch(r"[1-9][0-9]*", produced) is not None
        and int(produced) <= int(required["run_attempt"]),
        "Native receipt binding differs",
    )
    machine, runner_arch = ARCHITECTURES[arch]
    oci.require(
        receipt.get("runner") == {"os": "Linux", "machine": machine, "arch": runner_arch},
        "Native runner proof differs",
    )
    oci.require(
        receipt.get("smoke")
        == {
            "product": product,
            "architecture": arch,
            "uid": 1000,
            "scope": SMOKE_SCOPE[product],
            "status": "passed",
        },
        "Native smoke proof differs",
    )
    tools = receipt.get("tools", {})
    oci.require(
        set(tools) == {"docker", "buildx", "skopeo"}
        and all(isinstance(value, str) and value for value in tools.values()),
        "Missing native toolchain proof",
    )


def select(inputs, output):
    """Copy each native cell's newest uploaded attempt into flat assembly inputs.

    A failed-only rerun executes only the cells that failed, so the remaining
    uploads stay in an earlier attempt of the same run. Attempts are never
    merged: every cell comes from exactly one complete upload.
    """
    oci.require(
        not inputs.is_symlink() and inputs.is_dir(), "Native uploads must be a regular directory"
    )
    chosen = {}
    for entry in sorted(inputs.iterdir(), key=lambda path: path.name):
        oci.require(
            not entry.is_symlink() and entry.is_dir(), "Native upload must be a regular directory"
        )
        matched = CELL_UPLOAD.fullmatch(entry.name)
        oci.require(matched is not None, f"Unexpected native upload name: {entry.name}")
        oci.require(
            matched["run_attempt"] is None or matched["run_attempt"] == matched["attempt"],
            f"Native upload run attempt differs: {entry.name}",
        )
        cell, attempt = matched["cell"], int(matched["attempt"])
        if cell not in chosen or attempt > chosen[cell][0]:
            chosen[cell] = (attempt, entry)
    oci.require(
        set(chosen) == {f"{product}-{arch}" for product in PRODUCTS for arch in ARCHITECTURES},
        "Native upload inventory differs",
    )
    oci.require(not output.exists(), "Native assembly inputs must not exist")
    output.mkdir(parents=True)
    selected = {}
    for cell, (attempt, source) in sorted(chosen.items()):
        target = output / cell
        target.mkdir()
        for path in sorted(source.iterdir()):
            oci.require(
                not path.is_symlink() and path.is_file(),
                "Native upload must contain regular files",
            )
            shutil.copyfile(path, target / path.name)
        selected[cell] = attempt
    return selected


def assemble(root, inputs, output, version, channel):
    """Assemble the same release assets from exactly four checked native cells."""
    expected = binding(root, version, channel)
    configuration(root)
    oci.require(
        not inputs.is_symlink() and inputs.is_dir(), "Native inputs must be a regular directory"
    )
    cells = {f"{product}-{arch}" for product in PRODUCTS for arch in ARCHITECTURES}
    oci.require({path.name for path in inputs.iterdir()} == cells, "Native cell inventory differs")
    with TemporaryDirectory(prefix="native-assembly-source-") as directory:
        source = Path(directory).resolve()
        names = package.snapshot(root, source)
        if names:
            policy = json.loads((Path(root) / ".release-policy.json").read_text())
            materialize_validation_source(root, source, policy)
        inputs_digest = fingerprint(source, names)
    receipts, archives = {}, {}
    # Validate all cells before creating any candidate output.
    for product in PRODUCTS:
        archives[product] = {}
        for arch in ARCHITECTURES:
            cell = inputs / f"{product}-{arch}"
            oci.require(
                not cell.is_symlink() and cell.is_dir(), "Native cell must be a regular directory"
            )
            oci.require(
                {path.name for path in cell.iterdir()} == {"image.oci.tar", "receipt.json"},
                "Native cell file inventory differs",
            )
            receipt_path = cell / "receipt.json"
            oci.require(
                not receipt_path.is_symlink()
                and receipt_path.is_file()
                and receipt_path.stat().st_size <= 1024 * 1024,
                "Unsafe native receipt",
            )
            receipt = oci.document(receipt_path.read_bytes())
            archive = cell / "image.oci.tar"
            checked = inspect_archive(archive, arch, expected)
            validate_receipt(receipt, expected, product, arch, inputs_digest, checked)
            receipts[f"{product}-{arch}"] = receipt
            archives[product][f"linux/{arch}"] = archive
    package.build_candidate(root, version, channel, output, containers=False)
    assembled = {}
    for product, asset in PRODUCTS.items():
        assembled[product] = oci.merge_archives(
            archives[product], output / asset, expected["version"], expected["revision"]
        )
        for item in assembled[product]["inputs"]:
            arch = item["platform"].split("/")[1]
            oci.require(
                {key: item[key] for key in ("sha256", "size")}
                == receipts[f"{product}-{arch}"]["archive"],
                "Archive changed during assembly",
            )
    (output / "native-build-evidence.json").write_bytes(
        oci.canonical({**expected, "cells": receipts, "assembly": assembled}) + b"\n"
    )
    assets = sorted(path for path in output.iterdir() if path.name != "SHA256SUMS")
    (output / "SHA256SUMS").write_text(
        "".join(f"{file_identity(path)['sha256']}  {path.name}\n" for path in assets)
    )


def main():
    """Expose build and offline assembly to the reusable workflow."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["build", "assemble", "select"])
    parser.add_argument("--version", default="")
    parser.add_argument("--channel", default="")
    parser.add_argument("--product", choices=PRODUCTS)
    parser.add_argument("--arch", choices=ARCHITECTURES)
    parser.add_argument("--inputs", type=Path, default=Path("native-inputs"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    if args.operation == "select":
        select(args.inputs.absolute(), args.output.resolve())
        return
    if not args.version or not args.channel:
        parser.error(f"{args.operation} requires --version and --channel")
    if args.operation == "build":
        if not args.product or not args.arch:
            parser.error("build requires --product and --arch")
        build(root, args.output.resolve(), args.product, args.arch, args.version, args.channel)
    else:
        assemble(root, args.inputs.absolute(), args.output.resolve(), args.version, args.channel)


if __name__ == "__main__":
    main()
