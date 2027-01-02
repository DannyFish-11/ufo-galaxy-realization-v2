"""操作电脑的手,在真的 Windows 窗口上:点了真的点到、打的字真的进去、往下翻真的往下。

开一个真窗口(PowerShell 画的),它每 0.1 秒把自己的样子写进一个文件 —— 成没成看那个窗口自己怎么说,
不看动手的那一边报没报「成功」。只有真 Windows 上才跑。
"""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="要真的 Windows")

#: 两个窗口都有叫「保存」的按钮;后开的在上面。
WINDOW = r"""
param($out)
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$s = [ordered]@{ saved = 0; wrong = 0; asked = 0; menu = 0; text = ''; top = 0; key = ''; picked = ''; log = ''; ready = $false }
$below = New-Object Windows.Forms.Form -Property @{
  Text = '旁边的窗口'; Left = 700; Top = 60; Width = 260; Height = 200; StartPosition = 'Manual' }
$b0 = New-Object Windows.Forms.Button -Property @{ Text = '保存'; Left = 20; Top = 20; Width = 100 }
$b0.add_Click({ $s.wrong++ }); $below.Controls.Add($b0); $below.Show()
$f = New-Object Windows.Forms.Form -Property @{
  Text = '记事'; Left = 60; Top = 60; Width = 560; Height = 480; StartPosition = 'Manual'
  TopMost = $true; KeyPreview = $true }
$menu = New-Object Windows.Forms.MenuStrip
$file = New-Object Windows.Forms.ToolStripMenuItem -ArgumentList '文件'
$as = New-Object Windows.Forms.ToolStripMenuItem -ArgumentList '另存为'
$as.add_Click({ $s.menu++ }); [void]$file.DropDownItems.Add($as); [void]$menu.Items.Add($file); $f.Controls.Add($menu)
$b = New-Object Windows.Forms.Button -Property @{ Text = '保存'; Left = 20; Top = 40; Width = 100; Height = 30 }
$b.add_Click({ $s.saved++ }); $f.Controls.Add($b)
$q = New-Object Windows.Forms.Button -Property @{ Text = '问一句'; Left = 140; Top = 40; Width = 100; Height = 30 }
$q.add_Click({ $s.asked++; [void][Windows.Forms.MessageBox]::Show($f, '真的吗', '问') }); $f.Controls.Add($q)
$t = New-Object Windows.Forms.TextBox -Property @{ Left = 20; Top = 90; Width = 500; AccessibleName = '标题' }
$f.Controls.Add($t)
$l = New-Object Windows.Forms.ListBox -Property @{ Left = 20; Top = 130; Width = 500; Height = 280; SelectionMode = 'MultiExtended' }
1..300 | % { [void]$l.Items.Add("第 $_ 行") }; $f.Controls.Add($l)
$clock = [Diagnostics.Stopwatch]::StartNew()
$f.add_KeyDown({ $s.key = "$($_.KeyCode)"; $s.log += "$($_.KeyCode)+$($clock.ElapsedMilliseconds) " })
$f.add_KeyUp({ $s.log += "$($_.KeyCode)-$($clock.ElapsedMilliseconds) " })
$tick = New-Object Windows.Forms.Timer -Property @{ Interval = 100 }
$tick.add_Tick({
  $s.text = $t.Text; $s.top = $l.TopIndex; $s.picked = @($l.SelectedIndices) -join ','; $s.ready = $true
  try { [IO.File]::WriteAllText($out, ($s | ConvertTo-Json -Compress)) } catch {}
})
$tick.Start(); $f.add_Shown({ $f.Activate() }); [Windows.Forms.Application]::Run($f)
"""


class Window:
    def __init__(self, folder) -> None:
        self.out = folder / "state.json"
        script = folder / "window.ps1"
        script.write_text(WINDOW, encoding="utf-8-sig")
        self.proc = subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), str(self.out)]
        )
        self.until(lambda s: s["ready"], 60)
        # 让它到前台:真的点一下它空着的地方(标题栏)
        import ctypes

        user32 = ctypes.windll.user32
        user32.SetCursorPos(300, 75)
        user32.mouse_event(2, 0, 0, 0, 0)
        user32.mouse_event(4, 0, 0, 0, 0)
        time.sleep(0.5)

    def now(self) -> dict:
        try:
            return json.loads(self.out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"ready": False}

    def until(self, good, wait: float = 3.0) -> dict:
        end = time.monotonic() + wait
        while time.monotonic() < end:
            s = self.now()
            if s["ready"] and good(s):
                return s
            time.sleep(0.05)
        return self.now()


