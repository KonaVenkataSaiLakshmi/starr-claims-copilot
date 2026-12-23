// Vercel refuses a request over 4.5 MB. When the files together are bigger, large ones go up first in pieces and the form carries only their ids.
const PIECE = 3.5 * 1024 * 1024;
async function attachFiles(fd, files, progress = () => {}) {
  let room = PIECE; const big = [];
  const cut = files.filter(f => { if (f.size <= room) { room -= f.size; fd.append("files", f); return false; } return true; });
  const total = cut.reduce((n, f) => n + f.size, 0); let sent = 0;
  for (const f of cut) {
    if (f.size > 25 * 1024 * 1024) throw new Error(`${f.name} is larger than 25 MB; please send a smaller scan.`);
    const id = [...crypto.getRandomValues(new Uint8Array(16))].map(b => b.toString(16).padStart(2, "0")).join(""), parts = Math.ceil(f.size / PIECE);
    for (let i = 0; i < parts; i++) {
      progress(Math.round(100 * sent / total));
      const piece = f.slice(i * PIECE, (i + 1) * PIECE), put = () => fetch(`/api/uploads/${id}/${i}`, { method: "PUT", headers: { "content-type": "application/octet-stream" }, body: piece });
      let r = await put().catch(() => null); if (!r || r.status >= 500) r = await put();   // one more try after a dropped connection
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || "The upload did not finish. Please try again.");
      sent += piece.size;
    }
    big.push({ id, parts, name: f.name });
  }
  if (big.length) fd.append("big", JSON.stringify(big));
}
