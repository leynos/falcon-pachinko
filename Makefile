# The linter is `markdownlint-cli2`, not `markdownlint`: they are different
# programs. Naming the wrong one left every local run silently linting
# nothing, because `markdownlint` resolved to nothing and the target then ran
# `xargs` with no command at all. Named rather than resolved here, so a
# missing binary is reported by `ensure_tool` under the name a reader can
# install.
MDLINT ?= markdownlint-cli2
NIXIE ?= $(shell which nixie)
# `fmt` and `check-fmt` call mdtablefix directly. `--git` selects the tracked
# Markdown set and `--include-untracked` adds new files, so a document is
# neither missed because it is new nor rewritten twice.
MDTABLEFIX ?= mdtablefix
MDTABLEFIX_SELECT = --git --include-untracked
MDTABLEFIX_RULES = --wrap --renumber --breaks --ellipsis --fences
TOOLS = $(MDLINT) $(MDTABLEFIX) $(NIXIE) uv
VENV_TOOLS = pytest
UV ?= uv
UV_ENV = UV_CACHE_DIR=.uv-cache UV_TOOL_DIR=.uv-tools
# The duplication gate is the installed df12-duplication command. It downloads
# the nose release named by [tool.nose] version and verifies it against the
# digest table shipped in the package, so no nose pin or digest lives here.
DF12_GATES_SHA ?= 56ad71721c3f1f2164ec84b69150582488f1a927
DF12_GATES = git+https://github.com/leynos/df12-python-lints.git@$(DF12_GATES_SHA)
DUPLICATION = $(UV_ENV) $(UV) tool run --from \
	'df12-python-lints[duplication] @ $(DF12_GATES)' df12-duplication
# Retain the typos-config-builder gate: the bespoke spelling machinery, and
# the PATHSPEC_VERSION and TYPOS_VERSION pins that served only it, were
# retired in favour of this single gate subcommand. The RUFF_VERSION below is
# a separate pin driving the repository-wide format and lint gates.
TYPOS_CONFIG_BUILDER_VERSION ?= v0.1.3
TYPOS_CONFIG_BUILDER = $(UV_ENV) $(UV) tool run --python 3.14 --from \
	"git+https://github.com/leynos/typos-config-builder.git@$(TYPOS_CONFIG_BUILDER_VERSION)" \
	typos-config-builder
