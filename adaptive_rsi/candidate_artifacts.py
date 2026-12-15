"""Read the exact candidate advertised for review, without running publication recovery."""
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import delivery_approval as approval
from .config import fingerprint
from .generation_retention import (MAX_RECORD_BYTES, managed_directory, valid_generation_directory,
                                   valid_generation_record)
from .gitops import git
from .store import decode_evidence
from .storage_tools import PATCH_PREVIEW_LIMIT, _regular_reader, read_patch_preview, run_artifact_path


ERRORS = {
    "candidate_revision_conflict": (409, "Candidate version changed; reopen the task before approving"),
    "candidate_evidence_mismatch": (409, "The reviewed patch changed or does not match sealed evidence"),
    "candidate_revision_required": (428, "Reload the candidate and supply its review revision"),
    "candidate_artifact_missing": (404, "Run has no artifacts in this state directory"),
    "patch_too_large": (413, "Candidate patch exceeds the 2 MiB UI size limit; download it from the run directory instead"),
}


class CandidateError(ValueError):
    def __init__(self, code):
        self.code = code
        self.status, message = ERRORS[code]
        super().__init__(message)


def static_revision(run_id, task_id, risk):
    return fingerprint({"kind": "static_review", "run": run_id, "task": task_id, "risk": risk})


@dataclass(frozen=True)
class CandidateSnapshot:
    run_id: str
    revision: Optional[str]
    kind: str
    generation: Optional[str]
    base: Optional[str]
    commit: Optional[str]
    tree: Optional[str]
    patch_hash: Optional[str]
    evaluation: dict
    paths: list
    delivery_record: Optional[dict]
    run: dict
    result: dict
    task: Optional[dict]
    records: dict
    has_history: bool
    latest: bool

    def project_result(self):
        result = dict(self.result)
        if self.kind == "replay":
            # Preserve the original run in storage. Legacy consumers see the replay checks too.
            result.update(base=self.base, patch_hash=self.patch_hash, evaluation=self.evaluation)
            if "review" in result:
                result["original_review"] = result.pop("review")
        return result

    def review(self):
        # Never expose the generation directory or the internal publication binding.
        fields = ("run_id", "revision", "kind", "generation", "base", "commit", "tree",
                  "patch_hash", "evaluation", "paths")
        return {**{key: getattr(self, key) for key in fields},
                "can_review": bool(self.kind == "static_review" and self.latest and self.task
                                   and self.task["state"] == self.run["state"] == "blocked"
                                   and not self.result.get("human_takeover")
                                   and not self.delivery_record)}

    def check_revision(self, revision, *, required=False):
        if not revision and (required or self.kind != "original" or self.has_history
                             or self.run["state"] == "awaiting_approval"):
            raise CandidateError("candidate_revision_required")
        if (not self.revision and self.kind == "replay") or (self.kind == "original" and self.has_history):
            raise CandidateError("candidate_evidence_mismatch")
        if revision is not None and revision != self.revision:
            raise CandidateError("candidate_revision_conflict")


def snapshot(runtime, run_id):
    """Only database reads. May be nested in the /run projection's snapshot."""
    store = runtime.store
    with store.snapshot():
        run = store.one("SELECT * FROM runs WHERE id=?", (run_id,))
        if not run:
            raise CandidateError("candidate_artifact_missing")
        task = store.one("SELECT * FROM tasks WHERE id=? AND project=?", (run["task"], run["project"]))
        records = approval.records_for(store.query, run_id)
        result = decode_evidence(run["result"])
        replay = records.get("delivery-generation")
        if replay is not None:
            try:
                valid = valid_generation_record(replay)
            except (ValueError, KeyError, TypeError, AttributeError):
                valid = False
            if not valid:
                raise CandidateError("candidate_evidence_mismatch")
        history = "delivery-generation-history:" + run_id
        has_history = bool(store.one("SELECT 1 FROM settings WHERE key>=? AND key<? LIMIT 1",
                                     (history + ":", history + ";")))
        config = runtime.config(run["project"]) if task and result.get("patch_hash") else {}
        delivery = approval.details(store, run, config, task, records, result)
        revision = (delivery or {}).get("revision")
        latest = True
        paths = []
        if replay is not None:
            kind, evidence = "replay", replay
            base = replay.get("parent")
        elif "candidate_static_review" in result:
            kind = "static_review"
            risk = result["candidate_static_review"]
            evidence = risk if isinstance(risk, dict) else {}
            paths = evidence.get("paths", [])
            revision = static_revision(run_id, run["task"], evidence)
            base = evidence.get("base")
            latest = store.one("SELECT id FROM runs WHERE task=? ORDER BY started DESC,rowid DESC LIMIT 1",
                               (run["task"],)) == {"id": run_id}
        else:
            kind, evidence, base = "original", result, run["base"]
            # Non-publishable history still gets a stable identity for chunk requests.
            if not revision:
                revision = fingerprint({"run": run_id, "result": run["result"], "base": base})
        binding = replay if replay is not None else records.get("delivery-candidate", {})
        return CandidateSnapshot(
            run_id=run_id, revision=revision, kind=kind, generation=binding.get("generation"), base=base,
            commit=binding.get("commit" if replay is not None else "head"), tree=binding.get("tree"),
            patch_hash=evidence.get("patch_hash"), evaluation=evidence.get("evaluation", {}), paths=paths,
            delivery_record=delivery, run=run, result=result, task=task, records=records,
            has_history=has_history, latest=latest)


