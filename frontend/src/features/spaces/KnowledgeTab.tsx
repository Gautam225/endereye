import { BookOpen, Check, RefreshCw, Trash2, X } from "lucide-react";
import { useState, type FormEvent } from "react";

import { Button } from "../../components/ui/Button";
import { Card, CardHeader } from "../../components/ui/Card";
import { BareTextArea, TextField } from "../../components/ui/Field";
import { EmptyState, Notice } from "../../components/ui/Notice";
import { SegmentedControl } from "../../components/ui/SegmentedControl";
import { Skeleton } from "../../components/ui/Skeleton";
import { Badge } from "../../components/ui/Status";
import { asApiError } from "../../lib/api";
import { cn } from "../../lib/cn";
import { timeAgo } from "../../lib/format";
import {
  useCreateKnowledge,
  useDeleteKnowledge,
  useApproveSuggestion,
  useKnowledge,
  useRecheckExamples,
  useRejectSuggestion,
  useSuggestionPreview,
  useSuggestions,
  useUpdateKnowledge,
} from "./queries";
import { brokenExamples, recheckSummary, usageSummary } from "./examples";
import { ExpressionsCard } from "./ExpressionsCard";
import { ResultTable } from "./ResultTable";
import type { KnowledgeItem, KnowledgeKind, KnowledgeSuggestion, Space } from "./types";

const KINDS: Array<{ value: KnowledgeKind; label: string }> = [
  { value: "instruction", label: "Instruction" },
  { value: "glossary", label: "Glossary term" },
  { value: "example_sql", label: "Example SQL" },
  { value: "clarification", label: "When to ask" },
];

/** Labels and examples for the fields of each kind of item. */
const FIELDS: Record<
  KnowledgeKind,
  { title: string | null; titleHint: string; body: string; bodyHint: string }
> = {
  instruction: {
    title: null,
    titleHint: "",
    body: "Instruction",
    bodyHint: "The fiscal year starts on 1 April.",
  },
  glossary: {
    title: "Term",
    titleHint: "Active customer",
    body: "Meaning",
    bodyHint: "A customer with at least one completed order in the last 90 days.",
  },
  example_sql: {
    title: "Question, as a person would ask it",
    titleHint: "What is the total revenue by region?",
    body: "SQL",
    bodyHint: "SELECT region, sum(amount) FROM sales GROUP BY 1",
  },
  clarification: {
    title: "When should it ask?",
    titleHint: "the user asks about sales without a time period",
    body: "What should it ask?",
    bodyHint: "Which period do you mean: this month, this quarter or this year?",
  },
};

const KIND_LABEL: Record<KnowledgeKind, string> = {
  instruction: "Instruction",
  glossary: "Glossary",
  example_sql: "Example SQL",
  clarification: "When to ask",
};

/** What the AI is told besides the data: rules, terms and example questions. */
export function KnowledgeTab({ space }: { space: Space }) {
  const editor = space.my_role === "editor";
  return (
    <div className="space-y-5">
      {editor && <SuggestionsCard spaceId={space.id} />}
      <ItemsCard spaceId={space.id} editor={editor} />
      <ExpressionsCard spaceId={space.id} editor={editor} />
    </div>
  );
}

// ── Suggested examples (editors review what other people propose) ─────────────

/** Examples people proposed from an answer. The AI is not shown one until an editor approves it. */
function SuggestionsCard({ spaceId }: { spaceId: string }) {
  const suggestions = useSuggestions(spaceId, true);
  const waiting = suggestions.data ?? [];
  if (waiting.length === 0) return null; // nothing to review: no card
  return (
    <Card>
      <CardHeader
        title={
          <>
            Suggested examples <Badge tone="accent">{waiting.length}</Badge>
          </>
        }
        description="Proposed by people in this space. The AI is not shown a suggestion until you approve it; whoever suggested it is told what you decide."
      />
      <ul className="divide-y divide-border">
        {waiting.map((item) => (
          <SuggestionRow key={item.id} spaceId={spaceId} item={item} />
        ))}
      </ul>
    </Card>
  );
}

