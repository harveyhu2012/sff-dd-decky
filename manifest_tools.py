"""Pure manifest/lua helpers. Must not import decky (kept unit-testable)."""

import re

_SETMANIFESTID_RE = re.compile(
    r'setManifestid\s*\(\s*(\d+)\s*,\s*["\']?(\d+)["\']?', re.IGNORECASE
)


def _comment_lua_line(line: str) -> str:
    stripped = line.lstrip()
    # Blank lines stay as they are; commenting one would drop its newline and join it to the next.
    if not stripped.strip() or stripped.startswith("--"):
        return line
    indent_len = len(line) - len(stripped)
    return f"{line[:indent_len]}-- {stripped}"


def _is_lua_section_header(line: str) -> bool:
    stripped = line.strip()
    if not stripped.startswith("--"):
        return False
    title = stripped.lstrip("-").strip()
    if not title:
        return False
    has_letter = any(char.isalpha() for char in title)
    return has_letter and title.upper() == title


def _is_shared_depots_header(line: str) -> bool:
    """The comment that opens the shared depots section, e.g. "-- SHARED DEPOTS (from other apps)".
    The "-- Shared Depots: 2" count in the file header is not one."""
    stripped = line.strip()
    if not stripped.startswith("--"):
        return False
    return stripped.lstrip("-").strip().startswith("SHARED DEPOTS")


_BARE_ADDAPPID_RE = re.compile(r"^\s*addappid\s*\(\s*\d+\s*\)", re.IGNORECASE)


def _starts_dlc_entry(line: str) -> bool:
    """A line that declares a DLC: a bare addappid(<dlc>) without a key, or a DLC title comment
    such as "-- Some DLC (AppID: 123)". Shared depots always come with a key, so either one means
    the shared section has ended even when no section header was written before it."""
    if _BARE_ADDAPPID_RE.match(line):
        return True
    stripped = line.strip()
    return stripped.startswith("--") and "(APPID:" in stripped.upper()


def filter_lua(content: str, block_set_manifestid: bool, block_shared_depots: bool) -> str:
    lines = content.splitlines(keepends=True)
    filtered: list[str] = []
    in_shared_depots = False
    for line in lines:
        normalized = line.upper()
        if block_shared_depots and _is_shared_depots_header(line):
            in_shared_depots = True
            filtered.append(line)
            continue
        if in_shared_depots and (_is_lua_section_header(line) or _starts_dlc_entry(line)):
            in_shared_depots = False
        if in_shared_depots:
            filtered.append(_comment_lua_line(line))
            continue
        if block_set_manifestid and "SETMANIFESTID" in normalized:
            filtered.append(_comment_lua_line(line))
            continue
        filtered.append(line)
    return "".join(filtered)


def parse_manifest_ids(lua_content: str) -> dict[str, str]:
    """Extract {depotId: gid} from setManifestid lines (commented or not)."""
    result: dict[str, str] = {}
    for depot_id, gid in _SETMANIFESTID_RE.findall(lua_content):
        result[depot_id] = gid
    return result


def has_active_setmanifestid(lua_content: str) -> bool:
    """True when at least one setManifestid line is active (not commented out). Used to tell
    whether an existing lua pins manifest versions (pinned) or leaves them to Steam."""
    for line in lua_content.splitlines():
        # Only the code before a "--" comment counts, so a mention in a trailing comment is ignored.
        code = line.split("--", 1)[0]
        if _SETMANIFESTID_RE.search(code):
            return True
    return False


def toggle_lua_pinning(lua_content: str, pinned: bool) -> str:
    """Comment (pinned=False) or uncomment (pinned=True) every setManifestid line."""
    out_lines: list[str] = []
    for line in lua_content.splitlines(keepends=True):
        newline = ""
        body = line
        if body.endswith("\r\n"):
            body, newline = body[:-2], "\r\n"
        elif body.endswith("\n"):
            body, newline = body[:-1], "\n"

        stripped = body.lstrip()
        indent = body[: len(body) - len(stripped)]
        is_commented = stripped.startswith("--")
        uncommented = stripped[2:].lstrip() if is_commented else stripped

        if "setmanifestid" not in uncommented.lower():
            out_lines.append(line)
            continue

        if pinned:
            out_lines.append(f"{indent}{uncommented}{newline}")
        else:
            out_lines.append(f"{indent}-- {uncommented}{newline}")
    return "".join(out_lines)


_ADDAPPID_RE = re.compile(r"addappid\s*\(\s*(\d+)", re.IGNORECASE)
# Groups: 1 the call up to the gid, 2 depot id, 3 gid, 4 closing quote, 5 optional ", size", 6 size.
_SETMANIFESTID_GID_RE = re.compile(
    r'(setManifestid\s*\(\s*(\d+)\s*,\s*["\']?)(\d+)(["\']?)(\s*,\s*(\d+))?', re.IGNORECASE
)


def _split_newline(line: str) -> tuple[str, str]:
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    return line, ""


