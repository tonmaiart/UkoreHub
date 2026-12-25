from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

from core.exceptions import GitOperationError
from core.models import CommitInfo, FileChange, RepoStatus

OutputCallback = Callable[[str], None] | None

_FIELD_SEP = "\x1f"

# Every git subprocess call passes this so Windows doesn't briefly flash a
# console window behind the GUI (git.exe is a console app; the parent
# process here has none). No-op on non-Windows.
_NO_WINDOW_FLAGS = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0

_GITHUB_TOKEN_ENV_VAR = "UKOREHUB_GITHUB_TOKEN"
_GITHUB_HOSTS = {"github.com", "www.github.com"}

# Git 2.35.2+'s CVE-2022-24765 mitigation refuses to operate on a repo whose
# folder owner doesn't match the current user — including, as a special
# case, any folder on a filesystem that doesn't record ownership at all
# (exFAT/FAT32 external drives, some network shares), which is exactly the
# shape a manually copy-pasted repo folder (see
# core/storage/metadata_store.py's refresh_statuses_from_disk) tends to take.
# Matches the path out of git's own suggested fix ("git config --global
# --add safe.directory <path>") so _run_capture can self-heal instead of
# every artist needing to run that command by hand per repo.
_DUBIOUS_OWNERSHIP_RE = re.compile(r"detected dubious ownership in repository at '([^']+)'")


_OURS_STAGE, _THEIRS_STAGE = 2, 3

# (mode, object id) of one file in a tree or in the index.
_Entry = tuple[str, str]


@dataclass(frozen=True)
class _MergeState:
    """The merge in progress: what git's own merge of HEAD and MERGE_HEAD
    gives, next to what the index holds now."""

    head: dict[str, _Entry]
    merged: dict[str, _Entry]
    conflicts: dict[str, dict[int, _Entry]]
    index: dict[str, _Entry]
    unmerged: set[str]

    @property
    def incoming(self) -> set[str]:
        changed = {p for p in self.head.keys() | self.merged.keys() if self.head.get(p) != self.merged.get(p)}
        return changed | self.conflicts.keys()

    @property
    def dropped(self) -> list[str]:
        """Incoming files put back to our old version (or left out), so a
        commit now would undo the teammate's work without a trace."""
        return sorted(
            p
            for p in self.incoming - self.conflicts.keys()
            if self.index.get(p) == self.head.get(p)
        )


def _file_list(paths, limit: int = 10) -> str:
    paths = sorted(paths)
    more = f"\n... and {len(paths) - limit} more" if len(paths) > limit else ""
    return "\n".join(paths[:limit]) + more


