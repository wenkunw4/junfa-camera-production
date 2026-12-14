"""截图适配器（v2 增强：支持 camera 和 screenshot 两种 source）

WHY: 选 ffmpeg 而非 opencv-python，因为 ffmpeg 在 RTSP 重连 / 编码兼容性上
     更稳定，且业界事实标准出问题时好查。截图本身不重试（每次都是不同时间的帧），
     连续失败 N 次才标记点位无效。

v2 增强：
- source="camera"：原 ffmpeg 拉 RTSP 摄像头（生产）
- source="screenshot"：用 mss 截桌面（开发/调试）
- Windows 兼容：subprocess 用列表，ffmpeg 自动找 ffmpeg.exe
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from src.config import ScreenshotConfig
from src.feishu_constants import POINT_STATUS_INACTIVE
from src.utils import (
    RTSPError,
    RTSPTimeoutError,
    get_logger,
)

if TYPE_CHECKING:
    from src.feishu_api import FeishuAPI

log = get_logger("rtsp")


class LocalFaultError(RTSPError):
    """本机故障（ffmpeg 缺失、磁盘写不进、mss 没装），**不是摄像头的问题**

    WHY 要单独一个类型：这类故障会让本机**所有**点位同时失败。按原逻辑，
    ffmpeg 一丢，整个地块几十个点位会被挨个写成「无效」—— 一次缺文件毁掉
    整个小区的配置，修好之后还得人工一条条改回来。
    本机故障只报错、不计点位失败、不停用任何点位。
    """


#: 从错误文案里认出本机故障。用的串正是 _classify_ffmpeg_error 和
#: 各截图分支已经在产出的，不另造一套措辞。
_LOCAL_FAULT_MARKERS = (
    "找不到 ffmpeg",
    "screenshot 模式未初始化",
    "未安装 mss",
    "写文件失败",
    "no space left",
    "磁盘",
    "permission denied",
    "errno 28",
)


def _is_local_fault(err: str) -> bool:
    low = str(err).lower()
    return any(m.lower() in low for m in _LOCAL_FAULT_MARKERS)


#: RTSP 地址里能靠肉眼发现的常见录入错误。
#: WHY: 现场装机连撞两次 —— 先是 "admin: pwd@host/:554" 里的空格和多余斜杠
#: 导致「路径不存在」，改对后又撞鉴权。而日志只给一句 "rc=3419392776"，
#: 运维会先去查网络和摄像头，很久才想到是表格里填错了。
#: 只告警不自动改：密码里真有空格或特殊字符是合法的，代码不该替人做主。
def _lint_rtsp_url(url: str) -> list[str]:
    """检查 RTSP 地址里的常见录入错误，返回人话描述的问题列表"""
    if not url:
        return []
    problems: list[str] = []
    if not url.startswith("rtsp://"):
        problems.append(f"不以 rtsp:// 开头（实际以 {url[:8]!r} 开头）")
        return problems
    rest = url[len("rtsp://"):]
    userinfo, sep, hostpart = rest.partition("@")
    if not sep:                       # 没有 @ 说明没带账号密码
        userinfo, hostpart = "", rest
    if sep and (" " in userinfo or "\t" in userinfo):
        problems.append("用户名/密码里有空格")
    if userinfo.count(":") > 1:
        problems.append("用户名/密码里有未转义的 ':'")
    if rest.count("@") > 1:
        problems.append("密码里有未转义的 '@'（会把地址截断）")
    host_seg = hostpart.split("/", 1)[0]
    if "/:" in hostpart:
        problems.append("主机与端口之间多了 '/'（应为 host:554 而非 host/:554）")
    if ":" in host_seg:
        port = host_seg.rsplit(":", 1)[1]
        if port and not port.isdigit():
            problems.append(f"端口不是数字: {port!r}")
    for ch, name in (("　", "全角空格"), ("：", "全角冒号"), ("＠", "全角 @")):
        if ch in url:
            problems.append(f"含{name}（应使用半角）")
    return problems


def _mask_rtsp(url: str) -> str:
    """日志用：隐去密码但保留完整结构

    之前打的是 url[:50]，长地址会被截断，恰好把最关键的通道路径切掉，
    排查时看不出 /Streaming/Channels/101 有没有写对。
    """
    if not url or "@" not in url or not url.startswith("rtsp://"):
        return url[:80]
    head, _, tail = url[len("rtsp://"):].partition("@")
    user = head.split(":", 1)[0]
    return f"rtsp://{user}:***@{tail}"


@dataclass
class CaptureResult:
    """截图结果"""

    success: bool
    file_path: str | None
    error: str | None
    duration_ms: int


class RTSPCapture:
    """截图器（camera 拉 RTSP / screenshot 截桌面）

    接口统一：capture_frame(point_id, rtsp_url=None) -> CaptureResult
    - camera 模式：使用 rtsp_url
    - screenshot 模式：忽略 rtsp_url，使用 cfg.screenshot_region
    """

    #: 连续多少次本机故障就喊一嗓子 CRITICAL。本机故障不会停用点位，
    #: 所以如果不主动喊，现象就是"所有点位一直失败但飞书上什么都没变"。
    _LOCAL_FAULT_ALERT_AT = 10

    #: ffmpeg rc=0 但产出的文件小于这个字节数，算失败。
    #: 原判据只看 returncode 和文件存在与否，0 字节 JPEG 会被当成成功、
    #: 重置失败计数，然后送进大模型。
    _MIN_VALID_IMAGE_BYTES = 1024

    def __init__(
        self,
        cfg: ScreenshotConfig,
        feishu: "FeishuAPI | None" = None,
    ):
        self._cfg = cfg
        self._feishu = feishu
        self._output_dir = Path(cfg.output_dir)
        self._output_dir.mkdir(parents=True, exist_ok=True)
        log.info("截图输出目录: %s", self._output_dir)
        # 断流计数：{point_id: (count, first_fail_at)}
        # 纯内存，进程重启即清零 —— 这是有意的：重启后（比如刚升完级）
        # 给每个点位重新来满 max_consecutive_failures 次机会是合理的，
        # 而"为什么被停用"这件事已经持久化在飞书的「报错日志」字段里了。
        self._failures: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()
        # 正在写飞书状态的点位，防止并发下重复写
        self._marking: set[str] = set()
        # 本进程标过无效、尚未确认恢复写入的点位。点位缓存热刷新前也能恢复；
        # 重启后由 capture_frame 的 point_status 从飞书状态重新发现。
        self._inactive_points: set[str] = set()
        # 连续本机故障次数（ffmpeg 丢了 / 盘满了这类，与点位无关）
        self._local_fault_streak = 0
        # 提前检查 ffmpeg 可用性（仅 camera 模式）
        if cfg.source == "camera" and not self._find_ffmpeg():
            log.warning("系统未找到 ffmpeg，camera 模式截图将不可用")
        # screenshot 模式预热 mss
        self._mss_instance = None
        if cfg.source == "screenshot":
            try:
                import mss  # type: ignore
                self._mss_instance = mss.mss()
                log.info("screenshot 模式已就绪（mss）")
            except ImportError:
                log.warning("未安装 mss，screenshot 模式将不可用")

    # ─── 公开方法 ──────────────────────────────────────────

    def capture_frame(
        self,
        point_id: str,
        rtsp_url: str | None = None,
        detect_regions: list[tuple[int, int, int, int]] | None = None,
        *,
        point_status: str = "",
    ) -> CaptureResult:
        """按原频率截图；无效点位取图成功后恢复状态，并返回同一张图供 AI 使用。

        状态写入失败不影响本次图像分析，下次成功截图继续尝试恢复。
        point_status 来自点位缓存；写回前由业务层核对远端状态。
        """
        result = self._capture_frame(point_id, rtsp_url, detect_regions)
        if result.success:
            self._maybe_mark_active(point_id, point_status)
        return result

    def _capture_frame(
        self,
        point_id: str,
        rtsp_url: str | None,
        detect_regions: list[tuple[int, int, int, int]] | None,
    ) -> CaptureResult:
        """截取一帧（统一接口，可选按检测点位裁剪）

        :param point_id: 点位 ID（用于文件名 + 断流计数 key）
        :param rtsp_url: camera 模式需要传 RTSP 地址；screenshot 模式忽略
        :param detect_regions: [(x, y, w, h), ...] 多个裁剪区域（v2.3 任务 2）。
                              None 或 [] 表示不裁剪，返回原图。
                              v2.3 仅取第 1 个区域裁剪，多区域打包给 AI 是 v3 任务。
        :return: CaptureResult
        """
        if self._cfg.source == "screenshot":
            # screenshot 模式不支持 crop（桌面截屏不适用多边形）
            return self._capture_screenshot(point_id)
        if rtsp_url is not None and not isinstance(rtsp_url, str):
            # 拿到 list/dict 说明上游漏了公式字段的拍平：飞书把 link 从文本改成
            # 公式(20) 之后回的是 [{"type":"text","text":"rtsp://..."}]。
            # 这是调用方的 bug，但必须在这里拦住并**说清楚是什么** —— 不拦的话
            # 它一路传到 subprocess，报的是 "expected str, bytes or
            # os.PathLike object, not list"，完全指不到根因，
            # 现场拿着这条报错什么也查不出来（这正是它在生产上发生过的样子）。
            # 拦在公共入口而不是 _capture_camera：裁剪那条路同样会中招。
            return self._fail(
                point_id,
                f"RTSP 地址不是字符串而是 {type(rtsp_url).__name__}"
                f"（上游未拍平飞书公式字段）: {str(rtsp_url)[:120]}",
                time.monotonic(),
            )
        if detect_regions:
            return self._capture_camera_with_crop(
                point_id, rtsp_url or "", detect_regions,
            )
        return self._capture_camera(point_id, rtsp_url or "")

    def get_failure_count(self, point_id: str) -> int:
        """获取点位连续失败次数（单测用）"""
        with self._lock:
            return self._failures.get(point_id, (0, 0.0))[0]

    def reset_failure_count(self, point_id: str) -> None:
        """重置点位失败计数（单测用）"""
        with self._lock:
            self._failures.pop(point_id, None)

    # ─── 内部：camera 模式（ffmpeg）─────────────────────────

    def _capture_camera(self, point_id: str, rtsp_url: str) -> CaptureResult:
        """camera 模式：ffmpeg 拉 RTSP 单帧

        v2.7: 每一条失败出口都走 _fail()，包括 `except` 分支 ——
        _run_ffmpeg 会抛超时，而超时正是摄像头离线时最常见的表现。
        """
        t0 = time.monotonic()
        if not rtsp_url:
            # v2.7 这条也要计数：link 为空 = 点位表那条 RTSP 公式没产出地址
            # （摄像头厂家 / ip / 通道 / 码流 缺项），正是「报错日志」该暴露的
            # 每点位数据缺陷。原来这里直接 return，连失败都不算。
            return self._fail(
                point_id,
                "link 为空（点位表 RTSP 公式未产出地址，检查摄像头厂家/ip/通道/码流）",
                t0,
            )

        output_path = self._output_dir / f"{point_id}_{int(time.time() * 1000)}.jpg"
        for warn in _lint_rtsp_url(rtsp_url):
            log.warning(
                "[step=1/3] ⚠️ RTSP 地址可疑: point=%s %s —— 请核对飞书点位表的 link 字段",
                point_id, warn,
            )
        log.info("[step=1/3] 截图中: point=%s url=%s", point_id, _mask_rtsp(rtsp_url))
        try:
            success, err = self._run_ffmpeg(rtsp_url, str(output_path))
        except LocalFaultError as e:
            return self._fail(point_id, str(e), t0)
        except Exception as e:
            # _run_ffmpeg 会抛 RTSPTimeoutError（ffmpeg 超时）。
            # 老注释写着"理论上 _run_ffmpeg 不会抛"，是错的。
            return self._fail(point_id, str(e), t0)

        if success:
            self._record_success(point_id)
            self._local_fault_streak = 0
            duration_ms = int((time.monotonic() - t0) * 1000)
            log.info(
                "[step=1/3] 截图成功: point=%s file=%s dur=%dms",
                point_id, output_path.name, duration_ms,
            )
            return CaptureResult(True, str(output_path), None, duration_ms)

        return self._fail(point_id, err or "未知错误", t0)

    @staticmethod
    def _win_popen_kwargs() -> dict:
        """Windows 下静默执行 subprocess 的参数

        v2.5.8 王大人拍板: Windows 不弹 CMD 窗口, 后台静默执行
        CREATE_NO_WINDOW (0x08000000) 隐藏控制台窗口
        STARTUPINFO + STARTF_USESHOWWINDOW 隐藏启动窗口

        v2.7 抽成公共方法：原来只有 _run_ffmpeg 有这段，_run_ffmpeg_with_crop
        没有 —— 配了检测点位的点位每次截图都在 Windows 上闪一个 CMD 窗口。
        """
        if sys.platform != "win32":
            return {"startupinfo": None, "creationflags": 0}
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        return {
            "startupinfo": startupinfo,
            "creationflags": subprocess.CREATE_NO_WINDOW,
        }

    def _check_output_file(self, output_path: str, returncode: int) -> tuple[bool, str | None]:
        """ffmpeg 跑完后判定是否真的产出了一张能用的图

        原判据只有 `returncode == 0 and 文件存在`：0 字节的 JPEG 会被当成成功，
        重置失败计数，然后送进大模型 —— 摄像头半死不活时最容易出这种。
        """
        if returncode != 0:
            return False, None
        path = Path(output_path)
        if not path.exists():
            return False, None
        size = path.stat().st_size
        if size < self._MIN_VALID_IMAGE_BYTES:
            return False, f"ffmpeg 输出为空文件（rc=0 但只有 {size} 字节）"
        # 仅凭大小不能确认拉流恢复：截断或损坏的 JPEG 也可能超过 1KB。
        from PIL import Image
        try:
            with Image.open(path) as image:
                image.load()
        except (OSError, ValueError) as e:
            return False, f"ffmpeg 输出图片无法解码: {e}"
        return True, None

    def _run_ffmpeg(self, rtsp_url: str, output_path: str) -> tuple[bool, str | None]:
        """执行 ffmpeg 子进程

        WHY: subprocess 用列表（不用 shell=True）避免命令注入，
             跨平台兼容 Windows（list 形式 args 自动转 .exe）。
        """
        ffmpeg_bin = self._find_ffmpeg() or "ffmpeg"
        cmd = [
            ffmpeg_bin,
            "-nostdin", "-loglevel", "error", "-filter_threads", "1",
            "-threads", "2", "-rtsp_transport", "tcp",   # 强制 TCP，避免 UDP 丢包
            "-i", rtsp_url,
            "-frames:v", "1",           # 只截 1 帧
            "-threads", "1", "-q:v", str(self._cfg.quality),
            "-y",                       # 覆盖输出
            output_path,
        ]
        log.debug("执行 ffmpeg: %s", " ".join(cmd[:6]) + " ...")
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=self._cfg.timeout_sec,
                check=False,
                env={**os.environ, "AV_LOG_FORCE_NOCOLOR": "1"},
                **self._win_popen_kwargs(),
            )
        except subprocess.TimeoutExpired as e:
            raise RTSPTimeoutError(
                f"ffmpeg 截图超时 (>{self._cfg.timeout_sec}s)"
            ) from e
        except FileNotFoundError as e:
            # 本机故障：ffmpeg 丢了会让**所有**点位同时失败，
            # 不能算成某个摄像头坏了
            raise LocalFaultError(f"找不到 ffmpeg 可执行文件: {e}") from e

        ok, size_err = self._check_output_file(output_path, proc.returncode)
        if ok:
            return True, None
        if size_err:
            return False, size_err

        # 解析错误信息
        stderr = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else ""
        err = self._classify_ffmpeg_error(proc.returncode, stderr)
        return False, err

    def _capture_camera_with_crop(
        self,
        point_id: str,
        rtsp_url: str,
        detect_regions: list[tuple[int, int, int, int]],
    ) -> CaptureResult:
        """camera 模式 + 检测点位裁剪（v2.3 任务 2）

        WHY: 某些点位表中有"检测点位"字段（双数组多边形），表示只需要
             关注图片中的某个区域。v2.3 采用 ffmpeg crop filter
             在源头上裁出 ROI 区域，避免传给 AI 整张图。

        v2.3 限制：只取第 1 个区域裁剪，多区域打包给 AI 是 v3 任务。

        :param point_id: 点位 ID
        :param rtsp_url: RTSP 地址
        :param detect_regions: [(x, y, w, h), ...] 多个矩形
        :return: CaptureResult（file_path 是裁剪后的图）
        """
        if not rtsp_url:
            # 与 _capture_camera 同一套说法和同一条漏斗
            return self._fail(
                point_id,
                "link 为空（点位表 RTSP 公式未产出地址，检查摄像头厂家/ip/通道/码流）",
                time.monotonic(),
            )
        if not detect_regions:
            return self._capture_camera(point_id, rtsp_url)

        # v2.3：只取第 1 个区域
        x, y, w, h = detect_regions[0]
        if w <= 0 or h <= 0:
            log.warning(
                "点位 %s 检测点位矩形异常: (%d,%d,%d,%d)，降级为原图",
                point_id, x, y, w, h,
            )
            return self._capture_camera(point_id, rtsp_url)

        output_path = self._output_dir / f"{point_id}_crop_{int(time.time() * 1000)}.jpg"
        t0 = time.monotonic()
        log.info(
            "[step=1/3] 截图中（裁剪）: point=%s region=(%d,%d,%d,%d) url=%s",
            point_id, x, y, w, h, _mask_rtsp(rtsp_url),
        )
        try:
            success, err = self._run_ffmpeg_with_crop(
                rtsp_url, str(output_path), x, y, w, h,
            )
        except Exception as e:
            # 同 _capture_camera：超时也是从这里出去的
            return self._fail(point_id, str(e), t0)

        if success:
            self._record_success(point_id)
            self._local_fault_streak = 0
            duration_ms = int((time.monotonic() - t0) * 1000)
            log.info(
                "[step=1/3] 截图成功（裁剪）: point=%s file=%s dur=%dms",
                point_id, output_path.name, duration_ms,
            )
            return CaptureResult(True, str(output_path), None, duration_ms)

        return self._fail(point_id, err or "未知错误", t0)

    def _run_ffmpeg_with_crop(
        self,
        rtsp_url: str,
        output_path: str,
        x: int,
        y: int,
        w: int,
        h: int,
    ) -> tuple[bool, str | None]:
        """执行 ffmpeg 子进程（带 crop filter，v2.3 任务 2）

        WHY: 比 PIL 裁剪更高效（不解码到内存），且 RTSP 不需要保存中间帧。
        """
        ffmpeg_bin = self._find_ffmpeg() or "ffmpeg"
        vf = f"crop={w}:{h}:{x}:{y}"
        cmd = [
            ffmpeg_bin,
            "-nostdin", "-loglevel", "error", "-filter_threads", "1",
            "-threads", "2", "-rtsp_transport", "tcp",
            "-i", rtsp_url,
            "-vf", vf,                    # ⭐ crop filter
            "-frames:v", "1",
            "-threads", "1", "-q:v", str(self._cfg.quality),
            "-y",
            output_path,
        ]
        log.debug("执行 ffmpeg (crop): vf=%s", vf)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=self._cfg.timeout_sec,
                check=False,
                env={**os.environ, "AV_LOG_FORCE_NOCOLOR": "1"},
                **self._win_popen_kwargs(),
            )
        except subprocess.TimeoutExpired as e:
            raise RTSPTimeoutError(
                f"ffmpeg 截图超时 (crop, >{self._cfg.timeout_sec}s)"
            ) from e
        except FileNotFoundError as e:
            # 本机故障：ffmpeg 丢了会让**所有**点位同时失败，
            # 不能算成某个摄像头坏了
            raise LocalFaultError(f"找不到 ffmpeg 可执行文件: {e}") from e

        ok, size_err = self._check_output_file(output_path, proc.returncode)
        if ok:
            return True, None
        if size_err:
            return False, size_err
        stderr = proc.stderr.decode("utf-8", errors="replace") if proc.stderr else ""
        err = self._classify_ffmpeg_error(proc.returncode, stderr)
        return False, err

    @staticmethod
    def _find_ffmpeg() -> str | None:
        """跨平台找 ffmpeg（Windows 兼容 .exe 后缀 + 包内优先）

        WHY: shutil.which("ffmpeg") 在 Windows 上只认 ffmpeg.exe；
             这里显式加 .exe 后缀让跨平台部署无忧。
             v2.4.4+: 优先用包内 ./ffmpeg/ffmpeg.exe（部署包内置），
             fallback 到系统 PATH。Windows 用户不用单独配 PATH。
        """
        # 1) 包内 ffmpeg 优先（v2.4.4+ 部署包内置）
        pkg_root = Path(__file__).resolve().parent.parent
        local_ffmpeg = pkg_root / "ffmpeg" / ("ffmpeg.exe" if sys.platform.startswith("win") else "ffmpeg")
        if local_ffmpeg.is_file() and os.access(local_ffmpeg, os.X_OK):
            return str(local_ffmpeg)
        # 2) 系统 PATH
        path = shutil.which("ffmpeg")
        if path:
            return path
        # 3) Windows: 显式找 .exe
        if sys.platform.startswith("win"):
            return shutil.which("ffmpeg.exe")
        return None

    @staticmethod
    def _classify_ffmpeg_error(returncode: int, stderr: str) -> str:
        """把 ffmpeg 错误分类"""
        s = stderr.lower()
        if "401" in s or "unauthorized" in s or "auth" in s:
            return f"RTSP 鉴权失败 (rc={returncode})"
        if "connection refused" in s or "could not connect" in s:
            return f"RTSP 连接失败 (rc={returncode})"
        if "timed out" in s or "timeout" in s:
            return f"RTSP 读取超时 (rc={returncode})"
        if "404" in s or "not found" in s:
            return f"RTSP 路径不存在 (rc={returncode})"
        # 截取 stderr 最后一行作为可读错误
        last_line = stderr.strip().splitlines()[-1] if stderr.strip() else ""
        return f"ffmpeg rc={returncode}: {last_line[:150]}"

    # ─── 内部：screenshot 模式（mss 截屏）────────────────────

    def _capture_screenshot(self, point_id: str) -> CaptureResult:
        """screenshot 模式：mss 截桌面（或指定区域）

        v2.7: 三条失败出口全部走 _fail()。原来一条都没调 _maybe_mark_inactive，
        缺 mss 那条甚至连失败都不计 —— screenshot 模式下点位状态完全不会刷新。
        """
        t0 = time.monotonic()
        if self._mss_instance is None:
            # 本机故障：整机没装 mss，与点位无关，_fail 会识别出来不牵连点位
            return self._fail(point_id, "screenshot 模式未初始化（未安装 mss）", t0)

        output_path = self._output_dir / f"{point_id}_{int(time.time() * 1000)}.png"
        try:
            # 构造 mss 截图参数
            if self._cfg.screenshot_region is None:
                # 全屏：mss 用 monitor=1（0 是全屏的虚拟 monitor）
                monitor = self._mss_instance.monitors[1]
            else:
                x, y, w, h = self._cfg.screenshot_region
                monitor = {"left": x, "top": y, "width": w, "height": h}
            # mss.grab 返回 dict with .rgb 属性
            img = self._mss_instance.grab(monitor)
            # 用 PIL 保存为 PNG
            from PIL import Image
            pil_img = Image.frombytes("RGB", img.size, img.rgb)
            pil_img.save(str(output_path), format="PNG")
        except Exception as e:
            return self._fail(point_id, f"screenshot 失败: {e}", t0)

        if output_path.exists():
            self._record_success(point_id)
            self._local_fault_streak = 0
            duration_ms = int((time.monotonic() - t0) * 1000)
            return CaptureResult(True, str(output_path), None, duration_ms)
        return self._fail(point_id, "screenshot 写文件失败", t0)

    # ─── 内部：失败的唯一出口 ──────────────────────────────

    def _fail(
        self, point_id: str, err: str, t0: float,
    ) -> CaptureResult:
        """所有截图失败路径的唯一出口：分类 → 计数 → 日志 → 评估停用 → 返回

        v2.7 引入这个漏斗，修的是**成因**而不是症状。原来 camera / crop /
        screenshot 三条路各有三个失败 return，其中只有一条（rc != 0）调了
        _maybe_mark_inactive：

          - camera 的 `except Exception` 分支直接 return，而 _run_ffmpeg 确实会抛
            （超时抛 RTSPTimeoutError、缺 ffmpeg 抛 RTSPError）。摄像头离线
            → ffmpeg 连接挂起 → 10s 超时 —— 这条最常见的故障路径永远标不成无效。
          - crop 路径同一个漏法。
          - screenshot 模式三条失败返回一条都没调。

        走漏斗之后，以后新增失败分支也不会再漏。
        """
        duration_ms = int((time.monotonic() - t0) * 1000)
        if _is_local_fault(err):
            # 本机故障：不计点位账，不停用任何点位
            self._note_local_fault(point_id, err)
            return CaptureResult(False, None, err, duration_ms)
        self._local_fault_streak = 0
        log.warning(
            "[step=1/3] 截图失败: point=%s err=%s dur=%dms",
            point_id, err, duration_ms,
        )
        self._record_failure(point_id, err)
        self._maybe_mark_invalid(point_id, err)
        return CaptureResult(False, None, err, duration_ms)

    def _note_local_fault(self, point_id: str, err: str) -> None:
        """本机故障：只报错，不牵连点位状态"""
        self._local_fault_streak += 1
        log.error(
            "[step=1/3] 本机故障（非摄像头问题，不计点位失败）: point=%s err=%s",
            point_id, err,
        )
        if self._local_fault_streak == self._LOCAL_FAULT_ALERT_AT:
            log.critical(
                "本机故障已连续 %d 次（%s）—— 所有点位都在失败但都不会被停用。"
                "先查 ffmpeg 是否还在、截图目录是否可写、磁盘是否满了。",
                self._local_fault_streak, err,
            )

    # ─── 内部：失败计数 ────────────────────────────────────

    def _record_success(self, point_id: str) -> None:
        with self._lock:
            self._failures.pop(point_id, None)

    def _record_failure(self, point_id: str, _err: str) -> None:
        """失败计数 +1；超出时间窗则重新起算

        v2.7 加时间窗：first_fail_at 本来就一直在存，但**从没有任何地方读过**。
        没有时间窗意味着计数在时间上是无界的 —— 频率 300s 的点位，
        三天里各抖一次，和 15 分钟内连挂三次，判罚完全一样。
        那不是任何运维意义上的"连续失败"。
        """
        now = time.time()
        window = max(0, int(self._cfg.failure_window_sec))
        with self._lock:
            count, first_at = self._failures.get(point_id, (0, now))
            if count and window and (now - first_at) > window:
                log.info(
                    "点位 %s 上次失败已是 %.0f 分钟前（超出 %d 秒窗口），失败计数重新起算",
                    point_id, (now - first_at) / 60.0, window,
                )
                count, first_at = 0, now
            if count == 0:
                first_at = now
            self._failures[point_id] = (count + 1, first_at)

    def _maybe_mark_invalid(self, point_id: str, reason: str) -> None:
        """连续失败达到阈值时，标记点位无效 + 写报错日志（架构 §2.4）

        整段持锁：读计数 → 判决 → 写飞书。原来读完就放锁，run_cycle 的并发
        路径下两个线程可能同时越过阈值、同时往飞书写。
        """
        if not self._feishu:
            return
        with self._lock:
            count, _ = self._failures.get(point_id, (0, 0.0))
            if count < self._cfg.max_consecutive_failures:
                return
            if point_id in self._marking:
                return          # 另一个线程正在标，别重复写
            self._marking.add(point_id)
        try:
            log.error(
                "点位 %s 连续 %d 次失败，标记为无效: %s",
                point_id, count, reason,
            )
            ok = False
            try:
                from src.feishu_business import mark_point_inactive
                ok = mark_point_inactive(
                    self._feishu, point_id, reason,
                    fail_count=count, when=time.time(),
                )
            except Exception as e:  # 标记失败也不能阻塞主流程
                log.error("标记点位 %s 无效异常: %s", point_id, e)
                ok = False
            if not ok:
                # ⭐ v2.7 关键修复：写失败就**保留计数**。
                # 原来 mark_point_inactive 吞掉 FeishuError 后正常返回，
                # 这里的 except 永不触发，走 else 把计数清零 ——
                # 飞书根本没写进去，计数却归零了，点位继续留在轮转里，
                # 下一轮从头再来，永远标不成无效。
                log.error("点位 %s 停用未写入飞书，保留计数 %d，下轮重试", point_id, count)
                return
            # 无效点位继续留在轮转；记住恢复待办，避免等待缓存热刷新。
            # 持续失败时业务层会跳过重复的无效写入。
            with self._lock:
                self._failures.pop(point_id, None)
                self._inactive_points.add(point_id)
        finally:
            with self._lock:
                self._marking.discard(point_id)


    def _maybe_mark_active(self, point_id: str, point_status: str) -> None:
        """成功截图后恢复无效状态；与停用共用写入互斥，失败保留待办。"""
        if not self._feishu:
            return
        with self._lock:
            if point_status == POINT_STATUS_INACTIVE:
                self._inactive_points.add(point_id)
            if point_id not in self._inactive_points or point_id in self._marking:
                return
            self._marking.add(point_id)
        try:
            from src.feishu_business import mark_point_active
            if mark_point_active(self._feishu, point_id):
                with self._lock:
                    self._inactive_points.discard(point_id)
        except Exception as e:
            log.error("点位 %s 恢复状态异常，下次成功截图重试: %s", point_id, e)
        finally:
            with self._lock:
                self._marking.discard(point_id)


# ─── v2.4.54+ 王大人: 画异常点框选图 ────────────────────────────────


def draw_bboxes(
    image_path: str,
    bboxes: list,
    output_path: str,
) -> bool:
    """在图片上画 bbox + 标签

    v2.4.54+ 王大人: 智谱 GLM-4.6V 自动缩放图片到 1024x1024,
    返回的 box_2d 是 0-1000 归一化坐标 (Gemini 风格), 
    draw_bboxes 必须按原图尺寸 (W, H) 缩放, 否则框选偏离主体。

    智谱坐标体系: [x1, y1, x2, y2] 归一化到 [0, 1000]
    原图: (W, H) e.g. (1920, 1080)
    像素坐标: x1_px = x1/1000*W, y1_px = y1/1000*H, ...

    bboxes: [{"label": "人", "box_2d": [x1, y1, x2, y2]}, ...]
    """
    try:
        from PIL import Image, ImageDraw, ImageFont

        img = Image.open(image_path).convert('RGB')
        W, H = img.size
        draw = ImageDraw.Draw(img)

        # 尝试加载中文字体
        font = None
        for font_path in [
            '/usr/share/fonts/truetype/wqy/wqy-microhei.ttc',
            '/usr/share/fonts/wqy-zenhei/wqy-zenhei.ttc',
            '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
            'C:/Windows/Fonts/msyh.ttc',
            'C:/Windows/Fonts/simhei.ttf',
        ]:
            if os.path.exists(font_path):
                try:
                    font = ImageFont.truetype(font_path, 20)
                    break
                except Exception:
                    continue
        if font is None:
            font = ImageFont.load_default()

        colors = ['#FF0000', '#00FF00', '#0000FF', '#FFFF00', '#FF00FF', '#00FFFF']

        for i, bbox in enumerate(bboxes):
            label = bbox.get('label', f'obj{i}')
            box = bbox.get('box_2d', [])
            if len(box) != 4:
                continue
            x1, y1, x2, y2 = box

            # v2.4.54+ 王大人: 智谱返回的是 0-1000 归一化坐标
            # 智能判断: 如果坐标都 <= 1000, 按 0-1000 归一化缩放
            # 否则按原图像素 (兼容旧格式)
            if max(x1, y1, x2, y2) <= 1000:
                # 智谱 0-1000 归一化 → 缩放到原图 (W, H)
                x1, y1, x2, y2 = x1/1000*W, y1/1000*H, x2/1000*W, y2/1000*H

            color = colors[i % len(colors)]

            # 画矩形 (粗 3px)
            for offset in range(3):
                draw.rectangle(
                    [x1 - offset, y1 - offset, x2 + offset, y2 + offset],
                    outline=color,
                )

            # 画标签背景
            text = f"{label}"
            bbox_text = draw.textbbox((x1, y1), text, font=font)
            text_w = bbox_text[2] - bbox_text[0]
            text_h = bbox_text[3] - bbox_text[1]
            draw.rectangle(
                [x1, max(0, y1 - text_h - 6), x1 + text_w + 8, y1],
                fill=color,
            )
            draw.text((x1 + 4, max(0, y1 - text_h - 4)), text, fill='white', font=font)

        img.save(output_path, 'JPEG', quality=85)
        return True
    except Exception as e:
        # 王大人工作区 rtsp_capture.py 没用 logger, 用 log
        from src.utils import get_logger
        log = get_logger("rtsp_capture")
        log.error("画 bbox 失败: %s", e)
        return False
