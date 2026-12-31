"""Regression cases reconstructed from device runs."""
import json
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, patch

import gcenter as g


def node(parent, text="", kind="android.widget.TextView", bounds="[40,400][240,480]"):
    return ET.SubElement(parent, "node", {"class": kind, "text": text, "bounds": bounds})


def home_tree():
    tree = ET.Element("hierarchy")
    web = node(tree, kind="android.webkit.WebView", bounds="[0,0][1080,2400]")
    node(node(node(web, bounds="[0,0][1080,200]")), "玩游戏")
    recommended = node(web)
    node(recommended, "好游推荐")
    card = node(node(recommended))
    node(card, "试玩游戏")
    node(card, "试玩65秒+10")
    node(card, "去玩")
    editor = node(web)
    node(editor, "小编精选")
    for name in ("旧游戏", "新游戏"):
        card = node(editor)
        node(card, name, bounds="[38,2356][222,2356]")
        if name == "旧游戏":
            node(card, "+10")
    hot = node(web)
    node(hot, "热门内容")
    node(hot, "任务已完成，继续发现更多游戏")
    grid = node(node(hot), kind="android.widget.GridView")
    card = node(node(node(grid)))
    node(card, "指尖幻影")
    node(card, "+")
    node(card, "10")
    return tree


class GameCenterTests(unittest.TestCase):
    @patch("gcenter.time.sleep")
    @patch("gcenter.activity_history")
    def test_takeout_and_miniapp_ads_return_only_from_expected_game_stack(self, history, _sleep):
        ad = "com.windmill.sdk.widget.InterstitialView_4012003"
        for landing in (g.AD_TAKEOUT, g.AD_MINIAPP):
            with self.subTest(landing=landing):
                phone = Mock()
                current = g.PKG, landing
                history.return_value = [(g.PKG, activity, "7") for activity in (landing, ad, g.GAME, g.MAIN)]
                self.assertFalse(g.close_interstitial(phone, current))
                phone.input.assert_not_called()
                history.return_value[-1] = (g.PKG, g.CENTER, "7")
                phone.activity.return_value = (g.PKG, ad)
                self.assertTrue(g.close_interstitial(phone, current))
                phone.input.assert_called_once_with(landing, "keyevent", "KEYCODE_BACK")

    def test_shortcut_install_banner_excludes_overlapped_card_button(self):
        tree = home_tree()
        next(n for n in tree.iter() if g.label(n) == "去玩").set("bounds", "[340,2140][520,2200]")
        web = next(n for n in tree.iter() if n.get("class") == "android.webkit.WebView")
        banner = node(web, bounds="[35,2113][1045,2216]")
        node(banner, "添加桌面入口，回到乐园不迷路")
        node(banner, "去安装")
        page = g.Page(tree)
        self.assertEqual(page.bottom, 2113)
        self.assertIsNone(page.point(page.cards["recommend"][0], 1080))

    def test_verification_activity_stops_execution_before_sending_input(self):
        phone = object.__new__(g.Phone)
        phone.log = Mock()
        phone.call = Mock(return_value=f"topResumedActivity=ActivityRecord{{abc u0 {g.PKG}/{g.VERIFICATION} t27}}")
        with self.assertRaises(g.VerificationRequired):
            phone.input(g.CENTER, "tap", 500, 600)
        phone.call.assert_called_once_with("shell", "dumpsys", "activity", "activities")

    def test_prepare_center_explains_system_lock_after_reconnect(self):
        phone = Mock()
        phone.activity.return_value = ("", "")
        phone.awake.return_value = True
        phone.call.return_value = "mIsShowing=true\nmInputRestricted=true"
        with self.assertRaisesRegex(RuntimeError, "手机停在系统锁屏"):
            g.prepare_center(phone, Mock())
        phone.call.assert_called_once_with("shell", "dumpsys", "window", "policy")
        phone.input.assert_not_called()

    @patch("gcenter.shortcut_overlay")
    @patch("gcenter.time.sleep")
    def test_shortcut_prompt_closes_both_layers_before_returning_cards(self, _sleep, overlay):
        phone = object.__new__(g.Phone)
        phone.log = Mock()
        phone.activity = Mock(return_value=(g.PKG, g.CENTER))
        phone.input = Mock()
        phone.tree = Mock(return_value=home_tree())
        overlay.side_effect = [("已尝试添加到桌面", (906, 928)), ("快捷方式添加指引", (1009, 1124)), None]
        self.assertIsInstance(phone.page(check_shortcut=True), g.Page)
        self.assertEqual([call.args for call in phone.input.call_args_list],
                         [(g.CENTER, "tap", 906, 928), (g.CENTER, "tap", 1009, 1124)])
        self.assertEqual(phone.tree.call_count, 3)

    @patch("gcenter.time.sleep")
    def test_desktop_entry_overlay_requires_title_and_close_when_tree_is_blocked(self, _sleep):
        import cv2
        import numpy as np

        frame = np.zeros((960, 432), dtype=np.uint8)
        title = cv2.imread(str(g.ROOT / "templates" / "shortcut_entry_header.png"), cv2.IMREAD_GRAYSCALE)
        close = cv2.imread(str(g.ROOT / "templates" / "shortcut_entry_close.png"), cv2.IMREAD_GRAYSCALE)
        blank = cv2.imencode(".png", frame)[1].tobytes()
        frame[527:553, 36:185] = title
        phone = object.__new__(g.Phone)
        phone.log = Mock()
        phone.activity = Mock(return_value=(g.PKG, g.CENTER))
        phone.input = Mock()
        phone.screenshot = Mock(return_value=cv2.imencode(".png", frame)[1].tobytes())
        self.assertIsNone(g.shortcut_overlay(phone))

        frame[478:496, 385:401] = close
        phone.screenshot.side_effect = [cv2.imencode(".png", frame)[1].tobytes(), blank]
        phone.tree = Mock(side_effect=[ET.Element("hierarchy"), home_tree()])
        self.assertIsInstance(phone.page(), g.Page)
        phone.input.assert_called_once_with(g.CENTER, "tap", 393, 487)
        phone.log.assert_called_once_with("center_shortcut_closed", title="桌面入口提示（前往桌面）")

    @patch("gcenter.time.sleep")
    def test_center_page_reuses_unique_focused_window_after_null_root(self, _sleep):
        root = ET.Element("displays")
        display = ET.SubElement(root, "display", {"id": "0"})
        flags = {"type": "TYPE_APPLICATION", "active": "true", "focused": "true"}
        foreign = ET.SubElement(display, "window", {**flags, "type": "TYPE_SYSTEM"})
        tree = home_tree()
        tree[0].set("package", g.PKG)
        next(n for n in tree.iter() if g.label(n) == "玩游戏").set("package", g.PKG)
        foreign.append(tree)
        match = ET.SubElement(display, "window", flags)
        match.append(tree)
        xml = "<?xml version='1.0'?>" + ET.tostring(root, encoding="unicode")
        phone = object.__new__(g.Phone)
        phone.log = Mock()
        phone.activity = Mock(return_value=(g.PKG, g.CENTER))
        phone.call = Mock(side_effect=["ERROR: null root node returned"] * 3 + [xml, xml])

        for _ in range(2):
            self.assertEqual(phone.page().cards["hot"][0].name, "指尖幻影")

        phone.log.assert_called_once_with("center_tree_windows_fallback")
        self.assertEqual(phone.call.call_args_list[-2:],
                         [call("exec-out", "uiautomator", "dump", "--windows", "/dev/tty")] * 2)

        full_xml = "<?xml version='1.0'?>" + ET.tostring(tree, encoding="unicode")
        partial = ET.SubElement(match, "hierarchy")
        web = ET.SubElement(partial, "node", tree[0].attrib)
        web.extend(list(tree[0])[:-1])
        match.remove(tree)
        partial_xml = "<?xml version='1.0'?>" + ET.tostring(root, encoding="unicode")
        phone.call = Mock(side_effect=[partial_xml, full_xml])
        self.assertEqual(phone.page().cards["hot"][0].name, "指尖幻影")
        self.assertEqual(phone.call.call_args_list, [
            call("exec-out", "uiautomator", "dump", "--windows", "/dev/tty"),
            call("exec-out", "uiautomator", "dump", "/dev/tty"),
        ])
        phone.log.assert_called_with("center_tree_windows_incomplete")

        match.set("focused", "false")
        phone.call = Mock(return_value="<?xml version='1.0'?>" + ET.tostring(root, encoding="unicode"))
        with self.assertRaisesRegex(RuntimeError, "未能确认唯一"):
            phone.focused_app_tree(g.CENTER)

    def test_cached_window_read_stops_on_identity_verification(self):
        phone = object.__new__(g.Phone)
        phone._center_windows = True
        phone.focused_app_tree = Mock(side_effect=g.VerificationRequired("身份核实"))
        phone.tree = Mock()
        with self.assertRaises(g.VerificationRequired):
            phone.center_tree()
        phone.tree.assert_not_called()

    @patch("gcenter.time.sleep")
    def test_center_retries_unready_window_then_dismisses_native_prompt(self, _sleep):
        phone = object.__new__(g.Phone)
        phone.activity = Mock(return_value=(g.PKG, g.CENTER))
        phone.log = Mock()
        phone.input = Mock()
        prompt = ET.Element("hierarchy")
        node(prompt, "玩游戏")
        node(prompt, "桌面入口提示")
        node(prompt, "立即领")
        node(prompt, "不需要", bounds="[112,2073][530,2191]")
        unavailable = g.FocusedWindowUnavailable("尚未获得焦点")
        phone.center_tree = Mock(side_effect=[unavailable, prompt, home_tree()])

        self.assertIsInstance(phone.page(), g.Page)
        phone.log.assert_any_call("center_tree_window_retry", attempt=1, reason="尚未获得焦点")
        phone.input.assert_called_once_with(g.CENTER, "tap", 321, 2132)

    @patch("gcenter.time.sleep")
    def test_center_does_not_retry_unready_window_after_foreground_change(self, _sleep):
        phone = object.__new__(g.Phone)
        phone.activity = Mock(side_effect=[(g.PKG, g.CENTER), (g.PKG, g.MAIN)])
        phone.log = Mock()
        phone.input = Mock()
        phone.center_tree = Mock(side_effect=g.FocusedWindowUnavailable("前台已变化"))
        with self.assertRaises(g.FocusedWindowUnavailable):
            phone.page()
        phone.center_tree.assert_called_once()
        phone.input.assert_not_called()

    @patch("gcenter.time.sleep")
    def test_late_badge_recheck_shares_one_fresh_page_and_keeps_ambiguous_names(self, _sleep):
        def page(names):
            return SimpleNamespace(cards={"recommend": [SimpleNamespace(name=name, coins=coins) for name, coins in names]})

        first = page([("寻道大千", 0), ("捕鱼游戏王", 0), ("手心斗地主", 0), ("仍有标识", 0), ("消失", 0)])
        second = page([("寻道大千", 0), ("捕鱼游戏王", 0), ("手心斗地主", 0), ("仍有标识", 0), ("仍有标识", 10)])
        unresolved = dict.fromkeys((card.name for card in first.cards["recommend"]), "still_marked")
        phone = Mock()
        phone.page.return_value = second
        log = Mock()
        self.assertIs(g.recheck_visible_pending(phone, first, "recommend", unresolved, True, log), second)
        phone.page.assert_called_once_with()
        self.assertEqual(set(unresolved), {"仍有标识", "消失"})
        self.assertEqual({call.kwargs["game"] for call in log.call_args_list}, {"寻道大千", "捕鱼游戏王", "手心斗地主"})

    def test_completed_heading_keeps_badge_and_collapsed_editor_replacement(self):
        page = g.Page(home_tree())
        hot, = page.cards["hot"]
        self.assertIn("hot", page.completed)
        self.assertEqual((hot.name, hot.coins, hot.seconds, hot.duration_source),
                         ("指尖幻影", 10, 120, "default"))
        self.assertEqual([(c.name, c.coins) for c in page.cards["editor"]], [("新游戏", 0)])
        self.assertEqual(page.cards["recommend"][0].seconds, 65)

    @patch("gcenter.time.sleep")
    def test_incomplete_xml_and_timeout_retry(self, _sleep):
        phone = object.__new__(g.Phone)
        phone.call = Mock(side_effect=["<?xml version='1.0'?><hierarchy><node></hierarchy>",
                                       subprocess.TimeoutExpired("adb", 22),
                                       "<?xml version='1.0'?><hierarchy></hierarchy>"])
        self.assertEqual(phone.tree().tag, "hierarchy")
        self.assertEqual(phone.call.call_count, 3)

    @patch("gcenter.subprocess.run")
    def test_disconnected_adb_stops_tree_read_without_retry(self, adb_run):
        phone = object.__new__(g.Phone)
        phone.args = ["adb", "-s", "test-device"]
        adb_run.return_value = subprocess.CompletedProcess(
            phone.args, 1, stdout=b"", stderr=b"adb.EXE: device 'test-device' not found"
        )

        with self.assertRaisesRegex(g.AdbDeviceUnavailable, "重新连接并解锁手机"):
            phone.tree()
        adb_run.assert_called_once_with(
            phone.args + ["exec-out", "uiautomator", "dump", "/dev/tty"],
            capture_output=True, timeout=22,
        )

    @patch("gcenter.subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", b""))
    def test_adb_failure_without_stderr_reports_command_and_exit_code(self, _adb_run):
        phone = object.__new__(g.Phone)
        phone.args = ["adb", "-d"]
        with self.assertRaisesRegex(RuntimeError, "ADB shell 失败，退出码 1"):
            phone.call("shell", "dumpsys", "activity", "activities")

    @patch("gcenter.subprocess.run", return_value=subprocess.CompletedProcess([], 1, b"", b"error: closed\r\n"))
    def test_adb_closed_channel_during_timer_probe_reports_disconnect(self, adb_run):
        phone = object.__new__(g.Phone)
        phone.args = ["adb", "-s", "test-device"]
        with self.assertRaisesRegex(g.AdbDeviceUnavailable, "error: closed"):
            phone.activity()
        adb_run.assert_called_once()

    def test_quiet_console_preserves_round_events_in_local_log(self):
        def complete(_args, log, **_kwargs):
            log("run_started")
            log("section_started", section="hot")
            log("open", section="hot", game="方块世界", attempt=2, coins=10)
            log("round_recovered", section="hot", game="方块世界")
            log("ad_redirect_recovered")
            log("game_task_restored", redirect_package="example.redirect", remaining=30.0)
            log("ad_closed", handling_seconds=5.25)
            log("ad_closed", handling_seconds=1.25)
            log("round_timing", verify_seconds=6.1)
            log("confirmed", section="hot", game="方块世界", badge_removed=True)
            log("confirmed", section="hot", game="方块世界", badge_removed=True)
            log("section_checked", section="hot", still_marked=[], unresolved={}, elapsed_seconds=45.0,
                planned_foreground_seconds=41, planned_desktop_seconds=0, scrolls=2)
            log("screenshot", state="completed", file="completed.png")
            log("run_completed", rounds=2)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with (
                patch("gcenter.ROOT", root),
                patch("gcenter.Phone", return_value=Mock()),
                patch("gcenter.run", side_effect=complete),
                patch("sys.argv", ["gcenter.py", "--execute", "--quiet"]),
                patch.dict("sys.modules", msvcrt=SimpleNamespace(locking=Mock(), LK_NBLCK=1)),
                patch("builtins.print") as printer,
            ):
                self.assertEqual(g.main(), 0)
            logfile, = (root / "runs").glob("*.jsonl")
            logged_events = [json.loads(line)["event"] for line in logfile.read_text(encoding="utf-8").splitlines()]

        printed = [json.loads(entry.args[0]) for entry in printer.call_args_list]
        self.assertEqual([entry["event"] for entry in printed], ["run_started", "screenshot", "run_completed"])
        self.assertEqual(logged_events, ["run_started", "section_started", "open", "round_recovered",
                                         "ad_redirect_recovered", "game_task_restored", "ad_closed", "ad_closed",
                                         "round_timing",
                                         "confirmed", "confirmed", "section_checked", "screenshot", "run_completed"])
        completed = printed[-1]
        self.assertEqual(printed[0]["status"], "running")
        self.assertTrue(printed[0]["quiet"])
        self.assertEqual(printed[0]["log_file"], f"runs/{logfile.name}")
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["rounds"], 2)
        self.assertEqual(completed["rounds_opened"], 1)
        self.assertEqual(completed["confirmed_by_section"], {"hot": 1})
        self.assertEqual(completed["confirmed_cards_with_listed_coins"], 1)
        self.assertEqual(completed["confirmed_listed_coins"], 10)
        self.assertEqual(completed["automatic_actions"],
                         {"retry_rounds": 1, "round_recovered": 1,
                          "ad_redirect_recovered": 1, "game_task_restored": 1, "ad_closed": 2})
        self.assertEqual(completed["automatic_actions_by_section"], {"hot": completed["automatic_actions"]})
        self.assertEqual(completed["log_file"], f"runs/{logfile.name}")
        self.assertEqual(completed["completion_screenshot"], "completed.png")
        self.assertEqual(completed["sections_checked"], {"hot": {
            "still_marked": 0, "unresolved": 0, "elapsed_seconds": 45.0, "planned_foreground_seconds": 41,
            "planned_desktop_seconds": 0, "scrolls": 2,
        }})
        self.assertEqual(completed["timing_totals"], {"ad_handling_seconds": 6.5, "reward_verification_seconds": 6.1})
        self.assertEqual(completed["ad_handling_seconds_by_section"], {"hot": 6.5})

    def test_disconnect_records_last_round_without_attempting_screenshot(self):
        phone = Mock()

        def disconnect(_args, log, **_kwargs):
            log("section_started", section="editor")
            log("open", section="editor", game="向方块开炮")
            log("foreground_timer")
            raise g.AdbDeviceUnavailable("设备已断开")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with (
                patch("gcenter.ROOT", root),
                patch("gcenter.Phone", return_value=phone),
                patch("gcenter.run", side_effect=disconnect),
                patch("sys.argv", ["gcenter.py", "--execute", "--quiet"]),
                patch.dict("sys.modules", msvcrt=SimpleNamespace(locking=Mock(), LK_NBLCK=1)),
                patch("builtins.print") as printer,
            ):
                self.assertEqual(g.main(), 2)
            logfile, = (root / "runs").glob("*.jsonl")
            stopped, screenshot = map(json.loads, logfile.read_text(encoding="utf-8").splitlines()[-2:])

        self.assertEqual(stopped["event"], "stopped")
        self.assertEqual(stopped["cause"], "adb_unavailable")
        self.assertEqual(stopped["last_event"], "foreground_timer")
        self.assertEqual(stopped["section"], "editor")
        self.assertEqual(stopped["game"], "向方块开炮")
        self.assertEqual(screenshot["event"], "screenshot_unavailable")
        self.assertEqual([json.loads(entry.args[0]) for entry in printer.call_args_list], [stopped, screenshot])
        phone.screenshot.assert_not_called()

    @patch("gcenter.time.sleep")
    def test_desktop_prompt_dismisses_only_in_execute_mode(self, _sleep):
        phone = object.__new__(g.Phone)
        phone.activity = Mock(return_value=(g.PKG, g.CENTER))
        phone.input = Mock()
        blocked = home_tree()
        node(blocked, "桌面入口提示")
        node(blocked, "立即领", bounds="[560,2100][950,2200]")
        node(blocked, "不需要", bounds="[100,2100][500,2200]")
        phone.tree = Mock(return_value=blocked)
        phone.log = None
        with self.assertRaisesRegex(RuntimeError, "桌面入口提示"):
            phone.page()
        phone.input.assert_not_called()
        phone.log = Mock()
        phone.tree.side_effect = [blocked, home_tree()]
        self.assertIsInstance(phone.page(), g.Page)
        phone.input.assert_called_once_with(g.CENTER, "tap", 300, 2150)
        phone.log.assert_called_once_with("center_prompt_dismissed", title="桌面入口提示")
        hidden = home_tree()
        for text in ("桌面入口提示", "立即领", "不需要"):
            node(hidden, text, bounds="[100,2356][500,2356]")
        phone.tree.side_effect = None
        phone.tree.return_value = hidden
        self.assertIsInstance(phone.page(), g.Page)
        self.assertEqual(phone.input.call_count, 1)

    @patch("gcenter.time.sleep")
    def test_disappearance_from_hot_view_is_inconclusive(self, _sleep):
        page = g.Page(home_tree())
        original = page.cards["hot"].pop()
        phone = Mock(width=1080)
        phone.page.return_value = page
        self.assertEqual(g.badge_result(phone, "hot", original), ("card_not_located", page))
        page.cards["hot"].append(original)
        original.coins = 0
        self.assertEqual(g.badge_result(phone, "hot", original), ("badge_removed", page))

    @patch("gcenter.time.sleep")
    def test_one_transient_clear_does_not_confirm(self, sleep):
        marked = g.Page(home_tree())
        clear = g.Page(home_tree())
        clear.cards["hot"][0].coins = 0
        phone = Mock(width=1080)
        phone.page.side_effect = [marked, marked, clear]
        self.assertEqual(g.badge_result(phone, "hot", marked.cards["hot"][0]), ("unstable_page", clear))
        self.assertEqual([entry.args for entry in sleep.call_args_list], [(.6,), (.6,)])

    @patch("gcenter.time.sleep")
    def test_fresh_cleared_badge_reads_twice_without_fixed_delay(self, sleep):
        first, second = g.Page(home_tree()), g.Page(home_tree())
        original = g.Page(home_tree()).cards["hot"][0]
        first.cards["hot"][0].coins = second.cards["hot"][0].coins = 0
        phone = Mock(width=1080)
        phone.page.side_effect = [first, second]

        self.assertEqual(g.badge_result(phone, "hot", original), ("badge_removed", second))
        self.assertEqual(phone.page.call_count, 2)
        sleep.assert_not_called()

        phone.page.reset_mock()
        phone.page.side_effect = [second]
        self.assertEqual(g.badge_result(phone, "hot", original, initial_page=first), ("badge_removed", second))
        phone.page.assert_called_once_with()
        sleep.assert_called_once_with(.6)

    @patch("gcenter.time.sleep")
    def test_editor_replacement_requires_a_visible_slot(self, sleep):
        page = g.Page(home_tree())
        card = page.cards["editor"][0]
        old = g.Card("旧游戏", 80, 10, card.target, card.area, card.layout)
        phone = Mock(width=1080)
        phone.page.return_value = page
        self.assertEqual(g.badge_result(phone, "editor", old), ("card_not_located", page))
        old.target = card.target = (40, 400, 240, 480)
        self.assertEqual(g.badge_result(phone, "editor", old, page.anchors["editor"]), ("slot_replaced", page))
        self.assertEqual(sleep.call_count, 3)

    @patch("gcenter.return_to_center")
    def test_resume_requires_game_and_center_in_same_task(self, back):
        phone = Mock()
        ad = "com.sigmob.sdk.base.common.PortraitTransparentAdActivity"
        phone.activity.return_value = g.PKG, ad
        def entry(i, cls, task):
            return f"* Hist  #{i}: ActivityRecord{{abc u0 {g.PKG}/{cls} t{task}}}"
        stack = [entry(3, ad, 418), entry(2, g.GAME, 418)]
        phone.call.return_value = "\n".join(stack + [entry(1, g.CENTER, 419)])
        with self.assertRaises(RuntimeError):
            g.prepare_center(phone, Mock())
        back.assert_not_called()
        phone.call.return_value = "\n".join(stack + [entry(1, g.CENTER, 418)])
        self.assertIs(g.prepare_center(phone, Mock()), phone.page.return_value)
        back.assert_called_once_with(phone, g.GAME)

    @patch("gcenter.time.sleep")
    @patch("gcenter.return_to_center")
    @patch("gcenter.activity_history")
    def test_resume_from_taobao_requires_unique_interstitial_game_center_stack(self, history, back, _sleep):
        phone = Mock()
        log = Mock()
        ad = "com.sigmob.sdk.base.common.PortraitTransparentAdActivity"
        chain = [(g.PKG, activity, "299") for activity in (ad, g.GAME, g.CENTER)]
        other_chain = [(owner, activity, "301") for owner, activity, _ in chain]
        phone.activity.return_value = g.TAOBAO_AD
        for incomplete in (chain[:2], chain + other_chain):
            with self.subTest(history=incomplete):
                history.return_value = incomplete
                with self.assertRaisesRegex(RuntimeError, "请打开游戏中心首页"):
                    g.prepare_center(phone, log)
        phone.call.assert_not_called()
        back.assert_not_called()

        history.return_value = chain
        phone.activity.side_effect = [g.TAOBAO_AD, g.TAOBAO_AD, (g.PKG, ad)]
        self.assertIs(g.prepare_center(phone, log), phone.page.return_value)
        phone.call.assert_called_once_with("shell", "am", "task", "focus", "299")
        log.assert_any_call("resume_from_taobao_ad", activity=ad)
        back.assert_called_once_with(phone, g.GAME)
        phone.page.assert_called_once_with(check_shortcut=True)

    @patch("gcenter.time.sleep")
    @patch("gcenter.return_to_center")
    @patch("gcenter.activity_history")
    def test_resume_from_wechat_requires_the_nested_ad_in_one_task(self, history, back, _sleep):
        phone = Mock()
        log = Mock()
        ad = "com.windmill.sdk.widget.InterstitialView_4012001"
        chain = [(g.PKG, activity, "272") for activity in (g.AD_SCREEN, ad, g.GAME, g.CENTER)]
        duplicate = [(owner, activity, "273") for owner, activity, _ in chain]
        phone.activity.return_value = g.WECHAT_AD
        for invalid_history in (chain[1:], chain[:-1], chain + duplicate):
            with self.subTest(stack=invalid_history):
                history.return_value = invalid_history
                with self.assertRaisesRegex(RuntimeError, "请打开游戏中心首页"):
                    g.prepare_center(phone, log)
        phone.call.assert_not_called()
        phone.input.assert_not_called()

        history.side_effect = [chain, chain, chain[1:]]
        phone.activity.side_effect = [g.WECHAT_AD, g.WECHAT_AD, (g.PKG, g.AD_SCREEN),
                                      (g.PKG, ad), (g.PKG, ad)]
        self.assertIs(g.prepare_center(phone, log), phone.page.return_value)
        phone.call.assert_called_once_with("shell", "am", "task", "focus", "272")
        phone.input.assert_called_once_with(g.AD_SCREEN, "keyevent", "KEYCODE_BACK")
        log.assert_any_call("resume_from_wechat_ad", activity=g.AD_SCREEN)
        back.assert_called_once_with(phone, g.GAME)

    @patch("gcenter.time.sleep")
    @patch("gcenter.return_to_center")
    @patch("gcenter.activity_history")
    def test_resume_wechat_link_page_uses_the_original_ad_and_game(self, history, back, _sleep):
        phone = Mock()
        log = Mock()
        ad = g.SIGMOB_TRANSPARENT
        chain = [(g.PKG, act, "324") for act in (g.SIGMOB_LINK_PAGE, ad, g.GAME, g.CENTER)]
        history.side_effect = [chain, chain, chain[1:]]
        phone.activity.side_effect = [g.WECHAT_AD, g.WECHAT_AD, (g.PKG, g.SIGMOB_LINK_PAGE),
                                      (g.PKG, ad), (g.PKG, ad)]

        self.assertIs(g.prepare_center(phone, log), phone.page.return_value)

        phone.call.assert_called_once_with("shell", "am", "task", "focus", "324")
        phone.input.assert_called_once_with(g.SIGMOB_LINK_PAGE, "keyevent", "KEYCODE_BACK")
        back.assert_called_once_with(phone, g.GAME)
        log.assert_any_call("resume_from_wechat_ad", activity=g.SIGMOB_LINK_PAGE)

    @patch("gcenter.time.sleep")
    @patch("gcenter.return_to_center")
    @patch("gcenter.activity_history")
    def test_resume_rechecks_a_just_closed_interstitial_before_returning(self, history, back, sleep):
        phone = Mock()
        phone.activity.return_value = (g.PKG, g.GAME)
        current = [(g.PKG, activity, "406") for activity in (g.GAME, g.CENTER)]
        previous = [(g.PKG, g.SIGMOB_TRANSPARENT, "406"), *current]
        history.side_effect = [previous, current]
        log = Mock()

        self.assertIs(g.prepare_center(phone, log), phone.page.return_value)

        self.assertEqual(history.call_count, 2)
        sleep.assert_called_once_with(.5)
        log.assert_any_call("recovery_stack_recheck", activity=g.GAME, attempt=1)
        back.assert_called_once_with(phone, g.GAME)
        phone.page.assert_called_once_with(check_shortcut=True)

    @patch("gcenter.time.sleep")
    @patch("gcenter.activity_history")
    def test_gdt_ad_landing_backs_out_only_in_the_original_game_stack(self, history, _sleep):
        phone = Mock()
        log = Mock()
        current = g.PKG, g.GDT_AD_PAGE
        interstitial = "com.windmill.sdk.widget.InterstitialView_4012003"
        chain = [(g.PKG, act, "711") for act in (g.GDT_AD_PAGE, interstitial, g.GAME, g.CENTER)]
        history.return_value = chain[:-1]
        self.assertFalse(g.close_interstitial(phone, current, log))
        phone.input.assert_not_called()

        history.return_value = chain
        phone.activity.return_value = (g.PKG, interstitial)
        self.assertTrue(g.close_interstitial(phone, current, log))
        phone.input.assert_called_once_with(g.GDT_AD_PAGE, "keyevent", "KEYCODE_BACK")
        log.assert_called_once_with("ad_web_closed", activity=g.GDT_AD_PAGE)

    def test_sigmob_native_close_requires_exact_clickable_control(self):
        tree = g.ET.Element("hierarchy")
        close = node(tree, kind="android.widget.ImageView", bounds="[823,503][892,572]")
        close.attrib.update({"package": g.PKG, "resource-id": g.PKG + ".dynoparts_tobid:id/sig_ad_close",
                             "clickable": "true"})
        self.assertEqual(g.sigmob_card_close(tree), (857, 537))
        close.set("clickable", "false")
        self.assertIsNone(g.sigmob_card_close(tree))

    @patch("gcenter.time.sleep")
    @patch("gcenter.visual_button", side_effect=[None, (861, 668)])
    def test_windmill_uses_visible_close_text_when_ui_tree_is_missing(self, visual, _sleep):
        phone = Mock()
        ad = g.PKG, "com.windmill.sdk.widget.InterstitialView_4012001"
        phone.activity.side_effect = [ad, ad, ad, ad, (g.PKG, g.GAME)]
        phone.tree.side_effect = RuntimeError("null root node returned")
        phone.focused_app_tree.side_effect = RuntimeError("没有唯一窗口")
        log = Mock()

        self.assertTrue(g.close_interstitial(phone, ad, log))
        visual.assert_called_with(phone, "windmill_card_close_text.png", (318, 250, 371, 285),
                                  binary=True, threshold=.86)
        phone.input.assert_called_once_with(ad[1], "tap", 861, 668)
        log.assert_called_once_with("ad_card_close_tapped", activity=ad[1])

    @patch("gcenter.time.sleep")
    def test_sigmob_native_close_is_recovered_from_focused_window(self, _sleep):
        ad = g.PKG, g.SIGMOB_TRANSPARENT
        phone = Mock()
        phone.activity.side_effect = [ad, ad, (g.PKG, g.GAME)]
        phone.tree.side_effect = RuntimeError("null root node returned")
        tree = ET.Element("hierarchy")
        close = node(tree, kind="android.widget.ImageView", bounds="[823,503][892,572]")
        close.attrib.update({"package": g.PKG, "resource-id": g.PKG + ".dynoparts_tobid:id/sig_ad_close",
                             "clickable": "true"})
        phone.focused_app_tree.return_value = tree

        self.assertTrue(g.close_interstitial(phone, ad))
        phone.focused_app_tree.assert_called_once_with(ad[1])
        phone.input.assert_called_once_with(ad[1], "tap", 857, 537)

    @patch("gcenter.time.sleep")
    @patch("gcenter.visual_button", side_effect=[None, None, (932, 368)])
    def test_sigmob_uses_visible_card_x_after_existing_close_checks(self, visual, _sleep):
        ad = g.PKG, g.SIGMOB_TRANSPARENT
        phone = Mock()
        phone.activity.side_effect = [ad, ad, (g.PKG, g.GAME)]
        phone.tree.return_value = ET.Element("hierarchy")
        log = Mock()

        self.assertTrue(g.close_interstitial(phone, ad, log))
        visual.assert_called_with(phone, "sigmob_card_x.png", (356, 127, 396, 169),
                                  phone.screenshot.return_value, binary=True, threshold=.89)
        phone.input.assert_called_once_with(ad[1], "tap", 932, 368)
        log.assert_called_once_with("ad_card_close_tapped", activity=ad[1])

    def test_ad_time_is_excluded_from_foreground_timer(self):
        clock = Mock()
        elapsed = [0]
        def advance(seconds):
            elapsed[0] += seconds
        clock.monotonic.side_effect = lambda: elapsed[0]
        clock.sleep.side_effect = advance
        game = g.PKG, g.GAME
        ad = g.PKG, "com.windmill.sdk.widget.InterstitialView_4012003"
        phone = Mock()
        phone.activity.side_effect = [game, ad, game, game]
        phone.awake.return_value = True
        def dismiss(*_):
            advance(20)
            return True
        log = Mock()
        timing = {"ad_recovery_seconds": 0}
        with patch("gcenter.time", clock), patch("gcenter.close_interstitial", side_effect=dismiss):
            g.play_seconds(phone, g.GAME, 4, log, timing=timing)
        self.assertEqual(elapsed[0], 26)
        self.assertEqual(timing["ad_recovery_seconds"], 20)
        log.assert_called_once_with("ad_closed", remaining=2, handling_seconds=20)

    @patch("gcenter.time.sleep")
    def test_prepare_center_can_reopen_verified_profile_game_grid(self, _sleep):
        tree = g.ET.Element("hierarchy")
        for title in ("我的", "全部订单", "浏览记录"):
            node(tree, title)
        grid = node(tree, bounds="[23,1788][1057,2224]")
        grid.attrib.update({
            "package": g.PKG, "resource-id": "game-module-6", "clickable": "true",
            "content-desc": "小美餐厅，大额券，天天领现金，小美果园，四季物语，全民种红包，领5元，团团爱消除，游戏中心，美食小镇，全部游戏",
        })
        phone = Mock(width=1080, height=2400)
        phone.tree.return_value = tree
        phone.activity.side_effect = [(g.PKG, g.MAIN), (g.PKG, g.MAIN), (g.PKG, g.CENTER)]

        self.assertIs(g.prepare_center(phone, Mock()), phone.page.return_value)
        phone.input.assert_called_once_with(g.MAIN, "tap", 669, 2078)

        grid.set("resource-id", "")
        grid.set("class", "com.facebook.newarch.react.fabric.selfrender.ui.c")
        self.assertEqual(g.profile_center_point(tree, 1080, 2400), (669, 2078))
        grid.set("class", "android.widget.TextView")
        self.assertIsNone(g.profile_center_point(tree, 1080, 2400))
        grid.set("class", "com.facebook.newarch.react.fabric.selfrender.ui.c")
        grid.set("content-desc", grid.get("content-desc").replace("游戏中心，美食小镇", "美食小镇，游戏中心"))
        self.assertIsNone(g.profile_center_point(tree, 1080, 2400))

    def test_stable_external_activity_restores_game_before_full_transition_wait(self):
        elapsed = 0.0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        game = g.PKG, g.GAME
        redirect = "com.xiaomi.market", "com.xiaomi.market.Main"
        phone = Mock()
        phone.activity.side_effect = [game, redirect, redirect, redirect, game, game]
        phone.awake.return_value = True
        clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=advance)
        log = Mock()

        with (patch("gcenter.time", clock),
              patch("gcenter.game_task_id", return_value="711")):
            g.play_seconds(phone, g.GAME, 4, log)

        phone.call.assert_called_once_with("shell", "am", "task", "focus", "711")
        log.assert_called_once_with("game_task_restored", redirect_package=redirect[0], remaining=2,
                                    ready_early=True)
        self.assertAlmostEqual(elapsed, 7.45)

    def test_foreground_timer_resumes_same_game_after_confirmed_wechat_ad(self):
        elapsed = 0.0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        phone = Mock()
        game = g.PKG, g.GAME
        phone.activity.side_effect = [game, *([g.WECHAT_AD] * 7), game, game]
        phone.awake.return_value = True
        clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=advance)
        log = Mock()
        timing = {"ad_recovery_seconds": 0.0}

        def restore(*_args, **_kwargs):
            advance(11)
            return True

        with (patch("gcenter.time", clock),
              patch("gcenter.restore_external_ad_task", side_effect=restore) as recovery):
            g.play_seconds(phone, g.GAME, 4, log, timing=timing)

        recovery.assert_called_once_with(phone, log, g.WECHAT_AD, expected_game=g.GAME)
        self.assertAlmostEqual(timing["ad_recovery_seconds"], 11)
        self.assertAlmostEqual(elapsed, 22.9)

    def test_foreground_sampling_keeps_time_spent_checking_awake_between_game_samples(self):
        elapsed = 0.0
        samples = []

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        def activity():
            samples.append(elapsed)
            return g.PKG, g.GAME

        def awake():
            advance(.25)
            return True

        phone = Mock()
        phone.activity.side_effect = activity
        phone.awake.side_effect = awake
        clock = SimpleNamespace(monotonic=lambda: elapsed, sleep=advance)
        with patch("gcenter.time", clock):
            g.play_seconds(phone, g.GAME, 5, Mock())
        self.assertEqual(samples, [2, 4.25, 5.25])
        self.assertEqual(elapsed, 5.5)

    @patch("gcenter.time.sleep")
    @patch("gcenter.return_to_center")
    def test_refresh_checks_for_shortcut_overlay_when_reopening_center(self, return_to_center, _sleep):
        phone = Mock()
        phone.activity.return_value = g.PKG, g.MAIN

        self.assertIs(g.refresh_center(phone), phone.page.return_value)
        phone.input.assert_called_once_with(g.CENTER, "keyevent", "KEYCODE_BACK")
        return_to_center.assert_called_once_with(phone, g.GAME)
        phone.page.assert_called_once_with(check_shortcut=True)

    @patch("gcenter.time.sleep")
    def test_ad_closing_in_place_needs_no_task_history(self, _sleep):
        phone = Mock()
        ad = "com.windmill.sdk.widget.InterstitialView_4012001"
        current = (g.PKG, ad)
        phone.activity.side_effect = [current, current, (g.PKG, g.GAME)]
        tree = ET.Element("hierarchy")
        close = node(tree, "关闭", bounds="[828,644][894,689]")
        close.attrib.update({"package": g.PKG, "resource-id": "tobid:id/tobid_interstitial_skip_text"})
        phone.tree.return_value = tree
        self.assertTrue(g.close_interstitial(phone, current))
        phone.input.assert_called_once_with(ad, "tap", 861, 666)
        phone.call.assert_not_called()

    @patch("gcenter.time.sleep")
    def test_ad_close_input_rechecks_foreground_and_skips_stale_button(self, _sleep):
        phone = object.__new__(g.Phone)
        current = g.PKG, g.SIGMOB_TRANSPARENT
        game = g.PKG, g.GAME
        phone.activity = Mock(side_effect=[current, game, game])
        phone.call = Mock()
        tree = ET.Element("hierarchy")
        close = node(tree, "关闭", bounds="[828,644][894,689]")
        close.attrib.update({"package": g.PKG, "resource-id": "tobid:id/tobid_interstitial_skip_text"})
        phone.tree = Mock(return_value=tree)

        self.assertTrue(g.close_interstitial(phone, current))
        phone.call.assert_not_called()
        self.assertEqual(phone.activity.call_count, 3)

    @patch("gcenter.visual_button", side_effect=[None, (985, 102)])
    @patch("gcenter.close_interstitial", return_value=True)
    def test_game_exit_rechecks_interstitial_that_covers_screenshot_button(self, close, visual):
        phone = object.__new__(g.Phone)
        ad = g.PKG, "com.windmill.sdk.widget.InterstitialView_4012003"
        phone.activity = Mock(side_effect=[(g.PKG, g.GAME), ad, ad, (g.PKG, g.CENTER)])
        phone.screenshot = Mock(return_value=b"game")
        phone.call = Mock()
        phone.log = Mock()

        g.return_to_center(phone, g.GAME)

        self.assertEqual(visual.call_count, 2)
        phone.call.assert_not_called()
        close.assert_called_once_with(phone, ad, phone.log)

    @patch("gcenter.visual_button")
    @patch("gcenter.time.sleep")
    def test_sigmob_card_uses_unlabelled_close_in_ad_header(self, _sleep, visual):
        phone = Mock()
        current = g.PKG, g.SIGMOB_TRANSPARENT
        phone.activity.side_effect = [current, current, (g.PKG, g.GAME)]
        tree = ET.Element("hierarchy")
        area = node(tree, kind="android.view.View", bounds="[85,304][995,2155]")
        area.attrib.update({"package": g.PKG, "resource-id": "ad_area"})
        feedback = node(area, "反馈", bounds="[112,335][242,401]")
        close = node(area, bounds="[899,335][965,401]")
        content = node(area, kind="android.view.View")
        marker = node(tree, "广告")
        for item in (feedback, close, content, marker):
            item.set("package", g.PKG)
        phone.tree.return_value = tree
        log = Mock()

        self.assertTrue(g.close_interstitial(phone, current, log))
        phone.input.assert_called_once_with(g.SIGMOB_TRANSPARENT, "tap", 932, 368)
        log.assert_called_once_with("ad_card_close_tapped", activity=g.SIGMOB_TRANSPARENT)
        visual.assert_not_called()
        marker.set("text", "")
        self.assertIsNone(g.sigmob_card_close(tree))

    def test_sigmob_card_ignores_full_panel_text_view_and_requires_unique_close(self):
        tree = ET.Element("hierarchy")
        area = node(tree, kind="android.view.View", bounds="[85,304][995,2155]")
        area.attrib.update({"package": g.PKG, "resource-id": "ad_area"})
        for item in (
            node(area, bounds="[899,335][965,401]"),
            node(area, bounds="[85,304][995,2155]"),
            node(area, "反馈", bounds="[112,335][242,401]"),
            node(area, kind="android.view.View"),
            node(tree, "广告"),
        ):
            item.set("package", g.PKG)

        self.assertEqual(g.sigmob_card_close(tree), (932, 368))
        node(area, bounds="[780,335][846,401]").set("package", g.PKG)
        self.assertIsNone(g.sigmob_card_close(tree))

    @patch("gcenter.visual_button")
    @patch("gcenter.time.sleep")
    def test_ad_redirect_while_reading_tree_restores_original_task(self, _sleep, visual):
        phone = object.__new__(g.Phone)
        phone.call = Mock()
        phone.tree = Mock()
        phone.activity = Mock()
        ad = "com.windmill.sdk.widget.InterstitialView_4012001"
        current = g.PKG, ad
        external = "com.android.browser", "com.android.browser.BrowserActivity"
        phone.call.return_value = f"* Hist #3: ActivityRecord{{abc u0 {g.PKG}/{ad} t548}}"
        tree = ET.Element("hierarchy")
        button = node(tree, "关闭", bounds="[828,644][894,689]")
        button.attrib.update({"package": g.PKG, "resource-id": "tobid:id/tobid_interstitial_skip_text"})
        phone.tree.return_value = tree
        phone.activity.side_effect = [current, external, external, current, current, current, (g.PKG, g.GAME)]
        log = Mock()
        with patch("gcenter.time.monotonic", side_effect=[10.0, 10.25]):
            self.assertTrue(g.close_interstitial(phone, current, log))
        self.assertAlmostEqual(sum(wait.args[0] for wait in _sleep.call_args_list[:2]), .7)
        visual.assert_not_called()
        phone.call.assert_any_call("shell", "am", "task", "focus", "548")
        sent = [call.args for call in phone.call.call_args_list if call.args[:2] == ("shell", "input")]
        self.assertEqual(sent, [("shell", "input", "tap", 861, 666)])
        log.assert_called_once_with("ad_redirect_recovered", activity=ad, redirect_package=external[0], ready_early=False)

    @patch("gcenter.time.sleep")
    @patch("gcenter.activity_history")
    def test_ad_redirect_skips_remaining_settle_wait_after_game_returns(self, history, sleep):
        phone = Mock()
        ad = g.SIGMOB_TRANSPARENT
        game = (g.PKG, g.GAME)
        external = ("com.taobao.taobao", "com.taobao.tao.TBMainActivity")
        phone.activity.side_effect = [external, game, game]
        history.return_value = [(g.PKG, ad, "42")]
        log = Mock()

        self.assertTrue(g.close_interstitial(phone, (g.PKG, ad), log))

        phone.call.assert_called_once_with("shell", "am", "task", "focus", "42")
        sleep.assert_called_once_with(.25)
        phone.tree.assert_not_called()
        log.assert_called_once_with("ad_redirect_recovered", activity=ad, redirect_package=external[0], ready_early=True)

    @patch("gcenter.time.sleep")
    @patch("gcenter.close_interstitial", return_value=True)
    def test_game_launch_closes_interstitial_before_starting_timer(self, close, _sleep):
        phone = Mock()
        ad = g.PKG, "com.sigmob.sdk.base.common.PortraitTransparentAdActivity"
        phone.activity.side_effect = [ad, (g.PKG, g.GAME)]
        self.assertEqual(g.wait_game(phone), g.GAME)
        close.assert_called_once_with(phone, ad, phone.log)

    @patch("gcenter.time.sleep")
    @patch("gcenter.visual_button", return_value=(989, 560))
    def test_windmill_download_sheet_uses_its_close_icon(self, visual, _sleep):
        phone = Mock()
        current = g.PKG, "com.windmill.sdk.widget.InterstitialView_4012003"
        phone.call.return_value = ""
        tree = ET.Element("hierarchy")
        for text in ("应用大小", "立即下载", "隐私政策"):
            node(tree, text).set("package", g.PKG)
        phone.tree.return_value = tree
        phone.activity.side_effect = [current, current, current, (g.PKG, g.GAME)]
        self.assertTrue(g.close_interstitial(phone, current))
        visual.assert_called_once_with(phone, "windmill_download_close.png", (360, 140, 432, 375))
        phone.input.assert_called_once_with(current[1], "tap", 989, 560)

    @patch("gcenter.time.sleep")
    def test_early_return_to_meituan_home_reopens_game_center(self, _sleep):
        phone = Mock()
        phone.activity.side_effect = [(g.PKG, g.MAIN)] * 8 + [(g.PKG, g.CENTER)]
        tree = ET.Element("hierarchy")
        node(tree, "游戏中心", bounds="[241,266][331,297]")
        node(tree, "游戏中心", bounds="[600,1900][730,2150]").set("clickable", "true")
        phone.tree.return_value = tree
        log = Mock()
        g.play_seconds(phone, g.GAME, 122, log)
        log.assert_called_once_with("game_returned_early", activity=g.MAIN, remaining=122)
        g.return_to_center(phone, g.GAME)
        phone.input.assert_called_once_with(g.MAIN, "tap", 665, 2025)

    @patch("gcenter.time.sleep")
    def test_ad_web_return_requires_game_and_center_below_ad(self, _sleep):
        phone = Mock()
        ad = "com.windmill.sdk.widget.InterstitialView_4012003"
        current = g.PKG, g.AD_WEB
        stack = [g.AD_WEB, ad, g.GAME]
        def history(activities):
            return "\n".join(f"* Hist #{4-i}: ActivityRecord{{abc u0 {g.PKG}/{act} t597}}"
                             for i, act in enumerate(activities))
        phone.call.return_value = history(stack + [g.MAIN])
        self.assertFalse(g.back_from_ad_web(phone))
        phone.input.assert_not_called()
        phone.call.return_value = history(stack + [g.CENTER, g.MAIN])
        phone.activity.return_value = g.PKG, ad
        self.assertTrue(g.close_interstitial(phone, current))
        phone.input.assert_called_once_with(g.AD_WEB, "keyevent", "KEYCODE_BACK")

    @patch("gcenter.time.sleep")
    @patch("gcenter.activity_history")
    def test_sigmob_full_screen_ad_can_return_to_original_interstitial(self, history, _sleep):
        phone = Mock()
        ad = "com.windmill.sdk.widget.InterstitialView_4012001"
        current = (g.PKG, g.AD_SCREEN)
        history.return_value = [(g.PKG, activity, "1067") for activity in (g.AD_SCREEN, ad, g.GAME, g.CENTER)]
        phone.activity.return_value = (g.PKG, ad)
        self.assertTrue(g.close_interstitial(phone, current))
        phone.input.assert_called_once_with(g.AD_SCREEN, "keyevent", "KEYCODE_BACK")
        phone.tree.assert_not_called()

    @patch("gcenter.time.sleep")
    @patch("gcenter.activity_history")
    def test_ad_web_uses_native_close_if_system_back_keeps_webview(self, history, _sleep):
        phone = Mock(width=1080, height=2400)
        ad = "com.windmill.sdk.widget.InterstitialView_4012003"
        current = (g.PKG, g.AD_WEB)
        history.return_value = [(g.PKG, activity, "1") for activity in (g.AD_WEB, ad, g.GAME, g.CENTER)]
        phone.activity.side_effect = [current, (g.PKG, ad)]
        tree = ET.Element("hierarchy")
        close = node(tree, "", bounds="[105,104][232,236]")
        close.attrib.update({"package": g.PKG, "clickable": "true", "resource-id": g.PKG + ":id/button_lr",
                             "content-desc": "关闭按钮"})
        phone.tree.return_value = tree
        log = Mock()
        self.assertTrue(g.back_from_ad_web(phone, log))
        self.assertEqual([c.args for c in phone.input.call_args_list],
                         [(g.AD_WEB, "keyevent", "KEYCODE_BACK"), (g.AD_WEB, "tap", 168, 170)])
        log.assert_any_call("ad_web_toolbar_tapped", control="关闭按钮")

    @patch("gcenter.time.sleep")
    @patch("gcenter.time.monotonic", side_effect=[10.0, 10.5, 11.5])
    def test_game_return_keeps_settle_time_when_center_is_not_ready(self, _clock, sleep):
        phone = Mock()
        phone.activity.return_value = g.PKG, g.GAME

        self.assertFalse(g.wait_for_center_after_return(phone))

        self.assertEqual([call.args for call in sleep.call_args_list], [(.4,), (1.0,)])
        phone.activity.assert_called_once_with()
        phone.log.assert_called_once_with("game_return_probe", ready_early=False, elapsed_seconds=1.5)

    @patch("gcenter.time.sleep")
    @patch("gcenter.visual_button", side_effect=[None, (990, 102)])
    def test_game_return_proceeds_as_soon_as_center_is_ready(self, _visual, sleep):
        phone = Mock()
        phone.activity.side_effect = [(g.PKG, g.GAME), (g.PKG, g.CENTER)]

        g.return_to_center(phone, g.GAME)

        phone.input.assert_called_once_with(g.GAME, "tap", 990, 102)
        sleep.assert_called_once_with(.4)
        phone.tree.assert_not_called()
        phone.log.assert_called_once_with("game_return_probe", ready_early=True, elapsed_seconds=ANY)

    @patch("gcenter.time.sleep")
    @patch("gcenter.visual_button", return_value=None)
    def test_game_return_taps_the_landscape_native_control(self, _visual, _sleep):
        phone = Mock()
        game = (g.PKG, g.GAME)
        phone.activity.side_effect = [game, game, (g.PKG, g.CENTER)]
        tree = ET.Element("hierarchy")
        node(tree, "返回", bounds="[2245,58][2372,146]").attrib.update(
            {"package": g.PKG, "clickable": "true", "resource-id": g.PKG + ":id/n3f"})
        node(tree, "返回", bounds="[1000,50][1120,220]").attrib.update(
            {"package": g.PKG, "clickable": "true", "resource-id": g.PKG + ":id/other"})
        phone.tree.return_value = tree

        g.return_to_center(phone, g.GAME)

        phone.input.assert_called_once_with(g.GAME, "tap", 2308, 102)
        phone.log.assert_any_call("native_game_return", activity=g.GAME, resource_id=g.PKG + ":id/n3f")

    @patch("gcenter.time.sleep")
    @patch("gcenter.activity_history")
    @patch("gcenter.visual_button")
    def test_single_button_updates_can_return_from_restarted_game(self, visual, history, _sleep):
        game, updated = (g.PKG, g.GAME), (g.PKG, g.GAME + "1")
        dialogs = (("新版本已经准备好，是否重启应用？", "确认"), ("新版本已经准备好", "立即重启"))
        for message, button in dialogs:
            with self.subTest(button=button):
                phone = Mock()
                phone.activity.side_effect = [game, updated, updated, (g.PKG, g.CENTER)]
                history.side_effect = [[(*game, "1"), (g.PKG, g.CENTER, "1")],
                                       [(*updated, "1"), (g.PKG, g.CENTER, "1")]]
                visual.side_effect = [(1, 1), (990, 102)]
                tree = ET.Element("hierarchy")
                for name, bounds in (("更新提示", "[140,994][940,1113]"),
                                     (message, "[140,1113][940,1268]"),
                                     (button, "[140,1269][940,1406]")):
                    node(tree, name, bounds=bounds).set("package", g.PKG)
                phone.tree.return_value = tree
                g.return_to_center(phone, g.GAME)
                self.assertEqual([c.args for c in phone.input.call_args_list],
                                 [(g.GAME, "tap", 540, 1337), (updated[1], "tap", 990, 102)])
                phone.log.assert_any_call("game_update_dismissed", activity=g.GAME, control=button)

    @patch("gcenter.time.sleep")
    @patch("gcenter.activity_history")
    @patch("gcenter.visual_button")
    def test_reappearing_update_can_restart_once_after_cancel(self, visual, history, _sleep):
        phone = Mock()
        game, updated = (g.PKG, g.GAME), (g.PKG, g.GAME + "1")
        phone.activity.side_effect = [game, game, updated, updated, (g.PKG, g.CENTER)]
        history.side_effect = [[(*game, "1"), (g.PKG, g.CENTER, "1")],
                               [(*updated, "1"), (g.PKG, g.CENTER, "1")]]
        visual.side_effect = [(1, 1), (990, 102)]
        tree = ET.Element("hierarchy")
        for text, bounds in (
            ("更新提示", "[400,1000][600,1100]"),
            ("新版本已经准备好，是否重启应用？", "[160,1150][910,1200]"),
            ("取消", "[140,1269][539,1406]"),
            ("确认", "[540,1269][940,1406]"),
        ):
            node(tree, text, bounds=bounds).set("package", g.PKG)
        phone.tree.return_value = tree
        g.return_to_center(phone, g.GAME)
        self.assertEqual([c.args for c in phone.input.call_args_list],
                         [(g.GAME, "tap", 339, 1337), (g.GAME, "tap", 740, 1337),
                          (updated[1], "tap", 990, 102)])

    @patch("gcenter.visual_button", return_value=None)
    @patch("gcenter.time.sleep")
    def test_game_exit_reads_update_cancel_from_focused_window(self, _sleep, _visual):
        game = g.PKG, g.GAME
        phone = Mock()
        phone.activity.side_effect = [game, game, (g.PKG, g.CENTER)]
        phone.tree.side_effect = RuntimeError("null root node returned")
        tree = ET.Element("hierarchy")
        for text in ("更新提示", "新版本已经准备好，是否重启应用？", "取消"):
            node(tree, text).set("package", g.PKG)
        phone.focused_app_tree.return_value = tree

        g.return_to_center(phone, g.GAME)

        phone.focused_app_tree.assert_called_once_with(g.GAME)
        phone.input.assert_called_once_with(g.GAME, "tap", 140, 440)
        phone.log.assert_called_once_with("game_update_dismissed", activity=g.GAME, control="取消")

    @patch("gcenter.time.sleep")
    def test_restore_game_requires_center_directly_below_game_in_same_task(self, _sleep):
        phone = Mock()
        phone.activity.return_value = g.PKG, g.GAME
        game = f"* Hist #2: ActivityRecord{{abc u0 {g.PKG}/{g.GAME} t711}}"
        center = f"* Hist #1: ActivityRecord{{def u0 {g.PKG}/{g.CENTER} t710}}"
        phone.call.return_value = f"{game}\n{center}"
        self.assertFalse(g.restore_game_task(phone, g.GAME))
        self.assertEqual(phone.call.call_count, 1)
        phone.call.return_value = f"{game}\n{center.replace('t710', 't711')}"
        self.assertTrue(g.restore_game_task(phone, g.GAME))
        phone.call.assert_called_with("shell", "am", "task", "focus", "711")
        phone.call.reset_mock()
        self.assertFalse(g.restore_game_task(phone, g.GAME, expected_foreground=("foreign", "Foreign")))
        phone.call.assert_called_once_with("shell", "dumpsys", "activity", "activities")

    def test_desktop_wait_checks_launcher_and_restores_same_task(self):
        phone = Mock()
        launcher = ("com.miui.home", "com.miui.home.launcher.Launcher")
        phone.call.return_value = "priority=0\ncom.miui.home/.launcher.Launcher\n"
        phone.activity.return_value = launcher
        clock = Mock()
        elapsed = [0]

        def advance(seconds):
            elapsed[0] += seconds

        clock.monotonic.side_effect = lambda: elapsed[0]
        clock.sleep.side_effect = advance
        log = Mock()
        with (
            patch("gcenter.time", clock),
            patch("gcenter.game_task_id", return_value="711"),
            patch("gcenter.wait_game", return_value=g.GAME),
        ):
            self.assertTrue(g.desktop_wait(phone, g.GAME, 121, log))
        self.assertEqual(elapsed[0], 121)
        phone.input.assert_called_once_with(g.GAME, "keyevent", "KEYCODE_HOME")
        phone.call.assert_called_with("shell", "am", "task", "focus", "711")
        log.assert_any_call("desktop_timer_finished", seconds=121, waited_seconds=121, activity=g.GAME)

    def test_desktop_wait_does_not_focus_a_replaced_task(self):
        phone = Mock()
        phone.call.return_value = "com.miui.home/.launcher.Launcher"
        phone.activity.return_value = "com.miui.home", "com.miui.home.launcher.Launcher"
        with (
            patch("gcenter.game_task_id", side_effect=["711", "712"]),
            patch("gcenter.time.monotonic", side_effect=[0, 0, 1, 1]),
            patch("gcenter.time.sleep"),
        ):
            with self.assertRaisesRegex(g.GameTransitionError, "原游戏任务"):
                g.desktop_wait(phone, g.GAME, 1, Mock())
        self.assertEqual(phone.call.call_count, 1)

    def test_desktop_mode_retries_a_still_marked_card_in_foreground(self):
        marked = g.Page(home_tree())
        clear = g.Page(home_tree())
        clear.cards["recommend"][0].coins = 0
        phone = Mock(width=1080)
        args = SimpleNamespace(serial=None, section="recommend", limit=0, execute=True, timing="desktop")
        events = []
        with (
            patch("gcenter.prepare_center", return_value=marked),
            patch("gcenter.first_screen", side_effect=[marked, clear]),
            patch("gcenter.wait_game", return_value=g.GAME),
            patch("gcenter.desktop_wait", return_value=True) as desktop,
            patch("gcenter.play_seconds") as play,
            patch("gcenter.return_to_center"),
            patch("gcenter.badge_result", side_effect=[("still_marked", marked), ("badge_removed", clear)]),
            patch("gcenter.refresh_center", return_value=marked),
            patch("gcenter.random.randint", return_value=2),
        ):
            g.run(args, lambda event, **fields: events.append((event, fields)), phone=phone)
        desktop.assert_called_once()
        self.assertEqual(desktop.call_args.args[2], 66)
        play.assert_called_once()
        self.assertEqual(play.call_args.args[2], 67)
        checked = next(fields for event, fields in events if event == "section_checked")
        self.assertEqual(checked["planned_desktop_seconds"], 66)
        self.assertEqual(checked["planned_foreground_seconds"], 67)
        self.assertEqual(checked["unresolved"], {})

    @patch("gcenter.time.sleep")
    @patch("gcenter.Phone")
    def test_full_run_with_no_badges_returns_to_first_screen(self, phone_cls, _sleep):
        page = g.Page(home_tree())
        for cards in page.cards.values():
            for card in cards:
                card.coins = 0
        phone = phone_cls.return_value
        phone.width, phone.height = 1080, 2400
        phone.activity.return_value = g.PKG, g.CENTER
        phone.page.return_value = page
        args = SimpleNamespace(serial=None, section="all", limit=0, execute=True)
        events = []
        g.run(args, lambda event, **fields: events.append((event, fields)))
        scans = [fields for event, fields in events if event == "section_checked"]
        self.assertEqual([s["section"] for s in scans], list(g.HEADERS))
        self.assertEqual(scans[-1]["scrolls"], 2)
        self.assertEqual(events[-1], ("run_completed", {"sections": list(g.HEADERS), "rounds": 0,
                                                        "elapsed_seconds": ANY}))
        self.assertTrue(all(scan["elapsed_seconds"] >= 0 for scan in scans))
        self.assertGreaterEqual(events[-1][1]["elapsed_seconds"], 0)
        last = phone.input.call_args.args
        self.assertEqual(last[:2], (g.CENTER, "swipe"))
        self.assertLess(last[3], last[5])

    @patch("gcenter.time.sleep")
    def test_return_to_first_screen_uses_fast_swipe_only_away_from_recommend(self, sleep):
        tail, first = g.Page(home_tree()), g.Page(home_tree())
        tail.anchors["recommend"] = (0, 0, 0, 0)
        first.anchors["recommend"] = (40, 400, 240, 480)
        phone = Mock(width=1080, height=2400)
        phone.page.side_effect = [first, first]

        self.assertIs(g.first_screen(phone, tail), first)
        self.assertEqual([c.args[-1] for c in phone.input.call_args_list], [150, 230])
        self.assertEqual(phone.page.call_count, 2)
        sleep.assert_called_once_with(.5)
        phone.log.assert_called_once_with("first_screen_reached", swipes=2, fast_swipes=1, elapsed_seconds=ANY)

    @patch("gcenter.time.sleep")
    @patch("gcenter.return_to_center")
    @patch("gcenter.play_seconds")
    @patch("gcenter.wait_game", return_value=g.GAME)
    @patch("gcenter.first_screen")
    @patch("gcenter.prepare_center")
    @patch("gcenter.refresh_center", return_value=None)
    @patch("gcenter.Phone")
    def test_unconfirmed_hot_card_survives_pagination(self, phone_cls, *_mocks):
        marked = g.Page(home_tree())
        later = g.Page(home_tree())
        later.cards["hot"][0].name = "另一款游戏"
        later.cards["hot"][0].coins = 0
        phone = phone_cls.return_value
        phone.width, phone.height = 1080, 2400
        phone.page.side_effect = [marked]*8 + [later]*3
        args = SimpleNamespace(serial=None, section="hot", limit=0, execute=True)
        events = []
        with self.assertRaisesRegex(RuntimeError, "指尖幻影"):
            g.run(args, lambda event, **fields: events.append((event, fields)))
        check = next(fields for event, fields in events if event == "section_checked")
        self.assertEqual(check["unresolved"], {"指尖幻影": "still_marked"})
        self.assertEqual(events[-1][0], "pending_recheck_skipped")

    @patch("gcenter.time.sleep")
    @patch("gcenter.badge_result")
    @patch("gcenter.return_to_center")
    @patch("gcenter.play_seconds")
    @patch("gcenter.wait_game", return_value=g.GAME)
    @patch("gcenter.first_screen")
    @patch("gcenter.prepare_center")
    @patch("gcenter.Phone")
    def test_retry_sweep_finds_card_hidden_by_pagination(self, phone_cls, _prepare, first_screen,
                                                        _wait, _play, _back, badge_result, _sleep):
        marked = g.Page(home_tree())
        later = g.Page(home_tree())
        later.cards["hot"][0].name = "另一款游戏"
        later.cards["hot"][0].coins = 0
        clear = g.Page(home_tree())
        clear.cards["hot"][0].coins = 0
        phone = phone_cls.return_value
        phone.width, phone.height = 1080, 2400
        first_screen.side_effect = [marked, marked, clear]
        badge_result.side_effect = [("card_not_located", later), ("badge_removed", clear)]
        phone.page.side_effect = [later]*2 + [clear]*2
        args = SimpleNamespace(serial=None, section="hot", limit=0, execute=True)
        events = []
        g.run(args, lambda event, **fields: events.append((event, fields)))
        self.assertEqual([f["attempt"] for e, f in events if e == "open"], [1, 2])
        self.assertIn(("hot_retry_scan", {"games": ["指尖幻影"]}), events)
        self.assertEqual(first_screen.call_count, 3)
        self.assertEqual(events[-1], ("run_completed", {"sections": ["hot"], "rounds": 2,
                                                        "elapsed_seconds": ANY}))

    @patch("gcenter.time.sleep")
    @patch("gcenter.return_to_center")
    @patch("gcenter.play_seconds")
    @patch("gcenter.wait_game")
    @patch("gcenter.first_screen")
    @patch("gcenter.prepare_center")
    @patch("gcenter.refresh_center")
    @patch("gcenter.Phone")
    def test_interrupted_round_rechecks_and_retries_in_same_run(
            self, phone_cls, refresh, prepare, first_screen, wait_game, play, _back, _sleep):
        marked = g.Page(home_tree())
        clear = g.Page(home_tree())
        clear.cards["recommend"][0].coins = 0
        phone = phone_cls.return_value
        phone.width = 1080
        phone.activity.return_value = g.PKG, g.CENTER
        prepare.return_value = marked
        refresh.return_value = marked
        first_screen.side_effect = [marked, clear]
        wait_game.side_effect = [g.GameTransitionError("启动超时"), g.GAME]
        phone.page.side_effect = [marked, marked, clear, clear]
        args = SimpleNamespace(serial=None, section="recommend", limit=0, execute=True)
        events = []
        diagnostic = Mock()
        g.run(args, lambda event, **fields: events.append((event, fields)), diagnostic=diagnostic)
        self.assertEqual(prepare.call_count, 2)
        self.assertEqual(diagnostic.call_args_list, [call(phone, "round_interrupted"), call(phone, "completed")])
        self.assertEqual(phone.page.call_count, 4)
        self.assertEqual(play.call_count, 1)
        self.assertEqual([fields["attempt"] for event, fields in events if event == "open"], [1, 2])
        self.assertIn("round_recovered", [event for event, _ in events])
        self.assertEqual(events[-1], ("run_completed", {"sections": ["recommend"], "rounds": 2,
                                                        "elapsed_seconds": ANY}))

    def test_diagnostic_saves_png_and_reports_capture_failure(self):
        phone = Mock()
        png = b"\x89PNG\r\n\x1a\n"
        phone.screenshot.side_effect = [png, subprocess.TimeoutExpired("adb", 12)]
        log = Mock()
        with tempfile.TemporaryDirectory() as tmp:
            logfile = Path(tmp) / "run.jsonl"
            g.save_diagnostic(phone, logfile, "round_interrupted", 1, log)
            g.save_diagnostic(phone, logfile, "stopped", 2, log)
            self.assertEqual((Path(tmp) / "run-001-round_interrupted.png").read_bytes(), png)
            self.assertFalse((Path(tmp) / "run-002-stopped.png").exists())
        log.assert_any_call("screenshot", state="round_interrupted", file="run-001-round_interrupted.png")
        log.assert_any_call("screenshot_unavailable", state="stopped", reason=ANY)

    def test_refresh_clears_stale_badge_without_repeating_known_45_second_timer(self):
        tree = home_tree()
        title = next(n for n in tree.iter() if g.label(n) == "小编精选")
        editor = next(n for n in tree.iter() if title in list(n))
        editor.insert(1, ET.Element("node", text="玩指定游戏 45 秒可得"))
        initial = g.Page(tree)
        # The section hint is gone during play, but it was read on the first page.
        marked = g.Page(home_tree())
        marked.cards["editor"] = [g.Card("旧游戏", 80, 10, (40, 400, 240, 480),
                                          (40, 400, 240, 480), "compact", "default")]
        clear = g.Page(home_tree())
        clear.cards["editor"] = [g.Card("旧游戏", 0, 0, (40, 400, 240, 480),
                                         (40, 400, 240, 480), "compact")]
        phone = Mock(width=1080)
        phone.page.side_effect = [marked]*3 + [clear]
        args = SimpleNamespace(serial=None, section="editor", limit=0, execute=True)
        events = []
        with (
            patch("gcenter.Phone", return_value=phone),
            patch("gcenter.prepare_center", return_value=initial),
            patch("gcenter.first_screen", side_effect=[marked, clear]),
            patch("gcenter.wait_game", return_value=g.GAME),
            patch("gcenter.play_seconds") as play,
            patch("gcenter.return_to_center"),
            patch("gcenter.refresh_center", return_value=clear) as refresh,
            patch("gcenter.random.randint", return_value=1),
            patch("gcenter.time.sleep"),
        ):
            g.run(args, lambda event, **fields: events.append((event, fields)))
        opens = [fields for event, fields in events if event == "open"]
        self.assertEqual([(f["seconds"], f["duration_source"]) for f in opens], [(45, "previous_section")])
        play.assert_called_once()
        self.assertEqual(play.call_args.args[2], 46)
        refresh.assert_called_once_with(phone)
        summary = next(fields for event, fields in events if event == "section_checked")
        self.assertEqual(summary["planned_foreground_seconds"], 46)
        self.assertEqual(summary["unresolved"], {})

    def test_missing_editor_card_is_resolved_by_focused_recheck_in_same_run(self):
        marked = g.Page(home_tree())
        reopened = g.Page(home_tree())
        bounds = (40, 400, 240, 480)
        marked.cards["editor"] = [g.Card("鲜果消消", 80, 10, bounds, bounds, "compact")]
        reopened.cards["editor"] = [g.Card("新游戏", 80, 0, bounds, bounds, "compact")]
        for page in (marked, reopened):
            page.cards["recommend"][0].coins = 0
            page.cards["hot"][0].coins = 0
        phone = Mock(width=1080, height=2400)
        phone.page.side_effect = [marked]*3 + [reopened]*3
        args = SimpleNamespace(serial=None, section="all", limit=0, execute=True)
        events = []
        with (
            patch("gcenter.Phone", return_value=phone),
            patch("gcenter.prepare_center", return_value=marked),
            patch("gcenter.first_screen", side_effect=[marked, reopened]),
            patch("gcenter.wait_game", return_value=g.GAME),
            patch("gcenter.play_seconds") as play,
            patch("gcenter.return_to_center"),
            patch("gcenter.refresh_center", return_value=reopened) as refresh,
            patch("gcenter.time.sleep"),
        ):
            g.run(args, lambda event, **fields: events.append((event, fields)))
        checks = [fields for event, fields in events if event == "pending_section_checked"]
        self.assertEqual(checks, [{"section": "editor", "still_marked": [], "unresolved": []}])
        play.assert_called_once()
        self.assertEqual(refresh.call_count, 2)
        self.assertEqual(events[-1][0], "run_completed")

    def test_two_center_launch_timeouts_refresh_before_opening_next_card(self):
        def page_with_coins(coins):
            page = g.Page(home_tree())
            bounds = (40, 400, 240, 480)
            page.cards["recommend"] = [g.Card(name, 60, amount, bounds, bounds, "recommend")
                                       for name, amount in zip(("第一张", "第二张", "第三张"), coins)]
            return page

        marked = page_with_coins((10, 10, 10))
        reopened = page_with_coins((0, 0, 10))
        cleared = page_with_coins((0, 0, 0))
        phone = Mock(width=1080, height=2400)
        phone.page.return_value = reopened
        args = SimpleNamespace(serial=None, section="recommend", limit=3, execute=True)
        wait_results = [g.GameCenterLaunchTimeout(), g.GameCenterLaunchTimeout(), g.GAME]
        badges = [("still_marked", marked), ("still_marked", marked), ("badge_removed", cleared)]
        events = []
        with (
            patch("gcenter.prepare_center", return_value=marked),
            patch("gcenter.first_screen", return_value=marked),
            patch("gcenter.refresh_center", return_value=reopened) as refresh,
            patch("gcenter.wait_game", side_effect=wait_results),
            patch("gcenter.badge_result", side_effect=badges),
            patch("gcenter.play_seconds") as play,
            patch("gcenter.return_to_center"),
            patch("gcenter.time.sleep"),
        ):
            g.run(args, lambda event, **fields: events.append((event, fields)), phone=phone)
        refresh.assert_called_once_with(phone)
        play.assert_called_once()
        trace = [fields["game"] if event == "open" else event for event, fields in events
                 if event in ("open", "launch_recovery_refresh")]
        self.assertEqual(trace, ["第一张", "第二张", "launch_recovery_refresh", "第三张"])
        self.assertEqual(events[-1][0], "limit_reached")

    def test_stationary_clipped_editor_card_refreshes_after_two_reveals(self):
        clipped = g.Page(home_tree())
        reopened = g.Page(home_tree())
        edge = (1061, 1149, 1080, 1204)
        visible = (40, 400, 240, 480)
        clipped.cards["editor"] = [g.Card("春秋玄奇", 80, 10, edge, edge, "compact")]
        reopened.cards["editor"] = [g.Card("春秋玄奇", 80, 10, visible, visible, "compact")]
        cleared = g.Page(home_tree())
        cleared.cards["editor"] = [g.Card("春秋玄奇", 80, 0, visible, visible, "compact")]
        phone = Mock(width=1080, height=2400)
        phone.page.return_value = clipped
        args = SimpleNamespace(serial=None, section="editor", limit=1, execute=True)
        log = Mock()
        with (
            patch("gcenter.prepare_center", return_value=clipped),
            patch("gcenter.first_screen", return_value=clipped),
            patch("gcenter.refresh_center", return_value=reopened) as refresh,
            patch("gcenter.wait_game", return_value=g.GAME),
            patch("gcenter.badge_result", return_value=("badge_removed", cleared)),
            patch("gcenter.play_seconds") as play,
            patch("gcenter.return_to_center"),
        ):
            g.run(args, log, phone=phone)
        self.assertEqual(phone.reveal.call_count, 2)
        refresh.assert_called_once_with(phone)
        phone.input.assert_called_once_with(g.CENTER, "tap", 140, 440)
        play.assert_called_once()
        log.assert_any_call("reveal_refresh", section="editor", game="春秋玄奇", reopened=True)

    @patch("gcenter.time.sleep")
    @patch("gcenter.refresh_center")
    def test_focused_hot_recheck_keeps_missing_card_unresolved(self, refresh, _sleep):
        page = g.Page(home_tree())
        page.cards["hot"][0].coins = 0
        phone = Mock(width=1080, height=2400)
        phone.page.return_value = page
        refresh.return_value = page
        pending = {("hot", "翻页后不见的旧卡")}
        remaining, _ = g.recheck_pending(phone, pending, Mock())
        self.assertEqual(remaining, pending)
        self.assertEqual(phone.input.call_count, 2)

    @patch("gcenter.time.sleep")
    @patch("gcenter.refresh_center")
    def test_focused_hot_recheck_logs_card_confirmed_in_both_reads(self, refresh, _sleep):
        page = g.Page(home_tree())
        card = page.cards["hot"][0]
        card.coins = 0
        phone = Mock(width=1080, height=2400)
        phone.page.return_value = page
        refresh.return_value = page
        log = Mock()

        remaining, _ = g.recheck_pending(phone, {("hot", card.name)}, log)
        self.assertFalse(remaining)
        log.assert_any_call("confirmed", section="hot", game=card.name,
                            evidence="later_badge_removed", badge_removed=True)


if __name__ == "__main__":
    unittest.main()
