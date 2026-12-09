"use client";

/**
 * The candidate's journey outside this office, and the controls that move it.
 *
 *   Shortlisted -> Submitted -> Interview -> Outcome -> Offer -> Placement
 *
 * Every control here maps to exactly one backend transition, and the backend
 * decides what is legal — this only offers the actions that make sense from the
 * state the candidate is actually in, so a reviewer is not invited to record an
 * interview for somebody who has not been submitted anywhere.
 *
 * The four statuses are kept visibly apart, because they are different facts:
 * the verdict panel next door is *our* opinion of the profile; everything here
 * is what a company or associate has done about them.
 */

import { useState } from "react";
import {
  Ban,
  Briefcase,
  CalendarClock,
  CheckCircle2,
  FileSignature,
  History,
  Lock,
  MapPinned,
  Send,
  Workflow,
  X,
} from "lucide-react";

import { useModalFocus } from "@/components/ui/useModalFocus";
import Select from "@/components/ui/Select";
import DateTimePicker from "@/components/ui/DateTimePicker";
// The Sourcing Hub owns what a relationship's `type` means, and exports the
// reading of it. Duplicating that rule here is how the two would drift.
import { normaliseType, type SourcingType } from "@/screens/SourcingHub";
import { STAGE_META, answerLabel } from "@/components/mapping/stages";

import {
  reassignCandidate,
  submitCandidate,
  updateCandidateInterview,
  updateCandidateOffer,
  updateCandidateOutcome,
  type CandidateRecord,
  type InterviewOutcome,
  type InterviewStatus,
  type MappingStageEntry,
  type Office,
  type OfferStatus,
  type RecruitmentEvent,
  type RecruitmentStatus,
  type SourcingClientRecord,
  type StaffMember,
} from "@/lib/api";

type Toast = (message: string, type?: "success" | "error" | "info") => void;

interface Props {
  candidate: CandidateRecord;
  /** Whether this account may move the pipeline. */
  canManage: boolean;
  /** Whether this account may reassign across countries, offices and desks. */
  canReassign: boolean;
  countries: { id: string; name: string }[];
  offices: Office[];
  staff: StaffMember[];
  /**
   * The agency's commercial relationships, from the Sourcing Hub. A candidate
   * is submitted *to* one of these, so the name is picked rather than typed —
   * two spellings of one company are two companies nobody can reconcile later.
   */
  partners: SourcingClientRecord[];
  onToast: Toast;
  /** Called with the updated record so the page can refresh what it holds. */
  onChanged: (record: CandidateRecord) => void;
}

const STATUS_LABEL: Record<RecruitmentStatus, string> = {
  available: "Available",
  submitted_to_company: "Submitted to company",
  submitted_to_associate: "Submitted to associate",
  interviewing: "Interviewing",
  interview_completed: "Interview completed",
  selected: "Selected",
  on_hold: "On hold",
  offer_issued: "Offer issued",
  offer_accepted: "Offer accepted",
};

const OUTCOME_LABEL: Record<InterviewOutcome, string> = {
  selected: "Selected",
  on_hold: "On hold",
  rejected: "Rejected",
  offer_declined: "Offer declined",
};

const INTERVIEW_LABEL: Record<InterviewStatus, string> = {
  pending: "Pending",
  scheduled: "Scheduled",
  completed: "Completed",
  unavailable: "Unavailable",
};

const OFFER_LABEL: Record<OfferStatus, string> = {
  issued: "Issued",
  accepted: "Accepted",
  declined: "Declined",
};

/** What the line under the offer says about it. */
const OFFER_NOTE: Record<OfferStatus, string> = {
  issued: "Waiting for the candidate's answer",
  accepted: "Accepted and signed",
  declined: "Declined by the candidate",
};

const TARGET_TYPE_LABEL: Record<string, string> = {
  company: "Company",
  associate: "Associate",
};

const EVENT_TYPE_LABEL: Record<string, string> = {
  submitted: "Submitted",
  unsubmitted: "Unsubmitted",
  interview: "Interview",
  outcome: "Outcome",
  offer: "Offer",
  mapping: "Mapping",
};

