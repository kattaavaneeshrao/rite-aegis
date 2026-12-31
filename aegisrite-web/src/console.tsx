/* Which application and environment the console shows: every page follows the choice (the prototype's switcher).
   The choice is remembered in this browser; an application or environment that no longer exists falls back to the
   first one the backend lists. */

import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { useProducts } from "./api/queries";
import type { Environment, Product } from "./api/types";

const KEY = "aegis.scope";

interface Scope {
  products: Product[];
  product: Product | null;
  env: Environment | null;
  setProduct: (key: string) => void;
  setEnv: (key: string) => void;
  /** Both at once, as when a page opens one environment's map. */
  goTo: (product: string, env: string) => void;
  loading: boolean;
  error: unknown;
}

const ConsoleContext = createContext<Scope | null>(null);

function remembered(): { product?: string; env?: string } {
  try {
    return JSON.parse(window.localStorage.getItem(KEY) ?? "{}") as { product?: string; env?: string };
  } catch {
    return {};
  }
}

export function ConsoleProvider({ children }: { children: ReactNode }) {
  const { data, isLoading, error } = useProducts();
  const [choice, setChoice] = useState(remembered);

  const products = useMemo(() => data ?? [], [data]);
  // With no remembered choice, open the first application that has an environment: one without any shows nothing.
  const product =
    products.find((p) => p.key === choice.product) ?? products.find((p) => p.environments.length > 0) ?? products[0] ?? null;
  const env = product?.environments.find((e) => e.key === choice.env) ?? product?.environments[0] ?? null;

  useEffect(() => {
    try {
      window.localStorage.setItem(KEY, JSON.stringify({ product: product?.key, env: env?.key }));
    } catch {
      // only for this page's life
    }
  }, [product?.key, env?.key]);

  const setProduct = useCallback(
    (key: string) => setChoice({ product: key, env: products.find((p) => p.key === key)?.environments[0]?.key }),
    [products],
  );
  const setEnv = useCallback((key: string) => setChoice((c) => ({ ...c, env: key })), []);
  const goTo = useCallback((p: string, e: string) => setChoice({ product: p, env: e }), []);

  return (
    <ConsoleContext.Provider value={{ products, product, env, setProduct, setEnv, goTo, loading: isLoading, error }}>
      {children}
    </ConsoleContext.Provider>
  );
}

export function useScope(): Scope {
  const found = useContext(ConsoleContext);
  if (!found) throw new Error("useScope must be used inside ConsoleProvider");
  return found;
}

/** The selected application and environment, once the backend has listed them. */
export function useHere(): { product: Product; env: Environment } {
  const { product, env } = useScope();
  if (!product || !env) throw new Error("No application or environment yet");
  return { product, env };
}

export const tileOf = (p: { name: string }) => (p.name.match(/[A-Z]/g) ?? [p.name[0] ?? "?"]).slice(0, 2).join("").toUpperCase();
