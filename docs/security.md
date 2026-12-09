# Supply-chain security

dashsmith's CI, its releases and its Docker image download Python packages through
[Aikido Safe Chain](https://github.com/AikidoSec/safe-chain). Safe Chain runs a local proxy in front of PyPI that
blocks packages listed as malware and hides or blocks package versions published less than 48 hours ago, the
window in which most compromised releases are found and pulled.

## CI and releases

- **Install.** `.github/actions/safe-chain` downloads the installer of one Safe Chain release, checks it against
  its SHA-256 and runs it with `--ci`; the installer checks the binary's own SHA-256. The shims it puts on `PATH`
  wrap `uv`, `uvx`, `pip`, `python` and the other package managers. The action runs after
  `astral-sh/setup-uv`, so the shims come first on `PATH`, and it fails the job unless `uv` resolves to the
  Safe Chain shim and `uv safe-chain-verify` answers.
- **Every job that installs packages** runs the action first: `test` in CI, `check` and `pypi` in the release,
  `export` in the demo. `uv sync --locked` and `uv build` run with `SAFE_CHAIN_LOGGING=verbose`, so the job log
  lists each package Safe Chain checked and ends with `Safe-chain: Scanned N packages, no malware found.`
- **No caches.** The uv cache is off, so every run downloads its packages through the proxy. The release image is
  built with `no-cache`, so a release checks its dependencies against the malware list of that day.
- **Locked versions.** `uv sync --locked` installs exactly what `uv.lock` pins, with the hashes recorded there.

## Docker image

The build stage exports `uv.lock` to a requirements file with hashes (`uv export --frozen --no-dev
--all-extras`), installs it with `pip install --require-hashes` and then installs the dashsmith wheel with
`--no-deps`. Both `pip` and `uv build` run through Safe Chain. The runtime stage copies only the installed
packages, so the published image holds the versions in `uv.lock` and none of Safe Chain, uv or curl: they are
needed to download packages, and the image downloads nothing.

The Safe Chain release and installer hash are the `SAFE_CHAIN_RELEASE` and `SAFE_CHAIN_INSTALL_SHA256` build
arguments in the `Dockerfile`, and the same values sit in `.github/actions/safe-chain/action.yml`. Pin a Safe
Chain release only once it is at least 7 days old. Change both places together, with the hash of the new
release's `install-safe-chain.sh`:

```bash
curl -fsSL https://github.com/AikidoSec/safe-chain/releases/download/<version>/install-safe-chain.sh | sha256sum
```

## Contributing

Install Safe Chain on your machine too, so `uv lock`, `uv add` and `uv sync` resolve and download through the
same checks as CI. Either with the installer, as in Safe Chain's README:

```bash
curl -fsSL https://github.com/AikidoSec/safe-chain/releases/download/1.5.30/install-safe-chain.sh -o /tmp/install-safe-chain.sh \
  && echo "c2e65ef2ae0d51cd120866297089dde88a148a0e8a4816a111c43bd60ab8293d  /tmp/install-safe-chain.sh" | sha256sum -c - \
  && sh /tmp/install-safe-chain.sh \
  && rm /tmp/install-safe-chain.sh
```

or with npm:

```bash
npm i -g @aikidosec/safe-chain && safe-chain setup
```

Restart the shell, then `uv safe-chain-verify` prints `OK: Safe-chain works!`.

## The 48-hour rule

Safe Chain keeps its default: a package version must be at least 48 hours old. With Safe Chain installed,
`uv lock` and `uv add` do not see newer versions and pick the latest older one, so a lock made that way always
passes CI. A lock made without Safe Chain can pin a version that is too new, and then `uv sync --locked` fails in
CI with `blocked by safe-chain direct download minimum package age (<package>@<version>)`.

When that happens:

1. **Wait.** Re-run the job once the version is 48 hours old. This is the right answer for almost every
   dependency update.
2. **Pin the older version** with `uv lock --upgrade-package <package>==<older version>` if the update can wait.
3. **Exclude the package**, only for an update that cannot wait, such as a security fix: add
   `SAFE_CHAIN_MINIMUM_PACKAGE_AGE_EXCLUSIONS: <package>` (comma-separated for several) to the `env` of the step
   that fails, and remove it once the version is 48 hours old. The malware check still applies to an excluded
   package. Locally, `--safe-chain-skip-minimum-package-age` on one command does the same.

The build backend (`hatchling`, from `[build-system]` in `pyproject.toml`) is not in `uv.lock`; `uv build`
resolves it through Safe Chain, which leaves out versions younger than 48 hours.