@pytest.fixture()
def window(tmp_path):
    w = Window(tmp_path)
    assert w.now()["ready"], "那个窗口没开起来"
    yield w
    w.proc.kill()
    w.proc.wait(10)


def act(action, **params):
    """跟操作电脑的循环走同一条路。"""
    from core.computer_use_loop import _act_on_this_desktop

    out = asyncio.run(_act_on_this_desktop(action, params))
    print(action, params, "→", out)
    return out or {}


def test_a_click_lands(window):
    out = act("click", x=60 + 20 + 60, y=60 + 31 + 40 + 15)
    assert out["success"] and window.until(lambda s: s["saved"])["saved"] == 1


def test_what_is_typed_gets_in(window):
    act("click", x=300, y=60 + 31 + 100)
    out = act("type", text="你好 abc🙂")
    assert out["success"] and window.until(lambda s: s["text"] == "你好 abc🙂")["text"] == "你好 abc🙂"


@pytest.mark.parametrize(
    "said, seen", [("enter", "Return"), ("pagedown", "Next"), ("PageUp", "PageUp"), ("escape", "Escape")]
)
def test_a_key_by_any_of_its_names(window, said, seen):
    act("click", x=300, y=191)  # 光标放进输入框:停在按钮上的话,回车会被按钮吃掉
    out = act("press_key", key=said)
    assert out["success"] and window.until(lambda s: s["key"] == seen)["key"] == seen


def test_scrolling_goes_the_way_it_was_told(window):
    at = {"x": 300, "y": 300}
    down = act("scroll", clicks=-5, **at)
    far = window.until(lambda s: s["top"] >= 10)["top"]
    assert down["success"] and far >= 10, f"往下 5 格,列表停在第 {far} 行"
    act("scroll", clicks=3, **at)
    assert window.until(lambda s: s["top"] < far)["top"] < far


def test_a_button_by_its_name_in_the_window_in_front(window):
    out = act("find_and_click", name="保存")
    s = window.until(lambda s: s["saved"])
    assert out["success"] and (s["saved"], s["wrong"]) == (1, 0), s


def read():
    from core.desktop_automation import controls_in_front

    return asyncio.run(controls_in_front(10))


def what_is_in_front() -> str:
    """读不到的时候,说清楚当时最前面是什么。"""
    from core import desktop_automation as da

    def ask():
        ui = da._uia_open().uia
        began = time.monotonic()
        try:
            seen = ui.read_controls()
        except Exception as exc:  # noqa: BLE001
            seen = repr(exc)
        names = [ui.uia.ElementFromHandle(h).CurrentName for h in ui.front_windows()]
        return f"{names} 用了 {time.monotonic() - began:.1f} 秒: {seen}"

    return da._uia_thread.submit(ask).result(30)


def one(graph, role, name):
    found = [n for n in graph.root.children if (n.role, n.label) == (role, name)]
    assert len(found) == 1, graph.to_prompt()
    return found[0]


def test_the_list_says_what_is_there_and_only_in_front(window):
    began = time.monotonic()
    graph = read()
    print(f"读一次 {time.monotonic() - began:.2f} 秒\n{graph.to_prompt()}")
    assert graph.app == "记事"
    save = one(graph, "button", "保存").bounds  # 旁边那个窗口的「保存」不在里面
    assert act("click", x=save.center()[0], y=save.center()[1])["success"]  # 清单上的坐标就是屏幕坐标
    assert window.until(lambda s: s["saved"])["saved"] == 1


def test_by_what_the_list_gave(window):
    title = one(read(), "edit", "标题")
    out = act("find_and_type", ref=title.node_id, name=title.label, text="第一行")
    assert out["success"] and window.until(lambda s: s["text"] == "第一行")["text"] == "第一行"
    act("find_and_type", ref=title.node_id, name=title.label, text=",接着写")
    assert window.until(lambda s: "写" in s["text"])["text"] == "第一行,接着写"


