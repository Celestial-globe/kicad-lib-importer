// 解析結果をフォルダへ書き込み、lib-table を更新する
import {
  rewriteKicadSymbol, rewriteLegacySymbol, rewriteFootprint,
  mergeKicadSym, mergeLegacyLib, mergeDcm, updateLibTable, tableVersionFor,
  sanitizeName, sanitizeNickname, normalizeKicadPath, footprintInfo, sameFootprint, basename,
  extractKicadSymbols, extractLegacySymbols,
} from './kicad.js';

const BACKUP_KEEP = 5; // ファイルごとに残すバックアップの世代数

/* ---------------- File System Access API ヘルパ ---------------- */

export async function getDir(root, parts, create = true) {
  let d = root;
  for (const p of parts.filter(Boolean)) d = await d.getDirectoryHandle(p, { create });
  return d;
}

export async function readText(dir, name) {
  try {
    const fh = await dir.getFileHandle(name);
    return await (await fh.getFile()).text();
  } catch (e) {
    if (e.name === 'NotFoundError' || e.name === 'TypeMismatchError') return null;
    throw e;
  }
}

export async function writeFile(dir, name, data) {
  const fh = await dir.getFileHandle(name, { create: true });
  const w = await fh.createWritable();
  await w.write(data);
  await w.close();
}

/** name.<日時>.bak を作り、新しい方から BACKUP_KEEP 世代だけ残す */
async function backup(dir, name, data) {
  const names = [];
  for await (const n of dir.keys()) names.push(n);
  const p2 = (n, w = 2) => String(n).padStart(w, '0');
  let t = Date.now();
  let dst;
  do {
    const d = new Date(t++);
    dst = `${name}.${d.getFullYear()}${p2(d.getMonth() + 1)}${p2(d.getDate())}-${p2(d.getHours())}${p2(d.getMinutes())}${p2(d.getSeconds())}-${p2(d.getMilliseconds(), 3)}.bak`;
  } while (names.includes(dst));
  await writeFile(dir, dst, data);
  names.push(dst);
  const mine = names.filter((n) => n.startsWith(`${name}.`) && /^\d{8}-\d{6}-\d{3}\.bak$/.test(n.slice(name.length + 1))).sort();
  for (const n of mine.slice(0, -BACKUP_KEEP)) await dir.removeEntry(n).catch(() => {});
}

const enc = new TextEncoder();
const toBytes = (d) => (typeof d === 'string' ? enc.encode(d) : new Uint8Array(d));
const sameBytes = (a, b) => a === b || (!!a && !!b && a.length === b.length && a.every((x, i) => x === b[i]));

/** 保存先フォルダ。get(false) は、フォルダがまだ無ければ null */
const folder = (id, root, parts = []) => ({
  id,
  async get(create) {
    try { return await getDir(root, parts, create); } catch (e) {
      if (!create && e.name === 'NotFoundError') return null;
      throw e;
    }
  },
});

/**
 * 書き込みを溜めておき、commit でまとめて反映する（途中のエラーで中途半端に更新しないため）。
 * read は溜めた内容を優先して返す。
 */
class FileStore {
  constructor() { this.files = new Map(); }

  async entry(dir, name) {
    const key = `${dir.id}/${name}`.toLowerCase();
    if (!this.files.has(key)) this.files.set(key, { dir, name, orig: await this.load(dir, name) });
    return this.files.get(key);
  }

  /** null は「存在しない」ときだけ。読めない場合は例外にして中止する（既存ライブラリを空から作り直さないため） */
  async load(dir, name) {
    const d = await dir.get(false);
    if (!d) return null;
    try {
      return new Uint8Array(await (await (await d.getFileHandle(name)).getFile()).arrayBuffer());
    } catch (e) {
      if (e.name === 'NotFoundError') return null;
      throw new Error(`既存のファイルを読み込めないため中止しました: ${name} (${e.message})`);
    }
  }

  async read(dir, name) {
    const f = await this.entry(dir, name);
    return f.data ?? f.orig;
  }

  async readText(dir, name) {
    const data = await this.read(dir, name);
    if (data == null) return null;
    try { return new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(data); } catch {
      throw new Error(`UTF-8 ではないため中止しました: ${name}`);
    }
  }

  async write(dir, name, data) { (await this.entry(dir, name)).data = toBytes(data); }

