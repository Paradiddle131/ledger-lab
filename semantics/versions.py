"""Fail when a metric's definition changes under the same version, or a metric loses its version or
owner.

`make metric-versions` compares dbt's parse of `origin/main` with the working tree: the metric
definitions, the routing and placement rules on both trees, and the BigQuery outcome on the
working tree."""

import hashlib
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import yaml

# Resolved from this file's location, so the gate runs from any directory.
sys.path.append(str(Path(__file__).resolve().parents[1] / "platform"))
import group_env  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
HERE = Path(__file__).resolve().parent
BASE = "origin/main"
PROJECT = "models"
PROJECT_FILE = f"{PROJECT}/dbt_project.yml"
PACKAGE_FILES = ("packages.yml", "dependencies.yml")
# Macros that decide relation names could read the environment, so a project may not define them.
RELATION_MACROS = ("generate_alias_name", "generate_schema_name", "generate_database_name")
# The one relation macro a project may define; the gate compares its text exactly.
SCHEMA_MACRO_NAME = "generate_schema_name"
SCHEMA_MACRO = (
    "{% macro generate_schema_name(custom_schema_name, node) -%}\n"
    "{%- if custom_schema_name is none or target.type != 'bigquery' -%}\n"
    "{{ target.schema }}\n"
    "{%- else -%}\n"
    "{{ custom_schema_name | trim }}\n"
    "{%- endif -%}\n"
    "{%- endmacro %}"
)


@dataclass(frozen=True)
class Route:
    """The BigQuery dataset a routed folder builds in, and the relation names it holds."""

    dataset: str
    tables: tuple[str, ...]


# Each folder's dataset and relations, which the project's `+schema` settings must match.
ROUTES = {
    "models/marts/group_totals": Route("group_totals", ("group_totals", "group_totals_left_out")),
}
BUILT = ("model", "seed", "snapshot")
UNROUTED = ("database", "target_schema", "target_database")
# dbt-bigquery's names for the placement configs; dbt translates them only on BigQuery, so they are
# refused.
# Pairs, so the fresh-clone scan does not read them as a project setting.
BIGQUERY_ALIASES: dict[str, str] = dict(
    (
        ("dataset", "schema"),
        ("project", "database"),
        ("target_dataset", "target_schema"),
        ("target_project", "target_database"),
    )
)
# A data test may not set `schema` either, since it places its stored failures.
REFUSED_CONFIGS = (*UNROUTED, *BIGQUERY_ALIASES)
# Placement configs must be literals dbt records as written, never set in a `config()` call.
PLACEMENT = ("schema", "alias", "enabled", *REFUSED_CONFIGS)
PLACED = (*BUILT, "test")
DBT_NAMESPACE = "dbt"
# dbt-bigquery's parse of the working tree, run offline in the `bigquery` group's environment.
BIGQUERY_GROUP = "bigquery"
CLOSED = "http://127.0.0.1:9"
PROXIES = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy")
# uv's message when `--offline` finds a package missing from its cache.
NOT_CACHED = "Network connectivity is disabled"
NOT_CACHED_ADVICE = (
    "the lock's bigquery group is not in uv's cache, so where the nodes land on BigQuery cannot be"
    " read: run `make sync`, which caches it"
)
# Two throwaway profiles that differ in project and region, so a placement on either is caught.
PROBES = (("probe-project", "us-central1"), ("probe-other-project", "us-east1"))
PROFILES_FILE = f"{PROJECT}/profiles.yml"
BIGQUERY_TYPE = "bigquery"
PROBED = {"method": "oauth-secrets", "token": "stand-in"}
TEST_SCHEMA = "dbt_test__audit"
OUTCOME_KINDS = (*PLACED, "function")
OPERATION = "operation"
SIDE_SQL = ("pre_hook", "post_hook", "sql_header", "grants")
# dbt-bigquery quotes names unescaped, so only these characters are allowed.
RELATION_NAME = re.compile(r"[A-Za-z0-9_]+")
MATERIALIZATION = "materialization_"
# The largest integer the audit record carries exactly.
MAX_VERSION = 2**53 - 1
WORDING = {"description", "label"}
PLACE = {"metadata"}
UNVERSIONED_META = {"version", "owner"}
SEMANTIC_KEYS = ("semantic_models", "metrics")
READ_KEYS = ("models", "seeds", "snapshots")
JINJA = ("{{", "{%", "{#")
# Names a real build reads differently from `dbt parse`, so a placement reading them is refused.
INVOCATION = (
    "context",
    "flags",
    "invocation_args_dict",
    "invocation_id",
    "should_full_refresh",
    "should_store_failures",
    "selected_resources",
)
MAPPING_METHODS = ("get", "items", "keys", "values", "pop", "setdefault", "copy", "update")
INVOCATION_WORD = re.compile(r"\b(?:" + "|".join(INVOCATION) + r")\b")
FILE_MODES = ("100644", "100755")
DUCKDB_FILE = "ledger_lab.duckdb"
Block = dict[str, Any]


# dbt skips `node_relation` for nodes created before the parse began, after a clock step back.
NODE_RELATION_UNSET = re.compile(
    r"(?<!\d)1 validation error for PydanticSemanticModel(?:\s|\\n)+node_relation(?:\s|\\n)+"
    r"none is not an allowed value \(type=type_error\.none\.not_allowed\)"
)


def node_relation_unset(output: str) -> bool:
    return NODE_RELATION_UNSET.search(output) is not None


SECOND_PARSE = ", on a second parse after the first left a semantic model's node_relation unset"


def once_more[R](run: Callable[[], R], again: Callable[[R], bool]) -> tuple[R, bool]:
    """Run `run`, and again when `again` flags its result; say if that run was the second."""
    first = run()
    if not again(first):
        return first, False
    return run(), True


class GateError(Exception):
    """Raised when the comparison cannot be made."""


class Unreadable(Exception):
    """Raised when a tree's definitions cannot be read."""


