"""Collect the license files of code that pydantic-core and PyYAML bundle without them.

Usage: bundled-licenses.py

pydantic-core is a Rust extension module built with PyO3. Its Linux wheels
link a static build of every Rust crate the extension depends on, but
include only pydantic-core's own license. This reads its version from
requirements.lock, downloads the source release from PyPI and checks its
SHA-256, and walks the Cargo.lock in it from the extension crate along the
dependencies that are linked on Linux. Build dependencies and procedural
macros run only while building and are skipped. Each crate is downloaded
from crates.io and checked against the checksum in Cargo.lock.

The extension module also links the Rust standard library of the rustc
release named in its .comment section. pydantic-core's release profile
strips the symbol table, so the module does not tell which of the
library's crates it has code from; all of them are counted instead. The
rust-src archive of that release, checked against the SHA-256 that Rust
publishes for it, supplies the license files of rust-lang/rust, which are
checked against known checksums, all license files in the library tree,
and the library's Cargo.lock, which is walked from std along the
dependencies that are linked on Linux. The library's own crates are listed
with the licenses they declare, and its dependencies from crates.io are
downloaded and checked against the checksums in its Cargo.lock. Every
standard library source path in the module must lie in one of those crates,
at the commit named in the .comment section.

The musllinux wheels, which the Alpine image installs, also include libgcc_s,
which the Rust code needs for unwinding. Each copy must come from a toolchain
in TOOLCHAIN in scripts/check-libraries.py, and its .comment section must name
the GCC release of the gcc extra artifact in package.yml. The license and
runtime library exception texts are taken from GCC's repository at that
release and checked against known checksums, and SOURCES lists the GCC,
musl-cross-make and rust-musl-cross archives that package.yml attaches to
each release as the library's source.

PyYAML's Linux wheels link a static build of libyaml into their extension
module but include PyYAML's own license only. This reads the PyYAML version
from requirements.lock, checks in PyYAML's source release that libyaml is
still built as a static library, reads the libyaml tag the wheels are built
from in PyYAML's CI workflow at the same tag, checks that the extension
module of each Linux wheel the images install reports that libyaml version,
and checks that the license file in libyaml's release archive matches the
one at that tag in libyaml's repository.

The run stops when a crate has no license files, when its license offers none
of the terms in ALLOWED, when the extension module of a wheel the images
install has code of a crate that the Cargo.lock walks do not account for,
when the wheels were built by several rustc releases, when a wheel includes
a library other than libgcc_s, or when a libgcc_s does not match TOOLCHAIN
and package.yml. Otherwise it writes the license files and a SOURCES file
with the URL and checksum of every archive to licenses/pydantic-core-<version>/
bundled/ and licenses/pyyaml-<version>/bundled/. Run it whenever
requirements.lock changes the version of pydantic-core or PyYAML.
"""

import functools
import hashlib
import importlib.util
import io
import json
import lzma
import pathlib
import posixpath
import re
import shutil
import sys
import tarfile
import textwrap
import tomllib
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent

DIST = "pydantic-core"
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
CRATE_URL = "https://static.crates.io/crates/{name}/{name}-{version}.crate"
LICENSE_FILE = re.compile(r"(LICEN[CS]E|COPYING|COPYRIGHT|NOTICE|UNLICENSE)([-._].*)?", re.I)

# Terms of the license in package.yml. A crate must offer at least one of
# them, and every term of the license of a standard library crate must be
# here; anything else needs a change to package.yml first.
ALLOWED = {
    "Apache-2.0",
    "Apache-2.0 WITH LLVM-exception",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "ISC",
    "MIT",
    "MPL-2.0",
    "Unicode-3.0",
    "Zlib",
}
SPDX_TERM = re.compile(r"[A-Za-z0-9.+-]+(?: WITH [A-Za-z0-9.+-]+)?")

# The wheels installed on Ubuntu and Alpine.
PLATFORMS = (
    r"manylinux\S*_x86_64",
    r"manylinux\S*_aarch64",
    r"musllinux_\d+_\d+_x86_64",
    r"musllinux_\d+_\d+_aarch64",
)

# The Rust targets of those wheels, with the cfg values that Cargo.toml files
# use to pick target-specific dependencies: target_feature holds the features
# each target enables by default, and getrandom_backend is set only by
# RUSTFLAGS that select another backend, which these builds do not pass.
TARGETS = {
    f"{arch}-unknown-linux-{env}": {
        "target_os": {"linux"},
        "target_family": {"unix"},
        "target_vendor": {"unknown"},
        "target_arch": {arch},
        "target_env": {env},
        "target_abi": {""},
        "target_endian": {"little"},
        "target_pointer_width": {"64"},
        "target_has_atomic": {"8", "16", "32", "64", "ptr"} | ({"128"} if arch == "aarch64" else set()),
        "target_feature": {"neon"} if arch == "aarch64" else {"fxsr", "sse", "sse2"},
        "panic": {"unwind"},
        "getrandom_backend": set(),
        "miri": False,
        "unix": True,
        "windows": False,
    }
    for arch in ("x86_64", "aarch64")
    for env in ("gnu", "musl")
}