# Pin Ruff so `make` invokes the same version as the `ruff==` pin in
# .github/workflows/ci.yml. tests/test_toolchain_versions.py enforces that
# both sites stay in sync; bump them together, because rule sets differ
# between Ruff releases and a mismatch causes version-skew lint failures.
# This pin is unrelated to the retired spelling-helper RUFF_VERSION: it drives
# the repository-wide format and lint gates.
RUFF_VERSION ?= 0.16.4
RUFF ?= $(UV) tool run --from ruff==$(RUFF_VERSION) ruff
# Pin ty so `make` and CI invoke the same typechecker release. ty is
# pre-1.0 and diagnostics shift between releases, so an unpinned install
# breaks the typecheck gate without any code change. Bump deliberately and
# fix new diagnostics in the same commit.
TY_VERSION ?= 0.0.74
TY ?= $(UV) tool run --from ty==$(TY_VERSION) ty
# Pylint runs in two isolated tool environments, never in the project .venv:
#
# - Classic checks: vanilla Pylint on PyPy 8.0.0's Python 3.12 build, one
#   worker, configured by pyproject.toml. The linter's interpreter matches the
#   project's Python 3.12 baseline, so it parses exactly the supported syntax.
# - df12-python-lints: CPython 3.14, configured by pylintrc-df12.toml, which
#   pins py-version to the 3.12 baseline so running on 3.14 cannot impose it.
#
# Both passes share these pins. Pylint 4.0.8 is the newest release and declares
# astroid>=4.0.2,<=4.1.dev0, which excludes Astroid 4.3.x and its descriptor
# fix. PyPy 8.0.0 fixes the underlying runtime bug (pypy/pypy#5458), so
# vanilla Astroid 4.0.4 bootstraps on PyPy without a shim. Move to Astroid
# 4.3.1 once a Pylint release accepts it.
PYLINT_VERSION ?= 4.0.8
ASTROID_VERSION ?= 4.0.4
# List non-package test directories explicitly: package discovery does not
# descend into them. The script glob avoids relying on Pylint's recursive
# directory discovery.
PYLINT_TARGETS ?= falcon_pachinko falcon_pachinko/unittests \
	falcon_pachinko/behaviour tests examples tools scripts/*.py
# Persisted Pylint state lives in one directory per runtime, so the two passes
# never read each other's statistics.
PYLINT_CACHE ?= .cache/pylint

# Classic pass. uv's built-in interpreter catalogue has no PyPy 3.12 build yet,
# so tools/pypy-downloads.json lists the official PyPy 8.0.0 tarballs with
# their published SHA-256 sums, and uv refuses any download that does not
# match. The interpreter lives in PYPY_INSTALL_DIR rather than uv's shared
# store, and --no-bin keeps it off PATH.
PYPY_RELEASE ?= 8.0.0
PYPY_PYTHON_VERSION ?= 3.12.14
PYPY_DOWNLOADS_JSON ?= tools/pypy-downloads.json
PYPY_INSTALL_DIR ?= .uv-python
PYPY_UV = $(UV_ENV) UV_PYTHON_INSTALL_DIR=$(PYPY_INSTALL_DIR) \
	UV_PYTHON_DOWNLOADS_JSON_URL=$(PYPY_DOWNLOADS_JSON) $(UV)
PYPY_REQUEST = pypy@$(PYPY_PYTHON_VERSION)
# Install the pinned build if needed, then print its executable path.
PYPY_PROVISION = $(PYPY_UV) python install --managed-python --no-bin \
	$(PYPY_REQUEST) >&2 && $(PYPY_UV) python find --managed-python $(PYPY_REQUEST)
# Leave PYLINT_PYTHON empty to use the pinned PyPy build, or set it to an
# interpreter path. Either way, tools/check_lint_runtime.py verifies the
# interpreter inside the tool environment before Pylint runs.
PYLINT_PYTHON ?=
PYLINT_TOOL = PYLINTHOME=$(PYLINT_CACHE)/pypy$(PYPY_PYTHON_VERSION)-v$(PYPY_RELEASE) \
	$(UV_ENV) $(UV) tool run --from pylint==$(PYLINT_VERSION) \
	--with astroid==$(ASTROID_VERSION)
PYLINT_RUNTIME_CHECK = --implementation pypy --python-version 3.12 \
	--pypy-version $(PYPY_RELEASE) --require-dist pylint==$(PYLINT_VERSION) \
	--require-dist astroid==$(ASTROID_VERSION) \
	--forbid-module df12_python_lints --forbid-module pylint_pypy_shim

# df12 pass: the plugin, and ambrleaks from the same package, on CPython 3.14.
DF12_PYTHON ?= cpython@3.14
DF12_PYTHON_VERSION ?= 3.14
DF12_PYTHON_LINTS_VERSION ?= 0.4.0
DF12_PYTHON_LINTS_REF ?= 390ab091270cc3f70ac013deee8ed16f5180d802
DF12_PYTHON_LINTS = df12-python-lints @ git+https://github.com/leynos/df12-python-lints.git@$(DF12_PYTHON_LINTS_REF)
DF12_TOOL = PYLINTHOME=$(PYLINT_CACHE)/cpython$(DF12_PYTHON_VERSION) \
	$(UV_ENV) $(UV) tool run --python $(DF12_PYTHON) \
	--from pylint==$(PYLINT_VERSION) --with astroid==$(ASTROID_VERSION) \
	--with '$(DF12_PYTHON_LINTS)'
DF12_RUNTIME_CHECK = --implementation cpython \
	--python-version $(DF12_PYTHON_VERSION) \
	--require-dist pylint==$(PYLINT_VERSION) \
	--require-dist astroid==$(ASTROID_VERSION) \
	--require-dist df12-python-lints==$(DF12_PYTHON_LINTS_VERSION) \
	--require-module df12_python_lints --forbid-module pylint_pypy_shim
AMBRLEAKS = $(UV_ENV) $(UV) tool run --python $(DF12_PYTHON) \
	--from '$(DF12_PYTHON_LINTS)' --with pylint==$(PYLINT_VERSION) \
	--with astroid==$(ASTROID_VERSION) ambrleaks

.PHONY: help all clean build build-release release-wheel update-build-constraints \
	lint interrogate lint-pylint lint-df12 \
	pylint-pypy-python fmt check-fmt markdownlint nixie spelling test test-ci \
	test-workflow-contracts test-release-security check-cv005 typecheck \
	duplication duplication-allow mutation mutation-results \
	$(TOOLS) $(VENV_TOOLS)

.DEFAULT_GOAL := all

all: build check-fmt test test-workflow-contracts typecheck spelling

.venv: pyproject.toml
	uv venv --clear

# `--locked` refuses to resolve past the committed uv.lock, so a stale or
# edited lockfile fails here instead of silently installing a different set
# than the one the repository reviewed. `uv.lock` is named as a prerequisite
# so the dependency is visible in the build graph; the recipe itself always
# runs, because `build` is phony.
build: uv .venv uv.lock ## Build virtual-env and install deps
	uv sync --group dev --locked

# `uv build` writes both artefacts into `dist/`, which is the directory
# `make clean` removes and `.gitignore` excludes.
build-release: build-constraints.txt ## Build artefacts (sdist & wheel)
	SOURCE_DATE_EPOCH="$$(git log -1 --format=%ct)" $(UV) build --out-dir dist --no-cache --build-constraint build-constraints.txt --require-build-hashes

update-build-constraints: ## Regenerate isolated build dependency hashes
	@set -eu; \
	requires="$$(mktemp)"; trap 'rm -f "$$requires"' EXIT; \
	$(UV) run --no-project --python 3.12 python -c 'import pathlib, tomllib; print("\n".join(tomllib.loads(pathlib.Path("pyproject.toml").read_text())["build-system"]["requires"]))' > "$$requires"; \
	$(UV) pip compile - --generate-hashes --universal --python-version 3.12 --output-file build-constraints.txt < "$$requires"

RELEASE_WHEEL_DIR ?= dist
release-wheel: build-constraints.txt ## Build and compare two wheels from the same sdist
	@set -eu; \
	export SOURCE_DATE_EPOCH="$$(git log -1 --format=%ct)"; \
	out='$(RELEASE_WHEEL_DIR)'; mkdir -p "$$out"; \
	repeat="$$(mktemp -d "$${out%/}-repeat.XXXXXXXX")"; \
	trap 'rm -rf "$$repeat"' EXIT; \
	rm -f "$$out"/*.whl "$$out"/*.tar.gz; \
	rm -rf build ./*.egg-info; \
	$(UV) build --sdist --out-dir "$$out" --no-cache --build-constraint build-constraints.txt --require-build-hashes; \
	set -- "$$out"/*.tar.gz; test "$$#" -eq 1; test -f "$$1"; sdist="$$1"; \
	rm -rf build ./*.egg-info; \
	$(UV) build "$$sdist" --wheel --out-dir "$$out" --no-cache --build-constraint build-constraints.txt --require-build-hashes; \
	rm -rf build ./*.egg-info; \
	$(UV) build "$$sdist" --wheel --out-dir "$$repeat" --no-cache --build-constraint build-constraints.txt --require-build-hashes; \
	set -- "$$out"/*.whl; test "$$#" -eq 1; test -f "$$1"; first="$$1"; \
	set -- "$$repeat"/*.whl; test "$$#" -eq 1; test -f "$$1"; second="$$1"; \
	test "$${first##*/}" = "$${second##*/}"; \
	first_hash="$$(sha256sum "$$first")"; first_hash="$${first_hash%% *}"; \
	second_hash="$$(sha256sum "$$second")"; second_hash="$${second_hash%% *}"; \
	if [ "$$first_hash" != "$$second_hash" ]; then printf 'Wheel digests differ: %s %s\n' "$$first_hash" "$$second_hash" >&2; exit 1; fi

clean: ## Remove build artefacts
	rm -rf build dist *.egg-info \
	  .mypy_cache .pytest_cache .coverage coverage.* \
	  lcov.info htmlcov .venv
	find . -type d -name '__pycache__' -print0 | xargs -0 -r rm -rf

define ensure_tool
	@command -v $(1) >/dev/null 2>&1 || { \
	  printf "Error: '%s' is required, but not installed\n" "$(1)" >&2; \
	  exit 1; \
	}
endef

define ensure_tool_venv
	@uv run --locked which $(1) >/dev/null 2>&1 || { \
	  printf "Error: '%s' is required in the virtualenv, but is not installed\n" "$(1)" >&2; \
	  exit 1; \
	}
endef

$(TOOLS): ## Verify required CLI tools
	$(call ensure_tool,$@)

$(VENV_TOOLS): ## Verify required CLI tools in venv
	$(call ensure_tool_venv,$@)

fmt: uv $(MDTABLEFIX) $(MDLINT) ## Format sources
	$(RUFF) format
	$(RUFF) check --select I --fix
	$(MDTABLEFIX) --in-place $(MDTABLEFIX_SELECT) $(MDTABLEFIX_RULES)
	@unset FORCE_COLOR; $(MDLINT) --fix "**/*.md"

check-fmt: uv $(MDTABLEFIX) ## Verify formatting
	$(RUFF) format --check
	$(MDTABLEFIX) --check $(MDTABLEFIX_SELECT) $(MDTABLEFIX_RULES)

# Docstring presence for every Python file the repository owns. Ruff keeps docstring
# style; interrogate only checks that a docstring exists.
INTERROGATE_VERSION ?= 1.7.0
INTERROGATE = $(UV) tool run \
	--from 'interrogate==$(INTERROGATE_VERSION)' interrogate
INTERROGATE_TARGETS ?= falcon_pachinko examples scripts tests tools
# Level 2 prints a MISSED row per undocumented definition, which the
# `interrogate` target fails on: the rounded percentage alone passes a lone gap.
INTERROGATE_FLAGS ?= -vv --fail-under 100

# Interrogate rounds its percentage to one decimal, so `--fail-under 100` alone
# passes a lone gap in a large repository; fail on any MISSED row as well.
interrogate: uv ## Enforce complete Python docstring coverage
	@report="$$($(INTERROGATE) $(INTERROGATE_FLAGS) $(INTERROGATE_TARGETS))"; \
	  status=$$?; \
	  printf '%s\n' "$$report"; \
	  test "$$status" -eq 0 || exit "$$status"; \
	  if printf '%s\n' "$$report" | grep -q '| *MISSED *|'; then \
	    printf '%s\n' 'interrogate: undocumented definitions remain; see the MISSED rows above' >&2; \
	    exit 1; \
	  fi

lint: uv interrogate duplication yamllint actionlint ## Run linters
	$(RUFF) check .
	$(MAKE) --no-print-directory lint-pylint
	$(MAKE) --no-print-directory lint-df12

duplication: ## Run the blocking code-duplication gate
	$(DUPLICATION) install
	$(DUPLICATION) check

# Only values explicitly supplied on the Make command line are accepted.
# They travel through the environment so shell metacharacters in REASON stay
# data when the quoted CLI argument is expanded; the repeated options are
# rebuilt from that value at run time rather than interpolated into the recipe.
cli_value = $(if $(filter command line,$(origin $(1))),$(value $(1)))

duplication-allow: export DUPLICATION_FIRST = $(call cli_value,FIRST)
duplication-allow: export DUPLICATION_SECOND = $(call cli_value,SECOND)
duplication-allow: export DUPLICATION_REASON = $(call cli_value,REASON)
duplication-allow: ## Record one reasoned duplication exception
	@case "$${DUPLICATION_FIRST}" in *[![:space:]]*) ;; *) printf "Error: FIRST is required (path[::name])\\n" >&2; exit 2;; esac
	@case "$${DUPLICATION_REASON}" in *[![:space:]]*) ;; *) printf "Error: REASON is required for a duplication exception\\n" >&2; exit 2;; esac
	@case "$${DUPLICATION_SECOND}" in *[![:print:][:space:]]*) printf "Error: SECOND members must be printable text\\n" >&2; exit 2;; esac
	@$(DUPLICATION) install
	@set -f; set --; for key in $${DUPLICATION_SECOND}; do set -- "$$@" --second "$$key"; done; \
		$(DUPLICATION) allow --first "$${DUPLICATION_FIRST}" "$$@" \
			--reason "$${DUPLICATION_REASON}"

