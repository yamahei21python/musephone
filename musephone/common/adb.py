"""ADB経由のAndroid UI操作 (ホーム・画面ダンプ/検証・タップ・スクショ・起動/停止)。

Pi側 (bt.py / line_dial_pi.py) とCLIの両方から使う共通モジュール
(stdlibのみ、adbコマンドのみに依存)。UI XMLの解析・検索もここに集約する。
"""
import html
import os
import re
import subprocess
import threading
import time

UI_XML_PATH = "/sdcard/ui.xml"
HOME_KEYEVENT = 3


def resolve_adb(base_dir=None, env=None, home=None):
    """adb 実行ファイルのパスを解決する。

    優先順:
    1. 環境変数 PHONE_ADB（そのまま返す）
    2. 環境変数 MUSEPHONE_PLATFORM_TOOLS + "/adb"
    3. base_dir の兄弟 <base_dir>/../platform-tools/adb（存在時）
    4. <home>/workspace/tools/platform-tools/adb（旧VM配置・存在時）
    5. PATH 上の "adb"
    """
    env = os.environ if env is None else env
    if env.get("PHONE_ADB"):
        return env["PHONE_ADB"]
    pt = env.get("MUSEPHONE_PLATFORM_TOOLS")
    if pt:
        return os.path.join(pt, "adb")
    if base_dir is None:
        base_dir = os.path.dirname(os.path.abspath(__file__))
    sibling = os.path.normpath(
        os.path.join(base_dir, "..", "platform-tools", "adb"))
    if os.path.exists(sibling):
        return sibling
    if home is None:
        home = os.path.expanduser("~")
    legacy = os.path.join(home, "workspace", "tools", "platform-tools", "adb")
    if os.path.exists(legacy):
        return legacy
    return "adb"


def adb(*args, timeout=30):
    """adb コマンドを実行し stdout を返す。失敗時は RuntimeError。"""
    r = subprocess.run(["adb"] + list(args), capture_output=True,
                       text=True, timeout=timeout)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout or "").strip()
        raise RuntimeError(
            f"adb failed rc={r.returncode}"
            + (f": {detail}" if detail else ""))
    return r.stdout


def _adb(adb_fn, *args, timeout=30):
    """adb_fn 注入 (テスト用) があればそれを使う。"""
    if adb_fn is not None:
        return adb_fn(*args)
    return adb(*args, timeout=timeout)


def _adb_run(adb_fn, args, timeout=30, text=True):
    """adb 実行の共通経路。adb_fn 注入時はそれを呼ぶ。

    戻り値: adb_fn 時はその戻り値、未指定時は subprocess.CompletedProcess。
    """
    if adb_fn is not None:
        return adb_fn(*args)
    kw = {"capture_output": True, "timeout": timeout}
    if text:
        kw["text"] = True
    return subprocess.run(["adb"] + list(args), **kw)


def adb_exec(*args, timeout=30, text=False):
    """adb を実行し CompletedProcess を返す (rc・バイト列が必要な経路用)。"""
    return _adb_run(None, args, timeout=timeout, text=text)


def home(sleep=None, log=None, adb_fn=None, wait_s=0.5):
    """Xperiaをホーム画面へ戻す (keyevent 3 + wait)。

    一連の動作はホーム画面から開始しホーム画面で終わる (本人恒常指示)。
    戻り値: 成功 True / 失敗 False。失敗時もログのみで例外を出さない。
    """
    sleep = sleep or time.sleep
    try:
        if adb_fn is None:
            r = adb_exec("shell", "input", "keyevent", str(HOME_KEYEVENT),
                         timeout=10, text=True)
            rc = r.returncode
        else:
            adb_fn("shell", "input", "keyevent", str(HOME_KEYEVENT))
            rc = 0
        sleep(wait_s)
        if log:
            log("go_home rc", rc)
        return rc == 0
    except Exception as e:
        if log:
            log("go_home error", e)
        return False


def send_keyevent(code, timeout=10, adb_fn=None):
    """input keyevent を送る (rc を返す)。"""
    if adb_fn is not None:
        return adb_fn("shell", "input", "keyevent", str(code))
    return adb_exec("shell", "input", "keyevent", str(code),
                    timeout=timeout).returncode


def dump_xml(adb_fn=None):
    """uiautomator dump の生XMLを取得する。"""
    _adb(adb_fn, "shell", "uiautomator", "dump", UI_XML_PATH)
    return _adb(adb_fn, "shell", "cat", UI_XML_PATH)


