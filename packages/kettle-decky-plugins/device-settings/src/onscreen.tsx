// The Controllers tab: the on-screen pad (onscreen.py in the backend, onscreen-pad-ctl under it):
// on or off, and which way up. It is here because a phone with no controller attached has no other
// way to play a game, so it has to be reachable from Game Mode without leaving the game.
import { DropdownItem, PanelSection, PanelSectionRow, ToggleField } from "@decky/ui";
import { callable } from "@decky/api";
import { useEffect, useState } from "react";

type State = {
  available: boolean;
  enabled: boolean;
  rotation: string;
  running: boolean;
  session: string;
};

const get = callable<[], State>("onscreen_get");
const setEnabled = callable<[on: boolean], State>("onscreen_set_enabled");
const setRotation = callable<[rotation: string], State>("onscreen_set_rotation");

const ROTATIONS = [
  { data: "normal", label: "Normal — shoulders along the top edge" },
  { data: "flipped", label: "Flipped — shoulders along the bottom edge" },
];

export function OnscreenTab() {
  const [s, setS] = useState<State | null>(null);
  useEffect(() => {
    get().then(setS).catch(() => {});
  }, []);
  if (!s) return null;
  return (
    <PanelSection title="On-screen pad">
      <PanelSectionRow>
        <ToggleField
          label="On-screen pad"
          description="Touch controls over the game, for when no controller is connected. It hides itself while a physical one is."
          checked={s.enabled}
          onChange={(enabled) => {
            setS({ ...s, enabled });
            setEnabled(enabled).then(setS).catch(() => {});
          }}
        />
      </PanelSectionRow>
      <PanelSectionRow>
        <DropdownItem
          label="Which way up"
          description="Pick the way you hold the phone: the shoulders, sticks and buttons follow."
          rgOptions={ROTATIONS}
          selectedOption={s.rotation}
          disabled={!s.enabled}
          onChange={(o) => {
            const rotation = o.data as string;
            setS({ ...s, rotation });
            setRotation(rotation).then(setS).catch(() => {});
          }}
        />
      </PanelSectionRow>
      {s.enabled && !s.running && (
        <PanelSectionRow>
          <div style={{ fontSize: "11px", opacity: 0.7, padding: "0 8px" }}>
            {s.session === "none"
              ? "Waiting for a session: it appears when Game Mode or the desktop starts."
              : "Not running: it starts again with the session."}
          </div>
        </PanelSectionRow>
      )}
    </PanelSection>
  );
}
