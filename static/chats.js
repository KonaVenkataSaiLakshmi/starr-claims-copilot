"use strict";
// Old chats, listed like other chat apps do. The list lives in this browser only, because the site has no accounts: a list on the
// server could be read by anyone. The messages stay on the server, under an id that cannot be guessed, until they expire.
const Chats = (() => {
  const KEY = "starr_chats", MAX = 200;
  let days = 30;
  fetch("/health").then(r => r.json()).then(j => { if (j.chat_history_days != null) days = j.chat_history_days; }).catch(() => {});
  const read = () => { try { const l = JSON.parse(localStorage.getItem(KEY)); return Array.isArray(l) ? l : []; } catch (e) { return []; } };
  const save = l => { try { localStorage.setItem(KEY, JSON.stringify(l.slice(0, MAX))); } catch (e) { /* storage is off: the chat still works, without a list */ } };
  const list = kinds => { const now = Date.now(); return read().filter(c => kinds.includes(c.kind) && (!days || now - c.ts < days * 864e5)).sort((a, b) => b.ts - a.ts); };
  const get = (kind, id) => read().find(c => c.kind === kind && c.id === id);
  function touch(kind, id, title, ts) {                      // a chat keeps its first title unless a better one (its claim) is given
    const l = read(), old = l.find(c => c.kind === kind && c.id === id);
    save([{ kind, id, title: String(title || (old && old.title) || "Chat").replace(/\s+/g, " ").slice(0, 70), ts: ts || Date.now() }, ...l.filter(c => c !== old)]);
  }
  const drop = (kind, id) => save(read().filter(c => !(c.kind === kind && c.id === id)));
  function group(ts) {
    const day = d => new Date(d).setHours(0, 0, 0, 0), n = Math.round((day(Date.now()) - day(ts)) / 864e5);
    return n <= 0 ? "Today" : n === 1 ? "Yesterday" : n <= 7 ? "Previous 7 days" : n <= 30 ? "Previous 30 days" : new Date(ts).toLocaleDateString("en-IN", { month: "long", year: "numeric" });
  }
  const el = (tag, cls, text, on) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; if (on) e.onclick = on; return e; };
  // panel({kinds, isCurrent, onOpen, onNew, onDelete}) -> {el, refresh}
  function panel(o) {
    const root = el("div", "chats"), find = el("input", "chats-find"), box = el("div", "chats-list"), foot = el("p", "chats-note");
    find.type = "search"; find.placeholder = "Search chats"; find.setAttribute("aria-label", "Search chats"); find.oninput = refresh;
    const fresh = el("button", "chats-new", "+ New chat", o.onNew); fresh.type = "button";
    root.append(fresh, find, box, foot);
    function refresh() {
      const q = find.value.trim().toLowerCase(), rows = list(o.kinds).filter(c => c.title.toLowerCase().includes(q));
      let last = null; box.replaceChildren();
      for (const c of rows) {
        const g = group(c.ts); if (g !== last) box.append(el("div", "chats-group", last = g));
        const row = el("div", "chats-row" + (o.isCurrent(c) ? " on" : "")), open = el("button", "chats-open", c.title, () => o.onOpen(c)), del = el("button", "chats-del", "×", async () => {
          if (!confirm(`Delete the chat “${c.title}”?`)) return;
          try { await o.onDelete(c); drop(c.kind, c.id); refresh(); } catch (e) { alert(e.message || "Could not delete this chat."); }
        });
        open.type = del.type = "button"; open.title = new Date(c.ts).toLocaleString("en-IN"); del.setAttribute("aria-label", "Delete chat " + c.title); row.append(open, del); box.append(row);
      }
      if (!rows.length) box.append(el("p", "chats-note", q ? "No chat matches." : "No earlier chats yet."));
      foot.textContent = (days ? `Chats are kept for ${days} days after the last message. ` : "") + "The list is only in this browser.";
    }
    refresh();
    return { el: root, refresh };
  }
  return { list, get, touch, drop, panel };
})();
