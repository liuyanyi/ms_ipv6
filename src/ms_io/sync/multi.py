"""One HF plan, independent guarded MS branches, a single invocation budget."""

from dataclasses import dataclass, replace
from time import monotonic

from ..plans import selected
from .execute import Executor, TargetInitialized, check_sites
from .hf import HuggingFace
from .model import STATE, TOOLS
from .ms import ModelScope
from .plan import BRANCH_VERSION, branch_source
from .preview import budget_status, preview
from .snapshot import Snapshot, TargetOptions, inspect_target, observe
from .state import creation_license


@dataclass(frozen=True)
class Member:
    """The mapping is fixed in the plan, including for recovery commands."""

    source: str
    target: str
    plan: dict

    def report(self, result: dict) -> dict:
        return {"source_branch": self.source, "target_branch": self.target, **result}


@dataclass(frozen=True)
class Checked:
    member: Member
    start: Snapshot
    options: TargetOptions
    review: dict


def _comparison(rows: list[dict]) -> dict:
    return {
        "verified": all(r["verified"] for r in rows),
        "completed": all(r["completed"] for r in rows),
        "baseline_recorded": all(r["baseline_recorded"] for r in rows),
        "summary": {
            "branches": len(rows),
            "completed": sum(r["completed"] for r in rows),
            "locked": sum(r["lock"] is not None for r in rows),
            "matched": sum(r["matched"] for r in rows),
            **{
                k: sum(len(r[k]) for r in rows)
                for k in ("missing", "extra", "mismatch", "unverifiable")
            },
        },
    }


def _totals(rows: list[dict]) -> dict:
    """Keep first reads, retries and whole-file reservations distinct."""
    return {
        key: sum(row[key] for row in rows)
        for key in (
            "read_bytes",
            "retry_read_bytes",
            "transfer_reserved_bytes",
            "uploaded_bytes",
            "inline_bytes",
            "put_bytes",
            "retry_put_bytes",
            "reused_bytes",
            "commit_count",
            "commit_bytes",
            "blob_requests",
        )
    }