  /** dir 直下のファイル名（これから書くものも含む） */
  async names(dir) {
    const out = new Set();
    const d = await dir.get(false);
    if (d) for await (const n of d.keys()) out.add(n);
    for (const f of this.files.values()) if (f.data && f.dir.id === dir.id) out.add(f.name);
    return [...out].sort();
  }

  async commit(doBackup) {
    const todo = [...this.files.values()].filter((f) => f.data && !sameBytes(f.data, f.orig));
    for (const f of todo) {
      if (!sameBytes(await this.load(f.dir, f.name), f.orig)) throw new Error(`処理中に別のプログラムが変更したため中止しました: ${f.name}`);
    }
    if (doBackup) for (const f of todo) if (f.orig) await backup(await f.dir.get(true), f.name, f.orig);
    const done = [];
    try {
      for (const f of todo) {
        const d = await f.dir.get(true);
        done.push([d, f]);
        await writeFile(d, f.name, f.data);
      }
    } catch (e) {
      for (const [d, f] of done) { // 途中まで反映した分を元に戻す
        await (f.orig ? writeFile(d, f.name, f.orig) : d.removeEntry(f.name)).catch(() => {});
      }
      throw e;
    }
  }
}

/* ---------------- 同名ファイルの衝突 ---------------- */

/**
 * 1 つの保存先で、どのシンボルがどのフットプリントを使い、どのフットプリントがどの 3D モデルを使うかを調べる。
 * 同じ名前で中身が違うファイルを、同じ部品の入れ直し（上書きしてよい）か別の部品（別名で保存する）か見分けるために使う。
 */
class Library {
  constructor(store, layout, refs, shared) {
    Object.assign(this, { store, L: layout, refs, shared, modelRefs: null }); // refs: Map(シンボル名 → "ライブラリ名:フットプリント名")
  }

  fpUsers(fpName) {
    const ref = `${this.L.fpNick}:${fpName}`.toLowerCase();
    return [...this.refs].filter(([, f]) => f.toLowerCase() === ref).map(([s]) => s);
  }

  modelsOf(text) {
    try { return footprintInfo(text).models.map((m) => basename(m).toLowerCase()); } catch { return []; }
  }

  fpChanged(fpName, text) { this.modelRefs?.set(fpName, this.modelsOf(text)); }

  async modelUsers(fileName) {
    if (!this.modelRefs) {
      this.modelRefs = new Map();
      for (const n of await this.store.names(this.L.prettyDir)) {
        if (!/\.kicad_mod$/i.test(n)) continue;
        this.modelRefs.set(n.slice(0, -'.kicad_mod'.length), this.modelsOf(new TextDecoder().decode(await this.store.read(this.L.prettyDir, n))));
      }
    }
    return [...this.modelRefs].filter(([, ms]) => ms.includes(fileName.toLowerCase())).map(([f]) => f);
  }

  /** 部品 a だけが使っているフットプリントか */
  ownsFp(a, fpName, suffixed = false) {
    const mine = new Set(a.symbols.map((s) => s.name));
    const users = this.fpUsers(fpName);
    if (users.some((u) => !mine.has(u))) return false;
    // 使っているシンボルが分からないときは、シンボルの無い入力か、a 用に付けた別名の場合だけ a のものとみなす
    return users.length > 0 || !mine.size || suffixed;
  }

  usesFp(a, fpName) { return this.fpUsers(fpName).some((u) => a.symbols.some((s) => s.name === u)); }

  async usesModel(a, fileName) { return (await this.modelUsers(fileName)).some((f) => this.usesFp(a, f)); }

  async ownsModel(a, fileName, suffixed = false) {
    const users = await this.modelUsers(fileName);
    if (!users.length) return suffixed || !this.shared;
    if (!a.symbols.length) return users.every((u) => a.footprints.some((f) => f.name === u));
    return users.every((f) => this.ownsFp(a, f));
  }
}

function* candidates(base, part) {
  yield [base, false];
  yield [sanitizeName(`${base}_${part}`), true];
  for (let n = 2; ; n++) yield [sanitizeName(`${base}_${part}_${n}`), true];
}

