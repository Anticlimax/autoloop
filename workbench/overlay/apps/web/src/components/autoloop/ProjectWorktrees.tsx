import { useGT } from "gt-react";
import { useEffect, useId, useState } from "react";
import { Button } from "../ui/button";
import { useAutoLoop, type createApi } from "./api";

type WorktreeApi = ReturnType<typeof createApi>;
type Health = Awaited<ReturnType<WorktreeApi["worktreeHealth"]>>;
type Plan = Awaited<ReturnType<WorktreeApi["previewWorktreeCleanup"]>>;
type Receipt = Awaited<ReturnType<WorktreeApi["applyWorktreeCleanup"]>>;

export function ProjectWorktrees({
  slug,
  canOperate,
  standalone,
}: {
  slug: string;
  canOperate: boolean;
  standalone: boolean;
}) {
  const { api } = useAutoLoop();
  const gt = useGT();
  const titleId = useId();
  const [health, setHealth] = useState<Health>();
  const [healthFailed, setHealthFailed] = useState(false);
  const [revision, setRevision] = useState(0);
  const [plan, setPlan] = useState<Plan>();
  const [pending, setPending] = useState<"preview" | "apply">();
  const [failure, setFailure] = useState<"preview" | "apply">();
  const [receipt, setReceipt] = useState<Receipt>();
  const cleanupActions: Record<string, string> = {
    would_remove: gt`Remove worktree`,
    would_prune_metadata: gt`Prune stale Git registration`,
    would_archive: gt`Archive worktree`,
  };

  useEffect(() => {
    const controller = new AbortController();
    void api.worktreeHealth(slug, controller.signal, standalone && canOperate).then(
      (result) => {
        if (!controller.signal.aborted) setHealth(result);
      },
      () => {
        if (!controller.signal.aborted) setHealthFailed(true);
      },
    );
    return () => controller.abort();
  }, [api, slug, revision, standalone, canOperate]);

  function refreshHealth() {
    setHealth(undefined);
    setHealthFailed(false);
    setRevision((value) => value + 1);
  }

  async function preview() {
    if (!health || pending) return;
    setReceipt(undefined);
    setFailure(undefined);
    if (health.plan) {
      setPlan(health.plan);
      setHealth({ ...health, plan: null });
      return;
    }
    setPlan(undefined);
    setPending("preview");
    try {
      const result = await api.previewWorktreeCleanup(slug);
      if (result) setPlan(result);
      else setHealth(null);
    } catch {
      setFailure("preview");
    } finally {
      setPending(undefined);
    }
  }

  async function applyCleanup() {
    if (!canOperate || !health || !plan?.candidates.length || pending) return;
    setPlan(undefined);
    setFailure(undefined);
    setPending("apply");
    try {
      const result = await api.applyWorktreeCleanup(slug);
      if (result) {
        setReceipt(result);
        refreshHealth();
      } else {
        setHealth(null);
      }
    } catch {
      setFailure("apply");
      refreshHealth();
    } finally {
      setPending(undefined);
    }
  }

  return (
    <section
      className="project-worktrees"
      data-standalone={standalone ? "" : undefined}
      aria-labelledby={titleId}
    >
      <h3
        id={titleId}
        className={standalone ? "sr-only" : undefined}
      >{gt`Worktree health and cleanup`}</h3>
      {health ? (
        <dl className="project-worktree-counts">
          <div>
            <dt>{gt`Active`}</dt>
            <dd>{health.activeCount}</dd>
          </div>
          <div>
            <dt>{gt`Pending cleanup`}</dt>
            <dd>{health.pendingCount}</dd>
          </div>
          <div>
            <dt>{gt`Archived`}</dt>
            <dd>{health.archivedCount}</dd>
          </div>
        </dl>
      ) : healthFailed ? (
        <div className="project-worktree-actions">
          <p role="alert">{gt`Could not load worktree health.`}</p>
          <Button variant="outline" size="sm" onClick={refreshHealth}>{gt`Retry`}</Button>
        </div>
      ) : (
        <p role="status">
          {health === null
            ? gt`Worktree cleanup is unavailable for this project on the current AutoLoop Engine.`
            : gt`Loading worktree health…`}
        </p>
      )}

      {plan && (
        <div className="project-worktree-plan">
          <p role="status">
            {plan.candidates.length
              ? gt`Worktrees in this cleanup plan: ${{ count: plan.candidates.length }}.`
              : gt`No worktrees are eligible for cleanup.`}
          </p>
          {plan.candidates.length > 0 && (
            <>
              <ul>
                {plan.candidates.map(({ path, branch, detail, action }) => (
                  <li key={path}>
                    <div>{path}</div>
                    {branch && <div>{branch}</div>}
                    <strong>
                      {Object.hasOwn(cleanupActions, action) ? cleanupActions[action] : action}
                    </strong>
                    <div>{detail}</div>
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      )}

      {health && canOperate && (
        <div className="project-worktree-actions">
          <Button variant="outline" size="sm-multiline" disabled={!!pending} onClick={preview}>
            {pending === "preview" ? gt`Preparing cleanup plan…` : gt`Preview cleanup plan`}
          </Button>
          <Button
            variant="warning-outline"
            size="sm-multiline"
            disabled={!!pending || !plan?.candidates.length}
            onClick={applyCleanup}
          >
            {pending === "apply" ? gt`Cleaning up worktrees…` : gt`Confirm cleanup`}
          </Button>
        </div>
      )}

      {failure && (
        <p className="project-modal-error" role="alert">
          {failure === "preview"
            ? gt`Could not load the cleanup plan. Try previewing it again.`
            : gt`The cleanup result could not be confirmed. Review the updated counts and preview a new plan before retrying.`}
        </p>
      )}
      {receipt && (
        <p role="status">
          {gt`Worktrees removed: ${{ removed: receipt.removed }}. Stale Git registrations pruned: ${{ pruned: receipt.prunedMetadata }}. Worktrees archived in this cleanup: ${{ archived: receipt.archivedNow.length }}.`}
        </p>
      )}

      {health && (
        <>
          <p>{gt`Archive retention: ${{ days: health.archiveTtlDays }} days.`}</p>
          {health.archived.length > 0 && (
            <details className="project-worktree-recovery project-worktree-plan">
              <summary>{gt`Archive recovery guide`}</summary>
              <p>{gt`Find the worktree’s archive record on the AutoLoop host and follow its restore instructions. Ask the host administrator for help accessing the archive.`}</p>
              <ul>
                {health.archived.map(({ path, manifest }) => (
                  <li key={manifest}>
                    <div>{path}</div>
                    <div>{manifest}</div>
                  </li>
                ))}
              </ul>
            </details>
          )}
        </>
      )}
    </section>
  );
}