def _replace_gid(match: "re.Match[str]", gid: str, size: str | None) -> str:
    """The setManifestid call with a new gid. A size argument follows the gid: it is replaced
    when the size is known and dropped when it is not, since the old one belongs to the old gid."""
    prefix, old_gid, quote, size_part, old_size = (
        match.group(1), match.group(3), match.group(4), match.group(5), match.group(6)
    )
    if not size_part or gid == old_gid:
        return f"{prefix}{gid}{quote}{size_part or ''}"
    if size:
        return f"{prefix}{gid}{quote}{size_part[: len(size_part) - len(old_size)]}{size}"
    return f"{prefix}{gid}{quote}"


def pin_lua_to_gids(
    lua_content: str, gids: dict[str, str], sizes: dict[str, str] | None = None
) -> tuple[str, dict[str, str]]:
    """Pin the depots the lua adds (an active addappid line) to the gid in `gids`.

    Existing setManifestid lines of those depots are uncommented and get the new gid (and size,
    from `sizes`); depots without one get a setManifestid line after their last addappid line.
    Lines of other depots are left as they are: depots the lua does not add (e.g. a
    commented-out shared depots section) and depots missing from `gids`, such as shared
    components that Steam lists without a manifest of their own.
    Returns the new content and the {depotId: gid} of the active setManifestid lines in it."""
    sizes = sizes or {}
    lines = lua_content.splitlines(keepends=True)
    # Last active addappid line of each depot; a DLC whose depot shares its app id has two.
    last_add_line: dict[str, int] = {}
    depots_with_line: set[str] = set()
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if not stripped.startswith("--"):
            for depot_id in _ADDAPPID_RE.findall(stripped.split("--", 1)[0]):
                last_add_line[depot_id] = index
        uncommented = stripped.lstrip("-").lstrip()
        match = _SETMANIFESTID_GID_RE.match(uncommented)
        if match:
            depots_with_line.add(match.group(2))

    out_lines: list[str] = []
    for index, line in enumerate(lines):
        body, newline = _split_newline(line)
        stripped = body.lstrip()
        indent = body[: len(body) - len(stripped)]
        uncommented = stripped.lstrip("-").lstrip()
        match = _SETMANIFESTID_GID_RE.match(uncommented)
        if match:
            depot_id = match.group(2)
            if depot_id in last_add_line and depot_id in gids:
                pinned_call = _replace_gid(match, gids[depot_id], sizes.get(depot_id))
                line = f"{indent}{pinned_call}{uncommented[match.end():]}{newline}"
            out_lines.append(line)
            continue

        out_lines.append(line)
        if stripped.startswith("--"):
            continue
        for depot_id in _ADDAPPID_RE.findall(stripped.split("--", 1)[0]):
            if depot_id in gids and depot_id not in depots_with_line and last_add_line[depot_id] == index:
                if not newline:
                    newline = "\r\n" if "\r\n" in lua_content else "\n"
                    out_lines[-1] = f"{body}{newline}"
                out_lines.append(f'{indent}setManifestid({depot_id}, "{gids[depot_id]}"){newline}')

    content = "".join(out_lines)
    return content, active_manifest_ids(content)


def active_manifest_ids(lua_content: str) -> dict[str, str]:
    """{depotId: gid} of the setManifestid lines that are not commented out."""
    result: dict[str, str] = {}
    for line in lua_content.splitlines():
        code = line.split("--", 1)[0]
        for depot_id, gid in _SETMANIFESTID_RE.findall(code):
            result[depot_id] = gid
    return result


def lua_app_ids(lua_content: str) -> dict[str, list[str]]:
    """The ids the lua passes to addappid: "active" ones Steam will see, and "commented" ones that
    only appear on commented-out lines (unreleased DLC, filtered shared depots). An id with both
    an active and a commented line is active."""
    active: list[str] = []
    commented: list[str] = []
    for line in lua_content.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("--"):
            for app_id in _ADDAPPID_RE.findall(stripped.lstrip("-")):
                if app_id not in commented:
                    commented.append(app_id)
            continue
        for app_id in _ADDAPPID_RE.findall(stripped.split("--", 1)[0]):
            if app_id not in active:
                active.append(app_id)
    return {"active": active, "commented": [a for a in commented if a not in active]}


DISABLED_SUFFIX = ".disabled"


def diff_manifest_ids(installed: dict[str, str], current: dict[str, str]) -> list[str]:
    """Depot ids whose current GID differs from the installed baseline.
    A depot absent from current is not reported (Steam may not list it)."""
    changed: list[str] = []
    for depot_id, installed_gid in installed.items():
        current_gid = current.get(depot_id)
        if current_gid is not None and current_gid != installed_gid:
            changed.append(depot_id)
    return changed


def disabled_path(path: str, disabled: bool) -> str:
    if disabled:
        return path if path.endswith(DISABLED_SUFFIX) else path + DISABLED_SUFFIX
    return path[: -len(DISABLED_SUFFIX)] if path.endswith(DISABLED_SUFFIX) else path