/** 3D モデルを保存し、実際のファイル名を saveName に入れた一覧を返す */
async function saveModels(store, owner, a, policy, summary, log) {
  const out = [];
  for (const m of a.models) {
    const [, base, ext] = /^(.*?)(\.[^.]*)?$/.exec(m.fileName);
    let name, old;
    for (const [cand, suffixed] of candidates(base, a.partName)) {
      name = cand + (ext || '');
      old = await store.read(owner.L.modelDir, name);
      if (old == null || sameBytes(old, toBytes(m.data)) || await owner.ownsModel(a, name, suffixed)) break;
      if (policy === 'skip' && await owner.usesModel(a, name)) break;
    }
    if (name !== m.fileName) log(`  3D モデル ${m.fileName} は別の部品で使用済み（中身が異なる）ため ${name} として保存`, 'warn');
    out.push({ ...m, saveName: name });
    if (policy === 'skip' && old != null) { log(`  3D モデル ${name}: 既存のためスキップ`, 'warn'); continue; }
    await store.write(owner.L.modelDir, name, m.data);
    summary.models++;
  }
  return out;
}

/** フットプリントを保存し、実際の名前を入れた情報を返す */
async function saveFootprint(store, owner, a, fp0, models, policy, summary, log) {
  let fp, r, fileName, old;
  for (const [cand, suffixed] of candidates(fp0.name, a.partName)) {
    fp = { ...fp0, name: cand };
    r = rewriteFootprint(fp, models, owner.L.modelBase);
    fileName = `${cand}.kicad_mod`;
    old = await store.readText(owner.L.prettyDir, fileName);
    if (old == null || sameFootprint(old, r.text) || owner.ownsFp(a, cand, suffixed)) break;
    if (policy === 'skip' && owner.usesFp(a, cand)) break;
  }
  if (fp.name !== fp0.name) log(`  フットプリント ${fp0.name} は別の部品で使用済み（中身が異なる）ため ${fp.name} として保存`, 'warn');
  if (policy === 'skip' && old != null) {
    log(`  フットプリント ${fp.name}: 既存のためスキップ`, 'warn');
    return fp;
  }
  await store.write(owner.L.prettyDir, fileName, r.text);
  owner.fpChanged(fp.name, r.text);
  summary.footprints++;
  log(`  フットプリント ${fp.name}${r.models.length ? ` (3D: ${r.models.join(', ')})` : ''}`);
  for (const n of r.notes) log(`    ${n}`, 'warn');
  return fp;
}

export const describeConflicts = (list) => list
  .map((c) => `${c.file}「${c.name}」\n    登録済み: ${c.old}\n    今回: ${c.new}`).join('\n');

/* ---------------- インポート本体 ---------------- */

/**
 * 保存先の指定。
 *   dest.sym / dest.fp / dest.model: { dir: FileSystemDirectoryHandle, base: string(KiCad から見たパス) }
 *   dest.separate: false なら dest.sym を共通の保存先として使う（従来の構成）
 * @returns 各ライブラリの保存場所
 */
export function resolveLayout(lib, dest, perPart) {
  const sub = perPart ? sanitizeName(lib) : null;
  const join = (base, ...xs) => [base, ...xs.filter(Boolean)].join('/');
  if (!dest.separate) {
    const at = (...xs) => folder(['sym', sub, ...xs].filter(Boolean).join('/'), dest.sym.dir, [sub, ...xs]);
    const base = join(dest.sym.base, sub);
    return {
      symDir: at(), symBase: base,
      prettyDir: at(`${lib}.pretty`), prettyBase: join(base, `${lib}.pretty`), fpNick: lib,
      modelDir: at(`${lib}.3dshapes`), modelBase: join(base, `${lib}.3dshapes`),
      modelLabel: `${lib}.3dshapes/`,
    };
  }
  // 個別指定: シンボルはフォルダ直下、フットプリントは「ライブラリ名.pretty」（選んだフォルダ自体が .pretty ならそこ）、3D はフォルダ直下
  const fpIsPretty = /\.pretty$/i.test(dest.fp.dir.name);
  return {
    symDir: folder('sym', dest.sym.dir), symBase: dest.sym.base,
    prettyDir: fpIsPretty ? folder('fp', dest.fp.dir) : folder(`fp/${lib}.pretty`, dest.fp.dir, [`${lib}.pretty`]),
    prettyBase: fpIsPretty ? dest.fp.base : join(dest.fp.base, `${lib}.pretty`),
    fpNick: fpIsPretty ? sanitizeNickname(dest.fp.dir.name.replace(/\.pretty$/i, '')) : lib,
    modelDir: folder(sub ? `model/${sub}` : 'model', dest.model.dir, [sub]),
    modelBase: join(dest.model.base, sub),
    modelLabel: `${dest.model.dir.name}/${sub ? sub + '/' : ''}`,
  };
}