pylint-pypy-python: uv ## Print the pinned PyPy interpreter, installing it if needed
	@$(PYPY_PROVISION)

lint-pylint: uv ## Run the classic Pylint checks on PyPy 8.0.0 (Python 3.12)
	set -eu; \
	python='$(PYLINT_PYTHON)'; \
	if [ -z "$$python" ]; then python=$$($(PYPY_PROVISION)); fi; \
	$(PYLINT_TOOL) --python "$$python" \
		python tools/check_lint_runtime.py $(PYLINT_RUNTIME_CHECK); \
	$(PYLINT_TOOL) --python "$$python" \
		pylint --rcfile=pyproject.toml --jobs=0 $(PYLINT_TARGETS)

lint-df12: uv ## Run df12-python-lints and ambrleaks on CPython 3.14
	$(DF12_TOOL) python tools/check_lint_runtime.py $(DF12_RUNTIME_CHECK)
	$(DF12_TOOL) pylint --rcfile=pylintrc-df12.toml --jobs=0 $(PYLINT_TARGETS)
	$(AMBRLEAKS) tests

typecheck: build uv ## Run typechecking
	$(TY) check --extra-search-path . falcon_pachinko tests tools scripts/release_assets.py scripts/release_assets_cli.py scripts/release_version.py scripts/release_provenance.py scripts/verify_build_distributions.py