@dataclass(frozen=True)
class Metric:
    version: object
    owner: object
    definition: Block

    @property
    def digest(self) -> str:
        text = json.dumps(self.definition, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class Parsed:
    manifest: Block
    vars: object
    routes: Block


@dataclass(frozen=True)
class Landed:
    kind: str
    name: str
    path: str
    place: str
    database: str | None
    schema: str
    relation: str
    side: tuple[str, ...] = ()


def git(repo: Path, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # noqa: S603
        ["git", *args],  # noqa: S607
        capture_output=True,
        check=False,
        cwd=repo,
        input=stdin,
    )


def first_line(result: subprocess.CompletedProcess[bytes]) -> str:
    lines = result.stderr.decode(errors="replace").strip().splitlines()
    return lines[0] if lines else f"exit status {result.returncode}"


def base_commit(repo: Path, base: str = BASE) -> str:
    """Return the commit `base` names; GateError when HEAD does not contain it."""
    found = git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    if found.returncode != 0:
        raise GateError(
            f"{base} is not in this clone, so the metrics cannot be compared with it:"
            f" run `git fetch origin main` and try again"
        )
    commit = found.stdout.decode().strip()
    contained = git(repo, "merge-base", "--is-ancestor", commit, "HEAD")
    if contained.returncode == 1:
        raise GateError(
            f"HEAD does not contain {base}, so a version another change published there could be"
            f" published again here: merge {base} into this branch and run the gate again"
        )
    if contained.returncode != 0:
        raise GateError(f"cannot tell whether HEAD contains {base}: {first_line(contained)}")
    return commit


def tree_id(repo: Path, commit: str) -> str:
    found = git(repo, "rev-parse", "--verify", f"{commit}^{{tree}}")
    if found.returncode != 0:
        raise GateError(f"cannot read the tree of {commit}: {first_line(found)}")
    return found.stdout.decode().strip()


def project_folders(text: str) -> list[str]:
    """The folders dbt reads: the project folder and each `*-paths` setting's; Unreadable on Jinja
    or an outside path."""
    if any(mark in text for mark in JINJA):
        raise Unreadable(f"{PROJECT_FILE} holds Jinja, which dbt renders from outside the tree")
    try:
        project = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise Unreadable(f"{PROJECT_FILE} is not YAML") from e
    if not isinstance(project, dict):
        raise Unreadable(f"{PROJECT_FILE} is not a mapping")
    folders = [PROJECT]
    for key, value in project.items():
        if not str(key).endswith(("-paths", "-path")):
            continue
        for entry in value if isinstance(value, list) else [value]:
            if not isinstance(entry, str) or posixpath.isabs(entry):
                raise Unreadable(f"{PROJECT_FILE}'s {key} names a path that is not relative")
            folder = posixpath.normpath(posixpath.join(PROJECT, entry))
            if folder == ".." or folder.startswith("../"):
                raise Unreadable(f"{PROJECT_FILE}'s {key} names a path outside the tree")
            if str(key).endswith("-paths"):
                folders.append("" if folder == "." else folder)
    return folders


def read_by_dbt(path: str, folders: list[str]) -> bool:
    return any(f == "" or path == f or path.startswith(f + "/") for f in folders)


def refuse_packages(paths: Collection[str]) -> None:
    for name in PACKAGE_FILES:
        if f"{PROJECT}/{name}" in paths:
            raise Unreadable(
                f"{PROJECT}/{name} declares dbt packages, which the gate does not read: their"
                " definitions come from outside the tree and are not installed offline"
            )


def blobs(repo: Path, shas: list[str]) -> list[bytes]:
    if not shas:
        return []
    found = git(repo, "cat-file", "--batch", stdin=("\n".join(shas) + "\n").encode())
    if found.returncode != 0:
        raise Unreadable(f"git cat-file failed: {first_line(found)}")
    out, at, read = found.stdout, 0, []
    for sha in shas:
        end = out.find(b"\n", at)
        header = out[at:end].decode(errors="replace").split()
        if end < 0 or len(header) != 3 or header[0] != sha or header[1] != "blob":
            raise Unreadable(f"git cannot read the object {sha}")
        size = int(header[2])
        read.append(out[end + 1 : end + 1 + size])
        at = end + 1 + size + 1
    return read


def export_commit(repo: Path, commit: str, into: Path) -> bool:
    """Write the files dbt reads from a commit's tree into `into`; False when it has no dbt
    project."""
    listed = git(repo, "ls-tree", "-r", "-z", "--full-tree", commit)
    if listed.returncode != 0:
        raise Unreadable(f"git ls-tree of {commit} failed: {first_line(listed)}")
    entries: dict[str, tuple[str, str]] = {}
    for line in listed.stdout.decode().split("\0"):
        if line:
            info, path = line.split("\t", 1)
            mode, _, sha = info.split()
            entries[path] = (mode, sha)
    if PROJECT_FILE not in entries:
        if any(posixpath.basename(p) == "dbt_project.yml" for p in entries):
            raise Unreadable(f"there is no dbt project at {PROJECT_FILE}")
        return False
    if entries[PROJECT_FILE][0] not in FILE_MODES:
        raise Unreadable(f"{PROJECT_FILE} is not a file")
    (project_text,) = blobs(repo, [entries[PROJECT_FILE][1]])
    folders = project_folders(project_text.decode())
    chosen = sorted(p for p in entries if read_by_dbt(p, folders))
    refuse_packages(chosen)
    for path in chosen:
        if entries[path][0] not in FILE_MODES:
            raise Unreadable(f"{path} is a link or a submodule, which the gate does not follow")
    for path, content in zip(chosen, blobs(repo, [entries[p][1] for p in chosen]), strict=True):
        (into / path).parent.mkdir(parents=True, exist_ok=True)
        (into / path).write_bytes(content)
    return True


def export_working(repo: Path, into: Path) -> None:
    """Write the files dbt reads from the working tree's tracked and new files into `into`."""
    project_file = repo / PROJECT_FILE
    if project_file.is_symlink() or not project_file.is_file():
        raise Unreadable(f"there is no dbt project at {PROJECT_FILE}")
    folders = project_folders(project_file.read_text())
    listed = git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    staged = git(repo, "ls-files", "-z", "--stage")
    for result in (listed, staged):
        if result.returncode != 0:
            raise Unreadable(f"git ls-files failed: {first_line(result)}")
    for line in staged.stdout.decode().split("\0"):
        if line:
            info, path = line.split("\t", 1)
            if read_by_dbt(path, folders) and info.split()[0] not in FILE_MODES:
                raise Unreadable(f"{path} is a link or a submodule, which the gate does not follow")
    chosen = sorted(
        p for p in set(listed.stdout.decode().split("\0")) - {""} if read_by_dbt(p, folders)
    )
    refuse_packages([p for p in chosen if (repo / p).exists()])
    root = repo.resolve()
    for name in chosen:
        source = repo / name
        if source.is_symlink():
            raise Unreadable(f"{name} is a link or a submodule, which the gate does not follow")
        if not source.exists():
            continue
        if not source.resolve().is_relative_to(root) or not source.is_file():
            raise Unreadable(f"{name} is not a file inside the clone")
        (into / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, into / name)


def environment(work: Path) -> dict[str, str]:
    """The fixed environment both parses run under: only the caller's PATH is inherited."""
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(work / "home"),
        "TMPDIR": str(work / "tmp"),
        "DBT_TARGET_PATH": str(work / "target"),
        "DBT_LOG_PATH": str(work / "logs"),
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
        "LEDGER_LAB_DUCKDB_PATH": str(work / DUCKDB_FILE),
    }


