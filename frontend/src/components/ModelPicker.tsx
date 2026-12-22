import { ChevronDown } from "lucide-react";
import { groupByProvider, providerName } from "../lib/modelChoice";
import type { ModelOut } from "../types";

interface ModelPickerProps {
  models: ModelOut[];
  selected: string | null;
  onChange: (id: string) => void;
  disabled?: boolean;
}

/**
 * Which model answers the next question. A native select, grouped by provider:
 * keyboard, screen readers and phones get their own picker for free. Only the
 * models the server offers are listed (a provider appears once its key is set).
 * Hidden when nothing is offered or there is nothing to choose between.
 */
export function ModelPicker({ models, selected, onChange, disabled }: ModelPickerProps) {
  if (models.length < 2 || !selected) return null;
  const groups = groupByProvider(models);
  const options = (list: ModelOut[]) =>
    list.map((m) => (
      <option key={m.id} value={m.id}>
        {m.label}
      </option>
    ));

  return (
    <div className="model-picker">
      <label htmlFor="model-picker" className="sr-only">
        Model
      </label>
      <select
        id="model-picker"
        value={selected}
        onChange={(e) => onChange(e.target.value)}
        disabled={disabled}
        title="Model that answers your next question"
      >
        {groups.length > 1
          ? groups.map((g) => (
              <optgroup key={g.provider} label={providerName(g.provider)}>
                {options(g.models)}
              </optgroup>
            ))
          : options(models)}
      </select>
      <ChevronDown size={14} strokeWidth={2} aria-hidden />
    </div>
  );
}
