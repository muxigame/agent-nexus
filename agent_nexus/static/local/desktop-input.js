// What a remote desktop's host gets of this computer's keyboard and wheel (控制中心's 外设, desktop-controls.js). No DOM:
// node's tests load it as it is (tests/test_desktop_input.cjs).

const CTRL = [0xFFE3, 0xFFE4];
/** the Windows key, a Mac's ⌘ */
const SUPER = [0xFFEB, 0xFFEC];
const SIDES = ["Left", "Right"];
/** noVNC takes a Mac's ⌘ for Alt and its ⌥ for AltGr; our hosts have keys for both */
const MAC = { MetaLeft: SUPER[0], MetaRight: SUPER[1], AltLeft: 0xFFE9, AltRight: 0xFFEA };

/** The keys down at the host. ``mac``: this computer is one; ``swap``: its Ctrl and its ⌘ / Win change places. */
export class HostKeys {
  constructor(mac = false) {
    this.mac = mac;
    this.swap = false;
    /** the key here (its code) -> [keysym, code] over there, until it is let go: ``swap`` may change meanwhile */
    this.down = new Map();
  }

  /** A key pressed or let go here, as the host gets it: [keysym, code]. */
  press(keysym, code, down) {
    const sent = this.down.get(code) || this.#there(keysym, code);
    if (down) this.down.set(code, sent);
    else this.down.delete(code);
    return sent;
  }

  #there(keysym, code) {
    if (this.mac) {
      if (MAC[code]) keysym = MAC[code];
      // ⌥A is "å" here; with ⌥ down over there the host makes its own of the A
      else if (/^Key[A-Z]$/.test(code) && (this.down.has("AltLeft") || this.down.has("AltRight"))) keysym = code.charCodeAt(3) + 32;
    }
    if (this.swap) {
      for (const [from, to, name] of [[CTRL, SUPER, "Meta"], [SUPER, CTRL, "Control"]]) {
        const side = from.indexOf(keysym);
        if (side >= 0) return [to[side], name + SIDES[side]];
      }
    }
    return [keysym, code];
  }

  /** The paste shortcut ``[[modifier, code], [key, code]]`` through ``send(keysym, code, down)``, while the Ctrl or ⌘ of the
   *  one pressed here may still be down over there. */
  paste([modifier, key], send) {
    const held = [...this.down.values()].filter(([keysym]) => CTRL.includes(keysym) || SUPER.includes(keysym));
    const right = held.some(([keysym]) => (CTRL.includes(modifier[0]) ? CTRL : SUPER).includes(keysym));
    const wrong = right ? held.filter(([keysym]) => CTRL.includes(modifier[0]) !== CTRL.includes(keysym)) : held;
    if (!right) send(...modifier, true);  // first: a Win key let go with nothing pressed meanwhile opens the Start menu
    for (const one of wrong) send(...one, false);
    send(...key, true);
    send(...key, false);
    if (!right) send(...modifier, false);
    for (const one of wrong) if (CTRL.includes(one[0])) send(...one, true);  // still held here
  }
}

/** A turn of the wheel here as the events noVNC is to take for it: it sends the host at most one step for each. */
export function wheelTurns(event, { speed = 1, reversed = false } = {}) {
  const times = Math.max(1, Math.floor(speed));
  const by = (speed < 1 ? speed : 1) * (reversed ? -1 : 1);
  const turn = { clientX: event.clientX, clientY: event.clientY, buttons: event.buttons, deltaMode: event.deltaMode,
    deltaX: event.deltaX * by, deltaY: event.deltaY * by, stopPropagation: () => event.stopPropagation(), preventDefault: () => event.preventDefault() };
  return Array.from({ length: times }, () => turn);
}
