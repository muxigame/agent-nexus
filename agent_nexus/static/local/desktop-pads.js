// This computer's game pads for the host of a remote desktop (agent_nexus/gamepad.py), which shows games an Xbox 360 pad
// for each. No DOM: node's tests load it as it is (tests/test_desktop_pads.cjs).

/** XInput's button bits in the order of the browser's standard pad; its 6 and 7 are the triggers */
const BITS = [0x1000, 0x2000, 0x4000, 0x8000, 0x100, 0x200, 0, 0, 0x20, 0x10, 0x40, 0x80, 1, 2, 4, 8, 0x400];
const RESTING = [0, 0, 0, 0, 0, 0, 0];

/** A pad as XInput has it: [buttons, left trigger, right trigger, left x, left y, right x, right y]; up is more there. */
export function padState({ buttons, axes }) {
  const pressed = BITS.reduce((all, bit, i) => (buttons[i]?.pressed ? all | bit : all), 0);
  const trigger = (i) => Math.round((buttons[i]?.value || 0) * 255);
  const stick = (i, sign) => Math.round(Math.max(-1, Math.min(1, axes[i] || 0)) * sign * 32767) || 0;
  return [pressed, trigger(6), trigger(7), stick(0, 1), stick(1, -1), stick(2, 1), stick(3, -1)];
}

/** "Xbox Wireless Controller" of what the browsers make of it */
export function padName(id) {
  return id.replace(/\s*\([^()]*(?:STANDARD GAMEPAD|Vendor:).*$/i, "").replace(/^[0-9a-f]{1,4}-[0-9a-f]{1,4}-/i, "").trim() || "手柄";
}

export class HostPads {
  /** ``send(message)``: to the host */
  constructor(send) {
    this.send = send;
    this.sent = new Map();  // pad -> its last state there, as text
  }

  /** The pads as they are now (navigator.getGamepads()); ``playing``: they are for this host, otherwise nothing is pressed there. */
  tell(pads, playing) {
    const here = new Map(pads.filter((pad) => pad?.connected).map((pad) => [pad.index, pad]));
    for (const [index, pad] of here) {
      if (!playing && !this.sent.has(index)) continue;
      const state = playing ? padState(pad) : RESTING, text = String(state);
      if (this.sent.get(index) === text) continue;
      this.sent.set(index, text);
      this.send({ t: "pad", i: index, s: state });
    }
    for (const index of this.sent.keys()) {
      if (here.has(index)) continue;
      this.sent.delete(index);
      this.send({ t: "pad", i: index, s: null });
    }
  }

  /** A new connection: the host knows of none. */
  connected() { this.sent.clear(); }
}

/** The motors of a pad as the host's game wants them, 0 to 255, until it says otherwise. */
export function rumble(pad, strong, weak) {
  const motors = pad?.vibrationActuator;
  if (!motors) return;
  const done = strong || weak ? motors.playEffect("dual-rumble", { duration: 5000, strongMagnitude: strong / 255, weakMagnitude: weak / 255 }) : motors.reset();
  done?.catch(() => {});
}
