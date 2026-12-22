import { useCallback, useEffect, useState } from "react";
import { apiJson } from "../api/http";
import { config } from "../config";
import { loadStoredModel, pickModel, storeModel } from "../lib/modelChoice";
import type { ModelOut, ModelsOut } from "../types";

/**
 * The models offered by GET /agent/models and the one the customer picked.
 * The mock agent has no models: the list stays empty and no picker is shown.
 * If the list can't be loaded, `selected` stays null and the server uses its default.
 */
export function useModels() {
  const [models, setModels] = useState<ModelOut[]>([]);
  const [selected, setSelected] = useState<string | null>(null);

  const refresh = useCallback(async (forgetStored = false) => {
    if (config.useMockAgent) return;
    try {
      const offered = await apiJson<ModelsOut>("/agent/models");
      setModels(offered.models);
      setSelected(pickModel(offered, forgetStored ? null : loadStoredModel()));
    } catch {
      setModels([]);
      setSelected(null);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const choose = useCallback((id: string) => {
    setSelected(id);
    storeModel(id);
  }, []);

  /** The server refused the chosen model: reload what it offers and fall back to its default. */
  const rejected = useCallback(() => void refresh(true), [refresh]);

  return { models, selected, choose, rejected };
}
