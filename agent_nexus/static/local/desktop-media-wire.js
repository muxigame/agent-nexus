// Private opt-in trace. Anonymous byte ranges and local performance.now only.
// Never inspect pixels, encoded bytes or vendor payloads. A JS receive edge is
// WebSocket dispatch/queue admission, not NIC arrival.
export class ViewerMediaWireTrace {
  constructor(alreadyQueued = 0, now = () => performance.now(), maxRows = 2048, maxChunks = 4096) {
    this.now = now;
    this.tail = this.floor = alreadyQueued;
    this.chunks = new Array(maxChunks);
    this.chunkNext = this.chunkCount = 0;
    this.rows = new Array(maxRows);
    this.next = this.count = 0;
    this.lastCommit = null;
    this.inline = true;
  }

  receive(bytes) {
    if (!Number.isSafeInteger(bytes) || bytes <= 0) return;
    const next = this.chunkNext % this.chunks.length;
    if (this.chunkCount === this.chunks.length) this.floor = this.chunks[next].end;
    else this.chunkCount++;
    this.chunks[next] = { start: this.tail, end: this.tail + bytes, at: this.now() };
    this.chunkNext++;
    this.tail += bytes;
  }

  position(sock) { return this.tail - sock.rQlen(); }

  admit(start, end) {
    if (!this.inline || !Number.isSafeInteger(start) || !Number.isSafeInteger(end)
        || start < 0 || end <= start || end > this.tail) return null;
    let first = null, last = null, covered = end;
    for (let i = 1; i <= this.chunkCount; i++) {
      const r = this.chunks[(this.chunkNext - i) % this.chunks.length];
      if (r.start >= end) continue;
      if (r.end < covered) break; // missing interval
      if (r.end <= start) break;
      last ??= r.at;
      first = r.at;
      covered = r.start;
      if (covered <= start) break;
    }
    const row = { ordinal: ++this.count, ws_start:start, ws_end:end,
      mapping: covered <= start && start >= this.floor ? "exact" : "ambiguous",
      admit_ms:this.now(), status:"admitted" };
    if (row.mapping === "exact") {
      row.arrival_first_ms=first; row.arrival_last_ms=last;
    }
    this.rows[this.next++ % this.rows.length] = row;
    return row;
  }

  submit(row) { if(row){row.submit_ms=this.now();row.status="submitted";} }
  output(row,real) {
    if(row){row.output_ms=this.now();row.status=real?"decoded":"decoder_dropped";}
  }
  notSubmitted(row) { if(row){row.drop_ms=this.now();row.status="not_submitted";} }
  skip(row) { if(row){row.skip_ms=this.now();row.status="skipped";} }
  draw(row) { if(row){row.draw_ms=this.now();row.status="drawn";} }
  commit(row) {
    if(row && row.draw_ms !== undefined){
      row.commit_ms=this.now();row.status="committed";
      this.lastCommit=row;
    }
  }
  boundary() { this.inline=false;this.lastCommit=null; }
  latestCommit() {
    const r=this.lastCommit;
    if (!r || !this.inline) return null;
    return {ordinal:r.ordinal,ws_start:r.ws_start,ws_end:r.ws_end,commit_ms:r.commit_ms,mapping:r.mapping};
  }
  snapshot() {
    const count=Math.min(this.count,this.rows.length), rows=[];
    for(let i=count;i>0;i--)rows.push({...this.rows[(this.next-i)%this.rows.length]});
    return {version:1,unit:"ms",count:this.count,dropped:this.count-count,ws_bytes:this.tail,
      inline:this.inline,rows};
  }
}
