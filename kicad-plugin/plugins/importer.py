# -*- coding: utf-8 -*-
"""解析結果をフォルダへ書き込み、ライブラリテーブルを更新する（Web 版 js/importer.js の移植）。"""
import datetime
import os
import re

from .kicad_lib import (
    rewrite_kicad_symbol, rewrite_legacy_symbol, rewrite_footprint,
    merge_kicad_sym, merge_legacy_lib, merge_dcm, update_lib_table, table_version_for,
    sanitize_name, sanitize_nickname, footprint_info, same_footprint, basename,
    extract_kicad_symbols, extract_legacy_symbols,
)
from .kicad_env import to_kicad_path, expand_kicad_path

BACKUP_KEEP = 5  # ファイルごとに残すバックアップの世代数


class TableConflictError(ValueError):
    """同じ名前で別の場所を指すライブラリが、すでにテーブルに登録されている。"""


# ---------------------------------------------------------------- ファイル操作

def read_bytes(path):
    """ファイルの内容を返す。None は「存在しない」ときだけ。

    ロックやネットワークの一時エラーを「存在しない」と扱うと既存ライブラリを空から作り直してしまうため、
    それ以外の失敗は例外にして中止する。
    """
    try:
        with open(path, "rb") as f:
            return f.read()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as e:
        raise OSError("既存のファイルを読み込めないため中止しました: %s (%s)" % (path, e))


def _decode(path, data):
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("UTF-8 ではないため中止しました: %s" % path)


def _remove_quietly(path):
    try:
        os.remove(path)
    except OSError:
        pass


class FileStore(object):
    """書き込みを溜めておき、commit でまとめて反映する。

    途中でエラーになってもファイルが中途半端に更新されないようにするため。read は溜めた内容を優先して返す。
    """

    def __init__(self):
        self._orig = {}
        self._pending = {}
        self._paths = {}

    def _key(self, path):
        key = os.path.normcase(path)  # Windows では大文字・小文字だけが違う名前も同じファイル
        self._paths.setdefault(key, path)
        return key

    def read(self, path):
        key = self._key(path)
        if key in self._pending:
            return self._pending[key]
        if key not in self._orig:
            self._orig[key] = read_bytes(path)
        return self._orig[key]

    def read_text(self, path):
        data = self.read(path)
        return None if data is None else _decode(path, data)

    def write(self, path, data):
        self.read(path)  # 反映時に元の内容と照合するため
        self._pending[self._key(path)] = data.encode("utf-8") if isinstance(data, str) else data

    def names(self, folder):
        """folder 直下のファイル名（これから書くものも含む）。"""
        try:
            out = set(os.listdir(folder))
        except (FileNotFoundError, NotADirectoryError):
            out = set()
        except OSError as e:
            raise OSError("フォルダを読み込めないため中止しました: %s (%s)" % (folder, e))
        out.update(os.path.basename(p) for p in map(self._paths.get, self._pending) if os.path.dirname(p) == folder)
        return sorted(out)

    def commit(self, do_backup):
        todo = [(self._paths[k], d) for k, d in self._pending.items() if d != self._orig[k]]
        orig = {p: self._orig[self._key(p)] for p, _ in todo}
        tmps, done = [], []
        try:
            for path, data in todo:
                folder = os.path.dirname(path)
                if folder:
                    os.makedirs(folder, exist_ok=True)
                tmp = path + ".tmp-kli"
                tmps.append(tmp)
                with open(tmp, "wb") as f:
                    f.write(data)
            for path, _ in todo:
                if read_bytes(path) != orig[path]:
                    raise OSError("処理中に別のプログラムが変更したため中止しました: %s" % path)
            if do_backup:
                for path, _ in todo:
                    if orig[path] is not None:
                        backup(path, orig[path])
            for path, _ in todo:
                os.replace(path + ".tmp-kli", path)
                done.append(path)
        except BaseException:
            for path in done:  # 途中まで反映した分を元に戻す
                try:
                    if orig[path] is None:
                        os.remove(path)
                    else:
                        with open(path, "wb") as f:
                            f.write(orig[path])
                except OSError:
                    pass
            for tmp in tmps:
                _remove_quietly(tmp)
            raise


_BAK_STAMP = r"\.\d{8}-\d{6}-\d{3}\.bak$"


