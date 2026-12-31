/* Turning the kill switch on or off (the top bar's button and Governance's): a reason, and for releasing it an
   Admin with a recent sign-in. What the backend answers is what the console shows. */

import { useQueryClient } from "@tanstack/react-query";
import { post } from "../api/client";
import { keys, useKillswitch } from "../api/queries";
import type { Killswitch, KillswitchReleased } from "../api/types";
import { useSession } from "../session";
import { useOverlays } from "../ui/overlays";

export function useKill() {
  const kill = useKillswitch();
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const on = kill.data?.on ?? false;

  const toggle = async () => {
    try {
      if (!on) {
        const reason = await ask({
          title: "Activate the emergency kill switch?",
          body: "This freezes all automatic actions in every environment. The Detect agent keeps running and incidents queue up until an Admin releases it.",
          reason: "Reason",
          tone: "critical",
          ok: "Activate kill switch",
        });
        if (reason === null) return;
        await post<Killswitch>("/api/v1/killswitch:activate", { reason });
        toast("Kill switch on. All automatic actions are frozen.", "warn");
      } else {
        const reason = await ask({
          title: "Release the kill switch?",
          body: "Aegis starts running approved actions again. Anything held while it was on is re-evaluated.",
          reason: "Reason",
          reasonDefault: "Issue contained",
          ok: "Release kill switch",
        });
        if (reason === null) return;
        const released = await withFreshSignIn(() => post<KillswitchReleased>("/api/v1/killswitch:release", { reason }));
        const n = released.incidents_signalled;
        toast(`Kill switch released. ${n} held incident${n === 1 ? " was" : "s were"} signalled.`, "ok");
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: keys.killswitch });
    }
  };

  return { kill, on, toggle, allowed: on ? can.admin : can.stop };
}
