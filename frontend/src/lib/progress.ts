/** Words for the pending line while the agent works, from the tool it just used. */
const LABELS: [RegExp, string][] = [
  [/^(list_customer_orders|get_order)/, "Looking up your order"],
  [/eligibility$/, "Checking our policy for your order"],
  [/^search_kb$/, "Checking our guides"],
  [/^(search_products|get_product_details|check_inventory)$/, "Searching our wines"],
  [/^get_delivery_estimate$/, "Checking delivery options"],
  [/^get_store_info$/, "Checking store details"],
  [/^(create_support_ticket|get_support_ticket|list_support_tickets)$/, "Contacting our team"],
  [/^(get_account_summary|get_customer)/, "Checking your account"],
  [/^(cancel_order|request_refund|create_return_request)$/, "Preparing that for you"],
];

export function progressLabel(step: string, name: string | null): string {
  if (step === "kb_retrieval") return "Checking our guides";
  const hit = name ? LABELS.find(([re]) => re.test(name)) : undefined;
  return hit ? hit[1] : "Working on it";
}
