"use client";

import { useEffect, useRef, useState, type DragEvent, type FormEvent, type ReactNode } from "react";
import {
  ArrowLeft,
  BriefcaseBusiness,
  CheckCircle2,
  FileText,
  Fingerprint,
  Globe2,
  LoaderCircle,
  ScanLine,
  ShieldCheck,
  UploadCloud,
  X,
} from "lucide-react";

import MultiSelect from "@/components/ui/MultiSelect";
import Select from "@/components/ui/Select";
import {
  listCountriesAPI,
  listJobDesignationsAPI,
  type CountryRow,
  type JobDesignation,
} from "@/lib/api";

export interface CandidateUploadFiles {
  resume?: File | null;
  aadhaar?: File[];
  passport?: File[];
  full_name?: string;
  email?: string;
  phone?: string;
  job_id?: string;
  job_title?: string;
  /**
   * Every country the candidate would go to, in the order they were picked.
   *
   * The first is the primary one — it is what the CV policy, the allocation
   * balancer and the job-order matcher read — and the rest are kept so a
   * candidate open to three Gulf states is not recorded as open to one.
   */
  destination_countries?: string[];
}

interface CandidateUploadScreenProps {
  saving: boolean;
  error?: string | null;
  onBack?: () => void;
  onSubmit: (files: CandidateUploadFiles) => void;
}

const IDENTITY_ACCEPT = ".pdf,.jpg,.jpeg,.png,.webp,.tif,.tiff,.heic,.heif";
const RESUME_ACCEPT = `${IDENTITY_ACCEPT},.doc,.docx,.rtf,.txt`;

function formatBytes(bytes: number): string {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function UploadSlot({ id, title, copy, accept, files, maxFiles = 1, icon, disabled, onChange }: {
  id: string;
  title: string;
  copy: string;
  accept: string;
  files: File[];
  maxFiles?: number;
  icon: ReactNode;
  disabled: boolean;
  onChange: (files: File[]) => void;
}) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);

  const addFiles = (incoming: FileList | File[]) => {
    if (disabled) return;
    const next = [...files];
    for (const file of Array.from(incoming)) {
      const duplicate = next.some((current) => (
        current.name === file.name && current.size === file.size && current.lastModified === file.lastModified
      ));
      if (!duplicate && next.length < maxFiles) next.push(file);
    }
    onChange(next);
    if (inputRef.current) inputRef.current.value = "";
  };

  const takeDrop = (event: DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setDragging(false);
    addFiles(event.dataTransfer.files);
  };

  const remaining = maxFiles - files.length;

  return (
    <div
      className={`cupload-slot ${files.length ? "has-file" : ""} ${dragging ? "is-dragging" : ""}`}
      onDragOver={(event) => {
        event.preventDefault();
        if (!disabled) setDragging(true);
      }}
      onDragLeave={() => setDragging(false)}
      onDrop={takeDrop}
    >
      <input
        ref={inputRef}
        id={id}
        className="cupload-native"
        type="file"
        tabIndex={-1}
        aria-hidden="true"
        accept={accept}
        multiple={maxFiles > 1}
        disabled={disabled}
        onChange={(event) => event.target.files && addFiles(event.target.files)}
      />
      <div className="cupload-slot-icon" aria-hidden="true">{icon}</div>
      <div className="cupload-slot-copy">
        <div className="cupload-slot-title">
          {title}<span>Optional{maxFiles > 1 ? ` · Up to ${maxFiles}` : ""}</span>
        </div>
        {files.length ? (
          <div className="cupload-files">
            {files.map((file, index) => (
              <div className="cupload-file" key={`${file.name}-${file.size}-${file.lastModified}`}>
                <CheckCircle2 size={15} />
                <span title={file.name}>{file.name}</span>
                <small>{formatBytes(file.size)}</small>
                <button
                  type="button"
                  className="cupload-file-remove"
                  aria-label={`Remove ${file.name}`}
                  disabled={disabled}
                  onClick={() => onChange(files.filter((_, fileIndex) => fileIndex !== index))}
                >
                  <X size={14} />
                </button>
              </div>
            ))}
          </div>
        ) : <p>{copy}</p>}
      </div>
      {remaining > 0 && (
        <button type="button" className="cscreen-btn" disabled={disabled} aria-label={`Choose ${title} file${maxFiles > 1 ? "s" : ""}`} onClick={() => inputRef.current?.click()}>
          <UploadCloud size={15} /> {files.length ? "Add another" : `Choose file${maxFiles > 1 ? "s" : ""}`}
        </button>
      )}
    </div>
  );
}

