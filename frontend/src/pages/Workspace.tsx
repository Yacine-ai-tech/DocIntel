import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { motion, AnimatePresence } from "framer-motion";
import {
  UploadCloud, FileText, Braces, LayoutGrid, RotateCw, Download, Copy, Check,
  ScanSearch, GitBranch, Table2, ShieldCheck, AlertTriangle,
} from "lucide-react";
import { PageHeader } from "../kit/AppShell";
import { Button, Card, Chip, ConfidenceBadge, EmptyState } from "../kit/primitives";
import { PipelineFlow } from "../kit/PipelineFlow";
import { ExecutionStages, Label, Segmented, Select } from "../kit/misc";
import { JSONViewer } from "../kit/JSONViewer";
import { api, downloadBlob, fieldsToCSV, logActivity, ProcessResponse, readPrefs, saveDocument } from "../lib/api";
import { SplitPane } from "../kit/SplitPane";

const ROUTES = [
  { value: "vision_premium", label: "Claude Vision", hint: "Best accuracy · cloud · multilingual" },
  { value: "vision_local", label: "Local Vision", hint: "Private · zero API cost · GPU host" },
  { value: "ocr_fallback", label: "OCR + LLM", hint: "Fast · lightweight · clean documents" },
];

const DOC_TYPES = ["auto", "invoice", "receipt", "contract", "financial_report", "default"].map(
  (v) => ({ value: v, label: v === "auto" ? "Auto-detect" : v.replace("_", " ") }),
);

const STAGES = [
  { id: "upload", label: "Upload", icon: UploadCloud },
  { id: "classify", label: "Classify", icon: ScanSearch },
  { id: "route", label: "Route", icon: GitBranch },
  { id: "extract", label: "Extract", icon: FileText },
  { id: "validate", label: "Validate", icon: ShieldCheck },
];

type Phase = "idle" | "working" | "done" | "error";