function SuggestionRow({ spaceId, item }: { spaceId: string; item: KnowledgeSuggestion }) {
  const approve = useApproveSuggestion(spaceId);
  const reject = useRejectSuggestion(spaceId);
  const [mode, setMode] = useState<"idle" | "approve" | "reject">("idle");
  const [showRows, setShowRows] = useState(false);
  const preview = useSuggestionPreview(spaceId, item.id, showRows);
  const [title, setTitle] = useState(item.title);
  const [body, setBody] = useState(item.body);
  const [note, setNote] = useState(item.note);
  const [trusted, setTrusted] = useState(false);
  const [reason, setReason] = useState("");
  const failure = approve.error ?? reject.error;

  function submitApproval(event: FormEvent) {
    event.preventDefault();
    if (!title.trim() || !body.trim()) return;
    approve.mutate({
      id: item.id,
      change: { title: title.trim(), body: body.trim(), note: note.trim(), trusted },
    });
  }

  function submitRejection(event: FormEvent) {
    event.preventDefault();
    if (reason.trim()) reject.mutate({ id: item.id, reason: reason.trim() });
  }

  return (
    <li className="space-y-2 px-5 py-4">
      <div className="flex flex-wrap items-center gap-2">
        <span className="min-w-0 flex-1 truncate text-[13.5px] font-medium">{item.title}</span>
        <span className="shrink-0 text-[12.5px] text-subtle">
          {item.suggested_by ? `Suggested by ${item.suggested_by}` : "Suggested"} ·{" "}
          {timeAgo(item.created_at)}
        </span>
      </div>
      <pre className="overflow-x-auto rounded-md bg-surface-2/60 px-3 py-2 font-mono text-[12.5px] whitespace-pre-wrap">
        {item.body}
      </pre>

      {showRows && (
        <div className="space-y-1.5">
          {preview.isPending ? (
            <Skeleton className="h-16" />
          ) : preview.isError ? (
            <Notice tone="warn" title="Could not run it">
              {asApiError(preview.error).message}
            </Notice>
          ) : (
            <>
              <ResultTable columns={preview.data.columns} rows={preview.data.rows} />
              <p className="text-[12.5px] text-subtle">
                The first {preview.data.rows.length} rows, as you can see them. Nothing is saved.
              </p>
            </>
          )}
        </div>
      )}

      {mode === "approve" && (
        <form
          onSubmit={submitApproval}
          noValidate
          className="space-y-3 rounded-md border border-border bg-surface-2/40 p-3"
        >
          <TextField
            label="Question, as a person would ask it"
            maxLength={500}
            value={title}
            onChange={(event) => setTitle(event.target.value)}
          />
          <div className="space-y-1.5">
            <label htmlFor={`suggestion-sql-${item.id}`} className="block text-[13px] font-medium">
              SQL
            </label>
            <BareTextArea
              id={`suggestion-sql-${item.id}`}
              rows={4}
              maxLength={20_000}
              spellCheck={false}
              className="font-mono text-[13px]"
              value={body}
              onChange={(event) => setBody(event.target.value)}
            />
          </div>
          <TextField
            label="When it is especially relevant (optional)"
            maxLength={1000}
            value={note}
            onChange={(event) => setNote(event.target.value)}
          />
          <label className="flex items-center gap-2 text-[13px] text-muted">
            <input
              type="checkbox"
              checked={trusted}
              onChange={(event) => setTrusted(event.target.checked)}
              className="size-3.5 accent-[var(--color-accent)]"
            />
            I have verified this SQL (Trusted)
          </label>
          <div className="flex justify-end gap-2">
            <Button size="sm" variant="ghost" onClick={() => setMode("idle")}>
              Cancel
            </Button>
            <Button
              type="submit"
              size="sm"
              variant="primary"
              loading={approve.isPending}
              disabled={!title.trim() || !body.trim()}
            >
              <Check aria-hidden />
              Approve example
            </Button>
          </div>
        </form>
      )}

      {mode === "reject" && (
        <form
          onSubmit={submitRejection}
          noValidate
          className="space-y-3 rounded-md border border-border bg-surface-2/40 p-3"
        >
          <TextField
            label="Why not? They will see this"
            maxLength={300}
            value={reason}
            onChange={(event) => setReason(event.target.value)}
          />
          <div className="flex justify-end gap-2">
            <Button size="sm" variant="ghost" onClick={() => setMode("idle")}>
              Cancel
            </Button>
            <Button
              type="submit"
              size="sm"
              className="text-danger hover:bg-danger-soft"
              loading={reject.isPending}
              disabled={!reason.trim()}
            >
              <X aria-hidden />
              Reject and tell them
            </Button>
          </div>
        </form>
      )}

      {mode === "idle" && (
        <div className="flex flex-wrap gap-1">
          <Button size="sm" variant="ghost" onClick={() => setShowRows((shown) => !shown)}>
            {showRows ? "Hide rows" : "Preview rows"}
          </Button>
          <Button size="sm" variant="secondary" onClick={() => setMode("approve")}>
            Review and approve
          </Button>
          <Button
            size="sm"
            variant="ghost"
            className="text-danger hover:bg-danger-soft"
            onClick={() => setMode("reject")}
          >
            Reject
          </Button>
        </div>
      )}

      {failure && (
        <Notice tone="error" title="That didn't work">
          {asApiError(failure).message}
        </Notice>
      )}
    </li>
  );
}

