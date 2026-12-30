"""Deterministic static extraction for dependencies, API endpoints, and imports.

Zero LLM tokens are used and NO code from the analyzed repository is ever executed.
"""

import ast
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Optional

from app.schemas import ApiEndpointItem, DependencyItem, RepoFile, RepoSnapshot

_REQ_LINE_RE = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]+\])?\s*([<>=!~]=?[^;#\s]+(?:\s*,\s*[<>=!~]=?[^;#\s]+)*)?"
)
_JS_ROUTE_RE = re.compile(
    r"\b(?:app|router|server|api|fastify)\s*\.\s*(get|post|put|patch|delete|options|head|all)\s*\(\s*['\"`]([^'\"`]+)['\"`]",
    re.IGNORECASE,
)
_JS_IMPORT_RE = re.compile(
    r"(?:import\s+(?:[\w*{}\s,]+\s+from\s+)?|require\s*\(\s*)['\"]([^'\"]+)['\"]"
)
_SETUP_PY_REQUIRES_RE = re.compile(
    r"install_requires\s*=\s*\[([^\]]*)\]", re.DOTALL
)
_QUOTED_STR_RE = re.compile(r"['\"]([^'\"]+)['\"]")


@dataclass
class StaticExtractionResult:
    dependencies: list[DependencyItem] = field(default_factory=list)
    api_endpoints: list[ApiEndpointItem] = field(default_factory=list)
    imports_by_file: dict[str, list[str]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def _parse_req_spec(spec: str) -> tuple[Optional[str], Optional[str]]:
    clean = spec.split(";", 1)[0].split("#", 1)[0].strip()
    if not clean or clean.startswith(("-", "git+", "http://", "https://")):
        return None, None
    match = _REQ_LINE_RE.match(clean)
    if not match:
        return None, None
    name = match.group(1).strip()
    version = match.group(2).strip() if match.group(2) else None
    return name, version


def _extract_requirements_txt(path: str, content: str) -> list[DependencyItem]:
    items: list[DependencyItem] = []
    kind = "dev" if "dev" in PurePosixPath(path.lower()).name else "runtime"
    for line in content.splitlines():
        name, version = _parse_req_spec(line)
        if not name:
            continue
        items.append(
            DependencyItem(
                name=name,
                version=version,
                ecosystem="python",
                kind=kind,
                source_file=path,
            )
        )
    return items


def _extract_package_json(path: str, content: str, warnings: list[str]) -> list[DependencyItem]:
    items: list[DependencyItem] = []
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        warnings.append(f"Could not parse JSON manifest: {path}")
        return items

    if not isinstance(data, dict):
        return items

    sections = (
        ("dependencies", "runtime"),
        ("devDependencies", "dev"),
        ("peerDependencies", "peer"),
        ("optionalDependencies", "optional"),
    )
    for section_key, kind in sections:
        section = data.get(section_key)
        if not isinstance(section, dict):
            continue
        for pkg_name, pkg_version in section.items():
            items.append(
                DependencyItem(
                    name=str(pkg_name),
                    version=str(pkg_version) if pkg_version is not None else None,
                    ecosystem="javascript",
                    kind=kind,
                    source_file=path,
                )
            )
    return items


def _extract_pyproject_toml(path: str, content: str, warnings: list[str]) -> list[DependencyItem]:
    items: list[DependencyItem] = []
    try:
        data = tomllib.loads(content)
    except tomllib.TOMLDecodeError:
        warnings.append(f"Could not parse TOML manifest: {path}")
        return items

    project = data.get("project")
    if isinstance(project, dict):
        for spec in project.get("dependencies") or []:
            if isinstance(spec, str):
                name, version = _parse_req_spec(spec)
                if name:
                    items.append(
                        DependencyItem(
                            name=name,
                            version=version,
                            ecosystem="python",
                            kind="runtime",
                            source_file=path,
                        )
                    )
        opt = project.get("optional-dependencies")
        if isinstance(opt, dict):
            for group, specs in opt.items():
                if not isinstance(specs, list):
                    continue
                kind = "dev" if any(k in group.lower() for k in ("dev", "test", "lint")) else "optional"
                for spec in specs:
                    if isinstance(spec, str):
                        name, version = _parse_req_spec(spec)
                        if name:
                            items.append(
                                DependencyItem(
                                    name=name,
                                    version=version,
                                    ecosystem="python",
                                    kind=kind,
                                    source_file=path,
                                )
                            )

    poetry = (data.get("tool") or {}).get("poetry") if isinstance(data.get("tool"), dict) else None
    if isinstance(poetry, dict):
        for section_key, kind in (("dependencies", "runtime"), ("dev-dependencies", "dev")):
            section = poetry.get(section_key)
            if isinstance(section, dict):
                for pkg_name, spec in section.items():
                    if str(pkg_name).lower() == "python":
                        continue
                    version = spec if isinstance(spec, str) else (
                        spec.get("version") if isinstance(spec, dict) else None
                    )
                    items.append(
                        DependencyItem(
                            name=str(pkg_name),
                            version=str(version) if version else None,
                            ecosystem="python",
                            kind=kind,
                            source_file=path,
                        )
                    )
    return items


def _extract_pipfile(path: str, content: str, warnings: list[str]) -> list[DependencyItem]:
    items: list[DependencyItem] = []
    try:
        data = tomllib.loads(content)
    except tomllib.TOMLDecodeError:
        warnings.append(f"Could not parse Pipfile: {path}")
        return items

    for section_key, kind in (("packages", "runtime"), ("dev-packages", "dev")):
        section = data.get(section_key)
        if not isinstance(section, dict):
            continue
        for pkg_name, spec in section.items():
            version = spec if isinstance(spec, str) else None
            items.append(
                DependencyItem(
                    name=str(pkg_name),
                    version=version,
                    ecosystem="python",
                    kind=kind,
                    source_file=path,
                )
            )
    return items


def _extract_setup_py(path: str, content: str) -> list[DependencyItem]:
    items: list[DependencyItem] = []
    for block in _SETUP_PY_REQUIRES_RE.findall(content):
        for spec in _QUOTED_STR_RE.findall(block):
            name, version = _parse_req_spec(spec)
            if name:
                items.append(
                    DependencyItem(
                        name=name,
                        version=version,
                        ecosystem="python",
                        kind="runtime",
                        source_file=path,
                    )
                )
    return items


def _const_str(node: Optional[ast.AST]) -> Optional[str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _join_route_prefix(prefix: str, route: str) -> str:
    if not prefix:
        return route or "/"
    clean_prefix = prefix.rstrip("/")
    clean_route = route if route.startswith("/") else f"/{route}"
    if clean_route == "/":
        return clean_prefix or "/"
    return f"{clean_prefix}{clean_route}"


def _extract_python_ast(
    path: str, content: str, warnings: list[str]
) -> tuple[list[ApiEndpointItem], list[str]]:
    endpoints: list[ApiEndpointItem] = []
    imports: list[str] = []

    try:
        tree = ast.parse(content, filename=path)
    except SyntaxError:
        warnings.append(f"Skipped AST parse due to syntax error: {path}")
        return endpoints, imports

    # Detect FastAPI APIRouter(prefix=...) / Flask Blueprint(url_prefix=...)
    prefixes: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            func = node.value.func
            func_name = func.id if isinstance(func, ast.Name) else (
                func.attr if isinstance(func, ast.Attribute) else ""
            )
            if func_name in {"APIRouter", "Blueprint"}:
                prefix_val = ""
                for kw in node.value.keywords:
                    if kw.arg in {"prefix", "url_prefix"}:
                        prefix_val = _const_str(kw.value) or ""
                for target in node.targets:
                    if isinstance(target, ast.Name) and prefix_val:
                        prefixes[target.id] = prefix_val

        # Imports
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module.split(".")[0])

    # Extract decorators on sync & async functions
    http_methods = {"get", "post", "put", "patch", "delete", "options", "head", "api_route", "route"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                    continue
                method_attr = dec.func.attr.lower()
                if method_attr not in http_methods:
                    continue
                owner_name = dec.func.value.id if isinstance(dec.func.value, ast.Name) else ""
                route_arg = _const_str(dec.args[0]) if dec.args else None
                if route_arg is None:
                    for kw in dec.keywords:
                        if kw.arg == "path":
                            route_arg = _const_str(kw.value)
                            break
                if route_arg is None:
                    continue

                full_path = _join_route_prefix(prefixes.get(owner_name, ""), route_arg)
                if method_attr in {"route", "api_route"}:
                    methods: list[str] = []
                    for kw in dec.keywords:
                        if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple, ast.Set)):
                            for elt in kw.value.elts:
                                val = _const_str(elt)
                                if val:
                                    methods.append(val.upper())
                    if not methods:
                        methods = ["GET"] if method_attr == "route" else ["ANY"]
                    framework = "Flask" if method_attr == "route" else "FastAPI"
                    for m in methods:
                        endpoints.append(
                            ApiEndpointItem(
                                method=m,
                                path=full_path,
                                handler=node.name,
                                file=path,
                                framework=framework,
                            )
                        )
                else:
                    endpoints.append(
                        ApiEndpointItem(
                            method=method_attr.upper(),
                            path=full_path,
                            handler=node.name,
                            file=path,
                            framework="FastAPI/Flask",
                        )
                    )

        # Django path("route/", view_func) / re_path(...)
        elif isinstance(node, ast.Call):
            func_name = node.func.id if isinstance(node.func, ast.Name) else (
                node.func.attr if isinstance(node.func, ast.Attribute) else ""
            )
            if func_name in {"path", "re_path"} and len(node.args) >= 2:
                route_str = _const_str(node.args[0])
                if route_str is None:
                    continue
                handler_node = node.args[1]
                handler_name = None
                if isinstance(handler_node, ast.Name):
                    handler_name = handler_node.id
                elif isinstance(handler_node, ast.Attribute):
                    handler_name = handler_node.attr
                elif isinstance(handler_node, ast.Call) and isinstance(handler_node.func, ast.Attribute):
                    handler_name = handler_node.func.attr
                endpoints.append(
                    ApiEndpointItem(
                        method="ANY",
                        path=route_str if route_str.startswith("/") else f"/{route_str}",
                        handler=handler_name,
                        file=path,
                        framework="Django",
                    )
                )

    # Deduplicate imports preserving order
    seen_imp: set[str] = set()
    unique_imports = [i for i in imports if i and not (i in seen_imp or seen_imp.add(i))]
    return endpoints, unique_imports[:25]


def _extract_js_ts(path: str, content: str) -> tuple[list[ApiEndpointItem], list[str]]:
    endpoints: list[ApiEndpointItem] = []

    for method, route in _JS_ROUTE_RE.findall(content):
        endpoints.append(
            ApiEndpointItem(
                method=method.upper(),
                path=route,
                file=path,
                framework="Express/Node",
            )
        )

    # Next.js file-based API routes
    lower_path = path.lower().replace("\\", "/")
    if "/api/" in f"/{lower_path}" or lower_path.startswith("api/"):
        posix = PurePosixPath(path)
        name_no_ext = posix.stem.lower()
        if "/pages/api/" in f"/{lower_path}" or lower_path.startswith("pages/api/"):
            idx = lower_path.find("pages/api/")
            rel = path[idx + len("pages/") :]
            route = "/" + re.sub(r"\.(js|jsx|ts|tsx|mjs|cjs)$", "", rel)
            route = route.removesuffix("/index") or "/api"
            endpoints.append(
                ApiEndpointItem(method="ANY", path=route, file=path, framework="Next.js")
            )
        elif ("/app/api/" in f"/{lower_path}" or lower_path.startswith("app/api/")) and name_no_ext == "route":
            idx = lower_path.find("app/api/")
            rel_dir = str(PurePosixPath(path[idx + len("app/") :]).parent)
            methods = re.findall(
                r"export\s+(?:async\s+)?function\s+(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b",
                content,
            )
            for m in (methods or ["ANY"]):
                endpoints.append(
                    ApiEndpointItem(method=m, path=f"/{rel_dir}", file=path, framework="Next.js App Router")
                )

    imports: list[str] = []
    seen: set[str] = set()
    for imp in _JS_IMPORT_RE.findall(content):
        if imp not in seen:
            seen.add(imp)
            imports.append(imp)

    return endpoints, imports[:25]


def _dedupe_dependencies(items: list[DependencyItem]) -> list[DependencyItem]:
    merged: dict[tuple[str, str], DependencyItem] = {}
    for item in items:
        key = (item.ecosystem.lower(), item.name.lower())
        existing = merged.get(key)
        if existing is None:
            merged[key] = item
        else:
            if not existing.version and item.version:
                existing.version = item.version
            if not existing.purpose and item.purpose:
                existing.purpose = item.purpose
    return list(merged.values())


def _dedupe_endpoints(items: list[ApiEndpointItem]) -> list[ApiEndpointItem]:
    merged: dict[tuple[str, str], ApiEndpointItem] = {}
    for item in items:
        norm_path = item.path.strip() or "/"
        if not norm_path.startswith("/"):
            norm_path = f"/{norm_path}"
        key = (item.method.upper(), norm_path)
        existing = merged.get(key)
        if existing is None:
            merged[key] = item.model_copy(update={"method": item.method.upper(), "path": norm_path})
        else:
            if not existing.handler and item.handler:
                existing.handler = item.handler
            if not existing.file and item.file:
                existing.file = item.file
            if not existing.framework and item.framework:
                existing.framework = item.framework
            if not existing.summary and item.summary:
                existing.summary = item.summary
    return list(merged.values())


def extract_static_facts(snapshot: RepoSnapshot) -> StaticExtractionResult:
    """Safely extract dependencies, API routes, and imports from fetched repo files."""
    deps: list[DependencyItem] = []
    endpoints: list[ApiEndpointItem] = []
    imports_by_file: dict[str, list[str]] = {}
    warnings: list[str] = []

    for rf in snapshot.files:
        if not rf.content:
            continue
        _process_file(rf, deps, endpoints, imports_by_file, warnings)

    return StaticExtractionResult(
        dependencies=_dedupe_dependencies(deps),
        api_endpoints=_dedupe_endpoints(endpoints),
        imports_by_file=imports_by_file,
        warnings=warnings,
    )


def _process_file(
    rf: RepoFile,
    deps: list[DependencyItem],
    endpoints: list[ApiEndpointItem],
    imports_by_file: dict[str, list[str]],
    warnings: list[str],
) -> None:
    content = rf.content or ""
    filename = PurePosixPath(rf.path.lower()).name

    if filename == "package.json":
        deps.extend(_extract_package_json(rf.path, content, warnings))
    elif filename in {"requirements.txt", "requirements-dev.txt"}:
        deps.extend(_extract_requirements_txt(rf.path, content))
    elif filename == "pyproject.toml":
        deps.extend(_extract_pyproject_toml(rf.path, content, warnings))
    elif filename == "pipfile":
        deps.extend(_extract_pipfile(rf.path, content, warnings))
    elif filename == "setup.py":
        deps.extend(_extract_setup_py(rf.path, content))

    if rf.language == "Python" and rf.path.lower().endswith(".py"):
        file_eps, file_imports = _extract_python_ast(rf.path, content, warnings)
        endpoints.extend(file_eps)
        if file_imports:
            imports_by_file[rf.path] = file_imports
    elif rf.language in {"JavaScript", "TypeScript"}:
        file_eps, file_imports = _extract_js_ts(rf.path, content)
        endpoints.extend(file_eps)
        if file_imports:
            imports_by_file[rf.path] = file_imports