def parse_command(project: Path, report: Path) -> list[str]:
    return [
        sys.executable,
        "-I",
        str(Path(__file__).resolve()),
        "--parse",
        str(project),
        str(report),
    ]


def parse(tree: Path, work: Path, which: str, routed: bool = False) -> Parsed:
    """Run `dbt parse` on an exported tree; Unreadable on failure. The message never carries dbt's
    own output."""
    project = tree / PROJECT
    for folder in ("home", "tmp"):
        (work / folder).mkdir(parents=True, exist_ok=True)
    report = work / "report.json"

    def run() -> subprocess.CompletedProcess[bytes]:
        report.unlink(missing_ok=True)
        return subprocess.run(  # noqa: S603
            parse_command(project, report),
            capture_output=True,
            check=False,
            env=environment(work),
            cwd=work,
        )

    def unset(result: subprocess.CompletedProcess[bytes]) -> bool:
        if result.returncode != 0 or not report.is_file():
            return False
        return json.loads(report.read_text()).get("node_relation_unset") is True

    result, second = once_more(run, unset)
    retried = SECOND_PARSE if second else ""
    if result.returncode != 0 or not report.is_file():
        raise Unreadable(
            f"dbt could not parse the {which} tree (the parse ended with exit status"
            f" {result.returncode}){retried}"
        )
    found = json.loads(report.read_text())
    if found.get("error"):
        raise Unreadable(f"dbt could not parse the {which} tree ({found['error']}){retried}")
    refused = found["refused"] + (found["off_routes"] if routed else [])
    if refused:
        raise Unreadable("; ".join(refused))
    semantic = json.loads((work / "target" / "semantic_manifest.json").read_text())
    return Parsed(semantic, found["vars"], found["routes"])


def jinja_at(
    key: str, entry: object, renders: Callable[[tuple[str | int, ...]], bool]
) -> Iterator[str]:
    """Places in a raw YAML entry of `key` where dbt renders a Jinja string."""
    pending: list[tuple[tuple[str | int, ...], object]] = [((), entry)]
    while pending:
        path, value = pending.pop()
        if isinstance(value, dict):
            pending += [((*path, str(k)), v) for k, v in value.items()]
        elif isinstance(value, list):
            pending += [((*path, n), v) for n, v in enumerate(value)]
        elif isinstance(value, str) and any(mark in value for mark in JINJA):
            wording = path[-1:] == ("description",) and (
                key in READ_KEYS and path[:1] != ("metrics",)
            )
            if renders(path) or (path[-1:] == ("description",) and not wording):
                yield ".".join(str(p) for p in path)


def yaml_strings(value: object) -> Iterator[str]:
    """Every string of a decoded YAML document, keys included."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            pending += [*item.keys(), *item.values()]
        elif isinstance(item, list):
            pending += item


def invocation_reads(path: str, *texts: str) -> list[str]:
    """The refused reads of the dbt invocation (`INVOCATION`) in a file's text or YAML strings."""
    from dbt_common.clients.jinja import get_environment
    from jinja2 import TemplateSyntaxError

    lexer = get_environment().lexer
    read: set[str] = set()
    routes: set[str] = set()
    for text in texts:
        if not any(mark in text for mark in JINJA):
            continue
        try:
            tokens = list(lexer.tokenize(text))
        except TemplateSyntaxError as error:
            return [
                f"{path}: its Jinja does not lex (line {error.lineno}), so the gate cannot read"
                " what it runs, which the gate refuses"
            ]
        read |= {t.value for t in tokens if t.type == "name" and t.value in INVOCATION}
        read |= {
            word
            for t in tokens
            if t.type == "string"
            for word in INVOCATION_WORD.findall(str(t.value))
        }
        routes |= invocation_routes([(t.type, str(t.value)) for t in tokens])
    return [
        f"{path}: its Jinja reads {name}, which differs between the gate's parse and a real build,"
        " which the gate refuses"
        for name in sorted(read)
    ] + [
        f"{path}: its Jinja reaches what dbt holds by {route}, which the gate cannot follow to the"
        " invocation and refuses"
        for route in sorted(routes)
    ]


def invocation_routes(tokens: list[tuple[str, str]]) -> set[str]:
    """The ways Jinja reaches the invocation other than by a name in `INVOCATION`."""
    routes: set[str] = set()
    padded = [*tokens, ("eof", ""), ("eof", "")]
    for n, (kind, value) in enumerate(tokens):
        (next_kind, _), (follow_kind, follow) = padded[n + 1], padded[n + 2]
        attribute = follow if next_kind == "dot" and follow_kind == "name" else None
        if kind in ("name", "string") and value.startswith("__"):
            routes.add(f"a name opening with __ ({value})")
        if kind != "name":
            continue
        if value == "dbt" and (attribute is None or attribute in MAPPING_METHODS):
            routes.add("a key of dbt's macros")
        if value == "adapter" and attribute is None:
            routes.add("the adapter other than by an attribute")
        if value == "adapter" and attribute == "config":
            routes.add("the adapter's config")
        if value == "adapter" and attribute == "dispatch":
            call = [k for k, _ in padded[n + 3 : n + 6]]
            if call[:2] != ["lparen", "string"] or call[2] not in ("rparen", "comma"):
                routes.add("a dispatch whose macro is not one string")
    return routes