def parse_nodes(xml):
    """uiautomator XML を node dict のリストに変換する (bounds必須)。

    各要素: {"text", "desc", "bounds": (x1,y1,x2,y2), "resource_id"}。
    """
    nodes = []
    for node in re.findall(r"<node[^>]*>", xml or ""):
        t = re.search(r'text="([^"]*)"', node)
        d = re.search(r'content-desc="([^"]*)"', node)
        b = re.search(r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', node)
        rid = re.search(r'resource-id="([^"]*)"', node)
        if b:
            nodes.append({
                "text": html.unescape(t.group(1)) if t else "",
                "desc": html.unescape(d.group(1)) if d else "",
                "bounds": tuple(int(v) for v in b.groups()),
                "resource_id": html.unescape(rid.group(1)) if rid else "",
            })
    return nodes


def dump_nodes(adb_fn=None):
    """現在画面のUIノード一覧を取得する。"""
    return parse_nodes(dump_xml(adb_fn))


def node_center(node):
    """node dict の bounds から中心座標 (x, y) を返す。境界無しは None。"""
    try:
        x1, y1, x2, y2 = node["bounds"]
    except Exception:
        return None
    return (x1 + x2) // 2, (y1 + y2) // 2


def tap_xy(x, y, adb_fn=None, timeout=15):
    """画面座標 (x, y) をタップする。"""
    return _adb(adb_fn, "shell", "input", "tap", str(x), str(y),
                timeout=timeout)


def tap_node(node, adb_fn=None):
    """node の中心をタップする。bounds が無ければ ValueError。"""
    c = node_center(node)
    if c is None:
        raise ValueError("node has no bounds")
    return tap_xy(c[0], c[1], adb_fn=adb_fn)


def launch_app(package, wait=0, sleep=None, adb_fn=None):
    """MAIN/LAUNCHER でアプリを起動する。wait>0 なら起動後に待つ。"""
    sleep = sleep or time.sleep
    out = _adb(adb_fn, "shell", "monkey", "-p", package,
               "-c", "android.intent.category.LAUNCHER", "1")
    if wait:
        sleep(wait)
    return out


def start_activity(action, adb_fn=None, timeout=15):
    """android.settings.* 等のアクションを am start -a で開く。"""
    return _adb(adb_fn, "shell", "am", "start", "-a", action,
                timeout=timeout)


def force_stop(package, timeout=10, adb_fn=None):
    """アプリを am force-stop で強制終了する (rc を返す)。"""
    if adb_fn is not None:
        return adb_fn("shell", "am", "force-stop", str(package))
    return adb_exec("shell", "am", "force-stop", str(package),
                    timeout=timeout).returncode


def screenshot(path, timeout=30, adb_fn=None):
    """adb exec-out screencap -p のPNGバイトを path へ保存する。"""
    if adb_fn is not None:
        data = adb_fn("exec-out", "screencap", "-p")
    else:
        r = adb_exec("exec-out", "screencap", "-p", timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f"screencap failed rc={r.returncode}")
        data = r.stdout
    if isinstance(data, str):
        data = data.encode()
    d = os.path.dirname(os.path.abspath(path))
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return path


def find(nodes, text=None, desc_contains=None):
    """text完全一致または desc部分一致する最初のノードを返す。"""
    for n in nodes:
        if text is not None and n["text"] == text:
            return n
        if desc_contains and desc_contains in n["desc"]:
            return n
    return None


def find_contains(nodes, keywords):
    """text/desc のいずれかに keywords のいずれかを含むノードを返す。"""
    for n in nodes:
        for kw in keywords:
            if kw in n["text"] or kw in n["desc"]:
                return n
    return None


def name_visible(nodes, name):
    """text/desc のいずれかに name を含むノードを返す (無ければ None)。"""
    if not name:
        return None
    for n in nodes:
        if name in n["text"] or name in n["desc"]:
            return n
    return None


def wait_for(pred, timeout=20, adb_fn=None, interval=1.0):
    """pred(nodes) が真になるまでUIダンプをポーリングする。

    戻り値: (hit, nodes)。タイムアウト時は (None, 最終ダンプ)。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        nodes = dump_nodes(adb_fn)
        hit = pred(nodes)
        if hit:
            return hit, nodes
        time.sleep(interval)
    return None, dump_nodes(adb_fn)


def verify(keyword, timeout=0, adb_fn=None):
    """現在画面に keyword を含むノードがあれば返す (timeout>0なら待つ)。"""
    if timeout and timeout > 0:
        hit, _ = wait_for(lambda ns: find_contains(ns, (keyword,)),
                          timeout=timeout, adb_fn=adb_fn)
        return hit
    return find_contains(dump_nodes(adb_fn), (keyword,))


# adb reports connection problems on stderr ("adb: device '127.0.0.1:15555'
# not found", "error: device offline"). Matching stdout too was wrong: a UI
# dump can contain the word "offline" and used to trigger a pointless
# disconnect + 2 s stall in the middle of a collection run.
DEVICE_DOWN = re.compile(
    r"(?:^|\n)(?:adb: )?(?:error: )?(?:device (?:'[^']*' )?(?:not found|offline)"
    r"|no devices/emulators found)",
    re.IGNORECASE,
)

# `adb shell` runs its argument through the device's sh, and `input text`
# decodes %s as a space. Escape everything the shell or `input` treats
# specially so a payload can never become a second command.
# 改行/CR/Tab は input text に表現手段が無いため空白 (%s) に正規化する。
# 空白は従来どおり %s にする (input text の %s 仕様)。
# リテラル "%s" は input 側で空白に化けるため、% と s の間で
# 独立した input text 呼び出しに分割して各回でリテラル入力させる
# (分割用の ; はこちらが生成する制御区切り。ユーザー入力の ; は必ず \\ でエスケープ)。
SHELL_SPECIAL = set("\\\"'`$&|;<>()*?[]{}~!#")
_INPUT_TEXT_SPLIT = re.compile(r"(?<=%)(?=s)")


def _escape_text_chunk(chunk):
    out = []
    for ch in chunk:
        if ch == " ":
            out.append("%s")
        elif ch in SHELL_SPECIAL:
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def escape_input_text(text):
    """adb shell input text の引数 (シェル断片) を作る。"""
    text = (text.replace("\r\n", " ")
                .replace("\r", " ")
                .replace("\n", " ")
                .replace("\t", " "))
    chunks = _INPUT_TEXT_SPLIT.split(text)
    if len(chunks) == 1:
        return _escape_text_chunk(chunks[0])
    return ";input text ".join(_escape_text_chunk(c) for c in chunks)


def _stderr_str(r):
    err = r.stderr or ""
    if isinstance(err, bytes):
        return err.decode(errors="replace")
    return err


class AdbTarget:
    """特定の adb 実行ファイル/端末シリアルに紐付いた adb ランナー。"""

    def __init__(self, adb_path="adb", serial=None, reconnect=None,
                 on_event=None, connect_timeout=60, retry_delay=2.0):
        self.adb_path = adb_path
        self.serial = serial
        self.reconnect = self.connect if reconnect is None else reconnect
        self.on_event = on_event
        self.connect_timeout = connect_timeout
        self.retry_delay = retry_delay
        self._reconnect_lock = threading.Lock()
        self._last_reconnect = None

    def _cmd(self, args, use_serial=True):
        cmd = [self.adb_path]
        if use_serial and self.serial:
            cmd += ["-s", self.serial]
        return cmd + list(args)

    def run(self, *args, timeout=30, text=True, use_serial=True, retry=True):
        """adb を実行し CompletedProcess を返す。

        rc≠0 かつ stderr が DEVICE_DOWN かつ retry なら、on_event 通知 →
        reconnect() → retry_delay 待ち → 同じコマンドを1回だけ再実行する。
        """
        cmd = self._cmd(args, use_serial=use_serial)
        kw = {"capture_output": True, "timeout": timeout}
        if text:
            kw["text"] = True
        r = subprocess.run(cmd, **kw)
        if retry and r.returncode != 0 and DEVICE_DOWN.search(_stderr_str(r)):
            with self._reconnect_lock:
                now = time.monotonic()
                interval = max(self.retry_delay or 0.0, 2.0)
                recent = (
                    self._last_reconnect is not None
                    and now - self._last_reconnect < interval)
                if not recent:
                    if self.on_event:
                        self.on_event(
                            "auto_reconnect", during=args[0] if args else "")
                    self.reconnect()
                    self._last_reconnect = time.monotonic()
            if self.retry_delay:
                time.sleep(self.retry_delay)
            r = subprocess.run(cmd, **kw)
        return r

    def __call__(self, *args, timeout=30):
        """adb() 互換: stdout を返し、rc≠0 で RuntimeError。"""
        r = self.run(*args, timeout=timeout)
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "").strip()
            raise RuntimeError(
                f"adb failed rc={r.returncode}"
                + (f": {detail}" if detail else ""))
        return r.stdout

    def connect(self, timeout=None):
        if not self.serial:
            return None
        return self.run("connect", self.serial, use_serial=False,
                        retry=False, timeout=timeout or self.connect_timeout)

    def disconnect(self, timeout=20):
        if not self.serial:
            return None
        return self.run("disconnect", self.serial, use_serial=False,
                        retry=False, timeout=timeout)
