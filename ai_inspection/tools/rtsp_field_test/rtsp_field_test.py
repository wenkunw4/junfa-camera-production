#!/usr/bin/env python3
"""Standalone RTSP field diagnostic; standard library only; no remote writes."""
import argparse
import datetime as dt
import getpass
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit


def redactor(url):
    parsed = urlsplit(url)
    secrets = [url]
    if parsed.username is not None:
        secrets.extend([parsed.netloc.rsplit('@', 1)[0], parsed.password or '',
                        unquote(parsed.password or '')])
    def clean(value):
        text = str(value)
        for secret in sorted(set(secrets), key=len, reverse=True):
            if secret:
                text = text.replace(secret, '[REDACTED]')
        return re.sub(r'rtsp://[^\s/]*@', 'rtsp://***@', text)
    return clean


def run(cmd, timeout):
    started = time.monotonic()
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=timeout, env={**os.environ, 'AV_LOG_FORCE_NOCOLOR': '1'})
        return p.returncode, False, time.monotonic() - started, p.stdout + p.stderr
    except subprocess.TimeoutExpired as e:
        # subprocess.run kills and waits for ffmpeg, preserving partial stderr.
        return None, True, time.monotonic() - started, (e.stdout or b'') + (e.stderr or b'')
    except OSError as e:
        return None, False, time.monotonic() - started, str(e).encode('utf-8')


def find_ffmpeg(explicit):
    if explicit:
        return explicit.strip().strip('"')
    exe = 'ffmpeg.exe' if os.name == 'nt' else 'ffmpeg'
    roots = [Path.cwd(), *Path(__file__).resolve().parents]
    for root in roots:
        for candidate in (root / 'ffmpeg' / exe, root / exe):
            if candidate.is_file():
                return str(candidate)
    return shutil.which('ffmpeg')