/**
 * @param {Array} analyses analyzeArchive の結果配列
 * @param {object} s 設定
 *   s.libMode 'merged' | 'perPart'
 *   s.libName 統合ライブラリ名
 *   s.policy 'overwrite' | 'skip'
 *   s.kicadMajor KiCad のメジャーバージョン
 *   s.tableMode 'write' | 'manual' | 'none'
 *   s.backup boolean
 * @param {object} h
 *   h.dest 保存先（resolveLayout 参照）
 *   h.tableDir FileSystemDirectoryHandle | null（lib-table を置くフォルダ）
 *   h.confirmConflicts async ([{file,name,old,new}]) => boolean。true なら登録済みの行を置き換える（省略時は中止）
 *   h.tableTexts {sym:string|null, fp:string|null}（manual モード時に読み込んだ既存テーブル）
 * @param {(msg:string, level?:string)=>void} log
 */
export async function runImport(analyses, s, h, log) {
  const dest = h.dest;
  for (const k of dest.separate ? ['sym', 'fp', 'model'] : ['sym']) {
    if (!dest[k] || !dest[k].dir) throw new Error('保存先フォルダを選択してください');
    dest[k].base = normalizeKicadPath(dest[k].base);
    if (!dest[k].base) throw new Error('KiCad から見た保存先フォルダのパスを指定してください');
  }
  const groups = new Map();
  for (const a of analyses) {
    const lib = s.libMode === 'perPart' ? sanitizeNickname(a.partName) : sanitizeNickname(s.libName || 'MyParts');
    if (!groups.has(lib)) groups.set(lib, []);
    groups.get(lib).push(a);
  }

  const symEntries = [];
  const fpEntries = [];
  const fpNicks = new Set();
  const summary = { symbols: 0, footprints: 0, models: 0 };

  const store = new FileStore();
  for (const [lib, list] of groups) {
    const L = resolveLayout(lib, dest, s.libMode === 'perPart');
    const dir = L.symDir;
    log(`▶ ライブラリ「${lib}」`, 'head');
    log(`  シンボル: ${L.symBase}/${lib}.kicad_sym`);
    log(`  フットプリント: ${L.prettyBase}（ライブラリ名 ${L.fpNick}）`);
    log(`  3D モデル: ${L.modelBase}/`);

    const kicadSyms = [];
    let kicadVersion = 0;
    const legacySyms = [];
    const dcm = [];
    let hasFp = false;

    // 既存のシンボルが使っているフットプリント
    const refs = new Map();
    const oldLegacy = await store.readText(dir, `${lib}_legacy.lib`);
    if (oldLegacy) for (const x of extractLegacySymbols(oldLegacy)) refs.set(x.name, x.footprint);
    const oldSym = await store.readText(dir, `${lib}.kicad_sym`);
    if (oldSym?.trim()) for (const x of extractKicadSymbols(oldSym).symbols) refs.set(x.name, x.footprint);
    const existingSyms = new Set(refs.keys());
    const owner = new Library(store, L, refs, dest.separate);

    for (const a of list) {
      // 3D モデルとフットプリント。同じ名前で中身が違うものを別の部品が使っている場合は「名前_部品名」で別保存する
      const models = await saveModels(store, owner, a, s.policy, summary, log);
      if (models.length) log(`  3D モデル ${models.length} 件（${L.modelLabel}）`);
      const fpList = [];
      for (const fp0 of a.footprints) {
        hasFp = true;
        fpList.push(await saveFootprint(store, owner, a, fp0, models, s.policy, summary, log));
      }
      // シンボル
      for (const sym of a.symbols) {
        const isKicad = a.symFormat === 'kicad';
        const r = (isKicad ? rewriteKicadSymbol : rewriteLegacySymbol)(sym, L.fpNick, fpList);
        (isKicad ? kicadSyms : legacySyms).push({ name: sym.name, text: r.text });
        if (s.policy !== 'skip' || !existingSyms.has(sym.name)) refs.set(sym.name, r.footprint || '');
        logSym(log, sym, r);
      }
      if (a.symFormat === 'kicad') kicadVersion = Math.max(kicadVersion, a.symVersion);
      dcm.push(...a.dcm);
    }

    if (kicadSyms.length) {
      const fname = `${lib}.kicad_sym`;
      const old = await store.readText(dir, fname);
      const r = mergeKicadSym(old, kicadSyms, kicadVersion, s.policy);
      await store.write(dir, fname, r.text);
      summary.symbols += r.added.length + r.replaced.length;
      log(`  ${fname}: 追加 ${r.added.length} / 置換 ${r.replaced.length} / スキップ ${r.skipped.length}`);
      symEntries.push({ name: lib, type: 'KiCad', uri: `${L.symBase}/${fname}`, descr: 'kicad-lib-importer' });
    }
    if (legacySyms.length) {
      const legacyName = `${lib}_legacy`;
      const fname = `${legacyName}.lib`;
      const old = await store.readText(dir, fname);
      const r = mergeLegacyLib(old, legacySyms, s.policy);
      await store.write(dir, fname, r.text);
      if (dcm.length) {
        const dname = `${legacyName}.dcm`;
        await store.write(dir, dname, mergeDcm(await store.readText(dir, dname), dcm, s.policy));
      }
      summary.symbols += r.added.length + r.replaced.length;
      log(`  ${fname} (レガシー): 追加 ${r.added.length} / 置換 ${r.replaced.length} / スキップ ${r.skipped.length}`);
      symEntries.push({ name: legacyName, type: 'Legacy', uri: `${L.symBase}/${fname}`, descr: 'kicad-lib-importer (legacy)' });
    }
    if (hasFp && !fpNicks.has(L.fpNick)) {
      fpNicks.add(L.fpNick);
      fpEntries.push({ name: L.fpNick, type: 'KiCad', uri: L.prettyBase, descr: 'kicad-lib-importer' });
    }
  }

  // lib-table
  const tables = {};
  const conflicts = [];
  if (s.tableMode !== 'none') {
    const tableDir = s.tableMode === 'write' ? folder('table', h.tableDir) : null;
    const tv = tableVersionFor(s.kicadMajor);
    for (const [kind, fname, list] of [['sym', 'sym-lib-table', symEntries], ['fp', 'fp-lib-table', fpEntries]]) {
      if (!list.length) continue;
      let old;
      if (tableDir) old = await store.readText(tableDir, fname);
      else {
        // 手動登録モード: 既存テーブルが読み込まれている時だけ更新版を作る（空から作るとグローバルの標準ライブラリが消えるため）
        old = h.tableTexts?.[kind] ?? null;
        if (!old) continue;
      }
      const r = updateLibTable(old, kind, list, { tableVersion: tv });
      tables[kind] = { fileName: fname, text: r.text, changed: r.changed };
      conflicts.push(...r.conflicts.map((c) => ({ ...c, file: fname })));
      if (tableDir && r.changed) await store.write(tableDir, fname, r.text);
      const what = [
        r.added.length ? `追加: ${r.added.join(', ')}` : '',
        r.updated.length ? `更新: ${r.updated.join(', ')}` : '',
        r.unchanged.length ? `登録済み: ${r.unchanged.join(', ')}` : '',
      ].filter(Boolean).join(' / ');
      log(`▶ ${fname} ${s.tableMode === 'write' ? '' : '(ダウンロード用) '}${what}`, 'head');
    }
  }
  if (conflicts.length && !(await h.confirmConflicts?.(conflicts))) {
    throw new Error('同じ名前のライブラリが別の場所で登録済みのため中止しました（ファイルは変更していません）。ライブラリ名を変えるか、置き換えを許可してください:\n'
      + describeConflicts(conflicts));
  }
  await store.commit(s.backup);
  return { summary, tables, symEntries, fpEntries };
}

function logSym(log, sym, r) {
  if (r.changed) {
    log(`  シンボル ${sym.name}: Footprint → ${r.footprint}${r.guessed ? '（名前が一致しないため唯一のフットプリントを割当）' : ''}`, r.guessed ? 'warn' : undefined);
  } else if (!r.footprint) {
    log(`  シンボル ${sym.name}: フットプリント未設定`, 'warn');
  } else {
    log(`  シンボル ${sym.name}: Footprint = ${r.footprint}`);
  }
}