# Local convenience only. CI lints Markdown through
# DavidAnson/markdownlint-cli2-action, whose release carries the linter's
# whole dependency graph, so nothing is resolved from the registry at run
# time. The globs and exclusions live in `.markdownlint-cli2.jsonc`, which is
# why this no longer builds a file list of its own.
markdownlint: spelling $(MDLINT) ## Lint Markdown files and enforce spelling
	$(MDLINT) "**/*.md"

spelling: ## Enforce en-GB-oxendict spelling
	$(TYPOS_CONFIG_BUILDER) gate --repository .

nixie: $(NIXIE) ## Validate Mermaid diagrams
	find . -type f -name '*.md' \
	  -not -path './.venv/*' -not -path './.uv-cache/*' \
	  -not -path './.uv-tools/*' -not -path './.uv-python/*' \
	  -print0 | xargs -0 $(NIXIE)

# Two workers is the billed vCPU count of the CI runner; `loadfile` keeps each
# module's fixtures on one worker. `PYTEST_WORKERS=0` runs the suite serially.
PYTEST_WORKERS ?= 2
PYTEST_XDIST = -n $(PYTEST_WORKERS) --dist loadfile

test: build uv pytest ## Run the complete test suite
	uv run --locked --extra examples pytest -v $(PYTEST_XDIST)