CFG_TOKEN = re.compile(
    r'(?P<space>\s+)|(?P<ident>[A-Za-z_][A-Za-z0-9_]*)|"(?P<string>[^"]*)"'
    r"|(?P<open>\()|(?P<close>\))|(?P<comma>,)|(?P<equals>=)"
)

# The libgcc_s that maturin copies into the musllinux wheels, named after the
# first 8 hex digits of the original's SHA-256, and the version string in its
# .comment section: "GCC: (<vendor>) <version>".
GCC_LIBRARY = re.compile(r"libgcc_s-([0-9a-f]{8})\.so\.1")
GCC_COMMENT = re.compile(rb"(GCC: \([^)\x00]*\) (\d+\.\d+\.\d+))\x00")
GCC_FILE = "https://gcc.gnu.org/git/?p=gcc.git;a=blob_plain;f={name};hb=refs/tags/releases/gcc-{version}"
# The extra artifacts in package.yml that hold the source of that libgcc_s.
GCC_SOURCES = {"gcc": "GCC", "musl-cross-make": "musl-cross-make", "rust-musl-cross": "rust-musl-cross"}
# COPYING3 (GPL version 3) and COPYING.RUNTIME (GCC Runtime Library Exception
# 3.1) have been the same in every GCC release since 2009. A release with other
# texts stops the run.
GCC_LICENSE_FILES = {
    "COPYING3": "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903",
    "COPYING.RUNTIME": "9d6b43ce4d8de0c878bf16b54d8e7a10d9bd42b75178153e3af6a815bdc90f74",
}

# Panic messages carry the source path of the crate they come from:
# .../registry/src/index.crates.io-<hash>/<name>-<version>/src/...
CRATE_PATH = re.compile(rb"/registry/src/[^/\x00]+/([A-Za-z0-9_-]+?)-(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)/")

# The Rust standard library: the rustc version string in the .comment section
# of an extension module, the source paths of the library's own crates and of
# the crates.io crates it depends on, and the rust-src archive of the release,
# which holds the library's source and Cargo.lock.
RUSTC_COMMENT = re.compile(rb"(rustc version (\d+\.\d+\.\d+) \(([0-9a-f]+) \d{4}-\d{2}-\d{2}\))\x00")
STD_SOURCE_PATH = re.compile(rb"/rustc/([0-9a-f]{40})/library/([A-Za-z0-9_-]+)/")
STD_CRATE_PATH = re.compile(rb"/rust/deps/([A-Za-z0-9_-]+?)-(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)/")
RUST_SOURCE = "https://static.rust-lang.org/dist/rust-src-{version}.tar.xz"
# COPYRIGHT, LICENSE-APACHE and LICENSE-MIT of rust-lang/rust, the same in
# releases 1.96.0 to 1.100.0. A release with other texts stops the run.
RUST_LICENSE_FILES = {
    "COPYRIGHT": "172020dbfd5b53a226dfde77616190a48dcff519b0bc0e6deb91a8450782c4af",
    "LICENSE-APACHE": "62c7a1e35f56406896d7aa7ca52d0cc0d272ac022b5d2796e7d6905db8a3636a",
    "LICENSE-MIT": "b71bd43a069ca0641a9ecfe585ca7b3c53b5cc1608f8b68321168698e28b5ea1",
}

PYYAML_WORKFLOW = "https://raw.githubusercontent.com/yaml/pyyaml/{version}/.github/workflows/ci.yaml"
LIBYAML_REPO = "https://github.com/yaml/libyaml"
LIBYAML_ARCHIVE = "https://github.com/yaml/libyaml/releases/download/{ref}/yaml-{ref}.tar.gz"
LIBYAML_FILE = "https://raw.githubusercontent.com/yaml/libyaml/{ref}/{name}"
LIBYAML_LICENSE_FILES = ["License"]


