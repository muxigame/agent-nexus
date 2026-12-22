# Isolated Windows passive desktop candidate

Stock 0.8.61 is not certified passive. Turning the browser's clip preference
off does not stop host clipboard polling. A compatibility RFB client that
omits the extension still has legacy CutText, and stock DXGI can wake the
desktop via a zero-delta SendInput. The ordinary route and clipboard preference are unchanged.

This candidate requires the matching viewer Manager, gateway and Windows
host. The isolated viewer route is `#/desktop-passive/<device-id>` and its
HTTP/WebSocket endpoints live under `/desktop/passive/`; older viewer code
does not route that fragment and older Managers do not offer the endpoints.
The ready check uses a fresh authenticated exact-peer roster and revalidates
under the viewer's gateway generation. The gateway binds the separate
`desktop-passive` ticket to the exact live target peer and advertised version,
and repeats the identity check after the target reply. The roster's
`passive_generation` is ephemeral non-secret correlation metadata, not an
authorization token. Legacy gateways/hosts cannot enable the new service.
The ordinary desktop ticket or desktop READY cannot stand in for it.

The viewer checks the true boolean desktop READY on that very stream before
forwarding any RFB. The browser suppresses keyboard, pointer, standard
CutText and extension clipboard, while retaining inline RFB/H.264/JPEG and
media control. The host never initializes input or clipboard even if an
RFB client sends such messages, and uses DXGI wake=false. The initial path
can be direct or relayed; the session does not silently migrate, redial or
negotiate an independent video lane. A manual retry performs the same
preflight again, never the ordinary handshake. Passive is a distinct route
with a fresh page closure, not a toggle on an ordinary RFB instance. The
router executes the old page's leave handlers before mounting it, clearing
the deferred clipboard callback and paste timer; the passive page never
registers the clipboard focus or paste listeners. An observer may choose
to decode just a synthetic ROI, but the host still sends the usual entire
remote screen, not only that region. The existing route badge
is still device-aggregated, so use one viewer for interpreting it.

Run on an isolated checkout with project dependencies:

```text
python -B -m pytest -q -p no:cacheprovider tests/test_passive_desktop.py tests/test_desktop_video.py tests/test_desktop_dxgi.py tests/test_device_preview.py
node --test tests/test_desktop_viewer.cjs
```

No installed clients, real identities, physical screen, clipboard, external
network, release or deployed gateway was involved. This is a source
candidate for an isolated media diagnostic, not a stock 0.8.61 workaround or
an input-latency measurement.
