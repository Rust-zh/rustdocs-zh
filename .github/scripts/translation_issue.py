#!/usr/bin/env python3
"""Turn translation-review Issue Form submissions into manual/ PRs.

Usage (from the archive repository root):
    python3 .github/scripts/translation_issue.py gate
    python3 .github/scripts/translation_issue.py apply

The script only uses the Python standard library, git, gh and the pinned
doctor_cli binary.

Commands:
    gate   Read the GitHub event, classify it and write `action`/`selection`
           to $GITHUB_OUTPUT. Runs in a read-only workflow job.
    apply  Resolve the target unit, invoke `archive review set/clear`, run
           lightweight data checks and create/update the review PR. Runs in
           the write-enabled workflow job.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

COMMENT_MARKER = "<!-- rustdoctor-translation-bot -->"
MAINTAINER_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
DEFAULT_ISSUE_FORM_LABEL = "translation-review"
DEFAULT_APPROVED_LABEL = "approved"
BOT_LOGIN = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"

ACTION_SET = "set"
ACTION_ACCEPT_AUTO = "accept_auto"
ACTION_CLEAR = "clear"

ACTION_LABELS = {
    "提交/覆盖人工译文": ACTION_SET,
    "接受当前自动译文": ACTION_ACCEPT_AUTO,
    "清除人工覆盖": ACTION_CLEAR,
}
ACTION_DESCRIPTIONS = {
    ACTION_SET: "提交/覆盖人工译文",
    ACTION_ACCEPT_AUTO: "接受当前自动译文",
    ACTION_CLEAR: "清除人工覆盖（回退自动译文）",
}

# Field labels rendered by GitHub Issue Forms as `### <label>` sections.
FORM_FIELDS = [
    ("操作类型", "action"),
    ("文档页面 URL", "page_url"),
    ("root", "root"),
    ("crate", "crate"),
    ("条目路径或 item_id", "item"),
    ("kind", "kind"),
    ("新译文", "translation"),
    ("备注", "note"),
    ("确认", "confirm"),
]
FORM_FIELD_KEYS = {label: key for label, key in FORM_FIELDS}

UNIT_KINDS = {
    "module",
    "extern_crate",
    "use",
    "union",
    "struct",
    "field",
    "enum",
    "variant",
    "function",
    "trait",
    "trait_alias",
    "impl",
    "type_alias",
    "constant",
    "static",
    "extern_type",
    "macro",
    "proc_macro",
    "primitive",
    "assoc_const",
    "assoc_type",
}
KIND_ALIASES = {
    "module": "module",
    "mod": "module",
    "struct": "struct",
    "enum": "enum",
    "trait": "trait",
    "trait_alias": "trait_alias",
    "traitalias": "trait_alias",
    "function": "function",
    "fn": "function",
    "method": "function",
    "tymethod": "function",
    "field": "field",
    "structfield": "field",
    "struct_field": "field",
    "variant": "variant",
    "constant": "constant",
    "const": "constant",
    "static": "static",
    "type_alias": "type_alias",
    "typealias": "type_alias",
    "type": "type_alias",
    "assoc_const": "assoc_const",
    "associated_const": "assoc_const",
    "associatedconstant": "assoc_const",
    "assoc_type": "assoc_type",
    "associated_type": "assoc_type",
    "associatedtype": "assoc_type",
    "macro": "macro",
    "proc_macro": "proc_macro",
    "procmacro": "proc_macro",
    "derive": "proc_macro",
    "attr": "proc_macro",
    "attribute": "proc_macro",
    "union": "union",
    "primitive": "primitive",
    "impl": "impl",
    "extern_crate": "extern_crate",
    "extern_type": "extern_type",
    "use": "use",
}
RUSTDOC_PAGE_KINDS = {
    "struct": "struct",
    "enum": "enum",
    "trait": "trait",
    "traitalias": "trait_alias",
    "fn": "function",
    "macro": "macro",
    "constant": "constant",
    "static": "static",
    "type": "type_alias",
    "union": "union",
    "primitive": "primitive",
    "attr": "proc_macro",
    "derive": "proc_macro",
    "proc_macro": "proc_macro",
}
RUSTDOC_FRAGMENT_KINDS = {
    "method": "function",
    "tymethod": "function",
    "structfield": "field",
    "variant": "variant",
    "associatedconstant": "assoc_const",
    "associatedtype": "assoc_type",
}
NON_ITEM_FRAGMENT_PREFIXES = {
    "safety",
    "source",
    "examples",
    "panics",
    "errors",
    "implementations",
    "trait-implementations",
    "implementors",
    "blanket-implementations",
    "top",
    "search",
    "navigation",
    "main-content",
    "fields",
    "variants",
    "required-methods",
    "provided-methods",
    "required-associated-constants",
    "provided-associated-constants",
    "required-associated-types",
    "provided-associated-types",
}


class UserError(Exception):
    """An expected error caused by issue input or archive data."""


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name)
    if value is None or value == "":
        if default is not None:
            return default
        raise RuntimeError(f"missing environment variable {name}")
    return value


def issue_form_label() -> str:
    return os.environ.get("ISSUE_FORM_LABEL", DEFAULT_ISSUE_FORM_LABEL)


def approved_label() -> str:
    return os.environ.get("APPROVED_LABEL", DEFAULT_APPROVED_LABEL)


def clean_field(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == "`" and text[-1] == "`":
        text = text[1:-1].strip()
    return text


def normalize_kind_query(value: str) -> str:
    key = re.sub(r"[\s-]+", "_", clean_field(value).lower())
    kind = KIND_ALIASES.get(key)
    if kind is None or kind not in UNIT_KINDS:
        known = ", ".join(sorted(UNIT_KINDS))
        raise UserError(
            f"未知的 kind `{clean_field(value)}`；可用值：{known}；"
            "也支持 fn / method / structfield / associatedconstant 等别名。"
        )
    return kind


def crate_names_equal(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    return left.replace("-", "_") == right.replace("-", "_")


def load_event() -> dict:
    path = env("GITHUB_EVENT_PATH")
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def run_cmd(
    argv: list[str],
    *,
    cwd: Path | str | None = None,
    input_text: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    result = subprocess.run(
        argv,
        cwd=str(cwd) if cwd is not None else None,
        input=input_text,
        text=True,
        encoding="utf-8",
        capture_output=True,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(
            f"command failed ({result.returncode}): {' '.join(argv)}\n{detail}"
        )
    return result


def gh_api_json(
    endpoint: str, *, method: str | None = None, payload: dict | None = None
) -> object:
    with tempfile.TemporaryDirectory() as tmp:
        argv = ["gh", "api"]
        if method:
            argv += ["--method", method]
        argv.append(endpoint)
        if payload is not None:
            input_path = Path(tmp) / "payload.json"
            input_path.write_text(
                json.dumps(payload, ensure_ascii=False), encoding="utf-8", newline="\n"
            )
            argv += ["--input", str(input_path)]
        result = run_cmd(argv, check=False)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"gh api {endpoint} failed:\n{detail}")
    output = result.stdout.strip()
    if not output:
        return None
    return json.loads(output)


def gh_api_paginated(endpoint: str) -> list[dict]:
    result = run_cmd(
        ["gh", "api", "--paginate", "--slurp", endpoint],
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"gh api {endpoint} failed:\n{detail}")
    output = result.stdout.strip()
    if not output:
        return []
    data = json.loads(output)
    flattened: list[dict] = []
    if isinstance(data, list):
        for item in data:
            if isinstance(item, list):
                flattened.extend(item)
            elif isinstance(item, dict):
                flattened.append(item)
    elif isinstance(data, dict):
        flattened.append(data)
    return flattened


def write_outputs(values: dict[str, str]) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    lines = [f"{key}={value.replace(chr(10), ' ')}" for key, value in values.items()]
    if not path:
        for line in lines:
            print(line)
        return
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        for line in lines:
            handle.write(line + "\n")


def repo_slug() -> str:
    return env("GITHUB_REPOSITORY")


def label_names(issue: dict) -> set[str]:
    names: set[str] = set()
    for label in issue.get("labels") or []:
        if isinstance(label, dict) and isinstance(label.get("name"), str):
            names.add(label["name"])
        elif isinstance(label, str):
            names.add(label)
    return names


def load_issue(repo: str, number: int) -> dict:
    issue = gh_api_json(f"repos/{repo}/issues/{number}")
    if not isinstance(issue, dict):
        raise RuntimeError(f"unexpected issue response for #{number}")
    return issue


def is_translation_form_issue(issue: dict) -> bool:
    if issue_form_label() in label_names(issue):
        return True
    body = issue.get("body") or ""
    return "### 操作类型" in body and "### 确认" in body


def ensure_label(repo: str, name: str, color: str, description: str) -> None:
    labels = gh_api_paginated(f"repos/{repo}/labels?per_page=100")
    if any(label.get("name") == name for label in labels):
        return
    try:
        gh_api_json(
            f"repos/{repo}/labels",
            method="POST",
            payload={"name": name, "color": color, "description": description},
        )
    except RuntimeError:
        # Another issue's workflow may have created the label concurrently.
        labels = gh_api_paginated(f"repos/{repo}/labels?per_page=100")
        if not any(label.get("name") == name for label in labels):
            raise


def ensure_issue_label(
    repo: str,
    issue_number: int,
    labels: set[str],
    name: str,
    color: str,
    description: str,
) -> None:
    if name in labels:
        return
    ensure_label(repo, name, color, description)
    gh_api_json(
        f"repos/{repo}/issues/{issue_number}/labels",
        method="POST",
        payload={"labels": [name]},
    )


def upsert_status_comment(issue_number: int, body: str) -> None:
    repo = repo_slug()
    text = f"{COMMENT_MARKER}\n{body.strip()}\n"
    comments = gh_api_paginated(
        f"repos/{repo}/issues/{issue_number}/comments?per_page=100"
    )
    existing_id = None
    for comment in comments:
        user = comment.get("user") or {}
        comment_body = comment.get("body") or ""
        candidate_login = user.get("login") or ""
        if COMMENT_MARKER in comment_body and (
            candidate_login == BOT_LOGIN or user.get("type") == "Bot"
        ):
            existing_id = comment.get("id")
            break
    if existing_id is not None:
        gh_api_json(
            f"repos/{repo}/issues/comments/{existing_id}",
            method="PATCH",
            payload={"body": text},
        )
    else:
        gh_api_json(
            f"repos/{repo}/issues/{issue_number}/comments",
            method="POST",
            payload={"body": text},
        )


def cmd_gate() -> int:
    """Classify the event without needing any repository write access."""
    event_name = env("GITHUB_EVENT_NAME")
    event = load_event()
    raw_issue = event.get("issue") or {}
    issue_number = raw_issue.get("number")
    if not isinstance(issue_number, int) or issue_number <= 0:
        write_outputs({"action": "ignore", "selection": ""})
        return 0

    repo = repo_slug()
    issue = load_issue(repo, issue_number)
    labels = label_names(issue)
    if issue.get("pull_request") is not None or issue.get("state") != "open":
        write_outputs({"action": "ignore", "selection": ""})
        return 0
    if not is_translation_form_issue(issue):
        write_outputs({"action": "ignore", "selection": ""})
        return 0

    author_association = issue.get("author_association") or raw_issue.get(
        "author_association"
    )
    authorized = (
        author_association in MAINTAINER_ASSOCIATIONS
        or approved_label() in labels
    )

    if event_name == "issues":
        event_action = event.get("action")
        if event_action in {"opened", "reopened"}:
            action = "apply" if authorized else "wait"
        elif event_action == "edited":
            action = "apply" if authorized else "ignore"
        elif event_action == "labeled":
            label_name = (event.get("label") or {}).get("name")
            if label_name == approved_label():
                # Adding the approved label is the explicit approval gate.
                action = "apply"
            elif label_name == issue_form_label():
                action = "apply" if authorized else "wait"
            else:
                action = "ignore"
        else:
            action = "ignore"
        write_outputs({"action": action, "selection": ""})
        return 0

    if event_name == "issue_comment":
        if event.get("action") != "created":
            write_outputs({"action": "ignore", "selection": ""})
            return 0
        comment = event.get("comment") or {}
        user = comment.get("user") or {}
        login = user.get("login") or ""
        if user.get("type") == "Bot" or login.endswith("[bot]") or not login:
            write_outputs({"action": "ignore", "selection": ""})
            return 0
        comment_association = comment.get("author_association") or "NONE"
        body = (comment.get("body") or "").strip()

        if body == "/approve":
            action = (
                "approve"
                if comment_association in MAINTAINER_ASSOCIATIONS
                else "ignore"
            )
            write_outputs({"action": action, "selection": ""})
            return 0

        choose = re.fullmatch(r"/choose\s+([1-9][0-9]*)", body)
        if choose:
            issue_author = ((issue.get("user") or {}).get("login") or "").casefold()
            commenter_is_author = login.casefold() == issue_author
            commenter_allowed = (
                comment_association in MAINTAINER_ASSOCIATIONS or commenter_is_author
            )
            if commenter_allowed and authorized:
                write_outputs({"action": "apply", "selection": choose.group(1)})
            else:
                write_outputs({"action": "ignore", "selection": ""})
            return 0

    write_outputs({"action": "ignore", "selection": ""})
    return 0


# ---------------------------------------------------------------------------
# Issue Form parsing


def parse_issue_body(body: str) -> dict[str, str]:
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    sections: dict[str, list[str]] = {}
    current_key: str | None = None
    current_lines: list[str] = []

    def flush() -> None:
        if current_key is None:
            return
        lines = current_lines[:]
        while lines and lines[0].strip() == "":
            lines.pop(0)
        while lines and lines[-1].strip() == "":
            lines.pop()
        sections[current_key] = lines

    for line in text.split("\n"):
        match = re.fullmatch(r"###\s+(.+?)\s*", line)
        if match and match.group(1) in FORM_FIELD_KEYS:
            flush()
            label = match.group(1)
            key = FORM_FIELD_KEYS[label]
            if key in sections:
                raise UserError(
                    f"issue 正文中发现重复字段 `### {label}`。"
                    "请在译文中避免出现以 `### 字段名` 开头的行"
                    "（可使用 #### 或更低级标题），或重新提交表单。"
                )
            current_key = key
            current_lines = []
            continue
        if current_key is not None:
            current_lines.append(line)
    flush()

    if "action" not in sections:
        raise UserError(
            "无法解析 Issue Form 内容：缺少 `### 操作类型` 等表单字段。"
            "请通过“译文修订”Issue Form 提交，或编辑 issue 补齐字段。"
        )

    fields: dict[str, str] = {}
    for label, key in FORM_FIELDS:
        lines = sections.get(key, [])
        raw = "\n".join(lines)
        if raw.strip() == "_No response_":
            raw = ""
        if key in {"translation"}:
            # Preserve markdown/multiline content; only remove wrapper blank lines.
            fields[key] = raw
        else:
            fields[key] = raw.strip()
    return fields


def translate_action(value: str) -> str:
    action = ACTION_LABELS.get(value)
    if action is None:
        known = "、".join(f"`{label}`" for label in ACTION_LABELS)
        raise UserError(f"未知的操作类型 `{value}`；可选值为 {known}")
    return action


def validate_confirm(confirm_text: str) -> None:
    if not re.search(r"(?m)^\s*-\s*\[[xX]\]\s+\S", confirm_text):
        raise UserError("请勾选“我确认这是对译文的人工修订”确认项后再提交。")


# ---------------------------------------------------------------------------
# URL and unit resolution


def parse_crate_spec(spec: str) -> tuple[str | None, str | None]:
    text = spec.strip()
    if not text:
        return None, None
    if "@" in text:
        name, version = text.rsplit("@", 1)
        return (name.strip() or None), (version.strip() or None)
    return text, None


def parse_doc_url(url: str) -> dict:
    """Parse a rustdocs-zh page URL into crate/version/item path/kind."""
    split = urlsplit(clean_field(url))
    parts = [part for part in unquote(split.path).split("/") if part]
    docs_index = None
    for index in range(len(parts) - 2):
        if parts[index] != "docs":
            continue
        version_candidate = parts[index + 2]
        if version_candidate == "latest" or re.fullmatch(
            r"v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", version_candidate
        ):
            docs_index = index
            break
    if docs_index is None:
        raise UserError(
            "无法从“文档页面 URL”定位 `docs/<crate>/<version>/...`，"
            "请确认粘贴的是中文文档页面地址，或改用 root/crate/条目路径字段。"
        )

    crate = parts[docs_index + 1]
    crate_path = crate.replace("-", "_")
    version_raw = parts[docs_index + 2]
    rest = parts[docs_index + 3 :]
    if not rest:
        raise UserError(
            "文档页面 URL 缺少 crate 文档路径；请粘贴具体条目页面，"
            "或改用 root/crate/条目路径字段。"
        )
    filename = rest[-1]
    if not filename.endswith(".html"):
        raise UserError(
            f"文档页面 URL 不是 HTML 文档页：`{filename}`；"
            "请粘贴具体条目页面，或改用 root/crate/条目路径字段。"
        )
    stem = filename[: -len(".html")]
    modules = rest[:-1]
    if modules and modules[0] in {crate, crate_path}:
        modules = modules[1:]
    if (modules and modules[0] == "src") or filename.endswith(".rs.html"):
        raise UserError(
            "文档页面 URL 指向源码而不是文档条目；"
            "请粘贴具体条目文档页，或改用 root/crate/条目路径/item_id 字段。"
        )

    if stem == "index":
        kind = "module"
        item_path = "::".join([crate_path] + modules)
    else:
        if "." not in stem:
            raise UserError(
                f"无法识别 rustdoc 页面类型：`{filename}`；"
                "请粘贴具体条目页面，或改用 root/crate/条目路径/item_id 字段。"
            )
        token, name = stem.split(".", 1)
        kind = RUSTDOC_PAGE_KINDS.get(token)
        if kind is None:
            raise UserError(
                f"不支持的 rustdoc 页面类型 `{token}`（{filename}）；"
                "请改用 root/crate/条目路径/item_id 字段。"
            )
        if token == "macro" and name.endswith("!"):
            name = name[:-1]
        item_path = "::".join([crate_path] + modules + [name])

    fragment = unquote(split.fragment)
    if fragment and "." in fragment:
        prefix, member = fragment.split(".", 1)
        member = re.sub(r"-\d+$", "", member)
        fragment_kind = RUSTDOC_FRAGMENT_KINDS.get(prefix)
        if fragment_kind is not None:
            item_path = f"{item_path}::{member}"
            kind = fragment_kind
        elif prefix not in NON_ITEM_FRAGMENT_PREFIXES:
            # Unknown anchors may be normal section headings; ignore them and
            # keep the page item instead of guessing an associated item.
            pass

    return {
        "crate": crate,
        "version": None if version_raw == "latest" else version_raw,
        "path": item_path,
        "kind": kind,
    }


def strip_angle_groups(text: str) -> str:
    output: list[str] = []
    depth = 0
    for char in text:
        if char == "<":
            depth += 1
        elif char == ">":
            if depth > 0:
                depth -= 1
            else:
                output.append(char)
        elif depth == 0:
            output.append(char)
    return "".join(output).strip()


def split_path_segments(path: str) -> list[str]:
    segments: list[str] = []
    current: list[str] = []
    depth = 0
    index = 0
    while index < len(path):
        if path.startswith("::", index) and depth == 0:
            segments.append("".join(current))
            current = []
            index += 2
            continue
        char = path[index]
        if char == "<":
            depth += 1
        elif char == ">" and depth > 0:
            depth -= 1
        current.append(char)
        index += 1
    segments.append("".join(current))
    return segments


def split_qualified_segment(segment: str) -> tuple[str, str] | None:
    text = segment.strip()
    if not text.startswith("<"):
        return None
    depth = 0
    end = None
    for index, char in enumerate(text):
        if char == "<":
            depth += 1
        elif char == ">":
            if depth == 0:
                return None
            depth -= 1
            if depth == 0:
                end = index
                break
    if end != len(text) - 1:
        return None
    inner = text[1:-1]
    match = re.search(r"\s+as\s+", inner)
    if match is None:
        return None
    return inner[: match.start()], inner[match.end() :]


def clean_type_base(text: str) -> str:
    base = strip_angle_groups(text)
    previous = None
    while base and base != previous:
        previous = base
        base = base.lstrip("&").strip()
        base = re.sub(r"^'[A-Za-z_][A-Za-z0-9_]*\s+", "", base)
        base = re.sub(r"^(?:mut|dyn|impl|const)\s+", "", base)
    return base.strip()


def path_aliases(path: str) -> set[str]:
    raw = clean_field(path)
    while raw.startswith("::"):
        raw = raw[2:]
    aliases: set[str] = {raw} if raw else set()
    normalized_parts: list[str] = []
    trait_parts: list[str] = []
    has_qualified = False
    for segment in split_path_segments(raw):
        qualified = split_qualified_segment(segment)
        if qualified is not None:
            has_qualified = True
            self_type, trait_type = qualified
            self_base = clean_type_base(self_type)
            trait_base = clean_type_base(trait_type)
            trait_last = trait_base.split("::")[-1].strip() if trait_base else ""
            if self_base:
                normalized_parts.append(self_base)
            if trait_last:
                trait_parts.append(trait_last)
        else:
            base = strip_angle_groups(segment).strip()
            if base:
                normalized_parts.append(base)
                trait_parts.append(base)
    normalized = "::".join(normalized_parts)
    if normalized:
        aliases.add(normalized)
    if has_qualified:
        trait_normalized = "::".join(trait_parts)
        if trait_normalized:
            aliases.add(trait_normalized)
    return aliases


def collect_candidates(archive_dir: Path) -> list[dict]:
    projects_dir = archive_dir / "projects"
    if not projects_dir.is_dir():
        raise UserError(f"归档仓库缺少 projects/ 目录：{projects_dir}")
    merged: dict[tuple[str, str, str, str, str], dict] = {}
    units_cache: dict[str, list[dict]] = {}
    for manifest_path in sorted(projects_dir.glob("*/manifest.json")):
        root = manifest_path.parent.name
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise UserError(f"无法读取 {manifest_path.relative_to(archive_dir)}：{error}") from error
        store_root = manifest.get("store_root", "../../")
        store_dir = (manifest_path.parent / store_root).resolve()
        crates = manifest.get("crates") or {}
        for crate_key in sorted(crates):
            entry = crates[crate_key]
            if not entry.get("active"):
                continue
            crate_dir = (store_dir / entry["dir"]).resolve()
            crate_dir_key = str(crate_dir)
            units = units_cache.get(crate_dir_key)
            if units is None:
                units_path = crate_dir / "units.jsonl"
                if not units_path.is_file():
                    units = []
                else:
                    units = []
                    try:
                        lines = units_path.read_text(encoding="utf-8").splitlines()
                    except OSError as error:
                        raise UserError(
                            f"无法读取 {units_path.relative_to(archive_dir)}：{error}"
                        ) from error
                    for line_number, line in enumerate(lines, start=1):
                        if not line.strip():
                            continue
                        try:
                            units.append(json.loads(line))
                        except json.JSONDecodeError as error:
                            raise UserError(
                                f"{units_path.relative_to(archive_dir)}:{line_number}: {error}"
                            ) from error
                units_cache[crate_dir_key] = units
            if not units:
                continue
            manual_file = store_dir / "manual" / f"{entry['crate_name']}.jsonl"
            for unit in units:
                key = (
                    crate_dir_key,
                    crate_key,
                    unit["item_id"],
                    unit["path"],
                    unit["kind"],
                )
                existing = merged.get(key)
                if existing is None:
                    merged[key] = {
                        "roots": [root],
                        "root": root,
                        "crate_key": crate_key,
                        "crate_name": entry["crate_name"],
                        "version": entry["version"],
                        "crate_dir": crate_dir_key,
                        "manual_file": str(manual_file),
                        "item_id": unit["item_id"],
                        "path": unit["path"],
                        "kind": unit["kind"],
                        "source": unit.get("source", ""),
                        "source_hash": unit["source_hash"],
                    }
                elif root not in existing["roots"]:
                    existing["roots"].append(root)
    candidates = list(merged.values())
    for candidate in candidates:
        candidate["roots"] = sorted(set(candidate["roots"]))
        candidate["root"] = candidate["roots"][0]
    return candidates


def candidate_sort_key(candidate: dict) -> tuple:
    return (
        candidate["path"],
        candidate["kind"],
        candidate["crate_name"],
        candidate["version"],
        candidate["crate_dir"],
        candidate["item_id"],
        ",".join(candidate["roots"]),
    )


def available_summary(raw_candidates: list[dict]) -> str:
    roots = sorted(
        {root for candidate in raw_candidates for root in candidate["roots"]}
    )
    crates = sorted(
        {
            f"{candidate['crate_name']}@{candidate['version']}"
            for candidate in raw_candidates
        }
    )
    roots_text = "、".join(roots) if roots else "（无）"
    crates_text = "、".join(crates[:30]) if crates else "（无）"
    if len(crates) > 30:
        crates_text += " …"
    return f"当前可用 root：{roots_text}；active crate：{crates_text}"


def match_item(
    candidates: list[dict], item_query: str
) -> tuple[list[dict], str]:
    query = clean_field(item_query)
    exact_id = [candidate for candidate in candidates if candidate["item_id"] == query]
    if exact_id:
        return exact_id, "item_id"

    exact_path = [candidate for candidate in candidates if candidate["path"] == query]
    if exact_path:
        return exact_path, "精确路径"

    query_aliases = path_aliases(query)
    normalized_matches = [
        candidate
        for candidate in candidates
        if path_aliases(candidate["path"]) & query_aliases
    ]
    if normalized_matches:
        return normalized_matches, "规范化路径"

    suffix_queries = [alias.lstrip(":") for alias in query_aliases if alias]
    if suffix_queries:
        suffix_matches = []
        for candidate in candidates:
            candidate_aliases = path_aliases(candidate["path"])
            for suffix in suffix_queries:
                if any(
                    alias == suffix or alias.endswith("::" + suffix)
                    for alias in candidate_aliases
                ):
                    suffix_matches.append(candidate)
                    break
        if suffix_matches:
            return suffix_matches, "路径后缀"
    return [], ""


def resolve_candidates(
    archive_dir: Path, fields: dict[str, str]
) -> tuple[list[dict], list[dict], str, dict]:
    page_url = clean_field(fields.get("page_url", ""))
    explicit_root = clean_field(fields.get("root", ""))
    explicit_crate = clean_field(fields.get("crate", ""))
    explicit_item = clean_field(fields.get("item", ""))
    explicit_kind = clean_field(fields.get("kind", ""))

    if explicit_item:
        item_query = explicit_item
        kind_query = normalize_kind_query(explicit_kind) if explicit_kind else None
        crate_name_query, version_query = parse_crate_spec(explicit_crate)
        source = "显式条目字段"
    else:
        if not page_url:
            raise UserError(
                "请填写“条目路径或 item_id”，或在“文档页面 URL”中粘贴文档页面地址。"
            )
        url_info = parse_doc_url(page_url)
        item_query = url_info["path"]
        kind_query = (
            normalize_kind_query(explicit_kind)
            if explicit_kind
            else url_info.get("kind")
        )
        explicit_crate_name, explicit_version = parse_crate_spec(explicit_crate)
        if explicit_crate_name:
            crate_name_query = explicit_crate_name
            if explicit_version:
                version_query = explicit_version
            elif crate_names_equal(explicit_crate_name, url_info["crate"]):
                version_query = url_info.get("version")
            else:
                version_query = None
        else:
            crate_name_query = url_info["crate"]
            version_query = explicit_version or url_info.get("version")
        source = "文档页面 URL"

    root_query = explicit_root or None
    raw_candidates = collect_candidates(archive_dir)
    filtered = []
    for candidate in raw_candidates:
        if root_query and root_query not in candidate["roots"]:
            continue
        if crate_name_query and not crate_names_equal(
            candidate["crate_name"], crate_name_query
        ):
            continue
        if version_query and candidate["version"] != version_query:
            continue
        if kind_query and candidate["kind"] != kind_query:
            continue
        candidate = dict(candidate)
        if root_query:
            candidate["root"] = root_query
        else:
            candidate["root"] = candidate["roots"][0]
        filtered.append(candidate)

    if not filtered:
        description = [
            f"定位方式={source}",
            f"root=`{root_query or '（自动）'}`",
            f"crate=`{crate_name_query or '（自动）'}`",
            f"version=`{version_query or '（自动）'}`",
            f"条目=`{item_query}`",
            f"kind=`{kind_query or '（自动）'}`",
        ]
        raise UserError(
            "没有找到匹配的翻译条目。"
            + "，".join(description)
            + "。请检查字段后编辑 issue 重试；"
            + available_summary(raw_candidates)
        )

    matches, match_kind = match_item(filtered, item_query)
    if not matches:
        description = [
            f"定位方式={source}",
            f"条目=`{item_query}`",
            f"crate=`{crate_name_query or '（自动）'}`",
            f"kind=`{kind_query or '（自动）'}`",
        ]
        raise UserError(
            "在 active crate 中找不到该条目路径或 item_id。"
            + "，".join(description)
            + "。请检查拼写，或填写页面 URL/精确 item_id 后编辑 issue 重试。"
        )
    matches = [dict(candidate) for candidate in matches]
    matches.sort(key=candidate_sort_key)
    info = {
        "source": source,
        "match_kind": match_kind,
        "item_query": item_query,
        "root_query": root_query,
        "crate_name_query": crate_name_query,
        "version_query": version_query,
        "kind_query": kind_query,
    }
    return matches, raw_candidates, match_kind, info


def candidate_line(index: int, candidate: dict) -> str:
    roots = ",".join(candidate["roots"])
    source_preview = " ".join(candidate.get("source", "").split())
    if len(source_preview) > 120:
        source_preview = source_preview[:117] + "..."
    lines = [
        f"{index}. root=`{candidate['root']}`"
        f" (roots: {roots}) crate=`{candidate['crate_key']}`"
        f" path=`{candidate['path']}` kind=`{candidate['kind']}`"
        f" item_id=`{candidate['item_id']}`"
        f" source_hash=`{candidate['source_hash']}`"
    ]
    if source_preview:
        lines.append(f"   - source: {json.dumps(source_preview, ensure_ascii=False)}")
    return "\n".join(lines)


def candidates_message(candidates: list[dict], heading: str) -> str:
    limit = 30
    lines = [heading, ""]
    for index, candidate in enumerate(candidates[:limit], start=1):
        lines.append(candidate_line(index, candidate))
    if len(candidates) > limit:
        lines.append(f"... 另有 {len(candidates) - limit} 个候选未显示，请补充条件。")
    lines.append("")
    lines.append(
        "请回复 `/choose <编号>` 选择（仅 issue 作者或维护者可选择），"
        "或编辑 issue 填写更精确的 root/crate/条目路径/kind 后等待自动重跑。"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Applying mutations and opening the PR


def restore_worktree(archive_dir: Path) -> None:
    run_cmd(["git", "reset", "--hard", "origin/main"], cwd=archive_dir, check=False)
    run_cmd(
        ["git", "clean", "-fd", "--", "manual"], cwd=archive_dir, check=False
    )


def find_open_pr(repo: str, branch: str) -> dict | None:
    result = run_cmd(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            repo,
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,url,title",
        ],
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"gh pr list failed:\n{detail}")
    data = json.loads(result.stdout.strip() or "[]")
    if isinstance(data, list) and data:
        return data[0]
    return None


def review_command(
    doctor: str,
    action_kind: str,
    candidate: dict,
    translation: str,
    note: str,
    temp_dir: Path,
) -> list[str]:
    target = [
        "--archive",
        ".",
        "--root",
        candidate["root"],
        "--crate",
        candidate["crate_key"],
        "--item",
        candidate["item_id"],
        "--kind",
        candidate["kind"],
    ]
    command = [doctor, "archive", "review"]
    if action_kind == ACTION_SET:
        translation_path = temp_dir / "translation.txt"
        translation_path.write_text(translation, encoding="utf-8", newline="\n")
        command += [
            "set",
            *target,
            f"--translation-file={translation_path}",
        ]
        if note:
            command.append(f"--note={note}")
    elif action_kind == ACTION_ACCEPT_AUTO:
        command += ["set", *target, "--accept-auto"]
        if note:
            command.append(f"--note={note}")
    elif action_kind == ACTION_CLEAR:
        command += ["clear", *target]
    else:
        raise UserError(f"unknown action {action_kind!r}")
    return command


def read_manual_record(
    manual_file: Path, item_id: str, source_hash: str
) -> dict | None:
    if not manual_file.is_file():
        return None
    for line in manual_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            record.get("item_id") == item_id
            and record.get("source_hash") == source_hash
        ):
            return record
    return None


def fence_block(text: str, language: str = "") -> str:
    cleaned = text.rstrip("\n")
    if not cleaned:
        return "（空）"
    runs = re.findall(r"`+", cleaned)
    fence_len = max([len(run) + 1 for run in runs] + [3])
    fence = "`" * fence_len
    return f"{fence}{language}\n{cleaned}\n{fence}"


def build_pr_body(
    issue_number: int,
    issue: dict,
    fields: dict,
    action_kind: str,
    candidate: dict,
    manual_record: dict | None,
) -> str:
    source = candidate.get("source", "")
    roots = ",".join(candidate["roots"])
    lines = [
        f"此 PR 由 Issue #{issue_number} 的译文修订表单自动生成。",
        "",
        f"- 操作：{ACTION_DESCRIPTIONS[action_kind]}",
        f"- root：`{candidate['root']}`（roots: {roots}）",
        f"- crate：`{candidate['crate_key']}`",
        f"- 条目路径：`{candidate['path']}`",
        f"- kind：`{candidate['kind']}`",
        f"- item_id：`{candidate['item_id']}`",
        f"- source_hash：`{candidate['source_hash']}`",
        f"- issue 作者：@{((issue.get('user') or {}).get('login') or 'unknown')}",
        "",
        "### 原文",
        "",
        fence_block(source, "text"),
        "",
        "### manual 记录",
        "",
    ]
    if manual_record is None:
        lines.append("该条目不再包含人工覆盖记录（回退到自动译文）。")
    else:
        lines.append(fence_block(manual_record.get("translation", ""), "markdown"))
        note = manual_record.get("note")
        if note:
            lines += ["", "### 备注", "", fence_block(str(note), "text")]
    lines += [
        "",
        f"Closes #{issue_number}",
        "",
        "> 修改请编辑对应 issue 或评论 `/choose <编号>`，"
        f"不要直接向 `review/issue-{issue_number}` 分支提交。",
    ]
    return "\n".join(lines) + "\n"


def delete_remote_branch(branch: str, archive_dir: Path) -> None:
    run_cmd(
        ["git", "push", "origin", "--delete", branch],
        cwd=archive_dir,
        check=False,
    )


def process_issue(issue: dict, repo: str, issue_number: int, selection: int | None) -> int:
    archive_dir = Path.cwd()
    doctor = env("RUSTDOCTOR")
    fields = parse_issue_body(issue.get("body") or "")
    action_kind = translate_action(fields.get("action", ""))
    validate_confirm(fields.get("confirm", ""))

    translation = fields.get("translation", "")
    note = fields.get("note", "").strip()
    if action_kind == ACTION_SET and not translation.strip():
        raise UserError("操作类型为“提交/覆盖人工译文”时，“新译文”不能为空。")

    candidates, _raw_candidates, _match_kind, _info = resolve_candidates(
        archive_dir, fields
    )
    if len(candidates) > 1 and selection is None:
        upsert_status_comment(
            issue_number,
            candidates_message(
                candidates,
                f"找到 {len(candidates)} 个匹配的翻译条目，请选择：",
            ),
        )
        return 0
    if selection is not None:
        if selection < 1 or selection > len(candidates):
            upsert_status_comment(
                issue_number,
                candidates_message(
                    candidates,
                    f"无法选择候选 {selection}：当前共有 {len(candidates)} 个候选。",
                ),
            )
            return 0
        chosen = candidates[selection - 1]
    else:
        chosen = candidates[0]

    branch = f"review/issue-{issue_number}"
    run_cmd(["git", "fetch", "origin", "main"], cwd=archive_dir)
    run_cmd(["git", "checkout", "-B", branch, "origin/main"], cwd=archive_dir)

    try:
        with tempfile.TemporaryDirectory() as temp:
            temp_dir = Path(temp)
            command = review_command(
                doctor, action_kind, chosen, translation, note, temp_dir
            )
            result = run_cmd(command, cwd=archive_dir, check=False)
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").strip()
                raise UserError(
                    "写入 manual 记录失败：\n" + (detail or "archive review 返回非零退出码")
                )

            if action_kind == ACTION_CLEAR:
                manual_path = Path(chosen["manual_file"])
                if (
                    manual_path.is_file()
                    and not manual_path.read_text(encoding="utf-8").strip()
                ):
                    manual_path.unlink()

            map_path = temp_dir / "root-map.json"
            map_result = run_cmd(
                [
                    doctor,
                    "archive",
                    "map",
                    "--archive",
                    ".",
                    "--root",
                    chosen["root"],
                    "--out",
                    str(map_path),
                ],
                cwd=archive_dir,
                check=False,
            )
            if map_result.returncode != 0:
                detail = (map_result.stderr or map_result.stdout or "").strip()
                raise UserError(
                    "写入后的 map 校验失败（未创建 PR）：\n"
                    + (detail or "archive map 返回非零退出码")
                )

        manual_dir = archive_dir / "manual"
        if manual_dir.exists():
            run_cmd(["git", "add", "-A", "--", "manual"], cwd=archive_dir)
        staged_names = run_cmd(
            ["git", "diff", "--cached", "--name-only"], cwd=archive_dir
        ).stdout.splitlines()
        for name in staged_names:
            if not name.startswith("manual/"):
                raise UserError(f"拒绝提交 manual/ 之外的路径：`{name}`")
        if staged_names:
            diff_check = run_cmd(
                ["git", "diff", "--cached", "--check"],
                cwd=archive_dir,
                check=False,
            )
            if diff_check.returncode != 0:
                detail = (diff_check.stderr or diff_check.stdout or "").strip()
                raise UserError("git diff --check 失败：\n" + detail)

        if not staged_names:
            existing_pr = find_open_pr(repo, branch)
            if existing_pr:
                run_cmd(
                    [
                        "gh",
                        "pr",
                        "close",
                        str(existing_pr["number"]),
                        "--repo",
                        repo,
                        "--comment",
                        f"Issue #{issue_number} 修改后不再产生数据变化，关闭此 PR。",
                    ],
                    cwd=archive_dir,
                )
                delete_remote_branch(branch, archive_dir)
                upsert_status_comment(
                    issue_number,
                    f"处理完成：没有数据变化，已关闭之前的 PR #{existing_pr['number']}"
                    f"（{existing_pr['url']}）。",
                )
            else:
                upsert_status_comment(
                    issue_number,
                    "处理完成：没有数据变化（manual 记录已经是目标状态）。",
                )
            return 0

        commit_message = f"docs(manual): process translation issue #{issue_number}"
        run_cmd(
            [
                "git",
                "-c",
                f"user.name={BOT_LOGIN}",
                "-c",
                f"user.email={BOT_EMAIL}",
                "commit",
                "-m",
                commit_message,
            ],
            cwd=archive_dir,
        )

        remote = run_cmd(
            ["git", "ls-remote", "--heads", "origin", f"refs/heads/{branch}"],
            cwd=archive_dir,
        ).stdout.strip()
        remote_sha = remote.split()[0] if remote else None
        if remote_sha:
            push_cmd = [
                "git",
                "push",
                f"--force-with-lease=refs/heads/{branch}:{remote_sha}",
                "origin",
                f"HEAD:refs/heads/{branch}",
            ]
        else:
            push_cmd = ["git", "push", "origin", f"HEAD:refs/heads/{branch}"]
        run_cmd(push_cmd, cwd=archive_dir)

        manual_record = read_manual_record(
            Path(chosen["manual_file"]),
            chosen["item_id"],
            chosen["source_hash"],
        )
        title = f"docs(manual): translation revision (#{issue_number})"
        body = build_pr_body(
            issue_number, issue, fields, action_kind, chosen, manual_record
        )
        with tempfile.TemporaryDirectory() as temp:
            body_path = Path(temp) / "pr-body.md"
            body_path.write_text(body, encoding="utf-8", newline="\n")
            existing_pr = find_open_pr(repo, branch)
            if existing_pr:
                run_cmd(
                    [
                        "gh",
                        "pr",
                        "edit",
                        str(existing_pr["number"]),
                        "--repo",
                        repo,
                        "--title",
                        title,
                        "--body-file",
                        str(body_path),
                    ],
                    cwd=archive_dir,
                )
                pr_number = existing_pr["number"]
                pr_url = existing_pr["url"]
                verb = "更新"
            else:
                create = run_cmd(
                    [
                        "gh",
                        "pr",
                        "create",
                        "--repo",
                        repo,
                        "--base",
                        "main",
                        "--head",
                        branch,
                        "--title",
                        title,
                        "--body-file",
                        str(body_path),
                    ],
                    cwd=archive_dir,
                )
                urls = [
                    line.strip()
                    for line in create.stdout.splitlines()
                    if line.strip().startswith("http")
                ]
                if not urls:
                    raise RuntimeError(
                        "gh pr create succeeded but returned no PR URL:\n"
                        + create.stdout
                        + create.stderr
                    )
                pr_url = urls[-1]
                pr_number = None
                verb = "创建"

        pr_ref = f"#{pr_number}" if pr_number is not None else pr_url
        upsert_status_comment(
            issue_number,
            f"已{verb} PR：{pr_url}\n\n"
            f"- 操作：{ACTION_DESCRIPTIONS[action_kind]}\n"
            f"- 条目：`{chosen['path']}` [`{chosen['kind']}`]"
            f"（`{chosen['crate_key']}`，root `{chosen['root']}`）\n"
            f"- item_id：`{chosen['item_id']}`\n"
            f"- PR：{pr_ref}",
        )
        return 0
    except Exception:
        restore_worktree(archive_dir)
        raise


def cmd_apply() -> int:
    event = load_event()
    event_action = env("GATE_ACTION", "ignore").strip()
    selection_raw = env("GATE_SELECTION", "").strip()
    issue_number = (event.get("issue") or {}).get("number")
    if event_action == "ignore" or not isinstance(issue_number, int):
        return 0
    repo = repo_slug()

    try:
        issue = load_issue(repo, issue_number)
        if issue.get("pull_request") is not None or issue.get("state") != "open":
            return 0
        labels = label_names(issue)
        ensure_issue_label(
            repo,
            issue_number,
            labels,
            issue_form_label(),
            "1d76db",
            "Translation revision request from Issue Form",
        )
        labels.add(issue_form_label())
        if event_action == "wait":
            upsert_status_comment(
                issue_number,
                "已收到译文修订请求。等待维护者评论 `/approve` 批准；"
                f"bot 会自动添加 `{approved_label()}` 标签并处理。",
            )
            return 0
        if event_action == "approve":
            ensure_issue_label(
                repo,
                issue_number,
                labels,
                approved_label(),
                "0e8a16",
                "Approved translation revision issue",
            )
        selection = int(selection_raw) if selection_raw.isdigit() else None
        return process_issue(issue, repo, issue_number, selection)
    except UserError as error:
        upsert_status_comment(issue_number, f"无法处理译文修订：{error}")
        return 0
    except Exception as error:
        try:
            upsert_status_comment(
                issue_number,
                "处理译文修订时发生内部错误，请维护者查看 Actions 日志。\n\n"
                f"`{type(error).__name__}: {error}`",
            )
        except Exception:
            pass
        raise


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[1] not in {"gate", "apply"}:
        print(
            "usage: translation_issue.py <gate|apply>",
            file=sys.stderr,
        )
        return 2
    try:
        if argv[1] == "gate":
            return cmd_gate()
        return cmd_apply()
    except UserError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
