import { describe, expect, it } from "vitest";

import { embeddingPlace, staleSummary } from "./embeddings";

describe("embeddingPlace", () => {
  it("is local unless a hosted model is chosen", () => {
    expect(embeddingPlace({ embedding_provider: "local", hosted_embeddings: true })).toBe("local");
  });

  it("is hosted when the deployment uses one and the space may", () => {
    expect(embeddingPlace({ embedding_provider: "openrouter", hosted_embeddings: true })).toBe(
      "hosted",
    );
  });

  it("is kept here when the space's database keeps its results in", () => {
    expect(embeddingPlace({ embedding_provider: "openrouter", hosted_embeddings: false })).toBe(
      "kept",
    );
  });
});

describe("staleSummary", () => {
  it("says nothing when every vector is current", () => {
    expect(staleSummary(0)).toBeNull();
  });

  it("says what waiting pieces mean", () => {
    expect(staleSummary(1)).toBe(
      "1 piece was made by another model, so only keyword search finds it until moved.",
    );
    expect(staleSummary(1200)).toBe(
      "1,200 pieces were made by another model, so only keyword search finds them until moved.",
    );
  });
});