class BranchSync:
    """Run selected members of a validated v4 plan in their reviewed order."""

    def __init__(self, ms: ModelScope, plan: dict, branch: str | None = None):
        if plan["schema_version"] != BRANCH_VERSION:
            raise ValueError("需要 v4 多分支同步计划")
        self.ms = ms
        self.plan = plan
        self.selected = branch
        self.members = [
            Member(row["source_branch"], row["target_branch"], branch_source(plan, row))
            for row in plan["branches"]
            if branch is None or branch == row["source_branch"]
        ]
        if not self.members:
            raise ValueError(f"计划中没有 HF 源分支 {branch}，请用 show 核对")
        self.current: Member | None = None
        self.executor: Executor | None = None
        self.results: list[dict] = []
        self.created_repo = False

    def _report(self, rows: list[dict]) -> dict:
        return {
            "plan_id": self.plan["plan_id"],
            "source": self.plan["source"],
            "target": {"uri": self.ms.uri, "site": self.ms.site},
            "branches": rows,
        }

    def status(self) -> dict:
        """Only compare the selected pinned files, controls and current MS tips."""
        rows = []
        for member in self.members:
            self.current = member
            rows.append(
                member.report(
                    inspect_target(self.ms, member.plan, branch=member.target)
                )
            )
        return {**self._report(rows), **_comparison(rows)}

    def abort(self, hf: HuggingFace, expected_run_id: str | None) -> dict:
        if self.selected is None:
            raise ValueError("多分支计划终止时需用 --branch 指定一个 HF 源分支")
        self.current = member = self.members[0]
        self.executor = Executor(
            hf, self.ms, member.plan, options=TargetOptions(branch=member.target)
        )
        out = self.executor.abort(expected_run_id=expected_run_id)
        return {
            **self._report([member.report(out)]),
            "aborted": True,
            "completed": False,
            "released": out["released"],
        }

    def _check(
        self,
        options: TargetOptions,
        resume: bool,
        expected_run_id: str | None,
        *,
        after_creation: bool = False,
    ) -> list[Checked]:
        if options.branch is not None:
            raise ValueError("多分支计划已固定目标映射，不能再指定 --target-revision")
        if self.selected is None and (options.overwrite or expected_run_id is not None):
            raise ValueError(
                "--overwrite-path 和 --run-id 需用 --branch 选择一个 HF 源分支"
            )
        if resume and (options.create_private or options.overwrite):
            raise ValueError("恢复时不能更改建仓或覆盖策略")
        if not resume and expected_run_id is not None:
            raise ValueError("--run-id 仅适用于恢复或终止")
        checked: list[Checked] = []
        for member in self.members:
            self.current = member
            snap = observe(
                self.ms,
                member.target,
                allow_missing=True,
                require_private=options.create_private,
                allow_new_branch=True,
            )
            if checked and (snap.missing_repo, snap.head.visibility) != (
                checked[0].start.missing_repo,
                checked[0].start.head.visibility,
            ):
                raise ValueError("多分支预检期间目标仓库或可见性变化")
            if after_creation:
                if snap.missing_repo or (
                    member.target != "master" and not snap.new_branch
                ):
                    raise ValueError("建仓后发现计划外分支或仓库状态变化")
                if member.target == "master":
                    initialized = sorted(
                        p
                        for p in snap.tree
                        if p in TOOLS or selected(p, self.plan["scope"])
                    )
                    if initialized:
                        raise TargetInitialized(
                            "已创建私有仓，初始化文件在同步范围内，尚未发布任何分支。请先预演并核对 "
                            + "，".join(initialized)
                        )
            recovering = resume and snap.control.lock is not None
            if resume and not recovering:
                if self.selected is not None or snap.missing_repo:
                    raise ValueError("目标没有可恢复的锁，请先用 sync status 核对")
                state = snap.control.state
                if (
                    state
                    and state["plan_id"] == member.plan["plan_id"]
                    and snap.tree[STATE].last_change != snap.commit
                ):
                    raise ValueError("本计划已完成的分支头发生变化，无法自动恢复")
            choice = (
                TargetOptions(branch=member.target)
                if recovering
                else replace(options, branch=member.target)
            )
            if snap.missing_repo and options.create_private:
                # An unrecognized sibling license must not silently inherit the first.
                choice = replace(
                    choice,
                    license_id=creation_license(
                        options.license_id
                        if options.license_id is not None
                        else self.plan["license"]
                    ),
                )
            result = preview(
                self.ms,
                member.plan,
                choice,
                resume=recovering,
                expected_run_id=expected_run_id,
                observed=snap,
            )
            checked.append(Checked(member, snap, choice, member.report(result)))
        if resume and not any(
            c.review["resume"] or c.review["replay"] for c in checked
        ):
            self.current = None
            raise ValueError("未找到本计划的锁或已完成分支。首次执行请省略 --resume")
        return checked

    def preview(
        self,
        options: TargetOptions,
        *,
        transfer_budget: int | None = None,
        resume: bool = False,
        expected_run_id: str | None = None,
    ) -> dict:
        rows = [entry.review for entry in self._check(options, resume, expected_run_id)]
        totals = {k: sum(r["summary"][k] for r in rows) for k in rows[0]["summary"]}
        budget = budget_status(
            transfer_budget, totals["required_read_bytes"], totals["pending_lfs_bytes"]
        )
        issues = [
            f"{r['source_branch']} → {r['target_branch']}  {msg}"
            for r in rows
            for msg in r["issues"]
        ]
        warnings = []
        if budget == "insufficient":
            issues.append("共享预算低于所有所选分支的必读量，执行会因预算不足停止。")
        if budget == "uncertain":
            warnings.append(
                "所有分支共用本次预算，能否完成取决于 MS 实际可复用的对象。"
            )
        if resume:
            warnings.append("只读预演未接管锁。正式恢复前请确认所有旧写者均已停止。")
        return {
            **self._report(rows),
            "dry_run": True,
            "ready": not issues,
            "resume": resume,
            "create_private": rows[0]["create_private"],
            "license": rows[0]["license"],
            "create_branches": [r["target_branch"] for r in rows if r["create_branch"]],
            "needs_allow_batches": any(r["needs_allow_batches"] for r in rows),
            "transfer_budget": transfer_budget,
            "budget_status": budget,
            "summary": {"branches": len(rows), **totals},
            "issues": issues,
            "warnings": warnings,
        }

    def run(
        self,
        hf: HuggingFace,
        options: TargetOptions,
        *,
        workers: int = 1,
        transfer_budget: int | None = None,
        resume: bool = False,
        expected_run_id: str | None = None,
    ) -> dict:
        """Check all branches before writing. Stop on the first interrupted member."""
        start = monotonic()
        self.executor = None
        self.results = []
        self.created_repo = False
        if not self.ms.headers:
            raise ValueError("同步写入需要 MODELSCOPE_API_TOKEN")
        if workers < 1 or (transfer_budget is not None and transfer_budget < 0):
            raise ValueError("无效的传输线程数或读取预算")
        check_sites(hf, self.ms, self.members[0].plan)
        while True:
            checked = self._check(
                options, resume, expected_run_id, after_creation=self.created_repo
            )
            for item in checked:
                if not item.review["ready"]:
                    self.current = item.member
                    raise ValueError(
                        "多分支预检未通过，请先加 --dry-run 核对。"
                        + " ".join(item.review["issues"])
                    )
            if not checked[0].start.missing_repo:
                break
            self.current = None
            if (
                not options.create_private
                or self.created_repo
                or not checked[0].start.unchanged(self.ms)
            ):
                raise ValueError("建仓前目标状态发生变化，请重新预演")
            self.ms.create_private(creation_license(checked[0].review["license"]))
            self.created_repo = True
            # Re-bind every member against the real private repository, including
            # its provider-initialized master, before writing any other branch.

        remaining = transfer_budget
        for item in checked:
            self.current = member = item.member
            self.executor = Executor(
                hf,
                self.ms,
                member.plan,
                options=item.options,
                workers=workers,
                transfer_budget=remaining,
            )
            lock = item.review["lock"]
            result = self.executor.run(
                resume=item.review["resume"],
                expected_run_id=lock["run_id"] if lock else None,
                expected_start=item.start,
            )
            self.results.append(member.report(result))
            self.executor = None
            if remaining is not None:
                remaining -= result["transfer_reserved_bytes"]
            if not result["completed"]:
                break
        return {
            **self._report(self.results),
            **_comparison(self.results),
            **_totals(self.results),
            "seconds": monotonic() - start,
            "transfer_budget": transfer_budget,
            "repository_created": self.created_repo,
            "pending_branches": [m.source for m in self.members[len(self.results) :]],
        }

    def partial(self) -> dict | None:
        """Report confirmed results and account for any work in a failed member."""
        spent = list(self.results)
        failed = None
        transfer = getattr(self.executor, "transfer", None)
        if self.executor and transfer and self.current:
            failed = self.current.report(
                {
                    "branch_created": self.executor.branch_created,
                    "plan_id": self.current.plan["plan_id"],
                    **transfer.metrics.report(),
                }
            )
            spent.append(failed)
        if not spent and not self.created_repo:
            return None
        return {
            **self._report(self.results),
            **_totals(spent),
            "completed": False,
            "incomplete": True,
            "repository_created": self.created_repo,
            "interrupted": failed,
            "pending_branches": [m.source for m in self.members[len(self.results) :]],
        }