export default function CandidateUploadScreen({ saving, error = null, onBack, onSubmit }: CandidateUploadScreenProps) {
  const [resume, setResume] = useState<File[]>([]);
  const [aadhaar, setAadhaar] = useState<File[]>([]);
  const [passport, setPassport] = useState<File[]>([]);
  const [fullName, setFullName] = useState("");
  const [email, setEmail] = useState("");
  const [phone, setPhone] = useState("");
  const [jobId, setJobId] = useState("");
  const [destinationCountries, setDestinationCountries] = useState<string[]>([]);
  const [jobs, setJobs] = useState<JobDesignation[]>([]);
  const [countries, setCountries] = useState<CountryRow[]>([]);
  const [taxonomyError, setTaxonomyError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    Promise.all([listJobDesignationsAPI(), listCountriesAPI()])
      .then(([jobResponse, countryResponse]) => {
        if (cancelled) return;
        setJobs(jobResponse.items.filter((item) => item.active));
        setCountries(countryResponse.items.filter((item) => item.active));
        setTaxonomyError(null);
      })
      .catch((reason: unknown) => {
        if (cancelled) return;
        setTaxonomyError(reason instanceof Error ? reason.message : "Could not load job and country preferences.");
      });
    return () => { cancelled = true; };
  }, []);

  // The server accepts a submission with nothing in it and files a blank
  // candidate, so the form asks for one thing a recruiter could find them by.
  const hasSomething = Boolean(
    fullName.trim() || phone.trim() || email.trim() || resume.length || aadhaar.length || passport.length,
  );
  const [attempted, setAttempted] = useState(false);
  const showEmptyError = attempted && !hasSomething;

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (saving) return;
    if (!hasSomething) {
      setAttempted(true);
      // After the render that reveals the message, so there is something to scroll to.
      window.setTimeout(() => {
        document.getElementById("candidate-empty-error")?.scrollIntoView({ behavior: "smooth", block: "center" });
      }, 0);
      return;
    }
    setAttempted(false);
    onSubmit({
      resume: resume[0] ?? null,
      aadhaar,
      passport,
      full_name: fullName.trim(),
      email: email.trim(),
      phone: phone.trim(),
      job_id: jobId,
      job_title: jobs.find((job) => job.id === jobId)?.title,
      destination_countries: destinationCountries,
    });
  };

  const submitLabel = saving
    ? "Creating candidate..."
    : resume.length ? "Read resume and add candidate" : "Add candidate";
  const emptyError = (
    <div id="candidate-empty-error" className="cscreen-error" role="alert" hidden={!showEmptyError}>
      Enter a name, phone number or email, or attach a document, before adding the candidate.
    </div>
  );

  return (
    <form className="cscreen cupload" onSubmit={submit} style={{ animation: "fadeIn 0.3s ease" }}>
      <div className={`cscreen-topbar ${onBack ? "" : "cupload-toolbar"}`}>
        {onBack ? (
          <button type="button" className="jod-back" onClick={onBack} disabled={saving}>
            <ArrowLeft size={15} /> Back to candidates
          </button>
        ) : (
          <span className="cupload-toolbar-note">
            {saving ? "Creation continues if you leave this section." : "One candidate per submission."}
          </span>
        )}
        <button type="submit" className="cscreen-btn is-primary" disabled={saving}>
          {saving ? <LoaderCircle className="cupload-spin" size={16} /> : <ScanLine size={16} />}
          {submitLabel}
        </button>
      </div>

      <header className="cedit-hero cupload-hero">
        <span className="cprof-monogram" aria-hidden="true"><ScanLine size={28} /></span>
        <div>
          <h1 className="cprof-name">Add candidate</h1>
          <p className="cprof-meta">Enter candidate details and preferences. A resume can be added now or later.</p>
        </div>
      </header>

      {error && <div className="cscreen-error" role="alert">{error}</div>}
      {emptyError}
      {saving && (
        <div className="cupload-active" role="status">
          <LoaderCircle className="cupload-spin" size={18} />
          <div>
            <strong>{resume.length || aadhaar.length || passport.length ? "Reading the documents" : "Creating candidate"}</strong>
            <span>You can open another section. The top bar will notify you when this finishes.</span>
          </div>
        </div>
      )}

      <section className="cupload-details" aria-labelledby="candidate-details-title">
        <div className="cupload-section-title">
          <h3 id="candidate-details-title">Candidate details</h3>
          <p>Add whatever is available now. At least a name, phone number, email or one document is needed.</p>
        </div>
        <div className="cupload-form-grid">
          <label className="cupload-field">
            <span>Full name</span>
            <input className="modal-input" value={fullName} onChange={(event) => setFullName(event.target.value)} placeholder="Candidate name" autoComplete="name" disabled={saving} />
          </label>
          <label className="cupload-field">
            <span>Email</span>
            <input className="modal-input" type="email" value={email} onChange={(event) => setEmail(event.target.value)} placeholder="candidate@example.com" autoComplete="email" disabled={saving} />
          </label>
          <label className="cupload-field">
            <span>Phone</span>
            <input className="modal-input" type="tel" value={phone} onChange={(event) => setPhone(event.target.value)} placeholder="+91 98765 43210" autoComplete="tel" disabled={saving} />
          </label>
          <div className="cupload-field">
            <label htmlFor="candidate-job"><BriefcaseBusiness size={14} /> Job preference</label>
            <Select id="candidate-job" value={jobId} options={jobs.map((job) => ({ value: job.id, label: job.title }))} onChange={setJobId} placeholder="Select a job" disabled={saving} />
          </div>
          <div className="cupload-field">
            <label htmlFor="candidate-country"><Globe2 size={14} /> Country preference</label>
            <MultiSelect id="candidate-country" values={destinationCountries} options={countries.map((country) => ({ value: country.name, label: country.name }))} onChange={setDestinationCountries} placeholder="Select one or more countries" disabled={saving} />
            {/* Order is the answer, not a detail of the control: the first pick
                is the country every downstream rule reads, so the screen says
                so rather than leaving the recruiter to guess. */}
            <small className="cupload-field-note">
              {destinationCountries.length > 1
                ? `Pick in order of preference — ${destinationCountries[0]} is the primary country.`
                : "Pick as many as the candidate is open to. The first is the primary country."}
            </small>
          </div>
        </div>
        {taxonomyError && <p className="cupload-taxonomy-error">{taxonomyError}</p>}
      </section>

      <div className="cupload-grid">
        <UploadSlot id="candidate-resume" title="Resume" copy="PDF, Word, text or a clear image. Maximum 20 MB." accept={RESUME_ACCEPT} files={resume} icon={<FileText size={22} />} disabled={saving} onChange={setResume} />
        <UploadSlot id="candidate-aadhaar" title="Aadhaar" copy="Add the front and back as two images, or upload one PDF containing both sides." accept={IDENTITY_ACCEPT} files={aadhaar} maxFiles={2} icon={<Fingerprint size={22} />} disabled={saving} onChange={setAadhaar} />
        <UploadSlot id="candidate-passport" title="Passport" copy="Add the front and back as two images, including a readable data page, or upload one PDF containing both sides." accept={IDENTITY_ACCEPT} files={passport} maxFiles={2} icon={<ShieldCheck size={22} />} disabled={saving} onChange={setPassport} />
      </div>

      <section className="cupload-process" aria-label="Candidate creation process">
        <div><span>1</span><strong>Enter details</strong><small>Add contact and work preferences.</small></div>
        <div><span>2</span><strong>Attach documents</strong><small>Optional. Details are read from them automatically.</small></div>
        <div><span>3</span><strong>Candidate created</strong><small>Check the profile and correct anything misread.</small></div>
      </section>

      <div className="cupload-notice">
        <ShieldCheck size={18} />
        <p>Aadhaar numbers are stored securely and shown masked to staff.</p>
      </div>

      <div className="cupload-submit-row">
        {showEmptyError && (
          <span className="cupload-submit-error">Add a name, phone, email or document first.</span>
        )}
        <button type="submit" className="cscreen-btn is-primary" disabled={saving}>
          {saving ? <LoaderCircle className="cupload-spin" size={16} /> : <ScanLine size={16} />}
          {submitLabel}
        </button>
      </div>
    </form>
  );
}
