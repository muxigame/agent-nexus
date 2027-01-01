//! What a picture is in, told by its first bytes (agent_nexus/vnc_h264.py starts_key, desktop-codecs.js pictureKind).

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Codec { H264, Hevc, Av1 }

impl Codec {
    pub const ALL: [Codec; 3] = [Codec::H264, Codec::Hevc, Codec::Av1];
    pub fn name(self) -> &'static str { match self { Codec::H264 => "h264", Codec::Hevc => "hevc", Codec::Av1 => "av1" } }
}

/// The NAL units an HEVC picture of ours can begin with; the second header byte is then 1.
const HEVC_UNITS: [u8; 9] = [0, 1, 19, 20, 32, 33, 34, 35, 39];
const H264_SPS: u8 = 7;
/// H.264's profile with full colour (4:4:4), which no graphics card decodes.
const HIGH_444: u8 = 244;

/// A key picture's codec, and whether it is in full colour.
pub fn kind(data: &[u8]) -> (Codec, bool) {
    if data.starts_with(&[0x12, 0]) { return (Codec::Av1, false); }
    let Some(first) = units(data).next() else { return (Codec::H264, false) };
    if first.len() > 1 && first[0] & 1 == 0 && first[1] == 1 && HEVC_UNITS.contains(&(first[0] >> 1)) { return (Codec::Hevc, false); }
    let full = units(data).find(|unit| unit[0] & 31 == H264_SPS).is_some_and(|sps| sps.get(1) == Some(&HIGH_444));
    (Codec::H264, full)
}

/// The NAL units of an Annex B picture, without their start codes; none is empty.
pub fn units(data: &[u8]) -> impl Iterator<Item = &[u8]> {
    let mut at = start(data, 0).map(|(_, after)| after);
    std::iter::from_fn(move || loop {
        let from = at?;
        let next = start(data, from);
        at = next.map(|(_, after)| after);
        let unit = &data[from..next.map_or(data.len(), |(before, _)| before)];
        if !unit.is_empty() { return Some(unit); }
    })
}

/// The next start code: where it begins (with the zero of the long form) and where it ends.
fn start(data: &[u8], from: usize) -> Option<(usize, usize)> {
    let mut at = from;
    while at + 3 <= data.len() {
        // the third byte of a start code is 1: three bytes at a time through the picture
        match data[at + 2] {
            0 => at += 1,
            1 if data[at] == 0 && data[at + 1] == 0 => {
                let long = at > from && data[at - 1] == 0;
                return Some((at - usize::from(long), at + 3));
            }
            _ => at += 3,
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_picture_says_what_it_is_in() {
        assert_eq!(kind(b"\0\0\0\x01\x67\x64\0\x2a\0\0\0\x01\x68p\0\0\x01\x65i"), (Codec::H264, false));
        assert_eq!(kind(b"\0\0\0\x01\x09\x10\0\0\0\x01\x67\xf4\0\x2a\0\0\x01\x65i"), (Codec::H264, true));
        assert_eq!(kind(b"\0\0\0\x01\x40\x01v\0\0\0\x01\x42\x01s\0\0\0\x01\x26\x01i"), (Codec::Hevc, false));
        assert_eq!(kind(b"\x12\0\x0a\x01\0"), (Codec::Av1, false));
        assert_eq!(kind(b""), (Codec::H264, false));
    }

    #[test]
    fn the_units_of_a_picture_come_without_their_start_codes() {
        let all = |data: &'static [u8]| units(data).collect::<Vec<_>>();
        assert_eq!(all(b"\0\0\0\x01ab\0\0\x01c\0\0\0\x01\0\0\x01d\0\x02"), [&b"ab"[..], b"c", b"d\0\x02"]);
        assert!(all(b"ab").is_empty() && all(b"\0\0\x01").is_empty());
    }
}