export default function Workspace() {
  const [file, setFile] = useState<File | null>(null);
  const [previewURL, setPreviewURL] = useState<string | null>(null);
  const prefs = readPrefs();
  const [route, setRoute] = useState(prefs.route);
  const [routeBRedirect, setRouteBRedirect] = useState<string | null>(null);
  useEffect(() => {
    // Route availability comes from the service itself, not from a client-side guess.
    api.health().then((h) => {
      const b = h.routes?.vision_route_b;
      setRouteBRedirect(b && !b.enabled ? (b.redirects_to ?? "ocr_fallback") : null);
    }).catch(() => setRouteBRedirect(null));
  }, []);
  const [docType, setDocType] = useState(prefs.docType);
  const [phase, setPhase] = useState<Phase>("idle");
  const [stage, setStage] = useState(0);
  const [result, setResult] = useState<ProcessResponse | null>(null);
  const [errMsg, setErrMsg] = useState("");
  const [showJSON, setShowJSON] = useState(prefs.view === "json");
  const [edited, setEdited] = useState<Record<string, string>>({});
  const [dragging, setDragging] = useState(false);
  const [elapsedMs, setElapsedMs] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const timers = useRef<number[]>([]);
  const elapsedInterval = useRef<number | undefined>(undefined);
  // Bumped on every run() call; a resolved/rejected fetch only applies its result if
  // it's still the most recent run. Previously: drop file A, click Analyze, drop file
  // B before it finishes — the UI reset to file B looking idle/ready, but the in-flight
  // request for file A still held its own closures and, with no guard at all, silently
  // populated the results panel with file A's data while the preview showed file B. A
  // real data-integrity bug (extracted fields attributed to the wrong document), not
  // just a UX glitch. pickFile's phase==="working" guard below stops this at the source
  // (matches the pattern Batch.tsx's submit button already got right); this ref is the
  // belt-and-suspenders backstop in case a future code path calls run() again before an
  // earlier one resolves.
  const runIdRef = useRef(0);

  const pickFile = useCallback((f: File | null) => {
    if (!f || phase === "working") return;
    setFile(f);
    setPreviewURL((old) => {
      if (old) URL.revokeObjectURL(old);
      return URL.createObjectURL(f);
    });
    setPhase("idle");
    setResult(null);
    setEdited({});
  }, [phase]);

  const useSample = useCallback(async () => {
    const response = await fetch(`${import.meta.env.BASE_URL}sample-invoice.png`);
    if (!response.ok) return;
    pickFile(new File([await response.blob()], "sample-invoice.png", { type: "image/png" }));
  }, [pickFile]);


  const run = useCallback(async () => {
    if (!file) return;
    const myRunId = ++runIdRef.current;
    setPhase("working");
    setStage(0);
    setErrMsg("");
    setResult(null);
    setEdited({});
    // No per-stage timing in the API: progress the first stages on a
    // timer while the single /process call runs, then fill final state from the real response.
    timers.current.forEach(clearTimeout);
    timers.current = [1, 2, 3].map((i) =>
      window.setTimeout(() => setStage((s) => Math.max(s, i)), i * 900),
    );
    // /process on the live deployment can take 60-100+ seconds (the auto-classify pre-step,
    // or a large/multi-page document) —
    // with only the 4 fixed stage icons above, that reads as "hung" well before it finishes.
    // A running elapsed-time counter is the clearest signal: still working, here's how long.
    const startedAt = Date.now();
    setElapsedMs(0);
    window.clearInterval(elapsedInterval.current);
    elapsedInterval.current = window.setInterval(() => setElapsedMs(Date.now() - startedAt), 250);
    try {
      const res = await api.process(file, route, docType);
      if (runIdRef.current !== myRunId) return; // superseded by a newer run — discard
      timers.current.forEach(clearTimeout);
      window.clearInterval(elapsedInterval.current);
      setStage(STAGES.length - 1);
      setResult(res);
      setPhase(res.error || res.fields?.error ? "error" : "done");
      saveDocument({ ts: Date.now(), name: file.name, size: file.size, result: res });
      logActivity({
        kind: "process",
        title: file.name,
        meta: {
          route: res.route, doc_type: res.doc_type, confidence: res.confidence,
          pages: res.page_count, ms: res.processing_time_ms,
          fallback: (res.fields as Record<string, unknown>)?._fallback_from ?? null,
        },
      });
    } catch (e) {
      if (runIdRef.current !== myRunId) return; // superseded by a newer run — discard
      timers.current.forEach(clearTimeout);
      window.clearInterval(elapsedInterval.current);
      setErrMsg(e instanceof Error ? e.message : String(e));
      setPhase("error");
    }
  }, [file, route, docType]);

  const fields = useMemo(() => {
    const f = result?.fields;
    if (!f || typeof f !== "object") return [];
    return Object.entries(f).filter(([k]) => !k.startsWith("_") && k !== "error" && k !== "note");
  }, [result]);

  const metaFields = (result?.fields ?? {}) as Record<string, unknown>;
  const fallbackFrom = metaFields._fallback_from as string | undefined;
  const note = metaFields._note as string | undefined;

  const exportJSON = () =>
    result && downloadBlob(`${file?.name ?? "document"}.json`, "application/json", JSON.stringify(result, null, 2));
  const exportCSV = () =>
    result?.fields && downloadBlob(`${file?.name ?? "document"}.csv`, "text/csv", fieldsToCSV(result.fields));

  return (
    <div>
      <PageHeader
        title={greeting()}
        sub="Upload a document. DocIntel classifies it, routes it to the right vision model, and returns structured, validated data."
      />

      {/* controls */}
      <div className="mb-4 flex flex-wrap items-end gap-4">
        <div>
          <Label>Extraction route</Label>
          <Segmented value={route} onChange={setRoute} options={ROUTES} />
          {routeBRedirect && route === "vision_route_b" && (
            <p className="mt-2 text-xs text-muted">
              Route B is not provisioned on this deployment; requests are processed with the
              OCR route and marked as a fallback in the result.
            </p>
          )}
        </div>
        <div>
          <Label>Document type</Label>
          <Select value={docType} onChange={setDocType} options={DOC_TYPES} />
        </div>
        {file && (
          <Button onClick={run} disabled={phase === "working"}>
            <RotateCw size={14} className={phase === "working" ? "animate-spin" : ""} />
            {phase === "working" ? "Processing…" : result ? "Re-run" : "Analyze"}
          </Button>
        )}
      </div>

      {/* upload zone — role/tabIndex/onKeyDown make this reachable and operable from the
          keyboard alone. Previously a plain div with a hidden <input>: a keyboard-only
          user had no way to reach the app's primary/landing workflow at all, since Tab
          skipped straight past it and the actual file input was removed from the tab
          order by className="hidden". */}
      {!file && (
        <button type="button" onClick={useSample} className="mb-3 text-[13px] text-body underline underline-offset-4">
          No document at hand? Use a sample invoice (invented data)
        </button>
      )}
      <div
        // Only a "button" while empty — once a file is picked this becomes a plain
        // content container holding its own nested interactive children ("Choose
        // another file", etc.), and role="button" on a container that wraps other
        // interactive elements is invalid ARIA even with tabIndex={-1}.
        role={!file ? "button" : undefined}
        tabIndex={!file ? 0 : undefined}
        aria-label={!file ? "Upload a document — click or press Enter to browse, or drop a file here" : undefined}
        onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => { e.preventDefault(); setDragging(false); pickFile(e.dataTransfer.files[0] ?? null); }}
        onClick={() => !file && inputRef.current?.click()}
        onKeyDown={(e) => {
          if (!file && (e.key === "Enter" || e.key === " ")) {
            e.preventDefault();
            inputRef.current?.click();
          }
        }}
        className={`relative overflow-hidden rounded-panel border transition-all duration-200 ${
          dragging ? "border-[var(--accent)] shadow-card" : "border-line"
        } ${!file ? "cursor-pointer hover:border-line-strong" : ""} bg-surface`}
        style={dragging ? { boxShadow: "0 0 0 3px rgba(199,154,45,.25)" } : undefined}
      >
        <input
          ref={inputRef}
          type="file"
          accept=".pdf,.png,.jpg,.jpeg,.tiff,.webp"
          className="hidden"
          onChange={(e) => pickFile(e.target.files?.[0] ?? null)}
        />

        {!file ? (
          <div className="flex flex-col items-center gap-3 px-6 py-16 text-center">
            <motion.div
              animate={{ y: [0, -4, 0] }}
              transition={{ repeat: Infinity, duration: 2.4, ease: "easeInOut" }}
              className="flex h-14 w-14 items-center justify-center rounded-2xl border border-line-strong"
              style={{ color: "var(--accent)" }}
            >
              <UploadCloud size={24} strokeWidth={1.6} />
            </motion.div>
            <div className="text-[15px] font-semibold text-body">Drop your document here</div>
            <div className="text-[13px] text-muted">or click to browse — PDF · PNG · JPEG · TIFF</div>
          </div>
        ) : (
          <div className="p-5">
            <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-3">
                <FileText size={18} className="text-dim" />
                <div>
                  <div className="text-sm font-semibold text-body">{file.name}</div>
                  <div className="text-xs text-muted">{(file.size / 1024).toFixed(0)} KB</div>
                </div>
              </div>
              <Button variant="ghost" disabled={phase === "working"} onClick={() => inputRef.current?.click()}>
                Choose another file
              </Button>
            </div>
            <PipelineFlow stages={STAGES} active={stage} done={phase === "done"} error={phase === "error"} />
            {phase === "working" && (
              <div className="mt-3 border-t border-line pt-3">
                <ExecutionStages
                  stages={["Reading document", "Detecting type & layout", "Selecting model route", "Extracting fields", "Validating output"]}
                  active={Math.min(stage, 4)}
                />
                <div className="mt-2 flex items-center gap-2 text-xs text-muted">
                  <span className="num">{(elapsedMs / 1000).toFixed(0)}s elapsed</span>
                  {elapsedMs > 20000 && (
                    <span>— performing high-precision document extraction.</span>
                  )}
                </div>
              </div>
            )}
          </div>
        )}
      </div>

      {/* error */}
      <AnimatePresence>
        {phase === "error" && (
          <motion.div initial={{ opacity: 0, y: 6 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0 }} className="mt-4">
            <Card>
              <div className="flex items-start gap-3">
                <AlertTriangle size={17} className="mt-0.5 shrink-0 text-bad" />
                <div>
                  <div className="text-sm font-semibold text-body">Extraction failed</div>
                  <div className="mt-1 text-[13px] text-dim">
                    {errMsg || String(metaFields.error ?? "Unknown error")} {note && `— ${note}`}
                  </div>
                </div>
              </div>
            </Card>
          </motion.div>
        )}
      </AnimatePresence>

      {/* results */}
      <AnimatePresence>
        {phase === "done" && result && (
          <motion.div
            initial={{ opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.25, ease: [0.22, 1, 0.36, 1] }}
            className="mt-6"
          >
            <div className="mb-3 flex flex-wrap items-center gap-2">
              <Chip tone="accent" title="document type">{result.doc_type ?? "unknown"}</Chip>
              <Chip title="route actually used">
                <GitBranch size={11} /> {fallbackFrom ? `OCR fallback (from ${fallbackFrom})` : result.route}
              </Chip>
              {result.page_count != null && <Chip>{result.page_count} page{result.page_count === 1 ? "" : "s"}</Chip>}
              {typeof metaFields._tables_detected === "number" && (
                <Chip><Table2 size={11} /> {String(metaFields._tables_detected)} tables</Chip>
              )}
              {result.processing_time_ms != null && (
                <Chip className="num">{(result.processing_time_ms / 1000).toFixed(1)}s</Chip>
              )}
              <ConfidenceBadge value={result.confidence} />
              <div className="ml-auto flex items-center gap-2">
                <Segmented
                  value={showJSON ? "json" : "cards"}
                  onChange={(v) => setShowJSON(v === "json")}
                  options={[
                    { value: "cards", label: <span className="flex items-center gap-1"><LayoutGrid size={12} /> Cards</span> },
                    { value: "json", label: <span className="flex items-center gap-1"><Braces size={12} /> JSON</span> },
                  ]}
                />
                <Button variant="secondary" onClick={exportJSON}><Download size={13} /> JSON</Button>
                <Button variant="secondary" onClick={exportCSV}><Download size={13} /> CSV</Button>
              </div>
            </div>

            {note && (
              <div className="mb-3 rounded-xl border border-line bg-surface px-4 py-2.5 text-[13px] text-warn">
                {note}
              </div>
            )}

            <SplitPane
              storageKey="docintel.results"
              left={<Card title="Document">
                {previewURL && file?.type.startsWith("image/") ? (
                  <img src={previewURL} alt={file.name} className="max-h-[520px] w-full rounded-lg object-contain" />
                ) : previewURL && file?.type === "application/pdf" ? (
                  <object data={previewURL} type="application/pdf" className="h-[520px] w-full rounded-lg">
                    <EmptyState icon={FileText} title="PDF preview unavailable in this browser" />
                  </object>
                ) : (
                  <EmptyState icon={FileText} title="No preview" />
                )}
              </Card>}
              right={<Card title={showJSON ? "Structured output" : "Extracted fields"}>
                {showJSON ? (
                  <JSONViewer data={result} maxHeight={520} />
                ) : fields.length === 0 ? (
                  <EmptyState title="No fields extracted" hint={note ?? "Try the Claude Vision route for difficult documents."} />
                ) : (
                  <div className="max-h-[520px] space-y-2 overflow-y-auto pr-1">
                    {fields.map(([k, v]) => (
                      <FieldRow
                        key={k}
                        name={k}
                        value={edited[k] ?? (typeof v === "object" ? JSON.stringify(v) : String(v ?? ""))}
                        onChange={(val) => setEdited((e) => ({ ...e, [k]: val }))}
                      />
                    ))}
                  </div>
                )}
              </Card>}
            />
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}

function FieldRow({ name, value, onChange }: { name: string; value: string; onChange: (v: string) => void }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="group flex items-center gap-3 rounded-xl border border-line bg-surface-2 px-3.5 py-2.5">
      <div className="w-32 shrink-0 truncate text-xs font-medium uppercase tracking-wide text-muted" title={name}>
        {name.replace(/_/g, " ")}
      </div>
      <input
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="num min-w-0 flex-1 bg-transparent text-sm text-body outline-none"
      />
      <button
        className="opacity-0 transition-opacity group-hover:opacity-100"
        onClick={() => { navigator.clipboard.writeText(value); setCopied(true); setTimeout(() => setCopied(false), 1000); }}
        aria-label={`copy ${name}`}
      >
        {copied ? <Check size={13} className="text-ok" /> : <Copy size={13} className="text-muted hover:text-body" />}
      </button>
    </div>
  );
}

function greeting() {
  const h = new Date().getHours();
  const g = h < 12 ? "Good morning." : h < 18 ? "Good afternoon." : "Good evening.";
  return `${g} Ready to analyze documents.`;
}
