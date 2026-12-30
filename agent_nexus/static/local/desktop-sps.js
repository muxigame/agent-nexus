// The H.264 sequence header (SPS) says how many pictures a decoder may hold back to put them in order.
// Our hosts never send pictures out of order (max_b_frames = 0), but some encoders do not write that down:
// VideoToolbox's ordinary rate control, which a Mac host uses on a slow link, sends an SPS without VUI. A
// hardware decoder must then assume the worst and keeps several pictures, while noVNC reads the next update
// only after the current picture is drawn: both wait, and the picture stands still until a time-out moves it
// to software. withoutReordering() writes the missing statement (bitstream_restriction: 0 reordered pictures)
// into the SPS before the decoder sees it, whatever the host's encoder or release.

class Bits {
  constructor(bytes) { this.bytes = bytes; this.at = 0; }

  bit() {
    const byte = this.bytes[this.at >> 3];
    if (byte === undefined) throw new RangeError("SPS too short");
    return (byte >> (7 - (this.at++ & 7))) & 1;
  }

  skip(count) { for (let i = 0; i < count; i++) this.bit(); }

  number(count) { let value = 0; for (let i = 0; i < count; i++) value = value * 2 + this.bit(); return value; }

  /** ue(v); se(v) has the same length */
  golomb() {
    let zeros = 0;
    while (!this.bit()) if (++zeros > 32) throw new RangeError("bad SPS number");
    return 2 ** zeros - 1 + this.number(zeros);
  }
}

class Writer {
  constructor() { this.bits = []; }

  bit(value) { this.bits.push(value); }

  golomb(value) {
    const text = (value + 1).toString(2);
    for (let i = 1; i < text.length; i++) this.bit(0);
    for (const digit of text) this.bit(Number(digit));
  }

  /** the bytes, with the RBSP's closing 1 bit */
  finish() {
    this.bit(1);
    while (this.bits.length % 8) this.bit(0);
    const bytes = [];
    for (let i = 0; i < this.bits.length; i += 8) bytes.push(parseInt(this.bits.slice(i, i + 8).join(""), 2));
    return bytes;
  }
}

const HIGH_PROFILES = new Set([100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135]);

function skipScalingList(bits, size) {
  let last = 8;
  let next = 8;
  for (let i = 0; i < size; i++) {
    if (next !== 0) {
      const code = bits.golomb();
      const delta = code % 2 ? (code + 1) / 2 : -code / 2;
      next = (last + delta + 256) % 256;
    }
    last = next === 0 ? last : next;
  }
}

function skipHrd(bits) {
  const count = bits.golomb() + 1;
  if (count > 32) throw new RangeError("bad HRD");
  bits.skip(8);
  for (let i = 0; i < count; i++) { bits.golomb(); bits.golomb(); bits.skip(1); }
  bits.skip(20);
}

/** The SPS payload (after the NAL header, emulation prevention removed) with "no picture is reordered"
 *  written in; null when it says so already. Throws on one it cannot read. */