/** "offer_declined" → "Offer declined", for a code with no label of its own. */
function sentenceCase(code: string): string {
  const words = code.replace(/[_-]+/g, " ").trim().toLowerCase();
  return words ? words.charAt(0).toUpperCase() + words.slice(1) : "";
}

function labelOf(map: Record<string, string>, code?: string | null): string {
  if (!code) return "";
  return map[code] ?? sentenceCase(code);
}

const SUBMITTED_STATES: RecruitmentStatus[] = [
  "submitted_to_company",
  "submitted_to_associate",
  "interviewing",
  "interview_completed",
];

/**
 * Which sourcing relationships a candidate of each target type goes to.
 *
 * A *company* is a client that hires directly. An *associate* is a partner the
 * agency places through — an agent or an association.
 *
 * The stored `type` is read through the Sourcing Hub's own `normaliseType`
 * rather than compared directly: `POST /sourcing-clients` takes an unvalidated
 * dict, and real rows carry values outside the union ("business" is on file
 * today). That helper already rules that anything which is not an agent or an
 * association is a client, so reusing it keeps one answer — and, more to the
 * point, means an unrecognised type shows up under Company instead of
 * vanishing from both dropdowns.
 */
const PARTNER_TYPES: Record<"company" | "associate", SourcingType[]> = {
  company: ["client"],
  associate: ["agent", "association"],
};

/** One history line's headline. */
function eventTitle(event: RecruitmentEvent): string {
  switch (event.type) {
    case "submitted":
      return `Submitted to ${event.target_name ?? "—"}`;
    case "unsubmitted":
      return `Unsubmitted from ${event.job_order_id ?? event.target_name ?? "job order"}`;
    case "interview":
      return `Interview ${labelOf(INTERVIEW_LABEL, event.status).toLowerCase()}`.trim();
    case "outcome":
      return `${OUTCOME_LABEL[(event.status ?? "selected") as InterviewOutcome] ?? event.status}${event.returned_to_pool ? " · returned to pool" : ""}`;
    case "mapping": {
      // A step answered on Mapped Candidates. The event carries the answer as
      // `status` and the step's own fields (stamping, medical) beside it.
      const stage = event.stage ?? "resume";
      const entry = { ...(event as MappingStageEntry), answer: event.status ?? undefined, skipped: event.status === "skipped" };
      return `${STAGE_META[stage]?.title ?? stage}: ${answerLabel(stage, entry).toLowerCase()}`;
    }
    default:
      return `Offer ${labelOf(OFFER_LABEL, event.status).toLowerCase()}`.trim();
  }
}

function tone(status: RecruitmentStatus): string {
  if (status === "offer_accepted") return "is-ok";
  if (status === "selected" || status === "offer_issued") return "is-info";
  if (status === "on_hold") return "is-warn";
  return "is-info";
}

function when(value?: string | null): string {
  if (!value) return "—";
  return new Date(value).toLocaleDateString("en-IN", {
    day: "2-digit", month: "short", year: "numeric",
  });
}

function whenExact(value?: string | null): string {
  if (!value) return "—";
  return new Date(value).toLocaleString("en-IN", {
    day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });
}

