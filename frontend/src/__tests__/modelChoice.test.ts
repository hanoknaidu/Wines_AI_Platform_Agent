import { describe, expect, it } from "vitest";
import { groupByProvider, pickModel } from "../lib/modelChoice";
import type { ModelOut, ModelsOut } from "../types";

const model = (id: string, provider: string, isDefault = false): ModelOut => ({
  id,
  label: id,
  provider,
  context_window: 1_000_000,
  default: isDefault,
});

const offered: ModelsOut = {
  default_model: "claude-sonnet-5-5",
  models: [model("claude-sonnet-5-5", "anthropic", true), model("claude-haiku-5-5", "anthropic"), model("rule-based", "rule_based")],
};

describe("pickModel", () => {
  it("keeps a stored choice that is still offered", () => {
    expect(pickModel(offered, "claude-haiku-5-5")).toBe("claude-haiku-5-5");
  });

  it("falls back to the default when the stored model is no longer offered", () => {
    expect(pickModel(offered, "gpt-6.2-sol")).toBe("claude-sonnet-5-5");
    expect(pickModel(offered, null)).toBe("claude-sonnet-5-5");
  });

  it("uses the first model when the default isn't offered, and null when nothing is", () => {
    expect(pickModel({ ...offered, default_model: "claude-opus-5-5" }, null)).toBe("claude-sonnet-5-5");
    expect(pickModel({ default_model: null, models: [] }, "claude-haiku-5-5")).toBeNull();
  });
});

describe("groupByProvider", () => {
  it("groups by provider in the server's order", () => {
    const groups = groupByProvider([...offered.models, model("gpt-6-luna", "openai")]);
    expect(groups.map((g) => g.provider)).toEqual(["anthropic", "rule_based", "openai"]);
    expect(groups[0].models.map((m) => m.id)).toEqual(["claude-sonnet-5-5", "claude-haiku-5-5"]);
  });
});
