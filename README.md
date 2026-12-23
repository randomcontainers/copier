# Copier

Container images with [Copier](https://github.com/copier-org/copier), which generates projects from templates and updates them when the template changes. A template is a directory or a Git repository with a `copier.yml` that lists the questions to ask, and files whose names and contents are Jinja templates. Copier is installed from PyPI into a virtual environment on Ubuntu or Alpine, together with git, which it uses to fetch templates and to update projects. The default image adds the OpenSSH client, for templates in Git repositories reached over SSH. The images are rebuilt when Copier publishes a release and when the base image changes, for `linux/amd64` and `linux/arm64`.

This is an unofficial build, not affiliated with or endorsed by the Copier project. Report problems with the image in this repository and problems with Copier itself in the [Copier issue tracker](https://github.com/copier-org/copier/issues).

## Quick start

Generate a project in `my-project` from a template on GitHub, answering its questions in the terminal:

```sh
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/work" \
  ghcr.io/randomcontainers/copier copy gh:<owner>/<template> my-project
```

`gh:<owner>/<template>` is short for `https://github.com/<owner>/<template>.git`, and `gl:` does the same for GitLab. Any other Git URL works too, and so does a template directory under `/work`. Copier uses the tag of the template's repository with the highest version, leaving out prereleases unless you pass `--prereleases`, or `HEAD` when it has no tags; `--vcs-ref` (`-r`) selects another tag, branch or commit. Templates that support updates also write your answers to `.copier-answers.yml` in the project.

Without a terminal, for example in CI, pass the answers with `--data` (`-d`) or `--data-file`, and `--defaults` to take the default of every question you do not answer:

```sh
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/work" \
  ghcr.io/randomcontainers/copier copy --defaults --data project_name=demo --data-file answers.yml \
  gh:<owner>/<template> my-project
```

`--pretend` (`-n`) lists the files Copier would create without writing any.

## Updating a project

`copier update` brings a project to the newest version of its template. It reads the template's URL and version from `.copier-answers.yml`, renders the old and the new version, and applies the difference to the project, keeping your own changes. The project must be a Git repository with no uncommitted changes, and the template must be in Git. Run it in the project's directory:

```sh
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/work" ghcr.io/randomcontainers/copier update
```

Copier asks the questions again with your previous answers as defaults; `--defaults` keeps them without asking. Where a template change and your change touch the same lines, it writes conflict markers into the file, or `.rej` files with `--conflict rej`. It does not commit, so review the result with `git diff`. `copier check-update` reports whether a newer version exists; with `--quiet` it prints nothing and exits with 2 when there is one, and `--output-format json` prints the two versions as JSON.

`GIT_CONFIG_SYSTEM` points git at `/usr/local/etc/gitconfig`, which adds `/work` and `/work/*` to `safe.directory`, so git works in a project or template repository mounted at `/work` or below it whatever UID owns it. A repository mounted elsewhere must be owned by the user the container runs as. Pass `-e GIT_CONFIG_NOSYSTEM=1` to turn the setting off. git does not read `/etc/gitconfig`; for other system settings, mount a file at `/usr/local/etc/gitconfig` that keeps the two `safe.directory` lines, or use `GIT_CONFIG_GLOBAL`.

## Tasks, migrations and trust

A template can run commands after it is copied (`_tasks`), run migrations during an update, and load Jinja extensions. Copier refuses such a template with exit code 4 unless you pass `--trust`, or `--skip-tasks` when tasks are the only reason. The commands run inside the container, so they can use only what the image has: `sh`, git and the distro's `python3`, which cannot import Copier's packages. Jinja extensions that come from other Python packages, such as copier-templates-extensions, must be installed into Copier's virtual environment (see [Extending the slim image](#extending-the-slim-image)).

Copier's settings file can list trusted templates under `trust` (an entry that ends with `/` trusts every template below it) and answers under `defaults`. Mount the file and name it in `COPIER_SETTINGS_PATH`:

```sh
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/work" \
  -v "$PWD/settings.yml:/settings.yml:ro" -e COPIER_SETTINGS_PATH=/settings.yml \
  ghcr.io/randomcontainers/copier copy gh:<owner>/<template> my-project
```

## Templates over SSH

The default image has the OpenSSH client, and git uses it for URLs such as `git@github.com:<owner>/<template>.git` and `ssh://`. Pass your ssh-agent, and a `known_hosts` file through `GIT_SSH_COMMAND`, because ssh does not find your `~/.ssh` in the container:

```sh
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/work" \
  -v "$SSH_AUTH_SOCK:/agent.sock" -e SSH_AUTH_SOCK=/agent.sock \
  -v "$HOME/.ssh/known_hosts:/known_hosts:ro" -e GIT_SSH_COMMAND='ssh -o UserKnownHostsFile=/known_hosts' \
  ghcr.io/randomcontainers/copier copy git@github.com:<owner>/<template>.git my-project
```

On Docker Desktop, mount `/run/host-services/ssh-auth.sock` instead of `$SSH_AUTH_SOCK`. To use a key file instead of the agent, mount it and add `-i <path in the container>` to `GIT_SSH_COMMAND`. `ssh` works for any UID given with `--user`; [randomcontainers/openssh-client](https://github.com/randomcontainers/openssh-client) explains how.

## Network and the cache

Copier needs the network only to fetch templates. A template given as a URL is cloned once into a bare mirror under `/cache/copier/git/` and refreshed from the remote on later runs, but `/cache` is removed with the container. To keep the mirrors between runs, put `/cache` in a volume:

```sh
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/work" -v copier-cache:/cache \
  ghcr.io/randomcontainers/copier copy gh:<owner>/<template> my-project
```

git checks HTTPS certificates against the distro's CA store. Behind a proxy that re-signs HTTPS with a company CA, add that CA to the store in an image built on `slim`.

## What is in the image

- `copier` in `/usr/local/bin`, linked from a virtual environment in `/usr/local/lib/copier` that uses the distro's `python3`.
- Its dependencies, installed from `requirements.lock`: Jinja2 and jinja2-ansible-filters, which render the templates, pydantic, questionary and prompt-toolkit for the questions, plumbum, dunamai, packaging, PyYAML, pathspec and a few smaller packages.
- pip, which stays in the virtual environment.
- git from the distro, with the system configuration in `/usr/local/etc/gitconfig` described above. On Ubuntu it brings Perl with it.
- On Alpine, the `libgcc_s` that the musl wheel of pydantic-core carries in `pydantic_core.libs`. On Ubuntu, pydantic-core uses the distro's `libgcc-s1`.
- In the default image, the OpenSSH client (`ssh`, `scp`, `ssh-add`, `ssh-agent`, `ssh-keygen` and the other client programs) in `/usr/local`, from [randomcontainers/openssh-client](https://github.com/randomcontainers/openssh-client).

## Default or slim

Use the default image (`latest`) for general work: it can fetch templates over HTTPS and over SSH. `slim` has Copier and git without the OpenSSH client, which is enough for templates over HTTPS and in local directories. Use it as the base for your own image.

The default image is also published as `ghcr.io/randomcontainers/copier-openssh-client`, built in the [copier-openssh-client](https://github.com/randomcontainers/copier-openssh-client) repository with the same contents and a different digest.

## Tags

`<version>` is a Copier release such as `9.19.1`. `<minor>` and `<major>` are its shorter forms, `9.19` and `9`, and follow the newest release in that series. Only the newest release is built, so `<minor>` stops moving when the next minor release comes out.

| Default (with the OpenSSH client) | Slim | Base |
|---|---|---|
| `latest`, `<version>`, `<minor>`, `<major>` | `slim`, `<version>-slim`, `<minor>-slim`, `<major>-slim` | Ubuntu |
| `ubuntu`, `<version>-ubuntu`, `<minor>-ubuntu`, `<major>-ubuntu` | `slim-ubuntu`, `<version>-slim-ubuntu`, `<minor>-slim-ubuntu`, `<major>-slim-ubuntu` | Ubuntu |
| `<version>-ubuntu26.04` | `<version>-slim-ubuntu26.04` | Ubuntu 26.04 |
| `alpine`, `<version>-alpine`, `<minor>-alpine`, `<major>-alpine` | `slim-alpine`, `<version>-slim-alpine`, `<minor>-slim-alpine`, `<major>-slim-alpine` | Alpine |
| `<version>-alpine3.24` | `<version>-slim-alpine3.24` | Alpine 3.24 |

The images are currently built on Ubuntu 26.04 and Alpine 3.24. Tags without a distro version move to the next distro release when the project does; tags ending in `ubuntu26.04` or `alpine3.24` stay on that release and are no longer rebuilt once the project moves to the next one. Every tag of the current Copier version, including the exact version, is rebuilt in place (see [Updates](#updates)), so pin a digest when you need the same bytes every time.

## Platforms

`linux/amd64` and `linux/arm64`, for both Ubuntu and Alpine. Both are built natively on GitHub-hosted runners, without emulation. The same `requirements.lock` is installed on all four combinations of distro and architecture. Copier and most of its dependencies are pure Python; pydantic-core, PyYAML, MarkupSafe and wcwidth come as glibc (`manylinux`) wheels on Ubuntu and musl (`musllinux`) wheels on Alpine.

## Files and permissions

The working directory is `/work`. The image runs as UID 1000, and any other UID works too: `HOME` is then `/`, and caches go to `/cache`, which anyone can write to. Copier writes the project with the UID it runs as, so run it as your own user:

| Runtime | Flag |
|---|---|
| Docker on Linux (rootful), GitHub Actions | `--user "$(id -u):$(id -g)"` |
| Rootless Podman | `--userns=keep-id` |
| Rootless Docker | `--user 0:0` (root in the container is your user on the host) |
| Docker Desktop on macOS or Windows | none, file ownership is mapped for you |

The template and the project must both be under `/work`, or in other mounted directories, because Copier sees only the container's file system.

## Extending the slim image

Use a `slim` tag as the base for your own image. `slim`, `slim-ubuntu` and `slim-alpine` follow new Copier releases and are rebuilt when its locked Python dependencies or the distro change. Copier runs from a virtual environment in `/usr/local/lib/copier`; the `python3` on `PATH` is the distro's interpreter and cannot import Copier. This adds the Jinja extensions of copier-templates-extensions to that environment:

```dockerfile
FROM ghcr.io/randomcontainers/copier:slim-ubuntu@sha256:...
USER root
RUN /usr/local/lib/copier/bin/pip install --no-cache-dir copier-templates-extensions
USER 1000:1000
```

The same works on `slim-alpine`. For tools that template tasks run, install distro packages as root with `apt-get install` or `apk add --no-cache`. The distro packages Copier needs are listed in `/usr/local/share/randomcontainers/copier/runtime-deps`. The entrypoint is `["tini", "--", "copier"]`; set your own `ENTRYPOINT` if your image runs a script. To pick up new Copier releases and base image fixes, let Dependabot or Renovate update the digest in your `FROM` line.

## Verifying

Each image has a build provenance attestation from this repository's GitHub Actions run, signed by the shared build workflow in `randomcontainers/ci`:

```sh
gh attestation verify oci://ghcr.io/randomcontainers/copier:latest \
  --repo randomcontainers/copier --signer-repo randomcontainers/ci
```

Each image also has a keyless cosign signature from the same workflow, for admission controllers that check cosign signatures:

```sh
cosign verify ghcr.io/randomcontainers/copier:latest \
  --certificate-identity https://github.com/randomcontainers/ci/.github/workflows/build.yml@refs/tags/v1 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-github-workflow-repository randomcontainers/copier
```

Images from `ghcr.io/randomcontainers/copier-openssh-client` are built in [randomcontainers/copier-openssh-client](https://github.com/randomcontainers/copier-openssh-client), so use `randomcontainers/copier-openssh-client` in `--repo` and `--certificate-github-workflow-repository`.

Each platform image also carries an SPDX SBOM that lists the distro and Python packages in it with their versions:

```sh
docker buildx imagetools inspect ghcr.io/randomcontainers/copier:latest --format '{{ json .SBOM }}'
```

Copier and its Python dependencies are installed from [`requirements.lock`](requirements.lock), which pins every package to a version and its SHA-256 hashes, and pip refuses anything else. The URL and hash of each installed wheel are in `/usr/local/share/randomcontainers/copier/source`, and the installed versions in `buildinfo` next to it.

## Updates

The project checks [Copier on PyPI](https://pypi.org/project/copier/) several times a day. A release is picked up once it is 24 hours old and PyPI holds a provenance attestation showing it was published from the [copier-org/copier](https://github.com/copier-org/copier) repository. The new version and a regenerated `requirements.lock` are then committed together and the images are rebuilt. Only the newest release is built; tags of older versions stay as they were last built. Dependency versions in the lock must have been on PyPI for at least a day. The lock is also regenerated weekly at the same Copier version, so new releases of dependencies such as pydantic and Jinja2 reach the current tags between Copier releases. When a new lock changes the pydantic-core or PyYAML version, the license files of the code they bundle are refreshed in the same commit. If more than versions and checksums changed in them, for example because pydantic-core has a new crate, the update, including a new Copier release, waits until someone has read the changes and refreshed them by hand (see [Building](#building)).

The images of the current version are also rebuilt when the Ubuntu or Alpine base image changes, the default ones when a new OpenSSH client image is published, and all of them at least every 7 days, so distro security fixes reach the current tags.

## Building

```sh
docker build -f Dockerfile.ubuntu --target slim --build-arg VERSION=<version> -t copier:local .
```

For the Alpine image, use `Dockerfile.alpine` and also pass the three `extra-artifacts` entries of `package.yml` as build arguments: `GCC_VERSION` is the `version` of `gcc`, and `GCC_URL`, `GCC_SHA256`, `MUSL_CROSS_MAKE_URL`, `MUSL_CROSS_MAKE_SHA256`, `RUST_MUSL_CROSS_URL` and `RUST_MUSL_CROSS_SHA256` are the `url`, with `{version}` filled in, and the `sha256` of each entry. `<version>` must be the version pinned in `requirements.lock`; the build stops otherwise. It also stops when a wheel carries a shared library other than the libgcc_s described under [Licenses](#licenses), which [`scripts/check-libraries.py`](scripts/check-libraries.py) checks. The default image is generated from the `combos` entry in `package.yml` by [randomcontainers/ci](https://github.com/randomcontainers/ci).

The command that produced `requirements.lock` is on its second line; it resolves for Python 3.14, the version on both bases. To regenerate the lock at the version in `package.yml`, run `rc lock requirements.lock` in this directory. `rc` is the command-line tool of randomcontainers/ci, and it needs uv on `PATH`. If a new lock changes the pydantic-core or PyYAML version, run `python3 scripts/bundled-licenses.py` (Python 3.11 or later) to refresh `licenses/`. The build fails until those files match the installed packages. The script stops when a new musllinux wheel of pydantic-core carries a libgcc_s that `TOOLCHAIN` in `scripts/check-libraries.py` does not list, or one from another GCC release than the `gcc` entry in `package.yml`. Find the image that built the wheel in pydantic-core's CI log, and update `TOOLCHAIN` and the three source entries before running it again.

## Licenses

Copier is released under the [MIT license](https://github.com/copier-org/copier/blob/master/LICENSE). It is pure Python, so the installed files are its source, and the wheel it was installed from is named in `/usr/local/share/randomcontainers/copier/source`. The image adds its Python dependencies, which are mostly under the MIT and BSD-3-Clause licenses, plus Pygments (BSD-2-Clause), pathspec (MPL-2.0), typing-extensions (PSF-2.0) and packaging (Apache-2.0 or BSD-2-Clause), and pip (MIT), which includes packages under the Apache-2.0, BSD-2-Clause, BSD-3-Clause, ISC, MIT, MPL-2.0 and PSF-2.0 licenses. The complete SPDX expression is in the image's `org.opencontainers.image.licenses` label, and each package's license files are in `/usr/local/share/randomcontainers/copier/licenses/`.

jinja2-ansible-filters, which provides Ansible's Jinja filters to templates, is licensed under the GNU General Public License, version 3 or later (GPL-3.0-or-later), except one file under BSD-2-Clause. It is pure Python too, so its source is in the image. Its wheel has only the GPL notice, so this repository adds the text of the GPL in [`licenses/GPL-3`](licenses/GPL-3), and the images have it in `/usr/local/share/randomcontainers/copier/licenses/jinja2-ansible-filters/GPL-3`.

wcwidth's license also carries Markus Kuhn's notice for the `wcwidth.c` it is derived from (HPND-Markus-Kuhn), and its width tables are generated from the Unicode Character Database, so this repository adds the Unicode License v3 (Unicode-3.0) in [`licenses/Unicode-3.0`](licenses/Unicode-3.0), and the images have it in `/usr/local/share/randomcontainers/copier/licenses/wcwidth/Unicode-3.0`.

PyYAML's extension module links a static build of libyaml (MIT). The PyYAML wheel includes only PyYAML's own license, so this repository adds libyaml's license file in [`licenses/`](licenses/), and the image has it in `/usr/local/share/randomcontainers/copier/licenses/PyYAML/bundled/libyaml/`. The `SOURCES` file there names the PyYAML source release and the libyaml source archive with their SHA-256.

pydantic-core is a Rust extension module. Its wheels link static builds of Rust crates such as PyO3, jiter, regex and the ICU4X crates, and of the Rust standard library with the crates it uses, but include only pydantic-core's own license. Most of those crates are licensed under MIT or offer it as a choice. The ICU4X crates and their helpers are under Unicode-3.0, foldhash under Zlib, and compiler-builtins in the standard library under MIT AND Apache-2.0 WITH LLVM-exception. This repository adds the license files of the crates and the standard library in [`licenses/`](licenses/), and the image has them in `/usr/local/share/randomcontainers/copier/licenses/pydantic_core/bundled/`. The `SOURCES` file there names the source release, the standard library's `rust-src` archive and every crate archive, with the checksums they were checked against.

The musllinux wheels of pydantic-core, which the Alpine image installs, also include a copy of libgcc_s, the GCC runtime library that the Rust code uses for unwinding. It is licensed under GPL-3.0-or-later with the GCC Runtime Library Exception 3.1, and both texts are in the same `bundled/` directory. The copies come from the `ghcr.io/rust-cross/rust-musl-cross` images that built the wheels, where GCC 12.4.0 is compiled by musl-cross-make, which applies its own patches to GCC, with the build configuration of rust-musl-cross. Every release of this repository, named `v<version>` after the Copier version, has the corresponding source attached: `gcc-12.4.0.tar.xz` with its signature, and the musl-cross-make and rust-musl-cross repositories at the commits that built the library, as `<commit>.tar.gz`. All three are pinned under `extra-artifacts` in `package.yml`, and `SOURCES` explains how the library was matched to them. In the Alpine image, the last lines of `/usr/local/share/randomcontainers/copier/source` name the three archives and the release.

git, Python and the other packages from Ubuntu or Alpine keep their own licenses. The SBOM lists them. The default image adds the OpenSSH client (`SSH-OpenSSH AND MIT`); see [randomcontainers/openssh-client](https://github.com/randomcontainers/openssh-client#licenses) for its sources and license files.

The files in this repository are available under the MIT license, see [LICENSE](LICENSE), except the license texts in `licenses/`, which keep their own terms.

## Requesting a tool

To suggest another tool, use the [Request a tool](https://github.com/randomcontainers/.github/issues/new?template=tool-request.yml) form.
