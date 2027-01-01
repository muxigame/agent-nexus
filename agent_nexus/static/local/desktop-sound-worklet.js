// The sound of a remote desktop on the browser's audio thread (desktop-sound.js loads it there). SoundQueue alone is plain
// JavaScript: node's tests load it as it is (tests/test_desktop_sound.cjs).

/** samples in one of the host's packets: 20 ms at 48 kHz */
export const PACKET = 960;
/** how much waits here before it plays: as little as the link's jitter lets it, in samples */
const LEAST = 2 * PACKET, MOST = 12 * PACKET;
/** more than that by this much: played faster by FASTER, which nobody hears; by this much: the rest is left out */
const SLACK = PACKET, FASTER = 0.005, TOO_MUCH = 10 * PACKET;
/** lost packets in a row that are filled with silence; more than these were a pause */
const LOST = 5;
/** a packet that comes within this after the queue ran dry came late; after longer, nothing had been playing */
const LATE = 15 * PACKET;
/** without running dry for this long: a little less waits */
const CALM = 30 * 48000;

export class SoundQueue {
  constructor() {
    /** [left, right] of a packet, null for a lost one */
    this.packets = [];
    this.at = 0;  // where in the first of them
    this.last = null;  // the last packet's number
    this.delay = LEAST;
    this.filling = true;
    this.since = LATE;  // samples since it ran dry, or since ``delay`` changed
  }

  get length() { return this.packets.length * PACKET - this.at; }

  push(number, left, right) {
    const lost = this.last === null ? 0 : number - this.last - 1;
    if (lost < 0) return;
    this.last = number;
    if (this.filling && !this.packets.length && this.since < LATE) this.delay = Math.min(MOST, this.delay + PACKET);
    if (this.packets.length && lost <= LOST) for (let i = 0; i < lost; i++) this.packets.push(null);
    this.packets.push([left, right]);
    if (this.length > this.delay + TOO_MUCH) {
      this.packets.splice(0, Math.floor((this.length - this.delay) / PACKET));
      this.at = 0;
    }
  }

  /** The next samples into ``left`` and ``right`` (which are all 0). */
  pull(left, right) {
    this.since += left.length;
    if (this.filling) {
      if (this.length < this.delay) return;
      this.filling = false;
      this.since = 0;
    } else if (this.since > CALM) {
      this.delay = Math.max(LEAST, this.delay - PACKET / 2);
      this.since = 0;
    }
    const step = this.length > this.delay + SLACK ? 1 + FASTER : 1;
    for (let i = 0; i < left.length; i++) {
      const packet = this.packets[0];
      if (packet === undefined) {
        this.filling = true;
        this.since = 0;
        return;
      }
      if (packet) {
        const index = Math.floor(this.at), part = this.at - index;
        const next = index + 1 < PACKET ? packet : this.packets[1] || packet, after = index + 1 < PACKET ? index + 1 : next === packet ? index : 0;
        left[i] = packet[0][index] * (1 - part) + next[0][after] * part;
        right[i] = packet[1][index] * (1 - part) + next[1][after] * part;
      }
      this.at += step;
      if (this.at >= PACKET) {
        this.at -= PACKET;
        this.packets.shift();
      }
    }
  }
}

if (typeof registerProcessor === "function") {
  registerProcessor("desktop-sound", class extends AudioWorkletProcessor {
    constructor() {
      super();
      this.queue = new SoundQueue();
      this.port.onmessage = ({ data }) => { if (data) this.queue.push(...data); else this.queue = new SoundQueue(); };
    }

    process(_inputs, [[left, right]]) {
      this.queue.pull(left, right);
      return true;
    }
  });
}