test-ci: build uv pytest ## Run tests after CI's dedicated lint-toolchain step
	uv run --locked --extra examples pytest -v -m "not lint_toolchain" $(PYTEST_XDIST)

# Mutation testing is not a commit gate: it is slow and it is informational.
# `.github/workflows/mutation.yml` calls the estate's reusable workflow, which
# in turn runs the same `uv run --with mutmut` below; mutmut then reads
# `[tool.mutmut]` from pyproject.toml. This target reproduces that command
# locally at the same mutmut pin and on the same interpreter the workflow
# uses. The interpreter is named here rather than in pyproject.toml because
# `[tool.mutmut]` has no key for one.
MUTMUT_VERSION ?= 3.6.0
MUTMUT_PYTHON ?= 3.13
MUTMUT = UV_PYTHON=$(MUTMUT_PYTHON) $(UV_ENV) $(UV) run --locked --with mutmut==$(MUTMUT_VERSION) mutmut

mutation: build uv ## Run mutation testing locally (slow)
	$(MUTMUT) run

# `mutmut results` hides killed mutants unless `--all` is given, but the
# docs promise one line per mutant, so name the flag here rather than let the
# target disagree with its documentation. The reusable workflow's summariser
# invokes mutmut the same way, so this stays the invocation of record.
mutation-results: uv ## Show the last mutation run's results
	$(MUTMUT) results --all true