def parse_and_refuse(project: Path, report: Path) -> int:
    """Run `dbt parse` in its own subprocess with the network refused, and write its report."""
    sys.path.insert(0, str(HERE / "offline"))
    from refusal import refuse_the_network  # pyright: ignore[reportMissingImports]

    sys.addaudithook(refuse_the_network)
    import dbt
    from dbt.cli.main import dbtRunner
    from dbt.clients.yaml_helper import load_yaml_text
    from dbt.contracts.files import FilePath, SchemaSourceFile
    from dbt.contracts.graph.manifest import Manifest
    from dbt.parser.schema_renderer import SchemaYamlRenderer

    tree = project.resolve().parent
    args = ["parse", "--no-partial-parse", "--no-use-colors", "--quiet", "--project-dir"]
    result = dbtRunner().invoke(
        [*args, str(project), "--profiles-dir", str(project), "--target", "local"]
    )
    manifest = result.result
    if not result.success or not isinstance(manifest, Manifest):
        error = failure(result.exception, project, tree)
        unset = node_relation_unset(str(result.exception))
        report.write_text(json.dumps({"error": error, "node_relation_unset": unset}))
        return 0
    project_file = load_yaml_text((project / "dbt_project.yml").read_text()) or {}
    project_vars = project_file.get("vars")
    installed = Path(dbt.__file__).resolve().parents[1]
    root = manifest.metadata.project_name
    read_by_semantics = {
        manifest.nodes[uid].name
        for model in manifest.semantic_models.values()
        for uid in model.depends_on.nodes
        if uid in manifest.nodes
    } | {node.name for node in manifest.nodes.values() if getattr(node, "time_spine", None)}
    refused = [
        f"{in_tree(project, macro.original_file_path, tree)}: macro {macro.name} decides relation"
        " names, which the gate does not compare"
        + (
            f", other than {SCHEMA_MACRO_NAME} with the gate's own text (semantics/versions.py)"
            if macro.name == SCHEMA_MACRO_NAME
            else ""
        )
        for macro in manifest.macros.values()
        if macro.package_name == root
        and names_relations(macro.name)
        and not allowed_macro(macro.name, macro.macro_sql)
    ]
    built = [
        node
        for node in manifest.nodes.values()
        if node.package_name == root and node.resource_type.value in BUILT
    ]
    macro_allowed = any(
        macro.package_name == root and allowed_macro(macro.name, macro.macro_sql)
        for macro in manifest.macros.values()
    )
    disabled = [
        node
        for versions_of in manifest.disabled.values()
        for node in versions_of
        if node.package_name == root and node.resource_type.value in PLACED
    ]
    refused += [
        f"{in_tree(project, node.original_file_path, tree)}: {node.resource_type.value}"
        f" {node.name} is disabled in the local parse, which the gate does not read"
        for node in disabled
    ]
    for node in [*manifest.nodes.values(), *disabled]:
        if node.package_name != root or node.resource_type.value not in PLACED:
            continue
        kind = node.resource_type.value
        what = f"{in_tree(project, node.original_file_path, tree)}: {kind} {node.name}"
        refused += unroutable(
            what,
            kind,
            {key: node.config.get(key) for key in PLACEMENT},
            dict(node.unrendered_config),
            dict(getattr(node, "config_call_dict", None) or {}),
            macro_allowed,
        )
    off_routes: list[str] = []
    for node in built:
        what = f"{in_tree(project, node.original_file_path, tree)}: {node.resource_type.value}"
        what += f" {node.name}"
        off_routes += off_route(what, node.original_file_path, node.config.schema)
    off_routes += off_tables(
        [
            (
                node.original_file_path,
                in_tree(project, node.original_file_path, tree),
                node.alias or node.name,
            )
            for node in built
        ]
    )
    schema_of = {node.unique_id: node.config.schema for node in built}
    routes = {
        "semantic_models": {
            model.name: next(
                (schema_of[uid] for uid in model.depends_on.nodes if uid in schema_of), None
            )
            for model in manifest.semantic_models.values()
        },
        "time_spines": {
            node.name: node.config.schema
            for node in built
            if getattr(node, "time_spine", None) is not None
        },
    }
    if routes_dbt_macros(project_file.get("dispatch")):
        refused.append(
            f"{PROJECT_FILE}'s dispatch sets where dbt's own macros are found, among them the"
            " ones that decide relation names, which the gate does not compare"
        )
    for file in manifest.files.values():
        if not isinstance(file.path, FilePath):
            continue
        found_at = Path(file.path.full_path).resolve()
        if found_at.is_relative_to(installed):
            continue
        if not found_at.is_relative_to(tree):
            refused.append("dbt read a file outside the tree")
            continue
        path = found_at.relative_to(tree).as_posix()
        # dbt renders the decoded YAML strings, not the raw text.
        rendered = (
            list(yaml_strings(file.dict_from_yaml))
            if isinstance(file, SchemaSourceFile)
            else [found_at.read_text(errors="replace")]
        )
        refused += invocation_reads(path, *rendered)
        if not isinstance(file, SchemaSourceFile):
            continue
        for key, entries in (file.dict_from_yaml or {}).items():
            if key not in SEMANTIC_KEYS and key not in READ_KEYS:
                continue
            renders = SchemaYamlRenderer({}, key).should_render_keypath
            for entry in entries if isinstance(entries, list) else []:
                name = entry.get("name") if isinstance(entry, dict) else None
                if key in READ_KEYS and name not in read_by_semantics:
                    continue
                for place in jinja_at(key, entry, renders):
                    refused.append(f"{path}: {key} {name} holds dbt Jinja at {place}")
    report.write_text(
        json.dumps(
            {
                "refused": sorted(set(refused)),
                "off_routes": sorted(off_routes),
                "vars": project_vars,
                "routes": routes,
            }
        )
    )
    return 0