export default function RecruitmentPanel({
  candidate, canManage, canReassign, countries, offices, staff, partners, onToast, onChanged,
}: Props) {
  const status = (candidate.recruitment_status ?? "available") as RecruitmentStatus;
  const locked = Boolean(candidate.placement_locked);
  const history = candidate.recruitment_history ?? [];

  const [busy, setBusy] = useState(false);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [open, setOpen] = useState<null | "submit" | "interview" | "outcome" | "offer" | "reassign">(null);

  const closeDialog = () => {
    setDialogOpen(false);
    // Drop whichever sub-form was showing, so reopening starts from the
    // pipeline rather than halfway through the last thing somebody abandoned.
    setOpen(null);
  };
  // Focus containment, Escape, and restoring focus to the trigger on close.
  // The same hook every other dialog in this app uses.
  const dialogRef = useModalFocus<HTMLDivElement>(dialogOpen, closeDialog);

  // Submission
  const [targetType, setTargetType] = useState<"company" | "associate">("company");
  const [targetName, setTargetName] = useState("");
  /**
   * True when the destination is not in the Sourcing Hub yet, which happens —
   * a recruiter should not be blocked from recording a real submission because
   * somebody has not filed the company first. Picking "Not listed" reveals the
   * free-text field the form used to be.
   */
  const [targetIsCustom, setTargetIsCustom] = useState(false);
  const [jobOrderId, setJobOrderId] = useState("");
  const [submitNotes, setSubmitNotes] = useState("");
  // Interview
  const [interviewStatus, setInterviewStatus] = useState<InterviewStatus>("scheduled");
  const [interviewAt, setInterviewAt] = useState("");
  const [interviewNotes, setInterviewNotes] = useState("");
  // Outcome
  const [outcome, setOutcome] = useState<InterviewOutcome>("selected");
  const [outcomeNotes, setOutcomeNotes] = useState("");
  // Offer
  const [offerStatus, setOfferStatus] = useState<OfferStatus>("issued");
  const [offerNotes, setOfferNotes] = useState("");
  // Reassignment
  const [country, setCountry] = useState(candidate.profile?.destination_country ?? "");
  const [officeId, setOfficeId] = useState(candidate.office_id ?? "");
  const [staffId, setStaffId] = useState("");
  const [reassignReason, setReassignReason] = useState("");
  /**
   * How the new owner is decided.
   *
   * `auto` is the default and the usual intent: changing a candidate's country
   * moves them to the desk that handles it. `keep` is for a correction to the
   * destination that should not disturb a review already under way, and
   * `named` hands them to a specific person.
   */
  const [ownerMode, setOwnerMode] = useState<"auto" | "keep" | "named">("auto");

  /** Run one transition, reporting the backend's own message on refusal. */
  const run = async (
    label: string,
    action: () => Promise<CandidateRecord>,
  ) => {
    setBusy(true);
    try {
      const updated = await action();
      onChanged(updated);
      onToast(label, "success");
      setOpen(null);
    } catch (error) {
      // The backend refuses duplicate submissions and anything against a locked
      // placement with an explanation; showing it verbatim is more use than a
      // generic failure.
      onToast(error instanceof Error ? error.message : "The change could not be saved", "error");
    } finally {
      setBusy(false);
    }
  };

  const doSubmit = () => {
    if (!targetName.trim()) {
      return onToast(
        targetIsCustom
          ? `Type the ${targetType}'s name`
          : `Choose ${article} ${targetType} to submit to`,
        "info",
      );
    }
    return run(`Submitted to ${targetName.trim()}`, () =>
      submitCandidate(candidate.id, {
        target_type: targetType,
        target_name: targetName.trim(),
        job_order_id: jobOrderId.trim() || null,
        notes: submitNotes.trim(),
      }),
    );
  };

  const doInterview = () => {
    if (!interviewNotes.trim()) return onToast("Add a note for this interview update", "info");
    return run(`Interview marked ${INTERVIEW_LABEL[interviewStatus].toLowerCase()}`, () =>
      updateCandidateInterview(candidate.id, {
        status: interviewStatus,
        interview_at: interviewAt ? new Date(interviewAt).toISOString() : null,
        notes: interviewNotes.trim(),
      }),
    );
  };

  const doOutcome = () => {
    if (!outcomeNotes.trim()) return onToast("Record what the client said", "info");
    const returning = outcome === "rejected" || outcome === "offer_declined";
    return run(
      returning
        ? `${OUTCOME_LABEL[outcome]} — returned to the available pool`
        : `Outcome recorded: ${OUTCOME_LABEL[outcome]}`,
      () => updateCandidateOutcome(candidate.id, { status: outcome, notes: outcomeNotes.trim() }),
    );
  };

  const doOffer = () => {
    if (!offerNotes.trim()) return onToast("Add a note for this offer update", "info");
    const message =
      offerStatus === "accepted"
        ? "Offer accepted — candidate locked to this placement"
        : offerStatus === "declined"
          ? "Offer declined — returned to the available pool"
          : "Offer issued";
    return run(message, () =>
      updateCandidateOffer(candidate.id, { status: offerStatus, notes: offerNotes.trim() }),
    );
  };

  const doReassign = async () => {
    if (!country.trim()) return onToast("Choose the new destination country", "info");
    if (!reassignReason.trim()) return onToast("A reassignment needs a reason", "info");
    setBusy(true);
    try {
      const result = await reassignCandidate(candidate.id, {
        destination_country: country,
        office_id: officeId || null,
        staff_id: ownerMode === "named" ? staffId || null : null,
        keep_current_owner: ownerMode === "keep",
        reason: reassignReason.trim(),
      });
      onChanged(result.candidate);
      const moved = result.reassignment;
      onToast(
        `Reassigned to ${moved.to_country}` +
          (moved.to_office_name ? ` · ${moved.to_office_name}` : "") +
          // Say who picked up the candidate when the destination decided it —
          // the person who pressed the button did not choose them.
          (moved.auto_routed && moved.to_staff_name ? ` — now with ${moved.to_staff_name}` : ""),
        "success",
      );
      setReassignReason("");
      setOpen(null);
    } catch (error) {
      onToast(error instanceof Error ? error.message : "Reassignment failed", "error");
    } finally {
      setBusy(false);
    }
  };

  // Active relationships of the right kind, by name. Inactive ones are left out
  // — submitting a candidate to a relationship the agency has ended is not a
  // thing anyone means to do — but a name already typed is never hidden.
  const partnerOptions = partners
    .filter((row) => PARTNER_TYPES[targetType].includes(normaliseType(row.type)))
    .filter((row) => row.status !== "INACTIVE")
    .map((row) => row.name)
    .filter((name, index, all) => name && all.indexOf(name) === index)
    .sort((left, right) => left.localeCompare(right));

  // "an associate", "a company".
  const article = targetType === "associate" ? "an" : "a";

  const chooseTargetType = (next: "company" | "associate") => {
    setTargetType(next);
    // The previous pick belongs to the other list, so it is cleared rather than
    // left showing a company under "associate".
    setTargetName("");
    setTargetIsCustom(false);
  };

  // Which actions make sense from here. The backend is the authority; this just
  // avoids offering a button whose only outcome would be a refusal.
  const canSubmit = canManage && !locked;
  const canRecordInterview = canManage && !locked && SUBMITTED_STATES.includes(status);
  const canRecordOutcome = canManage && !locked && status === "interview_completed";
  const canIssueOffer = canManage && !locked && (status === "selected" || status === "on_hold");
  const canAnswerOffer = canManage && (status === "offer_issued" || locked);

  // The trigger stays on the profile and carries the answer to "where is this
  // candidate?" — status, who they are with, and whether they are locked — so
  // the common case is answered without opening anything. Everything that
  // *changes* the pipeline lives in the dialog.
  const trigger = (
    <section className="cprof-card recruit-trigger" id="cprof-recruitment">
      <div className="recruit-trigger-main">
        <div className="recruit-trigger-text">
          <h3 className="cprof-card-title">Recruitment pipeline</h3>
          <p className="recruit-sub">
            {candidate.submission_target_name
              ? `With ${candidate.submission_target_name} since ${when(candidate.submission_date)}.`
              : "Not yet submitted to a company or associate."}
          </p>
        </div>
        <span className={`ds-status ${tone(status)}`}><i />{STATUS_LABEL[status] ?? status}</span>
      </div>
      <button
        type="button"
        className="ds-primary-btn recruit-open-btn"
        onClick={() => setDialogOpen(true)}
        aria-haspopup="dialog"
      >
        <Workflow size={15} />
        {canManage || canReassign ? "Manage pipeline" : "View pipeline"}
      </button>
      {locked && (
        <p className="recruit-trigger-lock">
          <Lock size={13} /> Locked to a placement — excluded from new job-order matching.
        </p>
      )}
    </section>
  );

  if (!dialogOpen) return trigger;

  return (
    <>
      {trigger}
      <div className="cm-overlay active" onClick={closeDialog}>
        <div
          ref={dialogRef}
          className="cm-dialog sh-modal recruit-dialog"
          onClick={(event) => event.stopPropagation()}
          role="dialog"
          aria-modal="true"
          aria-labelledby="recruit-dialog-title"
          tabIndex={-1}
        >
          <div className="sh-modal-head">
            <div>
              <h2 id="recruit-dialog-title" className="sh-modal-title">Recruitment pipeline</h2>
              <p className="sh-modal-sub">
                {candidate.profile?.full_name ?? "This candidate"} — where they stand with a
                company or associate. Separate from your own verdict on the profile.
              </p>
            </div>
            <button type="button" className="sh-modal-close" onClick={closeDialog} aria-label="Close">
              <X size={18} />
            </button>
          </div>

          <div className="modal-body sh-modal-body recruit-panel">
      <div className="recruit-head">
        <div>
          <p className="recruit-sub">
            Current stage
          </p>
        </div>
        <span className={`ds-status ${tone(status)}`}><i />{STATUS_LABEL[status] ?? status}</span>
      </div>

      {locked && (
        <p className="recruit-lock" role="status">
          <Lock size={15} />
          <span>
            <strong>Locked to a placement.</strong> This candidate accepted an offer and is
            excluded from new job-order matching. Record the offer as declined if the placement
            falls through.
          </span>
        </p>
      )}

      <div className="recruit-facts">
        <div>
          <span>Submitted to</span>
          <strong>{candidate.submission_target_name || "—"}</strong>
          <small>
            {candidate.submission_target_type
              ? `${labelOf(TARGET_TYPE_LABEL, candidate.submission_target_type)} · ${when(candidate.submission_date)}`
              : "Not submitted"}
          </small>
        </div>
        <div>
          <span>Interview</span>
          <strong>
            {candidate.interview_status ? INTERVIEW_LABEL[candidate.interview_status] : "—"}
          </strong>
          <small>{candidate.interview_at ? whenExact(candidate.interview_at) : "No date set"}</small>
        </div>
        <div>
          <span>Offer</span>
          <strong>{labelOf(OFFER_LABEL, candidate.offer_status) || "—"}</strong>
          <small>
            {locked
              ? OFFER_NOTE.accepted
              : candidate.offer_status
                ? OFFER_NOTE[candidate.offer_status as OfferStatus] ?? sentenceCase(candidate.offer_status)
                : "No standing offer"}
          </small>
        </div>
        <div>
          <span>Last outcome</span>
          <strong>
            {candidate.last_outcome ? OUTCOME_LABEL[candidate.last_outcome] : "—"}
          </strong>
          <small>{when(candidate.last_outcome_at)}</small>
        </div>
        <div>
          <span>Office</span>
          <strong>{candidate.office_name || "Unassigned"}</strong>
          <small>{candidate.profile?.destination_country || "No destination set"}</small>
        </div>
        <div>
          <span>Job order</span>
          <strong>{candidate.job_order_id || "—"}</strong>
          <small>{status === "available" ? "Open to new matching" : "Committed"}</small>
        </div>
      </div>

      {(canManage || canReassign) && (
        <div className="recruit-actions">
          {canSubmit && (
            <button type="button" className="ds-primary-btn" disabled={busy} onClick={() => setOpen(open === "submit" ? null : "submit")}>
              <Send size={15} /> Submit candidate
            </button>
          )}
          {canRecordInterview && (
            <button type="button" className="ds-ghost-btn" disabled={busy} onClick={() => setOpen(open === "interview" ? null : "interview")}>
              <CalendarClock size={15} /> Interview
            </button>
          )}
          {canRecordOutcome && (
            <button type="button" className="ds-ghost-btn" disabled={busy} onClick={() => setOpen(open === "outcome" ? null : "outcome")}>
              <CheckCircle2 size={15} /> Record outcome
            </button>
          )}
          {(canIssueOffer || canAnswerOffer) && (
            <button type="button" className="ds-ghost-btn" disabled={busy} onClick={() => setOpen(open === "offer" ? null : "offer")}>
              <FileSignature size={15} /> Offer
            </button>
          )}
          {canReassign && (
            <button type="button" className="ds-ghost-btn" disabled={busy} onClick={() => setOpen(open === "reassign" ? null : "reassign")}>
              <MapPinned size={15} /> Reassign
            </button>
          )}
        </div>
      )}

      {open === "submit" && (
        <div className="recruit-form">
          <label>
            Send to
            <Select value={targetType} onChange={(value) => chooseTargetType(value as "company" | "associate")} ariaLabel="Submission target type" options={[{ value: "company", label: "Company" }, { value: "associate", label: "Associate" }]} />
          </label>
          <label>
            {targetType === "company" ? "Company" : "Associate"}
            <Select
              value={targetIsCustom ? "__custom__" : targetName}
              onChange={(picked) => {
                setTargetIsCustom(picked === "__custom__");
                setTargetName(picked === "__custom__" ? "" : picked);
              }}
              ariaLabel={targetType === "company" ? "Company" : "Associate"}
              placeholder={partnerOptions.length ? `Select ${article} ${targetType}` : `No ${targetType} on file — choose "Not listed"`}
              options={[...partnerOptions.map((name) => ({ value: name, label: name })), { value: "__custom__", label: "Not listed — type a name" }]}
            />
          </label>
          {targetIsCustom && (
            <label>
              Name
              <input
                value={targetName}
                onChange={(e) => setTargetName(e.target.value)}
                placeholder="Keppel Shipyard"
                maxLength={200}
                autoFocus
              />
            </label>
          )}
          <label>
            Job order (optional)
            <input value={jobOrderId} onChange={(e) => setJobOrderId(e.target.value)} placeholder="JO-1042" />
          </label>
          <label className="is-wide">
            Notes
            <textarea rows={2} value={submitNotes} onChange={(e) => setSubmitNotes(e.target.value)} placeholder="Why this candidate suits this requirement" />
          </label>
          <button type="button" className="ds-primary-btn" disabled={busy || !targetName.trim()} title={!targetName.trim() ? `Choose ${article} ${targetType} first` : undefined} onClick={() => void doSubmit()}>
            <Send size={15} /> Submit and record the date
          </button>
        </div>
      )}

      {open === "interview" && (
        <div className="recruit-form">
          <label>
            Status
            <Select value={interviewStatus} onChange={(value) => setInterviewStatus(value as InterviewStatus)} ariaLabel="Interview status" options={[{ value: "scheduled", label: "Scheduled" }, { value: "completed", label: "Completed" }, { value: "pending", label: "Still pending" }, { value: "unavailable", label: "Candidate unavailable" }]} />
          </label>
          <label>
            Date and time
            <DateTimePicker value={interviewAt} onChange={setInterviewAt} ariaLabel="Interview" />
          </label>
          <label className="is-wide">
            Notes <span aria-hidden="true">*</span>
            <textarea rows={2} value={interviewNotes} onChange={(e) => setInterviewNotes(e.target.value)} placeholder="Round, panel, or why it did not happen" />
          </label>
          <button type="button" className="ds-primary-btn" disabled={busy || !interviewNotes.trim()} title={!interviewNotes.trim() ? "Add a note first" : undefined} onClick={() => void doInterview()}>
            <CalendarClock size={15} /> Save interview status
          </button>
        </div>
      )}

      {open === "outcome" && (
        <div className="recruit-form">
          <label>
            Client decision
            <Select value={outcome} onChange={(value) => setOutcome(value as InterviewOutcome)} ariaLabel="Client decision" options={[{ value: "selected", label: "Selected" }, { value: "on_hold", label: "On hold" }, { value: "rejected", label: "Rejected" }, { value: "offer_declined", label: "Offer declined" }]} />
          </label>
          <label className="is-wide">
            Notes <span aria-hidden="true">*</span>
            <textarea rows={2} value={outcomeNotes} onChange={(e) => setOutcomeNotes(e.target.value)} placeholder="What the company said" />
          </label>
          {(outcome === "rejected" || outcome === "offer_declined") && (
            <p className="recruit-note">
              This returns the candidate to the available pool, where they can be matched against
              new job orders. The decision itself stays on their record.
            </p>
          )}
          <button type="button" className="ds-primary-btn" disabled={busy || !outcomeNotes.trim()} title={!outcomeNotes.trim() ? "Add a note first" : undefined} onClick={() => void doOutcome()}>
            <CheckCircle2 size={15} /> Record outcome
          </button>
        </div>
      )}

      {open === "offer" && (
        <div className="recruit-form">
          <label>
            Offer
            <Select value={offerStatus} onChange={(value) => setOfferStatus(value as OfferStatus)} ariaLabel="Offer status" options={[...(!locked ? [{ value: "issued", label: "Issued" }] : []), { value: "accepted", label: "Accepted / signed" }, { value: "declined", label: "Declined by candidate" }]} />
          </label>
          <label className="is-wide">
            Notes <span aria-hidden="true">*</span>
            <textarea rows={2} value={offerNotes} onChange={(e) => setOfferNotes(e.target.value)} placeholder="Salary, start date, or why it was declined" />
          </label>
          <p className="recruit-note">
            {offerStatus === "accepted"
              ? "Accepting locks this candidate out of new job-order matching."
              : offerStatus === "declined"
                ? "Declining releases the candidate back to the available pool."
                : "Issuing an offer does not lock the candidate; accepting it does."}
          </p>
          <button type="button" className="ds-primary-btn" disabled={busy || !offerNotes.trim()} title={!offerNotes.trim() ? "Add a note first" : undefined} onClick={() => void doOffer()}>
            <FileSignature size={15} /> Save offer status
          </button>
        </div>
      )}

      {open === "reassign" && (
        <div className="recruit-form">
          <label>
            Destination country
            <Select value={country} onChange={setCountry} ariaLabel="Destination country" options={[{ value: "", label: "Select a country" }, ...countries.map((row) => ({ value: row.name, label: row.name }))]} />
          </label>
          <label>
            Office
            <Select value={officeId} onChange={setOfficeId} ariaLabel="Office" options={[{ value: "", label: "Leave unchanged" }, ...offices.map((office) => ({ value: office.id, label: office.name }))]} />
          </label>
          <label>
            New owner
            <Select value={ownerMode} onChange={(value) => setOwnerMode(value as typeof ownerMode)} ariaLabel="New owner" options={[{ value: "auto", label: "Route to the desk for that country" }, { value: "keep", label: `Keep ${candidate.assigned_staff_name || "the current owner"}` }, { value: "named", label: "Choose someone" }]} />
          </label>
          {ownerMode === "named" && (
            <label>
              Staff member
              <Select value={staffId} onChange={setStaffId} ariaLabel="Staff member" options={[{ value: "", label: "Select a staff member" }, ...staff.map((person) => ({ value: person.id, label: person.name }))]} />
            </label>
          )}
          <label className="is-wide">
            Reason <span aria-hidden="true">*</span>
            <textarea rows={2} value={reassignReason} onChange={(e) => setReassignReason(e.target.value)} placeholder="Candidate withdrew from Singapore and asked for Europe" />
          </label>
          <p className="recruit-note">
            {ownerMode === "auto"
              ? "The candidate moves to the desk that handles the new country and goes to whoever there is holding the fewest. Their review restarts with the new owner."
              : ownerMode === "keep"
                ? "The destination moves and ownership stays put — for a correction that should not disturb a review already under way."
                : "Handing the candidate to a specific person. If they are not on the desk for that country, the move is recorded as a deliberate override."}
          </p>
          <button type="button" className="ds-primary-btn" disabled={busy || !country.trim() || !reassignReason.trim()} title={!country.trim() ? "Choose a destination country first" : !reassignReason.trim() ? "Add a reason first" : undefined} onClick={() => void doReassign()}>
            <MapPinned size={15} /> Reassign candidate
          </button>
        </div>
      )}

      <div className="recruit-history">
        <h4><History size={15} /> Pipeline history</h4>
        {history.length === 0 ? (
          <p className="recruit-empty">
            <Briefcase size={16} /> Nothing recorded yet. Submitting this candidate starts the trail.
          </p>
        ) : (
          <ol>
            {[...history].reverse().map((event, index) => (
              <li key={`${event.type}-${event.at}-${index}`}>
                <span className="recruit-event-type">{labelOf(EVENT_TYPE_LABEL, event.type)}</span>
                <span className="recruit-event-body">
                  <strong>{eventTitle(event)}</strong>
                  {event.notes && <small>{event.notes}</small>}
                  <small className="recruit-event-meta">
                    {whenExact(event.at)}
                    {event.actor_name ? ` · ${event.actor_name}` : ""}
                  </small>
                </span>
              </li>
            ))}
          </ol>
        )}
      </div>

      {!canManage && !canReassign && (
        <p className="recruit-note">
          <Ban size={14} /> You can see this candidate&rsquo;s pipeline but not change it.
        </p>
      )}
          </div>
        </div>
      </div>
    </>
  );
}
