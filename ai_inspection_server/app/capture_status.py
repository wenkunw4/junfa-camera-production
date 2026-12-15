"""Pure classification for live telemetry and legacy round records."""

NETWORK = "摄像头 IP 或端口不通"
AUTH = "账号或密码校验失败"
CAPTURE = "在线截图失败"


def capture_status(code, detail):
    if code == "stream_auth" or detail == "RTSP 鉴权失败":
        return "offline", AUTH
    if code == "stream_unreachable" or detail == "RTSP 连接失败":
        return "offline", NETWORK
    if code == "stream_path" or detail == "RTSP 路径不存在":
        return "healthy", "取流路径不存在"
    if detail.startswith(("中台视频帧解码或写入失败", "ffmpeg 输出为空文件", "已连接摄像头")):
        return "healthy", CAPTURE
    if code == "stream_timeout" or detail == "RTSP 取流超时":
        return "unknown", "取流超时，连接待确认"
    if detail == "中台未收到终端视频帧":
        return "unknown", "中台未收到视频帧"
    return "unknown", "取帧失败，连接待确认"


def round_outcome(outcome, reason):
    if outcome != "截图失败":
        return outcome
    state, label = capture_status("", reason or "")
    if label == "取流路径不存在":
        return label
    return {"offline": "离线", "healthy": "截图失败", "unknown": "连接待确认"}[state]
