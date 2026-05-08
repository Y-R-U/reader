"""Server-side library tree.

Single JSON file (library.json) holds the folder structure that all clients
share. Top-level is fixed at exactly 4 slots (ids f1..f4) — clients can rename
them but cannot add/remove/reorder. Below that, folders nest arbitrarily and
can be reordered/moved.

Items in the tree reference jobs by their job id (existing jobs/ dir on disk).
Concurrency is optimistic: every write bumps `rev`; clients PUT with the rev
they read, and a mismatch returns 409.
"""
from __future__ import annotations
import json
import threading
import time
import uuid
from pathlib import Path
from typing import Iterable

TOP_LEVEL_IDS = ("f1", "f2", "f3", "f4")
TOP_LEVEL_DEFAULT_NAMES = ("Books", "Folder 2", "Folder 3", "Folder 4")
MAX_DEPTH = 10
MAX_NAME = 100

_lock = threading.Lock()


def _empty_tree() -> dict:
    return {
        "rev": 1,
        "topLevel": [
            {"id": fid, "name": name, "children": []}
            for fid, name in zip(TOP_LEVEL_IDS, TOP_LEVEL_DEFAULT_NAMES)
        ],
        "updated_at": time.time(),
    }


def _walk_items(node) -> Iterable[str]:
    """Yield all item ids referenced anywhere in the tree."""
    if isinstance(node, dict):
        if node.get("type") == "item":
            jid = node.get("id")
            if jid:
                yield jid
        for child in node.get("children", []) or []:
            yield from _walk_items(child)
    elif isinstance(node, list):
        for child in node:
            yield from _walk_items(child)


def _all_referenced_item_ids(tree: dict) -> set[str]:
    out: set[str] = set()
    for top in tree.get("topLevel", []):
        for cid in _walk_items(top):
            out.add(cid)
    return out


def _validate_tree(tree: dict, known_job_ids: set[str]) -> None:
    if not isinstance(tree, dict):
        raise ValueError("tree must be an object")
    top = tree.get("topLevel")
    if not isinstance(top, list) or len(top) != 4:
        raise ValueError("topLevel must be a list of exactly 4 folders")
    seen_ids: set[str] = set()
    for i, slot in enumerate(top):
        if not isinstance(slot, dict):
            raise ValueError(f"top-level slot {i} must be an object")
        if slot.get("id") != TOP_LEVEL_IDS[i]:
            raise ValueError(f"top-level slot {i} id must be {TOP_LEVEL_IDS[i]}")
        name = slot.get("name", "")
        if not isinstance(name, str) or len(name) > MAX_NAME:
            raise ValueError(f"top-level slot {i} name invalid")
        _validate_node(slot, depth=0, seen_ids=seen_ids, known_job_ids=known_job_ids, is_top=True)


def _validate_node(node: dict, *, depth: int, seen_ids: set[str], known_job_ids: set[str], is_top: bool) -> None:
    if depth > MAX_DEPTH:
        raise ValueError("tree too deep")
    children = node.get("children", [])
    if not isinstance(children, list):
        raise ValueError("children must be a list")
    for child in children:
        if not isinstance(child, dict):
            raise ValueError("child must be an object")
        ctype = child.get("type")
        cid = child.get("id")
        if not isinstance(cid, str) or not cid:
            raise ValueError("child id missing")
        if cid in seen_ids:
            raise ValueError(f"duplicate id {cid}")
        seen_ids.add(cid)
        if ctype == "folder":
            cname = child.get("name", "")
            if not isinstance(cname, str) or len(cname) > MAX_NAME:
                raise ValueError("folder name invalid")
            _validate_node(child, depth=depth + 1, seen_ids=seen_ids, known_job_ids=known_job_ids, is_top=False)
        elif ctype == "item":
            if cid not in known_job_ids:
                raise ValueError(f"item {cid} not found in jobs")
        else:
            raise ValueError(f"unknown child type {ctype!r}")


