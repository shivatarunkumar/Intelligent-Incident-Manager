import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { decideAction, decideProposal } from "../api/client";
import type { Action } from "../api/types";

const NAME_KEY = "iim.approver";

function rememberedName(): string {
  try {
    return localStorage.getItem(NAME_KEY) ?? "";
  } catch {
    return "";
  }
}

interface Props {
  incidentId: string;
  action: Action;
  decision: "approve" | "reject";
  onClose: () => void;
  /** "proposal": accept/reject a proposed change (recorded only, nothing runs). Default: execute the action. */
  mode?: "execute" | "proposal";
}

/** No login yet: the person types their name, which is recorded as the approver. */
export function ApproveDialog({ incidentId, action, decision, onClose, mode = "execute" }: Props) {
  const proposal = mode === "proposal";
  const [actor, setActor] = useState(rememberedName);
  const [comment, setComment] = useState("");
  const queryClient = useQueryClient();
  const mutation = useMutation({
    mutationFn: async () =>
      proposal
        ? { status: (await decideProposal(incidentId, action.id, decision === "approve" ? "accept" : "reject",
                                          actor.trim(), comment.trim())).state, results: [] }
        : decideAction(incidentId, action.id, decision, actor.trim(), comment.trim()),
    onSuccess: () => {
      try {
        localStorage.setItem(NAME_KEY, actor.trim());
      } catch {
        /* storage unavailable */
      }
      queryClient.invalidateQueries();
    },
  });
  const outcome = mutation.data?.results?.[0];
  const approving = decision === "approve";

  return (
    <div className="overlay" role="dialog" aria-modal="true" onClick={onClose}>
      <div className="dialog" onClick={(e) => e.stopPropagation()}>
        <h3>{proposal ? (approving ? "Accept proposed change" : "Reject proposed change") : approving ? "Approve and run" : "Reject"}: {action.type}</h3>
        <p className="muted">{proposal ? action.patch_explanation ?? action.description : action.description}</p>
        {!proposal && action.params && Object.keys(action.params).length > 0 && (
          <pre className="params">{JSON.stringify(action.params, null, 2)}</pre>
        )}
        {proposal && (
          <p className="note">
            {approving
              ? "This only records that you accept the change. Nothing is applied: apply the patch in the pipeline repo and raise a pull request."
              : "This records that the proposed change should not be applied."}
          </p>
        )}
        {!proposal && approving && (
          <p className="note">
            Sherlock re-checks the safety policy with fresh facts before running this. If anything changed, it is
            blocked instead.
          </p>
        )}

        {!mutation.isSuccess ? (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              if (actor.trim()) mutation.mutate();
            }}
          >
            <label>
              Your name
              <input value={actor} onChange={(e) => setActor(e.target.value)} required maxLength={100} autoFocus />
            </label>
            <label>
              Comment <span className="muted">(optional)</span>
              <textarea value={comment} onChange={(e) => setComment(e.target.value)} rows={3} maxLength={2000} />
            </label>
            {mutation.isError && <p className="error">{(mutation.error as Error).message}</p>}
            <div className="row end">
              <button type="button" className="btn" onClick={onClose} disabled={mutation.isPending}>
                Cancel
              </button>
              <button
                type="submit"
                className={`btn ${approving ? "primary" : "danger"}`}
                disabled={mutation.isPending || !actor.trim()}
              >
                {mutation.isPending
                  ? approving && !proposal ? "Running…" : "Saving…"
                  : proposal ? (approving ? "Accept" : "Reject") : approving ? "Approve and run" : "Reject"}
              </button>
            </div>
          </form>
        ) : (
          <div>
            <p>
              Result: <strong>{outcome?.status ?? mutation.data?.status}</strong>
            </p>
            {outcome?.result !== undefined && <pre className="params">{JSON.stringify(outcome.result, null, 2)}</pre>}
            <div className="row end">
              <button className="btn primary" onClick={onClose}>
                Close
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