# The CV-005 CodeScene contracts live in shared-actions and run from a full
# commit, so a fix to the rules is a pin bump. `.github/cv005.toml` holds this
# repository's parameters.
CV005_CONTRACTS_REF ?= f84a7def5646a6fc7ba77c1f486906f66a0fed96
CV005_CONTRACTS = $(UV_ENV) $(UV) tool run --python 3.13 \
	--from 'git+https://github.com/leynos/shared-actions@$(CV005_CONTRACTS_REF)\#subdirectory=packages/cv005-contracts' \
	cv005-contracts

# Hold the CodeScene and coverage shape every repository shares. It needs only
# `uv`, which fetches the Python 3.13 the library runs under.
check-cv005: ## Check the shared CV-005 CodeScene workflow contracts
	$(CV005_CONTRACTS) check --repository .

# The workflow contracts read the workflow documents rather than any Python
# source, so they are fast and worth running on their own while editing a
# workflow. `test` collects them too, which is what makes them a gate.
test-workflow-contracts: check-cv005 build uv pytest ## Check the CI workflows' shape
	uv run --locked pytest tests/workflow_contracts -v

# The release build contracts read `pyproject.toml`, the generated constraints,
# the Makefile recipes and the workflow documents. They are fast enough to run
# on their own while editing any of them, and `test` collects them too.
test-release-security: build uv pytest ## Check release build inputs and authority
	uv run --locked pytest -v tests/test_release_build_inputs.py \
	  tests/test_verify_build_distributions.py \
	  tests/workflow_contracts/test_release_build_security.py

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?##' $(MAKEFILE_LIST) | \
	awk 'BEGIN {FS=":"; printf "Available targets:\n"} {printf "  %-20s %s\n", $$1, $$2}'

YAMLLINT ?= yamllint
ACTIONLINT ?= actionlint

.PHONY: yamllint actionlint

# yamllint reads `.yamllint.yml`, which extends `.yamllint-estate.yml`, and
# resolves that path against the current directory, so run it from the root.
yamllint: SHELL := bash
yamllint: .SHELLFLAGS := -eo pipefail -c
yamllint: ## Lint every tracked YAML file strictly
	git ls-files -z '*.yml' '*.yaml' | xargs -0 -r $(YAMLLINT) --strict --

actionlint: ## Lint the GitHub Actions workflows (and their shell scripts when ShellCheck is on PATH)
	$(ACTIONLINT)
