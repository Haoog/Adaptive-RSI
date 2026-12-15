import os
import shutil
from pathlib import Path

from .process import ProcessError, checked, scrub_tree


def diff_path(value):
    """Decode Git's C-quoted UTF-8 path without interpreting it as shell input."""
    if value.startswith('"') and value.endswith('"'):
        import codecs
        value = codecs.escape_decode(value[1:-1].encode("utf-8"))[0].decode("utf-8", errors="replace")
    return value[2:] if value.startswith(("a/", "b/")) else value


def git(root, *args, timeout=60, local_only=False):
    environment = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_TERMINAL_PROMPT": "0"}
    if local_only:
        # Partial clones can fetch missing objects even for read-only commands.
        environment.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    return checked(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
                    "-C", str(root)] + list(args), env=environment, timeout=timeout)


def repository(path):
    root = Path(path).expanduser().resolve()
    try:
        if not root.is_dir() or git(root, "rev-parse", "--show-toplevel") != str(root):
            raise ValueError("Select the root of an existing Git repository")
        git(root, "rev-parse", "--verify", "HEAD")
    except ProcessError:
        # 目录存在但不是可用仓库根（或还没有提交）时给出固定提示，而不是内部错误。
        raise ValueError("Select the root of an existing Git repository") from None
    return root


def snapshot(source, destination, sha=None):
    destination = Path(destination)
    commit = git(source, "rev-parse", "--verify", (sha or "HEAD") + "^{commit}")
    checked(["git", "-c", "core.hooksPath=" + os.devnull, "init", "--quiet", str(destination)])
    git(destination, "remote", "add", "origin", str(source))
    # A depth-one fetch of this exact SHA excludes later fixes, tags and unrelated refs.
    checked(["git", "-c", "core.hooksPath=" + os.devnull, "-c", "protocol.file.allow=always",
             "-C", str(destination), "fetch", "--quiet", "--depth=1", "--no-tags", "origin", commit], timeout=180)
    git(destination, "checkout", "--quiet", "--detach", "FETCH_HEAD")
    scrub_tree(destination)
    exclude_file = destination / ".git" / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    with exclude_file.open("a") as stream:
        stream.write("\n.rsi-agent/\n.rsi-home/\n.rsi-build/\n.rsi-tmp/\n")
    return destination


def changes(workspace):
    git(workspace, "add", "-A")
    raw = git(workspace, "diff", "--cached", "--name-only", "-z")
    files = [f for f in raw.split("\0") if f]
    patch = git(workspace, "diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv")
    return files, patch


def copy_source(source, destination, state=None):
    scrub_tree(source, state=state)
    shutil.copytree(source, destination, symlinks=True,
                    ignore=shutil.ignore_patterns(".git", ".rsi-agent", ".rsi-home", ".rsi-build", "__pycache__"))
    return Path(destination)


def origin_repository(root):
    try:
        remote = git(root, "remote", "get-url", "origin")
        import re
        match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?", remote)
        return match.group(1) if match else ""
    except RuntimeError:
        return ""


def github_url(value):
    import re
    if not isinstance(value, str):
        raise ValueError("Expected a GitHub repository URL")
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?", value.strip())
    if not match or any(part in [".", ".."] for part in match.group(1).split("/")):
        raise ValueError("Use a GitHub repository URL such as https://github.com/owner/repository")
    return match.group(1), "https://github.com/" + match.group(1) + ".git"


