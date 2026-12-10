# -*- coding: utf-8 -*-
"""设备绑定模块的回归测试。

这些用例只做**只读**检查，不写注册表、不重启设备，可以随时跑。
它们守的是两个真实踩过的坑：

1. Device class GUID 手写记错一位。Mouse 是 `4d36e96f`，而 `4d36e967`
   是 DiskDrive —— 写错的后果是枚举出硬盘，然后给磁盘挂上键盘过滤驱动
   并重启磁盘。所以 GUID 一律从注册表查，并把正确值钉死在这里。
2. 枚举结果里混进非键鼠设备。现在断言 list_all_present() 只产出键盘/鼠标。
"""
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import devbind as D


GUID_KEYBOARD = "{4d36e96b-e325-11ce-bfc1-08002be10318}"
GUID_MOUSE = "{4d36e96f-e325-11ce-bfc1-08002be10318}"
GUID_DISKDRIVE = "{4d36e967-e325-11ce-bfc1-08002be10318}"


def test_class_guid_keyboard():
    assert D.class_guid("keyboard") == GUID_KEYBOARD


def test_class_guid_mouse_is_not_diskdrive():
    got = D.class_guid("mouse")
    assert got == GUID_MOUSE
    assert got != GUID_DISKDRIVE, "Mouse 被解析成了 DiskDrive，会给硬盘挂键盘过滤驱动"


def test_class_guid_unknown_returns_none():
    assert D.class_guid("nonsense") is None


def test_guid_from_str_roundtrip():
    g = D._guid_from_str(GUID_MOUSE)
    assert g.Data1 == 0x4D36E96F
    assert g.Data2 == 0xE325
    assert g.Data3 == 0x11CE
    assert bytes(g.Data4) == bytes([0xBF, 0xC1, 0x08, 0x00, 0x2B, 0xE1, 0x03, 0x18])


def test_enumeration_only_returns_keyboard_and_mouse():
    for dev in D.list_all_present():
        assert dev.cls in ("keyboard", "mouse")
        upper = dev.instance_id.upper()
        assert not upper.startswith("SCSI\\"), "枚举结果里出现了磁盘设备"
        assert not upper.startswith("USBSTOR\\"), "枚举结果里出现了 U 盘类设备"
        assert not upper.startswith("NVME\\"), "枚举结果里出现了 NVMe 设备"


def test_bound_property_matches_upper_filters():
    for dev in D.list_all_present():
        assert dev.is_bound == (D.SERVICE_NAME in dev.upper_filters)


def test_remount_report_lines_include_reason():
    rep = D.RemountReport(ok=True, reason="已重新挂载 2 台设备", bound=2)
    lines = rep.to_lines()
    assert any("已重新挂载 2 台设备" in x for x in lines)