def bigquery_environment() -> Path:
    """The `bigquery` group's environment, built from uv's cache when missing; GateError when it
    cannot be."""
    try:
        return group_env.environment(BIGQUERY_GROUP, repo=REPO)
    except group_env.UnbuiltError as e:
        raise GateError(group_failure(e.stderr) or str(e)) from e


def offline_environment(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The `bigquery` group's environment: the caller's, with proxies pointed at a closed port."""
    env = group_env.run_environment(bigquery_environment(), dict(os.environ))
    env |= {name: CLOSED for name in PROXIES}
    env |= {"NO_PROXY": "", "no_proxy": "", "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"}
    env["PYTHONPATH"] = str(HERE / "offline")
    return env | (extra or {})


def offline_command(*command: str) -> list[str]:
    return group_env.command(bigquery_environment(), *command)


def offline_run(
    *command: str, extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a command in the `bigquery` group's environment, with no network."""
    return subprocess.run(  # noqa: S603
        offline_command(*command),
        capture_output=True,
        text=True,
        check=False,
        cwd=REPO,
        env=offline_environment(extra),
    )


def group_failure(stderr: str) -> str | None:
    """Why the `bigquery` group could not run, or None when the failure is another one."""
    if NOT_CACHED in " ".join(stderr.split()):
        return NOT_CACHED_ADVICE
    return None


def probe_profile(tree: Path, project: str, location: str) -> Block:
    """One throwaway profile: the tree's BigQuery output with a stand-in token and an invented
    project."""
    try:
        name = yaml.safe_load((tree / PROJECT_FILE).read_text())["profile"]
        outputs = yaml.safe_load((tree / PROFILES_FILE).read_text())[name]["outputs"]
    except (OSError, yaml.YAMLError, KeyError, TypeError) as e:
        raise Unreadable(f"{PROFILES_FILE} names no outputs for the project's profile") from e
    found = [
        key
        for key, out in outputs.items()
        if isinstance(out, dict) and out.get("type") == BIGQUERY_TYPE
    ]
    if len(found) != 1:
        raise Unreadable(f"{PROFILES_FILE} holds {len(found)} outputs of type bigquery, not one")
    (output,) = found
    literal = {
        key: value
        for key, value in outputs[output].items()
        if not (isinstance(value, str) and any(mark in value for mark in JINJA))
    }
    if not isinstance(literal.get("dataset"), str):
        raise Unreadable(f"{PROFILES_FILE}'s {output} output has no literal dataset")
    target = literal | PROBED | {"project": project, "location": location}
    return {name: {"target": output, "outputs": {output: target}}}


def bigquery_command(project: Path, work: Path) -> list[str]:
    return offline_command(
        "python", str(Path(__file__).resolve()), "--bigquery-parse", str(project), str(work)
    )


def start_bigquery(
    tree: Path, work: Path, probe: tuple[str, str] = PROBES[0]
) -> subprocess.Popen[str]:
    """Start dbt-bigquery's parse on one probe in its own process group, to end it whole."""
    (work / "profiles").mkdir(parents=True, exist_ok=True)
    profile = probe_profile(tree, *probe)
    (work / "profiles" / "profiles.yml").write_text(yaml.safe_dump(profile))
    return subprocess.Popen(  # noqa: S603
        bigquery_command(tree / PROJECT, work),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        cwd=REPO,
        env=offline_environment(),
        start_new_session=True,
    )


def end(child: subprocess.Popen[str]) -> None:
    if child.poll() is None:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()


@dataclass(frozen=True)
class Finished:
    found: Block | None
    status: int
    stderr: str


def bigquery_report(child: subprocess.Popen[str], work: Path) -> Finished:
    _, stderr = child.communicate()
    report = work / "report.json"
    ok = child.returncode == 0 and report.is_file()
    found = json.loads(report.read_text()) if ok else None
    return Finished(found, child.returncode, stderr or "")


def bigquery_refusals(
    child: subprocess.Popen[str], work: Path, restart: Callable[[], subprocess.Popen[str]]
) -> list[str]:
    """The placements the BigQuery parse refuses, each marked as BigQuery's."""
    started = [child]

    def run() -> Finished:
        if started:
            return bigquery_report(started.pop(), work)
        (work / "report.json").unlink(missing_ok=True)
        again = restart()
        try:
            return bigquery_report(again, work)
        finally:
            end(again)

    def unset(done: Finished) -> bool:
        return done.found is not None and done.found.get("node_relation_unset") is True

    done, second = once_more(run, unset)
    retried = SECOND_PARSE if second else ""
    found = done.found
    if found is None:
        reason = group_failure(done.stderr)
        if reason:
            raise GateError(reason)
        raise Unreadable(
            "dbt could not parse the working tree on a BigQuery target (the parse ended with exit"
            f" status {done.status}){retried}"
        )
    if found.get("error"):
        raise Unreadable(
            f"dbt could not parse the working tree on a BigQuery target ({found['error']}){retried}"
        )
    return [f"on BigQuery, {line}" for line in found["refused"]]


def parse_on_bigquery(project: Path, work: Path) -> int:
    """Run `dbt parse` on a probe's profile in the `bigquery` group; write where each node lands."""
    fixed = environment(work) | {name: CLOSED for name in PROXIES}
    os.environ.clear()
    os.environ.update(fixed)
    for folder in ("home", "tmp"):
        (work / folder).mkdir(parents=True, exist_ok=True)
    profile = yaml.safe_load((work / "profiles" / "profiles.yml").read_text())
    ((_, chosen),) = profile.items()
    output = chosen["outputs"][chosen["target"]]
    from dbt.cli.main import dbtRunner
    from dbt.contracts.graph.manifest import Manifest

    tree = project.resolve().parent
    args = ["parse", "--no-partial-parse", "--no-use-colors", "--quiet", "--project-dir"]
    result = dbtRunner().invoke([*args, str(project), "--profiles-dir", str(work / "profiles")])
    manifest = result.result
    report = work / "report.json"
    if not result.success or not isinstance(manifest, Manifest):
        error = failure(result.exception, project, tree)
        unset = node_relation_unset(str(result.exception))
        report.write_text(json.dumps({"error": error, "node_relation_unset": unset}))
        return 0
    root = manifest.metadata.project_name
    nodes = [
        Landed(
            node.resource_type.value,
            node.name,
            node.original_file_path,
            in_tree(project, node.original_file_path, tree),
            node.database,
            node.schema,
            node.alias or node.name,
            tuple(key for key in SIDE_SQL if side_sql(node.config, key)),
        )
        for node in [*manifest.nodes.values(), *manifest.functions.values()]
        if node.package_name == root and node.resource_type.value in OUTCOME_KINDS
    ]
    operations = [
        in_tree(project, node.original_file_path, tree)
        for node in manifest.nodes.values()
        if node.package_name == root and node.resource_type.value == OPERATION
    ]
    macros = [
        (macro.name, in_tree(project, macro.original_file_path, tree), macro.macro_sql)
        for macro in manifest.macros.values()
        if macro.package_name == root
    ]
    installed = {macro.name for macro in manifest.macros.values() if macro.package_name != root}
    landed = {f"{n.kind} {n.name}": [n.database, n.schema] for n in nodes}
    refused = placed_off(nodes, macros, installed, output["project"], output["dataset"])
    refused += [
        f"{place}: an on-run hook of the project runs SQL no parse places, which the gate refuses"
        for place in sorted(set(operations))
    ]
    report.write_text(json.dumps({"refused": refused, "landed": landed}))
    return 0


def side_sql(config: Any, key: str) -> bool:
    """Whether a node's config sets `key` to anything."""
    value = getattr(config, key, None)
    if value is None and hasattr(config, "get"):
        value = config.get(key)
    return bool(value)


def unprefixed(macro: str) -> str:
    """A macro's name without its `<prefix>__`."""
    return macro.split("__", 1)[-1]


def placed_off(
    nodes: list[Landed],
    macros: list[tuple[str, str, str]],
    installed: Collection[str],
    project: str,
    dataset: str,
) -> list[str]:
    """The working tree's placements that fall off the routing or the profile's project."""
    found: list[str] = []
    bases = {unprefixed(name) for name in installed}
    for name, place, text in macros:
        if allowed_macro(name, text):
            continue
        if name.startswith(MATERIALIZATION):
            found.append(
                f"{place}: macro {name} is a materialization of the project, whose writes no"
                " parse shows, which the gate refuses"
            )
        elif unprefixed(name) in bases:
            found.append(
                f"{place}: macro {name} overrides one of dbt's or dbt-bigquery's own macros, whose"
                " writes no parse shows, which the gate refuses"
            )
    built: list[tuple[str, str, str]] = []
    for node in nodes:
        where = node.schema
        if node.database != project:
            where += f" of the project {node.database}"
        what = f"{node.place}: {node.kind} {node.name}"
        found += [
            f"{what} sets {key}, which runs SQL no parse places, which the gate refuses"
            for key in node.side
        ]
        if not RELATION_NAME.fullmatch(node.relation):
            found.append(
                f"{what} names its relation {node.relation!r}, which holds a character other than"
                " a letter, a digit or `_`, which the gate refuses"
            )
        if node.kind == "test":
            if (node.database, node.schema) != (project, TEST_SCHEMA):
                found.append(
                    f"{what} is placed in {where}, where the gate holds a data test to"
                    f" {TEST_SCHEMA} of the profile's project"
                )
            continue
        built.append((node.path, node.place, node.relation))
        expected = route(node.path) or dataset
        if (node.database, node.schema) != (project, expected):
            found.append(
                f"{what} lands in {where}, where the gate's routing (semantics/versions.py"
                f" ROUTES) builds it in {expected} of the profile's project"
            )
    return sorted(set(found + off_tables(built)))


def allowed_macro(name: str, text: str) -> bool:
    """Whether a relation macro is the one `SCHEMA_MACRO` the gate allows."""
    return name == SCHEMA_MACRO_NAME and text == SCHEMA_MACRO


def folder_of(path: str) -> str | None:
    """The `ROUTES` folder holding a node at this path, or None."""
    found = [folder for folder in ROUTES if path == folder or path.startswith(folder + "/")]
    return found[0] if len(found) == 1 else None


def route(path: str) -> str | None:
    """The dataset `ROUTES` gives a node at this path, or None for the profile's dataset."""
    folder = folder_of(path)
    return ROUTES[folder].dataset if folder else None


def unroutable(
    what: str, kind: str, config: Block, unrendered: Block, in_call: Block, macro_allowed: bool
) -> list[str]:
    """Why a node's placement cannot be read from its parse, or None."""
    found: list[str] = []
    test = kind == "test"
    for key in PLACEMENT:
        if key in in_call and not (test and key == "alias"):
            found.append(
                f"{what} sets its {key} in a config() call (in its SQL, or a generic test's own"
                " config), which the gate does not read"
            )
        if key in unrendered and config.get(key) != unrendered[key]:
            found.append(
                f"{what} sets its {key} other than as the literal dbt renders (dbt Jinja, or a"
                " setting it overrides), which the gate does not compare"
            )
    for key in (*REFUSED_CONFIGS, *(("schema",) if test else ())):
        if unrendered.get(key) is None:
            continue
        alias = BIGQUERY_ALIASES.get(key)
        named = f" (dbt-bigquery's name for {alias}, which the local parse does not read)"
        found.append(
            f"{what} sets {key}{named if alias else ''}, which places it outside the gate's routing"
        )
    if not test and config.get("schema") is not None and not macro_allowed:
        found.append(
            f"{what} sets a schema while the project has no {SCHEMA_MACRO_NAME} with the gate's"
            " own text, so dbt would prefix it with the profile's dataset"
        )
    return found


def off_tables(nodes: list[tuple[str, str, str]]) -> list[str]:
    """Routed folders whose relations are not exactly their route's tables."""
    found: list[str] = []
    held: dict[str, list[str]] = {folder: [] for folder in ROUTES}
    for path, place, relation in sorted(nodes):
        folder = folder_of(path)
        if folder is None:
            continue
        held[folder].append(relation)
        if relation not in ROUTES[folder].tables:
            found.append(
                f"{place}: builds {relation} in {folder}, which the gate's routing"
                f" (semantics/versions.py ROUTES) holds to {', '.join(ROUTES[folder].tables)}"
            )
    for folder, relations in held.items():
        for table in ROUTES[folder].tables:
            if relations.count(table) != 1:
                found.append(
                    f"{folder} builds {table} {relations.count(table)} times, where the gate's"
                    " routing (semantics/versions.py ROUTES) holds it to once"
                )
    return found


def off_route(what: str, path: str, schema: object) -> list[str]:
    """A built node whose `schema` config is not the one `ROUTES` gives its path, or nothing."""
    expected = route(path)
    if schema == expected:
        return []
    where = f"schema {expected}" if expected else "the profile's dataset"
    return [
        f"{what} sets schema {schema!r}, where the gate's routing (semantics/versions.py ROUTES)"
        f" builds it in {where}"
    ]


def names_relations(macro: str) -> bool:
    """Whether a project macro of this name decides relation names."""
    return any(macro == name or macro.endswith(f"__{name}") for name in RELATION_MACROS)


def routes_dbt_macros(dispatch: object) -> bool:
    """Whether the `dispatch` setting reaches dbt's own macro namespace."""
    if dispatch is None:
        return False
    if not isinstance(dispatch, list):
        return True
    return any(
        not isinstance(entry, dict) or entry.get("macro_namespace") in (DBT_NAMESPACE, None)
        for entry in dispatch
    )


def in_tree(project: Path, original: str, tree: Path) -> str:
    place = (project / original).resolve()
    return (
        place.relative_to(tree).as_posix() if place.is_relative_to(tree) else "(outside the tree)"
    )


def failure(error: object, project: Path, tree: Path) -> str:
    """The gate's message for dbt's failure: the error class and any in-tree path, never dbt's
    text."""
    said = type(error).__name__ if error is not None else "it reported errors"
    node = getattr(error, "node", None)
    original = getattr(node, "original_file_path", None)
    if isinstance(original, str) and not posixpath.isabs(original):
        place = (project / original).resolve()
        if place.is_relative_to(tree):
            said += f" in {place.relative_to(tree).as_posix()}"
    return said


def normal(value: Any, drop: Collection[str] = ()) -> Any:
    """The value as compared: `drop` keys and dbt's placements left out, strings stripped."""
    if isinstance(value, dict):
        return {
            str(k): normal(v, drop) for k, v in value.items() if k not in drop and k not in PLACE
        }
    if isinstance(value, list):
        return [normal(v, drop) for v in value]
    if isinstance(value, str):
        return value.strip()
    return value


@dataclass
class Parts:
    metrics: set[str]
    measures: set[str]
    semantic_models: set[str]


def parts(metric: object, granularities: list[str]) -> Parts:
    """The metrics, measures and semantic models a parsed metric names."""
    from metricflow_semantic_interfaces.implementations.filters.where_filter import (
        PydanticWhereFilter,
    )
    from metricflow_semantic_interfaces.implementations.metric import (
        PydanticMetricAggregationParams,
        PydanticMetricInput,
        PydanticMetricInputMeasure,
    )

    found = Parts(set(), set(), set())

    def visit(value: object) -> None:
        if isinstance(value, PydanticMetricInput):
            found.metrics.add(value.name)
        elif isinstance(value, PydanticMetricInputMeasure):
            found.measures.add(value.name)
        elif isinstance(value, PydanticMetricAggregationParams):
            found.semantic_models.add(value.semantic_model)
        elif isinstance(value, PydanticWhereFilter):
            calls = value.call_parameter_sets(granularities).metric_call_parameter_sets
            found.metrics |= {call.metric_reference.element_name for call in calls}
        if isinstance(value, (list, tuple, set)):
            for inner in value:
                visit(inner)
        elif hasattr(value, "__fields__"):
            for field in getattr(value, "__fields__"):  # noqa: B009
                visit(getattr(value, field))

    visit(metric)
    return found


def definitions(
    manifest: Block, project_vars: object = None, routes: Block | None = None
) -> dict[str, Metric]:
    """Every metric's definition from a semantic manifest, with the vars and schemas it uses."""
    routes = routes or {}
    model_routes = routes.get("semantic_models") or {}
    from metricflow_semantic_interfaces.implementations.semantic_manifest import (
        PydanticSemanticManifest,
    )

    parsed = PydanticSemanticManifest.parse_obj(manifest)
    spines = manifest.get("project_configuration") or {}
    granularities = [
        g.name for s in parsed.project_configuration.time_spines for g in s.custom_granularities
    ]
    raw_metrics = {m["name"]: m for m in manifest.get("metrics") or []}
    raw_models = {m["name"]: m for m in manifest.get("semantic_models") or []}
    built = {m.name: parts(m, granularities) for m in parsed.metrics}
    time = normal({k: spines.get(k) for k in ("time_spines", "time_spine_table_configurations")})
    time["routes"] = normal(routes.get("time_spines") or {})
    found: dict[str, Metric] = {}
    for name, raw in raw_metrics.items():
        meta = (raw.get("config") or {}).get("meta") or {}
        closure = reached(name, built)
        own = normal(raw)
        own_meta = (own.get("config") or {}).get("meta")
        if isinstance(own_meta, dict):
            own["config"]["meta"] = {k: v for k, v in own_meta.items() if k not in UNVERSIONED_META}
        inputs = {}
        for each in sorted(closure - {name}):
            block = normal(raw_metrics[each], WORDING)
            (block.get("config") or {}).pop("meta", None)
            inputs[each] = block
        measures = set().union(*(built[m].measures for m in closure))
        definition = {
            "metric": own,
            "inputs": inputs,
            "semantic_models": semantic(closure, built, measures, raw_models, model_routes),
            "time_spines": time,
            "vars": normal(project_vars),
        }
        found[name] = Metric(meta.get("version"), meta.get("owner"), definition)
    return found


def reached(name: str, built: dict[str, Parts]) -> set[str]:
    """The metric and every metric it is built from, transitively."""
    closure: set[str] = set()
    pending = [name]
    while pending:
        current = pending.pop()
        if current in closure:
            continue
        if current not in built:
            raise Unreadable(f"metric {name} is built from metric {current}, which is not defined")
        closure.add(current)
        pending += sorted(built[current].metrics - closure)
    return closure


def semantic(
    closure: set[str],
    built: dict[str, Parts],
    measures: set[str],
    models: dict[str, Block],
    routes: Block,
) -> dict[str, Block]:
    """The semantic models the metrics read, and those they join through a shared entity."""
    owners = {
        m["name"]: name for name, model in models.items() for m in model.get("measures") or []
    }
    entities = {
        name: {e["name"] for e in model.get("entities") or []} for name, model in models.items()
    }
    named = set().union(*(built[m].semantic_models for m in closure))
    reach = {owners[m] for m in measures} | named
    grown = True
    while grown:
        shared = set().union(*(entities[m] for m in reach))
        joined = {m for m, own in entities.items() if own & shared}
        grown = not joined <= reach
        reach |= joined
    found: dict[str, Block] = {}
    for name in sorted(reach):
        model = normal(models[name], WORDING)
        model["measures"] = [m for m in model.get("measures") or [] if m.get("name") in measures]
        model["route"] = normal(routes.get(name))
        found[name] = model
    return found


def read(tree: Path, work: Path, which: str, routed: bool = False) -> dict[str, Metric]:
    """The metrics dbt reads from an exported tree; Unreadable when it cannot be parsed."""
    parsed = parse(tree, work, which, routed)
    return definitions(parsed.manifest, parsed.vars, parsed.routes)


def valid_version(version: object) -> bool:
    return (
        isinstance(version, int) and not isinstance(version, bool) and 1 <= version <= MAX_VERSION
    )


def compare(
    published: dict[str, Metric], current: dict[str, Metric], base: str = BASE
) -> tuple[bool, str]:
    """Whether every metric of `current` keeps its version's promise against `published`."""
    found: list[str] = []
    for name, metric in sorted(current.items()):
        if not valid_version(metric.version):
            found.append(f"metric {name} has no version that is an integer from 1 to 2^53 - 1")
        if not isinstance(metric.owner, str) or not metric.owner.strip():
            found.append(f"metric {name} has no owner")
    changed: list[str] = []
    for name, old in sorted(published.items()):
        new = current.get(name)
        if new is None:
            found.append(f"metric {name} ({base} defines it) is gone or renamed")
            continue
        if not isinstance(new.version, int) or not valid_version(new.version):
            continue
        was = old.version if isinstance(old.version, int) and valid_version(old.version) else 0
        now = new.version
        if now < was:
            found.append(f"metric {name}'s version went down from {was} to {now}")
        elif new.digest != old.digest:
            if now == was:
                found.append(f"metric {name}'s definition changed and its version is still {was}")
            else:
                changed.append(f"{name} {was} to {now}")
    if found:
        lines = "\n".join(f"- {line}" for line in found)
        return (
            False,
            f"metric-versions: these metrics break their versions against {base}:\n{lines}",
        )
    if not published:
        return True, f"metric-versions: {base} defines no metric, so the first ones pass"
    report = f"metric-versions: {len(published)} metrics compared with {base} keep their versions"
    if changed:
        report += f"; changed with a new version: {', '.join(changed)}"
    new = sorted(current.keys() - published.keys())
    return True, report + (f"; new: {', '.join(new)}" if new else "")


_PUBLISHED: dict[str, dict[str, Metric]] = {}


def published_metrics(repo: Path, commit: str, base: str, work: Path) -> dict[str, Metric]:
    """`base`'s metrics, read from its exported tree."""
    key = tree_id(repo, commit)
    if key not in _PUBLISHED:
        tree = work / "tree"
        tree.mkdir()
        try:
            has_project = export_commit(repo, commit, tree)
            _PUBLISHED[key] = read(tree, work, f"{base}'s") if has_project else {}
        except Unreadable as e:
            raise GateError(f"{base}'s metrics cannot be read, so nothing is compared: {e}") from e
    return _PUBLISHED[key]


def check(repo: Path = REPO, base: str = BASE) -> tuple[bool, str]:
    """Compare the working tree's metrics with `base`'s."""
    commit = base_commit(repo, base)
    with tempfile.TemporaryDirectory(prefix="metric-versions-") as scratch:
        (Path(scratch) / "base").mkdir()
        (Path(scratch) / "work").mkdir()
        published = published_metrics(repo, commit, base, Path(scratch) / "base")
        tree = Path(scratch) / "work" / "tree"
        tree.mkdir()
        children: list[tuple[subprocess.Popen[str], Path, tuple[str, str]]] = []
        try:
            export_working(repo, tree)
            for n, probe in enumerate(PROBES):
                work = Path(scratch) / f"bigquery-{n}"
                children.append((start_bigquery(tree, work, probe), work, probe))
            current = read(tree, Path(scratch) / "work", "working", routed=True)
            refused = sorted(
                {
                    line
                    for child, folder, probe in children
                    for line in bigquery_refusals(
                        child, folder, partial(start_bigquery, tree, folder, probe)
                    )
                }
            )
            if refused:
                raise Unreadable("; ".join(refused))
        except Unreadable as e:
            return False, f"metric-versions: the working tree's metrics cannot be read: {e}"
        finally:
            for child, _, _ in children:
                end(child)
    return compare(published, current, base)


def stop(signum: int, _frame: object) -> None:
    """A termination ends the run as an exit does, removing its temporary folders."""
    sys.exit(128 + signum)


def main(argv: list[str], run: Callable[[], tuple[bool, str]] = check) -> int:
    if argv[:1] == ["--parse"] and len(argv) == 3:
        return parse_and_refuse(Path(argv[1]), Path(argv[2]))
    if argv[:1] == ["--bigquery-parse"] and len(argv) == 3:
        return parse_on_bigquery(Path(argv[1]), Path(argv[2]))
    signal.signal(signal.SIGTERM, stop)
    try:
        ok, report = run()
    except GateError as e:
        print(f"metric-versions: {e}", file=sys.stderr)
        return 1
    print(report, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
