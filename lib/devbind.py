"""Windows 设备绑定：给 AnyKey 过滤驱动重新挂载当前键鼠。

## 为什么需要这个模块

AnyKey 的过滤驱动靠 `UpperFilters` 注册表值挂在设备栈上。这个值有**两个**
可写位置：

  * 设备实例键 `HKLM\\SYSTEM\\CurrentControlSet\\Enum\\<DeviceInstance>`
  * 设备类键   `HKLM\\SYSTEM\\CurrentControlSet\\Control\\Class\\{ClassGUID}`

本项目只用**设备实例级**（每个 devnode 单独绑定）。代价是绑定绑在具体的
USB 端口上：换个口、换个 HUB、或者 Windows 功能更新重新枚举 USB，都会产生
新的 devnode，旧绑定留在已经不存在的旧键上，驱动于是看不到当前设备。

## 为什么"只写注册表"不够

`UpperFilters` 只在**设备启动**（StartDevice）时被读取一次。设备已经在跑，
往注册表里写值不会让已加载的 devnode 重新读它 —— 这正是"点刷新没反应"的
真实原因。所以重新挂载必须是三步：

    写 UpperFilters  ->  重启该设备（pnputil /restart-device）  ->  驱动重新 Attach

重启设备会有 1-3 秒该设备不可用，因此每台设备单独做、失败立即回滚
（写回原值 + 再重启一次）。**任何时刻都不允许留下指向起不来的驱动的绑定**。

## 权限

读 Enum 键普通用户可以；写需要管理员（实测 ACL：BUILTIN\\Administrators
= FullControl）。所以真正的写操作跑在一个提权子进程里（`gui/main.py
--remount-devices`），本模块既被 GUI 用来"检测"，也被那个子进程用来"执行"。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import os
import subprocess
import time
import winreg
from dataclasses import dataclass, field

SERVICE_NAME = "anykey_flt"

# 设备类 GUID 一律从注册表查，不硬编码。
# 教训（2026-12-10 实测）：手写这个 GUID 极易记错 —— Mouse 是 4d36e96f，
# 而 4d36e967 是 DiskDrive。写错一位就会把硬盘当鼠标处理（给磁盘挂键盘
# 过滤驱动 + 重启磁盘），后果是灾难性的。所以这里以注册表的 Class 值为
# 唯一真值，查不到就报错，绝不猜。
_CLASS_NAMES = {"keyboard": "Keyboard", "mouse": "Mouse"}

_ENUM_ROOT = r"SYSTEM\CurrentControlSet\Enum"
_CONTROL_CLASS_ROOT = r"SYSTEM\CurrentControlSet\Control\Class"

_class_guid_cache = {}


def class_guid(cls: str):
    """按类名（keyboard / mouse）从注册表查出 ClassGUID；查不到返回 None。"""
    if cls in _class_guid_cache:
        return _class_guid_cache[cls]
    want = _CLASS_NAMES.get(cls)
    if not want:
        return None
    guid = None
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _CONTROL_CLASS_ROOT) as root:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                if not sub.startswith("{"):
                    continue
                try:
                    with winreg.OpenKey(root, sub) as sk:
                        name, _ = winreg.QueryValueEx(sk, "Class")
                except OSError:
                    continue
                if str(name).strip().lower() == want.lower():
                    guid = sub
                    break
    except OSError:
        return None
    if guid:
        _class_guid_cache[cls] = guid
    return guid

# ── SetupAPI / CfgMgr32 ──
_setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
_cfgmgr32 = ctypes.WinDLL("cfgmgr32", use_last_error=True)

DIGCF_PRESENT = 0x02
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
ERROR_NO_MORE_ITEMS = 259

SPDRP_DEVICEDESC = 0x00
SPDRP_FRIENDLYNAME = 0x0C

CR_SUCCESS = 0


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", w.DWORD),
        ("Data2", w.WORD),
        ("Data3", w.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", w.DWORD),
        ("ClassGuid", GUID),
        ("DevInst", w.DWORD),
        ("Reserved", ctypes.c_void_p),
    ]


def _guid_from_str(s: str) -> GUID:
    """'{4d36e96b-e325-11ce-bfc1-08002be10318}' -> GUID"""
    body = s.strip().strip("{}")
    parts = body.split("-")
    g = GUID()
    g.Data1 = int(parts[0], 16)
    g.Data2 = int(parts[1], 16)
    g.Data3 = int(parts[2], 16)
    tail = parts[3] + parts[4]
    for i in range(8):
        g.Data4[i] = int(tail[i * 2:i * 2 + 2], 16)
    return g


_setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
_setupapi.SetupDiGetClassDevsW.argtypes = [
    ctypes.POINTER(GUID), ctypes.c_wchar_p, ctypes.c_void_p, w.DWORD]
_setupapi.SetupDiEnumDeviceInfo.restype = w.BOOL
_setupapi.SetupDiEnumDeviceInfo.argtypes = [
    ctypes.c_void_p, w.DWORD, ctypes.POINTER(SP_DEVINFO_DATA)]
_setupapi.SetupDiDestroyDeviceInfoList.restype = w.BOOL
_setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
_setupapi.SetupDiGetDeviceRegistryPropertyW.restype = w.BOOL
_setupapi.SetupDiGetDeviceRegistryPropertyW.argtypes = [
    ctypes.c_void_p, ctypes.POINTER(SP_DEVINFO_DATA), w.DWORD,
    ctypes.POINTER(w.DWORD), ctypes.c_void_p, w.DWORD, ctypes.POINTER(w.DWORD)]

_cfgmgr32.CM_Get_Device_IDW.restype = ctypes.c_ulong
_cfgmgr32.CM_Get_Device_IDW.argtypes = [
    w.DWORD, ctypes.c_wchar_p, w.ULONG, w.ULONG]
_cfgmgr32.CM_Locate_DevNodeW.restype = ctypes.c_ulong
_cfgmgr32.CM_Locate_DevNodeW.argtypes = [
    ctypes.POINTER(w.DWORD), ctypes.c_wchar_p, w.ULONG]
_cfgmgr32.CM_Get_DevNode_Status.restype = ctypes.c_ulong
_cfgmgr32.CM_Get_DevNode_Status.argtypes = [
    ctypes.POINTER(w.DWORD), ctypes.POINTER(w.DWORD), w.DWORD, w.ULONG]


@dataclass
class DeviceBinding:
    """一台在场设备及其当前的 UpperFilters。"""
    instance_id: str
    cls: str              # "keyboard" | "mouse"
    name: str
    upper_filters: list = field(default_factory=list)
    # 是否需要重启设备才生效（写入成功后置 True，供报告使用）
    restarted: bool = False
    error: str = ""

    @property
    def is_bound(self) -> bool:
        return SERVICE_NAME in self.upper_filters

    @property
    def raw_upper(self) -> str:
        return ",".join(self.upper_filters) if self.upper_filters else "(none)"


def _decode_utf16z_list(raw):
    """SetupAPI 返回的 UTF-16 字符串二进制 -> list[str]（REG_SZ 得 1 项）。"""
    if not raw:
        return []
    try:
        text = raw.decode("utf-16-le", errors="ignore")
    except Exception:
        return []
    out = []
    for part in text.split("\x00"):
        part = part.strip()
        if part:
            out.append(part)
    return out


def _device_name(hdev, data) -> str:
    buf = ctypes.create_string_buffer(1024)
    need = w.DWORD()
    for prop in (SPDRP_FRIENDLYNAME, SPDRP_DEVICEDESC):
        ok = _setupapi.SetupDiGetDeviceRegistryPropertyW(
            hdev, ctypes.byref(data), prop, None,
            ctypes.cast(buf, ctypes.c_void_p), 1024, ctypes.byref(need))
        if ok and need.value:
            name = _decode_utf16z_list(buf.raw[:need.value])
            if name:
                return name[0]
    return ""


def read_upper_filters(instance_id: str):
    """读设备实例键上的 UpperFilters；不存在返回空列表。"""
    path = _ENUM_ROOT + "\\" + instance_id
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, "UpperFilters")
            return [str(x) for x in val] if isinstance(val, (list, tuple)) else [str(val)]
    except FileNotFoundError:
        return []
    except OSError:
        return []


def list_present_devices(cls: str):
    """枚举在场（DIGCF_PRESENT）的键盘或鼠标设备实例。只读，无需管理员。"""
    guid_str = class_guid(cls)
    if not guid_str:
        return []
    guid = _guid_from_str(guid_str)
    hdev = _setupapi.SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, DIGCF_PRESENT)
    if not hdev or hdev == INVALID_HANDLE_VALUE:
        return []

    out = []
    try:
        i = 0
        while True:
            data = SP_DEVINFO_DATA()
            data.cbSize = ctypes.sizeof(SP_DEVINFO_DATA)
            if not _setupapi.SetupDiEnumDeviceInfo(hdev, i, ctypes.byref(data)):
                err = ctypes.get_last_error()
                if err == ERROR_NO_MORE_ITEMS or err == 0:
                    break
                break
            i += 1

            idbuf = ctypes.create_unicode_buffer(512)
            if _cfgmgr32.CM_Get_Device_IDW(data.DevInst, idbuf, 512, 0) != CR_SUCCESS:
                continue
            instance_id = idbuf.value
            if not instance_id:
                continue
            out.append(DeviceBinding(
                instance_id=instance_id,
                cls=cls,
                name=_device_name(hdev, data),
                upper_filters=read_upper_filters(instance_id),
            ))
    finally:
        _setupapi.SetupDiDestroyDeviceInfoList(hdev)
    return out


def list_all_present():
    """所有在场的键盘 + 鼠标（键盘在前）。"""
    return list_present_devices("keyboard") + list_present_devices("mouse")


def find_unbound():
    """在场但没挂上 anykey_flt 的设备。"""
    return [d for d in list_all_present() if not d.is_bound]


class _SERVICE_STATUS(ctypes.Structure):
    _fields_ = [
        ("dwServiceType", w.DWORD),
        ("dwCurrentState", w.DWORD),
        ("dwControlsAccepted", w.DWORD),
        ("dwWin32ExitCode", w.DWORD),
        ("dwServiceSpecificExitCode", w.DWORD),
        ("dwCheckPoint", w.DWORD),
        ("dwWaitHint", w.DWORD),
    ]


SERVICE_RUNNING = 4


def service_state():
    """(服务是否存在, 是否 Running)。

    直接用 SCM 查，不依赖 pywin32 —— 这个判断是"能不能写绑定"的硬门禁，
    宁可多写几行 ctypes，也不能因为缺个可选依赖就误判成"未运行"而卡死修复，
    或者反过来误判成"已运行"而写出让设备起不来的绑定。
    """
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    advapi32.OpenSCManagerW.restype = ctypes.c_void_p
    advapi32.OpenSCManagerW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, w.DWORD]
    advapi32.OpenServiceW.restype = ctypes.c_void_p
    advapi32.OpenServiceW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, w.DWORD]
    advapi32.QueryServiceStatus.restype = w.BOOL
    advapi32.QueryServiceStatus.argtypes = [ctypes.c_void_p, ctypes.POINTER(_SERVICE_STATUS)]
    advapi32.CloseServiceHandle.argtypes = [ctypes.c_void_p]
    advapi32.CloseServiceHandle.restype = w.BOOL

    SC_MANAGER_CONNECT = 0x0001
    SERVICE_QUERY_STATUS = 0x0004

    hscm = advapi32.OpenSCManagerW(None, None, SC_MANAGER_CONNECT)
    if not hscm:
        return (False, False)
    try:
        hs = advapi32.OpenServiceW(hscm, SERVICE_NAME, SERVICE_QUERY_STATUS)
        if not hs:
            return (False, False)
        try:
            st = _SERVICE_STATUS()
            if not advapi32.QueryServiceStatus(hs, ctypes.byref(st)):
                return (True, False)
            return (True, int(st.dwCurrentState) == SERVICE_RUNNING)
        finally:
            advapi32.CloseServiceHandle(hs)
    finally:
        advapi32.CloseServiceHandle(hscm)


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def write_upper_filters(instance_id: str, values) -> tuple:
    """覆盖写设备实例键的 UpperFilters。values 为空 -> 删除该值。

    返回 (ok, err)。这一步只改注册表，**不重启设备，不会立刻生效**。
    """
    path = _ENUM_ROOT + "\\" + instance_id
    values = [v for v in (values or []) if v]
    try:
        with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, path, 0,
                winreg.KEY_READ | winreg.KEY_WRITE) as k:
            if values:
                winreg.SetValueEx(k, "UpperFilters", 0, winreg.REG_MULTI_SZ, values)
            else:
                try:
                    winreg.DeleteValue(k, "UpperFilters")
                except FileNotFoundError:
                    pass
        return (True, "")
    except PermissionError:
        return (False, "拒绝访问（需要管理员权限）")
    except FileNotFoundError:
        return (False, "设备注册表键不存在")
    except OSError as e:
        return (False, f"写入失败：{e}")


def add_binding(instance_id: str) -> tuple:
    """把 anykey_flt 追加到该设备的 UpperFilters 末尾（不破坏已有过滤驱动顺序）。"""
    cur = read_upper_filters(instance_id)
    if SERVICE_NAME in cur:
        return (True, "")
    return write_upper_filters(instance_id, cur + [SERVICE_NAME])


def restart_device(instance_id: str, timeout: int = 25) -> tuple:
    """重启单个设备，让 StartDevice 重新读 UpperFilters。

    对应设备管理器里的"禁用/启用"，但一步完成。设备会短暂离线。
    返回 (ok, output)。需要管理员。
    """
    try:
        cp = subprocess.run(
            ["pnputil", "/restart-device", instance_id],
            capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        return (False, "找不到 pnputil.exe")
    except subprocess.TimeoutExpired:
        return (False, "重启设备超时")
    except Exception as e:
        return (False, f"调用 pnputil 失败：{e}")

    try:
        text = (cp.stdout + cp.stderr).decode("mbcs", errors="replace").strip()
    except Exception:
        text = ""
    return (cp.returncode == 0, text)


def problem_code(instance_id: str):
    """设备的 Problem code；0 = 正常启动。None = 查不到（设备可能不在场）。"""
    devinst = w.DWORD()
    rc = _cfgmgr32.CM_Locate_DevNodeW(
        ctypes.byref(devinst), instance_id, 0)
    if rc != CR_SUCCESS:
        return None
    status = w.DWORD()
    problem = w.DWORD()
    rc = _cfgmgr32.CM_Get_DevNode_Status(
        ctypes.byref(status), ctypes.byref(problem), devinst.value, 0)
    if rc != CR_SUCCESS:
        return None
    return int(problem.value)


@dataclass
class RemountReport:
    ok: bool = False
    reason: str = ""
    bound: int = 0
    failed: int = 0
    rolled_back: int = 0
    steps: list = field(default_factory=list)
    devices: list = field(default_factory=list)

    def to_lines(self):
        lines = list(self.steps)
        if self.reason:
            lines.append("结果：" + self.reason)
        return lines


def remount(instance_ids=None, settle_seconds: float = 1.2) -> RemountReport:
    """完整的"重新挂载"：写绑定 -> 重启设备 -> 校验 ->（失败则回滚）。

    instance_ids: 指定要处理的设备；None = 自动处理所有"在场未绑定"的设备。
    同一物理设备的多个接口会各处理一次（与逐 devnode 绑定的语义一致）。

    顺序：鼠标先、键盘后。这样即使键盘在重启中出问题，鼠标仍可用；
    而且 GUI 还在跑，用户可以继续操作。
    """
    rep = RemountReport()

    exists, running = service_state()
    if not exists:
        rep.reason = f"驱动服务 {SERVICE_NAME} 未安装，拒绝写绑定"
        return rep
    if not running:
        rep.reason = f"驱动服务 {SERVICE_NAME} 未运行，写绑定会让设备起不来"
        return rep
    if not is_admin():
        rep.reason = "需要管理员权限才能写设备注册表"
        return rep

    targets = [d for d in list_all_present() if not d.is_bound]
    if instance_ids is not None:
        wanted = {i.lower() for i in instance_ids}
        targets = [d for d in targets if d.instance_id.lower() in wanted]

    if not targets:
        rep.ok = True
        rep.reason = "没有需要重新挂载的设备"
        rep.steps.append(rep.reason)
        return rep

    # 鼠标先、键盘后
    targets.sort(key=lambda d: 0 if d.cls == "mouse" else 1)

    for dev in targets:
        orig = list(dev.upper_filters)
        tag = f"[{dev.cls}] {dev.name or dev.instance_id}"

        ok, err = add_binding(dev.instance_id)
        if not ok:
            rep.failed += 1
            dev.error = err
            rep.steps.append(f"{tag}：写绑定失败 - {err}")
            rep.devices.append(dev)
            continue

        ok, out = restart_device(dev.instance_id)
        if ok:
            time.sleep(settle_seconds)
        code = problem_code(dev.instance_id)

        if ok and code == 0:
            rep.bound += 1
            dev.restarted = True
            rep.steps.append(f"{tag}：已挂载（重启设备成功）")
            rep.devices.append(dev)
            continue

        # 失败：回滚到原值，再重启一次恢复设备
        detail = out or (f"problem code={code}" if code is not None else "设备未回到正常状态")
        rb_ok, rb_err = write_upper_filters(dev.instance_id, orig)
        restart_device(dev.instance_id)
        time.sleep(settle_seconds)
        code2 = problem_code(dev.instance_id)

        dev.error = detail
        rep.failed += 1
        if rb_ok and code2 == 0:
            rep.rolled_back += 1
            rep.steps.append(f"{tag}：重启失败（{detail}），已回滚并恢复")
        else:
            rep.steps.append(
                f"{tag}：重启失败（{detail}）；回滚={'成功' if rb_ok else '失败 ' + rb_err}，"
                f"当前 problem code={code2}")
        rep.devices.append(dev)
        # 一台失败就停：避免把剩下设备的可用性一起赌进去
        break

    rep.ok = (rep.failed == 0 and rep.bound > 0)
    if rep.failed == 0:
        rep.reason = f"已重新挂载 {rep.bound} 台设备"
    elif rep.bound:
        rep.reason = f"成功 {rep.bound} 台，失败 {rep.failed} 台（已回滚 {rep.rolled_back} 台）"
    else:
        rep.reason = f"失败 {rep.failed} 台（已回滚 {rep.rolled_back} 台）"
    return rep


# ──────────────────────────────────────────────
# 提权通道
# ──────────────────────────────────────────────
# 写 Enum 键需要管理员，而 GUI 是普通权限进程，UAC 无法"提升"当前进程。
# 所以做法是：用 runas 再启动一个**自己**（同一个 exe），带 --remount-devices
# 参数，由那个实例完成写入并回报；GUI 等它退出后读报告。
#
# 关键：子进程启动时必须绕过主程序开头的单实例 mutex 检查，否则它会因为
# "已有实例"直接退出。gui/main.py 在 _ensure_single_instance() 之前分流。

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_NOASYNC = 0x00000100
SW_HIDE = 0
ERROR_CANCELLED = 1223


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", w.DWORD),
        ("fMask", ctypes.c_ulong),
        ("hwnd", ctypes.c_void_p),
        ("lpVerb", ctypes.c_wchar_p),
        ("lpFile", ctypes.c_wchar_p),
        ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory", ctypes.c_wchar_p),
        ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", ctypes.c_wchar_p),
        ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", w.DWORD),
        ("hIcon", ctypes.c_void_p),
        ("hProcess", ctypes.c_void_p),
    ]


def build_self_command(extra_args):
    """构造"启动自身"的 (exe, 参数字符串)，用于提权子进程。

    打包后 sys.executable 就是 anykey-gui.exe；开发模式下是 python.exe，
    需要把 gui/main.py 作为第一个参数补上。
    """
    import sys
    params = list(extra_args)
    exe = sys.executable
    if not getattr(sys, "frozen", False):
        here = os.path.dirname(os.path.abspath(__file__))
        root = os.path.dirname(here)
        params = [os.path.join(root, "gui", "main.py")] + params
    quoted = " ".join(('"%s"' % a) if (" " in a or not a) else a for a in params)
    return exe, quoted


def run_elevated_remount(instance_ids=None, report_path=None, timeout_ms=180000):
    """以管理员身份运行自身完成重挂，等它结束。

    返回 (status, report_or_None, detail)：
      status = "ok" | "cancelled" | "error"
      report = 由子进程写回的 dict（含 ok / reason / steps）
    """
    import json
    import sys
    import tempfile

    if report_path is None:
        fd, report_path = tempfile.mkstemp(prefix="anykey_remount_", suffix=".json")
        os.close(fd)
        try:
            os.unlink(report_path)
        except OSError:
            pass

    args = ["--remount-devices", "--report", report_path]
    for i in (instance_ids or []):
        args += ["--device", i]

    exe, params = build_self_command(args)

    kernel32 = ctypes.windll.kernel32
    shell32 = ctypes.windll.shell32
    shell32.ShellExecuteExW.restype = ctypes.wintypes.BOOL

    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ctypes.sizeof(_SHELLEXECUTEINFOW)
    sei.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC
    sei.lpVerb = "runas"
    sei.lpFile = exe
    sei.lpParameters = params
    sei.lpDirectory = os.path.dirname(exe)
    sei.nShow = SW_HIDE

    ok = shell32.ShellExecuteExW(ctypes.byref(sei))
    if not ok:
        err = ctypes.get_last_error()
        ctypes.set_last_error(0)
        if err == ERROR_CANCELLED:
            return ("cancelled", None, "已取消授权")
        return ("error", None, f"无法启动提权进程（GetLastError={err}）")

    hproc = sei.hProcess
    if not hproc:
        return ("error", None, "提权进程句柄无效")

    try:
        wait = kernel32.WaitForSingleObject(ctypes.c_void_p(hproc), w.DWORD(timeout_ms))
        if wait == 0x102:  # WAIT_TIMEOUT
            return ("error", None, "等待提权进程超时")
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(hproc))

    report = None
    try:
        with open(report_path, "r", encoding="utf-8") as f:
            report = json.load(f)
    except Exception as e:
        return ("error", None, f"提权进程未产出报告：{e}")
    finally:
        try:
            os.unlink(report_path)
        except OSError:
            pass

    return ("ok", report, "")
