/* Editing and deleting applications and environments (aegisrite-service, Admins with a recent sign-in).
   A delete is confirmed by typing the key back; the server checks it too. An application or environment that had
   incidents is kept as history (hidden everywhere, its incidents kept); one that had none is removed for real. */

import { del, patch } from "./client";
import type { Product } from "./types";

export interface ProductChanged {
  product: Product;
  /** What lives outside the database and was not changed (an SDLC repository entry, a pack folder, topics). */
  notes: string[];
}

export interface RegistryDeleted {
  kind: "removed" | "kept_as_history";
  key: string;
  incidents_kept: number;
  rows_removed: Record<string, number>;
  workflows_stopped: number;
  notes: string[];
}

export const updateProduct = (product: string, body: { name?: string; key?: string; reason: string }) =>
  patch<ProductChanged>(`/api/v1/products/${product}`, body);

export const deleteProduct = (product: string, confirm: string, reason: string) =>
  del<RegistryDeleted>(`/api/v1/products/${product}`, { confirm, reason });

export const renameEnvironment = (product: string, environment: string, key: string, reason: string) =>
  patch<Product>(`/api/v1/products/${product}/environments/${environment}`, { key, reason });

export const deleteEnvironment = (product: string, environment: string, confirm: string, reason: string) =>
  del<RegistryDeleted>(`/api/v1/products/${product}/environments/${environment}`, { confirm, reason });

/** What a delete did, in a sentence for the toast. */
export function deletedText(done: RegistryDeleted): string {
  const kept =
    done.kind === "kept_as_history"
      ? `${done.key} deleted. Its ${done.incidents_kept} incident${done.incidents_kept === 1 ? "" : "s"} stay in the database as history and are no longer shown.`
      : `${done.key} deleted, with its maps, rules and settings. Its key can be used again.`;
  const stopped = done.workflows_stopped ? ` ${done.workflows_stopped} running workflow${done.workflows_stopped === 1 ? "" : "s"} stopped.` : "";
  return kept + stopped;
}