def _original(store, candidate, download):
    run = candidate.run
    path = run_artifact_path(store, run, "candidate.patch")
    if path != store.root / "runs" / candidate.run_id / "candidate.patch":
        raise CandidateError("candidate_artifact_missing")
    # Only an explicit chunk request needs to hash more than the preview limit.
    with managed_directory(store, candidate.run_id) as parent:
        payload = read_patch_preview(path.name, dir_fd=parent,
                                     limit=MAX_RECORD_BYTES if download else PATCH_PREVIEW_LIMIT)
    if payload is None:
        raise CandidateError("patch_too_large")
    if candidate.patch_hash is None and candidate.kind == "original" and run["state"] != "awaiting_approval":
        return payload  # Unsealed historical previews are never eligible for a grant.
    # pipeline writes exactly one newline after checked() strips Git's trailing newlines.
    patch = payload.decode("utf-8").removesuffix("\n")
    if not patch or fingerprint(patch) != candidate.patch_hash:
        raise CandidateError("candidate_evidence_mismatch")
    if candidate.kind == "static_review":
        if (not isinstance(candidate.paths, list) or not candidate.paths or
                any(not isinstance(path, str) or not path for path in candidate.paths) or
                candidate.base != run["base"]):
            raise CandidateError("candidate_evidence_mismatch")
    else:
        source = candidate.evaluation.get("source")
        if source is not None and (source.get("patch_hash") != candidate.patch_hash or
                                   source.get("base") != candidate.base):
            raise CandidateError("candidate_evidence_mismatch")
    return payload


def _replay(store, candidate):
    record = candidate.records["delivery-generation"]
    directory = Path(record["directory"])
    root = store.root / "runs" / candidate.run_id / "generations"
    repo = directory / "candidate"
    if (directory.parent != root or not valid_generation_directory(record, candidate.run, candidate.run_id)
            or repo.is_symlink() or (repo / ".git").is_symlink()
            or repo.resolve() != repo):
        raise CandidateError("candidate_evidence_mismatch")
    if not (repo / ".git").is_dir():
        raise CandidateError("candidate_artifact_missing")
    with _regular_reader(directory / "replay-evidence.json") as stream:
        raw = stream.read(MAX_RECORD_BYTES + 1)
    if (len(raw) > MAX_RECORD_BYTES or fingerprint(json.loads(raw)) != record["evidence_hash"]
            or candidate.evaluation.get("execution_environment") !=
            candidate.result["evaluation"]["execution_environment"]):
        raise CandidateError("candidate_evidence_mismatch")

    def local(*args):
        return git(repo, "--no-replace-objects", *args, local_only=True)

    commit, parent = candidate.commit, candidate.base
    if (local("rev-list", "--parents", "-n", "1", commit).split() != [commit, parent]
            or local("rev-parse", "--verify", commit + "^{tree}") != candidate.tree):
        raise CandidateError("candidate_evidence_mismatch")
    # The replay directory's candidate.patch is the *input* from the original run.
    patch = local("diff", parent, commit, "--binary", "--no-ext-diff", "--no-textconv")
    if (not patch or fingerprint(patch) != candidate.patch_hash or
            local("rev-parse", "--verify", record["ref"]) != commit):
        raise CandidateError("candidate_evidence_mismatch")
    return (patch + "\n").encode("utf-8")


def read_patch(runtime, run_id, revision, *, download=False, approving=False, reviewing=False):
    candidate = snapshot(runtime, run_id)
    if reviewing and not candidate.review()["can_review"]:
        raise CandidateError("candidate_revision_conflict")
    # Older retry clients identify the latest immutable blocked run by ID.
    if not reviewing or revision is not None:
        candidate.check_revision(revision, required=download or approving)
    if approving and (candidate.kind == "static_review"
                      or not (candidate.delivery_record or {}).get("can_approve")):
        raise CandidateError("candidate_revision_conflict")
    try:
        if candidate.kind == "replay":
            payload = _replay(runtime.store, candidate)
        else:
            payload = _original(runtime.store, candidate, download)
    except CandidateError:
        raise
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        raise CandidateError("candidate_artifact_missing") from None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        if candidate.kind == "original" and not candidate.patch_hash:
            raise CandidateError("candidate_artifact_missing") from None
        raise CandidateError("candidate_evidence_mismatch") from None
    if snapshot(runtime, run_id) != candidate:
        raise CandidateError("candidate_revision_conflict")
    if not download and len(payload) > PATCH_PREVIEW_LIMIT:
        raise CandidateError("patch_too_large")
    return candidate, payload