def main():
    ap = argparse.ArgumentParser(description='云中苑篮球场 RTSP 现场诊断')
    ap.add_argument('--ffmpeg', help='指定巡检程序使用的 ffmpeg 路径')
    ap.add_argument('--output', default='.', help='报告父目录')
    args = ap.parse_args()
    print('云中苑 / 篮球场 / reczz28VWNYJuSd5')
    print('请在运行巡检程序的同一电脑、同一网络运行。全程约 2 分钟。')
    print('从飞书点位表复制完整 link，不要复制日志中截断的 /cam/realmo。')
    url = getpass.getpass('粘贴完整 RTSP 地址（输入隐藏），按回车：').strip()
    try:
        p = urlsplit(url)
        port = p.port or 554
        if p.scheme != 'rtsp' or not p.hostname or not 1 <= port <= 65535:
            raise ValueError()
        if any(c.isspace() for c in url) or '\\' in url or '[' in url and ']' not in url:
            raise ValueError()
    except ValueError:
        print('地址格式不正确：请复制原始 rtsp:// 地址，不要带 Markdown、反斜杠或空格。')
        return 2
    clean = redactor(url)
    out = Path(args.output).resolve() / ('rtsp_report_' + dt.datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    out.mkdir(parents=True)
    lines = []
    def log(message):
        message = clean(message)
        print(message, flush=True)
        lines.append(message)
        (out / 'summary.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    log('云中苑 篮球场 reczz28VWNYJuSd5 | ' + dt.datetime.now().astimezone().isoformat())
    log('系统: ' + platform.platform() + ' | Python: ' + platform.python_version())
    log('目标: ' + p.hostname + ':' + str(port) + ' | 路径: ' + p.path + ('?' + p.query if p.query else ''))
    if p.hostname != '190.128.1.105':
        log('提示：本次主机与原报错 190.128.1.105 不同，请核对是否是同一点位。')
    if p.path.endswith('/cam/realmo'):
        log('警告：路径看起来与被截断的日志相同，请核对表格完整 link。')
    tcp_ok = 0
    for n in range(3):
        start = time.monotonic()
        try:
            with socket.create_connection((p.hostname, port), timeout=3) as conn:
                log('TCP #%d 成功 %.0fms | 本机出口 %s' % (n + 1, (time.monotonic()-start)*1000, conn.getsockname()[0]))
                tcp_ok += 1
        except OSError as e:
            log('TCP #%d 失败: %s' % (n + 1, e))
    ffmpeg = find_ffmpeg(args.ffmpeg)
    if not ffmpeg:
        ffmpeg = input('未找到 ffmpeg，请粘贴 ffmpeg.exe 完整路径：').strip().strip('"')
    code, timed, elapsed, raw = run([ffmpeg, '-version'], 5)
    log('FFmpeg: ' + ffmpeg)
    (out / 'ffmpeg_version.txt').write_text(clean(raw.decode('utf-8', 'replace')), encoding='utf-8')
    if code != 0:
        log('FFmpeg 无法启动，先检查本机路径/权限。报告目录: ' + str(out))
        return 2
    results = []
    # Same capture options as production (quality=2); add logging and no-stdin only.
    for name, transport, limit in [('tcp_10s_1', 'tcp', 10), ('tcp_10s_2', 'tcp', 10),
                                    ('tcp_30s', 'tcp', 30), ('udp_30s', 'udp', 30)]:
        jpg = out / (name + '.jpg')
        log('开始 ' + name + ' ...')
        cmd = [ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'info',
               '-rtsp_transport', transport, '-i', url, '-frames:v', '1', '-q:v', '2', '-y', str(jpg)]
        code, timed, elapsed, raw = run(cmd, limit)
        stderr = clean(raw.decode('utf-8', 'replace'))
        (out / (name + '.log')).write_text(stderr, encoding='utf-8')
        size = jpg.stat().st_size if jpg.exists() else 0
        valid = False
        if code == 0 and size >= 1024:
            # Decode locally with the same ffmpeg; a partial image is not success.
            vc, vt, ve, vr = run([ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-i', str(jpg),
                                  '-frames:v', '1', '-f', 'null', '-'], 5)
            valid = vc == 0
            (out / (name + '_verify.log')).write_text(clean(vr.decode('utf-8', 'replace')), encoding='utf-8')
        status = '成功' if valid else ('超时' if timed else '失败')
        result = dict(test=name, status=status, elapsed_sec=round(elapsed, 3),
                      returncode=code, image_bytes=size, valid=valid)
        results.append(result)
        log('%s: %s | %.2fs | rc=%s | %d bytes' % (name, status, elapsed, code, size))
        hints = [('401 unauthorized', '鉴权失败：核对账号、密码和访问权限'),
                 ('403 forbidden', '设备拒绝访问：核对权限'),
                 ('404 not found', '路径/通道不存在：核对完整 link'),
                 ('connection refused', '连接被拒绝：核对端口和 RTSP 服务'),
                 ('461 unsupported transport', '设备不支持本次传输方式'),
                 ('no space left', '本机磁盘空间不足')]
        for marker, hint in hints:
            if marker in stderr.lower():
                log('  日志提示: ' + hint)
        time.sleep(1)
    (out / 'results.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
    log('\n判断参考（对照实验是先后进行，不能单凭一次成功断定根因）：')
    if tcp_ok == 0:
        log('三次 TCP 连接均失败：优先检查该电脑到摄像头的路由/VLAN/防火墙、IP、端口及设备在线状态。')
    elif tcp_ok < 3:
        log('TCP 连接间歇失败：存在网络/设备连接不稳定的迹象。')
    if not any(r['valid'] for r in results[:2]) and results[2]['valid']:
        log('10 秒失败、30 秒成功：启动取流/首帧较慢或间歇波动；检查关键帧间隔、码流、设备负载和网络，需重复验证。')
    if not any(r['valid'] for r in results[:3]) and results[3]['valid']:
        log('仅 UDP 成功：重点检查 TCP interleaved 支持、设备连接数和传输兼容性，需重复验证。')
    if all(r['valid'] for r in results[:2]):
        log('本轮两次 TCP 10 秒均成功：当前未复现。对照故障时段、生产进程使用的地址/FFmpeg、并发数和机器负载。')
    if not any(r['valid'] for r in results):
        log('所有截图均失败：结合各 log 中 RTSP 状态码、Stream/Video 信息和解码错误判断；端口通不代表取流正常。')
    log('请人工打开 JPG 确认确实是篮球场；将整个报告文件夹压缩回传。')
    log('报告目录: ' + str(out))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('\n已取消。')
        sys.exit(130)
