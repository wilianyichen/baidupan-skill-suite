"""Read-only, deterministic forests of absolute Baidu Netdisk paths.

list_dir must return all pages for one *existing* directory, including an
empty iterable for a known empty directory. It must raise on errors, including
missing paths. A directory listing alone cannot verify the root's own ID.
"""
from collections.abc import Mapping
import re


class ForestError(ValueError):
    """Unambiguous traversal was impossible. No partial result was returned."""


_FIELDS = ("path", "server_filename", "isdir", "size", "fs_id")


def _component(name):
    return (isinstance(name, str) and name not in ("", ".", "..")
            and not re.search(r"[/\\\x00-\x1f\x7f-\x9f\ud800-\udfff]", name))


def _roots(roots):
    if isinstance(roots, str):
        roots = (roots,)
    paths = set()
    for root in roots:
        if not isinstance(root, str) or not root.startswith("/") or "//" in root:
            raise ForestError("Choose absolute, unambiguous cloud roots")
        root = root.rstrip("/") or "/"
        if root != "/" and not all(map(_component, root[1:].split("/"))):
            raise ForestError("Unsafe cloud root component")
        if root in paths:
            raise ForestError(f"Repeated cloud root {root}")
        paths.add(root)
    if not paths:
        raise ForestError("Choose at least one cloud root")
    for path in sorted(paths):
        parent = path
        while parent != "/":
            parent = parent.rpartition("/")[0] or "/"
            if parent in paths:
                raise ForestError(f"Overlapping roots {parent} and {path}")
    return sorted(paths)


def _integer(value, field, parent):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,32}", value):
        value = int(value)
    if type(value) is not int or value < 0:
        raise ForestError(f"Invalid {field} in {parent}")
    return value


def _entry(parent, row):
    if not isinstance(row, Mapping) or any(k not in row for k in _FIELDS):
        raise ForestError(f"Missing directory entry fields in {parent}")
    name = row["server_filename"]
    if not _component(name) or row["path"] != parent.rstrip("/") + "/" + name:
        raise ForestError(f"Not a direct child of {parent}")
    flag = row["isdir"]
    if type(flag) is bool:
        flag = int(flag)
    flag = _integer(flag, "isdir", parent)
    size = _integer(row["size"], "size", parent)
    identity = _integer(row["fs_id"], "fs_id", parent)
    if flag not in (0, 1) or not identity:
        raise ForestError(f"Invalid entry kind or ID in {parent}")
    # Do not persist incidental provider fields such as signed links.
    node = {key: row[key] for key in _FIELDS}
    node.update(isdir=flag, size=size)
    if flag:
        node.update(children=[], truncated=False)
    return identity, node


def build_forest(roots, list_dir, *, max_depth=None, max_dirs=1000):
    """Read each visited directory once, in path order, without merging roots.

    Roots have depth zero. Depth boundaries mark unknown contents explicitly.
    max_dirs counts listings including roots and raises on exhaustion. Counts
    exclude roots, include visible truncated directories and sum files only.
    """
    if max_depth is not None and (type(max_depth) is not int or max_depth < 0):
        raise ForestError("max_depth must be None or a non-negative integer")
    if type(max_dirs) is not int or max_dirs < 1:
        raise ForestError("max_dirs must be a positive integer")
    top = [dict(path=p, server_filename=p.rsplit("/", 1)[-1] or "/",
                isdir=1, size=0, fs_id=None, children=[], truncated=False)
           for p in _roots(roots)]
    data = dict(roots=top, root_count=len(top), directories=0, files=0, bytes=0,
                listed_dirs=0, truncated_dirs=0, complete=True, max_depth=max_depth)
    pending = [(node, 0) for node in reversed(top)]
    identities = set()
    while pending:
        node, depth = pending.pop()
        path = node["path"]
        if depth == max_depth:
            node["truncated"] = True
            data["truncated_dirs"] += 1
            data["complete"] = False
            continue
        if data["listed_dirs"] >= max_dirs:
            raise ForestError(f"max_dirs={max_dirs} exhausted before {path}")
        try:
            rows = list_dir(path)
            if isinstance(rows, (str, bytes, Mapping)):
                raise ForestError(f"Expected a sequence of directory entries in {path}")
            rows = list(rows)  # Consume lazy pagination here so a page failure aborts.
        except ForestError:
            raise
        except (Exception, SystemExit) as exc:
            # Some client exceptions embed entire request URLs, including credentials.
            raise ForestError(f"Could not list {path} ({type(exc).__name__})") from None
        data["listed_dirs"] += 1
        siblings = set()
        children = node["children"]
        for row in rows:
            identity, child = _entry(path, row)
            if child["path"] in siblings or identity in identities:
                raise ForestError(f"Repeated path or fs_id at {child['path']}")
            identities.add(identity)
            siblings.add(child["path"])
            children.append(child)
            if child["isdir"]:
                data["directories"] += 1
            else:
                data["files"] += 1
                data["bytes"] += child["size"]
        children.sort(key=lambda item: item["server_filename"])
        pending.extend((child, depth + 1) for child in reversed(children) if child["isdir"])
    return data


def _walk(root):
    stack = [(root, "", "")]
    while stack:
        node, prefix, branch = stack.pop()
        yield node, prefix, branch
        if branch:
            prefix += "    " if branch == "└── " else "│   "
        for index, child in enumerate(reversed(node.get("children", ()))):
            stack.append((child, prefix, "├── " if index else "└── "))


def iter_entries(data):
    """Yield (root_path, listing_row) in pre-order, excluding roots.

    This includes visible directories at a depth boundary. Check data['complete']
    before using this enumeration to download or compare complete trees.
    """
    for root in data["roots"]:
        for node, _, branch in _walk(root):
            if branch:
                yield root["path"], {key: node[key] for key in _FIELDS}


def render_forest(data):
    """Human-readable tree with distinct root, empty and unlisted labels."""
    trees = []
    for root in data["roots"]:
        lines = []
        for node, prefix, branch in _walk(root):
            name = node["server_filename"] if branch else node["path"]
            if node["isdir"]:
                if branch:
                    name += "/"
                if node["truncated"]:
                    name += "  [达到深度上限，内容未读取]"
                elif not node["children"]:
                    name += "  [空目录]"
            else:
                name += f"  ({node['size']} B)"
            lines.append(prefix + branch + name)
        trees.append("\n".join(lines))
    return "\n\n".join(trees)