function rewrite(rbsp) {
  const bits = new Bits(rbsp);
  const profile = bits.number(8);
  bits.skip(16);
  bits.golomb();
  if (HIGH_PROFILES.has(profile)) {
    const chroma = bits.golomb();
    if (chroma === 3) bits.skip(1);
    bits.golomb();
    bits.golomb();
    bits.skip(1);
    if (bits.bit()) {
      for (let i = 0; i < (chroma === 3 ? 12 : 8); i++) if (bits.bit()) skipScalingList(bits, i < 6 ? 16 : 64);
    }
  }
  bits.golomb();
  const order = bits.golomb();
  if (order === 0) bits.golomb();
  else if (order === 1) {
    bits.skip(1);
    bits.golomb();
    bits.golomb();
    const cycle = bits.golomb();
    if (cycle > 255) throw new RangeError("bad SPS cycle");
    for (let i = 0; i < cycle; i++) bits.golomb();
  }
  const references = bits.golomb();
  bits.skip(1);
  bits.golomb();
  bits.golomb();
  if (!bits.bit()) bits.skip(1);
  bits.skip(1);
  if (bits.bit()) for (let i = 0; i < 4; i++) bits.golomb();

  const out = new Writer();
  const copy = (end) => { const from = new Bits(rbsp); while (from.at < end) out.bit(from.bit()); };
  const restriction = (buffering) => { out.golomb(0); out.golomb(Math.max(1, references, buffering)); };
  const fresh = () => {
    out.bit(1);  // bitstream_restriction_flag
    out.bit(1);  // motion vectors over picture boundaries, then the spec's own defaults
    out.golomb(2);
    out.golomb(1);
    out.golomb(16);
    out.golomb(16);
    restriction(0);
  };
  const vui = bits.at;
  if (!bits.bit()) {
    copy(vui);
    out.bit(1);
    for (let i = 0; i < 8; i++) out.bit(0);  // aspect, overscan, signal, chroma, timing, 2 x HRD, pic_struct
    fresh();
    return out.finish();
  }
  if (bits.bit() && bits.number(8) === 255) bits.skip(32);
  if (bits.bit()) bits.skip(1);
  if (bits.bit()) { bits.skip(4); if (bits.bit()) bits.skip(24); }
  if (bits.bit()) { bits.golomb(); bits.golomb(); }
  if (bits.bit()) bits.skip(65);
  const nal = bits.bit();
  if (nal) skipHrd(bits);
  const vcl = bits.bit();
  if (vcl) skipHrd(bits);
  if (nal || vcl) bits.skip(1);
  bits.skip(1);
  const flag = bits.at;
  if (!bits.bit()) {
    copy(flag);
    fresh();
    return out.finish();
  }
  bits.skip(1);
  for (let i = 0; i < 4; i++) bits.golomb();
  const reorder = bits.at;
  if (bits.golomb() === 0) return null;
  const buffering = bits.golomb();
  copy(reorder);
  restriction(buffering);
  return out.finish();
}

function unescape(bytes) {
  const out = [];
  let zeros = 0;
  for (const byte of bytes) {
    if (zeros >= 2 && byte === 3) { zeros = 0; continue; }
    out.push(byte);
    zeros = byte === 0 ? zeros + 1 : 0;
  }
  return out;
}

function escape(bytes) {
  const out = [];
  let zeros = 0;
  for (const byte of bytes) {
    if (zeros >= 2 && byte <= 3) { out.push(3); zeros = 0; }
    out.push(byte);
    zeros = byte === 0 ? zeros + 1 : 0;
  }
  return out;
}

/** The start of the next start code (its 00 00 01) from ``from`` on, or -1. */
function startCode(data, from) {
  for (let i = from; i + 3 < data.length; i++) if (data[i] === 0 && data[i + 1] === 0 && data[i + 2] === 1) return i;
  return -1;
}

/** One Annex B access unit whose SPS states that no picture is reordered. The same array when there is
 *  nothing to change (or an SPS that cannot be read: the decoder gets it as it came). Only the headers
 *  before the first slice are looked at. */
export function withoutReordering(data) {
  for (let at = startCode(data, 0); at >= 0; at = startCode(data, at + 3)) {
    const type = data[at + 3] & 31;
    if (type >= 1 && type <= 5) return data;
    if (type !== 7) continue;
    const next = startCode(data, at + 4);
    let end = next < 0 ? data.length : next;
    while (end > at + 4 && data[end - 1] === 0) end--;  // trailing zeros, and a four-byte start code's first
    let payload;
    try { payload = rewrite(unescape(data.subarray(at + 4, end))); } catch { return data; }
    if (!payload) return data;
    const sps = escape(payload);
    const out = new Uint8Array(at + 4 + sps.length + data.length - end);
    out.set(data.subarray(0, at + 4));
    out.set(sps, at + 4);
    out.set(data.subarray(end), at + 4 + sps.length);
    return out;
  }
  return data;
}
