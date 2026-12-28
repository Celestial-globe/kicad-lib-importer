# -*- coding: utf-8 -*-
"""単体起動（ダブルクリック用 .bat と standalone.py）と画面のテスト。

画面のテストは wxPython があるときだけ、.bat のテストは Windows だけで実行する。
"""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.dirname(HERE)
FIXTURES = os.path.join(os.path.dirname(PLUGIN), "tests", "fixtures")
BAT = os.path.join(PLUGIN, "KiCad Library Importer.bat")
sys.path.insert(0, PLUGIN)

import standalone  # noqa: E402

try:
    import wx
except ImportError:
    wx = None


class TestMain(unittest.TestCase):
    def test_files_only_opens_gui(self):
        with mock.patch.object(standalone, "gui") as g, mock.patch.object(standalone, "cli") as c:
            standalone.main(["a.zip", "b.zip"])
            standalone.main([])
        self.assertEqual([x.args[0] for x in g.call_args_list], [["a.zip", "b.zip"], []])
        c.assert_not_called()

    def test_options_use_cli(self):
        with mock.patch.object(standalone, "gui") as g, mock.patch.object(standalone, "cli") as c:
            standalone.main(["a.zip", "--dest", "x"])
        c.assert_called_once()
        g.assert_not_called()

    def test_startup_error_is_shown(self):
        for err in (ImportError("wx"), RuntimeError("x")):
            with mock.patch.object(standalone, "gui", side_effect=err), mock.patch.object(standalone, "show_error") as m:
                with self.assertRaises(SystemExit):
                    standalone.main([])
                m.assert_called_once()