class WorktreeLease:
    """One disposable repository per lease. Never add a worktree to the source."""

    def __init__(self, store, identifier):
        import re
        if not re.fullmatch("[0-9a-f]{32}", identifier):
            raise ValueError("Invalid lease identifier")
        self.store, self.id = store, identifier
        self.root = store.root / "worktree-leases" / identifier
        self.path = self.root / "workspace"
        self.repository = self.root / "repository"

    def _check_root(self):
        if self.root.resolve() != self.root or self.root.parent.is_symlink():
            raise ValueError("Lease directory is not private")

    @classmethod
    def create(cls, store, source, sha=None, ttl=3600):
        import math
        import time
        import uuid
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError("Invalid lease duration")
        if any(k in os.environ for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                                         "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")):
            raise ValueError("Git repository overrides are not allowed for leases")
        source = repository(source)
        baseline = git(source, "rev-parse", "--verify", "--end-of-options", (sha or "HEAD") + "^{commit}",
                       local_only=True)
        lease = cls(store, uuid.uuid4().hex)
        lease._check_root()
        if source in lease.root.parents or lease.root in source.parents:
            raise ValueError("State must be outside the source repository")
        now = time.time()
        # Journal before creating any directory, including partially fetched repositories.
        store.execute("INSERT INTO worktree_leases(id,baseline,path,created,expires) VALUES(?,?,?,?,?)",
                      (lease.id, baseline, str(lease.path), now, now + ttl))
        try:
            lease.root.mkdir(mode=0o700, parents=True)
            snapshot(source, lease.repository, baseline)
            git(lease.repository, "remote", "remove", "origin", local_only=True)
            git(lease.repository, "worktree", "add", "--quiet", "--detach", str(lease.path), baseline,
                local_only=True)
            scrub_tree(lease.path)
            if not lease.active():
                raise ValueError("Invalid or expired worktree")
        except BaseException:
            lease.release()
            raise
        return lease

    def active(self):
        import time
        self._check_root()
        row = self.store.one("SELECT * FROM worktree_leases WHERE id=? AND cleanup_json IS NULL AND expires>?",
                             (self.id, time.time()))
        metadata = self.path / ".git"
        common = self.repository / ".git"
        return bool(row and str(self.path) == row["path"] and self.path.resolve() == self.path
                    and common.resolve() == common and common.is_dir() and metadata.is_file()
                    and not metadata.is_symlink() and metadata.read_text().strip() ==
                    "gitdir: " + str(common / "worktrees" / self.path.name))

    def release(self):
        import json
        import time
        self._check_root()
        row = self.store.one("SELECT path,cleanup_json FROM worktree_leases WHERE id=?", (self.id,))
        if not row or row["path"] != str(self.path):
            raise ValueError("Lease path mismatch")
        if not row["cleanup_json"]:
            # The linked tree and the whole private Git database are disposable.
            # Never follow .git pointers or execute repository code during cleanup.
            if self.root.exists():
                shutil.rmtree(self.root)
            self.store.execute("UPDATE worktree_leases SET cleanup_json=? WHERE id=? AND cleanup_json IS NULL",
                               (json.dumps({"removed": True, "at": time.time()}), self.id))

    @classmethod
    def recover(cls, store, now=None):
        import time
        recovered = []
        for row in store.query("SELECT id FROM worktree_leases WHERE cleanup_json IS NULL AND expires<=?",
                               (time.time() if now is None else now,)):
            try:
                cls(store, row["id"]).release()
            except (OSError, ValueError):
                store.event("lease_cleanup_failed", "Private worktree requires manual inspection")
            else:
                recovered.append(row["id"])
        return recovered


def isolated_workspace(store, run, workspace):
    """Admit only a live private lease or the active run's engine-owned snapshot."""
    root = Path(workspace).absolute()
    if root.resolve() != root or any(Path(p["path"]).resolve() in (root, *root.parents)
                                     for p in store.query("SELECT path FROM projects WHERE path IS NOT NULL")):
        return False
    row = store.one("SELECT id FROM worktree_leases WHERE path=?", (str(root),))
    if row:
        return WorktreeLease(store, row["id"]).active()
    if Path(str(run)).name != run or run in {"", ".", ".."}:
        return False
    expected = store.root / "runs" / run
    metadata = root / ".git"
    row = store.one("SELECT path,base FROM runs WHERE id=? AND ended IS NULL AND state='executing'", (run,))
    return bool(row and row["path"] == str(expected) and root == expected / "workspace"
                and metadata.is_dir() and metadata.resolve() == metadata and not (metadata / "commondir").exists()
                and not (metadata / "objects/info/alternates").exists()
                and (metadata / "HEAD").is_file() and (metadata / "HEAD").read_text().strip() == row["base"])