// ── Instructions, glossary, example SQL ──────────────────────────────────────

function ItemsCard({ spaceId, editor }: { spaceId: string; editor: boolean }) {
  const items = useKnowledge(spaceId);
  const recheck = useRecheckExamples(spaceId);
  const broken = brokenExamples(items.data ?? []);
  const hasExamples = (items.data ?? []).some((item) => item.kind === "example_sql");
  return (
    <Card>
      <CardHeader
        title="Instructions, glossary and examples"
        description="Short rules, business terms, and example questions with the SQL that answers them. Example SQL is checked against this space's tables, and again when they change."
        aside={
          editor &&
          hasExamples && (
            <Button
              size="sm"
              variant="secondary"
              loading={recheck.isPending}
              onClick={() => recheck.mutate()}
              title="Run every example query again on this space's data"
            >
              <RefreshCw aria-hidden />
              Re-check examples
            </Button>
          )
        }
      />
      {recheck.isSuccess && (
        <p role="status" className="border-b border-border px-5 py-2.5 text-[13px] text-muted">
          {recheckSummary(recheck.data)}
        </p>
      )}
      {recheck.isError && (
        <Notice tone="error" title="Could not re-check the examples" className="m-5">
          {asApiError(recheck.error).message}
        </Notice>
      )}
      {broken > 0 && (
        <Notice
          tone="warn"
          title={`${broken} example ${broken === 1 ? "query needs" : "queries need"} fixing`}
          className="m-5"
        >
          A table or column they use was removed or changed. They are not shown to the AI until you
          edit or remove them, or add the table back and re-check.
        </Notice>
      )}
      {editor && <AddItem spaceId={spaceId} />}
      {items.isPending ? (
        <Skeleton className="m-5 h-12" />
      ) : items.isError ? (
        <Notice tone="error" title="Could not load the knowledge" className="m-5">
          {items.error.message}
        </Notice>
      ) : items.data.length === 0 ? (
        <EmptyState icon={BookOpen} title="Nothing here yet">
          {editor
            ? "Add the rules and terms people in this space use, and the questions they ask most."
            : "Editors have not added any instructions, terms or examples."}
        </EmptyState>
      ) : (
        <ul className="divide-y divide-border">
          {items.data.map((item) => (
            <ItemRow key={item.id} spaceId={spaceId} item={item} editor={editor} />
          ))}
        </ul>
      )}
    </Card>
  );
}

