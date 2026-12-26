# Release Contract

Hypergraph's package release boundary is human-controlled. Automation builds
and publishes artifacts, but it does not decide that a production release
should exist.

## Before and after

Before:

```bash
pip install git+https://github.com/gilad-rubin/hypergraph.git
```

After the first beta is published:

```bash
pip install hypergraph-py
python -c 'import hypergraph; g = hypergraph.Graph([])'
```

`hypergraph-py` is the distribution name. The import name remains
`hypergraph`.

## Versioning and maturity

The first beta is `0.2.0b1` and carries the
`Development Status :: 4 - Beta` classifier. Stable-beta APIs receive a
`DeprecationWarning` and at least one minor release of grace before removal.
Experimental surfaces may change without that grace period, with the change
recorded in the changelog.

A release tag is `v` followed by the exact `version` in `pyproject.toml`, such
as `v0.2.0b1`. The release workflow compares the two and stops on any
difference, so change the version first and tag that commit.

`0.2.0b1` sorts before `0.2.0`. While only the beta is published, a package
that depends on this one must ask for `hypergraph-py>=0.2.0b1`.

## Trusted Publisher setup

PyPI trusts this repository's workflow through GitHub OIDC, so no PyPI token
is stored anywhere. Before the first upload, the maintainer adds a *pending*
publisher on each index, under **Your projects → Publishing**:

| Field | PyPI | TestPyPI |
|---|---|---|
| Project name | `hypergraph-py` | `hypergraph-py` |
| Owner | `gilad-rubin` | `gilad-rubin` |
| Repository | `hypergraph` | `hypergraph` |
| Workflow | `release.yml` | `release.yml` |
| Environment | `pypi` | `testpypi` |

The first upload creates the project and turns the pending publisher into a
normal one. The two GitHub environments already exist. `pypi` requires the
maintainer's approval for each deployment.

## Human production trigger

Production publication starts only when a maintainer publishes a GitHub
Release. A tag push by itself does not trigger the workflow. The workflow
builds the wheel and source distribution in an unprivileged job, checks their
contents, installs the wheel into clean environments and uses each extra
there. The PyPI job then downloads those exact artifacts and waits for the
maintainer's approval before it uploads them.

## TestPyPI dry run

TestPyPI is separate from the production trigger. A maintainer manually runs
the `Release` workflow and enables `publish_testpypi`. The TestPyPI
publisher must already be set up as above. A
manual run can publish only to TestPyPI; the production job is gated on the
`release.published` event.

Before using either index, the same local artifact checks are available:

```bash
scripts/ci.sh wheel
```

## Bad releases

Yank a bad release from the package index and publish a corrected version.
Never delete a published release. Yanking keeps the historical record while
preventing ordinary dependency resolution from selecting the bad artifact.