def _non_interactive_env(extra: dict | None = None) -> dict:
    """Environment that makes git fail fast with a visible error instead of
    silently hanging forever waiting for a username/password/passphrase on a
    terminal nobody is watching (the classic "clone just sits there" trap
    when git is launched from a GUI app with no real TTY to prompt on).

    BatchMode=yes disables every SSH prompt, including the normal one-time
    "accept this host's fingerprint?" prompt shown the first time you SSH
    to a new host — without StrictHostKeyChecking=accept-new, a machine
    that has never SSH'd to github.com before fails every SSH clone with
    "Host key verification failed" and there is no prompt for the user to
    ever get past. accept-new auto-trusts a *new* host's key (standard
    practice for non-interactive/CI git clients) while still strictly
    verifying hosts already in known_hosts, so it doesn't weaken protection
    against a host's key actually changing later (unlike
    StrictHostKeyChecking=no, which disables verification permanently)."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    ssh_command = env.get("GIT_SSH_COMMAND", "ssh")
    env["GIT_SSH_COMMAND"] = f"{ssh_command} -o BatchMode=yes -o StrictHostKeyChecking=accept-new"
    if extra:
        env.update(extra)
    return env


class GitService:
    def __init__(self, git_executable: str | None = None):
        self.git_executable = git_executable or shutil.which("git") or "git"
        self._github_token: str | None = None

    def set_github_token(self, token: str | None) -> None:
        """Token from the app's GitHub login (see interface/main_window.py),
        used to authenticate github.com HTTPS clone/pull for private repos
        without needing a separate credential setup. Never touches SSH URLs
        or non-GitHub hosts — those still rely on the user's own system git
        credentials exactly as before."""
        self._github_token = token

    def get_github_token(self) -> str | None:
        return self._github_token

    def _github_auth_args_and_env(self, git_url: str) -> tuple[list[str], dict]:
        if not self._github_token:
            return [], {}
        parsed = urllib.parse.urlparse(git_url)
        if parsed.scheme != "https" or parsed.hostname not in _GITHUB_HOSTS:
            return [], {}
        # Credentials are passed via an environment variable, never on the
        # command line or written to disk, so they can't leak through `ps aux`
        # or a leftover temp file.
        helper = f'!f() {{ echo username=x-access-token; echo "password=${_GITHUB_TOKEN_ENV_VAR}"; }}; f'
        # credential.helper is a multi-valued config key — git runs every
        # configured helper in order until one answers, so appending ours via
        # `-c` alone still lets a machine-wide helper (Git for Windows
        # installs and configures Git Credential Manager globally by
        # default) run first and win, popping its own GitHub sign-in window
        # instead of ever reaching ours — and if the account signed into
        # there lacks push access, that fails as an opaque "permission
        # denied" with the app's own token never even tried. An empty
        # `credential.helper=` value first clears every helper configured
        # ahead of it (system/global/local), so ours ends up the only one
        # git runs.
        return (
            ["-c", "credential.helper=", "-c", f"credential.helper={helper}"],
            {_GITHUB_TOKEN_ENV_VAR: self._github_token},
        )

    def is_cloned(self, local_path: Path) -> bool:
        return (Path(local_path) / ".git").exists()

    def is_repo_root(self, local_path: Path) -> bool:
        """Stricter than is_cloned(): actually asks git to resolve
        local_path's repo root and confirms it's local_path itself, not
        just that a `.git` entry exists there. A `.git` directory that
        exists but is empty/corrupt (e.g. an interrupted clone) doesn't
        stop git's normal repo-discovery walk up the parent directories —
        `git -C <local_path> status` then silently operates on whatever
        real repository is further up the tree instead of failing, which
        is exactly wrong for a caller about to stage/commit/push against
        what it believes is local_path's own repo (a broken/empty
        cache/plugins/<name> clone with a corrupt `.git` can resolve to
        UkoreHub's own repo root this way). Prefer this over
        is_cloned() before any mutating git operation on a path whose
        `.git` validity isn't otherwise guaranteed."""
        local_path = Path(local_path)
        if not self.is_cloned(local_path):
            return False
        try:
            toplevel = self._run_capture(["rev-parse", "--show-toplevel"], cwd=local_path).strip()
        except GitOperationError:
            return False
        try:
            return Path(toplevel).resolve() == local_path.resolve()
        except OSError:
            return False

    def get_remote_url(self, repo_path: Path) -> str:
        """Raw `origin` URL of an already-cloned repo, or "" if it can't be
        read (e.g. not a git repo, no origin remote) — for a caller that
        wants the URL itself rather than get_github_owner_repo's parsed
        owner/repo pair."""
        try:
            return self._run_capture(["remote", "get-url", "origin"], cwd=Path(repo_path)).strip()
        except GitOperationError:
            return ""

    def get_current_branch(self, repo_path: Path) -> str:
        return self._run_capture(["rev-parse", "--abbrev-ref", "HEAD"], cwd=Path(repo_path)).strip()

    def has_upstream(self, repo_path: Path) -> bool:
        """False for a repo cloned from a brand-new/empty remote: there is
        no `origin/<branch>` yet for the local branch to track, since
        nothing has ever been pushed. `pull`/`push` use this to treat that
        case as "nothing to pull, first push needs --set-upstream" instead
        of failing on git's usual "no such ref was fetched"/"no upstream
        branch" errors, which otherwise block ever completing the first
        sync of a new repo."""
        try:
            self._run_capture(
                ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], cwd=Path(repo_path)
            )
            return True
        except GitOperationError:
            return False

    def _run_streaming(
        self, args: list[str], cwd: Path | None, on_output: OutputCallback, extra_env: dict | None = None
    ) -> None:
        process = subprocess.Popen(
            [self.git_executable, *args],
            cwd=str(cwd) if cwd else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=_non_interactive_env(extra_env),
            creationflags=_NO_WINDOW_FLAGS,
        )
        assert process.stdout is not None
        # git's progress meter ("Receiving objects: 42% (420/1000)...") uses
        # \r to redraw the same line rather than \n, so splitting only on \n
        # would buffer up every tick until the next real newline and make the
        # log look frozen. Treat \r as a line boundary too for a live feed.
        # Lines are also kept here (not just handed to on_output) so a
        # failure can report git's actual message instead of a bare exit
        # code — on_output's caller may log them, but the raised exception
        # is what callers that only catch GitOperationError (e.g. Submit's
        # "Push Failed" dialog) ever actually see.
        buffer = ""
        lines: list[str] = []

        def _emit(line: str) -> None:
            lines.append(line)
            if on_output:
                on_output(line)

        while True:
            char = process.stdout.read(1)
            if char == "":
                break
            if char in ("\n", "\r"):
                if buffer:
                    _emit(buffer)
                buffer = ""
            else:
                buffer += char
        if buffer:
            _emit(buffer)
        return_code = process.wait()
        if return_code != 0:
            detail = "\n".join(lines[-20:])
            message = f"git {' '.join(args)} failed with exit code {return_code}"
            if detail:
                message += f": {detail}"
            raise GitOperationError(message)

    def clone(self, git_url: str, dest: Path, on_output: OutputCallback = None) -> None:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        auth_args, auth_env = self._github_auth_args_and_env(git_url)
        # --progress forces git to emit its progress meter even though
        # stdout is a pipe, not a terminal (git suppresses it by default
        # otherwise).
        self._run_streaming(
            [*auth_args, "clone", "--progress", git_url, str(dest)],
            cwd=dest.parent,
            on_output=on_output,
            extra_env=auth_env,
        )

    def pull(self, local_path: Path, on_output: OutputCallback = None) -> None:
        # Read the remote URL from the repo itself so the same github.com
        # credential check applies whether it was cloned via HTTPS or SSH.
        try:
            remote_url = self._run_capture(["remote", "get-url", "origin"], cwd=Path(local_path)).strip()
        except GitOperationError:
            remote_url = ""
        auth_args, auth_env = self._github_auth_args_and_env(remote_url)
        if not self.has_upstream(Path(local_path)):
            # Remote has no commits yet (repo was cloned empty, or nothing
            # has been pushed since) — there's no `origin/<branch>` to merge
            # with, so a real `git pull` would only fail with "no such ref
            # was fetched". Nothing to pull; let the caller push first.
            if on_output:
                on_output("Nothing to pull yet (remote has no commits).")
            return
        # --no-rebase: explicitly request a merge (not rebase)
        # reconciliation. Without this, modern git refuses to pull at all
        # on diverged branches ("Need to specify how to reconcile
        # divergent branches") unless the user has a global
        # pull.rebase/pull.ff default configured — we can't rely on that
        # being set, and our conflict-resolution workflow below is built
        # around a real merge commit, not a rebase.
        self._run_streaming(
            [*auth_args, "pull", "--no-rebase", "--progress"],
            cwd=Path(local_path),
            on_output=on_output,
            extra_env=auth_env,
        )

    def fetch(self, repo_path: Path) -> None:
        """Updates remote-tracking refs (origin/<branch>) only — unlike
        pull(), never touches the working tree or local branch, so it's safe
        to run silently in the background (Submit's commit history panel
        poll) without risking a merge into whatever the user currently has
        checked out or in progress."""
        repo_path = Path(repo_path)
        try:
            remote_url = self._run_capture(["remote", "get-url", "origin"], cwd=repo_path).strip()
        except GitOperationError:
            remote_url = ""
        auth_args, auth_env = self._github_auth_args_and_env(remote_url)
        # Bounded: this runs silently in the background (Submit's commit
        # history poll) and must fail fast rather than hang the QThread
        # forever if the network stalls instead of cleanly refusing.
        self._run_capture([*auth_args, "fetch", "--quiet"], cwd=repo_path, extra_env=auth_env, timeout=30)

    def force_sync(self, repo_path: Path, on_output: OutputCallback = None) -> None:
        """Discards every local change and unpushed commit and makes
        repo_path exactly match its remote's current branch — fetch +
        reset --hard origin/<branch> + clean -fd. Also clears any
        in-progress merge (reset --hard drops MERGE_HEAD). Deliberately
        bypasses every dirty-tree/unpushed-commit/merge-conflict gate
        pull()/push() respect — callers must confirm with the user first,
        this method itself never asks."""
        repo_path = Path(repo_path)
        try:
            remote_url = self._run_capture(["remote", "get-url", "origin"], cwd=repo_path).strip()
        except GitOperationError:
            remote_url = ""
        auth_args, auth_env = self._github_auth_args_and_env(remote_url)
        self._run_streaming(
            [*auth_args, "fetch", "--progress"], cwd=repo_path, on_output=on_output, extra_env=auth_env
        )
        branch = self.get_current_branch(repo_path)
        self._run_capture(["reset", "--hard", f"origin/{branch}"], cwd=repo_path)
        self._run_capture(["clean", "-fd"], cwd=repo_path)

    def open_or_sync(self, git_url: str, dest: Path, on_output: OutputCallback = None) -> str:
        dest = Path(dest)
        if not self.is_cloned(dest):
            self.clone(git_url, dest, on_output=on_output)
            return "cloned"
        self.pull(dest, on_output=on_output)
        return "pulled"

    def push(self, local_path: Path, on_output: OutputCallback = None) -> None:
        local_path = Path(local_path)
        try:
            remote_url = self._run_capture(["remote", "get-url", "origin"], cwd=local_path).strip()
        except GitOperationError:
            remote_url = ""
        auth_args, auth_env = self._github_auth_args_and_env(remote_url)
        push_args = ["push", "--progress"]
        if not self.has_upstream(local_path):
            # First push to a remote that had no commits when it was cloned:
            # plain `git push` fails with "no upstream branch" since nothing
            # was ever fetched to configure tracking against. --set-upstream
            # both creates the branch on the remote and wires up tracking so
            # every later pull/push on this repo is a normal one.
            push_args += ["--set-upstream", "origin", self.get_current_branch(local_path)]
        self._run_streaming([*auth_args, *push_args], cwd=local_path, on_output=on_output, extra_env=auth_env)

    def stage_paths(self, repo_path: Path, paths: list[str]) -> None:
        if not paths:
            return
        self._run_capture_batched(["add"], paths, Path(repo_path))

    def unstage_paths(self, repo_path: Path, paths: list[str]) -> None:
        if not paths:
            return
        self._refuse_incoming(Path(repo_path), paths, "unstaged")
        self._run_capture_batched(["reset", "HEAD"], paths, Path(repo_path))

    def get_commit_files(self, repo_path: Path, commit_hash: str) -> list[str]:
        """Relative paths of every file changed in a single commit. --root
        is required for this to return anything on a repo's very first
        commit (no parent to diff against otherwise)."""
        try:
            output = self._run_capture(
                ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", commit_hash],
                cwd=Path(repo_path),
            )
        except GitOperationError:
            return []
        return [line for line in output.splitlines() if line]

    def revert_paths(self, repo_path: Path, *, modified_paths: list[str], untracked_paths: list[str]) -> None:
        """Discards working-tree changes. Tracked/modified files are reset to
        HEAD via checkout; untracked files have no HEAD version to reset to,
        so they're removed instead via git clean."""
        repo_path = Path(repo_path)
        self._refuse_incoming(repo_path, [*modified_paths, *untracked_paths], "reverted")
        if modified_paths:
            self._run_capture_batched(["checkout"], modified_paths, repo_path)
        if untracked_paths:
            self._run_capture_batched(["clean", "-f"], untracked_paths, repo_path)

    def commit(self, repo_path: Path, message: str, amend: bool = False) -> None:
        """Never commits a merge: that's complete_merge, which makes sure the
        teammates' side is all there."""
        repo_path = Path(repo_path)
        if self.has_unresolved_merge(repo_path):
            raise GitOperationError(
                "A merge with your teammates' changes isn't finished. Finish or cancel it before committing."
            )
        self._refuse_conflict_markers(repo_path, self._staged_files(repo_path))
        args = ["commit"]
        message = message.strip()
        if amend:
            args.append("--amend")
            if message:
                args += ["-m", message]
            else:
                args.append("--no-edit")
        else:
            args += ["-m", message]
        self._run_capture(args, cwd=Path(repo_path))

    def has_unresolved_merge(self, repo_path: Path) -> bool:
        return (Path(repo_path) / ".git" / "MERGE_HEAD").exists()

    _INDEX_CORRUPT_MARKERS = (
        "index file corrupt",
        "bad index file",
        "index file smaller than expected",
    )

    @classmethod
    def is_index_corrupt_error(cls, message: str) -> bool:
        return any(marker in message for marker in cls._INDEX_CORRUPT_MARKERS)

    _REFLOG_NEW_HASH_RE = re.compile(rb"^[0-9a-f]{40,64} ([0-9a-f]{40,64}) ")
    _REF_HASH_RE = re.compile(rb"^[0-9a-f]{40,64}\s*$")

    def _find_broken_branch_ref(self, git_dir: Path) -> tuple[str, Path] | None:
        """(ref name, ref file) when HEAD's branch file exists but holds
        garbage (e.g. all zeros after a power loss), else None."""
        head = (git_dir / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
        if not head.startswith("ref: refs/heads/"):
            return None
        ref_name = head.removeprefix("ref: ")
        ref_path = git_dir / ref_name
        if not ref_path.is_file() or self._REF_HASH_RE.match(ref_path.read_bytes()):
            return None
        return ref_name, ref_path

    def _last_commit_from_reflogs(self, repo_path: Path, ref_name: str) -> str:
        """Never falls back to origin/<branch>: if that's ahead of the
        working tree, teammates' newer files would show up as local edits
        and the next submit would undo their work. For the same reason a
        damaged log is skipped rather than read up to its last good line."""
        logs_dir = repo_path / ".git" / "logs"
        candidates: set[str] = set()
        for log_path in (logs_dir / "HEAD", logs_dir / ref_name):
            if not log_path.is_file():
                continue
            data = log_path.read_bytes()
            if b"\0" in data or not data.endswith(b"\n"):
                continue
            match = self._REFLOG_NEW_HASH_RE.match(data.splitlines()[-1])
            if match:
                candidates.add(match.group(1).decode("ascii"))
        manual_hint = "Back up the whole repo folder (including .git) and contact your admin."
        if len(candidates) != 1:
            raise GitOperationError(
                f"The branch '{ref_name}' is damaged and its last commit can't be determined safely. {manual_hint}"
            )
        commit_hash = candidates.pop()
        try:
            # Walks the whole history, so a damaged or missing commit fails here.
            self._run_capture(["rev-list", "--count", commit_hash], cwd=repo_path)
        except GitOperationError as exc:
            raise GitOperationError(
                f"The branch '{ref_name}' is damaged and so is its commit history. {manual_hint}\n\n{exc}"
            ) from exc
        return commit_hash

    def repair_index(self, repo_path: Path, on_output: OutputCallback = None) -> Path | None:
        """Rebuilds a corrupt .git/index from HEAD without touching the
        working tree; only the staged/unstaged split is lost. If HEAD's
        branch ref is corrupt too, it's first restored from the local reflog.
        Returns the corrupt index's backup path, or None if the index was
        readable after all and nothing was changed."""
        repo_path = Path(repo_path)
        # A broken .git can resolve to a parent repo — see is_repo_root.
        if not self.is_repo_root(repo_path):
            raise GitOperationError(f"'{repo_path}' is not a valid git repository, so it can't be repaired here.")
        try:
            # Loads the index but matches nothing, so it's cheap on big repos.
            self._run_capture(["ls-files", "--", ".git"], cwd=repo_path)
            return None
        except GitOperationError as exc:
            if not self.is_index_corrupt_error(str(exc)):
                raise
        git_dir = repo_path / ".git"
        # Merge stages live only in the index: rebuilding it mid-merge would
        # let the merge commit silently drop the other side's changes.
        if self.has_unresolved_merge(repo_path):
            raise GitOperationError(
                "This repo is in the middle of a merge, so it can't be repaired automatically. "
                "Back up your files and contact your admin."
            )
        lock_path = git_dir / "index.lock"
        if lock_path.exists():
            raise GitOperationError(
                "Another git process may be using this repo. Close other git programs and try again. "
                f"If nothing else is running, delete this leftover file first:\n{lock_path}"
            )
        index_path = git_dir / "index"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        rebuilt_path = git_dir / f"index.repair-{stamp}"
        backup_path = git_dir / f"index.corrupt-{stamp}"
        broken_ref = self._find_broken_branch_ref(git_dir)
        commit = "HEAD"
        if broken_ref is not None:
            ref_name, ref_path = broken_ref
            ref_lock_path = git_dir / f"{ref_name}.lock"
            if ref_lock_path.exists():
                raise GitOperationError(
                    "Another git process may be using this repo. Close other git programs and try again. "
                    f"If nothing else is running, delete this leftover file first:\n{ref_lock_path}"
                )
            commit = self._last_commit_from_reflogs(repo_path, ref_name)
        # Built beside the real index and swapped in atomically, so a failure
        # never leaves the repo without one (git would read that as every
        # file being staged for deletion).
        try:
            self._run_capture(["read-tree", commit], cwd=repo_path, extra_env={"GIT_INDEX_FILE": str(rebuilt_path)})
            if broken_ref is not None:
                # `git update-ref` refuses to overwrite a broken ref, so the
                # file is replaced directly.
                ref_backup_path = git_dir / f"ref.corrupt-{stamp}"
                new_ref_path = git_dir / f"ref.repair-{stamp}"
                shutil.copy2(ref_path, ref_backup_path)
                new_ref_path.write_bytes(f"{commit}\n".encode("ascii"))
                os.replace(new_ref_path, ref_path)
                if on_output:
                    on_output(f"Restored '{ref_name}' to its last local commit {commit[:10]}")
            shutil.copy2(index_path, backup_path)
            os.replace(rebuilt_path, index_path)
        finally:
            rebuilt_path.unlink(missing_ok=True)
        return backup_path

    # -- merge in progress ---------------------------------------------------

    @staticmethod
    def _parse_entries(output: str) -> list[tuple[str, str, int, str]]:
        """(mode, oid, stage, path) from `ls-files -s -z` / `merge-tree -z`."""
        entries = []
        for line in output.split("\0"):
            if line:
                info, path = line.split("\t", 1)
                mode, oid, stage = info.split(" ")
                entries.append((mode, oid, int(stage), path))
        return entries

    def _read_tree(self, repo_path: Path, tree: str) -> dict[str, _Entry]:
        entries = {}
        for line in self._run_capture(["ls-tree", "-r", "-z", "--full-tree", tree], cwd=repo_path).split("\0"):
            if line:
                info, path = line.split("\t", 1)
                mode, _type, oid = info.split(" ")
                entries[path] = (mode, oid)
        return entries

    def _merge_state(self, repo_path: Path) -> _MergeState:
        """Redoes the merge in memory (index and files untouched) rather than
        trusting the index: unstaging or staging a file mid-merge erases
        every trace there of what came in and what conflicted."""
        heads = (repo_path / ".git" / "MERGE_HEAD").read_text(encoding="ascii").split()
        if len(heads) != 1:
            raise GitOperationError("This merge has more than two sides, so it can't be finished here.")
        try:
            output = self._run_capture(
                ["merge-tree", "--write-tree", "--no-messages", "-z", "HEAD", heads[0]], cwd=repo_path, ok_codes=(0, 1)
            )
        except GitOperationError as exc:
            raise GitOperationError(
                f"Can't check the unfinished merge. This needs Git 2.38 or newer: update Git and try again.\n\n{exc}"
            ) from exc
        tree, _, conflict_info = output.partition("\0")
        conflicts: dict[str, dict[int, _Entry]] = {}
        for mode, oid, stage, path in self._parse_entries(conflict_info):
            conflicts.setdefault(path, {})[stage] = (mode, oid)
        index: dict[str, _Entry] = {}
        unmerged: dict[str, dict[int, _Entry]] = {}
        for mode, oid, stage, path in self._parse_entries(self._run_capture(["ls-files", "-s", "-z"], cwd=repo_path)):
            if stage:
                unmerged.setdefault(path, {})[stage] = (mode, oid)
            else:
                index[path] = (mode, oid)
        return _MergeState(
            head=self._read_tree(repo_path, "HEAD"),
            merged=self._read_tree(repo_path, tree),
            conflicts={**conflicts, **unmerged},
            index=index,
            unmerged=set(unmerged),
        )

    def _refuse_incoming(self, repo_path: Path, paths: list[str], action: str) -> None:
        if not self.has_unresolved_merge(repo_path):
            return
        incoming = self._merge_state(repo_path).incoming.intersection(paths)
        if incoming:
            raise GitOperationError(
                f"These files are part of the unfinished merge with your teammates' changes and can't be {action}, "
                f"because their work would be lost. Finish or cancel the merge first.\n\n{_file_list(incoming)}"
            )

    def _staged_files(self, repo_path: Path) -> list[str]:
        output = self._run_capture(
            ["diff", "--cached", "--name-only", "--no-renames", "--diff-filter=d", "-z"], cwd=repo_path
        )
        return [path for path in output.split("\0") if path]

    @staticmethod
    def _file_has_conflict_markers(path: Path) -> bool:
        if not path.is_file():
            return False
        start = end = False
        with path.open("rb") as file:
            for line in file:
                start = start or line.startswith(b"<<<<<<< ")
                end = end or line.startswith(b">>>>>>> ")
                if start and end:
                    return True
        return False

    def _with_conflict_markers(self, repo_path: Path, paths: list[str]) -> set[str]:
        """Checks the files on disk as well as the index: with Git LFS the
        index only holds a pointer to the content."""
        found = {path for path in paths if self._file_has_conflict_markers(repo_path / path)}
        for batch in self._batches(paths):
            output = self._run_capture(
                [
                    "--literal-pathspecs", "grep", "--cached", "-l", "-z", "-a", "-G", "--all-match",
                    "-e", "^<<<<<<< ", "-e", "^>>>>>>> ", "--", *batch,
                ],
                cwd=repo_path,
                ok_codes=(0, 1),
            )
            found.update(path for path in output.split("\0") if path)
        return found

    def _refuse_conflict_markers(self, repo_path: Path, paths: list[str]) -> None:
        marked = self._with_conflict_markers(repo_path, paths)
        if marked:
            raise GitOperationError(
                "These files still have merge conflict markers (<<<<<<< and >>>>>>>) in them, so they are broken. "
                f"Fix or revert them first.\n\n{_file_list(marked)}"
            )

    def _hash_files(self, repo_path: Path, paths) -> dict[str, str]:
        """Object id each file on disk would get; missing files are left out."""
        existing = [path for path in paths if (repo_path / path).is_file()]
        if not existing:
            return {}
        output = self._run_capture(["hash-object", "--stdin-paths"], cwd=repo_path, stdin="\n".join(existing) + "\n")
        return dict(zip(existing, output.split()))

    def _set_index(self, repo_path: Path, entries: dict[str, _Entry | None]) -> None:
        lines = [f"{e[0]} {e[1]}\t{path}" if e else f"0 {'0' * 40}\t{path}" for path, e in entries.items()]
        if lines:
            self._run_capture(["update-index", "-z", "--index-info"], cwd=repo_path, stdin="\0".join(lines) + "\0")

    def _write_files(self, repo_path: Path, entries: dict[str, _Entry | None]) -> None:
        """Makes these files on disk match the index entries just set."""
        for path, entry in entries.items():
            if entry is None:
                try:
                    (repo_path / path).unlink(missing_ok=True)
                except OSError as exc:
                    raise GitOperationError(f"Can't remove '{path}'. Close any program using it and try again.") from exc
        present = [path for path, entry in entries.items() if entry]
        if present:
            self._run_capture(
                ["checkout-index", "-f", "-z", "--stdin"], cwd=repo_path, stdin="\0".join(present) + "\0"
            )

    def get_conflicted_files(self, repo_path: Path) -> list[str]:
        """Conflicts nobody has decided yet. During a merge that includes
        files that were only staged or unstaged since: ones with conflict
        markers, and ones equal to our own version (what git leaves on disk
        for a binary conflict, so not proof that anyone chose it)."""
        repo_path = Path(repo_path)
        if not self.has_unresolved_merge(repo_path):
            output = self._run_capture(["ls-files", "-u", "-z"], cwd=repo_path)
            return sorted({path for *_, path in self._parse_entries(output)})
        state = self._merge_state(repo_path)
        undecided = set(state.unmerged)
        changed = []
        for path, stages in state.conflicts.items():
            current = state.index.get(path)
            if path in state.unmerged or current == stages.get(_THEIRS_STAGE):
                continue
            if current == stages.get(_OURS_STAGE):
                undecided.add(path)
            elif current is not None:
                changed.append(path)
        return sorted(undecided | self._with_conflict_markers(repo_path, changed))

    def resolve_conflict_file(self, repo_path: Path, file_path: str, keep: str) -> None:
        repo_path = Path(repo_path)
        output = self._run_capture(["--literal-pathspecs", "ls-files", "-u", "-z", "--", file_path], cwd=repo_path)
        stages = {stage: (mode, oid) for mode, oid, stage, path in self._parse_entries(output) if path == file_path}
        if not stages and self.has_unresolved_merge(repo_path):
            stages = self._merge_state(repo_path).conflicts.get(file_path, {})
        if not stages:
            raise GitOperationError(f"'{file_path}' has no conflict to resolve.")
        # A side without an entry deleted the file, so keeping it deletes it.
        chosen = {file_path: stages.get(_OURS_STAGE if keep == "ours" else _THEIRS_STAGE)}
        self._set_index(repo_path, chosen)
        self._write_files(repo_path, chosen)

    def _restore_dropped(self, repo_path: Path, state: _MergeState) -> list[str]:
        """Puts dropped incoming files back into the merge. Returns those
        whose file on disk was edited since; that edit is kept, unstaged."""
        entries = {path: state.merged.get(path) for path in state.dropped}
        on_disk = self._hash_files(repo_path, entries)
        outdated, edited = {}, []
        for path, entry in entries.items():
            current = on_disk.get(path)
            if current == (entry[1] if entry else None):
                continue
            head = state.head.get(path)
            if current is None or (head and current == head[1]):
                outdated[path] = entry
            else:
                edited.append(path)
        self._set_index(repo_path, entries)
        self._write_files(repo_path, outdated)
        return edited

    def complete_merge(self, repo_path: Path) -> list[str]:
        """Commits the merge with every incoming change in it, putting back
        any that were unstaged or reverted. Conflicts must be resolved first
        (get_conflicted_files, resolve_conflict_file). Returns the files that
        were put back but still differ on disk because they were edited."""
        repo_path = Path(repo_path)
        state = self._merge_state(repo_path)
        if state.unmerged:
            raise GitOperationError(f"These files still have conflicts:\n\n{_file_list(state.unmerged)}")
        # Files taken as they are from either side aren't checked: a marker a
        # teammate already pushed must not block everyone else's merge.
        changed_here = [
            path
            for path, entry in state.index.items()
            if entry not in (state.head.get(path), *state.conflicts.get(path, {}).values())
            and (path in state.conflicts or entry != state.merged.get(path))
        ]
        self._refuse_conflict_markers(repo_path, changed_here)
        edited = self._restore_dropped(repo_path, state)
        self._run_capture(["commit", "--no-edit"], cwd=repo_path)
        return edited

    def abort_merge(self, repo_path: Path) -> None:
        """Back to before the pull. Unlike `git merge --abort` it keeps files
        staged since then, refuses if a merged file was edited by hand, and
        cleans up unstaged incoming files, which would block the next pull."""
        repo_path = Path(repo_path)
        state = self._merge_state(repo_path)
        incoming = state.incoming
        known: dict[str, set[str]] = {}
        for path in incoming:
            entries = [state.head.get(path), state.merged.get(path), *state.conflicts.get(path, {}).values()]
            known[path] = {entry[1] for entry in entries if entry}

        self._run_capture(["update-index", "-q", "--refresh"], cwd=repo_path, ok_codes=(0, 1))
        differs = set(self._run_capture(["diff-files", "--name-only", "-z"], cwd=repo_path).split("\0"))
        untracked = {path for path in incoming if path not in state.index}
        on_disk = self._hash_files(repo_path, incoming & (differs | untracked))
        suspects = {path for path, oid in on_disk.items() if oid not in known[path]}
        suspects |= {path for path in incoming if path in state.index and state.index[path][1] not in known[path]}
        edited = suspects - self._with_conflict_markers(repo_path, sorted(suspects & state.conflicts.keys()))
        if edited:
            raise GitOperationError(
                "These files were edited after the merge started, and cancelling it would lose those edits. "
                f"Finish the merge instead, or copy them somewhere else first.\n\n{_file_list(edited)}"
            )

        own = {p for p in state.index.keys() | state.head.keys() if state.index.get(p) != state.head.get(p)} - incoming
        before = {path: state.head.get(path) for path in incoming}
        self._set_index(repo_path, {**before, **{path: state.head.get(path) for path in own}})
        self._write_files(repo_path, before)
        self._run_capture(["merge", "--abort"], cwd=repo_path)

    def get_commit_log(
        self, repo_path: Path, skip: int = 0, limit: int = 30, ref: str = "HEAD", paths: list[str] | None = None
    ) -> list[CommitInfo]:
        """`paths`, when given, scopes the log to commits touching those
        repo-relative paths (e.g. the merge conflict dialog's per-file
        "other side" author lookup: `ref="MERGE_HEAD", paths=[conflicted_path],
        limit=1` — who last touched this specific file on the incoming
        side)."""
        args = [
            "log",
            ref,
            f"--skip={skip}",
            f"--max-count={limit}",
            f"--pretty=format:%H{_FIELD_SEP}%an{_FIELD_SEP}%ae{_FIELD_SEP}%aI{_FIELD_SEP}%s",
        ]
        if paths:
            args += ["--", *paths]
        try:
            output = self._run_capture(args, cwd=Path(repo_path))
        except GitOperationError:
            return []
        commits = []
        for line in output.splitlines():
            if not line:
                continue
            hash_, author, email, date, message = line.split(_FIELD_SEP, 4)
            commits.append(CommitInfo(hash=hash_, author=author, email=email, date=date, message=message))
        return commits

    def get_commit_log_for_path(self, repo_path: Path, relative_path: str, limit: int = 30) -> list[CommitInfo]:
        args = [
            "log",
            f"--max-count={limit}",
            f"--pretty=format:%H{_FIELD_SEP}%an{_FIELD_SEP}%ae{_FIELD_SEP}%aI{_FIELD_SEP}%s",
        ]
        # An empty pathspec is invalid ("fatal: empty string is not a valid
        # pathspec") — omit it entirely to mean "whole repo" (viewing the
        # repo root), only scope to a path when one was actually given.
        if relative_path:
            args += ["--", relative_path]
        try:
            output = self._run_capture(args, cwd=Path(repo_path))
        except GitOperationError:
            return []
        commits = []
        for line in output.splitlines():
            if not line:
                continue
            hash_, author, email, date, message = line.split(_FIELD_SEP, 4)
            commits.append(CommitInfo(hash=hash_, author=author, email=email, date=date, message=message))
        return commits

    def get_github_owner_repo(self, repo_path: Path) -> tuple[str, str] | None:
        """Parses `origin`'s URL for an owner/repo pair, handling both SSH
        (git@github.com:owner/repo.git) and HTTPS (https://github.com/owner/repo.git)
        forms. Returns None if origin isn't a github.com remote at all."""
        try:
            remote_url = self._run_capture(["remote", "get-url", "origin"], cwd=Path(repo_path)).strip()
        except GitOperationError:
            return None
        return self.parse_github_owner_repo(remote_url)

    @staticmethod
    def parse_github_owner_repo(git_url: str) -> tuple[str, str] | None:
        """Same parsing as get_github_owner_repo, but on a raw URL string
        instead of a local repo's `origin` — usable before a repo is even
        cloned (e.g. Repo.git_url straight from the metadata store)."""
        remote_url = git_url[: -len(".git")] if git_url.endswith(".git") else git_url
        if remote_url.startswith("git@github.com:"):
            path = remote_url[len("git@github.com:") :]
        else:
            parsed = urllib.parse.urlparse(remote_url)
            if parsed.hostname not in _GITHUB_HOSTS:
                return None
            path = parsed.path.lstrip("/")
        parts = path.split("/")
        if len(parts) != 2 or not all(parts):
            return None
        return parts[0], parts[1]

    def _add_safe_directory(self, path: str) -> None:
        # Best-effort: if this itself fails, the caller's retry will just
        # hit the same dubious-ownership error again and raise normally.
        subprocess.run(
            [self.git_executable, "config", "--global", "--add", "safe.directory", path],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=_non_interactive_env(),
            creationflags=_NO_WINDOW_FLAGS,
        )

    def _run_capture(
        self,
        args: list[str],
        cwd: Path,
        extra_env: dict | None = None,
        *,
        _retried_ownership: bool = False,
        timeout: float | None = None,
        stdin: str | None = None,
        ok_codes: tuple[int, ...] = (0,),
    ) -> str:
        stdin_args = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
        try:
            result = subprocess.run(
                [self.git_executable, *args],
                cwd=str(cwd),
                **stdin_args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=_non_interactive_env(extra_env),
                creationflags=_NO_WINDOW_FLAGS,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            # Without this, a stalled network op (e.g. a VPN/firewall that
            # silently drops the connection instead of refusing it) hangs
            # the calling QThread forever — see CommitLogWorker's background
            # fetch(), which must never block its own "Loading..." state
            # indefinitely.
            raise GitOperationError(f"git {' '.join(args)} timed out: {exc}") from exc
        except OSError as exc:
            # e.g. WinError 206 "The filename or extension is too long" when
            # a huge pathspec argument list (hundreds/thousands of selected
            # files) blows past Windows' ~32K CreateProcess command-line
            # limit. Surfacing this as a GitOperationError (instead of
            # letting the OSError propagate) matters because the app runs
            # via pythonw.exe with no console — an uncaught exception here
            # has nowhere to print to and just vanishes, so callers relying
            # on `except GitOperationError` around this never see it.
            raise GitOperationError(f"git {' '.join(args)} failed to start: {exc}") from exc
        if result.returncode not in ok_codes:
            stderr = result.stderr.strip()
            if not _retried_ownership:
                match = _DUBIOUS_OWNERSHIP_RE.search(stderr)
                if match:
                    self._add_safe_directory(match.group(1))
                    return self._run_capture(
                        args, cwd, extra_env, _retried_ownership=True, timeout=timeout, stdin=stdin, ok_codes=ok_codes
                    )
            raise GitOperationError(f"git {' '.join(args)} failed: {stderr}")
        return result.stdout

    # Stays safely under Windows' ~32,767-char CreateProcess command-line
    # limit (which subprocess hits directly here since git.exe is launched
    # without a shell) even for repos with thousands of selected paths.
    _MAX_BATCH_CMDLINE_CHARS = 20_000

    def _batches(self, paths: list[str]) -> Iterator[list[str]]:
        batch: list[str] = []
        batch_chars = 0
        for path in paths:
            added = len(path) + 3  # quoting/arg-separator overhead
            if batch and batch_chars + added > self._MAX_BATCH_CMDLINE_CHARS:
                yield batch
                batch = []
                batch_chars = 0
            batch.append(path)
            batch_chars += added
        if batch:
            yield batch

    def _run_capture_batched(self, base_args: list[str], paths: list[str], cwd: Path) -> None:
        for batch in self._batches(paths):
            self._run_capture([*base_args, "--", *batch], cwd=cwd)

    def get_latest_commit(self, repo_path: Path) -> CommitInfo | None:
        repo_path = Path(repo_path)
        try:
            output = self._run_capture(
                ["log", "-1", f"--pretty=format:%H{_FIELD_SEP}%an{_FIELD_SEP}%ae{_FIELD_SEP}%aI{_FIELD_SEP}%s"],
                cwd=repo_path,
            )
        except GitOperationError:
            return None
        output = output.strip()
        if not output:
            return None
        hash_, author, email, date, message = output.split(_FIELD_SEP, 4)
        return CommitInfo(hash=hash_, author=author, email=email, date=date, message=message)

    def get_ahead_behind(self, repo_path: Path) -> tuple[int, int] | None:
        """(ahead, behind) commit counts of HEAD vs. its upstream
        (`origin/<branch>`) — `None` if there's no upstream yet (see
        has_upstream). Caller should fetch() first so this reflects the
        remote's latest state rather than whatever was last fetched."""
        repo_path = Path(repo_path)
        if not self.has_upstream(repo_path):
            return None
        output = self._run_capture(["rev-list", "--left-right", "--count", "HEAD...@{u}"], cwd=repo_path)
        left, right = output.split()
        return int(left), int(right)

    _INDEX_CHANGE_TYPE = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed", "C": "renamed"}
    _WORKTREE_CHANGE_TYPE = {"M": "modified", "D": "deleted"}

    def _parse_status_porcelain(self, repo_path: Path) -> tuple[list[FileChange], list[FileChange]]:
        """Returns (unstaged_changes, staged_changes) — unstaged merges
        untracked files (change_type "untracked") with working-tree
        modifications/deletions of already-tracked files; staged reflects
        the index against HEAD. See get_working_tree_status for the legacy
        bucketed-paths view derived from this same parse."""
        # -z gives NUL-delimited, unquoted paths. Without it, git wraps any
        # path containing a space (or other "unusual" characters) in double
        # quotes, which would otherwise end up baked into the path string
        # here and make every downstream `git add`/`git reset` on that file
        # fail with "pathspec did not match any files".
        output = self._run_capture(
            ["status", "--porcelain=v1", "--untracked-files=all", "-z"], cwd=repo_path
        )
        entries = output.split("\0")
        unstaged: list[FileChange] = []
        staged: list[FileChange] = []
        i = 0
        while i < len(entries):
            entry = entries[i]
            i += 1
            if not entry:
                continue
            index_status, worktree_status = entry[0], entry[1]
            path = entry[3:]
            if index_status in ("R", "C"):
                # Rename/copy entries are followed by a separate NUL-terminated
                # orig-path token (in place of the " -> old_path" suffix used
                # in non-z porcelain output) that we don't need here.
                i += 1
            if index_status == "?" and worktree_status == "?":
                unstaged.append(FileChange(path=path, change_type="untracked"))
                continue
            if index_status not in (" ", "?"):
                staged.append(FileChange(path=path, change_type=self._INDEX_CHANGE_TYPE.get(index_status, "modified")))
            if worktree_status not in (" ", "?"):
                unstaged.append(FileChange(path=path, change_type=self._WORKTREE_CHANGE_TYPE.get(worktree_status, "modified")))
        return unstaged, staged

    def get_working_tree_status(self, repo_path: Path) -> tuple[list[str], list[str], list[str]]:
        repo_path = Path(repo_path)
        unstaged, staged = self._parse_status_porcelain(repo_path)
        untracked = [fc.path for fc in unstaged if fc.change_type == "untracked"]
        modified = [fc.path for fc in unstaged if fc.change_type != "untracked"]
        return untracked, modified, [fc.path for fc in staged]

    def get_status(self, repo_path: Path) -> RepoStatus:
        repo_path = Path(repo_path)
        commit = self.get_latest_commit(repo_path)
        unstaged, staged = self._parse_status_porcelain(repo_path)
        is_clean = not (unstaged or staged)
        return RepoStatus(
            commit=commit,
            unstaged_changes=unstaged,
            staged_changes=staged,
            is_clean=is_clean,
        )

    def untrack_ignored_files(self, repo_path: Path) -> None:
        self._run_capture(["rm", "-r", "--cached", "."], cwd=Path(repo_path))
        self._run_capture(["add", "."], cwd=Path(repo_path))

    def set_user_identity(self, repo_path: Path, name: str, email: str) -> None:
        """ตั้งค่าชื่อและอีเมลสำหรับ Commit ใน Repo นั้นๆ ( Local config )"""
        repo_path = Path(repo_path)
        if name:
            self._run_capture(["config", "user.name", name], cwd=repo_path)
        if email:
            self._run_capture(["config", "user.email", email], cwd=repo_path)

    def has_user_identity(self, repo_path: Path) -> bool:
        """True if git can resolve a commit author for repo_path — checks the
        effective user.name (local config, falling back to global exactly as
        `git commit` itself does) rather than only the local scope, so a
        machine with a real global identity already set isn't flagged as
        missing one."""
        try:
            return bool(self._run_capture(["config", "user.name"], cwd=Path(repo_path)).strip())
        except GitOperationError:
            return False


    def safe_untrack_and_clean_ignored(self, repo_path: Path, username: str = "UkoreHub Automation") -> None:
        """Untrack ไฟล์ที่อยู่ใน .gitignore และจัดการ Commit การเปลี่ยนแปลงอัตโนมัติ

        เพื่อป้องกันไม่ให้ไฟล์หลุดเข้า Git จนเป็นอุปสรรคต่อการ Auto Pull / Update
        """
        repo_path = Path(repo_path)
        # Mid-merge, re-adding everything would mark each conflict as resolved.
        if not self.is_repo_root(repo_path) or self.has_unresolved_merge(repo_path):
            return

        # 1. ตั้งค่า Identity สำรองชั่วคราวเพื่อป้องกัน Commit ล้มเหลวกรณีไม่มี user.name
        email = f"{username.lower().replace(' ', '_')}@users.noreply.github.com"
        self.set_user_identity(repo_path, username, email)

        # 2. สั่ง Untrack ไฟล์ที่เข้าข่าย .gitignore ออกจาก Index
        try:
            self.untrack_ignored_files(repo_path)
            # 3. ถ้ามี Staged Changes เกิดขึ้นจากการ Untrack ให้ Commit เก็บไว้
            _, modified, staged = self.get_working_tree_status(repo_path)
            if staged or modified:
                self.commit(repo_path, "Auto-untrack gitignored files before sync")
        except GitOperationError:
            # หากไม่มีไฟล์ต้อง Untrack หรือ Commit ไม่สำเร็จ ให้ข้ามไปทำงานขั้นตอนถัดไปได้ทันที
            pass