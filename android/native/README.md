
# Android audio preview QA (opt-in)

The APK worker is off in ordinary builds. It wraps Android's own media codecs; the application does not ship another FFmpeg build. A candidate built with
ANX_ANDROID_AUDIO_PREVIEW_EXPERIMENTAL=1 stages libanxaudio.so under the same
extracted native-library directory as the existing Python launcher. The
wrapper's caller must use the existing authorized file handle before decoding.
Do not expose this experiment as a supported format before device testing.

On an isolated Linux x86_64 CI worker with an already usable /dev/kvm, set
ANDROID_HOME and optionally ANDROID_NDK_HOME. The script uses the existing
Android NDK (r27c by default), command-line tools, emulator, platform-tools,
system-images;android-35;google_apis;x86_64, and host FFmpeg with the MP3,
AAC, Vorbis and Opus encoders. Provision these in the disposable QA runner as
usual; the script does not install packages, use devices, or change permissions.

Run: bash scripts/android_audio_smoke.sh

The script creates private AVD/ADB homes and a distinct loopback server,
runs a no-window emulator with an isolated data directory and no guest
network, and starts only the generated worker against four synthesized
tones. It checks actual PCM, seek and EOF, and rejects a truncated input,
mismatched container, out-of-bounds seek and oversized input. Both process
groups and the entire fixture directory are cleaned up on exit. Existing
AVDs and the default ADB server are outside its scope. This is not wired
into release or CI gates.

An x86_64 pass proves the system codec path on that emulator only. The
production APK ships arm64 and still needs an isolated arm64 API 29 and a
current arm64 runtime check before turning the experiment on by default.

