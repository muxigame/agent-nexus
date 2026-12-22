// Clipboard file work belongs to one ordinary RFB connection, never a page's next route.
export function desktopTransfers(isLive) {
  let current = null;
  const active = (session) => Boolean(current && current.session === session &&
    !current.controller.signal.aborted && isLive(session));
  function reset() {
    const old = current;
    current = null;
    if (!old) return;
    old.controller.abort();
    for (const timer of old.timers) clearTimeout(timer);
    old.timers.clear();
  }
  return {
    active, reset,
    begin(session) {
      reset();
      current = { session, controller: new AbortController(), timers: new Set() };
    },
    async upload(session, files, send) {
      const owner = current;
      const paths = [];
      for (const file of files) {
        if (current !== owner || !active(session)) throw new DOMException("Desktop connection ended", "AbortError");
        paths.push(await send(file, owner.controller.signal));
      }
      if (current !== owner || !active(session)) throw new DOMException("Desktop connection ended", "AbortError");
      return paths;
    },
    download(session, files, send) {
      if (!active(session)) return;
      const owner = current;
      files.forEach((file, index) => {
        const timer = setTimeout(() => {
          owner.timers.delete(timer);
          if (current === owner && active(session)) send(file);
        }, index * 400);
        owner.timers.add(timer);
      });
    },
  };
}
