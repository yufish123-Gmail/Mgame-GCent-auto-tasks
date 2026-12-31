"""Drive visible Game Center controls on an authorized Android phone."""
import argparse
from collections import Counter
from dataclasses import dataclass
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET

PKG = "com.sankuai.meituan"
CENTER = "com.sankuai.titans.adapter.mtapp.KNBWebViewActivity"
GAME = "com.meituan.android.mgc.container.MGCGameActivity"
MAIN = "com.meituan.android.pt.homepage.activity.MainActivity"
AD_WEB = "com.sankuai.waimai.business.knb.WMMultiWebViewActivity"
AD_SCREEN = "com.sigmob.sdk.base.common.PortraitAdActivity"
SIGMOB_LINK_PAGE = "com.sigmob.sdk.base.common.AdActivity"
SIGMOB_TRANSPARENT = "com.sigmob.sdk.base.common.PortraitTransparentAdActivity"
AD_TAKEOUT = "com.sankuai.waimai.business.knb.TakeoutKNBWebActivity"
AD_MINIAPP = "com.meituan.msc.modules.container.MSCActivity"
TAOBAO_AD = ("com.taobao.taobao", "com.taobao.themis.container.app.TMSActivity")
WECHAT_AD = ("com.tencent.mm", "com.tencent.mm.plugin.webview.ui.tools.CustomSchemeEntryMMWebViewUI")
WEB_AD_PAGES = {AD_WEB, AD_TAKEOUT}
SIGMOB_AD_PAGES = {AD_SCREEN, SIGMOB_LINK_PAGE}
GDT_AD_PAGE = "com.qq.e.ads.ADActivity"
AD_LANDINGS = WEB_AD_PAGES | SIGMOB_AD_PAGES | {AD_MINIAPP, GDT_AD_PAGE}
VERIFICATION = "com.meituan.android.yoda.activity.YodaRouterTransparentActivity"
HEADERS = {"recommend": "好游推荐", "editor": "小编精选", "hot": "热门内容"}
SECTION_SECONDS = {"recommend": 60, "editor": 80, "hot": 120}
ROOT = Path(__file__).resolve().parent


def label(n):
    return (n.get("text") or n.get("content-desc") or "").strip()


def box(n):
    return tuple(map(int, re.findall(r"-?\d+", n.get("bounds", ""))))


def center_of(bounds):
    if len(bounds) == 4:
        x, y, right, bottom = bounds
        if right > x and bottom > y:
            return (x+right)//2, (y+bottom)//2
    return None


class ForegroundChanged(RuntimeError):
    pass


class GameTransitionError(RuntimeError):
    pass


class GameCenterLaunchTimeout(GameTransitionError):
    pass


class VerificationRequired(RuntimeError):
    pass


class FocusedWindowUnavailable(RuntimeError):
    pass


class AdbDeviceUnavailable(ConnectionError):
    pass


@dataclass
class Card:
    name: str
    seconds: int
    coins: int
    target: tuple
    area: tuple
    layout: str
    duration_source: str = "section"


class Page:
    def __init__(self, tree):
        parent = {c: n for n in tree.iter() for c in n}
        texts = {label(n): n for n in tree.iter() if label(n)}
        if "玩游戏" not in texts or not all(h in texts for h in HEADERS.values()):
            raise RuntimeError("当前窗口没有完整的游戏中心首页标识")
        self.tree = tree
        header = parent[parent[texts["玩游戏"]]]
        self.top = box(header)[3]
        web = next((n for n in tree.iter() if n.get("class") == "android.webkit.WebView"), None)
        if web is None:
            raise RuntimeError("未识别游戏中心 WebView")
        bottom_labels = {"去桌面", "领VIP福利", "赚钱"}
        if any("添加桌面入口" in text or "回到乐园不迷路" in text for text in texts):
            bottom_labels.add("去安装")
        self.bottom = min((box(parent[texts[s]])[1] for s in bottom_labels
                           if s in texts and box(parent[texts[s]])[1] > self.top), default=box(web)[3])
        self.cards = {}
        self.anchors = {}
        self.completed = set()
        self.section_seconds = {}
        for key, heading in HEADERS.items():
            h = texts[heading]
            siblings = list(parent[h])
            tail = siblings[siblings.index(h) + 1:]
            if key == "editor":
                cards = [n for n in tail if len(n)]
                info = "".join(label(n) for n in tail[:2])
            else:
                container = next((n for n in tail if len(n)), None)
                if container is None:
                    raise RuntimeError(f"{heading}卡片容器未识别")
                cards = list(container)
                if key == "hot":
                    grid = next((n for n in container.iter() if n.get("class") == "android.widget.GridView"), None)
                    if grid is None or not len(grid):
                        raise RuntimeError("热门内容网格未识别")
                    cards = [c for wrap in grid[0] for c in wrap if len(c)]
                info = "".join(label(n) for n in tail[:4])
            if any(label(n).startswith("任务已完成") for n in tail[:2]):
                self.completed.add(key)
            sec = re.search(r"玩指定游戏\s*(\d+)\s*秒", info)
            if sec:
                self.section_seconds[key] = int(sec[1])
            self.cards[key] = []
            self.anchors[key] = box(h)
            for node in cards:
                direct = [n for n in node if n.get("class") == "android.widget.TextView" and label(n)]
                go = next((n for n in direct if label(n) in ("去玩", "玩", "玩玩")), None)
                names = [n for n in direct if label(n) not in ("热", "新", "+", "去玩", "玩", "玩玩")
                         and not label(n).isdigit() and not label(n).startswith("+")]
                if not names:
                    continue
                labels = [label(n) for n in node.iter() if label(n)]
                marker = next((m for s in labels if (m := re.fullmatch(
                    r"(?:(?:试)?玩(\d+)秒)?(?:金币)?\+(\d+)", re.sub(r"\s+", "", s)))), None)
                seconds = int(sec[1]) if sec else 0
                coins = 0
                if marker:
                    seconds = int(marker[1]) if marker[1] else seconds
                    coins = int(marker[2])
                elif "+" in labels:
                    idx = labels.index("+") + 1
                    if idx < len(labels) and labels[idx].isdigit():
                        coins = int(labels[idx])
                source = "card" if marker and marker[1] else "section"
                if coins and sec is None and not (marker and marker[1]):
                    seconds = SECTION_SECONDS[key]
                    source = "default"
                target = box(go if go is not None else names[0])
                layout = "compact" if key == "editor" and go is None else key
                self.cards[key].append(Card(label(names[0]), seconds, coins, target, box(node), layout, source))
            # The WebView keeps replaced compact cards behind the current card at the same position.
            if key == "editor":
                front = {c.target: c for c in self.cards[key] if c.layout == "compact"
                         and c.target[2] > c.target[0]}
                self.cards[key] = [c for c in self.cards[key] if c.layout != "compact"
                                   or front.get(c.target, c) is c]

    def point(self, card, width):
        x, y, right, bottom = card.target
        mid = (x + right) // 2, (y + bottom) // 2
        if right-x >= 38 and bottom-y >= 29 and 12 < mid[0] < width-12 and self.top+10 < mid[1] < self.bottom-10:
            return mid
        return None