def libgcc_toolchain():
    """TOOLCHAIN from scripts/check-libraries.py, which the build checks the installed copies against."""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("check_libraries", ROOT / "scripts" / "check-libraries.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.TOOLCHAIN


def gcc_extra_artifacts():
    """{name: (version, url, sha256)} of the GCC_SOURCES entries under extra-artifacts in package.yml."""
    text = (ROOT / "package.yml").read_text()
    found = {}
    for name in GCC_SOURCES:
        match = re.search(rf"^    {re.escape(name)}:\n((?:      \S.*\n)+)", text, re.M)
        fields = dict(re.findall(r"^      ([a-z0-9-]+): (\S+)$", match.group(1), re.M)) if match else {}
        if not {"version", "url", "sha256"} <= fields.keys():
            sys.exit(f"package.yml has no extra artifact {name} with version, url and sha256")
        found[name] = (fields["version"], fields["url"].replace("{version}", fields["version"]), fields["sha256"])
    return found


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "bundled-licenses.py"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read()


def fetch_checked(url, sha256):
    data = fetch(url)
    if hashlib.sha256(data).hexdigest() != sha256:
        sys.exit(f"{url} does not match its SHA-256")
    return data


def locked_version(lock, name):
    match = re.search(rf"^{re.escape(name)}==([^\s;]+)", lock, re.M | re.I)
    if not match:
        sys.exit(f"requirements.lock does not pin {name}")
    return match.group(1)


def pypi_release(name, version):
    """The PyPI JSON of a release and its one source release."""
    release = json.loads(fetch(f"https://pypi.org/pypi/{name}/{version}/json"))
    sdists = [f for f in release["urls"] if f["packagetype"] == "sdist"]
    if len(sdists) != 1:
        sys.exit(f"{name} {version} has {len(sdists)} source releases on PyPI")
    return release, sdists[0]


def platform_wheels(release, stem, python, lock):
    """The wheel of each of PLATFORMS, checked against PyPI and requirements.lock."""
    hashes = set(re.findall(r"sha256:([0-9a-f]{64})", lock))
    version = release["info"]["version"]
    for platform in PLATFORMS:
        pattern = re.compile(rf"{re.escape(stem)}-{re.escape(version)}-{python}-{python}-{platform}\.whl", re.I)
        wheels = [f for f in release["urls"] if pattern.fullmatch(f["filename"])]
        if len(wheels) != 1:
            sys.exit(f"{stem} {version} has {len(wheels)} {python} wheels for {platform}")
        wheel = wheels[0]
        if wheel["digests"]["sha256"] not in hashes:
            sys.exit(f"requirements.lock does not pin {wheel['filename']}")
        data = fetch_checked(wheel["url"], wheel["digests"]["sha256"])
        yield wheel["filename"], zipfile.ZipFile(io.BytesIO(data))


def cfg_matches(expr, target):
    """Evaluate the inside of a Cargo cfg(...) for one of TARGETS."""
    tokens = []
    pos = 0
    while pos < len(expr):
        match = CFG_TOKEN.match(expr, pos)
        if not match:
            sys.exit(f"cannot read cfg({expr})")
        if match.lastgroup != "space":
            tokens.append((match.lastgroup, match.group(match.lastgroup)))
        pos = match.end()
    tokens.append(("end", ""))
    pos = 0

    def take(kind):
        nonlocal pos
        if tokens[pos][0] != kind:
            sys.exit(f"cannot read cfg({expr})")
        pos += 1
        return tokens[pos - 1][1]

    def predicate():
        name = take("ident")
        if name in ("all", "any", "not"):
            take("open")
            values = []
            while tokens[pos][0] != "close":
                values.append(predicate())
                if tokens[pos][0] != "close":
                    take("comma")
            take("close")
            if name == "all":
                return all(values)
            if name == "any":
                return any(values)
            if len(values) != 1:
                sys.exit(f"cannot read cfg({expr})")
            return not values[0]
        if name not in target:
            sys.exit(f"cfg({expr}) uses {name}, which TARGETS does not define")
        if tokens[pos][0] == "equals":
            take("equals")
            return take("string") in target[name]
        return target[name] is True

    result = predicate()
    take("end")
    return result


def linked_dependencies(manifest):
    """Names of the crate's dependencies that are linked on any of TARGETS."""
    names = set()

    def add(table):
        for key, spec in (table or {}).items():
            names.add(spec.get("package", key) if isinstance(spec, dict) else key)

    add(manifest.get("dependencies"))
    for spec, table in manifest.get("target", {}).items():
        if spec.startswith("cfg(") and spec.endswith(")"):
            used = any(cfg_matches(spec[4:-1], target) for target in TARGETS.values())
        else:
            used = spec in TARGETS
        if used:
            add(table.get("dependencies"))
    return names


def lock_resolver(where, lock):
    """A function that finds the Cargo.lock package of a dependency entry."""
    packages = {}
    for package in lock["package"]:
        packages.setdefault(package["name"], []).append(package)

    def resolve(entry):
        # A Cargo.lock dependency is "name", or "name version" when several versions are locked.
        name, _, rest = entry.partition(" ")
        candidates = packages.get(name, [])
        if rest:
            candidates = [p for p in candidates if p["version"] == rest.split(" ")[0]]
        if len(candidates) != 1:
            sys.exit(f"{where}: cannot resolve the Cargo.lock dependency {entry!r}")
        return candidates[0]

    return resolve


def dependency_path(manifest, name):
    """The path that a manifest gives for its path dependency on a crate, or None."""
    tables = [manifest.get("dependencies")] + [table.get("dependencies") for table in manifest.get("target", {}).values()]
    for table in tables:
        for key, spec in (table or {}).items():
            if isinstance(spec, dict) and spec.get("package", key) == name and "path" in spec:
                return spec["path"]
    return None


def tar_files(tar):
    return {m.name for m in tar.getmembers() if m.isfile()}


def tar_reader(tar, where):
    """A function that returns the content of a file in the archive, or stops the run."""

    def read(name):
        try:
            member = tar.getmember(name)
        except KeyError:
            member = None
        if member is None or not member.isfile():
            sys.exit(f"{where} does not contain {name}")
        return tar.extractfile(member).read()

    return read


def read_crate(name, version, checksum):
    """Download a crate and return its manifest and license files."""
    url = CRATE_URL.format(name=name, version=version)
    prefix = f"{name}-{version}/"
    with tarfile.open(fileobj=io.BytesIO(fetch_checked(url, checksum))) as tar:
        manifest = tomllib.loads(tar.extractfile(f"{prefix}Cargo.toml").read().decode())
        paths = {
            m.name
            for m in tar.getmembers()
            if m.isfile() and m.name.count("/") == 1 and LICENSE_FILE.fullmatch(m.name[len(prefix):])
        }
        license_file = manifest["package"].get("license-file")
        if license_file:
            parts = pathlib.PurePosixPath(license_file).parts
            if not parts or parts[0] == "/" or ".." in parts:
                sys.exit(f"{url} names the license file {license_file!r}, outside the crate")
            paths.add(prefix + license_file)
        files = {}
        for path in sorted(paths):
            try:
                files[path[len(prefix):]] = tar.extractfile(path).read()
            except KeyError:
                sys.exit(f"{url} does not contain {path}")
    return url, manifest, files


def declared_license(where, manifest, files):
    if not files:
        sys.exit(f"{where} contains no license file")
    license = manifest["package"].get("license")
    if not isinstance(license, str) or not license:
        sys.exit(f"{where} declares no SPDX license")
    return license


def is_proc_macro(manifest):
    lib = manifest.get("lib", {})
    return bool(lib.get("proc-macro") or lib.get("proc_macro"))


def walk(sdist):
    """The crates linked into the extension module, {(name, version): (license, files, url, sha256)}."""
    with tarfile.open(fileobj=io.BytesIO(sdist)) as tar:
        top = tar.getnames()[0].split("/")[0]
        try:
            manifest = tomllib.loads(tar.extractfile(f"{top}/Cargo.toml").read().decode())
            lock = tomllib.loads(tar.extractfile(f"{top}/Cargo.lock").read().decode())
        except KeyError:
            sys.exit(f"the {DIST} source release has no Cargo.toml and Cargo.lock at its top level")
    resolve = lock_resolver(DIST, lock)
    root = resolve(manifest["package"]["name"])
    if "source" in root:
        sys.exit(f"{DIST}: {root['name']} in Cargo.lock is not the crate of the source release")
    crates = {}
    seen = {(root["name"], root["version"])}
    queue = [(root, manifest)]
    while queue:
        package, manifest = queue.pop()
        linked = linked_dependencies(manifest)
        for entry in package.get("dependencies", []):
            dep = resolve(entry)
            key = (dep["name"], dep["version"])
            if dep["name"] not in linked or key in seen:
                continue
            seen.add(key)
            if dep.get("source") != REGISTRY or "checksum" not in dep:
                sys.exit(f"{DIST}: {dep['name']} {dep['version']} does not come from crates.io")
            url, dep_manifest, files = read_crate(dep["name"], dep["version"], dep["checksum"])
            if is_proc_macro(dep_manifest):
                continue
            crates[key] = (declared_license(url, dep_manifest, files), files, url, dep["checksum"])
            queue.append((dep, dep_manifest))
    return root, crates


def check_terms(crates):
    for (name, version), (license, *_) in sorted(crates.items()):
        if "(" in license or " AND " in license:
            sys.exit(f"{name} {version} is licensed under {license}, which this script cannot check")
        if not {term.strip() for term in re.split(r" OR |/", license)} & ALLOWED:
            sys.exit(f"{name} {version} is licensed under {license}, which offers no term in ALLOWED")


def check_wheels(release, python, crates, lock, toolchain):
    """Check the pydantic-core wheels the images install.

    Return the GCC version strings and the paths of the libgcc_s they
    include, the rustc version string of their extension modules, and the
    standard library source paths in those modules.
    """
    gcc = set()
    gcc_paths = set()
    rustc = set()
    std_paths = set()
    std_crate_paths = set()
    for filename, archive in platform_wheels(release, DIST.replace("-", "_"), python, lock):
        libraries = [n for n in archive.namelist() if n.split("/")[0].endswith(".libs") and not n.endswith("/")]
        modules = [n for n in archive.namelist() if n.endswith(".so") and n not in libraries]
        if len(modules) != 1:
            sys.exit(f"{filename} has {len(modules)} extension modules")
        binary = archive.read(modules[0])
        for library in libraries:
            match = GCC_LIBRARY.fullmatch(library.split("/", 1)[1])
            if not match:
                sys.exit(f"{filename} includes {library}, which this script does not know")
            if match.group(1) not in toolchain:
                sys.exit(
                    f"{filename} includes {library}, which is not from a toolchain in TOOLCHAIN "
                    "in scripts/check-libraries.py: find the image that built the wheel, and update "
                    "TOOLCHAIN and the GCC sources in package.yml"
                )
            gcc_paths.add(f"{library} ({toolchain[match.group(1)]})")
            found = set(GCC_COMMENT.findall(archive.read(library)))
            if len(found) != 1:
                sys.exit(f"{filename}: cannot tell the GCC release of {library}")
            gcc |= {(comment.decode(), gcc_version.decode()) for comment, gcc_version in found}
        found = {(m.group(1).decode(), m.group(2).decode()) for m in CRATE_PATH.finditer(binary)}
        if not found:
            sys.exit(f"{filename} names no Rust crate")
        unknown = sorted(found - set(crates))
        if unknown:
            names = ", ".join(f"{n} {v}" for n, v in unknown)
            sys.exit(f"{filename} links {names}, which the Cargo.lock walk did not find")
        releases = {
            (comment.decode(), number.decode(), commit.decode())
            for comment, number, commit in RUSTC_COMMENT.findall(binary)
        }
        if len(releases) != 1:
            sys.exit(f"{filename}: cannot tell the rustc release of {modules[0]}")
        rustc |= releases
        std_paths |= {(m.group(1).decode(), m.group(2).decode()) for m in STD_SOURCE_PATH.finditer(binary)}
        std_crate_paths |= {(m.group(1).decode(), m.group(2).decode()) for m in STD_CRATE_PATH.finditer(binary)}
    if len(gcc) > 1:
        sys.exit(f"the {DIST} wheels include libgcc_s from several GCC builds: {sorted(gcc)}")
    if len(rustc) != 1:
        sys.exit(f"the {DIST} wheels were built by several rustc releases: {sorted(rustc)}")
    if not std_paths:
        sys.exit(f"the {DIST} extension modules name no source path of the Rust standard library")
    return gcc, sorted(gcc_paths), rustc.pop(), std_paths, std_crate_paths


@functools.cache
def rust_source(version):
    """The URL, SHA-256 and uncompressed content of the rust-src archive of a release."""
    url = RUST_SOURCE.format(version=version)
    archive = url.rpartition("/")[2]
    sums = fetch(f"{url}.sha256").decode()
    match = re.search(rf"^([0-9a-f]{{64}})  {re.escape(archive)}$", sums, re.M)
    if not match:
        sys.exit(f"{archive}.sha256 does not list {archive}")
    return url, match.group(1), lzma.decompress(fetch_checked(url, match.group(1)))


def rust_std(rustc, std_paths, std_crate_paths):
    """The Rust standard library of a release: the license files in its rust-src
    archive, the archive's URL and SHA-256, the licenses of its own crates that
    std links on Linux, and the crates.io crates among those."""
    _, version, commit = rustc
    url, sha256, data = rust_source(version)
    archive = url.rpartition("/")[2]
    top = f"rust-src-{version}/"
    library = f"{top}rust-src/lib/rustlib/src/rust/library/"
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        read = tar_reader(tar, archive)
        files = {}
        for name, expected in RUST_LICENSE_FILES.items():
            text = read(top + name)
            if hashlib.sha256(text).hexdigest() != expected:
                sys.exit(f"{name} in {archive} differs from the text in RUST_LICENSE_FILES")
            files[name] = text
        # Newer archives also vendor the crates.io dependencies; those are
        # taken from crates.io below, like the rest.
        manifests = {}
        for name in sorted(tar_files(tar)):
            path = name[len(library):]
            if not name.startswith(library) or path.startswith("vendor/"):
                continue
            if ".." in pathlib.PurePosixPath(path).parts:
                sys.exit(f"{archive} contains {name}, outside the library tree")
            if LICENSE_FILE.fullmatch(path.rpartition("/")[2]):
                files[f"library/{path}"] = read(name)
            elif path.endswith("Cargo.toml"):
                manifest = tomllib.loads(read(name).decode())
                if "package" in manifest:
                    manifests[posixpath.dirname(path)] = manifest
        workspace = tomllib.loads(read(f"{library}Cargo.toml").decode())
        lock = tomllib.loads(read(f"{library}Cargo.lock").decode())

    def library_directory(name, parent, parent_directory):
        """The directory of an in-tree crate: the path its dependent gives, the
        workspace's crates.io patch, or the only manifest with that name."""
        path = dependency_path(parent, name) if parent_directory is not None else None
        if path is not None:
            return posixpath.normpath(posixpath.join(parent_directory, path))
        patch = workspace.get("patch", {}).get("crates-io", {}).get(name, {})
        if "path" in patch:
            return posixpath.normpath(patch["path"])
        found = [d for d, m in manifests.items() if m["package"]["name"] == name]
        if len(found) != 1:
            sys.exit(f"{archive}: cannot tell which of {len(found)} manifests is the standard library crate {name}")
        return found[0]

    resolve = lock_resolver(f"the Rust {version} standard library", lock)
    std_crates = {}
    std_dirs = set()
    crates = {}
    seen = set()
    queue = [(resolve("std"), None, None)]
    while queue:
        package, parent, parent_directory = queue.pop()
        key = (package["name"], package["version"])
        if key in seen:
            continue
        seen.add(key)
        directory = None
        if "source" not in package:
            directory = library_directory(package["name"], parent, parent_directory)
            manifest = manifests.get(directory)
            if manifest is None or manifest["package"]["name"] != package["name"]:
                sys.exit(f"{archive}: library/{directory} does not hold the standard library crate {package['name']}")
            license = manifest["package"].get("license")
            if not isinstance(license, str) or not license:
                sys.exit(f"{archive}: cannot tell the license of the standard library crate {package['name']}")
            std_crates[package["name"]] = license
            std_dirs.add(directory.split("/")[0])
        elif package["source"] == REGISTRY and "checksum" in package:
            crate_url, manifest, texts = read_crate(package["name"], package["version"], package["checksum"])
            if is_proc_macro(manifest):
                continue
            crates[key] = (declared_license(crate_url, manifest, texts), texts, crate_url, package["checksum"])
        else:
            sys.exit(f"the Rust {version} standard library depends on {package['name']}, which is not from crates.io")
        linked = linked_dependencies(manifest)
        queue += [
            (dep, manifest, directory) for dep in map(resolve, package.get("dependencies", [])) if dep["name"] in linked
        ]

    for path_commit, directory in sorted(std_paths):
        if not path_commit.startswith(commit):
            sys.exit(f"the {DIST} modules have standard library code from commit {path_commit}, not {commit}")
        if directory not in std_dirs:
            sys.exit(f"the {DIST} modules have code from library/{directory}, which std does not link")
    unknown = sorted(std_crate_paths - set(crates))
    if unknown:
        names = ", ".join(f"{n} {v}" for n, v in unknown)
        sys.exit(f"the {DIST} modules have code of {names}, which the Rust {version} standard library does not link")
    for name, license in sorted(std_crates.items()):
        terms = set(SPDX_TERM.findall(license)) - {"AND", "OR"}
        if not terms or terms - ALLOWED:
            sys.exit(f"the standard library crate {name} is licensed under {license}, with terms not in ALLOWED")
    check_terms(crates)
    return files, url, sha256, std_crates, crates


def gcc_license_texts(version):
    """The license texts of GCC's runtime library at a release."""
    return {
        name: fetch_checked(GCC_FILE.format(name=name, version=version), sha256)
        for name, sha256 in GCC_LICENSE_FILES.items()
    }


def pydantic_core_files(lock, python, toolchain, gcc_extras):
    version = locked_version(lock, DIST)
    release, sdist = pypi_release(DIST, version)
    root, crates = walk(fetch_checked(sdist["url"], sdist["digests"]["sha256"]))
    check_terms(crates)
    gcc, gcc_paths, rustc, std_paths, std_crate_paths = check_wheels(release, python, crates, lock, toolchain)
    rust_files, rust_url, rust_sha256, std_crates, std_deps = rust_std(rustc, std_paths, std_crate_paths)

    intro = (
        f"{DIST} {version} is a Rust extension module built with PyO3. Its Linux "
        "wheels link a static build of the Rust crates below but include only "
        f"{DIST}'s own license. The crates are the dependencies of the extension "
        f"crate {root['name']} in the Cargo.lock of the source release that are "
        "linked on Linux; build dependencies and procedural macros run only while "
        "building and are left out. Each directory holds the license files from the "
        "crate's archive on crates.io, and the license after each crate is the one "
        "it declares."
    )
    sources = [textwrap.fill(intro, 76, break_on_hyphens=False), ""]
    files = {}
    for (name, crate_version), (_, texts, *_) in crates.items():
        files.update({f"{name}-{crate_version}/{file_name}": text for file_name, text in texts.items()})
    entries = [f"{DIST} {version}", f"  {sdist['url']}", f"  sha256:{sdist['digests']['sha256']}"]
    for (name, crate_version), (license, _, url, sha256) in sorted(crates.items()):
        entries += [f"{name} {crate_version} ({license})", f"  {url}", f"  sha256:{sha256}"]

    comment, rust_version, _ = rustc
    directory = f"rust-std-{rust_version}"
    intro = (
        "The extension module also links the Rust standard library. Its .comment "
        f"section reads \"{comment}\". The Rust entry below is the rust-src archive "
        "of that release, with the SHA-256 from its .sha256 file, and the "
        f"{directory} directory holds the license files of rust-lang/rust and every "
        f"license file in the archive's library tree. {DIST}'s release build strips "
        "the module's symbol table, so the crates it has code from cannot be told "
        "apart: under the Rust entry are all of the standard library's own crates "
        "that std links on Linux, following the library's Cargo.lock, with the "
        "licenses they declare. The crates after it are the standard library's "
        "dependencies from crates.io that std links on Linux, checked against the "
        f"checksums in that Cargo.lock; their license files are in {directory} as well."
    )
    sources += [textwrap.fill(intro, 76, break_on_hyphens=False), ""]
    files.update({f"{directory}/{path}": text for path, text in rust_files.items()})
    entries += [f"Rust {rust_version} standard library", f"  {rust_url}", f"  sha256:{rust_sha256}"]
    entries += [f"  {name} ({license})" for name, license in sorted(std_crates.items())]
    for (name, crate_version), (license, texts, url, sha256) in sorted(std_deps.items()):
        files.update({f"{directory}/{name}-{crate_version}/{file_name}": text for file_name, text in texts.items()})
        entries += [f"{name} {crate_version} ({license})", f"  {url}", f"  sha256:{sha256}"]

    if not gcc:
        sys.exit(f"no {DIST} wheel includes libgcc_s: review the GCC entries and license in package.yml")
    for comment, gcc_version in sorted(gcc):
        attached = gcc_extras["gcc"][0]
        if gcc_version != attached:
            sys.exit(f"the {DIST} wheels include libgcc_s from GCC {gcc_version}, but package.yml has GCC {attached}")
        intro = (
            "The musllinux wheels, which the Alpine image installs, also include libgcc_s, "
            f"which the Rust code needs for unwinding: {' and '.join(gcc_paths)}. It is "
            "licensed under GPL-3.0-or-later with the GCC Runtime Library Exception 3.1, "
            "and both texts are in the libgcc directory, taken from GCC's repository at "
            f"release {gcc_version}. Its .comment section reads \"{comment}\". maturin "
            "copied it from the ghcr.io/rust-cross/rust-musl-cross image that built the "
            "wheel, and the hex digits in its name are the start of the original's "
            "SHA-256: the libgcc_s.so.1 of the images that rust-musl-cross built from "
            "the commit below. Those images build GCC with musl-cross-make, which "
            "applies its own patches to GCC, and with the config.mak of rust-musl-cross. "
            "The last three entries below are the corresponding source of the library: "
            "the GCC release, and the two repositories at the commits used. They are "
            "attached to the GitHub release of each version of the image, which the "
            "last line of the image's source file links to."
        )
        sources += [textwrap.fill(intro, 76, break_on_hyphens=False), ""]
        files.update({f"libgcc/{file_name}": text for file_name, text in gcc_license_texts(gcc_version).items()})
        for name, label in GCC_SOURCES.items():
            extra_version, url, sha256 = gcc_extras[name]
            license = " (GPL-3.0-or-later WITH GCC-exception-3.1)" if name == "gcc" else ""
            entries += [f"{label} {extra_version}{license}", f"  {url}", f"  sha256:{sha256}"]

    files["SOURCES"] = ("\n".join(sources + entries) + "\n").encode()
    return version, files


def workflow_default(text, variable):
    """The fallback value of `VARIABLE: ${{ inputs.x || 'value' }}` in the workflow's env."""
    match = re.search(rf"^\s*{variable}:.*\|\|\s*'([^']+)'", text, re.M)
    if not match:
        sys.exit(f"PyYAML's CI workflow does not set {variable}")
    return match.group(1)


def pyyaml_files(lock, python):
    pyyaml = locked_version(lock, "pyyaml")
    release, sdist = pypi_release("PyYAML", pyyaml)
    with tarfile.open(fileobj=io.BytesIO(fetch_checked(sdist["url"], sdist["digests"]["sha256"]))) as tar:
        script = tar_reader(tar, sdist["url"])(f"pyyaml-{pyyaml}/packaging/build/libyaml.sh").decode()
    if "--enable-shared=no" not in script:
        sys.exit(f"PyYAML {pyyaml} packaging/build/libyaml.sh no longer builds a static libyaml")

    workflow = fetch(PYYAML_WORKFLOW.format(version=pyyaml)).decode()
    repo = workflow_default(workflow, "LIBYAML_REPO")
    if repo != LIBYAML_REPO:
        sys.exit(f"PyYAML {pyyaml} builds libyaml from {repo}, not {LIBYAML_REPO}")
    ref = workflow_default(workflow, "LIBYAML_REF")
    if not re.fullmatch(r"\d+\.\d+\.\d+", ref):
        sys.exit(f"PyYAML {pyyaml} builds libyaml at {ref!r}, which is not a release tag")

    # libyaml's yaml_get_version_string() returns this string, so every
    # extension module linked with that release contains it.
    marker = re.compile(rb"(?<![0-9.])" + re.escape(ref.encode()) + rb"\x00")
    for filename, wheel in platform_wheels(release, "pyyaml", python, lock):
        modules = [n for n in wheel.namelist() if re.fullmatch(r"yaml/_yaml\.[^/]*\.so", n)]
        if len(modules) != 1 or not marker.search(wheel.read(modules[0])):
            sys.exit(f"{filename} does not contain libyaml {ref}")

    url = LIBYAML_ARCHIVE.format(ref=ref)
    data = fetch(url)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        read = tar_reader(tar, url)
        texts = {name: read(f"yaml-{ref}/{name}") for name in LIBYAML_LICENSE_FILES}
    # The release archive has no published checksum, so compare its license
    # files with the ones at the tag the wheels are built from.
    for name, text in texts.items():
        if fetch(LIBYAML_FILE.format(ref=ref, name=name)) != text:
            sys.exit(f"{name} in {url} differs from {name} at libyaml tag {ref}")

    intro = (
        f"PyYAML {pyyaml} links a static build of libyaml into its extension module "
        "yaml._yaml. Its Linux wheels are built by PyYAML's CI workflow, which checks "
        f"out {LIBYAML_REPO} at the tag {ref} and configures it with "
        "--enable-shared=no (packaging/build/libyaml.sh in the PyYAML source release). "
        "The archive below is libyaml's release of that tag. libyaml is licensed under "
        "the MIT license; its license file is in the libyaml directory."
    )
    sources = [textwrap.fill(intro, 76), "", f"PyYAML {pyyaml}", f"  {sdist['url']}"]
    sources.append(f"  sha256:{sdist['digests']['sha256']}")
    sources += [f"libyaml {ref}", f"  {url}", f"  sha256:{hashlib.sha256(data).hexdigest()}"]

    files = {f"libyaml/{name}": text for name, text in texts.items()}
    files["SOURCES"] = ("\n".join(sources) + "\n").encode()
    return pyyaml, files


def main():
    lock = (ROOT / "requirements.lock").read_text()
    match = re.search(r"--python-version 3\.(\d+)", lock)
    if not match:
        sys.exit("requirements.lock does not name the Python version it resolves for")
    python = f"cp3{match.group(1)}"
    collected = {
        DIST: pydantic_core_files(lock, python, libgcc_toolchain(), gcc_extra_artifacts()),
        "pyyaml": pyyaml_files(lock, python),
    }

    base = ROOT / "licenses"
    for dist, (version, files) in collected.items():
        for old in base.glob(f"{dist}-[0-9]*"):
            shutil.rmtree(old)
        out = base / f"{dist}-{version}" / "bundled"
        for path, text in sorted(files.items()):
            (out / path).parent.mkdir(parents=True, exist_ok=True)
            (out / path).write_bytes(text)
        print(f"wrote {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
