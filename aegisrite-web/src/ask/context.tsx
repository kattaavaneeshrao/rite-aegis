/* Whether Ask Aegis is open, and whether it helps set up a map: the map editor registers itself while an Admin
   edits, so the panel switches to map setup (story C-11) and reloads the draft after a proposal is applied. */

import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";

interface MapSetup {
  /** Reads the draft again, after Aegis changed it. */
  reload: () => Promise<void>;
}

interface Ask {
  open: boolean;
  setOpen: (open: boolean) => void;
  /** The panel's width in pixels, as the person dragged it; the page makes room for it. */
  width: number;
  setWidth: (width: number) => void;
  mapSetup: MapSetup | null;
  setMapSetup: (setup: MapSetup | null) => void;
}

const AskContext = createContext<Ask | null>(null);

// At most half the window (the user's call, 21 Oct), so the page always keeps the other half.
export const ASK_WIDTH = { min: 320, start: 420, share: 0.5 };
const WIDTH_KEY = "aegis.ask.width";

/** The widest it may be in this window: half of it. */
export function widest(windowWidth: number): number {
  return Math.max(ASK_WIDTH.min, Math.round(windowWidth * ASK_WIDTH.share));
}

/** Within the bounds: no narrower than ASK_WIDTH.min, no wider than half the window. */
export function clampWidth(width: number, windowWidth: number): number {
  const most = widest(windowWidth);
  return Math.round(Math.min(most, Math.max(ASK_WIDTH.min, width)));
}

function savedWidth(): number {
  try {
    const saved = Number(window.localStorage.getItem(WIDTH_KEY));
    return saved ? clampWidth(saved, window.innerWidth) : ASK_WIDTH.start;
  } catch {
    return ASK_WIDTH.start;
  }
}

export function AskProvider({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const [mapSetup, setMapSetup] = useState<MapSetup | null>(null);
  const [width, setWidthState] = useState(savedWidth);
  const setWidth = useCallback((next: number) => {
    const clamped = clampWidth(next, window.innerWidth);
    setWidthState(clamped);
    try {
      window.localStorage.setItem(WIDTH_KEY, String(clamped));
    } catch {
      // Not remembered in this browser; the panel still resizes.
    }
  }, []);
  // A window made smaller keeps the panel within half of it, so the page always has room.
  useEffect(() => {
    const refit = () => setWidthState((w) => clampWidth(w, window.innerWidth));
    window.addEventListener("resize", refit);
    return () => window.removeEventListener("resize", refit);
  }, []);
  return <AskContext.Provider value={{ open, setOpen, width, setWidth, mapSetup, setMapSetup }}>{children}</AskContext.Provider>;
}

export function useAsk(): Ask {
  const found = useContext(AskContext);
  if (!found) throw new Error("useAsk must be used inside AskProvider");
  return found;
}

/** Called by the map editor: while `editing`, Ask Aegis helps set up this map. */
export function useMapSetup(editing: boolean, reload: () => Promise<void>) {
  const { setMapSetup } = useAsk();
  const latest = useRef(reload);
  latest.current = reload;
  const stable = useCallback(() => latest.current(), []);
  useEffect(() => {
    if (!editing) return;
    setMapSetup({ reload: stable });
    return () => setMapSetup(null);
  }, [editing, setMapSetup, stable]);
}
