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
from src.utils import (
    RTSPError,
    RTSPTimeoutError,
    get_logger,
)

if TYPE_CHECKING:
    from src.feishu_api import FeishuAPI

log = get_logger("rtsp")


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
        self._failures: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()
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
        """camera 模式：ffmpeg 拉 RTSP 单帧"""
        if not rtsp_url:
            return CaptureResult(False, None, "RTSP URL 为空", 0)

        output_path = self._output_dir / f"{point_id}_{int(time.time() * 1000)}.jpg"
        t0 = time.monotonic()
        for warn in _lint_rtsp_url(rtsp_url):
            log.warning(
                "[step=1/3] ⚠️ RTSP 地址可疑: point=%s %s —— 请核对飞书点位表的 link 字段",
                point_id, warn,
            )
        log.info("[step=1/3] 截图中: point=%s url=%s", point_id, _mask_rtsp(rtsp_url))
        try:
            success, err = self._run_ffmpeg(rtsp_url, str(output_path))
        except Exception as e:  # 兜底：理论上 _run_ffmpeg 不会抛
            duration_ms = int((time.monotonic() - t0) * 1000)
            log.warning(
                "[step=1/3] 截图失败: point=%s err=%s dur=%dms",
                point_id, e, duration_ms,
            )
            self._record_failure(point_id, str(e))
            return CaptureResult(False, None, str(e), duration_ms)

        duration_ms = int((time.monotonic() - t0) * 1000)

        if success:
            self._record_success(point_id)
            log.info(
                "[step=1/3] 截图成功: point=%s file=%s dur=%dms",
                point_id, output_path.name, duration_ms,
            )
            return CaptureResult(True, str(output_path), None, duration_ms)

        # 失败：分类错误
        self._record_failure(point_id, err or "未知错误")
        log.warning(
            "[step=1/3] 截图失败: point=%s err=%s dur=%dms",
            point_id, err, duration_ms,
        )
        # 检查是否需标记点位无效
        self._maybe_mark_inactive(point_id, err or "未知错误")
        return CaptureResult(False, None, err or "未知错误", duration_ms)

    def _run_ffmpeg(self, rtsp_url: str, output_path: str) -> tuple[bool, str | None]:
        """执行 ffmpeg 子进程

        WHY: subprocess 用列表（不用 shell=True）避免命令注入，
             跨平台兼容 Windows（list 形式 args 自动转 .exe）。
        """
        ffmpeg_bin = self._find_ffmpeg() or "ffmpeg"
        cmd = [
            ffmpeg_bin,
            "-rtsp_transport", "tcp",   # 强制 TCP，避免 UDP 丢包
            "-i", rtsp_url,
            "-frames:v", "1",           # 只截 1 帧
            "-q:v", str(self._cfg.quality),
            "-y",                       # 覆盖输出
            output_path,
        ]
        log.debug("执行 ffmpeg: %s", " ".join(cmd[:6]) + " ...")
        # v2.5.8 王大人拍板: Windows 不弹 CMD 窗口, 后台静默执行
        # CREATE_NO_WINDOW (0x08000000) 隐藏控制台窗口
        # STARTUPINFO + STARTF_USESHOWWINDOW 隐藏启动窗口
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            creationflags = subprocess.CREATE_NO_WINDOW
        else:
            startupinfo = None
            creationflags = 0
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=self._cfg.timeout_sec,
                check=False,
                env={**os.environ, "AV_LOG_FORCE_NOCOLOR": "1"},
                startupinfo=startupinfo,
                creationflags=creationflags,
            )
        except subprocess.TimeoutExpired as e:
            raise RTSPTimeoutError(
                f"ffmpeg 截图超时 (>{self._cfg.timeout_sec}s): {rtsp_url[:50]}"
            ) from e
        except FileNotFoundError as e:
            raise RTSPError(f"找不到 ffmpeg 可执行文件: {e}") from e

        if proc.returncode == 0 and Path(output_path).exists():
            return True, None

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
            return CaptureResult(False, None, "RTSP URL 为空", 0)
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
            point_id, x, y, w, h, rtsp_url[:50],
        )
        try:
            success, err = self._run_ffmpeg_with_crop(
                rtsp_url, str(output_path), x, y, w, h,
            )
        except Exception as e:  # 兜底
            duration_ms = int((time.monotonic() - t0) * 1000)
            log.warning(
                "[step=1/3] 截图失败: point=%s err=%s dur=%dms",
                point_id, e, duration_ms,
            )
            self._record_failure(point_id, str(e))
            return CaptureResult(False, None, str(e), duration_ms)

        duration_ms = int((time.monotonic() - t0) * 1000)

        if success:
            self._record_success(point_id)
            log.info(
                "[step=1/3] 截图成功（裁剪）: point=%s file=%s dur=%dms",
                point_id, output_path.name, duration_ms,
            )
            return CaptureResult(True, str(output_path), None, duration_ms)

        self._record_failure(point_id, err or "未知错误")
        log.warning(
            "[step=1/3] 截图失败（裁剪）: point=%s err=%s dur=%dms",
            point_id, err, duration_ms,
        )
        # 检查是否需标记点位无效
        self._maybe_mark_inactive(point_id, err or "未知错误")
        return CaptureResult(False, None, err or "未知错误", duration_ms)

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
            "-rtsp_transport", "tcp",
            "-i", rtsp_url,
            "-vf", vf,                    # ⭐ crop filter
            "-frames:v", "1",
            "-q:v", str(self._cfg.quality),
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
            )
        except subprocess.TimeoutExpired as e:
            raise RTSPTimeoutError(
                f"ffmpeg 截图超时 (crop, >{self._cfg.timeout_sec}s): {rtsp_url[:50]}"
            ) from e
        except FileNotFoundError as e:
            raise RTSPError(f"找不到 ffmpeg 可执行文件: {e}") from e

        if proc.returncode == 0 and Path(output_path).exists():
            return True, None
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
        """screenshot 模式：mss 截桌面（或指定区域）"""
        if self._mss_instance is None:
            return CaptureResult(False, None, "screenshot 模式未初始化（缺 mss）", 0)

        output_path = self._output_dir / f"{point_id}_{int(time.time() * 1000)}.png"
        t0 = time.monotonic()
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
            duration_ms = int((time.monotonic() - t0) * 1000)
            err = f"screenshot 失败: {e}"
            self._record_failure(point_id, err)
            return CaptureResult(False, None, err, duration_ms)

        duration_ms = int((time.monotonic() - t0) * 1000)
        if output_path.exists():
            self._record_success(point_id)
            return CaptureResult(True, str(output_path), None, duration_ms)
        err = "screenshot 写文件失败"
        self._record_failure(point_id, err)
        return CaptureResult(False, None, err, duration_ms)

    # ─── 内部：通用（失败计数 / 标记无效）──────────────────

    def _record_success(self, point_id: str) -> None:
        with self._lock:
            self._failures.pop(point_id, None)

    def _record_failure(self, point_id: str, _err: str) -> None:
        with self._lock:
            count, first_at = self._failures.get(point_id, (0, time.time()))
            if count == 0:
                first_at = time.time()
            self._failures[point_id] = (count + 1, first_at)

    def _maybe_mark_inactive(self, point_id: str, reason: str) -> None:
        """连续失败达到阈值时，标记点位无效（架构 §2.4）"""
        if not self._feishu:
            return
        with self._lock:
            count, _ = self._failures.get(point_id, (0, 0.0))
        if count >= self._cfg.max_consecutive_failures:
            log.error(
                "点位 %s 连续 %d 次失败，标记为无效: %s",
                point_id, count, reason,
            )
            # 实际标记（feishu 适配器是可选依赖）
            try:
                from src.feishu_business import mark_point_inactive
                mark_point_inactive(self._feishu, point_id, reason)
            except Exception as e:  # 标记失败也不能阻塞主流程
                log.error("标记点位 %s 无效失败: %s", point_id, e)
            else:
                # ⭐ 标记成功后清零：点位已移出轮转，运维若在飞书把它改回
                # "有效"，应当重新获得完整的 max_consecutive_failures 次机会。
                # 不清零的话计数会一直累加，改回有效后**只要再失败一次**
                # （count 已 > 阈值）就立刻又被停用 —— 调试期间等于每试一次
                # 就得去飞书改一次状态。现场实测踩过：3→4→5 连续三轮。
                with self._lock:
                    self._failures.pop(point_id, None)
                log.info("点位 %s 失败计数已清零（重新启用后可再试 %d 次）",
                         point_id, self._cfg.max_consecutive_failures)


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
