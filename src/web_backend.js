// Browser backend for the G Hub Macro Editor web app.
// Implements the same /api/* calls the Python server answers, but reads and writes
// settings.db directly in the browser with sql.js (SQLite compiled to WebAssembly).
// Nothing is uploaded anywhere: the file never leaves this computer.
"use strict";
const WEBAPI = (() => {
  let SQL = null;
  // src.kind: "dir"  = LGHUB folder handle (best: can check G HUB is closed, backups go next to it)
  //           "file" = settings.db file handle (can save in place, can't check for G HUB)
  //           "copy" = file read with <input type=file> (any browser; saving downloads a new file)
  let src = null;

  const hasFS = typeof window.showDirectoryPicker === "function";
  const hasFilePicker = typeof window.showOpenFilePicker === "function";

  async function sql() {
    if (!SQL) SQL = await initSqlJs({ locateFile: f => "vendor/" + f });
    return SQL;
  }

  // --------------------------------------------------------------- reading
  async function dbHandle() {
    if (src.kind === "dir") return src.dir.getFileHandle("settings.db");
    if (src.kind === "file") return src.file;
    return null;
  }
  async function readBytes() {
    if (src.kind === "copy") return new Uint8Array(src.bytes);
    const f = await (await dbHandle()).getFile();
    return new Uint8Array(await f.arrayBuffer());
  }
  // Size of settings.db-wal: > 0 means G HUB is running (or didn't shut down cleanly),
  // and anything written to settings.db now would be overwritten by it.
  async function walSize() {
    if (src.kind !== "dir") return null;
    try { return (await (await src.dir.getFileHandle("settings.db-wal")).getFile()).size; }
    catch (e) { return 0; }
  }
  function openDb(bytes) {
    const b = new Uint8Array(bytes);
    if (b.length < 100 || new TextDecoder().decode(b.slice(0, 15)) !== "SQLite format 3") {
      throw new Error("That file isn't a SQLite database. Pick settings.db from the LGHUB folder.");
    }
    // settings.db is in WAL mode (header bytes 18/19 = 2). sql.js has no shared memory for WAL,
    // so open it as a rollback-journal database and switch the flag back when writing.
    const wal = b[18] === 2 && b[19] === 2;
    if (wal) { b[18] = 1; b[19] = 1; }
    const db = new SQL.Database(b);
    let res;
    try { res = db.exec("SELECT _id, file FROM data ORDER BY _id DESC LIMIT 1"); }
    catch (e) { db.close(); throw new Error("This doesn't look like G HUB's settings.db (" + e.message + ")."); }
    if (!res.length || !res[0].values.length) { db.close(); throw new Error("settings.db has no data row."); }
    const [id, file] = res[0].values[0];
    const raw = typeof file === "string" ? file : new TextDecoder().decode(file);
    return { db, id, raw, d: JSON.parse(raw), wal };
  }

  // --------------------------------------------------------------- helpers (ports of the Python server)
  const isUserMacro = c => c && typeof c === "object" && c.attribute === "MACRO_PLAYBACK" && !c.readOnly &&
    c.macro && typeof c.macro === "object" && "sequence" in c.macro;
  function canon(o) {
    if (Array.isArray(o)) return "[" + o.map(canon).join(",") + "]";
    if (o && typeof o === "object") return "{" + Object.keys(o).sort().map(k => JSON.stringify(k) + ":" + canon(o[k])).join(",") + "}";
    return JSON.stringify(o);
  }
  function pretty(n) {
    if (typeof n !== "string") return String(n);
    for (const p of ["APPLICATION_NAME_", "PROFILE_NAME_"])
      if (n.startsWith(p)) return n.slice(p.length).replace(/_/g, " ").toLowerCase().replace(/\b\w/g, c => c.toUpperCase());
    return n;
  }
  function displayName() {
    if (src.kind === "dir") return src.dir.name + "\\settings.db  ·  web app (folder access)";
    if (src.kind === "file") return src.file.name + "  ·  web app (file access)";
    return src.name + "  ·  web app (copy: saving downloads a new file)";
  }
  function buildState(d) {
    const cards = (d.cards && d.cards.cards) || [];
    const macros = cards.filter(isUserMacro);
    const apps = {};
    for (const a of (d.applications && d.applications.applications) || []) apps[a.applicationId] = pretty(a.name);
    const profiles = [], assignments = {};
    for (const p of (d.profiles && d.profiles.profiles) || []) {
      const pname = pretty(p.name), aname = apps[p.applicationId] || "?";
      profiles.push({ id: p.id, name: pname, applicationId: p.applicationId, appName: aname });
      for (const a of p.assignments || []) if (a.cardId)
        (assignments[a.cardId] = assignments[a.cardId] || []).push({ profile: aname + " / " + pname, slot: a.slotId });
    }
    const appList = [], seen = new Set();
    for (const p of profiles) if (!seen.has(p.applicationId)) { seen.add(p.applicationId); appList.push({ id: p.applicationId, name: p.appName }); }
    const hashes = {}; for (const c of macros) hashes[c.id] = canon(c);
    return { macros, hashes, apps: appList, profiles, assignments, ghubVersion: d.last_run_version, db: displayName() };
  }
  function validateCard(c) {
    if (!c || typeof c !== "object") throw new Error("macro is not an object");
    if (typeof c.id !== "string" || c.id.length < 8) throw new Error("macro has no id");
    if (typeof c.name !== "string" || !c.name.trim()) throw new Error(`macro ${c.id} has no name`);
    if (c.attribute !== "MACRO_PLAYBACK" || c.readOnly) throw new Error(`'${c.name}' is not an editable macro`);
    const m = c.macro;
    if (!m || m.type !== "SEQUENCE" || typeof m.sequence !== "object") throw new Error(`'${c.name}' is not a sequence macro`);
    for (const [k, seq] of Object.entries(m.sequence)) {
      if (!k.endsWith("Sequence") || !seq || typeof seq !== "object" || seq.components === undefined) continue;
      if (!Array.isArray(seq.components)) throw new Error(`'${c.name}': ${k}.components must be a list`);
      seq.components.forEach((comp, i) => {
        if (!comp || typeof comp !== "object") throw new Error(`'${c.name}' step ${i + 1} is invalid`);
        if (comp.delay) { const v = comp.delay.durationMs; if (!Number.isInteger(v) || v < 0 || v > 3600000) throw new Error(`'${c.name}' step ${i + 1}: bad delay ${v}`); }
        if (comp.keyboard && !/^\d+$/.test(String(comp.keyboard.hidUsage))) throw new Error(`'${c.name}' step ${i + 1}: bad key code`);
      });
    }
  }
  const stamp = () => { const t = new Date(), p = n => String(n).padStart(2, "0");
    return `${t.getFullYear()}-${p(t.getMonth() + 1)}-${p(t.getDate())}_${p(t.getHours())}-${p(t.getMinutes())}-${p(t.getSeconds())}`; };
  function download(name, bytes) {
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([bytes], { type: "application/octet-stream" }));
    a.download = name; document.body.appendChild(a); a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 2000);
  }
  async function ensureWrite(h) {
    const opts = { mode: "readwrite" };
    if ((await h.queryPermission(opts)) === "granted") return true;
    return (await h.requestPermission(opts)) === "granted";
  }
  async function writeFile(fileHandle, bytes) {
    const w = await fileHandle.createWritable();
    try { await w.write(bytes); await w.close(); }
    catch (e) { try { await w.abort(); } catch (_) {} throw e; }
  }
  const err = (status, data) => ({ ok: false, status, data });

  // --------------------------------------------------------------- API
  async function state() {
    if (!src) return err(400, { message: "No settings.db is open." });
    await sql();
    const p = openDb(await readBytes());
    p.db.close();
    const s = buildState(p.d);
    s.walBytes = await walSize();
    return { ok: true, status: 200, data: s };
  }

  async function save(body) {
    if (!src) return err(400, { message: "No settings.db is open." });
    const incoming = body.macros || [], deleted = new Set(body.deleted || []), base = body.baseHashes || {}, force = !!body.force;
    try { incoming.forEach(validateCard); } catch (e) { return err(400, { message: e.message }); }

    const wal = await walSize();
    if (wal > 0) return err(409, { error: "ghub_running", web: true, procs: ["settings.db-wal is in use"],
      message: "G HUB still seems to be running." });

    let handle = null;
    if (src.kind === "dir") {
      if (!(await ensureWrite(src.dir))) return err(403, { message: "Write permission for the LGHUB folder was not granted." });
      handle = await src.dir.getFileHandle("settings.db");
    } else if (src.kind === "file") {
      if (!(await ensureWrite(src.file))) return err(403, { message: "Write permission for settings.db was not granted." });
      handle = src.file;
    }

    await sql();
    const before = await readBytes();
    const p = openDb(before);
    try {
      if (JSON.stringify(JSON.parse(p.raw), null, 2) !== p.raw)
        return err(500, { message: "settings.db uses JSON formatting this web app can't reproduce exactly, so it won't write to it. Use the Python version (gh_macro_editor.py) instead." });

      const cards = p.d.cards.cards;
      const index = new Map(); cards.forEach((c, i) => { if (c && typeof c === "object") index.set(c.id, i); });
      const conflicts = [];
      for (const id of incoming.map(c => c.id).concat([...deleted])) {
        if (!index.has(id)) continue;
        const cur = cards[index.get(id)];
        if (!isUserMacro(cur)) return err(400, { error: "readonly", message: `Card ${id} is not a user macro; refusing to change it.` });
        if (id in base && canon(cur) !== base[id] && !force) conflicts.push(cur.name || id);
      }
      if (conflicts.length) return err(409, { error: "conflict", names: conflicts, message: "These macros were changed in G HUB after you loaded them." });

      // backup of the file exactly as it is on disk now
      let backup;
      const st = stamp(), bname = `settings_${st}.db`;
      if (src.kind === "copy") {
        backup = `LGHUB\\gh_macro_backups\\${bname} (made by the copy command)`;
      } else if (src.kind === "dir") {
        const bdir = await src.dir.getDirectoryHandle("gh_macro_backups", { create: true });
        await writeFile(await bdir.getFileHandle(bname, { create: true }), before);
        backup = `${src.dir.name}\\gh_macro_backups\\${bname}`;
      } else {
        download(bname, before);
        backup = `${bname} (in your Downloads folder)`;
      }

      for (const c of incoming) { if (index.has(c.id)) cards[index.get(c.id)] = c; else cards.push(c); }
      if (deleted.size) {
        p.d.cards.cards = cards.filter(c => !(c && typeof c === "object" && deleted.has(c.id)));
        for (const pr of (p.d.profiles && p.d.profiles.profiles) || [])
          if (Array.isArray(pr.assignments)) pr.assignments = pr.assignments.filter(a => !deleted.has(a.cardId));
      }
      const newRaw = new TextEncoder().encode(JSON.stringify(p.d, null, 2));
      p.db.run("UPDATE data SET file=? WHERE _id=?", [newRaw, p.id]);
      const out = p.db.export();
      if (p.wal) { out[18] = 2; out[19] = 2; }

      // verify the new file before it goes anywhere
      const v = openDb(out); v.db.close();
      const byId = new Map(v.d.cards.cards.filter(c => c && typeof c === "object").map(c => [c.id, c]));
      for (const c of incoming) if (canon(byId.get(c.id)) !== canon(c)) return err(500, { message: `Verification failed for '${c.name}'. Nothing was written.` });
      for (const id of deleted) if (byId.has(id)) return err(500, { message: "Verification failed (deleted macro still present). Nothing was written." });

      let where;
      if (handle) {
        if ((await walSize()) > 0) return err(409, { error: "ghub_running", web: true, procs: ["settings.db-wal is in use"], message: "G HUB started while saving." });
        try { await writeFile(handle, out); }
        catch (e) { return err(500, { message: "Couldn't write settings.db (" + e.message + "). Make sure G HUB is fully closed. Backup: " + backup }); }
        where = "settings.db";
      } else {
        where = `settings.new_${st}.db`;
        download(where, out);
        src.bytes = out;
      }
      const s = buildState(v.d); s.walBytes = await walSize();
      return { ok: true, status: 200, data: { ok: true, backup, where, stamp: st, download: src.kind === "copy", state: s } };
    } finally { p.db.close(); }
  }

  async function call(path, body) {
    try {
      if (path === "/api/state") return await state();
      if (path === "/api/save") return await save(body || {});
      return err(404, { message: "That's only available in the desktop (Python) version." });
    } catch (e) {
      return err(500, { message: e.message || String(e) });
    }
  }

  // --------------------------------------------------------------- opening
  async function pickDir() {
    const dir = await window.showDirectoryPicker({ id: "lghub", mode: "readwrite" });
    try { await dir.getFileHandle("settings.db"); }
    catch (e) { throw new Error(`There's no settings.db in "${dir.name}". Choose the LGHUB folder (%LOCALAPPDATA%\\LGHUB).`); }
    src = { kind: "dir", dir };
  }
  async function pickFile() {
    const [file] = await window.showOpenFilePicker({ id: "lghub", multiple: false,
      types: [{ description: "G HUB settings", accept: { "application/octet-stream": [".db"] } }] });
    src = { kind: "file", file };
  }
  async function useCopy(f) {
    src = { kind: "copy", name: f.name, bytes: new Uint8Array(await f.arrayBuffer()) };
  }
  return { call, pickDir, pickFile, useCopy, hasFS, hasFilePicker, kind: () => src && src.kind, isOpen: () => !!src, sql };
})();
