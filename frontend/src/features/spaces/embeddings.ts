import { count } from "../../lib/format";
import type { IndexStatus } from "./types";

/** Where a space's text is turned into vectors: on this server, on a hosted model, or kept here. */
export type EmbeddingPlace = "local" | "hosted" | "kept";

export function embeddingPlace(
  status: Pick<IndexStatus, "embedding_provider" | "hosted_embeddings">,
): EmbeddingPlace {
  if (status.embedding_provider !== "openrouter") return "local";
  return status.hosted_embeddings ? "hosted" : "kept";
}

/** What it means that some pieces were made by another embedding model; null when none were. */
export function staleSummary(stale: number): string | null {
  if (stale <= 0) return null;
  const these = stale === 1 ? "1 piece was" : `${count(stale)} pieces were`;
  return `${these} made by another model, so only keyword search finds ${
    stale === 1 ? "it" : "them"
  } until moved.`;
}