def test_a_menu_that_opened_is_on_the_list(window):
    file = one(read(), "menuitem", "文件")
    assert act("find_and_click", ref=file.node_id, name=file.label)["success"]
    time.sleep(0.8)
    there = one(read(), "menuitem", "另存为")
    assert act("find_and_click", ref=there.node_id, name=there.label)["success"]
    assert window.until(lambda s: s["menu"])["menu"] == 1


def test_a_button_that_asks_something_does_not_hang_the_hand(window):
    """按下去弹出「真的吗」:要等框关了那一下才算完的程序很多,不能一直等它。"""
    ask = one(read(), "button", "问一句")
    began = time.monotonic()
    assert act("find_and_click", ref=ask.node_id, name=ask.label)["success"]
    assert time.monotonic() - began < 8 and window.until(lambda s: s["asked"])["asked"] == 1
    time.sleep(0.5)
    box = read()  # 弹出来的那个框也读得到,照样按得下去
    assert box is not None, what_is_in_front()
    yes = next(n for n in box.root.children if n.role == "button" and n.label in ("OK", "确定"))
    assert act("find_and_click", ref=yes.node_id, name=yes.label)["success"]
    time.sleep(0.5)
    assert one(read(), "button", "保存")


def test_what_is_gone_is_not_swapped_for_something_alike(window):
    save = one(read(), "button", "保存")
    window.proc.kill()
    window.proc.wait(10)
    time.sleep(0.5)
    out = act("find_and_click", ref=save.node_id, name=save.label)
    assert not out["success"] and "没有「保存」" in out["error"], out


def test_the_simple_things_it_does_while_talking(window):
    from core import desktop_simple

    def do(*what):
        done = asyncio.run(desktop_simple.do(*what))
        print(what, "→", done)
        return done

    assert do("点", "保存").ok and window.until(lambda s: s["saved"])["saved"] == 1
    assert do("输入", "标题", "你好").ok and window.until(lambda s: s["text"] == "你好")["text"] == "你好"
    assert do("翻页", "下").ok and window.until(lambda s: s["top"])["top"] > 0
    assert not do("点", "没有这个").ok


def test_double_click_shortcut_and_drag(window, monkeypatch):
    """选中了没有,看接着打的字把什么换掉了。这几样要人点头(整件事问一次),这里没有人,替他答应。"""
    from core import approval_gate

    async def yes(*_a):
        return approval_gate.NodeGateVerdict(True)

    monkeypatch.setattr(approval_gate, "gate_node_call", yes)
    at = one(read(), "edit", "标题").bounds
    left, middle = at.x + 12, at.center()[1]
    act("click", x=left, y=middle)
    act("type", text="hello")
    assert act("double_click", x=left, y=middle)["success"]
    act("type", text="first")
    assert window.until(lambda s: s["text"] == "first")["text"] == "first"
    # 这个老式输入框不认 Ctrl+A,只看它收没收到:收到 A 又没打出一个 a,就是两个键一起按下去的
    assert act("hotkey", keys=["ctrl", "a"])["success"] and window.until(lambda s: s["key"] == "A")["key"] == "A"
    assert window.now()["text"] == "first"
    assert act("hotkey", keys=["shift", "home"])["success"]
    act("type", text="second")
    assert window.until(lambda s: s["text"] == "second")["text"] == "second"
    end = {"to_x": at.x + 2, "to_y": middle}
    assert act("drag", from_x=at.x + 300, from_y=middle, **end)["success"]
    act("type", text="third")
    assert window.until(lambda s: s["text"] == "third")["text"] == "third"


@pytest.fixture()
def he_agrees(monkeypatch):
    from core import approval_gate

    async def yes(*_a):
        return approval_gate.NodeGateVerdict(True)

    monkeypatch.setattr(approval_gate, "gate_node_call", yes)


def edges(log: str) -> dict:
    """那个窗口自己记的:哪个键第几毫秒按下、第几毫秒松开。"""
    found: dict = {}
    for name, sign, ms in re.findall(r"(\w+)([+-])(\d+)", log):
        found.setdefault(name + sign, int(ms))
    return found


