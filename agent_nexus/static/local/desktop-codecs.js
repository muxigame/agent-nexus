// Which codec the 远程桌面 viewer's video is in. The viewer sends the ones it wants, best first, with its first
// message (ANX_CODECS, agent_nexus/vnc.py); the host takes the first that its graphics card encodes, and says what
// there is to choose from ({"t":"codecs"}). Each picture shows what it is in.
// No DOM and no /ui/ imports: node's tests load it (tests/test_desktop_viewer.cjs).

/** The codecs better than H.264, best first, and what the viewer calls each. */
export const BETTER = ["av1", "hevc"];
export const CODEC_NAMES = { av1: "AV1", hevc: "HEVC", h264: "H.264" };

/** The WebCodecs name of a better codec for a picture of this size (level 5.1 up to 4096x2304; H.264's comes from the
 *  stream itself). The hosts write HEVC's parameter sets into the stream ("hev1") and 8-bit 4:2:0 pictures. */
export function codecString(codec, width, height) {
  const large = width * height > 4096 * 2304;
  return codec === "av1" ? `av01.0.${large ? 16 : 13}M.08` : `hev1.1.6.L${large ? 183 : 153}.B0`;
}

/** NAL units an HEVC picture of ours can begin with: slices (0, 1), key pictures (19, 20), VPS, SPS, PPS, AUD, SEI.
 *  The second header byte is 1; H.264 has none of these first bytes followed by a 1. */
const HEVC_UNITS = new Set([0, 1, 19, 20, 32, 33, 34, 35, 39]);

/** { codec, key } of one picture as the host sends it, from its first bytes: AV1 begins with a temporal delimiter,
 *  then a sequence header when a decoder can start there; HEVC starts with a VPS there. H.264's ``key`` is left to
 *  its parser. */
export function pictureKind(data) {
  if (data[0] === 0x12 && data[1] === 0) return { codec: "av1", key: (data[2] >> 3 & 15) === 1 };
  const at = data[2] === 1 ? 3 : 4;
  const unit = data[at] >> 1;
  if (!(data[at] & 1) && data[at + 1] === 1 && HEVC_UNITS.has(unit)) return { codec: "hevc", key: unit === 32 };
  return { codec: "h264" };
}

/** How this browser decodes a better codec at 1080p60: "hardware", "software" or "" (not at all). ``scope``: window. */
export async function decoding(codec, scope = window, wait = (ms) => new Promise((done) => setTimeout(done, ms))) {
  if (!scope.VideoDecoder) return "";
  const width = 1920, height = 1080, name = codecString(codec, width, height);
  const ask = async (hardwareAcceleration) => {
    try {
      return (await scope.VideoDecoder.isConfigSupported({ codec: name, codedWidth: width, codedHeight: height,
        optimizeForLatency: true, hardwareAcceleration })).supported === true;
    } catch { return false; }
  };
  const chromium = "userAgentData" in scope.navigator;
  // The Mac app's web view: says no to everything but H.264 in its page's first moments, and yes to
  // "prefer-hardware" whatever it uses; mediaCapabilities knows better on both.
  let media = null;
  if (!chromium) {
    try {
      media = await scope.navigator.mediaCapabilities.decodingInfo({ type: "media-source",
        video: { contentType: `video/mp4; codecs="${name}"`, width, height, bitrate: 15e6, framerate: 60 } });
    } catch { /* WebCodecs alone */ }
  }
  for (let i = 0; i < 20; i++) {
    if (await ask("prefer-hardware")) return media?.powerEfficient === false ? "software" : "hardware";
    if (await ask("no-preference")) return "software";
    if (!media?.supported) return "";
    await wait(50);
  }
  return "";
}

/** The codecs both computers have: ``encodes`` the host's list, ``decodes`` { codec: decoding() }, ``unfit`` a Set
 *  of those whose pictures did not decode here after all. */
export const commonCodecs = ({ encodes, decodes, unfit }) =>
  BETTER.filter((codec) => encodes.includes(codec) && decodes[codec] && !unfit.has(codec));

/** The codecs to ask for, best first. ``want``: the 编码 setting, "" automatic -- those decoded in hardware here
 *  (software takes about 10 ms a picture and three times H.264's processor time). One chosen by hand may be decoded
 *  in software; when the host does not have it, the others follow. None: H.264. */
export function wantedCodecs({ want, decodes, unfit }) {
  if (want === "h264") return [];
  const rank = (codec) => (codec === want ? 0 : 1);
  return BETTER.filter((codec) => !unfit.has(codec) && (decodes[codec] === "hardware" || (codec === want && decodes[codec])))
    .sort((a, b) => rank(a) - rank(b));
}