function AddItem({ spaceId }: { spaceId: string }) {
  const create = useCreateKnowledge(spaceId);
  const [kind, setKind] = useState<KnowledgeKind>("instruction");
  const [title, setTitle] = useState("");
  const [body, setBody] = useState("");
  const [note, setNote] = useState("");
  const [trusted, setTrusted] = useState(false);
  const error = create.error ? asApiError(create.error) : null;
  const needsTitle = kind !== "instruction";
  const ready = body.trim() !== "" && (!needsTitle || title.trim() !== "");

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!ready) return;
    create.mutate(
      {
        kind,
        title: title.trim(),
        body: body.trim(),
        ...(kind === "example_sql" ? { trusted, note: note.trim() } : {}),
      },
      {
        onSuccess: () => {
          setTitle("");
          setBody("");
          setNote("");
          setTrusted(false);
        },
      },
    );
  }

  return (
    <form onSubmit={submit} noValidate className="space-y-3 border-b border-border p-5">
      <SegmentedControl
        label="What to add"
        options={KINDS}
        value={kind}
        onChange={(value) => {
          setKind(value);
          create.reset();
        }}
      />
      {error && (
        <Notice tone="error" title="Not added">
          {error.fieldErrors.body ?? error.fieldErrors.title ?? error.message}
        </Notice>
      )}
      {needsTitle && (
        <TextField
          label={FIELDS[kind].title ?? ""}
          placeholder={FIELDS[kind].titleHint}
          maxLength={500}
          value={title}
          onChange={(event) => setTitle(event.target.value)}
        />
      )}
      <div className="space-y-1.5">
        <label htmlFor="knowledge-body" className="block text-[13px] font-medium">
          {FIELDS[kind].body}
        </label>
        <BareTextArea
          id="knowledge-body"
          rows={kind === "example_sql" ? 4 : 3}
          maxLength={20_000}
          spellCheck={kind !== "example_sql"}
          className={cn(kind === "example_sql" && "font-mono text-[13px]")}
          placeholder={FIELDS[kind].bodyHint}
          value={body}
          onChange={(event) => setBody(event.target.value)}
        />
      </div>
      {kind === "example_sql" && (
        <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-end">
          <TextField
            label="When is it especially relevant? (optional)"
            maxLength={1000}
            value={note}
            onChange={(event) => setNote(event.target.value)}
          />
          <label className="flex h-9 items-center gap-2 text-[13px] text-muted">
            <input
              type="checkbox"
              checked={trusted}
              onChange={(event) => setTrusted(event.target.checked)}
              className="size-3.5 accent-[var(--color-accent)]"
            />
            I have verified this SQL (Trusted)
          </label>
        </div>
      )}
      <div className="flex justify-end">
        <Button type="submit" variant="primary" loading={create.isPending} disabled={!ready}>
          Add {KIND_LABEL[kind].toLowerCase()}
        </Button>
      </div>
    </form>
  );
}

function ItemRow({
  spaceId,
  item,
  editor,
}: {
  spaceId: string;
  item: KnowledgeItem;
  editor: boolean;
}) {
  const remove = useDeleteKnowledge(spaceId);
  const update = useUpdateKnowledge(spaceId);
  const [confirming, setConfirming] = useState(false);
  const failure = remove.error ?? update.error;
  const sql = item.kind === "example_sql";

  return (
    <li className="space-y-1.5 px-5 py-3">
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={sql ? "accent" : "neutral"}>{KIND_LABEL[item.kind]}</Badge>
        {item.trusted && !item.check_error && <Badge tone="ok">Trusted</Badge>}
        {item.check_error && <Badge tone="warn">Needs fixing</Badge>}
        <span className="min-w-0 flex-1 truncate text-[13.5px] font-medium">
          {item.title || item.body}
        </span>
        {editor &&
          (confirming ? (
            <div className="flex shrink-0 gap-1">
              <Button size="sm" variant="ghost" onClick={() => setConfirming(false)}>
                Keep
              </Button>
              <Button
                size="sm"
                className="text-danger hover:bg-danger-soft"
                loading={remove.isPending}
                onClick={() => remove.mutate(item.id)}
              >
                Remove
              </Button>
            </div>
          ) : (
            <div className="flex shrink-0 items-center gap-1">
              {sql && !item.check_error && (
                <Button
                  size="sm"
                  variant="ghost"
                  loading={update.isPending}
                  onClick={() => update.mutate({ id: item.id, change: { trusted: !item.trusted } })}
                >
                  {item.trusted ? "Remove trust" : "Mark trusted"}
                </Button>
              )}
              <Button
                variant="ghost"
                size="icon"
                aria-label={`Remove ${item.title || "this item"}`}
                onClick={() => setConfirming(true)}
              >
                <Trash2 aria-hidden />
              </Button>
            </div>
          ))}
      </div>
      {(item.title || sql) && (
        <pre
          className={cn(
            "overflow-x-auto rounded-md bg-surface-2/60 px-3 py-2 text-[12.5px] whitespace-pre-wrap",
            sql && "font-mono",
          )}
        >
          {item.body}
        </pre>
      )}
      {item.note && <p className="text-[12.5px] text-subtle">{item.note}</p>}
      {sql && !item.check_error && (
        <p className="text-[12.5px] text-subtle">
          {usageSummary(item, item.last_used_at ? timeAgo(item.last_used_at) : null)}
        </p>
      )}
      {item.check_error && (
        <Notice tone="warn" title="This SQL no longer runs, so the AI is not shown it">
          {item.check_error}
        </Notice>
      )}
      {failure && (
        <Notice tone="error" title="That didn't work">
          {asApiError(failure).message}
        </Notice>
      )}
    </li>
  );
}