class Phone:
    def __init__(self, serial, log=None):
        self.log = log
        exe = shutil.which("adb") or Path(os.environ.get("LOCALAPPDATA", "")) / "Android/Sdk/platform-tools/adb.exe"
        self.args = [str(exe)] + (["-s", serial] if serial else ["-d"])
        size = re.findall(r"(\d+)x(\d+)", self.call("shell", "wm", "size"))
        if not size:
            raise RuntimeError("无法确认手机屏幕尺寸")
        self.width, self.height = map(int, size[-1])

    def call(self, *args):
        return self._run_adb(*args, timeout=22).decode("utf-8", errors="replace")

    def _run_adb(self, *args, timeout):
        proc = subprocess.run(self.args + list(map(str, args)), capture_output=True, timeout=timeout)
        if proc.returncode:
            error = proc.stderr.decode("utf-8", errors="replace").strip()
            if (error.casefold() in {"error: closed", "adb: error: closed", "adb.exe: error: closed"}
                    or re.search(r"\b(?:no devices/emulators found|device (?:'[^']+' )?(?:not found|offline|unauthorized))\b",
                                 error)):
                raise AdbDeviceUnavailable(
                    f"ADB 设备不可用，请重新连接并解锁手机，确认 adb devices 显示 device 后重新运行 ({error})"
                )
            raise RuntimeError(error or f"ADB {args[0]} 失败，退出码 {proc.returncode}，未返回错误说明")
        return proc.stdout

    def activity(self):
        s = self.call("shell", "dumpsys", "activity", "activities")
        m = re.search(r"(?:topResumedActivity=|mResumedActivity:)[^\n]*?\s([\w.]+)/([\w.$]+)", s)
        if not m:
            return "", ""
        pkg, cls = m.groups()
        current = pkg, pkg + cls if cls.startswith(".") else cls
        if getattr(self, "log", None) is not None and current == (PKG, VERIFICATION):
            raise VerificationRequired("美团要求身份核实，请在手机上完成验证并回到游戏中心")
        return current

    def tree(self, compressed=False, attempts=3):
        flags = ["--compressed"] if compressed else []
        for attempt in range(attempts):
            try:
                raw = self.call("exec-out", "uiautomator", "dump", *flags, "/dev/tty")
                start, end = raw.find("<?xml"), raw.rfind("</hierarchy>")
                if 0 <= start < end:
                    return ET.fromstring(raw[start:end+len("</hierarchy>")])
                errors = ("null root node returned", "could not get idle state")
                reason = next((message for message in errors if message in raw), "界面树不完整")
            except (RuntimeError, ET.ParseError, subprocess.TimeoutExpired) as exc:
                reason = str(exc)
            if attempt + 1 < attempts:
                time.sleep(.5)
        raise RuntimeError(f"尝试 {attempts} 次后仍未读取完整界面树 ({reason})")

    def focused_app_tree(self, activity):
        raw = self.call("exec-out", "uiautomator", "dump", "--windows", "/dev/tty")
        start, end = raw.find("<?xml"), raw.rfind("</displays>")
        if not 0 <= start < end:
            raise FocusedWindowUnavailable("多窗口采集未返回完整界面树")
        root = ET.fromstring(raw[start:end+len("</displays>")])
        matches = []
        for window in root.findall("./display[@id='0']/window"):
            if (window.get("type"), window.get("active"), window.get("focused")) != (
                    "TYPE_APPLICATION", "true", "true"):
                continue
            tree = window.find("hierarchy")
            if tree is None or tree.find(f"node[@package='{PKG}']") is None:
                continue
            if activity == CENTER and not any(
                    label(node) == "玩游戏" and node.get("package") == PKG and center_of(box(node))
                    for node in tree.iter("node")):
                continue
            matches.append(tree)
        if len(matches) != 1 or self.activity() != (PKG, activity):
            raise FocusedWindowUnavailable("多窗口采集未能确认唯一的美团前台窗口")
        return matches[0]

    def center_tree(self):
        if getattr(self, "_center_windows", False):
            try:
                return self.focused_app_tree(CENTER)
            except VerificationRequired:
                raise
            except (RuntimeError, ET.ParseError, subprocess.TimeoutExpired):
                self._center_windows = False
        try:
            return self.tree()
        except RuntimeError as exc:
            if "null root node returned" not in str(exc):
                raise
        tree = self.focused_app_tree(CENTER)
        self._center_windows = True
        if self.log:
            self.log("center_tree_windows_fallback")
        return tree

    def screenshot(self):
        return self._run_adb("exec-out", "screencap", "-p", timeout=12)

    def page(self, *, check_shortcut=False):
        dismissed = False
        shortcut_layers = set()
        for attempt in range(4):
            if self.activity() != (PKG, CENTER):
                raise RuntimeError("请打开美团游戏中心首页")
            try:
                tree = self.center_tree()
            except FocusedWindowUnavailable as exc:
                if attempt == 3 or self.activity() != (PKG, CENTER):
                    raise
                if self.log:
                    self.log("center_tree_window_retry", attempt=attempt + 1, reason=str(exc))
                time.sleep(.8)
                continue
            labels = {label(node) for node in tree.iter() if center_of(box(node))}
            compact_labels = {re.sub(r"\s+", "", value) for value in labels}
            shortcut_hint = ("已尝试添加到桌面" in compact_labels
                             or {"立即添加", "找到桌面快捷方式并打开"} <= compact_labels)
            if check_shortcut or shortcut_hint or (self.log is not None and "玩游戏" not in labels):
                prompt = shortcut_overlay(self)
                check_shortcut = False
                if prompt:
                    title, point = prompt
                    if self.log is None or title in shortcut_layers:
                        raise RuntimeError(f"{title}遮挡游戏中心，请关闭弹窗后继续")
                    self.input(CENTER, "tap", *point)
                    self.log("center_shortcut_closed", title=title)
                    shortcut_layers.add(title)
                    check_shortcut = True
                    time.sleep(.5)
                    continue
                if shortcut_hint:
                    raise RuntimeError("快捷方式提示遮挡游戏中心，未能核对关闭按钮")
            if {"桌面入口提示", "立即领"} <= labels:
                buttons = [point for node in tree.iter() if label(node) == "不需要"
                           and (point := center_of(box(node)))]
                if self.log is None or dismissed or len(buttons) != 1:
                    raise RuntimeError("桌面入口提示遮挡游戏中心，请关闭弹窗后继续")
                self.input(CENTER, "tap", *buttons[0])
                self.log("center_prompt_dismissed", title="桌面入口提示")
                dismissed = True
                time.sleep(.8)
                continue
            try:
                return Page(tree)
            except RuntimeError:
                # The focused window can omit regions while loading or dismissing a sheet.
                if getattr(self, "_center_windows", False) and self.log:
                    self.log("center_tree_windows_incomplete")
                self._center_windows = False
                if attempt == 3:
                    raise
                time.sleep(.8)
        raise RuntimeError("关闭桌面入口提示后未能读取游戏中心")

    def awake(self):
        return "mWakefulness=Awake" in self.call("shell", "dumpsys", "power")

    def input(self, activity, *args):
        if self.activity() != (PKG, activity):
            raise ForegroundChanged("操作前前台页面已改变")
        self.call("shell", "input", *args)

    def reveal(self, page, key, card):
        x, y, r, b = card.target
        peers = [c for c in page.cards[key] if c.layout == card.layout]
        visible = [c for c in peers if page.point(c, self.width)]
        if (b == y == 0 or r-x < 38) and visible and (key == "recommend" or card.layout == "compact"):
            anchor = visible[0]
            yy = sum(anchor.area[1::2]) // 2
            left, right = int(self.width*.16), int(self.width*.83)
            start,end = (right,left) if peers.index(card) > peers.index(anchor) else (left,right)
            self.input(CENTER, "swipe", start, yy, end, yy, 480)
        else:
            if b == y == 0:
                y = next((c.area[1] for c in peers if c.area[3] > c.area[1]), page.anchors[key][1])
                b = y
            low = int(self.height*.78)
            high = int(self.height*.35)
            start,end = (low,high) if (y+b)//2 >= (page.bottom+page.top)//2 else (high,low)
            self.input(CENTER, "swipe", self.width//2, start, self.width//2, end, 540)
        time.sleep(.7)


def is_game(activity):
    return re.fullmatch(re.escape(GAME) + r"\d*", activity) is not None


def is_interstitial(activity):
    return (re.fullmatch(r"com\.windmill\.sdk\.widget\.InterstitialView_\d+", activity) is not None
            or activity == SIGMOB_TRANSPARENT)


def wait_game(phone):
    stayed_in_center = True
    for _ in range(16):
        pkg, act = phone.activity()
        stayed_in_center &= (pkg, act) == (PKG, CENTER)
        if pkg == PKG and is_game(act):
            return act
        if pkg == PKG and (is_interstitial(act) or act in AD_LANDINGS):
            if not close_interstitial(phone, (pkg, act), phone.log):
                break
        time.sleep(.65)
    if stayed_in_center:
        raise GameCenterLaunchTimeout("点击后一直停留在游戏中心，未开始计时")
    raise GameTransitionError("未确认小游戏已在前台，未开始计时")


def visual_button(phone, filename, region, raw=None, *, offset=None, binary=False, threshold=.92):
    import cv2
    import numpy as np
    raw = phone.screenshot() if raw is None else raw
    image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_GRAYSCALE)
    if image is None or image.shape[0] <= image.shape[1]:
        return None
    height, width = image.shape
    small = cv2.resize(image, (432, 960))
    template = cv2.imdecode(np.frombuffer((ROOT/"templates"/filename).read_bytes(), np.uint8), 0)
    left, top, right, bottom = region
    target = small[top:bottom, left:right]
    if binary:
        target = cv2.inRange(target, 195, 255)
    scores = cv2.matchTemplate(target, template, cv2.TM_CCOEFF_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(scores)
    if score >= threshold:
        dx, dy = offset if offset else (template.shape[1]/2, template.shape[0]/2)
        return round((left+x+dx)*width/432), round((top+y+dy)*height/960)
    return None


def shortcut_overlay(phone):
    raw = phone.screenshot()
    point = visual_button(phone, "shortcut_result_header.png", (105, 326, 400, 410), raw, offset=(230, 17))
    if point:
        return "已尝试添加到桌面", point
    if visual_button(phone, "shortcut_add_label.png", (132, 840, 300, 925), raw):
        point = visual_button(phone, "shortcut_sheet_close.png", (370, 413, 432, 485), raw)
        if point:
            return "快捷方式添加指引", point
    if visual_button(phone, "shortcut_entry_header.png", (20, 505, 235, 580), raw):
        point = visual_button(phone, "shortcut_entry_close.png", (365, 439, 424, 522), raw)
        if point:
            return "桌面入口提示（前往桌面）", point
    return None


def wait_for_center_after_return(phone):
    started = time.monotonic()
    time.sleep(.4)
    ready_early = phone.activity() == (PKG, CENTER)
    if not ready_early:
        remaining = started + 1.5 - time.monotonic()
        if remaining > 0:
            time.sleep(remaining)
    if phone.log is not None:
        phone.log("game_return_probe", ready_early=ready_early,
                  elapsed_seconds=round(time.monotonic() - started, 3))
    return ready_early


def profile_center_point(tree, width, height):
    labels = {label(n) for n in tree.iter() if center_of(box(n))}
    if not {"我的", "全部订单", "浏览记录"} <= labels:
        return None
    expected = ["小美餐厅", "天天领现金", "小美果园", "四季物语", "全民种红包", "团团爱消除", "游戏中心", "美食小镇"]
    matches = []
    for node in tree.iter():
        if node.get("package") != PKG or node.get("clickable") != "true":
            continue
        resource_id = node.get("resource-id")
        if resource_id != "game-module-6" and (
                resource_id or node.get("class") != "com.facebook.newarch.react.fabric.selfrender.ui.c" or len(node)):
            continue
        names = [part.strip() for part in (node.get("content-desc") or "").split("，")]
        names = [name for name in names if name not in {"大额券", "领5元"}]
        bounds = box(node)
        if names[:8] != expected or not center_of(bounds):
            continue
        left, top, right, bottom = bounds
        if (.9 * width <= right - left <= width and .16 * height <= bottom - top <= .21 * height
                and .55 * height <= top < bottom <= .94 * height):
            matches.append((left + (right - left) * 5 // 8, top + (bottom - top) * 2 // 3))
    return matches[0] if len(matches) == 1 else None


def return_to_center(phone, act):
    handled_updates = set()
    update_task = None
    for attempt in range(6):
        current = phone.activity()
        if current == (PKG, CENTER):
            return
        if current == (PKG, MAIN):
            tree = phone.tree()
            entries = [(node, point) for node in tree.iter() if label(node) == "游戏中心"
                       and (point := center_of(box(node)))]
            clickable = [point for node, point in entries if node.get("clickable") == "true"]
            targets = clickable or [point for _, point in entries]
            profile_point = profile_center_point(tree, phone.width, phone.height) if not targets else None
            point = targets[0] if len(targets) == 1 else profile_point
            if not point:
                raise RuntimeError("已回到美团主页，请打开游戏中心复查金币标识")
            phone.input(MAIN, "tap", *point)
            if profile_point and phone.log:
                phone.log("profile_center_open_tapped")
            time.sleep(2)
            continue
        if update_task is not None and current[0] == PKG and current[1] != act and is_game(current[1]):
            chain = [(owner, activity) for owner, activity, task in activity_history(phone) if task == update_task]
            if chain[:2] == [current, (PKG, CENTER)]:
                act = current[1]
        if current != (PKG, act):
            if close_interstitial(phone, current, phone.log):
                continue
            break
        if attempt == 0:
            raw = phone.screenshot()
            prompt = visual_button(phone, "game_update.png", (153, 391, 280, 466), raw)
            point = None if prompt else visual_button(phone, "game_return.png", (350, 0, 432, 85), raw)
            if point:
                try:
                    phone.input(act, "tap", *point)
                except ForegroundChanged:
                    continue
                if wait_for_center_after_return(phone):
                    return
                continue
        try:
            tree = phone.tree(compressed=True)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            tree = None
            if "null root node returned" in str(exc) and phone.activity() == current:
                try:
                    tree = phone.focused_app_tree(act)
                except VerificationRequired:
                    raise
                except (RuntimeError, ET.ParseError, subprocess.TimeoutExpired):
                    pass
        nodes = list(tree.iter()) if tree is not None else []
        labels = {label(n) for n in nodes if n.get("package") == PKG and center_of(box(n))}
        restart_prompt = any(re.fullmatch(r"新版本已经准备好[，,](?:是否重启(?:应用|游戏)[？?]|请重启应用(?:后继续[~～]?)?)", s)
                             for s in labels)
        restart_only = {"新版本已经准备好", "立即重启"} <= labels
        if "更新提示" in labels and (restart_prompt or restart_only):
            choices = ("取消", "确认", "立即重启") if restart_only else ("取消", "确认")
            choice = next((name for name in choices if name in labels and name not in handled_updates), None)
            actions = [point for n in nodes if n.get("package") == PKG and label(n) == choice
                       and (point := center_of(box(n)))]
            if len(actions) == 1:
                if choice in ("确认", "立即重启"):
                    history = activity_history(phone)
                    candidates = {task for owner, activity, task in history if (owner, activity) == current}
                    if len(candidates) != 1:
                        raise GameTransitionError("无法确认更新提示所属的游戏任务")
                    update_task = candidates.pop()
                    chain = [(owner, activity) for owner, activity, task in history if task == update_task]
                    if chain[:2] != [current, (PKG, CENTER)]:
                        raise GameTransitionError("游戏更新提示与游戏中心不在预期任务栈中")
                phone.input(act, "tap", *actions[0])
                if phone.log:
                    phone.log("game_update_dismissed", activity=act, control=choice)
                handled_updates.add(choice)
                time.sleep(1.5)
                continue
        buttons = [(point, resource) for n in nodes if label(n) == "返回" and
                   n.get("package") == PKG and n.get("clickable") == "true" and
                   (resource := n.get("resource-id")) in (PKG + ":id/hao", PKG + ":id/n3f") and
                   (point := center_of(box(n)))]
        try:
            if len(buttons) == 1 and phone.activity() == current:
                point, resource = buttons[0]
                phone.input(act, "tap", *point)
                if phone.log is not None:
                    phone.log("native_game_return", activity=act, resource_id=resource)
            elif phone.activity() == current:
                point = visual_button(phone, "game_return.png", (350, 0, 432, 85))
                if point:
                    phone.input(act, "tap", *point)
                else:
                    phone.input(act, "keyevent", "KEYCODE_BACK")
        except ForegroundChanged:
            continue
        if wait_for_center_after_return(phone):
            return
    if phone.activity() != (PKG, CENTER):
        raise GameTransitionError("游戏退出后未回到游戏中心")


def sigmob_card_close(tree):
    native = [point for n in tree.iter() if n.get("package") == PKG
              and n.get("resource-id") == PKG + ".dynoparts_tobid:id/sig_ad_close"
              and n.get("class") == "android.widget.ImageView" and n.get("clickable") == "true"
              and (point := center_of(box(n)))]
    if native:
        return native[0] if len(native) == 1 else None
    areas = [n for n in tree.iter() if n.get("package") == PKG and n.get("resource-id") == "ad_area"]
    if len(areas) != 1 or not any(
            n.get("package") == PKG and label(n) == "广告" for n in tree.iter()):
        return None
    area, = areas
    controls = [n for n in area if n.get("package") == PKG and n.get("class") == "android.widget.TextView"]
    feedback = [box(n) for n in controls if label(n) == "反馈"]
    panel = box(area)
    if len(feedback) != 1 or not center_of(feedback[0]) or not center_of(panel):
        return None
    left, top, edge, floor = panel
    feedback_left, y, feedback_right, bottom = feedback[0]
    if not (left <= feedback_left < feedback_right < edge and top <= y < bottom <= floor):
        return None
    targets = []
    for n in controls:
        bounds = box(n)
        if label(n) or len(bounds) != 4 or bounds[1::2] != (y, bottom):
            continue
        x, _, right, _ = bounds
        if feedback_right < x < right <= edge and abs((right-x) - (bottom-y)) <= 2:
            targets.append(center_of(bounds))
    return targets[0] if len(targets) == 1 else None


def close_interstitial(phone, current, log=None):
    pkg, activity = current
    if pkg == PKG and activity in AD_LANDINGS:
        return back_from_ad_web(phone, log, activity)
    if pkg != PKG or not is_interstitial(activity):
        return False
    task = None

    def restore_redirect(package):
        nonlocal task
        if task is None:
            tasks = {task_id for owner, name, task_id in activity_history(phone) if (owner, name) == current}
            if len(tasks) != 1:
                return False
            task = tasks.pop()
        phone.call("shell", "am", "task", "focus", task)
        settle_by = time.monotonic() + .7
        time.sleep(.25)
        foreground = phone.activity()
        ready = foreground[0] == PKG and (is_game(foreground[1]) or foreground[1] == CENTER)
        if not ready:
            remaining = settle_by - time.monotonic()
            if remaining > 0:
                time.sleep(remaining)
        if log:
            log("ad_redirect_recovered", activity=activity, redirect_package=package, ready_early=ready)
        return True

    for _ in range(8):
        foreground = phone.activity()
        if foreground != current:
            if foreground[0] == PKG:
                return True
            if foreground[0]:
                if not restore_redirect(foreground[0]):
                    return False
            else:
                time.sleep(.7)
            continue
        point = card_close = None
        tree = None
        try:
            tree = phone.tree(compressed=True, attempts=1)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            if "null root node returned" in str(exc) and phone.activity() == current:
                try:
                    tree = phone.focused_app_tree(activity)
                except VerificationRequired:
                    raise
                except (RuntimeError, ET.ParseError, subprocess.TimeoutExpired):
                    pass
            if tree is None and "InterstitialView_" in activity and phone.activity() == current:
                point = visual_button(phone, "interstitial_close.png", (285, 130, 385, 330))
        if tree is not None:
            close = [n for n in tree.iter() if n.get("package") == PKG and
                     (label(n) in ("关闭", "跳过") or n.get("resource-id") == "close_btn")]
            if len(close) == 1 and (close[0].get("resource-id", "").endswith("/tobid_interstitial_skip_text")
                                    or any(label(n) == "广告" for n in tree.iter())):
                point = center_of(box(close[0]))
            if point is None and activity == SIGMOB_TRANSPARENT:
                point = card_close = sigmob_card_close(tree)
            if point is None and "InterstitialView_" in activity and phone.activity() == current:
                labels = {label(n) for n in tree.iter() if n.get("package") == PKG and center_of(box(n))}
                if {"应用大小", "立即下载", "隐私政策"} <= labels:
                    point = visual_button(phone, "windmill_download_close.png", (360, 140, 432, 375))
        if point is None and "InterstitialView_" in activity and phone.activity() == current:
            point = card_close = visual_button(phone, "windmill_card_close_text.png", (318, 250, 371, 285),
                                               binary=True, threshold=.86)
        if point is None and activity == SIGMOB_TRANSPARENT and phone.activity() == current:
            raw = phone.screenshot()
            point = visual_button(phone, "sigmob_close.png", (385, 48, 431, 108), raw)
            if point is None:
                point = visual_button(phone, "sigmob_gift_close.png", (359, 147, 394, 183), raw)
                card_close = point
            if point is None:
                point = card_close = visual_button(phone, "sigmob_card_x.png", (356, 127, 396, 169),
                                                   raw, binary=True, threshold=.89)
        if point is not None:
            try:
                phone.input(activity, "tap", *point)
            except ForegroundChanged:
                continue
            if card_close and log:
                log("ad_card_close_tapped", activity=activity)
            # Some ads briefly keep the same activity before opening the browser.
            for _ in range(6):
                time.sleep(.5)
                pkg, after = phone.activity()
                if pkg == PKG and after != activity:
                    return True
                if pkg and pkg != PKG:
                    if not restore_redirect(pkg):
                        return False
                    break
        else:
            time.sleep(.7)
    after = phone.activity()
    return after != current and after[0] == PKG


def activity_history(phone):
    stack = phone.call("shell", "dumpsys", "activity", "activities")
    return re.findall(r"\* Hist\s+#\d+: ActivityRecord\{[^\n}]*?\s([\w.]+)/([\w.$]+) t(\d+)\b", stack)


def back_from_ad_web(phone, log=None, landing=AD_WEB):
    current = PKG, landing
    entries = activity_history(phone)
    for owner, activity, task in entries:
        if (owner, activity) != current:
            continue
        chain = [(p, a) for p, a, t in entries if t == task]
        if (len(chain) < 4 or chain[0] != current or chain[3] != (PKG, CENTER)
                or chain[1][0] != PKG or not is_interstitial(chain[1][1])
                or chain[2][0] != PKG or not is_game(chain[2][1])):
            continue
        phone.input(landing, "keyevent", "KEYCODE_BACK")
        time.sleep(.8)
        foreground = phone.activity()
        if foreground == current:
            if landing not in WEB_AD_PAGES:
                return False
            try:
                tree = phone.tree(compressed=True, attempts=1)
            except (RuntimeError, subprocess.TimeoutExpired):
                return False
            buttons = {}
            for node in tree.iter():
                control = (node.get("resource-id"), node.get("content-desc"))
                if (node.get("package") == PKG and node.get("clickable") == "true"
                        and control in {(PKG + ":id/button_ll", "返回按钮"), (PKG + ":id/button_lr", "关闭按钮")}
                        and (point := center_of(box(node)))
                        and 0 < point[0] < phone.width * .23 and 0 < point[1] < phone.height * .12):
                    buttons.setdefault(control[1], []).append(point)
            targets = buttons.get("关闭按钮", buttons.get("返回按钮", []))
            if len(targets) != 1:
                return False
            phone.input(landing, "tap", *targets[0])
            if log:
                log("ad_web_toolbar_tapped", control="关闭按钮" if "关闭按钮" in buttons else "返回按钮")
            time.sleep(.8)
            foreground = phone.activity()
        if foreground in chain[1:4]:
            if log:
                log("ad_web_closed", activity=landing)
            return True
    return False


def game_task_id(phone, act):
    entries = activity_history(phone)
    tasks = {task for _, _, task in entries}
    matches = []
    for task in tasks:
        chain = [(pkg, activity) for pkg, activity, owner in entries if owner == task]
        if chain[:2] == [(PKG, act), (PKG, CENTER)]:
            matches.append(task)
    return matches[0] if len(matches) == 1 else None


def restore_game_task(phone, act, *, expected_foreground=None):
    task = game_task_id(phone, act)
    if task is None or (expected_foreground is not None and phone.activity() != expected_foreground):
        return False
    phone.call("shell", "am", "task", "focus", task)
    time.sleep(.8)
    return phone.activity() == (PKG, act)


def desktop_wait(phone, act, duration, log):
    task = game_task_id(phone, act)
    home = phone.call("shell", "cmd", "package", "resolve-activity", "--brief",
                      "-a", "android.intent.action.MAIN", "-c", "android.intent.category.HOME")
    match = re.search(r"^([\w.]+)/([\w.$]+)\s*$", home, re.M)
    if task is None or match is None:
        return False
    package, activity = match.groups()
    launcher = package, package + activity if activity.startswith(".") else activity
    if launcher[0] in (PKG, "android") or not phone.awake():
        return False

    game = PKG, act
    phone.input(act, "keyevent", "KEYCODE_HOME")
    for _ in range(8):
        current = phone.activity()
        if current == launcher:
            break
        if current[0] and current != game:
            raise GameTransitionError(f"返回桌面时前台发生变化 {current}")
        time.sleep(.4)
    else:
        if phone.activity() == game:
            return False
        raise GameTransitionError("未确认已回到系统桌面")

    log("desktop_timer", seconds=duration, activity=act)
    started = time.monotonic()
    while (remaining := duration - (time.monotonic() - started)) > 0:
        time.sleep(min(5, remaining))
        current = phone.activity()
        if current == game and game_task_id(phone, act) == task:
            return False
        if current != launcher:
            raise GameTransitionError(f"桌面等待期间前台发生变化 {current}")
    waited = time.monotonic() - started

    if game_task_id(phone, act) != task:
        raise GameTransitionError("无法确认桌面等待前的原游戏任务")
    if phone.activity() != launcher:
        raise GameTransitionError("恢复原游戏前前台已改变")
    if not phone.awake():
        phone.call("shell", "input", "keyevent", "KEYCODE_WAKEUP")
        time.sleep(.5)
        if phone.activity() != launcher:
            raise GameTransitionError("唤醒手机后未回到桌面，请解锁手机后再复查")
    phone.call("shell", "am", "task", "focus", task)
    if wait_game(phone) != act or game_task_id(phone, act) != task:
        raise GameTransitionError("桌面等待后未确认恢复原游戏任务")
    log("desktop_timer_finished", seconds=duration, waited_seconds=round(waited, 2), activity=act)
    return True


def play_seconds(phone, act, duration, log, timing=None):
    remaining = duration
    deadline = time.monotonic() + max(180, duration * 6)
    previous = time.monotonic()
    restored = 0
    waiting_for_game_sample = False
    while remaining > 0:
        time.sleep(min(2, remaining))
        current = phone.activity()
        now = time.monotonic()
        if not phone.awake():
            raise RuntimeError("屏幕已休眠，请解锁手机后重新读取任务")
        if current == (PKG, act):
            if not waiting_for_game_sample:
                remaining -= now - previous
            waiting_for_game_sample = False
            previous = now
        else:
            foreground = current
            if (current[0] == PKG and (is_interstitial(current[1]) or current[1] in AD_LANDINGS)
                    and time.monotonic() < deadline):
                ad_started = time.monotonic()
                try:
                    if close_interstitial(phone, current, log):
                        log("ad_closed", remaining=round(remaining, 1),
                            handling_seconds=round(time.monotonic() - ad_started, 2))
                        foreground = phone.activity()
                finally:
                    if timing is not None:
                        timing["ad_recovery_seconds"] += time.monotonic() - ad_started
            # Probe a stable external activity before the full transition wait.
            initial_foreground = foreground
            restored_early = False
            for probe in range(6):
                if foreground[0] == PKG and foreground[1] not in (CENTER, MAIN):
                    break
                if (probe == 1 and foreground == initial_foreground and foreground[0] not in ("", PKG)
                        and foreground != WECHAT_AD and restored < 2 and time.monotonic() < deadline):
                    restored_early = restore_game_task(phone, act, expected_foreground=foreground)
                    if restored_early:
                        break
                time.sleep(.65)
                foreground = phone.activity()
            if foreground[0] == PKG and foreground[1] in (CENTER, MAIN):
                log("game_returned_early", activity=foreground[1], remaining=round(remaining, 1))
                return
            if foreground == WECHAT_AD and restored < 2 and time.monotonic() < deadline:
                recovery_started = time.monotonic()
                if restore_external_ad_task(phone, log, foreground, expected_game=act):
                    restored += 1
                    waiting_for_game_sample = True
                    previous = time.monotonic()
                    if timing is not None:
                        timing["ad_recovery_seconds"] += previous - recovery_started
                    continue
            ad_pending = foreground[0] == PKG and (is_interstitial(foreground[1])
                                                   or foreground[1] in AD_LANDINGS)
            if restored_early or (foreground[0] and foreground[0] != PKG and restored < 2
                                  and time.monotonic() < deadline
                                  and restore_game_task(phone, act, expected_foreground=foreground)):
                restored += 1
                log("game_task_restored", redirect_package=foreground[0], remaining=round(remaining, 1),
                    ready_early=restored_early)
                previous = time.monotonic()
                continue
            if foreground != (PKG, act) and not ad_pending:
                raise GameTransitionError(f"游戏离开前台，本轮计时中止 {foreground}")
            if ad_pending and (foreground == current or time.monotonic() >= deadline):
                raise GameTransitionError(f"未能关闭插屏 {foreground}")
            previous = time.monotonic()


def restore_external_ad_task(phone, log, external, *, expected_game=None):
    chains = {}
    for owner, activity, task in activity_history(phone):
        chains.setdefault(task, []).append((owner, activity))
    matches = []
    for task, chain in chains.items():
        # The WeChat landing leaves the Sigmob page above the original interstitial.
        ad_chain = chain
        if external == WECHAT_AD:
            if chain[0][0] != PKG or chain[0][1] not in SIGMOB_AD_PAGES:
                continue
            ad_chain = chain[1:]
        if (len(ad_chain) >= 3 and ad_chain[2] == (PKG, CENTER)
                and ad_chain[0][0] == PKG and is_interstitial(ad_chain[0][1])
                and ad_chain[1][0] == PKG and is_game(ad_chain[1][1])
                and (expected_game is None or ad_chain[1][1] == expected_game)):
            matches.append(task)
    if len(matches) != 1 or phone.activity() != external:
        return False
    task, = matches
    phone.call("shell", "am", "task", "focus", task)
    time.sleep(.8)
    event = "resume_from_wechat_ad" if external == WECHAT_AD else "resume_from_taobao_ad"
    log(event, activity=chains[task][0][1])
    return True


def prepare_center(phone, log):
    pkg, current = phone.activity()
    if not pkg and not current:
        if not phone.awake():
            raise RuntimeError("手机屏幕已休眠，请解锁手机后继续")
        if "mInputRestricted=true" in phone.call("shell", "dumpsys", "window", "policy"):
            raise RuntimeError("手机停在系统锁屏，请解锁手机后继续")
    if (pkg, current) in (TAOBAO_AD, WECHAT_AD) and restore_external_ad_task(phone, log, (pkg, current)):
        pkg, current = phone.activity()
    if pkg == PKG and current in AD_LANDINGS and back_from_ad_web(phone, log, current):
        pkg, current = phone.activity()
    if (pkg, current) == (PKG, MAIN):
        return_to_center(phone, GAME)
        return phone.page(check_shortcut=True)
    if (pkg, current) == (PKG, CENTER):
        return phone.page(check_shortcut=True)
    if pkg != PKG or not (is_game(current) or is_interstitial(current)):
        raise RuntimeError(f"请打开游戏中心首页，当前前台为 {pkg}/{current}")
    game_index = 0 if is_game(current) else 1
    for attempt in range(3):
        entries = activity_history(phone)
        stale_interstitial = False
        for owner, activity, task in entries:
            if (owner, activity) != (pkg, current):
                continue
            chain = [(p, a) for p, a, t in entries if t == task]
            if (len(chain) > game_index + 1 and chain[0] == (pkg, current)
                    and chain[game_index][0] == PKG and is_game(chain[game_index][1])
                    and chain[game_index + 1] == (PKG, CENTER)):
                log("recover_to_center", activity=current)
                return_to_center(phone, chain[game_index][1])
                return phone.page(check_shortcut=True)
            # The just-closed interstitial may still head the reported task history.
            stale_interstitial |= (game_index == 0 and chain[1:3] == [(pkg, current), (PKG, CENTER)]
                                   and chain[0][0] == PKG and is_interstitial(chain[0][1]))
        if not stale_interstitial or attempt == 2:
            break
        log("recovery_stack_recheck", activity=current, attempt=attempt+1)
        time.sleep(.5)
        foreground = phone.activity()
        if foreground == (PKG, CENTER):
            return phone.page(check_shortcut=True)
        if foreground != (pkg, current):
            break
    raise RuntimeError("未识别到同一任务栈中的游戏中心入口，请回到游戏中心首页")


def first_screen(phone, page):
    started = time.monotonic()
    fast_swipes = 0
    for swipes in range(1, 41):
        y, bottom = page.anchors["recommend"][1::2]
        near_top = bottom > y and page.top <= y < page.bottom
        fast_swipe = not near_top and bool(hot_viewport(phone, page))
        swipe_duration = 150 if fast_swipe else 230
        phone.input(CENTER, "swipe", phone.width//2, int(phone.height*.20),
                    phone.width//2, int(phone.height*.82), swipe_duration)
        fast_swipes += fast_swipe
        if not fast_swipe:
            time.sleep(.5)
        page = phone.page()
        if near_top and page.top <= page.anchors["recommend"][1] < page.bottom:
            if phone.log:
                phone.log("first_screen_reached", swipes=swipes, fast_swipes=fast_swipes,
                          elapsed_seconds=round(time.monotonic() - started, 2))
            return page
    raise RuntimeError("无法定位好游推荐，尚未确认扫描起点")


def refresh_center(phone):
    phone.input(CENTER, "keyevent", "KEYCODE_BACK")
    for _ in range(8):
        time.sleep(.5)
        foreground = phone.activity()
        if foreground == (PKG, MAIN):
            return_to_center(phone, GAME)
            return phone.page(check_shortcut=True)
        if foreground != (PKG, CENTER):
            raise ForegroundChanged(f"刷新游戏中心时前台发生变化 {foreground}")
    return None


def badge_result(phone, key, original, anchor=None, initial_page=None):
    last = None
    for attempt in range(3):
        reused = attempt == 0 and initial_page is not None
        page = initial_page if reused else phone.page()
        cards = page.cards[key]
        matches = [c for c in cards if c.name == original.name]
        if matches:
            evidence = "still_marked" if any(c.coins for c in matches) else "badge_removed"
        elif (key == "editor" and page.anchors[key] == anchor and anchor[3] > anchor[1]
              and any(c.layout == original.layout and c.target == original.target
                      and page.point(c, phone.width) for c in cards)):
            evidence = "slot_replaced"
        else:
            evidence = "card_not_located"
        settled = evidence in ("badge_removed", "slot_replaced")
        if evidence == last and settled:
            return evidence, page
        last = evidence
        if attempt < 2 and (reused or evidence != "badge_removed"):
            time.sleep(.6)
    evidence = last if last in ("still_marked", "card_not_located") else "unstable_page"
    return evidence, page


def badge_free_names(page, key):
    cards = page.cards[key]
    return {card.name for card in cards} - {card.name for card in cards if card.coins}


def recheck_visible_pending(phone, page, key, unresolved, reopened, log):
    if not unresolved:
        return page
    candidates = badge_free_names(page, key) & unresolved.keys()
    if not reopened:
        visible = {card.name for card in page.cards[key] if page.point(card, phone.width)}
        candidates.intersection_update(visible)
    if not candidates:
        return page
    time.sleep(.6)
    page = phone.page()
    for name in sorted(candidates & badge_free_names(page, key)):
        del unresolved[name]
        log("confirmed", section=key, game=name, evidence="later_badge_removed", badge_removed=True)
    return page


def hot_viewport(phone, page):
    return tuple((c.name, c.area) for c in page.cards["hot"] if page.point(c, phone.width))


def scroll_hot(phone):
    phone.input(CENTER, "swipe", phone.width//2, int(phone.height*.77),
                phone.width//2, int(phone.height*.36), 520)


def recheck_pending(phone, pending, log):
    started = time.monotonic()
    page = refresh_center(phone)
    if page is None:
        log("pending_recheck_skipped", reason="游戏中心未重新打开")
        return pending, None
    remaining = set()
    for key in HEADERS:
        names = {name for section, name in pending if section == key}
        if not names:
            continue
        log("pending_section_started", section=key, games=sorted(names))
        still_marked = set()
        if key == "hot":
            last_viewport = None
            stable = 0
            for scrolls in range(41):
                still_marked.update(c.name for c in page.cards[key] if c.coins)
                # A vanished card in the paginated grid needs matching snapshots.
                candidates = badge_free_names(page, key) & names
                if candidates:
                    time.sleep(.6)
                    page = phone.page()
                    cleared = candidates & badge_free_names(page, key)
                    names.difference_update(cleared)
                    for name in sorted(cleared):
                        log("confirmed", section=key, game=name,
                            evidence="later_badge_removed", badge_removed=True)
                    still_marked.update(c.name for c in page.cards[key] if c.coins)
                if not names or still_marked:
                    break
                viewport = hot_viewport(phone, page)
                stable = stable + 1 if viewport and viewport == last_viewport else 0
                if stable == 2 or scrolls == 40:
                    break
                last_viewport = viewport
                scroll_hot(phone)
                page = phone.page()
        else:
            # Short sections expose their roster in one page, including off-screen cards.
            for _ in range(12):
                cards = page.cards[key]
                if not cards or any(page.point(c, phone.width) for c in cards):
                    break
                phone.reveal(page, key, cards[0])
                page = phone.page()
            first = {c.name for c in page.cards[key]}
            still_marked.update(c.name for c in page.cards[key] if c.coins)
            visible = any(page.point(c, phone.width) for c in page.cards[key])
            time.sleep(.6)
            page = phone.page()
            second = {c.name for c in page.cards[key]}
            still_marked.update(c.name for c in page.cards[key] if c.coins)
            visible = visible and any(page.point(c, phone.width) for c in page.cards[key])
            if visible and first == second and not still_marked:
                names.clear()
            else:
                names.difference_update((first & second) - still_marked)
        remaining.update((key, name) for name in names | still_marked)
        log("pending_section_checked", section=key, still_marked=sorted(still_marked), unresolved=sorted(names))
    log("pending_recheck_finished", elapsed_seconds=round(time.monotonic()-started, 1))
    return remaining, page


def run(args, log, *, phone=None, diagnostic=None):
    if phone is None:
        phone = Phone(args.serial, log=log if args.execute else None)
    sections = list(HEADERS) if args.section == "all" else [args.section]
    if not args.execute:
        page = phone.page()
        for key in sections:
            print(HEADERS[key], [(c.name, c.seconds, c.coins) for c in page.cards[key] if c.coins])
        return
    total = 0
    pending = set()
    timing_mode = getattr(args, "timing", "foreground")
    started = time.monotonic()
    log("run_started", serial=args.serial, sections=sections, limit=args.limit, timing=timing_mode)
    page = prepare_center(phone, log)
    section_seconds = dict(page.section_seconds)
    next_page = first_screen(phone, page)
    for key in sections:
        section_started = time.monotonic()
        foreground_budget = 0
        desktop_budget = 0
        log("section_started", section=key)
        attempts = {}
        unresolved = {}
        swipes = 0
        last_scroll = None
        still = 0
        scan_pages = 0
        pass_scrolls = 0
        retried_offscreen = False
        refresh_attempted = False
        reopened = False
        launch_timeouts = 0
        launch_refresh_attempted = False
        last_clipped_card = None
        stalled_reveals = 0
        reveal_refresh_attempted = False
        while True:
            if launch_timeouts >= 2:
                if launch_refresh_attempted:
                    raise RuntimeError("重新打开游戏中心后仍连续启动超时")
                launch_refresh_attempted = True
                next_page = refresh_center(phone)
                log("launch_recovery_refresh", section=key, reopened=next_page is not None)
                if next_page is None:
                    raise RuntimeError("连续启动超时，无法重新打开游戏中心")
                launch_timeouts = 0
                reopened = True
                last_scroll = None
                still = pass_scrolls = swipes = 0
            page = next_page if next_page is not None else phone.page()
            next_page = None
            page = recheck_visible_pending(phone, page, key, unresolved, reopened, log)
            section_seconds.update(page.section_seconds)
            eligible = [c for c in page.cards[key] if c.coins]
            for c in eligible:
                if attempts.get(c.name, 0) >= 2:
                    unresolved[c.name] = "still_marked"
            candidates = [c for c in eligible if attempts.get(c.name, 0) < 2]
            if key == "hot" and not candidates:
                # The grid can append cards when the user reaches the bottom.
                visible = hot_viewport(phone, page)
                still = still + 1 if visible and visible == last_scroll else 0
                last_scroll = visible
                if still < 2:
                    if pass_scrolls >= 40:
                        raise RuntimeError("热门内容分页扫描达到上限，尚未确认列表末尾")
                    scroll_hot(phone)
                    scan_pages += 1
                    pass_scrolls += 1
                    continue
            retry_names = [name for name in unresolved if attempts.get(name, 0) < 2]
            if not refresh_attempted and any(unresolved[name] == "still_marked" for name in retry_names) and all(
                    attempts.get(card.name, 0) > 0 for card in candidates):
                next_page = refresh_center(phone)
                refresh_attempted = True
                reopened = next_page is not None
                log("retry_refresh", section=key, games=retry_names, reopened=reopened)
                if reopened:
                    last_scroll = None
                    still = pass_scrolls = swipes = 0
                    retried_offscreen = key == "hot"
                continue
            if not candidates:
                if key == "hot" and retry_names and not retried_offscreen:
                    log("hot_retry_scan", games=retry_names)
                    next_page = first_screen(phone, page)
                    retried_offscreen = True
                    last_scroll = None
                    still = pass_scrolls = 0
                    continue
                pending.update((key, name) for name in unresolved)
                log("section_checked", section=key, still_marked=[c.name for c in eligible],
                    unresolved=dict(unresolved), scrolls=scan_pages, completion_label=key in page.completed,
                    elapsed_seconds=round(time.monotonic() - section_started, 2),
                    planned_foreground_seconds=foreground_budget, planned_desktop_seconds=desktop_budget)
                next_page = page
                break
            card = min(candidates, key=lambda c: (attempts.get(c.name, 0), page.point(c, phone.width) is None))
            point = page.point(card, phone.width)
            if not point:
                x, y, right, bottom = card.target
                clipped_compact = (card.layout == "compact" and 0 < right-x < 38
                                   and bottom-y >= 29 and page.top < (y+bottom)//2 < page.bottom)
                clipped_state = (card.name, card.target) if clipped_compact else None
                stalled_reveals = stalled_reveals + 1 if clipped_state and clipped_state == last_clipped_card else 0
                last_clipped_card = clipped_state
                if stalled_reveals >= 2 and swipes >= 2 and not reveal_refresh_attempted:
                    reveal_refresh_attempted = True
                    next_page = refresh_center(phone)
                    log("reveal_refresh", section=key, game=card.name, reopened=next_page is not None)
                    if next_page is not None:
                        reopened = True
                        swipes = 0
                    continue
                if swipes >= 18:
                    raise RuntimeError(f"滚动后仍无法定位 {card.name}")
                phone.reveal(page, key, card)
                swipes += 1
                continue
            seconds, source = card.seconds, card.duration_source
            if source == "default" and key in section_seconds:
                seconds, source = section_seconds[key], "previous_section"
            if not 1 <= seconds <= 600:
                raise RuntimeError(f"{HEADERS[key]} 的 {card.name} 有奖励，但时长未识别")
            swipes = 0
            last_clipped_card = None
            stalled_reveals = 0
            use_desktop = timing_mode == "desktop" and not attempts.get(card.name, 0)
            log("open", section=key, game=card.name, coins=card.coins, seconds=seconds,
                duration_source=source, attempt=attempts.get(card.name, 0)+1,
                timing="desktop" if use_desktop else "foreground")
            interrupted = False
            timing = {"ad_recovery_seconds": 0.0}
            stage = "launch_seconds"
            stage_started = time.monotonic()
            try:
                phone.input(CENTER, "tap", *point)
                act = wait_game(phone)
                launch_timeouts = 0
                timing[stage] = time.monotonic() - stage_started
                stage, stage_started = "play_elapsed_seconds", time.monotonic()
                if use_desktop and desktop_wait(phone, act, seconds+1, log):
                    desktop_budget += seconds+1
                else:
                    if use_desktop:
                        log("desktop_timer_fallback", reason="未完成同一游戏任务的桌面等待")
                    duration = seconds + random.randint(1, 2)
                    foreground_budget += duration
                    log("foreground_timer", game=card.name, seconds=duration, activity=act)
                    play_seconds(phone, act, duration, log, timing=timing)
                timing[stage] = time.monotonic() - stage_started
                stage, stage_started = "return_seconds", time.monotonic()
                return_to_center(phone, act)
                timing[stage] = time.monotonic() - stage_started
            except (GameTransitionError, ForegroundChanged) as exc:
                timing[stage] = time.monotonic() - stage_started
                launch_timeouts = launch_timeouts + 1 if isinstance(exc, GameCenterLaunchTimeout) else 0
                recovery_started = time.monotonic()
                interrupted = True
                log("round_interrupted", section=key, game=card.name, reason=str(exc))
                if diagnostic is not None:
                    diagnostic(phone, "round_interrupted")
                if phone.activity() == (PKG, MAIN):
                    return_to_center(phone, GAME)
                next_page = prepare_center(phone, log)
                log("round_recovered", section=key, game=card.name)
                timing["recovery_seconds"] = time.monotonic() - recovery_started
            verify_started = time.monotonic()
            evidence, next_page = badge_result(phone, key, card, page.anchors[key], initial_page=next_page)
            timing["verify_seconds"] = time.monotonic() - verify_started
            log("round_timing", section=key, game=card.name, **{k: round(v, 1) for k, v in timing.items()})
            confirmed = evidence in ("badge_removed", "slot_replaced")
            if confirmed:
                unresolved.pop(card.name, None)
            else:
                unresolved[card.name] = evidence
            log("confirmed" if confirmed else "unconfirmed", section=key, game=card.name,
                evidence=evidence, badge_removed=confirmed)
            attempts[card.name] = attempts.get(card.name, 0) + 1
            if evidence == "still_marked" and attempts[card.name] == 2 and not interrupted:
                log("gameplay_check_needed", section=key, game=card.name,
                    reason="两轮复查仍有金币标识，可正常游玩一局后返回核对")
            total += 1
            if args.limit and total >= args.limit:
                pending.update((key, name) for name in unresolved)
                if pending:
                    raise RuntimeError(f"本次测试有待核对的奖励 {pending}")
                log("limit_reached", rounds=total)
                return
    if pending:
        log("pending_recheck_started", sections=[key for key in sections if any(k == key for k, _ in pending)])
        pending, next_page = recheck_pending(phone, pending, log)
    if pending:
        raise RuntimeError(f"以下任务尚未确认结算 {sorted(pending)}")
    first_screen(phone, next_page)
    elapsed_seconds = round(time.monotonic() - started, 2)
    if diagnostic is not None:
        diagnostic(phone, "completed")
    log("run_completed", sections=sections, rounds=total, elapsed_seconds=elapsed_seconds)


def save_diagnostic(phone, logfile, state, index, log):
    path = logfile.with_name(f"{logfile.stem}-{index:03d}-{state}.png")
    try:
        png = phone.screenshot()
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("ADB 没有返回有效 PNG")
        path.write_bytes(png)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        log("screenshot_unavailable", state=state, reason=str(exc))
    else:
        log("screenshot", state=state, file=path.name)


def main():
    parser = argparse.ArgumentParser(description="美团游戏中心金币任务")
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--quiet", action="store_true", help="控制台只显示起止、执行摘要和结果截图，仍保存完整日志")
    parser.add_argument("--serial")
    parser.add_argument("--section", choices=["all", *HEADERS], default="all")
    parser.add_argument("--timing", choices=["foreground", "desktop"], default="foreground",
                        help="计时模式，桌面等待需实机核验金币标识")
    parser.add_argument("--limit", type=int, default=0, help="最多执行几轮，0 表示全部")
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit 必须大于等于 0")
    logfile = ROOT / "runs" / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.jsonl"
    context = {}
    confirmed_cards = set()
    listed_coins = {}
    automatic_actions = Counter()
    automatic_actions_by_section = {}
    sections_checked = {}
    timing_totals = Counter()
    ad_handling_by_section = Counter()
    completion_screenshot = None
    started = time.monotonic()
    rounds_opened = 0
    statuses = {"run_started": "running", "run_completed": "completed", "limit_reached": "limited", "stopped": "stopped"}
    tracked_events = {
        "ad_redirect_recovered", "game_task_restored", "game_update_dismissed", "retry_refresh", "round_recovered",
        "resume_from_wechat_ad", "ad_closed",
    }
    diagnostics = 0
    errors = (RuntimeError, OSError, subprocess.TimeoutExpired, ET.ParseError, ValueError,
              subprocess.CalledProcessError)

    def log(event, **fields):
        nonlocal completion_screenshot, rounds_opened
        action = event if event in tracked_events else None
        section = fields.get("section") or context.get("section")
        if event == "confirmed":
            confirmed_cards.add((fields["section"], fields["game"]))
        elif event == "open":
            rounds_opened += 1
            if "coins" in fields:
                listed_coins.setdefault((fields["section"], fields["game"]), fields["coins"])
            if fields.get("attempt", 1) > 1:
                action = "retry_rounds"
        elif event in {"section_checked", "pending_section_checked"}:
            section_result = sections_checked.setdefault(fields["section"], {})
            section_result.update(still_marked=len(fields["still_marked"]), unresolved=len(fields["unresolved"]))
            for metric in ("elapsed_seconds", "planned_foreground_seconds", "planned_desktop_seconds", "scrolls"):
                if metric in fields:
                    section_result[metric] = fields[metric]
        elif event == "ad_closed" and "handling_seconds" in fields:
            seconds = fields["handling_seconds"]
            timing_totals["ad_handling_seconds"] += seconds
            if section:
                ad_handling_by_section[section] += seconds
        elif event == "round_timing" and "verify_seconds" in fields:
            timing_totals["reward_verification_seconds"] += fields["verify_seconds"]
        elif event == "screenshot" and fields.get("state") == "completed":
            completion_screenshot = fields["file"]
        if action:
            automatic_actions[action] += 1
            if section:
                automatic_actions_by_section.setdefault(section, Counter())[action] += 1

        if event in statuses:
            fields["status"] = statuses[event]
            fields["log_file"] = logfile.relative_to(ROOT).as_posix()
        if event == "run_started":
            fields["quiet"] = args.quiet
        terminal = event in {"run_completed", "limit_reached", "stopped"}
        if terminal:
            if "elapsed_seconds" not in fields:
                fields["elapsed_seconds"] = round(time.monotonic() - started, 2)
            fields["rounds_opened"] = rounds_opened
            fields["confirmed_by_section"] = dict(Counter(section for section, _ in sorted(confirmed_cards)))
            confirmed_with_value = confirmed_cards & listed_coins.keys()
            fields["confirmed_cards_with_listed_coins"] = len(confirmed_with_value)
            fields["confirmed_listed_coins"] = sum(listed_coins[card] for card in confirmed_with_value)
            fields["automatic_actions"] = dict(automatic_actions)
            fields["automatic_actions_by_section"] = automatic_actions_by_section
            fields["sections_checked"] = sections_checked
            fields["timing_totals"] = {name: round(seconds, 2) for name, seconds in timing_totals.items()}
            fields["ad_handling_seconds_by_section"] = {
                key: round(seconds, 2) for key, seconds in ad_handling_by_section.items()
            }
            if completion_screenshot is not None:
                fields["completion_screenshot"] = completion_screenshot
        if event in ("section_started", "pending_section_started"):
            context.clear()
            context["section"] = fields["section"]
        if event == "open":
            context["game"] = fields["game"]
        evidence_events = ("screenshot", "screenshot_unavailable")
        if event in ("foreground_timer", "desktop_timer", "desktop_timer_finished", "desktop_timer_fallback",
                     "ad_closed", "ad_card_close_tapped", "ad_redirect_recovered", "ad_web_closed", "game_task_restored",
                     "game_returned_early", "game_return_probe", "native_game_return", "game_update_dismissed",
                     "ad_web_toolbar_tapped",
                     *evidence_events):
            fields.update({k: v for k, v in context.items() if k in ("section", "game")})
        if event == "stopped":
            fields.update(context)
        elif event not in evidence_events:
            context["last_event"] = event
        if event in ("confirmed", "unconfirmed", "section_checked"):
            context.pop("game", None)
        line = json.dumps(dict(time=time.strftime("%Y-%m-%d %H:%M:%S"), event=event, **fields), ensure_ascii=False)
        logfile.parent.mkdir(exist_ok=True)
        with logfile.open("a", encoding="utf-8") as out:
            out.write(line + "\n")
        if (not args.quiet or event in statuses
                or (event in evidence_events and fields.get("state") in {"completed", "stopped"})):
            print(line, flush=True)

    def diagnose(phone, state):
        nonlocal diagnostics
        diagnostics += 1
        save_diagnostic(phone, logfile, state, diagnostics, log)

    def report_stop(exc, phone=None):
        if isinstance(exc, AdbDeviceUnavailable):
            log("stopped", reason=str(exc), cause="adb_unavailable")
            if args.execute:
                log("screenshot_unavailable", state="stopped", reason="ADB 设备不可用")
        else:
            log("stopped", reason=str(exc))
            if phone is not None:
                diagnose(phone, "stopped")
        return 2

    try:
        if args.execute:
            import msvcrt
            with (ROOT/".session.lock").open("a+b") as lock:
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise RuntimeError("另一个游戏中心任务正在运行") from exc
                phone = Phone(args.serial, log=log)
                try:
                    run(args, log, phone=phone, diagnostic=diagnose)
                except errors as exc:
                    return report_stop(exc, phone)
        else:
            run(args, log)
    except errors as exc:
        return report_stop(exc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