class Library:
    def __init__(self, library_path: Path, jobs_dir: Path):
        self.path = library_path
        self.jobs_dir = jobs_dir

    def _known_job_ids(self) -> set[str]:
        if not self.jobs_dir.exists():
            return set()
        return {d.name for d in self.jobs_dir.iterdir() if d.is_dir() and (d / "meta.json").exists()}

    def _load_raw(self) -> dict:
        if not self.path.exists():
            return _empty_tree()
        try:
            return json.loads(self.path.read_text())
        except Exception:
            return _empty_tree()

    def _write(self, tree: dict) -> None:
        tree["updated_at"] = time.time()
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(tree, indent=2))
        tmp.replace(self.path)

    def _migrate_orphans(self, tree: dict, known_ids: set[str]) -> bool:
        """Stuff any job id present on disk but missing from the tree into slot 1.
        Returns True if the tree was modified."""
        referenced = _all_referenced_item_ids(tree)
        orphans = sorted(known_ids - referenced)
        if not orphans:
            return False
        slot1 = tree["topLevel"][0]
        slot1.setdefault("children", []).extend({"type": "item", "id": j} for j in orphans)
        return True

    def _prune_missing_items(self, tree: dict, known_ids: set[str]) -> bool:
        """Remove item references whose job dir no longer exists. Returns True if changed."""
        changed = [False]

        def walk(container):
            children = container.get("children", [])
            new = []
            for c in children:
                if c.get("type") == "item" and c.get("id") not in known_ids:
                    changed[0] = True
                    continue
                if c.get("type") == "folder":
                    walk(c)
                new.append(c)
            container["children"] = new

        for slot in tree.get("topLevel", []):
            walk(slot)
        return changed[0]

    def get(self) -> dict:
        with _lock:
            tree = self._load_raw()
            known = self._known_job_ids()
            mutated = False
            if self._prune_missing_items(tree, known):
                mutated = True
            if self._migrate_orphans(tree, known):
                mutated = True
            if mutated or not self.path.exists():
                tree["rev"] = tree.get("rev", 0) + 1
                self._write(tree)
            return tree

    def put(self, new_tree: dict, expected_rev: int) -> dict:
        """Replace the tree if rev matches. Raises ValueError on validation
        problems and ConflictError on rev mismatch."""
        with _lock:
            current = self._load_raw()
            cur_rev = int(current.get("rev", 0))
            if cur_rev != expected_rev:
                raise ConflictError(f"library rev mismatch: have {cur_rev}, got {expected_rev}")
            known = self._known_job_ids()
            self._validate_for_put(new_tree, known)
            saved = {
                "rev": cur_rev + 1,
                "topLevel": new_tree["topLevel"],
                "updated_at": time.time(),
            }
            self._write(saved)
            return saved

    def _validate_for_put(self, tree: dict, known: set[str]) -> None:
        # Caller-supplied tree should not include a rev — server controls it.
        # We accept it but ignore.
        if not isinstance(tree.get("topLevel"), list):
            raise ValueError("topLevel missing")
        _validate_tree(tree, known)

    # --- Helpers used when other endpoints mutate the tree (add new item,
    #     delete item, etc). All take and return a fresh tree. ---

    def add_item(self, job_id: str, parent_folder_id: str | None = None) -> dict:
        with _lock:
            tree = self._load_raw()
            known = self._known_job_ids()
            self._prune_missing_items(tree, known)
            # Don't auto-migrate orphans here — that would steal an item we're
            # about to place explicitly. Just check it's not already in the tree.
            if job_id in _all_referenced_item_ids(tree):
                tree["rev"] = tree.get("rev", 0) + 1
                self._write(tree)
                return tree
            target = self._find_folder(tree, parent_folder_id) if parent_folder_id else tree["topLevel"][0]
            if target is None:
                target = tree["topLevel"][0]
            target.setdefault("children", []).append({"type": "item", "id": job_id})
            tree["rev"] = tree.get("rev", 0) + 1
            self._write(tree)
            return tree

    def remove_item(self, job_id: str) -> dict:
        with _lock:
            tree = self._load_raw()
            self._prune_missing_items(tree, self._known_job_ids() - {job_id})
            tree["rev"] = tree.get("rev", 0) + 1
            self._write(tree)
            return tree

    def _find_folder(self, tree: dict, folder_id: str) -> dict | None:
        def walk(node):
            if node.get("id") == folder_id and (node.get("type") in (None, "folder")):
                # Top-level slots have no `type` key — match either.
                return node
            for c in node.get("children", []):
                got = walk(c)
                if got:
                    return got
            return None

        for slot in tree.get("topLevel", []):
            if slot.get("id") == folder_id:
                return slot
            got = walk(slot)
            if got:
                return got
        return None


class ConflictError(Exception):
    pass


def new_id(prefix: str = "") -> str:
    return f"{prefix}{uuid.uuid4().hex}"
