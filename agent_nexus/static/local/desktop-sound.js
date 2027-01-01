// The sound of the computer on the other end of a remote desktop (agent_nexus/sound.py), played here: Opus packets of
// 20 ms through the browser's decoder to desktop-sound-worklet.js.
import { base64ToBytes } from "/local/desktop-ext.js";

const RATE = 48000, PACKET_US = 20000;

export const soundPlays = () => typeof AudioDecoder === "function" && typeof AudioWorkletNode === "function" && Boolean(navigator.locks);

export class DesktopSound {
  /** ``ask(on)``: tells the host. Of several views of one computer (its other screens) only one plays: the one with the lock. */
  constructor(name, ask) {
    this.name = `desktop-sound:${name}`;
    this.ask = ask;
    this.level = 1;
    this.asked = false;  // on this connection
    this.turn = null;  // an AbortController while this view waits for the lock or has it
    this.mine = false;
    this.context = this.gain = this.node = this.decoder = null;
    this.wake = () => this.context?.resume();
  }

  /** ``level``: 0 to 1. */
  setLevel(level) {
    this.level = level;
    if (this.gain) this.gain.gain.value = level;
  }

  /** A new connection: nothing is asked for on it yet, and the host may count its packets anew. */
  connected() {
    this.asked = false;
    this.node?.port.postMessage(null);
  }

  /** Whether this view is to play. */
  want(on) {
    if (!on) {
      this.#tell(false);
      this.turn?.abort();
      this.turn = null;
      this.#close();
    } else if (this.mine) this.#tell(true);
    else if (!this.turn) {
      const { signal } = this.turn = new AbortController();
      navigator.locks.request(this.name, { signal }, () => {
        if (signal.aborted) return null;
        this.mine = true;
        this.#tell(true);
        return new Promise((done) => signal.addEventListener("abort", () => { this.mine = false; done(); }));
      }).catch(() => {});  // given up while waiting
    }
  }

  #tell(on) {
    if (on === this.asked) return;
    this.asked = on;
    this.ask(on);
  }

  play(number, data) {
    if (!this.mine) return;
    if (!this.context) this.#open();
    if (!this.node || this.context.state !== "running") return;  // browsers want a click or a key first
    if (this.decoder?.state !== "configured") {
      this.decoder = new AudioDecoder({ output: (sound) => this.#decoded(sound), error: () => {} });  // the next packet gets a new one
      this.decoder.configure({ codec: "opus", sampleRate: RATE, numberOfChannels: 2 });
    }
    this.decoder.decode(new EncodedAudioChunk({ type: "key", timestamp: number * PACKET_US, data: base64ToBytes(data) }));
  }

  #decoded(sound) {
    const samples = [0, 1].map((planeIndex) => {
      const plane = new Float32Array(sound.numberOfFrames);
      sound.copyTo(plane, { planeIndex, format: "f32-planar" });
      return plane;
    });
    this.node?.port.postMessage([Math.round(sound.timestamp / PACKET_US), ...samples], samples.map((plane) => plane.buffer));
    sound.close();
  }

  async #open() {
    const context = this.context = new AudioContext({ sampleRate: RATE, latencyHint: "interactive" });
    for (const event of ["pointerdown", "keydown"]) document.addEventListener(event, this.wake, true);
    await context.audioWorklet.addModule("/local/desktop-sound-worklet.js");
    if (this.context !== context) return;
    this.gain = new GainNode(context, { gain: this.level });
    this.node = new AudioWorkletNode(context, "desktop-sound", { numberOfInputs: 0, outputChannelCount: [2] });
    this.node.connect(this.gain).connect(context.destination);
  }

  #close() {
    for (const event of ["pointerdown", "keydown"]) document.removeEventListener(event, this.wake, true);
    if (this.decoder?.state === "configured") this.decoder.close();
    this.context?.close();
    this.context = this.gain = this.node = this.decoder = null;
  }
}
