import type { DocumentInfo, DocumentProgress } from "./types";

/**
 * A saved document is read and indexed on the server after the upload ends. While any is still
 * `processing`, ask again every so often (a refresh in the meantime loses nothing).
 */
export function documentsPollInterval(
  documents: Pick<DocumentInfo, "status">[] | undefined,
): number | false {
  return documents?.some((d) => d.status === "processing") ? 1500 : false;
}

/** "about 3 min left": the time is a guess from the pace so far, so it is kept rough. */
export function timeLeft(seconds: number): string {
  if (seconds < 10) return "a few seconds left";
  if (seconds < 60) return "less than a minute left";
  const minutes = Math.round(seconds / 60);
  if (minutes < 60) return `about ${minutes} min left`;
  const hours = Math.floor(minutes / 60);
  return `about ${hours} h ${minutes % 60} min left`;
}

/**
 * What to tell the person while a document is being read: a line of text, and how far along it is
 * (0 to 1) for a progress bar, or null when the stage cannot be measured.
 */
export function describeProgress(progress: DocumentProgress | null): {
  text: string;
  fraction: number | null;
} {
  if (!progress) return { text: "Reading…", fraction: null };
  const { stage, done, total, seconds_left: left } = progress;
  const counted = total !== null && total > 0;
  const fraction = counted ? Math.min(1, (done ?? 0) / total) : null;
  let text: string;
  if (stage === "indexing") {
    text = "Making it searchable…";
  } else if (stage === "pictures") {
    text = counted
      ? `Reading charts and scans · ${done ?? 0} of ${total}`
      : "Reading charts and scans…";
  } else {
    text = counted && done ? `Reading page ${done} of ${total}` : "Reading…";
  }
  if (stage !== "indexing" && left !== null) text += ` · ${timeLeft(left)}`;
  return { text, fraction: stage === "indexing" ? null : fraction };
}