def test_two_keys_held_over_each_other(window, he_agrees):
    out = act(
        "together",
        moves=[{"at": 0, "for": 900, "key": "w"}, {"at": 300, "for": 300, "key": "d"}, {"at": 0, "key": "left"}],
    )
    assert out["success"], out
    seen = edges(window.until(lambda s: "W-" in s["log"])["log"])
    print(seen)
    assert seen["W+"] < seen["D+"] < seen["D-"] < seen["W-"] and "Left-" in seen
    assert 800 <= seen["W-"] - seen["W+"] <= 1200 and 200 <= seen["D+"] - seen["W+"] <= 500


def test_ctrl_held_while_it_clicks_three_rows(window, he_agrees):
    clicks = [{"at": 100 + 250 * n, "click": [200, 60 + 31 + 130 + 8 + 16 * row]} for n, row in enumerate((0, 2, 5))]
    out = act("together", moves=[{"at": 0, "for": 900, "key": "ctrl"}, *clicks])
    picked = window.until(lambda s: s["picked"].count(",") == 2)["picked"].split(",")
    assert out["success"] and len(picked) == 3, picked


def test_dragging_along_a_path_selects_what_it_passes(window, he_agrees):
    act("click", x=300, y=191)
    act("type", text="hello world")
    y = one(read(), "edit", "标题").bounds.center()[1]
    out = act("together", moves=[{"for": 300, "path": [[400, y], [200, y], [60 + 8 + 21, y]], "button": "left"}])
    act("type", text="x")
    assert out["success"] and window.until(lambda s: s["text"] == "x")["text"] == "x"


def test_another_window_in_front_stops_it_and_lets_go(window, he_agrees):
    """点出一个框来了:后面的回车不能按到那个框上,按着的键要松开。"""
    import ctypes

    ask = one(read(), "button", "问一句").bounds.center()
    out = act(
        "together",
        moves=[{"at": 0, "for": 3000, "key": "shift"}, {"at": 100, "click": list(ask)}, {"at": 2000, "key": "enter"}],
    )
    assert not out["success"] and "换了别的窗口" in out["error"], out
    assert window.until(lambda s: s["asked"])["asked"] == 1
    time.sleep(2.5)  # 排在第 2 秒的那个回车,真按了的话框早关了
    box = read()
    assert box is not None and box.app == "问", what_is_in_front()
    assert not ctypes.windll.user32.GetAsyncKeyState(0x10) & 0x8000


def test_a_whole_job_remembers_what_it_saw_and_how_it_went(window, monkeypatch):
    """整条循环:真截图、真控件、真动手;只有模型的回答是写好的。"""
    import base64
    import io
    import types

    from PIL import ImageGrab

    from core.computer_use_loop import ComputerUseLoop
    from core.perception.desktop_perception_store import get_desktop_perception_store

    monkeypatch.setenv("GALAXY_CU_MEMORY", "0")
    out = io.BytesIO()
    ImageGrab.grab().convert("RGB").save(out, "JPEG")
    store = get_desktop_perception_store()
    store.resume()
    store.update_frame(base64.b64encode(out.getvalue()).decode(), mime="image/jpeg", source="screen")

    replies = [
        [{"action": "type", "on": "标题", "text": "一月", "note": "列表从第 1 行开始"}],
        [{"action": "click", "on": "保存"}],
        [{"action": "zoom", "step": 1}],
        [{"action": "done", "result": "存好了"}],
    ]
    asked = []

    class Model:
        async def chat(self, *, messages, **_):
            asked.append(messages[-1]["content"])
            return types.SimpleNamespace(content=json.dumps(replies[min(len(asked), len(replies)) - 1]))

    result = asyncio.run(ComputerUseLoop(router=Model()).run("填标题,存一下"))
    print(result)
    s = window.until(lambda s: s["saved"])
    assert (s["text"], s["saved"], s["wrong"]) == ("一月", 1, 0), s
    assert result["stop_reason"] == "done" and result["notes"] == ["列表从第 1 行开始"]
    assert result["way"] == "[powershell.exe] 输入到「标题」 → 点「保存」"
    assert "列表从第 1 行开始" in asked[1][0]["text"]
    assert any("你要翻看的:第1步" in p.get("text", "") for p in asked[3])