def backup(path, data):
    """path.<日時>.bak を作り、新しい方から BACKUP_KEEP 世代だけ残す。"""
    now = datetime.datetime.now()
    while True:
        dst = "%s.%s-%03d.bak" % (path, now.strftime("%Y%m%d-%H%M%S"), now.microsecond // 1000)
        if not os.path.exists(dst):
            break
        now += datetime.timedelta(milliseconds=1)
    with open(dst, "wb") as f:
        f.write(data)
    folder = os.path.dirname(path) or "."
    pat = re.compile("^" + re.escape(os.path.basename(path)) + _BAK_STAMP)
    for n in sorted(n for n in os.listdir(folder) if pat.match(n))[:-BACKUP_KEEP]:
        _remove_quietly(os.path.join(folder, n))


# ---------------------------------------------------------------- 同名ファイルの衝突

class _Library(object):
    """1 つの保存先で、どのシンボルがどのフットプリントを使い、どのフットプリントがどの 3D モデルを使うかを調べる。

    同じ名前で中身が違うファイルを、同じ部品の入れ直し（上書きしてよい）か別の部品（別名で保存する）か見分けるために使う。
    """

    def __init__(self, store, layout, refs, shared):
        self.store = store
        self.L = layout
        self.refs = refs      # {シンボル名: "ライブラリ名:フットプリント名"}
        self.shared = shared  # ほかのライブラリからも使われうる保存先
        self._model_refs = None

    def fp_users(self, fp_name):
        ref = ("%s:%s" % (self.L["fpNick"], fp_name)).lower()
        return {s for s, f in self.refs.items() if f.lower() == ref}

    def _models_of(self, text):
        try:
            return {basename(m).lower() for m in footprint_info(text)[1]}
        except ValueError:
            return set()

    def fp_changed(self, fp_name, text):
        if self._model_refs is not None:
            self._model_refs[fp_name] = self._models_of(text)

    def model_users(self, file_name):
        if self._model_refs is None:
            self._model_refs = {}
            for n in self.store.names(self.L["prettyDir"]):
                if n.lower().endswith(".kicad_mod"):
                    data = self.store.read(os.path.join(self.L["prettyDir"], n))
                    self._model_refs[n[:-len(".kicad_mod")]] = self._models_of((data or b"").decode("utf-8", "replace"))
        return {f for f, ms in self._model_refs.items() if file_name.lower() in ms}

    def owns_fp(self, a, fp_name, suffixed=False):
        """部品 a だけが使っているフットプリントか。"""
        mine = {s["name"] for s in a["symbols"]}
        users = self.fp_users(fp_name)
        if users - mine:
            return False
        # 使っているシンボルが分からないときは、シンボルの無い入力か、a 用に付けた別名の場合だけ a のものとみなす
        return bool(users) or not mine or suffixed

    def uses_fp(self, a, fp_name):
        return bool(self.fp_users(fp_name) & {s["name"] for s in a["symbols"]})

    def uses_model(self, a, file_name):
        return any(self.uses_fp(a, f) for f in self.model_users(file_name))

    def owns_model(self, a, file_name, suffixed=False):
        users = self.model_users(file_name)
        if not users:
            return suffixed or not self.shared
        if not a["symbols"]:
            return users <= {f["name"] for f in a["footprints"]}
        return all(self.owns_fp(a, f) for f in users)


def _candidates(base, part):
    yield base, False
    yield sanitize_name("%s_%s" % (base, part)), True
    n = 2
    while True:
        yield sanitize_name("%s_%s_%d" % (base, part, n)), True
        n += 1


# ---------------------------------------------------------------- 保存先の決定

def resolve_layout(lib, dest, per_part, to_uri):
    """保存先と、テーブル・3D 参照に書くパスを決める。

    dest = {"separate": bool, "sym": 絶対パス, "fp": 絶対パス, "model": 絶対パス}
      separate=False のときは dest["sym"] を共通の保存先として使う
    to_uri(絶対パス) -> KiCad に書くパス
    """
    sub = sanitize_name(lib) if per_part else None
    if not dest.get("separate"):
        root = os.path.join(dest["sym"], sub) if sub else dest["sym"]
        pretty = os.path.join(root, lib + ".pretty")
        shapes = os.path.join(root, lib + ".3dshapes")
        return {
            "symDir": root, "symBase": to_uri(root),
            "prettyDir": pretty, "prettyBase": to_uri(pretty), "fpNick": lib,
            "modelDir": shapes, "modelBase": to_uri(shapes),
        }
    fp_dir = dest["fp"]
    fp_is_pretty = re.search(r"\.pretty$", fp_dir.rstrip("/\\"), re.I) is not None
    if fp_is_pretty:
        pretty = fp_dir.rstrip("/\\")
        nick = sanitize_nickname(re.sub(r"\.pretty$", "", os.path.basename(pretty), flags=re.I))
    else:
        pretty = os.path.join(fp_dir, lib + ".pretty")
        nick = lib
    shapes = os.path.join(dest["model"], sub) if sub else dest["model"]
    return {
        "symDir": dest["sym"], "symBase": to_uri(dest["sym"]),
        "prettyDir": pretty, "prettyBase": to_uri(pretty), "fpNick": nick,
        "modelDir": shapes, "modelBase": to_uri(shapes),
    }


# ---------------------------------------------------------------- 本体

def run_import(analyses, s, log=None):
    """
    analyses: analyze_archive の結果の配列
    s: 設定 dict
      libMode     'merged' | 'perPart'
      libName     統合ライブラリ名
      policy      'overwrite' | 'skip'
      backup      bool
      dest        resolve_layout 参照
      scope       'project' | 'global' | 'none'
      projectDir  プロジェクトフォルダ（scope=project のとき必須）
      globalDir   グローバル設定フォルダ（scope=global のとき必須）
      kicadMajor  KiCad のメジャーバージョン
      variables   {変数名: パス}（パスを ${VAR} で書き換えるため）
      useVars     bool
      onTableConflict  省略可。func([{file, name, old, new}]) が True を返すと登録済みの行を置き換える。
                       省略時や False のときは TableConflictError で中止する（ファイルは一切変更しない）
    """
    log = log or (lambda msg, level=None: None)
    dest = dict(s["dest"])
    keys = ["sym", "fp", "model"] if dest.get("separate") else ["sym"]
    for k in keys:
        if not dest.get(k):
            raise ValueError("保存先フォルダを指定してください")
        dest[k] = os.path.abspath(os.path.expanduser(dest[k]))

    scope = s.get("scope", "none")
    if scope == "project" and not s.get("projectDir"):
        raise ValueError("プロジェクトフォルダを指定してください")
    if scope == "global" and not s.get("globalDir"):
        raise ValueError("KiCad の設定フォルダが見つかりません")
    project_dir = s.get("projectDir") if scope == "project" else None

    def to_uri(p):
        return to_kicad_path(p, project_dir=project_dir, variables=s.get("variables"),
                             use_kiprjmod=scope == "project", use_vars=s.get("useVars", True))

    groups = []
    index = {}
    for a in analyses:
        name = a["partName"] if s.get("libMode") == "perPart" else (s.get("libName") or "MyParts")
        lib = sanitize_nickname(name)
        if lib not in index:
            index[lib] = len(groups)
            groups.append((lib, []))
        groups[index[lib]][1].append(a)

    sym_entries, fp_entries = [], []
    fp_nicks = set()
    summary = {"symbols": 0, "footprints": 0, "models": 0}
    policy = s.get("policy", "overwrite")
    do_backup = s.get("backup", True)

    store = FileStore()
    table_dir = {"project": s.get("projectDir"), "global": s.get("globalDir")}.get(scope)
    if scope == "global":
        # グローバルテーブルが無い＝KiCad を一度も起動していない。空から作ると標準ライブラリが登録されないので中止する
        for fname in ("sym-lib-table", "fp-lib-table"):
            if store.read_text(os.path.join(table_dir, fname)) is None:
                raise ValueError("グローバルの %s が見つかりません（%s）。KiCad を一度起動して初期設定を済ませてから実行してください" % (fname, table_dir))

    for lib, lst in groups:
        L = resolve_layout(lib, dest, s.get("libMode") == "perPart", to_uri)
        sdir = L["symDir"]
        log("▶ ライブラリ「%s」" % lib, "head")
        log("  シンボル: %s/%s.kicad_sym" % (L["symBase"], lib))
        log("  フットプリント: %s（ライブラリ名 %s）" % (L["prettyBase"], L["fpNick"]))
        log("  3D モデル: %s/" % L["modelBase"])

        kicad_syms, legacy_syms, dcm = [], [], []
        kicad_version = 0
        has_fp = False
        sym_path = os.path.join(sdir, lib + ".kicad_sym")
        legacy_path = os.path.join(sdir, lib + "_legacy.lib")
        refs = {}
        old = store.read_text(legacy_path)
        if old:
            refs.update((x["name"], x["footprint"]) for x in extract_legacy_symbols(old))
        old = store.read_text(sym_path)
        if old and old.strip():
            refs.update((x["name"], x["footprint"]) for x in extract_kicad_symbols(old)[1])
        existing_syms = set(refs)
        owner = _Library(store, L, refs, bool(dest.get("separate")))

        for a in lst:
            models = _save_models(store, owner, a, policy, summary, log)
            if a["models"]:
                log("  3D モデル %d 件" % len(models))
            fp_list = []
            if a["footprints"]:
                has_fp = True
                for fp0 in a["footprints"]:
                    fp_list.append(_save_footprint(store, owner, a, fp0, models, policy, summary, log))
            for sym in a["symbols"]:
                if a["symFormat"] == "kicad":
                    r = rewrite_kicad_symbol(sym, L["fpNick"], fp_list)
                    kicad_syms.append({"name": sym["name"], "text": r["text"]})
                else:
                    r = rewrite_legacy_symbol(sym, L["fpNick"], fp_list)
                    legacy_syms.append({"name": sym["name"], "text": r["text"]})
                if policy != "skip" or sym["name"] not in existing_syms:
                    refs[sym["name"]] = r["footprint"] or ""
                _log_sym(log, sym, r)
            if a["symFormat"] == "kicad":
                kicad_version = max(kicad_version, a["symVersion"])
            dcm.extend(a["dcm"])

        if kicad_syms:
            fname = lib + ".kicad_sym"
            r = merge_kicad_sym(store.read_text(sym_path), kicad_syms, kicad_version, policy)
            store.write(sym_path, r["text"])
            summary["symbols"] += len(r["added"]) + len(r["replaced"])
            log("  %s: 追加 %d / 置換 %d / スキップ %d" % (fname, len(r["added"]), len(r["replaced"]), len(r["skipped"])))
            sym_entries.append({"name": lib, "type": "KiCad", "uri": "%s/%s" % (L["symBase"], fname), "descr": "kicad-lib-importer"})
        if legacy_syms:
            legacy_name = lib + "_legacy"
            fname = legacy_name + ".lib"
            r = merge_legacy_lib(store.read_text(legacy_path), legacy_syms, policy)
            store.write(legacy_path, r["text"])
            if dcm:
                dpath = os.path.join(sdir, legacy_name + ".dcm")
                store.write(dpath, merge_dcm(store.read_text(dpath), dcm, policy))
            summary["symbols"] += len(r["added"]) + len(r["replaced"])
            log("  %s (レガシー): 追加 %d / 置換 %d / スキップ %d" % (fname, len(r["added"]), len(r["replaced"]), len(r["skipped"])))
            sym_entries.append({"name": legacy_name, "type": "Legacy", "uri": "%s/%s" % (L["symBase"], fname), "descr": "kicad-lib-importer (legacy)"})
        if has_fp and L["fpNick"] not in fp_nicks:
            fp_nicks.add(L["fpNick"])
            fp_entries.append({"name": L["fpNick"], "type": "KiCad", "uri": L["prettyBase"], "descr": "kicad-lib-importer"})

    tables = {}
    conflicts = []
    if table_dir:
        tv = table_version_for(s.get("kicadMajor", 9))

        def same_uri(a, b):
            return _uri_key(a, s) == _uri_key(b, s)

        for kind, fname, lst in (("sym", "sym-lib-table", sym_entries), ("fp", "fp-lib-table", fp_entries)):
            if not lst:
                continue
            path = os.path.join(table_dir, fname)
            r = update_lib_table(store.read_text(path), kind, lst, table_version=tv, same_uri=same_uri)
            tables[kind] = {"path": path, "changed": r["changed"]}
            conflicts.extend(dict(c, file=fname) for c in r["conflicts"])
            if r["changed"]:
                store.write(path, r["text"])
            what = " / ".join(x for x in (
                "追加: " + ", ".join(r["added"]) if r["added"] else "",
                "更新: " + ", ".join(r["updated"]) if r["updated"] else "",
                "登録済み: " + ", ".join(r["unchanged"]) if r["unchanged"] else "",
            ) if x)
            log("▶ %s (%s) %s" % (fname, "プロジェクト" if scope == "project" else "グローバル", what), "head")
    if conflicts:
        ask = s.get("onTableConflict")
        if not (ask and ask(conflicts)):
            raise TableConflictError("同じ名前のライブラリが別の場所で登録済みのため中止しました。ライブラリ名を変えるか、置き換えを許可してください:\n"
                                     + describe_conflicts(conflicts))
    store.commit(do_backup)
    return {"summary": summary, "tables": tables, "symEntries": sym_entries, "fpEntries": fp_entries}


def _log_sym(log, sym, r):
    if r["changed"]:
        log("  シンボル %s: Footprint → %s%s" % (
            sym["name"], r["footprint"], "（名前が一致しないため唯一のフットプリントを割当）" if r["guessed"] else ""),
            "warn" if r["guessed"] else None)
    elif not r["footprint"]:
        log("  シンボル %s: フットプリント未設定" % sym["name"], "warn")
    else:
        log("  シンボル %s: Footprint = %s" % (sym["name"], r["footprint"]))


def describe_conflicts(conflicts):
    return "\n".join("%s「%s」\n    登録済み: %s\n    今回: %s" % (c["file"], c["name"], c["old"], c["new"]) for c in conflicts)


def _uri_key(uri, s):
    p = expand_kicad_path(uri, s.get("projectDir"), s.get("variables"))
    return os.path.normcase(os.path.normpath(p)).replace("\\", "/")


def _save_models(store, owner, a, policy, summary, log):
    """3D モデルを保存し、実際のファイル名を saveName に入れた一覧を返す。"""
    out = []
    for m in a["models"]:
        base, ext = os.path.splitext(m["fileName"])
        for cand, suffixed in _candidates(base, a["partName"]):
            name = cand + ext
            path = os.path.join(owner.L["modelDir"], name)
            old = store.read(path)
            if old is None or old == m["data"] or owner.owns_model(a, name, suffixed):
                break
            if policy == "skip" and owner.uses_model(a, name):
                break
        if name != m["fileName"]:
            log("  3D モデル %s は別の部品で使用済み（中身が異なる）ため %s として保存" % (m["fileName"], name), "warn")
        out.append(dict(m, saveName=name))
        if policy == "skip" and old is not None:
            log("  3D モデル %s: 既存のためスキップ" % name, "warn")
            continue
        store.write(path, m["data"])
        summary["models"] += 1
    return out


def _save_footprint(store, owner, a, fp0, models, policy, summary, log):
    """フットプリントを保存し、実際の名前を入れた情報を返す。"""
    for cand, suffixed in _candidates(fp0["name"], a["partName"]):
        fp = dict(fp0, name=cand)
        r = rewrite_footprint(fp, models, owner.L["modelBase"])
        path = os.path.join(owner.L["prettyDir"], cand + ".kicad_mod")
        old = store.read_text(path)
        if old is None or same_footprint(old, r["text"]) or owner.owns_fp(a, cand, suffixed):
            break
        if policy == "skip" and owner.uses_fp(a, cand):
            break
    if fp["name"] != fp0["name"]:
        log("  フットプリント %s は別の部品で使用済み（中身が異なる）ため %s として保存" % (fp0["name"], fp["name"]), "warn")
    if policy == "skip" and old is not None:
        log("  フットプリント %s: 既存のためスキップ" % fp["name"], "warn")
        return fp
    store.write(path, r["text"])
    owner.fp_changed(fp["name"], r["text"])
    summary["footprints"] += 1
    log("  フットプリント %s%s" % (fp["name"], " (3D: %s)" % ", ".join(r["models"]) if r["models"] else ""))
    for n in r["notes"]:
        log("    " + n, "warn")
    return fp