class TestBatFile(unittest.TestCase):
    def test_ascii_crlf(self):
        with open(BAT, "rb") as f:
            data = f.read()
        data.decode("ascii")
        self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))

    @unittest.skipUnless(sys.platform.startswith("win"), "Windows のみ")
    def test_finds_newest_kicad(self):
        tmp = tempfile.mkdtemp(prefix="kli bat ")
        self.addCleanup(shutil.rmtree, tmp, True)
        pf, local = os.path.join(tmp, "Program Files (x)"), os.path.join(tmp, "local")

        def install(base, ver, python=True):
            d = os.path.join(base, ver, "bin")
            os.makedirs(d)
            if python:
                open(os.path.join(d, "pythonw.exe"), "w").close()
            return os.path.join(d, "pythonw.exe")

        def run(**env):
            e = dict(os.environ, PROGRAMFILES=pf, PROGRAMW6432=pf, LOCALAPPDATA=local, KLI_PRINT="1", **env)
            r = subprocess.run(["cmd", "/c", BAT], env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            return r.returncode, r.stdout.decode("mbcs").strip().strip('"')

        self.assertEqual(run()[0], 1)
        old = install(os.path.join(pf, "KiCad"), "9.0")
        self.assertEqual(run(), (0, old))
        install(os.path.join(pf, "KiCad"), "nightly")
        install(os.path.join(pf, "KiCad"), "8.0", python=False)
        install(os.path.join(pf, "KiCad"), "11.0")  # pcbnew の無い 11 以降は選ばない
        new = install(os.path.join(local, "Programs", "KiCad"), "10.0")
        self.assertEqual(run(), (0, new))
        self.assertEqual(run(KICAD_PYTHON=old), (0, old))


@unittest.skipUnless(wx, "wxPython が必要")
class TestGui(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = wx.App(False)

    def setUp(self):
        from plugins import gui
        self.gui = gui
        self.tmp = tempfile.mkdtemp(prefix="kli-gui-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = mock.patch.dict(os.environ, {"KICAD_CONFIG_HOME": self.tmp})
        env.start()
        self.addCleanup(env.stop)
        self.dest = os.path.join(self.tmp, "lib")
        os.makedirs(self.dest)
        self.d = gui.ImporterDialog()
        self.d.Show()
        self.addCleanup(lambda: self.d and self.d.Destroy())
        self.d.dp_sym.SetPath(self.dest)
        self.d.rb_none.SetValue(True)

    def pump(self, until, timeout=20):
        """until() が真になるまで、実際のイベントループを回す。"""
        end = time.time() + timeout
        loop = wx.GUIEventLoop()
        stop = threading.Event()

        def check():
            if loop.IsRunning() and (until() or time.time() > end):
                loop.Exit()

        def poll():
            while not stop.wait(0.01):
                wx.CallAfter(check)

        t = threading.Thread(target=poll, daemon=True)
        t.start()
        loop.Run()
        stop.set()
        t.join()
        self.assertTrue(until(), "時間切れ: " + self.d.log_ctrl.GetValue())

    def idle(self):
        self.pump(lambda: not self.d._busy)

    def fixture(self, name):
        return os.path.join(FIXTURES, name)

    def load(self, *names):
        self.d.add_files([self.fixture(n) for n in names])
        self.idle()

    def test_choices_survive_busy_state(self):
        """無効化でフォーカスが移ると、Windows では移った先のラジオボタンが選ばれてしまう。"""
        d = self.d
        radios = [w for w in d.GetChildren() if isinstance(w, wx.RadioButton)]
        for focus in (d.b_run, d.lib_name, d.rb_merged, d.rb_none, d.cb_separate):
            focus.SetFocus()
            before = [w.GetValue() for w in radios]
            self.load("LIB_NE555.zip")
            d._on_clear(None)
            self.assertEqual([w.GetValue() for w in radios], before)

    def test_import(self):
        self.load("LIB_LM358DR.zip")
        self.assertEqual(self.d.file_list.GetItemCount(), 1)
        self.d._on_run(None)
        self.assertTrue(self.d._busy)
        self.idle()
        self.assertIn("完了", self.d.st_status.GetLabel())
        self.assertTrue(os.path.exists(os.path.join(self.dest, "MyParts.kicad_sym")))
        self.assertTrue(self.d.b_run.IsEnabled())

    def test_window_responds_while_importing(self):
        self.load("LIB_NE555.zip")
        release = threading.Event()
        self.addCleanup(release.set)
        with mock.patch.object(self.gui, "run_import", side_effect=lambda *a: release.wait(20) and {
                "summary": {"symbols": 0, "footprints": 0, "models": 0}, "tables": {}}):
            self.d._on_run(None)
            ticks = []
            wx.CallLater(50, ticks.append, 1)
            self.pump(lambda: ticks)  # 処理中でも画面のイベントが動く
            self.assertTrue(self.d._busy)
            self.assertFalse(self.d.b_run.IsEnabled())
            self.d.Close()
            self.assertTrue(self.d and self.d.IsShown())  # 処理中は閉じない
            self.d.add_files([self.fixture("LIB_LM358DR.zip")])  # 処理中のドロップは後で追加
            self.assertEqual(len(self.d.files), 1)
            release.set()
            self.pump(lambda: len(self.d.analyses) == 2)

    def test_folder_and_broken_file(self):
        src = os.path.join(self.tmp, "src", "sub")
        os.makedirs(src)
        shutil.copy(self.fixture("LIB_NE555.zip"), src)
        for n in ("bad.zip", "memo.txt"):
            with open(os.path.join(src, n), "w") as f:
                f.write("x")
        self.d.add_files([os.path.dirname(src)])
        self.idle()
        self.assertEqual([os.path.basename(p) for p in self.d.files], ["LIB_NE555.zip"])
        self.assertIn("対象外のファイル 1 件", self.d.log_ctrl.GetValue())
        self.assertIn("bad.zip: 読み込めない", self.d.log_ctrl.GetValue())

    def test_error_is_reported(self):
        self.load("LIB_NE555.zip")
        with mock.patch.object(self.gui, "run_import", side_effect=OSError("disk")):
            self.d._on_run(None)
            self.idle()
        self.assertEqual(self.d.st_status.GetLabel(), "失敗しました")
        self.assertIn("disk", self.d.log_ctrl.GetValue())

    def test_table_conflict_asks_on_main_thread(self):
        proj = os.path.join(self.tmp, "proj")
        os.makedirs(proj)
        open(os.path.join(proj, "p.kicad_pro"), "w").close()
        table = os.path.join(proj, "sym-lib-table")
        text = '(sym_lib_table\n  (version 7)\n  (lib (name "MyParts")(type "KiCad")(uri "/other/MyParts.kicad_sym")(options "")(descr ""))\n)\n'
        with open(table, "w") as f:
            f.write(text)
        self.d.rb_project.SetValue(True)
        self.d.dp_project.SetPath(proj)
        self.load("LIB_LM358DR.zip")
        for answer in (False, True):
            threads = []

            def ask(_):
                threads.append(threading.current_thread() is threading.main_thread())
                return answer

            with mock.patch.object(self.d, "_confirm_replace", ask):
                self.d._on_run(None)
                self.idle()
            self.assertEqual(threads, [True])
            with open(table) as f:
                self.assertEqual(f.read() == text, not answer)
            self.assertIn("完了" if answer else "中止", self.d.st_status.GetLabel())


if __name__ == "__main__":
    unittest.main()
