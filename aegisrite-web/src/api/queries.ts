/* Reads shared by several pages, as react-query hooks. Each throws its failure; pages show it with <Failed>. */

import { useQuery } from "@tanstack/react-query";
import { fetchFixRecords } from "./catalog";
import { api, qs } from "./client";
import { fetchOversightSummary } from "./oversight";
import type { Approval, IncidentListItem, Killswitch, Product } from "./types";

export const keys = {
  products: ["products"] as const,
  killswitch: ["killswitch"] as const,
  incidents: (f: Record<string, unknown>) => ["incidents", f] as const,
  approvals: (f: Record<string, unknown>) => ["approvals", f] as const,
  reviews: ["detection", "reviews"] as const,
};

export const useProducts = () => useQuery({ queryKey: keys.products, queryFn: () => api<Product[]>("/api/v1/products") });

export const useKillswitch = () =>
  useQuery({ queryKey: keys.killswitch, queryFn: () => api<Killswitch>("/api/v1/killswitch"), refetchInterval: 15_000 });

export interface IncidentQuery {
  product?: string;
  environment?: string;
  scope?: "environment" | "all";
  state?: "open" | "suspected" | "closed" | "watching" | "all";
  priority?: string;
  tier?: string;
  review?: "needs_review";
  /** "storm" folds the incidents a storm absorbed into the storm's row. */
  group?: "storm";
  limit?: number;
}

export const useIncidents = (f: IncidentQuery, refetchInterval = 15_000) =>
  useQuery({
    queryKey: keys.incidents({ ...f }),
    queryFn: () => api<IncidentListItem[]>(`/api/v1/incidents${qs({ ...f, limit: f.limit ?? 200 })}`),
    refetchInterval,
  });

export const usePendingApprovals = (product?: string, environment?: string) =>
  useQuery({
    queryKey: keys.approvals({ product, environment }),
    queryFn: () => api<Approval[]>(`/api/v1/approvals${qs({ state: "pending", product, environment })}`),
    refetchInterval: 15_000,
  });

/** Fix records waiting for a person, for the rail badge and the Fix records tab. Cheap: once a minute. */
export const usePendingFixRecords = (product?: string, enabled = true) =>
  useQuery({
    queryKey: ["fix-records", "pending", product],
    queryFn: () => fetchFixRecords({ status: "pending", product, limit: 200 }),
    enabled,
    refetchInterval: 60_000,
  });

/** Oversight's counts and state, for the rail badge (serious reviews nobody has marked yet) and the Oversight page's strip. */
export const useOversightSummary = (product?: string, enabled = true) =>
  useQuery({
    queryKey: ["oversight", "summary", product],
    queryFn: () => fetchOversightSummary(product),
    enabled,
    refetchInterval: 60_000,
  });

export interface Review {
  id: string;
  verdict: string | null;
}
export const useReviews = () =>
  useQuery({ queryKey: keys.reviews, queryFn: () => api<Review[]>("/api/v1/detection/reviews"), refetchInterval: 60_000 });
